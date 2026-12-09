#!/bin/sh
set -u

node /app/keep_alive.js &
KEEP_ALIVE_PID=$!

python /app/server.py &
SERVER_PID=$!

shutdown() {
  kill "$SERVER_PID" "$KEEP_ALIVE_PID" 2>/dev/null || true
}
trap shutdown INT TERM

wait "$SERVER_PID"
STATUS=$?
kill "$KEEP_ALIVE_PID" 2>/dev/null || true
wait "$KEEP_ALIVE_PID" 2>/dev/null || true
exit "$STATUS"
