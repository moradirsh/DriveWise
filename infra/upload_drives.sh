#!/usr/bin/env bash
# Upload Car Scanner drive logs to the raw bucket with the key layout ingest expects:
#   raw/vehicle_id=<id>/date=YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.csv
# Run in CloudShell. Usage: ./upload_drives.sh <vehicle_id> <file.csv> [more.csv ...]
#   e.g. ./upload_drives.sh mazda6 /tmp/drives/*.csv
# Files already in S3 are skipped. Spaces in names become "_" in the key.
set -euo pipefail
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

VEHICLE=${1:?usage: $0 <vehicle_id> <file.csv>...}; shift
[[ $VEHICLE =~ ^[A-Za-z0-9_-]+$ ]] || { echo "vehicle_id may only use letters, digits, _ and -"; exit 1; }
[ $# -gt 0 ] || { echo "no files given"; exit 1; }

BUCKET=$(aws cloudformation describe-stacks --stack-name DriveWiseStack \
  --query "Stacks[0].Outputs[?OutputKey=='RawBucketName'].OutputValue" --output text)
TABLE=$(aws cloudformation describe-stacks --stack-name DriveWiseStack \
  --query "Stacks[0].Outputs[?OutputKey=='TableName'].OutputValue" --output text)

uploaded=0
for f in "$@"; do
  if [ ! -f "$f" ]; then
    echo "no such file: $f (if this is a pattern like *.csv, nothing matched; check the folder with ls -R)"
    continue
  fi
  name=$(basename "$f")
  if [[ ! $name =~ ^([0-9]{4}-[0-9]{2}-[0-9]{2})[_\ ]([0-9]{2}-[0-9]{2}-[0-9]{2})\.csv$ ]]; then
    echo "skip (name is not YYYY-MM-DD_HH-MM-SS.csv): $name"; continue
  fi
  day=${BASH_REMATCH[1]}
  key="raw/vehicle_id=$VEHICLE/date=$day/${day}_${BASH_REMATCH[2]}.csv"
  if aws s3api head-object --bucket "$BUCKET" --key "$key" >/dev/null 2>&1; then
    echo "already in S3: $key"; continue
  fi
  aws s3 cp "$f" "s3://$BUCKET/$key" --only-show-errors
  echo "uploaded: $key"
  uploaded=$((uploaded + 1))
done

echo "$uploaded file(s) uploaded. Ingest runs within a minute; check with:"
echo "  aws dynamodb query --table-name $TABLE --select COUNT --key-condition-expression 'PK = :pk AND begins_with(SK, :t)' \\"
echo "    --expression-attribute-values '{\":pk\":{\"S\":\"VEH#$VEHICLE\"},\":t\":{\"S\":\"TRIP#\"}}' --region us-west-2"
