import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.config.manager import ConfigManager
from src.config.models import SystemConfig
from src.core.reporting.generator import ReportGenerator
from src.core.reporting.models import StorageReportSnapshot, SystemReportMeta
from src.core.reporting.retention import (
    approve_report_retention,
    disable_report_retention,
    preview_report_pruning,
    prune_approved_reports,
)
from src.process.supervisor import DiagnosticDriveTask, TaskState, TaskSupervisor
from src.utils.report_files import (
    delete_report_files, ensure_report_subdirectory, match_reports_owner, open_report_text,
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


class TestReportOutputIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_storage_report_uses_configured_reports_directory_owner(self):
        with TemporaryDirectory() as directory:
            reports_dir = Path(directory)
            generator = ReportGenerator.__new__(ReportGenerator)
            generator.config_mgr = SimpleNamespace(config=SimpleNamespace(
                system=SystemConfig(report_output_directory=directory),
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
