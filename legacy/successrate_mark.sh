#!/usr/bin/env bash
# Storj Node Monitor (Full Metrics, Optimized, Pure Bash Percentages, /tmp Log Copy)
#
# Mark's customized version of successrate.sh, Much Faster! and less CPU intensive, and outputs an addiitonal .csv file when
#  the '-csv' switch is used.  Usage: ./successrate_mark.sh -csv docker_node_name.  CSV file is not generated if '-csv' is not provided
#  and will run like the original script, just faster.

CSV_ENABLE=0
CSV_FILE="storj_stats_horizontal.csv"

ARGS=()
for arg in "$@"; do
    case "$arg" in
        -csv) CSV_ENABLE=1 ;;
        *) ARGS+=("$arg") ;;
    esac
done
set -- "${ARGS[@]}"

CSV_DATE=$(date '+%Y-%m-%d')
CSV_TIME=$(date '+%H:%M:%S')

TMP_LOG_FILE="/tmp/storj_log_temp.log"

if [ -e "${1}" ]; then
    LOG_SOURCE="$1"
    CSV_SOURCE="$(basename "$1")"

    # Copy log to /tmp for faster access
    if [[ "$LOG_SOURCE" == *.gz ]]; then
        zcat "$LOG_SOURCE" > "$TMP_LOG_FILE"
    else
        cp "$LOG_SOURCE" "$TMP_LOG_FILE"
    fi

    LOG_CMD="cat $TMP_LOG_FILE"
else
    DOCKER_NODE_NAME="${*:-storagenode}"
    CSV_SOURCE="$DOCKER_NODE_NAME"
    LOG_CMD="docker logs $DOCKER_NODE_NAME"
fi

PRINTF=$(which printf)

# ----------------- SINGLE-PASS AWK -----------------
read \
audit_success audit_failed_warn audit_failed_crit \
dl_success dl_failed dl_canceled \
put_success put_failed put_canceled put_rejected \
get_repair_success get_repair_failed get_repair_canceled \
put_repair_success put_repair_failed put_repair_canceled \
delete_success delete_failed \
<<< "$(
eval "$LOG_CMD" 2>/dev/null | awk '
/GET_AUDIT/ {
    if (/downloaded/) audit_success++
    if (/failed/ && /exist/) audit_failed_crit++
    if (/failed/ && !/exist/) audit_failed_warn++
}

/"GET"/ && !/GET_REPAIR/ {
    if (/downloaded/) dl_success++
    if (/download failed/) dl_failed++
    if (/download canceled/) dl_canceled++
}

/"PUT"/ && !/PUT_REPAIR/ {
    if (/uploaded/) put_success++
    if (/upload failed/) put_failed++
    if (/upload canceled/) put_canceled++
    if (/upload rejected/) put_rejected++
}

# REPAIR DOWNLOAD
/GET_REPAIR/ {
    if (/downloaded/) get_repair_success++
    if (/download failed/) get_repair_failed++
    if (/download canceled/) get_repair_canceled++
}

# REPAIR UPLOAD
/PUT_REPAIR/ {
    if (/uploaded/) put_repair_success++
    if (/upload failed/) put_repair_failed++
    if (/upload canceled/) put_repair_canceled++
}

# DELETE
/deleted|delete piece/ { delete_success++ }
/delete failed/ { delete_failed++ }

END {
    printf "%d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d\n",
        audit_success,audit_failed_warn,audit_failed_crit,
        dl_success,dl_failed,dl_canceled,
        put_success,put_failed,put_canceled,put_rejected,
        get_repair_success,get_repair_failed,get_repair_canceled,
        put_repair_success,put_repair_failed,put_repair_canceled,
        delete_success,delete_failed
}'
)"

# ----------------- PERCENTAGE FUNCTION -----------------
percentage() {
    local numerator=$1
    local denominator=$2
    if (( denominator > 0 )); then
        printf '%.3f%%' "$(awk "BEGIN{printf \"%f\", $numerator*100/$denominator}")"
    else
        echo "0.000%"
    fi
}

# ----------------- TOTALS -----------------
audit_total=$((audit_success+audit_failed_warn+audit_failed_crit))
dl_total=$((dl_success+dl_failed+dl_canceled))
put_total=$((put_success+put_failed+put_canceled))
put_all=$((put_success+put_failed+put_canceled+put_rejected))
delete_total=$((delete_success+delete_failed))
repair_dl_total=$((get_repair_success+get_repair_failed+get_repair_canceled))
repair_up_total=$((put_repair_success+put_repair_failed+put_repair_canceled))

# ----------------- PERCENTAGES -----------------
audit_successrate=$(percentage $audit_success $audit_total)
audit_recfailrate=$(percentage $audit_failed_warn $audit_total)
audit_failrate=$(percentage $audit_failed_crit $audit_total)

dl_ratio=$(percentage $dl_success $dl_total)
dl_failratio=$(percentage $dl_failed $dl_total)
dl_canratio=$(percentage $dl_canceled $dl_total)

put_ratio=$(percentage $put_success $put_total)
put_fail_ratio=$(percentage $put_failed $put_total)
put_cancel_ratio=$(percentage $put_canceled $put_total)
put_accept_ratio=$(percentage $put_total $put_all)

get_repair_ratio=$(percentage $get_repair_success $repair_dl_total)
get_repair_failratio=$(percentage $get_repair_failed $repair_dl_total)
get_repair_canratio=$(percentage $get_repair_canceled $repair_dl_total)

