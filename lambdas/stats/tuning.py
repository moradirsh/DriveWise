# The monthly tuning review: code gathers how each rule has behaved, Claude proposes setting changes, and code replays the history to test each one.
"""Tuning review (ADR 0012). Rules detect, AI explains, the owner decides.

  facts()     Per tunable metric, computed here from stored data: the current
              setting and its bounds, the normal range and what sets it (the
              floor or the spread), how often the rules flagged when replayed
              trip by trip over the whole history, how many flags lasted one
              trip (likely noise), past issues and how they ended, and how
              strongly the metric follows the outside temperature. Plus driving
              by month and the service log, for insights.
  review()    One Claude call with a JSON schema. Up to 3 proposals (metric,
              setting, value, reason) and up to 3 insights, or none.
  validate()  Drops proposals for unknown metrics or settings, values outside
              baseline.tunable() bounds, or no real change.
  backtest()  Replays the rules over the history with the proposed value and
              compares with today's: trips flagged, one-trip flags, and whether
              every past issue would still have been caught.

Nothing here changes a setting. The owner accepts or dismisses each proposal
on the Tuning page; accepted values go to config/vehicle_id=<id>/tuning.json,
which the nightly baseline reads.
"""
import json
import uuid
from collections import Counter
from statistics import correlation, linear_regression, median, pstdev

try:
    import ai
    import stats as st
except ImportError:  # running from repo root (tests)
    from lambdas.stats import ai
    from lambdas.stats import stats as st

bl = st.bl
MIN_TRIPS = 15          # fewer trips than this: no review, nothing to learn from yet
MAX_PROPOSALS = 3
MAX_INSIGHTS = 3
SETTING_NAMES = {"floor": "smallest change worth flagging", "min_trips": "trips out of 5 with a misfire"}


# --- replaying the rules ---

def replay(points, metric):
    """[(trip start, sorted flag types)]: what the rules would have said after each
    trip, oldest first (as if the nightly run had happened after every trip)."""
    return [(points[i - 1][0], sorted({f["type"] for f in bl.evaluate(metric, points[:i])["flags"]}))
            for i in range(1, len(points) + 1)]


def replay_misfires(trips, version, min_trips):
    logged = sorted((t for t in trips if int(t.get("summary_version", 1)) == version
                     and (t.get("misfires") or {}).get("emission_cyl")), key=lambda t: t["start"])
    return [(logged[i - 1]["start"],
             sorted({f["type"] for f in bl.evaluate_misfires(logged[:i], version, min_trips)["flags"]}))
            for i in range(1, len(logged) + 1)]


def replay_summary(rep):
    flagged = {i for i, (_, f) in enumerate(rep) if f}
    # flagged after one trip and fine again after the next: most likely noise
    one_trip = [i for i in flagged if i - 1 not in flagged and i + 1 not in flagged and i + 1 < len(rep)]
    return {"trips_judged": len(rep), "trips_flagged": len(flagged),
            "by_flag_type": dict(Counter(t for _, f in rep for t in f)),
            "one_trip_flags": len(one_trip),
            "one_trip_flag_dates": [rep[i][0][:10] for i in sorted(one_trip)][-5:]}


def _caught(rep, issue, now_iso):
    end = issue.get("closed") or now_iso
    return any(f for t, f in rep if issue["since"] <= t <= end)


def _metric(name):
    return next(m for m in bl.MONITORED if m.name == name)


def _replay_for(metric_name, trips, summaries, version, tuning):
    metrics, min_trips = bl.apply_tuning(bl.clean_tuning(tuning))
    if metric_name == bl.MISFIRE_METRIC:
        return replay_misfires(trips, version, min_trips)
    m = next(x for x in metrics if x.name == metric_name)
    return replay(bl.trip_points(trips, summaries, m, version), m)


# --- facts for the model ---

def _num(x):
    try:
        return round(float(x), 3)
    except (TypeError, ValueError):
        return None


def _issue_facts(issues, notes, metric):
    out = []
    for i in sorted((i for i in issues if i.get("metric") == metric), key=lambda i: i["opened"]):
        fixes = st.fix_notes(i, notes)
        out.append({"evidence_since": i["since"][:10], "closed": (i.get("closed") or "")[:10] or None,
                    "flag_types": list(i.get("flag_types", [])),
                    "outcome": "open" if i.get("status") == "open" else "resolved after a fix" if fixes
                    else "cleared on its own", "fix_attempts": [n["text"] for n in fixes]})
    return out


