#!/bin/bash

# ==================================================
#  Ulimit / Resource Monitor
#  - Permission & root detection (Option A & B)
#  - Lock handling
#  - Dry-run mode
#  - Suppressed monitored-script stderr
#  - Safer, clearer structure
# ==================================================

HISTORY_FILE=".monitor_history"
LOG_FILE="resource_monitor.log"
THRESHOLD_PERCENT=80
LOCK_FILE="/tmp/ulimit_monitor.lock"

DRY_RUN=0
SKIP_PROMPTS=false
TARGET_SCRIPT=""
KEEP_HISTORY="y"

# -----------------------------
#  Utility: timestamped logging
# -----------------------------
log_msg() {
    local level="$1"; shift
    local msg="$*"
    local ts
    ts="$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "[]")"
    echo "[$ts] [$level] $msg"
}

# -----------------------------
#  Lock handling
# -----------------------------
acquire_lock() {
    if [[ -f "$LOCK_FILE" ]]; then
        local old_pid
        old_pid=$(cat "$LOCK_FILE" 2>/dev/null || echo "")
        if [[ -n "$old_pid" && -d "/proc/$old_pid" ]]; then
            log_msg "ERROR" "Monitor already running with PID $old_pid. Exiting."
            exit 1
        else
            log_msg "WARN" "Stale lock file found. Overwriting."
        fi
    fi
    echo $$ > "$LOCK_FILE" || {
        log_msg "ERROR" "Failed to create lock file '$LOCK_FILE'."
        exit 1
    }
}

release_lock() {
    [[ -f "$LOCK_FILE" ]] && rm -f "$LOCK_FILE"
}

# -----------------------------
#  History helper
# -----------------------------
get_last_entry() {
    [[ -f "$HISTORY_FILE" ]] && tail -n 1 "$HISTORY_FILE" | awk -F' | ' '{print $NF}'
}

LAST_SCRIPT="$(get_last_entry)"

# -----------------------------
#  Root tag for display
# -----------------------------
ROOT_TAG=""
[[ $EUID -eq 0 ]] && ROOT_TAG="[ROOT MODE] "

# -----------------------------
#  Argument handling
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
#  Option A: Permission check
# -----------------------------
check_permissions() {
    local script="$1"

    if [[ ! -f "$script" ]]; then
        log_msg "ERROR" "Monitored script '$script' does not exist."
        exit 1
    fi

    if [[ ! -x "$script" ]]; then
        log_msg "WARN" "Script '$script' is not executable."

        if [[ "$SKIP_PROMPTS" == true ]]; then
            log_msg "ERROR" "Non-interactive mode: cannot chmod +x automatically. Fix permissions and rerun."
            exit 1
        fi

        echo "Script '$script' must be executable before monitoring."
        read -p "Would you like to chmod +x the file now? (y/n): " ans
        if [[ "$ans" =~ ^[Yy]$ ]]; then
            chmod +x "$script" || {
                log_msg "ERROR" "chmod +x failed. Please fix permissions manually."
                exit 1
            }
            log_msg "INFO" "Permissions updated."
        else
            echo "Please fix permissions and restart the monitor."
            exit 1
        fi
    fi
}

