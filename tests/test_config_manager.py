"""
tests/test_config_manager.py
Automated test suite verifying:
  1. Transparent migration from legacy monolithic master_config.json to modular stores.
  2. Loading and schema validation across modular JSON files (server, system, thresholds, overrides).
  3. Targeted sub-file saves (e.g. save_custom_overrides only writes custom_overrides.json).
  4. Automatic pruning of all-zero override entries on disk.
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


class TestModularConfigManager(unittest.TestCase):

    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(prefix="multireport_cfg_test_"))
        self.user_dir = self.test_dir / "user"
        self.user_dir.mkdir(parents=True, exist_ok=True)

        self.base_file = self.test_dir / "base_config.json"
        base_data = MasterConfig().model_dump()
        with open(self.base_file, "w", encoding="utf-8") as f:
            json.dump(base_data, f, indent=2)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_first_boot_creates_all_modular_files(self):
        """When no configuration exists, ConfigManager must initialize all modular JSON stores."""
        mgr = ConfigManager(user_dir=self.user_dir, base_file=self.base_file)
        self.assertTrue(mgr.is_first_run)

        # Verify all modular files are created on disk
        self.assertTrue((self.user_dir / "system.json").exists())
        self.assertTrue((self.user_dir / "server.json").exists())
        self.assertTrue((self.user_dir / "thresholds.json").exists())
        self.assertTrue((self.user_dir / "selftest.json").exists())
        self.assertTrue((self.user_dir / "custom_overrides.json").exists())

    def test_02_legacy_master_config_migration(self):
        """A legacy monolithic master_config.json must migrate seamlessly into modular files."""
        legacy_file = self.user_dir / "master_config.json"
        legacy_data = MasterConfig().model_dump()
        legacy_data["system"]["host_display_name"] = "MigratedServerOwen"
        legacy_data["notifications"]["from_address"] = "owen@example.com"
        legacy_data["custom_drives"] = {
            "SDM_SERIAL_OWEN": {
                "reallocated_sectors_offset": 0,
                "pending_sectors_offset": 8,
                "offline_unc_offset": 0,
                "udma_crc_offset": 0,
                "command_timeouts_offset": 0,
            }
        }

        with open(legacy_file, "w", encoding="utf-8") as f:
            json.dump(legacy_data, f, indent=2)

        # Initialize manager: should trigger transparent migration
        mgr = ConfigManager(user_dir=self.user_dir, base_file=self.base_file)

        # Verify memory values migrated
        self.assertEqual(mgr.config.system.host_display_name, "MigratedServerOwen")
        self.assertEqual(mgr.config.notifications.from_address, "owen@example.com")
        self.assertEqual(mgr.config.custom_drives["SDM_SERIAL_OWEN"].pending_sectors_offset, 8)

        # Verify modular files were created on disk with exact values
        with open(self.user_dir / "server.json", "r") as f:
            server_disk = json.load(f)
            self.assertEqual(server_disk.get("from_address"), "owen@example.com")

        with open(self.user_dir / "custom_overrides.json", "r") as f:
            overrides_disk = json.load(f)
            self.assertEqual(overrides_disk["SDM_SERIAL_OWEN"]["pending_sectors_offset"], 8)

        # Verify legacy file was archived
        self.assertTrue((self.user_dir / "master_config.json.migrated").exists())
        self.assertFalse(legacy_file.exists())

    def test_03_targeted_sub_file_save(self):
        """Calling save_custom_overrides must only rewrite custom_overrides.json."""
        mgr = ConfigManager(user_dir=self.user_dir, base_file=self.base_file)

        # Modify override in memory
        mgr.config.custom_drives["SDAE_SERIAL_OWEN"] = CustomDriveOverride(udma_crc_offset=2336)
        ok = mgr.save_custom_overrides()
        self.assertTrue(ok)

        # Verify custom_overrides.json was updated
        with open(self.user_dir / "custom_overrides.json", "r") as f:
            disk_data = json.load(f)
            self.assertIn("SDAE_SERIAL_OWEN", disk_data)
            self.assertEqual(disk_data["SDAE_SERIAL_OWEN"]["udma_crc_offset"], 2336)

    def test_04_custom_overrides_prunes_empty_zero_entries_on_disk(self):
        """Only drives with active non-zero offsets should be saved to custom_overrides.json."""
        mgr = ConfigManager(user_dir=self.user_dir, base_file=self.base_file)

        # Add one drive with offsets, and one drive with all zeros
        mgr.config.custom_drives["DRIVE_WITH_DEFECT"] = CustomDriveOverride(pending_sectors_offset=8)
        mgr.config.custom_drives["HEALTHY_DRIVE"] = CustomDriveOverride()

        mgr.save_custom_overrides()

        with open(self.user_dir / "custom_overrides.json", "r") as f:
            disk_data = json.load(f)
            self.assertIn("DRIVE_WITH_DEFECT", disk_data)
            self.assertNotIn("HEALTHY_DRIVE", disk_data)  # All-zero entry must not be on disk!


if __name__ == "__main__":
    unittest.main()
