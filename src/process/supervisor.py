import os
import signal
import asyncio
import logging
from datetime import datetime
from typing import Optional, Callable, Dict, Any, List
from collections import deque

logger = logging.getLogger("multireport.process.supervisor")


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
        is_simulated: bool = False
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

    async def _run_real_subprocess(self, cmd: List[str], env: Optional[Dict[str, str]], cwd: Optional[str]):
        full_env = os.environ.copy()
        if env:
            full_env.update(env)

        try:
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=full_env,
                cwd=cwd or "/app/legacy"
            )

            while True:
                line = await self.process.stdout.readline()
                if not line:
                    break
                self._emit_line(line.decode("utf-8", errors="replace"))

            await self.process.wait()
            self.exit_code = self.process.returncode

            if self.state != TaskState.ABORTED:
                self.state = TaskState.COMPLETED if self.exit_code == 0 else TaskState.FAILED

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
            "[INFO] Parsing virtual TrueNAS SCALE storage configuration...",
            "[INFO] Found 2 pools: 'tank' (ONLINE), 'backup-pool' (DEGRADED)",
            "[INFO] Querying SMART data for 4 storage devices...",
            "[INFO] /dev/sda: ADATA SP550 - SMART PASSED (Wear Level: 100%)",
            "[INFO] /dev/nvme3: Nextorage NEM-PA4TB - NVMe Health: OK",
            "[WARN] /dev/sdb: WDC WD40EFRX - 14 Reallocated Sectors detected!",
            "[INFO] /dev/sdc: Seagate Exos X16 - Helium Level: 100% OK",
            "[INFO] Compiling HTML report structure...",
            "[SUCCESS] Generated HTML report at: /reports/multi_report_simulated.html",
            "[SUCCESS] Task execution completed with code 0"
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
        self._emit_line(f"[*] Task Ended: {self.active_task_name} | State: {self.state} | Duration: {duration:.1f}s")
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
        os.makedirs("/reports", exist_ok=True)
        report_path = "/reports/multi_report_simulated.html"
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