def facts(trips, summaries, base_items, issues, notes, tuning, now):
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    committed = sorted((t for t in trips if int(t.get("summary_version", 1)) == version), key=lambda t: t["start"])
    tuning = bl.clean_tuning(tuning)
    base = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}
    units = st._units(summaries)
    ambient = dict(bl.trip_points(trips, summaries, bl.AMBIENT, version))
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    metrics = []
    for name, settings in bl.tunable().items():
        entry = {"metric": name, "title": st.TITLES.get(name, name),
                 "what_it_is": bl.MISFIRE_WHY if name == bl.MISFIRE_METRIC else _metric(name).why,
                 "settings": {s: {"current": tuning.get(name, {}).get(s, d), "default": d, "allowed": [lo, hi],
                                  "meaning": SETTING_NAMES[s]} for s, (d, lo, hi) in settings.items()},
                 "past_issues": _issue_facts(issues, notes, name)}
        rep = _replay_for(name, trips, summaries, version, tuning)
        entry["replayed_rules"] = replay_summary(rep)
        if name != bl.MISFIRE_METRIC:
            m = _metric(name)
            points = bl.trip_points(trips, summaries, m, version)
            entry["unit"] = units.get(m.param, "")
            entry["trips"] = len(points)
            b = (base.get(name) or {}).get("baseline")
            if b:
                floor = entry["settings"]["floor"]["current"]
                entry["normal"] = {"median": _num(b["median"]), "spread": _num(b.get("spread")),
                                   "threshold": _num(b["threshold"]),
                                   "threshold_set_by": "floor" if floor >= bl.K * float(b.get("spread") or 0)
                                   else f"spread ({bl.K:g} x spread)"}
            pairs = [(ambient[t], v) for t, v in points if t in ambient]
            if len(pairs) >= 10 and pstdev(x for x, _ in pairs) > 0 and pstdev(y for _, y in pairs) > 0:
                xs, ys = [x for x, _ in pairs], [y for _, y in pairs]
                entry["outside_temp"] = {"correlation": round(correlation(xs, ys), 2),
                                         "change_per_10c": round(linear_regression(xs, ys).slope * 10, 3),
                                         "outside_range_c": [round(min(xs), 1), round(max(xs), 1)]}
        else:
            counts = [[int(c) for c in t["misfires"]["emission_cyl"]] for t in committed
                      if (t.get("misfires") or {}).get("emission_cyl")]
            entry["trips"] = len(counts)
            entry["misfires_by_cylinder"] = [sum(c[i] for c in counts if i < len(c)) for i in range(4)]
            entry["trips_with_misfires_by_cylinder"] = [sum(1 for c in counts if i < len(c) and c[i]) for i in range(4)]
        metrics.append(entry)
    months = {}
    for t in committed:
        months.setdefault(t["start"][:7], []).append(t)
    driving = []
    for month, ts in sorted(months.items()):
        warm = [float(t["warmup"]["warm_min"]) for t in ts if (t.get("warmup") or {}).get("warm_min") is not None]
        outside = [ambient[t["start"]] for t in ts if t["start"] in ambient]
        driving.append({"month": month, "trips": len(ts),
                        "km": round(sum(float((t.get("driving") or {}).get("distance_km") or 0) for t in ts)),
                        "median_warm_up_min": round(median(warm), 1) if warm else None,
                        "median_outside_c": round(median(outside), 1) if outside else None})
    return {"today": now_iso[:10], "trips": len(committed),
            "first_trip": committed[0]["start"][:10] if committed else None,
            "rules": {"normal": f"median of up to {bl.REFERENCE_MAX} earlier trips",
                      "threshold": f"max({bl.K:g} x robust spread, floor)",
                      "shift": f"median of the last {bl.RECENT_TRIPS} trips beyond the threshold",
                      "trend": f"slope over {bl.TREND_DAYS} days moved at least the floor",
                      "misfires": f"same cylinder on at least min_trips of the last {bl.MISFIRE_RECENT} trips"},
            "metrics": metrics, "driving_by_month": driving,
            "service_log": [{"date": n["date"], "note": n["text"]} for n in sorted(notes, key=lambda n: n["date"])]}


# --- the model call ---

REVIEW_SYSTEM = """You review how a car's fixed health rules have behaved and propose setting changes \
for the owner to accept or reject. The owner is mechanically literate.

You get JSON facts computed from the car's stored trips: per metric, the current setting and its \
allowed range, the normal range and whether the floor or the spread sets its threshold, what the rules \
would have flagged when replayed trip by trip (one_trip_flags = flagged after one trip and fine after \
the next, most likely noise), past issues and how they ended, and how strongly the metric follows the \
outside temperature. Plus driving by month and the service log.

Proposals:
- Propose a change only when the facts clearly support it, for example repeated one-trip flags that \
cleared on their own, or a floor far below what the sensor can resolve. No change is a good answer; \
with few trips or few flags, say there isn't enough evidence yet.
- Never loosen a metric in a way that would hide an issue that was resolved after a fix or is still \
open: those were real. Prefer the smallest change that solves the problem.
- Use only allowed settings and values inside the allowed range. Fixed safety limits can't change.
- The reason: what happened, with the numbers from the facts, and what the change would do.

Insights: up to 3 short observations from the facts that the rules don't judge (for example warm-up \
time changing with the season, or a metric following the weather). Numbers only from the facts. An \
insight is information, never a fault or a repair recommendation.

summary: one or two plain sentences on how the rules have behaved overall."""


