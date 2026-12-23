#!/bin/bash
#
# Graceful shutdown script for trading bot manager
# Called by systemd when stopping the service
#

set -e

LOG_PREFIX="[SHUTDOWN]"
# Lockfile location (informational; process discovery below is authoritative).
MANAGER_PID_FILE="/home/i030983/.bot_runtime/trading-bot-manager.pid"

echo "$LOG_PREFIX Starting graceful shutdown..."

# Find every bot_manager.py process. pgrep -f can return multiple PIDs; the
# old single-string form broke `kill` when more than one matched (audit M-4).
# Verify each PID's cmdline really is the bot manager before signaling it.
BOT_MANAGER_PIDS=()
for pid in $(pgrep -f "python3.*bot_manager.py" || true); do
    if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "bot_manager\.py"; then
        BOT_MANAGER_PIDS+=("$pid")
    fi
done

if [ ${#BOT_MANAGER_PIDS[@]} -eq 0 ]; then
    echo "$LOG_PREFIX No bot manager process found, nothing to stop"
    exit 0
fi

echo "$LOG_PREFIX Found bot manager PID(s): ${BOT_MANAGER_PIDS[*]}"

any_alive() {
    local pid
    for pid in "${BOT_MANAGER_PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

# Send SIGTERM for graceful shutdown
echo "$LOG_PREFIX Sending SIGTERM to bot manager..."
kill -TERM "${BOT_MANAGER_PIDS[@]}" 2>/dev/null || true

# Wait for all processes to exit (max 25 seconds, systemd allows 30)
TIMEOUT=25
ELAPSED=0

while [ $ELAPSED -lt $TIMEOUT ]; do
    if ! any_alive; then
        echo "$LOG_PREFIX Bot manager stopped gracefully after ${ELAPSED}s"
        exit 0
    fi

    sleep 1
    ELAPSED=$((ELAPSED + 1))

    if [ $((ELAPSED % 5)) -eq 0 ]; then
        echo "$LOG_PREFIX Waiting for graceful shutdown... ${ELAPSED}s/${TIMEOUT}s"
    fi
done

# Force kill survivors if still running (shouldn't happen with Restart=no)
if any_alive; then
    echo "$LOG_PREFIX WARNING: Graceful shutdown timed out, force killing..."
    kill -9 "${BOT_MANAGER_PIDS[@]}" 2>/dev/null || true
    exit 1
fi

exit 0
