import tarfile
import asyncio
import json
import time
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, mock_open, patch

from src.config.manager import ConfigManager
from src.config.models import SystemConfig
from src.core.reporting.generator import ReportGenerator
from src.core.reporting.models import StorageReportSnapshot, SystemReportMeta
from src.core.selftest.coordinator import SelfTestCoordinator
from src.core.selftest.models import DriveTestTarget
from src.core.reporting.retention import (
    approve_report_retention,
    disable_report_retention,
    preview_report_pruning,
    prune_approved_reports,
)
from src.process.supervisor import DiagnosticDriveTask, TaskState, TaskSupervisor
from src.utils.report_files import (
    delete_report_files, ensure_report_subdirectory, match_reports_owner, open_report_text,
    write_report_text_atomic,
)
from src.utils.system_dump import SystemDumpGenerator


class TestReportOwnership(unittest.TestCase):
    def test_owner_uses_reports_directory_uid_and_gid(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            owner = reports_dir.stat()
            with (reports_dir / "report.html").open("w") as output:
                different_owner = SimpleNamespace(st_uid=owner.st_uid + 1, st_gid=owner.st_gid + 1)
                with (
                    patch("src.utils.report_files.os.fstat", return_value=different_owner),
                    patch("src.utils.report_files.os.fchown") as change_owner,
                ):
                    match_reports_owner(output.fileno(), reports_dir)
                    change_owner.assert_called_once_with(output.fileno(), owner.st_uid, owner.st_gid)

    def test_existing_file_is_not_truncated_when_ownership_fails(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            report = reports_dir / "report.html"
            report.write_text("existing report", encoding="utf-8")
            with patch("src.utils.report_files.match_reports_owner", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    open_report_text(report, reports_dir)
            self.assertEqual(report.read_text(encoding="utf-8"), "existing report")

    def test_existing_matching_owner_needs_no_privileged_chown(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            report = reports_dir / "report.html"
            with patch("src.utils.report_files.os.fchown", side_effect=AssertionError("unexpected chown")):
                with open_report_text(report, reports_dir) as output:
                    output.write("report")
            self.assertEqual(report.read_text(encoding="utf-8"), "report")

    def test_new_subdirectory_is_assigned_owner_existing_one_is_left_alone(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            with patch("src.utils.report_files.match_reports_owner") as match_owner:
                target = ensure_report_subdirectory(reports_dir, "diagnostics")
                self.assertEqual(match_owner.call_count, 1)
                self.assertEqual(match_owner.call_args.args[1], reports_dir)
                ensure_report_subdirectory(reports_dir, "diagnostics")
                self.assertEqual(match_owner.call_count, 1)
            self.assertTrue(target.is_dir())

    def test_failed_new_subdirectory_ownership_does_not_leave_directory(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            with patch("src.utils.report_files.match_reports_owner", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    ensure_report_subdirectory(reports_dir, "diagnostics")
            self.assertFalse((reports_dir / "diagnostics").exists())

    def test_diagnostic_report_uses_main_reports_directory_owner(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            diagnostics = reports_dir / "diagnostics"
            diagnostics.mkdir()
            task = DiagnosticDriveTask(device="sda", device_path="/dev/sda", state=TaskState.COMPLETED)
            with (
                patch("src.process.supervisor._resolve_diag_reports_dir", return_value=diagnostics),
                patch("src.utils.report_files.match_reports_owner", wraps=match_reports_owner) as match_owner,
            ):
                report = TaskSupervisor()._archive_diagnostic_report(task)
            self.assertIsNotNone(report)
            self.assertIn("Diagnostic Report", report.read_text(encoding="utf-8"))
            self.assertEqual(match_owner.call_args.args[1], reports_dir)

    def test_atomic_report_update_preserves_previous_report_if_replace_fails(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            report = reports_dir / "diag.html"
            report.write_text("previous")
            with patch("src.utils.report_files.os.replace", side_effect=OSError("denied")):
                with self.assertRaises(OSError):
                    write_report_text_atomic(report, reports_dir, "new")
            self.assertEqual(report.read_text(), "previous")
            self.assertEqual(list(reports_dir.glob(".diag-*.tmp")), [])


class TestDiagnosticReportLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_report_is_saved_before_simulated_worker_is_launched(self):
        supervisor = TaskSupervisor()
        with TemporaryDirectory() as directory:
            with (
                patch.object(supervisor, "_run_simulated_worker", new_callable=AsyncMock) as worker,
                patch("builtins.open", mock_open()),
            ):
                started = await supervisor.run_task(
                    "SMART LONG", ["smartctl", "-t", "long", "/dev/sda"], device="sda",
                    is_simulated=True, report_output_directory=directory,
                )
                self.assertTrue(started)
                report = supervisor.active_tasks["sda"].report_path
                self.assertIsNotNone(report)
                self.assertTrue(report.exists())
                self.assertIn("SIMULATED", report.read_text())
                await asyncio.sleep(0)
                worker.assert_awaited_once()

    async def test_unwritable_report_prevents_starting_a_diagnostic(self):
        supervisor = TaskSupervisor()
        with (
            patch.object(supervisor, "_archive_diagnostic_report", return_value=None),
            patch("builtins.open", mock_open()),
            patch("src.process.supervisor.asyncio.create_task") as create_task,
        ):
            started = await supervisor.run_task("SMART LONG", ["smartctl", "-t", "long", "/dev/sda"], device="sda")
        self.assertFalse(started)
        self.assertEqual(supervisor.active_tasks["sda"].state, TaskState.FAILED)
        self.assertTrue(any("report could not be saved" in line for line in supervisor.active_tasks["sda"].log_buffer))
        create_task.assert_not_called()

    async def test_reports_exist_during_and_after_manual_self_test(self):
        for routine, cmd, returncode, output in (
            ("smart_test", ["smartctl", "-t", "long", "/dev/sda"], 0, b"started\n"),
            ("smart_test", ["smartctl", "-t", "long", "/dev/sda"], 8, b"Testing has begun\n"),
            ("nvme_test", ["nvme", "device-self-test", "/dev/sda", "-s", "2"], 0, b"started\n"),
        ):
            with self.subTest(routine=routine, returncode=returncode), TemporaryDirectory() as directory:
                supervisor = TaskSupervisor()
                task = DiagnosticDriveTask(
                    device="sda", device_path="/dev/sda", routine_type=routine,
                    task_name="Example", cmd=cmd, state=TaskState.RUNNING,
                    start_time=datetime.now(), log_file_path=Path(directory) / "log",
                    report_output_directory=directory, model="<drive>",
                )
                task.report_path = supervisor._archive_diagnostic_report(task)
                self.assertIsNotNone(task.report_path)
                self.assertEqual(task.report_path.parent, Path(directory) / "diagnostics")
                initial = task.report_path.read_text()
                self.assertIn("command has not yet been verified", initial)
                self.assertIn("&lt;drive&gt;", initial)
                self.assertNotIn("VERIFIED CLEAN", initial)

                process = Mock(pid=42, returncode=returncode)
                process.stdout = Mock()
                process.stdout.read = AsyncMock(side_effect=[output, b""])
                process.wait = AsyncMock(return_value=returncode)

                with (
                    patch("src.process.supervisor.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)),
                    patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
                    patch.object(supervisor, "_archive_diagnostic_report", wraps=supervisor._archive_diagnostic_report) as archive,
                ):
                    await supervisor._run_real_subprocess_worker(task, None, directory)
                self.assertEqual(archive.call_count, 2)
                final = task.report_path.read_text()
                self.assertEqual(task.state, TaskState.UNVERIFIED)
                self.assertIn("result is not independently verified", final)
                self.assertNotIn("VERIFIED CLEAN", final)
                self.assertEqual(task.progress_pct, 0)
                self.assertIn("Monitored task duration", final)
                self.assertEqual(len(list((Path(directory) / "diagnostics").glob("diag_*.html"))), 1)

    async def test_simulator_report_never_claims_hardware_was_tested(self):
        with TemporaryDirectory() as directory:
            task = DiagnosticDriveTask(
                device="sda", device_path="/dev/sda", state=TaskState.RUNNING,
                is_simulated=True, report_output_directory=directory,
            )
            path = TaskSupervisor()._archive_diagnostic_report(task)
            self.assertIsNotNone(path)
            self.assertIn("SIMULATED", path.read_text())
            self.assertIn("no hardware test was performed", path.read_text())

    async def test_monitor_error_after_start_is_not_reported_as_drive_failure(self):
        with TemporaryDirectory() as directory:
            supervisor = TaskSupervisor()
            task = DiagnosticDriveTask(
                device="sda", device_path="/dev/sda", routine_type="smart_test",
                task_name="SMART long", cmd=["smartctl", "-t", "long", "/dev/sda"],
                state=TaskState.RUNNING, start_time=datetime.now(),
                log_file_path=Path(directory) / "log", report_output_directory=directory,
            )
            task.report_path = supervisor._archive_diagnostic_report(task)
            task.selftest_target = DriveTestTarget("sda", "/dev/sda", "serial", "model")
            task.selftest_coordinator = SelfTestCoordinator(Mock())
            task.selftest_coordinator._read_test_state = AsyncMock(
                return_value=("PASSED", "Short completed", 100.0, "# 1 Short completed")
            )
            process = Mock(pid=42, returncode=0)
            process.stdout = Mock()
            process.stdout.read = AsyncMock(side_effect=[b"Testing has begun\n", b""])
            process.wait = AsyncMock(return_value=0)
            with (
                patch("src.process.supervisor.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)),
                patch.object(supervisor, "_poll_smart_self_test", side_effect=RuntimeError("query failed")),
                patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
            ):
                await supervisor._run_real_subprocess_worker(task, None, directory)
            self.assertEqual(task.state, TaskState.UNVERIFIED)
            self.assertIn("result is not independently verified", task.report_path.read_text())
            self.assertTrue(any("query failed" in line for line in task.log_buffer))

    async def test_protocol_results_are_correlated_and_saved(self):
        baseline_ata = b"# 1  Short offline Completed without error 00% 100 -\n"
        active_ata = b"# 1  Extended offline Self-test routine in progress 60% 101 -\n"
        passed_ata = b"# 1  Extended offline Completed without error 00% 101 -\n"
        ata_idle = json.dumps({"ata_smart_data": {"self_test": {"status": {"string": "Completed"}}}}).encode()
        ata_active = json.dumps({"ata_smart_data": {"self_test": {"status": {
            "string": "Self-test routine in progress", "remaining_percent": 60,
        }}}}).encode()

        def sas(result, description):
            return json.dumps({"scsi_self_test_0": {
                "test": {"string": description},
                "result": {"value": result, "string": "Completed" if result == 0 else "Failure"},
                "remaining_percent": 60,
            }}).encode()

        def nvme(operation, result, hours):
            return json.dumps({
                "current_operation": operation,
                "current_completion": 40,
                "result": [{"self_test_code": 2, "self_test_result": result, "power_on_hours": hours}],
            }).encode()

        scenarios = (
            ("SATA", "HDD", "smart_test", ["smartctl", "-t", "long", "/dev/sda"],
             [ata_idle, baseline_ata, None, ata_active, active_ata, ata_idle, passed_ata],
             TaskState.COMPLETED),
            ("SAS", "HDD", "smart_test", ["smartctl", "-t", "long", "/dev/sda"],
             [sas(0, "Background short"), None, sas(15, "Background long"), sas(5, "Background long")],
             TaskState.FAILED),
            ("NVME", "NVME", "nvme_test", ["nvme", "device-self-test", "/dev/sda", "-s", "2"],
             [nvme(0, 0, 100), None, nvme(2, 0, 100), nvme(0, 0, 101)],
             TaskState.COMPLETED),
        )
        for interface, drive_type, routine, command, outputs, expected in scenarios:
            with self.subTest(interface=interface), TemporaryDirectory() as directory:
                supervisor = TaskSupervisor()
                target = DriveTestTarget("sda", "/dev/sda", "serial", "model", drive_type, interface)
                task = DiagnosticDriveTask(
                    device="sda", device_path="/dev/sda", routine_type=routine, cmd=command,
                    state=TaskState.RUNNING, start_time=datetime.now(),
                    log_file_path=Path(directory) / "log", report_output_directory=directory,
                    selftest_target=target, selftest_coordinator=SelfTestCoordinator(Mock()),
                )
                task.report_path = supervisor._archive_diagnostic_report(task)
                snapshots = []
                original_archive = supervisor._archive_diagnostic_report

                def save_snapshot(current):
                    path = original_archive(current)
                    if path:
                        snapshots.append(path.read_text())
                    return path

                def process_for(output):
                    process = Mock(pid=42, returncode=0)
                    process.communicate = AsyncMock(return_value=(output or b"", b""))
                    process.stdout = Mock()
                    process.stdout.read = AsyncMock(side_effect=[b"started\n", b""])
                    process.wait = AsyncMock(return_value=0)
                    return process

                with (
                    patch("src.process.supervisor.asyncio.create_subprocess_exec",
                          new=AsyncMock(side_effect=[process_for(output) for output in outputs])),
                    patch.object(task.stop_event, "wait", new=AsyncMock(side_effect=asyncio.TimeoutError)),
                    patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
                    patch.object(supervisor, "_archive_diagnostic_report", side_effect=save_snapshot),
                ):
                    await supervisor._run_real_subprocess_worker(task, None, directory)
                self.assertEqual(task.state, expected)
                self.assertTrue(task.selftest_verified)
                report_path = task.report_path
                assert report_path is not None
                report = report_path.read_text()
                self.assertIn(expected, report)
                self.assertIn("Drive self-test", report)
                self.assertTrue(any("Running (60% Remaining)" in snapshot for snapshot in snapshots))
                if expected == TaskState.COMPLETED:
                    self.assertIn("new matching result", report)

    async def test_stale_missing_and_failed_queries_never_verify_a_result(self):
        for baseline, result, expected_calls in (
            ("# 1 Short old", ("PASSED", "Short completed", 100, "# 1 Short old"), 1),
            ("", ("PASSED", "Short completed", 100, "# 1 Short new"), 1),
            ("# 1 Short old", RuntimeError("unreadable"), 5),
        ):
            with self.subTest(baseline=baseline, result=result), TemporaryDirectory() as directory:
                supervisor = TaskSupervisor()
                coordinator = SelfTestCoordinator(Mock())
                coordinator._read_test_state = AsyncMock(side_effect=result if isinstance(result, Exception) else None,
                                                          return_value=None if isinstance(result, Exception) else result)
                task = DiagnosticDriveTask(
                    device="sda", device_path="/dev/sda", state=TaskState.RUNNING,
                    selftest_coordinator=coordinator,
                    selftest_target=DriveTestTarget("sda", "/dev/sda", "serial", "model"),
                    report_output_directory=directory,
                    monitor_started=time.monotonic() - 3600,
                )
                with patch.object(task.stop_event, "wait", new=AsyncMock(side_effect=asyncio.TimeoutError)):
                    if isinstance(result, Exception):
                        with self.assertRaisesRegex(RuntimeError, "unreadable"):
                            await supervisor._poll_smart_self_test(task, "short", baseline)
                    else:
                        await supervisor._poll_smart_self_test(task, "short", baseline)
                        self.assertEqual(task.state, TaskState.UNVERIFIED)
                self.assertFalse(task.selftest_verified)
                self.assertEqual(coordinator._read_test_state.await_count, expected_calls)

    async def test_long_test_waits_for_a_new_result_without_a_short_timeout(self):
        with TemporaryDirectory() as directory:
            supervisor = TaskSupervisor()
            coordinator = SelfTestCoordinator(Mock())
            coordinator._read_test_state = AsyncMock(side_effect=[
                ("PASSED", "Extended completed", 100, "# 1 Extended old"),
                ("PASSED", "Extended completed", 100, "# 1 Extended new"),
            ])
            task = DiagnosticDriveTask(
                device="sda", device_path="/dev/sda", state=TaskState.RUNNING,
                selftest_coordinator=coordinator,
                selftest_target=DriveTestTarget("sda", "/dev/sda", "serial", "model"),
                report_output_directory=directory, monitor_started=time.monotonic() - 3600,
            )
            task.report_path = supervisor._archive_diagnostic_report(task)
            with patch.object(task.stop_event, "wait", new=AsyncMock(side_effect=asyncio.TimeoutError)):
                await supervisor._poll_smart_self_test(task, "long", "# 1 Extended old")
            self.assertEqual(task.state, TaskState.COMPLETED)
            self.assertEqual(coordinator._read_test_state.await_count, 2)

    async def test_nvme_abort_updates_report_once_and_failed_abort_keeps_monitoring(self):
        for returncode in (0, 1):
            with self.subTest(returncode=returncode), TemporaryDirectory() as directory:
                supervisor = TaskSupervisor()
                coordinator = SelfTestCoordinator(Mock())
                coordinator._read_test_state = AsyncMock(
                    return_value=("PASSED", "previous", 100, '[{"self_test_code": 2, "power_on_hours": 1}]')
                )
                task = DiagnosticDriveTask(
                    device="nvme0n1", device_path="/dev/nvme0n1", routine_type="nvme_test",
                    cmd=["nvme", "device-self-test", "/dev/nvme0n1", "-s", "2"],
                    state=TaskState.RUNNING, start_time=datetime.now(),
                    log_file_path=Path(directory) / "log", report_output_directory=directory,
                    selftest_coordinator=coordinator,
                    selftest_target=DriveTestTarget("nvme0n1", "/dev/nvme0n1", "serial", "model", "NVME", "NVME"),
                )
                supervisor.active_tasks[task.device] = task
                task.report_path = supervisor._archive_diagnostic_report(task)
                start = Mock(pid=42, returncode=0, stdout=Mock(read=AsyncMock(side_effect=[b"started\n", b""])),
                             wait=AsyncMock(return_value=0))
                abort = Mock(returncode=returncode, communicate=AsyncMock(return_value=(b"", b"abort failed")))
                with (
                    patch("src.process.supervisor.asyncio.create_subprocess_exec",
                          new=AsyncMock(side_effect=[start, abort])) as create_process,
                    patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
                ):
                    worker = asyncio.create_task(supervisor._run_real_subprocess_worker(task, None, directory))
                    for _ in range(1000):
                        if task.test_command_accepted or worker.done():
                            break
                        await asyncio.sleep(0)
                    self.assertTrue(task.test_command_accepted)
                    await supervisor.abort_drive_task(task.device)
                    self.assertEqual(create_process.call_args.args,
                                     ("nvme", "device-self-test", "/dev/nvme0n1", "-s", "0xf"))
                    if returncode:
                        self.assertEqual(task.state, TaskState.RUNNING)
                        task.state = TaskState.UNVERIFIED
                        task.stop_event.set()
                    await worker
                self.assertEqual(task.state, TaskState.UNVERIFIED)
                self.assertEqual(sum("Task Ended:" in line for line in task.log_buffer), 1)
                report_path = task.report_path
                assert report_path is not None
                self.assertIn("UNVERIFIED", report_path.read_text())

    async def test_existing_selftest_is_not_restarted(self):
        with TemporaryDirectory() as directory:
            supervisor = TaskSupervisor()
            coordinator = SelfTestCoordinator(Mock())
            coordinator._read_test_state = AsyncMock(
                return_value=("IN_PROGRESS", "Extended self-test in progress", 40, "old")
            )
            task = DiagnosticDriveTask(
                device="sda", device_path="/dev/sda", routine_type="smart_test",
                cmd=["smartctl", "-t", "short", "/dev/sda"], state=TaskState.RUNNING,
                start_time=datetime.now(), report_output_directory=directory,
                selftest_target=DriveTestTarget("sda", "/dev/sda", "serial", "model"),
                selftest_coordinator=coordinator,
            )
            task.report_path = supervisor._archive_diagnostic_report(task)
            with (
                patch("src.process.supervisor.asyncio.create_subprocess_exec", new=AsyncMock()) as create_process,
                patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
            ):
                await supervisor._run_real_subprocess_worker(task, None, directory)
            create_process.assert_not_awaited()
            self.assertEqual(task.state, TaskState.FAILED)
            report_path = task.report_path
            assert report_path is not None
            self.assertIn("already in progress", report_path.read_text())

    async def test_abort_during_baseline_prevents_starting_the_drive_test(self):
        with TemporaryDirectory() as directory:
            supervisor = TaskSupervisor()
            coordinator = SelfTestCoordinator(Mock())
            baseline_started = asyncio.Event()
            release_baseline = asyncio.Event()

            async def read_baseline(*args):
                baseline_started.set()
                await release_baseline.wait()
                return "PASSED", "Short completed", 100, "# 1 Short old"

            coordinator._read_test_state = AsyncMock(side_effect=read_baseline)
            task = DiagnosticDriveTask(
                device="sda", device_path="/dev/sda", routine_type="smart_test",
                cmd=["smartctl", "-t", "short", "/dev/sda"], state=TaskState.RUNNING,
                start_time=datetime.now(), report_output_directory=directory,
                selftest_target=DriveTestTarget("sda", "/dev/sda", "serial", "model"),
                selftest_coordinator=coordinator,
            )
            supervisor.active_tasks[task.device] = task
            task.report_path = supervisor._archive_diagnostic_report(task)
            with (
                patch("src.process.supervisor.asyncio.create_subprocess_exec", new=AsyncMock()) as create_process,
                patch.object(supervisor, "_capture_kernel_dmesg_delta", new=AsyncMock(return_value=[])),
            ):
                worker = asyncio.create_task(supervisor._run_real_subprocess_worker(task, None, directory))
                await baseline_started.wait()
                abort = asyncio.create_task(supervisor.abort_drive_task(task.device))
                await asyncio.sleep(0)
                release_baseline.set()
                await asyncio.gather(worker, abort)
            create_process.assert_not_awaited()
            self.assertEqual(task.state, TaskState.ABORTED)

    async def test_nvme_worker_is_not_finished_by_start_command_and_unverified_can_be_cleared(self):
        supervisor = TaskSupervisor()
        task = DiagnosticDriveTask(
            device="nvme0n1", device_path="/dev/nvme0n1", routine_type="nvme_test",
            state=TaskState.RUNNING, process=Mock(returncode=0),
        )
        supervisor.active_tasks[task.device] = task
        supervisor.get_all_tasks()
        self.assertEqual(task.state, TaskState.RUNNING)
        task.state = TaskState.UNVERIFIED
        self.assertEqual(supervisor.clear_finished_tasks(), 1)


class TestReportOutputIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_storage_report_uses_configured_reports_directory_owner(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            generator = ReportGenerator.__new__(ReportGenerator)
            generator.config_mgr = SimpleNamespace(config=SimpleNamespace(
                system=SystemConfig(report_output_directory=directory),
                notifications=SimpleNamespace(email_on_alarm_only=False),
                smart_selftest=SimpleNamespace(long_test_mode=1),
            ))
            snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"))
            generator.collector = SimpleNamespace(collect_snapshot=AsyncMock(return_value=snapshot))
            generator.compiler = SimpleNamespace(compile_html=Mock(return_value="<html>report</html>"))
            with patch("src.utils.report_files.match_reports_owner", wraps=match_reports_owner) as match_owner:
                report, _, _, _ = await generator.generate_report()
            self.assertEqual(report.read_text(encoding="utf-8"), "<html>report</html>")
            self.assertEqual(match_owner.call_args.args[1], reports_dir)

    async def test_support_bundle_uses_reports_directory_owner(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            staging = reports_dir / "staging"
            config_mgr = SimpleNamespace(config=SimpleNamespace(
                system=SimpleNamespace(report_output_directory=directory),
                model_dump_json=Mock(return_value="{}"),
            ))
            hal = SimpleNamespace(get_disks=AsyncMock(return_value=[]))
            process = SimpleNamespace(communicate=AsyncMock(return_value=(b"diagnostics", b"")))

            def resolve_path(value):
                if str(value).startswith("/tmp/diag_dump_"):
                    return staging
                return Path(value)

            with (
                patch("src.utils.system_dump.Path", side_effect=resolve_path),
                patch("src.utils.system_dump.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)),
                patch("src.utils.report_files.match_reports_owner", wraps=match_reports_owner) as match_owner,
            ):
                archive = await SystemDumpGenerator.create_dump(config_mgr, hal)
            self.assertEqual(match_owner.call_args.args[1], reports_dir)
            with tarfile.open(archive, "r:gz") as bundle:
                self.assertTrue(any(name.endswith("zpool_status_v.txt") for name in bundle.getnames()))
            self.assertFalse(staging.exists())


class TestReportDeletion(unittest.TestCase):
    def test_deletes_only_report_files_inside_the_reports_directory(self):
        with TemporaryDirectory() as directory:
            reports = Path(directory) / "reports"
            (reports / "diagnostics").mkdir(parents=True)
            report = reports / "diagnostics" / "diag_smart.html"
            report.write_text("x")
            outside = Path(directory) / "outside.html"
            outside.write_text("x")
            (reports / "link.html").symlink_to(outside)

            for unsafe in ("../outside.html", "link.html"):
                with self.assertRaises(ValueError):
                    delete_report_files(reports, ["diagnostics/diag_smart.html", unsafe])
            self.assertTrue(report.exists() and outside.exists())

            deleted = delete_report_files(reports, ["diagnostics/diag_smart.html", "already_gone.html"])
            self.assertEqual(deleted, 1)
            self.assertFalse(report.exists())


class TestReportRetention(unittest.TestCase):
    def test_disabling_persists_keep_all_and_preserves_reports(self):
        with TemporaryDirectory() as directory:
            reports = Path(directory)
            manager = ConfigManager(user_file=reports / "config.json", base_file=reports / "missing.json")
            config = manager.config.system
            config.report_output_directory = directory
            config.report_retention_count = 1
            config.report_retention_approved_directory = str(reports.resolve())
            config.report_retention_approved_count = 1
            self.assertTrue(manager.save())
            old = reports / "multi_report_2026-01-01_080000.html"
            new = reports / "multi_report_2026-01-02_080000.html"
            old.write_text("old")
            new.write_text("new")

            disable_report_retention(manager)
            reloaded = ConfigManager(user_file=reports / "config.json", base_file=reports / "missing.json")
            self.assertEqual(reloaded.config.system.report_retention_count, 0)
            self.assertIsNone(prune_approved_reports(reloaded.config.system, reports, new))
            self.assertTrue(old.exists())

    def test_failed_disable_restores_approval(self):
        config = SystemConfig(
            report_retention_count=60,
            report_retention_approved_count=60,
            report_retention_approved_directory="/reports",
        )
        manager = Mock(spec=ConfigManager)
        manager.config = SimpleNamespace(system=config)
        manager.save.return_value = False

        with self.assertRaisesRegex(RuntimeError, "Could not save"):
            disable_report_retention(manager)
        self.assertEqual(config.report_retention_count, 60)
        self.assertEqual(config.report_retention_approved_count, 60)
        self.assertEqual(config.report_retention_approved_directory, "/reports")

    def test_preview_and_approval_only_delete_old_storage_reports(self):
        with TemporaryDirectory() as directory:
            reports = Path(directory)
            for day in range(1, 5):
                (reports / f"multi_report_2026-01-0{day}_080000.html").write_text("report")
            diagnostics = reports / "diagnostics"
            diagnostics.mkdir()
            diagnostic = diagnostics / "diag_test.html"
            diagnostic.write_text("diagnostic")
            unrelated = reports / "multi_report_notes.html"
            unrelated.write_text("notes")
            link = reports / "multi_report_2026-01-01_070000.html"
            link.symlink_to(diagnostic)
            config = SystemConfig(report_output_directory=directory, report_retention_count=2)
            manager = Mock(spec=ConfigManager)
            manager.config = SimpleNamespace(system=config)
            manager.save.return_value = True

            preview = preview_report_pruning(reports, 2)
            self.assertEqual([item.name for item in preview], [
                "multi_report_2026-01-02_080000.html",
                "multi_report_2026-01-01_080000.html",
            ])
            self.assertEqual(len(list(reports.glob("multi_report_2026*.html"))), 5)
            self.assertEqual(approve_report_retention(manager, reports, 2, preview), 2)
            manager.save.assert_called_once()
            self.assertTrue(diagnostic.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(link.is_symlink())
            self.assertTrue((reports / "multi_report_2026-01-03_080000.html").exists())
            self.assertTrue((reports / "multi_report_2026-01-04_080000.html").exists())

    def test_approval_rejects_stale_preview_and_failed_save(self):
        with TemporaryDirectory() as directory:
            reports = Path(directory)
            old = reports / "multi_report_2026-01-01_080000.html"
            old.write_text("old")
            (reports / "multi_report_2026-01-02_080000.html").write_text("new")
            config = SystemConfig(report_output_directory=directory, report_retention_count=1)
            manager = Mock(spec=ConfigManager)
            manager.config = SimpleNamespace(system=config)
            manager.save.return_value = False
            preview = preview_report_pruning(reports, 1)

            old.write_text("changed")
            with self.assertRaisesRegex(RuntimeError, "changed since preview"):
                approve_report_retention(manager, reports, 1, preview)
            manager.save.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "Could not save"):
                approve_report_retention(manager, reports, 1, preview_report_pruning(reports, 1))
            self.assertTrue(old.exists())
            self.assertEqual(config.report_retention_approved_directory, "")

    def test_pruning_requires_matching_approval_and_preserves_new_report(self):
        with TemporaryDirectory() as directory, TemporaryDirectory() as other:
            reports = Path(directory)
            new_report = reports / "multi_report_2025-01-01_080000.html"
            new_report.write_text("newly generated")
            future = reports / "multi_report_2026-01-01_080000.html"
            future.write_text("future")
            config = SystemConfig(report_retention_count=1)
            self.assertIsNone(prune_approved_reports(config, reports, new_report))
            config.report_retention_approved_count = 1
            config.report_retention_approved_directory = str(Path(other).resolve())
            self.assertIsNone(prune_approved_reports(config, reports, new_report))
            config.report_retention_approved_directory = str(reports.resolve())
            config.report_retention_count = 2
            self.assertIsNone(prune_approved_reports(config, reports, new_report))
            config.report_retention_count = 0
            self.assertIsNone(prune_approved_reports(config, reports, new_report))
            config.report_retention_count = 1
            self.assertEqual(prune_approved_reports(config, reports, new_report), 1)
            self.assertTrue(new_report.exists())
            self.assertFalse(future.exists())


class TestReportRetentionIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_report_save_prunes_only_after_approval_and_reports_errors(self):
        with TemporaryDirectory() as directory:
            reports = Path(directory)
            old = reports / "multi_report_2000-01-01_080000.html"
            old.write_text("old")
            config = SystemConfig(report_output_directory=directory, report_retention_count=1)
            generator = ReportGenerator.__new__(ReportGenerator)
            manager = SimpleNamespace(config=SimpleNamespace(
                system=config,
                notifications=SimpleNamespace(email_on_alarm_only=False),
                smart_selftest=SimpleNamespace(long_test_mode=1),
            ))
            snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"))
            collector = SimpleNamespace(collect_snapshot=AsyncMock(return_value=snapshot))
            compiler = SimpleNamespace(compile_html=Mock(return_value="<html>report</html>"))

            with (
                patch.object(generator, "config_mgr", manager, create=True),
                patch.object(generator, "collector", collector, create=True),
                patch.object(generator, "compiler", compiler, create=True),
            ):
                report, _, _, status = await generator.generate_report()
                self.assertTrue(old.exists())
                config.report_retention_approved_directory = str(reports.resolve())
                config.report_retention_approved_count = 1
                report, _, _, _ = await generator.generate_report()
                self.assertTrue(report.exists())
                self.assertFalse(old.exists())

                with patch("src.core.reporting.generator.prune_approved_reports", side_effect=PermissionError("denied")):
                    report, _, _, status = await generator.generate_report()
                self.assertTrue(report.exists())
                self.assertIn("Report retention failed: denied", status)
