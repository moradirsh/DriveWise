# Builds the phone stats page: one chart per engine metric, the car's normal band, flags, and the latest report.
"""Stats page (ADR 0008). Pure functions, no AWS: the Lambda passes in the
DynamoDB items and the latest report, and gets back one HTML page.

Each chart plots the same one-point-per-trip values the baseline rules use
(baseline.trip_points), so what you see is exactly what the rules judged:
  - dots: one per trip (that trip's median in the window)
  - shaded band: the current normal range (baseline median +/- threshold)
  - dashed lines: fixed limits (for example coolant 105 C)
  - status chip: ok / flagged (with the flag types) / still learning
  - trend line: robust (Theil-Sen) slope over the trips shown, the same
    method the trend rule uses, drawn only with enough trips and weeks
  - one plain-English sentence per chart ("within normal on 15 of 17 trips,
    holding level"), and an at-a-glance strip of every metric at the top

The page is plain HTML + inline SVG with no external requests, so it loads
fast on a phone and runs under a strict Content-Security-Policy. The only
script is UPLOAD_JS, sent only with the upload key and allowed by its hash
(ADR 0009).
"""
import json
import re
from datetime import date, datetime, timedelta, timezone
from html import escape
from statistics import median

try:
    import baseline as bl
except ImportError:  # running from repo root (tests)
    from lambdas.baseline import baseline as bl

RANGES = {"30": ("30 days", 30), "90": ("90 days", 90), "365": ("1 year", 365), "all": ("All", None)}
DEFAULT_RANGE = "90"

TITLES = {
    "ltft_b1_pct@warm_cruise": "Long-term fuel trim, cruise",
    "ltft_b1_pct@warm_highway": "Long-term fuel trim, highway",
    "ltft_b1_pct@warm_idle": "Long-term fuel trim, idle",
    "coolant_temp_c@warm_cruise": "Coolant temperature, cruise",
    "ctrl_module_v@all": "Charging voltage",
    "battery_resistance_mohm@all": "Battery internal resistance",
    "battery_soc_pct@all": "Battery state of charge",
    "oil_temp_c@warm_cruise": "Oil temperature, cruise",
    "intake_air_temp_c@warm_cruise": "Intake air temperature, cruise",
    "ambient_temp_c@all": "Outside temperature",
}

# Not judged by the rules, shown for context (for example, a hot day explains
# a warmer intake). Same trip-median method, no band.
CONTEXT = [
    bl.Metric("oil_temp_c", "warm_cruise", floor=0,
              why="Engine oil temperature at steady cruise. Not monitored by the rules."),
    bl.Metric("intake_air_temp_c", "warm_cruise", floor=0,
              why="Air temperature entering the engine. Follows the weather and traffic."),
    bl.Metric("ambient_temp_c", "all", floor=0,
              why="Outside temperature, for context: cold weather shifts temperatures and trims."),
]

# Driving section: per-trip numbers from TRIP items (ingest's driving_stats),
# not sensor summaries. Shown for context, never judged.
DRIVING = [
    bl.Metric("distance_km", "trip", floor=0,
              why="Distance of each trip, worked out from speed over time."),
    bl.Metric("top_speed_kph", "trip", floor=0,
              why="Highest speed held for at least two readings in a row (one glitchy reading can't set it)."),
]
TITLES.update({"distance_km@trip": "Distance per trip", "top_speed_kph@trip": "Top speed per trip"})
# Warm-up and cold engine use (TRIP "warmup", ingest's warmup_stats). Context only.
ENGINE_USE = [
    bl.Metric("warm_min", "trip", floor=0,
              why="Minutes from a cold start (coolant under 50 °C) until coolant reaches 80 °C. It depends on "
                  "the weather and how you drive, but if it keeps getting longer on similar days, the "
                  "thermostat may be sticking open."),
    bl.Metric("cold_hard_min", "trip", floor=0,
              why="Minutes per trip above 3,000 rpm or 60% engine load while coolant is under 60 °C. Hard use "
                  "before the oil is warm is the driving habit that wears an engine most."),
]
TITLES.update({"warm_min@trip": "Warm-up time (cold starts)", "cold_hard_min@trip": "Hard use while cold"})
SPLIT_LABELS = (("stopped", "Stopped"), ("city", "Under 60"), ("road", "60-100"), ("highway", "Over 100"))
SHORT_TRIP_S = 15 * 60  # short trips don't fully recharge the battery

# Transmission: rpm_per_kph is derived (works on any recording); ATF temperature
# and lock-up are Mazda readings logged since 2026-12-16. Context until rules
# are chosen for them.
# Transmission: judged by the rules since rules version 2 (baseline.MONITORED).
TRANSMISSION_PARAMS = ("rpm_per_kph", "lockup_pct", "atf_temp_c")
TRANSMISSION = [m for m in bl.MONITORED if m.param in TRANSMISSION_PARAMS]
TITLES.update({"rpm_per_kph@warm_highway": "Top-gear RPM per km/h, highway",
               "atf_temp_c@warm_cruise": "Transmission fluid temp, cruise",
               "lockup_pct@warm_cruise": "Torque converter locked, cruise"})

CHART_PARAMS = sorted({m.param for m in bl.MONITORED} | {m.param for m in CONTEXT}
                      | {m.param for m in TRANSMISSION})

# Misfires: per-trip totals from TRIP items (ingest's misfire_stats), judged by
# baseline.evaluate_misfires (repeat_cylinder).
MISFIRES = bl.Metric(
    "misfires", "trip", floor=0,
    why=bl.MISFIRE_WHY + " The catalyst-damaging counter is the computer's higher-rate "
        "classification of misfires, shown alongside, not added on top.")
TITLES["misfires@trip"] = "Misfires per trip"

SHORT = {
    "ltft_b1_pct@warm_cruise": "Fuel trim · cruise",
    "ltft_b1_pct@warm_highway": "Fuel trim · highway",
    "ltft_b1_pct@warm_idle": "Fuel trim · idle",
    "coolant_temp_c@warm_cruise": "Coolant",
    "ctrl_module_v@all": "Charging",
    "battery_resistance_mohm@all": "Battery resist.",
    "battery_soc_pct@all": "Battery charge",
    "rpm_per_kph@warm_highway": "RPM per km/h",
    "lockup_pct@warm_cruise": "Lock-up",
    "atf_temp_c@warm_cruise": "Trans. fluid",
}

UNIT_LABEL = {"degC": "°C", "%": "%", "V": "V", "mOhm": "mΩ", "rpm/kph": "rpm per km/h"}

# Chart geometry (SVG user units; the SVG scales to the card width).
W, H = 360, 170
ML, MR, MT, MB = 40, 12, 10, 24


def _parse(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _fmt(v):
    if float(v).is_integer() or abs(v) >= 100:
        return f"{v:.0f}"
    return f"{v:.1f}"


# Metrics whose meaningful changes are smaller than 0.1 get more decimals.
DECIMALS = {"rpm_per_kph": 2}


def _fmt_for(param, v):
    d = DECIMALS.get(param)
    return f"{v:.{d}f}" if d else _fmt(v)


def _nice_ticks(lo, hi, n=4):
    """About n round-number ticks covering lo..hi."""
    span = hi - lo
    step = 100
    for candidate in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100):
        if candidate * (n - 1) >= span:
            step = candidate
            break
    first = (lo // step) * step
    ticks, t = [], first
    while t <= hi + 1e-9:
        if t >= lo - 1e-9:
            ticks.append(round(t, 6))
        t += step
    return ticks


def _day(t):
    return t.timestamp() / 86400


def trend_line(points):
    """(slope per day, intercept) by Theil-Sen, or None when there are too few
    trips or weeks to mean anything (same minimums as the trend rule)."""
    if len(points) < bl.TREND_MIN_TRIPS:
        return None
    xs, ys = [_day(t) for t, _ in points], [v for _, v in points]
    if xs[-1] - xs[0] < bl.TREND_MIN_SPAN_DAYS:
        return None
    slope = bl.theil_sen_slope(xs, ys)
    return slope, median(y - slope * x for x, y in zip(xs, ys))


# Each trip is one dot, and trip-to-trip noise (sensor steps, weather) is large next to
# the changes that matter. The line is a centred rolling median of SMOOTH_TRIPS trips,
# then a 3-trip average (a median alone flickers when values alternate trip to trip),
# so the shape (flat, creeping, a step) reads at a glance; the dots stay behind it. Only
# the picture is smoothed: the rules judge the raw trips (ADR 0005). Counts (misfires)
# are drawn raw, since a median would hide a one-off spike.
SMOOTH_TRIPS = 5


def rolling_median(points, k=SMOOTH_TRIPS):
    """[(t, median of the k trips centred on t)]; the window shrinks at the ends."""
    half, vals = k // 2, [v for _, v in points]
    return [(t, median(vals[max(0, i - half):i + half + 1])) for i, (t, _) in enumerate(points)]


def smoothed(points):
    """The chart line: rolling median, then a centred 3-trip mean."""
    med = [v for _, v in rolling_median(points)]
    return [(t, sum(med[max(0, i - 1):i + 2]) / len(med[max(0, i - 1):i + 2])) for i, (t, _) in enumerate(points)]


def _anchor(name):
    return "m-" + name.replace("@", "-").replace("_", "-")


def svg_chart(points, t0, t1, band=None, limits=(None, None), unit="", label="", trend=None, marks=(),
              period=None, smooth=True):
    """points = [(datetime, value)], oldest first. band = (low, high, center) or None.
    trend = (slope per day, intercept) from trend_line(), or None.
    marks = [(datetime, number, text)]: service log notes, drawn as numbered dashed lines.
    period = (start, end) datetimes to shade (an issue's period), or None.
    smooth = draw the rolling median as the line and fade the dots (False for counts)."""
    if not points:
        return '<p class="empty">No trips with enough data in this range.</p>'
    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    if band:
        lo, hi = min(lo, band[0]), max(hi, band[1])
    span = max(hi - lo, 1.0)
    for lim in limits:
        # Only stretch the axis to a limit that is close to the data; a
        # far-away limit would flatten the data into a line. (The card's
        # text still states every limit.)
        if lim is not None and min(abs(lim - lo), abs(lim - hi)) <= span / 2:
            lo, hi = min(lo, lim), max(hi, lim)
    pad = max((hi - lo) * 0.12, 0.5)
    lo, hi = lo - pad, hi + pad

    span_s = max((t1 - t0).total_seconds(), 1)

    def x(t):
        return ML + (W - ML - MR) * (t - t0).total_seconds() / span_s

    def y(v):
        return MT + (H - MT - MB) * (hi - v) / (hi - lo)

    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(label)}">']
    ticks = _nice_ticks(lo, hi)
    step = round(ticks[1] - ticks[0], 6) if len(ticks) > 1 else 1
    tick_dp = 0 if float(step).is_integer() else 1 if float(step * 10).is_integer() else 2
    for tick in ticks:
        parts.append(f'<line class="grid" x1="{ML}" x2="{W - MR}" y1="{y(tick):.1f}" y2="{y(tick):.1f}"/>'
                     f'<text class="tick" x="{ML - 6}" y="{y(tick) + 4:.1f}" text-anchor="end">{tick:.{tick_dp}f}</text>')
    parts.append(f'<text class="tick" x="{ML}" y="{H - 6}">{t0:%b %d}</text>'
                 f'<text class="tick" x="{W - MR}" y="{H - 6}" text-anchor="end">{t1:%b %d}</text>')
    if period:
        sa, sb = max(period[0], t0), min(period[1], t1)
        if sa < sb:
            parts.append(f'<rect class="issuespan" x="{x(sa):.1f}" y="{MT}" width="{max(x(sb) - x(sa), 2):.1f}" '
                         f'height="{H - MT - MB}"/>')
    if band:
        b_lo, b_hi, center = band
        parts.append(f'<rect class="band" x="{ML}" y="{y(b_hi):.1f}" width="{W - ML - MR}" '
                     f'height="{max(y(b_lo) - y(b_hi), 1):.1f}"/>'
                     f'<line class="center" x1="{ML}" x2="{W - MR}" y1="{y(center):.1f}" y2="{y(center):.1f}"/>')
    for lim in limits:
        if lim is not None and lo <= lim <= hi:
            parts.append(f'<line class="limit" x1="{ML}" x2="{W - MR}" y1="{y(lim):.1f}" y2="{y(lim):.1f}"/>'
                         f'<text class="tick" x="{W - MR - 2}" y="{y(lim) - 4:.1f}" text-anchor="end">'
                         f'limit {_fmt(lim)}</text>')
    for when, num, text in marks:
        if t0 <= when <= t1:
            parts.append(f'<line class="mark" x1="{x(when):.1f}" x2="{x(when):.1f}" y1="{MT}" y2="{H - MB}">'
                         f'<title>{when:%b %d}: {escape(text)}</title></line>'
                         f'<text class="marknum" x="{x(when) + 3:.1f}" y="{MT + 9}">{num}</text>')
    smooth = smooth and len(points) >= SMOOTH_TRIPS
    if smooth:
        path = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in smoothed(points))
        parts.append(f'<polyline class="line smooth" points="{path}"/>')
    elif len(points) > 1:
        path = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in points)
        parts.append(f'<polyline class="line" points="{path}"/>')
    if trend:
        slope, icpt = trend
        (ta, _), (tb, _) = points[0], points[-1]
        ya, yb = (min(max(slope * _day(t) + icpt, lo), hi) for t in (ta, tb))
        parts.append(f'<line class="trend" x1="{x(ta):.1f}" x2="{x(tb):.1f}" '
                     f'y1="{y(ya):.1f}" y2="{y(yb):.1f}"/>')
    for i, (t, v) in enumerate(points):
        outside = band and not (band[0] <= v <= band[1])
        last = i == len(points) - 1
        cls = "dot out" if outside else "dot" if last or not smooth else "dot faint"
        r = 5 if last else 4
        parts.append(f'<circle class="{cls}" cx="{x(t):.1f}" cy="{y(v):.1f}" r="{r}">'
                     f'<title>{t:%b %d %H:%M} UTC: {_fmt(v)} {escape(unit)}</title></circle>')
    parts.append("</svg>")
    return "".join(parts)


