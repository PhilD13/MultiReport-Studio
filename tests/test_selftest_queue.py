import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from src.core.selftest import queue as q

NOW = datetime(2027, 1, 4, 9, 0)


def drive(serial, pool="tank", hours=20.0, domain=None):
    return q.QueueDrive(serial, hours, pool=pool, domain=domain or serial)


def starts(decision):
    return [item.serial for item in decision.start]


class QueueOrderTests(unittest.TestCase):
    def setUp(self):
        self.queue = q.SelfTestQueue()
        self.arrays = {"tank": q.ArrayStatus()}

    def test_priority_then_never_tested_then_most_overdue(self):
        self.queue.settings.max_concurrent = 4
        self.queue.record_result("OLD", q.PASSED, NOW - timedelta(days=200))
        self.queue.record_result("OLDER", q.PASSED, NOW - timedelta(days=300))
        self.queue.record_result("EVENT", q.PASSED, NOW - timedelta(days=1))
        self.queue.promote("EVENT", "pending sectors")

        decision = self.queue.plan(
            [drive(s) for s in ("OLD", "OLDER", "NEW", "EVENT")], self.arrays, NOW)

        self.assertEqual(starts(decision), ["EVENT", "NEW", "OLDER", "OLD"])

    def test_minimum_interval_differs_for_pool_and_standalone_drives(self):
        for serial in ("POOL", "SPARE"):
            self.queue.record_result(serial, q.PASSED, NOW - timedelta(days=45))

        decision = self.queue.plan([drive("POOL"), drive("SPARE", pool=None)], self.arrays, NOW)

        self.assertEqual(starts(decision), ["SPARE"])

    def test_slots_domains_and_manual_tests_share_limits(self):
        self.queue.mark_started(drive("MANUAL", domain="vdev0"), NOW, manual=True)

        decision = self.queue.plan(
            [drive("MANUAL", domain="vdev0"), drive("A", domain="vdev0"),
             drive("B", domain="vdev1"), drive("C", domain="vdev2")], self.arrays, NOW)

        self.assertEqual(starts(decision), ["B"])


class QueueArrayTests(unittest.TestCase):
    def setUp(self):
        self.queue = q.SelfTestQueue()

    def test_only_the_busy_or_unreadable_array_is_held(self):
        arrays = {"tank": q.ArrayStatus(q.SCRUB), "md0": q.ArrayStatus()}

        decision = self.queue.plan(
            [drive("A"), drive("B", pool="md0"), drive("C", pool="missing"),
             drive("D", pool=None)], arrays, NOW)

        self.assertEqual(starts(decision), ["B", "D"])
        self.assertIn("cannot be read", decision.waiting["C"])

    def test_unknown_schedule_does_not_block_but_is_reported(self):
        arrays = {"tank": q.ArrayStatus(schedule_known=False)}

        decision = self.queue.plan([drive("A")], arrays, NOW)

        self.assertEqual(starts(decision), ["A"])
        self.assertEqual(decision.notices[0].level, "info")

    def test_test_must_fit_before_next_scrub(self):
        arrays = {"tank": q.ArrayStatus(next_scrub=NOW + timedelta(hours=23))}

        decision = self.queue.plan(
            [drive("BIG", hours=20), drive("SMALL", hours=10)], arrays, NOW)

        self.assertEqual(starts(decision), ["SMALL"])

    def test_starved_drive_runs_alongside_scrub_one_at_a_time(self):
        arrays = {"tank": q.ArrayStatus(q.SCRUB)}
        drives = [drive("A"), drive("B")]
        self.assertEqual(starts(self.queue.plan(drives, arrays, NOW)), [])

        later = self.queue.plan(drives, arrays, NOW + timedelta(days=30))

        self.assertEqual(starts(later), ["A"])
        self.assertTrue(later.start[0].during_scrub)
        self.assertEqual(later.notices[0].level, "warning")

    def test_starved_drive_is_only_warned_about_when_user_chooses_skip(self):
        self.queue.settings.run_during_scrub_if_starved = False
        self.queue.state_for("A").scrub_aborts = 2

        decision = self.queue.plan([drive("A")], {"tank": q.ArrayStatus(q.SCRUB)}, NOW)

        self.assertEqual(starts(decision), [])
        self.assertIn("skipped", decision.notices[0].message)

    def test_short_scrub_long_ago_does_not_count_as_starvation(self):
        busy, idle = {"tank": q.ArrayStatus(q.SCRUB)}, {"tank": q.ArrayStatus()}
        self.queue.plan([drive("A")], busy, NOW)
        self.queue.settings.max_concurrent = 0
        self.queue.plan([drive("A")], idle, NOW + timedelta(days=1))
        self.queue.settings.max_concurrent = 2

        decision = self.queue.plan([drive("A")], busy, NOW + timedelta(days=40))

        self.assertEqual(starts(decision), [])

    def test_twice_aborted_drive_cannot_be_aborted_by_another_scrub(self):
        self.queue.state_for("A").scrub_aborts = 2

        decision = self.queue.plan([drive("A")], {"tank": q.ArrayStatus()}, NOW)

        self.assertTrue(decision.start[0].during_scrub)

    def test_warns_when_a_test_cannot_fit_between_scrubs(self):
        arrays = {"tank": q.ArrayStatus(scrub_interval_days=1)}

        decision = self.queue.plan([drive("A", hours=40)], arrays, NOW)

        self.assertIn("needs about 44 hours", decision.notices[0].message)


