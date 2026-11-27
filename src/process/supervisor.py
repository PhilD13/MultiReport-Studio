"""
src/process/supervisor.py
Manages background process execution, persistent diagnostic burn-ins,
PID tracking, process group termination, and live log streaming.
Handles both \r (carriage return) and \n (newline) delimiters so progress counters
(such as badblocks percentages and dd passes) stream to the UI in real time.
"""

import os
import re
import signal
import shutil
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List
from collections import deque

logger = logging.getLogger("multireport.process.supervisor")

PERSISTENT_LOG_PATH = Path("/tmp/diag_active_task.log")


class TaskState:
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


class TaskSupervisor:
    """Manages background task execution, PID tracking, and log streaming."""

    def __init__(self, max_buffer_lines: int = 2500):
        self.process: Optional[asyncio.subprocess.Process] = None
        self.pid: Optional[int] = None
        self.active_task_name: str = ""
        self.state: str = TaskState.IDLE
        self.start_time: Optional[datetime] = None
        self.exit_code: Optional[int] = None
        self.current_progress: str = ""
        self.log_file_path: Path = PERSISTENT_LOG_PATH
        self.log_buffer: deque = deque(maxlen=max_buffer_lines)
        self._log_listeners: List[Callable[[str], None]] = []

    def register_listener(self, callback: Callable[[str], None]):
        if callback not in self._log_listeners:
            self._log_listeners.append(callback)

    def unregister_listener(self, callback: Callable[[str], None]):
        if callback in self._log_listeners:
            self._log_listeners.remove(callback)

    def _emit_line(self, line: str):
        clean_line = line.rstrip("\r\n").strip()
        if not clean_line:
            return

        # Parse live progress indicators (badblocks percentage or dd passes)
        m_pct = re.search(r'([0-9\.]+)%\s*done', clean_line)
        if m_pct:
            self.current_progress = f"{m_pct.group(1)}%"
        elif "Pass" in clean_line and "/" in clean_line:
            m_pass = re.search(r'\[(Pass\s*\d+/\d+)\]', clean_line)
            if m_pass:
                self.current_progress = m_pass.group(1)

        self.log_buffer.append(clean_line)
        for listener in list(self._log_listeners):
            try:
                listener(clean_line)
            except Exception as e:
                logger.debug(f"Error dispatching log line to listener: {e}")

    async def run_task(
        self,
        task_name: str,
        cmd: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = "/app",
        is_simulated: bool = False,
    ) -> bool:
        """Executes a diagnostic task asynchronously with persistent file logging."""
        if self.state == TaskState.RUNNING:
            logger.warning("Attempted to start task while another task is active.")
            return False

        self.active_task_name = task_name
        self.state = TaskState.RUNNING
        self.start_time = datetime.now()
        self.exit_code = None
        self.current_progress = "0%"

        # Initialize persistent disk log file
        try:
            self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_file_path, "w", encoding="utf-8") as f:
                f.write(f"=== Multi-Report Diagnostic Log: {task_name} ===\n")
                f.write(f"Started: {self.start_time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Command: {' '.join(cmd)}\n")
                f.write("=" * 60 + "\n\n")
        except Exception as e:
            logger.warning(f"Could not initialize {self.log_file_path}: {e}")

        timestamp = self.start_time.strftime("%Y-%m-%d %H:%M:%S")
        self._emit_line("============================================================")
        self._emit_line(f"[*] Task Initiated: {task_name} at {timestamp}")
        self._emit_line(f"[*] Command: {' '.join(cmd)}")
        self._emit_line(f"[*] Persistent Session Log: {self.log_file_path}")
        self._emit_line("============================================================")

        if is_simulated:
            asyncio.create_task(self._run_simulated_task(task_name))
            return True

        asyncio.create_task(self._run_real_subprocess(cmd, env, cwd))
        return True

    async def _run_real_subprocess(
        self,
        cmd: List[str],
        env: Optional[Dict[str, str]],
        cwd: Optional[str],
    ):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)

        full_env["PYTHONUNBUFFERED"] = "1"

        try:
            # Launch in its own process session group (setsid) so killpg kills all children
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=full_env,
                cwd=cwd or "/app",
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
            self.pid = self.process.pid
            logger.info(f"Started task '{self.active_task_name}' (PID: {self.pid})")

            # Stream output reading on both \r (carriage return) and \n (newline) delimiters
            line_accumulator = ""
            with open(self.log_file_path, "a", encoding="utf-8", errors="replace") as disk_log:
                while True:
                    # Read small chunks to catch carriage-return progress pulses immediately
                    chunk = await self.process.stdout.read(128)
                    if not chunk:
                        if line_accumulator:
                            disk_log.write(line_accumulator + "\n")
                            disk_log.flush()
                            self._emit_line(line_accumulator)
                        break

                    decoded = chunk.decode("utf-8", errors="replace")
                    line_accumulator += decoded

                    while "\n" in line_accumulator or "\r" in line_accumulator:
                        idx_n = line_accumulator.find("\n")
                        idx_r = line_accumulator.find("\r")
                        if idx_n != -1 and idx_r != -1:
                            idx = min(idx_n, idx_r)
                        else:
                            idx = idx_n if idx_n != -1 else idx_r

                        segment = line_accumulator[:idx]
                        line_accumulator = line_accumulator[idx + 1:]

                        if segment.strip():
                            disk_log.write(segment + "\n")
                            disk_log.flush()
                            self._emit_line(segment)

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
            self._finish_task()

    async def _run_simulated_task(self, task_name: str):
        steps = [
            f"[INFO] Initializing {task_name} in SIMULATOR MODE...",
            "[INFO] Querying simulated block devices and pool health...",
            "[Pass 1/3] Direct read at LBA 142857216... SUCCESS (Read OK)",
            "[Pass 2/3] Direct read at LBA 142857216... SUCCESS (Read OK)",
            "[Pass 3/3] Direct read at LBA 142857216... SUCCESS (Read OK)",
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
            f"[*] Task Ended: {self.active_task_name} | State: {self.state} | "
            f"Exit Code: {self.exit_code} | Duration: {duration:.1f}s"
        )
        self._emit_line("============================================================")
        self.process = None
        self.pid = None

    async def abort_task(self):
        """Cleanly aborts the running process group and kills any background children."""
        if self.state != TaskState.RUNNING:
            return

        self._emit_line("[!] ABORT SIGNAL RECEIVED: Terminating process tree...")
        self.state = TaskState.ABORTED

        # Kill entire process group if PID exists
        if self.pid:
            try:
                pgid = os.getpgid(self.pid)
                os.killpg(pgid, signal.SIGINT)
                logger.info(f"Sent SIGINT to process group {pgid}")
                await asyncio.sleep(1.0)
            except (ProcessLookupError, PermissionError):
                pass

        if self.process and self.process.returncode is None:
            try:
                self.process.terminate()
                for _ in range(6):
                    if self.process.returncode is not None:
                        break
                    await asyncio.sleep(0.5)

                if self.process.returncode is None:
                    self.process.kill()
                    logger.warning(f"Sent SIGKILL to process {self.pid}")
            except (ProcessLookupError, PermissionError) as e:
                logger.debug(f"Process cleanup notice: {e}")

        self._finish_task()

    def _generate_mock_report_file(self) -> Path:
        """Generates a demo storage report in /reports for simulator mode preview."""
        reports_dir = Path("/reports")
        if not reports_dir.exists() or not os.access(reports_dir, os.W_OK):
            reports_dir = Path("./reports")
        reports_dir.mkdir(parents=True, exist_ok=True)

        demo_file = reports_dir / f"multi_report_demo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
        demo_html = """<!DOCTYPE html>
<html>
<head><title>Multi-Report Demo</title></head>
<body style="font-family: sans-serif; background: #f8fafc; padding: 20px;">
  <div style="max-width: 800px; margin: 0 auto; background: white; padding: 20px; border-radius: 8px; border: 1px solid #cbd5e1;">
    <h2 style="color: #0284c7;">Multi-Report Storage Manager - Demo Report</h2>
    <p>This is a simulated storage status report generated in Simulator Mode.</p>
    <p>All pools, S.M.A.R.T. metrics, and physical backplanes are healthy.</p>
  </div>
</body>
</html>"""
        demo_file.write_text(demo_html, encoding="utf-8")
        return demo_file


supervisor = TaskSupervisor()
