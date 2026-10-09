import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.process.supervisor import supervisor, TaskState

logger = logging.getLogger("multireport.scheduler")


class AutomatedScheduler:
    """Background asyncio scheduler orchestrating native report generation and email delivery."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self.last_run_date: Optional[str] = None
        self.last_run_status: str = "Never"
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
        current_time_str = now.strftime("%H:%M")
        current_dow_str = str(now.isoweekday())  # 1 = Mon, 7 = Sun

        # Prevent duplicate execution within the same minute
        if self.last_run_date == f"{today_str}_{current_time_str}":
            return

        should_trigger = False

        if sys_cfg.schedule_mode == "Daily":
            if current_time_str == sys_cfg.schedule_time:
                should_trigger = True

        elif sys_cfg.schedule_mode == "Weekly":
            if current_dow_str in sys_cfg.schedule_days and current_time_str == sys_cfg.schedule_time:
                should_trigger = True

        if should_trigger:
            self.last_run_date = f"{today_str}_{current_time_str}"
            await self.trigger_scheduled_run()

    async def trigger_scheduled_run(self) -> bool:
        """Executes the scheduled report pipeline (Native Python or Legacy Bash)."""
        sys_cfg = self.config_mgr.config.system
        now = datetime.now()
        logger.info(f"Triggering scheduled report at {now.strftime('%H:%M:%S')} (Engine: {sys_cfg.reporting_engine})")

        # -------------------------------------------------------------
        # 1. NATIVE PYTHON ENGINE (Default: ~9 seconds)
        # -------------------------------------------------------------
        if sys_cfg.reporting_engine == "native":
            from src.core.reporting.generator import ReportGenerator

            generator = ReportGenerator(self.config_mgr, self.hal)
            self.last_run_status = "Running (Native)"

            try:
                report_path, snapshot, email_sent, status_msg = await generator.generate_report(
                    send_email=sys_cfg.schedule_auto_email
                )
                status_code = snapshot.meta.highest_alert.value
                self.last_run_status = f"SUCCESS ({status_code})" if email_sent else f"ARCHIVED ({status_code})"
                logger.info(f"Scheduled Native Report completed: {self.last_run_status} -> {report_path.name}")
                return True
            except Exception as e:
                self.last_run_status = f"FAILED: {e}"
                logger.error(f"Scheduled Native Report error: {e}")
                return False

        # -------------------------------------------------------------
        # 2. LEGACY BASH ENGINE (Fallback: ~7 minutes)
        # -------------------------------------------------------------
        else:
            if supervisor.state == TaskState.RUNNING:
                self.last_run_status = "Skipped (Task Busy)"
                return False

            cmd = ["bash", "/app/legacy/multi_report.sh"]
            env = self.config_mgr.export_legacy_environment()

            started = await supervisor.run_task(
                task_name="Scheduled multi_report.sh (Legacy)",
                cmd=cmd,
                env=env,
                cwd="/app/legacy",
                is_simulated=sys_cfg.simulator_mode
            )
            self.last_run_status = "Running (Legacy)" if started else "Skipped (Busy)"
            return started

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
                    if str(target_dt.isoweekday()) in sys_cfg.schedule_days:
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
