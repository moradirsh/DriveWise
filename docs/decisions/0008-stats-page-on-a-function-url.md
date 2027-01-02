# 0008: Phone stats page on a Lambda Function URL

Status: accepted (2026-12-07)

## Context
The reports (ADR 0006) tell me when something changes, but I also want to look
at the numbers myself: is coolant steady, where is the fuel trim sitting, is
the battery ageing? People read trends from charts, not tables. Requirements:
- **One tap from my phone.** No console, no CloudShell, no link that expires
  after an hour. If it takes effort I won't look.
- **Engine and electrical health first.** Fuel economy is out of scope.
- **Cost stays near zero.** The $10/month budget and no hourly resources still
  apply, and ADR 0007 already rejected custom CloudWatch metrics (~$4/month).
- **It's my data.** It's sensor averages only (no VIN, no GPS), but it
  shouldn't be open to anyone who finds the URL.

## Decision
A fourth Lambda, `StatsFn` (`lambdas/stats/`), behind a **Lambda Function URL**:

```
phone bookmark --HTTPS GET ?k=<key>--> Function URL --> StatsFn
StatsFn --> key check (SSM /drivewise/stats-key) --> 404 if wrong, before any read
        --> DynamoDB Query: TRIP#, BASE#, GSI1 summaries
        --> S3: newest reports/vehicle_id=<id>/*.json
        --> one HTML page (inline SVG charts, no JavaScript)
```

1. **What's on the page.** The latest report (headline, findings, who wrote
   it), then one chart per monitored metric (fuel trim at cruise, highway and
   idle, coolant, charging voltage, battery resistance and state of charge).
   After those come context charts the rules don't judge (oil, intake and
   outside temperature). Ranges are 30 / 90 days, 1 year, or all.
   A **Driving** section (added 2026-12-10) shows trips, distance, time, average
   trip, short trips (under 15 minutes, which matter for the battery) and an
   estimated hard-braking count, plus a bar of time by speed band and per-trip
   charts for distance and top speed. These come from `driving_stats()` in
   ingest (SUMMARY_VERSION 3), are stored on each TRIP item, and are never
   judged. Hard braking is an estimate, because speed is only logged about
   every 1.6 s.
   A **Transmission** section shows a derived signal, since no transmission
   sensors are logged by default: engine RPM divided by speed during steady
   highway driving (`rpm_per_kph`, warm_highway). That's top gear with the
   torque converter locked. On my car it's 17.17-17.26 on 26 of 27 trips;
   slipping would push it up. New or worn tires shift it by 1-3%. It's
   context for now, and a candidate rule.
   On 2026-12-16 I swapped five Car Scanner sensors (STFT, catalyst temp,
   battery fluid temp, two wide-range O2 readings) for Mazda transmission and
   misfire readings. The section now also shows ATF temperature at cruise
   (trip median) and lock-up: the 0/1 clutch flag is stored as 0/100 % and the
   chart uses the window *mean*, i.e. the share of cruise time locked (a
   median of a 0/100 flag says nothing). `Metric.stat` picks which stat a
   chart uses; the baseline rules still use medians.
   **Misfires** sit in the Engine section. The ECU's counters run from engine
   start, so window stats would be meaningless; `misfire_stats()` turns them
   into one total per trip (overall and per cylinder, a drop in the counter is
   treated as an engine restart) and stores it on the TRIP item. Context only:
   a rule (e.g. "misfires on the same cylinder on most recent trips") is a
   candidate once there's enough history.
   **Recording quality** (SUMMARY_VERSION 4): each TRIP gets read interval,
   longest gap, coverage, pauses (gaps of a minute or more) and which judged
   sensors are missing. I first planned to drop gappy trips from the
   baselines, but across 35 real drives the long gaps (up to 28 min) were
   engine-off stops with good data on both sides, and distance/time already
   skip gaps. So it's informational: a card lists recordings worth a look.
   **Warm-up and cold engine use** (SUMMARY_VERSION 6): each TRIP gets the
   minutes to reach 80 °C coolant on cold starts (under 50 °C at the start;
   warm restarts say nothing about the thermostat) and the minutes at 3,000+
   rpm or 60%+ load while coolant is under 60 °C. I chose these over a driving
   score: a score's weights would be invented, while these two tie driving to
   engine wear and to the thermostat. Charts in the Driving section, context
   only; a rule on warm-up time waits until there's a season of history to set
   a threshold from (it depends on the outside temperature).
   **Gears** (SUMMARY_VERSION 7): "Gear (AT)" was dropped at first because
   lock-up and RPM per km/h cover top gear. Kept now for time in gear, the RPM
   at each upshift (approximate: gear is read about every 1.8 s) and the gear
   at each misfire. No window stats for it: a median gear means nothing.
   **Layout:** a misfire tile joins the overview (the tiles were all green
   while cylinder 1 misfired), one warning line instead of two when an issue is
   open, a section jump bar, and the report and the Context section collapse
   with native `<details>` (still no JavaScript on the view page).
   The real risk it covers is a Car Scanner profile change silently dropping
   judged sensors.
   **Service log**: dated notes added from the upload-key page with a plain
   HTML form (POST, then 303 back; CSP `form-action 'self'`). Stored as one
   JSON per note under `notes/vehicle_id=<id>/`; the role's only write access
   in S3 besides upload signing is Put/Delete on `notes/*`, and S3 events only
   fire for `raw/*.csv`, so a note can't trigger ingest. Notes are drawn as
   numbered dashed lines on every chart. The view key can read them but not
   change them. At the top
   there's a strip of tiles, one per monitored metric (status, latest value,
   a sparkline), and each tile jumps to its chart.
   Each chart has a plain-English sentence ("Within normal on 15 of 17 trips,
   holding level") and a trend line. The line uses the same Theil-Sen method
   and the same minimums (10 trips over 4 weeks) as the trend rule, so the
   line and the rule can't disagree about what counts as enough data.
2. **The charts show what the rules judged.** Each dot is one trip, computed by
   `baseline.trip_points` itself (the file is copied into the bundle). The
   shaded band is the current normal range (baseline ± threshold), dots
   outside it are red, and each card has the rules' status: normal, flagged
   (and why), or still learning.
3. **Built live per request.** Nothing is pre-generated or stored, so the page
   is always current and there's no extra pipeline step. A page view costs a
   handful of DynamoDB queries and one S3 read.
4. **Access: a secret key in the URL.** I create a 48-hex-character random
   key by hand (`infra/stats_url.sh`) as an SSM SecureString, the same way as
   the Anthropic key, so it is never in the repo or the template. The Lambda
   compares it in constant time and returns a plain 404 for anything else,
   before touching any data. An unset or short key never opens the page.
5. **Linked from every report email.** The report Lambda reads the same key
   (`ssm:GetParameter` on that one parameter) and ends the email with the
   link. If the key is missing, the email goes out without it.
6. **Plain HTML + SVG, strict headers.** There's no JavaScript and no external
   requests. (Since ADR 0009, the upload page has one script, pinned by its hash.) The page is sent with `Content-Security-Policy: default-src 'none'`,
   `Referrer-Policy: no-referrer` (the key is in the URL), `no-store` and
   `noindex`. All text, including Claude's, is HTML-escaped.

## Why
- **Function URL rather than API Gateway or CloudFront:** it's free (billed as
  ordinary Lambda calls), needs no extra resources, and HTTPS is included. API
  Gateway would add per-request cost for nothing I need here.
