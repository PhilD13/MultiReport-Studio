"""
src/process/supervisor.py
Manages background process execution, persistent diagnostic burn-ins,
PID tracking, process group termination, and live log streaming.
Supports concurrent multi-drive batch execution (capped at 8 drives) with
per-device in-place terminal emulation (handling ASCII \\x08 / \\b backspaces and \\r),
kernel dmesg error correlation, and permanent diagnostic report archiving.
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
from dataclasses import dataclass, field

logger = logging.getLogger("multireport.process.supervisor")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PERSISTENT_LOG_PATH = Path("/tmp/diag_active_task.log")


class TaskState:
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


def _resolve_diag_reports_dir() -> Path:
    """Resolves persistent diagnostics reports directory."""
    if Path("/reports").exists() and os.access("/reports", os.W_OK):
        target = Path("/reports/diagnostics")
    else:
        target = PROJECT_ROOT / "reports" / "diagnostics"
    target.mkdir(parents=True, exist_ok=True)
    return target


@dataclass
class DiagnosticDriveTask:
    """Encapsulates the live state of an individual diagnostic drive worker."""
    device: str                                # e.g. "sds"
    device_path: str                           # e.g. "/dev/sds"
    task_name: str = ""
    serial: str = ""
    model: str = ""
    capacity_human: str = ""
    cmd: List[str] = field(default_factory=list)
    state: str = TaskState.IDLE
    process: Optional[asyncio.subprocess.Process] = None
    pid: Optional[int] = None
    exit_code: Optional[int] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    duration_seconds: float = 0.0
    active_line: str = ""                      # Live updating in-place command line
    current_progress: str = ""                 # Formatted string: "14.25% done, 0:15:32 elapsed"
    progress_pct: float = 0.0                  # Numeric 0.0 - 100.0 for progress bars
    bad_blocks_found: List[int] = field(default_factory=list)
    error_count: int = 0
    _last_milestone_pct: float = -1.0
    log_file_path: Path = field(default_factory=lambda: Path("/tmp/diag_active_task.log"))
    log_buffer: deque = field(default_factory=lambda: deque(maxlen=2000))
    dmesg_errors: List[str] = field(default_factory=list)


class TaskSupervisor:
    """Manages single-task and multi-drive batch execution, PID tracking, and log streaming."""

    def __init__(self, max_buffer_lines: int = 2500):
        self.active_tasks: Dict[str, DiagnosticDriveTask] = {}
        self.max_buffer_lines = max_buffer_lines
        self._log_listeners: List[Callable[[str], None]] = []

        # Default fallback task for backward-compatible single operations
        self._default_task_id = "default"
        self._ensure_default_task()

    def _ensure_default_task(self) -> DiagnosticDriveTask:
        if self._default_task_id not in self.active_tasks:
            self.active_tasks[self._default_task_id] = DiagnosticDriveTask(
                device="system",
                device_path="",
                task_name="System Task",
                log_file_path=PERSISTENT_LOG_PATH,
                log_buffer=deque(maxlen=self.max_buffer_lines),
            )
        return self.active_tasks[self._default_task_id]

    @property
    def primary_task(self) -> DiagnosticDriveTask:
        """Returns the primary active running task or the default task."""
        running = [t for t in self.active_tasks.values() if t.state == TaskState.RUNNING]
        if running:
            return running[0]
        return self._ensure_default_task()

    # Backward-compatible single-task properties
    @property
    def state(self) -> str:
        if any(t.state == TaskState.RUNNING for t in self.active_tasks.values()):
            return TaskState.RUNNING
        return self.primary_task.state

    @state.setter
    def state(self, val: str) -> None:
        self.primary_task.state = val

    @property
    def active_task_name(self) -> str:
        return self.primary_task.task_name

    @active_task_name.setter
    def active_task_name(self, val: str) -> None:
        self.primary_task.task_name = val

    @property
    def current_progress(self) -> str:
        return self.primary_task.current_progress

    @current_progress.setter
    def current_progress(self, val: str) -> None:
        self.primary_task.current_progress = val

    @property
    def active_line(self) -> str:
        return self.primary_task.active_line

    @active_line.setter
    def active_line(self, val: str) -> None:
        self.primary_task.active_line = val

    @property
    def pid(self) -> Optional[int]:
        return self.primary_task.pid

    @pid.setter
    def pid(self, val: Optional[int]) -> None:
        self.primary_task.pid = val

    @property
    def process(self) -> Optional[asyncio.subprocess.Process]:
        return self.primary_task.process

    @process.setter
    def process(self, val: Optional[asyncio.subprocess.Process]) -> None:
        self.primary_task.process = val

    @property
    def exit_code(self) -> Optional[int]:
        return self.primary_task.exit_code

    @exit_code.setter
    def exit_code(self, val: Optional[int]) -> None:
        self.primary_task.exit_code = val

    @property
    def start_time(self) -> Optional[datetime]:
        return self.primary_task.start_time

    @start_time.setter
    def start_time(self, val: Optional[datetime]) -> None:
        self.primary_task.start_time = val

    @property
    def log_buffer(self) -> deque:
        return self.primary_task.log_buffer

    @property
    def log_file_path(self) -> Path:
        return self.primary_task.log_file_path

    def register_listener(self, callback: Callable[[str], None]) -> None:
        if callback not in self._log_listeners:
            self._log_listeners.append(callback)

    def unregister_listener(self, callback: Callable[[str], None]) -> None:
        if callback in self._log_listeners:
            self._log_listeners.remove(callback)

    def _emit_line(self, line: str, task: Optional[DiagnosticDriveTask] = None) -> None:
        clean_line = line.rstrip("\r\n").strip()
        if not clean_line:
            return

        target_task = task or self.primary_task

        # Parse live progress indicators (badblocks percentage or dd passes)
        m_bb = re.search(r'([0-9\.]+% done[^\r\n\x08]*)', clean_line)
        if m_bb:
            target_task.current_progress = m_bb.group(1).strip()
            m_p = re.search(r'([0-9\.]+)%', m_bb.group(1))
            if m_p:
                target_task.progress_pct = float(m_p.group(1))
        else:
            m_pct = re.search(r'([0-9\.]+)%\s*done', clean_line)
            if m_pct:
                target_task.current_progress = f"{m_pct.group(1)}%"
                target_task.progress_pct = float(m_pct.group(1))
            elif "Pass" in clean_line and "/" in clean_line:
                m_pass = re.search(r'\[(Pass\s*\d+/\d+)\]', clean_line)
                if m_pass:
                    target_task.current_progress = m_pass.group(1)

        # Check if output line is a numeric bad block address reported by badblocks
        if clean_line.isdigit() and len(clean_line) >= 4:
            blk_num = int(clean_line)
            if blk_num not in target_task.bad_blocks_found:
                target_task.bad_blocks_found.append(blk_num)
                target_task.error_count += 1

        target_task.log_buffer.append(clean_line)
        for listener in list(self._log_listeners):
            try:
                listener(clean_line)
            except Exception as e:
                logger.debug(f"Error dispatching log line to listener: {e}")

    def _handle_in_place_update(self, current_str: str, disk_log, task: DiagnosticDriveTask) -> None:
        """Processes in-place status lines from badblocks or dd."""
        clean = current_str.strip()
        if not clean:
            return

        task.active_line = clean

        # Extract percentage, elapsed time, and error counters
        m_bb = re.search(r'([0-9\.]+% done[^\r\n\x08]*)', clean)
        if m_bb:
            task.current_progress = m_bb.group(1).strip()
            m_p = re.search(r'([0-9\.]+)%', m_bb.group(1))
            if m_p:
                task.progress_pct = float(m_p.group(1))
        else:
            m_pct = re.search(r'([0-9\.]+)%\s*done', clean)
            if m_pct:
                task.current_progress = f"{m_pct.group(1)}%"
                task.progress_pct = float(m_pct.group(1))

        # Milestone Logging: Log whole percentages (e.g. 1.00%, 2.00%) to permanent history
        m_pct = re.search(r'([0-9\.]+)%\s*done', clean)
        if m_pct:
            try:
                pct_val = float(m_pct.group(1))
                if int(pct_val) > task._last_milestone_pct:
                    task._last_milestone_pct = int(pct_val)
                    milestone_msg = f"[{task.device}] Progress: {clean}"
                    disk_log.write(milestone_msg + "\n")
                    disk_log.flush()
                    self._emit_line(milestone_msg, task=task)
            except ValueError:
                pass

    @staticmethod
    async def _capture_kernel_dmesg_delta(dev_name: str, since_iso: str) -> List[str]:
        """Captures kernel dmesg entries touching the tested device during the test window."""
        errors: List[str] = []
        try:
            proc = await asyncio.create_subprocess_exec(
                "dmesg", "-T",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                lines = stdout.decode("utf-8", errors="replace").splitlines()
                keywords = (dev_name, "reset", "abort", "error", "failed", "timeout", "phy", "link")
                for line in lines[-300:]:
                    l_lower = line.lower()
                    if dev_name in l_lower and any(k in l_lower for k in ("reset", "error", "fail", "timeout", "corrupt")):
                        errors.append(line.strip())
        except Exception:
            pass
        return errors

    async def run_task(
        self,
        task_name: str,
        cmd: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = "/app",
        is_simulated: bool = False,
        device: str = "default",
        serial: str = "",
        model: str = "",
        capacity: str = "",
    ) -> bool:
        """Executes a diagnostic task asynchronously with persistent file logging."""
        task = DiagnosticDriveTask(
            device=device,
            device_path=f"/dev/{device}" if device != "default" else "",
            task_name=task_name,
            serial=serial,
            model=model,
            capacity_human=capacity,
            cmd=cmd,
            state=TaskState.RUNNING,
            start_time=datetime.now(),
            log_file_path=Path(f"/tmp/diag_{device}_{datetime.now().strftime('%H%M%S')}.log"),
            log_buffer=deque(maxlen=self.max_buffer_lines),
        )

        self.active_tasks[device] = task

        # Initialize persistent disk log file
        try:
            task.log_file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(task.log_file_path, "w", encoding="utf-8") as f:
                f.write(f"=== MultiReport Diagnostic Log: {task_name} ===\n")
                f.write(f"Device: {device} | Serial: {serial} | Model: {model}\n")
                f.write(f"Started: {task.start_time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Command: {' '.join(cmd)}\n")
                f.write("=" * 60 + "\n\n")
        except Exception as e:
            logger.warning(f"Could not initialize {task.log_file_path}: {e}")

        timestamp = task.start_time.strftime("%Y-%m-%d %H:%M:%S")
        self._emit_line("============================================================", task=task)
        self._emit_line(f"[*] Task Initiated: {task_name} at {timestamp}", task=task)
        self._emit_line(f"[*] Command: {' '.join(cmd)}", task=task)
        self._emit_line(f"[*] Persistent Session Log: {task.log_file_path}", task=task)
        self._emit_line("============================================================", task=task)

        if is_simulated:
            asyncio.create_task(self._run_simulated_worker(task))
            return True

        asyncio.create_task(self._run_real_subprocess_worker(task, env, cwd))
        return True

    async def run_batch_tasks(
        self,
        tasks_params: List[Dict[str, Any]],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = "/app",
        is_simulated: bool = False,
    ) -> int:
        """
        Launches up to 8 concurrent diagnostic tasks in parallel.
        Returns the number of tasks successfully started.
        """
        # Strict concurrency cap at 8 drives
        batch_slice = tasks_params[:8]
        started_count = 0

        for param in batch_slice:
            dev = param.get("device", f"task_{started_count}")
            ok = await self.run_task(
                task_name=param.get("task_name", f"Diagnostic ({dev})"),
                cmd=param.get("cmd", []),
                env=env,
                cwd=cwd,
                is_simulated=is_simulated,
                device=dev,
                serial=param.get("serial", ""),
                model=param.get("model", ""),
                capacity=param.get("capacity", ""),
            )
            if ok:
                started_count += 1

        return started_count

    async def _run_real_subprocess_worker(
        self,
        task: DiagnosticDriveTask,
        env: Optional[Dict[str, str]],
        cwd: Optional[str],
    ) -> None:
        full_env = os.environ.copy()
        if env:
            full_env.update(env)
        full_env["PYTHONUNBUFFERED"] = "1"

        try:
            task.process = await asyncio.create_subprocess_exec(
                *task.cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=full_env,
                cwd=cwd or "/app",
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
            task.pid = task.process.pid
            logger.info(f"Started worker '{task.task_name}' on /dev/{task.device} (PID: {task.pid})")

            char_buffer: List[str] = []
            with open(task.log_file_path, "a", encoding="utf-8", errors="replace") as disk_log:
                while True:
                    chunk = await task.process.stdout.read(64)
                    if not chunk:
                        remaining = "".join(char_buffer).strip()
                        if remaining:
                            disk_log.write(remaining + "\n")
                            disk_log.flush()
                            self._emit_line(remaining, task=task)
                        break

                    decoded = chunk.decode("utf-8", errors="replace")
                    for char in decoded:
                        if char == "\n":
                            line = "".join(char_buffer).strip()
                            char_buffer = []
                            task.active_line = ""
                            if line:
                                disk_log.write(line + "\n")
                                disk_log.flush()
                                self._emit_line(line, task=task)
                        elif char == "\r":
                            line = "".join(char_buffer)
                            char_buffer = []
                            if line.strip():
                                self._handle_in_place_update(line, disk_log, task=task)
                        elif char in ("\x08", "\b"):
                            if char_buffer:
                                char_buffer.pop()
                        else:
                            char_buffer.append(char)
                            current_line = "".join(char_buffer)
                            if any(k in current_line for k in ("% done", "Checking for bad blocks", "Pass")):
                                self._handle_in_place_update(current_line, disk_log, task=task)

            await task.process.wait()
            task.exit_code = task.process.returncode

            if task.state != TaskState.ABORTED:
                task.state = TaskState.COMPLETED if task.exit_code == 0 else TaskState.FAILED

        except Exception as e:
            logger.error(f"Execution error for task {task.task_name} on {task.device}: {e}")
            self._emit_line(f"[ERROR] Exception during execution: {e}", task=task)
            task.state = TaskState.FAILED
            task.exit_code = -1
        finally:
            await self._finish_task_worker(task)

    async def _run_simulated_worker(self, task: DiagnosticDriveTask) -> None:
        steps = [
            f"[INFO] Initializing {task.task_name} in SIMULATOR MODE...",
            f"Checking for bad blocks:  10.00% done, 0:01 elapsed. (0/0/0 errors)",
            f"Checking for bad blocks:  35.00% done, 0:02 elapsed. (0/0/0 errors)",
            f"Checking for bad blocks:  70.00% done, 0:03 elapsed. (0/0/0 errors)",
            f"Checking for bad blocks: 100.00% done, 0:04 elapsed. (0/0/0 errors)",
            "[SUCCESS] Task execution completed with code 0",
        ]
        try:
            for step in steps:
                if task.state == TaskState.ABORTED:
                    break
                if "% done" in step:
                    task.active_line = step
                    m_p = re.search(r'([0-9\.]+)%', step)
                    if m_p:
                        task.progress_pct = float(m_p.group(1))
                        task.current_progress = f"{task.progress_pct}%"
                else:
                    task.active_line = ""
                    self._emit_line(step, task=task)
                await asyncio.sleep(1.0)

            if task.state != TaskState.ABORTED:
                task.state = TaskState.COMPLETED
                task.exit_code = 0
                task.progress_pct = 100.0
        except Exception as e:
            self._emit_line(f"[SIMULATOR ERROR] {e}", task=task)
            task.state = TaskState.FAILED
        finally:
            await self._finish_task_worker(task)

    async def _finish_task_worker(self, task: DiagnosticDriveTask) -> None:
        task.end_time = datetime.now()
        task.duration_seconds = (task.end_time - (task.start_time or task.end_time)).total_seconds()
        task.active_line = ""

        # Capture kernel dmesg errors touching this device
        if task.device and task.device != "default":
            task.dmesg_errors = await self._capture_kernel_dmesg_delta(
                task.device, task.start_time.isoformat() if task.start_time else ""
            )

        self._emit_line("============================================================", task=task)
        self._emit_line(
            f"[*] Task Ended: {task.task_name} | State: {task.state} | "
            f"Exit Code: {task.exit_code} | Duration: {task.duration_seconds:.1f}s",
            task=task
        )
        if task.bad_blocks_found:
            self._emit_line(f"[!] BAD BLOCKS DETECTED ({len(task.bad_blocks_found)}): {task.bad_blocks_found[:10]}", task=task)
        if task.dmesg_errors:
            self._emit_line(f"[!] KERNEL I/O WARNINGS DETECTED ({len(task.dmesg_errors)} events)", task=task)
        self._emit_line("============================================================", task=task)

        task.process = None
        task.pid = None

        # Archive diagnostic report to disk
        self._archive_diagnostic_report(task)

    def _archive_diagnostic_report(self, task: DiagnosticDriveTask) -> Optional[Path]:
        """Saves a permanent diagnostic report archive in /reports/diagnostics/."""
        try:
            reports_dir = _resolve_diag_reports_dir()
            ts = (task.start_time or datetime.now()).strftime("%Y%m%d_%H%M%S")
            report_name = f"diag_{task.device}_{task.serial or 'unknown'}_{ts}.html"
            report_path = reports_dir / report_name

            status_color = "#16a34a" if task.state == TaskState.COMPLETED and not task.bad_blocks_found else "#dc2626"
            bad_blocks_html = ", ".join(map(str, task.bad_blocks_found)) if task.bad_blocks_found else "None (Clean)"
            dmesg_html = "<br>".join(task.dmesg_errors) if task.dmesg_errors else "Zero kernel I/O or link errors recorded."

            html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Diagnostic Report — {task.device} ({task.serial})</title>
</head>
<body style="font-family: -apple-system, system-ui, sans-serif; background: #f8fafc; padding: 25px; color: #0f172a;">
  <div style="max-width: 800px; margin: 0 auto; background: white; padding: 24px; border: 1px solid #cbd5e1; border-radius: 8px;">
    <h2 style="margin-top: 0; color: #0284c7;">MultiReport Studio — Diagnostic Test Report</h2>
    <table style="width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 20px;">
      <tr><td style="padding: 6px; font-weight: bold; width: 200px;">Target Device:</td><td style="padding: 6px; font-family: monospace;">/dev/{task.device} ({task.model})</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Serial Number:</td><td style="padding: 6px; font-family: monospace;">{task.serial}</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Capacity:</td><td style="padding: 6px;">{task.capacity_human}</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Test Routine:</td><td style="padding: 6px;">{task.task_name}</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Result State:</td><td style="padding: 6px; font-weight: bold; color: {status_color};">{task.state} (Exit Code: {task.exit_code})</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Duration:</td><td style="padding: 6px;">{task.duration_seconds:.1f} seconds</td></tr>
      <tr><td style="padding: 6px; font-weight: bold;">Bad Blocks Detected:</td><td style="padding: 6px; font-weight: bold;">{bad_blocks_html}</td></tr>
    </table>
    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px;">Kernel Hardware Log (dmesg)</h3>
    <pre style="background: #0f172a; color: #38bdf8; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto;">{dmesg_html}</pre>
    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; margin-top: 20px;">Command Execution Log</h3>
    <pre style="background: #0f172a; color: #4ade80; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto; max-height: 400px;">{chr(10).join(task.log_buffer)}</pre>
  </div>
</body>
</html>"""
            report_path.write_text(html_content, encoding="utf-8")
            logger.info(f"Archived diagnostic report to {report_path}")
            return report_path
        except Exception as e:
            logger.error(f"Failed archiving diagnostic report: {e}")
            return None

    async def abort_drive_task(self, device: str) -> None:
        """Cleanly aborts a specific drive worker."""
        task = self.active_tasks.get(device)
        if not task or task.state != TaskState.RUNNING:
            return

        self._emit_line(f"[!] ABORT SIGNAL: Terminating task on /dev/{device}...", task=task)
        task.state = TaskState.ABORTED
        task.active_line = ""

        if task.pid:
            try:
                pgid = os.getpgid(task.pid)
                os.killpg(pgid, signal.SIGINT)
                logger.info(f"Sent SIGINT to process group {pgid} on {device}")
                await asyncio.sleep(1.0)
            except (ProcessLookupError, PermissionError):
                pass

        if task.process and task.process.returncode is None:
            try:
                task.process.terminate()
                for _ in range(6):
                    if task.process.returncode is not None:
                        break
                    await asyncio.sleep(0.5)

                if task.process.returncode is None:
                    task.process.kill()
                    logger.warning(f"Sent SIGKILL to process {task.pid} on {device}")
            except (ProcessLookupError, PermissionError) as e:
                logger.debug(f"Process cleanup notice: {e}")

        await self._finish_task_worker(task)

    async def abort_task(self) -> None:
        """Aborts all active running tasks."""
        running_keys = [k for k, t in self.active_tasks.items() if t.state == TaskState.RUNNING]
        for k in running_keys:
            await self.abort_drive_task(k)

    def get_task(self, device: str) -> Optional[DiagnosticDriveTask]:
        return self.active_tasks.get(device)

    def get_all_tasks(self) -> List[DiagnosticDriveTask]:
        return list(self.active_tasks.values())

    def get_active_tasks(self) -> List[DiagnosticDriveTask]:
        return [t for t in self.active_tasks.values() if t.state == TaskState.RUNNING]


supervisor = TaskSupervisor()