put_repair_ratio=$(percentage $put_repair_success $repair_up_total)
put_repair_failratio=$(percentage $put_repair_failed $repair_up_total)
put_repair_canratio=$(percentage $put_repair_canceled $repair_up_total)

delete_ratio=$(percentage $delete_success $delete_total)
delete_failratio=$(percentage $delete_failed $delete_total)

# ----------------- CSV OUTPUT -----------------
if [[ $CSV_ENABLE -eq 1 ]]; then
    if [[ ! -f "$CSV_FILE" ]]; then
        echo "Date,Time,Source,\
Audit_CriticalFail,Audit_RecoverableFail,Audit_Success,Audit_CriticalFailRate,Audit_RecoverableFailRate,Audit_SuccessRate,\
DL_Failed,DL_Canceled,DL_Success,DL_FailRate,DL_CancelRate,DL_SuccessRate,\
PUT_Failed,PUT_Canceled,PUT_Success,PUT_Rejected,PUT_FailRate,PUT_CancelRate,PUT_SuccessRate,PUT_AcceptRate,\
RepairDL_Failed,RepairDL_Canceled,RepairDL_Success,RepairDL_FailRate,RepairDL_CancelRate,RepairDL_SuccessRate,\
RepairUP_Failed,RepairUP_Canceled,RepairUP_Success,RepairUP_FailRate,RepairUP_CancelRate,RepairUP_SuccessRate,\
Delete_Failed,Delete_Success,Delete_FailRate,Delete_SuccessRate" >> "$CSV_FILE"
    fi

    echo "$CSV_DATE,$CSV_TIME,\"$CSV_SOURCE\",\
$audit_failed_crit,$audit_failed_warn,$audit_success,$audit_failrate,$audit_recfailrate,$audit_successrate,\
$dl_failed,$dl_canceled,$dl_success,$dl_failratio,$dl_canratio,$dl_ratio,\
$put_failed,$put_canceled,$put_success,$put_rejected,$put_fail_ratio,$put_cancel_ratio,$put_ratio,$put_accept_ratio,\
$get_repair_failed,$get_repair_canceled,$get_repair_success,$get_repair_failratio,$get_repair_canratio,$get_repair_ratio,\
$put_repair_failed,$put_repair_canceled,$put_repair_success,$put_repair_failratio,$put_repair_canratio,$put_repair_ratio,\
$delete_failed,$delete_success,$delete_failratio,$delete_ratio" >> "$CSV_FILE"
fi

# ----------------- CONSOLE OUTPUT -----------------
echo -e "\e[96m========== AUDIT ============== \e[0m"
echo -e "\e[91mCritically failed:     $audit_failed_crit \e[0m"
echo "Critical Fail Rate:    $audit_failrate"
echo -e "\e[33mRecoverable failed:    $audit_failed_warn \e[0m"
echo "Recoverable Fail Rate: $audit_recfailrate"
echo -e "\e[92mSuccessful:            $audit_success \e[0m"
echo "Success Rate:          $audit_successrate"

echo -e "\e[96m========== DOWNLOAD =========== \e[0m"
echo -e "\e[91mFailed:                $dl_failed \e[0m"
echo "Fail Rate:             $dl_failratio"
echo -e "\e[33mCanceled:              $dl_canceled \e[0m"
echo "Cancel Rate:           $dl_canratio"
echo -e "\e[92mSuccessful:            $dl_success \e[0m"
echo "Success Rate:          $dl_ratio"

echo -e "\e[96m========== UPLOAD ============= \e[0m"
echo -e "\e[33mRejected:              $put_rejected \e[0m"
echo "Acceptance Rate:       $put_accept_ratio"
echo -e "\e[96m---------- accepted ----------- \e[0m"
echo -e "\e[91mFailed:                $put_failed \e[0m"
echo "Fail Rate:             $put_fail_ratio"
echo -e "\e[33mCanceled:              $put_canceled \e[0m"
echo "Cancel Rate:           $put_cancel_ratio"
echo -e "\e[92mSuccessful:            $put_success \e[0m"
echo "Success Rate:          $put_ratio"

echo -e "\e[96m========== REPAIR DOWNLOAD ==== \e[0m"
echo -e "\e[91mFailed:                $get_repair_failed \e[0m"
echo "Fail Rate:             $get_repair_failratio"
echo -e "\e[33mCanceled:              $get_repair_canceled \e[0m"
echo "Cancel Rate:           $get_repair_canratio"
echo -e "\e[92mSuccessful:            $get_repair_success \e[0m"
echo "Success Rate:          $get_repair_ratio"

echo -e "\e[96m========== REPAIR UPLOAD ====== \e[0m"
echo -e "\e[91mFailed:                $put_repair_failed \e[0m"
echo "Fail Rate:             $put_repair_failratio"
echo -e "\e[33mCanceled:              $put_repair_canceled \e[0m"
echo "Cancel Rate:           $put_repair_canratio"
echo -e "\e[92mSuccessful:            $put_repair_success \e[0m"
echo "Success Rate:          $put_repair_ratio"

echo -e "\e[96m========== DELETE ============= \e[0m"
echo -e "\e[91mFailed:                $delete_failed \e[0m"
echo "Fail Rate:             $delete_failratio"
echo -e "\e[92mSuccessful:            $delete_success \e[0m"
echo "Success Rate:          $delete_ratio"

# Clean up temporary log
if [ -f "$TMP_LOG_FILE" ]; then
    rm -f "$TMP_LOG_FILE"
fi