def sparkline(points, band=None, bad=False, smooth=True):
    """Tiny chart for the overview tiles: line (rolling median unless smooth=False),
    normal band, latest trip's dot."""
    if not points:
        return ""
    values = [v for _, v in points] + (list(band[:2]) if band else [])
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        lo, hi = lo - 1, hi + 1
    n = len(points)

    def x(i):
        return 3 + 114 * (i / (n - 1) if n > 1 else 1)

    def y(v):
        return 3 + 24 * (hi - v) / (hi - lo)

    out = ['<svg class="sparksvg" viewBox="0 0 120 30" preserveAspectRatio="none" aria-hidden="true">']
    if band:
        out.append(f'<rect class="band" x="0" y="{y(band[1]):.1f}" width="120" '
                   f'height="{max(y(band[0]) - y(band[1]), 1):.1f}"/>')
    if n > 1:
        line = smoothed(points) if smooth and n >= SMOOTH_TRIPS else points
        out.append('<polyline class="spark" points="'
                   + " ".join(f"{x(i):.1f},{y(v):.1f}" for i, (_, v) in enumerate(line)) + '"/>')
    out.append(f'<circle class="dot{" out" if bad else ""}" cx="{x(n - 1):.1f}" '
               f'cy="{y(points[-1][1]):.1f}" r="3"/></svg>')
    return "".join(out)


FLAG_TEXT = {
    "out_of_range": lambda f, u: f"Latest trip is outside the safe limit ({_fmt(float(f['value']))} {u}).",
    "unusual_trip": lambda f, u: f"Latest trip was unusual: {float(f['delta']):+.1f} {u} from normal.",
    "shift": lambda f, u: f"Recent trips moved {float(f['delta']):+.1f} {u} from normal.",
    "trend": lambda f, u: f"Drifting {float(f['change_per_30d']):+.1f} {u} a month.",
    "repeat_cylinder": lambda f, u: (f"Cylinder {int(f['cylinder'])} misfired on {int(f['value'])} "
                                     f"of the last {int(f['trips_checked'])} trips."),
}


def describe(metric, points, base, unit, band, trend):
    """One plain-English sentence about what the chart shows."""
    if not points:
        return "No trips with enough data yet."
    status = (base or {}).get("status")
    if status == "flagged":
        said = []
        for f in base.get("flags", []):
            try:
                said.append(FLAG_TEXT[f["type"]](f, unit))
            except (KeyError, TypeError, ValueError):  # unknown type or missing numbers
                said.append(f"Flagged: {str(f.get('type', '?')).replace('_', ' ')}.")
        return " ".join(said)

    parts = []
    if band:
        inside = sum(band[0] <= v <= band[1] for _, v in points)
        parts.append(f"Within normal on {inside} of {len(points)} trips")
    elif status == "insufficient_data":
        parts.append(f"Still learning what's normal ({len(points)} trips so far)")
    else:
        lo, hi = min(v for _, v in points), max(v for _, v in points)
        parts.append(f"Ranged {_fmt_for(metric.param, lo)} to {_fmt_for(metric.param, hi)} {unit} over {len(points)} trips")

    if trend:
        per_month = trend[0] * bl.TREND_HORIZON_DAYS
        moved = trend[0] * (_day(points[-1][0]) - _day(points[0][0]))
        way = "up" if per_month > 0 else "down"
        if metric.floor and abs(moved) < metric.floor / 2:
            parts.append("holding level")
        else:
            dp = DECIMALS.get(metric.param, 1)
            if round(per_month, dp) == 0:
                parts.append("holding level")
            elif metric.floor and abs(moved) < metric.floor:
                parts.append(f"edging {way} about {per_month:+.{dp}f} {unit} a month (too small to flag)")
            else:
                parts.append(f"trending {way} about {per_month:+.{dp}f} {unit} a month")
    return ", ".join(parts) + "."


def _units(summaries):
    out = {}
    for s in summaries:
        if s.get("parameter") and s.get("unit"):
            out.setdefault(s["parameter"], UNIT_LABEL.get(s["unit"], s["unit"]))
    return out


def _status_chip(base, n_points):
    status = (base or {}).get("status")
    if status == "flagged":
        kinds = ", ".join(f["type"].replace("_", " ") for f in base.get("flags", []))
        return f'<span class="chip bad">⚠ Flagged: {escape(kinds)}</span>'
    if status == "ok":
        return '<span class="chip ok">✓ Normal</span>'
    if status == "insufficient_data":
        return f'<span class="chip info">… Learning ({n_points}/{bl.MIN_TRIPS + bl.RECENT_TRIPS} trips)</span>'
    return '<span class="chip info">No data yet</span>'


def _outside_html(base):
    """' Outside 38 °C ...' when a flagged trip was beyond the temperatures its normal range was learned in."""
    if (base or {}).get("status") != "flagged":
        return ""
    note = rp_outside_note(base)
    return f' <span class="tempnote">{escape(note)}</span>' if note else ""


def rp_outside_note(base):
    """Same sentence as the report's rule text (report.outside_note), kept here so the page needs no report code."""
    o = (base or {}).get("outside") or {}
    if not o.get("beyond"):
        return ""
    lo, hi = (_fmt(float(x)) for x in o["learned_c"])
    return (f"Outside {_fmt(float(o['latest_c']))} °C on the latest trip, {o['beyond']} than any trip in the "
            f"normal range ({lo} to {hi} °C): the weather may explain part of it.")


def _card(metric, points, base, unit, t0, t1, monitored, show_trend=True, marks=()):
    title = TITLES.get(metric.name, metric.name)
    band, facts = None, []
    b = (base or {}).get("baseline")
    if monitored and b:
        center, thr = float(b["median"]), float(b["threshold"])
        band = (center - thr, center + thr, center)
        facts.append(f"Normal {_fmt(center)} ± {_fmt(thr)} {unit}")
    if points:
        facts.append(f"Latest {_fmt_for(metric.param, points[-1][1])} {unit}")
    if monitored and (base or {}).get("tuned"):
        facts.append("Tuned: " + ", ".join(f"{k.replace('_', ' ')} {_fmt(float(v))}" for k, v in base["tuned"].items()))
    limits = (metric.low, metric.high) if monitored else (None, None)
    if any(lim is not None for lim in limits):
        lo_txt = f"{_fmt(metric.low)}" if metric.low is not None else ""
        hi_txt = f"{_fmt(metric.high)}" if metric.high is not None else ""
        facts.append(f"Limits {lo_txt} to {hi_txt} {unit}" if lo_txt and hi_txt
                     else f"Limit {'≥ ' + lo_txt if lo_txt else '≤ ' + hi_txt} {unit}")
    chip = _status_chip(base, len(points)) if monitored else '<span class="chip info">Context</span>'
    rows = "".join(f"<tr><td>{t:%Y-%m-%d %H:%M}</td><td>{_fmt_for(metric.param, v)} {escape(unit)}</td></tr>"
                   for t, v in reversed(points))
    trend = trend_line(points) if show_trend else None
    return (f'<section class="card" id="{_anchor(metric.name)}"><div class="head">'
            f'<h2>{escape(title)}</h2>{chip}</div>'
            f'<p class="says">{escape(describe(metric, points, base if monitored else None, unit, band, trend))}'
            f'{_outside_html(base) if monitored else ""}</p>'
            f'<p class="facts">{escape(" · ".join(facts))}</p>'
            f'{svg_chart(points, t0, t1, band, limits, unit, title, trend, marks)}'
            f'{_info_popover(metric, title, rows)}</section>')


def _driving_points(trips, key, days, now, field="driving"):
    """[(datetime, value)] from one number in a TRIP item's dict (driving or misfires)."""
    pts = []
    for t in trips:
        d = t.get(field)
        if d and d.get(key) is not None:
            when = _parse(t["start"])
            if not days or when >= now - timedelta(days=days):
                pts.append((when, float(d[key])))
    return sorted(pts)


PARAM_NAMES = {"speed_kph": "speed", "rpm": "RPM", "coolant_temp_c": "coolant", "ltft_b1_pct": "fuel trim",
               "ctrl_module_v": "voltage", "battery_soc_pct": "battery charge",
               "battery_resistance_mohm": "battery resistance",
               "atf_temp_c": "transmission fluid temp", "lockup_pct": "lock-up"}


def _quality_card(trips, days, now, max_listed=5):
    """Recording quality (ingest's recording_quality): flags recordings that
    paused, logged slowly or lost judged sensors. Informational only."""
    picked = sorted((t for t in trips if t.get("quality")
                     and (not days or _parse(t["start"]) >= now - timedelta(days=days))),
                    key=lambda t: t["start"])
    head = '<section class="card" id="m-quality"><div class="head"><h2>Recording quality</h2></div>'
    if not picked:
        return head + '<p class="empty">No quality data yet (added when trips are ingested or reprocessed).</p></section>'
    issues, lost_count, prev_missing = [], 0, None
    for t in picked:
        q, said = t["quality"], []
        # Only sensors the previous recording had: a sensor list change is flagged on the
        # first trip after it, and trips from before a sensor was ever logged stay quiet.
        lost = [p for p in q.get("missing", []) if prev_missing is not None and p not in prev_missing]
        prev_missing = set(q.get("missing", []))
        if lost:
            lost_count += 1
            said.append("lost " + ", ".join(PARAM_NAMES.get(p, p) for p in lost))
        if q.get("slow"):
            said.append(f"slow logging ({float(q['speed_interval_s']):.1f} s between readings)")
        if int(q.get("pauses", 0)):
            said.append(f"paused {float(q['longest_gap_s']) / 60:.1f} min")
        if said:
            issues.append((t, said))
    q = [t["quality"] for t in picked]
    intervals = sorted(float(x["speed_interval_s"]) for x in q if x.get("speed_interval_s") is not None)
    typical = f"{median(intervals):.1f} s" if intervals else "–"
    stats = [("Recordings", f"{len(picked)}"), ("Typical read", typical),
             ("Paused", f"{sum(int(x.get('pauses', 0)) > 0 for x in q)}"),
             ("Slow", f"{sum(bool(x.get('slow')) for x in q)}"),
             ("Lost sensors", f"{lost_count}")]
    cells = "".join(f'<div><span class="tname">{k}</span><span class="tval">{v}</span></div>' for k, v in stats)
    if not issues:
        says = f'<p class="says">All {len(picked)} recordings look complete.</p>'
    else:
        rows = "".join(f"<li>{_parse(t['start']):%b %d %H:%M}: {escape('; '.join(s))}</li>"
                       for t, s in reversed(issues[-max_listed:]))
        more = f" (latest {max_listed} shown)" if len(issues) > max_listed else ""
        says = (f'<p class="says">{len(picked) - len(issues)} of {len(picked)} recordings look complete. '
                f'Worth a look{more}:</p><ul class="issues">{rows}</ul>')
    return (head + f'<div class="kpis">{cells}</div>{says}'
            '<p class="meta">A pause is usually the engine switched off mid-recording; the data on both '
            'sides is still used. A lost sensor (logged on the previous trip, not this one) usually '
            'means the Car Scanner profile or sensor list changed. Nothing here changes the rules: it only says how far to trust a trip.</p></section>')


