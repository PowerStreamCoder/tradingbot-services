#!/bin/bash
#
# VM health check for the trading bot system.
#
# Runs from the i030983 crontab every 5 minutes (wrapped in cron-run.sh, see the
# services README). It produces three things on purpose:
#
#   1. $HOME/logs/health-check.log — one summary line per run, for `tail -f`.
#   2. $HOME/logs/health-alerts.log — durable local record of each fault onset
#      and its recovery, for an operator already on the box.
#   3. Email, via tradingbots/services/notify_alert.py — so an operator who is
#      NOT watching the box learns about it. Delivery is best-effort: a broken
#      mail path must not change this script's behaviour.
#
# Design notes
# ------------
# * This script always exits 0. It is a *reporter*, not a systemd unit: a
#   non-zero exit would make cron report a "failure" for a perfectly faithful
#   observation, and health-check.log would drown in noise. Faults are reported
#   with their own severity, and repeated runs within an incident are throttled
#   by notify_alert.py. A recovered fault gets a new incident key if it recurs.
# * A successful check that previously failed emits a one-off RECOVERED notice,
#   tracked with a marker file per check under logs/health-state/.
# * Checks are independent, so one broken dependency cannot mask the rest. The
#   two obvious cascades (docker down → skip container/port; container down →
#   skip port) are short-circuited so the operator gets the ROOT cause rather
#   than three copies of one symptom.
# * Set HEALTH_CHECK_DRY_RUN=1 to print alerts instead of sending them. Used to
#   verify the wiring without emailing anybody.
#
# systemd unit failures are covered separately by service-failure-notifier@.service
# (see OnFailure= on the units) — this script only checks the VM's state.

set -uo pipefail

LOG_DIR="$HOME/logs"
mkdir -p "$LOG_DIR"
ALERT_FILE="$LOG_DIR/health-alerts.log"
LOG_FILE="$LOG_DIR/health-check.log"
STATE_DIR="$LOG_DIR/health-state"
mkdir -p "$STATE_DIR"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANAGE_GATEWAYS="${MANAGE_GATEWAYS:-$SCRIPT_DIR/manage-gateways.sh}"
PYTHON_BIN="${PYTHON_BIN:-/home/i030983/venv311/bin/python3}"
NOTIFY_CLI="${NOTIFY_CLI:-/home/i030983/tradingbots/services/notify_alert.py}"
IB_PORT="${IB_PORT:-4002}"
IB_PAPER_PORT="${IB_PAPER_PORT:-$IB_PORT}"
IB_LIVE_PORT="${IB_LIVE_PORT:-4001}"
CHECK_LIVE_GATEWAY="${CHECK_LIVE_GATEWAY:-auto}"
LIVE_GATEWAY_MARKET_HOURS_ONLY="${LIVE_GATEWAY_MARKET_HOURS_ONLY:-1}"
LIVE_GATEWAY_2FA_MAX_ATTEMPTS="${LIVE_GATEWAY_2FA_MAX_ATTEMPTS:-10}"
case "$LIVE_GATEWAY_2FA_MAX_ATTEMPTS" in
    ''|*[!0-9]*) LIVE_GATEWAY_2FA_MAX_ATTEMPTS=10 ;;
esac
GATEWAY_MEM_WARN_PCT="${GATEWAY_MEM_WARN_PCT:-80}"
GATEWAY_MEM_CRIT_PCT="${GATEWAY_MEM_CRIT_PCT:-90}"
# Consecutive 5-minute samples at/above the warn threshold before the
# high-priority warning fires. Gateway memory is slow-moving and G1 heap
# expansion makes single samples flap (2026-12-10 overnight on Paper:
# 81% -> recovered -> 91% -> 87% -> recovered within hours, paging each
# swing). Critical (>= GATEWAY_MEM_CRIT_PCT) still fires immediately.
GATEWAY_MEM_WARN_SAMPLES="${GATEWAY_MEM_WARN_SAMPLES:-3}"
case "$GATEWAY_MEM_WARN_SAMPLES" in
    ''|*[!0-9]*|0) GATEWAY_MEM_WARN_SAMPLES=1 ;;
esac
DISK_THRESHOLD_PCT="${DISK_THRESHOLD_PCT:-80}"
MEM_AVAIL_FLOOR_PCT="${MEM_AVAIL_FLOOR_PCT:-10}"
REPEAT_INTERVAL_SECONDS="${REPEAT_INTERVAL_SECONDS:-86400}"