class QueueRunningTests(unittest.TestCase):
    def setUp(self):
        self.queue = q.SelfTestQueue()
        self.scrub = {"tank": q.ArrayStatus(q.SCRUB)}

    def abort_causes(self, arrays, percent, manual=False, hours=40.0, elapsed=1):
        target = drive("A", hours=hours)
        self.queue.mark_started(target, NOW, manual=manual)
        aborts = self.queue.check_running(
            [target], arrays, {"A": percent}, NOW + timedelta(hours=elapsed))
        return [abort.cause for abort in aborts]

    def test_scrub_aborts_only_tests_that_are_not_nearly_done(self):
        self.assertEqual(self.abort_causes(self.scrub, 50), [q.ABORT_SCRUB])
        self.assertEqual(self.abort_causes(self.scrub, 80), [])
        self.assertEqual(self.abort_causes(self.scrub, 70, hours=10), [])
        self.assertEqual(self.abort_causes(self.scrub, None, elapsed=37), [])

    def test_resilver_aborts_but_manual_tests_are_left_alone(self):
        resilver = {"tank": q.ArrayStatus(q.RESILVER)}

        self.assertEqual(self.abort_causes(resilver, 99), [q.ABORT_RESILVER])
        self.assertEqual(self.abort_causes(resilver, 99, manual=True), [])

    def test_stuck_test_is_aborted(self):
        self.assertEqual(
            self.abort_causes({"tank": q.ArrayStatus()}, 90, hours=10, elapsed=23),
            [q.ABORT_STUCK])

    def test_scrub_abort_moves_drive_to_the_front(self):
        self.queue.mark_started(drive("Z"), NOW)
        self.queue.mark_aborted("Z", q.ABORT_SCRUB, NOW)

        decision = self.queue.plan([drive("A"), drive("Z")], {"tank": q.ArrayStatus()}, NOW)

        self.assertEqual(starts(decision), ["Z", "A"])

    def test_failure_and_repeated_interruptions_hold_until_cleared(self):
        self.queue.record_result("BAD", q.FAILED, NOW)
        for _ in range(3):
            self.queue.record_result("FLAKY", q.INTERRUPTED, NOW)
        drives = [drive("BAD"), drive("FLAKY")]
        arrays = {"tank": q.ArrayStatus()}

        self.assertEqual(starts(self.queue.plan(drives, arrays, NOW)), [])
        self.queue.clear_hold("BAD")
        self.assertEqual(starts(self.queue.plan(drives, arrays, NOW)), ["BAD"])

    def test_stuck_or_user_aborted_drive_retries_from_bottom_then_is_removed(self):
        arrays = {"tank": q.ArrayStatus()}
        drives = [drive("A"), drive("B")]
        self.queue.settings.max_concurrent = 1
        self.queue.record_result("A", q.ABORTED_BY_USER, NOW)

        later = NOW + timedelta(days=8)
        self.assertEqual(starts(self.queue.plan(drives, arrays, later)), ["B"])
        self.assertEqual(starts(self.queue.plan(drives[:1], arrays, later)), ["A"])
        self.assertEqual(starts(self.queue.plan(drives[:1], arrays, NOW)), [])

        self.queue.mark_aborted("A", q.ABORT_STUCK, later)
        decision = self.queue.plan(drives[:1], arrays, later + timedelta(days=30))
        self.assertIn("Removed from the queue", decision.waiting["A"])

    def test_manual_selection_restores_a_removed_drive_to_the_top(self):
        for _ in range(2):
            self.queue.record_result("Z", q.ABORTED_BY_USER, NOW)

        request = self.queue.request_manual(drive("Z"), self.scrub, NOW)

        self.assertTrue(request.allowed)
        self.assertIn("scrubbing", request.message)
        decision = self.queue.plan([drive("A"), drive("Z")], {"tank": q.ArrayStatus()}, NOW)
        self.assertEqual(starts(decision), ["Z", "A"])

    def test_manual_selection_is_refused_during_resilver(self):
        request = self.queue.request_manual(
            drive("A"), {"tank": q.ArrayStatus(q.RESILVER)}, NOW)

        self.assertFalse(request.allowed)
        self.assertIn("resilvering", request.message)

    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            with q.locked_queue(path) as queue:
                queue.record_result("BAD", q.FAILED, NOW)
                queue.mark_started(drive("RUN"), NOW)
                queue.save(path)
            restored = q.SelfTestQueue()
            restored.load(path)

        self.assertEqual(restored.drives, queue.drives)


class QueuePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "queue.json"
        self.queue = self.enterContext(q.locked_queue(self.path))
        self.queue.record_result("HELD", q.FAILED, NOW)
        self.queue.mark_started(drive("RUN"), NOW, manual=True)
        self.queue.save(self.path)

    def test_roundtrip_preserves_running_and_hold_state(self):
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertEqual(restored.drives, self.queue.drives)
        self.assertEqual(json.loads(self.path.read_text())["version"], 3)

    def test_legacy_unversioned_state_can_be_loaded(self):
        state = json.loads(self.path.read_text())
        del state["version"]
        for values in state["drives"].values():
            del values["uncertain_since"]
            del values["slot_released"]
            del values["start_intent_at"]
            del values["start_intent_settled"]
        self.path.write_text(json.dumps(state))
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertEqual(restored.drives, self.queue.drives)

    def test_version_two_state_can_be_loaded(self):
        state = json.loads(self.path.read_text())
        state["version"] = 2
        for values in state["drives"].values():
            del values["start_intent_at"]
            del values["start_intent_settled"]
        self.path.write_text(json.dumps(state))
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertEqual(restored.drives, self.queue.drives)

    def test_corrupt_state_never_replaces_existing_memory(self):
        valid = json.loads(self.path.read_text())
        variants = [
            {"version": 999, "drives": valid["drives"]},
            {"version": 3, "drives": {"HELD": {}}},
            {"version": 3, "drives": {**valid["drives"], "RUN": {
                **valid["drives"]["RUN"], "started_at": "not-a-date",
            }}},
            {"version": 3, "drives": {**valid["drives"], "HELD": {
                **valid["drives"]["HELD"], "strikes": -1,
            }}},
            {"version": 3, "drives": {**valid["drives"], "HELD": {
                **valid["drives"]["HELD"], "manual": "false",
            }}},
            {"version": 3, "drives": {**valid["drives"], "HELD": {
                **valid["drives"]["HELD"], "start_intent_settled": True,
            }}},
            {"version": 3, "drives": {**valid["drives"], "RUN": {
                **valid["drives"]["RUN"], "start_intent_at": NOW.isoformat(),
            }}},
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                self.path.write_text(json.dumps(variant))
                before = dict(self.queue.drives)
                with self.assertRaises(ValueError):
                    self.queue.load(self.path)
                self.assertEqual(self.queue.drives, before)

    def test_duplicate_keys_and_missing_required_state_are_rejected(self):
        self.path.write_text('{"version": 1, "drives": {}, "drives": {}}')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.queue.load(self.path)
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.queue.load(self.path, require_exists=True)
        self.assertIn("HELD", self.queue.drives)

    def test_failed_replace_preserves_previous_state_and_cleans_temporary_file(self):
        previous = self.path.read_text()
        self.queue.record_result("OTHER", q.FAILED, NOW)
        with patch("src.core.selftest.queue.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.queue.save(self.path)
        self.assertEqual(self.path.read_text(), previous)
        self.assertEqual(list(self.path.parent.glob(".queue.json.*.tmp")), [])

    def test_failed_file_sync_preserves_previous_state(self):
        previous = self.path.read_text()
        self.queue.record_result("OTHER", q.FAILED, NOW)
        with patch("src.core.selftest.queue.os.fsync", side_effect=OSError("sync failed")):
            with self.assertRaises(OSError):
                self.queue.save(self.path)
        self.assertEqual(self.path.read_text(), previous)

    def test_invalid_in_memory_state_is_not_saved(self):
        previous = self.path.read_text()
        self.queue.state_for("HELD").strikes = -1
        with self.assertRaises(ValueError):
            self.queue.save(self.path)
        self.assertEqual(self.path.read_text(), previous)

    def test_directory_sync_failure_is_reported_even_after_replacement(self):
        self.queue.record_result("OTHER", q.FAILED, NOW)
        with patch("src.core.selftest.queue.os.fsync", side_effect=[None, OSError("directory sync failed")]):
            with self.assertRaisesRegex(OSError, "directory sync failed"):
                self.queue.save(self.path)
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertIn("OTHER", restored.drives)
        self.assertEqual(list(self.path.parent.glob(".queue.json.*.tmp")), [])


class QueueReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "queue.json"
        with q.locked_queue(self.path) as original:
            original.mark_started(drive("RUN", hours=10, domain="shared"), NOW - timedelta(days=10))
            original.save(self.path)
        self.queue = self.enterContext(q.locked_queue(self.path, require_exists=True))
        self.drives = [drive("RUN", hours=10, domain="shared"),
                       drive("SAME", domain="shared"), drive("OTHER")]
        self.arrays = {"tank": q.ArrayStatus()}

    def test_unchecked_unknown_and_missing_saved_drive_block_starts(self):
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.assertEqual(self.queue.check_running(self.drives, self.arrays, {}, NOW), [])
        self.queue.reconcile_running({"RUN": q.TEST_UNKNOWN}, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives[1:], self.arrays, NOW)), [])
        self.queue.reconcile_running({}, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])

    def test_running_test_occupies_slot_and_cannot_be_aborted(self):
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        decision = self.queue.plan(self.drives, self.arrays, NOW)
        self.assertEqual(starts(decision), ["OTHER"])
        self.assertIn("free test slot", decision.waiting["SAME"])
        self.queue.settings.max_concurrent = 3
        decision = self.queue.plan(self.drives, self.arrays, NOW)
        self.assertIn("same vdev", decision.waiting["SAME"])
        self.assertEqual(self.queue.check_running(
            self.drives, {"tank": q.ArrayStatus(q.RESILVER)}, {}, NOW), [])

    def test_stuck_release_is_persistent_and_never_restarts_or_aborts_same_drive(self):
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=22))
        self.assertFalse(self.queue.drives["RUN"].slot_released)
        notices = self.queue.reconcile_running(
            {"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=23))
        self.assertIn("exceed", notices[0].message)
        self.queue.save(self.path)
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])
        restored.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=24))
        decision = restored.plan(self.drives, self.arrays, NOW + timedelta(hours=24))
        self.assertEqual(starts(decision), ["OTHER", "SAME"])
        self.assertTrue(any("exceed" in notice.message for notice in decision.notices))
        self.assertEqual(restored.check_running(
            self.drives, {"tank": q.ArrayStatus(q.RESILVER)}, {}, NOW + timedelta(hours=24)), [])

    def test_stopped_is_not_recorded_as_a_pass(self):
        notices = self.queue.reconcile_running({"RUN": q.TEST_STOPPED}, NOW)
        self.assertIn("unverified", notices[0].message)
        self.assertIsNone(self.queue.drives["RUN"].last_passed)
        self.assertIsNone(self.queue.drives["RUN"].started_at)
        self.assertIn("RUN", starts(self.queue.plan(self.drives, self.arrays, NOW)))

    def test_scrub_threshold_and_missing_estimate(self):
        self.queue.drives["RUN"].during_scrub = True
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=42))
        self.assertFalse(self.queue.drives["RUN"].slot_released)
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=43))
        self.assertTrue(self.queue.drives["RUN"].slot_released)

        self.queue.drives["RUN"].slot_released = False
        self.queue.drives["RUN"].estimated_hours = 0
        notices = self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(days=100))
        self.assertFalse(self.queue.drives["RUN"].slot_released)
        self.assertIn("no duration estimate", notices[0].message)

    def test_unreadable_or_missing_drive_resets_uncertain_timeout(self):
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=23))
        self.assertTrue(self.queue.drives["RUN"].slot_released)
        self.queue.reconcile_running({"RUN": q.TEST_UNKNOWN}, NOW + timedelta(hours=24))
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(days=10))
        self.assertFalse(self.queue.drives["RUN"].slot_released)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), ["OTHER"])
        self.queue.plan(self.drives[1:], self.arrays, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(days=20))
        self.assertFalse(self.queue.drives["RUN"].slot_released)

    def test_confirmed_manual_test_remains_protected_after_reconciliation(self):
        self.queue.drives["RUN"].manual = True
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW)
        self.queue.reconcile_running({"RUN": q.TEST_RUNNING}, NOW + timedelta(hours=23))
        self.assertTrue(self.queue.drives["RUN"].manual)
        self.assertEqual(self.queue.check_running(
            self.drives, {"tank": q.ArrayStatus(q.RESILVER)}, {}, NOW + timedelta(hours=23)), [])

    def test_invalid_observation_is_rejected(self):
        with self.assertRaises(ValueError):
            self.queue.reconcile_running({"RUN": "passed"}, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])


class QueueLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.json"

    def test_lock_excludes_another_process_and_reload_observes_its_update(self):
        child = """
import sys
from pathlib import Path
from src.core.selftest.queue import locked_queue
try:
    with locked_queue(Path(sys.argv[1]), require_exists=True) as queue:
        queue.hold("CHILD", "updated")
        queue.save(Path(sys.argv[1]))
except BlockingIOError:
    print("locked")
else:
    print("updated")
"""

        def run_child():
            return subprocess.run(
                [sys.executable, "-c", child, str(self.path)],
                capture_output=True, text=True, check=True, timeout=10,
            ).stdout.strip()

        with q.locked_queue(self.path) as queue:
            queue.hold("PARENT", "saved")
            queue.save(self.path)
            self.assertEqual(run_child(), "locked")
        self.assertEqual(run_child(), "updated")
        with q.locked_queue(self.path, require_exists=True) as queue:
            self.assertEqual(queue.drives["PARENT"].hold_reason, "saved")
            self.assertEqual(queue.drives["CHILD"].hold_reason, "updated")

    def test_only_active_lock_may_write_and_only_to_its_state_path(self):
        detached = q.SelfTestQueue()
        with self.assertRaises(RuntimeError):
            detached.save(self.path)
        with q.locked_queue(self.path) as queue:
            with self.assertRaises(ValueError):
                queue.save(self.path.parent / "other.json")
            queue.save(self.path)
            detached.load(self.path)
        with self.assertRaises(RuntimeError):
            queue.save(self.path)
        with self.assertRaises(RuntimeError):
            queue.load(self.path)
        with self.assertRaises(RuntimeError):
            detached.save(self.path)

    def test_failed_load_releases_lock_and_lock_symlinks_are_rejected(self):
        self.path.write_text("invalid json")
        with self.assertRaises(json.JSONDecodeError):
            with q.locked_queue(self.path):
                self.fail("invalid state should not load")
        self.path.write_text('{"version": 3, "drives": {}}')
        with q.locked_queue(self.path, require_exists=True):
            pass

        other = self.path.parent / "other.json"
        lock_path = other.with_name(other.name + ".lock")
        lock_path.symlink_to(self.path)
        with self.assertRaises(OSError):
            with q.locked_queue(other):
                self.fail("symlinked lock should not open")

    def test_lock_file_cannot_be_used_as_a_state_file(self):
        with q.locked_queue(self.path):
            with self.assertRaises(ValueError):
                with q.locked_queue(self.path.with_name(self.path.name + ".lock")):
                    self.fail("a lock file must not be used as state")


class QueueStartIntentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.json"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.queue = self.stack.enter_context(q.locked_queue(self.path))
        self.drives = [drive("A"), drive("B")]
        self.arrays = {"tank": q.ArrayStatus()}

    def restart(self):
        self.stack.close()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.queue = self.stack.enter_context(q.locked_queue(self.path, require_exists=True))
        return self.queue

    async def test_intent_is_durable_before_command_and_requires_reconciliation(self):
        async def command():
            saved = q.SelfTestQueue()
            saved.load(self.path, require_exists=True)
            self.assertEqual(saved.drives["A"].start_intent_at, NOW.isoformat())
            self.assertFalse(saved.drives["A"].start_intent_settled)
            self.assertEqual(starts(saved.plan(self.drives, self.arrays, NOW)), [])
            return "accepted"

        result = await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
        self.assertEqual(result, "accepted")
        restored = q.SelfTestQueue()
        restored.load(self.path, require_exists=True)
        self.assertTrue(restored.drives["A"].start_intent_settled)
        self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])
        restored.reconcile_running({"A": q.TEST_RUNNING}, NOW)
        self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), ["B"])
        self.assertEqual(restored.check_running(
            self.drives, {"tank": q.ArrayStatus(q.RESILVER)}, {}, NOW), [])
        self.assertIsNone(restored.drives["A"].last_passed)

    async def test_save_failure_never_invokes_command(self):
        called = False

        async def command():
            nonlocal called
            called = True

        with patch.object(self.queue, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
        self.assertFalse(called)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.assertFalse(self.queue.request_manual(self.drives[1], self.arrays, NOW).allowed)

    async def test_intent_directory_sync_failure_never_invokes_command(self):
        called = False

        async def command():
            nonlocal called
            called = True

        with patch("src.core.selftest.queue.os.fsync", side_effect=[None, OSError("directory sync failed")]):
            with self.assertRaisesRegex(OSError, "directory sync failed"):
                await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
        self.assertFalse(called)
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertFalse(restored.drives["A"].start_intent_settled)
        self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])

    async def test_command_response_does_not_establish_outcome_or_idle_state(self):
        async def command():
            return "FAILED_TO_START"

        await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
        self.queue.reconcile_running({"A": q.TEST_UNKNOWN}, NOW)
        self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        self.queue.reconcile_running({"A": q.TEST_STOPPED}, NOW)
        self.assertIsNone(self.queue.drives["A"].last_passed)
        self.assertIn("A", starts(self.queue.plan(self.drives, self.arrays, NOW)))

    async def test_exception_or_cancellation_remains_unsettled_after_restart(self):
        for error in (OSError("launch interrupted"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                async def command():
                    raise error

                with self.assertRaises(type(error)):
                    await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
                restored = self.restart()
                notices = restored.reconcile_running({"A": q.TEST_STOPPED}, NOW)
                self.assertIn("in flight", notices[0].message)
                self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])
                with self.assertRaises(RuntimeError):
                    restored.record_result("A", q.PASSED, NOW)
                restored.confirm_start_command_settled(self.path, "A")
                restored.reconcile_running({"A": q.TEST_STOPPED}, NOW)
                self.assertIsNone(restored.drives["A"].last_passed)
                self.assertIn("A", starts(restored.plan(self.drives, self.arrays, NOW)))
                restored.save(self.path)
                self.restart()

    async def test_failed_settled_save_never_reports_success_or_retries_command(self):
        calls = 0
        save = self.queue.save

        async def command():
            nonlocal calls
            calls += 1
            return "accepted"

        def fail_second_save(path):
            if mocked_save.call_count == 1:
                save(path)
            else:
                raise OSError("sync failed")

        with patch.object(self.queue, "save", side_effect=fail_second_save) as mocked_save:
            with self.assertRaisesRegex(OSError, "sync failed"):
                await self.queue.start_with_intent(self.path, self.drives[0], NOW, command)
        self.assertEqual(calls, 1)
        restored = q.SelfTestQueue()
        restored.load(self.path)
        self.assertFalse(restored.drives["A"].start_intent_settled)
        self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])

    async def test_inflight_command_blocks_reloading_and_other_starts(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def command():
            entered.set()
            await finish.wait()

        task = asyncio.create_task(self.queue.start_with_intent(self.path, self.drives[0], NOW, command))
        try:
            await entered.wait()
            with self.assertRaises(RuntimeError):
                self.queue.confirm_start_command_settled(self.path, "A")
            with self.assertRaises(RuntimeError):
                self.queue.load(self.path)
            with self.assertRaises(RuntimeError):
                await self.queue.start_with_intent(self.path, self.drives[1], NOW, command)
            self.queue.reconcile_running({"A": q.TEST_STOPPED}, NOW)
            self.assertEqual(starts(self.queue.plan(self.drives, self.arrays, NOW)), [])
        finally:
            finish.set()
            await task

    async def test_exiting_lock_during_command_leaves_durable_unsettled_intent(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def command():
            entered.set()
            await finish.wait()

        task = asyncio.create_task(self.queue.start_with_intent(self.path, self.drives[0], NOW, command))
        try:
            await entered.wait()
            restored = self.restart()
            self.assertFalse(restored.drives["A"].start_intent_settled)
            restored.reconcile_running({"A": q.TEST_STOPPED}, NOW)
            self.assertEqual(starts(restored.plan(self.drives, self.arrays, NOW)), [])
        finally:
            finish.set()
            with self.assertRaisesRegex(RuntimeError, "active exclusive lock"):
                await task


if __name__ == "__main__":
    unittest.main()