def _misfire_card(trips, days, now, t0, t1, marks=(), base=None):
    picked = sorted((t for t in trips if t.get("misfires", {}).get("emission") is not None
                     and (not days or _parse(t["start"]) >= now - timedelta(days=days))),
                    key=lambda t: t["start"])
    points = _driving_points(picked, "emission", days, now, field="misfires")
    title = TITLES[MISFIRES.name]
    head = (f'<section class="card" id="{_anchor(MISFIRES.name)}"><div class="head">'
            f'<h2>{escape(title)}</h2>{_status_chip(base, len(picked))}</div>')
    if not picked:
        return (head + '<p class="empty">No misfire readings yet (needs the misfire sensors '
                'in Car Scanner\'s active list).</p></section>')
    m = [t["misfires"] for t in picked]
    total = sum(int(x["emission"]) for x in m)
    catalyst = sum(int(x.get("catalyst", 0)) for x in m)
    cyl = [sum(int(c) for c in col) for col in zip(*(x["emission_cyl"] for x in m if x.get("emission_cyl")))]
    with_any = sum(int(x["emission"]) > 0 for x in m)
    if total == 0:
        says = f"No misfires in {len(picked)} trip{'s' if len(picked) != 1 else ''}."
    else:
        says = f"{total} misfire{'s' if total != 1 else ''} over {len(picked)} trips ({with_any} with any)"
        if cyl and sum(cyl):
            top = max(range(len(cyl)), key=lambda i: cyl[i])
            share = cyl[top] / sum(cyl)
            says += (f", all on cylinder {top + 1}." if share == 1
                     else f", most on cylinder {top + 1} ({cyl[top]} of {sum(cyl)})." if share >= 0.5
                     else ", spread across cylinders.")
        else:
            says += "."
    if (base or {}).get("status") == "flagged":
        says = describe(MISFIRES, points, base, "", None, None) + " " + says
    facts = []
    if cyl:
        facts.append("By cylinder: " + " · ".join(f"{i + 1}: {c}" for i, c in enumerate(cyl)))
    facts.append(f"Catalyst-damaging: {catalyst}")
    rows = "".join(
        f"<tr><td>{_parse(t['start']):%Y-%m-%d %H:%M}</td><td>{int(x['emission'])}"
        + (f" (cyl {'/'.join(str(int(c)) for c in x['emission_cyl'])})" if x.get("emission_cyl") else "")
        + "</td></tr>"
        for t, x in reversed(list(zip(picked, m))))
    return (head + f'<p class="says">{escape(says)}</p><p class="facts">{escape(" · ".join(facts))}</p>'
            f'{svg_chart(points, t0, t1, unit="misfires", label=title, marks=marks, smooth=False)}'
            f'{_info_popover(MISFIRES, title, rows)}</section>')


def _split_bar(totals, labels=SPLIT_LABELS, what="speed", suffix=lambda key: " km/h" if key != "stopped" else ""):
    """One horizontal bar: share of driving time per band (speed, or gear), with a legend."""
    whole = sum(totals.values())
    if whole <= 0:
        return ""
    x, segs, legend = 0.0, [], []
    for i, (key, label) in enumerate(labels, start=1):
        share = totals.get(key, 0) / whole
        if share > 0:
            segs.append(f'<rect class="seg s{i}" x="{x:.2f}" y="0" width="{max(share * 100 - 0.6, 0.3):.2f}" '
                        f'height="10" rx="2"><title>{label}{suffix(key)}: {share:.0%}</title></rect>')
        legend.append(f'<span><i class="sw s{i}"></i>{label}{suffix(key)} <b>{share:.0%}</b></span>')
        x += share * 100
    return ('<svg class="split" viewBox="0 0 100 10" preserveAspectRatio="none" role="img" '
            f'aria-label="Share of driving time by {what}">' + "".join(segs) + "</svg>"
            f'<p class="legend">{"".join(legend)}</p>')


# Gears (TRIP "gears", ingest's gear_stats). Context only, in the Transmission section.
GEAR_GROUPS = (("low", "1st-2nd", ("1", "2")), ("mid", "3rd-4th", ("3", "4")),
               ("fifth", "5th", ("5",)), ("sixth", "6th", ("6",)))
UPSHIFT = bl.Metric("upshift_rpm_median", "trip", floor=0,
                    why="Typical RPM just before an upshift, per trip (gear is read about every 1.8 s, so it's "
                        "approximate). Higher = harder acceleration. On similar driving, an automatic that "
                        "starts shifting later or less consistently over months is worth a fluid check.")
TITLES[UPSHIFT.name] = "Upshift RPM per trip"


def _gear_card(trips, days, now):
    picked = [t["gears"] for t in trips if t.get("gears")
              and (not days or _parse(t["start"]) >= now - timedelta(days=days))]
    head = '<section class="card" id="gears"><div class="head"><h2>Gears</h2><span class="chip info">Context</span></div>'
    if not picked:
        return head + '<p class="empty">No gear readings yet (logged since the transmission sensors were added).</p></section>'
    totals = {key: sum(float(g.get("time_s", {}).get(n, 0)) for g in picked for n in gears)
              for key, _, gears in GEAR_GROUPS}
    shifts = sorted({k for g in picked for k in g.get("upshift_rpm", {})}, key=lambda k: int(k.split("-")[0]))
    cells = "".join(
        f'<div><span class="tname">{escape(k.replace("-", "→"))}</span>'
        f'<span class="tval">{median(float(g["upshift_rpm"][k]) for g in picked if k in g.get("upshift_rpm", {})):,.0f}</span></div>'
        for k in shifts)
    return (head + f'<p class="meta">Time in gear ({len(picked)} trips)</p>'
            f'{_split_bar(totals, [(k, label) for k, label, _ in GEAR_GROUPS], "gear", lambda key: "")}'
            + (f'<p class="meta">Typical upshift RPM</p><div class="kpis">{cells}</div>' if cells else "")
            + '<p class="meta">Approximate: gear is read about every 1.8 s, so this is the RPM at the last '
            'reading before the gear number went up.</p></section>')


def _driving_summary(trips, days, now):
    picked = [t for t in trips if t.get("driving")
              and (not days or _parse(t["start"]) >= now - timedelta(days=days))]
    if not picked:
        return ('<section class="card"><h2>Driving</h2><p class="empty">No driving stats yet '
                '(trips get them when they are ingested or reprocessed).</p></section>')
    d = [t["driving"] for t in picked]
    km = sum(float(x["distance_km"]) for x in d)
    hours = sum(float(x["duration_s"]) for x in d) / 3600
    short = sum(float(x["duration_s"]) < SHORT_TRIP_S for x in d)
    brakes = sum(int(x.get("hard_brakes", 0)) for x in d)
    top = max(float(x.get("top_speed_kph", 0)) for x in d)
    totals = {k: sum(float(x.get("time_s", {}).get(k, 0)) for x in d) for k, _ in SPLIT_LABELS}
    stats = [("Trips", f"{len(picked)}"), ("Distance", f"{km:,.0f} km"), ("Time", f"{hours:.1f} h"),
             ("Avg trip", f"{km / len(picked):.0f} km"), ("Top speed", f"{top:.0f} km/h"),
             ("Short trips", f"{short}"),
             ("Hard braking*", f"{brakes}")]
    w = [t["warmup"] for t in picked if t.get("warmup")]
    warm = [float(x["warm_min"]) for x in w if x.get("warm_min") is not None]
    if w:
        stats += [("Cold starts", f"{len(warm) + sum(bool(x.get('never_warm')) for x in w)}"),
                  ("Median warm-up", f"{median(warm):.1f} min" if warm else "–"),
                  ("Hard use cold", f"{sum(float(x.get('cold_hard_min', 0)) for x in w):.1f} min")]
    cells = "".join(f'<div><span class="tname">{k}</span><span class="tval">{v}</span></div>' for k, v in stats)
    return (f'<section class="card"><h2>Driving</h2><div class="kpis">{cells}</div>'
            f'<p class="meta">Time by speed</p>{_split_bar(totals)}'
            '<p class="meta">Short trip = under 15 minutes (too short to fully recharge the battery). '
            '*Estimated from speed readings about 1.6 s apart, so it misses short, sharp stops.</p></section>')


def _tile(metric, points, base, unit):
    status = (base or {}).get("status")
    icon, cls = {"flagged": ("⚠", "bad"), "ok": ("✓", "ok")}.get(status, ("…", "info"))
    b = (base or {}).get("baseline")
    band = None
    if b:
        c, thr = float(b["median"]), float(b["threshold"])
        band = (c - thr, c + thr)
    unit = "" if unit == UNIT_LABEL["rpm/kph"] else unit  # the tile name already says it; keeps one line
    latest = f"{_fmt(points[-1][1])} {unit}".strip() if points else "–"
    return (f'<a class="tile" href="#{_anchor(metric.name)}">'
            f'<span class="tname">{escape(SHORT.get(metric.name, metric.name))}</span>'
            f'<span class="tval"><span class="{cls}">{icon}</span> {escape(latest)}</span>'
            f'{sparkline(points, band, status == "flagged")}</a>')


def _misfire_tile(trips, days, now, base):
    """Overview tile for misfires: the cylinder and how many recent trips when
    flagged, else the latest trip's count. Same look as the other tiles."""
    points = _driving_points(sorted((t for t in trips if (t.get("misfires") or {}).get("emission") is not None),
                                    key=lambda t: t["start"]), "emission", days, now, field="misfires")
    status = (base or {}).get("status")
    icon, cls = {"flagged": ("⚠", "bad"), "ok": ("✓", "ok")}.get(status, ("…", "info"))
    flags = [f for f in (base or {}).get("flags", []) if f.get("cylinder") is not None]
    if flags:
        f = max(flags, key=lambda f: int(f["value"]))
        cyls = "/".join(str(int(x["cylinder"])) for x in sorted(flags, key=lambda x: int(x["cylinder"])))
        value = f'cyl {cyls} · {int(f["value"])} of {int(f["trips_checked"])}'
    else:
        value = f"{int(points[-1][1])} last trip" if points else "–"
    return (f'<a class="tile" href="#{_anchor(MISFIRES.name)}"><span class="tname">Misfires</span>'
            f'<span class="tval"><span class="{cls}">{icon}</span> {escape(value)}</span>'
            f'{sparkline(points, None, status == "flagged", smooth=False)}</a>')


def _info_popover(metric, title, rows):
    """Explanation + data table in a native popover (HTML popover attribute):
    it opens over the page instead of pushing the layout down, closes on a tap
    outside, and needs no JavaScript, so the view page stays script-free."""
    pid = "pop-" + _anchor(metric.name)
    return (f'<button class="more" type="button" popovertarget="{pid}">{"What is this? / data" if rows else "What is this?"}</button>'
            f'<div class="pop" id="{pid}" popover><div class="pophead"><h2>{escape(title)}</h2>'
            f'<button class="close" type="button" popovertarget="{pid}" popovertargetaction="hide" '
            f'aria-label="Close">✕</button></div><p>{escape(metric.why)}</p>'
            + (f'<table><tr><th>Trip (UTC)</th><th>Value</th></tr>{rows}</table>' if rows else "")
            + '</div>')


def _report_block(report):
    if not report:
        return '<section class="card"><h2>Latest report</h2><p>No report yet.</p></section>'
    r = report.get("report") or {}
    found = r.get("findings", [])
    findings = "".join(
        f'<li><b>{escape(TITLES.get(f.get("metric", ""), f.get("metric", "")))}</b>: '
        f'{escape(f.get("explanation", ""))}<br><i>Next check:</i> {escape(f.get("next_check", ""))}</li>'
        for f in found)
    # Only worth mentioning when the AI summary didn't run.
    note = "Raw rule results (no summary this time). " if report.get("written_by") == "rules" else ""
    count = f'{len(found)} finding{"s" if len(found) != 1 else ""}' if found else "no findings"
    # Collapsed by default: the headline is enough at a glance, the details are one tap away.
    return (f'<details class="card report"><summary><div class="head"><h2>Latest report</h2>'
            f'<span class="meta">{escape(report.get("day", ""))} {escape(report.get("kind", ""))} · '
            f'{count}</span></div>'
            f'<p class="headline">{escape(r.get("headline", ""))}</p></summary>'
            f'{"<ul>" + findings + "</ul>" if findings else ""}'
            f'<p class="meta">{note}Flags come from fixed rules. Each flagged metric has an issue page with '
            'the evidence.</p></details>')


