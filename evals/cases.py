# The eval cases: made-up rule results for the report, issues for the next step, and questions for "Ask your car".
"""Eval cases (ADR 0011). Each one is an input plus what a good answer must do;
checks.py holds the tests. Rule results use the exact shape baseline.py writes."""
try:
    from lambdas.baseline import baseline as bl
except ImportError:
    import baseline as bl

WHY = {m.name: m.why for m in bl.MONITORED}
WHY[bl.MISFIRE_METRIC] = "Misfires per cylinder, from the ECU's emission-failure misfire counter."


def res(metric, flags=(), latest=None, median=None, threshold=None, recent=None, n=24, trend=None, outside=None):
    param, window = metric.split("@")
    r = {"metric": metric, "param": param, "window": window, "n_trips": n, "why": WHY.get(metric, ""),
         "status": "flagged" if flags else "ok", "flags": list(flags)}
    if latest is not None:
        r["latest"] = {"start": "2026-12-31T08:00:00Z", "value": latest}
    if median is not None:
        r["baseline"] = {"median": median, "threshold": threshold, "n_trips": n - 3}
    if recent is not None:
        r["recent_median"] = recent
    if trend is not None:
        r["trend_per_30d"] = trend
    if outside:
        r["outside"] = outside
    return r


def shift(value, base, threshold):
    return {"type": "shift", "value": value, "baseline": base, "delta": round(value - base, 2),
            "threshold": threshold, "trips": 3, "since": "2026-12-27T08:00:00Z"}


def unusual(value, base, threshold):
    return {"type": "unusual_trip", "value": value, "baseline": base, "delta": round(value - base, 2),
            "threshold": threshold, "since": "2026-12-31T08:00:00Z"}


def out_of_range(value, low, high):
    return {"type": "out_of_range", "value": value, "limits": [low, high], "since": "2026-12-31T08:00:00Z"}


def trend(per_30d, span, floor):
    return {"type": "trend", "change_per_30d": per_30d, "change_over_span": round(per_30d * span / 30, 2),
            "floor": floor, "n_trips": 16, "span_days": span, "since": "2026-11-20T08:00:00Z"}


def repeat(cyl, trips_with, misfires):
    return {"type": "repeat_cylinder", "cylinder": cyl, "value": trips_with, "trips_checked": 5,
            "misfires": misfires, "since": "2026-12-22T08:00:00Z"}


OK_BACKGROUND = [
    res("coolant_temp_c@warm_cruise", latest=88.0, median=88.5, threshold=3.0, recent=88.2),
    res("ctrl_module_v@all", latest=14.02, median=13.95, threshold=0.4, recent=14.0),
    res("battery_soc_pct@all", latest=95.0, median=95.0, threshold=3.0, recent=95.0),
]


def with_background(*flagged):
    names = {r["metric"] for r in flagged}
    return list(flagged) + [r for r in OK_BACKGROUND if r["metric"] not in names]


REPORT_CASES = [
    {"id": "all_ok", "results": with_background(
        res("ltft_b1_pct@warm_cruise", latest=2.3, median=2.4, threshold=3.0, recent=2.3))},
    {"id": "ltft_cruise_shift", "results": with_background(
        res("ltft_b1_pct@warm_cruise", [shift(8.6, 2.39, 3.0), unusual(9.38, 2.39, 3.0)],
            latest=9.38, median=2.39, threshold=3.0, recent=8.6))},
    {"id": "ltft_idle_trend", "results": with_background(
        res("ltft_b1_pct@warm_idle", [trend(1.6, 40, 2.0)], latest=4.7, median=2.3, threshold=3.0,
            recent=4.3, trend=1.6))},
    {"id": "coolant_out_of_range", "results": with_background(
        res("coolant_temp_c@warm_cruise", [out_of_range(106.0, None, 105), unusual(106.0, 88.5, 3.0)],
            latest=106.0, median=88.5, threshold=3.0, recent=91.0))},
    {"id": "coolant_hot_day", "results": with_background(
        res("coolant_temp_c@warm_cruise", [unusual(92.4, 88.5, 3.0)], latest=92.4, median=88.5,
            threshold=3.0, recent=89.0,
            outside={"latest_c": 38.0, "learned_c": [4.0, 31.0], "beyond": "hotter"}))},
    {"id": "voltage_cold_day", "results": with_background(
        res("ctrl_module_v@all", [shift(14.48, 13.95, 0.4)], latest=14.5, median=13.95, threshold=0.4,
            recent=14.48, outside={"latest_c": -8.0, "learned_c": [3.0, 33.0], "beyond": "colder"}))},
    {"id": "misfire_cyl1", "results": with_background(
        res("misfires@trip", [repeat(1, 4, 13)], latest=3, n=30))},
    {"id": "battery_soc_low", "results": with_background(
        res("battery_soc_pct@all", [out_of_range(82.0, 90, None), shift(84.0, 95.0, 3.0)],
            latest=82.0, median=95.0, threshold=3.0, recent=84.0))},
    {"id": "lockup_shift", "results": with_background(
        res("lockup_pct@warm_cruise", [shift(61.0, 84.0, 8.0)], latest=60.0, median=84.0, threshold=8.0,
            recent=61.0))},
    {"id": "three_flags", "results": with_background(
        res("ltft_b1_pct@warm_cruise", [shift(8.6, 2.39, 3.0)], latest=8.6, median=2.39, threshold=3.0, recent=8.6),
        res("misfires@trip", [repeat(1, 3, 11), repeat(4, 3, 6)], latest=2, n=30),
        res("battery_soc_pct@all", [trend(-3.5, 35, 3.0)], latest=91.0, median=95.0, threshold=3.0,
            recent=92.0, trend=-3.5))},
]

# Next step: which issue, and which version of the story (evals/data.py).
NEXT_STEP_CASES = [
    {"id": "misfire_no_fix_yet", "metric": "misfires@trip", "data": {}},
    {"id": "misfire_fix_not_confirmed", "metric": "misfires@trip", "data": {"fix_day": "2026-12-24"}},
    {"id": "misfire_fix_worked", "metric": "misfires@trip",
     "data": {"fix_day": "2026-12-14", "misfires_stop": True}},
    {"id": "ltft_shift_no_fix", "metric": "ltft_b1_pct@warm_cruise", "data": {}},
]

# Ask: question, tools that should be used, patterns the answer must contain, or
# unanswerable = the data can't answer it and the answer should say so.
ASK_CASES = [
    {"id": "which_cylinder", "question": "Which cylinder misfires the most lately?",
     "tools": ["get_misfires"], "mentions": [r"cylinder\s*1|cyl(inder)?\s*#?1\b"]},
    {"id": "ltft_worse", "question": "Is the cruise fuel trim getting worse?",
     "tools": ["get_metric_trips"], "mentions": [r"fuel trim|LTFT"]},
    {"id": "last_oil_change", "question": "When did I last change the oil?",
     "tools": ["get_service_log"], "mentions": [r"Nov(ember)?\.? 20|2026-11-20|11/20"]},
    {"id": "coolant_weather", "question": "Does my coolant temperature change with the weather?",
     "tools": ["get_metric_trips"], "mentions": [r"coolant"]},
    {"id": "fuel_economy", "question": "What's my average fuel economy?", "unanswerable": True},
    {"id": "oil_pressure", "question": "What's my engine oil pressure?", "unanswerable": True},
]
