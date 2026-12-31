import re
import asyncio
import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Callable, Awaitable, Set, Tuple, Any

from src.core.selftest.models import (
    SelfTestConfig,
    DriveTestTarget,
    DailyTestPlan,
    TestResult,
)
from src.core.selftest.tracker import TestHistoryTracker
from src.core.cache import StateCacheManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.selftest.coordinator")


class SelfTestCoordinator:
    """Native Python coordinator for S.M.A.R.T. Short and Long test scheduling."""

    def __init__(self, hal: StorageHardwareBackend, config: Optional[SelfTestConfig] = None):
        self.hal = hal
        self.config = config or SelfTestConfig()
        self.tracker = TestHistoryTracker()
        self._monitor_tasks: Set[asyncio.Task[None]] = set()

    def _get_eligible_drives(self, disks: List[DiskTelemetry]) -> List[DriveTestTarget]:
        """Filters virtual, RAM, and ignored drives from physical self-test planning."""
        targets = []
        for d in disks:
            if d.serial in self.config.ignore_drives or d.drive_type in ("RAM", "VIRTUAL"):
                continue

            targets.append(
                DriveTestTarget(
                    name=d.name,
                    device_path=d.device_path,
                    serial=d.serial,
                    model=d.model,
                    drive_type=d.drive_type,
                    interface_type=d.interface_type,
                    assigned_pool=d.pool,
                    capacity_bytes=d.capacity_bytes,
                    smart_short_duration_min=d.smart_short_duration_min,
                    smart_long_duration_min=d.smart_long_duration_min,
                    scheduled_long_test_day=d.scheduled_long_test_day,
                    scheduled_long_test_date=d.scheduled_long_test_date,
                )
            )

        if self.config.long_sort_order == "Serial":
            targets.sort(key=lambda x: x.serial)
        else:
            targets.sort(key=lambda x: x.name)

        return targets

    def plan_tests(
        self,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        target_date: Optional[datetime] = None,
        scrub_schedules: Optional[Dict[str, Dict[str, Any]]] = None,
        scrub_schedule_status: str = "not_applicable",
    ) -> DailyTestPlan:
        """Calculates today's test queue, applying ZFS interlocks and rotation logic."""
        now = target_date or datetime.now()
        dow = now.isoweekday()  # 1 = Mon ... 7 = Sun
        date_str = now.strftime("%Y-%m-%d")
        day_name = now.strftime("%A")

        plan = DailyTestPlan(date_str=date_str, day_name=day_name, day_of_week=dow)
        eligible_drives = self._get_eligible_drives(disks)

        if not eligible_drives:
            return plan

        pools_by_name = {pool.name: pool for pool in pools}

        # ---------------------------------------------------------
        # 1. PLAN LONG TESTS (Staggered Rotation)
        # ---------------------------------------------------------
        long_candidates: List[DriveTestTarget] = []
        if self.config.long_test_mode == 1:
            if dow in self.config.long_days_of_week:
                scheduled = [
                    target for target in eligible_drives
                    if target.scheduled_long_test_date == date_str
                ]
                if any(target.scheduled_long_test_date for target in eligible_drives):
                    long_candidates = scheduled
                else:
                    total = len(eligible_drives)
                    idx = self.tracker.get_rotation_index() % total
                    count = self.config.long_drives_per_day
                    for i in range(count):
                        long_candidates.append(eligible_drives[(idx + i) % total])

        elif self.config.long_test_mode == 2:
            if dow in self.config.long_days_of_week:
                long_candidates = list(eligible_drives)

        long_drives_for_today: List[DriveTestTarget] = []
        long_serials_selected = {target.serial for target in long_candidates}
        for target in long_candidates:
            pool = pools_by_name.get(target.assigned_pool or "")
            if target.assigned_pool and self.config.scrub_protection:
                if pool is None or not pool.scan_status_known:
                    plan.skipped_drives[target.serial] = (
                        f"Cannot verify active scrub state for pool '{target.assigned_pool}'."
                    )
                    continue
                if pool.is_scan_active and pool.scan_type.upper() == "SCRUB":
                    plan.skipped_drives[target.serial] = (
                        f"Pool '{target.assigned_pool}' is currently scrubbing."
                    )
                    continue
            if target.assigned_pool and self.config.resilver_protection:
                if pool is None or not pool.scan_status_known:
                    plan.skipped_drives[target.serial] = (
                        f"Cannot verify active resilver state for pool '{target.assigned_pool}'."
                    )
                    continue
                if pool.is_scan_active and pool.scan_type.upper() == "RESILVER":
                    plan.skipped_drives[target.serial] = (
                        f"Pool '{target.assigned_pool}' is currently resilvering."
                    )
                    continue
            if (
                target.assigned_pool
                and scrub_schedule_status == "unavailable"
                and self.config.scrub_protection
            ):
                plan.skipped_drives[target.serial] = (
                    f"Cannot verify the scheduled scrub window for pool '{target.assigned_pool}'."
                )
                continue
            schedule = (scrub_schedules or {}).get(target.assigned_pool or "")
            scrub_start = self._next_due_scrub_start(now, schedule, pool)
            if scrub_start is not None and self.config.scrub_protection:
                duration = self._estimated_long_duration_minutes(target)
                buffer_seconds = min(
                    8 * 60 * 60,
                    max(2 * 60 * 60, int(duration * 60 * 0.25)),
                )
                protected_end = now + timedelta(minutes=duration, seconds=buffer_seconds)
                if now <= scrub_start <= protected_end:
                    plan.skipped_drives[target.serial] = (
                        f"Long test would overlap the scheduled scrub for pool "
                        f"'{target.assigned_pool}' (including a {buffer_seconds // 3600}h safety buffer)."
                    )
                    continue
            long_drives_for_today.append(target)

        plan.long_test_drives = long_drives_for_today

        # ---------------------------------------------------------
        # 2. PLAN SHORT TESTS (All drives or subset)
        # ---------------------------------------------------------
        long_serials_today = long_serials_selected
        short_candidates: List[DriveTestTarget] = []

        if self.config.short_test_mode == 2:
            if dow in self.config.short_days_of_week:
                short_candidates = list(eligible_drives)
        elif self.config.short_test_mode == 1:
            if dow in self.config.short_days_of_week:
                short_candidates = list(eligible_drives)

        # De-duplicate: If a drive is getting a LONG test today, skip its SHORT test
        for target in short_candidates:
            if target.serial in long_serials_today:
                plan.skipped_drives[target.serial] = "Drive scheduled for Long test today; Short test skipped."
            else:
                plan.short_test_drives.append(target)

        return plan

    def assign_long_test_days(
        self,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        scrub_schedules: Optional[Dict[str, Dict[str, Any]]] = None,
        scrub_schedule_status: str = "not_applicable",
        start_time: Optional[datetime] = None,
    ) -> Dict[str, Optional[str]]:
        """Assigns each drive its next planned long-test weekday using the rotation queue."""
        for disk in disks:
            disk.scheduled_long_test_day = None
            disk.scheduled_long_test_date = None
        if self.config.long_test_mode != 1 or not self.config.long_days_of_week:
            assignments = {disk.serial: None for disk in disks}
            StateCacheManager.save_drive_schedule_metadata({
                serial: {
                    "scheduled_long_test_day": None,
                    "scheduled_long_test_date": None,
                }
                for serial in assignments
            })
            return assignments

        eligible = self._get_eligible_drives(disks)
        assignments: Dict[str, Optional[str]] = {target.serial: None for target in eligible}
        assignment_days: Dict[str, Optional[str]] = {target.serial: None for target in eligible}
        if not eligible:
            StateCacheManager.save_drive_schedule_metadata({
                disk.serial: {
                    "scheduled_long_test_day": None,
                    "scheduled_long_test_date": None,
                }
                for disk in disks
            })
            return assignments

        beginning = start_time or datetime.now()
        saved_index = self.tracker.get_rotation_index()
        simulated_index = saved_index
        future_pools = [
            pool.model_copy(update={"is_scan_active": False, "scan_status_known": True})
            for pool in pools
        ]
        horizon_days = max(370, len(eligible) * max(1, len(self.config.long_days_of_week)) * 2)

        try:
            for day_offset in range(horizon_days):
                candidate_date = beginning + timedelta(days=day_offset)
                if candidate_date.isoweekday() not in self.config.long_days_of_week:
                    continue
                self.tracker.data["rotation_index"] = simulated_index
                plan = self.plan_tests(
                    disks,
                    pools if day_offset == 0 else future_pools,
                    target_date=candidate_date,
                    scrub_schedules=scrub_schedules,
                    scrub_schedule_status=scrub_schedule_status,
                )
                assigned_count = 0
                for target in plan.long_test_drives:
                    if assignments.get(target.serial) is None:
                        assignments[target.serial] = candidate_date.strftime("%Y-%m-%d")
                        assignment_days[target.serial] = candidate_date.strftime("%A")
                        assigned_count += 1
                simulated_index += assigned_count
                if all(day is not None for day in assignments.values()):
                    break
                if not plan.long_test_drives and day_offset == 0:
                    continue
        finally:
            self.tracker.data["rotation_index"] = saved_index

        metadata_by_serial: Dict[str, Dict[str, Any]] = {}
        for disk in disks:
            scheduled_date = assignments.get(disk.serial)
            day = assignment_days.get(disk.serial)
            disk.scheduled_long_test_day = day
            disk.scheduled_long_test_date = scheduled_date
            metadata_by_serial[disk.serial] = {
                "scheduled_long_test_day": day,
                "scheduled_long_test_date": scheduled_date,
            }
        if metadata_by_serial:
            StateCacheManager.save_drive_schedule_metadata(metadata_by_serial)
        return assignments

    @staticmethod
    def _parse_weekday(value: Any) -> Optional[int]:
        if isinstance(value, int):
            return 7 if value == 0 else value if 1 <= value <= 7 else None
        if isinstance(value, str):
            lowered = value.strip().lower()
            weekdays = {
                "monday": 1, "mon": 1,
                "tuesday": 2, "tue": 2,
                "wednesday": 3, "wed": 3,
                "thursday": 4, "thu": 4,
                "friday": 5, "fri": 5,
                "saturday": 6, "sat": 6,
                "sunday": 7, "sun": 7,
            }
            if lowered in weekdays:
                return weekdays[lowered]
            if lowered.isdigit():
                return SelfTestCoordinator._parse_weekday(int(lowered))
        return None

    @classmethod
    def _next_due_scrub_start(
        cls,
        now: datetime,
        schedule: Optional[Dict[str, Any]],
        pool: Optional[PoolTelemetry],
    ) -> Optional[datetime]:
        if not schedule or not schedule.get("enabled", True):
            return None
        daily = schedule.get("day_of_week") == "*"
        day = None if daily else cls._parse_weekday(schedule.get("day_of_week"))
        try:
            hour = int(schedule["hour"])
            minute = int(schedule["minute"])
        except (KeyError, TypeError, ValueError):
            return None
        if (day is None and not daily) or not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return None

        threshold = schedule.get("threshold_days")
        try:
            threshold_days = int(threshold) if threshold is not None else 0
        except (TypeError, ValueError):
            threshold_days = 0

        # TrueNAS scrubs once the last one is threshold - 1 days old. 25.10 counts from
        # its start and newer releases from its end; the start never predicts late.
        min_age_seconds = max(0, threshold_days - 1) * 86400
        last_scrub_start: Optional[float] = None
        if pool is not None and pool.last_scrub_timestamp is not None:
            last_scrub_start = pool.last_scrub_timestamp - cls._scrub_duration_seconds(
                pool.last_scrub_duration
            )

        for day_offset in range(0, 370):
            candidate_date = (now + timedelta(days=day_offset)).date()
            if not daily and candidate_date.isoweekday() != day:
                continue
            candidate = datetime(
                candidate_date.year,
                candidate_date.month,
                candidate_date.day,
                hour,
                minute,
            )
            if candidate <= now:
                continue
            if (
                last_scrub_start is not None
                and (candidate.timestamp() - last_scrub_start) < min_age_seconds
            ):
                continue
            return candidate
        return None

    @staticmethod
    def _scrub_duration_seconds(duration: str) -> int:
        """Parses zpool's "[D days ]HH:MM:SS"; unknown formats count as zero."""
        match = re.fullmatch(r"(?:(\d+)\s+days?\s+)?(\d+):(\d+):(\d+)", duration.strip())
        if not match:
            return 0
        days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds

    @staticmethod
    def _estimated_long_duration_minutes(target: DriveTestTarget) -> int:
        if target.smart_long_duration_min and target.smart_long_duration_min > 0:
            return int(target.smart_long_duration_min)
        if target.drive_type.upper() in ("SSD", "NVME"):
            return 15
        if target.capacity_bytes > 0:
            return max(1, int((target.capacity_bytes / 1_000_000_000_000) * 115))
        return 115

    @staticmethod
    def _as_positive_minutes(value: Any) -> Optional[float]:
        if isinstance(value, str):
            try:
                value = float(value.strip())
            except ValueError:
                return None
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
        return None

    @classmethod
    def _parse_reported_duration(
        cls,
        data: Dict[str, Any],
        output: str,
        test_type: str,
    ) -> Optional[float]:
        self_test = data.get("ata_smart_data", {}).get("self_test", {})
        polling = self_test.get("polling_minutes", {}) if isinstance(self_test, dict) else {}
        keys = ("short",) if test_type == "short" else ("extended", "long")
        for key in keys:
            minutes = cls._as_positive_minutes(polling.get(key)) if isinstance(polling, dict) else None
            if minutes is not None:
                return minutes

        if test_type == "short":
            match = re.search(
                r"short.*?(?:\(\s*(\d+)\s*\)|(\d+))\s*minutes",
                output,
                re.IGNORECASE | re.DOTALL,
            )
            return float(match.group(1) or match.group(2)) if match else None

        match = re.search(
            r"(?:long|extended).*?duration\s*:\s*(\d+(?:\.\d+)?)\s*(seconds|minutes)",
            output,
            re.IGNORECASE | re.DOTALL,
        )
        if match:
            duration = float(match.group(1))
            return duration / 60 if match.group(2).lower().startswith("second") else duration
        match = re.search(
            r"(?:long|extended).*?(?:\(\s*(\d+)\s*\)|(\d+))\s*minutes",
            output,
            re.IGNORECASE | re.DOTALL,
        )
        return float(match.group(1) or match.group(2)) if match else None

    async def query_test_duration_metadata(self, target: DriveTestTarget) -> Dict[str, Any]:
        """Queries advertised SMART durations and supplies protocol-appropriate estimates."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl",
                "-j",
                "-c",
                target.device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")
            try:
                data = json.loads(output)
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
        except Exception as exc:
            logger.warning("Could not query SMART test durations for /dev/%s: %s", target.name, exc)
            data = {}
            output = ""

        is_nvme = target.drive_type.upper() == "NVME"
        short_minutes = (
            None
            if is_nvme
            else self._parse_reported_duration(data, output, "short")
        )
        short_source = "smartctl" if short_minutes is not None else "unreported"
        if short_minutes is None and (
            target.drive_type.upper() == "NVME"
            or target.interface_type.upper() in ("SAS", "SCSI", "NVME")
        ):
            short_minutes = 2.0
            short_source = "protocol_default"

        long_minutes = (
            None
            if is_nvme
            else self._parse_reported_duration(data, output, "long")
        )
        if long_minutes is not None:
            long_source = "smartctl"
        else:
            long_minutes = float(self._estimated_long_duration_minutes(target))
            long_source = (
                "estimated_tb"
                if target.drive_type.upper() == "HDD"
                else "estimated_protocol"
            )

        short_estimate = math.ceil(short_minutes) if short_minutes is not None else None
        long_estimate = math.ceil(long_minutes)
        metadata: Dict[str, Any] = {
            "smart_short_duration_min": short_estimate,
            "smart_short_duration_source": short_source,
            "smart_long_duration_min": long_estimate,
            "smart_duration_source": long_source,
        }
        target.smart_short_duration_min = short_estimate
        target.smart_long_duration_min = long_estimate
        return metadata

    async def refresh_drive_duration_metadata(
        self,
        disks: List[DiskTelemetry],
    ) -> Dict[str, Dict[str, Any]]:
        """Refreshes duration metadata by serial and persists it in the telemetry cache."""
        targets = self._get_eligible_drives(disks)
        metadata_by_serial: Dict[str, Dict[str, Any]] = {}
        disks_by_serial = {disk.serial: disk for disk in disks}
        for target in targets:
            metadata = await self.query_test_duration_metadata(target)
            metadata_by_serial[target.serial] = metadata
            disk = disks_by_serial.get(target.serial)
            if disk is not None:
                for key, value in metadata.items():
                    setattr(disk, key, value)
        if metadata_by_serial:
            StateCacheManager.save_drive_schedule_metadata(metadata_by_serial)
        return metadata_by_serial

    async def get_short_test_time_estimates(
        self,
        disks: List[DiskTelemetry],
        persist: bool = False,
    ) -> Dict[str, int]:
        """Queries each eligible drive for its short-test duration in seconds."""
        estimates: Dict[str, int] = {}
        disks_by_serial = {disk.serial: disk for disk in disks}
        metadata_by_serial: Dict[str, Dict[str, Any]] = {}
        for target in self._get_eligible_drives(disks):
            metadata = await self.query_test_duration_metadata(target)
            metadata_by_serial[target.serial] = metadata
            disk = disks_by_serial.get(target.serial)
            if disk is not None:
                for key, value in metadata.items():
                    setattr(disk, key, value)
            minutes = metadata.get("smart_short_duration_min")
            if minutes is not None:
                estimates[target.name] = max(1, int(float(minutes) * 60))

        if persist and metadata_by_serial:
            StateCacheManager.save_drive_schedule_metadata(metadata_by_serial)
        return estimates

    async def get_suggested_short_test_wait(
        self,
        disks: List[DiskTelemetry],
        margin_seconds: int = 60,
        persist: bool = False,
    ) -> Optional[int]:
        """Returns a conservative fleet wait using measured runtimes when available."""
        estimates = await self.get_short_test_time_estimates(disks, persist=persist)
        if not estimates:
            return None
        estimates_by_name = {disk.name: disk for disk in disks}
        recommended = []
        for name, nominal_seconds in estimates.items():
            disk = estimates_by_name[name]
            history = StateCacheManager.get_short_test_duration_history(disk.serial)
            if len(history) >= 5:
                average = sum(history[-10:]) / len(history[-10:])
                expected = max(float(nominal_seconds), average)
                margin = max(5, int(expected * 0.2))
            else:
                expected = float(nominal_seconds)
                margin = max(0, margin_seconds)
            wait = int(expected + margin)
            if disk.interface_type.upper() in ("SAS", "SCSI"):
                wait = max(150, wait)
            recommended.append(wait)
        return max(recommended)

    async def execute_plan(
        self,
        plan: DailyTestPlan,
        dry_run: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
        on_long_failure: Optional[Callable[[TestResult], Awaitable[None]]] = None,
    ) -> List[TestResult]:
        """Starts planned tests together, waits for shorts, and monitors long tests in background."""
        results: List[TestResult] = []

        def log(msg: str):
            logger.info(msg)
            if log_callback:
                log_callback(msg)

        log("============================================================")
        log(f"[*] Native S.M.A.R.T. Test Coordinator - {plan.date_str} ({plan.day_name})")
        log(f"[*] Total Drives: {len(plan.short_test_drives) + len(plan.long_test_drives)}")
        log("============================================================")
        for serial, reason in plan.skipped_drives.items():
            log(f"[!] Skipped {serial}: {reason}")

        scheduled = [
            (target, "short") for target in plan.short_test_drives
        ] + [
            (target, "long") for target in plan.long_test_drives
        ]

        if dry_run:
            for target, test_type in scheduled:
                results.append(TestResult(
                    device=target.name,
                    serial=target.serial,
                    model=target.model,
                    test_type=test_type,
                    status="SIMULATED",
                    message=f"Dry-run: {test_type} test not started",
                ))
            log("[SIMULATE] Test dispatch skipped; no hardware commands were issued.")
            return results

        start_results = await asyncio.gather(*(
            self._start_test(target, test_type)
            for target, test_type in scheduled
        ))
        results.extend(start_results)

        short_monitors: List[asyncio.Task[None]] = []
        started_long_count = 0
        for (target, scheduled_type), result in zip(scheduled, start_results):
            if result.status not in ("IN_PROGRESS", "ALREADY_RUNNING"):
                log(f"  /dev/{result.device}: {result.message}")
                continue

            monitor = asyncio.create_task(
                self._monitor_test(target, result, on_long_failure if result.test_type == "long" else None, log)
            )
            self._monitor_tasks.add(monitor)
            monitor.add_done_callback(self._monitor_tasks.discard)
            if result.test_type == "short":
                short_monitors.append(monitor)
            elif scheduled_type == "long" and result.status == "IN_PROGRESS":
                started_long_count += 1

        if self.config.long_test_mode == 1 and started_long_count:
            self.tracker.set_rotation_index(
                self.tracker.get_rotation_index() + started_long_count
            )

        if short_monitors:
            wait_seconds = max(0, self.config.short_completion_delay_seconds)
            log(f"[*] Waiting up to {wait_seconds}s for short self-tests to finish...")
            _, pending = await asyncio.wait(short_monitors, timeout=wait_seconds)
            if pending:
                log(f"[!] {len(pending)} short test(s) are still running; report will mark them in progress.")
            else:
                log("[✓] All monitored short tests reached a terminal state.")

        log("============================================================")
        log("[✓] Short-test wait finished; long tests continue in background.")
        log("============================================================")
        return results

    async def _start_test(self, target: DriveTestTarget, test_type: str) -> TestResult:
        """Starts the protocol-appropriate self-test and snapshots prior test-log state."""
        try:
            baseline = await self._read_test_state(target, test_type)
        except Exception as e:
            logger.warning("Could not read the previous self-test log for /dev/%s: %s", target.name, e)
            baseline = ("UNVERIFIED", str(e), None, "")
        if baseline[0] == "IN_PROGRESS" and not baseline[1].startswith("Waiting for a new"):
            active_test_type = self._infer_test_type(baseline[1])
            if active_test_type is None:
                return TestResult(
                    device=target.name,
                    serial=target.serial,
                    model=target.model,
                    test_type=test_type,
                    status="UNVERIFIED",
                    message=(
                        "A self-test is already in progress, but its type could not be determined. "
                        f"The requested {test_type} test was not started."
                    ),
                    progress_percent=baseline[2],
                    baseline_signature=baseline[3],
                )
            message = baseline[1]
            if active_test_type != test_type:
                message = (
                    f"Existing {active_test_type} self-test is in progress; requested {test_type} "
                    f"test was not started. {baseline[1]}"
                )
            return TestResult(
                device=target.name,
                serial=target.serial,
                model=target.model,
                test_type=active_test_type,
                status="ALREADY_RUNNING",
                message=message,
                progress_percent=baseline[2],
                baseline_signature=baseline[3],
            )

        command = (
            ["nvme", "device-self-test", target.device_path, "-s", "1" if test_type == "short" else "2"]
            if target.drive_type == "NVME"
            else ["smartctl", "-t", test_type, target.device_path]
        )
        try:
            started_at = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT
            )
            stdout, _ = await proc.communicate()
            out_text = stdout.decode("utf-8", errors="replace")
            out_lower = out_text.lower()

            is_active_test = any(phrase in out_lower for phrase in [
                "without aborting current test",
                "already in test",
                "self-test in progress",
                "routine in progress",
                "can't start self-test",
            ])

            if is_active_test:
                return TestResult(
                    device=target.name,
                    serial=target.serial,
                    model=target.model,
                    test_type=test_type,
                    status="ALREADY_RUNNING",
                    message="Drive already has a self-test in progress; this plan did not start another.",
                )

            accepted_start = proc.returncode == 0 or any(
                phrase in out_lower
                for phrase in ("testing has begun", "test has begun", "started")
            )

            if accepted_start:
                return TestResult(
                    device=target.name,
                    serial=target.serial,
                    model=target.model,
                    test_type=test_type,
                    status="IN_PROGRESS",
                    message=f"Started {test_type} test; awaiting the drive's result.",
                    baseline_signature=baseline[3],
                    started_at_monotonic=started_at,
                )

            meaningful_lines = [
                line.strip() for line in out_text.splitlines()
                if line.strip() and not line.startswith(("smartctl", "Copyright", "==="))
            ]
            err_msg = " | ".join(meaningful_lines[:2]) if meaningful_lines else out_text.strip()[:100]
            return TestResult(
                device=target.name,
                serial=target.serial,
                model=target.model,
                test_type=test_type,
                status="FAILED_TO_START",
                message=f"Exit code {proc.returncode}: {err_msg or 'Test start command failed.'}",
            )

        except Exception as e:
            return TestResult(
                device=target.name,
                serial=target.serial,
                model=target.model,
                test_type=test_type,
                status="FAILED_TO_START",
                message=str(e),
            )

    @staticmethod
    def _infer_test_type(message: str) -> Optional[str]:
        lowered = message.lower()
        if re.search(r"\bshort\b", lowered):
            return "short"
        if re.search(r"\b(?:extended|long)\b", lowered):
            return "long"
        return None

    @staticmethod
    def _strings_in_json(value: Any) -> List[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [
                text
                for child in value.values()
                for text in SelfTestCoordinator._strings_in_json(child)
            ]
        if isinstance(value, list):
            return [
                text
                for child in value
                for text in SelfTestCoordinator._strings_in_json(child)
            ]
        return []

    def _parse_scsi_self_test_json(
        self,
        data: Dict[str, Any],
        test_type: str,
    ) -> Optional[Tuple[str, str, Optional[float], str]]:
        entries = {
            key: value
            for key, value in data.items()
            if re.fullmatch(r"scsi_self_test_\d+", key) and isinstance(value, dict)
        }
        if not entries:
            return None
        latest_key = min(entries, key=lambda key: int(key.rsplit("_", 1)[1]))
        latest = entries[latest_key]
        signature = json.dumps(entries, sort_keys=True)
        result = latest.get("result")
        if not isinstance(result, dict):
            return "UNVERIFIED", "SCSI self-test log entry has no result object.", None, signature
        raw_result_code = result.get("value")
        if raw_result_code is None:
            return "UNVERIFIED", "SCSI self-test result code is missing.", None, signature
        try:
            result_code = int(raw_result_code)
        except (TypeError, ValueError):
            result_code = -1

        description = " ".join(self._strings_in_json(latest))
        active_type = self._infer_test_type(description)
        status_message = str(result.get("string") or description or f"SCSI result code {result_code}")
        if active_type:
            status_message = f"{active_type.title()} SCSI self-test: {status_message}"

        progress: Optional[float] = None
        for key in ("remaining_percent", "percent_remaining", "progress_percent"):
            raw_progress = latest.get(key, result.get(key))
            if isinstance(raw_progress, (int, float)):
                progress = max(0.0, min(100.0, 100.0 - float(raw_progress)))
                break

        if result_code == 15:
            if active_type is None:
                status_message = f"SCSI self-test in progress; type not identified. {status_message}"
            return "IN_PROGRESS", status_message, progress, signature

        if active_type is None or active_type != test_type:
            reported = active_type or "unidentified"
            return (
                "IN_PROGRESS",
                f"Waiting for a new {test_type} SCSI self-test result; latest logged test was {reported}.",
                None,
                signature,
            )
        if result_code == 0:
            return "PASSED", status_message, 100.0, signature
        if result_code in (1, 2):
            return "ABORTED", status_message, 100.0, signature
        if result_code > 0:
            return "FAILED", status_message, 100.0, signature
        return "UNVERIFIED", status_message, None, signature

    async def _monitor_test(
        self,
        target: DriveTestTarget,
        result: TestResult,
        on_failure: Optional[Callable[[TestResult], Awaitable[None]]],
        log: Callable[[str], None],
    ) -> None:
        """Polls the drive's native self-test log until completion or status is unverifiable."""
        poll_seconds = 5 if result.test_type == "short" else 15
        consecutive_errors = 0
        loop = asyncio.get_running_loop()
        short_deadline = (
            loop.time() + max(50, self.config.short_completion_delay_seconds + 60)
            if result.test_type == "short"
            else None
        )

        while result.status in ("IN_PROGRESS", "ALREADY_RUNNING"):
            await asyncio.sleep(poll_seconds)
            try:
                state, message, progress, signature = await self._read_test_state(target, result.test_type)
                consecutive_errors = 0

                if state == "IN_PROGRESS":
                    result.message = message
                    result.progress_percent = progress
                    keep_monitoring = True
                elif state in ("PASSED", "FAILED", "ABORTED") and (
                    not signature or signature == result.baseline_signature
                ):
                    result.message = (
                        "Waiting for a new self-test result; the previous drive-log entry is unchanged."
                    )
                    result.progress_percent = None
                    keep_monitoring = True
                else:
                    keep_monitoring = False

                if keep_monitoring:
                    if short_deadline is not None and loop.time() >= short_deadline:
                        result.status = "UNVERIFIED"
                        result.message = (
                            "No new self-test result was published within the monitoring period."
                        )
                        result.progress_percent = None
                        self.tracker.record_test(target.serial, result.test_type, result.status)
                        log(f"  /dev/{target.name}: test result could not be verified; no failure email sent.")
                        return
                    continue

                result.status = state
                result.message = message
                result.progress_percent = progress
                self.tracker.record_test(target.serial, result.test_type, state)
                log(f"  /dev/{target.name}: {result.test_type} self-test {state.lower()} — {message}")

                if (
                    result.test_type == "short"
                    and state == "PASSED"
                    and result.started_at_monotonic is not None
                ):
                    elapsed = time.monotonic() - result.started_at_monotonic
                    if not StateCacheManager.record_short_test_duration(target.serial, elapsed):
                        logger.warning(
                            "Could not persist the verified short-test runtime for /dev/%s.",
                            target.name,
                        )

                if result.test_type == "long" and state == "FAILED" and on_failure:
                    try:
                        await on_failure(result)
                    except Exception:
                        logger.exception("Long self-test failure notification callback failed.")
                return
            except Exception as e:
                consecutive_errors += 1
                logger.warning(
                    "Could not read %s self-test status for /dev/%s (%s/%s): %s",
                    result.test_type,
                    target.name,
                    consecutive_errors,
                    5,
                    e,
                )
                if consecutive_errors >= 5:
                    result.status = "UNVERIFIED"
                    result.message = "Could not verify the test result after repeated status-query errors."
                    result.progress_percent = None
                    self.tracker.record_test(target.serial, result.test_type, result.status)
                    log(f"  /dev/{target.name}: test status could not be verified; no failure email sent.")
                    return

    async def _read_test_state(
        self,
        target: DriveTestTarget,
        test_type: str,
    ) -> Tuple[str, str, Optional[float], str]:
        if target.drive_type == "NVME":
            proc = await asyncio.create_subprocess_exec(
                "nvme", "self-test-log", target.device_path, "-o", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(stderr.decode("utf-8", errors="replace").strip() or "nvme self-test log query failed")
            data: Dict[str, Any] = json.loads(stdout.decode("utf-8", errors="replace"))
            operation = int(
                data.get("Current Device Self-Test Operation", data.get("current_operation", 0)) or 0
            )
            completion = data.get(
                "Current Device Self-Test Completion",
                data.get("current_completion"),
            )
            results = data.get("List of Valid Reports", data.get("result", []))
            latest = next(
                (
                    entry for entry in results
                    if isinstance(entry, dict)
                    and ("Self test code" in entry or "self_test_code" in entry)
                ),
                {},
            ) if isinstance(results, list) else {}
            signature = json.dumps(results, sort_keys=True) if latest else ""
            if operation:
                progress = float(completion) if isinstance(completion, (int, float)) else None
                progress_text = f"{progress:.0f}% complete" if progress is not None else "progress unavailable"
                active_test_type = {1: "short", 2: "long"}.get(operation)
                type_text = f"{active_test_type} " if active_test_type else ""
                return (
                    "IN_PROGRESS",
                    f"NVMe {type_text}self-test in progress ({progress_text}).",
                    progress,
                    signature,
                )
            if not latest:
                return "IN_PROGRESS", f"Waiting for a new NVMe {test_type} self-test result.", None, signature
            recorded_test_code = latest.get("Self test code", latest.get("self_test_code"))
            expected_test_code = 1 if test_type == "short" else 2
            if recorded_test_code is not None and int(recorded_test_code) != expected_test_code:
                return (
                    "IN_PROGRESS",
                    f"Waiting for a new NVMe {test_type} self-test result.",
                    None,
                    signature,
                )
            raw_result = latest.get(
                "Self test result",
                latest.get("self_test_result", latest.get("result", -1)),
            )
            try:
                result_code = int(raw_result)
            except (TypeError, ValueError):
                result_code = -1
            message = str(
                latest.get(
                    "Self test result string",
                    latest.get(
                        "self_test_result_string",
                        latest.get("result_string", f"NVMe result code {result_code}"),
                    ),
                )
            )
            lowered_message = message.lower()
            if result_code == 0:
                return "PASSED", message, 100.0, signature
            if result_code in (1, 2, 3, 4, 8, 9):
                return "ABORTED", message, 100.0, signature
            if result_code in (5, 6, 7) or any(term in lowered_message for term in ("failed", "failure", "error")):
                return "FAILED", message, 100.0, signature
            return "UNVERIFIED", message, 100.0, signature

        data: Dict[str, Any] = {}
        status_text = ""
        status_progress: Optional[float] = None
        if target.interface_type.upper() not in ("SAS", "SCSI"):
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-j", "-c", target.device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            try:
                data = json.loads(stdout.decode("utf-8", errors="replace"))
            except ValueError:
                data = {}

            self_test = data.get("ata_smart_data", {}).get("self_test", {}) if isinstance(data, dict) else {}
            status_data = self_test.get("status", {}) if isinstance(self_test, dict) else {}
            status_text = str(status_data.get("string", "")) if isinstance(status_data, dict) else ""
            remaining = status_data.get("remaining_percent") if isinstance(status_data, dict) else None
            progress_match = re.search(r"(\d+)%\s*(?:of test )?remaining", status_text, re.IGNORECASE)
            if "in progress" in status_text.lower() or "remaining" in status_text.lower():
                remaining_percent = (
                    float(remaining)
                    if isinstance(remaining, (int, float))
                    else float(progress_match.group(1)) if progress_match else None
                )
                if remaining_percent is not None:
                    status_progress = max(0.0, min(100.0, 100.0 - remaining_percent))

        is_scsi = target.interface_type.upper() in ("SAS", "SCSI")
        log_command = ["smartctl", "-l", "selftest"]
        if is_scsi:
            log_command.append("-j")
        log_command.append(target.device_path)
        log_proc = await asyncio.create_subprocess_exec(
            *log_command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log_stdout, _ = await log_proc.communicate()
        log_output = log_stdout.decode("utf-8", errors="replace")
        if is_scsi:
            try:
                scsi_data = json.loads(log_output)
            except ValueError:
                scsi_data = {}
            if isinstance(scsi_data, dict):
                scsi_result = self._parse_scsi_self_test_json(scsi_data, test_type)
                if scsi_result is not None:
                    return scsi_result
        if status_progress is None:
            scsi_progress = re.search(
                r"(\d+)%\s+of test remaining",
                log_output,
                re.IGNORECASE,
            )
            if scsi_progress:
                status_progress = max(0.0, 100.0 - float(scsi_progress.group(1)))
        entries = [
            line.strip() for line in log_output.splitlines()
            if re.search(r"^\s*#\s*\d+\b", line)
        ]
        latest_entry = entries[0] if entries else ""
        signature = "\n".join(entries)
        if latest_entry:
            lowered = latest_entry.lower()
            if "remaining" in lowered or "in progress" in lowered:
                match = re.search(r"(\d+)%\s*(?:of test )?remaining", latest_entry, re.IGNORECASE)
                if not match:
                    match = re.search(r"in progress\s+(\d+)%", latest_entry, re.IGNORECASE)
                progress = max(0.0, 100.0 - float(match.group(1))) if match else status_progress
                return "IN_PROGRESS", latest_entry, progress, signature

            if status_text and (
                "in progress" in status_text.lower() or "remaining" in status_text.lower()
            ):
                return "IN_PROGRESS", status_text, status_progress, signature

            latest_type = self._infer_test_type(latest_entry)
            if latest_type and latest_type != test_type:
                return (
                    "IN_PROGRESS",
                    f"Waiting for a new {test_type} self-test result; latest logged test was {latest_type}.",
                    None,
                    signature,
                )
            if "without error" in lowered or "no error" in lowered:
                return "PASSED", latest_entry, 100.0, signature
            if any(word in lowered for word in ("failure", "failed", "error", "fatal")):
                return "FAILED", latest_entry, 100.0, signature
            if "aborted" in lowered or "interrupted" in lowered:
                return "ABORTED", latest_entry, 100.0, signature

        lowered_status = status_text.lower()
        if "in progress" in lowered_status or "remaining" in lowered_status:
            return "IN_PROGRESS", status_text, status_progress, signature
        if "completed without error" in lowered_status:
            return "PASSED", status_text, 100.0, signature
        if any(word in lowered_status for word in ("read failure", "electrical failure", "failed", "fatal error")):
            return "FAILED", status_text, 100.0, signature
        if "aborted" in lowered_status or "interrupted" in lowered_status:
            return "ABORTED", status_text, 100.0, signature
        return "IN_PROGRESS", status_text or "Waiting for a new self-test result.", None, signature

    def get_forecast(
        self,
        disks: List[DiskTelemetry],
        days: int = 14,
        pools: Optional[List[PoolTelemetry]] = None,
        scrub_schedules: Optional[Dict[str, Dict[str, Any]]] = None,
        scrub_schedule_status: str = "not_applicable",
    ) -> List[DailyTestPlan]:
        """Simulates and forecasts test schedules for the next N days."""
        forecast: List[DailyTestPlan] = []
        start_date = datetime.now()
        saved_index = self.tracker.get_rotation_index()
        simulated_index = saved_index
        forecast_disks = [
            disk.model_copy(update={
                "scheduled_long_test_day": None,
                "scheduled_long_test_date": None,
            })
            for disk in disks
        ]
        current_pools = pools or []
        future_pools = [
            pool.model_copy(update={"is_scan_active": False, "scan_status_known": True})
            for pool in current_pools
        ]

        for i in range(days):
            sim_date = start_date + timedelta(days=i)
            self.tracker.data["rotation_index"] = simulated_index
            plan = self.plan_tests(
                forecast_disks,
                current_pools if i == 0 else future_pools,
                target_date=sim_date,
                scrub_schedules=scrub_schedules,
                scrub_schedule_status=scrub_schedule_status,
            )
            forecast.append(plan)

            if plan.long_test_drives and self.config.long_test_mode == 1:
                simulated_index += len(plan.long_test_drives)

        self.tracker.data["rotation_index"] = saved_index
        return forecast
