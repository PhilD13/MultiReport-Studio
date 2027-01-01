"""Long self-test queue: decides which drives to start, hold or abort.

This module never touches hardware. Callers describe the drives and arrays they
see, act on the decisions, then report back what actually happened. It is not
tied to TrueNAS or ZFS: any array (or none) can be described with ArrayStatus.
"""

import fcntl
import json
import math
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Generator, Iterable, List, Optional, Set, Tuple, TypeVar

T = TypeVar("T")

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

# Direct observations of a drive, not inferred self-test results.
TEST_RUNNING = "running"
TEST_STOPPED = "stopped"
TEST_UNKNOWN = "unknown"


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
    uncertain_since: Optional[str] = None
    slot_released: bool = False
    start_intent_at: Optional[str] = None
    start_intent_settled: bool = False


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


def _unique_json_object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate queue state key: {key}")
        result[key] = value
    return result


def _validate_queue_state(data: Any) -> Dict[str, DriveState]:
    if not isinstance(data, dict) or set(data) - {"version", "drives"}:
        raise ValueError("Invalid queue state document.")
    version = data.get("version", 1)
    if type(version) is not int or version not in (1, 2, 3):
        raise ValueError(f"Unsupported queue state version: {version!r}")
    drives = data.get("drives")
    if not isinstance(drives, dict):
        raise ValueError("Queue state must contain a drives object.")

    field_names = {item.name for item in fields(DriveState)}
    timestamps = ("last_passed", "started_at", "cooldown_until", "blocked_since", "demoted_at",
                  "uncertain_since", "start_intent_at")
    reasons = ("priority_reason", "hold_reason")
    counters = ("scrub_aborts", "interruptions", "strikes")
    validated: Dict[str, DriveState] = {}
    for serial, values in drives.items():
        if not isinstance(serial, str) or not serial.strip() or not isinstance(values, dict):
            raise ValueError("Invalid drive entry in queue state.")
        if version == 1 and set(values) == field_names - {
            "uncertain_since", "slot_released", "start_intent_at", "start_intent_settled"
        }:
            values = {**values, "uncertain_since": None, "slot_released": False}
        if version in (1, 2) and set(values) == field_names - {"start_intent_at", "start_intent_settled"}:
            values = {**values, "start_intent_at": None, "start_intent_settled": False}
        if set(values) != field_names:
            raise ValueError(f"Incomplete or unknown queue state fields for {serial}.")
        for name in timestamps:
            value = values[name]
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"Invalid {name} for {serial}.")
                try:
                    datetime.fromisoformat(value)
                except ValueError as exc:
                    raise ValueError(f"Invalid {name} for {serial}.") from exc
        if any(values[name] is not None and not isinstance(values[name], str) for name in reasons):
            raise ValueError(f"Invalid reason in queue state for {serial}.")
        if any(type(values[name]) is not bool for name in (
            "manual", "during_scrub", "slot_released", "start_intent_settled"
        )):
            raise ValueError(f"Invalid test flags in queue state for {serial}.")
        if ((values["uncertain_since"] and not values["started_at"])
                or (values["slot_released"] and not values["uncertain_since"])
                or (values["start_intent_at"] and values["started_at"])
                or (values["start_intent_settled"] and not values["start_intent_at"])):
            raise ValueError(f"Inconsistent running state for {serial}.")
        if any(type(values[name]) is not int or values[name] < 0 for name in counters):
            raise ValueError(f"Invalid counter in queue state for {serial}.")
        estimate = values["estimated_hours"]
        if type(estimate) not in (int, float) or not math.isfinite(estimate) or estimate < 0:
            raise ValueError(f"Invalid test duration in queue state for {serial}.")
        validated[serial] = DriveState(**values)
    return validated


