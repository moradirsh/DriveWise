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
misfire_stats() likewise turns the ECU's running misfire counters into one
total per trip (overall and per cylinder), also stored on the TRIP item, with
the conditions at each misfire (misfire_events) for the stats page's issue view.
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

SUMMARY_VERSION = 7  # 1: all/idle/cruise; 2: + warm_highway; 3: + driving stats and misfires on TRIP,
                     # + rpm_per_kph; 4: + recording quality on TRIP; 5: + misfire events;
                     # 6: + warm-up and cold engine use on TRIP; 7: + gears on TRIP, gear on misfire events

# Recording quality. Sensors the baseline rules judge (keep in step with
# baseline.MONITORED; a test checks it) plus the context they need. A recording
# missing one usually means the Car Scanner profile or sensor list changed.
EXPECTED_PARAMS = ("speed_kph", "rpm", "coolant_temp_c", "ltft_b1_pct", "ctrl_module_v",
                   "battery_soc_pct", "battery_resistance_mohm", "atf_temp_c", "lockup_pct")
# rpm_per_kph is derived from rpm + speed, so it isn't listed.
PAUSE_S = 60          # a gap this long is a pause (engine off mid-recording, or a lost connection)
SLOW_INTERVAL_S = 4.0  # typical gap between speed readings above this = slow logging

# Running counters (misfires since engine start): window stats of a running
# count mean nothing, so summarize_trip skips them and misfire_stats() turns
# them into one total per trip.
COUNTER_PREFIX = "misfire_"
NO_WINDOW_PARAMS = ("gear",)  # summarized per trip by gear_stats instead
CYLINDERS = 4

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
        if r["value"] is None or r["parameter"].startswith(COUNTER_PREFIX) or r["parameter"] in NO_WINDOW_PARAMS:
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


def _counter_total(values):
    """Total of a running counter, oldest reading first. A drop means the ECU
    restarted the count (engine restarted mid-recording), so counting resumes from 0."""
    total, prev = 0, 0
    for v in values:
        total += v - prev if v >= prev else v
        prev = v
    return total


def misfire_stats(readings):
    """Per-trip misfire totals from the ECU's running counters, or None if the
    recording has no misfire readings.

    {"emission": n, "catalyst": n, "emission_cyl": [c1..c4], "catalyst_cyl": [c1..c4],
     "events": misfire_events(), only when there were any}
    Emission-failure and catalyst-damaging are two ECU classifications (the
    catalyst one is a higher misfire rate), not separate events to add up.
    """
    series = {}
    for r in sorted(readings, key=lambda r: r["timestamp_ms"]):
        if r["parameter"].startswith(COUNTER_PREFIX) and r["value"] is not None and r["value"] >= 0:
            series.setdefault(r["parameter"], []).append(int(r["value"]))
    if not series:
        return None

    def total(name):
        return _counter_total(series[name]) if name in series else None

    out = {}
    for kind in ("emission", "catalyst"):
        cyl = [total(f"misfire_{kind}_cyl{n}") for n in range(1, CYLINDERS + 1)]
        t = total(f"misfire_{kind}_total")
        if t is None and any(c is not None for c in cyl):
            t = sum(c or 0 for c in cyl)
        if t is not None:
            out[kind] = t
        if any(c is not None for c in cyl):
            out[f"{kind}_cyl"] = [c or 0 for c in cyl]
    events = misfire_events(readings) if out else []
    if events:
        out["events"] = events
    return out or None


# Misfire events: each time a cylinder's counter goes up, what the engine was doing.
MAX_EVENTS = 100        # per trip; a badly misfiring engine would otherwise make huge items
STEADY_KPH_PER_S = 1.0  # same as CRUISE_MAX_ACCEL


def _context(series, t_ms):
    hit = series.asof(t_ms)
    return None if hit is None else round(hit[1], 1)


