#!/bin/bash
# Live kill: stream an agent's Nasiko logs and run `nasiko restart <agent>` the moment a line shows
# the given step finished. Times are UTC with milliseconds.
# Usage: scripts/kill_on_step.sh <agent> "<step>" <exclude-text> <out-file>
#   e.g. scripts/kill_on_step.sh payrun-executor-ashwinkumar "pay:INV-004" 1bd2311d runs/live/kill_a_watch.log
AGENT="$1"
STEP="$2"
EXCLUDE="$3"
OUT="$4"
now() { python3 -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3])'; }
echo "WATCH_START $(now) agent=$AGENT step=$STEP" >> "$OUT"
nasiko logs -f -n 1 "$AGENT" 2>&1 | while IFS= read -r line; do
  echo "$(now) $line" >> "$OUT.raw"
  case "$line" in
    *"step $STEP of run exec-"*" done "*)
      case "$line" in *"$EXCLUDE"*) continue ;; esac
      echo "TRIGGER_SEEN $(now) $line" >> "$OUT"
      echo "RESTART_SENT $(now)" >> "$OUT"
      nasiko restart "$AGENT" >> "$OUT" 2>&1
      echo "RESTART_RETURNED $(now)" >> "$OUT"
      pkill -P $$ -f "nasiko logs -f" 2>/dev/null
      exit 0
      ;;
  esac
done
