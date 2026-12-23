import csv
import io
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from src.config.manager import ConfigManager
from src.core.trends import TrendStore, chart_data, collect_samples, history_csv
from src.hal.base import DiskTelemetry, StorageHardwareBackend
from src.process.telemetry import TelemetryEngine


def disk(**changes):
    values = {
        "name": "sda", "device_path": "/dev/sda", "serial": "SERIAL1", "model": "MODEL",
        "drive_type": "HDD", "capacity_bytes": 1000, "capacity_human": "1 KB",
        "temperature_c": 30, "smart_status": "PASSED",
        "available_smart_metrics": ["reallocated_sectors", "smart_status"],
    }
    values.update(changes)
    return DiskTelemetry(**values)


class TestTrendStore(unittest.TestCase):
    def test_chart_preserves_gaps_and_valid_zero_values(self):
        start = 1767225600
        rows = [
            {"bucket": start, "temperature_count": 1, "temperature_sum": 30,
             "temperature_min": 30, "temperature_max": 30, "reallocated_sectors": 0},
            {"bucket": start + 7200, "temperature_count": 1, "temperature_sum": 40,
             "temperature_min": 40, "temperature_max": 40, "reallocated_sectors": None},
        ]
        temperature = chart_data(rows, "temperature", "hour", start, start + 7200)
        self.assertEqual(temperature["series"][1]["data"], [30.0, None, 40.0])
        errors = chart_data(rows, "reallocated_sectors", "hour", start, start + 7200)
        self.assertEqual(errors["series"][0]["data"], [0, None, None])

    def test_roundtrip_aggregates_and_preserves_unknown_metrics(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            store = TrendStore(path)
            pending = {}
            now = 1767225600
            collect_samples(pending, [disk()], now)
            collect_samples(pending, [disk(temperature_c=40, reallocated_sectors=2)], now + 10)
            store.write(list(pending.values()), 30, 365, now + 10)

            hourly = store.query("SERIAL1", "MODEL", "hour", now, now + 3600)
            daily = store.query("SERIAL1", "MODEL", "day", now, now + 86400)
            self.assertEqual(len(hourly), 1)
            self.assertEqual(len(daily), 1)
            self.assertEqual(hourly[0]["temperature_min"], 30)
            self.assertEqual(hourly[0]["temperature_max"], 40)
            self.assertEqual(hourly[0]["temperature_sum"] / hourly[0]["temperature_count"], 35)
            self.assertEqual(hourly[0]["reallocated_sectors"], 2)
            self.assertIsNone(hourly[0]["current_pending_sectors"])
            self.assertEqual(store.drives()[0]["serial"], "SERIAL1")

            pending.clear()
            collect_samples(pending, [disk(temperature_c=35, available_smart_metrics=[])], now + 60)
            store.write(list(pending.values()), 30, 365, now + 60)
            updated = store.query("SERIAL1", "MODEL", "hour", now, now + 3600)[0]
            self.assertEqual(updated["temperature_count"], 3)
            self.assertEqual(updated["reallocated_sectors"], 2)

            backup = Path(tmp) / "backup.sqlite3"
            backup.write_bytes(store.backup())
            with sqlite3.connect(backup) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 2)

    def test_skips_ambiguous_standby_and_virtual_drives(self):
        pending = {}
        disks = [
            disk(serial="SAME"), disk(name="sdb", serial="SAME"),
            disk(name="sdc", serial="UNKNOWN_SERIAL"),
            disk(name="sdd", serial="SLEEP", is_standby=True),
            disk(name="vda", serial="VIRTUAL", drive_type="VIRTUAL"),
        ]
        self.assertEqual(collect_samples(pending, disks, 1767225600), len(disks))
        self.assertEqual(pending, {})

    def test_retention_and_csv(self):
        with TemporaryDirectory() as tmp:
            store = TrendStore(Path(tmp) / "history.sqlite3")
            day = 86400
            now = 1767225600
            pending = {}
            collect_samples(pending, [disk(model="=MODEL")], now)
            store.write(list(pending.values()), 30, 365, now)
            store.write([], 30, 365, now + 31 * day)
            self.assertEqual(store.query("SERIAL1", "=MODEL", "hour", now, now + day), [])
            rows = store.query("SERIAL1", "=MODEL", "day", now, now + day)
            self.assertEqual(len(rows), 1)
            exported = list(csv.DictReader(io.StringIO(history_csv(rows).decode("utf-8-sig"))))
            self.assertEqual(exported[0]["model"], "'=MODEL")
            self.assertEqual(exported[0]["temperature_avg"], "30.0")
            self.assertTrue(exported[0]["timestamp_utc"].endswith("+00:00"))
            store.write([], 30, 365, now + 366 * day)
            self.assertEqual(store.query("SERIAL1", "=MODEL", "day", now, now + day), [])

    def test_missing_database_does_not_create_file_and_rejects_symlink(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            store = TrendStore(path)
            self.assertEqual(store.drives(), [])
            self.assertFalse(path.exists())
            target = Path(tmp) / "unrelated"
            target.write_text("unchanged")
            path.symlink_to(target)
            with self.assertRaises(OSError):
                store.drives()
            self.assertEqual(target.read_text(), "unchanged")


class TestTrendCollection(unittest.IsolatedAsyncioTestCase):
    async def test_collection_can_be_disabled_without_deleting_history(self):
        with TemporaryDirectory() as tmp:
            manager = ConfigManager(user_file=Path(tmp) / "config.json", base_file=Path(tmp) / "missing.json")
            hal = Mock(spec=StorageHardwareBackend)
            with patch("src.process.telemetry.StateCacheManager.load_telemetry", return_value=([], [], None)):
                engine = TelemetryEngine(hal, config_mgr=manager)
            await engine._record_history([disk()])
            assert engine.history_store is not None
            self.assertEqual(len(engine.history_store.drives()), 1)
            manager.config.system.trend_collection_enabled = False
            await engine._record_history([disk(serial="SECOND")])
            self.assertEqual([row["serial"] for row in engine.history_store.drives()], ["SERIAL1"])
            hal.get_disks.assert_not_called()
