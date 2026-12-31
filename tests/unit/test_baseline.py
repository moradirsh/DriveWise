# Tests the baseline/drift rules on made-up trips: steady car, sudden shift, one odd trip, slow drift, bad data filtered out.
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from lambdas.baseline import baseline as b

LTFT = b.Metric("ltft_b1_pct", "warm_cruise", floor=3.0, low=-10, high=10)
RES = b.Metric("battery_resistance_mohm", "all", floor=1.0, direction="up")
T0 = datetime(2026, 9, 1, 12, tzinfo=timezone.utc)


def pts(values, every_days=1.0):
    return [((T0 + timedelta(days=i * every_days)).strftime("%Y-%m-%dT%H:%M:%SZ"), v)
            for i, v in enumerate(values)]


def noisy(n, center=5.0, seed=1):
    """LTFT-like: center +/- about one sensor step, quantized to 0.78."""
    rnd = random.Random(seed)
    return [round((center + rnd.gauss(0, 0.8)) / 0.78125) * 0.78125 for _ in range(n)]


def types(result):
    return {f["type"] for f in result["flags"]}


def test_no_data():
    assert b.evaluate(LTFT, [])["status"] == "no_data"


def test_too_few_trips_is_insufficient_data():
    r = b.evaluate(LTFT, pts([5.0] * (b.MIN_TRIPS + b.RECENT_TRIPS - 1)))
    assert r["status"] == "insufficient_data" and "baseline" not in r


def test_out_of_range_needs_no_baseline():
    r = b.evaluate(LTFT, pts([14.0]))
    assert r["status"] == "flagged" and types(r) == {"out_of_range"}


def test_steady_noisy_car_is_ok():
    r = b.evaluate(LTFT, pts(noisy(60)))
    assert r["status"] == "ok", r["flags"]
    assert abs(r["baseline"]["median"] - 5.0) < 1


def test_step_shift_in_recent_trips_is_flagged():
    r = b.evaluate(LTFT, pts(noisy(20) + [9.4, 9.4, 8.6]))
    assert "shift" in types(r)
    assert r["flags"][-1]["delta"] > 3


def test_single_odd_trip_is_unusual_but_not_a_shift():
    r = b.evaluate(LTFT, pts(noisy(20) + [5.0, 5.0, 9.4]))
    assert types(r) == {"unusual_trip"}


def test_floor_stops_tiny_changes_when_data_is_identical():
    # MAD = 0, so without the floor any change at all would be "3 sigma"
    r = b.evaluate(LTFT, pts([5.0] * 10 + [5.78] * 3))
    assert r["baseline"]["spread"] == 0
    assert r["status"] == "ok"


def test_slow_drift_is_caught_by_trend():
    # +4% over 60 days, too slow for the moving reference to show a shift
    values = [v + 4.0 * i / 60 for i, v in enumerate(noisy(61))]
    r = b.evaluate(LTFT, pts(values))
    assert "trend" in types(r)
    assert 1.5 < r["trend_per_30d"] < 2.5


def test_trend_needs_enough_history():
    values = [5.0 + i * 0.5 for i in range(20)]  # steep, but only 19 days
    r = b.evaluate(LTFT, pts(values))
    assert "trend_per_30d" not in r


def test_direction_up_ignores_improvement():
    falling = [8.0] * 10 + [5.0] * 3
    assert b.evaluate(RES, pts(falling))["status"] == "ok"
    rising = [8.0] * 10 + [10.0] * 3
    assert "shift" in types(b.evaluate(RES, pts(rising)))


def test_theil_sen_ignores_one_wild_point():
    xs = list(range(10))
    ys = [x * 1.0 for x in xs]
    ys[5] = 100
    assert b.theil_sen_slope(xs, ys) == 1.0


def _items(trip_id, start, median, count=100, version=2, param="ltft_b1_pct", commit=True):
    summ = {"trip_id": trip_id, "parameter": param, "summary_version": Decimal(version),
            "windows": {"warm_cruise": {"count": Decimal(count), "median": Decimal(str(median))}}}
    trip = {"trip_id": trip_id, "start": start, "summary_version": Decimal(version)}
    return ([trip] if commit else []), [summ]