def _driving_state(speed, t_ms):
    """idle / steady / accelerating / decelerating from the speed samples around t_ms, or None."""
    hit = speed.asof(t_ms)
    if hit is None:
        return None
    i, v = hit
    if v <= IDLE_SPEED_MAX:
        return "idle"
    if i == 0:
        return None
    dt = (speed.t[i] - speed.t[i - 1]) / 1000
    if not 0 < dt <= CONTEXT_MAX_AGE_S:
        return None
    rate = (v - speed.v[i - 1]) / dt
    return "accelerating" if rate > STEADY_KPH_PER_S else "decelerating" if rate < -STEADY_KPH_PER_S else "steady"


def misfire_events(readings):
    """[{"t_s", "cyl", "n", "coolant_c", "rpm", "speed_kph", "load_pct", "gear", "state"}], oldest first.

    One event per increase of a cylinder's emission-failure counter (a drop is an
    engine restart: the new value counts, as in _counter_total). t_s is seconds
    since the recording started. Context values are None when not logged nearby.
    Counters are read every few seconds, so this is "around the time", not exact.
    Misfires counted before the recording started land on the first reading."""
    if not readings:
        return []
    t_start = min(r["timestamp_ms"] for r in readings)
    series = {}
    for r in readings:
        if r["value"] is not None:
            series.setdefault(r["parameter"], []).append((r["timestamp_ms"], r["value"]))
    speed = _Series(series.get("speed_kph", []))
    ctx = {name: _Series(series.get(param, [])) for name, param in
           (("coolant_c", "coolant_temp_c"), ("rpm", "rpm"), ("load_pct", "engine_load_pct"), ("gear", "gear"))}
    events = []
    for cyl in range(1, CYLINDERS + 1):
        prev = 0
        for t, v in sorted(series.get(f"misfire_emission_cyl{cyl}", [])):
            if v < 0:
                continue
            n = int(v - prev if v >= prev else v)
            prev = v
            if n > 0:
                ev = {"t_s": round((t - t_start) / 1000), "cyl": cyl, "n": n,
                      "speed_kph": _context(speed, t), "state": _driving_state(speed, t)}
                ev.update({name: _context(s, t) for name, s in ctx.items()})
                events.append(ev)
    return sorted(events, key=lambda e: (e["t_s"], e["cyl"]))[:MAX_EVENTS]


def recording_quality(readings):
    """How well the recording was logged. Shown on the stats page; nothing is
    dropped because of it (in real drives the long gaps were engine-off stops
    with good data on both sides).

    {"speed_interval_s": typical gap between speed readings, "longest_gap_s",
     "gap_s": total time in gaps over MAX_GAP_S, "coverage_pct", "pauses": gaps >= PAUSE_S,
     "missing": expected sensors with no readings, "slow": bool}
    """
    present = {r["parameter"] for r in readings if r["value"] is not None}
    t = sorted(r["timestamp_ms"] / 1000 for r in readings
               if r["parameter"] == "speed_kph" and r["value"] is not None)
    out = {"missing": [p for p in EXPECTED_PARAMS if p not in present]}
    if len(t) >= 2:
        gaps = [b - a for a, b in zip(t, t[1:])]
        span = t[-1] - t[0]
        long_gaps = sum(g for g in gaps if g > MAX_GAP_S)
        out.update({
            "speed_interval_s": median(gaps),
            "longest_gap_s": max(gaps),
            "gap_s": long_gaps,
            "coverage_pct": 100 * (1 - long_gaps / span) if span > 0 else 100.0,
            "pauses": sum(g >= PAUSE_S for g in gaps),
            "slow": median(gaps) > SLOW_INTERVAL_S,
        })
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


# Warm-up and engine use while cold: context for the Driving section, never judged.
# A healthy thermostat gets the engine to WARM_COOLANT_C in minutes; slow warm-ups
# on cold days are an early sign of one sticking open. Hard use (high RPM or load)
# before the oil is warm is the driving habit that wears an engine most.
COLD_START_C = 50.0    # a trip that starts below this is a cold start; warm-up is timed only then
COLD_ENGINE_C = 60.0   # below this the oil is still cold
HARD_RPM = 3000
HARD_LOAD_PCT = 60.0


