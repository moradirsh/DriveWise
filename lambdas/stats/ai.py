# Claude on the stats page: the "next step" on an issue page and "Ask your car". Both only read stored data.
"""AI features of the stats page (ADR 0011). Upload link only, on demand.

Same split as the reports: the rules decide what is wrong; Claude explains.

  next_step()  One call. Gets the evidence an issue page already shows (flags,
               misfire conditions, fix attempts and how verification went,
               the temperature note) and writes the next diagnostic step. The
               result is stored with a fingerprint of that evidence, so the
               page can tell when it was written before the latest evidence.
  ask()        A small tool loop. Claude answers a question about the car by
               calling read-only tools over the data the page already loaded
               (ASK_TOOLS). It never sees raw CSVs and can't change anything.

Both return (text, model) or raise AIError with a short reason for the page.
Pure except for the client passed in, so tests use a fake client.
"""
import hashlib
import json
from datetime import timedelta

try:
    import stats as st
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st

MODEL = "claude-opus-5-5"   # same model as the reports; overridden by MODEL_ID in the Lambda
MAX_ASK_TURNS = 6           # tool rounds per question: enough for 2-3 lookups and an answer
MAX_ROWS = 120              # rows a tool returns: keeps one question to a few cents
DAILY_LIMIT = 10            # questions + next-step suggestions per vehicle per day (handler enforces)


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
    resp = _create(client, model=model, max_tokens=4000, system=NEXT_STEP_SYSTEM,
                   messages=[{"role": "user", "content": "Evidence for this issue:\n\n"
                              + json.dumps(ev, indent=1, default=str)}])
    if resp.stop_reason != "end_turn":
        raise AIError(f"the model stopped early ({resp.stop_reason})")
    return _text(resp), getattr(resp, "model", model)


# --- Ask your car ---

ASK_SYSTEM = """You answer questions about one car, a {car}, for its owner, using DriveWise data: \
per-trip sensor summaries from OBD-II recordings, the results of fixed health rules, issues, and \
the owner's service log. Today is {today}.
- Use the tools to look things up. Answer only from what they return; if the data can't answer \
the question, say so plainly and say what would be needed.
- Quote the numbers you used, with units and dates. Keep it short: a direct answer first, then the \
supporting numbers. Plain text, no headings or tables.
- Rules decide what is flagged. Don't declare something a fault that the rules haven't flagged; you \
may point out a pattern and say it's worth watching.
- Never say a part has failed. No part numbers, bulletins or recalls."""

_METRIC_NAMES = sorted({*st.METRICS, *(m.name for m in st.CONTEXT)})
_DAYS = {"type": "integer", "description": "How many days back from today (1-400)."}

