#!/usr/bin/env bash
# Call screener status at a glance: services, dependencies, last calls.
cd "$(dirname "$0")/.."
set -a; . ./.env 2>/dev/null; set +a

g() { printf '\033[32m%s\033[0m' "$1"; }
r() { printf '\033[31m%s\033[0m' "$1"; }
chk() { [ "$1" = 0 ] && g OK || r DOWN; }
# TCP reachability without nc: bash /dev/tcp with a 2s timeout
tcp() { timeout 2 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

echo "== containers =="
docker compose -p callscreen ps --format 'table {{.Name}}\t{{.Status}}' 2>/dev/null

echo
echo "== dependencies =="
curl -sf -m 3 http://127.0.0.1:6002/health >/dev/null 2>&1;            echo "screener:    $(chk $?)"
docker exec callscreen-asterisk-1 asterisk -rx "core show version" >/dev/null 2>&1; echo "asterisk:    $(chk $?)"
tcp 127.0.0.1 5001;                                  echo "avr-core:    $(chk $?)"
curl -sf -m 3 http://127.0.0.1:8092/v1/health >/dev/null 2>&1;         echo "ntfy:        $(chk $?)"
curl -sf -m 3 "${LLM_BASE_URL}/api/tags" >/dev/null 2>&1; echo "llm:         $(chk $?)"
tcp "${CHATTERBOX_HOST}" "${CHATTERBOX_PORT:-10200}"; echo "chatterbox:  $(chk $?)"
curl -sf -m 5 --http1.1 -u "${CARDDAV_USER:-screener}:$CARDDAV_PASSWORD" -X PROPFIND \
  "$CARDDAV_URL/remote.php/dav/addressbooks/users/${CARDDAV_USER:-screener}/" >/dev/null 2>&1; echo "contacts:    $(chk $?)"

echo
echo "== softphone registration =="
docker exec callscreen-asterisk-1 asterisk -rx "pjsip show contacts" 2>/dev/null | grep -E "owner/|No objects" | sed 's/^ *//'

echo
echo "== last 10 calls =="
ls -t data/calls/*.json 2>/dev/null | head -10 | while read -r f; do
  python3 -c "
import json,sys
c = json.load(open('$f'))
name = c.get('contact_name') or ''
print(f\"{c['started'][:16]}  {c.get('classification','?'):<16} {c.get('caller','?'):<14} {name}\")" 2>/dev/null
done

echo
echo "== disk =="
du -sh data/calls data/vm data/tts-cache data/ntfy 2>/dev/null
