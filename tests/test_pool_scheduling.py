import json
import unittest
from unittest.mock import AsyncMock, patch

from src.core.selftest import SelfTestCoordinator
from src.hal.base import PoolTelemetry
from src.hal.live import HostSystemBackend, _parse_zpool_scan_status


class _CompletedProcess:
    returncode = 0

    def __init__(self, output):
        self.output = output

    async def communicate(self):
        return self.output, b""


class TestPoolScheduling(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _pool():
        return PoolTelemetry(
            name="tank",
            health="ONLINE",
            size_human="10 TB",
            free_human="5 TB",
            used_human="5 TB",
            used_percent=50,
            frag_percent=0,
        )

    def test_zpool_status_parser_detects_active_scrub_and_resilver(self):
        output = (
            "  pool: tank\n"
            " state: ONLINE\n"
            " scan: scrub in progress since Fri Dec 18 14:00:00 2026\n"
            "  5.2T scanned at 1.2G/s, 20% done\n"
            "\n"
            "  pool: backup\n"
            " state: ONLINE\n"
            " scan: resilver in progress since Fri Dec 18 13:00:00 2026\n"
        )

        states = _parse_zpool_scan_status(output)

        self.assertTrue(states["tank"]["is_scan_active"])
        self.assertEqual(states["tank"]["scan_type"], "SCRUB")
        self.assertTrue(states["backup"]["is_scan_active"])
        self.assertEqual(states["backup"]["scan_type"], "RESILVER")

    def test_zpool_status_parser_extracts_completed_scrub_duration(self):
        output = (
            "  pool: tank\n"
            " state: ONLINE\n"
            " scan: scrub repaired 0B in 0 days 00:01:23 with 0 errors on Sun Dec 20 13:00:00 2026\n"
        )

        states = _parse_zpool_scan_status(output)

        self.assertEqual(states["tank"]["last_scrub_duration"], "0 days 00:01:23")

    async def test_truenas_scrub_schedule_is_normalized_by_pool_name(self):
        backend = HostSystemBackend()
        processes = [
            _CompletedProcess(json.dumps([{
                "id": 4,
                "pool": 2,
                "enabled": True,
                "schedule": {"minute": "0", "hour": "1", "dow": "0"},
                "threshold": 35,
            }]).encode()),
            _CompletedProcess(json.dumps([{"id": 2, "name": "tank"}]).encode()),
        ]

        with (
            patch.object(backend, "_is_truenas_host", return_value=True),
            patch("src.hal.live.shutil.which", return_value="/usr/bin/nsenter"),
            patch(
                "src.hal.live.asyncio.create_subprocess_exec",
                new=AsyncMock(side_effect=processes),
            ) as create_process,
        ):
            schedules, status = await backend.get_scrub_schedules(pools=[self._pool()])

        self.assertEqual(status, "available")
        self.assertEqual(schedules["tank"]["day_of_week"], "0")
        self.assertEqual(schedules["tank"]["hour"], "1")
        self.assertEqual(schedules["tank"]["threshold_days"], 35)
        self.assertEqual(schedules["tank"]["source"], "midclt")
        self.assertEqual(create_process.await_count, 2)

    async def test_scrub_schedule_query_is_skipped_for_non_truenas_hosts(self):
        backend = HostSystemBackend()

        with (
            patch.object(backend, "_is_truenas_host", return_value=False),
            patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock()) as create_process,
        ):
            schedules, status = await backend.get_scrub_schedules(pools=[self._pool()])

        self.assertEqual(schedules, {})
        self.assertEqual(status, "not_applicable")
        create_process.assert_not_awaited()

    async def test_scrub_schedule_query_is_skipped_without_zfs_pools(self):
        backend = HostSystemBackend()

        with (
            patch.object(backend, "_is_truenas_host", return_value=True),
            patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock()) as create_process,
        ):
            schedules, status = await backend.get_scrub_schedules(pools=[])

        self.assertEqual(schedules, {})
        self.assertEqual(status, "not_applicable")
        create_process.assert_not_awaited()

    def test_scrub_schedule_day_zero_maps_to_sunday(self):
        self.assertEqual(SelfTestCoordinator._parse_weekday("0"), 7)
        self.assertEqual(SelfTestCoordinator._parse_weekday("Monday"), 1)


if __name__ == "__main__":
    unittest.main()