- **Live HTML rather than a static file in S3:** a static page would need a
  public bucket or CloudFront, or a presigned URL that expires. Generating
  per request also means nothing goes stale.
- **A key in the URL rather than Cognito or IAM auth:** IAM auth needs signed
  requests, which a phone browser can't send. Cognito means a user pool,
  hosted login and token handling, all for one user. A long random key is
  effectively a password that lives in the bookmark. The tradeoff is below.
- **SVG drawn in Python rather than a chart library:** no CDN dependency, no
  JavaScript to secure, and it's tested like the rest of the code.
  On a computer, hovering a dot shows its date and value. On any screen, a "data"
  section on each card lists the values as a table.
- **Reusing `baseline.py`:** if the chart and the rules computed the points
  differently, the page could show something the rules never saw.

## Tradeoffs and open questions
- **Anyone with the link can see the page.** The link can leak through a
  forwarded message, browser sync or a screenshot. What it exposes is
  per-trip sensor averages and the report text, no identity or location.
  `./stats_url.sh --rotate` invalidates it within 5 minutes (the Lambda caches
  the key that long). If the page ever shows something sensitive, move to
  Cognito.
- **The link is in every report email**, so forwarding a report shares the
  page too. That's acceptable for my own inbox, and rotating the key kills
  old links (new emails pick up the new key right away).
- **Key in the query string.** Function URLs don't write access logs by
  default and the Lambda never prints the key, so it shouldn't end up in
  CloudWatch. Browsers do keep it in history.
- **Abuse.** Wrong-key requests return before any read, so the cost of someone
  hammering the URL is Lambda calls only (1M free per month). I didn't set
  reserved concurrency as a cap, because on a small account it can fail to
  deploy (Lambda needs 10 unreserved). Revisit if the budget alarm ever fires.
- **The normal band is today's baseline**, drawn across the whole range. Older
  trips were judged against the baseline at the time, which isn't stored. It
  answers "how does this compare to normal now", which is the useful question.
- **No alarm on StatsFn.** If it fails I'll notice when I open it, and its
  errors appear in the dashboard's error table.

## Update: a smoothed line instead of connecting every dot
With one dot per trip, the line joined every trip, and trip-to-trip noise (fuel
trim moves in 0.78% steps, coolant with the weather) made every chart a zigzag.
Clumps of trips in one week and gaps with no driving made it worse. The line is
now a centred rolling median of 5 trips followed by a 3-trip average (a median
alone flickers when values alternate), drawn solid over faded dots. A step like
my fuel-trim jump reads as a step; a steady metric reads as flat. Red dots and
the latest trip stay solid. Only the picture is smoothed: the rules still judge
the raw trips. Misfire counts stay raw, since a median would hide a one-off
spike. The tile sparklines use the same line.
