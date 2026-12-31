import asyncio
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from src.config.models import MasterConfig, NotificationConfig
from src.core.selftest import DailyTestPlan, DriveTestTarget, SelfTestConfig, SelfTestCoordinator, TestResult
from src.hal.base import DiskTelemetry, PoolTelemetry
from src.hal.simulator import SimulatorBackend
from src.process.scheduler import AutomatedScheduler
from src.utils.notifications import EmailNotifier


class _CompletedProcess:
    returncode = 0

    def __init__(self, output):
        self.output = output

    async def communicate(self):
        return self.output, b""


class TestIndependentScheduling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = MasterConfig()
        self.config.system.schedule_mode = "Weekly"
        self.config.system.schedule_days = ["1"]
        self.config.system.schedule_time = "08:00"
        self.config.smart_selftest.short_days_of_week = "3"
        self.config.smart_selftest.long_days_of_week = "3"
        self.scheduler = AutomatedScheduler.__new__(AutomatedScheduler)
        self.scheduler._run_lock = asyncio.Lock()
        self.scheduler.config_mgr = Mock(config=self.config)
        self.scheduler.hal = Mock()
        self.scheduler.last_automatic_run_date = None
        self.scheduler.last_run_date = None
        self.scheduler.last_run_status = ""
        self.scheduler.last_run_file = ""
        self.now = datetime(2026, 12, 30, 8, 5)

    async def test_test_day_runs_when_it_is_not_an_email_day(self):
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
            trigger.assert_awaited_once_with(automatic=True)
            await self.scheduler._check_and_trigger()
            trigger.assert_awaited_once()

    async def test_report_day_runs_when_no_test_day_is_selected(self):
        self.config.system.schedule_days = ["3"]
        self.config.smart_selftest.short_days_of_week = "1"
        self.config.smart_selftest.long_days_of_week = "1"
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
        trigger.assert_awaited_once_with(automatic=True)

    async def test_disabled_report_schedule_does_not_disable_enabled_tests(self):
        self.config.system.schedule_mode = "Disabled"
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
        trigger.assert_awaited_once_with(automatic=True)

    async def test_short_pause_resumes_after_expiry_without_blocking_long_tests(self):
        self.config.system.schedule_mode = "Disabled"
        self.config.smart_selftest.long_days_of_week = "1"
        self.config.smart_selftest.short_test_paused_until = self.now + timedelta(days=1)
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
            trigger.assert_not_awaited()

            self.config.smart_selftest.long_days_of_week = "3"
            await self.scheduler._check_and_trigger()
            trigger.assert_awaited_once_with(automatic=True)

            self.scheduler.last_automatic_run_date = None
            self.config.smart_selftest.long_days_of_week = "1"
            self.config.smart_selftest.short_test_paused_until = self.now - timedelta(seconds=1)
            await self.scheduler._check_and_trigger()
            self.assertEqual(trigger.await_count, 2)

    async def test_no_start_when_automatic_state_cannot_be_saved(self):
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=False),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
        trigger.assert_not_awaited()
        self.assertIsNone(self.scheduler.last_automatic_run_date)

    async def test_manual_run_does_not_suppress_automatic_run(self):
        self.scheduler.last_run_date = self.now.strftime("%Y-%m-%d")
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
            patch.object(self.scheduler, "trigger_scheduled_run", new_callable=AsyncMock) as trigger,
        ):
            clock.now.return_value = self.now
            await self.scheduler._check_and_trigger()
        trigger.assert_awaited_once_with(automatic=True)

    async def test_manual_run_is_rejected_while_another_run_is_active(self):
        await self.scheduler._run_lock.acquire()
        try:
            result = await self.scheduler.trigger_scheduled_run(force_email=True)
            self.assertFalse(result)
            self.assertIn("already in progress", self.scheduler.last_run_status)
        finally:
            self.scheduler._run_lock.release()

    def test_restart_preserves_separate_automatic_day_after_manual_report(self):
        state = {
            "last_run_date": "2026-12-30",
            "last_automatic_run_date": "2026-12-29",
        }
        with (
            patch("src.process.scheduler.StateCacheManager.load_scheduler_state", return_value=state),
            patch.object(AutomatedScheduler, "_audit_todays_existing_reports"),
        ):
            scheduler = AutomatedScheduler(Mock(config=self.config), Mock())
        self.assertEqual(scheduler.last_automatic_run_date, "2026-12-29")

    def test_legacy_scheduler_state_prevents_duplicate_test_after_upgrade(self):
        with (
            patch("src.process.scheduler.StateCacheManager.load_scheduler_state", return_value={
                "last_run_date": "2026-12-30",
            }),
            patch.object(AutomatedScheduler, "_audit_todays_existing_reports"),
        ):
            scheduler = AutomatedScheduler(Mock(config=self.config), Mock())
        self.assertEqual(scheduler.last_automatic_run_date, "2026-12-30")

    async def test_automatic_report_uses_email_day_and_explains_unscheduled_tests(self):
        self.config.system.schedule_days = ["3"]
        self.config.smart_selftest.short_days_of_week = "1"
        self.config.smart_selftest.long_days_of_week = "1"
        self.scheduler.hal.get_disks = AsyncMock(return_value=[])
        self.scheduler.hal.get_zpools = AsyncMock(return_value=[])
        self.scheduler._prepare_test_schedule = AsyncMock(return_value=({}, "available", {}))
        plan = DailyTestPlan(date_str="2026-12-30", day_name="Wednesday", day_of_week=3)
        coordinator = Mock()
        coordinator.plan_tests.return_value = plan
        coordinator.execute_plan = AsyncMock(return_value=[])
        generator = Mock()
        generator.generate_report = AsyncMock(return_value=(
            Path("report.html"), None, True, "Sent",
        ))
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.SelfTestCoordinator", return_value=coordinator),
            patch("src.core.reporting.generator.ReportGenerator", return_value=generator),
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
        ):
            clock.now.return_value = self.now
            self.assertTrue(await self.scheduler.trigger_scheduled_run(automatic=True))
        kwargs = generator.generate_report.await_args.kwargs
        self.assertTrue(kwargs["send_email"])
        self.assertIn("Short tests are not scheduled today.", kwargs["self_test_notes"])
        self.assertIn("Long tests are not scheduled today.", kwargs["self_test_notes"])

    async def test_report_indicates_automatic_short_test_pause(self):
        self.config.system.schedule_days = ["3"]
        self.config.smart_selftest.short_test_paused_until = self.now + timedelta(days=1)
        self.scheduler.hal.get_disks = AsyncMock(return_value=[])
        self.scheduler.hal.get_zpools = AsyncMock(return_value=[])
        self.scheduler._prepare_test_schedule = AsyncMock(return_value=({}, "available", {}))
        coordinator = Mock()
        coordinator.plan_tests.return_value = DailyTestPlan(
            date_str="2026-12-30", day_name="Wednesday", day_of_week=3
        )
        coordinator.execute_plan = AsyncMock(return_value=[])
        generator = Mock()
        generator.generate_report = AsyncMock(return_value=(Path("report.html"), None, True, "Sent"))
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.SelfTestCoordinator", return_value=coordinator) as make_coordinator,
            patch("src.core.reporting.generator.ReportGenerator", return_value=generator),
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
        ):
            clock.now.return_value = self.now
            self.assertTrue(await self.scheduler.trigger_scheduled_run(automatic=True))
        self.assertEqual(make_coordinator.call_args.args[1].short_test_mode, 3)
        notes = generator.generate_report.await_args.kwargs["self_test_notes"]
        self.assertTrue(any("Short tests are paused until" in note for note in notes))

    async def test_automatic_test_day_does_not_email_on_other_report_day(self):
        self.scheduler.hal.get_disks = AsyncMock(return_value=[])
        self.scheduler.hal.get_zpools = AsyncMock(return_value=[])
        self.scheduler._prepare_test_schedule = AsyncMock(return_value=({}, "available", {}))
        coordinator = Mock()
        coordinator.plan_tests.return_value = DailyTestPlan(
            date_str="2026-12-30", day_name="Wednesday", day_of_week=3
        )
        coordinator.execute_plan = AsyncMock(return_value=[])
        generator = Mock()
        generator.generate_report = AsyncMock(return_value=(Path("report.html"), None, False, "Skipped"))
        with (
            patch("src.process.scheduler.datetime") as clock,
            patch("src.process.scheduler.SelfTestCoordinator", return_value=coordinator),
            patch("src.core.reporting.generator.ReportGenerator", return_value=generator),
            patch("src.process.scheduler.StateCacheManager.save_scheduler_state", return_value=True),
        ):
            clock.now.return_value = self.now
            self.assertTrue(await self.scheduler.trigger_scheduled_run(automatic=True))
        self.assertFalse(generator.generate_report.await_args.kwargs["send_email"])


