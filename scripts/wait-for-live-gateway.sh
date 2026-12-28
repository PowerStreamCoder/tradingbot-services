#!/bin/bash
#
# Gate the paper fleet on the Live Gateway quote feed (issue #83).
#
# All paper bots use :4001 for market data even though orders route to the paper
# gateway. If :4001 is not listening when the manager starts, every bot crash
# loops. This ExecStartPre waits a bounded time for the port and fails the
# manager start (which pages via OnFailure) instead of letting the fleet spin.
#
# The pre-open ib-gateway-live-start.timer normally has the gateway ready by
# 08:51 ET; this gate is the safety net, not the primary starter.

set -uo pipefail

PORT="${IB_LIVE_PORT:-4001}"
TIMEOUT="${LIVE_GATEWAY_GATE_TIMEOUT:-300}"
POLL_SECONDS="${LIVE_GATEWAY_GATE_POLL_SECONDS:-5}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SMOKE_TEST="$SCRIPT_DIR/smoke-test-live-gateway.py"
VENV_PYTHON="/home/i030983/venv311/bin/python3"

port_listening() {
    local port="$1"
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -qE "[:.]${port}[[:space:]]"
    elif command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"${port}" -sTCP:LISTEN >/dev/null 2>&1
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import socket; s = socket.socket(); s.settimeout(0.5); exit(0 if s.connect_ex(('127.0.0.1', $port)) == 0 else 1)" 2>/dev/null
    else
        return 1
    fi
}

live_gateway_authenticated() {
    # Host :4001 is published by docker-proxy/socat and listens as soon as the
    # container starts, before the Gateway finishes login. A TCP check alone
    # therefore passes while an IB Key prompt is still pending (the journal
    # showed "ready" 4s after container start on 2026-12-09/10). Verify a
    # real authenticated session with the read-only smoke probe when
    # available; fall back to the TCP check if the venv or probe is absent.
    if [ ! -x "$VENV_PYTHON" ] || [ ! -f "$SMOKE_TEST" ]; then
        return 0
    fi
    "$VENV_PYTHON" "$SMOKE_TEST" --skip-market-data --skip-paper-check --timeout 10 --client-id 97 >/dev/null 2>&1
}

gateway_ready() {
    port_listening "$PORT" && live_gateway_authenticated
}

if gateway_ready; then
    echo "Live gateway port ${PORT} is ready (authenticated session verified)."
    exit 0
fi

echo "Live gateway not ready (port ${PORT} and/or authenticated session); waiting up to ${TIMEOUT}s..."
# Wall-clock deadline, not a slept-seconds counter: each gateway_ready()
# probe can take ~10s+ against an unauthenticated gateway (the smoke
# probe's connect timeout), so counting only sleep time stretched the
# 300s budget past systemd's TimeoutStartSec=420 and the unit was killed
# with Result=timeout before this script could fail cleanly (2026-12-14).
start_seconds="$(date +%s)"
deadline_seconds=$((start_seconds + TIMEOUT))
while [ "$(date +%s)" -lt "$deadline_seconds" ]; do
    sleep "$POLL_SECONDS"
    if gateway_ready; then
        echo "✅ Live gateway became ready after $(( $(date +%s) - start_seconds ))s."
        exit 0
    fi
done

echo "❌ Live gateway still not ready after ${TIMEOUT}s."
echo "   Paper bots would crash-loop on the missing quote feed; refusing to start."
echo "   Check 'docker logs ib-gateway-live' and approve the IB Key prompt."
exit 1
