#!/usr/bin/env bash
# Send a health report now (instead of waiting for the nightly baseline -> report chain).
# Run in CloudShell from infra/. Usage: ./run_report.sh <vehicle_id> [--claude]
#   --claude  call Claude even if nothing is flagged (checks the model path end to end)
# Always sends (force), as a digest. Needs a baseline first: ./run_baseline.sh <vehicle_id>
set -euo pipefail
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

VEHICLE=${1:?usage: $0 <vehicle_id> [--claude]}
[[ $VEHICLE =~ ^[A-Za-z0-9_-]+$ ]] || { echo "vehicle_id may only use letters, digits, _ and -"; exit 1; }
USE_CLAUDE=false
[ "${2:-}" = "--claude" ] && USE_CLAUDE=true

FN=$(aws cloudformation describe-stacks --stack-name DriveWiseStack \
  --query "Stacks[0].Outputs[?OutputKey=='ReportFunctionName'].OutputValue" --output text)
RESP=$(mktemp)
aws lambda invoke --function-name "$FN" --cli-binary-format raw-in-base64-out \
  --payload "{\"vehicle_id\": \"$VEHICLE\", \"digest\": true, \"force\": true, \"use_claude\": $USE_CLAUDE}" \
  "$RESP" --query FunctionError --output text | grep -v "^None$" || true
python3 -m json.tool "$RESP"
rm -f "$RESP"
echo "written_by = the model id means Claude wrote it; \"rules\" means the fallback ran (check the ReportLogs)."
