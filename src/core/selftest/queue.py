"""Long self-test queue: decides which drives to start, hold or abort.

This module never touches hardware. Callers describe the drives and arrays they
see, act on the decisions, then report back what actually happened. It is not
tied to TrueNAS or ZFS: any array (or none) can be described with ArrayStatus.
"""

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

# Array activity
IDLE = "idle"
SCRUB = "scrub"          # ZFS scrub or mdadm check
RESILVER = "resilver"    # resilver or rebuild
PAUSED = "paused"
UNKNOWN = "unknown"      # the array exists but its status could not be read

# Test outcomes
PASSED = "passed"
FAILED = "failed"
INTERRUPTED = "interrupted"
ABORTED_BY_USER = "aborted_by_user"

# Reasons the queue asks for an abort
ABORT_SCRUB = "scrub"
ABORT_RESILVER = "resilver"
ABORT_STUCK = "stuck"


@dataclass
class QueueSettings:
    min_days_pool: int = 60
    min_days_standalone: int = 30
    buffer_hours: float = 4.0
    max_concurrent: int = 2
    max_per_domain: int = 1
    allowed_days: Set[int] = field(default_factory=lambda: {1, 2, 3, 4, 5, 6, 7})  # ISO weekdays
    finish_percent: float = 80.0
    finish_hours: float = 4.0
    starvation_days: int = 30
    max_scrub_aborts: int = 2
    max_interruptions: int = 3
    max_strikes: int = 2
    cooldown_days: int = 7
    run_during_scrub_if_starved: bool = True
    excluded_serials: Set[str] = field(default_factory=set)


@dataclass
class QueueDrive:
    serial: str
    estimated_hours: float
    pool: Optional[str] = None    # None: not a member of any array
    domain: str = ""              # vdev or controller sharing I/O


@dataclass
class ArrayStatus:
    activity: str = IDLE
    next_scrub: Optional[datetime] = None
    schedule_known: bool = True   # True with next_scrub=None means nothing is scheduled
    scrub_interval_days: Optional[float] = None


@dataclass
class DriveState:
    last_passed: Optional[str] = None
    started_at: Optional[str] = None
    estimated_hours: float = 0.0
    manual: bool = False
    during_scrub: bool = False
    priority_reason: Optional[str] = None
    hold_reason: Optional[str] = None
    cooldown_until: Optional[str] = None
    blocked_since: Optional[str] = None
    scrub_aborts: int = 0
    interruptions: int = 0
    strikes: int = 0
    demoted_at: Optional[str] = None


@dataclass
class Start:
    serial: str
    during_scrub: bool = False


@dataclass
class Abort:
    serial: str
    cause: str
    message: str


@dataclass
class ManualRequest:
    allowed: bool
    message: str = ""  # a warning when allowed, the reason when not


@dataclass
class Notice:
    level: str      # "info" or "warning"
    serial: str
    message: str


@dataclass
class Decision:
    start: List[Start] = field(default_factory=list)
    waiting: Dict[str, str] = field(default_factory=dict)  # serial -> why not now
    notices: List[Notice] = field(default_factory=list)


