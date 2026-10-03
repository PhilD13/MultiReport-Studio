#!/bin/bash

# ==================================================
#  Ulimit / Resource Monitor (Full-Root Subshell Mode)
#  - Full-root elevation via sudo -s (Option B)
#  - Clean return to user prompt
#  - Peak metrics (FD/Threads/VM/RSS)
#  - CPU/RSS/state/zombie per process
#  - Load average + iostat snapshot (FIXED)
#  - Core dumps enabled
#  - Lock handling, dry-run, stderr suppression
# ==================================================

# 1. Check for root elevation
if (( EUID != 0 )); then
    echo "Elevation required. Forcing authentication prompt..."

    export SUDO_ASKPASS='/usr/bin/ssh-askpass'

    exec sudo -k -A "$0" "$@"
    exec sudo -k "$0" "$@"
fi

echo "Now running as: $(whoami) (UID: $EUID)"

# Required tools
REQUIRED_TOOLS=("iostat" "netstat" "top" "awk")
MISSING_TOOLS=()

for tool in "${REQUIRED_TOOLS[@]}"; do
    command -v "$tool" >/dev/null 2>&1 || MISSING_TOOLS+=("$tool")
done

if [ ${#MISSING_TOOLS[@]} -ne 0 ]; then
    echo "Error: Missing tools:"
    printf "  - %s\n" "${MISSING_TOOLS[@]}"
    exit 1
fi

echo "All tools found! Starting script..."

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

# -----------------------------
# Logging helper
# -----------------------------
log_msg() {
    local ts
    ts="$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null)"
    echo "[$ts] [$1] $2"
}

# -----------------------------
# Locking
# -----------------------------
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

# -----------------------------
# History helper
# -----------------------------
get_last_entry() {
    [[ -f "$HISTORY_FILE" ]] && tail -n 1 "$HISTORY_FILE" | awk '{print $NF}'
}

LAST_SCRIPT="$(get_last_entry)"

# -----------------------------
# Argument handling
# -----------------------------
if [[ "$1" == "--dry-run" ]]; then
    DRY_RUN=1
    shift
fi

if [[ -n "$1" ]]; then
    TARGET_SCRIPT="$1"
    KEEP_HISTORY="$2"
    SKIP_PROMPTS=true
fi

# -----------------------------
# Permission check
# -----------------------------
check_permissions() {
    local script="$1"

    [[ -f "$script" ]] || { log_msg "ERROR" "Script not found"; exit 1; }
    [[ -x "$script" ]] || { log_msg "ERROR" "Script not executable"; exit 1; }
}

# -----------------------------
# Root-only command scan
# -----------------------------
needs_root() {
    local script="$1"
    local ROOT_CMDS=("midclt" "zfs" "zpool" "sysctl" "mount" "umount" "ifconfig" "/usr/local/sbin" "/sbin")

    for cmd in "${ROOT_CMDS[@]}"; do
        grep -q "$cmd" "$script" 2>/dev/null && return 0
    done
    return 1
}

# -----------------------------
# Interactive setup
# -----------------------------
if [[ "$SKIP_PROMPTS" != true ]]; then
    echo "=== Ulimit Monitor Configuration ==="

    while true; do
        PROMPT="Enter script to monitor"
        [[ -n "$LAST_SCRIPT" ]] && PROMPT+=" (Default: $LAST_SCRIPT)"
        read -p "$PROMPT: " TARGET_SCRIPT
        TARGET_SCRIPT=${TARGET_SCRIPT:-$LAST_SCRIPT}

        [[ ! "$TARGET_SCRIPT" =~ ^(\/|\.\/) ]] && [[ -f "./$TARGET_SCRIPT" ]] && TARGET_SCRIPT="./$TARGET_SCRIPT"

        if [[ -f "$TARGET_SCRIPT" ]]; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] | $TARGET_SCRIPT" >> "$HISTORY_FILE"
            echo "$(tail -n 10 "$HISTORY_FILE")" > "$HISTORY_FILE"
            break
        else
            echo "File not found."
            read -p "Try again? (y/n): " RETRY
            [[ "$RETRY" != "y" ]] && exit 0
        fi
    done

    read -p "Keep history? (y/n, default y): " KEEP_HISTORY
    KEEP_HISTORY=${KEEP_HISTORY:-y}
fi

check_permissions "$TARGET_SCRIPT"

# -----------------------------
# Full-root elevation (Option B)
# -----------------------------
if needs_root "$TARGET_SCRIPT"; then
    if [[ $EUID -ne 0 ]]; then
        echo "This script requires FULL ROOT privileges."
        echo "Run:"
        echo "  sudo -s"
        echo "  $(basename "$0")"
        exit 1
    fi
fi

# -----------------------------
# Log settings
# -----------------------------
if [[ "$SKIP_PROMPTS" != true ]]; then
    read -p "Log file: [R]otate or [A]ppend? (default R): " LOG_MODE
    WRITE_OP=">"
    [[ "${LOG_MODE,,}" == "a" ]] && WRITE_OP=">>"

    read -p "Interval (1-10s, default 5): " SLEEP_TIME
    SLEEP_TIME=${SLEEP_TIME:-5}
else
    WRITE_OP=">"
    SLEEP_TIME=5
fi

# -----------------------------
# Dry-run
# -----------------------------
if [[ $DRY_RUN -eq 1 ]]; then
    echo "=== DRY RUN ==="
    echo "Script: $TARGET_SCRIPT"
    echo "Interval: $SLEEP_TIME"
    echo "Log: $LOG_FILE"
    exit 0
fi

# -----------------------------
# Final snapshot (correct location)
# -----------------------------
write_final_snapshot() {
    # Resolve full paths to ensure they work under sudo
    local CAT_BIN=$(command -v cat || echo "/bin/cat")
    local IOSTAT_BIN=$(command -v iostat || echo "/usr/bin/iostat")

    {
        echo -e "\n=== SYSTEM SNAPSHOT (END) ==="

        # Use full path for cat
        echo "Load Average: $($CAT_BIN /proc/loadavg 2>/dev/null || echo 'N/A')"

        # Use full path for iostat
        if [ -x "$IOSTAT_BIN" ]; then
            echo -e "\n--- iostat -dx 1 1 ---"
            "$IOSTAT_BIN" -dx 1 1 2>/dev/null
        else
            echo "iostat not found at $IOSTAT_BIN"
        fi
    } >> "$LOG_FILE" 2>&1
}

# -----------------------------
# Monitoring logic
# -----------------------------
monitor_resource_tree() {
    local PARENT_PID=$1

    finish() {
        log_msg "INFO" "Monitoring end."
        {
            echo "=== MONITORING END: $(date) ==="
            echo
            echo "=== PEAK RESOURCE USAGE ==="
            echo "Peak FD: $PEAK_FD"
            echo "Peak Threads: $PEAK_THREADS"
            echo "Peak VM: $((PEAK_VM/1024)) MB"
            echo "Peak RSS: $((PEAK_RSS/1024)) MB"
        } >> "$LOG_FILE"

        [[ "${KEEP_HISTORY,,}" == "n" ]] && rm -f "$HISTORY_FILE"
        release_lock
        exit 0
    }

    trap finish SIGTERM SIGINT

    echo "=== MONITORING START: $(date) ===" $WRITE_OP "$LOG_FILE"

    local LIMIT_N=$(ulimit -n)
    local FD_CRITICAL=$(( LIMIT_N * THRESHOLD_PERCENT / 100 ))

    while kill -0 "$PARENT_PID" 2>/dev/null; do
        local TS=$(date "+%Y-%m-%d %H:%M:%S")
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

            local Z=""
            [[ "$P_STATE" == *Z* ]] && Z=" [ZOMBIE]"

            PID_DETAILS+="PID:$pid ($P_NAME)$Z | State:$P_STATE | CPU:$P_CPU% | FD:$P_FD | Thr:$P_THR | VM:$((P_VM/1024))MB | RSS:$((P_RSS/1024))MB\n"
        done

        {
            echo "--------------------------------"
            echo "[$TS] FD:$TOTAL_FD/$LIMIT_N | Thr:$TOTAL_THREADS | VM:$((TOTAL_VM/1024))MB | RSS:$((TOTAL_RSS/1024))MB"
            echo "Load Average: $(cat /proc/loadavg)"
            echo -e "$PID_DETAILS"
        } >> "$LOG_FILE"

        sleep "$SLEEP_TIME"
    done

    # Snapshot runs here — safe environment
    write_final_snapshot

    finish
}

# -----------------------------
# Execution
# -----------------------------
acquire_lock
ulimit -c unlimited

log_msg "INFO" "Starting monitored script: $TARGET_SCRIPT"

"$TARGET_SCRIPT" 2>/dev/null &
APP_PID=$!

sleep 1

monitor_resource_tree "$APP_PID" &
MON_PID=$!

wait "$APP_PID"
kill -SIGTERM "$MON_PID" 2>/dev/null
release_lock

exit 0
