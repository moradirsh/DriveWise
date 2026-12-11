# Boils a whole drive down to one set of stats per sensor, split into all / warmed-up idle / cruising / highway.
"""Per-trip summaries, split by driving condition.

Fuel trims etc. only mean something when the engine is warm and the car is at
idle or a steady speed, so each parameter gets stats for four windows:
  all, warm_idle, warm_cruise (steady 60-110 km/h), warm_highway (steady >110 km/h).
Cruise and highway are separate because engine load (and so fuel trim) differs.

SUMMARY_VERSION goes up whenever the output changes meaning (windows,
thresholds). Ingest re-summarizes trips stored with an older version.

driving_stats() is separate: one set of trip-level numbers about how the car
was driven (distance, speeds, time split, hard braking), stored on the TRIP
item. Shown on the stats page, never judged by the baseline rules.
Context (coolant, speed, rpm) is matched "as-of": the latest context sample at
or before the reading, ignored if older than CONTEXT_MAX_AGE_S.
"""
from bisect import bisect_right
from statistics import mean, median

WARM_COOLANT_C = 80.0
IDLE_SPEED_MAX = 1.0
IDLE_RPM = (400, 1100)
CRUISE_SPEED = (60.0, 110.0)
HIGHWAY_SPEED = (110.0, 180.0)  # lower bound exclusive; >180 treated as a glitch
CRUISE_MAX_ACCEL = 1.0  # km/h per second, applies to cruise and highway

SUMMARY_VERSION = 3  # 1: all/idle/cruise; 2: + warm_highway; 3: + driving stats on TRIP, + rpm_per_kph

# Derived parameter rpm_per_kph = engine rpm / vehicle speed. Fixed for each gear
# when the torque converter is locked, so in warm_highway (steady top gear) it is
# a transmission health signal: slipping makes it rise. Needs speed read within
# RATIO_MAX_AGE_S of the rpm reading, and enough speed for a stable ratio.
RATIO_MIN_KPH = 20.0
RATIO_MAX_AGE_S = 3

# Driving stats. Speed is logged about every 1.6 s, so:
MAX_GAP_S = 10            # a longer gap is a logging dropout: not counted as time or distance
MAX_PLAUSIBLE_KPH = 200   # above this a speed sample is treated as a glitch
MAX_PLAUSIBLE_RPM = 8000
# Hard braking/acceleration: speed change between two samples at most 3 s apart.
# Averaging over 1-3 s hides short peaks, so these are conservative estimates.
HARD_EVENT_KPH_PER_S = 11.0  # ~0.31 g, a common "hard braking" threshold
HARD_EVENT_MAX_DT_S = 3.0
SPEED_BANDS = (("stopped", 0, 3), ("city", 3, 60), ("road", 60, 100), ("highway", 100, None))
CONTEXT_MAX_AGE_S = 10


class _Series:
    def __init__(self, points):
        pts = sorted(points)
        self.t = [p[0] for p in pts]
        self.v = [p[1] for p in pts]

    def asof(self, t_ms):
        """Return (index, value) of latest sample <= t_ms and fresh enough, else None."""
        i = bisect_right(self.t, t_ms) - 1
        if i < 0 or t_ms - self.t[i] > CONTEXT_MAX_AGE_S * 1000:
            return None
        return i, self.v[i]


def _stats(values):
    return {"count": len(values), "mean": mean(values), "median": median(values),
            "min": min(values), "max": max(values)}


