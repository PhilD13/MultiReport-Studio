import re
import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Callable, Awaitable, Set, Tuple, Any

from src.core.selftest.models import (
    SelfTestConfig,
    DriveTestTarget,
    DailyTestPlan,
    TestResult,
)
from src.core.selftest.tracker import TestHistoryTracker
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
                    assigned_pool=d.pool,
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

        pool_scrubbing_or_resilvering = set()
        for p in pools:
            if "SCRUB" in p.health or "RESILVER" in p.health:
                pool_scrubbing_or_resilvering.add(p.name)

        # ---------------------------------------------------------
        # 1. PLAN LONG TESTS (Staggered Rotation)
        # ---------------------------------------------------------
        long_candidates: List[DriveTestTarget] = []
        if self.config.long_test_mode == 1:
            if dow in self.config.long_days_of_week:
                total = len(eligible_drives)
                idx = self.tracker.get_rotation_index() % total
                count = self.config.long_drives_per_day

                for i in range(count):
                    long_candidates.append(eligible_drives[(idx + i) % total])

        elif self.config.long_test_mode == 2:
            if dow in self.config.long_days_of_week:
                long_candidates = list(eligible_drives)

        long_drives_for_today: List[DriveTestTarget] = []
        for target in long_candidates:
            if target.assigned_pool in pool_scrubbing_or_resilvering:
                plan.skipped_drives[target.serial] = f"Pool '{target.assigned_pool}' is currently scrubbing/resilvering."
            else:
                long_drives_for_today.append(target)

        plan.long_test_drives = long_drives_for_today

        # ---------------------------------------------------------
        # 2. PLAN SHORT TESTS (All drives or subset)
        # ---------------------------------------------------------
        long_serials_today = {d.serial for d in long_drives_for_today}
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

    async def get_short_test_time_estimates(
        self,
        disks: List[DiskTelemetry],
    ) -> Dict[str, int]:
        """Queries each eligible drive for its advertised short-test duration in seconds."""
        estimates: Dict[str, int] = {}
        targets_by_name = {target.name: target for target in self._get_eligible_drives(disks)}

        for name, target in targets_by_name.items():
            if target.drive_type == "NVME":
                logger.info(
                    "No standard NVMe short-test duration is available for /dev/%s; "
                    "the controller reports extended-test time only.",
                    name,
                )
                continue
            try:
                proc = await asyncio.create_subprocess_exec(
                    "smartctl", "-j", "-c", target.device_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                stdout, _ = await proc.communicate()
                output = stdout.decode("utf-8", errors="replace")
                try:
                    data = json.loads(output)
                except ValueError:
                    data = {}

                minutes = (
                    data.get("ata_smart_data", {})
                    .get("capabilities", {})
                    .get("short_test_polling_minutes")
                ) if isinstance(data, dict) else None
                if isinstance(minutes, str):
                    try:
                        minutes = float(minutes)
                    except ValueError:
                        minutes = None
                if isinstance(minutes, (int, float)) and minutes > 0:
                    estimates[name] = int(minutes * 60)
                    continue

                match = re.search(
                    r"short.*?(?:\(\s*(\d+)\s*\)|(\d+))\s*minutes",
                    output,
                    re.IGNORECASE,
                )
                if match:
                    estimates[name] = int(match.group(1) or match.group(2)) * 60
                else:
                    logger.info("Drive /dev/%s did not advertise a short-test duration.", name)
            except Exception as e:
                logger.warning("Could not estimate short-test time for /dev/%s: %s", name, e)

        return estimates

    async def get_suggested_short_test_wait(
        self,
        disks: List[DiskTelemetry],
        margin_seconds: int = 133,
    ) -> Optional[int]:
        """Returns the longest reported short-test duration plus a safety margin."""
        estimates = await self.get_short_test_time_estimates(disks)
        if not estimates:
            return None
        return max(estimates.values()) + max(0, margin_seconds)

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
        for (target, _), result in zip(scheduled, start_results):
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
            elif result.status == "IN_PROGRESS":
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
            return TestResult(
                device=target.name,
                serial=target.serial,
                model=target.model,
                test_type=test_type,
                status="ALREADY_RUNNING",
                message=baseline[1],
                progress_percent=baseline[2],
                baseline_signature=baseline[3],
            )

        command = (
            ["nvme", "device-self-test", target.device_path, "-s", "1" if test_type == "short" else "2"]
            if target.drive_type == "NVME"
            else ["smartctl", "-t", test_type, target.device_path]
        )
        try:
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

            if proc.returncode == 0 or "testing has begun" in out_lower or "started" in out_lower:
                return TestResult(
                    device=target.name,
                    serial=target.serial,
                    model=target.model,
                    test_type=test_type,
                    status="IN_PROGRESS",
                    message=f"Started {test_type} test; awaiting the drive's result.",
                    baseline_signature=baseline[3],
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
                return "IN_PROGRESS", f"NVMe self-test in progress ({progress_text}).", progress, signature
            if not latest:
                return "IN_PROGRESS", f"Waiting for a new NVMe {test_type} self-test result.", None, signature
            recorded_test_code = latest.get("Self test code", latest.get("self_test_code"))
            expected_test_code = 1 if test_type == "short" else 2
            if recorded_test_code is not None and int(recorded_test_code) != expected_test_code:
                return "IN_PROGRESS", f"Waiting for the NVMe {test_type} self-test result.", None, signature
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

        proc = await asyncio.create_subprocess_exec(
            "smartctl", "-j", "-c", target.device_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        data: Dict[str, Any] = {}
        try:
            data = json.loads(stdout.decode("utf-8", errors="replace"))
        except ValueError:
            pass

        self_test = data.get("ata_smart_data", {}).get("self_test", {}) if isinstance(data, dict) else {}
        status_data = self_test.get("status", {}) if isinstance(self_test, dict) else {}
        status_text = str(status_data.get("string", "")) if isinstance(status_data, dict) else ""
        remaining = status_data.get("remaining_percent") if isinstance(status_data, dict) else None
        progress_match = re.search(r"(\d+)%\s*(?:of test )?remaining", status_text, re.IGNORECASE)
        if "in progress" in status_text.lower() or "remaining" in status_text.lower():
            remaining_percent = (
                float(remaining)
                if isinstance(remaining, (int, float))
                else float(progress_match.group(1)) if progress_match else 0.0
            )
            progress = max(0.0, 100.0 - remaining_percent)
            return "IN_PROGRESS", status_text or "Self-test is in progress.", progress, ""

        log_proc = await asyncio.create_subprocess_exec(
            "smartctl", "-l", "selftest", target.device_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log_stdout, _ = await log_proc.communicate()
        entries = [
            line.strip() for line in log_stdout.decode("utf-8", errors="replace").splitlines()
            if re.search(r"^\s*#\s*\d+\b", line)
        ]
        latest_entry = entries[0] if entries else ""
        signature = "\n".join(entries)
        if latest_entry:
            lowered = latest_entry.lower()
            if "remaining" in lowered or "in progress" in lowered:
                match = re.search(r"(\d+)%\s*(?:of test )?remaining", latest_entry, re.IGNORECASE)
                progress = max(0.0, 100.0 - float(match.group(1))) if match else None
                return "IN_PROGRESS", latest_entry, progress, signature
            if "without error" in lowered or "no error" in lowered:
                return "PASSED", latest_entry, 100.0, signature
            if any(word in lowered for word in ("failure", "failed", "error", "fatal")):
                return "FAILED", latest_entry, 100.0, signature
            if "aborted" in lowered or "interrupted" in lowered:
                return "ABORTED", latest_entry, 100.0, signature

        lowered_status = status_text.lower()
        if "completed without error" in lowered_status:
            return "PASSED", status_text, 100.0, latest_entry
        if any(word in lowered_status for word in ("read failure", "electrical failure", "failed", "fatal error")):
            return "FAILED", status_text, 100.0, latest_entry
        if "aborted" in lowered_status or "interrupted" in lowered_status:
            return "ABORTED", status_text, 100.0, signature
        return "IN_PROGRESS", status_text or "Waiting for a new self-test result.", None, signature

    def get_forecast(self, disks: List[DiskTelemetry], days: int = 14) -> List[DailyTestPlan]:
        """Simulates and forecasts test schedules for the next N days."""
        forecast: List[DailyTestPlan] = []
        start_date = datetime.now()
        saved_index = self.tracker.get_rotation_index()

        simulated_index = saved_index

        for i in range(days):
            sim_date = start_date + timedelta(days=i)
            self.tracker.data["rotation_index"] = simulated_index
            plan = self.plan_tests(disks, pools=[], target_date=sim_date)
            forecast.append(plan)

            if plan.long_test_drives and self.config.long_test_mode == 1:
                simulated_index += len(plan.long_test_drives)

        self.tracker.data["rotation_index"] = saved_index
        return forecast
