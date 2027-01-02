# Claude on the stats page: the "next step" on an issue page. It only reads stored data.
"""AI features of the stats page (ADR 0011). Upload link only, on demand.

Same split as the reports: the rules decide what is wrong; Claude explains.

  next_step()  One call. Gets the evidence an issue page already shows (flags,
               misfire conditions, fix attempts and how verification went,
               the temperature note) and writes the next diagnostic step. The
               result is stored with a fingerprint of that evidence, so the
               page can tell when it was written before the latest evidence.

The monthly tuning review (ADR 0012) is in tuning.py and uses create() and
AIError from here. Pure except for the client passed in, so tests use a fake client.
"""
import hashlib
import json

try:
    import stats as st
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st

MODEL = "claude-opus-5-5"   # same model as the reports; overridden by MODEL_ID in the Lambda
DAILY_LIMIT = 10            # next-step suggestions + on-demand tuning reviews per vehicle per day


class AIError(Exception):
    """Something the page can show in one line ("the model was unavailable")."""


def provider_extras():
    """Server-side refusal fallback, as in the report Lambda."""
    return {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


# --- next step on an issue page ---

NEXT_STEP_SYSTEM = """You help the owner of a petrol car work through one problem that fixed rules \
flagged. The owner is mechanically literate and does basic work on the car.

You get the evidence as JSON: what the rules flagged, since when, the conditions, any fix attempts \
the owner logged and how the trips after each one went (verification), and notes about outside \
temperature. Write the single next diagnostic step.
- Start from the latest evidence. If a fix attempt was verified, say the problem looks solved and \
what to watch. If it was not confirmed, say what that result rules out or points to, then the next check.
- One step, cheapest and simplest first. Say how to do it, and what each possible result would mean.
- Use only numbers that are in the evidence. Never say a part has failed; say what the evidence points to.
- No part numbers, service bulletins or recall claims.
- Plain text, at most about 120 words, no headings or bullet symbols."""


def evidence(issue, trips, summaries, base_items, report, notes, now):
    """What the issue page shows, as a dict for the model (and its fingerprint)."""
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    committed = [t for t in trips if int(t.get("summary_version", 1)) == version]
    base_by_metric = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}
    base = base_by_metric.get(issue["metric"]) or {}
    checks = st.issue_checks(issue, trips, summaries, base_by_metric, version)
    v = st.verification(issue, notes, checks)
    out = {
        "issue": st.issue_title(issue),
        "metric": issue["metric"],
        "status": issue.get("status"),
        "evidence_since": issue["since"][:10],
        "flag_types_seen": list(issue.get("flag_types", [])),
        "latest_flags": [{k: _plain(x) for k, x in f.items() if k != "since"} for f in issue.get("flags", [])],
        "what_the_metric_is": (st.METRICS.get(issue["metric"]).why if st.METRICS.get(issue["metric"]) else ""),
        "fix_attempts": [{"date": n["date"], "note": n["text"]} for n in st.fix_notes(issue, notes)],
        "verification": st.verification_text(issue, v) if v else "no fix attempt logged yet",
        "outside_temperature": st.rp_outside_note(base) or None,
    }
    if issue["metric"] == st.MISFIRES.name:
        cyl = (st.issue_cylinders(issue) or [1])[0]
        since = st._parse(issue["since"])
        span = (since, st._parse(issue["closed"]) if issue.get("closed") else now)
        table, total, said = st.misfire_breakdown(st._events_for(committed, cyl, *span))
        recent = sorted((t for t in committed if st._cyl_counts(t)), key=lambda t: t["start"])[-10:]
        out["misfires"] = {
            "cylinder": cyl,
            "events_since_start": total,
            "clear_patterns": said,
            "by_condition": {dim: dict(rows) for dim, rows in table.items()},
            "last_10_trips_by_cylinder": [{"date": t["start"][:10], "counts": st._cyl_counts(t)} for t in recent],
        }
    else:
        b = base.get("baseline") or {}
        out["normal"] = {"median": _plain(b.get("median")), "plus_minus": _plain(b.get("threshold"))} if b else None
        out["recent_3_trip_median"] = _plain(base.get("recent_median"))
    r = ((report or {}).get("report") or {})
    f = next((f for f in r.get("findings", []) if f.get("metric") == issue["metric"]), None)
    if f:
        out["latest_report_explanation"] = f.get("explanation", "")
    return out


def fingerprint(ev):
    """Changes when the evidence a suggestion was based on changes (new flag, fix result, close)."""
    key = {k: ev.get(k) for k in ("status", "flag_types_seen", "latest_flags", "fix_attempts", "verification")}
    return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:16]


def next_step(client, ev, model=MODEL):
    resp = create(client, model=model, max_tokens=4000, system=NEXT_STEP_SYSTEM,
                  messages=[{"role": "user", "content": "Evidence for this issue:\n\n"
                             + json.dumps(ev, indent=1, default=str)}])
    if resp.stop_reason != "end_turn":
        raise AIError(f"the model stopped early ({resp.stop_reason})")
    return _text(resp), getattr(resp, "model", model)


# --- helpers ---

def create(client, output_config=None, **kw):
    """One model call at medium effort (plus any output_config, e.g. a JSON schema)."""
    import anthropic
    try:
        return client.beta.messages.create(output_config={"effort": "medium", **(output_config or {})},
                                           **provider_extras(), **kw)
    except anthropic.APIStatusError as e:
        print(json.dumps({"ai_error": f"HTTP {e.status_code}"}))
        raise AIError("the model was unavailable, try again in a minute") from e
    except anthropic.APIConnectionError as e:
        print(json.dumps({"ai_error": "connection"}))
        raise AIError("the model couldn't be reached") from e


def _text(resp):
    text = "\n\n".join(b.text for b in resp.content if b.type == "text").strip()
    if not text:
        raise AIError("the model returned no text")
    return text


def _plain(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return x