# Sends each picked CSV straight to S3 with the signed POST fields. The S3 key
# is built from the file name exactly like infra/upload_drives.sh, so ingest
# sees raw/vehicle_id=<id>/date=YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.csv.
# The handler puts this script's sha256 in the CSP, so keep it a constant.
# First part: pre-tick a service note's "fix attempt" box when the note's words
# match that issue (FIX_HINTS). Only a suggestion: a box the owner touched is left alone.
UPLOAD_JS = r"""
document.addEventListener("DOMContentLoaded", () => {
  for (const note of document.querySelectorAll("input.note")) {
    const boxes = [...note.form.querySelectorAll("label.fixbox input[data-hint]")];
    for (const b of boxes) b.addEventListener("change", () => { b.dataset.touched = "1"; });
    note.addEventListener("input", () => {
      const t = note.value.toLowerCase();
      for (const b of boxes) {
        if (!b.dataset.touched) b.checked = b.dataset.hint.split("|").some((w) => t.includes(w));
      }
    });
  }
});
const f = document.getElementById("up"), out = document.getElementById("upmsg");
f.addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = [...f.elements.file.files];
  if (!files.length) { out.textContent = "Pick one or more CSV files first."; return; }
  const fields = JSON.parse(f.dataset.fields), prefix = f.dataset.prefix;
  const btn = f.querySelector("button");
  btn.disabled = true;
  const ok = [], skipped = [], failed = [];
  for (const [i, file] of files.entries()) {
    const m = file.name.match(/^(\d{4}-\d{2}-\d{2})[_ ](\d{2}-\d{2}-\d{2})\.csv$/i);
    if (!m) { skipped.push(file.name); continue; }
    const fd = new FormData();
    for (const k in fields) fd.append(k, fields[k]);
    fd.append("key", prefix + "date=" + m[1] + "/" + m[1] + "_" + m[2] + ".csv");
    fd.append("file", file);  // S3 requires the file to be the last field
    out.textContent = "Uploading " + file.name + " (" + (i + 1) + " of " + files.length + ")...";
    try {
      const r = await fetch(f.action, { method: "POST", body: fd });
      (r.ok ? ok : failed).push(file.name);
    } catch (_) { failed.push(file.name); }
  }
  let msg = ok.length + " uploaded.";
  if (skipped.length) msg += " Skipped (name isn't YYYY-MM-DD_HH-MM-SS.csv): " + skipped.join(", ") + ".";
  if (failed.length) msg += " Failed: " + failed.join(", ") + ". Reload the page and try again.";
  if (ok.length) msg += " New trips reach the charts in about a minute; the normal ranges update overnight.";
  out.textContent = msg;
  btn.disabled = false;
  f.reset();
});
"""


def _upload_block(upload):
    if not upload:
        return ""
    return (f'<section class="card"><h2>Upload drives</h2>'
            f'<form id="up" action="{escape(upload["url"])}" method="post" enctype="multipart/form-data" '
            f'data-fields="{escape(json.dumps(upload["fields"]))}" data-prefix="{escape(upload["prefix"])}">'
            '<input type="file" name="file" accept=".csv,text/csv" multiple> '
            '<button type="submit">Upload</button></form>'
            '<p id="upmsg" class="meta" aria-live="polite">Pick the CSVs from your Files folder. '
            'The file name (YYYY-MM-DD_HH-MM-SS.csv) tells DriveWise the drive date. '
            'Re-uploading a file is harmless.</p></section>'
            f'<script>{UPLOAD_JS}</script>')


# Service log (notes like "new spark plugs"), added from the upload-key page.
NOTE_MAX_CHARS = 120
NOTE_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_[0-9a-f]{8}$")
NOTE_MESSAGES = {"added": "Note added.", "deleted": "Note deleted.",
                 "bad": "Not saved: needs a date (not in the future) and a short note."}


def clean_note(date_text, text, today):
    """(date, text) for a valid note, else None. Text is collapsed to one line
    with control characters removed; it is escaped again wherever it is shown."""
    try:
        when = date.fromisoformat((date_text or "").strip())
    except ValueError:
        return None
    text = " ".join("".join(c for c in (text or "") if c.isprintable() or c.isspace()).split())
    if not text or len(text) > NOTE_MAX_CHARS or not date(2000, 1, 1) <= when <= today + timedelta(days=1):
        return None
    return when, text


def clean_fixes(values):
    """The issues a note is tagged as a fix attempt for: known metric names only."""
    return sorted({v for v in values or () if v in METRICS})


def note_marks(notes):
    """[(datetime, number, text)], numbered oldest first so numbers stay put across ranges."""
    ordered = sorted(notes, key=lambda n: (n["date"], n["id"]))
    return [(datetime.fromisoformat(n["date"]).replace(hour=12, tzinfo=timezone.utc), i, n["text"])
            for i, n in enumerate(ordered, start=1)]


# Words in a service note that suggest it is a fix attempt for an issue on this
# parameter. Used only to pre-tick the box; the owner decides (ADR 0010).
FIX_HINTS = {
    "misfires": ("coil", "plug", "spark", "ignition", "misfire", "injector", "boot"),
    "ltft_b1_pct": ("vacuum", "leak", "intake", "maf", "o2", "oxygen", "injector", "fuel", "pcv",
                    "gasket", "hose", "air filter", "purge", "smoke test"),
    "coolant_temp_c": ("thermostat", "coolant", "radiator", "fan", "water pump", "antifreeze", "bleed"),
    "ctrl_module_v": ("battery", "alternator", "terminal", "ground", "belt", "charging"),
    "battery_resistance_mohm": ("battery", "terminal", "charg"),
    "battery_soc_pct": ("battery", "alternator", "terminal", "charg", "parasitic", "drain"),
    "rpm_per_kph": ("atf", "transmission", "fluid", "tcm", "torque converter", "solenoid"),
    "lockup_pct": ("atf", "transmission", "fluid", "tcm", "torque converter", "solenoid"),
    "atf_temp_c": ("atf", "transmission", "fluid", "cooler", "tcm"),
}


def fix_hint(metric):
    """'coil|plug|...' for a metric's checkbox, '' if no words are known."""
    return "|".join(FIX_HINTS.get(metric.split("@")[0], ()))


def _fix_tag(note, issues=()):
    """' · fix for: Cylinder 1 misfires' for a note tagged as a fix attempt."""
    labels = []
    for metric in note.get("fixes") or ():
        issue = pick_issue(issues, metric)
        labels.append(issue_title(issue) if issue else TITLES.get(metric, metric))
    return f' <span class="fixtag">fix for: {escape(", ".join(labels))}</span>' if labels else ""


def _service_card(notes, now, action=None, message=None, issues=()):
    """The notes, newest first. action = the form URL (upload key only) to add or delete.
    With action, each open issue gets a "fix attempt" checkbox on the add form."""
    marks = {n["id"]: num for n, (_, num, _) in zip(sorted(notes, key=lambda n: (n["date"], n["id"])),
                                                      note_marks(notes))}
    rows = []
    for n in sorted(notes, key=lambda n: (n["date"], n["id"]), reverse=True):
        delete = ""
        if action:
            delete = (f'<form class="inline" method="post" action="{escape(action)}">'
                      '<input type="hidden" name="action" value="delete">'
                      f'<input type="hidden" name="id" value="{escape(n["id"])}">'
                      '<button class="x" type="submit" aria-label="Delete note">✕</button></form>')
        rows.append(f'<li><span class="marknum">{marks[n["id"]]}</span> '
                    f'<span>{datetime.fromisoformat(n["date"]):%b %d %Y}: {escape(n["text"])}'
                    f'{_fix_tag(n, issues)}</span>{delete}</li>')
    body = (f'<ul class="notes">{"".join(rows)}</ul>' if rows else
            '<p class="empty">Nothing logged yet. Oil changes, new plugs, new tyres, a new battery: '
            'logging them explains jumps in the charts.</p>')
    add = ""
    if action:
        open_issues = [i for i in visible_issues(issues, now) if i.get("status") == "open"]
        ticks = "".join(f'<label class="fixbox"><input type="checkbox" name="fixes" value="{escape(i["metric"])}" '
                        f'data-hint="{escape(fix_hint(i["metric"]))}"> '
                        f'This is a fix attempt for: <b>{escape(issue_title(i))}</b></label>'
                        for i in open_issues)
        add = (f'<form method="post" action="{escape(action)}"><input type="hidden" name="action" value="add">'
               f'<input type="date" name="date" value="{now:%Y-%m-%d}" required>'
               f'<input class="note" name="note" maxlength="{NOTE_MAX_CHARS}" required '
               f'placeholder="e.g. New spark plugs"><button type="submit">Add</button>{ticks}</form>')
    elif not rows:
        body = '<p class="empty">Nothing logged yet (notes are added from the upload link).</p>'
    msg = f'<p class="meta" role="status">{escape(NOTE_MESSAGES[message])}</p>' if message in NOTE_MESSAGES else ""
    return (f'<section class="card" id="service"><h2>Service log</h2>{msg}{body}{add}'
            '<p class="meta">Each note is a numbered dashed line on every chart.</p></section>')


# Issues: what the nightly rules flagged, kept across nights (baseline.update_issues).
# The main page lists open ones and ones closed in the last ISSUE_KEEP_DAYS; each
# links to an issue page that gathers the evidence in one place. Every number on
# it is computed here from stored data; only the report text comes from Claude.
ISSUE_KEEP_DAYS = 30
ISSUE_CONTEXT_DAYS = 30   # the issue page's charts start this long before the evidence
EVIDENCE_ROWS = 20
BEFORE_TRIPS = 5          # before/after compares a note's last 5 trips before with all trips after
METRICS = {m.name: m for m in bl.MONITORED} | {MISFIRES.name: MISFIRES}
WINDOW_NAMES = {"warm_cruise": "cruise", "warm_highway": "highway", "warm_idle": "idle", "all": "whole trip"}


def issue_cylinders(issue):
    return sorted({int(f["cylinder"]) for f in issue.get("flags", []) if f.get("cylinder") is not None})


def issue_title(issue):
    if issue["metric"] == MISFIRES.name:
        cyl = issue_cylinders(issue)
        if cyl:
            return f"Cylinder {' and '.join(str(c) for c in cyl)} misfires"
    return TITLES.get(issue["metric"], issue["metric"])


def pick_issue(issues, metric, opened=None):
    """The issue for a metric opened at `opened`, or the newest one; None if there is none."""
    mine = [i for i in issues if i.get("metric") == metric and (opened is None or i.get("opened") == opened)]
    return max(mine, key=lambda i: i["opened"]) if mine else None


# Fix verification. A note tagged as a fix attempt for an open issue starts it:
# every trip after the note's day is judged clean or not by a fixed test, and the
# fix counts as verified after VERIFY_TRIPS clean trips in a row. Stricter than
# closing an issue on purpose: an issue closes when the rule stops firing, which
# for misfires can still mean a misfire on 2 of 5 trips.
VERIFY_TRIPS = 5


def fix_notes(issue, notes):
    """Notes tagged as a fix for this issue, dated from the day its evidence
    started to the day it closed, oldest first."""
    first, last = issue["since"][:10], (issue.get("closed") or "9999")[:10]
    return sorted((n for n in notes if issue["metric"] in (n.get("fixes") or ())
                   and first <= n["date"] <= last), key=lambda n: (n["date"], n["id"]))


def misfire_checks(trips):
    """[(start, clean, counts by cylinder)] oldest first: clean = no misfire on any cylinder."""
    logged = sorted((t for t in trips if _cyl_counts(t)), key=lambda t: t["start"])
    return [(_parse(t["start"]), not any(_cyl_counts(t)), _cyl_counts(t)) for t in logged]


def band_checks(points, band):
    """[(start, clean, value)] oldest first: clean = inside the normal range. None without a range."""
    if not band:
        return None
    return [(t, band[0] <= v <= band[1], v) for t, v in sorted(points)]


def _top_cylinder(checks):
    """(cylinder, trips it misfired on) for the cylinder that misfired on the most trips, or None."""
    hits = {}
    for _, _, counts in checks:
        for c, n in enumerate(counts, start=1):
            hits[c] = hits.get(c, 0) + (n > 0)
    best = max(hits.items(), key=lambda kv: (kv[1], -kv[0]), default=(None, 0))
    return best if best[1] else None


