#!/bin/bash
#
# Pre-open starter for the Live Gateway (issues #62, #83).
#
# The live gateway must be serving :4001 before the paper fleet starts at 08:51
# ET, because the paper bots pull market data from that port. This wrapper is
# idempotent: if :4001 is already listening it exits immediately, otherwise it
# calls manage-gateways.sh start-live and fails loudly if the gateway does not
# become ready (for example because IB Key 2FA was not approved).
#
# It never removes the existing container, so the IBC reauthentication state is
# preserved across restarts and 2FA is not requested every morning.
#
# Once the gateway is authenticated, this also runs the FULL smoke gate (#62,
# no --skip-market-data): live account prefix (fails closed on paper DU...),
# paper isolation, and a SPY quote within 5s. The readiness probes stay
# on the cheap --skip-market-data probe; the full gate runs once after
# readiness (bounded retries), and its failure exits 1 so the unit's
# OnFailure notifier pages the operator before the fleet starts. The fleet's
# own ExecStartPre gate (wait-for-live-gateway.sh) is unchanged.
#
# US market holidays are skipped silently (2026-12-25 Christmas incident:
# the timer/weekday window fired on a closed exchange, no SPY tick could
# ever arrive, and the full gate paged spuriously). LIVE_GATEWAY_START_FORCE=1
# bypasses the holiday skip for an intentional manual check.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANAGE_GATEWAYS="$SCRIPT_DIR/manage-gateways.sh"
PORT="${IB_LIVE_PORT:-4001}"
READY_TIMEOUT="${LIVE_GATEWAY_READY_TIMEOUT:-240}"
SMOKE_TEST="$SCRIPT_DIR/smoke-test-live-gateway.py"
VENV_PYTHON="/home/i030983/venv311/bin/python3"
# Canonical US holiday calendar lives in the bots deploy (single source of
# truth: trading/market_hours.py:is_us_holiday) — services must not fork a
# second holiday list that can drift. BOTS_DIR mirrors trade-log-auditor.
BOTS_DIR="${BOTS_DIR:-/home/i030983/tradingbots}"
# Full post-launch gate (#62). Distinct client id from the readiness probe
# (94) and the fleet gate (97). Retries absorb a transient pre-open quote
# miss; worst case ~3*(connect+SPY window)+sleeps stays well inside the
# unit's TimeoutStartSec=420 after the post-start readiness loop (240s).
FULL_SMOKE_CLIENT_ID=95
FULL_SMOKE_ATTEMPTS=3
FULL_SMOKE_RETRY_SLEEP_SECONDS=10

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
    # Host :4001 is published by docker-proxy/socat and listens before the
    # Gateway finishes login, so a port check alone passes while an IB Key
    # prompt is pending. Verify an authenticated session with the read-only
    # smoke probe when available; fall back to the TCP check otherwise.
    if [ ! -x "$VENV_PYTHON" ] || [ ! -f "$SMOKE_TEST" ]; then
        return 0
    fi
    "$VENV_PYTHON" "$SMOKE_TEST" --skip-market-data --skip-paper-check --timeout 10 --client-id 94 >/dev/null 2>&1
}

gateway_ready() {
    port_listening "$PORT" && live_gateway_authenticated
}

is_us_market_holiday() {
    # True only when the canonical bots calendar positively identifies today
    # (ET) as a US market holiday. Fails OPEN (return 1 = not a holiday, so
    # the full gate still runs and still pages) when the venv or bots deploy
    # is unavailable — a broken calendar must never silently skip the #62
    # feed check on a real trading day.
    #
    # market_hours.py is loaded directly by path, NOT via
    # `from trading.market_hours import ...`: the trading package __init__
    # pulls in .config/.base (heavy chain, ~0.6s on the VM and a needless
    # failure surface for a systemd starter), while market_hours.py itself
    # needs only the stdlib. Review of the first version of this guard
    # (2026-12-25) found the package import measured 10x slower on the VM.
    local calendar="$BOTS_DIR/trading/market_hours.py"
    if [ ! -x "$VENV_PYTHON" ] || [ ! -f "$calendar" ]; then
        echo "⚠️ US holiday calendar unavailable (venv/bots deploy missing); not skipping the smoke gate."
        return 1
    fi
    "$VENV_PYTHON" -c '
import importlib.util, sys
from datetime import datetime
from zoneinfo import ZoneInfo
try:
    spec = importlib.util.spec_from_file_location("bots_market_hours", sys.argv[1])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses in market_hours.py need this
    spec.loader.exec_module(module)
except Exception:
    raise SystemExit(2)
raise SystemExit(0 if module.is_us_holiday(datetime.now(ZoneInfo("America/New_York"))) else 1)
' "$calendar" 2>/dev/null
    local rc=$?
    if [ "$rc" -eq 2 ]; then
        echo "⚠️ US holiday calendar failed to load; not skipping the smoke gate."
        return 1
    fi
    return "$rc"
}