def warmup_stats(readings):
    """{"start_c", "cold_min", "cold_hard_min", "warm_min" | "never_warm"} or None
    without coolant data.

    warm_min = minutes from the first coolant reading to the first at or above
    WARM_COOLANT_C, on cold starts only (a warm restart says nothing about the
    thermostat). never_warm = True when a cold start never got there.
    cold_min / cold_hard_min = minutes with coolant under COLD_ENGINE_C, and of
    those, minutes at HARD_RPM or more or engine load HARD_LOAD_PCT or more. Time
    is the gap after each RPM reading (gaps over MAX_GAP_S are skipped)."""
    coolant = sorted((r["timestamp_ms"], r["value"]) for r in readings
                     if r["parameter"] == "coolant_temp_c" and r["value"] is not None)
    if len(coolant) < 2:
        return None
    t0, start_c = coolant[0]
    out = {"start_c": round(start_c, 1)}
    if start_c < COLD_START_C:
        warm_at = next((t for t, v in coolant if v >= WARM_COOLANT_C), None)
        if warm_at is None:
            out["never_warm"] = True
        else:
            out["warm_min"] = round((warm_at - t0) / 60000, 1)
    cool = _Series(coolant)
    load = _Series([(r["timestamp_ms"], r["value"]) for r in readings
                    if r["parameter"] == "engine_load_pct" and r["value"] is not None])
    rpm = sorted((r["timestamp_ms"], r["value"]) for r in readings
                 if r["parameter"] == "rpm" and r["value"] is not None and 0 <= r["value"] <= MAX_PLAUSIBLE_RPM)
    cold_s = hard_s = 0.0
    for (t, v), (t_next, _) in zip(rpm, rpm[1:]):
        dt = (t_next - t) / 1000
        c = cool.asof(t)
        if not 0 < dt <= MAX_GAP_S or c is None or c[1] >= COLD_ENGINE_C:
            continue
        cold_s += dt
        l = load.asof(t)
        if v >= HARD_RPM or (l is not None and l[1] >= HARD_LOAD_PCT):
            hard_s += dt
    out.update(cold_min=round(cold_s / 60, 1), cold_hard_min=round(hard_s / 60, 1))
    return out


# Gears (automatic, 1-6). Read about every 1.8 s, so a shift point is the RPM at
# the last reading before the gear number goes up: approximate, fine for trends
# over weeks, too coarse to time one shift or see a slipping one.
GEARS = range(1, 7)
SHIFT_MAX_DT_S = 4.0   # readings further apart than this don't count as one shift


def gear_stats(readings):
    """{"time_s": {"1": s, ...}, "upshift_rpm": {"1-2": median rpm, ...},
    "upshifts": n, "upshift_rpm_median": rpm} or None without gear data.
    time_s is the gap after each gear reading (gaps over MAX_GAP_S skipped).
    Upshifts are one gear up between readings at most SHIFT_MAX_DT_S apart; the
    RPM is the last reading at or before the old gear's last reading."""
    gears = sorted((r["timestamp_ms"], int(r["value"])) for r in readings
                   if r["parameter"] == "gear" and r["value"] is not None and int(r["value"]) in GEARS)
    if len(gears) < 2:
        return None
    rpm = _Series([(r["timestamp_ms"], r["value"]) for r in readings if r["parameter"] == "rpm"
                   and r["value"] is not None and 0 <= r["value"] <= MAX_PLAUSIBLE_RPM])
    time_s, shifts = {}, {}
    for (t, g), (t_next, g_next) in zip(gears, gears[1:]):
        dt = (t_next - t) / 1000
        if 0 < dt <= MAX_GAP_S:
            time_s[str(g)] = time_s.get(str(g), 0) + dt
        if g_next == g + 1 and dt <= SHIFT_MAX_DT_S:
            hit = rpm.asof(t)
            if hit is not None and hit[1] > 0:
                shifts.setdefault(f"{g}-{g_next}", []).append(hit[1])
    every = [v for vs in shifts.values() for v in vs]
    out = {"time_s": {k: round(v) for k, v in sorted(time_s.items())},
           "upshift_rpm": {k: round(median(v)) for k, v in sorted(shifts.items())},
           "upshifts": len(every)}
    if every:
        out["upshift_rpm_median"] = round(median(every))
    return out