def test_trip_points_filters_and_sorts():
    trips, sums = [], []
    for args in [("a", "2026-11-02T00:00:00Z", 6.0),
                 ("b", "2026-11-01T00:00:00Z", 5.0),
                 ("c", "2026-11-03T00:00:00Z", 9.0, 100, 2, "ltft_b1_pct", False),  # no TRIP item
                 ("d", "2026-11-04T00:00:00Z", 9.0, 10),                            # too few samples
                 ("e", "2026-11-05T00:00:00Z", 9.0, 100, 1),                        # old version
                 ("f", "2026-11-06T00:00:00Z", 9.0, 100, 2, "stft_b1_pct")]:        # other param
        t, s = _items(*args)
        trips += t
        sums += s
    assert b.trip_points(trips, sums, LTFT, version=2) == [
        ("2026-11-01T00:00:00Z", 5.0), ("2026-11-02T00:00:00Z", 6.0)]


def test_evaluate_vehicle_returns_every_metric():
    out = b.evaluate_vehicle([], [], version=2)
    assert [r["metric"] for r in out] == [m.name for m in b.MONITORED] + [b.MISFIRE_METRIC]
    assert all(r["status"] == "no_data" for r in out)


# --- rules version 2: limits-only metrics and the misfire rule ---
from datetime import datetime as _dt, timedelta as _td


