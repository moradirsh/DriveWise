#!/usr/bin/env bash
# End-to-end check against the deployed stack (run in CloudShell from infra/).
#   1. upload a sample CSV to raw/ -> expect 1 TRIP item + SUM items in DynamoDB
#   2. upload the same file again  -> expect still 1 TRIP item (idempotent)
#   --dlq: also upload a broken CSV -> expect the failure logged right away, and
#          the message in the dead-letter queue after 3 tries (~18-20 min wait)
# Usage: ./smoke_test.sh [--dlq] [path/to/YYYY-MM-DD_HH-MM-SS.csv]
# Uses vehicle_id=smoketest (wiped at the start) so it never touches real data.
set -euo pipefail

STACK=DriveWiseStack
# The stack is pinned to us-west-2 in app.py; CloudShell defaults to the console's region.
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

TEST_DLQ=false
if [ "${1:-}" = "--dlq" ]; then TEST_DLQ=true; shift; fi
SAMPLE=${1:-../sample-data/2026-11-07_14-53-58.csv}
VEHICLE=smoketest

out() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
BUCKET=$(out RawBucketName)
TABLE=$(out TableName)
LOGS=$(out IngestLogGroupName)
DLQ_URL=$(out IngestDLQUrl)

NAME=$(basename "$SAMPLE")
DAY=${NAME:0:10}   # the handler takes the trip date from the key
KEY="raw/vehicle_id=$VEHICLE/date=$DAY/$NAME"
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)   # only look at logs from this run

count() {  # count items for the vehicle whose SK starts with $1
  aws dynamodb query --table-name "$TABLE" --select COUNT --query Count \
    --key-condition-expression "PK = :pk AND begins_with(SK, :p)" \
    --expression-attribute-values "{\":pk\":{\"S\":\"VEH#$VEHICLE\"},\":p\":{\"S\":\"$1\"}}"
}

wait_for_log() {  # wait until this run's ingest logs mention $1 (up to ~90 s)
  for _ in $(seq 1 18); do
    if aws logs tail "$LOGS" --since "$START" 2>/dev/null | grep -q "$1"; then return 0; fi
    sleep 5
  done
  echo "FAIL: no '$1' in $LOGS after 90 s"; aws logs tail "$LOGS" --since "$START" || true; exit 1
}

echo "Clearing old $VEHICLE items from $TABLE"
aws dynamodb query --table-name "$TABLE" \
  --key-condition-expression "PK = :pk" \
  --expression-attribute-values "{\":pk\":{\"S\":\"VEH#$VEHICLE\"}}" \
  --projection-expression "SK" --query "Items[].SK.S" --output text | tr '\t' '\n' |
while read -r SK; do
  [ -n "$SK" ] && [ "$SK" != "None" ] || continue
  aws dynamodb delete-item --table-name "$TABLE" \
    --key "{\"PK\":{\"S\":\"VEH#$VEHICLE\"},\"SK\":{\"S\":\"$SK\"}}"
done

echo "Uploading $NAME to s3://$BUCKET/$KEY"
aws s3 cp "$SAMPLE" "s3://$BUCKET/$KEY" --only-show-errors
wait_for_log '"status": "ingested"'
TRIPS=$(count "TRIP#"); SUMS=$(count "SUM#")
echo "after 1st upload: TRIP items=$TRIPS, SUM items=$SUMS"
[ "$TRIPS" = 1 ] && [ "$SUMS" -gt 0 ] || { echo "FAIL: expected 1 trip and some summaries"; exit 1; }

echo "Uploading the same file again"
aws s3 cp "$SAMPLE" "s3://$BUCKET/$KEY" --only-show-errors
wait_for_log '"status": "duplicate"'
TRIPS2=$(count "TRIP#")
echo "after 2nd upload: TRIP items=$TRIPS2"
[ "$TRIPS2" = 1 ] || { echo "FAIL: duplicate upload created a second trip"; exit 1; }

echo "PASS: ingest works and duplicate uploads are skipped"

$TEST_DLQ || { echo "(run with --dlq to also test the dead-letter queue)"; exit 0; }

# --- Failure path: a Car Scanner file with an impossible unit (ADR 0002 raises) ---
BAD=$(mktemp --suffix=.csv)
printf 'SECONDS;PID;VALUE;UNITS;\n53649.5;Engine RPM;800;furlongs;\n' > "$BAD"
BAD_KEY="raw/vehicle_id=$VEHICLE/date=$DAY/smoke_bad_unit.csv"
echo "Uploading a broken CSV to s3://$BUCKET/$BAD_KEY"
aws s3 cp "$BAD" "s3://$BUCKET/$BAD_KEY" --only-show-errors
rm -f "$BAD"
wait_for_log "furlongs"
echo "failure logged on first try (it will be retried, then dead-lettered)"

echo "Waiting for the message to reach the DLQ (3 tries x 6 min visibility; up to 25 min)..."
for i in $(seq 1 50); do
  N=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
        --attribute-names ApproximateNumberOfMessages \
        --query Attributes.ApproximateNumberOfMessages --output text)
  if [ "$N" -ge 1 ]; then
    echo "DLQ has $N message(s) after ~$((i / 2)) min"
    echo "Cleaning up: purging DLQ and deleting the broken file"
    aws sqs purge-queue --queue-url "$DLQ_URL"
    aws s3 rm "s3://$BUCKET/$BAD_KEY" --only-show-errors
    echo "PASS: failing files end up in the DLQ instead of disappearing"
    exit 0
  fi
  sleep 30
done
echo "FAIL: nothing in the DLQ after 25 min"; exit 1
