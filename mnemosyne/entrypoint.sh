#!/usr/bin/env bash
set -euo pipefail

# Fail fast if required MCP non-loopback security gates are absent
if [ -z "${MNEMOSYNE_MCP_TOKEN:-}" ] && [ -z "${MNEMOSYNE_MCP_TOKENS:-}" ]; then
  echo "ERROR: MNEMOSYNE_MCP_TOKEN (or MNEMOSYNE_MCP_TOKENS) must be set for non-loopback MCP bind." >&2
  exit 1
fi

if [ -z "${MNEMOSYNE_MCP_ALLOWED_HOSTS:-}" ]; then
  echo "ERROR: MNEMOSYNE_MCP_ALLOWED_HOSTS must be set for streamable-http MCP bind." >&2
  exit 1
fi

if [ -n "${FASTEMBED_CACHE_PATH:-}" ]; then
  mkdir -p "${FASTEMBED_CACHE_PATH}"
fi

SHUTTING_DOWN=0
DASH_PID=""
MCP_PID=""

stop_children() {
  local sig="$1"
  for pid in "$DASH_PID" "$MCP_PID"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "-$sig" "$pid" 2>/dev/null || true
    fi
  done
}

handle_shutdown() {
  SHUTTING_DOWN=1
  echo "[mnemosyne-supervisor] Received termination signal; stopping children..." >&2
  stop_children TERM
  sleep 1
  for pid in "$DASH_PID" "$MCP_PID"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      wait "$pid" 2>/dev/null || true
    fi
  done
  exit 0
}

trap handle_shutdown SIGTERM SIGINT

echo "[mnemosyne-supervisor] Starting dashboard on port ${MNEMOSYNE_DASHBOARD_PORT:-8080}..."
python -u /app/server.py &
DASH_PID=$!

echo "[mnemosyne-supervisor] Starting streamable-http MCP server on port 8081 (/mcp)..."
mnemosyne mcp --transport streamable-http --host 0.0.0.0 --port 8081 --path /mcp &
MCP_PID=$!

# Wait for the first child to exit; fail loudly so Swarm restarts the container
EXIT_CODE=0
wait -n "$DASH_PID" "$MCP_PID" || EXIT_CODE=$?

if [ "$SHUTTING_DOWN" -eq 1 ]; then
  exit 0
fi

EXITED_NAME="unknown"
if ! kill -0 "$DASH_PID" 2>/dev/null; then
  EXITED_NAME="dashboard (server.py)"
elif ! kill -0 "$MCP_PID" 2>/dev/null; then
  EXITED_NAME="mcp (mnemosyne mcp)"
fi

echo "[mnemosyne-supervisor] ERROR: ${EXITED_NAME} exited unexpectedly with code ${EXIT_CODE}; terminating sibling." >&2
stop_children TERM
sleep 1
stop_children KILL
wait "$DASH_PID" 2>/dev/null || true
wait "$MCP_PID" 2>/dev/null || true

if [ "$EXIT_CODE" -eq 0 ]; then
  exit 1
fi
exit "$EXIT_CODE"
