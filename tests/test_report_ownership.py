import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.core.reporting.generator import ReportGenerator
from src.core.reporting.models import StorageReportSnapshot, SystemReportMeta
from src.process.supervisor import DiagnosticDriveTask, TaskState, TaskSupervisor
from src.utils.report_files import ensure_report_subdirectory, match_reports_owner, open_report_text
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


class TestReportOutputIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_storage_report_uses_configured_reports_directory_owner(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            generator = ReportGenerator.__new__(ReportGenerator)
            generator.config_mgr = SimpleNamespace(config=SimpleNamespace(
                system=SimpleNamespace(report_output_directory=directory),
                notifications=SimpleNamespace(email_on_alarm_only=False),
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
