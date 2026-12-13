"""
src/process/scheduler.py
Background asyncio scheduler orchestrating native report generation and email delivery.
Uses date-window triggers to guarantee daily and weekly runs never miss execution windows,
even under heavy I/O or server time adjustments.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend

logger = logging.getLogger("multireport.scheduler")


class AutomatedScheduler:
    """Background asyncio scheduler orchestrating native report generation and email delivery."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self.last_run_date: Optional[str] = None
        self.last_run_status: str = "Never"
        self.last_checked_time: Optional[str] = None
        self._running: bool = False

    async def start(self):
        """Starts the persistent background scheduling loop."""
        if self._running:
            return
        self._running = True
        logger.info("Automated Scheduler background worker started.")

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

        # Parse configured schedule time (e.g. "08:00")
        try:
            target_hour, target_minute = map(int, sys_cfg.schedule_time.split(":"))
        except Exception:
            target_hour, target_minute = 8, 0

        target_dt_today = now.replace(
            hour=target_hour, minute=target_minute, second=0, microsecond=0
        )

        should_trigger = False

        # Date-window triggering: execute once daily as soon as now >= target_time_today
        if now >= target_dt_today:
            if sys_cfg.schedule_mode == "Daily":
                if self.last_run_date != today_str:
                    should_trigger = True
            elif sys_cfg.schedule_mode == "Weekly":
                if current_dow_str in sys_cfg.schedule_days and self.last_run_date != today_str:
                    should_trigger = True

        if should_trigger:
            self.last_run_date = today_str
            logger.info(f"Triggering scheduled report for {today_str} (Target: {sys_cfg.schedule_time}, Current: {now.strftime('%H:%M:%S')})")
            await self.trigger_scheduled_run()

    async def trigger_scheduled_run(self, force_email: bool = False) -> bool:
        """Executes the native reporting pipeline and optional email dispatch."""
        sys_cfg = self.config_mgr.config.system
        now = datetime.now()
        send_email = True if force_email else sys_cfg.schedule_auto_email
        logger.info(f"Initiating native report at {now.strftime('%H:%M:%S')} (Send Email: {send_email})")

        from src.core.reporting.generator import ReportGenerator

        generator = ReportGenerator(self.config_mgr, self.hal)
        self.last_run_status = "Running"

        try:
            report_path, snapshot, email_sent, status_msg = await generator.generate_report(
                send_email=send_email
            )
            self.last_run_status = status_msg
            logger.info(f"Scheduled Native Report completed: {self.last_run_status} -> {report_path.name}")
            return True
        except Exception as e:
            self.last_run_status = f"FAILED: {e}"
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
                for day_offset in range(2):
                    target_dt = (now + timedelta(days=day_offset)).replace(
                        hour=target_hour, minute=target_minute, second=0, microsecond=0
                    )
                    if target_dt > now:
                        candidates.append(target_dt)
                        break

            elif sys_cfg.schedule_mode == "Weekly":
                for day_offset in range(1, 8):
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
