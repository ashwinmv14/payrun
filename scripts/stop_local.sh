#!/bin/bash
# Stop the local agents started by serve_local.sh (only their own processes, by pid).
cd "$(dirname "$0")/../runs/kv" || exit 0
for ROLE in coordinator executor; do
  touch "STOP-$ROLE"
  if [ -f "$ROLE.pid" ]; then kill "$(cat "$ROLE.pid")" 2>/dev/null; fi
done
