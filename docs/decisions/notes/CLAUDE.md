# DriveWise

Serverless AWS pipeline (us-west-2, CDK in Python) that ingests OBD-II telemetry
from any OBD-II gasoline car (owner's car: 2016 Mazda 6), builds per-vehicle
baselines, detects slow drift (fuel trims, coolant, battery), and generates
plain-English health reports with Claude on Bedrock. Portfolio project for
cloud/AI internships: everything must be explainable and defensible in an interview.

## Working style
- The owner wants honest criticism and pushback. Say when an idea is weak and propose a better path.
- Rules detect, AI explains. The detection logic (baselines, drift) is written by the owner so they can defend it; guide, don't write it for them.
- Keep AWS cost near zero when idle: no NAT gateways, ElastiCache or other hourly-billed resources. Budget alarm is $10/month.
- Repo is public: never commit VINs, secrets, keys or private drive logs. Big private drives stay local.

## Architecture (target)
phone export -> presigned S3 upload -> (later SQS + DLQ) -> ingest Lambda -> DynamoDB
-> baseline/detect Lambdas -> report Lambda (Bedrock) -> SNS email; CloudWatch dashboard/alarms.
Caching belongs on a future read API. Athena was deliberately skipped.

- S3 raw keys (Hive-style): `raw/vehicle_id=<id>/date=YYYY-MM-DD/trip.csv`. Raw CSV is never modified.
- DynamoDB, single table, on-demand. `PK=VEH#<id>`; `SK` = `TRIP#<start_iso>#<trip_id>`,
  `SUM#<trip_id>#<param>`, `BASE#<param>#<window>`. GSI1: `GSI1PK=VEH#<id>#PARAM#<param>`, `GSI1SK=<start_iso>`.
- Aggregates only in DynamoDB: per-trip, per-parameter summaries split by condition
  (`all`, `warm_idle`, `warm_cruise`). Fuel trims only mean something warm (coolant >= 80 C)
  at idle or steady cruise. Baselines need about 5 trips; before that say "not enough data yet".
- Idempotency: `trip_id = sha256(file)[:16]`. Write SUM items first, TRIP item last with
  `attribute_not_exists(PK)` as the commit marker.
- Timestream for LiveAnalytics is closed to new customers, hence DynamoDB + S3.

## Data sources
- Car Scanner ELM OBD2 (iPhone) + Vgate iCar Pro BLE dongle: CSV `"SECONDS";"PID";"VALUE";"UNITS";`
  semicolon-delimited and quoted, seconds since local midnight, date comes from the filename
  `YYYY-MM-DD_HH-MM-SS.csv` (the app sometimes writes a space instead of `_`; both are accepted). Degrees F are written as U+2109. "Equivalence ratio" is really AFR
  (divide by 14.7 for lambda). It records every listed sensor plus app extras, so the parser
  filters with an ALLOWLIST and converts to canonical units. Roughly 0.35-0.7 Hz per sensor.
- XTOOL A30M (AnyScan): CSV with epoch-ms first column, `Name--unit` headers, 8-parameter cap.
  Parser exists (`parse_a30m.py`) but the ingest handler does not accept it yet.

## Layout
- `lambdas/ingest/`: `parse_car_scanner.py`, `parse_a30m.py`, `aggregate.py`, `trip_summary.py`, `handler.py`
- `infra/`: CDK app (`app.py`, `infra/infra_stack.py`); pins us-west-2, tags `project=drivewise`
- `docs/decisions/`: ADRs (0001 raw in S3 and aggregates in DynamoDB, 0002 allowlist and canonical units)
- `sample-data/`: public-safe samples only. `.gitignore` ignores `sample-data/*.csv` except explicitly
  un-ignored small samples; full drives live in `sample-data/private/` (ignored).
- Tests: from the repo root, `.venv\Scripts\python -m pytest -q` (`pytest.ini` sets `testpaths = tests`).
  No AWS needed. Tests read `sample-data/2026-11-07_14-53-58.csv`. `tzdata` is required on Windows
  (no system tz database) and must also be packaged with any Lambda that uses `zoneinfo`.

## Deploying
Deploys run from AWS CloudShell (Node 22, `cdk deploy`); `cdk destroy` when done experimenting.
CloudShell's built-in Node 20 and `cdk` are too old (CLI must be >= 2.1149). One-time setup: install nvm
(github.com/nvm-sh/nvm install script), `nvm install 22 -b && nvm alias default 22 && npm install -g aws-cdk`
(binary only; home is about 1 GB). A fresh CloudShell home is mode 0777, which jsii refuses:
`chmod go-w ~` (also appended to ~/.bashrc). Order matters: open a new tab (nvm's Node 22 loads first),
then activate the venv; if `node --version` says v20, `deactivate; nvm use 22; hash -r` and re-activate.
Keep the CDK venv out of home: `python3 -m venv /tmp/cdkvenv && source /tmp/cdkvenv/bin/activate &&
pip install --no-cache-dir -r ~/DriveWise/infra/requirements.txt` (redo after CloudShell restarts).
If out of space: `pip cache purge; npm cache clean --force; rm -rf ~/.cache/* infra/cdk.out`.
pip "Invalid cross-device link" + a copytree error while bundling = home is full (report bundle ~85 MB
per copy). Fix (2026-12-07): `alias cdk='cdk -o /tmp/cdk.out'` in ~/.bashrc, so CDK builds in /tmp.
Shortcut: `cdkenv` (a function in CloudShell's ~/.bashrc, added 2026-12-05) recreates /tmp/cdkvenv if
CloudShell wiped /tmp, activates it and cd's to ~/DriveWise/infra. New tabs load it automatically.
CloudShell's CLI region = the console's region; the stack is in us-west-2 (smoke_test.sh pins it).
CloudShell home dirs are per region. Since 2026-11-28 the repo clone + Node/CDK live in the
**us-west-2** CloudShell, next to the stack (the old us-east-1 home is unused).

## Status
Done: repo, parsers, aggregation, CDK scaffold deployed, ingest handler and trip summaries
(tested locally with fake S3 and DynamoDB).
Next (roadmap revised 2026-11-14):
0. (done 2026-11-16) Housekeeping: handler/trip_summary committed, ADR 0001 accepted, README updated.
1. (done 2026-11-16) ADR 0003 written. Consequence for step 4: baseline/detect must ignore SUM items
   whose trip_id has no TRIP item (uncommitted ingests are visible through GSI1).
2. (done 2026-11-28) Phase 1 CDK stack deployed (S3 raw bucket, DynamoDB + GSI1, ingest Lambda,
   S3 trigger on raw/*.csv, least-privilege IAM, 14-day logs). `infra/smoke_test.sh` passed in
   CloudShell: sample CSV -> 1 TRIP + 25 SUM items; second upload skipped as duplicate.
3. (done 2026-11-28, ADR 0004) SQS + DLQ between S3 and ingest deployed:
   S3 -> IngestQueue (vis 360 s) -> IngestFn (batch 5, batchItemFailures) -> after 3 receives
   IngestDLQ (14 d) -> alarm, optional email via `cdk deploy -c alert_email=...`.
   Verified in CloudShell: `./smoke_test.sh` passed; `./smoke_test.sh --dlq` passed, broken CSV
   reached the DLQ after ~18 min.
4. Baseline/detect Lambdas (median/MAD, at least 5 trips, slope for drift), tested on synthetic
   drift data. Owner writes the logic.
   Status 2026-11-28: 17 real drives (50-116 min) uploaded via `infra/upload_drives.sh` as
   vehicle_id=mazda6; all 17 ingested. Sample-count check (fuel trims, per trip):
   warm_cruise 135-550 (solid, use as primary window); warm_idle 0-195, 7/17 trips <= 21
   (morning freeway commutes barely idle -> needs a min-count per window, e.g. >= 30);
   25-53% of warm morning driving is > 110 km/h and falls outside cruise (60-110).
   Morning (cold, fast) vs afternoon (stop-and-go) trips differ systematically.
   Some trips started already warm; owner will now start recording at engine start
   (needed for any warm-up-time metric: skip trips whose first coolant reading is warm).
   Decided 2026-11-28: added `warm_highway` (steady >110-180 km/h), SUMMARY_VERSION=2; real
   drives get 114-752 highway STFT samples/trip. Trips carry `summary_version`; older versions are
   re-summarized, `infra/reprocess.sh mazda6` re-triggers ingest (ADR 0003 update).
   Deployed + verified 2026-11-28: `./reprocess.sh mazda6` -> 17/17 "resummarized", 0 failed.
   2026-11-28: owner asked Claude to write the baseline logic (exception to the working-style rule;
   owner reviews it and must be able to explain it). `lambdas/baseline/baseline.py` + ADR 0005:
   per-trip window medians (count >= 30), median/MAD baseline, flags out_of_range / unusual_trip /
   shift / trend (Theil-Sen). Real drives: all metrics ok; 0 false alarms on synthetic data.
   Baseline Lambda (`lambdas/baseline/handler.py`) + nightly EventBridge rule (11:00 UTC) + BaselineErrors
   alarm added to the stack; writes `BASE#<param>#<window>` items; `infra/run_baseline.sh` runs it on demand.
   Deployed 2026-11-28.
   Min samples per window: decide in baseline code (start at 30; summaries store `count`).
   Baseline code must filter summaries by `summary_version` and committed TRIP items.
5. Bedrock report Lambda + EventBridge + SNS (ADR 0006). Written 2026-11-28, not deployed yet:
   baseline PutEvents "BaselineCompleted" -> rule -> ReportFn -> Claude Opus 5.5 on Bedrock
   (profile `us.anthropic.claude-opus-5-5`, AnthropicBedrock = bedrock-runtime; fallback Opus 4.8) ->
   S3 `reports/` + SNS ReportsTopic. Reports only new flags + Sunday digest; severity from rules;
   output schema + validate() so Claude can't add/drop findings; falls back to raw flags on failure.
   Deployed 2026-11-29; first test fell back to rules: bedrock-mantle 404'd every Claude model on this
   account, so switched to bedrock-runtime inference profiles (listed by `aws bedrock
   list-inference-profiles`). IAM: InvokeModel on the two profiles + foundation models only.
   Test end to end: `infra/run_report.sh mazda6 --claude` (expect written_by = the model id).
   Upload API and read API with caching: postponed (no second reader yet; scripts suffice).
   2026-12-07: AWS support declined Bedrock access (no reason; account ~7 months old). Report Lambda
   now has a provider switch: default `anthropic` (Anthropic API, model `claude-opus-5-5`, key in SSM
   SecureString `/drivewise/anthropic-api-key`, created by hand, IAM ssm:GetParameter on that one
   parameter, server-side refusal fallback `fallbacks: "default"`); `-c llm_provider=bedrock` restores
   the Bedrock path. Owner has $20 Anthropic API credit. ADR 0006 update section.
   Verified 2026-12-07: `run_report.sh mazda6 --claude` -> written_by `claude-opus-5-5`, digest
   all_good, email received. Still never run on a real flag (the car has none).
6. CloudWatch dashboard/alarms; load and failure tests; fill in README (cost, results, lessons).
   2026-12-05: README rewritten (architecture, results, cost estimates, lessons); owner to verify
   cost numbers and reword lessons in own voice. Cost Explorer has no data yet: around early January
   2027, replace the README cost table with real numbers (Billing -> Bills by service, Free Tier usage).
   2026-12-04: `DriveWise` dashboard added to the stack (ADR 0007): free AWS metrics + Logs Insights
   tables only, no custom metrics/metric filters. Deployed 2026-12-05. Bedrock: AWS support case opened
   (every Claude model 403 "not available for this account"; account is a few months old);
   reports run as rules-only fallback until access is granted. Remaining in step 6: README cost/results.
6b. 2026-12-07: phone stats page (ADR 0008). StatsFn behind a Lambda Function URL (auth NONE), key in
   SSM SecureString `/drivewise/stats-key` (created by `infra/stats_url.sh`, which prints the bookmark
   link; `--rotate` replaces it). Plain HTML + inline SVG, no JS, strict CSP. Reuses baseline.py
   (copied into the bundle; custom asset hash covers it). Owner chose engine/electrical health over
   fuel economy (not wanted). 2026-12-08: report emails end with the stats link (report Lambda gets
   ssm:GetParameter on the stats key; email still sent if the key is missing). Also 2026-12-08:
   page got overview tiles, a sentence per chart and a Theil-Sen trend line (no JS yet). Queued
   after upload, owner interested: tap/drag readout and linked-trip highlight across charts (small
   inline JS allowed by CSP hash, no chart library).
   NOT DEPLOYED YET as of 2026-12-07 (code + tests done, uncommitted). Next session starts here:
   deploy, `./stats_url.sh`, open on the phone, check the charts against real data (axis scaling,
   idle LTFT, battery cards), fix whatever looks off.
   Ideas queued (2026-12-07, owner to pick):
   - DONE 2026-12-08 (ADR 0009, deployed; owner uploaded from the iPhone home-screen link): upload
     from the phone. Gotchas hit while deploying: stats_url.sh only PRINTS links (nothing emailed);
     the emailed ?k= link has no upload card, use the ?u= one; a leftover PendingConfirmation SNS
     sub on AlertsTopic after a resend is harmless (expires in 3 days). Deploys don't send email. Second key
     /drivewise/upload-key (?u=), presigned POST, browser builds the raw/ key from the filename,
     script pinned by CSP hash, bucket CORS POST from *.lambda-url.us-west-2.on.aws. Original plan: Car Scanner exports a vertical CSV into a
     folder in the iPhone Files app. Plan: "Upload" button on the stats page -> presigned S3 POST
     (browser uploads straight to S3, no 6 MB Lambda limit), scoped to one prefix, .csv, size cap,
     ~15 min. Open points: drive date (ingest reads it from the date= folder; upload to inbox/ and
     take the date from the filename, as upload_drives.sh does), and a separate upload key, since a
     leaked link could then add junk (-> DLQ alarm). CSP form-action must allow the bucket URL.
   - Fire drill: a synthetic vehicle (e.g. `drill`) with an injected LTFT drift, run baseline +
     report end to end, so Claude writes a real finding once (nothing real has been flagged yet).
     Delete its data after. Good portfolio evidence.
   - Baseline history: baseline overwrites BASE# nightly, so past normal bands and "flag first seen"
     are lost. A small BASEHIST#<date> item per metric would let the page show how normal moved.
   - Winter watch: first cold months may shift coolant/LTFT; check for false flags before trusting
     the thresholds (REFERENCE_MAX=30 should adapt within ~3 weeks).
   - Cleanup: lambdas/detect/ is empty; aggregate.py is unused by the pipeline.
6c. 2026-12-10: sensor review of 27 local drives -> candidates for new rules (owner sets thresholds):
   fuel rail pressure @warm_idle (3060 kPa, MAD 30, 30 kPa steps, not weather-linked; HPFP wear) and
   O2 B1S2 V @warm_cruise (0.74 V, MAD 0.01, direction down; cat ageing). Oil temp stays context
   (r=0.89 with ambient). Knock retard @highway maybe context. Misfire counters + ATF/gear/lock-up
   only appeared on Nov 10 / Nov 9 (different Car Scanner connection profile?). Owner uses the
   "SkyActiv" profile; TODO owner records ~2 min idle with each profile (SkyActiv, OBD-2, OBD-2 AT)
   so we can diff sensor lists, then pick one with misfires + transmission data.
   Page sections planned: Engine, Electrical, Transmission (if data), Driving.
   Driving section DONE (not deployed): ingest driving_stats() on TRIP (distance, moving time, avg
   moving speed, top speed held 2 samples, max rpm, time by speed band, hard brake/accel estimate),
   SUMMARY_VERSION 3 -> needs `./reprocess.sh mazda6` after deploy.
   Also in v3: derived param rpm_per_kph (rpm / speed, speed <=3 s old, >=20 km/h). warm_highway =
   top gear locked: 17.17-17.26 on 26/27 local trips (MAD 0.01). Transmission card on the page
   (context). Candidate rule: floor ~0.3, direction up (tyre changes shift it 1-3%).
   Nov 9/10 drives = all the usual sensors PLUS 35-47 extras (misfires, ATF temp, gear, lock-up,
   torque, fuel level, tyre pressure, ABS wheel speeds) but speed only every 2.7-3.4 s vs 1.8 s:
   looks like a "log everything" sensor selection, not a different profile.
7. A30M ingest mapping, maybe?? depends we'll have to see data metrics and other factors that can 
   be extracted from it. 
