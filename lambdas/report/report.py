# Turns the nightly baseline results into a plain-English health report: the rules decide what's wrong, Claude only explains it.
"""Report logic (pure functions, no AWS, no network). ADR 0006.

Division of labour ("rules detect, AI explains"):
  - The baseline rules (ADR 0005) decide WHAT is flagged.
  - This module decides WHETHER to send a report and HOW SERIOUS it is
    (severity comes from the flag types, never from the model).
  - Claude only writes the explanation, as JSON in a fixed schema, and only
    for metrics this module hands it. validate() throws away anything else.
  - If Claude fails or refuses, fallback_report() builds a plain report from
    the flags, so a real problem is never silently dropped.
"""
import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

# Severity per flag type, worst first. Fixed limits broken = get it checked;
# a sustained change = keep an eye on it; one odd trip = just information.
SEVERITY = {"out_of_range": "get_it_checked", "shift": "keep_an_eye",
            "trend": "keep_an_eye", "unusual_trip": "info", "repeat_cylinder": "keep_an_eye"}
SEVERITY_ORDER = ["get_it_checked", "keep_an_eye", "info", "all_good"]

REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string",
                     "description": "One plain sentence summing up all findings, readable at a glance."},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string",
                               "description": "Exactly one of the flagged metric names given."},
                    "explanation": {"type": "string",
                                    "description": "What was measured vs this car's normal, with numbers."},
                    "likely_causes": {"type": "array", "items": {"type": "string"},
                                      "description": "Most likely first."},
                    "next_check": {"type": "string",
                                   "description": "The diagnostic sequence: check, how, what each result means."},
                },
                "required": ["metric", "explanation", "likely_causes", "next_check"],
                "additionalProperties": False,
            },
        },
        "data_notes": {"type": "string",
                       "description": "Gaps in the data worth mentioning, or an empty string."},
    },
    "required": ["headline", "findings", "data_notes"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You write short vehicle health reports for the owner of an OBD-II gasoline car. \
The owner is mechanically literate and does basic work on the car: write for that reader.

Deterministic rules have already analysed the car's trip data and decided what is flagged. Your job \
is only to explain those results:
- Write one finding for each flagged metric you are given, using its exact metric name, and no others. \
Do not raise new problems, and do not second-guess whether a flag is real.
- The headline is one plain sentence that sums up all findings, readable at a glance. If nothing is \
flagged, say the car looks normal against its own history.
- Findings are technical. Use the correct terms (LTFT, MAF, upstream/downstream O2, coil-on-plug, \
TCC lock-up) without defining them. Say what was measured, how it compares with this car's own normal, \
and what that pattern usually points to. Use the numbers and units given.
- List likely causes from most to least common. In next_check, give the diagnostic sequence: what to \
check, how, and what each result tells you, cheapest and simplest first (for example a smoke test or \
hose inspection before replacing an O2 sensor). Say when a step is DIY and when it needs a shop or scan tool.
- Be calibrated: these are early warnings from trend data, not a diagnosis. Never say a part has \
failed. If a flag is out_of_range, say plainly that it is worth having checked.
- Do not invent specifics: no service bulletin numbers, part numbers, recall claims or "known issues" \
for this make unless they are well established. If unsure, stay generic.
- Be concise: no filler, no reassurance padding, no explaining what OBD-II is.
- Some metrics carry outside_temp: the outside temperature on the latest trip and the range of outside \
temperatures the normal was learned from. On this car warm coolant runs about 2 C higher and charging \
voltage about 0.4 V lower per 10 C outside. If a flagged trip was hotter or colder than anything in the \
learned range, say the weather may explain part of it and suggest rechecking in typical weather. It is \
still flagged: do not dismiss it.
- In data_notes, mention metrics that do not have enough trips yet, briefly; otherwise leave it empty."""

FLAG_MEANINGS = {
    "out_of_range": "latest trip is outside the fixed limit",
    "unusual_trip": "latest trip is outside this car's normal band (may be a one-off)",
    "shift": "2 or more of the last 3 trips moved outside this car's normal band",
    "trend": "slow, steady drift over the last weeks",
    "repeat_cylinder": "the same cylinder misfired on several of the last few trips "
                       "(value = trips with misfires on that cylinder, out of trips_checked)",
}


def flag_signature(results):
    """Stable fingerprint of what is flagged, e.g. ['ltft_b1_pct@warm_cruise:shift'].
    Used to report only when something changed since the last report."""
    return sorted(f"{r['metric']}:{f['type']}" for r in results for f in r.get("flags", []))


def should_report(results, last_signature, digest):
    """Report on the weekly digest day, or when a flag appears that wasn't there
    on the previous run. A flag that persists night after night is reported
    once, not every night; a flag that clears and comes back is reported again."""
    if digest:
        return True
    return bool(set(flag_signature(results)) - set(last_signature or []))


def severity(results):
    levels = [SEVERITY.get(f["type"], "info") for r in results for f in r.get("flags", [])]
    return min(levels, key=SEVERITY_ORDER.index) if levels else "all_good"


def _num(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return x


def prompt_payload(vehicle_id, results):
    """What Claude sees: only the rule results, never raw data. Decimals -> rounded floats."""
    metrics = []
    for r in results:
        b = r.get("baseline") or {}
        metrics.append({
            "metric": r["metric"],
            "what_it_is": r.get("why", ""),
            "status": r["status"],
            "trips_used": int(r.get("n_trips", 0)),
            "latest": _num((r.get("latest") or {}).get("value")),
            "normal": _num(b.get("median")),
            "normal_range_plus_minus": _num(b.get("threshold")),
            "recent_3_trip_median": _num(r.get("recent_median")),
            "trend_per_30_days": _num(r.get("trend_per_30d")),
            "flags": [{"type": f["type"], "meaning": FLAG_MEANINGS.get(f["type"], ""),
                       **{k: _num(v) for k, v in f.items() if k not in ("type", "limits")}}
                      for f in r.get("flags", [])],
        })
        o = r.get("outside")
        if o:
            metrics[-1]["outside_temp"] = {"latest_trip_c": _num(o["latest_c"]),
                                           "normal_learned_between_c": [_num(x) for x in o["learned_c"]],
                                           "latest_beyond_learned": o.get("beyond")}
    flagged = sorted({r["metric"] for r in results if r.get("flags")})
    return {"vehicle_id": vehicle_id, "flagged_metrics": flagged, "metrics": metrics}


def user_message(payload):
    return ("Here are tonight's rule results for this car as JSON. Write the report.\n\n"
            + json.dumps(payload, indent=1, default=str))


def validate(report, results):
    """Keep only findings for metrics that are actually flagged (one each), and add
    a rule-based finding for any flagged metric Claude skipped."""
    flagged = {r["metric"]: r for r in results if r.get("flags")}
    findings, seen = [], set()
    for f in report.get("findings", []):
        m = f.get("metric")
        if m in flagged and m not in seen:
            seen.add(m)
            findings.append(f)
    for m, r in flagged.items():
        if m not in seen:
            findings.append(_rule_finding(r))
    return {"headline": report.get("headline", "").strip() or _fallback_headline(results),
            "findings": findings, "data_notes": report.get("data_notes", "")}


def _tidy(x):
    """Rounded number for text: 105.0 -> 105, 7.0412 -> 7.04."""
    x = _num(x)
    return int(x) if isinstance(x, float) and x.is_integer() else x


def _signed(x):
    x = _tidy(x)
    return f"{x:+}" if isinstance(x, (int, float)) else str(x)


def _flag_sentence(f):
    """One readable sentence per flag, for the no-model fallback. Never raises on
    missing numbers: falls back to the flag's generic meaning."""
    v, base = _tidy(f.get("value")), _tidy(f.get("baseline"))
    try:
        if f["type"] == "out_of_range":
            lo, hi = (list(f.get("limits") or []) + [None, None])[:2]
            lim = (f"{_tidy(lo)} to {_tidy(hi)}" if lo is not None and hi is not None
                   else f"≥ {_tidy(lo)}" if lo is not None else f"≤ {_tidy(hi)}")
            return f"Latest trip {v}, outside the limit ({lim})."
        if f["type"] in ("unusual_trip", "shift"):
            what = "Latest trip" if f["type"] == "unusual_trip" else "Median of the last 3 trips"
            return (f"{what} {v} vs normal {base} ({_signed(f['delta'])}, "
                    f"threshold ±{_tidy(f['threshold'])}).")
        if f["type"] == "trend":
            return f"Drifting {_signed(f['change_per_30d'])} per 30 days."
        if f["type"] == "repeat_cylinder":
            return (f"Cylinder {f['cylinder']} misfired on {v} of the last {f['trips_checked']} trips "
                    f"({f['misfires']} misfires).")
    except (KeyError, TypeError, ValueError):
        pass
    return f"{f['type'].replace('_', ' ')}: {FLAG_MEANINGS.get(f['type'], '')}."


def outside_note(r):
    """One sentence when the latest trip was hotter or colder than every trip the
    normal range was learned from (baseline.add_outside_context), else ""."""
    o = r.get("outside") or {}
    if not o.get("beyond"):
        return ""
    lo, hi = (_tidy(x) for x in o["learned_c"])
    return (f"Outside {_tidy(o['latest_c'])} °C on the latest trip, {o['beyond']} than any trip in the "
            f"normal range ({lo} to {hi} °C): the weather may explain part of it.")


def _rule_finding(r):
    note = outside_note(r)
    return {"metric": r["metric"],
            "explanation": " ".join([_flag_sentence(f) for f in r["flags"]] + ([note] if note else [])),
            "likely_causes": [], "next_check": "See what the metric means on the stats page (What is this?)."}


def _fallback_headline(results):
    n = len([r for r in results if r.get("flags")])
    return f"{n} metric(s) flagged by the rules." if n else "No metrics flagged; the car looks normal against its own history."


def fallback_report(results, reason):
    """Used when Claude is unavailable, refuses, or returns something unusable."""
    return {"headline": _fallback_headline(results),
            "findings": [_rule_finding(r) for r in results if r.get("flags")],
            "data_notes": f"Automatic explanation unavailable ({reason}); these are the raw rule results."}


# Readable names for the email (the page has its own, fuller set in stats.TITLES).
NAMES = {
    "ltft_b1_pct@warm_cruise": "Long-term fuel trim, cruise",
    "ltft_b1_pct@warm_highway": "Long-term fuel trim, highway",
    "ltft_b1_pct@warm_idle": "Long-term fuel trim, idle",
    "coolant_temp_c@warm_cruise": "Coolant temperature, cruise",
    "ctrl_module_v@all": "Charging voltage",
    "battery_resistance_mohm@all": "Battery internal resistance",
    "battery_soc_pct@all": "Battery state of charge",
    "rpm_per_kph@warm_highway": "RPM per km/h, highway",
    "lockup_pct@warm_cruise": "Torque converter lock-up, cruise",
    "atf_temp_c@warm_cruise": "Transmission fluid temperature",
    "misfires@trip": "Misfires",
}
NO_UPLOAD_DAYS = 5   # no drives for this long: nothing is being checked, so say so
WEEK_DAYS = 7


def issue_name(issue):
    cyl = sorted({int(f["cylinder"]) for f in issue.get("flags", []) if f.get("cylinder") is not None})
    if issue["metric"] == "misfires@trip" and cyl:
        return f"Cylinder {' and '.join(str(c) for c in cyl)} misfires"
    return NAMES.get(issue["metric"], issue["metric"])


def _when(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def week_summary(trips, issues, now):
    """The digest's "this week": trips and km in the last WEEK_DAYS, the last
    drive, open issues and ones closed this week. Pure; numbers only from storage."""
    week = [t for t in trips if _when(t["start"]) >= now - timedelta(days=WEEK_DAYS)]
    last = max((t["start"] for t in trips), default=None)
    return {
        "trips": len(week),
        "km": round(sum(float((t.get("driving") or {}).get("distance_km", 0)) for t in week)),
        "last_drive": last,
        "days_since_last": (now - _when(last)).days if last else None,
        "open": [{"name": issue_name(i), "since": i["since"]}
                 for i in sorted(issues, key=lambda i: i["opened"]) if i.get("status") == "open"],
        "closed": [{"name": issue_name(i), "closed": i["closed"]} for i in issues
                   if i.get("status") == "closed" and i.get("closed")
                   and _when(i["closed"]) >= now - timedelta(days=WEEK_DAYS)],
    }


def tuning_summary(review, now):
    """For the digest: proposals still waiting, and the insights of a review from this
    week (ADR 0012). None when there's nothing to say."""
    if not isinstance(review, dict) or not review.get("created_at"):
        return None
    pending = sum(1 for p in review.get("proposals") or [] if p.get("status") == "pending")
    fresh = _when(review["created_at"]) >= now - timedelta(days=WEEK_DAYS)
    insights = [str(i) for i in review.get("insights") or []] if fresh else []
    return {"pending": pending, "insights": insights} if pending or insights else None


def _week_lines(w):
    lines = []
    if w["last_drive"] is None or w["days_since_last"] >= NO_UPLOAD_DAYS:
        since = f"since {_when(w['last_drive']):%b %d} ({w['days_since_last']} days)" if w["last_drive"] else "yet"
        lines += [f"No drives uploaded {since}, so nothing is being checked. Upload your recent drives.", ""]
    lines.append(f"This week: {w['trips']} trip{'s' if w['trips'] != 1 else ''}, {w['km']:,} km.")
    if w["open"]:
        lines.append("Open issues: " + "; ".join(f"{o['name']} (since {_when(o['since']):%b %d})" for o in w["open"]))
    else:
        lines.append("No open issues.")
    if w["closed"]:
        lines.append("Closed this week: " + "; ".join(c["name"] for c in w["closed"]))
    t = w.get("tuning")
    if t and t["insights"]:
        lines += ["", "Noticed this month (from the tuning review, not flags):"] + [f"- {i}" for i in t["insights"]]
    if t and t["pending"]:
        lines.append(f"{t['pending']} proposed rule setting change{'s' if t['pending'] != 1 else ''} "
                     "waiting for you on the Tuning page.")
    return lines + [""]


def render_email(vehicle_id, report, level, kind, day, stats_link=None, week=None):
    title = {"get_it_checked": "worth getting checked", "keep_an_eye": "keep an eye on",
             "info": "one odd trip", "all_good": "all normal"}[level]
    lines = [report["headline"], ""] + (_week_lines(week) if week else [])
    for f in report["findings"]:
        lines += [f"- {NAMES.get(f['metric'], f['metric'])}", f"  {f['explanation']}"]
        if f.get("likely_causes"):
            lines.append("  Likely causes: " + "; ".join(f["likely_causes"]))
        lines.append(f"  Next check: {f['next_check']}")
        if stats_link:  # straight to the evidence: the issue page for this metric
            lines.append("  Details: " + stats_link + "&" + urlencode({"i": f["metric"]}))
        lines.append("")
    if report.get("data_notes"):
        lines += ["Data notes: " + report["data_notes"], ""]
    if stats_link:
        lines += ["Charts for every metric: " + stats_link,
                  "All issues and fixes: " + stats_link + "&p=issues"]
        if week and week.get("tuning"):
            lines.append("Tuning: " + stats_link + "&p=tuning")
        lines.append("")
    lines.append("Flags come from fixed rules (docs/decisions/0005).")
    subject = f"DriveWise {vehicle_id} {kind} {day}: {title}"
    return subject[:100], "\n".join(lines)