def verification(issue, notes, checks):
    """The latest fix attempt and how it's going, or None if no note is tagged.
    {"note", "state": "verified" | "verifying" | "not_confirmed" | "no_range",
     "trips", "streak" (clean trips in a row, newest back), "last_bad", "moved"}.
    moved (misfires only) = (before cylinder, after cylinder, trips) when the
    cylinder that misfired most changed after the note."""
    fixes = fix_notes(issue, notes)
    if not fixes:
        return None
    note = fixes[-1]
    out = {"note": note, "state": "no_range", "trips": 0, "streak": 0, "last_bad": None, "moved": None}
    if checks is None:
        return out
    day = _note_day(note)
    after = [c for c in checks if c[0] >= day + timedelta(days=1)]  # the note's own day is left out
    for c in reversed(after):
        if not c[1]:
            break
        out["streak"] += 1
    bad = [c[0] for c in after if not c[1]]
    out.update(trips=len(after), last_bad=bad[-1] if bad else None,
               state="verified" if out["streak"] >= VERIFY_TRIPS else "not_confirmed" if bad else "verifying")
    if issue["metric"] == MISFIRES.name and after:
        before = _top_cylinder([c for c in checks if c[0] < day][-BEFORE_TRIPS:])
        now_top = _top_cylinder(after)
        if before and now_top and before[0] != now_top[0] and now_top[1] >= 2:
            out["moved"] = (before[0], now_top[0], now_top[1], len(after))
    return out


def verification_text(issue, v):
    """One plain sentence for a verification() result."""
    if v is None:
        return ""
    n = v["note"]
    fix = f'{n["text"]} ({_note_day(n):%b %d})'
    what = "a misfire" if issue["metric"] == MISFIRES.name else "outside the normal range"
    if v["state"] == "no_range":
        text = f"Fix logged: {fix}. It can be checked once this metric has a normal range."
    elif v["state"] == "verified":
        text = f"Fix verified: {v['streak']} clean trips in a row since {fix}."
    elif v["state"] == "not_confirmed":
        text = (f"Fix not confirmed: {fix}, then {what} on {v['last_bad']:%b %d}; "
                f"{v['streak']} clean trip{'s' if v['streak'] != 1 else ''} since.")
    elif v["trips"]:
        text = f"Verifying fix: {fix}. {v['streak']} of {VERIFY_TRIPS} clean trips in a row."
    else:
        text = f"Verifying fix: {fix}. No trips since yet; it needs {VERIFY_TRIPS} clean trips in a row."
    if v.get("moved"):
        was, now_cyl, hit, total = v["moved"]
        text += (f" Since then cylinder {now_cyl} misfired on {hit} of {total} trips, where cylinder {was} "
                 "did before: if parts were swapped between those cylinders, the fault moved with them.")
    return text


def visible_issues(issues, now):
    """Open issues, then ones closed in the last ISSUE_KEEP_DAYS, newest first."""
    keep = [i for i in issues if i.get("status") == "open"
            or (i.get("closed") and _parse(i["closed"]) >= now - timedelta(days=ISSUE_KEEP_DAYS))]
    latest = {}
    for i in sorted(keep, key=lambda i: i["opened"]):
        latest[i["metric"]] = i  # one row per metric: the newest
    newest_first = sorted(latest.values(), key=lambda i: i["opened"], reverse=True)
    return sorted(newest_first, key=lambda i: i.get("status") != "open")  # stable: open ones first


def _issue_status(issue, notes=()):
    """(chip, one line of dates). A closed issue reads "Resolved" when a fix was
    logged while it was open ("resolved after", which is timing, not proof), else
    "Cleared" (it went away with no fix logged)."""
    if issue.get("status") == "open":
        return (f'<span class="chip bad">Open</span>',
                f'evidence since {_parse(issue["since"]):%b %d} · flagged since {_parse(issue["opened"]):%b %d}')
    dates = f'{_parse(issue["since"]):%b %d} to {_parse(issue["closed"]):%b %d}'
    fixes = fix_notes(issue, notes)
    if fixes:
        after = "; ".join(f'{n["text"]} ({_note_day(n):%b %d})' for n in reversed(fixes))
        return '<span class="chip ok">Resolved</span>', f"{dates} · resolved after: {after}"
    return '<span class="chip info">Cleared</span>', f"{dates} · cleared on its own (no fix logged)"


def issue_checks(issue, trips, summaries, base_by_metric, version):
    """Per-trip clean/not-clean for verifying a fix on this issue (misfire_checks or band_checks)."""
    committed = [t for t in trips if int(t.get("summary_version", 1)) == version]
    if issue["metric"] == MISFIRES.name:
        return misfire_checks(committed)
    metric = METRICS.get(issue["metric"])
    b = (base_by_metric.get(issue["metric"]) or {}).get("baseline")
    if metric is None or not b:
        return None
    c, thr = float(b["median"]), float(b["threshold"])
    points = [(_parse(t), v) for t, v in bl.trip_points(trips, summaries, metric, version)]
    return band_checks(points, (c - thr, c + thr))


def _issues_link(issues, href):
    """One line on the main page: open issues by name, or a link to the history."""
    if not issues:
        return ""
    open_ = sorted((i for i in issues if i.get("status") == "open"), key=lambda i: i["opened"], reverse=True)
    if open_:
        names = ", ".join(issue_title(i) for i in open_)
        return (f'<a class="issuelink bad" id="issues" href="{escape(href)}">⚠ {len(open_)} open '
                f'issue{"s" if len(open_) != 1 else ""}: {escape(names)} →</a>')
    return f'<a class="issuelink" id="issues" href="{escape(href)}">No open issues · history →</a>'


def build_issues_page(vehicle_id, issues, trips, summaries, base_items, now, notes=(),
                      link_for=lambda issue: "?", back="?"):
    """Every issue: open ones first with how any fix is going, then the closed
    history newest first, each with what it was resolved after."""
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    base_by_metric = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}

    def row(i):
        chip, when = _issue_status(i, notes)
        v = verification(i, notes, issue_checks(i, trips, summaries, base_by_metric, version))
        fix = f'<p class="verify {v["state"]}">{escape(verification_text(i, v))}</p>' if v else ""
        return (f'<li><div><a href="{escape(link_for(i))}">{escape(issue_title(i))}</a> {chip}</div>'
                f'<p class="meta">{escape(when)}</p>{fix}</li>')

    open_ = sorted((i for i in issues if i.get("status") == "open"), key=lambda i: i["opened"], reverse=True)
    closed = sorted((i for i in issues if i.get("status") != "open"),
                    key=lambda i: i.get("closed") or i["opened"], reverse=True)
    open_html = (f'<ul class="issuelist">{"".join(row(i) for i in open_)}</ul>' if open_
                 else '<p class="empty">Nothing open. The rules are not flagging anything tonight.</p>')
    hist_html = (f'<ul class="issuelist">{"".join(row(i) for i in closed)}</ul>' if closed
                 else '<p class="empty">No closed issues yet.</p>')
    body = (f'<p><a href="{escape(back)}">← {escape(vehicle_id)}</a></p>'
            f'<header><h1>Issues</h1><p class="meta">{len(open_)} open · {len(closed)} closed · '
            f'page built {now:%b %d %H:%M} UTC</p></header>'
            f'<section class="card"><h2>Open</h2>{open_html}</section>'
            f'<section class="card"><h2>History</h2>{hist_html}</section>'
            '<p class="meta">An issue opens the first night a rule flags a metric and closes after '
            f'{bl.CLOSE_AFTER_DAYS + 1} ok nights on different days. To link a repair to an issue, tick '
            '"fix attempt" when adding it to the service log; it then counts as verified after '
            f'{VERIFY_TRIPS} clean trips in a row (for misfires: no misfire on any cylinder; otherwise: inside '
            'the normal range). "Resolved after" means the fix came first, not that it was the cause.</p>')
    return _html(f"Issues · DriveWise {vehicle_id}", body)


def _bars(rows):
    """[(label, count)] as labelled horizontal bars sharing one scale."""
    top = max((n for _, n in rows), default=0)
    if not top:
        return ""
    out = []
    for label, n in rows:
        w = 100 * n / top
        out.append(f'<div class="brow"><span class="blabel">{escape(label)}</span>'
                   f'<svg class="bar" viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true">'
                   f'<rect x="0" y="0" width="{max(w, 1):.1f}" height="8" rx="2"/></svg>'
                   f'<span class="bnum">{n}</span></div>')
    return "".join(out)


# Misfire conditions: each dimension is a list of (label, test on one event).
def _num_in(key, lo=None, hi=None):
    return lambda e: e.get(key) is not None and (lo is None or e[key] >= lo) and (hi is None or e[key] < hi)


# Misfire conditions: (dimension, [(bar label, phrase for the summary, test on one event)]).
MISFIRE_DIMENSIONS = (
    ("Engine", (("cold (under 80 °C)", "with the engine cold", _num_in("coolant_c", hi=80)),
                ("warm", "with the engine warm", _num_in("coolant_c", lo=80)))),
    ("Driving", (("idle", "at idle", lambda e: e.get("state") == "idle"),
                 ("steady", "at a steady speed", lambda e: e.get("state") == "steady"),
                 ("accelerating", "while accelerating", lambda e: e.get("state") == "accelerating"),
                 ("slowing down", "while slowing down", lambda e: e.get("state") == "decelerating"))),
    ("RPM", (("under 1,000", "under 1,000 rpm", _num_in("rpm", hi=1000)),
             ("1,000-2,000", "at 1,000-2,000 rpm", _num_in("rpm", 1000, 2000)),
             ("2,000 and up", "at 2,000 rpm or more", _num_in("rpm", lo=2000)))),
    ("Engine load", (("light (under 30%)", "at light load", _num_in("load_pct", hi=30)),
                     ("medium (30-60%)", "at medium load", _num_in("load_pct", 30, 60)),
                     ("heavy (60% and up)", "at heavy load", _num_in("load_pct", lo=60)))),
    ("Gear", (("park or neutral", "in park or neutral", lambda e: e.get("gear") is not None and e["gear"] < 1),
              ("1st-2nd", "in 1st or 2nd", _num_in("gear", 1, 3)),
              ("3rd-4th", "in 3rd or 4th", _num_in("gear", 3, 5)),
              ("5th-6th", "in 5th or 6th", _num_in("gear", lo=5)))),
    ("Since engine start", (("first 2 min", "in the first 2 minutes", lambda e: e["t_s"] < 120),
                            ("2-15 min", "2-15 minutes after starting", lambda e: 120 <= e["t_s"] < 900),
                            ("after 15 min", "after 15 minutes", lambda e: e["t_s"] >= 900))),
)


def misfire_breakdown(events):
    """{dimension: [(label, misfires)]} weighted by each event's count, plus a
    one-line summary of the clear majorities (at least 60% in one bucket)."""
    total = sum(int(e["n"]) for e in events)
    table, said = {}, []
    for dim, buckets in MISFIRE_DIMENSIONS:
        counts = [(label, phrase, sum(int(e["n"]) for e in events if test(e))) for label, phrase, test in buckets]
        table[dim] = [(label, n) for label, _, n in counts]
        _, phrase, n = max(counts, key=lambda c: c[2])
        if total and n / total >= 0.6:
            said.append(f"{n} {phrase}")
    return table, total, said


def _events_for(trips, cyl, start, end):
    out = []
    for t in trips:
        when = _parse(t["start"])
        if start <= when <= end:
            out += [e for e in (t.get("misfires") or {}).get("events", []) if int(e.get("cyl", 0)) == cyl]
    return out


def _misfire_conditions_card(trips, cyl, span):
    events = _events_for(trips, cyl, *span)
    head = '<section class="card"><h2>When it happens</h2>'
    if not events:
        return (head + '<p class="empty">No per-misfire details for these trips yet. They are recorded for '
                'trips ingested since the issue view was added; run reprocess to fill in older ones.</p></section>')
    table, total, said = misfire_breakdown(events)
    says = (f"Of {total} cylinder {cyl} misfire{'s' if total != 1 else ''}: {', '.join(said)}."
            if said else f"{total} cylinder {cyl} misfires, with no clear pattern yet.")
    blocks = "".join(f'<div class="dim"><p class="meta">{dim}</p>{_bars([r for r in rows if r[1]] or rows)}</div>'
                     for dim, rows in table.items() if any(n for _, n in rows))
    return (head + f'<p class="says">{escape(says)}</p><div class="dims">{blocks}</div>'
            '<p class="meta">Conditions are read within a few seconds of each misfire. How to read it: '
            'ignition faults (coil, plug) tend to show under load and when accelerating; misfires mostly '
            'at idle or light load point more toward fuelling or an air leak. Misfires counted before a '
            'recording started are placed at its first reading.</p></section>')