DRY_RUN_FLAG=""
if [ "${HEALTH_CHECK_DRY_RUN:-0}" = "1" ]; then
    DRY_RUN_FLAG="--dry-run"
fi

ALERTS=0

# ISO-8601 local time with UTC offset. Written with an explicit format rather
# than GNU's `date -Is` so the script can also be exercised off the VM (BSD date
# rejects -Is), which is how the branches below were tested before deployment.
now() {
    date +%Y-%m-%dT%H:%M:%S%z
}

log() {
    echo "[$(now)] $*" >> "$LOG_FILE"
}

# email_alert <priority> <dedup-key> <title> <message> [min-interval]
# Hands off to the pipeline CLI. Never fatal: monitoring must not fall over when
# mail does.
email_alert() {
    local priority="$1" key="$2" title="$3" message="$4" interval="${5:-$REPEAT_INTERVAL_SECONDS}"
    "$PYTHON_BIN" "$NOTIFY_CLI" \
        --priority "$priority" \
        --source vm-health \
        --title "$title" \
        --message "$message" \
        --dedup-key "$key" \
        --min-interval "$interval" \
        $DRY_RUN_FLAG >> "$LOG_FILE" 2>&1 || true
}

# report <ok 0|1> <key> <priority> <title> <message>
# ok=0 clears the fault (announcing recovery if it was standing); ok=1 records the
# fault onset locally and uses a stable, incident-specific email dedup key.
report() {
    local ok="$1" key="$2" priority="$3" title="$4" message="$5"
    local marker="$STATE_DIR/$key"
    local incident_id

    if [ "$ok" -eq 0 ]; then
        if [ -f "$marker" ]; then
            rm -f "$marker"
            local line="RECOVERED: $title (cleared $(now))"
            echo "[$(now)] $line" | tee -a "$ALERT_FILE"
            # One-off transition, so no throttle window.
            email_alert "medium" "vm-health:recovered:$key" "RECOVERED: $title" "$line" 0
        fi
        return 0
    fi

    ALERTS=$((ALERTS + 1))
    if [ ! -f "$marker" ]; then
        incident_id="$(date +%s)-$$"
        printf '%s\n' "$incident_id" > "$marker"
        echo "[$(now)] FAIL [$priority] $title :: $message" | tee -a "$ALERT_FILE"
    else
        incident_id=$(cat "$marker" 2>/dev/null || true)
        if [ -z "$incident_id" ]; then
            incident_id="$(date +%s)-$$"
            printf '%s\n' "$incident_id" > "$marker"
        fi
    fi
    email_alert "$priority" "vm-health:$key:$incident_id" "$title" "$message"
}

# Check if a TCP port is listening locally (portable across Linux ss and macOS/BSD lsof/netstat)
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

