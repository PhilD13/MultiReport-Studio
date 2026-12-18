import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from src.config.models import MasterConfig, NotificationConfig
from src.core.selftest import DailyTestPlan, DriveTestTarget, SelfTestConfig, SelfTestCoordinator, TestResult
from src.hal.base import DiskTelemetry
from src.hal.simulator import SimulatorBackend
from src.utils.notifications import EmailNotifier


class _CompletedProcess:
    returncode = 0

    def __init__(self, output):
        self.output = output

    async def communicate(self):
        return self.output, b""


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
                "Self-test routine in progress, 90% remaining",
                10.0,
                "previous-result",
            )
        )

        result = await self.coordinator._start_test(self.target, "short")

        self.assertEqual(result.status, "ALREADY_RUNNING")
        self.assertEqual(result.progress_percent, 10.0)
        self.assertEqual(result.baseline_signature, "previous-result")

    async def test_short_duration_query_uses_ata_estimate_and_skips_nvme(self):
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
                    "capabilities": {"short_test_polling_minutes": 5},
                },
            }).encode()
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as create_process:
            estimates = await self.coordinator.get_short_test_time_estimates(disks)

        self.assertEqual(estimates, {"sda": 300})
        create_process.assert_awaited_once()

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
            b"Short self-test routine recommended polling time: (  2) minutes."
        )

        with patch(
            "src.core.selftest.coordinator.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ):
            estimates = await self.coordinator.get_short_test_time_estimates(disks)

        self.assertEqual(estimates, {"sda": 120})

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

    def test_short_test_wait_default_is_133_seconds(self):
        self.assertEqual(SelfTestConfig().short_completion_delay_seconds, 133)
        self.assertEqual(MasterConfig().smart_selftest.short_test_delay_seconds, 133)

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
