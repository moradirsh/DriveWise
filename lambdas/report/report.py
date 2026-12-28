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


def _rule_finding(r):
    return {"metric": r["metric"], "explanation": " ".join(_flag_sentence(f) for f in r["flags"]),
            "likely_causes": [], "next_check": "See what the metric means on the stats page (What is this?)."}


def _fallback_headline(results):
    n = len([r for r in results if r.get("flags")])
    return f"{n} metric(s) flagged by the rules." if n else "No metrics flagged; the car looks normal against its own history."


def fallback_report(results, reason):
    """Used when Claude is unavailable, refuses, or returns something unusable."""
    return {"headline": _fallback_headline(results),
            "findings": [_rule_finding(r) for r in results if r.get("flags")],
            "data_notes": f"Automatic explanation unavailable ({reason}); these are the raw rule results."}


def render_email(vehicle_id, report, level, kind, day, stats_link=None):
    title = {"get_it_checked": "worth getting checked", "keep_an_eye": "keep an eye on",
             "info": "one odd trip", "all_good": "all normal"}[level]
    lines = [report["headline"], ""]
    for f in report["findings"]:
        lines += [f"- {f['metric']}", f"  {f['explanation']}"]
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
                  "All issues and fixes: " + stats_link + "&p=issues", ""]
    lines.append("Flags come from fixed rules (docs/decisions/0005).")
    subject = f"DriveWise {vehicle_id} {kind} {day}: {title}"
    return subject[:100], "\n".join(lines)
