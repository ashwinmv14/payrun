#!/bin/bash
# Build a self-contained Nasiko upload folder per agent: dist/<role>/ with its own AgentCard.json and
# Dockerfile at the top (Nasiko builds from the uploaded folder only), plus requirements and src/.
# Usage: scripts/package.sh coordinator|executor
set -e
cd "$(dirname "$0")/.."
ROLE="$1"
case "$ROLE" in
  coordinator) CARD=AgentCard.json ;;
  executor) CARD=executor/AgentCard.json ;;
  *) echo "usage: $0 coordinator|executor" >&2; exit 1 ;;
esac
OUT="dist/$ROLE"
rm -rf "$OUT"
mkdir -p "$OUT"
cp "$CARD" "$OUT/AgentCard.json"
cp requirements.txt "$OUT/"
rsync -a --exclude __pycache__ src/ "$OUT/src/"
sed -e "s|^CMD .*|CMD [\"python\", \"${ROLE}_main.py\", \"--host\", \"0.0.0.0\", \"--port\", \"8000\"]|" \
    -e "s|^ENV PYTHONUNBUFFERED=1|ENV PYTHONUNBUFFERED=1\nENV PAYRUN_ROLE=${ROLE}|" Dockerfile > "$OUT/Dockerfile"
# Declare the settings this agent reads (names only, no values), as Nasiko's templates do; the
# values come from `nasiko secrets set ... --agent` (scripts/set_secrets.py).
VARS="DAPR_HTTP_ENDPOINT DAPR_GRPC_ENDPOINT DAPR_API_TOKEN"
if [ "$ROLE" = "coordinator" ]; then VARS="$VARS EXECUTOR_AGENT_ID"; fi
: > "$OUT/.env.example"
for v in $VARS; do echo "$v=" >> "$OUT/.env.example"; done
{
  echo "services:"
  echo "  payrun-$ROLE:"
  echo "    build: ."
  echo "    environment:"
  echo "      - PAYRUN_ROLE=$ROLE"
  for v in $VARS; do echo "      - $v=\${$v}"; done
  echo "    ports:"
  echo "      - \"8000:8000\""
} > "$OUT/docker-compose.yml"
echo "packaged $OUT"
