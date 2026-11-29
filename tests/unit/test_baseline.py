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
    assert [r["metric"] for r in out] == [m.name for m in b.MONITORED]
    assert all(r["status"] == "no_data" for r in out)
