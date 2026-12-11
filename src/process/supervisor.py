"""
src/process/supervisor.py
Manages background process execution, persistent diagnostic burn-ins,
PID tracking, process group termination, and live log streaming.
Handles ASCII backspaces (\\x08 / \\b), carriage returns (\\r), and newlines (\\n)
to maintain an in-place active terminal line (e.g. badblocks progress) alongside
permanent milestone logs and session files.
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
        self.active_line: str = ""
        self._last_milestone_pct: float = -1.0
        self.log_file_path: Path = PERSISTENT_LOG_PATH
        self.log_buffer: deque = deque(maxlen=max_buffer_lines)
        self._log_listeners: List[Callable[[str], None]] = []

    def register_listener(self, callback: Callable[[str], None]) -> None:
        if callback not in self._log_listeners:
            self._log_listeners.append(callback)

    def unregister_listener(self, callback: Callable[[str], None]) -> None:
        if callback in self._log_listeners:
            self._log_listeners.remove(callback)

    def _emit_line(self, line: str) -> None:
        clean_line = line.rstrip("\r\n").strip()
        if not clean_line:
            return

        # Parse live progress indicators (badblocks percentage or dd passes)
        m_bb = re.search(r'([0-9\.]+% done[^\r\n\x08]*)', clean_line)
        if m_bb:
            self.current_progress = m_bb.group(1).strip()
        else:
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

    def _handle_in_place_update(self, current_str: str, disk_log) -> None:
        """Processes in-place status lines from badblocks or dd."""
        clean = current_str.strip()
        if not clean:
            return

        self.active_line = clean

        # Extract percentage, elapsed time, and error counters
        m_bb = re.search(r'([0-9\.]+% done[^\r\n\x08]*)', clean)
        if m_bb:
            self.current_progress = m_bb.group(1).strip()
        else:
            m_pct = re.search(r'([0-9\.]+)%\s*done', clean)
            if m_pct:
                self.current_progress = f"{m_pct.group(1)}%"

        # Milestone Logging: Log whole percentages (e.g. 1.00%, 2.00%) to permanent history
        m_pct = re.search(r'([0-9\.]+)%\s*done', clean)
        if m_pct:
            try:
                pct_val = float(m_pct.group(1))
                if int(pct_val) > self._last_milestone_pct:
                    self._last_milestone_pct = int(pct_val)
                    milestone_msg = f"[*] Progress: {clean}"
                    disk_log.write(milestone_msg + "\n")
                    disk_log.flush()
                    self._emit_line(milestone_msg)
            except ValueError:
                pass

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
        self.active_line = ""
        self._last_milestone_pct = -1.0

        # Initialize persistent disk log file
        try:
            self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_file_path, "w", encoding="utf-8") as f:
                f.write(f"=== MultiReport Diagnostic Log: {task_name} ===\n")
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
    ) -> None:
        full_env = os.environ.copy()
        if env:
            full_env.update(env)

        full_env["PYTHONUNBUFFERED"] = "1"

        try:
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

            char_buffer: List[str] = []
            with open(self.log_file_path, "a", encoding="utf-8", errors="replace") as disk_log:
                while True:
                    chunk = await self.process.stdout.read(64)
                    if not chunk:
                        remaining = "".join(char_buffer).strip()
                        if remaining:
                            disk_log.write(remaining + "\n")
                            disk_log.flush()
                            self._emit_line(remaining)
                        break

                    decoded = chunk.decode("utf-8", errors="replace")
                    for char in decoded:
                        if char == "\n":
                            line = "".join(char_buffer).strip()
                            char_buffer = []
                            self.active_line = ""
                            if line:
                                disk_log.write(line + "\n")
                                disk_log.flush()
                                self._emit_line(line)
                        elif char == "\r":
                            line = "".join(char_buffer)
                            char_buffer = []
                            if line.strip():
                                self._handle_in_place_update(line, disk_log)
                        elif char in ("\x08", "\b"):
                            if char_buffer:
                                char_buffer.pop()
                        else:
                            char_buffer.append(char)
                            current_line = "".join(char_buffer)
                            # Update live active prompt line when progress keywords appear
                            if any(k in current_line for k in ("% done", "Checking for bad blocks", "Pass")):
                                self._handle_in_place_update(current_line, disk_log)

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

    async def _run_simulated_task(self, task_name: str) -> None:
        steps = [
            f"[INFO] Initializing {task_name} in SIMULATOR MODE...",
            "[INFO] Querying simulated block devices and pool health...",
            "Checking for bad blocks (read-only test):  10.00% done, 0:01 elapsed. (0/0/0 errors)",
            "Checking for bad blocks (read-only test):  50.00% done, 0:03 elapsed. (0/0/0 errors)",
            "Checking for bad blocks (read-only test): 100.00% done, 0:05 elapsed. (0/0/0 errors)",
            "[SUCCESS] Task execution completed with code 0",
        ]
        try:
            for step in steps:
                if self.state == TaskState.ABORTED:
                    break
                if "% done" in step:
                    self.active_line = step
                    self.current_progress = step.split(":", 1)[1].strip()
                else:
                    self.active_line = ""
                    self._emit_line(step)
                await asyncio.sleep(1.0)

            if self.state != TaskState.ABORTED:
                self.state = TaskState.COMPLETED
                self.exit_code = 0
        except Exception as e:
            self._emit_line(f"[SIMULATOR ERROR] {e}")
            self.state = TaskState.FAILED
        finally:
            self._finish_task()

    def _finish_task(self) -> None:
        end_time = datetime.now()
        duration = (end_time - (self.start_time or end_time)).total_seconds()
        self.active_line = ""
        self._emit_line("============================================================")
        self._emit_line(
            f"[*] Task Ended: {self.active_task_name} | State: {self.state} | "
            f"Exit Code: {self.exit_code} | Duration: {duration:.1f}s"
        )
        self._emit_line("============================================================")
        self.process = None
        self.pid = None

    async def abort_task(self) -> None:
        """Cleanly aborts the running process group and terminates children."""
        if self.state != TaskState.RUNNING:
            return

        self._emit_line("[!] ABORT SIGNAL RECEIVED: Terminating process tree...")
        self.state = TaskState.ABORTED
        self.active_line = ""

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


supervisor = TaskSupervisor()
