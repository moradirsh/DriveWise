# 0004: SQS queue and dead-letter queue in front of ingest

Status: accepted

## Context
In Phase 1, S3 invoked the ingest Lambda directly (asynchronously). When an
invocation failed, Lambda retried twice and then dropped the event. The only
record was a log line. Failures are expected, not hypothetical:
- ADR 0002 deliberately raises on an unexpected unit (a changed app setting).
- A file from an unsupported source, or with a bad key, raises.
- Throttling or a timeout on a large file.

A dropped event means a drive is silently missing from the baselines.

## Decision
```
S3 (raw/*.csv) -> IngestQueue -> IngestFn
                     └─ 3 failed receives -> IngestDLQ (14 days) -> CloudWatch alarm (-> optional email)
```
- The S3 notification targets an SQS queue. The Lambda reads the queue with an
  event source mapping (batch size 5).
- **Partial batch failures:** the handler processes each message on its own and
  returns `batchItemFailures` with only the failed message IDs. Good files in
  the same batch are not retried.
- **`maxReceiveCount = 3`:** a message that fails 3 times moves to the DLQ.
- **Visibility timeout = 6x the Lambda timeout (360 s)**, following AWS
  guidance, so a message is not handed out again while a slow invocation is
  still processing it.
- **DLQ retention 14 days** (the SQS maximum), long enough to notice, fix, and
  replay.
- **Alarm** when the DLQ has 1 or more visible messages. Email is optional and
  is passed at deploy time (`-c alert_email=...`), so no address is committed
  to the public repo.

Retries are safe because ingest is idempotent (ADR 0003): a retried file either
rewrites identical summaries or stops at the trip-item check.

## Tradeoffs
- **Slow to dead-letter.** A permanently broken file takes about 18 minutes
  (3 receives x 6 min) to reach the DLQ. Acceptable for a batch pipeline. The
  failure is logged on the first attempt anyway.
- **Permanent errors are retried too.** A unit mismatch will fail identically
  3 times. Classifying errors as retryable or not was considered and rejected
  for now: it adds code paths to test, and 3 cheap retries cost nothing.
- **Idle polling.** The Lambda's SQS poller long-polls continuously, which is
  roughly hundreds of thousands of empty receives a month. That is inside the
  SQS free tier (1M requests/month) and costs cents beyond it. It is the one
  "always on" part of the stack, so it should be watched on the bill.
- **One extra hop.** It adds a little latency, which is irrelevant for
  uploaded drive logs.

## Replay
After fixing the cause (for example, adding a unit to the allowlist), move the
messages back with SQS "Start DLQ redrive" in the console, or
`aws sqs start-message-move-task --source-arn <dlq-arn>`.
