#!/usr/bin/env bash
# Re-run ingest on a vehicle's raw CSVs already in S3 (e.g. after SUMMARY_VERSION changes).
# Each object is copied onto itself with a new metadata tag. The bytes are untouched, so
# trip_id stays the same, but S3 emits a fresh ObjectCreated event -> queue -> Lambda.
# Trips at the current version are skipped as duplicates; older ones are re-summarized.
# Run in CloudShell. Usage: ./reprocess.sh <vehicle_id>
set -euo pipefail
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

VEHICLE=${1:?usage: $0 <vehicle_id>}
[[ $VEHICLE =~ ^[A-Za-z0-9_-]+$ ]] || { echo "vehicle_id may only use letters, digits, _ and -"; exit 1; }

out() {
  aws cloudformation describe-stacks --stack-name DriveWiseStack \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
BUCKET=$(out RawBucketName)
LOGS=$(out IngestLogGroupName)
PREFIX="raw/vehicle_id=$VEHICLE/"
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)

N=$(aws s3 ls "s3://$BUCKET/$PREFIX" --recursive | grep -c '\.csv$' || true)
[ "$N" -gt 0 ] || { echo "no CSVs under s3://$BUCKET/$PREFIX"; exit 1; }
echo "Re-triggering ingest for $N file(s) under $PREFIX"

aws s3 cp "s3://$BUCKET/$PREFIX" "s3://$BUCKET/$PREFIX" --recursive \
  --exclude "*" --include "*.csv" \
  --metadata-directive REPLACE --metadata "reprocessed=$START" --only-show-errors

echo "Waiting for ingest results (up to 3 min)..."
for _ in $(seq 1 36); do
  DONE=$(aws logs tail "$LOGS" --since "$START" 2>/dev/null | grep -cE '"status": "(resummarized|duplicate|ingested|failed)"' || true)
  [ "$DONE" -ge "$N" ] && break
  sleep 5
done
aws logs tail "$LOGS" --since "$START" 2>/dev/null | grep -oE '"status": "[a-z]+"' | sort | uniq -c
echo "Expect $N total. Anything 'failed' is retried and, if it keeps failing, lands in the DLQ."
