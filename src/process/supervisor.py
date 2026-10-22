"""
src/process/supervisor.py
Manages background shell execution, PID tracking, live log streaming,
and non-invasive automated report archiving from /tmp (tmpfs).
"""

import os
import signal
import shutil
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List, Set
from collections import deque

logger = logging.getLogger("multireport.process.supervisor")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_reports_dir() -> Path:
    """Resolves /reports in Docker or falls back to project root in development."""
    target = Path("/reports")
    if target.exists() and os.access(target, os.W_OK):
        return target
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except Exception:
        fallback = PROJECT_ROOT / "reports"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


class TaskState:
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


class TaskSupervisor:
    """Manages background shell execution, PID tracking, and log streaming."""

    def __init__(self, max_buffer_lines: int = 2000):
        self.process: Optional[asyncio.subprocess.Process] = None
        self.active_task_name: str = ""
        self.state: str = TaskState.IDLE
        self.start_time: Optional[datetime] = None
        self.exit_code: Optional[int] = None
        self.log_buffer: deque = deque(maxlen=max_buffer_lines)
        self._log_listeners: List[Callable[[str], None]] = []

    def register_listener(self, callback: Callable[[str], None]):
        if callback not in self._log_listeners:
            self._log_listeners.append(callback)

    def unregister_listener(self, callback: Callable[[str], None]):
        if callback in self._log_listeners:
            self._log_listeners.remove(callback)

    def _emit_line(self, line: str):
        clean_line = line.rstrip("\r\n")
        self.log_buffer.append(clean_line)
        for listener in self._log_listeners:
            try:
                listener(clean_line)
            except Exception as e:
                logger.error(f"Error dispatching log line to listener: {e}")

    async def run_task(
        self,
        task_name: str,
        cmd: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = "/app/legacy",
        is_simulated: bool = False,
    ) -> bool:
        """Executes a task asynchronously with cwd set to legacy directory."""
        if self.state == TaskState.RUNNING:
            logger.warning("Attempted to start task while another task is active.")
            return False

        self.active_task_name = task_name
        self.state = TaskState.RUNNING
        self.start_time = datetime.now()
        self.exit_code = None

        timestamp = self.start_time.strftime("%Y-%m-%d %H:%M:%S")
        self._emit_line("============================================================")
        self._emit_line(f"[*] Task Initiated: {task_name} at {timestamp}")
        self._emit_line(f"[*] Command: {' '.join(cmd)}")
        self._emit_line(f"[*] Working Directory: {cwd or '/app'}")
        self._emit_line("============================================================")

        if is_simulated:
            asyncio.create_task(self._run_simulated_task(task_name))
            return True

        asyncio.create_task(self._run_real_subprocess(cmd, env, cwd))
        return True

    async def _watch_and_archive_reports(
        self,
        stop_event: asyncio.Event,
        task_start_time: datetime,
    ):
        """
        Non-invasively monitors /tmp during task execution.
        Captures newly created HTML reports and archives them to /reports
        before the legacy script's cleanup trap deletes them.
        """
        tmp_dir = Path("/tmp")
        reports_dir = _resolve_reports_dir()
        seen_files: Dict[Path, int] = {}
        last_archived_size = 0
        captured_any = False

        while not stop_event.is_set():
            try:
                if tmp_dir.exists():
                    for f in tmp_dir.glob("*.html"):
                        try:
                            st = f.stat()
                            # Report must be written during the active task and contain body content
                            if st.st_mtime >= (task_start_time.timestamp() - 2) and st.st_size > 1024:
                                prev_size = seen_files.get(f, 0)
                                if st.st_size == prev_size and st.st_size != last_archived_size:
                                    # File size has stabilized (script finished writing HTML)
                                    ts_str = datetime.now().strftime("%Y-%m-%d_%H%M%S")
                                    target_file = reports_dir / f"multi_report_{ts_str}.html"
                                    shutil.copy2(f, target_file)
                                    last_archived_size = st.st_size
                                    captured_any = True
                                    self._emit_line(
                                        f"[*] Non-invasive archiver: Captured report from {f.name} -> {target_file.name}"
                                    )
                                else:
                                    seen_files[f] = st.st_size
                        except Exception:
                            pass
            except Exception as e:
                logger.debug(f"Report watcher poll exception: {e}")

            await asyncio.sleep(0.5)

        # Final sweep right after process exits in case file wasn't caught during sleep
        try:
            if not captured_any and tmp_dir.exists():
                for f in tmp_dir.glob("*.html"):
                    try:
                        st = f.stat()
                        if st.st_mtime >= (task_start_time.timestamp() - 2) and st.st_size > 1024:
                            ts_str = datetime.now().strftime("%Y-%m-%d_%H%M%S")
                            target_file = reports_dir / f"multi_report_{ts_str}.html"
                            shutil.copy2(f, target_file)
                            self._emit_line(
                                f"[*] Non-invasive archiver: Captured report on exit from {f.name} -> {target_file.name}"
                            )
                            break
                    except Exception:
                        pass
        except Exception:
            pass

    async def _run_real_subprocess(
        self,
        cmd: List[str],
        env: Optional[Dict[str, str]],
        cwd: Optional[str],
    ):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)

        stop_watcher = asyncio.Event()
        watcher_task = None

        # Start non-invasive report archiver if task runs multi_report
        cmd_str = " ".join(cmd).lower()
        if "multi_report" in cmd_str or "report" in self.active_task_name.lower():
            watcher_task = asyncio.create_task(
                self._watch_and_archive_reports(
                    stop_watcher, self.start_time or datetime.now()
                )
            )

        try:
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=full_env,
                cwd=cwd or "/app/legacy",
            )

            while True:
                line = await self.process.stdout.readline()
                if not line:
                    break
                self._emit_line(line.decode("utf-8", errors="replace"))

            await self.process.wait()
            self.exit_code = self.process.returncode

            if self.state != TaskState.ABORTED:
                self.state = (
                    TaskState.COMPLETED if self.exit_code == 0 else TaskState.FAILED
                )

        except Exception as e:
            logger.error(f"Execution error for task {self.active_task_name}: {e}")
            self._emit_line(f"[ERROR] Exception during process execution: {e}")
            self.state = TaskState.FAILED
            self.exit_code = -1
        finally:
            # Stop watcher and flush any pending copy
            stop_watcher.set()
            if watcher_task:
                try:
                    await asyncio.wait_for(watcher_task, timeout=2.0)
                except Exception:
                    pass
            self._finish_task()

    async def _run_simulated_task(self, task_name: str):
        steps = [
            f"[INFO] Initializing {task_name} in SIMULATOR MODE...",
            "[INFO] Parsing virtual TrueNAS SCALE storage configuration...",
            "[INFO] Found 2 pools: 'tank' (ONLINE), 'backup-pool' (DEGRADED)",
            "[INFO] Querying SMART data for 4 storage devices...",
            "[INFO] /dev/sda: ADATA SP550 - SMART PASSED (Wear Level: 100%)",
            "[INFO] /dev/nvme3: Nextorage NEM-PA4TB - NVMe Health: OK",
            "[WARN] /dev/sdb: WDC WD40EFRX - 14 Reallocated Sectors detected!",
            "[INFO] /dev/sdc: Seagate Exos X16 - Helium Level: 100% OK",
            "[INFO] Compiling HTML report structure...",
            "[SUCCESS] Generated HTML report at: /reports/multi_report_simulated.html",
            "[SUCCESS] Task execution completed with code 0",
        ]

        try:
            for step in steps:
                if self.state == TaskState.ABORTED:
                    break
                self._emit_line(step)
                await asyncio.sleep(0.8)

            if self.state != TaskState.ABORTED:
                self.state = TaskState.COMPLETED
                self.exit_code = 0
                self._generate_mock_report_file()
        except Exception as e:
            self._emit_line(f"[SIMULATOR ERROR] {e}")
            self.state = TaskState.FAILED
        finally:
            self._finish_task()

    def _finish_task(self):
        end_time = datetime.now()
        duration = (end_time - (self.start_time or end_time)).total_seconds()
        self._emit_line("============================================================")
        self._emit_line(
            f"[*] Task Ended: {self.active_task_name} | State: {self.state} | Duration: {duration:.1f}s"
        )
        self._emit_line("============================================================")
        self.process = None

    async def abort_task(self):
        if self.state != TaskState.RUNNING:
            return

        self._emit_line("[!] ABORT SIGNAL RECEIVED: Terminating process...")
        self.state = TaskState.ABORTED

        if self.process:
            try:
                self.process.send_signal(signal.SIGINT)
                for _ in range(10):
                    if self.process.returncode is not None:
                        break
                    await asyncio.sleep(0.5)

                if self.process.returncode is None:
                    self._emit_line("[!] Sending SIGTERM...")
                    self.process.terminate()
                    await asyncio.sleep(1.0)

                if self.process.returncode is None:
                    self._emit_line("[!] Force killing process with SIGKILL...")
                    self.process.kill()

            except ProcessLookupError:
                pass
            except Exception as e:
                self._emit_line(f"[!] Error while aborting: {e}")

    def _generate_mock_report_file(self):
        reports_dir = _resolve_reports_dir()
        report_path = reports_dir / "multi_report_simulated.html"
        html_content = f"""<!DOCTYPE html>
<html>
<head><title>Simulated Report</title></head>
<body style="background:#0f172a;color:#f8fafc;padding:20px;font-family:sans-serif;">
    <h1>Multi-Report Storage Status (Simulated)</h1>
    <p>Generated: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</p>
</body>
</html>"""
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(html_content)


supervisor = TaskSupervisor()