def review_schema():
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "proposals": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string", "enum": sorted(bl.tunable())},
                    "setting": {"type": "string", "enum": sorted(SETTING_NAMES)},
                    "proposed": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["metric", "setting", "proposed", "reason"],
                "additionalProperties": False}},
            "insights": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "proposals", "insights"],
        "additionalProperties": False,
    }


def review(client, f, model=ai.MODEL):
    """(parsed review, model). Raises ai.AIError for anything unusable."""
    resp = ai.create(client, model=model, max_tokens=8000, system=REVIEW_SYSTEM,
                     output_config={"format": {"type": "json_schema", "schema": review_schema()}},
                     messages=[{"role": "user", "content": "Facts for this car:\n\n" + json.dumps(f, indent=1)}])
    if resp.stop_reason != "end_turn":
        raise ai.AIError(f"the model stopped early ({resp.stop_reason})")
    try:
        return json.loads(ai._text(resp)), getattr(resp, "model", model)
    except json.JSONDecodeError as e:
        raise ai.AIError("the model's answer couldn't be read") from e


def validate(raw, tuning):
    """(proposals, rejected). A proposal must be a known setting, inside the bounds,
    and an actual change; at most MAX_PROPOSALS, one per metric and setting."""
    tuning = bl.clean_tuning(tuning)
    allowed, kept, rejected, seen = bl.tunable(), [], [], set()
    for p in raw.get("proposals") or []:
        metric, setting = p.get("metric"), p.get("setting")
        value = bl.clean_setting(metric, setting, p.get("proposed"))
        current = tuning.get(metric, {}).get(setting, allowed.get(metric, {}).get(setting, (None,))[0])
        why = ("not a setting that can be tuned" if setting not in allowed.get(metric, {})
               else "outside the allowed range" if value is None
               else "no change" if abs(value - float(current)) < 1e-9
               else "duplicate" if (metric, setting) in seen
               else "too many proposals" if len(kept) >= MAX_PROPOSALS else None)
        if why:
            rejected.append({**p, "rejected": why})
            continue
        seen.add((metric, setting))
        kept.append({"id": uuid.uuid4().hex[:8], "metric": metric, "setting": setting, "current": current,
                     "proposed": value, "reason": str(p.get("reason", "")), "status": "pending"})
    return kept, rejected


def backtest(trips, summaries, issues, notes, tuning, metric, setting, value, now):
    """Today's setting vs the proposed one, replayed over the whole history."""
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    tuning = bl.clean_tuning(tuning)
    proposed = {**tuning, metric: {**tuning.get(metric, {}), setting: value}}
    rep_now = _replay_for(metric, trips, summaries, version, tuning)
    rep_new = _replay_for(metric, trips, summaries, version, proposed)
    mine = sorted((i for i in issues if i.get("metric") == metric), key=lambda i: i["opened"])
    past = []
    for i in mine:
        real = i.get("status") == "open" or bool(st.fix_notes(i, notes))
        past.append({"since": i["since"][:10], "real": real,
                     "caught_now": _caught(rep_now, i, now_iso), "caught_proposed": _caught(rep_new, i, now_iso)})
    return {"current": replay_summary(rep_now), "proposed": replay_summary(rep_new), "issues": past,
            "would_miss_real": [p["since"] for p in past if p["real"] and p["caught_now"] and not p["caught_proposed"]]}


def backtest_text(b):
    """One or two plain sentences for the page."""
    c, p = b["current"], b["proposed"]
    text = (f"Replayed over {c['trips_judged']} trips: flagged after {c['trips_flagged']} now, "
            f"{p['trips_flagged']} with this change (one-trip flags {c['one_trip_flags']} → {p['one_trip_flags']}).")
    caught = [i for i in b["issues"] if i["caught_now"]]
    if caught:
        kept = sum(1 for i in caught if i["caught_proposed"])
        text += f" Past issues still caught: {kept} of {len(caught)}."
    if b["would_miss_real"]:
        text += (" Warning: it would have missed the issue from " + ", ".join(b["would_miss_real"])
                 + ", which was open or needed a fix.")
    return text


def run(client, trips, summaries, base_items, issues, notes, tuning, now, model=ai.MODEL):
    """The whole review, ready to store. Raises ai.AIError on model problems."""
    f = facts(trips, summaries, base_items, issues, notes, tuning, now)
    raw, used_model = review(client, f, model)
    proposals, rejected = validate(raw, tuning)
    for p in proposals:
        b = backtest(trips, summaries, issues, notes, tuning, p["metric"], p["setting"], p["proposed"], now)
        p["backtest"], p["backtest_text"] = b, backtest_text(b)
    return {"created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "model": used_model, "trips": f["trips"],
            "summary": str(raw.get("summary", "")), "insights": [str(i) for i in raw.get("insights") or []][:MAX_INSIGHTS],
            "proposals": proposals, "rejected": rejected}
