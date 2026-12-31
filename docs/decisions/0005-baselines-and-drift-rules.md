# 0005: Baselines and drift rules

Status: accepted (thresholds to be revisited once there are ~60 trips)

## Context
Rules detect, AI explains: the report step (Bedrock) only puts flags into
words. The flags have to come from rules that are deterministic, testable
and explainable. The rules must:
- work per vehicle: "normal" fuel trim differs between cars,
- not flag noise. Sensor values are quantized (LTFT moves in 0.78% steps),
  and trips differ by time of day: in the data so far, morning trips are cold
  and fast, afternoon trips are stop-and-go, and smart charging gives about
  13.7 V in the mornings and 13.2 V in the afternoons,
- catch both a sudden change and a slow drift over months,
- say "not enough data yet" rather than guess.

The input is the per-trip summaries (ADR 0001, 0003): for each trip,
parameter and window, there is a `count` and a `median`.

## Decision
Code: `lambdas/baseline/baseline.py` (pure functions, no AWS). Tests:
`tests/unit/test_baseline.py`.

1. **One data point per trip.** The point is the window's median, used
   only if the window has at least 30 readings. Only committed trips (a TRIP
   item exists) with a matching `summary_version` count (ADR 0003).
2. **Monitored metrics**, each with a floor (the smallest change worth
   reporting), a bad direction, and optional fixed limits:

   | Metric | Floor | Bad | Limits |
   |--------|-------|-----|--------|
   | LTFT, warm cruise / highway / idle | 3% | both | ±10% |
   | Coolant, warm cruise | 3 °C | both | ≤105 °C |
   | Control module voltage, all | 0.3 V | both | 12.6-15.0 V |
   | Battery internal resistance, all | 1 mOhm | up | - |
   | Battery state of charge, all | 10% | down | ≥50% |

   STFT is not monitored. Its trip median was 0.00 in every real cruise and
   highway window: short-term trim swings around zero, and LTFT holds the
   learned correction.
3. **Baseline.** The reference is the trips before the last 3, capped at the
   30 most recent of them. Baseline = their median. Spread = 1.4826 × MAD.
   Threshold = max(3 × spread, floor). With fewer than 5 reference trips (so
   8 trips in total), the result is `insufficient_data`.
4. **Flags:**
   - `out_of_range`: the latest trip is outside the fixed limits. This needs
     no baseline, so it catches a car that was already unhealthy when
     recording started.
   - `unusual_trip`: the latest trip is further than the threshold from the
     baseline.
   - `shift`: the median of the last 3 trips is further than the threshold
     from the baseline, which means at least 2 of the 3 trips moved.
   - `trend`: the Theil-Sen slope over the last 90 days (at least 10 trips
     spanning at least 28 days) has moved the value by at least the floor.

## Why
- **Median and MAD rather than mean and standard deviation:** one odd trip
  (a traffic jam, a bad fill-up) barely moves them.
- **The floor:** when every trip reads the same sensor step, MAD is 0, and
  without a floor any change of a single step would count as "3 sigma."
  The floors are about 4 LTFT steps, and roughly the size of change a
  mechanic would care about.
- **`shift` and `trend` as separate checks:** the reference window moves,
  so it slowly absorbs a very gradual drift. The trend check is there for
  exactly that case. A trend has to move by the floor over the period it
  has data for. Projecting "per 30 days" would miss drift slower than one
  floor a month, which is the case that matters.
- **Theil-Sen rather than least squares:** it is the median of the slopes
  between every pair of points, so one wild trip can't tilt it.
- **Fixed limits as well as relative checks:** a baseline only says
  "different from before." It can't tell you that "before" was already bad.
  For example, LTFT on this car sits at +5 to +6%, inside the ±10% rule of
  thumb.

## Results so far (17 real drives, 2026-11-09 to 11-25)
- Every metric is `ok`, with no flags. That is the expected answer for a
  healthy car.
- Steady synthetic data: 0 false alarms over 200 random runs of 90 trips.
- Synthetic step shift, single odd trip, and slow drift (+4% over 60 days):
  each gets the right flag (see the tests).
- The LTFT cruise threshold is 5.2%. It is wide because spread from time
  of day widens the MAD. Idle LTFT has only 10 usable trips, because 7
  freeway commutes had fewer than 30 idle samples.

