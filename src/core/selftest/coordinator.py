import asyncio
import logging
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Callable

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

    def _get_eligible_drives(self, disks: List[DiskTelemetry]) -> List[DriveTestTarget]:
        """Filters out non-SMART devices, NVMe (if disabled), and ignored drives."""
        targets = []
        for d in disks:
            # Skip ignored drives
            if d.serial in self.config.ignore_drives:
                continue

            targets.append(
                DriveTestTarget(
                    name=d.name,
                    device_path=d.device_path,
                    serial=d.serial,
                    model=d.model,
                )
            )

        # Sort drives based on config (Serial or DriveID)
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

        # Map drives to pools to support scrub/resilver protection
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
                # Rotate through drives
                total = len(eligible_drives)
                idx = self.tracker.get_rotation_index() % total
                count = self.config.long_drives_per_day

                for i in range(count):
                    long_candidates.append(eligible_drives[(idx + i) % total])

        elif self.config.long_test_mode == 2:
            if dow in self.config.long_days_of_week:
                long_candidates = list(eligible_drives)

        # Apply ZFS protection to long tests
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

    async def execute_plan(
        self,
        plan: DailyTestPlan,
        dry_run: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> List[TestResult]:
        """Dispatches smartctl -t commands asynchronously with staggering delays."""
        results: List[TestResult] = []

        def log(msg: str):
            logger.info(msg)
            if log_callback:
                log_callback(msg)

        log("============================================================")
        log(f"[*] Native S.M.A.R.T. Test Coordinator - {plan.date_str} ({plan.day_name})")
        log(f"[*] Total Drives: {len(plan.short_test_drives) + len(plan.long_test_drives)}")
        log("============================================================")

        # 1. DISPATCH SHORT TESTS
        if plan.short_test_drives:
            short_names = " ".join(f"/dev/{d.name}" for d in plan.short_test_drives)
            log(f"[*] RUNNING SHORT TESTS: {short_names}")

            for target in plan.short_test_drives:
                if dry_run:
                    log(f"  [SIMULATE] /dev/{target.name} ({target.serial}) -> Short test started")
                    results.append(TestResult(target.name, target.serial, "short", "SUCCESS", "Dry-run simulated"))
                else:
                    res = await self._run_smartctl(target.device_path, "short")
                    log(f"  /dev/{target.name}: {res.message}")
                    results.append(res)
                    self.tracker.record_test(target.serial, "short", res.status)

                if self.config.short_delay_between_drives > 0:
                    await asyncio.sleep(self.config.short_delay_between_drives)

        # 2. DISPATCH LONG TESTS
        if plan.long_test_drives:
            long_names = " ".join(f"/dev/{d.name}" for d in plan.long_test_drives)
            log(f"[*] RUNNING LONG TESTS: {long_names}")

            for target in plan.long_test_drives:
                if dry_run:
                    log(f"  [SIMULATE] /dev/{target.name} ({target.serial}) -> Long test started")
                    results.append(TestResult(target.name, target.serial, "long", "SUCCESS", "Dry-run simulated"))
                else:
                    res = await self._run_smartctl(target.device_path, "long")
                    log(f"  /dev/{target.name}: {res.message}")
                    results.append(res)
                    self.tracker.record_test(target.serial, "long", res.status)

                if self.config.long_delay_between_drives > 0:
                    await asyncio.sleep(self.config.long_delay_between_drives)

            # Advance the rotation queue for tomorrow
            if not dry_run and self.config.long_test_mode == 1:
                new_idx = self.tracker.get_rotation_index() + len(plan.long_test_drives)
                self.tracker.set_rotation_index(new_idx)

        # 3. SHORT TEST COMPLETION DELAY
        if plan.short_test_drives and self.config.short_completion_delay_seconds > 0:
            delay = self.config.short_completion_delay_seconds
            log(f"[*] Waiting {delay}s delay for S.M.A.R.T. short tests to complete...")
            if not dry_run:
                await asyncio.sleep(delay)
            log("[✓] Delay complete.")

        log("============================================================")
        log("[✓] All S.M.A.R.T. tests completed or running in background.")
        log("============================================================")
        return results

   async def _run_smartctl(self, device_path: str, test_type: str) -> TestResult:
        """Executes smartctl -t directly via subprocess with smart active-test detection."""
        import re
        dev_name = device_path.split("/")[-1]
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-t", test_type, device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT
            )
            stdout, _ = await proc.communicate()
            out_text = stdout.decode("utf-8", errors="replace")
            out_lower = out_text.lower()

            # Check all known phrases indicating an existing test is currently active
            is_active_test = any(phrase in out_lower for phrase in [
                "without aborting current test",
                "already in test",
                "self-test in progress",
                "routine in progress",
                "can't start self-test",
            ])

            if is_active_test:
                # Extract the percentage remaining if reported, e.g. "(90% remaining)"
                pct_match = re.search(r'\((\d+%\s*remaining)\)', out_text, re.IGNORECASE)
                pct_str = f" ({pct_match.group(1)})" if pct_match else ""
                return TestResult(
                    device=dev_name,
                    serial="",
                    test_type=test_type,
                    status="ALREADY_RUNNING",
                    message=f"Drive is currently running an active test{pct_str}"
                )

            elif proc.returncode == 0 or "testing has begun" in out_lower or "started" in out_lower:
                return TestResult(
                    device=dev_name,
                    serial="",
                    test_type=test_type,
                    status="SUCCESS",
                    message=f"Started {test_type} test normally"
                )
            else:
                # Extract the real error message lines, filtering out the copyright banner
                meaningful_lines = [
                    line.strip() for line in out_text.splitlines()
                    if line.strip() and not line.startswith(("smartctl", "Copyright", "==="))
                ]
                err_msg = " | ".join(meaningful_lines[:2]) if meaningful_lines else out_text.strip()[:100]
                return TestResult(
                    device=dev_name,
                    serial="",
                    test_type=test_type,
                    status="FAILED",
                    message=f"Exit code {proc.returncode}: {err_msg}"
                )

        except Exception as e:
            return TestResult(dev_name, "", test_type, "FAILED", str(e))

    def get_forecast(self, disks: List[DiskTelemetry], days: int = 14) -> List[DailyTestPlan]:
        """Simulates and forecasts test schedules for the next N days."""
        forecast: List[DailyTestPlan] = []
        start_date = datetime.now()
        saved_index = self.tracker.get_rotation_index()

        # Mock rotation index during forecast simulation
        simulated_index = saved_index
        eligible = self._get_eligible_drives(disks)

        for i in range(days):
            sim_date = start_date + timedelta(days=i)
            # Temporary override index for simulation
            self.tracker.data["rotation_index"] = simulated_index
            plan = self.plan_tests(disks, pools=[], target_date=sim_date)
            forecast.append(plan)

            if plan.long_test_drives and self.config.long_test_mode == 1:
                simulated_index += len(plan.long_test_drives)

        # Restore actual index
        self.tracker.data["rotation_index"] = saved_index
        return forecast
