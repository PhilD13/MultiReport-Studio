"""
src/process/scheduler.py
Background asyncio scheduler orchestrating native report generation and email delivery.
Uses persistent state storage, ground-truth disk report auditing, a 15-minute tolerance
window, and configurable boot catch-up to prevent container restarts from spamming emails.
"""

import asyncio
import json
import logging
import socket
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Callable, Any, Dict, List, Tuple

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.cache import StateCacheManager
from src.core.selftest import SelfTestConfig, SelfTestCoordinator, TestResult
from src.core.reporting.models import ReportTestResult
from src.utils.notifications import EmailNotifier

logger = logging.getLogger("multireport.scheduler")


class AutomatedScheduler:
    """Background asyncio scheduler orchestrating native report generation and email delivery."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self._running: bool = False
        self.last_checked_time: Optional[str] = None

        # Load persistent state from disk cache on initialization
        state = StateCacheManager.load_scheduler_state()
        self.last_run_date: Optional[str] = state.get("last_run_date")
        self.last_run_status: str = state.get("last_run_status", "Never")
        self.last_run_file: str = state.get("last_run_file", "")

        # Audit disk ground-truth on startup (check if today's report already exists in /reports)
        self._audit_todays_existing_reports()

    def _audit_todays_existing_reports(self) -> None:
        """Inspects /reports to verify if a report was already compiled today."""
        today_str = datetime.now().strftime("%Y-%m-%d")
        report_dirs = [
            Path(self.config_mgr.config.system.report_output_directory),
            Path(self.config_mgr.config.system.report_output_directory) / "storage_reports",
            Path("/reports"),
        ]

        for r_dir in report_dirs:
            if not r_dir.exists():
                continue
            matching = list(r_dir.glob(f"multi_report_{today_str}_*.html"))
            if matching:
                matching.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                latest = matching[0]
                if self.last_run_date != today_str:
                    self.last_run_date = today_str
                    self.last_run_file = latest.name
                    self.last_run_status = f"Completed earlier today ({latest.name})"
                    StateCacheManager.save_scheduler_state(
                        today_str,
                        status=self.last_run_status,
                        report_file=latest.name,
                    )
                    logger.info(f"[Scheduler] Detected existing report for today on disk: {latest.name}")
                break

    @staticmethod
    def _duration_input_fingerprint(disks: List[DiskTelemetry]) -> str:
        payload = {
            "algorithm_version": 2,
            "drives": sorted(
                (
                    disk.serial,
                    disk.capacity_bytes,
                    disk.interface_type,
                    disk.drive_type,
                )
                for disk in disks
            ),
        }
        return json.dumps(payload, sort_keys=True, default=str)

    @staticmethod
    def _schedule_input_fingerprint(
        disks: List[DiskTelemetry],
        smart_selftest_config: Any,
        scrub_schedules: Dict[str, Dict[str, Any]],
        scrub_schedule_status: str,
    ) -> str:
        payload = {
            "algorithm_version": 2,
            "drives": sorted(
                (
                    disk.serial,
                    disk.pool,
                )
                for disk in disks
            ),
            "schedule_configuration": smart_selftest_config.model_dump(),
            "scrub_schedules": scrub_schedules,
            "scrub_schedule_status": scrub_schedule_status,
        }
        return json.dumps(payload, sort_keys=True, default=str)

    async def _prepare_test_schedule(
        self,
        coordinator: SelfTestCoordinator,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        now: datetime,
    ) -> Tuple[Dict[str, Dict[str, Any]], str, Dict[str, Optional[str]]]:
        StateCacheManager.apply_drive_schedule_metadata(disks)
        scrub_schedules, scrub_schedule_status = await self.hal.get_scrub_schedules(pools=pools)
        StateCacheManager.save_telemetry(
            disks,
            pools,
            scrub_schedules=scrub_schedules,
            scrub_schedule_status=scrub_schedule_status,
        )

        schedule_fingerprint = self._schedule_input_fingerprint(
            disks,
            self.config_mgr.config.smart_selftest,
            scrub_schedules,
            scrub_schedule_status,
        )
        duration_fingerprint = self._duration_input_fingerprint(disks)
        scheduler_state = StateCacheManager.load_scheduler_state()
        schedule_state = scheduler_state.get("schedule_metadata", {})
        if not isinstance(schedule_state, dict):
            schedule_state = {}
        missing_duration = any(
            disk.drive_type not in ("RAM", "VIRTUAL")
            and (
                disk.smart_long_duration_min is None
                or disk.smart_duration_source in ("", "unknown")
                or (
                    (
                        disk.drive_type.upper() == "NVME"
                        or disk.interface_type.upper() in ("SAS", "SCSI", "NVME")
                    )
                    and disk.smart_short_duration_min is None
                )
            )
            for disk in disks
        )
        duration_recalculated = (
            duration_fingerprint != schedule_state.get("duration_input_fingerprint")
            or missing_duration
        )
        schedule_recalculated = (
            schedule_fingerprint != schedule_state.get("schedule_input_fingerprint")
        )
        if duration_recalculated:
            await coordinator.refresh_drive_duration_metadata(disks)

        assignments = coordinator.assign_long_test_days(
            disks,
            pools,
            scrub_schedules=scrub_schedules,
            scrub_schedule_status=scrub_schedule_status,
            start_time=now,
        )
        StateCacheManager.save_schedule_metadata({
            "schedule_input_fingerprint": schedule_fingerprint,
            "duration_input_fingerprint": duration_fingerprint,
            "schedule_configuration": self.config_mgr.config.smart_selftest.model_dump(),
            "last_recalculated_at": (
                time.time()
                if duration_recalculated
                else schedule_state.get("last_recalculated_at")
            ),
            "last_plan_recalculated_at": (
                time.time()
                if schedule_recalculated
                else schedule_state.get("last_plan_recalculated_at")
            ),
            "durations_recalculated": duration_recalculated,
            "schedule_recalculated": schedule_recalculated,
            "scrub_schedule_status": scrub_schedule_status,
            "scrub_schedules": scrub_schedules,
            "drive_durations": {
                disk.serial: {
                    "smart_short_duration_min": disk.smart_short_duration_min,
                    "smart_short_duration_source": disk.smart_short_duration_source,
                    "smart_long_duration_min": disk.smart_long_duration_min,
                    "smart_duration_source": disk.smart_duration_source,
                }
                for disk in disks
            },
            "long_test_assignments": {
                serial: {
                    "date": disk.scheduled_long_test_date,
                    "day": disk.scheduled_long_test_day,
                }
                for serial, disk in ((d.serial, d) for d in disks)
            },
            "long_test_scrub_buffer": {
                "fraction": 0.25,
                "minimum_seconds": 7200,
                "maximum_seconds": 28800,
            },
        })
        return scrub_schedules, scrub_schedule_status, assignments

    async def notify_long_test_failure(self, result: TestResult) -> None:
        """Sends the independently configured alert for a confirmed long-test failure."""
        sys_cfg = self.config_mgr.config.system
        host_name = sys_cfg.host_display_name or socket.gethostname()
        success, message = await asyncio.to_thread(
            EmailNotifier.send_self_test_failure_email,
            self.config_mgr.config.notifications,
            host_name,
            result.device,
            result.serial,
            result.model,
            result.test_type,
            result.message,
        )
        log_message = f"Long SMART test failure email {'sent' if success else 'not sent'}: {message}"
        logger.info(log_message)

    async def start(self):
        """Starts the persistent background scheduling loop."""
        if self._running:
            return
        self._running = True
        logger.info("Automated Scheduler background worker started.")

        # Give container 5 seconds to settle on boot before initial schedule check
        await asyncio.sleep(5)

        while self._running:
            try:
                await self._check_and_trigger()
            except Exception as e:
                logger.error(f"Error in scheduler tick: {e}")
            await asyncio.sleep(30)

    async def _check_and_trigger(self):
        config = self.config_mgr.config
        sys_cfg = config.system

        if sys_cfg.schedule_mode == "Disabled":
            return

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        current_dow_str = str(now.isoweekday())  # 1 = Mon, 7 = Sun
        self.last_checked_time = now.strftime("%Y-%m-%d %H:%M:%S")

        # 1. Has a report already run or been acknowledged today?
        if self.last_run_date == today_str:
            return

        # Parse target schedule time (e.g. "08:00")
        try:
            target_hour, target_minute = map(int, sys_cfg.schedule_time.split(":"))
        except Exception:
            target_hour, target_minute = 8, 0

        target_dt_today = now.replace(
            hour=target_hour, minute=target_minute, second=0, microsecond=0
        )
        window_end = target_dt_today + timedelta(minutes=15)

        # 2. Check if today is an authorized execution day
        is_authorized_day = (
            sys_cfg.schedule_mode == "Daily" or
            (sys_cfg.schedule_mode == "Weekly" and current_dow_str in sys_cfg.schedule_days)
        )

        if not is_authorized_day:
            return

        # 3. Check if we are inside the active 15-minute schedule window (e.g. 08:00 - 08:15)
        is_in_window = target_dt_today <= now < window_end

        if is_in_window:
            logger.info(f"[Scheduler] Triggering scheduled report for {today_str} within active window ({sys_cfg.schedule_time})")
            self.last_run_date = today_str
            StateCacheManager.save_scheduler_state(today_str, status="Running")
            await self.trigger_scheduled_run()

        # 4. Outside the window and past the scheduled time (e.g. container rebooted at 14:00)
        elif now >= window_end:
            if sys_cfg.schedule_catchup_missed:
                logger.info(f"[Scheduler] Executing missed catch-up report for {today_str} (Target was {sys_cfg.schedule_time})")
                self.last_run_date = today_str
                StateCacheManager.save_scheduler_state(today_str, status="Catch-up on boot")
                await self.trigger_scheduled_run()
            else:
                # Suppress on boot to prevent inbox spamming; wait for next scheduled window
                self.last_run_date = today_str
                self.last_run_status = f"Suppressed on startup (window passed, catch-up disabled)"
                StateCacheManager.save_scheduler_state(today_str, status=self.last_run_status)
                logger.info(
                    f"[Scheduler] Container booted past schedule window ({sys_cfg.schedule_time}). "
                    f"Boot catch-up is disabled; acknowledged today without sending email."
                )

    async def trigger_scheduled_run(
        self,
        force_email: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """Runs scheduled SMART tests, compiles the report, and optionally emails it."""
        sys_cfg = self.config_mgr.config.system
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        send_email = True if force_email else sys_cfg.schedule_auto_email

        def log(message: str) -> None:
            logger.info(message)
            if log_callback:
                log_callback(message)

        log(f"Initiating scheduled test/report run at {now.strftime('%H:%M:%S')} (Send Email: {send_email})")

        from src.core.reporting.generator import ReportGenerator

        generator = ReportGenerator(self.config_mgr, self.hal)
        self.last_run_status = "Running"

        try:
            selftest_cfg = SelfTestConfig.from_model(self.config_mgr.config.smart_selftest)
            coordinator = SelfTestCoordinator(self.hal, selftest_cfg)
            disks = await self.hal.get_disks()
            pools = await self.hal.get_zpools()
            scrub_schedules, scrub_schedule_status, _ = await self._prepare_test_schedule(
                coordinator,
                disks,
                pools,
                now,
            )
            plan = coordinator.plan_tests(
                disks,
                pools,
                target_date=now,
                scrub_schedules=scrub_schedules,
                scrub_schedule_status=scrub_schedule_status,
            )
            log(
                f"Today's SMART plan: {len(plan.short_test_drives)} short test(s), "
                f"{len(plan.long_test_drives)} long test(s)."
            )

            test_started_at = time.monotonic()
            test_results = await coordinator.execute_plan(
                plan,
                dry_run=sys_cfg.simulator_mode,
                log_callback=log,
                on_long_failure=self.notify_long_test_failure,
            )
            test_elapsed = int(time.monotonic() - test_started_at)
            test_minutes, test_seconds = divmod(test_elapsed, 60)
            test_execution_time = f"{test_minutes} Minutes : {test_seconds} Seconds"
            report_test_results = [
                ReportTestResult(
                    device=result.device,
                    serial=result.serial,
                    model=result.model,
                    test_type=result.test_type,
                    status=result.status,
                    message=result.message,
                    progress_percent=result.progress_percent,
                )
                for result in test_results
            ]

            report_path, _, _, status_msg = await generator.generate_report(
                send_email=send_email,
                log_callback=log,
                self_test_results=report_test_results,
                test_execution_time=test_execution_time,
            )
            self.last_run_date = today_str
            self.last_run_status = status_msg
            self.last_run_file = report_path.name

            # Persist state to disk
            StateCacheManager.save_scheduler_state(
                date_str=today_str,
                status=status_msg,
                report_file=report_path.name,
            )
            logger.info(f"Scheduled Native Report completed: {self.last_run_status} -> {report_path.name}")
            return True
        except Exception as e:
            self.last_run_status = f"FAILED: {e}"
            StateCacheManager.save_scheduler_state(
                date_str=today_str,
                status=self.last_run_status,
            )
            logger.error(f"Scheduled Native Report error: {e}")
            return False

    def get_next_run_display(self) -> str:
        """Computes a human-readable countdown string to the next scheduled run."""
        config = self.config_mgr.config
        sys_cfg = config.system

        if sys_cfg.schedule_mode == "Disabled":
            return "Scheduler is Disabled"

        try:
            now = datetime.now()
            target_hour, target_minute = map(int, sys_cfg.schedule_time.split(":"))

            candidates = []
            if sys_cfg.schedule_mode == "Daily":
                for day_offset in range(1, 3):
                    target_dt = (now + timedelta(days=day_offset)).replace(
                        hour=target_hour, minute=target_minute, second=0, microsecond=0
                    )
                    candidates.append(target_dt)

                # Also check today if now is still before today's window
                target_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
                if now < target_today:
                    candidates.append(target_today)

            elif sys_cfg.schedule_mode == "Weekly":
                for day_offset in range(0, 8):
                    target_dt = (now + timedelta(days=day_offset)).replace(
                        hour=target_hour, minute=target_minute, second=0, microsecond=0
                    )
                    if str(target_dt.isoweekday()) in sys_cfg.schedule_days and target_dt > now:
                        candidates.append(target_dt)

            if candidates:
                next_dt = min(candidates)
                diff = next_dt - now
                hours, remainder = divmod(int(diff.total_seconds()), 3600)
                minutes, _ = divmod(remainder, 60)
                return f"{next_dt.strftime('%A at %I:%M %p')} (in {hours}h {minutes}m)"

        except Exception as e:
            logger.error(f"Error computing next run: {e}")

        return "Configured Schedule Pending"
