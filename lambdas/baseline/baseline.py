# Decides what "normal" looks like for each sensor on this car, and flags when recent trips move away from it.
"""Per-vehicle baselines and drift checks (rules detect, AI explains).

Pure functions, no AWS. A Lambda feeds in the vehicle's TRIP and SUM items
from DynamoDB and gets back one result per monitored metric, with flags the
report step turns into plain English.

One data point = one trip: the median of one parameter in one window (for
example LTFT during warm steady cruise). The median of a whole trip is already
very stable, so this compares trip-level behaviour, not individual samples.

For each metric, the trips are split into:
  reference = the trips before the last RECENT_TRIPS (at most REFERENCE_MAX of them)
  recent    = the last RECENT_TRIPS trips

  baseline  = median of the reference trips
  spread    = MAD (median absolute deviation) * 1.4826, a robust estimate of
              the standard deviation that one odd trip can't skew
  threshold = max(K * spread, the metric's floor)

Checks, each producing a flag:
  out_of_range  latest trip is outside a fixed limit (no baseline needed;
                catches a car that was already unhealthy when recording began)
  unusual_trip  latest trip is more than threshold from the baseline (one bad
                trip: noise or a one-off, worth a mention, not an alarm)
  shift         median of the recent trips is more than threshold from the
                baseline (at least 2 of the last 3 trips moved: a real change)
  trend         robust (Theil-Sen) slope over the last TREND_DAYS has moved the
                value by at least the floor over that period (slow drift)

Limits-only metrics (drift=False) skip the baseline, unusual_trip, shift and
trend checks and only get out_of_range: for signals that should sit at a fixed
value (lock-up) or that swing with the seasons (transmission fluid temp), a
learned "normal" adds nothing or false-alarms.

Misfires have their own rule (evaluate_misfires), on the per-trip counts
stored on TRIP items:
  repeat_cylinder  the same cylinder misfired on at least MISFIRE_MIN_TRIPS of
                   the last MISFIRE_RECENT trips (the worn plug / coil pattern)

Every flag carries "since": the start of the earliest trip behind it, so an
issue can say how long the evidence goes back, not just when it was noticed.

Issues (update_issues) give flags a memory across nightly runs: an issue opens
the first night a metric is flagged and closes once the metric has been ok on
runs CLOSE_AFTER_DAYS calendar days apart (3 nightly runs), so one good trip
doesn't close it.

Why both shift and trend: the reference window moves (REFERENCE_MAX trips), so
it slowly absorbs a very gradual drift and the shift check stops seeing it.
The trend check looks at the slope over months and catches exactly that case.
"""
from dataclasses import dataclass
from datetime import datetime
from statistics import median

RULES_VERSION = 2        # bump when these rules change meaning; stored on every result
                         # 2: + transmission metrics, limits-only metrics, repeat_cylinder
MIN_SAMPLES = 30        # a window needs >= 30 readings for its median to count (~1 min of data)
MIN_TRIPS = 5            # reference trips needed before comparing anything to a baseline
RECENT_TRIPS = 3         # median of 3 = at least 2 trips must agree for a shift
REFERENCE_MAX = 30       # about 2-3 weeks of daily driving; lets the baseline follow seasons
K = 3.0                  # how many robust standard deviations count as "different"
MAD_TO_SIGMA = 1.4826    # MAD * 1.4826 = standard deviation, if the data were normal
TREND_DAYS = 90          # look back this far for the slope
TREND_MIN_TRIPS = 10
TREND_MIN_SPAN_DAYS = 28  # a slope from under ~4 weeks of trips is mostly noise
TREND_HORIZON_DAYS = 30   # slope is reported as "change per 30 days"


@dataclass(frozen=True)
class Metric:
    param: str
    window: str
    floor: float             # smallest change worth reporting, in the parameter's unit
    direction: str = "both"  # which way is bad: "both", "up" or "down"
    low: float | None = None   # fixed limits, checked even without a baseline
    high: float | None = None
    why: str = ""
    stat: str = "median"     # which per-trip window stat is the data point ("mean" for 0/100 flags like lock-up)
    drift: bool = True       # False = fixed limits only (no baseline, shift or trend)

    @property
    def name(self):
        return f"{self.param}@{self.window}"


