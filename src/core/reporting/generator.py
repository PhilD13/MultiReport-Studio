import os
import sys
import logging
from pathlib import Path
from datetime import datetime
from typing import Tuple, Optional, Callable

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.reporting.collector import ReportDataCollector
from src.core.reporting.compiler import ReportCompiler
from src.core.reporting.models import StorageReportSnapshot
from src.utils.notifications import EmailNotifier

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
        log_callback: Optional[Callable[[str], None]] = None
    ) -> Tuple[Path, StorageReportSnapshot, bool, str]:
        """
        Executes the native reporting pipeline.
        Returns: (saved_report_path, snapshot, email_sent, status_message)
        """
        def log(msg: str):
            logger.info(msg)
            if log_callback:
                log_callback(msg)

        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        log("============================================================")
        log(f"[*] Native Multi-Report Engine - Initiated at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        log("============================================================")

        # 1. Collect Telemetry Snapshot
        log("[1/4] Collecting ZFS pool states, SMART attributes, SMR status, and thermals...")
        snapshot = await self.collector.collect_snapshot()
        log(f"      Pools: {len(snapshot.pools)} | Disks: {len(snapshot.hdds) + len(snapshot.ssds) + len(snapshot.nvmes)}")
        log(f"      Status: {snapshot.meta.highest_alert.value} | Subject: {snapshot.meta.email_subject}")

        # 2. Compile HTML via Jinja2
        log("[2/4] Compiling responsive HTML report with embedded chassis visualization...")
        html_content = self.compiler.compile_html(snapshot)
        log(f"      Compiled report size: {len(html_content):,} bytes")

        # 3. Archive Report to reports directory
        reports_dir = _resolve_reports_dir(self.config_mgr.config.system.report_output_directory)
        report_file = reports_dir / f"multi_report_{timestamp}.html"
        report_file.write_text(html_content, encoding="utf-8")
        log(f"[3/4] Archived report to {report_file}")

        # 4. Dispatch Email (if enabled)
        email_sent = False
        email_status = "Email dispatch disabled"
        notif_cfg = self.config_mgr.config.notifications

        if send_email and notif_cfg.email_enabled:
            log(f"[4/4] Dispatching email report to {', '.join(notif_cfg.to_addresses)}...")
            try:
                creds = EmailNotifier._get_smtp_credentials(notif_cfg)
                server_host = creds["server"]
                port = creds["port"]
                security = creds["security"]
                user = creds["user"]
                password = creds["password"]
                from_email = creds["from_addr"] or user

                if not server_host:
                    email_status = "No SMTP server configured. Skipped email."
                    log(f"      [!] {email_status}")
                else:
                    import smtplib
                    from email.mime.text import MIMEText
                    from email.mime.multipart import MIMEMultipart

                    msg = MIMEMultipart("alternative")
                    msg["Subject"] = snapshot.meta.email_subject
                    msg["From"] = f"{snapshot.meta.hostname} Storage Monitor <{from_email}>"
                    msg["To"] = ", ".join(notif_cfg.to_addresses)
                    msg.attach(MIMEText(html_content, "html"))

                    if security == "SSL" or port == 465:
                        with smtplib.SMTP_SSL(server_host, port, timeout=20) as s:
                            if user and password:
                                s.login(user, password)
                            s.sendmail(from_email, notif_cfg.to_addresses, msg.as_string())
                    else:
                        with smtplib.SMTP(server_host, port, timeout=20) as s:
                            if security == "TLS" or port == 587:
                                s.starttls()
                            if user and password:
                                s.login(user, password)
                            s.sendmail(from_email, notif_cfg.to_addresses, msg.as_string())

                    email_sent = True
                    email_status = f"Report successfully emailed to {', '.join(notif_cfg.to_addresses)}"
                    log(f"      [✓] {email_status}")

            except Exception as e:
                email_status = f"SMTP dispatch failed: {e}"
                log(f"      [!] {email_status}")
        else:
            log("[4/4] Email dispatch skipped (run with send_email=True to deliver).")

        log("============================================================")
        log(f"[✓] Native Multi-Report completed in {snapshot.meta.execution_time}")
        log("============================================================")

        return report_file, snapshot, email_sent, email_status


# Standalone verification runner
if __name__ == "__main__":
    import asyncio
    from src.hal.simulator import SimulatorBackend

    async def test_generator():
        print("Testing ReportGenerator in Simulator mode...")
        cfg_mgr = ConfigManager()
        hal = SimulatorBackend()

        generator = ReportGenerator(cfg_mgr, hal)
        report_path, snapshot, sent, status = await generator.generate_report(
            send_email=False,
            log_callback=lambda m: print(f"  {m}")
        )

        print(f"\nVerification Results:")
        print(f"  Saved File:   {report_path} (exists={report_path.exists()})")
        print(f"  Status:       {snapshot.meta.highest_alert.value}")
        print(f"  Email Status: {status}")

    asyncio.run(test_generator())
