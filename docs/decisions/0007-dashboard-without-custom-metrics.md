# 0007: One dashboard, no custom metrics

Status: accepted

## Context
The pipeline needs a single place to answer "is it working?": did uploads get
ingested, did anything land in the dead-letter queue, did the nightly
baseline and report run, and did Claude write the report or did the fallback?
The project rule is near-zero cost when idle, with a $10/month budget alarm.

CloudWatch pricing shapes the design:
- The first 3 dashboards are free (up to 50 metrics each).
- Metrics AWS publishes for Lambda, SQS and DynamoDB are free.
- Each custom metric costs about $0.30/month. That includes metrics created
  by log metric filters, and each distinct dimension combination counts as
  its own metric.
- Logs Insights queries cost about $0.005 per GB scanned. These log groups
  hold kilobytes.

## Decision
One CDK-defined dashboard, `DriveWise`. Its URL is in the `DashboardUrl`
stack output. It is built only from:
- AWS metrics:
  - invocations, errors and max duration for each Lambda
  - queue depth, oldest message age and DLQ depth
  - DynamoDB consumed capacity
  - the status of the three alarms
- Logs Insights tables over the JSON lines the Lambdas already print:
  - ingest results grouped by status
  - the latest baseline runs (ok / flagged / learning counts)
  - the latest reports (level, and `written_by`: model or rules)
  - a combined errors and model-fallbacks view

There are no metric filters and no custom metrics. A stack test enforces
this.

## Why
- **Ops data vs car data.** The dashboard shows whether the pipeline works.
  The car's health (fuel trim and so on) lives in the reports and in DynamoDB.
  Charting it here would mean publishing about 14 custom metrics, about
  $4/month, which is 40% of the budget, to see numbers the weekly report
  already explains.
- **Log queries over log-derived metrics.** The Lambdas already log one JSON
  line per file or run. Insights reads those directly, for free at this
  scale, and nothing new has to be maintained.

## Tradeoffs
- Log-query widgets only cover the 14-day log retention, and they run when
  the dashboard is opened, so they can't drive alarms. Alarms stay on the
  free AWS metrics (ADR 0004, and the error alarms in the stack).
- There is no billing widget. The `EstimatedCharges` metric lives only in
  us-east-1 and needs billing alerts turned on. The $10 budget alarm already
  covers cost.
- If car metrics are ever wanted on a chart, embedded metric format from the
  baseline Lambda would be the way. Budget for it first.
