import asyncio
import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from src.core.selftest import queue as q
from src.core.selftest.observation import observe_self_test, observe_tracked_tests, reconcile_tracked_tests
from src.hal.base import DiskTelemetry
from src.hal.live import HostSystemBackend

NOW = datetime(2027, 1, 4, 9)


def response(protocol, **fields):
    return {
        "smartctl": {"exit_status": 0},
        "device": {"protocol": protocol},
        "serial_number": "TEST_A",
        **fields,
    }


def ata_status(value, text=None):
    status = {"value": value}
    if text is not None:
        status["string"] = text
    return response("ATA", ata_smart_data={"self_test": {"status": status}})


def nvme_operation(value):
    return response("NVMe", nvme_self_test_log={"current_self_test_operation": {"value": value}})


def disk(serial, path, *, standby=False, drive_type="HDD", device_type=None):
    return DiskTelemetry(
        name=path.rsplit("/", 1)[-1],
        device_path=path,
        serial=serial,
        model="Example",
        drive_type=drive_type,
        capacity_bytes=1,
        capacity_human="1 B",
        temperature_c=0,
        smart_status="UNKNOWN",
        is_standby=standby,
        smartctl_device_type=device_type,
    )


class SelfTestObservationTests(unittest.TestCase):
    def test_real_ata_status_with_nonfatal_smartctl_exit_bits(self):
        fixture = Path(__file__).parent / "fixtures" / "smartctl" / "seagate_ironwolf_6tb_farm.json"
        data = json.loads(fixture.read_text())
        observation = observe_self_test(data, data["serial_number"])
        self.assertEqual(observation.state, q.TEST_STOPPED)
        self.assertIn("outcome is not established", observation.message)

    def test_ata_status_is_based_on_execution_register_not_old_log_or_health(self):
        for value, expected in ((0xF9, q.TEST_RUNNING), (0x00, q.TEST_STOPPED),
                                (0x70, q.TEST_STOPPED), (0x80, q.TEST_UNKNOWN)):
            with self.subTest(value=value):
                data = ata_status(value)
                data["smart_status"] = {"passed": True}
                data["ata_smart_self_test_log"] = {"standard": {"table": []}}
                self.assertEqual(observe_self_test(data, "TEST_A").state, expected)

        self.assertEqual(observe_self_test(ata_status(0, "test in progress"), "TEST_A").state, q.TEST_UNKNOWN)
        self.assertEqual(observe_self_test(ata_status(0xF0, "completed without error"), "TEST_A").state,
                         q.TEST_UNKNOWN)

    def test_nvme_requires_a_valid_current_operation(self):
        for value, expected in ((0, q.TEST_STOPPED), (1, q.TEST_RUNNING), (2, q.TEST_RUNNING),
                                (3, q.TEST_UNKNOWN), (-1, q.TEST_UNKNOWN), (True, q.TEST_UNKNOWN),
                                ("0", q.TEST_UNKNOWN)):
            with self.subTest(value=value):
                data = nvme_operation(value)
                data["nvme_self_test_log"]["table"] = [{"self_test_result": {"value": 0}}]
                self.assertEqual(observe_self_test(data, "TEST_A").state, expected)
        self.assertEqual(observe_self_test(response("NVMe", nvme_self_test_log={"table": []}),
                                          "TEST_A").state, q.TEST_UNKNOWN)
        contradictory = response("NVMe", nvme_self_test_log={
            "current_self_test_operation": {"value": 0, "string": "Self-test in progress"},
        })
        self.assertEqual(observe_self_test(contradictory, "TEST_A").state, q.TEST_UNKNOWN)

    def test_scsi_history_is_not_treated_as_current_idle_status(self):
        for value, expected in ((15, q.TEST_RUNNING), (0, q.TEST_UNKNOWN), (7, q.TEST_UNKNOWN)):
            with self.subTest(value=value):
                data = response("SCSI", scsi_self_test_0={"result": {"value": value}})
                self.assertEqual(observe_self_test(data, "TEST_A").state, expected)
        contradictory = response("SCSI", scsi_self_test_0={
            "result": {"value": 15, "string": "Completed without error"},
        })
        self.assertEqual(observe_self_test(contradictory, "TEST_A").state, q.TEST_UNKNOWN)

    def test_missing_identity_failed_query_and_bad_data_are_unknown(self):
        valid = ata_status(0)
        variants = [
            None,
            {},
            {**valid, "serial_number": "OTHER"},
            {**valid, "serial_number": ""},
            {**valid, "smartctl": {"exit_status": 1}},
            {**valid, "smartctl": {"exit_status": 2}},
            {**valid, "smartctl": {"exit_status": 4}},
            {**valid, "smartctl": {"exit_status": True}},
            {**valid, "smartctl": {}},
            {**valid, "device": {"protocol": "UNKNOWN"}},
            ata_status(True),
            ata_status("0"),
        ]
        for data in variants:
            with self.subTest(data=data):
                self.assertEqual(observe_self_test(data, "TEST_A").state, q.TEST_UNKNOWN)
        self.assertEqual(observe_self_test(valid, "").state, q.TEST_UNKNOWN)
        placeholder = {**valid, "serial_number": "UNKNOWN_SERIAL"}
        self.assertEqual(observe_self_test(placeholder, "UNKNOWN_SERIAL").state, q.TEST_UNKNOWN)

    def test_unknown_observation_blocks_and_stopped_does_not_record_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            with q.locked_queue(path) as queue:
                running = q.QueueDrive("TEST_A", 10, domain="a")
                other = q.QueueDrive("TEST_B", 10, domain="b")
                queue.mark_started(running, NOW)
                queue.save(path)
            with q.locked_queue(path, require_exists=True) as queue:
                observation = observe_self_test(response("ATA", ata_smart_self_test_log={
                    "standard": {"table": [{"status": {"value": 0}}]},
                }), "TEST_A")
                queue.reconcile_running({"TEST_A": observation.state}, NOW)
                self.assertEqual(queue.plan([running, other], {}, NOW).start, [])
                observation = observe_self_test(ata_status(0), "TEST_A")
                queue.reconcile_running({"TEST_A": observation.state}, NOW)
                self.assertIsNone(queue.drives["TEST_A"].last_passed)
                self.assertIn("TEST_A", [item.serial for item in queue.plan([running, other], {}, NOW).start])


class TrackedObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_tracked_drives_are_read_without_modifying_queue(self):
        queue = q.SelfTestQueue()
        queue.mark_started(q.QueueDrive("TEST_A", 10), NOW)
        queue.state_for("TEST_B").start_intent_at = NOW.isoformat()
        queue.state_for("TEST_C")
        drives = [disk("TEST_A", "/dev/sda"), disk("TEST_B", "/dev/sdb"), disk("TEST_C", "/dev/sdc")]
        read_smart = AsyncMock(side_effect=[
            ata_status(0xF9),
            {**ata_status(0), "serial_number": "TEST_B"},
        ])

        observations = await observe_tracked_tests(queue, drives, read_smart)

        self.assertEqual({serial: item.state for serial, item in observations.items()},
                         {"TEST_A": q.TEST_RUNNING, "TEST_B": q.TEST_STOPPED})
        self.assertEqual(read_smart.await_args_list, [call(drives[0]), call(drives[1])])
        self.assertEqual(queue.drives["TEST_A"].started_at, NOW.isoformat())
        self.assertEqual(queue.drives["TEST_B"].start_intent_at, NOW.isoformat())

    async def test_missing_ambiguous_standby_or_virtual_drives_are_not_read(self):
        queue = q.SelfTestQueue()
        for serial in ("MISSING", "DUPLICATE", "SLEEPING", "VIRTUAL", "PATH_A", "UNKNOWN_SERIAL"):
            queue.mark_started(q.QueueDrive(serial, 10), NOW)
        drives = [
            disk("DUPLICATE", "/dev/sda"),
            disk("duplicate", "/dev/sdb"),
            disk("SLEEPING", "/dev/sdc", standby=True),
            disk("VIRTUAL", "/dev/vda", drive_type="VIRTUAL"),
            disk("PATH_A", "/dev/sdd"),
            disk("PATH_B", "/dev/sdd"),
            disk("UNKNOWN_SERIAL", "/dev/sde"),
        ]
        read_smart = AsyncMock()

        observations = await observe_tracked_tests(queue, drives, read_smart)

        self.assertTrue(all(item.state == q.TEST_UNKNOWN for item in observations.values()))
        self.assertIn("missing", observations["MISSING"].message)
        self.assertIn("ambiguous", observations["DUPLICATE"].message)
        self.assertIn("standby", observations["SLEEPING"].message)
        self.assertIn("not a physical", observations["VIRTUAL"].message)
        self.assertIn("path", observations["PATH_A"].message)
        self.assertIn("identity", observations["UNKNOWN_SERIAL"].message)
        read_smart.assert_not_awaited()

    async def test_saved_identity_collision_and_reader_errors_remain_unknown(self):
        queue = q.SelfTestQueue()
        queue.mark_started(q.QueueDrive("TEST_A", 10), NOW)
        queue.state_for("test_a")
        read_smart = AsyncMock(return_value=ata_status(0))
        observations = await observe_tracked_tests(queue, [disk("TEST_A", "/dev/sda")], read_smart)
        self.assertIn("ambiguous", observations["TEST_A"].message)
        read_smart.assert_not_awaited()

        del queue.drives["test_a"]
        read_smart.side_effect = OSError("read failed")
        observations = await observe_tracked_tests(queue, [disk("TEST_A", "/dev/sda")], read_smart)
        self.assertEqual(observations["TEST_A"].state, q.TEST_UNKNOWN)
        self.assertIn("read failed", observations["TEST_A"].message)

    async def test_reader_response_must_still_match_drive_identity(self):
        queue = q.SelfTestQueue()
        queue.mark_started(q.QueueDrive("TEST_A", 10), NOW)
        wrong_drive = {**ata_status(0), "serial_number": "OTHER"}
        observations = await observe_tracked_tests(
            queue, [disk("TEST_A", "/dev/sda")], AsyncMock(return_value=wrong_drive))
        self.assertEqual(observations["TEST_A"].state, q.TEST_UNKNOWN)
        self.assertIn("does not match", observations["TEST_A"].message)

    async def test_placeholder_inventory_cannot_match_normalized_serial(self):
        queue = q.SelfTestQueue()
        queue.mark_started(q.QueueDrive("NA", 10), NOW)
        read_smart = AsyncMock()
        observations = await observe_tracked_tests(queue, [disk("N/A", "/dev/sda")], read_smart)
        self.assertEqual(observations["NA"].state, q.TEST_UNKNOWN)
        read_smart.assert_not_awaited()


class StandbySafeReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.backend = HostSystemBackend()
        self.disk = disk("TEST_A", "/dev/sda", device_type="sat")

    @staticmethod
    def process(data, returncode=0, stderr=b""):
        output = json.dumps(data).encode()
        return Mock(returncode=returncode, communicate=AsyncMock(return_value=(output, stderr)))

    async def test_ata_read_uses_explicit_transport_and_power_safeguards(self):
        process = self.process(ata_status(0xF9))
        with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as run:
            data = await self.backend.get_selftest_smart(self.disk)
        self.assertEqual(observe_self_test(data, "TEST_A").state, q.TEST_RUNNING)
        self.assertEqual(run.call_args.args, (
            "smartctl", "-j", "-n", "standby,3,5", "-d", "sat", "-i", "-c", "/dev/sda",
        ))

    async def test_unsupported_transport_unknown_type_or_standby_never_launches(self):
        variants = [
            disk("TEST_A", "/dev/sda", standby=True, device_type="sat"),
            disk("TEST_A", "/dev/sda", device_type=None),
            disk("TEST_A", "/dev/sda", device_type="auto"),
            disk("TEST_A", "/dev/sda", device_type="scsi"),
            disk("TEST_A", "/dev/sda", drive_type="VIRTUAL", device_type="sat"),
            disk("UNKNOWN_SERIAL", "/dev/sda", device_type="sat"),
            disk("TEST_A", "", device_type="sat"),
        ]
        sas = disk("TEST_A", "/dev/sda", device_type="scsi")
        sas.interface_type = "SAS"
        variants.append(sas)
        nvme = disk("TEST_A", "/dev/nvme0n1", drive_type="NVME", device_type="nvme")
        nvme.interface_type = "NVME"
        variants.append(nvme)
        with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock()) as run:
            for target in variants:
                with self.subTest(target=target), self.assertRaises(RuntimeError):
                    await self.backend.get_selftest_smart(target)
        run.assert_not_awaited()

    async def test_unknown_power_state_failures_and_changed_identity_are_rejected(self):
        cases = [
            self.process({}, returncode=3),
            self.process({}, returncode=5),
            self.process({**ata_status(0), "serial_number": "OTHER"}),
            self.process({**ata_status(0), "smartctl": {"exit_status": 64}}),
            self.process(response("SCSI")),
            Mock(returncode=0, communicate=AsyncMock(return_value=(b"{bad json", b""))),
        ]
        for process in cases:
            with self.subTest(process=process):
                with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
                    with self.assertRaises(RuntimeError):
                        await self.backend.get_selftest_smart(self.disk)

    async def test_mocked_reader_reconciliation_persists_without_recording_a_pass(self):
        running = q.QueueDrive("TEST_A", 10, domain="a")
        other = q.QueueDrive("TEST_B", 10, domain="b")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            with q.locked_queue(path) as queue:
                queue.mark_started(running, NOW)
                queue.save(path)
            for value, expected in ((0xF9, ["TEST_B"]), (0, ["TEST_A", "TEST_B"])):
                with self.subTest(value=value), q.locked_queue(path, require_exists=True) as queue:
                    process = self.process(ata_status(value))
                    with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
                        observations, notices = await reconcile_tracked_tests(
                            queue, path, [self.disk], self.backend.get_selftest_smart, NOW)
                    self.assertEqual(observations["TEST_A"].state,
                                     q.TEST_RUNNING if value else q.TEST_STOPPED)
                    if not value:
                        self.assertIn("unverified", notices[0].message)
                    self.assertEqual(
                        [item.serial for item in queue.plan([running, other], {}, NOW).start], expected)
                    self.assertIsNone(queue.drives["TEST_A"].last_passed)

    async def test_unsupported_power_check_blocks_queue_reconciliation(self):
        running = q.QueueDrive("TEST_A", 10, domain="a")
        other = q.QueueDrive("TEST_B", 10, domain="b")
        queue = q.SelfTestQueue()
        queue.mark_started(running, NOW)
        process = self.process({}, returncode=5)
        with patch("src.hal.live.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            observations = await observe_tracked_tests(queue, [self.disk], self.backend.get_selftest_smart)
        self.assertEqual(observations["TEST_A"].state, q.TEST_UNKNOWN)
        queue.reconcile_running({serial: item.state for serial, item in observations.items()}, NOW)
        self.assertEqual(queue.plan([running, other], {}, NOW).start, [])


class DurableReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unlocked_or_wrong_path_is_rejected_before_reading(self):
        reader = AsyncMock()
        queue = q.SelfTestQueue()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            queue.mark_started(q.QueueDrive("TEST_A", 10), NOW)
            with self.assertRaises(RuntimeError):
                await reconcile_tracked_tests(queue, path, [disk("TEST_A", "/dev/sda")], reader, NOW)
            with q.locked_queue(path) as locked:
                with self.assertRaises(ValueError):
                    await reconcile_tracked_tests(
                        locked, path.parent / "other.json", [disk("TEST_A", "/dev/sda")], reader, NOW)
        reader.assert_not_awaited()

    async def test_failed_directory_sync_invalidates_queue_until_reopened(self):
        running = q.QueueDrive("TEST_A", 10, domain="a")
        other = q.QueueDrive("TEST_B", 10, domain="b")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            with q.locked_queue(path) as queue:
                queue.mark_started(running, NOW)
                queue.save(path)
            with q.locked_queue(path, require_exists=True) as queue:
                with patch("src.core.selftest.queue.os.fsync", side_effect=[None, OSError("directory sync failed")]):
                    with self.assertRaisesRegex(OSError, "directory sync failed"):
                        await reconcile_tracked_tests(
                            queue, path, [disk("TEST_A", "/dev/sda")], AsyncMock(return_value=ata_status(0)), NOW)
                with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                    queue.plan([running, other], {}, NOW)
                with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                    queue.check_running([running], {}, {}, NOW)
                command = AsyncMock()
                with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                    await queue.start_with_intent(path, other, NOW, command)
                command.assert_not_awaited()
            with q.locked_queue(path, require_exists=True) as reopened:
                self.assertIsNone(reopened.drives["TEST_A"].last_passed)
                self.assertEqual(
                    [item.serial for item in reopened.plan([running, other], {}, NOW).start],
                    ["TEST_A", "TEST_B"],
                )

    async def test_released_lock_during_read_cannot_modify_or_save_state(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def reader(_disk):
            entered.set()
            await finish.wait()
            return ata_status(0)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            stack = ExitStack()
            queue = stack.enter_context(q.locked_queue(path))
            queue.mark_started(q.QueueDrive("TEST_A", 10), NOW)
            queue.save(path)
            previous = path.read_text()
            task = asyncio.create_task(
                reconcile_tracked_tests(queue, path, [disk("TEST_A", "/dev/sda")], reader, NOW))
            try:
                await entered.wait()
                stack.close()
            finally:
                finish.set()
                with self.assertRaisesRegex(RuntimeError, "active exclusive lock"):
                    await task
                stack.close()
            self.assertEqual(path.read_text(), previous)


if __name__ == "__main__":
    unittest.main()
