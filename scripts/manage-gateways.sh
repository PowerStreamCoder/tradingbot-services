#!/bin/bash
#
# Operational management tool for Dual Interactive Brokers Gateways (Phase 1).
#
# Codifies container execution so gateway management is reproducible, versioned
# in Git, and enforces strict memory limits (Paper 768m; Live 768m).
# Both gateways run a 192 MiB heap to leave room for JVM native memory under
# the cgroup limit. Paper ran 384 MiB until 2026-12-10 (overnight 81-91%
# flapping alerts as G1 expanded into the allowance; Live at 192 MiB had
# none) and now also takes Live's daily soft restart below.
#
# Paper daily restart: AUTO_RESTART_TIME applies the same IBC soft restart
# as Live (after the 16:39 ET fleet stop, no re-login). No cold restart /
# 2FA settings are set for Paper.
#
# Live Gateway reauthentication (#62, #83):
#   * Settings persist on the host (#62): TWS_SETTINGS_PATH inside the
#     container is bind-mounted from ~/.ibgateway-live-settings, so the
#     gnzsnz image's jts.ini + per-user settings dir survive recreation.
#     The container is still only created once: start-live starts the
#     *existing* container and stop-live stops it without removing it.
#   * IBC performs a daily auto-restart (AUTO_RESTART_TIME) without re-auth and
#     a weekly cold restart (TWS_COLD_RESTART) on Sundays that requires an IB
#     Key approval. TWOFA_TIMEOUT_ACTION=restart retries a timed-out prompt
#     instead of exiting. None of this bypasses IBKR 2FA.
#   * recreate-live is the only path that applies changed container settings.
#     The first recreate onto an empty settings volume forces a full login;
#     once the volume is populated, recreations keep the host settings.
#
# Usage:
#   manage-gateways.sh status
#   manage-gateways.sh cap-paper
#   manage-gateways.sh start-live
#   manage-gateways.sh recreate-live
#   manage-gateways.sh stop-live
#   manage-gateways.sh verify-ports
#

set -uo pipefail

IMAGE="${IB_GATEWAY_IMAGE:-ghcr.io/gnzsnz/ib-gateway:stable}"
PAPER_ENV="/home/i030983/.ibgateway.env"
LIVE_ENV="/home/i030983/.ibgateway-live.env"
MEM_LIMIT="768m"
LIVE_MEM_LIMIT="768m"
MIN_LIVE_HOST_MEM_MB="3800"
JAVA_HEAP_SIZE="192"
PAPER_TIME_ZONE="America/New_York"
PAPER_AUTO_RESTART_TIME="05:05 PM"
LIVE_JAVA_HEAP_SIZE="192"
LIVE_TIME_ZONE="America/New_York"
# After the 16:39 ET fleet shutdown, while the operator is not needed.
# IBC requires a zero-padded HH:MM AM/PM time: "5:05 PM" is rejected at login
# ("Auto restart time setting must be hh:mm AM or hh:mm PM") and silently
# never schedules the daily restart, so the Gateway logoff-exits overnight
# and every morning needs a full IB Key login (observed 2026-12-08/09).
LIVE_AUTO_RESTART_TIME="05:05 PM"
# Sundays 08:00 ET (after IBKR's 01:00 ET minimum). Requires IB Key approval.
LIVE_COLD_RESTART_TIME="08:00"
# Persistent Live settings (#62). Host dir bind-mounted at the image's
# TWS_SETTINGS_PATH; see ensure_live_settings_dir for ownership.
LIVE_SETTINGS_HOST_DIR="/home/i030983/.ibgateway-live-settings"
LIVE_SETTINGS_CONTAINER_DIR="/home/ibgateway/tws_settings"
LIVE_SETTINGS_GID="1000"
LIVE_START_TIMEOUT_SECONDS="${LIVE_START_TIMEOUT_SECONDS:-300}"

