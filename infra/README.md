# DriveWise infrastructure (AWS CDK, Python)

One stack, `DriveWiseStack`, in us-west-2. Everything in it is billed per use,
so it costs close to nothing when idle.

## Ingest path
```
upload CSV -> S3 RawBucket (raw/*.csv) -> IngestQueue -> IngestFn -> DynamoDB Table (+GSI1)
                                              └─ 3 failures -> IngestDLQ -> alarm (optional email)

nightly 11:00 UTC: BaselineNightly -> BaselineFn -> reads TRIP#/SUM# -> writes BASE#<param>#<window>
                  BaselineFn -> EventBridge "BaselineCompleted" -> ReportFn -> Claude (Anthropic API; Bedrock optional)
                                                                   -> S3 reports/ + ReportsTopic email
```

| Resource | Notes |
|----------|-------|
| `RawBucket` | Public access blocked, SSE-S3, TLS only. `raw/` moves to Infrequent Access after 30 days. **Retained** on `cdk destroy` (it is the source of truth). |
| `Table` | `PK`/`SK` + `GSI1`, on-demand billing (ADR 0003). Destroyed with the stack, because it can be rebuilt from S3. |
| `IngestFn` | Python 3.13, arm64, 512 MB, 60 s. Code is `lambdas/ingest/` plus `lambdas/ingest/requirements.txt`. |
| `IngestLogs` | 14-day retention (Lambda's default keeps logs forever). |
| IAM | Read `raw/*` only. DynamoDB `GetItem`, `PutItem` and `BatchWriteItem` only. |
| `IngestQueue` | S3 events land here. Visibility timeout 360 s (6x the Lambda timeout). Lambda reads batches of 5 and reports partial failures. |
| `IngestDLQ` | Messages that failed 3 times, kept 14 days. Alarm `IngestDLQNotEmpty` fires on 1 or more (ADR 0004). |
| `BaselineFn` | Python 3.13, arm64, 256 MB, 120 s. Code is `lambdas/baseline/` (ADR 0005). DynamoDB `Query` and `BatchWriteItem` only; S3 can only list `raw/` folder names. |
| `BaselineNightly` | EventBridge schedule, 11:00 UTC daily, 2 retries. Alarm `BaselineErrors` fires on any failed run. |
| `ReportFn` | Python 3.13, arm64, 512 MB, 300 s, ~85 MB bundle (Anthropic SDK). Runs on each `BaselineCompleted` event; reports new flags and a Sunday digest (ADR 0006). Claude Opus 5.5 via the Anthropic API by default: key from SSM `/drivewise/anthropic-api-key`, IAM `ssm:GetParameter` on that one parameter. With `-c llm_provider=bedrock`: inference profile `us.anthropic.claude-opus-5-5`, `bedrock:InvokeModel` on Opus 5.5/4.8 only. Writes only `reports/` in S3. Reads the stats key (`/drivewise/stats-key`) to put the stats page link in each email. Alarm `ReportErrors`. |
| `Dashboard` (`DriveWise`) | Alarms, queue/DLQ depth, per-Lambda invocations/errors/duration, Logs Insights tables (ingest results, baseline runs, reports and who wrote them, errors). Free: AWS metrics + log queries only, no custom metrics (ADR 0007). URL in the `DashboardUrl` output. |
| `StatsFn` + Function URL | Python 3.13, arm64, 256 MB, 15 s. The phone stats page (ADR 0008): charts per metric with the normal band, flags and the latest report. Code is `lambdas/stats/` plus a copy of `lambdas/baseline/baseline.py`. Auth: `?k=` must match SSM `/drivewise/stats-key` (view) or `?u=` must match `/drivewise/upload-key` (view + upload, ADR 0009), otherwise 404 before any read. DynamoDB `Query`, list `raw/` and `reports/`, read `reports/*`, and `s3:PutObject` on `raw/*` only to sign 15-minute upload policies (the browser uploads straight to S3; bucket CORS allows POST from Lambda URLs). URL in the `StatsFunctionUrl` output. |
| `ReportsTopic` | SNS topic for health reports (email via `-c alert_email=` or `-c report_email=`). |

Bundling runs `pip install` locally (no Docker, which CloudShell lacks) and
targets Linux arm64 wheels, so it gives the same result from Windows or
CloudShell.

## Deploy (CloudShell)
```bash
cd DriveWise && git pull
cd infra
# CloudShell's home dir is ~1 GB, so keep the venv in /tmp (recreate it after a restart)
python3 -m venv /tmp/cdkvenv && source /tmp/cdkvenv/bin/activate
pip install --no-cache-dir -r requirements.txt
cdk diff            # review what will change
cdk deploy                               # or: cdk deploy -c alert_email=you@example.com
./smoke_test.sh     # upload the sample twice; expect 1 trip, then "duplicate"
./smoke_test.sh --dlq   # also: a broken CSV must reach the DLQ (~20 min)
./run_baseline.sh mazda6   # run the baseline now and show the saved results
./run_report.sh mazda6 --claude   # send a report now; --claude forces a Claude call
./stats_url.sh            # print the view link and the upload link (creates the keys the first time)
./fire_drill.sh           # fake fault -> rules -> report -> email -> page; cleans up after (--keep to look first)
```

Claude key (one time, default provider): store your Anthropic API key in SSM. Never commit it or paste it anywhere else:
`read -rs -p "Anthropic API key: " KEY; echo; aws ssm put-parameter --region us-west-2 --name /drivewise/anthropic-api-key --type SecureString --value "$KEY" --overwrite; unset KEY`
To use Bedrock instead (needs Anthropic model access on the account): `cdk deploy -c llm_provider=bedrock ...`.
With `alert_email` (or `report_email`), AWS sends a confirmation email; click it or alarms won't
be delivered. Replay dead-lettered files after a fix with "Start DLQ redrive"
in the SQS console.

Stats page: run `./stats_url.sh`, open the **upload** link on your phone and "Add to Home
Screen" (it shows the stats and has the Upload button). The view link is the one in the
report emails. Anyone with a link can use it: `./stats_url.sh --rotate` replaces the view
key, `--rotate-upload` the upload key (old links stop working within ~5 minutes).

Out of space: `pip cache purge; npm cache clean --force; rm -rf ~/.cache/* cdk.out`.
pip "Invalid cross-device link" while bundling also means home is full; build in /tmp
instead with `alias cdk='cdk -o /tmp/cdk.out'` in ~/.bashrc.
"CLI is not compatible with the CDK library" (cloud assembly schema mismatch): the
CDK CLI is older than `aws-cdk-lib` in requirements.txt (pinned, so this only happens
when I bump it). Update the CLI with `npm install -g aws-cdk@latest`, without sudo:
CloudShell's PATH uses the nvm copy in home, and `sudo npm` updates a different one.
Stack "does not exist": the CLI uses the console's region; the stack lives in
us-west-2 (`export AWS_REGION=us-west-2`).

## Test (no AWS needed)
```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q     # assertions on the synthesized template
```

## Tear down
`cdk destroy` removes everything except `RawBucket`. Delete the bucket by
hand (empty it first) if you really want the raw data gone.
