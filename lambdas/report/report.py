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

# Severity per flag type, worst first. Fixed limits broken = get it checked;
# a sustained change = keep an eye on it; one odd trip = just information.
SEVERITY = {"out_of_range": "get_it_checked", "shift": "keep_an_eye",
            "trend": "keep_an_eye", "unusual_trip": "info", "repeat_cylinder": "keep_an_eye"}
SEVERITY_ORDER = ["get_it_checked", "keep_an_eye", "info", "all_good"]

REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string",
                     "description": "One sentence a non-mechanic understands."},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string",
                               "description": "Exactly one of the flagged metric names given."},
                    "explanation": {"type": "string"},
                    "likely_causes": {"type": "array", "items": {"type": "string"}},
                    "next_check": {"type": "string"},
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

SYSTEM_PROMPT = """You write short vehicle health reports for the owner of an OBD-II gasoline car, \
who is not a mechanic.

Deterministic rules have already analysed the car's trip data and decided what is flagged. Your job \
is only to explain those results in plain English:
- Write one finding for each flagged metric you are given, using its exact metric name, and no others. \
Do not raise new problems, and do not second-guess whether a flag is real.
- Say what was measured, how it compares with this car's own normal, and what that usually means. \
Use the numbers and units given.
- List likely causes from most to least common, and suggest the cheapest sensible next check first \
(for example "inspect the intake hoses for cracks" before "replace the O2 sensor").
- Be calibrated: these are early warnings from trend data, not a diagnosis. Never say a part has \
failed. If a flag is out_of_range, say plainly that it is worth having checked.
- The headline is one sentence that sums up all findings. If nothing is flagged, say the car looks \
normal against its own history.
- In data_notes, mention metrics that do not have enough trips yet, briefly; otherwise leave it empty."""

FLAG_MEANINGS = {
    "out_of_range": "the latest trip is outside a fixed healthy range",
    "unusual_trip": "the latest trip differs from this car's normal (could be a one-off)",
    "shift": "at least 2 of the last 3 trips moved away from this car's normal",
    "trend": "a slow, steady drift over the last weeks",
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


def _rule_finding(r):
    parts = []
    for f in r["flags"]:
        parts.append(f"{f['type']}: {FLAG_MEANINGS.get(f['type'], '')}"
                     + (f" (value {_num(f.get('value'))}, normal {_num(f.get('baseline'))})"
                        if f.get("baseline") is not None else f" (value {_num(f.get('value'))})"))
    return {"metric": r["metric"], "explanation": "; ".join(parts),
            "likely_causes": [], "next_check": "See the metric's description in ADR 0005."}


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
        lines += [f"  Next check: {f['next_check']}", ""]
    if report.get("data_notes"):
        lines += ["Data notes: " + report["data_notes"], ""]
    if stats_link:
        lines += ["Charts for every metric: " + stats_link, ""]
    lines.append("Flags come from fixed rules (docs/decisions/0005).")
    subject = f"DriveWise {vehicle_id} {kind} {day}: {title}"
    return subject[:100], "\n".join(lines)
