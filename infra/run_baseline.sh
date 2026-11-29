#!/usr/bin/env bash
# Run the baseline Lambda now instead of waiting for the nightly schedule, and show the results.
# Run in CloudShell from infra/. Usage: ./run_baseline.sh [vehicle_id]   (no id = every vehicle in raw/)
set -euo pipefail
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

out() {
  aws cloudformation describe-stacks --stack-name DriveWiseStack \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
FN=$(out BaselineFunctionName)
TABLE=$(out TableName)

if [ -n "${1:-}" ]; then
  [[ $1 =~ ^[A-Za-z0-9_-]+$ ]] || { echo "vehicle_id may only use letters, digits, _ and -"; exit 1; }
  PAYLOAD="{\"vehicle_ids\": [\"$1\"]}"
else
  PAYLOAD="{}"
fi

RESP=$(mktemp)
aws lambda invoke --function-name "$FN" --payload "$PAYLOAD" \
  --cli-binary-format raw-in-base64-out "$RESP" --query FunctionError --output text
echo "Summary:"
python3 -m json.tool "$RESP"

if [ -n "${1:-}" ]; then
  echo
  echo "Saved results for $1:"
  aws dynamodb query --table-name "$TABLE" \
    --key-condition-expression "PK = :pk AND begins_with(SK, :b)" \
    --expression-attribute-values "{\":pk\":{\"S\":\"VEH#$1\"},\":b\":{\"S\":\"BASE#\"}}" \
    --query "Items[].[SK.S, status.S, n_trips.N, baseline.M.median.N, recent_median.N]" \
    --output table
fi
rm -f "$RESP"