in_preopen_window() {
    # Manual/forced starts are not restricted; automatic starts are.
    if [ "${LIVE_GATEWAY_START_FORCE:-0}" = "1" ]; then
        return 0
    fi
    local dow hour_min
    dow=$(TZ="America/New_York" date +%u 2>/dev/null || echo 0)
    hour_min=$(TZ="America/New_York" date +%H%M 2>/dev/null || echo 0)
    (( dow >= 1 && dow <= 5 )) && (( 10#$hour_min >= 800 && 10#$hour_min <= 930 ))
}

verify_full_smoke() {
    # Full gate (#62): port + live U... account (fails closed on DU...) +
    # paper isolation + SPY quote within 5s. Unlike the readiness probe this
    # keeps output visible so the journal shows which assert failed. Falls
    # back to the TCP/auth readiness result when the probe is unavailable,
    # mirroring live_gateway_authenticated().
    if [ ! -x "$VENV_PYTHON" ] || [ ! -f "$SMOKE_TEST" ]; then
        echo "⚠️ Full smoke gate unavailable (venv python or smoke script missing); relying on authenticated-session readiness."
        return 0
    fi
    local attempt=1
    while [ "$attempt" -le "$FULL_SMOKE_ATTEMPTS" ]; do
        echo "Running full live smoke gate (attempt ${attempt}/${FULL_SMOKE_ATTEMPTS})..."
        if "$VENV_PYTHON" "$SMOKE_TEST" --timeout 10 --client-id "$FULL_SMOKE_CLIENT_ID"; then
            echo "✅ Full live smoke gate passed (live account + SPY market data)."
            return 0
        fi
        echo "⚠️ Full live smoke gate attempt ${attempt} failed."
        attempt=$((attempt + 1))
        if [ "$attempt" -le "$FULL_SMOKE_ATTEMPTS" ]; then
            sleep "$FULL_SMOKE_RETRY_SLEEP_SECONDS"
        fi
    done
    return 1
}

# US market holiday: exchanges are closed all day, so no real-time SPY tick
# can ever arrive and the full smoke gate would fail (and page) by
# construction — the 2026-12-25 Christmas false alarm. Skip silently: do
# not cold-start the gateway (no IB Key prompt on a day nobody trades) and
# do not page. Checked before both the already-running and just-started
# paths; LIVE_GATEWAY_START_FORCE=1 bypasses for a manual check.
if [ "${LIVE_GATEWAY_START_FORCE:-0}" != "1" ] && is_us_market_holiday; then
    echo "US market holiday today; exchanges closed, so the SPY quote gate cannot pass. Skipping live-gateway start/smoke gate (LIVE_GATEWAY_START_FORCE=1 runs it anyway)."
    exit 0
fi

if gateway_ready; then
    echo "Live gateway port ${PORT} is already listening; nothing to do."
    # Gateway is left running overnight (daily IBC restart), so this is the
    # usual weekday path: run the full gate before the fleet starts. Outside
    # the pre-open window (e.g. a Persistent=true replay on a later boot)
    # nothing was started here, so stay silent as before.
    if in_preopen_window; then
        if ! verify_full_smoke; then
            echo "❌ Full live smoke gate failed; the quote feed/account cannot be trusted. Paper bots must not start on it."
            exit 1
        fi
    fi
    exit 0
fi

# A Persistent=true timer can replay a missed 08:35 run on a later boot. Starting
# the Gateway at an arbitrary hour would ask for IB Key approval while nobody is
# available, so automatically start only in the pre-open window. Manual starts
# (and LIVE_GATEWAY_START_FORCE=1) are not restricted.
if ! in_preopen_window; then
    echo "Outside the weekday 08:00-09:30 ET pre-open window; not starting the Live Gateway."
    echo "Start it manually with LIVE_GATEWAY_START_FORCE=1 if this is intentional."
    exit 0
fi

"$MANAGE_GATEWAYS" start-live
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "❌ Live gateway start failed (exit ${rc}). Check 'docker logs ib-gateway-live'."
    exit "$rc"
fi

# Wall-clock deadline, not a slept-seconds counter: each gateway_ready()
# probe can take ~10s+ against an unauthenticated gateway (the smoke
# probe's connect timeout), so counting only sleep time stretched the
# budget past the unit's TimeoutStartSec=420 and systemd killed the
# starter with Result=timeout instead of this clean exit 1 (2026-12-14,
# same defect as wait-for-live-gateway.sh).
deadline_seconds=$(( $(date +%s) + READY_TIMEOUT ))
while [ "$(date +%s)" -lt "$deadline_seconds" ]; do
    if gateway_ready; then
        # Gateway just (re)started in this run: chain the full gate (#62)
        # directly after launch, before reporting ready.
        if ! verify_full_smoke; then
            echo "❌ Full live smoke gate failed after gateway start; the quote feed/account cannot be trusted."
            exit 1
        fi
        echo "✅ Live gateway port ${PORT} is ready (authenticated session verified)."
        exit 0
    fi
    sleep 5
done

echo "❌ Live gateway port ${PORT} still not listening after ${READY_TIMEOUT}s."
echo "   It may be waiting for IB Key approval. Paper bots must not start."
exit 1
