"""
src/process/supervisor.py
Manages background process execution, persistent diagnostic burn-ins,
PID tracking, process group termination, and live log streaming.
Supports concurrent multi-drive batch execution (capped at 8 drives) with
per-device in-place terminal emulation (handling ASCII \\x08 / \\b backspaces, \\r, and dd progress),
active S.M.A.R.T. self-test progress monitoring (preventing 1.9s premature exits),
kernel dmesg timestamp-filtered error correlation, and permanent diagnostic report archiving.
"""

import os
import re
import json
import signal
import shutil
import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List
from collections import deque
from dataclasses import dataclass, field

from src.utils.report_files import ensure_report_subdirectory, open_report_text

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
    """Resolves persistent diagnostics reports directory under /reports/diagnostics."""
    if Path("/reports").exists() and os.access("/reports", os.W_OK):
        reports_dir = Path("/reports")
    else:
        reports_dir = PROJECT_ROOT / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
    return ensure_report_subdirectory(reports_dir, "diagnostics")


@dataclass
class DiagnosticDriveTask:
    """Encapsulates the live state of an individual diagnostic drive worker."""
    device: str                                # e.g. "sds"
    device_path: str                           # e.g. "/dev/sds"
    task_name: str = ""
    routine_type: str = "surface_sweep"        # "rw_triage", "read_sweep", "burnin", "lba_slam", "lba_repair", "smart_test"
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
    report_path: Optional[Path] = None         # Path to generated HTML report in /reports/diagnostics/


