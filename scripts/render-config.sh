#!/usr/bin/env bash
# Render asterisk/templates/*.tmpl -> asterisk/conf/ using values from .env.
# Generates AMI_SECRET / ARI_SECRET into .env on first run.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || { cp .env.example .env; chmod 600 .env; echo "created .env from example"; }

for var in AMI_SECRET ARI_SECRET SOFTPHONE_SIP_PASSWORD; do
  if ! grep -q "^${var}=." .env; then
    sed -i "/^${var}=$/d" .env
    echo "${var}=$(openssl rand -hex 16)" >> .env
    echo "generated ${var}"
  fi
done

set -a; . ./.env; set +a
: "${TRUNK_MATCH:?TRUNK_MATCH must be set in .env}"

mkdir -p asterisk/conf
for t in asterisk/templates/*.tmpl; do
  out="asterisk/conf/$(basename "${t%.tmpl}")"
  envsubst '${TRUNK_MATCH} ${AMI_SECRET} ${ARI_SECRET} ${TELNYX_DID} ${SOFTPHONE_SIP_PASSWORD}' < "$t" > "$out"
  echo "rendered $out"
done
