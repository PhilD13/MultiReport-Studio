import unittest
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from src.core.selftest import queue as q
from src.core.selftest.preview import build_preview, summarize_selftest_log
from src.hal.array_layout import parse_mdstat, parse_zpool_layout
from src.hal.base import DiskTelemetry, PoolTelemetry
from src.hal.live import HostSystemBackend, _parse_zpool_scan_status

NOW = datetime(2027, 1, 4, 9, 0)

ZPOOL = """  pool: tank
 state: ONLINE
config:

\tNAME           STATE     READ WRITE CKSUM
\ttank           ONLINE       0     0     0
\t  raidz2-0     ONLINE       0     0     0
\t    /dev/sda2  ONLINE       0     0     0
\t    spare-1    ONLINE       0     0     0
\t      /dev/sdb2  ONLINE     0     0     0
\t  /dev/sdc1    ONLINE       0     0     0
\tlogs
\t  /dev/nvme0n1p1  ONLINE    0     0     0

errors: No known data errors
"""

MDSTAT = """Personalities : [raid1]
md0 : active raid1 sde1[1] sdd1[0]
      1000 blocks
      [==>..................]  check = 12.0% (120/1000) finish=1.0min
md1 : active raid1 sdg[1] sdf[0]
      1000 blocks
"""


def ata_entry(kind, code, hours):
    return {"type": {"string": kind}, "status": {"value": code << 4}, "lifetime_hours": hours}


class SelfTestLogTests(unittest.TestCase):
    def test_reads_passed_long_test_from_real_extended_log_fixture(self):
        fixture = Path(__file__).parent / "fixtures" / "smartctl" / "seagate_ironwolf_6tb_farm.json"
        data = json.loads(fixture.read_text())
        summary = summarize_selftest_log(data, NOW)
        self.assertEqual(summary.last_passed, NOW - timedelta(hours=107))

    def test_combines_standard_and_extended_logs_by_lifetime(self):
        data = {
            "power_on_time": {"hours": 1000},
            "ata_smart_self_test_log": {
                "extended": {"table": [ata_entry("Extended offline", 0, 900)]},
                "standard": {"table": [ata_entry("Extended offline", 7, 990)]},
            },
        }
        summary = summarize_selftest_log(data, NOW)
        self.assertTrue(summary.last_failed)
        self.assertEqual(summary.last_passed, NOW - timedelta(hours=100))

    def test_ata_uses_newest_passed_long_test_across_hour_rollover(self):
        data = {"power_on_time": {"hours": 65600}, "ata_smart_self_test_log": {"standard": {"table": [
            ata_entry("Short offline", 0, 60),
            ata_entry("Extended offline", 1, 50),
            ata_entry("Extended offline", 0, 65500),
        ]}}}

        summary = summarize_selftest_log(data, NOW)

        self.assertEqual(summary.last_passed, NOW - timedelta(hours=100))
        self.assertFalse(summary.last_failed)

    def test_sas_and_nvme_failures_and_running_tests(self):
        sas = {"power_on_time": {"hours": 500},
               "scsi_self_test_0": {"code": {"string": "Background long"}, "result": {"value": 7}}}
        nvme = {"nvme_self_test_log": {"current_self_test_operation": {"value": 2}, "table": [
            {"self_test_code": {"value": 2}, "self_test_result": {"value": 6}, "power_on_hours": 10}]}}

        self.assertTrue(summarize_selftest_log(sas, NOW).last_failed)
        summary = summarize_selftest_log(nvme, NOW)
        self.assertTrue(summary.running and summary.last_failed)

    def test_nvme_uses_health_log_hours_without_16_bit_rollover(self):
        nvme = {
            "nvme_smart_health_information_log": {"power_on_hours": 100000},
            "nvme_self_test_log": {"table": [
                {"self_test_code": {"value": 2}, "self_test_result": {"value": 0},
                 "power_on_hours": 30000},
            ]},
        }

        self.assertEqual(summarize_selftest_log(nvme, NOW).last_passed, NOW - timedelta(hours=70000))

    def test_nvme_rejects_future_test_hours(self):
        nvme = {
            "nvme_smart_health_information_log": {"power_on_hours": 1000},
            "nvme_self_test_log": {"table": [
                {"self_test_code": {"value": 2}, "self_test_result": {"value": 0},
                 "power_on_hours": 1100},
            ]},
        }

        self.assertIsNone(summarize_selftest_log(nvme, NOW).last_passed)

    def test_unrepresentable_nvme_age_is_reported_without_a_date(self):
        nvme = {
            "nvme_smart_health_information_log": {"power_on_hours": 2**64},
            "nvme_self_test_log": {"table": [
                {"self_test_code": {"value": 2}, "self_test_result": {"value": 0},
                 "power_on_hours": 0},
            ]},
        }

        summary = summarize_selftest_log(nvme, NOW)
        self.assertIsNone(summary.last_passed)
        self.assertTrue(summary.passed_without_date)