def _iso(i):
    return (_dt(2026, 12, 1) + _td(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _metric(param):
    return next(m for m in b.MONITORED if m.param == param)


def test_limits_only_metrics_ignore_drift_and_check_the_limit():
    atf = _metric("atf_temp_c")
    warm_spell = [(_iso(i), 86.0) for i in range(10)] + [(_iso(10 + i), 100.0) for i in range(3)]
    r = b.evaluate(atf, warm_spell)  # +14 C would be a shift for a drift metric
    assert r["status"] == "ok" and "baseline" not in r
    assert b.evaluate(atf, warm_spell + [(_iso(20), 106.0)])["flags"][0]["type"] == "out_of_range"
    lock = _metric("lockup_pct")
    assert b.evaluate(lock, [(_iso(0), 100.0)])["status"] == "ok"
    assert b.evaluate(lock, [(_iso(0), 100.0), (_iso(1), 85.0)])["flags"][0]["type"] == "out_of_range"


def test_rpm_ratio_flags_a_rise_of_more_than_0_3_only():
    ratio = _metric("rpm_per_kph")
    base = [(_iso(i), 17.2 + 0.01 * (i % 3)) for i in range(10)]
    up = b.evaluate(ratio, base + [(_iso(10 + i), 17.6) for i in range(3)])
    assert "shift" in {f["type"] for f in up["flags"]}
    assert b.evaluate(ratio, base + [(_iso(10 + i), 17.4) for i in range(3)])["status"] == "ok"
    assert b.evaluate(ratio, base + [(_iso(10 + i), 16.6) for i in range(3)])["status"] == "ok"  # down isn't slip


def _mtrips(*cyl1, version=4):
    return [{"trip_id": f"t{i}", "start": _iso(i), "summary_version": version,
             "misfires": {"emission": n, "emission_cyl": [n, 0, 0, 1 if i == 0 else 0]}}
            for i, n in enumerate(cyl1)]


def test_repeat_cylinder_needs_3_of_the_last_5_trips():
    r = b.evaluate_misfires(_mtrips(0, 0, 4, 0, 5, 1, 2), version=4)  # last 5: 4,0,5,1,2
    assert r["status"] == "flagged"
    assert r["flags"] == [{"type": "repeat_cylinder", "cylinder": 1, "value": 4, "trips_checked": 5,
                           "misfires": 12, "since": _iso(2)}]  # first of the last 5 with a cyl 1 misfire
    assert b.evaluate_misfires(_mtrips(3, 0, 0, 2, 0, 0, 1), version=4)["status"] == "ok"  # 2 of last 5
    assert b.evaluate_misfires(_mtrips(1, 1), version=4)["status"] == "insufficient_data"
    assert b.evaluate_misfires(_mtrips(1, 1, 1), version=3)["status"] == "no_data"  # other summary version
    assert b.evaluate_misfires([{"trip_id": "x", "start": _iso(0), "summary_version": 4}], 4)["status"] == "no_data"


# Flag "since" and issues (update_issues).

def test_shift_since_is_first_recent_trip():
    p = pts(noisy(20) + [11.0, 11.0, 11.0])
    shift = next(f for f in b.evaluate(LTFT, p)["flags"] if f["type"] == "shift")
    assert shift["since"] == p[-3][0]


def _res(status, flags=(), metric="ltft_b1_pct@warm_cruise"):
    param, window = metric.split("@")
    return {"metric": metric, "param": param, "window": window, "status": status, "flags": list(flags)}


SHIFT = {"type": "shift", "since": "2026-12-14T08:00:00Z"}


def test_issue_opens_on_first_flag():
    [i] = b.update_issues([_res("flagged", [SHIFT]), _res("ok", metric="ctrl_module_v@all")], {},
                          "2026-12-20T11:00:00Z")
    assert i["status"] == "open" and i["opened"] == i["last_flagged"] == "2026-12-20T11:00:00Z"
    assert i["since"] == "2026-12-14T08:00:00Z" and i["flag_types"] == ["shift"]


def test_issue_keeps_earliest_since_and_collects_flag_types():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    later = {"type": "unusual_trip", "since": "2026-12-21T08:00:00Z"}
    [j] = b.update_issues([_res("flagged", [later])], {i["metric"]: i}, "2026-12-21T11:00:00Z")
    assert j["opened"] == "2026-12-20T11:00:00Z" and j["since"] == "2026-12-14T08:00:00Z"
    assert j["flag_types"] == ["shift", "unusual_trip"] and j["flags"] == [later]


def test_issue_closes_after_three_ok_nights_not_one():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    issues = {i["metric"]: i}
    for night, want in (("2026-12-21", "open"), ("2026-12-22", "open"), ("2026-12-23", "closed")):
        [i] = b.update_issues([_res("ok")], issues, f"{night}T11:00:00Z")
        assert i["status"] == want, night
        issues = {i["metric"]: i}
    assert i["closed"] == "2026-12-23T11:00:00Z" and i["ok_since"] == "2026-12-21T11:00:00Z"


def test_a_flag_while_closing_resets_the_ok_count():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    [i] = b.update_issues([_res("ok")], {i["metric"]: i}, "2026-12-21T11:00:00Z")
    [i] = b.update_issues([_res("flagged", [SHIFT])], {i["metric"]: i}, "2026-12-22T11:00:00Z")
    assert "ok_since" not in i
    [i] = b.update_issues([_res("ok")], {i["metric"]: i}, "2026-12-23T11:00:00Z")
    [i] = b.update_issues([_res("ok")], {i["metric"]: i}, "2026-12-24T11:00:00Z")
    assert i["status"] == "open"


def test_several_runs_in_one_day_cant_close_an_issue():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    for hour in (12, 13, 14, 15):
        [i] = b.update_issues([_res("ok")], {i["metric"]: i}, f"2026-12-21T{hour}:00:00Z")
    assert i["status"] == "open"


def test_no_data_nights_leave_an_issue_alone():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    assert b.update_issues([_res("insufficient_data")], {i["metric"]: i}, "2026-12-25T11:00:00Z") == []


def test_issue_for_a_metric_no_longer_monitored_is_closed():
    [i] = b.update_issues([_res("flagged", [SHIFT])], {}, "2026-12-20T11:00:00Z")
    [j] = b.update_issues([], {i["metric"]: i}, "2026-12-21T11:00:00Z")
    assert j["status"] == "closed"


# --- outside temperature context ---

def test_outside_context_says_when_the_latest_trip_was_beyond_the_learned_temperatures():
    trips = [{"trip_id": f"t{i}", "start": f"2026-12-{i + 1:02d}T18:00:00Z", "summary_version": 5} for i in range(4)]
    temps = [15, 20, 25, 38]  # the last trip is a hot day
    sums = [{"trip_id": t["trip_id"], "parameter": "ambient_temp_c", "summary_version": 5,
             "windows": {"all": {"count": 100, "median": c}}} for t, c in zip(trips, temps)]
    base = {"from": trips[0]["start"], "to": trips[2]["start"], "median": 88, "threshold": 4}
    results = [{"metric": "coolant_temp_c@warm_cruise", "param": "coolant_temp_c", "baseline": base,
                "latest": {"start": trips[3]["start"], "value": 93}},
               {"metric": "ltft_b1_pct@warm_cruise", "param": "ltft_b1_pct", "baseline": base,
                "latest": {"start": trips[3]["start"], "value": 6}}]
    b.add_outside_context(results, trips, sums, 5)
    assert results[0]["outside"] == {"latest_c": 38, "learned_c": [15, 25], "beyond": "hotter"}
    assert "outside" not in results[1]  # fuel trims barely move with the weather: no note
    results[0]["latest"]["start"] = trips[1]["start"]
    b.add_outside_context(results, trips, sums, 5)
    assert results[0]["outside"]["beyond"] is None
