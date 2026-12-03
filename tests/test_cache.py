"""
tests/test_cache.py
Automated test suite verifying:
  1. StateCacheManager cold-boot persistence of HardwareTopologySnapshot and telemetry.
  2. Graceful fallback when cache files are missing or contain corrupted JSON.
  3. Atomic file writing and .tmp cleanup on persistent storage mounts.
  4. Human-readable cache age formatting.
Runs offline in isolated temporary directories with zero hardware dependencies.
"""

import sys
import json
import time
import shutil
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import src.core.cache as cache_module
from src.core.cache import StateCacheManager
from src.core.chassis.models_hardware import (
    HardwareTopologySnapshot,
    ControllerDevice,
    EnclosureDevice,
    DiscoveredDrive,
)
from src.hal.base import DiskTelemetry, PoolTelemetry, VdevNode


class TestStateCacheManager(unittest.TestCase):

    def setUp(self):
        # Create an isolated temporary directory for cache testing
        self.test_dir = Path(tempfile.mkdtemp(prefix="multireport_cache_test_"))
        self.orig_topology_file = cache_module.TOPOLOGY_CACHE_FILE
        self.orig_telemetry_file = cache_module.TELEMETRY_CACHE_FILE

        # Point cache targets to temporary directory
        cache_module.TOPOLOGY_CACHE_FILE = self.test_dir / "hardware_topology_snapshot.json"
        cache_module.TELEMETRY_CACHE_FILE = self.test_dir / "telemetry_snapshot.json"

    def tearDown(self):
        # Restore original module paths and cleanup temp directory
        cache_module.TOPOLOGY_CACHE_FILE = self.orig_topology_file
        cache_module.TELEMETRY_CACHE_FILE = self.orig_telemetry_file
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_cold_boot_missing_cache_returns_clean_fallbacks(self):
        """When no cache files exist on cold boot, manager must return clean empty structures without errors."""
        self.assertIsNone(StateCacheManager.load_topology())

        disks, pools, ts = StateCacheManager.load_telemetry()
        self.assertEqual(disks, [])
        self.assertEqual(pools, [])
        self.assertIsNone(ts)
        self.assertEqual(StateCacheManager.get_cache_status_string(), "No Cache")

    def test_02_topology_snapshot_save_and_load_roundtrip(self):
        """Verifies saving and loading a full multi-controller HardwareTopologySnapshot."""
        ctrl = ControllerDevice(
            tool="sas2ircu",
            index=2,
            name="Controller 2 (SAS2IRCU)",
            is_active=True,
            drive_count=24,
            enclosure_ids=["2"],
        )
        enc = EnclosureDevice(
            enclosure_id="2",
            wwn="0x5003048000000002",
            model="BPN-SAS2-846EL1",
            components_count=24,
        )
        drive = DiscoveredDrive(
            name="sda",
            device_path="/dev/sda",
            serial="TEST_SERIAL_01",
            model="ST8000NM0045",
            canonical_address="Enc:0x5003048000000002 Slot:0",
            slot_raw=0,
            slot_normalized=0,
        )

        snapshot = HardwareTopologySnapshot(
            hostname="owen",
            controllers=[ctrl],
            enclosures=[enc],
            drives=[drive],
        )

        # Save to cache
        ok = StateCacheManager.save_topology(snapshot)
        self.assertTrue(ok)
        self.assertTrue(cache_module.TOPOLOGY_CACHE_FILE.exists())

        # Load from cache
        loaded = StateCacheManager.load_topology()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.hostname, "owen")
        self.assertEqual(len(loaded.controllers), 1)
        self.assertEqual(loaded.controllers[0].name, "Controller 2 (SAS2IRCU)")
        self.assertEqual(len(loaded.enclosures), 1)
        self.assertEqual(loaded.enclosures[0].model, "BPN-SAS2-846EL1")
        self.assertEqual(len(loaded.drives), 1)
        self.assertEqual(loaded.drives[0].serial, "TEST_SERIAL_01")
        self.assertEqual(loaded.drives[0].canonical_address, "Enc:0x5003048000000002 Slot:0")

    def test_03_telemetry_snapshot_save_and_load_roundtrip(self):
        """Verifies saving and loading live disk and pool telemetry."""
        disk = DiskTelemetry(
            name="sdm",
            device_path="/dev/sdm",
            serial="WDC_SDM_SERIAL",
            model="WDC WD60EFRX",
            drive_type="HDD",
            interface_type="SATA",
            pool="StoragePool",
            capacity_bytes=6001175121920,
            capacity_human="6.0 TB",
            temperature_c=36,
            smart_status="PASSED",
            reallocated_sectors=0,
            current_pending_sectors=8,
            power_on_hours=90084,
        )

        pool = PoolTelemetry(
            name="StoragePool",
            health="ONLINE",
            size_human="64 TB",
            free_human="23 TB",
            used_human="41 TB",
            used_percent=64.0,
            frag_percent=18.0,
            vdevs=[VdevNode(name="raidz2-0", status="ONLINE")],
        )

        # Save to cache
        ok = StateCacheManager.save_telemetry([disk], [pool])
        self.assertTrue(ok)
        self.assertTrue(cache_module.TELEMETRY_CACHE_FILE.exists())

        # Load from cache
        loaded_disks, loaded_pools, ts = StateCacheManager.load_telemetry()
        self.assertEqual(len(loaded_disks), 1)
        self.assertEqual(loaded_disks[0].serial, "WDC_SDM_SERIAL")
        self.assertEqual(loaded_disks[0].current_pending_sectors, 8)
        self.assertEqual(loaded_disks[0].temperature_c, 36)

        self.assertEqual(len(loaded_pools), 1)
        self.assertEqual(loaded_pools[0].name, "StoragePool")
        self.assertEqual(loaded_pools[0].health, "ONLINE")
        self.assertIsNotNone(ts)

    def test_04_cache_age_formatting(self):
        """Verifies get_cache_status_string formats timestamps accurately."""
        # 1. Save fresh telemetry
        StateCacheManager.save_telemetry([], [])
        status_fresh = StateCacheManager.get_cache_status_string()
        self.assertEqual(status_fresh, "Cached (< 1m ago)")

        # 2. Mock an older timestamp (5 minutes ago)
        cache_data = {
            "timestamp": time.time() - 300,
            "disks": [],
            "pools": [],
        }
        with open(cache_module.TELEMETRY_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache_data, f)

        status_older = StateCacheManager.get_cache_status_string()
        self.assertEqual(status_older, "Cached (5m ago)")

    def test_05_corrupted_json_file_handled_gracefully(self):
        """If a cache file contains corrupted/partial JSON, manager must ignore it without raising exceptions."""
        with open(cache_module.TOPOLOGY_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write("{corrupt_json: true, unterminated...")

        with open(cache_module.TELEMETRY_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write("[bad data]")

        # Must not raise exceptions
        self.assertIsNone(StateCacheManager.load_topology())
        disks, pools, ts = StateCacheManager.load_telemetry()
        self.assertEqual(disks, [])
        self.assertEqual(pools, [])
        self.assertIsNone(ts)

    def test_06_atomic_write_leaves_no_tmp_files(self):
        """Atomic write must replace target file cleanly and leave no dangling .tmp files."""
        snapshot = HardwareTopologySnapshot(hostname="testbox", drives=[])
        ok = StateCacheManager.save_topology(snapshot)
        self.assertTrue(ok)

        tmp_file = cache_module.TOPOLOGY_CACHE_FILE.with_suffix(".tmp")
        self.assertFalse(tmp_file.exists())
        self.assertTrue(cache_module.TOPOLOGY_CACHE_FILE.exists())


if __name__ == "__main__":
    unittest.main()
