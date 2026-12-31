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


# --- driving stats (trip level, SUMMARY_VERSION 3) ---

from lambdas.ingest.trip_summary import driving_stats


def speeds(*kph, every_s=1, start=0):
    return [r(start + i * every_s, "speed_kph", v) for i, v in enumerate(kph)]


def test_distance_and_time_split():
    # 0 -> 36 km/h, then 1 hour... keep it small: 10 s at a steady 36 km/h = 100 m
    d = driving_stats(speeds(*[36] * 11))
    assert abs(d["distance_km"] - 0.1) < 1e-9
    assert d["duration_s"] == 10 and d["time_s"]["city"] == 10 and d["moving_s"] == 10
    assert abs(d["avg_moving_kph"] - 36) < 1e-9


def test_stopped_time_is_not_moving_time():
    d = driving_stats(speeds(0, 0, 0, 50, 50))
    assert d["time_s"]["stopped"] == 3 and d["moving_s"] == 1


def test_logging_gaps_are_skipped_not_filled():
    rs = speeds(100, 100) + speeds(100, 100, start=60)  # 58 s dropout in the middle
    d = driving_stats(rs)
    assert d["duration_s"] == 2 and abs(d["distance_km"] - 2 * 100 / 3600) < 1e-9


def test_top_speed_ignores_a_one_sample_glitch():
    d = driving_stats(speeds(100, 100, 190, 100, 120, 120))
    assert d["top_speed_kph"] == 120


def test_hard_braking_and_acceleration_estimates():
    d = driving_stats(speeds(80, 60, 60, 75, 75))  # -20 km/h in 1 s, then +15 km/h in 1 s
    assert d["hard_brakes"] == 1 and d["hard_accels"] == 1
    gentle = driving_stats(speeds(80, 75, 70, 65))
    assert gentle["hard_brakes"] == 0


def test_implausible_samples_and_missing_speed():
    assert driving_stats([r(0, "rpm", 800)]) is None
    d = driving_stats(speeds(50, 50) + [r(1, "speed_kph", 300), r(0, "rpm", 9000), r(1, "rpm", 3000)])
    assert d["top_speed_kph"] == 50 and d["max_rpm"] == 3000


# --- rpm per km/h (transmission signal, SUMMARY_VERSION 3) ---

def _highway(rpm_value, n=10):
    rs = []
    for i in range(n):
        rs += [r(i, "coolant_temp_c", 88), r(i, "speed_kph", 120), r(i, "rpm", rpm_value)]
    return rs


def test_rpm_per_kph_lands_in_highway_window():
    w = summarize_trip(_highway(2069))["rpm_per_kph"]["windows"]
    assert abs(w["warm_highway"]["median"] - 2069 / 120) < 1e-9


def test_rpm_per_kph_skips_slow_and_stale_speed():
    rs = [r(0, "speed_kph", 10), r(0, "rpm", 900),      # too slow for a stable ratio
          r(10, "speed_kph", 100), r(15, "rpm", 1700)]  # speed reading 5 s old
    assert "rpm_per_kph" not in summarize_trip(rs)


# --- misfire counters ---
from lambdas.ingest.trip_summary import misfire_stats


def _counter(param, *values):
    return [r(i * 2, param, v, "count") for i, v in enumerate(values)]


def test_misfire_totals_come_from_the_running_counter():
    rs = (_counter("misfire_emission_total", 0, 0, 1, 1, 2, 4) + _counter("misfire_emission_cyl1", 0, 0, 1, 1, 2, 4)
          + _counter("misfire_emission_cyl3", 0, 0, 0, 0, 0, 0) + _counter("misfire_catalyst_total", 0, 1, 1, 5, 5, 5))
    got = misfire_stats(rs)
    assert got["emission"] == 4 and got["catalyst"] == 5
    assert got["emission_cyl"] == [4, 0, 0, 0]  # cylinders not logged count as 0
    assert "catalyst_cyl" not in got


def test_counter_reset_mid_recording_keeps_counting():
    # engine restarted inside one recording: the ECU count restarts from 0
    assert misfire_stats(_counter("misfire_emission_total", 0, 2, 3, 0, 1))["emission"] == 4


def test_no_misfire_sensors_means_none_and_counters_stay_out_of_summaries():
    assert misfire_stats([r(0, "rpm", 800)]) is None
    rs = _counter("misfire_emission_total", 0, 1) + [r(0, "coolant_temp_c", 90)]
    assert "misfire_emission_total" not in summarize_trip(rs)


# --- recording quality ---
from lambdas.ingest import trip_summary as ts
from lambdas.ingest.trip_summary import recording_quality


def test_quality_of_a_clean_recording():
    rs = speeds(*([80] * 50), every_s=2) + [r(0, p, 1) for p in ts.EXPECTED_PARAMS if p != "speed_kph"]
    q = recording_quality(rs)
    assert q["missing"] == [] and q["pauses"] == 0 and not q["slow"]
    assert q["speed_interval_s"] == 2 and q["coverage_pct"] == 100


def test_quality_spots_pauses_slow_logging_and_missing_sensors():
    rs = speeds(80, 80, 80, every_s=5) + speeds(80, 80, every_s=5, start=610)  # 10-min pause
    q = recording_quality(rs)
    assert q["pauses"] == 1 and q["longest_gap_s"] == 600 and q["slow"]
    assert q["coverage_pct"] < 10
    assert "battery_soc_pct" in q["missing"] and "speed_kph" not in q["missing"]
    assert recording_quality([])["missing"] == list(ts.EXPECTED_PARAMS)  # no speed: just the missing list


