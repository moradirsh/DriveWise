# DriveWise

I built a serverless AWS pipeline that reads the OBD-II data from my car, learns
what "normal" looks like for *my* car, catches slow drift (fuel trims, coolant,
battery) before it turns into a repair, and emails me a plain-English health
report written by Claude.

> **Status:** It's deployed and running on my own car (a 2016 Mazda 6) with 53 real
> drives so far. Ingest, baselines, drift detection, reports and the dashboard are all
> live, plus a private stats page I open from my phone's home screen. The reports use Claude through Anthropic's API. I built them for Amazon
> Bedrock first, but AWS wouldn't enable Claude on my account, so I made the
> provider a deploy-time switch (more in [ADR 0006](docs/decisions/0006-reports-on-bedrock.md)).

## Why I built this
My car is getting older, and I wanted to see problems coming instead of finding
out at the shop. Scanner apps show live gauges and trouble codes, but they don't
remember last month. They can't tell me my long-term fuel trim crept from +5% to
+9% over six weeks, and that kind of slow drift is the early warning for things
like a vacuum leak, a dirty MAF sensor or weak fuel delivery. So I built
something that keeps every trip, learns what's normal for my car, and tells me
when something starts moving away from it.

## Architecture
```
phone app CSV
   |  upload (raw/vehicle_id=<id>/date=YYYY-MM-DD/...)
   v
S3 RawBucket --event--> SQS IngestQueue --> IngestFn --> DynamoDB (single table + GSI1)
                              \__ 3 failures --> IngestDLQ --> alarm

EventBridge 11:00 UTC --> BaselineFn --> BASE# results in DynamoDB
                              |  "BaselineCompleted" event
                              v
                          ReportFn --> Claude Opus 5.5 (Anthropic API, or Bedrock) --> S3 reports/ + SNS email

phone bookmark --> Function URL --> StatsFn --> charts from DynamoDB + latest report
                                          \__ upload key: signed POST --> phone uploads CSVs straight to S3 raw/
                                          \__ upload key: "next step" --> Claude; Tuning page --> accepted settings in S3 config/
EventBridge 1st of month --> StatsFn tuning review --> proposals for me to accept (BaselineFn reads config/)

CloudWatch: 3 alarms + one dashboard (AWS metrics and Logs Insights only)
```
I wrote everything in Python, the Lambdas and the infrastructure (AWS CDK). It
runs in us-west-2, and everything is pay-per-use. Nothing bills me by the hour
while it sits idle.

## How it works
1. **Ingest** ([handler](lambdas/ingest/handler.py)). I record drives with the Car
   Scanner app and a Bluetooth OBD-II dongle, then upload the CSV.
   - An adapter parses it, and an allowlist maps each sensor to one canonical name
     and unit (°F to °C, mph to km/h, AFR to lambda).
   - I boil each trip down to per-sensor stats in four driving conditions: all,
     warm idle, warm steady cruise (60-110 km/h) and warm highway (above 110 km/h).
     I split them because fuel trims only mean something once the engine is warm
     and the speed is steady.
   - I made ingest idempotent. The trip ID is a hash of the file, and the trip
     record is written last as a commit marker, so retries and duplicate uploads
     can't create double trips.
2. **Baseline and drift** ([rules](lambdas/baseline/baseline.py)). Each trip gives
   one number per sensor and condition: that trip's median.
   - My car's "normal" is the median of its earlier trips, and the spread is the
     MAD (a robust standard deviation).
   - Four flags: outside a fixed safe range, one unusual trip, a shift (2 of the
     last 3 trips moved), and a slow trend (a Theil-Sen slope over 90 days).
   - I kept this rule-based on purpose. There's no machine learning, so I can
     explain every single flag.
3. **Report** ([report](lambdas/report/report.py)). I only get an email when a
   *new* flag shows up, plus a Sunday digest, so I don't learn to ignore it.
   - The rules decide how serious it is. Claude only writes the explanation, as
     JSON in a fixed format.
   - My code throws out anything Claude says about metrics that weren't flagged.
   - If the model refuses or fails, the email still goes out with the raw flags.
     An AI hiccup should never hide a real warning.
