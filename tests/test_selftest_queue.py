import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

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
        self.queue.record_result("BAD", q.FAILED, NOW)
        self.queue.mark_started(drive("RUN"), NOW)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            self.queue.save(path)
            restored = q.SelfTestQueue()
            restored.load(path)

        self.assertEqual(restored.drives, self.queue.drives)


if __name__ == "__main__":
    unittest.main()