# What gets monitored, and why. Floors and limits come from looking at 17 real
# drives (2026-11) and common OBD-II rules of thumb, not from a spec sheet.
MONITORED = [
    Metric("ltft_b1_pct", "warm_cruise", floor=3.0, low=-10, high=10,
           why="Long-term fuel trim: how much the ECU corrects fuelling. Drift means "
               "air leaks, a dirty MAF, weak fuel delivery or a failing O2 sensor. "
               "Sensor steps are 0.78%, so changes under ~3% are not meaningful."),
    Metric("ltft_b1_pct", "warm_highway", floor=3.0, low=-10, high=10,
           why="Same as cruise, at higher load. Fuel-delivery problems show up here first."),
    Metric("ltft_b1_pct", "warm_idle", floor=3.0, low=-10, high=10,
           why="Same, at idle. Vacuum leaks matter most at idle, so idle rising "
               "while cruise stays put points to a leak."),
    Metric("coolant_temp_c", "warm_cruise", floor=3.0, high=105,
           why="Warm cruise coolant is set by the thermostat (85-89 C on this car). "
               "Lower = thermostat stuck open, higher = cooling problem."),
    Metric("ctrl_module_v", "all", floor=0.3, low=12.6, high=15.0,
           why="System voltage with the engine running = charging voltage. Below "
               "~12.6 V the alternator isn't charging; above 15 V it overcharges. "
               "Smart charging varies it by ~0.6 V between trips, so drift is coarse."),
    Metric("battery_resistance_mohm", "all", floor=1.0, direction="up",
           why="Battery internal resistance (car's own estimate) rises as the battery ages."),
    Metric("battery_soc_pct", "all", floor=10.0, direction="down", low=50,
           why="Battery state of charge; falling over weeks = battery or charging problem."),
    # Transmission (rules version 2, thresholds picked 2026-12-20 from 34 trips).
    Metric("rpm_per_kph", "warm_highway", floor=0.3, direction="up",
           why="Engine RPM divided by speed in steady highway driving: top gear with the torque "
               "converter locked. 17.17-17.26 on all 34 trips so far; slipping makes it rise. "
               "New tyres can raise it by up to ~0.5 (speed comes from wheel rotation), so log "
               "a tyre change in the service log."),
    Metric("lockup_pct", "warm_cruise", floor=0, low=90, stat="mean", drift=False,
           why="Share of steady-cruise time the torque converter lock-up clutch was engaged "
               "(100% on every logged trip). Below 90% points to a worn lock-up clutch or a "
               "solenoid problem. Fixed limit only: it should never drift."),
    Metric("atf_temp_c", "warm_cruise", floor=0, high=105, drift=False,
           why="Automatic transmission fluid temperature at steady cruise (86-95 C so far; it "
               "follows the weather). Above 105 C the fluid ages fast. Fixed limit only until "
               "there is a summer and a winter of history."),
]

# Misfires (evaluate_misfires).
MISFIRE_RECENT = 5
MISFIRE_MIN_TRIPS = 3
MISFIRE_METRIC = "misfires@trip"
MISFIRE_WHY = ("Misfires the engine computer counted per trip, by cylinder. Flagged when the same "
               "cylinder misfires on 3 or more of the last 5 trips: the classic early sign of a "
               "worn spark plug or ignition coil (swapping that cylinder's coil with a neighbour "
               "shows which: if the misfires move, it's the coil).")
# Not monitored: STFT medians. Short-term trim swings around 0 and its trip
# median was exactly 0.00 in every real cruise/highway window, so it carries
# no information at trip level. LTFT holds the learned correction.


def trip_points(trips, summaries, metric, version):
    """Turn DynamoDB items into [(start_iso, value)] for one metric, oldest first.

    Only uses summaries that (a) belong to a committed trip (TRIP item exists,
    ADR 0003), (b) were built by the same SUMMARY_VERSION as that trip and as
    this code expects, and (c) have at least MIN_SAMPLES readings in the window.
    """
    committed = {t["trip_id"]: t["start"] for t in trips
                 if int(t.get("summary_version", 1)) == version}
    points = []
    for s in summaries:
        if s.get("parameter") != metric.param or s.get("trip_id") not in committed:
            continue
        if int(s.get("summary_version", 1)) != version:
            continue
        w = s.get("windows", {}).get(metric.window)
        if not w or int(w["count"]) < MIN_SAMPLES:
            continue
        points.append((committed[s["trip_id"]], float(w[metric.stat])))
    return sorted(points)