def summarize_trip(readings):
    by_param, units = {}, {}
    for r in readings:
        if r["value"] is None:
            continue
        by_param.setdefault(r["parameter"], []).append((r["timestamp_ms"], r["value"]))
        units[r["parameter"]] = r["unit"]

    coolant = _Series(by_param.get("coolant_temp_c", []))
    speed = _Series(by_param.get("speed_kph", []))
    rpm = _Series(by_param.get("rpm", []))

    ratio = []
    for t, v in by_param.get("rpm", []):
        s = speed.asof(t)
        if s is not None and s[1] >= RATIO_MIN_KPH and t - speed.t[s[0]] <= RATIO_MAX_AGE_S * 1000:
            ratio.append((t, v / s[1]))
    if ratio:
        by_param["rpm_per_kph"], units["rpm_per_kph"] = ratio, "rpm/kph"

    out = {}
    for param, pts in by_param.items():
        windows = {"all": [], "warm_idle": [], "warm_cruise": [], "warm_highway": []}
        for t, v in pts:
            windows["all"].append(v)
            c = coolant.asof(t)
            if c is None or c[1] < WARM_COOLANT_C:
                continue
            s = speed.asof(t)
            if s is None:
                continue
            si, sv = s
            r_ = rpm.asof(t)
            if (sv <= IDLE_SPEED_MAX and r_ is not None
                    and IDLE_RPM[0] <= r_[1] <= IDLE_RPM[1]
                    and (si == 0 or speed.v[si - 1] <= IDLE_SPEED_MAX)):
                windows["warm_idle"].append(v)
            elif CRUISE_SPEED[0] <= sv <= HIGHWAY_SPEED[1] and si > 0:
                dt = (speed.t[si] - speed.t[si - 1]) / 1000
                if 0 < dt <= CONTEXT_MAX_AGE_S:
                    accel = (sv - speed.v[si - 1]) / dt
                    if abs(accel) <= CRUISE_MAX_ACCEL:
                        name = "warm_cruise" if sv <= CRUISE_SPEED[1] else "warm_highway"
                        windows[name].append(v)
        out[param] = {"unit": units[param],
                      "windows": {k: _stats(v) for k, v in windows.items() if v}}
    return out


def _band(kph):
    for name, lo, hi in SPEED_BANDS:
        if kph >= lo and (hi is None or kph < hi):
            return name
    return SPEED_BANDS[0][0]


def driving_stats(readings):
    """Trip-level driving numbers from speed (and rpm), or None without enough speed data.

    Distance integrates speed over time (trapezoids); time in each speed band is
    the gap after each sample. Gaps over MAX_GAP_S are skipped, not filled in.
    """
    speed = sorted((r["timestamp_ms"], r["value"]) for r in readings
                   if r["parameter"] == "speed_kph" and r["value"] is not None
                   and 0 <= r["value"] <= MAX_PLAUSIBLE_KPH)
    if len(speed) < 2:
        return None
    rpm = [r["value"] for r in readings if r["parameter"] == "rpm" and r["value"] is not None
           and 0 <= r["value"] <= MAX_PLAUSIBLE_RPM]

    distance_km, bands = 0.0, {name: 0.0 for name, _, _ in SPEED_BANDS}
    hard_brakes = hard_accels = 0
    top = 0.0  # highest speed held for two samples in a row, so one glitch can't set it
    for (t0, v0), (t1, v1) in zip(speed, speed[1:]):
        dt = (t1 - t0) / 1000
        if not 0 < dt <= MAX_GAP_S:
            continue
        distance_km += (v0 + v1) / 2 * dt / 3600
        top = max(top, min(v0, v1))
        bands[_band(v0)] += dt
        if dt <= HARD_EVENT_MAX_DT_S:
            rate = (v1 - v0) / dt
            hard_brakes += rate <= -HARD_EVENT_KPH_PER_S
            hard_accels += rate >= HARD_EVENT_KPH_PER_S
    counted_s = sum(bands.values())
    moving_s = counted_s - bands["stopped"]
    return {
        "distance_km": distance_km,
        "duration_s": counted_s,
        "moving_s": moving_s,
        "avg_moving_kph": distance_km / (moving_s / 3600) if moving_s > 0 else 0.0,
        "top_speed_kph": top,
        "max_rpm": max(rpm) if rpm else None,
        "time_s": bands,
        "hard_brakes": hard_brakes,
        "hard_accels": hard_accels,
    }