class TestScheduledSelfTestAlerts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coordinator = SelfTestCoordinator(SimulatorBackend())
        self.coordinator.tracker = Mock()
        self.target = DriveTestTarget(
            name="nvme0n1",
            device_path="/dev/nvme0n1",
            serial="SERIAL123",
            model="Example NVMe",
            drive_type="NVME",
        )

    async def test_execute_plan_starts_short_and_long_tests_concurrently(self):
        long_target = DriveTestTarget(
            name="sda",
            device_path="/dev/sda",
            serial="SERIAL456",
            model="Example SATA",
        )
        plan = DailyTestPlan(
            date_str="2026-12-17",
            day_name="Thursday",
            day_of_week=4,
            short_test_drives=[self.target],
            long_test_drives=[long_target],
        )
        both_started = asyncio.Event()
        started = []

        async def start_test(target, test_type):
            started.append((target.name, test_type))
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return TestResult(
                device=target.name,
                serial=target.serial,
                model=target.model,
                test_type=test_type,
                status="FAILED_TO_START",
                message="Expected test stub",
            )

        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(short_completion_delay_seconds=0, long_test_mode=3),
        )
        coordinator.tracker = Mock()
        with patch.object(coordinator, "_start_test", side_effect=start_test) as start:
            await asyncio.wait_for(coordinator.execute_plan(plan), timeout=2)

        self.assertEqual(set(started), {("nvme0n1", "short"), ("sda", "long")})
        self.assertEqual(start.await_count, 2)

    async def test_execute_plan_monitors_an_already_running_short_test(self):
        result = TestResult(
            device=self.target.name,
            serial=self.target.serial,
            model=self.target.model,
            test_type="short",
            status="ALREADY_RUNNING",
            message="Self-test routine in progress, 90% remaining",
            progress_percent=10.0,
            baseline_signature="previous-result",
        )
        plan = DailyTestPlan(
            date_str="2026-12-17",
            day_name="Thursday",
            day_of_week=4,
            short_test_drives=[self.target],
        )
        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(short_completion_delay_seconds=1),
        )
        coordinator.tracker = Mock()

        with (
            patch.object(coordinator, "_start_test", return_value=result),
            patch.object(coordinator, "_monitor_test", new_callable=AsyncMock) as monitor,
        ):
            results = await coordinator.execute_plan(plan)

        self.assertEqual(results[0].status, "ALREADY_RUNNING")
        monitor.assert_awaited_once()

    async def test_start_test_preserves_progress_for_existing_test(self):
        self.coordinator._read_test_state = AsyncMock(
            return_value=(
                "IN_PROGRESS",
                "Short offline self-test routine in progress, 90% remaining",
                10.0,
                "previous-result",
            )
        )

        result = await self.coordinator._start_test(self.target, "short")

        self.assertEqual(result.status, "ALREADY_RUNNING")
        self.assertEqual(result.progress_percent, 10.0)
        self.assertEqual(result.baseline_signature, "previous-result")

    async def test_ata_running_without_percentage_has_unknown_progress(self):
        target = DriveTestTarget(
            name="sda", device_path="/dev/sda", serial="S", model="Disk",
            interface_type="SATA",
        )
        status = {"ata_smart_data": {"self_test": {"status": {"string": "Self-test in progress"}}}}
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[
                _CompletedProcess(json.dumps(status).encode()),
                _CompletedProcess(b""),
            ]),
        ):
            state, _, progress, _ = await self.coordinator._read_test_state(target, "short")
        self.assertEqual(state, "IN_PROGRESS")
        self.assertIsNone(progress)

    async def test_short_duration_query_uses_ata_estimate_and_nvme_default(self):
        disks = [
            DiskTelemetry(
                name="sda",
                device_path="/dev/sda",
                serial="SATA123",
                model="Example SATA",
                drive_type="HDD",
                capacity_bytes=1,
                capacity_human="1 B",
                temperature_c=20,
                smart_status="PASSED",
            ),
            DiskTelemetry(
                name="nvme0n1",
                device_path="/dev/nvme0n1",
                serial="NVME123",
                model="Example NVMe",
                drive_type="NVME",
                interface_type="NVME",
                capacity_bytes=1,
                capacity_human="1 B",
                temperature_c=20,
                smart_status="PASSED",
            ),
        ]
        process = _CompletedProcess(
            json.dumps({
                "ata_smart_data": {
                    "self_test": {"polling_minutes": {"short": 5}},
                },
            }).encode()
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as create_process:
            estimates = await self.coordinator.get_short_test_time_estimates(disks)

        self.assertEqual(estimates, {"sda": 300, "nvme0n1": 120})
        self.assertEqual(create_process.await_count, 2)

    async def test_short_duration_query_parses_smartctl_text_estimate(self):
        disks = [
            DiskTelemetry(
                name="sda",
                device_path="/dev/sda",
                serial="SATA123",
                model="Example SATA",
                drive_type="HDD",
                capacity_bytes=1,
                capacity_human="1 B",
                temperature_c=20,
                smart_status="PASSED",
            ),
        ]
        process = _CompletedProcess(
            b"Short self-test routine\nrecommended polling time: (  2) minutes."
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ):
            estimates = await self.coordinator.get_short_test_time_estimates(disks)

        self.assertEqual(estimates, {"sda": 120})

    async def test_sas_short_duration_uses_two_minute_protocol_default(self):
        disks = [
            DiskTelemetry(
                name="sda",
                device_path="/dev/sda",
                serial="SAS123",
                model="Example SAS",
                drive_type="HDD",
                interface_type="SAS",
                capacity_bytes=1,
                capacity_human="1 B",
                temperature_c=20,
                smart_status="PASSED",
            ),
        ]
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=_CompletedProcess(b"{}")),
        ) as create_process:
            estimates = await self.coordinator.get_short_test_time_estimates(disks)

        self.assertEqual(estimates, {"sda": 120})
        create_process.assert_awaited_once()
        self.assertEqual(disks[0].smart_short_duration_min, 2.0)
        self.assertEqual(disks[0].smart_short_duration_source, "protocol_default")

    async def test_sas_drives_are_planned_for_short_tests(self):
        sas_disk = DiskTelemetry(
            name="sds",
            device_path="/dev/sds",
            serial="SAS123",
            model="Example SAS",
            drive_type="HDD",
            interface_type="SAS",
            capacity_bytes=1,
            capacity_human="1 B",
            temperature_c=20,
            smart_status="PASSED",
        )
        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(short_test_mode=2, long_test_mode=3),
        )
        coordinator.tracker = Mock()

        plan = coordinator.plan_tests([sas_disk], [])

        self.assertEqual([drive.serial for drive in plan.short_test_drives], ["SAS123"])
        self.assertNotIn("SAS123", plan.skipped_drives)

    def test_long_test_is_deferred_for_active_pool_scrub(self):
        disk = DiskTelemetry(
            name="sda",
            device_path="/dev/sda",
            serial="POOLDRIVE",
            model="Example SATA",
            drive_type="HDD",
            pool="tank",
            capacity_bytes=6_000_000_000_000,
            capacity_human="6 TB",
            temperature_c=30,
            smart_status="PASSED",
        )
        pool = PoolTelemetry(
            name="tank",
            health="ONLINE",
            size_human="6 TB",
            free_human="1 TB",
            used_human="5 TB",
            used_percent=80,
            frag_percent=0,
            is_scan_active=True,
            scan_type="SCRUB",
            scan_status_known=True,
        )
        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(
                short_test_mode=3,
                long_test_mode=1,
                long_days_of_week=[7],
            ),
        )
        coordinator.tracker = Mock()
        coordinator.tracker.get_rotation_index.return_value = 0

        plan = coordinator.plan_tests(
            [disk],
            [pool],
            target_date=datetime(2026, 12, 20, 0, 0),
        )

        self.assertEqual(plan.long_test_drives, [])
        self.assertIn("currently scrubbing", plan.skipped_drives["POOLDRIVE"])

    def test_long_test_is_deferred_when_duration_and_buffer_reach_scrub(self):
        disk = DiskTelemetry(
            name="sda",
            device_path="/dev/sda",
            serial="POOLDRIVE",
            model="Example SATA",
            drive_type="HDD",
            pool="tank",
            capacity_bytes=6_000_000_000_000,
            capacity_human="6 TB",
            temperature_c=30,
            smart_status="PASSED",
            smart_long_duration_min=120,
            smart_duration_source="smartctl",
        )
        pool = PoolTelemetry(
            name="tank",
            health="ONLINE",
            size_human="6 TB",
            free_human="1 TB",
            used_human="5 TB",
            used_percent=80,
            frag_percent=0,
            scan_status_known=True,
        )
        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(
                short_test_mode=3,
                long_test_mode=1,
                long_days_of_week=[7],
            ),
        )
        coordinator.tracker = Mock()
        coordinator.tracker.get_rotation_index.return_value = 0

        plan = coordinator.plan_tests(
            [disk],
            [pool],
            target_date=datetime(2026, 12, 20, 0, 0),
            scrub_schedules={
                "tank": {
                    "enabled": True,
                    "day_of_week": "Sunday",
                    "hour": 1,
                    "minute": 0,
                    "threshold_days": 35,
                },
            },
            scrub_schedule_status="available",
        )

        self.assertEqual(plan.long_test_drives, [])
        self.assertIn("safety buffer", plan.skipped_drives["POOLDRIVE"])

    def test_long_day_assignments_preserve_weekly_rotation_dates(self):
        disks = [
            DiskTelemetry(
                name=name,
                device_path=f"/dev/{name}",
                serial=serial,
                model="Example SATA",
                drive_type="HDD",
                capacity_bytes=1_000_000_000_000,
                capacity_human="1 TB",
                temperature_c=30,
                smart_status="PASSED",
            )
            for name, serial in (("sda", "SERIAL_A"), ("sdb", "SERIAL_B"))
        ]
        coordinator = SelfTestCoordinator(
            SimulatorBackend(),
            SelfTestConfig(
                short_test_mode=3,
                long_test_mode=1,
                long_drives_per_day=1,
                long_days_of_week=[1],
            ),
        )
        coordinator.tracker.data = {"rotation_index": 0, "drives": {}}
        start = datetime(2026, 12, 21, 8, 0)

        with patch(
            "src.core.selftest.coordinator.StateCacheManager.save_drive_schedule_metadata",
            return_value=True,
        ):
            assignments = coordinator.assign_long_test_days(
                disks,
                [],
                start_time=start,
            )

        self.assertEqual(assignments["SERIAL_A"], "2026-12-21")
        self.assertEqual(assignments["SERIAL_B"], "2026-12-28")
        today = coordinator.plan_tests(disks, [], target_date=start)
        next_week = coordinator.plan_tests(
            disks,
            [],
            target_date=datetime(2026, 12, 28, 8, 0),
        )
        self.assertEqual([drive.serial for drive in today.long_test_drives], ["SERIAL_A"])
        self.assertEqual([drive.serial for drive in next_week.long_test_drives], ["SERIAL_B"])

    async def test_sas_duration_metadata_parses_smartctl_extended_seconds(self):
        target = DriveTestTarget(
            name="sds",
            device_path="/dev/sds",
            serial="SAS123",
            model="Example SAS",
            drive_type="HDD",
            interface_type="SAS",
            capacity_bytes=6_000_000_000_000,
        )
        process = _CompletedProcess(
            b"Long (extended) Self-test duration: 32928 seconds\n"
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ):
            metadata = await self.coordinator.query_test_duration_metadata(target)

        self.assertEqual(metadata["smart_short_duration_min"], 2.0)
        self.assertEqual(metadata["smart_short_duration_source"], "protocol_default")
        self.assertEqual(metadata["smart_long_duration_min"], 549)
        self.assertEqual(metadata["smart_duration_source"], "smartctl")

    async def test_sas_short_start_accepts_smartctl_bitmask_with_begin_message(self):
        target = DriveTestTarget(
            name="sds",
            device_path="/dev/sds",
            serial="SAS123",
            model="Example SAS",
            interface_type="SAS",
        )
        self.coordinator._read_test_state = AsyncMock(
            return_value=("PASSED", "Background short Completed", 100.0, "old-result")
        )
        process = _CompletedProcess(b"Short Background Self Test has begun")
        process.returncode = 4

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ):
            result = await self.coordinator._start_test(target, "short")

        self.assertEqual(result.status, "IN_PROGRESS")
        self.assertEqual(result.test_type, "short")
        self.assertIsNotNone(result.started_at_monotonic)

    async def test_sas_wait_uses_three_minute_default_and_learned_floor(self):
        disk = DiskTelemetry(
            name="sds",
            device_path="/dev/sds",
            serial="SAS123",
            model="Example SAS",
            drive_type="HDD",
            interface_type="SAS",
            capacity_bytes=6_000_000_000_000,
            capacity_human="6 TB",
            temperature_c=30,
            smart_status="PASSED",
        )
        metadata = {
            "smart_short_duration_min": 2.0,
            "smart_short_duration_source": "protocol_default",
            "smart_long_duration_min": 548.8,
            "smart_duration_source": "smartctl",
        }
        with (
            patch.object(
                self.coordinator,
                "query_test_duration_metadata",
                new=AsyncMock(return_value=metadata),
            ),
            patch(
                "src.core.selftest.coordinator.StateCacheManager.get_short_test_duration_history",
                return_value=[],
            ),
        ):
            default_wait = await self.coordinator.get_suggested_short_test_wait([disk])

        self.assertEqual(default_wait, 180)

        with (
            patch.object(
                self.coordinator,
                "query_test_duration_metadata",
                new=AsyncMock(return_value=metadata),
            ),
            patch(
                "src.core.selftest.coordinator.StateCacheManager.get_short_test_duration_history",
                return_value=[90, 95, 100, 105, 110],
            ),
        ):
            faster_wait = await self.coordinator.get_suggested_short_test_wait([disk])

        self.assertEqual(faster_wait, 150)

        with (
            patch.object(
                self.coordinator,
                "query_test_duration_metadata",
                new=AsyncMock(return_value=metadata),
            ),
            patch(
                "src.core.selftest.coordinator.StateCacheManager.get_short_test_duration_history",
                return_value=[190, 195, 200, 205, 210],
            ),
        ):
            slower_wait = await self.coordinator.get_suggested_short_test_wait([disk])

        self.assertIsNotNone(slower_wait)
        assert slower_wait is not None
        self.assertGreater(slower_wait, 180)

    async def test_scsi_json_status_uses_result_codes_and_logged_test_type(self):
        active = {
            "scsi_self_test_0": {
                "test": {"string": "Background short"},
                "result": {"value": 15, "string": "Self test in progress..."},
            },
        }
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(
                return_value=_CompletedProcess(json.dumps(active).encode())
            ),
        ):
            state, message, _, active_signature = await self.coordinator._read_test_state(
                DriveTestTarget(
                    name="sds",
                    device_path="/dev/sds",
                    serial="SAS123",
                    model="Example SAS",
                    interface_type="SAS",
                ),
                "short",
            )

        self.assertEqual(state, "IN_PROGRESS")
        self.assertIn("short", message.lower())

        completed = {
            "scsi_self_test_0": {
                "test": {"string": "Background short"},
                "result": {"value": 0, "string": "Completed"},
            },
        }
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(
                return_value=_CompletedProcess(json.dumps(completed).encode())
            ),
        ):
            state, message, _, completed_signature = await self.coordinator._read_test_state(
                DriveTestTarget(
                    name="sds",
                    device_path="/dev/sds",
                    serial="SAS123",
                    model="Example SAS",
                    interface_type="SAS",
                ),
                "short",
            )

        self.assertEqual(state, "PASSED")
        self.assertIn("Completed", message)
        self.assertNotEqual(active_signature, completed_signature)

    async def test_smartctl_log_type_prevents_extended_test_being_called_short(self):
        target = DriveTestTarget(
            name="sdc",
            device_path="/dev/sdc",
            serial="SATA123",
            model="Example SATA",
            drive_type="HDD",
            interface_type="SATA",
        )
        capabilities = _CompletedProcess(json.dumps({
            "ata_smart_data": {
                "self_test": {
                    "status": {
                        "string": "Self-test routine in progress",
                        "remaining_percent": 10,
                    },
                },
            },
        }).encode())
        selftest_log = _CompletedProcess(
            b"# 1  Extended offline    Self-test routine in progress 10%  55741  -\n"
            b"# 2  Short offline       Completed without error       00%  55720  -\n"
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[capabilities, selftest_log]),
        ):
            state, message, progress, _ = await self.coordinator._read_test_state(target, "short")

        self.assertEqual(state, "IN_PROGRESS")
        self.assertIn("Extended offline", message)
        self.assertEqual(progress, 90.0)

        self.coordinator._read_test_state = AsyncMock(
            return_value=(state, message, progress, "existing-extended-test")
        )
        result = await self.coordinator._start_test(target, "short")

        self.assertEqual(result.status, "ALREADY_RUNNING")
        self.assertEqual(result.test_type, "long")
        self.assertIn("requested short test was not started", result.message.lower())

    async def test_sas_selftest_log_reports_actual_active_test_type(self):
        target = DriveTestTarget(
            name="sds",
            device_path="/dev/sds",
            serial="SAS123",
            model="Example SAS",
            drive_type="HDD",
            interface_type="SAS",
        )
        selftest_log = _CompletedProcess(
            b"Self-test execution status: 90% of test remaining\n"
            b"# 1  Background long  Self test in progress ... NOW\n"
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=selftest_log),
        ) as create_process:
            state, message, progress, _ = await self.coordinator._read_test_state(target, "short")

        self.assertEqual(state, "IN_PROGRESS")
        self.assertIn("Background long", message)
        self.assertEqual(progress, 10.0)
        create_process.assert_awaited_once()

    async def test_nvme_self_test_log_fields_report_progress_and_failure(self):
        in_progress = {
            "Current Device Self-Test Operation": 2,
            "Current Device Self-Test Completion": 41,
            "List of Valid Reports": [
                {"Self test result": 15},
                {"Self test code": 2, "Self test result": 6},
            ],
        }
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=_CompletedProcess(json.dumps(in_progress).encode())),
        ):
            state, message, progress, in_progress_signature = await self.coordinator._read_test_state(
                self.target, "long"
            )

        self.assertEqual(state, "IN_PROGRESS")
        self.assertIn("41%", message)
        self.assertEqual(progress, 41.0)

        failed = {
            "Current Device Self-Test Operation": 0,
            "Current Device Self-Test Completion": 0,
            "List of Valid Reports": [
                {"Self test code": 2, "Self test result": 6},
            ],
        }
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=_CompletedProcess(json.dumps(failed).encode())),
        ):
            state, _, _, failed_signature = await self.coordinator._read_test_state(self.target, "long")

        self.assertEqual(state, "FAILED")
        self.assertNotEqual(in_progress_signature, failed_signature)

        failed_segment = {
            "Current Device Self-Test Operation": 0,
            "List of Valid Reports": [
                {"Self test code": 2, "Self test result": 7},
            ],
        }
        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=_CompletedProcess(json.dumps(failed_segment).encode())),
        ):
            state, _, _, _ = await self.coordinator._read_test_state(self.target, "long")

        self.assertEqual(state, "FAILED")

    async def test_confirmed_new_long_failure_calls_notification_once(self):
        result = TestResult(
            device=self.target.name,
            serial=self.target.serial,
            model=self.target.model,
            test_type="long",
            status="IN_PROGRESS",
            baseline_signature="previous-result",
        )
        self.coordinator._read_test_state = AsyncMock(
            return_value=("FAILED", "Completed with read failure", 100.0, "new-result")
        )
        notify = AsyncMock()

        with patch("src.core.selftest.coordinator.asyncio.sleep", new=AsyncMock()):
            await self.coordinator._monitor_test(self.target, result, notify, lambda _: None)

        self.assertEqual(result.status, "FAILED")
        notify.assert_awaited_once_with(result)

    async def test_confirmed_short_success_records_elapsed_runtime(self):
        result = TestResult(
            device=self.target.name,
            serial=self.target.serial,
            model=self.target.model,
            test_type="short",
            status="IN_PROGRESS",
            baseline_signature="previous-result",
            started_at_monotonic=asyncio.get_running_loop().time() - 90,
        )
        self.coordinator._read_test_state = AsyncMock(
            return_value=("PASSED", "Completed without error", 100.0, "new-result")
        )

        with (
            patch("src.core.selftest.coordinator.asyncio.sleep", new=AsyncMock()),
            patch(
                "src.core.selftest.coordinator.StateCacheManager.record_short_test_duration",
                return_value=True,
            ) as record_duration,
        ):
            await self.coordinator._monitor_test(self.target, result, None, lambda _: None)

        self.assertEqual(result.status, "PASSED")
        record_duration.assert_called_once()
        self.assertEqual(record_duration.call_args.args[0], self.target.serial)
        self.assertGreaterEqual(record_duration.call_args.args[1], 90)

    async def test_old_failure_result_remains_in_progress_without_stale_progress(self):
        result = TestResult(
            device=self.target.name,
            serial=self.target.serial,
            model=self.target.model,
            test_type="long",
            status="IN_PROGRESS",
            baseline_signature="same-result",
            progress_percent=90.0,
        )
        self.coordinator._read_test_state = AsyncMock(
            return_value=("FAILED", "Old read failure", 100.0, "same-result")
        )
        notify = AsyncMock()

        with (
            self.assertRaises(asyncio.CancelledError),
            patch(
                "src.core.selftest.coordinator.asyncio.sleep",
                new=AsyncMock(side_effect=[None, asyncio.CancelledError()]),
            ),
        ):
            await self.coordinator._monitor_test(self.target, result, notify, lambda _: None)

        self.assertEqual(result.status, "IN_PROGRESS")
        self.assertIsNone(result.progress_percent)
        self.assertIn("previous drive-log entry is unchanged", result.message)
        notify.assert_not_awaited()

    async def test_aborted_long_test_does_not_send_failure_email(self):
        result = TestResult(
            device=self.target.name,
            serial=self.target.serial,
            model=self.target.model,
            test_type="long",
            status="IN_PROGRESS",
            baseline_signature="previous-result",
        )
        self.coordinator._read_test_state = AsyncMock(
            return_value=("ABORTED", "Test was interrupted", 100.0, "new-result")
        )
        notify = AsyncMock()

        with patch("src.core.selftest.coordinator.asyncio.sleep", new=AsyncMock()):
            await self.coordinator._monitor_test(self.target, result, notify, lambda _: None)

        self.assertEqual(result.status, "ABORTED")
        notify.assert_not_awaited()

    def test_long_test_failure_alerts_are_enabled_by_default(self):
        self.assertTrue(NotificationConfig().email_on_long_test_failure)

    def test_short_test_wait_default_is_three_minutes(self):
        self.assertEqual(SelfTestConfig().short_completion_delay_seconds, 180)
        self.assertEqual(MasterConfig().smart_selftest.short_test_delay_seconds, 180)

    def test_long_test_failure_email_setting_disables_sending(self):
        config = NotificationConfig(email_enabled=True, email_on_long_test_failure=False)

        sent, message = EmailNotifier.send_self_test_failure_email(
            config,
            "host",
            "sda",
            "SERIAL123",
            "Example drive",
            "long",
            "Read failure",
        )

        self.assertFalse(sent)
        self.assertIn("disabled", message.lower())

    def test_failure_email_uses_alert_recipient_and_escapes_drive_details(self):
        config = NotificationConfig(
            email_enabled=True,
            email_on_long_test_failure=True,
            smtp_server="smtp.example.test",
            smtp_port=587,
            use_tls=True,
            from_address="sender@example.test",
            alert_email="alerts@example.test",
            to_addresses=["reports@example.test"],
        )
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        credentials = {
            "server": "smtp.example.test",
            "port": 587,
            "security": "TLS",
            "user": "sender@example.test",
            "from_addr": "sender@example.test",
            "from_name": "MultiReport",
        }

        with (
            patch.object(EmailNotifier, "get_smtp_credentials", return_value=credentials),
            patch.object(EmailNotifier, "_authenticate_smtp"),
            patch("src.utils.notifications.smtplib.SMTP", return_value=smtp),
        ):
            sent, _ = EmailNotifier.send_self_test_failure_email(
                config,
                "host",
                "sd<1",
                "SERIAL123",
                "Example <drive>",
                "long",
                "Read <failure>",
            )

        self.assertTrue(sent)
        smtp.sendmail.assert_called_once()
        _, recipients, message = smtp.sendmail.call_args.args
        self.assertEqual(recipients, ["alerts@example.test"])
        self.assertIn("sd&lt;1", message)
        self.assertIn("Read &lt;failure&gt;", message)

    def test_failure_email_falls_back_to_primary_recipients_for_placeholder_alert(self):
        config = NotificationConfig(
            email_enabled=True,
            email_on_long_test_failure=True,
            smtp_server="smtp.example.test",
            from_address="sender@example.test",
            alert_email="email@example.com",
            to_addresses=["reports@example.test"],
        )
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        credentials = {
            "server": "smtp.example.test",
            "port": 587,
            "security": "TLS",
            "user": "sender@example.test",
            "from_addr": "sender@example.test",
            "from_name": "MultiReport",
        }

        with (
            patch.object(EmailNotifier, "get_smtp_credentials", return_value=credentials),
            patch.object(EmailNotifier, "_authenticate_smtp"),
            patch("src.utils.notifications.smtplib.SMTP", return_value=smtp),
        ):
            sent, _ = EmailNotifier.send_self_test_failure_email(
                config,
                "host",
                "sda",
                "SERIAL123",
                "Example drive",
                "long",
                "Read failure",
            )

        self.assertTrue(sent)
        _, recipients, _ = smtp.sendmail.call_args.args
        self.assertEqual(recipients, ["reports@example.test"])


if __name__ == "__main__":
    unittest.main()
