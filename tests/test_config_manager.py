"""
tests/test_config_manager.py
Automated test suite verifying the monolithic ConfigManager engine:
  1. Cold-boot default initialization from base blueprint.
  2. Loading existing master_config.json and preserving custom settings.
  3. Additive schema reconciliation of missing keys from base blueprint.
  4. Atomic saving (.tmp cleanup) and automated .bak snapshotting.
  5. Corrupted JSON quarantine and automatic fallback to .bak / base defaults.
Runs offline in isolated temporary directories.
"""

import sys
import json
import shutil
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.config.manager import ConfigManager
from src.config.models import MasterConfig, CustomDriveOverride


class TestConfigManager(unittest.TestCase):

    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(prefix="multireport_cfg_test_"))
        self.user_dir = self.test_dir / "user"
        self.user_dir.mkdir(parents=True, exist_ok=True)

        self.user_file = self.user_dir / "master_config.json"
        self.base_file = self.test_dir / "base_config.json"

        # Create clean base blueprint
        base_data = MasterConfig().model_dump()
        base_data["system"]["host_display_name"] = "BaseDefaultHost"
        with open(self.base_file, "w", encoding="utf-8") as f:
            json.dump(base_data, f, indent=2)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_cold_boot_initializes_from_base_blueprint(self):
        """When master_config.json does not exist, ConfigManager initializes it from base blueprint."""
        self.assertFalse(self.user_file.exists())

        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)
        self.assertTrue(mgr.is_first_run)
        self.assertTrue(self.user_file.exists())
        self.assertEqual(mgr.config.system.host_display_name, "BaseDefaultHost")

    def test_02_load_existing_config_retains_custom_values(self):
        """Existing user settings and custom drive overrides must be loaded intact."""
        existing_data = MasterConfig().model_dump()
        existing_data["system"]["host_display_name"] = "CustomServerOwen"
        existing_data["notifications"]["from_address"] = "owen@example.com"
        existing_data["custom_drives"] = {
            "SDM_SERIAL": {
                "reallocated_sectors_offset": 0,
                "pending_sectors_offset": 8,
                "offline_unc_offset": 0,
                "udma_crc_offset": 0,
                "command_timeouts_offset": 0,
            }
        }
        with open(self.user_file, "w", encoding="utf-8") as f:
            json.dump(existing_data, f, indent=2)

        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)
        self.assertEqual(mgr.config.system.host_display_name, "CustomServerOwen")
        self.assertEqual(mgr.config.notifications.from_address, "owen@example.com")
        self.assertIn("SDM_SERIAL", mgr.config.custom_drives)
        self.assertEqual(mgr.config.custom_drives["SDM_SERIAL"].pending_sectors_offset, 8)

    def test_03_reconciliation_adds_missing_keys_from_base(self):
        """Missing sections or new defaults must be added additively without overwriting existing settings."""
        partial_data = {
            "version": "4.0.0",
            "system": {
                "host_display_name": "Neo",
                "schedule_mode": "Daily",
            },
        }
        with open(self.user_file, "w", encoding="utf-8") as f:
            json.dump(partial_data, f, indent=2)

        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)

        # Existing values preserved
        self.assertEqual(mgr.config.system.host_display_name, "Neo")
        # Missing keys reconciled from base
        self.assertIsNotNone(mgr.config.notifications)
        self.assertIsNotNone(mgr.config.zpool_settings)
        self.assertIsNotNone(mgr.config.tler)
        self.assertTrue(mgr.config.tler.alert_on_disabled)

    def test_existing_disabled_schedule_does_not_enable_automatic_tests(self):
        for mode, expected in (("Disabled", False), ("Weekly", True)):
            with self.subTest(mode=mode):
                data = MasterConfig().model_dump()
                data["system"]["schedule_mode"] = mode
                del data["system"]["automatic_tests_enabled"]
                self.user_file.write_text(json.dumps(data))
                manager = ConfigManager(user_file=self.user_file, base_file=self.base_file)
                self.assertEqual(manager.config.system.automatic_tests_enabled, expected)
                saved = json.loads(self.user_file.read_text())
                self.assertEqual(saved["system"]["automatic_tests_enabled"], expected)

    def test_04_save_creates_bak_file_and_atomic_tmp_cleanup(self):
        """Saving must snapshot the previous configuration to .bak and leave no dangling .tmp files."""
        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)

        # First save creates user_file
        mgr.config.system.host_display_name = "Version1"
        mgr.save()
        self.assertTrue(self.user_file.exists())

        # Second save must snapshot Version1 to .bak
        mgr.config.system.host_display_name = "Version2"
        mgr.save()

        bak_file = self.user_file.with_suffix(".json.bak")
        self.assertTrue(bak_file.exists())

        with open(bak_file, "r") as f:
            bak_data = json.load(f)
            self.assertEqual(bak_data["system"]["host_display_name"], "Version1")

        with open(self.user_file, "r") as f:
            live_data = json.load(f)
            self.assertEqual(live_data["system"]["host_display_name"], "Version2")

        # Atomic temp file must be cleaned up
        tmp_file = self.user_file.with_suffix(".tmp")
        self.assertFalse(tmp_file.exists())

    def test_05_corrupted_json_recovers_from_bak_and_quarantines(self):
        """If master_config.json contains syntax errors, it must quarantine and recover from .bak."""
        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)
        mgr.config.system.host_display_name = "GoodBackupHost"
        mgr.save()  # Creates live file and .bak on next save

        mgr.config.system.host_display_name = "SecondGoodState"
        mgr.save()

        # Simulate user making a syntax error when hand-editing master_config.json
        with open(self.user_file, "w", encoding="utf-8") as f:
            f.write("{\n  \"system\": { invalid json trailing comma,\n}")

        # Manager must not crash; must recover from .bak
        recovered_mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)
        self.assertEqual(recovered_mgr.config.system.host_display_name, "GoodBackupHost")

        # Verify corrupted file was quarantined
        corrupt_files = list(self.user_dir.glob("*_corrupted_*.json"))
        self.assertEqual(len(corrupt_files), 1)

    def test_06_corrupted_json_without_bak_falls_back_to_base(self):
        """If master_config.json is corrupted and no .bak exists, fallback to base blueprint."""
        with open(self.user_file, "w", encoding="utf-8") as f:
            f.write("corrupted data not json")

        mgr = ConfigManager(user_file=self.user_file, base_file=self.base_file)
        self.assertEqual(mgr.config.system.host_display_name, "BaseDefaultHost")

        corrupt_files = list(self.user_dir.glob("*_corrupted_*.json"))
        self.assertEqual(len(corrupt_files), 1)


if __name__ == "__main__":
    unittest.main()
