import unittest
from datetime import datetime, timedelta

from src.core.selftest import queue as q
from src.core.selftest.preview import build_preview, summarize_selftest_log
from src.hal.array_layout import parse_mdstat, parse_zpool_layout
from src.hal.base import DiskTelemetry, PoolTelemetry
from src.hal.live import _parse_zpool_scan_status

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


if __name__ == "__main__":
    unittest.main()
