#!/usr/bin/env bash
# Fire drill: prove the alert path works end to end on the deployed stack, before a real fault needs it.
#   1. upload 8 fake drives with a planted fault (fuel trim drifting from ~2% to ~9%) -> ingest
#   2. run the baseline for them -> the rules must flag ltft_b1_pct@warm_cruise
#   3. the baseline's event triggers the report on its own (same path as the nightly run)
#      -> a report must land in S3 and the email must go out (check your inbox)
#   4. the stats page must show the flag and an open issue; the Issues, issue and Ask pages must load
# Uses vehicle_id=firedrill, so real data is never touched. One Claude call (a few cents).
# Run in CloudShell from infra/.
# Usage: ./fire_drill.sh          run the drill, then delete the fake vehicle
#        ./fire_drill.sh --keep   leave it, to look at the page (?v=firedrill); clean up later with --clean
#        ./fire_drill.sh --clean  delete the fake vehicle only
set -euo pipefail
export AWS_REGION=us-west-2 AWS_DEFAULT_REGION=us-west-2

VEHICLE=firedrill
METRIC=ltft_b1_pct@warm_cruise
MODE=${1:-run}

out() {
  aws cloudformation describe-stacks --stack-name DriveWiseStack \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
BUCKET=$(out RawBucketName)
TABLE=$(out TableName)
INGEST_LOGS=$(out IngestLogGroupName)
REPORT_LOGS=$(out ReportLogGroupName)
BASELINE_FN=$(out BaselineFunctionName)
STATS_URL=$(out StatsFunctionUrl)

fail() { echo "FAIL: $*"; echo "(the fake vehicle is left in place for a look; ./fire_drill.sh --clean removes it)"; exit 1; }

clean() {
  echo "Removing $VEHICLE data"
  aws dynamodb query --table-name "$TABLE" \
    --key-condition-expression "PK = :pk" \
    --expression-attribute-values "{\":pk\":{\"S\":\"VEH#$VEHICLE\"}}" \
    --projection-expression "SK" --query "Items[].SK.S" --output text | tr '\t' '\n' |
  while read -r SK; do
    [ -n "$SK" ] && [ "$SK" != "None" ] || continue
    aws dynamodb delete-item --table-name "$TABLE" \
      --key "{\"PK\":{\"S\":\"VEH#$VEHICLE\"},\"SK\":{\"S\":\"$SK\"}}"
  done
  aws s3 rm "s3://$BUCKET/raw/vehicle_id=$VEHICLE/" --recursive --only-show-errors
  aws s3 rm "s3://$BUCKET/reports/vehicle_id=$VEHICLE/" --recursive --only-show-errors
}

if [ "$MODE" = "--clean" ]; then clean; echo "Done."; exit 0; fi
[ "$MODE" = "run" ] || [ "$MODE" = "--keep" ] || { echo "usage: $0 [--keep|--clean]"; exit 1; }

clean  # start from nothing, so the report sees the flag as new
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

echo "1/4 Uploading 8 fake drives (fuel trim ~2% for 5 trips, then ~9% for 3)"
python3 "$(dirname "$0")/fire_drill_data.py" "$WORK" > "$WORK/files.txt"
while read -r F; do
  NAME=$(basename "$F")
  aws s3 cp "$F" "s3://$BUCKET/raw/vehicle_id=$VEHICLE/date=${NAME:0:10}/$NAME" --only-show-errors
done < "$WORK/files.txt"
N=$(wc -l < "$WORK/files.txt")
for _ in $(seq 1 36); do
  DONE=$(aws logs tail "$INGEST_LOGS" --since "$START" 2>/dev/null | grep "vehicle_id=$VEHICLE" |
         grep -c '"status": "ingested"' || true)
  [ "$DONE" -ge "$N" ] && break
  sleep 5
done
[ "$DONE" -ge "$N" ] || fail "only $DONE of $N drives ingested after 3 min (check $INGEST_LOGS)"
echo "    ingested $DONE/$N"

echo "2/4 Running the baseline rules"
RESP="$WORK/baseline.json"
aws lambda invoke --function-name "$BASELINE_FN" --cli-binary-format raw-in-base64-out \
  --payload "{\"vehicle_ids\": [\"$VEHICLE\"]}" "$RESP" --query FunctionError --output text | grep -v "^None$" || true
FLAGS=$(python3 - "$RESP" "$METRIC" <<'EOF'
import json, sys
v = json.load(open(sys.argv[1]))["vehicles"][0]
print(" ".join(f["metric"] + ":" + "+".join(f["flags"]) for f in v.get("flagged", [])))
EOF
)
echo "    flagged: ${FLAGS:-nothing}"
case " $FLAGS " in *" $METRIC:"*) ;; *) fail "the rules did not flag $METRIC" ;; esac
[ "$(echo "$FLAGS" | wc -w)" = 1 ] || fail "something besides $METRIC was flagged"

