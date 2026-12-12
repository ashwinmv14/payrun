#!/bin/bash
# Run one PayRun agent locally and restart it whenever it exits, like a pod's restart policy.
# Usage: scripts/serve_local.sh <coordinator|executor> <logfile> [durable]
#   durable: DAPR_* from .env; the executor uses EXECUTOR_DAPR_API_TOKEN (its own App ID).
#   Values from .env are never printed. CRASH_AT for this agent: set ROLE_CRASH_AT.
# Stop: touch runs/kv/STOP-<role>, then kill the pid in runs/kv/<role>.pid.
cd "$(dirname "$0")/../src" || exit 1
ROLE="$1"
LOG="$2"
mkdir -p ../runs/kv
rm -f "../runs/kv/STOP-$ROLE"
if [ "$3" = "durable" ]; then
  set -a; . "${PAYRUN_ENV_FILE:-../.env}"; set +a
  if [ "$ROLE" = "executor" ]; then export DAPR_API_TOKEN="$EXECUTOR_DAPR_API_TOKEN"; fi
else
  unset DAPR_HTTP_ENDPOINT DAPR_GRPC_ENDPOINT DAPR_API_TOKEN
fi
unset EXECUTOR_DAPR_API_TOKEN ANTHROPIC_API_KEY
export CRASH_AT="$ROLE_CRASH_AT"
export LOCAL_KV_PATH="$PWD/../runs/kv/$ROLE-kv.sqlite"
export EXECUTOR_URL="http://localhost:8001/"
PORT=8000
if [ "$ROLE" = "executor" ]; then PORT=8001; fi
while true; do
  ../.venv/bin/python "${ROLE}_main.py" --port "$PORT" >> "$LOG" 2>&1 &
  echo $! > "../runs/kv/$ROLE.pid"
  wait $!
  echo "=== $ROLE process exited with code $? at $(date -u +%H:%M:%S) ===" >> "$LOG"
  [ -f "../runs/kv/STOP-$ROLE" ] && break
  sleep 1
done
