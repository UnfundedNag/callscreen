#!/bin/sh
# Push a voicemail recording to ntfy. NTFY_TOPIC_URL comes from the container
# environment (compose <- .env). Silent no-op if unset or file missing.
FILE="$1"
CALLER="${2:-unknown}"
[ -n "$NTFY_TOPIC_URL" ] || exit 0
[ -f "$FILE" ] || exit 0
curl -s -m 20 -T "$FILE" \
  ${NTFY_TOKEN:+-H "Authorization: Bearer $NTFY_TOKEN"} \
  -H "Title: Voicemail from $CALLER (screener offline)" \
  -H "Filename: $(basename "$FILE")" \
  "$NTFY_TOPIC_URL" >/dev/null 2>&1