# -----------------------------
#  Option B: Scan for root-only commands
# -----------------------------
needs_root() {
    local script="$1"
    local ROOT_CMDS=(
        "midclt"
        "zfs"
        "zpool"
        "sysctl"
        "mount"
        "umount"
        "ifconfig"
        "/usr/local/sbin"
        "/sbin"
    )

    for cmd in "${ROOT_CMDS[@]}"; do
        if grep -q "$cmd" "$script" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

# -----------------------------
#  Interactive setup
# -----------------------------
if [[ "$SKIP_PROMPTS" != true ]]; then
    echo "=== ${ROOT_TAG}Ulimit Monitor Configuration ==="
    echo "Usage: $0 [--dry-run]"
    read -p "Type 'h' for help, or press Enter to continue: " SHOW_HELP

    if [[ "$SHOW_HELP" == "h" ]]; then
        echo
        echo "--- HELP GUIDE ---"
        echo "1. TARGET SCRIPT: Suggests last used. History limited to 10 runs."
        echo "2. ROOT MODE: If you see [ROOT MODE], the monitor has full access."
        echo "3. PEAK ALERT: Logs highlight if FD usage > ${THRESHOLD_PERCENT}%."
        echo "4. CLEANUP: Deletes history file on exit if requested."
        echo "5. DRY-RUN: Use --dry-run to test without executing the script."
        echo "------------------"
        echo
    fi

    while true; do
        PROMPT_TEXT="Enter script to monitor"
        [[ -n "$LAST_SCRIPT" ]] && PROMPT_TEXT+=" (Default: $LAST_SCRIPT)"
        read -p "$PROMPT_TEXT: " TARGET_SCRIPT
        TARGET_SCRIPT=${TARGET_SCRIPT:-$LAST_SCRIPT}

        [[ ! "$TARGET_SCRIPT" =~ ^(\/|\.\/) ]] && [[ -f "./$TARGET_SCRIPT" ]] && TARGET_SCRIPT="./$TARGET_SCRIPT"

        if [[ -f "$TARGET_SCRIPT" ]]; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] | $TARGET_SCRIPT" >> "$HISTORY_FILE"
            echo "$(tail -n 10 "$HISTORY_FILE")" > "$HISTORY_FILE"
            break
        else
            echo "[ERROR] File '$TARGET_SCRIPT' not found."
            read -p "Try again? (y/n): " RETRY
            [[ "$RETRY" != "y" ]] && exit 0
        fi
    done

    read -p "Keep history for next time? (y/n, default y): " KEEP_HISTORY
    KEEP_HISTORY=${KEEP_HISTORY:-y}
fi

# -----------------------------
#  Apply Option A
# -----------------------------
check_permissions "$TARGET_SCRIPT"

# -----------------------------
#  Apply Option B + elevation
# -----------------------------
if needs_root "$TARGET_SCRIPT"; then
    if [[ $EUID -ne 0 ]]; then
        log_msg "NOTICE" "Script '$TARGET_SCRIPT' requires root privileges."

        if ! command -v sudo >/dev/null 2>&1; then
            log_msg "ERROR" "sudo not found. Cannot elevate privileges."
            exit 1
        fi

        if [[ ! -t 0 ]]; then
            log_msg "ERROR" "Cannot elevate: no interactive terminal available."
            exit 1
        fi

        echo
        echo "This script requires root privileges."
        echo "You may enter the ROOT PASSWORD to elevate, or cancel."
        read -p "Elevate now? (y/n): " ELEVATE
        echo

        if [[ ! "$ELEVATE" =~ ^[Yy]$ ]]; then
            log_msg "INFO" "User declined elevation. Exiting."
            exit 0
        fi

        TARGET_SCRIPT="$(readlink -f "$TARGET_SCRIPT")"

        if [[ $DRY_RUN -eq 1 ]]; then
            exec sudo --preserve-env "$0" --dry-run "$TARGET_SCRIPT" "$KEEP_HISTORY"
        else
            exec sudo --preserve-env "$0" "$TARGET_SCRIPT" "$KEEP_HISTORY"
        fi
    else
        log_msg "INFO" "Running as root. Proceeding..."
    fi
else
    log_msg "INFO" "No root privileges required. Proceeding..."
fi

# -----------------------------
#  Log & interval settings
# -----------------------------
if [[ "$SKIP_PROMPTS" != true ]]; then
    read -p "Log file: [R]otate/Clear or [A]ppend? (default R): " LOG_MODE
    WRITE_OP=">"
    [[ "${LOG_MODE,,}" == "a" ]] && WRITE_OP=">>"

    read -p "Enter interval (1-10s, default 5): " SLEEP_TIME
    SLEEP_TIME=${SLEEP_TIME:-5}
else
    WRITE_OP=">"
    SLEEP_TIME=5
fi

# -----------------------------
#  Dry-run mode
# -----------------------------
if [[ $DRY_RUN -eq 1 ]]; then
    echo
    echo "=== DRY-RUN MODE ==="
    echo "Would run monitor on: $TARGET_SCRIPT"
    echo "Interval: ${SLEEP_TIME}s"
    echo "Log file: $LOG_FILE (mode: $WRITE_OP)"
    echo "History keep: $KEEP_HISTORY"
    echo "Root mode: $([[ $EUID -eq 0 ]] && echo yes || echo no)"
    echo "No script or monitor will actually run."
    echo "===================="
    exit 0
