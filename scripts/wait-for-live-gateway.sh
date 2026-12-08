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

if port_listening "$PORT"; then
    echo "Live gateway port ${PORT} is ready."
    exit 0
fi

echo "Live gateway port ${PORT} is not listening; waiting up to ${TIMEOUT}s..."
waited=0
while [ "$waited" -lt "$TIMEOUT" ]; do
    sleep "$POLL_SECONDS"
    waited=$((waited + POLL_SECONDS))
    if port_listening "$PORT"; then
        echo "✅ Live gateway port ${PORT} became ready after ${waited}s."
        exit 0
    fi
done

echo "❌ Live gateway port ${PORT} is not listening after ${TIMEOUT}s."
echo "   Paper bots would crash-loop on the missing quote feed; refusing to start."
echo "   Check 'docker logs ib-gateway-live' and approve the IB Key prompt."
exit 1