class SelfTestQueue:
    def __init__(self, settings: Optional[QueueSettings] = None):
        self.settings = settings or QueueSettings()
        self.drives: Dict[str, DriveState] = {}
        self._unresolved: Set[str] = set()
        self._inflight: Set[str] = set()
        self._store_path: Optional[Path] = None
        self._store_active = False
        self._durability_uncertain = False

    def state_for(self, serial: str) -> DriveState:
        return self.drives.setdefault(serial, DriveState())

    # -- persistence -------------------------------------------------------
    def load(self, path: Path, *, require_exists: bool = False) -> None:
        """Loads saved state; require_exists prevents a missing established queue becoming empty."""
        if self._store_path is not None:
            self.require_locked_store(path)
        if self._inflight:
            raise RuntimeError("Cannot load queue state while a start command is in flight.")
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if require_exists or path.is_symlink():
                raise
            return
        data = json.loads(content, object_pairs_hook=_unique_json_object)
        self.drives = _validate_queue_state(data)
        self._unresolved = {
            serial for serial, state in self.drives.items() if state.started_at or state.start_intent_at
        }

    def save(self, path: Path) -> None:
        """Durably replaces state or raises; callers must not act on an unsuccessful save."""
        self.require_locked_store(path)
        data = {"version": 3, "drives": {serial: asdict(state) for serial, state in self.drives.items()}}
        _validate_queue_state(data)
        self._durability_uncertain = True
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                fd = -1
                json.dump(data, output, indent=2, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if fd != -1:
                os.close(fd)
            temp.unlink(missing_ok=True)
        self._durability_uncertain = False

    async def start_with_intent(
        self,
        path: Path,
        drive: QueueDrive,
        now: datetime,
        command: Callable[[], Awaitable[T]],
        *,
        during_scrub: bool = False,
    ) -> T:
        """Persist an intent before invoking a settled-on-return command.

        The caller must first obtain a fresh eligible plan and serialize queue
        access within the process. Returning from command must mean it can no
        longer launch a test later; neither a return value nor an exception
        establishes the drive's test outcome. Keep the queue lock until the
        command returns.
        """
        self.require_locked_store(path)
        state = self.state_for(drive.serial)
        if self._unresolved or state.started_at or state.start_intent_at:
            raise RuntimeError("Cannot start while a previous test or start intent is unresolved.")
        state.start_intent_at = now.isoformat()
        state.start_intent_settled = False
        state.estimated_hours = drive.estimated_hours
        state.manual = False
        state.during_scrub = during_scrub
        self._unresolved.add(drive.serial)
        self.save(path)
        self._inflight.add(drive.serial)
        try:
            result = await command()
        finally:
            self._inflight.discard(drive.serial)
        self.confirm_start_command_settled(path, drive.serial)
        return result

    def confirm_start_command_settled(self, path: Path, serial: str) -> None:
        """Record verified command termination, including recovery after a crash."""
        self.require_locked_store(path)
        state = self.drives.get(serial)
        if state is None or not state.start_intent_at:
            raise ValueError(f"No start intent for {serial}.")
        if serial in self._inflight:
            raise RuntimeError(f"The start command for {serial} is still in flight.")
        state.start_intent_settled = True
        self.save(path)

    def _check_usable(self) -> None:
        if self._durability_uncertain:
            raise RuntimeError("Queue persistence failed; close and reopen the locked store.")
        if self._store_path is not None and not self._store_active:
            raise RuntimeError("Queue state requires an active exclusive lock.")

    def require_locked_store(self, path: Path) -> None:
        """Reject stale, unlocked, or failed queue stores before acting."""
        self._check_usable()
        if not self._store_active or self._store_path is None:
            raise RuntimeError("Queue state requires an active exclusive lock.")
        if path.resolve() != self._store_path:
            raise ValueError("Queue state path does not match the locked store.")

    def reconcile_running(self, observations: Dict[str, str], now: datetime) -> List[Notice]:
        """Recheck saved running tests using fresh observations before each plan.

        A stopped observation does not establish an outcome. A running observation
        cannot establish provenance, so it must not authorize an automatic abort.
        Missing or unknown observations block new starts. Persist changes before
        acting on a plan.
        """
        self._check_usable()
        invalid = set(observations.values()) - {TEST_RUNNING, TEST_STOPPED, TEST_UNKNOWN}
        if invalid:
            raise ValueError(f"Invalid self-test observations: {sorted(invalid)}")
        notices = []
        unresolved = set()
        for serial, state in self.drives.items():
            if not state.started_at and not state.start_intent_at:
                continue
            observation = observations.get(serial, TEST_UNKNOWN)
            if state.start_intent_at and not state.start_intent_settled:
                unresolved.add(serial)
                notices.append(Notice(
                    "warning", serial,
                    "The start command may still be in flight; new starts are blocked until it is known to have settled.",
                ))
                continue
            if observation == TEST_UNKNOWN:
                state.uncertain_since = None
                state.slot_released = False
                unresolved.add(serial)
                notices.append(Notice("warning", serial, "Cannot verify the saved running test; new starts are blocked."))
            elif observation == TEST_STOPPED:
                self._clear_running(state)
                notices.append(Notice("warning", serial, "The saved test is no longer running; its outcome is unverified."))
            else:
                if state.start_intent_at:
                    state.started_at = state.start_intent_at
                    state.start_intent_at = None
                    state.start_intent_settled = False
                state.uncertain_since = state.uncertain_since or now.isoformat()
                elapsed = (now - datetime.fromisoformat(state.uncertain_since)).total_seconds() / 3600
                limit = state.estimated_hours * (4 if state.during_scrub else 2) + 2
                if state.estimated_hours <= 0:
                    notices.append(Notice(
                        "warning", serial,
                        "The uncertain test has no duration estimate; its slot cannot be released by timeout.",
                    ))
                if state.estimated_hours > 0 and elapsed > limit and not state.slot_released:
                    state.slot_released = True
                    notices.append(Notice(
                        "warning", serial,
                        "The uncertain test appears stuck; its slot was released without aborting it. "
                        "Actual concurrent tests may exceed the configured limits.",
                    ))
        self._unresolved = unresolved
        return notices

    # -- planning ----------------------------------------------------------
    def plan(
        self,
        drives: Iterable[QueueDrive],
        arrays: Dict[str, ArrayStatus],
        now: datetime,
    ) -> Decision:
        self._check_usable()
        drives = list(drives)
        decision = Decision()
        inventory = {drive.serial for drive in drives}
        missing = {serial for serial, state in self.drives.items()
                   if (state.started_at or state.start_intent_at) and serial not in inventory}
        for serial in missing:
            self.drives[serial].uncertain_since = None
            self.drives[serial].slot_released = False
        self._unresolved.update(missing)
        if self._unresolved:
            for drive in drives:
                if not (self.state_for(drive.serial).started_at or self.state_for(drive.serial).start_intent_at):
                    decision.waiting[drive.serial] = "Waiting to verify saved running tests."
            for serial in sorted(self._unresolved):
                decision.notices.append(Notice(
                    "warning", serial, "Cannot verify the saved test or start command; new starts are blocked."))
            return decision
        running = [d for d in drives if self.state_for(d.serial).started_at
                   and not self.state_for(d.serial).slot_released]
        for drive in drives:
            if self.state_for(drive.serial).slot_released:
                decision.notices.append(Notice(
                    "warning", drive.serial,
                    "A possibly stuck test still reports running; its slot is released without aborting it. "
                    "Actual concurrent tests may exceed the configured limits.",
                ))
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
        self._check_usable()
        aborts = []
        for drive in drives:
            state = self.state_for(drive.serial)
            if not state.started_at or state.manual or state.uncertain_since or drive.serial in self._unresolved:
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
        if state.start_intent_at:
            raise RuntimeError("Cannot replace an unresolved start intent.")
        state.started_at = now.isoformat()
        state.estimated_hours = drive.estimated_hours
        state.manual = manual
        state.during_scrub = during_scrub
        state.uncertain_since = None
        state.slot_released = False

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
        self._check_usable()
        state = self.state_for(drive.serial)
        if state.started_at or state.start_intent_at:
            return ManualRequest(False, "A test is already running on this drive.")
        if self._unresolved:
            return ManualRequest(False, "Cannot start while saved tests or start commands are unresolved.")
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
        if state.start_intent_at:
            raise RuntimeError("Cannot abort an unresolved start intent.")
        self._clear_running(state)
        self._unresolved.discard(serial)
        if cause == ABORT_SCRUB:
            state.scrub_aborts += 1
            state.priority_reason = state.priority_reason or "interrupted by a scrub"
        elif cause == ABORT_STUCK:
            self._strike(state, now, "was stuck")

    def record_result(self, serial: str, outcome: str, now: datetime) -> None:
        state = self.state_for(serial)
        if state.start_intent_at:
            raise RuntimeError("Cannot record a result for an unresolved start intent.")
        self._clear_running(state)
        self._unresolved.discard(serial)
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
        state.uncertain_since = None
        state.slot_released = False
        state.start_intent_at = None
        state.start_intent_settled = False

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


@contextmanager
def locked_queue(
    path: Path,
    settings: Optional[QueueSettings] = None,
    *,
    require_exists: bool = False,
) -> Generator[SelfTestQueue, None, None]:
    """Load under a nonblocking exclusive lock and hold it for the whole operation.

    All writers must use this store on a local filesystem in a trusted directory.
    State filenames ending in .lock are reserved; never remove or replace lock
    files. The yielded queue cannot be reused for persistence after exit.
    """
    if path.is_symlink():
        raise ValueError("The queue state path must not be a symlink.")
    state_path = path.resolve()
    if state_path.name.endswith(".lock"):
        raise ValueError("Queue state filenames ending in .lock are reserved.")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_name(state_path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    queue: Optional[SelfTestQueue] = None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("The queue lock must be a regular file with one link.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        queue = SelfTestQueue(settings)
        queue._store_path = state_path
        queue._store_active = True
        queue.load(state_path, require_exists=require_exists)
        yield queue
    finally:
        if queue is not None:
            queue._store_active = False
        os.close(fd)