# Check if a TCP port is listening locally
is_port_listening() {
    local port="$1"
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -qE "[:.]${port}[[:space:]]"
    elif command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"${port}" -sTCP:LISTEN >/dev/null 2>&1
    elif command -v netstat >/dev/null 2>&1; then
        netstat -an 2>/dev/null | grep -qE "[:.]${port}[[:space:]].*LISTEN"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import socket; s = socket.socket(); s.settimeout(0.5); res = s.connect_ex(('127.0.0.1', $port)); s.close(); exit(0 if res == 0 else 1)" 2>/dev/null
    else
        return 1
    fi
}

# Check if a TCP port is strictly bound to loopback (127.0.0.1)
is_port_loopback_bound() {
    local port="$1"
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -qE "(127\.0\.0\.1|\[::1\]):${port}[[:space:]]"
    elif command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"${port}" -sTCP:LISTEN -n -P 2>/dev/null | grep -qE "127\.0\.0\.1:${port}"
    elif command -v netstat >/dev/null 2>&1; then
        netstat -an 2>/dev/null | grep -qE "(127\.0\.0\.1|localhost)[.:]${port}[[:space:]].*LISTEN"
    else
        return 1
    fi
}

port_security_status() {
    local port="$1"
    if ! is_port_listening "$port"; then
        echo "DOWN / NOT LISTENING"
    elif is_port_loopback_bound "$port"; then
        echo "LISTENING [OK: Loopback 127.0.0.1]"
    else
        echo "⚠️ INSECURE: LISTENING ON NON-LOOPBACK INTERFACE!"
    fi
}

container_exists() {
    docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "ib-gateway-live"
}

container_running() {
    docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "ib-gateway-live"
}

# Wait for a TCP port to listen. IBC may be waiting for an IB Key approval, so
# the caller decides how long it is worth waiting.
wait_for_port() {
    local port="$1"
    local timeout_seconds="${2:-60}"
    local delay="${3:-2}"
    local waited=0
    while [ "$waited" -lt "$timeout_seconds" ]; do
        if is_port_listening "$port"; then
            return 0
        fi
        sleep "$delay"
        waited=$((waited + delay))
    done
    return 1
}

require_live_host_memory() {
    local host_mem_mb
    host_mem_mb=$(free -m 2>/dev/null | awk '/^Mem:/ {print $2}')
    if ! [[ "$host_mem_mb" =~ ^[0-9]+$ ]] || [ "$host_mem_mb" -lt "$MIN_LIVE_HOST_MEM_MB" ]; then
        echo "❌ Refusing to start the ${LIVE_MEM_LIMIT} Live Gateway on a host with ${host_mem_mb:-unknown} MiB RAM."
        echo "Resize the VM to at least 4 GiB before applying the Live Gateway memory limit."
        return 1
    fi
    return 0
}

ensure_live_settings_dir() {
    # The container runs uid/gid 1000 (image USER 1000:1000) and must write
    # jts.ini + its per-user settings dir into the bind mount. The host user
    # is uid 1001 but a member of group 1000 on the VM, so a setgid
    # group-writable directory lets the gateway write while the host user
    # stays owner (backups/docker cp seeding). Fall back to world-writable
    # only if the group cannot be applied, rather than failing the start.
    mkdir -p "$LIVE_SETTINGS_HOST_DIR" || return 1
    if chgrp "$LIVE_SETTINGS_GID" "$LIVE_SETTINGS_HOST_DIR" 2>/dev/null; then
        chmod 2775 "$LIVE_SETTINGS_HOST_DIR" || return 1
    else
        echo "⚠️ Could not chgrp ${LIVE_SETTINGS_HOST_DIR} to gid ${LIVE_SETTINGS_GID}; falling back to chmod 0777."
        chmod 0777 "$LIVE_SETTINGS_HOST_DIR" || return 1
    fi
}