# Read Docker's per-container memory percentage (not host-wide RAM usage).
container_memory_pct() {
    local container="$1"
    local pct
    pct=$(docker stats --no-stream --format '{{.MemPerc}}' "$container" 2>/dev/null | head -n 1 | tr -d '%')
    if [[ "$pct" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        printf '%s\n' "$pct"
    else
        return 1
    fi
}

# Absolute usage "<used> / <limit>" (e.g. "579.2MiB / 768MiB") for alert text,
# so a percentage can be judged against the actual container cap.
container_memory_usage() {
    local container="$1"
    local usage
    usage=$(docker stats --no-stream --format '{{.MemUsage}}' "$container" 2>/dev/null | head -n 1)
    if [ -n "$usage" ]; then
        printf '%s\n' "$usage"
    else
        return 1
    fi
}

# One-line restart/OOM context for alert text: helps tell a slowly growing
# long-lived container from a fresh one already near its cap.
container_memory_info() {
    local container="$1"
    docker inspect -f 'started={{.State.StartedAt}} OOMKilled={{.State.OOMKilled}} restarts={{.RestartCount}}' \
        "$container" 2>/dev/null | head -n 1
}

# check_gateway_memory <container> <label> <key-prefix>
# Warn only after GATEWAY_MEM_WARN_SAMPLES consecutive samples at/above the
# warn threshold (tracked in <key-prefix>-memory-warning.samples); critical
# fires on the first sample. A standing warning keeps reporting each run
# (notify_alert.py throttles repeats per incident, as before).
check_gateway_memory() {
    local container="$1" label="$2" prefix="$3"
    local pct detail info samples samples_file
    pct=$(container_memory_pct "$container" || true)
    if [ -z "$pct" ]; then
        log "could not read Docker memory usage for $container"
        return 0
    fi
    samples_file="$STATE_DIR/${prefix}-memory-warning.samples"
    detail=$(container_memory_usage "$container" || true)
    detail=${detail:-usage unknown}
    if awk -v pct="$pct" -v threshold="$GATEWAY_MEM_CRIT_PCT" 'BEGIN { exit !(pct >= threshold) }'; then
        rm -f "$samples_file"
        report 0 "${prefix}-memory-warning" high "IB Gateway $label memory is elevated" ""
        info=$(container_memory_info "$container" || true)
        report 1 "${prefix}-memory-critical" critical \
            "IB Gateway $label memory is critical (${pct}%)" \
            "The $label gateway is using ${pct}% of its container memory limit (${detail}; critical threshold ${GATEWAY_MEM_CRIT_PCT}%). ${info:-inspect unavailable.} Investigate cgroup/JVM usage before OOM; plan an off-hours gateway recycle (scripts/manage-gateways.sh), do not restart during RTH."
    elif awk -v pct="$pct" -v threshold="$GATEWAY_MEM_WARN_PCT" 'BEGIN { exit !(pct >= threshold) }'; then
        samples=0
        if [ -f "$samples_file" ]; then
            samples=$(cat "$samples_file" 2>/dev/null || true)
            case "$samples" in ''|*[!0-9]*) samples=0 ;; esac
        fi
        samples=$((samples + 1))
        printf '%s\n' "$samples" > "$samples_file" 2>/dev/null || true
        report 0 "${prefix}-memory-critical" critical "IB Gateway $label memory is critical" ""
        if [ "$samples" -ge "$GATEWAY_MEM_WARN_SAMPLES" ] || [ -f "$STATE_DIR/${prefix}-memory-warning" ]; then
            info=$(container_memory_info "$container" || true)
            report 1 "${prefix}-memory-warning" high \
                "IB Gateway $label memory is elevated (${pct}%)" \
                "The $label gateway is using ${pct}% of its container memory limit (${detail}; warning threshold ${GATEWAY_MEM_WARN_PCT}%, sustained ${samples} samples). ${info:-inspect unavailable.} If this persists across a daily restart, lower JAVA_HEAP_SIZE (scripts/manage-gateways.sh cap-paper / recreate-live) during an off-hours window."
        else
            log "IB Gateway $label memory ${pct}% at/above ${GATEWAY_MEM_WARN_PCT}% (sample ${samples}/${GATEWAY_MEM_WARN_SAMPLES}); warning suppressed until sustained"
        fi
    else
        rm -f "$samples_file"
        report 0 "${prefix}-memory-warning" high "IB Gateway $label memory is elevated" ""
        report 0 "${prefix}-memory-critical" critical "IB Gateway $label memory is critical" ""
    fi
}

# Count consecutive unapproved IB Key 2FA prompts in the live gateway container
# since its current start or the last completed login (whichever is newer).
live_gateway_unapproved_2fa_attempts() {
    local container="${1:-ib-gateway-live}"
    local started_at
    started_at=$(docker inspect -f '{{.State.StartedAt}}' "$container" 2>/dev/null | head -n 1 || true)
    {
        if [ -n "$started_at" ]; then
            docker logs --since "$started_at" "$container" 2>&1 || true
        else
            docker logs "$container" 2>&1 || true
        fi
    } | awk '
        /IBC: Login has completed/ { attempts = 0; next }
        /IBC: Second Factor Authentication initiated/ { attempts++ }
        END { print attempts + 0 }
    '
}

# Stop ib-gateway-live after LIVE_GATEWAY_2FA_MAX_ATTEMPTS consecutive
# unapproved 2FA prompts (runs 24/7 so Sunday cold restarts cannot loop forever).
check_live_gateway_2fa_limit() {
    local container="${1:-ib-gateway-live}"
    local max_attempts="${LIVE_GATEWAY_2FA_MAX_ATTEMPTS:-10}"
    if [ "$max_attempts" -le 0 ]; then
        return 0
    fi
    if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$container"; then
        return 0
    fi

    local attempts
    attempts=$(live_gateway_unapproved_2fa_attempts "$container")
    case "$attempts" in
        ''|*[!0-9]*) attempts=0 ;;
    esac

    if [ "$attempts" -ge "$max_attempts" ]; then
        if [ "${HEALTH_CHECK_DRY_RUN:-0}" = "1" ]; then
            log "DRY-RUN: would stop $container after ${attempts}/${max_attempts} unapproved 2FA attempts"
        elif [ -x "$MANAGE_GATEWAYS" ] && [ "$container" = "ib-gateway-live" ]; then
            "$MANAGE_GATEWAYS" stop-live >> "$LOG_FILE" 2>&1 || docker stop "$container" >> "$LOG_FILE" 2>&1 || true
        else
            docker stop "$container" >> "$LOG_FILE" 2>&1 || true
        fi
        report 1 ib-gateway-live-2fa-limit high \
            "IB Gateway Live stopped after ${attempts} unapproved 2FA attempts" \
            "Stopped '${container}' after ${attempts} consecutive IB Key 2FA prompts (limit ${max_attempts}) without login completion to avoid IBKR rate limiting. It will start again at the next pre-open window (or run scripts/manage-gateways.sh start-live)."
    elif [ "$attempts" -eq 0 ]; then
        report 0 ib-gateway-live-2fa-limit high \
            "IB Gateway Live stopped after unapproved 2FA attempts" ""
    fi
}