echo "3/4 Waiting for the report (the baseline's event triggers it; Claude takes up to a minute)"
KEY=""
for _ in $(seq 1 36); do
  KEY=$(aws s3 ls "s3://$BUCKET/reports/vehicle_id=$VEHICLE/" 2>/dev/null | awk '{print $4}' | tail -1 || true)
  [ -n "$KEY" ] && break
  sleep 5
done
[ -n "$KEY" ] || fail "no report in S3 after 3 min (check $REPORT_LOGS)"
aws s3 cp "s3://$BUCKET/reports/vehicle_id=$VEHICLE/$KEY" "$WORK/report.json" --only-show-errors
python3 - "$WORK/report.json" "$METRIC" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))
print(f"    level={r['level']} written_by={r['written_by']}")
print(f"    headline: {r['report'].get('headline', '')}")
assert sys.argv[2] in r["signature"], "report does not mention the flagged metric"
EOF
aws logs tail "$REPORT_LOGS" --since "$START" 2>/dev/null | grep "\"vehicle\": \"$VEHICLE\"" |
  grep -q '"status": "sent"' || fail "report saved but no 'sent' in $REPORT_LOGS"
echo "    email sent: look for \"$VEHICLE\" in your inbox"

echo "4/4 Checking the stats page"
SKEY=$(aws ssm get-parameter --name /drivewise/stats-key --with-decryption \
       --query Parameter.Value --output text 2>/dev/null || true)
if [ -z "$SKEY" ]; then
  echo "    skipped: no stats key yet (./stats_url.sh creates it)"
else
  PAGE=$(curl -s "${STATS_URL%/}/?k=$SKEY&v=$VEHICLE&r=30")
  ISSUE=$(curl -s "${STATS_URL%/}/?k=$SKEY&v=$VEHICLE&r=30&i=ltft_b1_pct%40warm_cruise")
  ISSUES=$(curl -s "${STATS_URL%/}/?k=$SKEY&v=$VEHICLE&r=30&p=issues")
  ASK=$(curl -s "${STATS_URL%/}/?k=$SKEY&v=$VEHICLE&p=ask")
  unset SKEY
  echo "$PAGE" | grep -qE "Flagged: [a-z ,]*shift" || fail "the stats page does not show the flag"
  echo "$PAGE" | grep -q 'class="dot out"' || fail "the stats page has no red (outside normal) dots"
  echo "$PAGE" | grep -q '1 open issue: Long-term fuel trim, cruise' || fail "the stats page has no open issue link"
  echo "$ISSUES" | grep -q "<h1>Issues</h1>" || fail "the Issues page did not load"
  echo "$ISSUE" | grep -q "<h1>Long-term fuel trim, cruise</h1>" || fail "the issue page did not load"
  echo "$ASK" | grep -q "<h1>Ask your car</h1>" || fail "the Ask page did not load (AI features off?)"
  if echo "$ASK" | grep -q "<textarea"; then fail "the view link shows the Ask box (only the upload link may call the model)"; fi
  echo "    page shows the flag, red dots and the open issue; the Issues, issue and Ask pages load"
fi

echo "PASS: fault -> rules -> report -> email -> page all work"
if [ "$MODE" = "--keep" ]; then
  echo "Kept $VEHICLE. Open your stats link with &v=$VEHICLE added; ./fire_drill.sh --clean when done."
else
  clean
fi