status() {
    echo "========================================================================"
    echo "Broker Gateways Status (Docker & Ports)"
    echo "========================================================================"
    
    echo -e "\n1. Docker Containers:"
    docker ps -a --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" 2>/dev/null | grep -E "NAMES|ib-gateway" || echo "No ib-gateway containers found."
    
    echo -e "\n2. Container Memory Usage:"
    docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}" $(docker ps -q --filter "name=ib-gateway" 2>/dev/null) 2>/dev/null || echo "No running ib-gateway containers."

    echo -e "\n3. Listening API Ports (Loopback & Security Check):"
    echo "Port 4002 (Paper API):   $(port_security_status 4002)"
    echo "Port 4004 (Paper Socat): $(port_security_status 4004)"
    echo "Port 4001 (Live API):    $(port_security_status 4001)"
    echo "Port 4003 (Live Socat):  $(port_security_status 4003)"
    echo "Port 5900 (Paper VNC):   $(port_security_status 5900)"
    echo "Port 5901 (Live VNC):    $(port_security_status 5901)"
    echo "========================================================================"
}

cap_paper() {
    echo "========================================================================"
    echo "Applying memory cap & JVM ceiling to Paper Gateway (ib-gateway)..."
    echo "NOTE: Controlled restart must be executed outside RTH / during maintenance."
    echo "========================================================================"
    
    if [ ! -f "$PAPER_ENV" ]; then
        echo "❌ Error: Secrets file '$PAPER_ENV' not found."
        exit 1
    fi

    echo "Re-creating ib-gateway with --memory=${MEM_LIMIT}, --memory-swap=${MEM_LIMIT}, and JAVA_HEAP_SIZE=${JAVA_HEAP_SIZE}..."
    docker stop ib-gateway 2>/dev/null || true
    docker rm ib-gateway 2>/dev/null || true
    
    docker run -d \
        --name ib-gateway \
        --restart unless-stopped \
        --memory="${MEM_LIMIT}" \
        --memory-swap="${MEM_LIMIT}" \
        --env-file "$PAPER_ENV" \
        -e TRADING_MODE=paper \
        -e TWS_PORT=4002 \
        -e JAVA_HEAP_SIZE="${JAVA_HEAP_SIZE}" \
        -e TIME_ZONE="${PAPER_TIME_ZONE}" \
        -e TZ="${PAPER_TIME_ZONE}" \
        -e AUTO_RESTART_TIME="${PAPER_AUTO_RESTART_TIME}" \
        -e TWS_ACCEPT_INCOMING=accept \
        -p 127.0.0.1:4002:4004 \
        -p 127.0.0.1:4004:4004 \
        -p 127.0.0.1:5900:5900 \
        "$IMAGE"

    echo "✅ Recreated ib-gateway with ${MEM_LIMIT} memory/swap limits and JAVA_HEAP_SIZE=${JAVA_HEAP_SIZE}."
    echo "Waiting for Paper API port 4002 to listen..."
    for i in {1..15}; do
        if is_port_listening 4002; then
            echo "✅ Paper Gateway port 4002 is listening and verified."
            return 0
        fi
        sleep 2
    done
    echo "⚠️ Warning: Port 4002 not listening yet. Check 'docker logs ib-gateway'."
}