# Check if current time is within US regular live trading window (Mon-Fri 09:00 - 17:00 ET).
# Off-hours gateway shutdowns (e.g. IBKR nightly reset ~00:00-01:00 UTC) are expected.
is_live_trading_window() {
    if [ "${LIVE_GATEWAY_MARKET_HOURS_ONLY:-1}" != "1" ]; then
        return 0
    fi
    local dow hour_min
    dow=$(TZ="America/New_York" date +%u 2>/dev/null || date +%u)
    hour_min=$(TZ="America/New_York" date +%H%M 2>/dev/null || date +%H%M)
    # Monday(1) through Friday(5), 08:30 through 17:00 ET. The window opens
    # before the 08:35 ET Live Gateway starter and the 08:51 ET fleet start so
    # a missing :4001 quote feed alerts at ~08:40, not an hour into the session.
    if (( dow >= 1 && dow <= 5 )) && (( 10#$hour_min >= 830 && 10#$hour_min <= 1700 )); then
        return 0
    fi
    return 1
}

log "health check start"

# 1. Docker daemon ------------------------------------------------------------
docker_ok=1
docker ps > /dev/null 2>&1 && docker_ok=0
report "$docker_ok" docker critical \
    "Docker daemon is not running" \
    "The docker daemon is not answering 'docker ps'. Every container, including IB Gateway, is down."
if [ "$docker_ok" -ne 0 ]; then
    log "health check done: alerts=$ALERTS (docker down; container/port checks skipped)"
    exit 0
fi

# 2. IB Gateway container (Paper) ---------------------------------------------
gw_ok=1
docker ps --format '{{.Names}}' 2>/dev/null | grep -qE "^(ib-gateway|ib-gateway-paper)$" && gw_ok=0
report "$gw_ok" ib-gateway critical \
    "IB Gateway container (Paper) is not running" \
    "The 'ib-gateway' container is absent from 'docker ps'. Paper bots cannot reach the broker."
if [ "$gw_ok" -ne 0 ]; then
    log "health check done: alerts=$ALERTS (ib-gateway down; port check skipped)"
    exit 0
fi

# 3. IB Gateway API port (Paper) ----------------------------------------------
port_ok=1
is_port_listening "${IB_PAPER_PORT}" && port_ok=0
report "$port_ok" ib-gateway-port critical \
    "IB Gateway API port ${IB_PAPER_PORT} (Paper) is not listening" \
    "Nothing is listening on tcp/${IB_PAPER_PORT}: the paper container is up but not serving the API. Bots will fail to connect."

check_gateway_memory ib-gateway Paper ib-gateway-paper

# 3b. IB Gateway Live container & port (Dual Gateway Mode) --------------------
should_check_live=0
if [ "$CHECK_LIVE_GATEWAY" = "1" ]; then
    should_check_live=1
elif [ "$CHECK_LIVE_GATEWAY" = "auto" ]; then
    # Auto-detect: if the live container has been provisioned on the VM
    if docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "ib-gateway-live"; then
        should_check_live=1
    fi
fi

if [ "$should_check_live" -eq 1 ]; then
    if ! is_live_trading_window; then
        rm -f "$STATE_DIR/ib-gateway-live" "$STATE_DIR/ib-gateway-live-port" \
            "$STATE_DIR/ib-gateway-live-memory-warning" \
            "$STATE_DIR/ib-gateway-live-memory-warning.samples" \
            "$STATE_DIR/ib-gateway-live-memory-critical" 2>/dev/null || true
        log "outside live trading window (Mon-Fri 08:30-17:00 ET); skipping live gateway checks"
    else
        gw_live_ok=1
        docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "ib-gateway-live" && gw_live_ok=0
        report "$gw_live_ok" ib-gateway-live critical \
            "IB Gateway Live container is not running" \
            "The 'ib-gateway-live' container is absent from 'docker ps'. Live bots cannot reach the broker."

        if [ "$gw_live_ok" -eq 0 ]; then
            port_live_ok=1
            is_port_listening "${IB_LIVE_PORT}" && port_live_ok=0
            report "$port_live_ok" ib-gateway-live-port critical \
                "IB Gateway Live API port ${IB_LIVE_PORT} is not listening" \
                "Nothing is listening on tcp/${IB_LIVE_PORT}: the live gateway is up but not serving the API."

            check_gateway_memory ib-gateway-live Live ib-gateway-live
        fi
    fi

    check_live_gateway_2fa_limit ib-gateway-live
fi

# 4. Core background services -------------------------------------------------
if systemctl is-active --quiet bot-control-api.service; then
    report 0 bot-control-api high "Bot Control API is not active" ""
else
    report 1 bot-control-api high \
        "Bot Control API is not active" \
        "systemd unit bot-control-api.service is not active (systemctl status bot-control-api)."
fi

if systemctl is-active --quiet notification-service.service; then
    report 0 notification-service high "Notification Service is not active" ""
else
    report 1 notification-service high \
        "Notification Service is not active" \
        "systemd unit notification-service.service is not active (systemctl status notification-service)."
fi

# 5. Disk ---------------------------------------------------------------------
disk_pct=$(df -P / | awk 'NR==2 {gsub(/%/, "", $5); print $5}')
disk_pct=${disk_pct:-0}
if [ "$disk_pct" -gt "$DISK_THRESHOLD_PCT" ]; then
    report 1 disk high \
        "Root filesystem usage is above ${DISK_THRESHOLD_PCT}%" \
        "Root filesystem is at ${disk_pct}% ($(df -h / | awk 'NR==2 {print $4}') free). Prune logs/backups before it fills."
else
    report 0 disk high "Root filesystem usage is above ${DISK_THRESHOLD_PCT}%" ""
fi

# 6. Memory -------------------------------------------------------------------
# Read /proc/meminfo defensively. Under `set -u` an unset value here would abort
# the whole check, and a monitoring script that dies silently is worse than one
# that reports nothing. Anything unreadable degrades to "no alert".
mem_total=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || true)
mem_avail=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || true)
mem_total=${mem_total:-0}
mem_avail=${mem_avail:-0}
if [ "$mem_total" -gt 0 ]; then
    mem_avail_pct=$(( mem_avail * 100 / mem_total ))
else
    mem_avail_pct=100
    log "note: could not read memory information from /proc/meminfo"
fi
swap_used_mb=$(free -m 2>/dev/null | awk '/^Swap:/ {print $3}' || true)
swap_used_mb=${swap_used_mb:-unknown}

if [ "$mem_avail_pct" -lt "$MEM_AVAIL_FLOOR_PCT" ]; then
    report 1 memory high \
        "Available memory is below ${MEM_AVAIL_FLOOR_PCT}%" \
        "Only ${mem_avail_pct}% of RAM is available (${mem_avail} MB of ${mem_total} MB; swap in use: ${swap_used_mb} MB). The VM is close to OOM (issue #19)."
else
    report 0 memory high "Available memory is below ${MEM_AVAIL_FLOOR_PCT}%" ""
fi

log "health check done: alerts=$ALERTS disk=${disk_pct}% mem_avail=${mem_avail_pct}% swap_used=${swap_used_mb}MB"
exit 0