fi

# -----------------------------
#  Monitoring logic
# -----------------------------
monitor_resource_tree() {
    local PARENT_PID=$1

    finish() {
        log_msg "INFO" "Monitoring end."
        echo "=== MONITORING END: $(date 2>/dev/null || echo '[]') ===" >> "$LOG_FILE"
        [[ "${KEEP_HISTORY,,}" == "n" ]] && rm -f "$HISTORY_FILE" && log_msg "INFO" "History cleaned."
        release_lock
        log_msg "INFO" "Monitor finished. Check $LOG_FILE"
        echo
        exit 0
    }

    trap finish SIGTERM SIGINT

    if [[ "$WRITE_OP" == ">" ]]; then
        echo "=== MONITORING START: $(date 2>/dev/null || echo '[]') ===" > "$LOG_FILE"
    else
        echo "=== MONITORING START: $(date 2>/dev/null || echo '[]') ===" >> "$LOG_FILE"
    fi

    local LIMIT_N
    LIMIT_N=$(ulimit -n)
    local FD_CRITICAL=$(( LIMIT_N * THRESHOLD_PERCENT / 100 ))

    while kill -0 "$PARENT_PID" 2>/dev/null; do
        local TIMESTAMP
        TIMESTAMP=$(date "+%Y-%m-%d %H:%M:%S" 2>/dev/null || echo "[]")
        local ALL_PIDS
        ALL_PIDS=$(echo "$PARENT_PID $(pgrep -P "$PARENT_PID" 2>/dev/null)" | tr ' ' '\n' | sort -u)
        local PID_DETAILS=""
        local TOTAL_FD=0 TOTAL_THREADS=0 TOTAL_VM=0

        for pid in $ALL_PIDS; do
            if [[ -d "/proc/$pid" ]]; then
                local P_NAME P_FD P_THR P_VM
                P_NAME=$(ps -p "$pid" -o comm= 2>/dev/null)
                P_FD=$(ls "/proc/$pid/fd" 2>/dev/null | wc -l)
                P_THR=$(grep "Threads:" "/proc/$pid/status" 2>/dev/null | awk '{print $2}')
                P_VM=$(grep "VmSize:" "/proc/$pid/status" 2>/dev/null | awk '{print $2}')

                TOTAL_FD=$((TOTAL_FD + P_FD))
                TOTAL_THREADS=$((TOTAL_THREADS + ${P_THR:-0}))
                TOTAL_VM=$((TOTAL_VM + ${P_VM:-0}))
                PID_DETAILS+="PID:$pid ($P_NAME) | FD:$P_FD | Thr:${P_THR:-0} | VM:$((P_VM / 1024))MB\n"
            fi
        done

        local FD_OUTPUT="Total Files: $TOTAL_FD / $LIMIT_N"
        if [[ "$TOTAL_FD" -ge "$FD_CRITICAL" ]]; then
            log_msg "ALERT" "HIGH FD USAGE: $TOTAL_FD exceeds ${THRESHOLD_PERCENT}% of limit!"
            FD_OUTPUT="!!! ALERT: $TOTAL_FD / $LIMIT_N !!!"
        fi

        {
            echo "--------------------------------"
            echo "[$TIMESTAMP] $FD_OUTPUT | Threads: $TOTAL_THREADS | VM: $((TOTAL_VM / 1024)) MB"
            echo -e "$PID_DETAILS"
        } >> "$LOG_FILE"

        sleep "$SLEEP_TIME"
    done

    finish
}

# -----------------------------
#  Execution
# -----------------------------
acquire_lock

log_msg "INFO" "Starting monitored script: $TARGET_SCRIPT"

# Suppress monitored script stderr to avoid noisy TrueNAS seccomp errors
"$TARGET_SCRIPT" 2>/dev/null &
APP_PID=$!

if [[ -z "$APP_PID" || "$APP_PID" -le 0 ]]; then
    log_msg "ERROR" "Failed to start '$TARGET_SCRIPT'."
    release_lock
    exit 1
fi

sleep 1

monitor_resource_tree "$APP_PID" &
MON_PID=$!

wait "$APP_PID"
kill -SIGTERM "$MON_PID" 2>/dev/null
release_lock