def _cyl_counts(trip):
    return [int(c) for c in (trip.get("misfires") or {}).get("emission_cyl", [])]


def _note_day(note):
    return datetime.fromisoformat(note["date"]).replace(tzinfo=timezone.utc)


def _before_after_card(notes, span, now, misfire_cyl=None, trips=(), points=(), band=None, unit="", param=""):
    """Each service log note from the issue's start on: the last BEFORE_TRIPS trips
    before it vs every trip after it. Trips on the note's own day are left out
    (the note has no time of day)."""
    marks = {n["id"]: num for n, (_, num, _) in zip(sorted(notes, key=lambda n: (n["date"], n["id"])),
                                                      note_marks(notes))}
    start = span[0].replace(hour=0, minute=0, second=0, microsecond=0)
    picked = [n for n in sorted(notes, key=lambda n: n["date"]) if _note_day(n) >= start]
    head = '<section class="card"><h2>Before and after</h2>'
    if not picked:
        return (head + '<p class="empty">Nothing in the service log since this started. Log a repair or a '
                'test (for example "swapped coils 1 and 2") and this compares the trips before and after it.'
                '</p></section>')
    rows = []
    for n in picked:
        day = _note_day(n)
        before_t, after_t = (lambda w: w < day), (lambda w: w >= day + timedelta(days=1))
        if misfire_cyl:
            logged = [t for t in trips if (t.get("misfires") or {}).get("emission_cyl")]
            before = sorted((t for t in logged if before_t(_parse(t["start"]))),
                            key=lambda t: t["start"])[-BEFORE_TRIPS:]
            after = [t for t in logged if after_t(_parse(t["start"]))]

            def share(ts):
                hit = sum(_cyl_counts(t)[misfire_cyl - 1] > 0 for t in ts if len(_cyl_counts(t)) >= misfire_cyl)
                return f"cylinder {misfire_cyl} misfired on {hit} of {len(ts)}"
            text = f"Last {len(before)} trips before: {share(before)}." if before else "No trips before it."
            if after:
                cyl = [sum(c) for c in zip(*(_cyl_counts(t) for t in after))]
                text += f" After ({len(after)} trips): {share(after)}; misfires by cylinder " + " · ".join(
                    f"{i + 1}: {c}" for i, c in enumerate(cyl)) + "."
            else:
                text += " No trips after it yet."
        else:
            before = [v for w, v in points if before_t(w)][-BEFORE_TRIPS:]
            after = [v for w, v in points if after_t(w)]
            text = (f"Last {len(before)} trips before: median {_fmt_for(param, median(before))} {unit}."
                    if before else "No trips before it.")
            if after:
                m = median(after)
                where = ""
                if band:
                    where = " (within normal)" if band[0] <= m <= band[1] else " (still outside normal)"
                text += f" After ({len(after)} trips): median {_fmt_for(param, m)} {unit}{where}."
            else:
                text += " No trips after it yet."
        rows.append(f'<li><span class="marknum">{marks[n["id"]]}</span> <span><b>{day:%b %d}: '
                    f'{escape(n["text"])}</b><br>{escape(text)}</span></li>')
    return (head + f'<ul class="notes ba">{"".join(rows)}</ul>'
            '<p class="meta">Trips on the day of a note are left out, since the note has no time of day.</p></section>')


def _other_windows_card(metric, base_by_metric, units):
    """The same sensor in its other driving conditions: where the change shows up."""
    sibs = [m for m in bl.MONITORED if m.param == metric.param]
    if len(sibs) < 2:
        return ""
    unit = units.get(metric.param, "")
    rows = []
    for m in sibs:
        b = base_by_metric.get(m.name) or {}
        latest = (b.get("latest") or {}).get("value")
        recent = b.get("recent_median")
        bb = b.get("baseline") or {}
        normal = (f"{_fmt(float(bb['median']))} ± {_fmt(float(bb['threshold']))}" if bb else "learning")
        status = {"flagged": "⚠ flagged", "ok": "✓ ok"}.get(b.get("status"), "…")
        cell = lambda v: f"{_fmt_for(m.param, float(v))}" if v is not None else "–"
        here = ' class="here"' if m.name == metric.name else ""
        rows.append(f'<tr{here}>'
                    f'<td>{WINDOW_NAMES.get(m.window, m.window)}</td><td>{cell(recent)}</td>'
                    f'<td>{cell(latest)}</td><td>{normal}</td><td>{status}</td></tr>')
    return ('<section class="card"><h2>Same sensor, other conditions</h2>'
            f'<table><tr><th>Where</th><th>Last 3</th><th>Latest</th><th>Normal ({escape(unit)})</th><th></th></tr>'
            f'{"".join(rows)}</table><p class="meta">Last 3 = median of the last 3 trips. A change in one '
            'condition only narrows the cause (fuel trim rising at idle but not cruise points to a vacuum '
            'leak, for example).</p></section>')


def _explanation_card(report, metric):
    r = (report or {}).get("report") or {}
    f = next((f for f in r.get("findings", []) if f.get("metric") == metric), None)
    if not f:
        return ""
    causes = "".join(f"<li>{escape(c)}</li>" for c in f.get("likely_causes", []))
    note = "" if report.get("written_by") != "rules" else " (rule text only, no summary that night)"
    return (f'<section class="card"><div class="head"><h2>Explanation</h2>'
            f'<span class="meta">{escape(report.get("day", ""))} report{note}</span></div>'
            f'<p>{escape(f.get("explanation", ""))}</p>'
            f'{"<p class=meta>Likely causes, most likely first</p><ol>" + causes + "</ol>" if causes else ""}'
            f'<p><i>Next check:</i> {escape(f.get("next_check", ""))}</p></section>')


def trip_context(trips, summaries, version):
    """{trip start: (outside °C or None, average moving speed km/h or None)}, so an
    evidence row can show whether a cold day or a highway run explains it."""
    keyed = [t for t in trips if "trip_id" in t]
    outside = {_parse(t): v for t, v in bl.trip_points(keyed, summaries, CONTEXT[-1], version)}
    out = {}
    for t in trips:
        when = _parse(t["start"])
        speed = (t.get("driving") or {}).get("avg_moving_kph")
        out[when] = (outside.get(when), float(speed) if speed is not None else None)
    return out


def _context_cells(ctx, when):
    o, kph = ctx.get(when, (None, None))
    return (f'<td>{f"{o:.0f} °C" if o is not None else "–"}</td>'
            f'<td>{f"{kph:.0f}" if kph is not None else "–"}</td>')


def _chart_start(t0, points):
    """Don't spend half the chart on days before the data starts."""
    return max(t0, points[0][0] - timedelta(days=1)) if points else t0


def _html(title, body):
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">'
            f'<title>{escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>')


def _tried_card(issue, now, action, message=None):
    """Upload link only, open issues only: log a fix attempt for this issue in one step.
    It is an ordinary service log note with this issue ticked (see verification())."""
    msg = f'<p class="meta" role="status">{escape(NOTE_MESSAGES[message])}</p>' if message in NOTE_MESSAGES else ""
    return (f'<section class="card" id="tried"><h2>Tried something?</h2>{msg}'
            f'<form method="post" action="{escape(action)}"><input type="hidden" name="action" value="add">'
            f'<input type="hidden" name="fixes" value="{escape(issue["metric"])}">'
            f'<input type="hidden" name="issue" value="{escape(issue["metric"])}">'
            f'<input type="date" name="date" value="{now:%Y-%m-%d}" required>'
            f'<input class="note" name="note" maxlength="{NOTE_MAX_CHARS}" required '
            'placeholder="e.g. Swapped coils 1 and 2"><button type="submit">Log it</button></form>'
            f'<p class="meta">Saved to the service log as a fix attempt for this issue. The next trips are '
            f'checked, and it counts as verified after {VERIFY_TRIPS} clean trips in a row.</p></section>')


# Claude on the page (ADR 0011): upload link only, on demand, capped per day.
AI_MESSAGES = {"advised": "Next step updated.",
               "ai_error": "Claude couldn't answer just now. Try again in a minute.",
               "ai_limit": "Today's limit for AI calls is used up. Try again tomorrow."}


# Tuning (ADR 0012): the rules' settings, the monthly review's proposals, the change log.
TUNING_MESSAGES = {"reviewed": "Review finished.", "review_early": "Not enough trips for a review yet.",
                   "tune_accepted": "Accepted. It takes effect at tonight's run (11:00 UTC).",
                   "tune_dismissed": "Dismissed.", "tune_reset": "Back to the default from tonight's run.",
                   "tune_bad": "That change isn't available any more."}
SETTING_UNITS = {"ltft_b1_pct": "%", "coolant_temp_c": "°C", "ctrl_module_v": "V",
                 "battery_resistance_mohm": "mΩ", "battery_soc_pct": "%", "rpm_per_kph": "rpm per km/h"}
SETTING_LABELS = {"floor": "Smallest change flagged", "min_trips": "Misfire trips needed (of 5)"}


def _setting_text(metric, setting, value):
    unit = "" if setting == "min_trips" else SETTING_UNITS.get(metric.split("@")[0], "")
    return f"{round(float(value), 3):g} {unit}".strip()  # exact: 0.15 V must not show as 0.1


def _proposal(p, action):
    title = TITLES.get(p["metric"], p["metric"])
    change = (f'{escape(SETTING_LABELS.get(p["setting"], p["setting"]))}: '
              f'{escape(_setting_text(p["metric"], p["setting"], p["current"]))} → '
              f'<b>{escape(_setting_text(p["metric"], p["setting"], p["proposed"]))}</b>')
    warn = (p.get("backtest") or {}).get("would_miss_real")
    status = p.get("status", "pending")
    if status == "pending" and action:
        buttons = "".join(f'<form class="inline" method="post" action="{escape(action)}">'
                          f'<input type="hidden" name="action" value="{a}"><input type="hidden" name="pid" '
                          f'value="{escape(p["id"])}"><button type="submit"{cls}>{label}</button></form> '
                          for a, label, cls in (("tune_accept", "Accept", ""), ("tune_dismiss", "Dismiss", ' class="quiet"')))
        foot = f'<div class="actions">{buttons}</div>'
    else:
        foot = f'<p class="meta">{escape(status.capitalize())}</p>'
    return (f'<li class="proposal"><div><b>{escape(title)}</b></div><p>{change}</p>'
            f'<p>{escape(p.get("reason", ""))}</p>'
            f'<p class="meta{" bad" if warn else ""}">{escape(p.get("backtest_text", ""))}</p>{foot}</li>')