def mad(values, center=None):
    c = median(values) if center is None else center
    return median(abs(v - c) for v in values)


def theil_sen_slope(xs, ys):
    """Median of the slopes between every pair of points. Unlike a least-squares
    fit, one wild trip barely moves it."""
    slopes = [(ys[j] - ys[i]) / (xs[j] - xs[i])
              for i in range(len(xs)) for j in range(i + 1, len(xs)) if xs[j] != xs[i]]
    return median(slopes) if slopes else 0.0


def _days(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() / 86400


def _is_bad(metric, delta, threshold):
    if metric.direction == "up":
        return delta > threshold
    if metric.direction == "down":
        return delta < -threshold
    return abs(delta) > threshold


def evaluate(metric, points):
    """Check one metric. points = [(start_iso, value)] oldest first (trip_points)."""
    out = {"metric": metric.name, "param": metric.param, "window": metric.window,
           "n_trips": len(points), "flags": []}
    if not points:
        out["status"] = "no_data"
        return out

    latest_iso, latest = points[-1]
    out["latest"] = {"start": latest_iso, "value": latest}
    flags = out["flags"]

    if (metric.low is not None and latest < metric.low) or \
       (metric.high is not None and latest > metric.high):
        flags.append({"type": "out_of_range", "value": latest,
                      "limits": [metric.low, metric.high], "since": latest_iso})

    if not metric.drift:
        out["status"] = "flagged" if flags else "ok"
        return out

    reference = points[:-RECENT_TRIPS][-REFERENCE_MAX:]
    recent = [v for _, v in points[-RECENT_TRIPS:]]
    if len(reference) >= MIN_TRIPS:
        ref = [v for _, v in reference]
        base = median(ref)
        spread = MAD_TO_SIGMA * mad(ref, base)
        threshold = max(K * spread, metric.floor)
        out["baseline"] = {"median": base, "spread": spread, "threshold": threshold,
                           "n_trips": len(ref), "from": reference[0][0], "to": reference[-1][0]}

        if _is_bad(metric, latest - base, threshold):
            flags.append({"type": "unusual_trip", "value": latest, "baseline": base,
                          "delta": latest - base, "threshold": threshold, "since": latest_iso})
        recent_median = median(recent)
        out["recent_median"] = recent_median
        if _is_bad(metric, recent_median - base, threshold):
            flags.append({"type": "shift", "value": recent_median, "baseline": base,
                          "delta": recent_median - base, "threshold": threshold,
                          "trips": RECENT_TRIPS, "since": points[-RECENT_TRIPS:][0][0]})

    t_latest = _days(latest_iso)
    in_window = [(t, v) for t, v in points if t_latest - _days(t) <= TREND_DAYS]
    window = [(_days(t), v) for t, v in in_window]
    span = window[-1][0] - window[0][0]
    if len(window) >= TREND_MIN_TRIPS and span >= TREND_MIN_SPAN_DAYS:
        slope = theil_sen_slope([x for x, _ in window], [y for _, y in window])  # per day
        out["trend_per_30d"] = slope * TREND_HORIZON_DAYS
        # Flag when the trend line has moved by at least the floor over the period
        # it covers. (Projecting 30 days instead would miss drift slower than
        # floor-per-month, which is exactly the slow drift this is for.)
        moved = slope * span
        if _is_bad(metric, moved, metric.floor):
            flags.append({"type": "trend", "change_per_30d": slope * TREND_HORIZON_DAYS,
                          "change_over_span": moved, "floor": metric.floor,
                          "n_trips": len(window), "span_days": span, "since": in_window[0][0]})

    if flags:
        out["status"] = "flagged"
    elif "baseline" not in out:
        out["status"] = "insufficient_data"  # report says "not enough data yet"
    else:
        out["status"] = "ok"
    return out


def evaluate_misfires(trips, version, min_trips=MISFIRE_MIN_TRIPS):
    """repeat_cylinder check on the per-trip misfire counts (TRIP item "misfires",
    emission-failure counter by cylinder), same result shape as evaluate()."""
    logged = sorted((t for t in trips if int(t.get("summary_version", 1)) == version
                     and (t.get("misfires") or {}).get("emission_cyl")), key=lambda t: t["start"])
    out = {"metric": MISFIRE_METRIC, "param": "misfires", "window": "trip",
           "n_trips": len(logged), "flags": []}
    if not logged:
        out["status"] = "no_data"
        return out
    last = logged[-1]
    out["latest"] = {"start": last["start"], "value": int(last["misfires"].get("emission", 0))}
    recent = logged[-MISFIRE_RECENT:]
    per_cyl = [[int(c) for c in t["misfires"]["emission_cyl"]] for t in recent]
    for i in range(max(len(c) for c in per_cyl)):
        counts = [c[i] if i < len(c) else 0 for c in per_cyl]
        trips_with = sum(n > 0 for n in counts)
        if trips_with >= min_trips:
            first = next(t["start"] for t, n in zip(recent, counts) if n > 0)
            out["flags"].append({"type": "repeat_cylinder", "cylinder": i + 1, "value": trips_with,
                                 "trips_checked": len(recent), "misfires": sum(counts), "since": first})
    if out["flags"]:
        out["status"] = "flagged"
    elif len(logged) < min_trips:
        out["status"] = "insufficient_data"
    else:
        out["status"] = "ok"
    return out


def evaluate_vehicle(trips, summaries, version, metrics=MONITORED, tuning=None):
    """All monitored metrics for one vehicle, plus the misfire rule.
    trips/summaries are raw DynamoDB items. tuning = the owner's accepted settings
    ({metric: {setting: value}}, see clean_tuning); a tuned result carries "tuned"."""
    tuning = clean_tuning(tuning)
    metrics, min_trips = apply_tuning(tuning, metrics)
    results = ([evaluate(m, trip_points(trips, summaries, m, version)) for m in metrics]
               + [evaluate_misfires(trips, version, min_trips)])
    for r in results:
        if r["metric"] in tuning:
            r["tuned"] = dict(tuning[r["metric"]])
    return results


# Issues: one record per stretch of time a metric stays flagged.
CLOSE_AFTER_DAYS = 2  # ok on the first night, still ok two nights later = closed


def _date(iso):
    return iso[:10]


def _day_gap(a_iso, b_iso):
    return (datetime.fromisoformat(_date(b_iso)) - datetime.fromisoformat(_date(a_iso))).days


def update_issues(results, open_issues, now_iso):
    """Open, update and close issues from tonight's results. Pure.

    results = evaluate_vehicle() output. open_issues = {metric: issue} for the
    issues currently open. Returns the issues that changed (new or updated),
    each a dict with:
      metric, param, window, status ("open" | "closed"), opened (first night
      flagged), since (earliest trip behind any of its flags), last_flagged,
      flag_types (every flag type seen while open), flags (latest flags),
      ok_since (first ok night after the last flag), closed.
    Nights with too little data neither extend nor close an issue."""
    changed = []
    by_metric = {r["metric"]: r for r in results}
    for r in results:
        issue = open_issues.get(r["metric"])
        if r["status"] == "flagged":
            since = min((f["since"] for f in r["flags"] if f.get("since")), default=now_iso)
            if issue is None:
                issue = {"metric": r["metric"], "param": r["param"], "window": r["window"],
                         "status": "open", "opened": now_iso, "since": since, "flag_types": []}
            else:
                issue = {k: v for k, v in issue.items() if k != "ok_since"}
                since = min(since, issue.get("since") or since)
            issue.update({"since": since, "last_flagged": now_iso, "flags": r["flags"],
                          "flag_types": sorted(set(issue.get("flag_types", []))
                                               | {f["type"] for f in r["flags"]})})
            changed.append(issue)
        elif issue is not None and r["status"] == "ok":
            issue = dict(issue)
            if not issue.get("ok_since"):
                issue["ok_since"] = now_iso
            elif _day_gap(issue["ok_since"], now_iso) >= CLOSE_AFTER_DAYS:
                issue.update({"status": "closed", "closed": now_iso})
            changed.append(issue)
    for metric, issue in open_issues.items():
        if metric not in by_metric:  # metric no longer monitored: nothing will ever close it
            changed.append({**issue, "status": "closed", "closed": now_iso})
    return changed


# Outside temperature context. Measured on this car (35 trips, 13-33 °C outside):
# warm cruise coolant rises about 2 °C and charging voltage drops about 0.37 V per
# 10 °C outside; fuel trims barely move. So for these two the result says whether
# the latest trip was hotter or colder than every trip the normal range was
# learned from. A fact for the page and the report to mention, never a correction:
# it changes no status or flag.
TEMP_SENSITIVE = ("coolant_temp_c", "ctrl_module_v")
AMBIENT = Metric("ambient_temp_c", "all", floor=0)


def add_outside_context(results, trips, summaries, version):
    """Adds "outside" to temperature-sensitive results that have a baseline:
    {"latest_c", "learned_c": [lowest, highest], "beyond": "hotter" | "colder" | None}.
    learned_c covers the trips in the baseline's from..to span. Changes results in place."""
    ambient = dict(trip_points(trips, summaries, AMBIENT, version))
    for r in results:
        b, latest = r.get("baseline"), r.get("latest")
        if r.get("param") not in TEMP_SENSITIVE or not b or not latest:
            continue
        learned = [v for t, v in ambient.items() if b["from"] <= t <= b["to"]]
        now_c = ambient.get(latest["start"])
        if not learned or now_c is None:
            continue
        lo, hi = min(learned), max(learned)
        r["outside"] = {"latest_c": round(now_c, 1), "learned_c": [round(lo, 1), round(hi, 1)],
                        "beyond": "hotter" if now_c > hi else "colder" if now_c < lo else None}
    return results


# Tuning (ADR 0012): settings the owner accepted from the monthly review. Only
# these can change, and only within these bounds. Fixed safety limits (low/high)
# and the rule shapes never change here; neither does anything for a limits-only
# metric. Bounds are multiples of the floor written in MONITORED, so a tuned car
# stays within a factor of the engineering judgement behind it.
FLOOR_BOUNDS = (0.5, 3.0)
MISFIRE_MIN_TRIPS_BOUNDS = (2, 4)   # of MISFIRE_RECENT trips


def tunable():
    """{metric: {setting: (default, lowest, highest)}} for everything that can be tuned."""
    out = {m.name: {"floor": (m.floor, round(m.floor * FLOOR_BOUNDS[0], 4), round(m.floor * FLOOR_BOUNDS[1], 4))}
           for m in MONITORED if m.drift}
    out[MISFIRE_METRIC] = {"min_trips": (MISFIRE_MIN_TRIPS, *MISFIRE_MIN_TRIPS_BOUNDS)}
    return out


def clean_setting(metric, setting, value):
    """The value as stored (float floor, int min_trips), or None if it isn't allowed."""
    allowed = tunable().get(metric, {}).get(setting)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if allowed is None or not allowed[1] <= value <= allowed[2]:
        return None
    return int(value) if setting == "min_trips" and value.is_integer() else \
        None if setting == "min_trips" else round(value, 4)


def clean_tuning(tuning):
    """Known metrics and settings within bounds only, {metric: {setting: value}}."""
    out = {}
    for metric, settings in (tuning or {}).items():
        for setting, value in (settings or {}).items():
            v = clean_setting(metric, setting, value)
            if v is not None:
                out.setdefault(metric, {})[setting] = v
    return out


def apply_tuning(tuning, metrics=MONITORED):
    """(metrics with tuned floors, misfire min_trips). tuning must be clean_tuning() output."""
    from dataclasses import replace
    tuned = [replace(m, floor=tuning[m.name]["floor"]) if "floor" in tuning.get(m.name, {}) else m
             for m in metrics]
    return tuned, tuning.get(MISFIRE_METRIC, {}).get("min_trips", MISFIRE_MIN_TRIPS)
