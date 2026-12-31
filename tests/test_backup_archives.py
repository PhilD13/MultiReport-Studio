import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from src.ui.views.reports_viewer import _classify_archive, render_reports_view
from src.utils.system_info import SystemInfoCollector


def _process(returncode=0, stdout=b"", stderr=b""):
    process = Mock(returncode=returncode)
    process.wait = AsyncMock(return_value=returncode)
    process.communicate = AsyncMock(return_value=(stdout, stderr))
    return process


class TestTrueNASBackup(unittest.IsolatedAsyncioTestCase):
    async def test_backup_returns_bytes_without_writing_a_file(self):
        create = AsyncMock(side_effect=[
            _process(stdout=b"nas-alpha\n"),
            _process(),
            _process(),
            _process(stdout=b"archive content"),
        ])
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
            patch("src.utils.system_info.socket.gethostname", return_value="container-id"),
            patch("builtins.open", side_effect=AssertionError("unexpected file write")),
        ):
            success, message, filename, data = await SystemInfoCollector.generate_truenas_backup()

        self.assertTrue(success, message)
        self.assertTrue(filename.startswith("truenas_config_nas-alpha_"))
        self.assertEqual(data, b"archive content")
        self.assertEqual(
            create.await_args_list[0].args,
            ("/usr/bin/nsenter", "-t", "1", "-u", "hostname"),
        )
        self.assertEqual(
            create.await_args_list[-1].args,
            ("/usr/bin/nsenter", "-t", "1", "-m", "tar", "-czf", "-", "-C", "/data", "freenas-v1.db", "pwenc_secret"),
        )

    async def test_backup_without_seed_does_not_request_it(self):
        create = AsyncMock(side_effect=[
            _process(stdout=b"nas-beta\n"), _process(), _process(stdout=b"database archive"),
        ])
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
        ):
            success, message, _, data = await SystemInfoCollector.generate_truenas_backup(include_secret=False)

        self.assertTrue(success, message)
        self.assertEqual(data, b"database archive")
        self.assertEqual(create.await_count, 3)
        self.assertNotIn("pwenc_secret", create.await_args_list[-1].args)

    async def test_missing_requested_seed_fails_without_creating_archive(self):
        create = AsyncMock(side_effect=[
            _process(stdout=b"nas-beta\n"), _process(), _process(returncode=1),
        ])
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
        ):
            success, message, filename, data = await SystemInfoCollector.generate_truenas_backup()

        self.assertFalse(success)
        self.assertIn("pwenc_secret", message)
        self.assertIsNone(filename)
        self.assertIsNone(data)
        self.assertEqual(create.await_count, 3)

    async def test_archive_failure_does_not_return_partial_bytes(self):
        create = AsyncMock(side_effect=[
            _process(stdout=b"nas-beta\n"),
            _process(),
            _process(returncode=1, stdout=b"partial", stderr=b"tar failed"),
        ])
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
        ):
            success, message, filename, data = await SystemInfoCollector.generate_truenas_backup(include_secret=False)

        self.assertFalse(success)
        self.assertIn("tar failed", message)
        self.assertIsNone(filename)
        self.assertIsNone(data)

    async def test_host_name_failure_does_not_create_backup(self):
        create = AsyncMock(return_value=_process(returncode=1, stderr=b"permission denied"))
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
        ):
            success, message, filename, data = await SystemInfoCollector.generate_truenas_backup()

        self.assertFalse(success)
        self.assertIn("hostname", message.lower())
        self.assertIn("permission denied", message)
        self.assertIsNone(filename)
        self.assertIsNone(data)
        self.assertEqual(create.await_count, 1)

    async def test_host_name_is_safe_for_filename(self):
        create = AsyncMock(side_effect=[
            _process(stdout=b"nas/alpha 1\n"), _process(), _process(stdout=b"archive"),
        ])
        with (
            patch("src.utils.system_info.shutil.which", return_value="/usr/bin/nsenter"),
            patch("src.utils.system_info.asyncio.create_subprocess_exec", new=create),
        ):
            success, message, filename, _ = await SystemInfoCollector.generate_truenas_backup(include_secret=False)

        self.assertTrue(success, message)
        self.assertTrue(filename.startswith("truenas_config_nas-alpha-1_"))


class TestArchiveClassification(unittest.TestCase):
    def test_existing_and_new_archive_names(self):
        cases = {
            "truenas_config_host_2026.tar.gz": "backups",
            "saved_truenas_config_host.tar.gz": "backups",
            "truenas_storage_dump_2026.tar.gz": "support",
            "diagnostic_support_dump_2026.tar.gz": "support",
            "unrecognized.tar.gz": "other_archives",
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(_classify_archive(filename)[0], expected)

    def test_viewer_splits_archives_and_warns_about_existing_backups(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "truenas_config_host_2026.tar.gz"
            backup.write_bytes(b"backup")
            (root / "truenas_storage_dump_2026.tar.gz").write_bytes(b"support")
            (root / "unknown.tar.gz").write_bytes(b"other")
            config_mgr = SimpleNamespace(config=SimpleNamespace(
                system=SimpleNamespace(report_output_directory=directory),
            ))
            ui = MagicMock()

            def refreshable(function):
                function.refresh = function
                return function

            ui.refreshable.side_effect = refreshable
            app = SimpleNamespace(storage=SimpleNamespace(user={"reports_auto_load_latest": False}))
            with (
                patch("src.ui.views.reports_viewer.ui", ui),
                patch("src.ui.views.reports_viewer.app", app),
                patch("src.ui.views.reports_viewer.render_retention_controls"),
            ):
                refresh = render_reports_view(config_mgr)
                titles = [call.args[0] for call in ui.button.call_args_list]
                self.assertIn("TrueNAS Configuration Backups", titles)
                self.assertIn("Diagnostic Support Bundles", titles)
                self.assertIn("Other Archives", titles)
                labels = [call.args[0] for call in ui.label.call_args_list]
                self.assertTrue(any("may be accessible through the reports service" in label for label in labels))
                self.assertTrue(backup.exists())

                backup.unlink()
                ui.button.reset_mock()
                ui.label.reset_mock()
                refresh()
                titles = [call.args[0] for call in ui.button.call_args_list]
                self.assertNotIn("TrueNAS Configuration Backups", titles)
                self.assertIn("Diagnostic Support Bundles", titles)
                labels = [call.args[0] for call in ui.label.call_args_list]
                self.assertFalse(any("may be accessible through the reports service" in label for label in labels))
