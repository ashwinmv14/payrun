#!/bin/bash
# Live kill for the demo: poll the executor's Nasiko logs (search, not -f) until a NEW batch is
# accepted, wait DELAY seconds, then `nasiko restart` the executor. Times are UTC with milliseconds.
# Usage: scripts/kill_after_accept.sh <agent> <delay-seconds> <out-file>
AGENT="$1"
DELAY="$2"
OUT="$3"
now() { python3 -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3])'; }
seen() { nasiko logs "$AGENT" -n 200 --since 10m --search "accepted batch" 2>&1 | grep -oE "accepted batch [^ ]+" | sort -u; }
BASE="$(seen)"
echo "WATCH_START $(now) agent=$AGENT delay=${DELAY}s known=$(echo "$BASE" | grep -c accepted)" >> "$OUT"
while true; do
  NEW="$(seen | grep -vxF "$BASE" | head -1)"
  if [ -n "$NEW" ]; then
    echo "ACCEPT_SEEN $(now) $NEW" >> "$OUT"
    nasiko logs "$AGENT" -n 200 --since 10m --search "$NEW" 2>&1 | grep -v durabletask | head -1 >> "$OUT"
    python3 -c "import time; time.sleep($DELAY)"
    echo "RESTART_SENT $(now)" >> "$OUT"
    nasiko restart "$AGENT" >> "$OUT" 2>&1
    echo "RESTART_RETURNED $(now)" >> "$OUT"
    exit 0
  fi
  python3 -c "import time; time.sleep(2)"
done