class ArrayParsingTests(unittest.TestCase):
    def test_zpool_layout_groups_disks_by_vdev(self):
        layout = parse_zpool_layout(ZPOOL)

        self.assertEqual(layout["sda"], ("tank", "tank:raidz2-0"))
        self.assertEqual(layout["sdb"], ("tank", "tank:raidz2-0"))
        self.assertEqual(layout["sdc"], ("tank", "tank:sdc"))
        self.assertEqual(layout["nvme0n1"][0], "tank")

    def test_mdstat_members_and_check_activity(self):
        layout, activity = parse_mdstat(MDSTAT)

        self.assertEqual(layout["sdd"], ("md0", "md0"))
        self.assertEqual(activity, {"md0": "scrub", "md1": "idle"})

    def test_paused_scrub_counts_as_active(self):
        states = _parse_zpool_scan_status(
            "  pool: tank\n  scan: scrub paused since Sun Jan  3 10:00:00 2027\n")

        self.assertTrue(states["tank"]["is_scan_active"])
        self.assertTrue(states["tank"]["scan_paused"])


class FakeHal:
    async def get_zpools(self):
        return [PoolTelemetry(
            name="tank", health="ONLINE", size_human="", free_human="", used_human="",
            used_percent=0, frag_percent=0, scan_status_known=True)]

    async def get_scrub_schedules(self, pools=None):
        return {}, "not_applicable"

    async def get_array_layout(self):
        layout, activity = parse_mdstat(MDSTAT)
        layout.update(parse_zpool_layout(ZPOOL))
        return layout, activity

    async def get_controller_id(self, name):
        return "pci:0"

    async def get_raw_smart(self, path):
        return {}

    async def get_extended_selftest_log(self, device_path, device_type, serial):
        return None, "Extended self-test log unavailable"


class ExtendedSelfTestReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_matching_ata_extended_log_without_waking_standby(self):
        response = {
            "serial_number": "TEST1234",
            "ata_smart_self_test_log": {"extended": {"table": [
                ata_entry("Extended offline", 0, 900),
            ]}},
        }
        process = Mock(returncode=64, communicate=AsyncMock(return_value=(json.dumps(response).encode(), b"")))
        with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as run:
            log, error = await HostSystemBackend().get_extended_selftest_log("/dev/test", "sat", "TEST1234")

        self.assertIsNone(error)
        self.assertEqual(log, response["ata_smart_self_test_log"]["extended"])
        self.assertEqual(run.call_args.args,
                         ("smartctl", "-j", "-n", "standby", "-i", "-l", "xselftest",
                          "-d", "sat", "/dev/test"))

    async def test_rejects_replaced_or_unreadable_device(self):
        for returncode, output in (
            (0, {"serial_number": "OTHER", "ata_smart_self_test_log": {"extended": {"table": []}}}),
            (2, {"smartctl": {"messages": [{"string": "device unavailable"}]}}),
        ):
            with self.subTest(returncode=returncode):
                process = Mock(
                    returncode=returncode,
                    communicate=AsyncMock(return_value=(json.dumps(output).encode(), b"device unavailable")),
                )
                with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
                    log, error = await HostSystemBackend().get_extended_selftest_log("/dev/test", "sat", "TEST1234")
                self.assertIsNone(log)
                self.assertTrue(error)

    async def test_skips_extended_query_when_device_type_is_unknown(self):
        with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock()) as run:
            log, error = await HostSystemBackend().get_extended_selftest_log("/dev/test", "auto", "TEST1234")
        self.assertIsNone(log)
        assert error is not None
        self.assertIn("avoid waking", error)
        run.assert_not_awaited()


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_combines_history_and_array_state(self):
        disks = [
            DiskTelemetry(
                name=name, device_path=f"/dev/{name}", serial=name.upper(), model="m",
                drive_type="HDD", capacity_bytes=4_000_000_000_000, capacity_human="4 TB",
                temperature_c=30, smart_status="PASSED")
            for name in ("sda", "sdb", "sdc", "sdd")
        ]
        history = {"SDC": {"last_long_status": "PASSED", "last_long_test": "2027-01-01 01:00:00"}}

        preview = await build_preview(FakeHal(), disks, history, q.QueueSettings(), now=NOW)

        status = {row.serial: row.status for row in preview.rows}
        self.assertEqual(status["SDA"], "Would start now")
        self.assertIn("vdev", status["SDB"])
        self.assertEqual(status["SDC"], "Tested recently.")
        self.assertIn("'md0' is scrubbing", status["SDD"])

    async def test_preview_distinguishes_unavailable_logs_and_pass_without_a_date(self):
        disks = [
            DiskTelemetry(
                name=name, device_path=f"/dev/{name}", serial=name.upper(), model="m",
                drive_type="HDD", capacity_bytes=1_000_000_000_000, capacity_human="1 TB",
                temperature_c=30, smart_status="PASSED", is_standby=name == "sdd")
            for name in ("sda", "sdb", "sdc", "sdd", "sde")
        ]
        raw = {
            "/dev/sda": {},
            "/dev/sdb": {"serial_number": "SDB", "ata_smart_self_test_log": {"standard": {}}},
            "/dev/sdc": {"ata_smart_self_test_log": {"standard": {"table": [
                ata_entry("Extended offline", 0, 100),
            ]}}},
            "/dev/sde": {"power_on_time": {"hours": 1000}, "ata_smart_self_test_log": {
                "standard": {"table": [ata_entry("Short offline", 0, 990)]},
            }},
        }
        hal = FakeHal()
        hal.get_raw_smart = AsyncMock(side_effect=lambda path: raw[path])
        hal.get_extended_selftest_log = AsyncMock(return_value=(None, "Not supported"))

        preview = await build_preview(hal, disks, {}, q.QueueSettings(), now=NOW)

        rows = {row.serial: row for row in preview.rows}
        self.assertEqual(rows["SDA"].last_passed, "SMART data unavailable")
        self.assertEqual(rows["SDB"].last_passed, "Self-test log unavailable")
        self.assertEqual(rows["SDC"].last_passed, "Passed; date unavailable")
        self.assertEqual(rows["SDD"].last_passed, "Not checked (standby)")
        self.assertEqual(rows["SDE"].last_passed, "No passed long test in standard log")
        self.assertNotIn("/dev/sdd", [call.args[0] for call in hal.get_raw_smart.await_args_list])
        self.assertNotIn("/dev/sdd", [call.args[0] for call in hal.get_extended_selftest_log.await_args_list])
        self.assertTrue(any("SDA" in notice and "unavailable" in notice for notice in preview.notices))

    async def test_preview_merges_extended_history_when_standard_has_only_short_tests(self):
        disk = DiskTelemetry(
            name="sdc", device_path="/dev/sdc", serial="TEST1234", model="example",
            drive_type="HDD", interface_type="SATA", capacity_bytes=1_000_000_000_000,
            capacity_human="1 TB", temperature_c=30, smart_status="PASSED",
        )
        hal = FakeHal()
        hal.get_raw_smart = AsyncMock(return_value={
            "serial_number": "TEST1234", "device": {"type": "sat", "protocol": "ATA"},
            "power_on_time": {"hours": 1000},
            "ata_smart_self_test_log": {"standard": {"table": [ata_entry("Short offline", 0, 999)]}},
        })
        hal.get_extended_selftest_log = AsyncMock(return_value=(
            {"table": [ata_entry("Extended offline", 0, 900)]}, None,
        ))

        preview = await build_preview(hal, [disk], {}, q.QueueSettings(), now=NOW)

        self.assertEqual(preview.rows[0].last_passed, (NOW - timedelta(hours=100)).strftime("%Y-%m-%d"))
        self.assertEqual(preview.rows[0].status, "Tested recently.")
        hal.get_extended_selftest_log.assert_awaited_once_with("/dev/sdc", "sat", "TEST1234")

    async def test_extended_log_failure_keeps_standard_history_and_reports_fallback(self):
        disk = DiskTelemetry(
            name="sdc", device_path="/dev/sdc", serial="TEST1234", model="example",
            drive_type="HDD", interface_type="SATA", capacity_bytes=1_000_000_000_000,
            capacity_human="1 TB", temperature_c=30, smart_status="PASSED",
        )
        hal = FakeHal()
        hal.get_raw_smart = AsyncMock(return_value={
            "serial_number": "TEST1234", "device": {"type": "sat", "protocol": "ATA"},
            "power_on_time": {"hours": 1000},
            "ata_smart_self_test_log": {"standard": {"table": [ata_entry("Extended offline", 0, 900)]}},
        })
        hal.get_extended_selftest_log = AsyncMock(return_value=(None, "Drive is in standby"))

        preview = await build_preview(hal, [disk], {}, q.QueueSettings(), now=NOW)

        self.assertEqual(preview.rows[0].status, "Tested recently.")
        self.assertTrue(any("Drive is in standby" in notice and "standard log" in notice
                            for notice in preview.notices))

    async def test_nvme_preview_does_not_request_ata_extended_log(self):
        disk = DiskTelemetry(
            name="nvme0n1", device_path="/dev/nvme0n1", serial="NVME1234", model="example",
            drive_type="NVME", interface_type="NVME", capacity_bytes=1_000_000_000_000,
            capacity_human="1 TB", temperature_c=30, smart_status="PASSED",
        )
        hal = FakeHal()
        hal.get_raw_smart = AsyncMock(return_value={
            "device": {"type": "nvme", "protocol": "NVMe"},
            "nvme_self_test_log": {"table": []},
        })
        hal.get_extended_selftest_log = AsyncMock()

        await build_preview(hal, [disk], {}, q.QueueSettings(), now=NOW)

        hal.get_extended_selftest_log.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
