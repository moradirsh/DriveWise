# Tests that trip stats land in the right bucket: cold engine, idling, cruising, or accelerating.
from lambdas.ingest.trip_summary import summarize_trip


def r(t_s, p, v, unit="x"):
    return {"timestamp_ms": t_s * 1000, "parameter": p, "unit": unit, "value": v}


def test_cold_engine_excluded_from_warm_windows():
    rs = [r(0, "coolant_temp_c", 40), r(0, "speed_kph", 0), r(0, "rpm", 800), r(1, "stft_b1_pct", 5)]
    s = summarize_trip(rs)["stft_b1_pct"]["windows"]
    assert "all" in s and "warm_idle" not in s


def test_warm_idle_and_cruise_windows():
    rs = [r(0, "coolant_temp_c", 90), r(0, "speed_kph", 0), r(0, "rpm", 800), r(1, "stft_b1_pct", 2.0)]
    rs += [r(100, "coolant_temp_c", 90), r(100, "speed_kph", 80), r(101, "speed_kph", 80.5), r(101, "rpm", 2000), r(102, "stft_b1_pct", -1.0)]
    w = summarize_trip(rs)["stft_b1_pct"]["windows"]
    assert w["warm_idle"]["median"] == 2.0
    assert w["warm_cruise"]["median"] == -1.0
    assert w["all"]["count"] == 2


def test_accelerating_is_not_cruise():
    rs = [r(0, "coolant_temp_c", 90), r(0, "speed_kph", 70), r(1, "speed_kph", 80), r(2, "stft_b1_pct", 3)]
    assert "warm_cruise" not in summarize_trip(rs)["stft_b1_pct"]["windows"]


def test_stale_context_ignored():
    rs = [r(0, "coolant_temp_c", 90), r(0, "speed_kph", 0), r(0, "rpm", 800), r(60, "stft_b1_pct", 2)]
    assert "warm_idle" not in summarize_trip(rs)["stft_b1_pct"]["windows"]


def _steady(t0, kph):
    return [r(t0, "coolant_temp_c", 90), r(t0, "speed_kph", kph), r(t0 + 1, "speed_kph", kph + 0.5),
            r(t0 + 1, "rpm", 2500)]


def test_steady_freeway_goes_to_highway_not_cruise():
    rs = _steady(0, 120) + [r(2, "stft_b1_pct", 4.0)]
    w = summarize_trip(rs)["stft_b1_pct"]["windows"]
    assert w["warm_highway"]["median"] == 4.0
    assert "warm_cruise" not in w


def test_110_is_cruise_and_just_above_is_highway():
    at_110 = summarize_trip(_steady(0, 109.5) + [r(2, "ltft_b1_pct", 1.0)])["ltft_b1_pct"]["windows"]
    above = summarize_trip(_steady(0, 111) + [r(2, "ltft_b1_pct", 1.0)])["ltft_b1_pct"]["windows"]
    assert "warm_cruise" in at_110 and "warm_highway" not in at_110
    assert "warm_highway" in above and "warm_cruise" not in above


def test_accelerating_on_freeway_is_not_highway():
    rs = [r(0, "coolant_temp_c", 90), r(0, "speed_kph", 110), r(1, "speed_kph", 125), r(2, "stft_b1_pct", 3)]
    assert "warm_highway" not in summarize_trip(rs)["stft_b1_pct"]["windows"]


def test_implausible_speed_is_ignored():
    rs = _steady(0, 250) + [r(2, "stft_b1_pct", 3)]
    w = summarize_trip(rs)["stft_b1_pct"]["windows"]
    assert "warm_highway" not in w and "warm_cruise" not in w
