import json
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from src.config.models import SmartSelftestConfig
from src.core.selftest import SelfTestConfig, SelfTestCoordinator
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

    def _next_scrub(self, last_finished, duration, hour="0", minute="0"):
        pool = self._pool()
        pool.last_scrub_timestamp = last_finished.timestamp()
        pool.last_scrub_duration = duration
        schedule = {"day_of_week": "sun", "hour": hour, "minute": minute, "threshold_days": 35}
        return SelfTestCoordinator._next_due_scrub_start(
            datetime(2026, 12, 30, 18, 0), schedule, pool
        )

    def test_scrub_is_due_one_day_before_threshold(self):
        cases = [
            (datetime(2026, 12, 27, 8, 12, 52), "07:12:50", "1", "0", datetime(2027, 1, 31, 1, 0)),
            (datetime(2026, 12, 20, 6, 8, 21), "06:08:19", "0", "0", datetime(2027, 1, 24, 0, 0)),
            (datetime(2026, 12, 27, 0, 16, 39), "00:01:37", "0", "15", datetime(2027, 1, 31, 0, 15)),
        ]
        for last_finished, duration, hour, minute, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(self._next_scrub(last_finished, duration, hour, minute), expected)

    def test_scrub_threshold_counts_from_start_of_long_scrub(self):
        # Started Sun Dec 27 00:00 and ran for 30 hours.
        next_scrub = self._next_scrub(datetime(2026, 12, 28, 6, 0), "1 days 06:00:00")

        self.assertEqual(next_scrub, datetime(2027, 1, 31, 0, 0))

    async def test_boot_pool_schedule_is_read_from_truenas_cron(self):
        backend = HostSystemBackend()
        pool = self._pool()
        pool.name = "boot-pool"
        cron = b"45 3 * * * root midclt call pool.scrub.run boot-pool 7 > /dev/null 2>&1\n"
        processes = [_CompletedProcess(b"[]"), _CompletedProcess(b"[]"), _CompletedProcess(cron)]

        with (
            patch.object(backend, "_is_truenas_host", return_value=True),
            patch("src.hal.live.shutil.which", return_value="/usr/bin/nsenter"),
            patch(
                "src.hal.live.asyncio.create_subprocess_exec",
                new=AsyncMock(side_effect=processes),
            ),
        ):
            schedules, status = await backend.get_scrub_schedules(pools=[pool])

        self.assertEqual(status, "available")
        pool.last_scrub_timestamp = datetime(2026, 12, 25, 16, 15, 52).timestamp()
        pool.last_scrub_duration = "00:27:40"
        self.assertEqual(
            SelfTestCoordinator._next_due_scrub_start(
                datetime(2026, 12, 30, 20, 0), schedules["boot-pool"], pool
            ),
            datetime(2027, 1, 1, 3, 45),
        )

    def test_truenas_is_detected_by_its_middleware_socket(self):
        with (
            patch("src.hal.live.Path.is_socket", return_value=True),
            patch("src.hal.live.Path.is_file", return_value=False),
        ):
            self.assertTrue(HostSystemBackend._is_truenas_host())

    def test_test_days_are_read_from_settings(self):
        model = SmartSelftestConfig(long_days_of_week="1,5", short_days_of_week="")

        config = SelfTestConfig.from_model(model)

        self.assertEqual(config.long_days_of_week, [1, 5])
        self.assertEqual(config.short_days_of_week, [])

    def test_scrub_schedule_day_zero_maps_to_sunday(self):
        self.assertEqual(SelfTestCoordinator._parse_weekday("0"), 7)
        self.assertEqual(SelfTestCoordinator._parse_weekday("Monday"), 1)


if __name__ == "__main__":
    unittest.main()
