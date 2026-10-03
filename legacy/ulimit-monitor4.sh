#!/bin/bash

# ==================================================
#  Ulimit / Resource Monitor (No Auto-Elevation)
#  - Detects when full root is required
#  - Instructs user to run via: sudo -s
#  - Full diagnostics (FD/Threads/VM/RSS/CPU/State/Zombies)
#  - Loadavg + iostat snapshot (FIXED)
#  - Clean exit, lock handling, dry-run
# ==================================================

# --- Root check (unchanged) ---
if (( EUID != 0 )); then
    echo "This script requires full root privileges."
    echo "Run:"
    echo "  sudo -s"
    echo "  $(basename "$0")"
    exit 1
fi

# --- Tool check (unchanged) ---
REQUIRED_TOOLS=("iostat" "netstat" "top" "awk")
MISSING_TOOLS=()
for tool in "${REQUIRED_TOOLS[@]}"; do
    command -v "$tool" >/dev/null 2>&1 || MISSING_TOOLS+=("$tool")
done
if [ ${#MISSING_TOOLS[@]} -ne 0 ]; then
    echo "Missing tools:"
    printf "  - %s\n" "${MISSING_TOOLS[@]}"
    exit 1
fi

# --- Config ---
HISTORY_FILE=".monitor_history"
LOG_FILE="resource_monitor.log"
THRESHOLD_PERCENT=80
LOCK_FILE="/tmp/ulimit_monitor.lock"

DRY_RUN=0
SKIP_PROMPTS=false
TARGET_SCRIPT=""
KEEP_HISTORY="y"

# Peak tracking
PEAK_FD=0
PEAK_THREADS=0
PEAK_VM=0
PEAK_RSS=0

# --- Logging helper ---
log_msg() {
    local ts
    ts="$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "[]")"
    echo "[$ts] [$1] $2"
}

# --- Locking ---
acquire_lock() {
    if [[ -f "$LOCK_FILE" ]]; then
        local old_pid
        old_pid=$(cat "$LOCK_FILE" 2>/dev/null)
        if [[ -n "$old_pid" && -d "/proc/$old_pid" ]]; then
            log_msg "ERROR" "Monitor already running (PID $old_pid)"
            exit 1
        fi
    fi
    echo $$ > "$LOCK_FILE"
}
release_lock() { rm -f "$LOCK_FILE" 2>/dev/null; }

# --- Snapshot function (NEW) ---
write_final_snapshot() {
    {
        echo
        echo "=== SYSTEM SNAPSHOT (END) ==="
        echo "Load Average: $(cat /proc/loadavg 2>/dev/null || echo 'N/A')"

        if command -v iostat >/dev/null 2>&1; then
            echo
            echo "--- iostat -dx 1 1 ---"
            iostat -dx 1 1 2>/dev/null
        else
            echo "iostat not available."
        fi
    } >> "$LOG_FILE"
}

# --- Finish handler (CLEANUP ONLY) ---
finish() {
    log_msg "INFO" "Cleaning up..."
    [[ "${KEEP_HISTORY,,}" == "n" ]] && rm -f "$HISTORY_FILE"
    release_lock
    exit 0
}

# --- Monitoring loop ---
monitor_resource_tree() {
    local PARENT_PID=$1

    trap finish SIGTERM SIGINT

    echo "=== MONITORING START: $(date) ===" > "$LOG_FILE"

    local LIMIT_N=$(ulimit -n)
    local FD_CRITICAL=$(( LIMIT_N * THRESHOLD_PERCENT / 100 ))

    while kill -0 "$PARENT_PID" 2>/dev/null; do
        local TIMESTAMP=$(date "+%Y-%m-%d %H:%M:%S")
        local ALL_PIDS=$(echo "$PARENT_PID $(pgrep -P "$PARENT_PID")" | tr ' ' '\n' | sort -u)

        local TOTAL_FD=0 TOTAL_THREADS=0 TOTAL_VM=0 TOTAL_RSS=0
        local PID_DETAILS=""

        for pid in $ALL_PIDS; do
            [[ -d "/proc/$pid" ]] || continue

            local P_NAME=$(ps -p "$pid" -o comm=)
            local P_FD=$(ls "/proc/$pid/fd" | wc -l)
            local P_THR=$(grep "Threads:" "/proc/$pid/status" | awk '{print $2}')
            local P_VM=$(grep "VmSize:" "/proc/$pid/status" | awk '{print $2}')
            local P_RSS=$(grep "VmRSS:" "/proc/$pid/status" | awk '{print $2}')
            local P_STATE=$(ps -o stat= -p "$pid")
            local P_CPU=$(ps -p "$pid" -o %cpu=)

            TOTAL_FD=$((TOTAL_FD + P_FD))
            TOTAL_THREADS=$((TOTAL_THREADS + P_THR))
            TOTAL_VM=$((TOTAL_VM + P_VM))
            TOTAL_RSS=$((TOTAL_RSS + P_RSS))

            (( TOTAL_FD > PEAK_FD )) && PEAK_FD=$TOTAL_FD
            (( TOTAL_THREADS > PEAK_THREADS )) && PEAK_THREADS=$TOTAL_THREADS
            (( TOTAL_VM > PEAK_VM )) && PEAK_VM=$TOTAL_VM
            (( TOTAL_RSS > PEAK_RSS )) && PEAK_RSS=$TOTAL_RSS

            local ZOMBIE=""
            [[ "$P_STATE" == *Z* ]] && ZOMBIE=" [ZOMBIE]"

            PID_DETAILS+="PID:$pid ($P_NAME)$ZOMBIE | State:$P_STATE | CPU:$P_CPU% | FD:$P_FD | Thr:$P_THR | VM:$((P_VM/1024))MB | RSS:$((P_RSS/1024))MB\n"
        done

        {
            echo "--------------------------------"
            echo "[$TIMESTAMP] FD:$TOTAL_FD/$LIMIT_N | Thr:$TOTAL_THREADS | VM:$((TOTAL_VM/1024))MB | RSS:$((TOTAL_RSS/1024))MB"
            echo "Load Average: $(cat /proc/loadavg)"
            echo -e "$PID_DETAILS"
        } >> "$LOG_FILE"

        sleep "$SLEEP_TIME"
    done

    # --- Snapshot runs HERE (safe environment) ---
    write_final_snapshot

    # Cleanup
    finish
}

# --- Execution ---
acquire_lock
ulimit -c unlimited

log_msg "INFO" "Launching: $TARGET_SCRIPT"

"$TARGET_SCRIPT" 2>/dev/null &
APP_PID=$!

sleep 1

monitor_resource_tree "$APP_PID" &
MON_PID=$!

wait "$APP_PID"
kill -SIGTERM "$MON_PID" 2>/dev/null

release_lock
echo
exit 0
