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
import html
import signal
import shutil
import asyncio
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List
from collections import deque
from dataclasses import dataclass, field

from src.core.selftest.coordinator import SelfTestCoordinator
from src.core.selftest.models import DriveTestTarget
from src.utils.report_files import ensure_report_subdirectory, write_report_text_atomic

logger = logging.getLogger("multireport.process.supervisor")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PERSISTENT_LOG_PATH = Path("/tmp/diag_active_task.log")


class TaskState:
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    UNVERIFIED = "UNVERIFIED"


def _resolve_diag_reports_dir(configured_dir: str = "") -> Path:
    """Resolves persistent diagnostics reports directory under /reports/diagnostics."""
    if configured_dir:
        from src.core.reporting.generator import _resolve_reports_dir
        reports_dir = _resolve_reports_dir(configured_dir)
    elif Path("/reports").exists() and os.access("/reports", os.W_OK):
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
    report_output_directory: str = ""
    is_simulated: bool = False
    test_command_accepted: bool = False
    selftest_target: Optional[DriveTestTarget] = None
    selftest_coordinator: Optional[SelfTestCoordinator] = None
    selftest_verified: bool = False
    start_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    monitor_started: float = field(default_factory=time.monotonic)
    abort_requested: bool = False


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
        report_output_directory: str = "",
        selftest_target: Optional[DriveTestTarget] = None,
        selftest_coordinator: Optional[SelfTestCoordinator] = None,
    ) -> bool:
        """Executes a diagnostic task asynchronously with persistent file logging."""
        routine = self._determine_routine_type(task_name, cmd)
        if device in self.active_tasks and self.active_tasks[device].state == TaskState.RUNNING:
            self._emit_line(f"[ERROR] A diagnostic task is already running on /dev/{device}.")
            return False
        start_time = datetime.now()

        task = DiagnosticDriveTask(
            device=device,
            device_path=(
                selftest_target.device_path if selftest_target else
                f"/dev/{device}" if device not in ("default", "system") else ""
            ),
            task_name=task_name,
            routine_type=routine,
            serial=serial,
            model=model,
            capacity_human=capacity,
            report_output_directory=report_output_directory,
            is_simulated=is_simulated,
            selftest_target=selftest_target,
            selftest_coordinator=selftest_coordinator,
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

        report = self._archive_diagnostic_report(task)
        if report is None:
            task.state = TaskState.FAILED
            task.exit_code = -1
            task.end_time = datetime.now()
            self._emit_line("[ERROR] Diagnostic report could not be saved; task not started.", task=task)
            return False
        task.report_path = report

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
        report_output_directory: str = "",
        selftest_coordinator: Optional[SelfTestCoordinator] = None,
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
                report_output_directory=report_output_directory,
                selftest_target=param.get("selftest_target"),
                selftest_coordinator=selftest_coordinator,
            )
            if ok:
                started_count += 1

        return started_count

    @staticmethod
    def _selftest_type(task: DiagnosticDriveTask) -> Optional[str]:
        try:
            if task.routine_type == "smart_test":
                value = task.cmd[task.cmd.index("-t") + 1].lower()
                return value if value in ("short", "long") else None
            if task.routine_type == "nvme_test":
                value = task.cmd[task.cmd.index("-s") + 1]
                return {"1": "short", "2": "long"}.get(value)
        except (ValueError, IndexError):
            pass
        return None

    @staticmethod
    def _latest_selftest_entry(signature: str) -> str:
        if not signature:
            return ""
        try:
            data = json.loads(signature)
        except ValueError:
            return signature.splitlines()[0]
        if isinstance(data, list):
            latest = next(
                (entry for entry in data if isinstance(entry, dict)
                 and ("Self test code" in entry or "self_test_code" in entry)),
                None,
            )
            return json.dumps(latest, sort_keys=True) if latest is not None else ""
        if isinstance(data, dict) and data:
            key = min(data, key=lambda item: int(item.rsplit("_", 1)[1]))
            return json.dumps(data[key], sort_keys=True)
        return ""

    async def _poll_smart_self_test(
        self, task: DiagnosticDriveTask, test_type: str, baseline: str,
    ) -> None:
        coordinator = task.selftest_coordinator
        target = task.selftest_target
        if coordinator is None or target is None:
            raise RuntimeError("Protocol-aware self-test monitoring is unavailable.")

        baseline_entry = self._latest_selftest_entry(baseline)
        consecutive_errors = 0
        short_seconds = (
            target.smart_short_duration_min * 60
            if target.smart_short_duration_min and target.smart_short_duration_min > 0
            else coordinator.config.short_completion_delay_seconds
        )
        short_deadline = task.monitor_started + max(50, short_seconds + 60)
        while task.state == TaskState.RUNNING:
            try:
                await asyncio.wait_for(task.stop_event.wait(), timeout=4 if test_type == "short" else 15)
                return
            except asyncio.TimeoutError:
                pass
            async with task.start_lock:
                if task.state != TaskState.RUNNING:
                    return
                try:
                    state, message, progress, signature = await coordinator._read_test_state(target, test_type)
                    consecutive_errors = 0
                except (OSError, ValueError, RuntimeError) as exc:
                    consecutive_errors += 1
                    if consecutive_errors >= 5:
                        raise RuntimeError(f"Self-test status query failed: {exc}") from exc
                    continue
                if state == "IN_PROGRESS":
                    active_type = coordinator._infer_test_type(message)
                    if active_type and active_type != test_type and not message.lower().startswith("waiting for"):
                        task.state = TaskState.UNVERIFIED
                        task.current_progress = f"A different self-test is running: {message}"
                        self._emit_line(f"[!] {task.current_progress}", task=task)
                        return
                    old_progress = task.current_progress
                    if progress is not None:
                        task.progress_pct = progress
                        task.current_progress = f"Running ({100 - progress:.0f}% Remaining)"
                    else:
                        task.current_progress = message
                    if (task.current_progress != old_progress
                            and self._archive_diagnostic_report(task) is None):
                        self._emit_line("[ERROR] Could not update the in-progress diagnostic report.", task=task)
                    if (not message.lower().startswith("waiting for")
                            or test_type == "long" or time.monotonic() < short_deadline):
                        continue
                    state = "UNVERIFIED"
                latest_entry = self._latest_selftest_entry(signature)
                expected_type = (
                    target.drive_type.upper() == "NVME"
                    or coordinator._infer_test_type(message) == test_type
                )
                if (state in ("PASSED", "FAILED", "ABORTED") and baseline_entry
                        and latest_entry and latest_entry != baseline_entry and expected_type):
                    task.selftest_verified = True
                    task.state = {
                        "PASSED": TaskState.COMPLETED,
                        "FAILED": TaskState.FAILED,
                        "ABORTED": TaskState.ABORTED,
                    }[state]
                    task.current_progress = message
                    task.progress_pct = 100.0
                    self._emit_line(f"[*] Drive self-test {state.lower()}: {message}", task=task)
                    return
                if state in ("PASSED", "FAILED", "ABORTED") and baseline_entry == latest_entry:
                    old_progress = task.current_progress
                    task.current_progress = "Waiting for a new self-test result."
                    if (task.current_progress != old_progress
                            and self._archive_diagnostic_report(task) is None):
                        self._emit_line("[ERROR] Could not update the in-progress diagnostic report.", task=task)
                    if test_type == "long" or time.monotonic() < short_deadline:
                        continue
                task.state = TaskState.UNVERIFIED
                task.current_progress = "Drive result could not be correlated with the pre-test log."
                self._emit_line(f"[!] {task.current_progress} {message}", task=task)
                return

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

        test_type = self._selftest_type(task)
        baseline = ""
        start_locked = False
        try:
            if test_type:
                await task.start_lock.acquire()
                start_locked = True
                if task.state != TaskState.RUNNING:
                    return
                if task.selftest_coordinator and task.selftest_target:
                    state, message, _, baseline = await task.selftest_coordinator._read_test_state(
                        task.selftest_target, test_type,
                    )
                    if task.abort_requested:
                        task.state = TaskState.ABORTED
                        task.current_progress = "Aborted before the drive test was started."
                        return
                    if state == "IN_PROGRESS" and not message.lower().startswith("waiting for"):
                        raise RuntimeError(f"A drive self-test is already in progress: {message}")
                    if not baseline:
                        self._emit_line(
                            "[!] No previous self-test log entry is available; the result may be unverified.",
                            task=task,
                        )
                if task.abort_requested:
                    task.state = TaskState.ABORTED
                    task.current_progress = "Aborted before the drive test was started."
                    return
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

            await task.process.wait()
            if task.process.returncode is None:
                raise RuntimeError("Diagnostic command exited without a return code.")
            task.exit_code = task.process.returncode

            smart_start = task.routine_type == "smart_test" and test_type is not None
            start_output = "\n".join(task.log_buffer).lower()
            smart_accepted = smart_start and (
                task.exit_code == 0
                or "testing has begun" in start_output
                or "test has begun" in start_output
            )
            nvme_accepted = task.routine_type == "nvme_test" and test_type is not None and task.exit_code == 0
            if smart_accepted or nvme_accepted:
                task.test_command_accepted = True
                task.current_progress = "Start command accepted; waiting for drive status."
                if self._archive_diagnostic_report(task) is None:
                    self._emit_line("[ERROR] Could not update the in-progress diagnostic report.", task=task)
                task.process = None
                task.pid = None
                if start_locked:
                    task.start_lock.release()
                    start_locked = False
                if test_type and task.selftest_coordinator and task.selftest_target:
                    task.monitor_started = time.monotonic()
                    await self._poll_smart_self_test(task, test_type, baseline)

            if task.state == TaskState.RUNNING:
                if task.exit_code != 0 and not task.test_command_accepted:
                    task.state = TaskState.FAILED
                elif task.routine_type in ("smart_test", "nvme_test"):
                    task.state = TaskState.UNVERIFIED
                    task.progress_pct = 0.0
                    task.current_progress = "Result unverified; the drive test may still be running."
                    self._emit_line(
                        "[!] Command completed, but the drive self-test result has not been independently verified.",
                        task=task,
                    )
                else:
                    task.state = TaskState.COMPLETED
                if task.state != TaskState.UNVERIFIED:
                    task.progress_pct = 100.0

        except Exception as e:
            logger.error(f"Execution error for task {task.task_name} on {task.device}: {e}")
            self._emit_line(f"[ERROR] Exception during execution: {e}", task=task)
            task.state = TaskState.UNVERIFIED if task.test_command_accepted else TaskState.FAILED
            if task.test_command_accepted:
                task.current_progress = "Result unverified; the drive test may still be running."
                task.progress_pct = 0.0
            task.exit_code = -1
        finally:
            if start_locked:
                task.start_lock.release()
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
        if report_file is None:
            self._emit_line("[ERROR] Could not update the diagnostic report after the task ended.", task=task)
        else:
            task.report_path = report_file

    def _archive_diagnostic_report(self, task: DiagnosticDriveTask) -> Optional[Path]:
        """Saves a permanent diagnostic report archive in /reports/diagnostics/ with descriptive naming."""
        try:
            reports_dir = (
                _resolve_diag_reports_dir(task.report_output_directory)
                if task.report_output_directory else _resolve_diag_reports_dir()
            )
            ts = (task.start_time or datetime.now()).strftime("%Y%m%d_%H%M%S_%f")
            clean_routine = task.routine_type or "surface_sweep"
            clean_sn = re.sub(r'[^\w\-]', '', task.serial) if task.serial else "unknown"

            report_name = f"diag_{clean_routine}_{task.device}_{clean_sn}_{ts}.html"
            report_path = task.report_path or reports_dir / report_name

            is_self_test = task.routine_type in ("smart_test", "nvme_test")
            if task.is_simulated:
                status_color = "#d97706"
                status_text = f"SIMULATED — no hardware test was performed ({task.state})."
            elif task.state == TaskState.RUNNING:
                status_color = "#d97706"
                status_text = (
                    "Test command accepted; waiting for a verified result."
                    if task.test_command_accepted else "Task submitted; command has not yet been verified."
                )
            elif is_self_test and task.state == TaskState.COMPLETED and task.selftest_verified:
                status_color = "#16a34a"
                status_text = "Drive self-test passed; a new matching result was found in the drive log."
            elif is_self_test and task.state in (TaskState.FAILED, TaskState.ABORTED) and task.selftest_verified:
                status_color = "#dc2626"
                status_text = f"Drive self-test {task.state.lower()}; a new matching result was found in the drive log."
            elif is_self_test and task.state in (TaskState.COMPLETED, TaskState.UNVERIFIED):
                status_color = "#d97706"
                status_text = "Command completed; drive self-test result is not independently verified and may still be running."
            elif task.state == TaskState.COMPLETED and not task.bad_blocks_found and not task.dmesg_errors:
                status_color = "#16a34a"
                status_text = "VERIFIED CLEAN (0 Errors)"
            else:
                status_color = "#dc2626"
                status_text = f"{task.state} (Exit Code: {task.exit_code})"
            bad_blocks_html = ", ".join(map(str, task.bad_blocks_found)) if task.bad_blocks_found else "None (0 Bad Blocks Detected)"
            dmesg_html = (
                "Kernel messages are collected when the task ends."
                if task.state == TaskState.RUNNING else
                "<br>".join(html.escape(line) for line in task.dmesg_errors) if task.dmesg_errors else
                "Zero kernel I/O or link degradation events recorded during test."
            )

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
            duration_seconds = (
                max(0.0, (datetime.now() - task.start_time).total_seconds())
                if task.state == TaskState.RUNNING and task.start_time else task.duration_seconds
            )
            duration_label = (
                "Elapsed when report saved" if task.state == TaskState.RUNNING else
                "Monitored task duration" if is_self_test else "Total Test Duration"
            )

            html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Diagnostic Report — /dev/{html.escape(task.device)} ({html.escape(routine_label)})</title>
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background: #f8fafc; padding: 25px; color: #0f172a; line-height: 1.5;">
  <div style="max-width: 860px; margin: 0 auto; background: white; padding: 28px; border: 1px solid #cbd5e1; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.05);">
    <div style="border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: center;">
      <div>
        <h2 style="margin: 0; color: #0284c7; font-size: 20px;">MultiReport Studio — Drive Diagnostic Report</h2>
        <div style="font-size: 12px; color: #64748b; margin-top: 4px;">Routine: <strong>{html.escape(routine_label)}</strong></div>
      </div>
      <span style="background: {status_color}; color: white; padding: 6px 14px; border-radius: 4px; font-weight: bold; font-size: 12px;">{task.state}</span>
    </div>

    <table style="width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 24px;">
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; width: 220px; color: #475569;">Target Device:</td><td style="padding: 6px 0; font-family: monospace; font-weight: bold; color: #0284c7;">/dev/{html.escape(task.device)} ({html.escape(task.model or 'Unknown Model')})</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Serial Number:</td><td style="padding: 6px 0; font-family: monospace; color: #0f172a;">{html.escape(task.serial or '—')}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Capacity:</td><td style="padding: 6px 0; color: #0f172a;">{html.escape(task.capacity_human or '—')}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Diagnostic Routine:</td><td style="padding: 6px 0; font-weight: 600; color: #0f172a;">{html.escape(routine_label)}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Execution Result:</td><td style="padding: 6px 0; font-weight: bold; color: {status_color};">{status_text}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">{duration_label}:</td><td style="padding: 6px 0; font-family: monospace; color: #0f172a;">{duration_seconds / 3600:.2f} hours ({duration_seconds:.1f} seconds)</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Progress:</td><td style="padding: 6px 0;">{html.escape(task.current_progress or 'Not available')}</td></tr>
      <tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 6px 0; font-weight: bold; color: #475569;">Bad Blocks Detected:</td><td style="padding: 6px 0; font-weight: bold; color: {'#dc2626' if task.bad_blocks_found else '#16a34a'};">{bad_blocks_html}</td></tr>
      <tr><td style="padding: 6px 0; font-weight: bold; color: #475569;">Command Executed:</td><td style="padding: 6px 0; font-family: monospace; font-size: 11px; color: #64748b;">{html.escape(' '.join(task.cmd))}</td></tr>
    </table>

    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; font-size: 14px; margin-top: 20px;">Kernel Hardware Telemetry (dmesg)</h3>
    <pre style="background: #0f172a; color: #38bdf8; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto; max-height: 180px;">{dmesg_html}</pre>

    <h3 style="color: #334155; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; font-size: 14px; margin-top: 24px;">Command Execution Session Log</h3>
    <pre style="background: #0f172a; color: #4ade80; padding: 12px; border-radius: 6px; font-size: 11px; overflow-x: auto; max-height: 420px; font-family: monospace;">{html.escape(chr(10).join(task.log_buffer))}</pre>

    <div style="text-align: center; font-size: 11px; color: #94a3b8; border-top: 1px solid #e2e8f0; padding-top: 12px; margin-top: 24px;">
      Generated by MultiReport Studio Native Diagnostic Appliance &bull; {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    </div>
  </div>
</body>
</html>"""
            write_report_text_atomic(report_path, reports_dir.parent, html_content)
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

        task.abort_requested = True
        async with task.start_lock:
            if task.state != TaskState.RUNNING:
                return
            self._emit_line(f"[!] ABORT SIGNAL: Terminating task on /dev/{device}...", task=task)
            if self._selftest_type(task) and not task.is_simulated and task.test_command_accepted:
                dev_p = task.device_path or f"/dev/{device}"
                command = (
                    ["nvme", "device-self-test", dev_p, "-s", "0xf"]
                    if task.routine_type == "nvme_test" else ["smartctl", "-X", dev_p]
                )
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    _, stderr = await proc.communicate()
                    if proc.returncode != 0:
                        raise RuntimeError(stderr.decode("utf-8", errors="replace").strip() or
                                           f"Abort command exited with code {proc.returncode}.")
                except (OSError, RuntimeError) as exc:
                    task.abort_requested = False
                    self._emit_line(f"[ERROR] Could not abort drive self-test: {exc}", task=task)
                    return
                task.state = TaskState.UNVERIFIED
                task.current_progress = "Abort command accepted; final drive result is unverified."
            else:
                task.state = TaskState.ABORTED
            task.active_line = ""
            task.stop_event.set()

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
                    if t.routine_type not in ("smart_test", "nvme_test"):
                        t.state = TaskState.COMPLETED if t.exit_code == 0 else TaskState.FAILED
                        t.progress_pct = 100.0

        return [t for t in self.active_tasks.values() if t.device not in ("system", "default")]

    def get_active_tasks(self) -> List[DiagnosticDriveTask]:
        return [t for t in self.get_all_tasks() if t.state == TaskState.RUNNING]

    def clear_finished_tasks(self) -> int:
        """Removes finished tasks from the matrix."""
        finished_keys = [
            k for k, t in self.active_tasks.items()
            if t.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.ABORTED, TaskState.UNVERIFIED)
        ]
        for k in finished_keys:
            del self.active_tasks[k]
        return len(finished_keys)


supervisor = TaskSupervisor()