class TaskSupervisor:
    """Manages single-task and multi-drive batch execution, PID tracking, and log streaming."""

    def __init__(self, max_buffer_lines: int = 2500):
        self.active_tasks: Dict[str, DiagnosticDriveTask] = {}
        self.max_buffer_lines = max_buffer_lines
        self._log_listeners: List[Callable] = []
        self._fallback_task = DiagnosticDriveTask(
            device="system",
            device_path="",
            task_name="System Task",
            log_file_path=PERSISTENT_LOG_PATH,
            log_buffer=deque(maxlen=self.max_buffer_lines),
        )

    @property
    def primary_task(self) -> DiagnosticDriveTask:
        """Returns the primary active running task or the fallback task."""
        running = [t for t in self.active_tasks.values() if t.state == TaskState.RUNNING and t.device not in ("system", "default")]
        if running:
            return running[0]
        completed = [t for t in self.active_tasks.values() if t.device not in ("system", "default")]
        if completed:
            return completed[0]
        return self._fallback_task

    @property
    def state(self) -> str:
        if any(t.state == TaskState.RUNNING for t in self.active_tasks.values() if t.device not in ("system", "default")):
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

    def register_listener(self, callback: Callable) -> None:
        if callback not in self._log_listeners:
            self._log_listeners.append(callback)

    def unregister_listener(self, callback: Callable) -> None:
        if callback in self._log_listeners:
            self._log_listeners.remove(callback)

    def _emit_line(self, line: str, task: Optional[DiagnosticDriveTask] = None) -> None:
        clean_line = line.rstrip("\r\n").strip()
        if not clean_line:
            return

        target_task = task or self.primary_task

        # 1. Parse badblocks live progress indicators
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

        # 2. Parse dd live progress indicators (e.g. "26677248 bytes (27 MB, 25 MiB) copied, 0.123 s, 216 MB/s")
        m_dd = re.search(r'(\d+)\s+bytes\s+\([^)]+\)\s+copied,\s+([0-9\.]+)\s*s,\s+([0-9\.]+\s+[KMGT]?B/s)', clean_line)
        if m_dd:
            copied_mb = round(int(m_dd.group(1)) / (1024 * 1024), 1)
            target_task.current_progress = f"{copied_mb} MB copied ({m_dd.group(3)})"
            target_task.progress_pct = 95.0

        # Check if output line is a numeric bad block address reported by badblocks
        if clean_line.isdigit() and len(clean_line) >= 4:
            blk_num = int(clean_line)
            if blk_num not in target_task.bad_blocks_found:
                target_task.bad_blocks_found.append(blk_num)
                target_task.error_count += 1

        target_task.log_buffer.append(clean_line)

        # Dispatch clean line and originating device name to listeners
        for listener in list(self._log_listeners):
            try:
                import inspect
                sig = inspect.signature(listener)
                if len(sig.parameters) >= 2:
                    listener(clean_line, target_task.device)
                else:
                    listener(clean_line)
            except Exception:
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

        # Extract badblocks percentage, elapsed time, and error counters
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

        # Extract dd progress lines
        m_dd = re.search(r'(\d+)\s+bytes\s+\([^)]+\)\s+copied,\s+([0-9\.]+)\s*s,\s+([0-9\.]+\s+[KMGT]?B/s)', clean)
        if m_dd:
            copied_mb = round(int(m_dd.group(1)) / (1024 * 1024), 1)
            task.current_progress = f"{copied_mb} MB copied ({m_dd.group(3)})"
            task.progress_pct = 95.0

        # Milestone Logging: Log whole percentages to permanent history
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
    async def _capture_kernel_dmesg_delta(dev_name: str, since_dt: Optional[datetime]) -> List[str]:
        """
        Captures kernel dmesg entries touching the tested device strictly within the test time window.
        Filters out historical errors from previous days or reboots.
        """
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
                cutoff_dt = (since_dt - timedelta(seconds=5)) if since_dt else None

                for line in lines:
                    l_lower = line.lower()
                    if dev_name not in l_lower:
                        continue
                    if not any(k in l_lower for k in ("reset", "error", "fail", "timeout", "corrupt", "medium", "unrecovered")):
                        continue

                    if cutoff_dt:
                        m_ts = re.match(r'^\[([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\]', line)
                        if m_ts:
                            try:
                                line_dt = datetime.strptime(m_ts.group(1), "%a %b %d %H:%M:%S %Y")
                                if line_dt < cutoff_dt:
                                    continue
                            except Exception:
                                pass

                    errors.append(line.strip())
        except Exception:
            pass
        return errors

    @staticmethod
    def _determine_routine_type(task_name: str, cmd: List[str]) -> str:
        """Derives a semantic routine type string from task name and command-line arguments."""
        cmd_str = " ".join(cmd).lower()
        name_lower = task_name.lower()

        # Prioritize targeted sector repair before checking for -w
        if "repair" in name_lower or "remap" in name_lower or ("seek=" in cmd_str and "oflag=direct" in cmd_str):
            return "lba_repair"
        elif "slam" in name_lower or "lba" in name_lower:
            return "lba_slam"
        elif re.search(r'\s-w(\s|$)', cmd_str) or "burn-in" in name_lower or "destructive" in name_lower:
            m_pass = re.search(r'-p\s*(\d+)', cmd_str)
            p_val = m_pass.group(1) if m_pass else "1"
            return f"burnin_{p_val}pass"
        elif re.search(r'\s-n(\s|$)', cmd_str) or "triage" in name_lower or "read-write" in name_lower:
            return "rw_triage"
        elif "smart" in name_lower or "smartctl" in cmd_str:
            return "smart_test"
        elif "nvme" in name_lower or "nvme" in cmd_str:
            return "nvme_test"
        return "read_sweep"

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
        routine = self._determine_routine_type(task_name, cmd)
        start_time = datetime.now()

        task = DiagnosticDriveTask(
            device=device,
            device_path=f"/dev/{device}" if device not in ("default", "system") else "",
            task_name=task_name,
            routine_type=routine,
            serial=serial,
            model=model,
            capacity_human=capacity,
            cmd=cmd,
            state=TaskState.RUNNING,
            start_time=start_time,
            log_file_path=Path(f"/tmp/diag_{device}_{start_time.strftime('%H%M%S')}.log"),
            log_buffer=deque(maxlen=self.max_buffer_lines),
        )

        self.active_tasks[device] = task

        # Initialize persistent disk log file
        try:
            task.log_file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(task.log_file_path, "w", encoding="utf-8") as f:
                f.write(f"=== MultiReport Diagnostic Log: {task_name} ===\n")
                f.write(f"Device: {device} | Serial: {serial} | Model: {model}\n")
                f.write(f"Routine: {routine}\n")
                f.write(f"Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Command: {' '.join(cmd)}\n")
                f.write("=" * 60 + "\n\n")
        except Exception as e:
            logger.warning(f"Could not initialize {task.log_file_path}: {e}")

        timestamp = start_time.strftime("%Y-%m-%d %H:%M:%S")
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

    async def _poll_smart_self_test(self, task: DiagnosticDriveTask) -> None:
        """
        Actively monitors a drive's internal S.M.A.R.T. self-test routine until microcode completes.
        Prevents premature exit and displays real-time progress percentages.
        """
        dev_path = task.device_path or f"/dev/{task.device}"
        is_short = "short" in task.task_name.lower() or "short" in task.routine_type
        poll_interval = 4 if is_short else 15

        self._emit_line(f"[*] Drive microcode accepted self-test command. Entering active progress monitor...", task=task)
        task.current_progress = "Self-test in progress on drive microcode..."
        task.progress_pct = 5.0

        consecutive_errors = 0
        while task.state == TaskState.RUNNING:
            await asyncio.sleep(poll_interval)

            if task.state == TaskState.ABORTED:
                self._emit_line(f"[*] Aborting S.M.A.R.T. self-test on {dev_path} (smartctl -X)...", task=task)
                proc_abort = await asyncio.create_subprocess_exec("smartctl", "-X", dev_path)
                await proc_abort.wait()
                break

            try:
                proc = await asyncio.create_subprocess_exec(
                    "smartctl", "-j", "-c", dev_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                out_json = json.loads(stdout.decode("utf-8", errors="replace"))

                st_data = out_json.get("ata_smart_data", {}).get("self_test", {})
                st_status = st_data.get("status", {})
                status_str = st_status.get("string", "")
                status_val = st_status.get("value", 0)

                # Fallback to smartctl -l selftest if -c lacked json details
                if not status_str:
                    proc_l = await asyncio.create_subprocess_exec(
                        "smartctl", "-l", "selftest", dev_path,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    stdout_l, _ = await proc_l.communicate()
                    text_l = stdout_l.decode("utf-8", errors="replace")

                    m_rem = re.search(r'(\d+)%\s+of\s+test\s+remaining', text_l, re.IGNORECASE)
                    if m_rem:
                        rem_pct = int(m_rem.group(1))
                        done_pct = max(5.0, 100.0 - rem_pct)
                        task.progress_pct = done_pct
                        task.current_progress = f"{done_pct:.0f}% done ({rem_pct}% remaining on microcode)"
                        task.active_line = f"Self-test in progress: {done_pct:.0f}% done ({rem_pct}% remaining)"
                        continue
                    elif "in progress" not in text_l.lower():
                        first_entry = ""
                        for line in text_l.splitlines():
                            if "# 1" in line:
                                first_entry = line.strip()
                                break
                        self._emit_line(f"[*] Self-test finished: {first_entry or 'Completed'}", task=task)
                        task.progress_pct = 100.0
                        task.exit_code = 0 if "error" not in (first_entry or "").lower() else 1
                        task.state = TaskState.COMPLETED if task.exit_code == 0 else TaskState.FAILED
                        break

                m_rem = re.search(r'(\d+)%', status_str)
                if m_rem and "remaining" in status_str.lower():
                    rem_pct = int(m_rem.group(1))
                    done_pct = max(5.0, 100.0 - rem_pct)
                    task.progress_pct = done_pct
                    task.current_progress = f"{done_pct:.0f}% done ({rem_pct}% remaining)"
                    task.active_line = f"Self-test in progress: {done_pct:.0f}% done ({rem_pct}% remaining)"
                elif "completed" in status_str.lower() or status_val == 0:
                    self._emit_line(f"[✓] S.M.A.R.T. self-test completed: {status_str}", task=task)
                    task.progress_pct = 100.0
                    task.exit_code = 0
                    task.state = TaskState.COMPLETED
                    break
                elif "failed" in status_str.lower() or "read failure" in status_str.lower():
                    self._emit_line(f"[!] S.M.A.R.T. self-test FAILED: {status_str}", task=task)
                    task.progress_pct = 100.0
                    task.exit_code = 1
                    task.state = TaskState.FAILED
                    break

            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors > 4:
                    self._emit_line(f"[*] Polling notice: {e}", task=task)
                    task.progress_pct = 100.0
                    task.state = TaskState.COMPLETED
                    break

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

            stdout = task.process.stdout
            if stdout is None:
                raise RuntimeError("Diagnostic worker stdout pipe was not created.")

            char_buffer: List[str] = []
            with open(task.log_file_path, "a", encoding="utf-8", errors="replace") as disk_log:
                while True:
                    try:
                        chunk = await asyncio.wait_for(stdout.read(64), timeout=3.0)
                    except asyncio.TimeoutError:
                        if task.process.returncode is not None:
                            break
                        continue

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
                            if any(k in current_line for k in ("% done", "Checking for bad blocks", "Pass", "bytes", "copied")):
                                self._handle_in_place_update(current_line, disk_log, task=task)

            try:
                await asyncio.wait_for(task.process.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                pass

            task.exit_code = task.process.returncode if task.process.returncode is not None else 0

            # If task is a SMART self-test and initiation was successful, enter active progress monitor!
            if task.routine_type == "smart_test" and task.exit_code == 0 and "-X" not in task.cmd:
                await self._poll_smart_self_test(task)

            if task.state != TaskState.ABORTED:
                task.state = TaskState.COMPLETED if task.exit_code == 0 else TaskState.FAILED
                task.progress_pct = 100.0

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

        # Capture kernel dmesg errors strictly within the active test time window
        if task.device and task.device not in ("default", "system"):
            task.dmesg_errors = await self._capture_kernel_dmesg_delta(
                task.device, task.start_time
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
            self._emit_line(f"[!] KERNEL I/O WARNINGS DETECTED ({len(task.dmesg_errors)} events during test):", task=task)
            for err_entry in task.dmesg_errors[-6:]:
                self._emit_line(f"    • {err_entry}", task=task)
        self._emit_line("============================================================", task=task)

        task.process = None
        task.pid = None

        # Archive permanent diagnostic report
        report_file = self._archive_diagnostic_report(task)
        task.report_path = report_file

    def _archive_diagnostic_report(self, task: DiagnosticDriveTask) -> Optional[Path]:
        """Saves a permanent diagnostic report archive in /reports/diagnostics/ with descriptive naming."""
        try:
            reports_dir = _resolve_diag_reports_dir()
            ts = (task.start_time or datetime.now()).strftime("%Y%m%d_%H%M%S")
            clean_routine = task.routine_type or "surface_sweep"
            clean_sn = re.sub(r'[^\w\-]', '', task.serial) if task.serial else "unknown"

            report_name = f"diag_{clean_routine}_{task.device}_{clean_sn}_{ts}.html"
            report_path = reports_dir / report_name

            status_color = "#16a34a" if task.state == TaskState.COMPLETED and not task.bad_blocks_found and not task.dmesg_errors else "#dc2626"
            status_text = "VERIFIED CLEAN (0 Errors)" if task.state == TaskState.COMPLETED and not task.bad_blocks_found and not task.dmesg_errors else f"{task.state} (Exit Code: {task.exit_code})"
            bad_blocks_html = ", ".join(map(str, task.bad_blocks_found)) if task.bad_blocks_found else "None (0 Bad Blocks Detected)"
            dmesg_html = "<br>".join(task.dmesg_errors) if task.dmesg_errors else "Zero kernel I/O or link degradation events recorded during test."

            routine_display_names = {
                "rw_triage": "In-Place Read-Write Triage (badblocks -nsv -f)",
                "read_sweep": "Non-Destructive Read Sweep (badblocks -sv -f)",
                "burnin_1pass": "Destructive Multi-Pass Burn-In (1 Pass, badblocks -wsv -f)",
                "burnin_2pass": "Destructive Multi-Pass Burn-In (2 Passes, badblocks -wsv -f)",
                "burnin_4pass": "Destructive Multi-Pass Burn-In (4 Passes, badblocks -wsv -f)",
                "lba_slam": "Focused LBA Read Slamming (Direct Unbuffered I/O)",
                "lba_repair": "4K-Aligned Targeted LBA Sector Repair (Direct Zero-Write Remap)",
                "smart_test": "S.M.A.R.T. Device Self-Test",
                "nvme_test": "NVMe Controller Device Self-Test",
            }
            routine_label = routine_display_names.get(clean_routine, task.task_name)

            html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Diagnostic Report — /dev/{task.device} ({routine_label})</title>
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background: #f8fafc; padding: 25px; color: #0f172a; line-height: 1.5;">
  <div style="max-width: 860px; margin: 0 auto; background: white; padding: 28px; border: 1px solid #cbd5e1; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.05);">
    <div style="border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: center;">
      <div>
        <h2 style="margin: 0; color: #0284c7; font-size: 20px;">MultiReport Studio — Drive Diagnostic Report</h2>
        <div style="font-size: 12px; color: #64748b; margin-top: 4px;">Routine: <strong>{routine_label}</strong></div>
      </div>
      <span style="background: {status_color}; color: white; padding: 6px 14px; border-radius: 4px; font-weight: bold; font-size: 12px;">{task.state}</span>
    </div>

    <table style="width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 24px;">
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; width: 220px; color: #475569;">Target Device:</td><td style="padding: 6px 0; font-family: monospace; font-weight: bold; color: #0284c7;">/dev/{task.device} ({task.model or 'Unknown Model'})</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Serial Number:</td><td style="padding: 6px 0; font-family: monospace; color: #0f172a;">{task.serial or '—'}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Capacity:</td><td style="padding: 6px 0; color: #0f172a;">{task.capacity_human or '—'}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Diagnostic Routine:</td><td style="padding: 6px 0; font-weight: 600; color: #0f172a;">{routine_label}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Execution Result:</td><td style="padding: 6px 0; font-weight: bold; color: {status_color};">{status_text}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Total Test Duration:</td><td style="padding: 6px 0; font-family: monospace; color: #0f172a;">{task.duration_seconds / 3600:.2f} hours ({task.duration_seconds:.1f} seconds)</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Bad Blocks Detected:</td><td style="padding: 6px 0; font-weight: bold; color: {'#dc2626' if task.bad_blocks_found else '#16a34a'};">{bad_blocks_html}</td></tr>
      <tr><td style="padding: 6px 0; font-weight: bold; color: #475569;">Command Executed:</td><td style="padding: 6px 0; font-family: monospace; font-size: 11px; color: #64748b;">{' '.join(task.cmd)}</td></tr>
    </table>

    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; font-size: 14px; margin-top: 20px;">Kernel Hardware Telemetry (dmesg)</h3>
    <pre style="background: #0f172a; color: #38bdf8; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto; max-height: 180px;">{dmesg_html}</pre>

    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; font-size: 14px; margin-top: 24px;">Command Execution Session Log</h3>
    <pre style="background: #0f172a; color: #4ade80; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto; max-height: 420px; font-family: monospace;">{chr(10).join(task.log_buffer)}</pre>

    <div style="text-align: center; font-size: 11px; color: #94a3b8; border-top: 1px solid #e2e8f0; padding-top: 12px; margin-top: 24px;">
      Generated by MultiReport Studio Native Diagnostic Appliance &bull; {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    </div>
  </div>
</body>
</html>"""
            with open_report_text(report_path, reports_dir.parent) as output:
                output.write(html_content)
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

        if task.routine_type == "smart_test":
            dev_p = task.device_path or f"/dev/{device}"
            try:
                proc = await asyncio.create_subprocess_exec("smartctl", "-X", dev_p)
                await proc.wait()
            except Exception:
                pass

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
        """Returns all real drive tasks, updating any processes that finished in the background."""
        for t in list(self.active_tasks.values()):
            if t.device in ("system", "default"):
                continue
            if t.state == TaskState.RUNNING and t.process:
                if t.process.returncode is not None:
                    t.exit_code = t.process.returncode
                    if t.routine_type != "smart_test":
                        t.state = TaskState.COMPLETED if t.exit_code == 0 else TaskState.FAILED
                        t.progress_pct = 100.0

        return [t for t in self.active_tasks.values() if t.device not in ("system", "default")]

    def get_active_tasks(self) -> List[DiagnosticDriveTask]:
        return [t for t in self.get_all_tasks() if t.state == TaskState.RUNNING]

    def clear_finished_tasks(self) -> int:
        """Removes finished (COMPLETED, FAILED, ABORTED) tasks from the matrix."""
        finished_keys = [
            k for k, t in self.active_tasks.items()
            if t.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.ABORTED)
        ]
        for k in finished_keys:
            del self.active_tasks[k]
        return len(finished_keys)


supervisor = TaskSupervisor()