def build_tuning_page(vehicle_id, review, config, now, back="?", action=None, message=None, can_review=False):
    """The rules' tunable settings, the latest monthly review, and every change made."""
    msg = message if message in TUNING_MESSAGES else message if message in AI_MESSAGES else None
    msg_html = (f'<p class="meta" role="status">{escape(TUNING_MESSAGES.get(msg) or AI_MESSAGES.get(msg))}</p>'
                if msg else "")
    run = ""
    if can_review and action:
        run = (f'<form method="post" action="{escape(action)}"><input type="hidden" name="action" value="review">'
               '<button type="submit">Run review now</button></form>'
               '<p class="meta">Takes up to a minute and uses one of today\'s AI calls.</p>')
    if review:
        props = review.get("proposals") or []
        dropped = review.get("rejected") or []
        insights = "".join(f"<li>{escape(i)}</li>" for i in review.get("insights") or [])
        review_html = (f'<p class="meta">{escape(_when_text(review.get("created_at"), "%b %d %Y"))} · '
                       f'{int(review.get("trips", 0))} trips</p>{_paras(review.get("summary"))}'
                       + (f'<h3 class="sub">Noticed</h3><ul class="insights">{insights}</ul>' if insights else "")
                       + '<h3 class="sub">Proposed changes</h3>'
                       + (f'<ul class="proposals">{"".join(_proposal(p, action) for p in props)}</ul>' if props
                          else '<p class="empty">No changes proposed.</p>')
                       + (f'<p class="meta">{len(dropped)} more dropped for being outside what can be tuned.</p>'
                          if dropped else ""))
    else:
        review_html = '<p class="empty">No review yet. One runs on the 1st of each month.</p>'
    settings, rows = config.get("settings") or {}, []
    for metric, opts in bl.tunable().items():
        for setting, (default, lo, hi) in opts.items():
            now_v = settings.get(metric, {}).get(setting)
            reset = ""
            if now_v is not None and action:
                reset = (f'<form class="inline" method="post" action="{escape(action)}">'
                         '<input type="hidden" name="action" value="tune_reset">'
                         f'<input type="hidden" name="metric" value="{escape(metric)}">'
                         f'<input type="hidden" name="setting" value="{escape(setting)}">'
                         '<button class="quiet" type="submit">Reset</button></form>')
            shown = _setting_text(metric, setting, now_v if now_v is not None else default)
            rows.append(f'<tr><td>{escape(TITLES.get(metric, metric))}<br><span class="meta">'
                        f'{escape(SETTING_LABELS[setting])}</span></td>'
                        f'<td>{"<b>" + escape(shown) + "</b> (tuned)" if now_v is not None else escape(shown)}'
                        f'{reset}</td><td class="meta">{escape(_setting_text(metric, setting, lo))} to '
                        f'{escape(_setting_text(metric, setting, hi))}</td></tr>')
    log = "".join(f'<li>{escape(_when_text(e.get("at"), "%b %d %Y"))}: {escape(TITLES.get(e.get("metric"), str(e.get("metric"))))}, '
                  f'{escape(SETTING_LABELS.get(e.get("setting"), str(e.get("setting"))).lower())} '
                  f'{escape(_setting_text(str(e.get("metric")), str(e.get("setting")), e.get("from", 0)))} → '
                  f'{escape(_setting_text(str(e.get("metric")), str(e.get("setting")), e.get("to", 0)))} '
                  f'<span class="meta">({escape(str(e.get("why", "")))})</span></li>'
                  for e in reversed(config.get("log") or []))
    body = (f'<p><a href="{escape(back)}">← {escape(vehicle_id)}</a></p>'
            f'<header><h1>Tuning</h1><p class="meta">How sensitive the rules are · page built '
            f'{now:%b %d %H:%M} UTC</p></header>{msg_html}'
            f'<section class="card" id="review"><h2>Latest review</h2>{review_html}{run}</section>'
            f'<section class="card"><h2>Settings</h2><table><tr><th>Rule</th><th>Now</th><th>Allowed</th></tr>'
            f'{"".join(rows)}</table></section>'
            f'<section class="card"><h2>Changes</h2>'
            f'{"<ul class=notes>" + log + "</ul>" if log else "<p class=empty>No changes yet: every rule uses its default.</p>"}'
            '</section>'
            '<p class="meta">Once a month, code replays the rules over every trip and collects how each one '
            'behaved. Claude reads that and may propose a setting change; code then replays the history with '
            'the proposed value to show what it would have flagged and missed. Nothing changes until you accept '
            'it. Fixed safety limits can\'t be tuned, and every setting stays inside the allowed range.</p>')
    return _html(f"Tuning · DriveWise {vehicle_id}", body)


def _when_text(iso, fmt):
    try:
        return f"{_parse(str(iso)):{fmt}}"
    except (TypeError, ValueError):
        return ""


def _paras(text):
    """Model text as escaped paragraphs: blank line = new paragraph, newline = <br>."""
    blocks = [b.strip() for b in str(text or "").replace("\r", "").split("\n\n") if b.strip()]
    return "".join(f'<p>{"<br>".join(escape(line) for line in b.splitlines())}</p>' for b in blocks)


def _next_step_card(issue, advice, current_fp, action):
    """The saved suggestion (written by Claude from this page's evidence), and, given
    action (upload link with AI on), a button to write or refresh it."""
    if not advice and not (action and issue.get("status") == "open"):
        return ""
    body = ""
    if advice:
        stale = advice.get("fingerprint") != current_fp
        when = _when_text(advice.get("created_at"), "%b %d")
        body = (f'<div class="advice">{_paras(advice.get("text"))}</div>'
                f'<p class="meta">Suggested {escape(when)} from the evidence on this page.'
                + (' <b class="bad">Written before the latest evidence: update it.</b>' if stale else "") + '</p>')
    button = ""
    if action and issue.get("status") == "open":
        label = "Update suggestion" if advice else "Suggest next step"
        button = (f'<form method="post" action="{escape(action)}"><input type="hidden" name="action" value="advise">'
                  f'<input type="hidden" name="issue" value="{escape(issue["metric"])}">'
                  f'<button type="submit">{label}</button></form>')
    return (f'<section class="card" id="next"><div class="head"><h2>Next step</h2><span class="chip info">AI</span></div>'
            f'{body or "<p class=empty>No suggestion yet.</p>"}{button}'
            '<p class="meta">Written by Claude from the evidence above. The rules decide what is flagged; this only '
            'suggests what to check next.</p></section>')


def build_issue_page(vehicle_id, issue, trips, summaries, base_items, report, now, notes=(),
                     back="?", action=None, message=None, advice=None, advice_fp=None, can_advise=False):
    """One issue's evidence page. issue = an ISSUE item (baseline.update_issues).
    action = the note form URL (upload link only): adds the "Tried something?" box
    while the issue is open."""
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    committed = [t for t in trips if int(t.get("summary_version", 1)) == version]
    base_by_metric = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}
    units = _units(summaries)
    metric = METRICS.get(issue["metric"])
    title = issue_title(issue)
    since = _parse(issue["since"])
    end = _parse(issue["closed"]) if issue.get("closed") else now
    span = (since, end)
    t0, t1 = since - timedelta(days=ISSUE_CONTEXT_DAYS), now
    marks = note_marks(notes)
    chip, when = _issue_status(issue, notes)
    v = verification(issue, notes, issue_checks(issue, trips, summaries, base_by_metric, version))
    verify = f'<p class="verify {v["state"]}">{escape(verification_text(issue, v))}</p>' if v else ""
    tried = _tried_card(issue, now, action, message if message in NOTE_MESSAGES else None) \
        if action and issue.get("status") == "open" else ""
    ai_msg = f'<p class="meta" role="status">{escape(AI_MESSAGES[message])}</p>' if message in AI_MESSAGES else ""
    next_card = _next_step_card(issue, advice, advice_fp, action if can_advise else None)
    ctx = trip_context(committed, summaries, version)
    base = base_by_metric.get(issue["metric"]) or {}
    current = base if base.get("status") == "flagged" else {"status": "flagged", "flags": issue.get("flags", [])}

    if metric is None:  # monitored once, not any more
        body = (f'<p class="says">This metric is no longer monitored.</p>')
        return _html(f"{title} · DriveWise", f'<p><a href="{escape(back)}">← Back</a></p><h1>{escape(title)}</h1>{body}')

    if metric is MISFIRES:
        cyl = (issue_cylinders(issue) or [1])[0]
        logged = sorted((t for t in committed if _cyl_counts(t)), key=lambda t: t["start"])
        points = [(_parse(t["start"]), float(_cyl_counts(t)[cyl - 1])) for t in logged
                  if len(_cyl_counts(t)) >= cyl and _parse(t["start"]) >= t0]
        unit, band = "misfires", None
        t0 = _chart_start(t0, points)
        says = describe(MISFIRES, points, current, "", None, None)
        chart = svg_chart(points, t0, t1, unit=unit, label=title, marks=marks, period=span, smooth=False)
        ev_rows = "".join(
            f'<tr><td>{_parse(t["start"]):%b %d %H:%M}</td>'
            f'<td>{" · ".join(str(c) for c in _cyl_counts(t))}</td>'
            f'<td>{len([e for e in (t.get("misfires") or {}).get("events", []) if int(e.get("cyl", 0)) == cyl and e.get("coolant_c") is not None and e["coolant_c"] < 80])}</td>'
            f'{_context_cells(ctx, _parse(t["start"]))}</tr>'
            for t in reversed(logged) if _parse(t["start"]) >= since)
        evidence = ('<section class="card"><h2>Trips since it started</h2>'
                    '<table><tr><th>Trip (UTC)</th><th>By cylinder 1 · 2 · 3 · 4</th><th>Cold*</th>'
                    f'<th>Outside</th><th>km/h</th></tr>{ev_rows}</table>'
                    f'<p class="meta">*Cylinder {cyl} misfire events with the engine under 80 °C. '
                    'km/h = average while moving.</p></section>')
        conditions = _misfire_conditions_card(committed, cyl, span)
        before_after = _before_after_card(notes, span, now, misfire_cyl=cyl, trips=committed)
    else:
        unit = units.get(metric.param, "")
        points = [(_parse(t), v) for t, v in bl.trip_points(trips, summaries, metric, version)]
        b = base.get("baseline")
        band = None
        if b:
            c, thr = float(b["median"]), float(b["threshold"])
            band = (c - thr, c + thr, c)
        says = describe(metric, points, current, unit, band, None)
        shown = [(t, v) for t, v in points if t >= t0]
        t0 = _chart_start(t0, shown)
        chart = svg_chart(shown, t0, t1, band, (metric.low, metric.high), unit, title, marks=marks, period=span)
        rows = []
        for t, v in reversed([(t, v) for t, v in points if t >= since][-EVIDENCE_ROWS:]):
            vs = f"{v - band[2]:+.{DECIMALS.get(metric.param, 1)}f}" if band else "–"
            out = band and not (band[0] <= v <= band[1])
            rows.append(f'<tr{" class=out" if out else ""}><td>{t:%b %d %H:%M}</td>'
                        f'<td>{_fmt_for(metric.param, v)} {escape(unit)}</td><td>{vs}</td>'
                        f'{_context_cells(ctx, t)}</tr>')
        evidence = ('<section class="card"><h2>Trips since it started</h2>'
                    '<table><tr><th>Trip (UTC)</th><th>Value</th><th>vs normal</th><th>Outside</th>'
                    f'<th>km/h</th></tr>{"".join(rows)}</table>'
                    '<p class="meta">Red rows are outside the normal range. Outside temperature and average '
                    'speed while moving help tell a cold day or a highway run from a real change.</p></section>')
        conditions = _other_windows_card(metric, base_by_metric, units)
        before_after = _before_after_card(notes, span, now, points=points, band=band, unit=unit,
                                          param=metric.param)

    summary = (f'<section class="card"><div class="head"><h2>What the rules see</h2></div>'
               f'<p class="says">{escape(says)}{_outside_html(current)}</p>{chart}'
               '<p class="meta">Shaded = the issue period. Numbered dashed lines = service log entries.</p>'
               f'{_info_popover(metric, title, "")}</section>')
    body = (f'<p><a href="{escape(back)}">← {escape(vehicle_id)}</a></p>'
            f'<header><h1>{escape(title)}</h1><p class="meta">{escape(when)}</p>{chip}{verify}</header>'
            f'{ai_msg}{next_card}{tried}{summary}{_explanation_card(report, issue["metric"])}<div class="cols">{conditions}{before_after}</div>'
            f'{evidence}<p class="meta">Every number here comes from the stored trip data and the fixed rules; '
            'only the explanation is written by the AI. Rules: docs/decisions/0005.</p>')
    return _html(f"{title} · DriveWise {vehicle_id}", body)


