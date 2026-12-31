"""Read-only preview of what the long-test queue would do with the real drives."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from src.core.selftest import queue as q
from src.core.selftest.coordinator import SelfTestCoordinator


@dataclass
class LogSummary:
    last_passed: Optional[datetime] = None
    last_failed: bool = False   # the newest finished long test failed
    running: bool = False
    log_available: bool = False
    passed_without_date: bool = False


@dataclass
class PreviewRow:
    serial: str
    device: str
    pool: str
    group: str
    last_passed: str
    status: str


@dataclass
class Preview:
    rows: List[PreviewRow] = field(default_factory=list)
    notices: List[str] = field(default_factory=list)


def _value(entry: Dict[str, Any], key: str) -> Optional[int]:
    item = entry.get(key)
    value = item.get("value") if isinstance(item, dict) else None
    return value if isinstance(value, int) else None


def summarize_selftest_log(data: Dict[str, Any], now: datetime) -> LogSummary:
    """Reads the ATA, SAS or NVMe self-test log from `smartctl -j -a` output."""
    summary = LogSummary()
    power_on = (data.get("power_on_time") or {}).get("hours")
    nvme_power_on = (data.get("nvme_smart_health_information_log") or {}).get("power_on_hours", power_on)
    long_tests = []  # newest first: (outcome, test hours, current hours, counter wraps)

    def outcome(code: Optional[int], failures: range) -> str:
        if code == 0:
            return "passed"
        return "failed" if code in failures else "other"

    ata = data.get("ata_smart_data", {}).get("self_test", {}).get("status", {})
    if "in progress" in str(ata.get("string", "")).lower():
        summary.running = True
    ata_log = data.get("ata_smart_self_test_log") or {}
    ata_tests = []
    for log_type in ("extended", "standard"):
        table = (ata_log.get(log_type) or {}).get("table")
        if not isinstance(table, list):
            continue
        summary.log_available = True
        for entry in table:
            if "extended" in str(entry.get("type", {}).get("string", "")).lower():
                code = _value(entry, "status")
                result = outcome(None if code is None else code >> 4, range(3, 9))
                ata_tests.append((result, entry.get("lifetime_hours")))
    if isinstance(power_on, int):
        def ata_age(item):
            hours = item[1]
            age = (power_on - hours) % 65536 if isinstance(hours, int) else power_on + 1
            return age if age <= power_on else power_on + 1

        ata_tests.sort(key=ata_age)
    long_tests.extend((result, hours, power_on, True) for result, hours in ata_tests)

    index = 0
    while isinstance(entry := data.get(f"scsi_self_test_{index}"), dict):
        summary.log_available = True
        code = _value(entry, "result")
        if code == 15:
            summary.running = True
        elif "long" in str(entry.get("code", {}).get("string", "")).lower():
            hours = (entry.get("power_on_time") or {}).get("hours")
            long_tests.append((outcome(code, range(3, 8)), hours, power_on, True))
        index += 1

    nvme = data.get("nvme_self_test_log") or {}
    summary.log_available = summary.log_available or isinstance(nvme.get("table"), list)
    if _value(nvme, "current_self_test_operation"):
        summary.running = True
    for entry in nvme.get("table", []):
        if _value(entry, "self_test_code") == 2:
            result = outcome(_value(entry, "self_test_result"), range(5, 8))
            long_tests.append((result, entry.get("power_on_hours"), nvme_power_on, False))

    finished = [result for result, _, _, _ in long_tests if result != "other"]
    summary.last_failed = bool(finished) and finished[0] == "failed"
    for result, hours, current_hours, wraps in long_tests:
        if result == "passed":
            summary.passed_without_date = True
            if isinstance(hours, int) and isinstance(current_hours, int) and hours >= 0 and current_hours >= 0:
                age = ((current_hours - hours) % 65536) if wraps else current_hours - hours
                if 0 <= age <= current_hours:
                    try:
                        summary.last_passed = now - timedelta(hours=age)
                    except OverflowError:
                        pass
                    else:
                        summary.passed_without_date = False
            break
    return summary


def _history_passed(history: Dict[str, Any], serial: str) -> Optional[datetime]:
    record = history.get(serial, {})
    if record.get("last_long_status") != "PASSED":
        return None
    try:
        return datetime.strptime(record["last_long_test"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError):
        return None


def _array_status(
    pool,
    schedule: Optional[Dict[str, Any]],
    schedules_available: bool,
    now: datetime,
) -> q.ArrayStatus:
    if not pool.scan_status_known:
        activity = q.UNKNOWN
    elif pool.scan_paused:
        activity = q.PAUSED
    elif pool.is_scan_active:
        activity = q.RESILVER if pool.scan_type == "RESILVER" else q.SCRUB
    else:
        activity = q.IDLE
    status = q.ArrayStatus(activity=activity)
    # boot-pool is scheduled outside the TrueNAS scrub task list.
    status.schedule_known = schedules_available and (bool(schedule) or pool.name != "boot-pool")
    if schedule and schedule.get("enabled", True):
        status.next_scrub = SelfTestCoordinator._next_due_scrub_start(now, schedule, pool)
        status.schedule_known = status.schedule_known and status.next_scrub is not None
        try:
            status.scrub_interval_days = max(7.0, float(schedule.get("threshold_days")))
        except (TypeError, ValueError):
            pass
    return status


async def build_preview(
    hal,
    disks: list,
    history: Dict[str, Any],
    settings: q.QueueSettings,
    now: Optional[datetime] = None,
) -> Preview:
    """Plans with a throwaway queue: nothing is started, aborted or saved."""
    now = now or datetime.now()
    pools = await hal.get_zpools()
    schedules, schedule_status = await hal.get_scrub_schedules(pools=pools)
    layout, md_activity = await hal.get_array_layout()

    arrays = {
        pool.name: _array_status(pool, schedules.get(pool.name), schedule_status == "available", now)
        for pool in pools
    }
    for name, activity in md_activity.items():
        arrays[name] = q.ArrayStatus(activity=activity, schedule_known=False)

    queue = q.SelfTestQueue(settings)
    drives: List[q.QueueDrive] = []
    info: Dict[str, PreviewRow] = {}
    history_notices: List[str] = []
    for disk in disks:
        if disk.drive_type in ("RAM", "VIRTUAL"):
            continue
        array, group = layout.get(disk.name, (disk.pool or None, disk.pool or ""))
        minutes = disk.smart_long_duration_min or max(1, disk.capacity_bytes / 1e12 * 115)
        if not array:
            group = await hal.get_controller_id(disk.name)
        drive = q.QueueDrive(disk.serial, minutes / 60, pool=array, domain=group)
        drives.append(drive)

        log = LogSummary()
        if disk.is_standby:
            missing = "Not checked (standby)"
        else:
            data = await hal.get_raw_smart(disk.device_path)
            ata_log = data.get("ata_smart_self_test_log") or {}
            device_data = data.get("device") or {}
            extended_unavailable = False
            if (data and (ata_log or str(device_data.get("protocol", "")).upper() == "ATA")
                    and "extended" not in ata_log):
                serial = data.get("serial_number") or device_data.get("serial_number") or ""
                extended, error = await hal.get_extended_selftest_log(
                    disk.device_path, device_data.get("type", ""), serial,
                )
                if extended is not None:
                    data = dict(data)
                    data["ata_smart_self_test_log"] = {**ata_log, "extended": extended}
                else:
                    extended_unavailable = True
                    history_notices.append(
                        f"{disk.serial}: Extended self-test history unavailable: "
                        f"{error or 'No explanation supplied by the backend'}. "
                        "The preview uses any available standard log."
                    )
            log = summarize_selftest_log(data, now)
            missing = (
                "SMART data unavailable" if not data else
                "Self-test log unavailable" if not log.log_available else
                "Passed; date unavailable" if log.passed_without_date else
                "No passed long test in standard log" if extended_unavailable else
                "No passed long test found"
            )
        if disk.is_standby or not log.log_available:
            history_notices.append(f"{disk.serial}: {missing}; the preview may be incomplete.")
        passed = max(filter(None, (log.last_passed, _history_passed(history, disk.serial))), default=None)
        if passed:
            queue.state_for(disk.serial).last_passed = passed.isoformat()
        if log.last_failed:
            queue.hold(disk.serial, "The drive's log shows its last long test failed.")
        if log.running:
            queue.mark_started(drive, now, manual=True)
        info[disk.serial] = PreviewRow(
            disk.serial, disk.name, array or "—", group,
            passed.strftime("%Y-%m-%d") if passed else missing, "Test running now",
        )

    decision = queue.plan(drives, arrays, now)
    starting = [item.serial for item in decision.start]
    for serial in starting:
        info[serial].status = "Would start now"
    for serial, reason in decision.waiting.items():
        info[serial].status = reason

    running = [s for s, row in info.items() if row.status == "Test running now"]
    waiting = sorted(decision.waiting, key=lambda s: decision.waiting[s] == "Tested recently.")
    notices = history_notices + [f"{n.serial}: {n.message}" for n in decision.notices]
    if pools and schedule_status == "unavailable":
        notices.insert(0, "TrueNAS scrub schedules could not be fully read; see the container log.")
    elif pools and schedule_status == "not_applicable":
        notices.insert(0, "Scrub schedules were not read: this system was not detected as TrueNAS.")
    return Preview(rows=[info[s] for s in running + starting + waiting], notices=notices)
