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
from src.core.selftest import DailyTestPlan, SelfTestConfig, SelfTestCoordinator, TestResult
from src.core.reporting.models import ReportTestResult
from src.utils.notifications import EmailNotifier

logger = logging.getLogger("multireport.scheduler")


class AutomatedScheduler:
    """Background asyncio scheduler orchestrating native report generation and email delivery."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self._running: bool = False
        self._run_lock = asyncio.Lock()
        self.last_checked_time: Optional[str] = None

        # Load persistent state from disk cache on initialization
        state = StateCacheManager.load_scheduler_state()
        self.last_run_date: Optional[str] = state.get("last_run_date")
        self.last_automatic_run_date: Optional[str] = state.get(
            "last_automatic_run_date", self.last_run_date
        )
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
                        automatic_run_date=self.last_automatic_run_date or "",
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

    @staticmethod
    def _report_test_results(results: List[TestResult]) -> List[ReportTestResult]:
        return [
            ReportTestResult(
                device=result.device,
                serial=result.serial,
                model=result.model,
                test_type=result.test_type,
                status=result.status,
                message=result.message,
                progress_percent=result.progress_percent,
            )
            for result in results
        ]

    async def run_manual_test_plan(
        self,
        coordinator: SelfTestCoordinator,
        plan: DailyTestPlan,
        send_email: bool,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Run a manual plan and save its report without marking the scheduled run complete."""
        if self._run_lock.locked():
            return False, "Another test or report run is already in progress."
        async with self._run_lock:
            return await self._run_manual_test_plan(coordinator, plan, send_email, log_callback)

    async def _run_manual_test_plan(
        self,
        coordinator: SelfTestCoordinator,
        plan: DailyTestPlan,
        send_email: bool,
        log_callback: Optional[Callable[[str], None]],
    ) -> Tuple[bool, str]:
        from src.core.reporting.generator import ReportGenerator

        started = time.monotonic()
        results: List[TestResult] = []
        notes: List[str] = []
        execution_error = ""
        try:
            results = await coordinator.execute_plan(
                plan,
                dry_run=self.config_mgr.config.system.simulator_mode,
                log_callback=log_callback,
                on_long_failure=self.notify_long_test_failure,
            )
        except Exception as exc:
            logger.exception("Manual SMART test plan failed")
            execution_error = f"Manual SMART test plan failed: {exc}"
            notes.append(execution_error)
            if log_callback:
                log_callback(execution_error)

        issues = [result for result in results if result.status in {
            "FAILED", "FAILED_TO_START", "ABORTED", "UNVERIFIED",
        }]
        for result in issues:
            notes.append(
                f"{result.device} ({result.test_type}): {result.status}"
                + (f" — {result.message}" if result.message else "")
            )
        if any(result.status == "SIMULATED" for result in results):
            notes.append("Simulator mode: tests were not started.")

        minutes, seconds = divmod(int(time.monotonic() - started), 60)
        try:
            report_path, _, email_sent, status = await ReportGenerator(
                self.config_mgr, self.hal
            ).generate_report(
                send_email=send_email,
                log_callback=log_callback,
                self_test_results=self._report_test_results(results),
                test_execution_time=f"{minutes} Minutes : {seconds} Seconds",
                self_test_notes=notes,
                ignore_alarm_only=send_email,
            )
        except Exception as exc:
            logger.exception("Could not save manual SMART test report")
            message = f"Could not save the manual test report: {exc}"
            return False, f"{execution_error}; {message}" if execution_error else message

        message = f"Report saved: {report_path.name}. {status}"
        if execution_error:
            return False, f"{execution_error}. {message}"
        if issues:
            return False, f"Some tests failed or could not be verified. {message}"
        if send_email and not email_sent:
            return False, message
        return True, message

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

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        self.last_checked_time = now.strftime("%Y-%m-%d %H:%M:%S")

        if self.last_automatic_run_date == today_str:
            return

        tests_due = self._tests_due(config, now)
        report_due = self._is_report_day(sys_cfg, now)
        if not tests_due and not report_due:
            return

        try:
            target_hour, target_minute = map(int, sys_cfg.schedule_time.split(":"))
            target_dt_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
        except (ValueError, TypeError):
            logger.error("Invalid scheduled execution time: %r", sys_cfg.schedule_time)
            return

        window_end = target_dt_today + timedelta(minutes=15)
        is_in_window = target_dt_today <= now < window_end

        if not is_in_window and now < window_end:
            return
        should_run = is_in_window or sys_cfg.schedule_catchup_missed
        status = "Running" if should_run else "Suppressed on startup (window passed, catch-up disabled)"
        if not StateCacheManager.save_scheduler_state(
            today_str, status=status, automatic_run_date=today_str
        ):
            logger.error("Cannot persist automatic run state; refusing to start tests.")
            return
        self.last_automatic_run_date = today_str
        self.last_run_date = today_str
        self.last_run_status = status
        if should_run:
            await self.trigger_scheduled_run(automatic=True)
        else:
            logger.info("[Scheduler] %s", status)

    @staticmethod
    def _is_report_day(sys_cfg, now: datetime) -> bool:
        return sys_cfg.schedule_mode == "Daily" or (
            sys_cfg.schedule_mode == "Weekly" and str(now.isoweekday()) in sys_cfg.schedule_days
        )

    @staticmethod
    def _short_tests_paused(smart_cfg, now: datetime) -> bool:
        until = smart_cfg.short_test_paused_until
        return until is not None and now.astimezone() < until.astimezone()

    @classmethod
    def _tests_due(cls, config, now: datetime) -> bool:
        if not config.system.automatic_tests_enabled:
            return False
        test_config = SelfTestConfig.from_model(config.smart_selftest)
        day = now.isoweekday()
        return (
            test_config.short_test_mode != 3
            and day in test_config.short_days_of_week
            and not cls._short_tests_paused(config.smart_selftest, now)
        ) or (
            test_config.long_test_mode != 3 and day in test_config.long_days_of_week
        )

    async def trigger_scheduled_run(
        self,
        force_email: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
        automatic: bool = False,
    ) -> bool:
        """Runs scheduled SMART tests, compiles the report, and optionally emails it."""
        if not automatic and self._run_lock.locked():
            self.last_run_status = "Another test or report run is already in progress."
            return False
        async with self._run_lock:
            return await self._run_scheduled_report(force_email, log_callback, automatic)

    async def _run_scheduled_report(
        self,
        force_email: bool,
        log_callback: Optional[Callable[[str], None]],
        automatic: bool,
    ) -> bool:
        sys_cfg = self.config_mgr.config.system
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        send_email = force_email or (
            sys_cfg.schedule_auto_email and self._is_report_day(sys_cfg, now)
        )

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
            short_paused = automatic and self._short_tests_paused(self.config_mgr.config.smart_selftest, now)
            if automatic and not sys_cfg.automatic_tests_enabled:
                selftest_cfg.short_test_mode = 3
                selftest_cfg.long_test_mode = 3
            elif short_paused:
                selftest_cfg.short_test_mode = 3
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
            execution_error = ""
            try:
                test_results = await coordinator.execute_plan(
                    plan,
                    dry_run=sys_cfg.simulator_mode,
                    log_callback=log,
                    on_long_failure=self.notify_long_test_failure,
                )
            except Exception as exc:
                logger.exception("Scheduled SMART test plan failed")
                execution_error = f"SMART test plan failed: {exc}"
                log(execution_error)
                test_results = []
            test_elapsed = int(time.monotonic() - test_started_at)
            test_minutes, test_seconds = divmod(test_elapsed, 60)
            test_execution_time = f"{test_minutes} Minutes : {test_seconds} Seconds"
            report_test_results = self._report_test_results(test_results)
            notes = []
            if execution_error:
                notes.append(execution_error)
            for name, mode, days, targets in (
                ("Short", selftest_cfg.short_test_mode, selftest_cfg.short_days_of_week, plan.short_test_drives),
                ("Long", selftest_cfg.long_test_mode, selftest_cfg.long_days_of_week, plan.long_test_drives),
            ):
                if name == "Short" and short_paused and sys_cfg.automatic_tests_enabled:
                    notes.append(
                        f"Short tests are paused until "
                        f"{self.config_mgr.config.smart_selftest.short_test_paused_until:%Y-%m-%d %H:%M %Z}."
                    )
                elif mode == 3:
                    notes.append(f"{name} tests are disabled.")
                elif now.isoweekday() not in days:
                    notes.append(f"{name} tests are not scheduled today.")
                elif not targets:
                    notes.append(f"No {name.lower()} tests were selected today.")
            notes.extend(f"{serial}: {reason}" for serial, reason in plan.skipped_drives.items())
            issues = [result for result in test_results if result.status in {
                "FAILED", "FAILED_TO_START", "ABORTED", "UNVERIFIED",
            }]
            notes.extend(
                f"{result.device} ({result.test_type}): {result.status}"
                + (f" — {result.message}" if result.message else "")
                for result in issues
            )
            if any(result.status == "SIMULATED" for result in test_results):
                notes.append("Simulator mode: tests were not started.")

            report_path, _, email_sent, status_msg = await generator.generate_report(
                send_email=send_email,
                log_callback=log,
                self_test_results=report_test_results,
                test_execution_time=test_execution_time,
                self_test_notes=notes,
                ignore_alarm_only=force_email,
            )
            self.last_run_date = today_str
            problem = execution_error or ("Some tests failed or could not be verified" if issues else "")
            self.last_run_status = f"{problem}. {status_msg}" if problem else status_msg
            self.last_run_file = report_path.name

            # Persist state to disk
            StateCacheManager.save_scheduler_state(
                date_str=today_str,
                status=self.last_run_status,
                report_file=report_path.name,
                automatic_run_date=self.last_automatic_run_date or "",
            )
            logger.info(f"Scheduled Native Report completed: {self.last_run_status} -> {report_path.name}")
            return not problem and (not force_email or email_sent)
        except Exception as e:
            self.last_run_status = f"FAILED: {e}"
            StateCacheManager.save_scheduler_state(
                date_str=today_str,
                status=self.last_run_status,
                automatic_run_date=self.last_automatic_run_date or "",
            )
            logger.error(f"Scheduled Native Report error: {e}")
            return False

    def get_next_run_display(self) -> str:
        """Computes a human-readable countdown string to the next scheduled run."""
        config = self.config_mgr.config
        sys_cfg = config.system

        try:
            now = datetime.now()
            target_hour, target_minute = map(int, sys_cfg.schedule_time.split(":"))
            candidates = []
            for day_offset in range(0, 8):
                target_dt = (now + timedelta(days=day_offset)).replace(
                    hour=target_hour, minute=target_minute, second=0, microsecond=0
                )
                if target_dt > now and (
                    self._tests_due(config, target_dt) or self._is_report_day(sys_cfg, target_dt)
                ):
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