## Tradeoffs and open questions
- Time of day is not modelled. It makes the thresholds wider, which means
  fewer false alarms but slower detection. Splitting baselines into morning
  and afternoon would double the data needed. Revisit at about 60 trips.
- The floors and limits are judgement calls, based on rules of thumb and 17
  drives, not on manufacturer specs.
- Only Bank 1 exists on this car (4-cylinder). A V6 would need Bank 2
  metrics.

## Update (2026-11-28): running it
- `lambdas/baseline/handler.py` runs nightly at 11:00 UTC (3-4 am Pacific)
  from an EventBridge schedule, or by hand with `infra/run_baseline.sh`.
  Nightly rather than after each ingest: the rules look at trends over weeks,
  so a few hours of delay costs nothing. It also runs once per day instead of
  once per file, and avoids two runs racing when several drives are
  uploaded together.
- The vehicles come from the S3 folder names (`raw/vehicle_id=<id>/`), since
  the table has no cross-vehicle index (ADR 0003). The Lambda may only list
  those names, not read the files.
- It uses the newest `summary_version` among the vehicle's trips. Trips on an
  older version are skipped until they are re-summarized. This means the
  baseline never copies a constant from the ingest Lambda, and never mixes
  two summary definitions.
- Results: one item per metric, `PK=VEH#<id>`, `SK=BASE#<param>#<window>`,
  holding the full result (status, baseline, flags, latest value) plus
  `summary_version`, `rules_version` and `computed_at`. Each run overwrites the
  previous one, so this is the current state, not a history. The report step
  (roadmap step 5) reads these.

## Update (2026-12-20): rules version 2, transmission and misfires
Four signals that were shown on the stats page as context are now judged. I
picked the thresholds from my own data (34 trips with highway driving, 6 with
the transmission sensors, 8 with misfire counters):

| Metric | Rule | Why this threshold |
|--------|------|--------------------|
| RPM per km/h, warm highway | floor 0.3, bad = up | 17.17-17.26 on all 34 trips, so 0.3 (~2%) is over 3× the whole spread. Slipping can only raise it. New tyres can add up to ~0.5, which is what the service log is for. |
| Lock-up %, warm cruise (trip mean) | limits only, ≥ 90% | 100% on every logged trip. A learned "normal" adds nothing to a value that should never move. |
| ATF temperature, warm cruise | limits only, ≤ 105 °C | 86-95 °C so far, following the weather (~86 on cold mornings, ~95 on warm afternoons). A drift rule would false-alarm with the seasons until there's a summer and a winter of history. |
| Misfires (TRIP item counts) | `repeat_cylinder`: the same cylinder on ≥ 3 of the last 5 trips | Most trips have 0, so the band method breaks (a band 0 wide flags any single misfire). Repeat misfires on one cylinder is the worn plug or coil pattern. |

- **Limits-only metrics** (`Metric.drift = False`) skip the baseline,
  `unusual_trip`, `shift` and `trend`, and only get `out_of_range`.
- **`repeat_cylinder`** is reported as "keep an eye" (the same level as
  `shift`), not "get it checked": a few misfires per trip is well below what
  turns on the check-engine light.
- Oil temperature, intake air temperature and outside temperature stay as
  context. Oil temperature follows outside temperature (r = 0.87) and coolant
  (r = 0.85), and coolant is already judged.
- Run against my 35 drives, everything is `ok` except misfires: cylinder 1
  misfired on 4 of the last 5 trips. That's the pattern the rule is for, not a
  false alarm, so the first report after deploying will raise it.

## Update (2026-12-30): outside temperature, measured not assumed
I considered temperature-aware normal ranges and measured first. Across 35
drives at 13-33 °C outside, warm cruise coolant rose about 2 °C per 10 °C
(r = 0.86) and charging voltage fell about 0.37 V per 10 °C (r = -0.79);
long-term fuel trims barely moved (+0.75 % and +0.3 % per 10 °C, r = 0.22 and
0.08). A correction fitted on that data would be extrapolating exactly where
it matters (a summer above 33 °C or a cold snap below 13 °C), and some of the
effect is time of day (the warm drives are the afternoon ones). So no rule
changed: `add_outside_context` only records, for coolant and charging voltage,
the latest trip's outside temperature and the range the normal was learned
in, and says when the trip was beyond it. Revisit with a wider temperature
spread (spring). RULES_VERSION stays 2.