ASK_TOOLS = [
    {"name": "list_metrics", "strict": True,
     "description": "Every metric DriveWise tracks: name, title, unit, tonight's rule status and normal range. "
                    "Call this first if unsure which metric a question is about.",
     "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
    {"name": "get_metric_trips", "strict": True,
     "description": "One value per trip for a metric (the trip's median in that driving condition), oldest "
                    "first, with the outside temperature and average speed of each trip, plus the normal range.",
     "input_schema": {"type": "object", "properties": {
         "metric": {"type": "string", "enum": _METRIC_NAMES}, "days": _DAYS},
         "required": ["metric", "days"], "additionalProperties": False}},
    {"name": "get_misfires", "strict": True,
     "description": "Misfires per trip by cylinder, and the conditions of each misfire (engine temperature, "
                    "driving state, RPM, load, gear, minutes since start) summarised.",
     "input_schema": {"type": "object", "properties": {"days": _DAYS},
                      "required": ["days"], "additionalProperties": False}},
    {"name": "get_issues", "strict": True,
     "description": "Every issue (open and closed) with dates, what flagged it, fix attempts and how the "
                    "verification of the latest fix is going.",
     "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
    {"name": "get_service_log", "strict": True,
     "description": "The owner's service log notes, oldest first.",
     "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False}},
    {"name": "get_driving", "strict": True,
     "description": "Per trip: distance, duration, average moving speed, top speed, warm-up minutes on cold "
                    "starts, minutes of hard use while cold, and typical upshift RPM.",
     "input_schema": {"type": "object", "properties": {"days": _DAYS},
                      "required": ["days"], "additionalProperties": False}},
]


class CarData:
    """The page's already-loaded items, with the read-only lookups the tools run."""

    def __init__(self, trips, summaries, base_items, issues, notes, now):
        self.trips, self.summaries, self.base_items = trips, summaries, base_items
        self.issues, self.notes, self.now = issues, notes, now
        self.version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
        self.committed = sorted((t for t in trips if int(t.get("summary_version", 1)) == self.version),
                                key=lambda t: t["start"])
        self.base = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}
        self.units = st._units(summaries)
        self.ctx = st.trip_context(self.committed, summaries, self.version)

    def _since(self, days):
        return self.now - timedelta(days=max(1, min(int(days), 400)))

    def run(self, name, args):
        if name == "list_metrics":
            return self.list_metrics()
        if name == "get_metric_trips":
            return self.metric_trips(args["metric"], args["days"])
        if name == "get_misfires":
            return self.misfires(args["days"])
        if name == "get_issues":
            return self.issues_list()
        if name == "get_service_log":
            return [{"date": n["date"], "note": n["text"], "fix_attempt_for": n.get("fixes") or []}
                    for n in sorted(self.notes, key=lambda n: n["date"])]
        if name == "get_driving":
            return self.driving(args["days"])
        raise ValueError(f"unknown tool {name}")

    def list_metrics(self):
        out = []
        for name in _METRIC_NAMES:
            m = st.METRICS.get(name) or next(c for c in st.CONTEXT if c.name == name)
            b = self.base.get(name) or {}
            bb = b.get("baseline") or {}
            out.append({"metric": name, "title": st.TITLES.get(name, name), "unit": self.units.get(m.param, ""),
                        "judged": name in st.METRICS, "status": b.get("status", "context only"),
                        "normal": {"median": _plain(bb["median"]), "plus_minus": _plain(bb["threshold"])} if bb else None})
        return out

    def metric_trips(self, metric, days):
        if metric == st.MISFIRES.name:
            return self.misfires(days)
        m = st.METRICS.get(metric) or next((c for c in st.CONTEXT if c.name == metric), None)
        if m is None:
            raise ValueError(f"unknown metric {metric}")
        since = self._since(days)
        rows = []
        for t, v in st.bl.trip_points(self.trips, self.summaries, m, self.version):
            when = st._parse(t)
            if when >= since:
                o, kph = self.ctx.get(when, (None, None))
                rows.append({"start": t, "value": round(v, 2), "outside_c": _r(o), "avg_kph": _r(kph)})
        bb = (self.base.get(metric) or {}).get("baseline") or {}
        return {"metric": metric, "unit": self.units.get(m.param, ""), "trips": rows[-MAX_ROWS:],
                "trips_total": len(rows),
                "normal": {"median": _plain(bb["median"]), "plus_minus": _plain(bb["threshold"])} if bb else None,
                "status": (self.base.get(metric) or {}).get("status", "context only")}

    def misfires(self, days):
        since = self._since(days)
        picked = [t for t in self.committed if st._cyl_counts(t) and st._parse(t["start"]) >= since]
        events = [e for t in picked for e in (t.get("misfires") or {}).get("events", [])]
        out = {"trips": [{"start": t["start"], "by_cylinder_1_to_4": st._cyl_counts(t)} for t in picked][-MAX_ROWS:],
               "trips_total": len(picked), "rule_status": (self.base.get(st.MISFIRES.name) or {}).get("status")}
        for cyl in sorted({int(e["cyl"]) for e in events}):
            table, total, said = st.misfire_breakdown([e for e in events if int(e["cyl"]) == cyl])
            out[f"cylinder_{cyl}_conditions"] = {"misfires": total, "clear_patterns": said,
                                                 "by_condition": {d: dict(r) for d, r in table.items()}}
        return out

    def issues_list(self):
        out = []
        for i in sorted(self.issues, key=lambda i: i["opened"]):
            v = st.verification(i, self.notes, st.issue_checks(i, self.trips, self.summaries, self.base, self.version))
            out.append({"issue": st.issue_title(i), "metric": i["metric"], "status": i.get("status"),
                        "evidence_since": i["since"][:10], "closed": (i.get("closed") or "")[:10] or None,
                        "flag_types": list(i.get("flag_types", [])),
                        "fix_attempts": [{"date": n["date"], "note": n["text"]} for n in st.fix_notes(i, self.notes)],
                        "verification": st.verification_text(i, v) if v else None})
        return out

    def driving(self, days):
        since = self._since(days)
        rows = []
        for t in self.committed:
            if st._parse(t["start"]) < since:
                continue
            d, w, g = t.get("driving") or {}, t.get("warmup") or {}, t.get("gears") or {}
            rows.append({"start": t["start"], "km": _r(d.get("distance_km")),
                         "minutes": _r(float(d["duration_s"]) / 60) if d.get("duration_s") is not None else None,
                         "avg_moving_kph": _r(d.get("avg_moving_kph")), "top_kph": _r(d.get("top_speed_kph")),
                         "warm_up_min": _r(w.get("warm_min")), "hard_use_cold_min": _r(w.get("cold_hard_min")),
                         "upshift_rpm": _r(g.get("upshift_rpm_median"))})
        return {"trips": rows[-MAX_ROWS:], "trips_total": len(rows)}


def ask(client, question, data, car="car", model=MODEL):
    """Answer one question with a manual tool loop (capped at MAX_ASK_TURNS rounds).
    Returns (answer, model, tools_used)."""
    system = ASK_SYSTEM.format(car=car, today=f"{data.now:%Y-%m-%d}")
    messages = [{"role": "user", "content": question}]
    used = []
    for _ in range(MAX_ASK_TURNS):
        resp = _create(client, model=model, max_tokens=8000, system=system, tools=ASK_TOOLS, messages=messages)
        if resp.stop_reason == "end_turn":
            return _text(resp), getattr(resp, "model", model), used
        if resp.stop_reason != "tool_use":  # refusal, max_tokens, schema failure: run no calls from it
            raise AIError(f"the model stopped early ({resp.stop_reason})")
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for block in (b for b in resp.content if b.type == "tool_use"):
            used.append(block.name)
            try:
                content, is_error = json.dumps(data.run(block.name, block.input), default=str), False
            except (KeyError, ValueError, TypeError) as e:
                content, is_error = f"Error: {e}", True
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": content,
                            **({"is_error": True} if is_error else {})})
        messages.append({"role": "user", "content": results})  # all results in one message
    raise AIError("it needed too many lookups; try a narrower question")


# --- helpers ---

def _create(client, **kw):
    import anthropic
    try:
        return client.beta.messages.create(output_config={"effort": "medium"}, **provider_extras(), **kw)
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


def _r(x):
    return None if x is None else round(float(x), 1)