def test_expected_sensors_cover_everything_the_rules_judge():
    from lambdas.baseline import baseline as bl
    derived = {"rpm_per_kph"}  # computed from rpm + speed
    assert {m.param for m in bl.MONITORED} - derived <= set(ts.EXPECTED_PARAMS)


def test_misfire_events_record_conditions_at_each_counter_rise():
    from lambdas.ingest.trip_summary import misfire_events
    rs = ([r(t, "speed_kph", v) for t, v in ((0, 0), (2, 0), (4, 0), (6, 10), (8, 20), (10, 21))]
          + [r(t, "coolant_temp_c", c) for t, c in ((0, 30), (10, 35))]
          + [r(t, "rpm", 900) for t in range(0, 12, 2)]
          + _counter("misfire_emission_cyl1", 0, 2, 2, 2, 3, 3)    # +2 at 2 s (idle), +1 at 8 s
          + _counter("misfire_emission_cyl2", 0, 0, 0, 0, 0, 0))
    ev = misfire_events(rs)
    assert [(e["t_s"], e["cyl"], e["n"], e["state"]) for e in ev] == [(2, 1, 2, "idle"), (8, 1, 1, "accelerating")]
    assert ev[0]["coolant_c"] == 30 and ev[0]["rpm"] == 900 and ev[0]["load_pct"] is None


def test_misfire_event_after_engine_restart_counts_the_new_value():
    from lambdas.ingest.trip_summary import misfire_events
    ev = misfire_events(_counter("misfire_emission_cyl4", 0, 3, 1))  # dropped to 1 = restart, 1 new
    assert [(e["t_s"], e["n"]) for e in ev] == [(2, 3), (4, 1)]
    assert ev[0]["state"] is None and ev[0]["coolant_c"] is None  # no context logged


def test_misfire_stats_carries_events_only_when_there_were_any():
    from lambdas.ingest.trip_summary import misfire_stats
    assert "events" not in misfire_stats(_counter("misfire_emission_cyl1", 0, 0, 0))
    assert len(misfire_stats(_counter("misfire_emission_cyl1", 0, 1, 1))["events"]) == 1


# --- warm-up and cold engine use ---

from lambdas.ingest.trip_summary import warmup_stats


def _warming(minutes_to_80, rpm=2000, load=30, start_c=20):
    """Coolant rising linearly from start_c to 90 °C, readings every 2 s."""
    out, total = [], int(minutes_to_80 * 60 * 1.5)
    for t in range(0, total, 2):
        c = min(90.0, start_c + (80 - start_c) * t / (minutes_to_80 * 60))
        out += [r(t, "coolant_temp_c", c), r(t, "rpm", rpm), r(t, "engine_load_pct", load)]
    return out


def test_warm_up_is_timed_on_cold_starts():
    w = warmup_stats(_warming(6))
    assert w["start_c"] == 20 and 5.9 <= w["warm_min"] <= 6.1
    assert w["cold_hard_min"] == 0 and 3.9 < w["cold_min"] < 4.1  # 20 -> 60 °C is 2/3 of the way to 80


def test_warm_restart_has_no_warm_up_time():
    w = warmup_stats(_warming(6, start_c=70))
    assert "warm_min" not in w and "never_warm" not in w and w["cold_min"] == 0


def test_cold_start_that_never_warms():
    readings = [x for x in _warming(20) if x["timestamp_ms"] < 5 * 60_000]
    assert warmup_stats(readings)["never_warm"] is True


def test_hard_use_while_cold_counts_high_rpm_or_load():
    assert warmup_stats(_warming(6, rpm=3500))["cold_hard_min"] > 2.9
    assert warmup_stats(_warming(6, load=70))["cold_hard_min"] > 2.9
    assert warmup_stats([r(0, "rpm", 800)]) is None  # no coolant data


# --- gears ---

from lambdas.ingest.trip_summary import gear_stats, misfire_events, summarize_trip as _summ


def test_gear_time_and_upshift_rpm():
    rs = []
    for t, g, rpm in ((0, 1, 1500), (2, 1, 1800), (4, 2, 1300), (6, 2, 1600), (8, 3, 1400), (20, 3, 1500), (22, 2, 1200)):
        rs += [r(t, "gear", g), r(t, "rpm", rpm)]
    g = gear_stats(rs)
    assert g["time_s"] == {"1": 4, "2": 4, "3": 2}  # the 12 s gap after 3rd is a dropout, not counted
    assert g["upshift_rpm"] == {"1-2": 1800, "2-3": 1600} and g["upshifts"] == 2  # a downshift isn't one
    assert g["upshift_rpm_median"] == 1700
    assert gear_stats([r(0, "rpm", 900)]) is None
    assert "gear" not in _summ(rs)  # no window stats for gear


def test_misfire_events_record_the_gear():
    rs = [r(0, "gear", 5), r(0, "rpm", 1400), r(0, "misfire_emission_cyl1", 0), r(3, "misfire_emission_cyl1", 1)]
    [e] = misfire_events(rs)
    assert e["gear"] == 5 and e["cyl"] == 1
