"""Conservative observations from a freshly read smartctl JSON response."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Tuple

from src.core.selftest.queue import Notice, SelfTestQueue, TEST_RUNNING, TEST_STOPPED, TEST_UNKNOWN
from src.hal.base import DiskTelemetry
from src.hal.smart_decoder import normalize_serial


@dataclass(frozen=True)
class TestObservation:
    state: str
    message: str


def _identity(serial: str) -> str:
    if serial.strip().upper() in ("", "UNKNOWN", "UNKNOWN_SERIAL", "NONE", "N/A"):
        return ""
    return normalize_serial(serial)


def observe_self_test(data: Any, expected_serial: str) -> TestObservation:
    """Classify current activity, not the outcome of any particular test.

    The caller must supply a fresh response and verify the inventory serial is
    unique. Historical logs and SMART health are not evidence of an idle drive.
    """
    if not isinstance(data, dict):
        return TestObservation(TEST_UNKNOWN, "The SMART response is not a JSON object.")

    device = data.get("device")
    smartctl = data.get("smartctl")
    if not isinstance(device, dict) or not isinstance(smartctl, dict):
        return TestObservation(TEST_UNKNOWN, "SMART device or command information is unavailable.")

    expected = _identity(expected_serial)
    actual_serial = data.get("serial_number") or device.get("serial_number")
    if not isinstance(actual_serial, str) or not expected or _identity(actual_serial) != expected:
        return TestObservation(TEST_UNKNOWN, "Drive identity is unavailable or does not match.")

    exit_status = smartctl.get("exit_status")
    if type(exit_status) is not int or not 0 <= exit_status <= 255 or exit_status & 7:
        return TestObservation(TEST_UNKNOWN, "The SMART query failed or its exit status is unavailable.")

    protocol = device.get("protocol")
    if not isinstance(protocol, str):
        return TestObservation(TEST_UNKNOWN, "The SMART protocol is unavailable.")
    protocol = protocol.upper()

    if protocol == "ATA":
        smart = data.get("ata_smart_data")
        test = smart.get("self_test") if isinstance(smart, dict) else None
        status = test.get("status") if isinstance(test, dict) else None
        if not isinstance(status, dict):
            return TestObservation(TEST_UNKNOWN, "ATA self-test execution status is unavailable.")
        value = status.get("value")
        if type(value) is not int or not 0 <= value <= 255:
            return TestObservation(TEST_UNKNOWN, "ATA self-test execution status is invalid.")
        code = value >> 4
        text = status.get("string")
        text = text.lower() if isinstance(text, str) else ""
        in_progress = "in progress" in text
        terminated = any(word in text for word in ("completed", "aborted", "interrupted", "failed", "fatal"))
        if (code == 15 and terminated) or (code != 15 and in_progress):
            return TestObservation(TEST_UNKNOWN, "ATA self-test status is contradictory.")
        if code == 15:
            return TestObservation(TEST_RUNNING, "ATA self-test is running.")
        if code <= 7:
            return TestObservation(TEST_STOPPED, "ATA self-test is not running; its outcome is not established.")
        return TestObservation(TEST_UNKNOWN, "ATA self-test execution status is reserved.")

    if protocol == "NVME":
        log = data.get("nvme_self_test_log")
        operation = log.get("current_self_test_operation") if isinstance(log, dict) else None
        if not isinstance(operation, dict):
            return TestObservation(TEST_UNKNOWN, "NVMe current self-test operation is unavailable.")
        value = operation.get("value")
        if type(value) is not int:
            return TestObservation(TEST_UNKNOWN, "NVMe current self-test operation is unavailable.")
        text = operation.get("string")
        text = text.lower() if isinstance(text, str) else ""
        if ((value == 0 and "in progress" in text)
                or (value in (1, 2) and any(
                    phrase in text for phrase in ("no self-test", "no self test", "not in progress")
                ))):
            return TestObservation(TEST_UNKNOWN, "NVMe current self-test operation is contradictory.")
        if value == 0:
            return TestObservation(TEST_STOPPED, "NVMe self-test is not running; its outcome is not established.")
        if value in (1, 2):
            return TestObservation(TEST_RUNNING, "NVMe self-test is running.")
        return TestObservation(TEST_UNKNOWN, "NVMe current self-test operation is unrecognized.")

    if protocol == "SCSI":
        latest = data.get("scsi_self_test_0")
        result = latest.get("result") if isinstance(latest, dict) else None
        value = result.get("value") if isinstance(result, dict) else None
        if isinstance(result, dict) and type(value) is int and value == 15:
            text = result.get("string")
            if isinstance(text, str) and any(
                word in text.lower() for word in ("completed", "aborted", "interrupted", "failed", "fatal")
            ):
                return TestObservation(TEST_UNKNOWN, "SCSI self-test status is contradictory.")
            return TestObservation(TEST_RUNNING, "SCSI self-test log reports a test in progress.")
        return TestObservation(TEST_UNKNOWN, "The SCSI self-test log does not establish current idle status.")

    return TestObservation(TEST_UNKNOWN, f"Unsupported SMART protocol: {protocol}.")


async def observe_tracked_tests(
    queue: SelfTestQueue,
    disks: Iterable[DiskTelemetry],
    read_smart: Callable[[DiskTelemetry], Awaitable[Dict[str, Any]]],
) -> Dict[str, TestObservation]:
    """Observe tracked tests without modifying queue state.

    The caller must serialize queue access and provide a fresh SMART reader that
    does not wake a drive that entered standby after the inventory snapshot.
    """
    inventory = list(disks)
    identities: Dict[str, List[DiskTelemetry]] = {}
    paths: Counter[str] = Counter()
    for disk in inventory:
        identity = _identity(disk.serial)
        if identity:
            identities.setdefault(identity, []).append(disk)
        if disk.device_path.strip():
            paths[disk.device_path.strip()] += 1
    saved_counts = Counter(_identity(serial) for serial in queue.drives)
    observations: Dict[str, TestObservation] = {}
    for serial, state in queue.drives.items():
        if not state.started_at and not state.start_intent_at:
            continue
        identity = _identity(serial)
        matches = identities.get(identity, [])
        if not identity:
            observations[serial] = TestObservation(TEST_UNKNOWN, "Saved drive identity is unavailable.")
        elif saved_counts[identity] != 1 or len(matches) > 1:
            observations[serial] = TestObservation(TEST_UNKNOWN, "Drive identity is ambiguous.")
        elif not matches:
            observations[serial] = TestObservation(TEST_UNKNOWN, "The saved drive is missing from inventory.")
        elif not matches[0].device_path.strip() or paths[matches[0].device_path.strip()] != 1:
            observations[serial] = TestObservation(TEST_UNKNOWN, "The drive path is missing or ambiguous.")
        elif matches[0].drive_type.upper() in ("RAM", "VIRTUAL"):
            observations[serial] = TestObservation(TEST_UNKNOWN, "The saved drive is not a physical drive.")
        elif matches[0].is_standby:
            observations[serial] = TestObservation(TEST_UNKNOWN, "The drive is in standby and was not queried.")
        else:
            try:
                data = await read_smart(matches[0])
            except (OSError, RuntimeError) as exc:
                observations[serial] = TestObservation(TEST_UNKNOWN, f"Could not read SMART status: {exc}")
            else:
                observations[serial] = observe_self_test(data, serial)
    return observations


async def reconcile_tracked_tests(
    queue: SelfTestQueue,
    path: Path,
    disks: Iterable[DiskTelemetry],
    read_smart: Callable[[DiskTelemetry], Awaitable[Dict[str, Any]]],
    now: datetime,
) -> Tuple[Dict[str, TestObservation], List[Notice]]:
    """Observe and durably reconcile under one held queue lock.

    The caller must serialize access within the process and keep the lock
    until this coroutine returns. No test commands are issued.
    """
    queue.require_locked_store(path)
    observations = await observe_tracked_tests(queue, disks, read_smart)
    queue.require_locked_store(path)
    notices = queue.reconcile_running({serial: item.state for serial, item in observations.items()}, now)
    queue.save(path)
    return observations, notices