start_live() {
    echo "========================================================================"
    echo "Starting Live Gateway (ib-gateway-live)..."
    echo "========================================================================"
    if [ ! -f "$LIVE_ENV" ]; then
        echo "❌ Error: Secrets file '$LIVE_ENV' does not exist."
        echo "Please create '$LIVE_ENV' with live IBKR credentials before starting live gateway."
        return 1
    fi

    require_live_host_memory || return 1

    if container_running; then
        echo "ib-gateway-live is already running; not recreating it (preserves reauth state)."
    elif container_exists; then
        echo "Starting the existing ib-gateway-live container (preserves IBC reauth state)..."
        docker start ib-gateway-live || return 1
    else
        echo "No existing container; creating ib-gateway-live..."
        ensure_live_settings_dir || return 1
        docker run -d \
            --name ib-gateway-live \
            --restart no \
            --memory="${LIVE_MEM_LIMIT}" \
            --memory-swap="${LIVE_MEM_LIMIT}" \
            --env-file "$LIVE_ENV" \
            -v "${LIVE_SETTINGS_HOST_DIR}:${LIVE_SETTINGS_CONTAINER_DIR}" \
            -e TRADING_MODE=live \
            -e TWS_PORT=4001 \
            -e TWS_SETTINGS_PATH="${LIVE_SETTINGS_CONTAINER_DIR}" \
            -e JAVA_HEAP_SIZE="${LIVE_JAVA_HEAP_SIZE}" \
            -e TWS_ACCEPT_INCOMING=accept \
            -e TIME_ZONE="${LIVE_TIME_ZONE}" \
            -e TZ="${LIVE_TIME_ZONE}" \
            -e AUTO_RESTART_TIME="${LIVE_AUTO_RESTART_TIME}" \
            -e TWS_COLD_RESTART="${LIVE_COLD_RESTART_TIME}" \
            -e TWOFA_TIMEOUT_ACTION=restart \
            -e RELOGIN_AFTER_TWOFA_TIMEOUT=yes \
            -p 127.0.0.1:4001:4003 \
            -p 127.0.0.1:4003:4003 \
            -p 127.0.0.1:5901:5900 \
            "$IMAGE" || return 1
    fi

    echo "Waiting up to ${LIVE_START_TIMEOUT_SECONDS}s for login/2FA and port 4001..."
    if wait_for_port 4001 "$LIVE_START_TIMEOUT_SECONDS" 5; then
        echo "✅ Port 4001 is listening and ready."
        return 0
    fi
    echo "❌ Port 4001 is not listening. The Gateway may be waiting for 2FA approval."
    echo "   Check 'docker logs ib-gateway-live' and the IB Key prompt."
    return 1
}

recreate_live() {
    echo "========================================================================"
    echo "Recreating Live Gateway (ib-gateway-live) to apply container settings..."
    echo "WARNING: a recreated container requires a full login + 2FA."
    echo "========================================================================"
    if [ ! -f "$LIVE_ENV" ]; then
        echo "❌ Error: Secrets file '$LIVE_ENV' does not exist."
        return 1
    fi

    require_live_host_memory || return 1

    docker rm -f ib-gateway-live >/dev/null 2>&1 || true
    start_live
}

stop_live() {
    echo "Stopping Live Gateway (ib-gateway-live)..."
    if container_exists; then
        # Keep the container: start-live reuses it, and the host settings
        # volume stays mounted only while this container exists.
        docker stop ib-gateway-live >/dev/null 2>&1 || true
        echo "✅ ib-gateway-live stopped (container preserved)."
    else
        echo "ib-gateway-live does not exist."
    fi
}

verify_ports() {
    echo "Verifying local loopback port binding (strict security check)..."
    local all_ok=0
    for port in 4001 4002 4003 4004 5900 5901; do
        if ! is_port_listening "${port}"; then
            echo "Port ${port}: CLOSED / NOT LISTENING"
        elif is_port_loopback_bound "${port}"; then
            echo "Port ${port}: SECURE [Loopback 127.0.0.1]"
        else
            echo "Port ${port}: ❌ INSECURE [Bound to non-loopback address!]"
            all_ok=1
        fi
    done
    return $all_ok
}

case "${1:-status}" in
    status)
        status
        ;;
    cap-paper)
        cap_paper
        ;;
    start-live)
        start_live
        exit $?
        ;;
    recreate-live)
        recreate_live
        exit $?
        ;;
    stop-live)
        stop_live
        ;;
    verify-ports)
        verify_ports
        ;;
    *)
        echo "Usage: $0 {status|cap-paper|start-live|recreate-live|stop-live|verify-ports}"
        exit 1
        ;;
esac