4. **Stats page** ([page](lambdas/stats/stats.py)). One link on my phone's home
   screen opens a page with a chart per metric: one dot per trip, my car's normal
   band shaded, anything outside it in red, a trend line, and one plain-English
   sentence per chart ("within normal on 15 of 17 trips, holding level"). A strip
   of tiles at the top shows every metric at a glance, and a driving section shows
   distance, time by speed, top speeds and short trips.
   - Driving that affects the engine, not a driving score: warm-up time on cold
     starts (minutes until coolant reaches 80 °C) and hard use while cold (minutes
     above 3,000 rpm or 60% load with coolant under 60 °C). Warm-up doubles as an
     early thermostat check: on my car it takes 5-9 minutes at 13-28 °C outside, so
     a creep upward on similar days would stand out. Both are context, never judged.
   - Gears: time in each gear and the RPM at each upshift, per trip. My upshifts sit
     around 1,500 rpm. On similar driving, an automatic that starts shifting later
     over months is worth a fluid check. Each misfire also records the gear, which
     showed mine happen in every gear at low RPM, even in park, not just when lugging.
   - Weather, measured instead of assumed: across my drives, warm coolant runs about
     2 °C higher and charging voltage about 0.4 V lower per 10 °C outside, while fuel
     trims barely move. So a coolant or voltage flag on a trip hotter or colder than
     anything its normal range was learned from says so, on the page and in the
     report. It's a fact next to the flag, not a correction: the flag still stands.
   - Transmission (judged since rules version 2): engine RPM per km/h on the highway
     (derived, so it works on every recording). That's top gear with the torque
     converter locked; on my car it sits at 17.17-17.26 on all 34 trips, so a rise of
     0.3 is flagged as slipping. Since 2026-12-16 I also log the car's own transmission
     fluid temperature and lock-up clutch state, judged against fixed limits (≤ 105 °C,
     locked ≥ 90% of steady cruise).
   - Misfires: the engine computer's misfire counters become one total per trip, split
     by cylinder. A rule flags the same cylinder misfiring on 3 of the last 5 trips (an
     early sign of a worn plug or coil). The first time I ran it on my own drives, it
     flagged cylinder 1.
   - Service log: from the upload link I can add a dated note ("new spark plugs",
     "oil change"). Each note is a numbered dashed line on every chart, so a jump in a
     chart comes with its explanation. Notes are small JSON files under `notes/`, the
     only place the page's role can write.
   - Issues ([ADR 0010](docs/decisions/0010-issues-and-the-issue-page.md)): the nightly
     run gives flags a memory. An issue opens the first night a metric is flagged and
     closes after 3 ok nights, so one good trip doesn't hide a problem. Each open issue
     gets its own page with the evidence in one place: the chart with the issue period
     shaded, the trips behind it, the same sensor in other driving conditions, a
     before/after comparison around any service log entry, and the report's
     explanation. For misfires, ingest records what the engine was doing at each one
     (cold or warm, idle or under load, RPM, minutes since start). That's the part that
     tells a coil from a plug from an air leak, and the before/after shows whether a
     repair actually worked.
   - Fix verification: when I log a repair I tick which open issue it's meant to fix
     (an oil change stays a plain note). Every trip after it is judged clean or not by
     a fixed test, and the fix only counts as verified after 5 clean trips in a row,
     which is stricter than the issue closing. If a misfire moves to another cylinder
     after swapping parts, the page says so. Each open issue's page has a "Tried
     something?" box, so I can log an attempt right where I'm looking at the problem. An Issues page keeps the full history:
     what's open, how each fix is going, and what each closed issue was resolved after.
     The alert email links each finding straight to its issue page. The Sunday digest
     sums up the week (trips, km, open and closed issues) and warns when no drives have
     come in for 5 days, since uploads are manual and a quiet week means nothing is
     being checked.
   - Claude on the page ([ADR 0011](docs/decisions/0011-ai-on-the-stats-page.md)): an
     open issue's page has a "Suggest next step" button. Claude gets the evidence on
     that page, including how my last fix went, and writes the next diagnostic step.
     It's saved, and the page says when it was written before newer evidence. When I
     type a service note, the matching issue's "fix attempt" box pre-ticks from the
     words ("coil", "thermostat"), and I still confirm it.
   - Tuning review ([ADR 0012](docs/decisions/0012-tuning-review.md)): once a month,
     code replays the rules over every trip and collects how each one behaved: how
     often it flagged, how many flags lasted a single trip, how past issues ended, how
     much it follows the weather. Claude reads that and may propose a setting change
     (say, coolant's smallest flagged change from 3 to 6 °C), with up to three
     observations. Code then replays the history with the proposed value: "flagged
     after 5 trips now, 0 with this change; past issues still caught: 1 of 1", with a
     warning if it would have hidden a real problem. Nothing changes until I tap
     Accept, only floors and the misfire trip count can move, each within fixed
     bounds, and the safety limits never change. Accepted settings go to a small file
     the nightly rules read, with a log and a Reset button.
   - Recording quality: each trip records how well it was logged (read interval,
     pauses, missing sensors). Measuring my 35 drives showed the long gaps were
     engine-off stops with good data on both sides, so nothing is thrown out; the page
     just lists recordings worth a look, and warns if a profile change drops a judged
     sensor.
   - It's a Lambda Function URL that builds the page on every request, so it's
     always current and costs nothing while nobody's looking.
   - Every report email ends with the link too, so it's one tap from the inbox.
   - A long random key in the link (kept in SSM) protects it. A wrong key gets a
     404 before any data is read. The page is plain HTML and SVG.
   - **Uploading from my phone** ([ADR 0009](docs/decisions/0009-upload-from-the-phone.md)).
     A second bookmark, with its own key, adds an "Upload drives" button. I pick
     the CSVs from the Files app, and each one goes straight to S3 with a
     15-minute signed policy that only allows my car's folder. Ingest doesn't
     know the difference.
5. **Observe.** I have alarms on the dead-letter queue and on Lambda errors, plus
   one dashboard that tells me at a glance whether everything ran.

## Results so far
- **I've ingested 53 real drives** (November 9 to December 30, 2026). When I
  change the summary format, one command (`reprocess.sh`) re-summarizes every
  drive from the raw CSVs kept in S3.
- **It caught a real fault on my car.** After I added per-cylinder misfire
  counters in mid-December, the misfire rule flagged cylinder 1: it misfired on
  15 of 19 trips (33 misfires), and on every one of the last 5. The check engine
  light never came on; the counts are below what the car's own computer alerts
  on. Cylinder 4 is the second worst (10 of 19 trips), which matters for the
  diagnosis: two cylinders point less toward one bad coil and more toward
  something they share, like plugs, fuelling or an air leak. The issue page
  showed most misfires happen at light load and low RPM, cold or warm.
- **Next: proving the fix.** I'm swapping the cylinder 1 and 2 coils and logging
  it as a fix attempt. If the misfire follows the coil to cylinder 2, it's the
  coil; if it stays put, I move on to the plugs. The page verifies a fix only
  after 5 clean trips in a row, so I'll know from the data, not from a feeling.
- **One odd trip stays one odd trip.** A drive in late December came in with
  coolant well below normal. The rules flagged it as a single unusual trip (the
  lowest severity), the next drives were back at 85-89 °C, and the issue clears
  on its own instead of becoming an alarm.
- **No false alarms on synthetic data:** 0 in 200 runs of 90 steady trips. When I
  fed it a step shift, a single odd trip, or a slow drift (+4% over 60 days), it
  raised the right flag each time ([tests](tests/unit/test_baseline.py)).
- **I tested the failure path in AWS for real.** I uploaded a broken CSV. It was
  retried 3 times, landed in the dead-letter queue about 18 minutes later, and set
  off the alarm.
- **Fire drill for the alert path** ([`infra/fire_drill.sh`](infra/fire_drill.sh)).
  A fake car gets 8 drives with fuel trim drifting from 2% to 9%. The script checks
  every link: ingest, the rules flag exactly that metric, the baseline's event
  triggers the report on its own, the email goes out, and the stats page shows the
  red dots and the open issue. Then it deletes the fake car. The same drives run offline as a unit test.
- **Evals for everything Claude writes** ([`evals/`](evals/)). 17 cases (rule results
  for the report, issue states for the next step, car histories for the tuning review)
  run through the real code with the real model, graded by rules rather than another
  model. The main check: every number in the output must come from what the model was
  given, so an explanation can't add numbers of its own. Others: no made-up part or
  bulletin numbers, no "this part has failed", weather mentioned when a flag came on an
  unusual day, tuning proposals inside the bounds and never hiding a real issue, and
  restraint when the history is short. I run it by hand (about a dollar) when I change
  a prompt or the model.
- **Tests:** 234 unit tests (parsers, summaries, ingest, baseline, report with a
  fake Claude, the stats page and its key check, the next step, the tuning review's
  bounds, backtest and page actions, and the eval checks), plus 45 checks on the
  generated CloudFormation (security, least privilege, cost rules). None of them need
  an AWS account.

## Cost
I wanted this to cost basically nothing while it's idle, and I have a $10/month
budget alarm as a safety net. These are my estimates for one car and about 10
drives a week, based on AWS pricing. I'll replace them with real numbers from my
bill once the pipeline has run for a full month:

| Service | Why it's cheap | Est. / month |
|---------|----------------|--------------|
| Lambda (4 functions, arm64, one behind a free Function URL) | a few hundred short invocations | free tier |
| SQS (queue + DLQ) | Lambda's idle long-polling stays under 1M requests | free tier |
| DynamoDB (on-demand) | I only store per-trip summaries, KBs of data | < $0.05 |
| S3 | raw CSVs (MBs), moved to Infrequent Access after 30 days | < $0.05 |
| EventBridge, SNS email | a schedule, a few events and emails | free |
| CloudWatch | 3 alarms, 1 dashboard, no custom metrics ([ADR 0007](docs/decisions/0007-dashboard-without-custom-metrics.md)), 14-day logs | free tier |
| Claude Opus 5.5 (Anthropic API, billed by Anthropic) | reports only when there's a new flag; one tuning review a month; page features only when I tap them, max 10 a day | cents |
| SSM Parameter Store | three SecureStrings: the API key, the view key, the upload key (standard tier) | free |
| **Total** | | **well under $1** |

Things I deliberately stayed away from: NAT gateways, ElastiCache, provisioned
capacity, and custom metrics. Charting my car's actual values on the dashboard
would have taken about 14 custom metrics, roughly $4 a month, which is 40% of my
budget for numbers the weekly report already explains. I chart my car's values on my own
stats page instead, which costs nothing ([ADR 0008](docs/decisions/0008-stats-page-on-a-function-url.md)).

## Design decisions
I wrote up every major decision: what I chose, what I considered instead, and
the tradeoffs.
- [0001: raw data in S3, aggregates in DynamoDB](docs/decisions/0001-raw-in-s3-aggregates-in-dynamodb.md)
- [0002: sensor allowlist and canonical units at ingest](docs/decisions/0002-allowlist-and-canonical-units.md)
- [0003: DynamoDB single-table key design](docs/decisions/0003-dynamodb-key-design.md)
- [0004: SQS queue and dead-letter queue in front of ingest](docs/decisions/0004-sqs-queue-and-dlq.md)
- [0005: Baselines and drift rules](docs/decisions/0005-baselines-and-drift-rules.md)
- [0006: Health reports written by Claude (Anthropic API, Bedrock optional)](docs/decisions/0006-reports-on-bedrock.md)
- [0007: One dashboard, no custom metrics](docs/decisions/0007-dashboard-without-custom-metrics.md)
- [0008: Phone stats page on a Lambda Function URL](docs/decisions/0008-stats-page-on-a-function-url.md)
- [0009: Upload drives from the phone](docs/decisions/0009-upload-from-the-phone.md)
- [0010: Issues, fix verification and the issue page](docs/decisions/0010-issues-and-the-issue-page.md)
- [0011: AI on the stats page, and evals](docs/decisions/0011-ai-on-the-stats-page.md)
- [0012: A monthly tuning review: Claude proposes, code backtests, I decide](docs/decisions/0012-tuning-review.md)

## If it had more users
Most of it already works per vehicle. Normal ranges aren't typed in: each one is
learned from that car's own last 30 trips, after a 5-trip learning period, and a
second car would get its own automatically. What I set by hand are floors (the
smallest change worth reporting), fixed safety limits and the rule shapes. Those
are engineering judgments about gasoline engines, not about me, and they should stay
fixed: limits learned from a car that was already faulty would call the fault
normal.

What's specific to my car is the sensor list. My transmission, misfire and gear
sensors come from Car Scanner's SkyActiv profile, and another car logs different
names, units and sensors. That's where I'd use AI: when a new car's first CSV
arrives, Claude suggests which canonical sensor each unknown name maps to and its
unit, the owner confirms once, and the mapping is saved. It reads labels; it never
sets thresholds or decides a flag. Per-car settings already adapt through the monthly
tuning review: Claude proposes, a replay of that car's own history tests the proposal,
and the owner accepts it, so a second car's rules would drift toward what suits it
without anyone hand-building a profile. The rest is plumbing: cylinder count and the
per-car temperature effect measured per vehicle instead of written for mine, and
accounts instead of secret links.

## What I learned
- **My real data proved my assumptions wrong.** I planned to watch short-term fuel
  trim, but on my real drives its trip median was exactly 0.00 every single time.
  It just swings around zero, and the long-term trim is what holds the actual
  correction. I also found that a quarter to half of my morning commute was above
  110 km/h, outside my "cruise" condition, so I added a highway condition.
- **Sensor resolution messes with statistics.** Long-term trim moves in 0.78%
  steps. When every trip reads the same value, the spread is zero, so any change
  at all looks like "3 sigma". I had to give each metric a minimum change worth
  reporting.
- **I tested my detector against the exact drift it's for, and it failed at first.**
  My first trend check projected "change per 30 days", and it quietly missed any
  drift slower than the threshold per month, which is exactly the slow drift this
  project exists to catch. A synthetic test caught it before my car could.
- **Changing a data format needs a migration plan.** Adding the highway condition
  would have left my old trips summarized the old way. I gave trips a summary
  version and rebuilt the old ones by re-running ingest on the raw files in S3,
  which I treat as the source of truth.
- **I designed for at-least-once delivery everywhere.** S3 events, SQS and
  EventBridge can all deliver the same thing twice, so every step is idempotent
  or keyed deterministically.
- **I let the AI explain, not decide.** Forcing Claude into a schema and checking
  its output in code means "rules detect, AI explains" is enforced, not just
  something I asked nicely for in a prompt.
- **Cloud accounts have their own gates, so plan for them.** My AWS account was
  blocked from every Claude model on Bedrock. One endpoint gave me 404s while the
  other gave 403s, and telling those apart was most of the debugging. AWS support
  then declined to enable it, most likely because my account was only about 7 months
  old. Instead of rewriting anything, I made the model provider a deploy-time
  switch: the Anthropic API by default, with the key in SSM Parameter Store that
  only the report Lambda can read, and Bedrock one flag away.

## Data sources
| Source | Format | Status |
|--------|--------|--------|
| Car Scanner ELM OBD2 (iPhone) + Vgate iCar Pro BLE dongle | CSV, `SECONDS;PID;VALUE;UNITS` | What I use day to day |
| XTool AnyScan A30M | CSV, epoch-ms timestamps, `Name--unit` headers | Parser done, not wired into ingest yet |

It works with OBD-II gasoline vehicles that expose standard (SAE J1979) PIDs.
EVs and most hybrids are out of scope.

## Run it
Tests (no AWS account needed):
```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # macOS/Linux: .venv/bin/python
.venv/Scripts/python -m pytest -q
```
For deploying, smoke tests and my helper scripts, see [infra/README.md](infra/README.md).

## Repo layout
- `lambdas/ingest/`: CSV adapters, trip summaries, ingest handler
- `lambdas/baseline/`: drift rules and the nightly baseline Lambda
- `lambdas/report/`: report rules and the Claude report Lambda (Anthropic API or Bedrock)
- `lambdas/stats/`: the phone stats page (HTML and SVG charts, built per request), the next step and the tuning review
- `evals/`: eval cases and rule-based checks for everything Claude writes
- `infra/`: AWS CDK stack, its tests, and my CloudShell scripts (smoke test, upload, reprocess, run)
- `sample-data/`: two small public samples (no VIN or GPS); my full drives stay private
- `docs/decisions/`: my architecture decision records
