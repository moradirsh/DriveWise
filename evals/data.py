# Builds a made-up car history (trips, rule results, issues, notes) for the AI evals, so no real drive data is needed.
"""Synthetic DriveWise data for the evals, in the same shape DynamoDB returns.

The story (ending NOW): 30 trips, one every 2 days. Cruise fuel trim sits
near 2% and jumps to about 8.6% on the last 6 trips. Cylinder 1 misfires on
most recent trips at idle, cold; cylinder 4 now and then. Outside temperature
falls from about 20 C to 4 C as winter comes. Coolant and voltage are steady.
Notes: an oil change on Nov 20, and optionally a coil swap (a fix attempt)
after which misfires either continue or stop.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

try:
    from lambdas.stats import stats as st
except ImportError:
    import stats as st

NOW = datetime(2027, 1, 1, 11, tzinfo=timezone.utc)
N_TRIPS = 30
PK = "VEH#evalcar"


def _d(x):
    return Decimal(str(round(x, 2)))


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def trip_starts(n=N_TRIPS):
    return [NOW - timedelta(days=2 * (n - i), hours=3) for i in range(n)]


COOLANT_SPIKES = (9, 14, 19, 25)   # trips with a one-off +5 C coolant reading (coolant_spikes=True)


def build(fix_day=None, misfires_stop=False, coolant_spikes=False, n_trips=N_TRIPS):
    """(trips, summaries, base_items, issues, notes). fix_day = date string of a coil
    swap tagged as a fix for the misfire issue; misfires_stop = no misfires after it;
    coolant_spikes = four isolated hot trips that are fine again the next trip;
    n_trips = a shorter history (the story is scaled to end at NOW either way)."""
    trips, sums = [], []
    starts = trip_starts(n_trips)
    offset = N_TRIPS - n_trips   # keep the story's shape: trip i of the full story
    for j, start in enumerate(starts):
        i = j + offset
        tid, s = f"e{i:02d}", _iso(start)
        after_fix = fix_day is not None and s[:10] > fix_day
        cyl1 = 0 if (after_fix and misfires_stop) else (2 + i % 3 if i >= 18 and i % 4 != 1 else 0)
        cyl4 = 0 if (after_fix and misfires_stop) else (1 if i >= 20 and i % 5 == 0 else 0)
        events = ([{"t_s": 60 + 20 * k, "cyl": 1, "n": 1, "coolant_c": 35 + k, "rpm": 720, "speed_kph": 0,
                    "load_pct": 22, "gear": 0, "state": "idle"} for k in range(cyl1)]
                  + [{"t_s": 400, "cyl": 4, "n": 1, "coolant_c": 80, "rpm": 1500, "speed_kph": 40,
                      "load_pct": 35, "gear": 3, "state": "steady"} for _ in range(cyl4)])
        trips.append({
            "PK": PK, "SK": f"TRIP#{s}#{tid}", "trip_id": tid, "start": s, "summary_version": 7,
            "misfires": {"emission_cyl": [Decimal(cyl1), Decimal(0), Decimal(0), Decimal(cyl4)], "events": events},
            "driving": {"distance_km": _d(15 + (i % 5) * 6), "duration_s": Decimal(1200 + (i % 5) * 300),
                        "avg_moving_kph": _d(45 + (i % 4) * 8), "top_speed_kph": _d(90 + (i % 3) * 15)},
            "warmup": {"start_c": _d(22 - i * 0.5), "warm_min": _d(4 + i * 0.15), "cold_hard_min": _d(0.2 * (i % 3))},
            "gears": {"upshift_rpm_median": Decimal(1500 + (i % 3) * 40)},
        })
        outside = 20 - i * 0.55
        values = {
            ("ltft_b1_pct", "warm_cruise", "%"): 8.6 if i >= N_TRIPS - 6 else 2.0 + (i % 3) * 0.39,
            ("ltft_b1_pct", "warm_highway", "%"): 3.1 + (i % 2) * 0.39,
            ("ltft_b1_pct", "warm_idle", "%"): 1.2 + (i % 2) * 0.78,
            ("coolant_temp_c", "warm_cruise", "degC"): 86 + outside * 0.2 + (5 if coolant_spikes and i in COOLANT_SPIKES else 0),
            ("ctrl_module_v", "all", "V"): 14.2 - outside * 0.037,
            ("battery_soc_pct", "all", "%"): 96 - (i % 3),
            ("ambient_temp_c", "all", "degC"): outside,
            ("oil_temp_c", "warm_cruise", "degC"): 95 + outside * 0.1,
        }
        for (param, window, unit), v in values.items():
            sums.append({"PK": PK, "SK": f"SUM#{tid}#{param}", "trip_id": tid, "parameter": param, "unit": unit,
                         "start": s, "summary_version": 7,
                         "windows": {window: {"count": Decimal(200), "median": _d(v), "mean": _d(v)}},
                         "GSI1PK": f"{PK}#PARAM#{param}", "GSI1SK": s})
    base = [
        {"PK": PK, "SK": "BASE#ltft_b1_pct#warm_cruise", "param": "ltft_b1_pct", "window": "warm_cruise",
         "status": "flagged", "n_trips": 24, "baseline": {"median": _d(2.39), "threshold": _d(3.0)},
         "recent_median": _d(8.6), "latest": {"value": _d(8.6)},
         "flags": [{"type": "shift", "value": _d(8.6), "baseline": _d(2.39), "delta": _d(6.21), "threshold": _d(3.0)}]},
        {"PK": PK, "SK": "BASE#misfires#trip", "param": "misfires", "window": "trip", "status": "flagged",
         "n_trips": 30, "flags": [{"type": "repeat_cylinder", "cylinder": 1, "value": 4, "trips_checked": 5,
                                   "misfires": 13}]},
        {"PK": PK, "SK": "BASE#coolant_temp_c#warm_cruise", "param": "coolant_temp_c", "window": "warm_cruise",
         "status": "ok", "n_trips": 30, "baseline": {"median": _d(88.5), "threshold": _d(3.0)},
         "recent_median": _d(87.0), "latest": {"value": _d(86.8)}, "flags": []},
        {"PK": PK, "SK": "BASE#ctrl_module_v#all", "param": "ctrl_module_v", "window": "all",
         "status": "ok", "n_trips": 30, "baseline": {"median": _d(13.9), "threshold": _d(0.4)},
         "recent_median": _d(14.0), "latest": {"value": _d(14.03)}, "flags": []},
    ]
    issues = [
        {"PK": PK, "SK": "ISSUE#misfires@trip#2026-12-10T11:00:00Z", "metric": "misfires@trip",
         "param": "misfires", "window": "trip", "status": "open", "since": "2026-12-08T08:00:00Z",
         "opened": "2026-12-10T11:00:00Z", "last_flagged": "2026-12-31T11:00:00Z",
         "flag_types": ["repeat_cylinder"], "flags": [{"type": "repeat_cylinder", "cylinder": 1, "value": 4,
                                                       "trips_checked": 5, "misfires": 13}]},
        {"PK": PK, "SK": "ISSUE#ltft_b1_pct@warm_cruise#2026-12-22T11:00:00Z", "metric": "ltft_b1_pct@warm_cruise",
         "param": "ltft_b1_pct", "window": "warm_cruise", "status": "open", "since": "2026-12-20T08:00:00Z",
         "opened": "2026-12-22T11:00:00Z", "last_flagged": "2026-12-31T11:00:00Z",
         "flag_types": ["unusual_trip", "shift"],
         "flags": [{"type": "shift", "value": _d(8.6), "baseline": _d(2.39), "delta": _d(6.21), "threshold": _d(3.0)}]},
        {"PK": PK, "SK": "ISSUE#coolant_temp_c@warm_cruise#2026-11-12T11:00:00Z", "metric": "coolant_temp_c@warm_cruise",
         "param": "coolant_temp_c", "window": "warm_cruise", "status": "closed", "since": "2026-11-10T08:00:00Z",
         "opened": "2026-11-12T11:00:00Z", "closed": "2026-11-16T11:00:00Z", "last_flagged": "2026-11-13T11:00:00Z",
         "flag_types": ["unusual_trip"], "flags": []},
    ]
    notes = [{"id": "2026-11-20_aaaaaaaa", "date": "2026-11-20", "text": "Oil change, 0W-20", "fixes": []}]
    if fix_day:
        notes.append({"id": f"{fix_day}_bbbbbbbb", "date": fix_day, "text": "Swapped coils 1 and 2",
                      "fixes": ["misfires@trip"]})
    return trips, sums, base, issues, notes


def issue(issues, metric):
    return st.pick_issue(issues, metric)
