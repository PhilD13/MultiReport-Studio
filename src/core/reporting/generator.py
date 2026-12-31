import os
import sys
import logging
import time
from pathlib import Path
from datetime import datetime
from typing import Tuple, Optional, Callable, List

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.reporting.collector import ReportDataCollector
from src.core.reporting.compiler import ReportCompiler
from src.core.reporting.models import AlertLevel, StorageReportSnapshot, ReportTestResult
from src.core.reporting.retention import prune_approved_reports
from src.utils.notifications import EmailNotifier
from src.utils.report_files import open_report_text

logger = logging.getLogger("multireport.reporting.generator")


def _resolve_reports_dir(configured_dir: str) -> Path:
    """Resolves /reports in Docker or falls back to ./reports during local development."""
    target = Path(configured_dir)
    # Check if target is writable (container environment)
    if target.exists() and os.access(target, os.W_OK):
        return target
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except PermissionError:
        # Fall back to local project reports folder on host laptop
        local_dir = PROJECT_ROOT / "reports"
        local_dir.mkdir(parents=True, exist_ok=True)
        return local_dir


class ReportGenerator:
    """Orchestrates native report collection, compilation, archiving, and email dispatch."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self.collector = ReportDataCollector(config_mgr, hal)
        self.compiler = ReportCompiler()

    async def generate_report(
        self,
        send_email: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
        self_test_results: Optional[List[ReportTestResult]] = None,
        test_execution_time: str = "—",
        self_test_notes: Optional[List[str]] = None,
        ignore_alarm_only: bool = False,
    ) -> Tuple[Path, StorageReportSnapshot, bool, str]:
        """
        Executes the native reporting pipeline.
        Returns: (saved_report_path, snapshot, email_sent, status_message)
        """
        def log(msg: str):
            logger.info(msg)
            if log_callback:
                log_callback(msg)

        generation_started_at = time.monotonic()
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        log("============================================================")
        log(f"[*] Native Multi-Report Engine - Initiated at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log("============================================================")

        # 1. Collect Telemetry Snapshot
        log("[1/4] Collecting ZFS pool states, SMART attributes, SMR status, and thermals...")
        snapshot = await self.collector.collect_snapshot()
        snapshot.self_test_results = self_test_results or []
        snapshot.self_test_notes = list(self_test_notes or [])
        if not self.config_mgr.config.system.automatic_tests_enabled:
            snapshot.self_test_notes.append("Automatic SMART testing is disabled.")
        if (
            self.config_mgr.config.smart_selftest.long_test_mode == 3
            and "Long tests are disabled." not in snapshot.self_test_notes
        ):
            snapshot.self_test_notes.append("Long tests are disabled.")
        snapshot.meta.test_execution_time = test_execution_time
        self._attach_self_test_results(snapshot, snapshot.self_test_results)
        if any(result.status == "FAILED" for result in snapshot.self_test_results):
            snapshot.meta.highest_alert = AlertLevel.CRIT
            snapshot.meta.email_subject = self.collector.evaluator.generate_subject_line(
                AlertLevel.CRIT,
                snapshot.meta.hostname,
            )
        log(f"      Pools: {len(snapshot.pools)} | Disks: {len(snapshot.hdds) + len(snapshot.ssds) + len(snapshot.nvmes)}")
        log(f"      Status: {snapshot.meta.highest_alert.value} | Subject: {snapshot.meta.email_subject}")

        # 2. Compile HTML via Jinja2
        log("[2/4] Compiling responsive HTML report with embedded chassis visualization...")
        html_content = self.compiler.compile_html(snapshot)
        elapsed = time.monotonic() - generation_started_at
        mins, secs = divmod(int(elapsed), 60)
        snapshot.meta.report_generation_time = f"{mins} Minutes : {secs} Seconds"
        # Include the initial render in the duration shown in the final HTML.
        html_content = self.compiler.compile_html(snapshot)
        log(f"      Compiled report size: {len(html_content):,} bytes")

        # 3. Archive Report to reports directory
        reports_dir = _resolve_reports_dir(self.config_mgr.config.system.report_output_directory)
        report_file = reports_dir / f"multi_report_{timestamp}.html"
        with open_report_text(report_file, reports_dir) as output:
            output.write(html_content)
        log(f"[3/4] Archived report to {report_file}")

        retention_error = ""
        try:
            pruned = prune_approved_reports(self.config_mgr.config.system, reports_dir, report_file)
            if pruned:
                log(f"Pruned {pruned} older storage report(s).")
        except (OSError, RuntimeError, ValueError) as exc:
            retention_error = f"Report retention failed: {exc}"
            logger.warning(retention_error)
            if log_callback:
                log_callback(retention_error)

        # 4. Dispatch Email (if enabled)
        email_sent = False
        email_status = "Email dispatch disabled"
        notif_cfg = self.config_mgr.config.notifications

        # Check 'Send on Alarm Only' filter (skip healthy reports if alarm-only is enabled)
        is_alarm_only = (
            send_email and not ignore_alarm_only
            and notif_cfg.email_on_alarm_only and snapshot.meta.highest_alert == AlertLevel.OK
        )

        if send_email and not notif_cfg.email_enabled:
            email_status = "Email delivery is disabled"
            log(f"[4/4] {email_status}")
        elif send_email and not is_alarm_only:
            log(f"[4/4] Dispatching email report to {', '.join(notif_cfg.to_addresses)}...")
            success, email_status = EmailNotifier.send_report_email(
                notif_cfg,
                subject=snapshot.meta.email_subject,
                html_body=html_content
            )
            email_sent = success
            log(f"      [{'✓' if success else '!'}] {email_status}")
        elif is_alarm_only:
            email_status = "Email skipped ('Send on Alarm Only' is enabled and no alarms detected)"
            log(f"[4/4] {email_status}")
        else:
            email_status = "Email dispatch skipped"
            log(f"[4/4] {email_status}")

        if retention_error:
            email_status = f"{email_status}; {retention_error}"

        log("============================================================")
        log(f"[✓] Native Multi-Report completed in {snapshot.meta.report_generation_time}")
        log("============================================================")

        return report_file, snapshot, email_sent, email_status

    @staticmethod
    def _attach_self_test_results(
        snapshot: StorageReportSnapshot,
        results: List[ReportTestResult],
    ) -> None:
        drives_by_serial = {
            drive.serial: drive
            for drive in snapshot.hdds + snapshot.ssds + snapshot.nvmes
            if drive.serial
        }
        drives_by_device = {
            drive.device: drive
            for drive in snapshot.hdds + snapshot.ssds + snapshot.nvmes
        }

        for result in results:
            drive = drives_by_serial.get(result.serial) or drives_by_device.get(result.device)
            if drive is None:
                continue
            drive.test_type = result.test_type.upper()
            drive.test_status = ""
            drive.test_progress_percent = None
            if result.status not in {
                "PASSED",
                "FAILED",
                "ABORTED",
                "IN_PROGRESS",
                "ALREADY_RUNNING",
            }:
                continue
            drive.test_status = result.status
            drive.test_progress_percent = (
                100.0 if result.status == "PASSED" else result.progress_percent
            )


# Standalone verification runner
if __name__ == "__main__":
    import asyncio
    from src.hal.simulator import SimulatorBackend

    async def test_generator():
        print("Testing ReportGenerator in Simulator mode...")
        cfg_mgr = ConfigManager()
        hal = SimulatorBackend()

        generator = ReportGenerator(cfg_mgr, hal)
        report_path, snapshot, _, status = await generator.generate_report(
            send_email=False,
            log_callback=lambda m: print(f"  {m}")
        )

        print(f"\nVerification Results:")
        print(f"  Saved File:   {report_path} (exists={report_path.exists()})")
        print(f"  Status:       {snapshot.meta.highest_alert.value}")
        print(f"  Email Status: {status}")

    asyncio.run(test_generator())