class SelfTestQueue:
    def __init__(self, settings: Optional[QueueSettings] = None):
        self.settings = settings or QueueSettings()
        self.drives: Dict[str, DriveState] = {}

    def state_for(self, serial: str) -> DriveState:
        return self.drives.setdefault(serial, DriveState())

    # -- persistence -------------------------------------------------------
    def load(self, path: Path) -> None:
        """Loads saved state. A damaged file raises rather than silently forgetting holds."""
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        self.drives = {serial: DriveState(**values) for serial, values in data["drives"].items()}

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(
            json.dumps({"drives": {s: asdict(v) for s, v in self.drives.items()}}, indent=2),
            encoding="utf-8",
        )
        temp.replace(path)

    # -- planning ----------------------------------------------------------
    def plan(
        self,
        drives: Iterable[QueueDrive],
        arrays: Dict[str, ArrayStatus],
        now: datetime,
    ) -> Decision:
        drives = list(drives)
        decision = Decision()
        running = [d for d in drives if self.state_for(d.serial).started_at]
        total = len(running)
        domains: Dict[str, int] = {}
        for drive in running:
            domains[drive.domain] = domains.get(drive.domain, 0) + 1
        escalated_running = any(self.state_for(d.serial).during_scrub for d in running)

        candidates = []
        for drive in drives:
            state = self.state_for(drive.serial)
            if state.started_at:
                continue
            if drive.serial in self.settings.excluded_serials:
                decision.waiting[drive.serial] = "Excluded from automatic testing."
            elif state.hold_reason:
                decision.waiting[drive.serial] = f"Held until cleared: {state.hold_reason}"
            elif state.cooldown_until and now < datetime.fromisoformat(state.cooldown_until):
                decision.waiting[drive.serial] = f"Cooling down until {state.cooldown_until[:10]}."
            elif not self._is_due(drive, state, now):
                decision.waiting[drive.serial] = "Tested recently."
            else:
                candidates.append(drive)
                self._warn_if_never_fits(drive, arrays, decision)

        candidates.sort(key=lambda d: self._order(d, now))

        for drive in candidates:
            state = self.state_for(drive.serial)
            array = self._array_for(drive, arrays)
            blocker, is_scrub = self._blocker(drive, array, now)
            escalate = False
            if blocker and is_scrub:
                state.blocked_since = state.blocked_since or now.isoformat()
                escalate = self.settings.run_during_scrub_if_starved and self._is_starved(state, now)
                if not escalate and self._is_starved(state, now):
                    decision.notices.append(Notice(
                        "warning", drive.serial,
                        "Scrubs keep preventing this drive's long test, so it is being skipped.",
                    ))
            if blocker and not escalate:
                decision.waiting[drive.serial] = blocker
                continue
            if now.isoweekday() not in self.settings.allowed_days:
                decision.waiting[drive.serial] = "Long tests are not allowed today."
                continue
            if not blocker:
                state.blocked_since = None  # it had a usable window
            if total >= self.settings.max_concurrent:
                decision.waiting[drive.serial] = "Waiting for a free test slot."
                continue
            if domains.get(drive.domain, 0) >= self.settings.max_per_domain:
                decision.waiting[drive.serial] = "Another drive on the same vdev or controller is testing."
                continue
            if escalate:
                if escalated_running:
                    decision.waiting[drive.serial] = "Another drive is already testing alongside a scrub."
                    continue
                escalated_running = True
                decision.notices.append(Notice(
                    "warning", drive.serial,
                    "Running this long test even though it overlaps a scrub. Disk I/O will be slower.",
                ))
            elif array and not array.schedule_known:
                decision.notices.append(Notice(
                    "info", drive.serial,
                    f"The scrub schedule for '{drive.pool}' is unknown; only a running scrub is detected.",
                ))
            # After repeated scrub aborts, a later scrub must not abort it again.
            protected = (self.settings.run_during_scrub_if_starved
                         and state.scrub_aborts >= self.settings.max_scrub_aborts)
            decision.start.append(Start(drive.serial, during_scrub=escalate or protected))
            total += 1
            domains[drive.domain] = domains.get(drive.domain, 0) + 1

        return decision

    def check_running(
        self,
        drives: Iterable[QueueDrive],
        arrays: Dict[str, ArrayStatus],
        percent_done: Dict[str, Optional[float]],
        now: datetime,
    ) -> List[Abort]:
        """Returns tests that should be aborted. Manual tests are never aborted."""
        aborts = []
        for drive in drives:
            state = self.state_for(drive.serial)
            if not state.started_at or state.manual:
                continue
            array = self._array_for(drive, arrays)
            activity = array.activity if array else IDLE
            percent = percent_done.get(drive.serial)
            elapsed = (now - datetime.fromisoformat(state.started_at)).total_seconds() / 3600
            if activity == RESILVER:
                aborts.append(Abort(drive.serial, ABORT_RESILVER,
                                    f"'{drive.pool}' is resilvering or rebuilding."))
            elif elapsed > state.estimated_hours * (4 if state.during_scrub else 2) + 2:
                aborts.append(Abort(drive.serial, ABORT_STUCK,
                                    f"Still running after {elapsed:.0f} hours."))
            elif activity == SCRUB and not state.during_scrub:
                if percent is None:
                    remaining = state.estimated_hours - elapsed
                    nearly_done = remaining < self.settings.finish_hours
                else:
                    remaining = state.estimated_hours * (1 - percent / 100)
                    nearly_done = (percent >= self.settings.finish_percent
                                   or remaining < self.settings.finish_hours)
                if not nearly_done:
                    aborts.append(Abort(drive.serial, ABORT_SCRUB,
                                        f"A scrub started on '{drive.pool}'."))
        return aborts

    # -- reporting back ----------------------------------------------------
    def mark_started(
        self,
        drive: QueueDrive,
        now: datetime,
        manual: bool = False,
        during_scrub: bool = False,
    ) -> None:
        """Call after a test really started, including manual or external ones."""
        state = self.state_for(drive.serial)
        state.started_at = now.isoformat()
        state.estimated_hours = drive.estimated_hours
        state.manual = manual
        state.during_scrub = during_scrub

    def request_manual(
        self,
        drive: QueueDrive,
        arrays: Dict[str, ArrayStatus],
        now: datetime,
    ) -> "ManualRequest":
        """The user picked this drive for a long test.

        Moves it to the top of the queue and forgives earlier strikes. If allowed,
        the caller shows the warnings, starts the test and calls mark_started(manual=True).
        """
        state = self.state_for(drive.serial)
        if state.started_at:
            return ManualRequest(False, "A test is already running on this drive.")
        self.clear_hold(drive.serial)
        state.priority_reason = "selected by the user"
        array = self._array_for(drive, arrays)
        if array and array.activity == RESILVER:
            return ManualRequest(False, (
                f"Not started: '{drive.pool}' is resilvering or rebuilding, and a long test would "
                "slow the rebuild while the array has reduced protection. The drive is at the top "
                "of the queue and will be tested afterwards."
            ))
        blocker, _ = self._blocker(drive, array, now)
        return ManualRequest(True, blocker or "")

    def mark_aborted(self, serial: str, cause: str, now: datetime) -> None:
        """Call after an abort requested by check_running succeeded."""
        state = self.state_for(serial)
        self._clear_running(state)
        if cause == ABORT_SCRUB:
            state.scrub_aborts += 1
            state.priority_reason = state.priority_reason or "interrupted by a scrub"
        elif cause == ABORT_STUCK:
            self._strike(state, now, "was stuck")

    def record_result(self, serial: str, outcome: str, now: datetime) -> None:
        state = self.state_for(serial)
        self._clear_running(state)
        if outcome == PASSED:
            state.last_passed = now.isoformat()
            state.priority_reason = state.blocked_since = None
            state.cooldown_until = state.demoted_at = None
            state.scrub_aborts = state.interruptions = state.strikes = 0
        elif outcome == FAILED:
            state.hold_reason = "The long test failed."
        elif outcome == INTERRUPTED:
            state.interruptions += 1
            if state.interruptions >= self.settings.max_interruptions:
                state.hold_reason = f"The test was interrupted {state.interruptions} times in a row."
        elif outcome == ABORTED_BY_USER:
            self._strike(state, now, "was aborted")

    def promote(self, serial: str, reason: str) -> None:
        state = self.state_for(serial)
        state.priority_reason = reason
        state.demoted_at = None

    def hold(self, serial: str, reason: str) -> None:
        self.state_for(serial).hold_reason = reason

    def clear_hold(self, serial: str) -> None:
        state = self.state_for(serial)
        state.hold_reason = state.cooldown_until = state.demoted_at = None
        state.interruptions = state.strikes = 0

    # -- rules -------------------------------------------------------------
    @staticmethod
    def _clear_running(state: DriveState) -> None:
        state.started_at = None
        state.manual = state.during_scrub = False

    def _strike(self, state: DriveState, now: datetime, what: str) -> None:
        """Stuck or user-aborted: one retry from the bottom of the queue, then removed."""
        state.strikes += 1
        state.priority_reason = None
        if state.strikes >= self.settings.max_strikes:
            state.hold_reason = f"Removed from the queue: the test {what} (strike {state.strikes})."
            return
        state.demoted_at = now.isoformat()
        # Without a wait, an otherwise empty queue would restart it immediately.
        state.cooldown_until = (now + timedelta(days=self.settings.cooldown_days)).isoformat()

    def _min_days(self, drive: QueueDrive) -> int:
        return self.settings.min_days_pool if drive.pool else self.settings.min_days_standalone

    def _is_due(self, drive: QueueDrive, state: DriveState, now: datetime) -> bool:
        if state.priority_reason or not state.last_passed:
            return True
        return (now.date() - datetime.fromisoformat(state.last_passed).date()).days >= self._min_days(drive)

    def _order(self, drive: QueueDrive, now: datetime):
        state = self.state_for(drive.serial)
        overdue = 0.0
        if state.last_passed:
            age = (now - datetime.fromisoformat(state.last_passed)).total_seconds()
            overdue = age / max(1, self._min_days(drive))
        return (state.demoted_at or "", not state.priority_reason,
                bool(state.last_passed), -overdue, drive.serial)

    @staticmethod
    def _array_for(drive: QueueDrive, arrays: Dict[str, ArrayStatus]) -> Optional[ArrayStatus]:
        if drive.pool is None:
            return None
        return arrays.get(drive.pool) or ArrayStatus(activity=UNKNOWN, schedule_known=False)

    def _blocker(self, drive: QueueDrive, array: Optional[ArrayStatus], now: datetime):
        """Returns (reason or None, whether the reason is a scrub)."""
        if array is None:
            return None, False
        if array.activity == UNKNOWN:
            return f"The status of '{drive.pool}' cannot be read.", False
        if array.activity == RESILVER:
            return f"'{drive.pool}' is resilvering or rebuilding.", False
        if array.activity in (SCRUB, PAUSED):
            state = "has a paused scrub" if array.activity == PAUSED else "is scrubbing"
            return f"'{drive.pool}' {state}.", True
        need = timedelta(hours=drive.estimated_hours + self.settings.buffer_hours)
        if array.next_scrub and now <= array.next_scrub <= now + need:
            return (f"Not enough time before the '{drive.pool}' scrub on "
                    f"{array.next_scrub:%b %d %H:%M}."), True
        return None, False

    def _is_starved(self, state: DriveState, now: datetime) -> bool:
        if state.scrub_aborts >= self.settings.max_scrub_aborts:
            return True
        return bool(state.blocked_since) and (
            now - datetime.fromisoformat(state.blocked_since)
        ).days >= self.settings.starvation_days

    def _warn_if_never_fits(
        self,
        drive: QueueDrive,
        arrays: Dict[str, ArrayStatus],
        decision: Decision,
    ) -> None:
        array = self._array_for(drive, arrays)
        if not array or not array.scrub_interval_days:
            return
        need = drive.estimated_hours + self.settings.buffer_hours
        if need >= array.scrub_interval_days * 24:
            decision.notices.append(Notice(
                "warning", drive.serial,
                f"A long test needs about {need:.0f} hours, including the safety gap, but "
                f"'{drive.pool}' is scrubbed every {array.scrub_interval_days:g} days. "
                "Scrub less often or reduce the safety gap.",
            ))
