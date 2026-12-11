#!/usr/bin/env bash
# Prints the private links to the phone stats page (ADR 0008) and its upload page (ADR 0009).
# Creates the secret keys the first time.
#
#   ./stats_url.sh                  print both links (creates missing keys)
#   ./stats_url.sh --rotate         new VIEW key: the emailed link changes, old ones stop within ~5 min
#   ./stats_url.sh --rotate-upload  new UPLOAD key: re-save the home-screen bookmark afterwards
#
# Put the UPLOAD link on your phone's home screen (it shows the stats too).
# The VIEW link is the one in the report emails. Don't paste either anywhere public.
set -euo pipefail
export AWS_REGION=us-west-2

ensure_key() {  # $1 = parameter name, $2 = "rotate" to replace it
  if [ "${2:-}" = rotate ] || ! aws ssm get-parameter --name "$1" >/dev/null 2>&1; then
    aws ssm put-parameter --name "$1" --type SecureString --overwrite \
      --value "$(openssl rand -hex 24)" >/dev/null
    echo "New key stored in SSM $1."
  fi
}

ensure_key /drivewise/stats-key "$([ "${1:-}" = --rotate ] && echo rotate)"
ensure_key /drivewise/upload-key "$([ "${1:-}" = --rotate-upload ] && echo rotate)"

URL=$(aws cloudformation describe-stacks --stack-name DriveWiseStack \
  --query "Stacks[0].Outputs[?OutputKey=='StatsFunctionUrl'].OutputValue" --output text)
get() { aws ssm get-parameter --name "$1" --with-decryption --query Parameter.Value --output text; }

echo "View (emailed):        ${URL}?k=$(get /drivewise/stats-key)"
echo "Upload (home screen):  ${URL}?u=$(get /drivewise/upload-key)"
echo
echo "These links are only shown here, nothing is emailed. Copy the Upload link to your"
echo "phone (AirDrop/text it to yourself) and Add to Home Screen. Report emails include"
echo "the View link at the bottom."