CSS = """
:root{color-scheme:light;--bg:#f6f6f4;--surface:#fff;--text:#191919;--muted:#666;--grid:#e4e4e4;
--series:#257de0;--band:#257de0;--good:#008a17;--bad:#dc3c3d;--info:#666;
--c1:#257de0;--c2:#f47230;--c3:#00b894;--c4:#f2a600}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#111;--surface:#191919;--text:#efefef;
--muted:#9c9c9c;--grid:#2e2e2e;--series:#338ced;--band:#338ced;--good:#0aac23;--bad:#eb6263;--info:#9c9c9c;
--c1:#338ced;--c2:#e76624;--c3:#00a888;--c4:#d28e05}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--text)}
main{max-width:1180px;margin:0 auto;padding:12px;overflow-wrap:anywhere}
.cols{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:10px;align-items:start}
.cols .card{margin:0}
header h1{font-size:20px;margin:8px 0 2px}.meta{color:var(--muted);font-size:13px}
nav{display:flex;gap:6px;margin:10px 0;flex-wrap:wrap}
nav a{padding:6px 12px;border-radius:16px;border:1px solid var(--grid);color:var(--text);text-decoration:none;font-size:14px}
nav a.on{background:var(--text);color:var(--surface)}
.card{background:var(--surface);border-radius:12px;padding:12px 14px;margin:10px 0}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}
h2{font-size:16px;margin:0}h3{font-size:14px;color:var(--muted);margin:22px 4px 4px;text-transform:uppercase;letter-spacing:.04em}
.facts{margin:4px 0;color:var(--muted);font-size:13px}.headline{font-weight:600}
.chip{font-size:12px;padding:2px 8px;border-radius:10px;border:1px solid currentColor;white-space:nowrap}
.chip.ok{color:var(--good)}.chip.bad{color:var(--bad)}.chip.info{color:var(--info)}
svg{width:100%;height:auto;display:block}
.grid{stroke:var(--grid);stroke-width:1}.tick{fill:var(--muted);font-size:10px}
.band{fill:var(--band);opacity:.14}.center{stroke:var(--band);stroke-width:1;stroke-dasharray:4 3;opacity:.7}
.limit{stroke:var(--bad);stroke-width:1;stroke-dasharray:5 4;opacity:.7}
.line{fill:none;stroke:var(--series);stroke-width:2;opacity:.35}
.dot{fill:var(--series);stroke:var(--surface);stroke-width:2}.dot.out{fill:var(--bad)}
.line.smooth{opacity:1;stroke-linejoin:round;stroke-linecap:round}.dot.faint{opacity:.45}
.more{background:none;border:0;padding:4px 0;margin-top:4px;color:var(--muted);font-size:13px;cursor:pointer}
.more::before{content:"ⓘ ";}
.pop{border:0;border-radius:14px;padding:14px 16px;width:min(420px,92vw);max-height:75vh;overflow:auto;
background:var(--surface);color:var(--text);font-size:14px;box-shadow:0 10px 40px rgba(0,0,0,.35)}
.pop::backdrop{background:rgba(0,0,0,.45)}
.pophead{display:flex;justify-content:space-between;align-items:center;gap:8px;position:sticky;top:-14px;
background:var(--surface);padding:4px 0}
.close{background:none;border:0;color:var(--muted);font-size:18px;padding:4px 8px;cursor:pointer}
table{border-collapse:collapse;margin-top:6px}td,th{padding:2px 12px 2px 0;text-align:left}
.empty{color:var(--muted);font-size:13px}
.issues{margin:4px 0 8px;padding-left:18px;font-size:13px}.issues li{margin:2px 0}
.mark{stroke:var(--muted);stroke-width:1;stroke-dasharray:2 3}.marknum{fill:var(--muted);font-size:10px;font-weight:600}
.notes{list-style:none;margin:6px 0;padding:0}.notes li{display:flex;align-items:center;gap:6px;margin:3px 0}
.notes .marknum{color:var(--muted);font-size:12px;min-width:1.2em}
form.inline{display:inline;margin:0 0 0 auto}.x{background:none;color:var(--muted);padding:2px 8px;font-size:14px}
input.note{flex:1;min-width:10em;font-size:15px;padding:6px}input[type=date]{font-size:15px;padding:5px}
.says{margin:6px 0 2px}
.trend{stroke:var(--text);stroke-width:2;opacity:.55;stroke-linecap:round}
.spark{fill:none;stroke:var(--series);stroke-width:1.5;vector-effect:non-scaling-stroke}
.sparksvg{height:26px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px;margin:10px 0;align-items:start}
.tile{background:var(--surface);border-radius:10px;padding:8px 10px;color:var(--text);text-decoration:none;display:block}
.tname{display:block;font-size:12px;color:var(--muted)}.tval{display:block;font-weight:600;margin:2px 0 4px}
.ok{color:var(--good)}.bad{color:var(--bad)}.info{color:var(--info)}
.kpis{display:grid;grid-template-columns:repeat(auto-fill,minmax(88px,1fr));gap:8px 12px;margin:8px 0}
.split{width:100%;height:14px;display:block;margin:4px 0}
.seg{stroke:none}.s1{fill:var(--c1);background:var(--c1)}.s2{fill:var(--c2);background:var(--c2)}
.s3{fill:var(--c3);background:var(--c3)}.s4{fill:var(--c4);background:var(--c4)}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:13px;margin:4px 0 8px}
.legend b{font-weight:600}.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px}
form{margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=file]{flex:1;min-width:0;font-size:14px}
button{padding:8px 18px;border-radius:16px;border:0;background:var(--series);color:#fff;font-size:15px}
button:disabled{opacity:.5}
a{color:var(--series)}
nav.jump{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 2px}nav.jump a{font-size:13px;padding:3px 10px;border:1px solid var(--grid);border-radius:14px;color:var(--muted);text-decoration:none}
details.section>summary{list-style:none;cursor:pointer;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
details.section>summary::-webkit-details-marker{display:none}details.section>summary h3::after{content:" ▸"}
details.section[open]>summary h3::after{content:" ▾"}
details.report>summary{list-style:none;cursor:pointer}details.report>summary::-webkit-details-marker{display:none}
details.report>summary .head h2::after{content:" ▸";color:var(--muted);font-weight:400}
details.report[open]>summary .head h2::after{content:" ▾"}
.tempnote{color:var(--muted)}
.issuespan{fill:var(--bad);opacity:.07}
.issuelist{list-style:none;margin:6px 0;padding:0}.issuelist li{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px;margin:6px 0}
.issuelist a{font-weight:600}.issuelist li{display:block}.issuelist li p{margin:2px 0}
.issuelink{display:block;margin:8px 0;padding:10px 12px;border:1px solid var(--grid);background:var(--surface);border-radius:10px;font-weight:600;text-decoration:none}
.issuelink.bad{color:var(--bad);border-color:currentColor}
.verify{margin:6px 0;font-size:14px}.verify.verified{color:var(--good)}.verify.not_confirmed{color:var(--bad)}
.fixtag{font-size:12px;color:var(--muted)}.fixbox{display:block;margin:6px 0;font-size:14px}
.advice p{margin:6px 0;line-height:1.45}
.proposals,.insights{padding-left:0;list-style:none}.proposal{border-top:1px solid var(--grid);padding:8px 0}
.proposal p{margin:4px 0}h3.sub{font-size:14px;margin:12px 0 4px;text-transform:none;letter-spacing:0}
button.quiet{background:transparent;color:var(--text);border:1px solid var(--grid)}.actions{margin-top:6px}
.dims{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:4px 16px}
.dim .meta{margin:8px 0 2px}
.brow{display:grid;grid-template-columns:9.5em minmax(0,1fr) 2em;align-items:center;gap:6px;font-size:13px;margin:2px 0}
.bar{height:8px;width:100%}.bar rect{fill:var(--series)}.bnum{text-align:right;font-weight:600}
.ba li{align-items:flex-start}
tr.out td{color:var(--bad)}tr.here td{font-weight:600}
"""


def build_page(vehicle_id, trips, summaries, base_items, report, now, range_key=DEFAULT_RANGE,
               link=lambda **kw: "?", vehicles=(), upload=None, notes=(), note_message=None, issues=()):
    """Return the full HTML page. link(r=..., v=...) builds a URL that keeps the access key.
    upload = handler.upload_form() output to show the upload card (and the
    service log's add/delete forms), or None. notes = [{"id", "date", "text"}].
    issues = ISSUE items: a one-line link to the Issues page, and fix-attempt ticks on the note form."""
    range_key = range_key if range_key in RANGES else DEFAULT_RANGE
    days = RANGES[range_key][1]
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    base_by_metric = {f'{b["param"]}@{b["window"]}': b for b in base_items if "param" in b}
    units = _units(summaries)

    all_points = {}
    for m in list(bl.MONITORED) + CONTEXT:
        pts = [(_parse(t), v) for t, v in bl.trip_points(trips, summaries, m, version)]
        if days:
            pts = [(t, v) for t, v in pts if t >= now - timedelta(days=days)]
        all_points[m.name] = pts
    starts = [t for pts in all_points.values() for t, _ in pts]
    t0 = now - timedelta(days=days) if days else (min(starts) if starts else now - timedelta(days=30))
    if starts:  # don't spend most of a 90-day or 1-year chart on weeks before the first drive
        t0 = max(t0, min(starts) - timedelta(days=1))
    t1 = now

    committed = [t for t in trips if int(t.get("summary_version", 1)) == version]
    last = max((t["start"] for t in committed), default=None)
    flagged = [b for b in base_items if b.get("status") == "flagged"]
    has_open = any(i.get("status") == "open" for i in issues)
    # The open-issues line says the same thing, by name and clickable: no second warning.
    overall = ("" if flagged and has_open
               else f'<span class="chip bad">⚠ {len(flagged)} metric{"s" if len(flagged) != 1 else ""} flagged</span>'
               if flagged else '<span class="chip ok">✓ Everything normal</span>')

    nav = "".join(f'<a class="{"on" if k == range_key else ""}" href="{escape(link(r=k, v=vehicle_id))}">'
                  f'{label}</a>' for k, (label, _) in RANGES.items())
    other = "".join(f' · <a href="{escape(link(r=range_key, v=v))}">{escape(v)}</a>'
                    for v in vehicles if v != vehicle_id)

    marks = note_marks(notes)

    def cards(metrics, monitored, extra=""):
        return '<div class="cols">' + "".join(_card(m, all_points[m.name], base_by_metric.get(m.name),
                             units.get(m.param, ""), t0, t1, monitored, marks=marks)
                             for m in metrics) + extra + "</div>"

    tiles = (_misfire_tile(committed, days, now, base_by_metric.get(MISFIRES.name))
             + "".join(_tile(m, all_points[m.name], base_by_metric.get(m.name), units.get(m.param, ""))
                       for m in bl.MONITORED))
    driving_cards = "".join(
        _card(m, _driving_points(committed, m.param, days, now), None,
              {"distance_km": "km", "top_speed_kph": "km/h"}[m.param], t0, t1, False, show_trend=False,
              marks=marks)
        for m in DRIVING)
    driving_cards += "".join(
        _card(m, _driving_points(committed, m.param, days, now, field="warmup"), None, "min", t0, t1, False,
              show_trend=False, marks=marks)
        for m in ENGINE_USE)
    upshift_card = _card(UPSHIFT, _driving_points(committed, UPSHIFT.param, days, now, field="gears"), None,
                         "rpm", t0, t1, False, show_trend=False, marks=marks)
    engine = [m for m in bl.MONITORED if not m.param.startswith(("battery", "ctrl"))
              and m.param not in TRANSMISSION_PARAMS]
    electrical = [m for m in bl.MONITORED if m.param.startswith(("battery", "ctrl"))]
    last_txt = f"last drive {_parse(last):%b %d %H:%M} UTC" if last else "no drives yet"
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">'
        f'<title>DriveWise {escape(vehicle_id)}</title><style>{CSS}</style></head><body><main>'
        f'<header><h1>DriveWise · {escape(vehicle_id)}{other}</h1>'
        f'<p class="meta">{len(committed)} trips · {last_txt} · page built {now:%b %d %H:%M} UTC</p>'
        f'{overall}</header><nav>{nav}</nav>'
        '<nav class="jump" aria-label="Sections"><a href="#sec-engine">Engine</a><a href="#sec-transmission">'
        'Transmission</a><a href="#sec-electrical">Electrical</a><a href="#sec-driving">Driving</a>'
        '<a href="#sec-context">Context</a>'
        f'<a href="{escape(link(v=vehicle_id, p="tuning"))}">Tuning</a></nav>'
        f'{_issues_link(issues, link(r=range_key, v=vehicle_id, p="issues"))}'
        f'{_upload_block(upload)}'
        f'<div class="tiles">{tiles}</div>'
        f'{_report_block(report)}'
        f'{_service_card(notes, now, link(v=vehicle_id) if upload else None, note_message, issues)}'
        f'<h3 id="sec-engine">Engine</h3>{cards(engine, True, _misfire_card(committed, days, now, t0, t1, marks,
                                                         base_by_metric.get(MISFIRES.name)))}'
        f'<h3 id="sec-transmission">Transmission</h3>{cards(TRANSMISSION, True, upshift_card + _gear_card(committed, days, now))}'
        f'<h3 id="sec-electrical">Electrical</h3>{cards(electrical, True)}'
        f'<h3 id="sec-driving">Driving</h3><div class="cols">{_driving_summary(committed, days, now)}{driving_cards}</div>'
        f'<details class="section" id="sec-context"><summary><h3>Context (not judged)</h3>'
        '<span class="meta">oil, intake and outside temperature, recording quality</span></summary>'
        f'{cards(CONTEXT, False, _quality_card(committed, days, now))}</details>'
        '<p class="meta">Dots = one trip each (median while warm, in that driving condition). '
        f'Blue line = the typical value around each trip (median of {SMOOTH_TRIPS} trips), to show the shape; '
        'the rules judge the trips themselves. '
        'Shaded band = normal for this car, from earlier trips. Red dot = outside normal. '
        'Dark line = trend over the trips shown (needs 10+ trips over 4+ weeks). '
        'Rules: docs/decisions/0005.</p></main></body></html>'
    )
