#!/usr/bin/env bash
set -euo pipefail
PORT="${HEATSHIFT_SMOKE_PORT:-4173}"
node scripts/serve-static.mjs "$PORT" >/tmp/heatshift-smoke.log 2>&1 &
SERVER_PID=$!
cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT
for _ in {1..20}; do curl -fsS "http://127.0.0.1:$PORT/" >/tmp/heatshift-index.html 2>/dev/null && break; sleep 0.1; done
grep -q 'Plan a shift' /tmp/heatshift-index.html
curl -fsS "http://127.0.0.1:$PORT/logic.js" | grep -q 'buildPlan'
curl -fsS "http://127.0.0.1:$PORT/assets/icon-192.png" -o /tmp/heatshift-icon.png
test -s /tmp/heatshift-icon.png
curl -fsSI "http://127.0.0.1:$PORT/" | grep -qi '^Content-Security-Policy:'
curl -fsSI "http://127.0.0.1:$PORT/" | grep -qi '^X-Content-Type-Options: nosniff'
curl -fsSI "http://127.0.0.1:$PORT/sw.js" | grep -qi '^Cache-Control: no-cache, no-store, must-revalidate'
echo "Smoke test passed on http://127.0.0.1:$PORT/"
