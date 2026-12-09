#!/usr/bin/env bash
# Prints the private link to the phone stats page (ADR 0008). Creates the secret key the first time.
#
#   ./stats_url.sh            print the link (creates the key if it doesn't exist yet)
#   ./stats_url.sh --rotate   make a new key: old links stop working within ~5 minutes
#
# Open the link on your phone and "Add to Home Screen". Anyone with the link
# can see the page, so don't paste it anywhere public.
set -euo pipefail
export AWS_REGION=us-west-2
PARAM=/drivewise/stats-key

if [ "${1:-}" = "--rotate" ] || ! aws ssm get-parameter --name "$PARAM" >/dev/null 2>&1; then
  aws ssm put-parameter --name "$PARAM" --type SecureString --overwrite \
    --value "$(openssl rand -hex 24)" >/dev/null
  echo "New key stored in SSM $PARAM."
fi

URL=$(aws cloudformation describe-stacks --stack-name DriveWiseStack \
  --query "Stacks[0].Outputs[?OutputKey=='StatsFunctionUrl'].OutputValue" --output text)
KEY=$(aws ssm get-parameter --name "$PARAM" --with-decryption --query Parameter.Value --output text)
echo "${URL}?k=${KEY}"
