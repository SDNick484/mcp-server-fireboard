"""The Drive fan: every refusal, the target change, and off (design, section 8).

This controls a live fire. The control loop is on the FireBoard, so whatever was sent last stays in force when this
server stops. Three things must not happen, and the code is arranged around them:

**A target sent after someone asked for off.** Off is recorded twice before it is sent: in this process (``_OFFS``,
which cannot fail) and in the state file, for the other processes. A target change reads both marks before its first
check. ``_Change._spend`` looks at them again in the transaction that counts each call, and once more in this process
right before the request is handed over, with no ``await`` in between. An off that comes later than that finds a target
that may have left, so the change looks again when its request has returned, after its wait, and at its end, and sends
off once more. When the state file cannot be read, no call can be counted, so a target change sends nothing.

**A target for the wrong device or control channel.** Only the cooker profile names the device and the channel. The
target is sent only when a Drive log younger than 120 seconds, or a readback of the channel command, shows that channel.

**A result that sounds more certain than it is.** ``confirmed`` needs a log that was written after the command left.

A change runs in its own task. A caller that gives up ends it (``set_target``): nothing more is sent, but a write that
has already left is waited for, with the lock held, because only its return says when a second off is the later one.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from typing_extensions import TypedDict

from . import app, reads
from .analysis import STALE_S
from .api import FireBoardClient, Spend, WriteOutcome, control_channel_body, off_body, target_body
from .budget import BLOCK_S, OFF_LEDGER_S, OFF_RETRY_S, Blocked, OverBudget, Reservation, Spent
from .config import Cooker
from .config import _fold as fold
from .errors import FireBoardError
from .models import Device, Drive, Reading, Snapshot
from .source import NESTED_LOG_OLD, CloudSource
from .store import DRIVE_LOCK_S, DriveChange, DriveLock, DriveLockLost, StateUnavailable, Store, SupersededByOff
from .tasks import spawn_task

log = logging.getLogger(__name__)

# ASSUMPTION F-WRITE-LAG: an applied change shows in the Drive log within this.
READBACK_S = 20.0
NEAR_F = 15.0  # this close under its setpoint, the pit has arrived
PROGRESS_S = 2.0  # how long a progress message may hold up a sequence
RECORD_AGAIN_S = (1, 2, 4, 8, 16, 30, 60)  # an off that could not be recorded: about as long as the lock lives

NOTICE = "This server does not watch the fire: check the pit and the fan yourself."
# ASSUMPTION F-UNPLUG: pulling the control probe should stop the fan too. Until that is seen, nobody is told to rely
# on it: these words mean the fan's own plug.
BY_HAND = "turn the Drive off on the device, or unplug the fan"
COALS = "the coals are still hot"
MISSED = (
    "The state file cannot be read, so an off asked for through another process may have been missed; if anyone asked "
    "for off, ask again."
)

Outcome = Literal["confirmed", "sent_unconfirmed", "unknown", "dry_run", "refused"]
# The steps of a whole target change, in order: old data, and another control channel. Each one goes through
# ``_Change._enter``, which refuses a name that is not here. tests/test_drive.py sends an off into each.
Step = Literal[
    "checking",
    "fetching",
    "sending_channel",
    "waiting_for_channel",
    "reading_channel",
    "sending_target",
    "waiting_for_target",
    "reading_target",
]
STEPS: tuple[Step, ...] = get_args(Step)
OFF_AGAIN = "turning_off_again"  # recorded in place of a step when off came while the target was on its way


def before_the_target(step: str) -> bool:
    """Whether a change whose record ends at this step had sent no target. An unknown step is not proof."""
    return step in STEPS[: STEPS.index("sending_target")]


Progress = Callable[[float, float, str], Awaitable[None]]


async def wait(seconds: float) -> None:
    """Every wait here goes through this. Tests replace it."""
    await asyncio.sleep(seconds)


# --- results --------------------------------------------------------------------------------------


class Readback(TypedDict):
    """What the Drive reported after the command."""

    setpoint: float | None
    unit: reads.Unit | None
    channel: int | None
    output_percent: float | None  # the fan
    mode: str
    observed_at: str | None
    after_command: bool  # false: this log is older than the command, so it says nothing about it


class _Result(TypedDict):
    outcome: Outcome
    code: str | None  # why it was refused or cut short
    message: str
    device: str | None  # its title: data from FireBoard
    device_key: str | None
    readback: Readback | None  # None: nothing was reported, or nothing was asked
    bodies: list[dict[str, Any]]  # a dry run: what would be sent
    retry_after_seconds: int | None
    choices: list[str]  # the valid names, when a name was missing or wrong: data, not instructions
    api_calls_used: int
    notes: list[str]
    notice: str


class TargetResult(_Result):
    target: float  # as asked, in ``unit``
    unit: reads.Unit
    setpoint_f: int | None  # the whole number that was sent, or would be
    cooker: str | None
    channel: int | None  # the control channel the profile names
    advice: str | None
    channel_command_sent: bool  # the command to change the control channel left, or may have


class OffResult(_Result):
    pass


class Refused(Exception):
    """A refusal, on its way to the result."""

    def __init__(self, code: str, message: str, *, wait_s: float | None = None, choices: Sequence[str] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.wait_s = wait_s
        self.choices = list(choices)


class _GaveUp(Exception):
    """The caller gave up before this write left."""


_LOOKUPS = {
    "unknown_device": "No device has that exact name.",
    "ambiguous_device": "More than one device fits; name one by its title or key.",
}


def _refusal(error: FireBoardError) -> Refused:
    """The same refusal for a result. The names of a failed lookup go in a data field, not in the sentence."""
    sentence = _LOOKUPS.get(error.code)
    if sentence is None:
        sentence = str(error).removeprefix(f"{error.code}: ")
        sentence = sentence[:1].upper() + sentence[1:]
    wait_s = error.wait_s if isinstance(error, OverBudget | Blocked) else None
    return Refused(error.code, sentence, wait_s=wait_s, choices=error.names)


def _whole(seconds: float | None) -> int | None:
    return None if seconds is None else max(1, math.ceil(seconds))


# --- off was asked for, as this process knows it --------------------------------------------------


class _Offs:
    """Every off asked for in this process. The state file tells the other processes, and can fail; this cannot."""

    def __init__(self) -> None:
        self.count = 0
        self._last: dict[str | None, int] = {}

    def ask(self, device_key: str | None) -> None:
        """None: for any device."""
        self.count += 1
        self._last[device_key] = self.count

    def since(self, mark: int, device_key: str | None) -> bool:
        return max(self._last.get(None, 0), self._last.get(device_key, 0)) > mark


_OFFS = _Offs()


# --- what both tools do ---------------------------------------------------------------------------


async def _through[T](work: Coroutine[Any, Any, T]) -> T:
    """Finish ``work`` even when this task is cancelled meanwhile, and only then let the cancellation go on.

    The work has its own task and is not one of ``tasks.py``'s, so the server's shutdown reaches it only through here.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not task.cancelled() and (error := task.exception()) is not None:
            log.debug("drive: ended with %s after the caller gave up", type(error).__name__)
        raise asyncio.CancelledError
    return task.result()


async def _tell(progress: Progress | None, done: int, total: int, message: str) -> None:
    """Report progress. Whatever goes wrong with that, the sequence goes on."""
    if progress is None:
        return
    try:
        async with asyncio.timeout(PROGRESS_S):
            await progress(done, total, message)
    except Exception as e:  # the client may be gone
        log.debug("drive: progress could not be reported: %s", type(e).__name__)


@dataclass(frozen=True)
class _Facts:
    """The newest that is known about one device."""

    device: Device
    fetched_at: datetime  # when the list that ``device`` is from was fetched
    drive: Drive | None


def _fresh(when: datetime | None, now: datetime) -> bool:
    return when is not None and (now - when).total_seconds() <= STALE_S


async def _facts(snapshot: Snapshot, device: Device) -> _Facts:
    return _Facts(device, snapshot.fetched_at, await reads.drive_state(device, snapshot.fetched_at))


async def _read_back(source: CloudSource, facts: _Facts, kind: Literal["read", "write"], spend: Spend) -> _Facts:
    """One call for what the Drive reports now: the device list while its nested log is fresh, else the Drive log."""
    nested = facts.device.drive
    # ASSUMPTION F-DRIVE-NESTED: normally the nested log is fresh, and the list brings the pit's temperature too.
    if nested is None or nested.observed_at is None or facts.fetched_at - nested.observed_at > NESTED_LOG_OLD:
        return replace(facts, drive=await source.drive(facts.device, kind, force=True, spend=spend))
    snapshot = await source.snapshot(kind, spend=spend)
    device = next((d for d in snapshot.devices if d.key == facts.device.key), None)
    if device is None:
        return replace(facts, drive=None)
    return _Facts(device, snapshot.fetched_at, device.drive)


def _after(drive: Drive | None, sent_at: datetime) -> bool:
    """Whether this log was written after the command left."""
    return drive is not None and drive.observed_at is not None and drive.observed_at >= sent_at


def _readback(drive: Drive | None, sent_at: datetime) -> Readback | None:
    if drive is None:
        return None
    return {
        "setpoint": None if drive.setpoint is None else drive.setpoint.value,
        "unit": None if drive.setpoint is None else drive.setpoint.unit,
        "channel": drive.channel,
        "output_percent": None if drive.output_percent is None else round(drive.output_percent, 1),
        "mode": drive.mode,
        "observed_at": None if drive.observed_at is None else reads.iso(drive.observed_at),
        "after_command": _after(drive, sent_at),
    }


@dataclass(frozen=True)
class _SentOff:
    outcome: WriteOutcome
    spent: Spent | None


async def _send_off(client: FireBoardClient, device: Device) -> _SentOff:
    """Send off now. Once more only when the connection never opened. Raises when it may not be sent."""
    spent: Spent | None = None

    async def spend() -> Spent:
        nonlocal spent
        spent = await client.budget.spend("off")
        return spent

    # ASSUMPTION F-WRITE-OFF: a setpoint of 0 stops the fan.
    outcome = await client.turn_off(device.uuid, spend=reads.counted(spend))
    if outcome.result == "not_sent":
        outcome = await client.turn_off(device.uuid, spend=reads.counted(spend))
    return _SentOff(outcome, spent)


def _next_off_s(sent: _SentOff, now: datetime) -> float:
    """During a block, when off may be tried again."""
    since = 0.0 if sent.spent is None else (now - sent.spent.at).total_seconds()
    return max(1.0, OFF_RETRY_S - since)


# --- the checks of a target -----------------------------------------------------------------------


def _cooker(cookers: Sequence[Cooker], name: str | None) -> Cooker:
    names = [c.name for c in cookers]
    if name is not None and name.strip():
        found = [c for c in cookers if fold(c.name) == fold(name)]
        if not found:
            raise Refused("unknown_cooker", "No cooker profile has that exact name.", choices=names)
        return found[0]
    if not cookers:
        raise Refused(
            "no_cooker_profile",
            "A target needs a cooker profile in config.json, and there is none; the README has one.",
        )
    if len(cookers) > 1:
        raise Refused("ambiguous_cooker", "There are several cooker profiles; name one.", choices=names)
    return cookers[0]


def _device(devices: Sequence[Device], cooker: Cooker, asked: str | None) -> Device:
    """The device the profile names. ``asked`` can only agree with it."""
    try:
        wanted = reads.device_for_write(devices, asked) if asked is not None and asked.strip() else None
        mine = reads.device_for_write(devices, cooker.device)
    except FireBoardError as e:
        refused = _refusal(e)
        if cooker.device is None and refused.code == "ambiguous_device":
            refused.message = "There are several devices, so the cooker profile in config.json has to name its device."
        raise refused from None
    if wanted is not None and wanted.key != mine.key:
        raise Refused("cooker_device_mismatch", "That cooker's profile is for another device, so nothing was sent.")
    return mine


def _setpoint(target: float, unit: reads.Unit) -> int:
    """The whole number of degrees F to send."""
    if not math.isfinite(target):
        raise ValueError("a target is a number")
    return round(reads.to_f(target, unit))


def _check_limits(cooker: Cooker, target: float, setpoint: int) -> None:
    if target == 0:
        raise Refused("use_drive_off", "A target of 0 is not a temperature; use fireboard_drive_off to stop the fan.")
    if setpoint < cooker.minimum_f:
        raise Refused("below_minimum", f"{setpoint} F is below this cooker's minimum of {cooker.minimum_f} F.")
    if setpoint > cooker.maximum_f:
        raise Refused("above_maximum", f"{setpoint} F is above this cooker's maximum of {cooker.maximum_f} F.")


def _pit(facts: _Facts, cooker: Cooker) -> Reading | None:
    return next((c.reading for c in facts.device.channels if c.number == cooker.channel), None)


def _following(drive: Drive | None, now: datetime) -> tuple[float | None, bool]:
    """The setpoint in force in degrees F, and whether there is proof that the Drive follows it now."""
    # ASSUMPTION F-DRIVE-MODE, F-PROGRAM: "unknown" may be an idle Drive that repeats its old setpoint, or a
    # Drive Program, so only "auto" or a fan that turns is proof.
    if drive is None or not _fresh(drive.observed_at, now) or drive.mode in ("off", "manual"):
        return None, False
    if drive.setpoint is None or drive.setpoint.value <= 0:
        return None, False
    setpoint = reads.to_f(drive.setpoint.value, drive.setpoint.unit)
    return setpoint, drive.mode == "auto" or (drive.output_raw or 0) > 0


def _check_pit(facts: _Facts, cooker: Cooker, setpoint: int, now: datetime) -> None:
    """The refusals that need a fresh reading: probe_stale, unit_unverified, and step_too_large."""
    pit = _pit(facts, cooker)
    if pit is None or not _fresh(pit.observed_at, now):
        raise Refused(
            "probe_stale", f"The pit probe on channel {cooker.channel} has no reading from the last 2 minutes."
        )
    # ASSUMPTION F-WRITE-UNIT: the setpoint is read in the device's own unit. While that is not known, only a device
    # that reports in Fahrenheit everywhere is sent one, where "its own unit" and "always Fahrenheit" are the same.
    units = {c.reading.unit for c in facts.device.channels if c.reading and _fresh(c.reading.observed_at, now)}
    if facts.drive is not None and facts.drive.setpoint is not None and _fresh(facts.drive.observed_at, now):
        units.add(facts.drive.setpoint.unit)
    if units != {"F"}:
        raise Refused(
            "unit_unverified",
            "The device does not report in Fahrenheit throughout, and which unit it reads a setpoint in is unverified; "
            "set the target on the device.",
        )
    active, proven = _following(facts.drive, now)
    if active is not None and proven and setpoint <= active:
        return  # lowering is always allowed
    arrived = active is not None and pit.value >= active - NEAR_F
    base = active if active is not None and arrived else pit.value
    if setpoint - base > cooker.max_increase_f:
        first = f"at most {cooker.max_increase_f} F at a time for this cooker"
        if arrived:
            raise Refused("step_too_large", f"The setpoint is {base:g} F and goes up {first}.")
        raise Refused(
            "step_too_large",
            f"The pit is at {base:.0f} F and the target goes up {first}; "
            f"let it reach {setpoint - cooker.max_increase_f} F first.",
        )


# --- the target change ----------------------------------------------------------------------------


async def set_target(
    target: float,
    unit: reads.Unit,
    cooker: str | None = None,
    device: str | None = None,
    progress: Progress | None = None,
) -> TargetResult:
    """Check everything, then change the control channel if needed, then send the target and read it back."""
    change = _Change(target, unit, cooker, device, progress)
    task = spawn_task(change.run(), name="fireboard target change", on_error=lambda _: None)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        change.given_up = True  # first, so that a write that is being counted right now does not leave
        task.cancel()
        raise


class _Change:
    def __init__(
        self, target: float, unit: reads.Unit, cooker: str | None, device: str | None, progress: Progress | None
    ) -> None:
        self.off_mark = _OFFS.count  # before anything else: an off from here on stops this change
        self.source = app.get_source()
        self.client = self.source.client
        self.store = self.source.store
        self.target, self.unit = target, unit
        self.cooker_name, self.device_name = cooker, device
        self.progress = progress
        self.setpoint = _setpoint(target, unit)
        self.given_up = False
        self.cooker: Cooker | None = None
        self.facts: _Facts | None = None
        self.lock: DriveLock | None = None
        self.began = self.locked_at = self.sent_at = self.client.now()
        self.reservation: Reservation | None = None
        self.step: Step = "checking"
        self.channel_left = False  # the channel command left, or may have
        self.target_left = False  # the target left, or may have, and was not turned down
        self.unanswered = False  # nothing certain is known about that target
        self.ended = False  # its last word is recorded
        self.notes: list[str] = []

    async def run(self) -> TargetResult:
        try:
            return await self._run()
        except (asyncio.CancelledError, _GaveUp):
            self.given_up = True
            await _through(self._gave_up())
            raise asyncio.CancelledError from None
        finally:
            await _through(self._close())

    async def _run(self) -> TargetResult:
        try:
            try:
                return await self._finish(await self._sequence())
            except FireBoardError as e:
                raise _refusal(e) from None
            except DriveLockLost:
                raise Refused("busy", "This change took too long, and another one may be running.") from None
        except Refused as e:
            return await self._finish(self._refused(e))
        except SupersededByOff:
            return await _through(self._superseded())
        except _GaveUp:
            raise
        except Exception as e:  # a fault of this server: what has left is still told as what it is
            log.error("drive: the target change failed: %s", type(e).__name__)
            if not self.target_left:
                await self._record("refused", "failed")
                raise
        try:
            await self._stop_if_off()
        except SupersededByOff:
            return await _through(self._superseded())
        return await self._finish(
            self._result(
                "unknown",
                f"This server failed after it sent {self._asked()}, so whether it was applied is not known; "
                f"look at the device, and use fireboard_drive_off if in doubt.",
            )
        )

    # --- before anything is sent ------------------------------------------------------------------

    async def _sequence(self) -> TargetResult:
        self.client.check_ready()
        mark, broken = 0, None
        try:
            mark = await asyncio.to_thread(self.store.drive_mark, self.began)
        except StateUnavailable as e:
            broken = e  # told only after what is wrong with the request itself
        self.cooker = cooker = _cooker(self.client.settings.cookers, self.cooker_name)
        snapshot = await self._stored()
        now = self.client.now()
        if snapshot is not None:
            try:
                self.facts = await _facts(snapshot, _device(snapshot.devices, cooker, self.device_name))
            except Refused:
                if _fresh(snapshot.fetched_at, now):
                    raise  # an old list is fetched again before a name is turned down
        _check_limits(cooker, self.target, self.setpoint)
        if broken is not None:
            raise broken
        pit = None if self.facts is None else _pit(self.facts, cooker)
        old = pit is None or not _fresh(pit.observed_at, now)
        if self.facts is not None and not old:
            _check_pit(self.facts, cooker, self.setpoint, now)
        await _through(self._take_lock(mark))
        await self._enter("checking")
        # The whole sequence: the target and its readback, the channel and its readback, and one fetch.
        on_channel = self._on_channel()  # asked once, so that the calls set aside are the calls made
        calls = 5 if old else 2 if on_channel else 4
        async with self.client.budget.reserve("write", calls) as self.reservation:
            if old:
                await self._fetch(cooker)
                on_channel = self._on_channel()
            if self.client.settings.dry_run:
                return self._dry_run(cooker, on_channel)
            if not on_channel:
                await self._set_channel(cooker)
            return await self._send_target(cooker)

    async def _stored(self) -> Snapshot | None:
        with suppress(StateUnavailable):
            return await asyncio.to_thread(self.store.snapshot)
        return None

    async def _take_lock(self, mark: int) -> None:
        key = "" if self.facts is None else self.facts.device.key
        self.locked_at = self.client.now()
        self.lock = await asyncio.to_thread(self.store.take_drive_lock, key, mark)
        if self.lock is None:
            raise Refused("busy", "Another target change is running; wait for it to end, a minute or two.")

    async def _fetch(self, cooker: Cooker) -> None:
        await self._enter("fetching")
        snapshot = await self.source.snapshot("write", spend=self._spend())
        device = _device(snapshot.devices, cooker, self.device_name)
        self.facts = await _facts(snapshot, device)
        assert self.lock is not None
        # An off for this device counts from the start of the change, and not from when the device was known.
        self.lock = replace(self.lock, device_key=device.key)
        await self._stop_if_off()
        _check_pit(self.facts, cooker, self.setpoint, self.client.now())

    def _on_channel(self) -> bool:
        """Whether a fresh log shows the Drive on the profile's channel. An idle Drive may show nothing."""
        # ASSUMPTION F-DRIVE-EMPTY: so the channel command is sent, and if nothing shows after it either, the
        # target is not.
        assert self.cooker is not None
        drive = None if self.facts is None else self.facts.drive
        return (
            drive is not None and _fresh(drive.observed_at, self.client.now()) and drive.channel == self.cooker.channel
        )

    def _dry_run(self, cooker: Cooker, on_channel: bool) -> TargetResult:
        bodies = [] if on_channel else [control_channel_body(cooker.channel)]
        bodies.append(target_body(self.setpoint))
        result = self._result(
            "dry_run", f"Every check passed for {self._asked()}; this is a dry run, so nothing was sent."
        )
        result["bodies"] = bodies
        return result

    # --- the two commands -------------------------------------------------------------------------

    async def _set_channel(self, cooker: Cooker) -> None:
        await self._enter("sending_channel")
        # ASSUMPTION F-WRITE-CHANNEL: this body changes the control channel.
        outcome = await self._write(
            "channel", lambda device, spend: self.client.set_control_channel(device, cooker.channel, spend=spend)
        )
        if outcome.result != "accepted":
            raise await self._turned_down(outcome, "the command to change the control channel")
        await self._stop_if_off()
        await self._enter("waiting_for_channel")
        await wait(READBACK_S)
        await self._enter("reading_channel")
        assert self.facts is not None
        self.facts = await _read_back(self.source, self.facts, "write", self._spend())
        drive = self.facts.drive
        if drive is None or not _after(drive, self.sent_at) or drive.channel != cooker.channel:
            seen = "nothing new" if drive is None or not _after(drive, self.sent_at) else "another channel"
            raise Refused(
                "channel_unverified",
                f"The Drive reports {seen} after the command to use channel {cooker.channel}, so the target was not "
                "sent; choose the channel and set the first target on the device or in the FireBoard app.",
            )
        _check_pit(self.facts, cooker, self.setpoint, self.client.now())  # the pit has moved on meanwhile

    async def _send_target(self, cooker: Cooker) -> TargetResult:
        await self._enter("sending_target")
        # ASSUMPTION F-WRITE-TARGET: this body sets the pit target. It is sent once and never again.
        outcome = await self._write(
            "target", lambda device, spend: self.client.set_target(device, self.setpoint, spend=spend)
        )
        if outcome.result not in ("accepted", "unknown"):
            raise await self._turned_down(outcome, "the target")
        await self._stop_if_off()
        if outcome.result == "unknown":
            return self._result(
                "unknown",
                f"FireBoard did not confirm that it took {self._asked()}, so it may or may not have been applied, and "
                "it is not sent again; look at the device, and use fireboard_drive_off if in doubt.",
            )
        # ASSUMPTION F-WRITE-ACK: accepted does not mean applied, so it is read back.
        await self._enter("waiting_for_target")
        await wait(READBACK_S)
        assert self.facts is not None
        drive: Drive | None = None
        try:
            await self._enter("reading_target")
            self.facts = await _read_back(self.source, self.facts, "write", self._spend())
            drive = self.facts.drive
        except FireBoardError as e:
            self.notes.append(f"The readback failed ({e.code}).")
        except DriveLockLost:
            self.notes.append("The change took too long to be read back.")
        await self._stop_if_off()
        return self._judge(cooker, drive)

    def _judge(self, cooker: Cooker, drive: Drive | None) -> TargetResult:
        """What the readback of an accepted target shows."""
        accepted = f"FireBoard accepted {self._asked()}, but"
        look = "look at the device, or ask for the status in a minute"
        stop = "use fireboard_drive_off if that is not wanted"
        outcome: Outcome = "sent_unconfirmed"
        setpoint = None if drive is None else drive.setpoint
        if drive is None or setpoint is None:
            message = f"{accepted} the Drive reported no setpoint, so whether it was applied is not known; {look}."
        elif not _after(drive, self.sent_at):
            message = f"{accepted} the Drive's last report is older than the command, so it may not be applied; {look}."
        elif setpoint.unit != "F" or setpoint.value != self.setpoint:
            message = f"{accepted} the Drive reports a setpoint of {setpoint.value:g} {setpoint.unit}; {stop}."
        elif drive.channel != cooker.channel:
            message = f"{accepted} the Drive does not report that it follows channel {cooker.channel}; {stop}."
        elif drive.mode in ("off", "manual"):
            message = f"{accepted} the Drive reports that its mode is {drive.mode}; {look}."
        else:
            outcome = "confirmed"
            message = f"The Drive reports {self._asked()} as its setpoint, on channel {cooker.channel}."
        result = self._result(outcome, message)
        result["readback"] = _readback(drive, self.sent_at)
        return result

    async def _turned_down(self, outcome: WriteOutcome, what: str) -> Refused:
        """A write that was not accepted, and that is known not to have been applied, or is the channel command."""
        if outcome.result == "unknown":
            return Refused(
                "channel_unverified",
                f"FireBoard did not confirm that it took {what}, so the target was not sent.",
            )
        if outcome.result == "rate_limited":
            until: datetime | None = None
            with suppress(StateUnavailable):
                until = (await self.client.budget.state()).blocked_until
            pause = BLOCK_S if until is None else (until - self.client.now()).total_seconds()
            return Refused("rate_limited", f"FireBoard is limiting calls and turned down {what}.", wait_s=pause)
        if outcome.result == "not_sent":
            return Refused("unreachable", f"FireBoard could not be reached, so {what} was not sent.")
        return Refused("rejected", f"FireBoard rejected {what} (HTTP {outcome.http_status}), so it was not applied.")

    # --- the way out: every call of the sequence is counted here ----------------------------------

    def _guard(self, db: sqlite3.Connection) -> None:
        """In the transaction that counts a call. Whatever it raises, that call is not counted and not sent."""
        assert self.lock is not None
        self._stop_if_known()
        self.store.drive_guard(self.lock)(db)

    def _stop_if_known(self) -> None:
        if self.given_up:
            raise _GaveUp
        if _OFFS.since(self.off_mark, None if self.facts is None else self.facts.device.key):
            raise SupersededByOff

    def _spend(self, write: Literal["channel", "target"] | None = None) -> Spend:
        async def spend() -> Spent:
            assert self.reservation is not None
            spent = await self.reservation.spend(self._guard)
            try:
                self._stop_if_known()
            except Exception:
                await spent.refund()
                raise
            # From here to the request there is no await, so nothing can come between.
            if write is not None:
                self.sent_at = self.client.now()
                self.channel_left = self.channel_left or write == "channel"
                self.target_left = self.unanswered = write == "target"
            return spent

        return reads.counted(spend)

    async def _write(
        self, name: Literal["channel", "target"], send: Callable[[str, Spend], Coroutine[Any, Any, WriteOutcome]]
    ) -> WriteOutcome:
        """Send one command, once. A caller that gives up does not cut it off: see the module's docstring."""
        assert self.facts is not None
        task = asyncio.ensure_future(send(self.facts.device.uuid, self._spend(name)))
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            self.given_up = True
            await _through(self._answered_too_late(task))
            raise
        outcome = task.result()
        self._came_back(outcome)
        return outcome

    def _came_back(self, outcome: WriteOutcome) -> None:
        """What the answer says about the command that left last."""
        may_apply = outcome.result in ("accepted", "unknown")
        if self.target_left:
            self.target_left = may_apply
            self.unanswered = outcome.result == "unknown"
        else:
            self.channel_left = may_apply

    async def _answered_too_late(self, task: asyncio.Task[WriteOutcome]) -> None:
        """The caller gave up while a write was on its way: record that now, and then wait for its answer."""
        if self.target_left:
            await self._record("unknown", "cancelled")
        await asyncio.wait({task})
        if not task.cancelled() and task.exception() is None:
            self._came_back(task.result())
            # Nobody will read it back, so an accepted one stays unknown.
            self.unanswered = self.target_left

    # --- off, and a caller that gives up ----------------------------------------------------------

    async def _off_came(self) -> bool:
        """Whether anyone asked for off since this change began. Raises StateUnavailable when only the file knows."""
        if _OFFS.since(self.off_mark, None if self.facts is None else self.facts.device.key):
            return True
        return self.lock is not None and await asyncio.to_thread(self.store.off_since, self.lock)

    async def _stop_if_off(self) -> None:
        try:
            came = await self._off_came()
        except StateUnavailable:
            # Before a target has left, the next call cannot be counted either, so nothing more is sent. After it,
            # turning the fan off unasked would be a guess, so the person is told.
            if self.target_left and MISSED not in self.notes:
                self.notes.append(MISSED)
            return
        if came:
            raise SupersededByOff

    async def _superseded(self) -> TargetResult:
        """Someone asked for off. If the target may have left, off is sent once more, so that it is the last word."""
        # ASSUMPTION F-WRITE-ORDER: the command that FireBoard took last is the one the device ends with.
        stop = Refused("superseded_by_off", "Someone asked for the fan to be turned off, so the target was not sent.")
        if not self.target_left:
            return await self._finish(self._refused(stop))
        await self._record(None, stop.code, step=OFF_AGAIN)
        if await self._off_again():
            stop.message = (
                "Someone asked for the fan to be turned off while the target was on its way, so off was sent once more "
                "after it; check that the fan stops."
            )
            return await self._finish(self._refused(stop))
        result = self._result(
            "unknown",
            "Someone asked for the fan to be turned off while the target was on its way, and the second off that this "
            f"needs was not accepted, so the target may be in force; {BY_HAND}.",
        )
        result["code"] = stop.code
        return await self._finish(result)

    async def _off_again(self) -> bool:
        """True when FireBoard accepted it. In a block it waits for the minute's attempt, while the lock lasts."""
        assert self.facts is not None
        for _ in range(2):
            try:
                sent = await _send_off(self.client, self.facts.device)
            except Blocked as e:
                pause = e.wait_s or OFF_RETRY_S
            except FireBoardError as e:
                log.warning("drive: the second off could not be sent: %s", e.code)
                return False
            else:
                if sent.outcome.result == "accepted":
                    return True
                if sent.outcome.result != "rate_limited":
                    return False
                pause = _next_off_s(sent, self.client.now())
            if self.client.now() + timedelta(seconds=pause) >= self.locked_at + timedelta(seconds=DRIVE_LOCK_S):
                return False
            await wait(pause)
        return False

    async def _gave_up(self) -> None:
        """The caller gave up. Nothing more is sent, unless off came while the target was on its way."""
        if self.ended:
            return
        if self.target_left:
            with suppress(StateUnavailable):
                if await self._off_came():
                    await self._superseded()
                    return
            await self._record("unknown" if self.unanswered else "sent_unconfirmed", "cancelled")
        else:
            await self._record("refused", "cancelled")

    # --- telling and recording --------------------------------------------------------------------

    async def _enter(self, step: Step) -> None:
        """Every step of the sequence begins here: it is recorded, so that the status can show how far it got."""
        if step not in STEPS:
            raise ValueError(f"{step!r} is not in STEPS")
        self.step = step
        await self._record(None)
        if not self.given_up:
            await _tell(self.progress, STEPS.index(step) + 1, len(STEPS), _SAY[step])

    async def _record(self, outcome: Outcome | None, code: str | None = None, *, step: str | None = None) -> None:
        """Only while this change has the lock, so that it never hides another one's record. A dry run leaves none."""
        if self.lock is None or self.cooker is None or self.client.settings.dry_run:
            return
        key = self.lock.device_key
        change = DriveChange(
            key,
            self.cooker.name,
            self.target,
            self.unit,
            step or self.step,
            outcome,
            code=code,
            channel_sent=self.channel_left,
        )
        try:
            # To its end even when the caller gives up, or it could be written after the last word and hide it.
            await _through(asyncio.to_thread(self.store.record_change, change))
        except StateUnavailable:
            log.warning("drive: how far the target change got could not be recorded")

    async def _finish(self, result: TargetResult) -> TargetResult:
        self.ended = True
        await self._record(result["outcome"], result["code"])
        return result

    async def _close(self) -> None:
        if self.lock is not None:
            try:
                await asyncio.to_thread(self.store.release_drive_lock, self.lock)
            except StateUnavailable:
                log.warning("drive: the lock could not be released; it expires by itself")

    def _asked(self) -> str:
        """The target in words, in both units when it was converted."""
        if self.unit == "F":
            return f"{self.setpoint} F"
        return f"{self.target:g} C ({self.setpoint} F)"

    def _refused(self, refusal: Refused) -> TargetResult:
        result = self._result("refused", refusal.message)
        result["code"] = refusal.code
        result["retry_after_seconds"] = _whole(refusal.wait_s)
        result["choices"] = refusal.choices
        return result

    def _result(self, outcome: Outcome, message: str) -> TargetResult:
        cooker, device = self.cooker, None if self.facts is None else self.facts.device
        notes = list(self.notes)
        if self.channel_left and not self.target_left:
            notes.append(
                "A command to change the control channel was already sent. A setpoint that was in force before stays "
                "in force, and the fan may now follow the new channel."
            )
        if self.unit == "F" and self.target != self.setpoint:
            notes.append("The Drive takes whole degrees, so the target was rounded.")
        return {
            "outcome": outcome,
            "code": None,
            "message": message,
            "target": self.target,
            "unit": self.unit,
            "setpoint_f": self.setpoint,
            "cooker": None if cooker is None else cooker.name,
            "channel": None if cooker is None else cooker.channel,
            "advice": None if cooker is None else cooker.advice or None,
            "channel_command_sent": self.channel_left,
            "device": None if device is None else device.title,
            "device_key": None if device is None else device.key,
            "readback": None,
            "bodies": [],
            "retry_after_seconds": None,
            "choices": [],
            "api_calls_used": _calls(),
            "notes": notes,
            "notice": NOTICE,
        }


_SAY: Mapping[Step, str] = {
    "checking": "Checking",
    "fetching": "Reading the pit temperature",
    "sending_channel": "Changing the control channel",
    "waiting_for_channel": "Waiting 20 seconds for the control channel to show",
    "reading_channel": "Reading the control channel back",
    "sending_target": "Sending the target",
    "waiting_for_target": "Waiting 20 seconds for the target to show",
    "reading_target": "Reading the target back",
}


def _calls() -> int:
    with reads.counting() as call:  # the tool's own count
        return call.calls


# --- off ------------------------------------------------------------------------------------------


async def turn_off(device: str | None = None, progress: Progress | None = None) -> OffResult:
    """Record that off was asked for, send it, and read it back when the ordinary budget has room.

    A caller that gives up does not take it back: the command still goes, and only the readback is left out.
    """
    off = _Off(device, progress)
    task = spawn_task(off.run(), name="fireboard drive off", on_error=lambda _: None)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        off.given_up = True
        raise


class _Off:
    def __init__(self, name: str | None, progress: Progress | None) -> None:
        self.source = app.get_source()
        self.client = self.source.client
        self.store = self.source.store
        self.name = name if name is not None and name.strip() else None
        self.progress = progress
        self.given_up = False
        self.facts: _Facts | None = None
        self.sent_at = self.client.now()
        self.notes: list[str] = []

    async def run(self) -> OffResult:
        try:
            self.client.check_ready()
            if self.client.settings.dry_run:
                self.facts = await self._find(await self._stored())
                result = self._result("dry_run", "This is a dry run, so the fan was not told to stop.")
                result["bodies"] = [off_body()]
                return result
            sent = await _through(self._send())
        except FireBoardError as e:
            return self._refused(_refusal(e))
        except Refused as e:
            return self._refused(e)
        return await self._judge(sent)

    # --- record, find, and send -------------------------------------------------------------------

    async def _send(self) -> _SentOff:
        if self.name is None:
            _OFFS.ask(None)  # whichever device it turns out to be, no target change goes on
        stored = await self._stored()
        problem: Refused | None = None
        try:
            self.facts = await self._pick(stored)
        except Refused as e:
            problem = e
        key = None if self.name is None or self.facts is None else self.facts.device.key
        if self.name is not None:
            _OFFS.ask(key)
        if not await _record_off(self.store, key):
            self.notes.append(
                "Off could not be recorded in the state file, so a target change in another process may not know of "
                "it; ask for off again if the fan starts."
            )
            spawn_task(_record_off_later(self.store, key), name="fireboard off record")
        if problem is not None:
            self.facts = await self._find(stored, problem)
        assert self.facts is not None
        self.sent_at = self.client.now()
        return await _send_off(self.client, self.facts.device)

    async def _stored(self) -> Snapshot | None:
        try:
            async with asyncio.timeout(OFF_LEDGER_S):
                return await asyncio.to_thread(self.store.snapshot)
        except Exception as e:  # whatever is wrong with the file, the list is fetched instead
            log.warning("drive: off: the stored device list could not be read: %s", type(e).__name__)
            return None

    async def _find(self, stored: Snapshot | None, problem: Refused | None = None) -> _Facts:
        """The device from the stored list. That is fetched first when it is missing, or old and lacks the name."""
        if problem is None:
            try:
                return await self._pick(stored)
            except Refused as e:
                problem = e
        known = stored is not None and (
            problem.code != "unknown_device" or _fresh(stored.fetched_at, self.client.now())
        )
        if known:
            raise problem
        return await self._pick(await self._fetch())

    async def _fetch(self) -> Snapshot:
        spent: Spent | None = None

        async def spend() -> Spent:
            nonlocal spent
            spent = await self.client.budget.spend("off")
            return spent

        try:
            return await self.source.snapshot("off", spend=reads.counted(spend))
        except FireBoardError:
            if spent is None or not spent.refunded:
                raise
            return await self.source.snapshot("off", spend=reads.counted(spend))  # the connection never opened

    async def _pick(self, snapshot: Snapshot | None) -> _Facts:
        """The named device, the only one, or the one whose Drive is certainly the only one running."""
        if snapshot is None:
            raise Refused("unknown_device", "No device list is stored.")
        try:
            device = reads.device_for_write(snapshot.devices, self.name)
            return _Facts(device, snapshot.fetched_at, device.drive)
        except FireBoardError as e:
            refused = _refusal(e)
        if self.name is None and refused.code == "ambiguous_device":
            refused.message = "There are several devices and it is not certain which fan is running; name one"
            now = self.client.now()
            every = [await _facts(snapshot, device) for device in snapshot.devices]
            # ASSUMPTION F-OFFLINE: a device that is offline may still be running its fan, so its state is not known.
            active = [f for f in every if reads.drive_active(f.drive)]
            if len(active) == 1 and all(_state_known(f, now) for f in every):
                return active[0]
        raise refused

    # --- what became of it ------------------------------------------------------------------------

    async def _judge(self, sent: _SentOff) -> OffResult:
        outcome, in_block = sent.outcome, sent.spent is not None and sent.spent.in_block
        again = _whole(_next_off_s(sent, self.client.now()))
        if outcome.result == "accepted":
            if in_block:
                return self._result(
                    "sent_unconfirmed",
                    "The fan was told to stop while FireBoard was limiting calls, so nothing was read back; check the "
                    f"fan on the device, or unplug it; {COALS}.",
                )
            return await self._confirm()
        if outcome.result == "unknown":
            when = f"in {again} seconds" if in_block else "now"
            result = self._result(
                "unknown",
                "FireBoard did not confirm that it took the command to stop the fan, so the fan may still be running; "
                f"ask again {when}, and meanwhile {BY_HAND}; {COALS}.",
            )
            result["retry_after_seconds"] = again if in_block else None
            return result
        if outcome.result == "rate_limited":
            return self._refused(Refused("rate_limited", "", wait_s=again))
        if outcome.result == "not_sent":
            return self._refused(Refused("unreachable", "FireBoard could not be reached in two attempts"))
        reason = f"FireBoard rejected the command (HTTP {outcome.http_status})"
        if outcome.http_status in (401, 403):
            reason += ", because it does not accept the token"
        return self._refused(Refused("rejected", reason))

    async def _confirm(self) -> OffResult:
        """Read an accepted off back, from what the ordinary budget has left."""
        drive: Drive | None = None
        read = False
        try:
            async with asyncio.timeout(OFF_LEDGER_S):
                state = await self.client.budget.state()
            if self.given_up:
                raise asyncio.CancelledError
            if state.blocked_until is None and state.left("read") > 0:
                await _tell(self.progress, 1, 2, "The fan was told to stop; checking in 20 seconds")
                await wait(READBACK_S)
                if self.given_up:
                    raise asyncio.CancelledError
                assert self.facts is not None
                facts = await _read_back(self.source, self.facts, "read", reads.spend_for(self.source))
                drive, read = facts.drive, True
        except FireBoardError as e:
            self.notes.append(f"The readback failed ({e.code}).")
        except TimeoutError:
            self.notes.append("The readback was left out, because the state file did not answer.")
        told = "The fan was told to stop"
        check = f"check the fan on the device, or unplug it; {COALS}"
        outcome: Outcome = "sent_unconfirmed"
        if not read:
            message = f"{told}, but nothing could be read back; {check}."
        elif drive is None:
            message = f"{told}, and the Drive reported nothing back, as an idle Drive may do; {check}."
        elif not _after(drive, self.sent_at):
            message = f"{told}, but the Drive's last report is older than the command; {check}."
        elif _stopped(drive):
            outcome = "confirmed"
            message = f"{told}, and the Drive reports a setpoint of 0 and a fan at 0%; {COALS}."
        else:
            message = f"{told}, but the Drive does not report that it stopped; ask again, and {check}."
        result = self._result(outcome, message)
        result["readback"] = _readback(drive, self.sent_at)
        return result

    def _refused(self, refusal: Refused) -> OffResult:
        reason = _WHY_NOT_OFF.get(refusal.code) or refusal.message.rstrip(".")
        if not reason.startswith("FireBoard"):
            reason = reason[:1].lower() + reason[1:]
        again = _whole(refusal.wait_s)
        when = "" if again is None else f"the next attempt is possible in {again} seconds; meanwhile "
        result = self._result("refused", f"The fan was not told to stop: {reason}; {when}{BY_HAND}.")
        result["code"] = refusal.code
        result["retry_after_seconds"] = again
        result["choices"] = refusal.choices
        return result

    def _result(self, outcome: Outcome, message: str) -> OffResult:
        device = None if self.facts is None else self.facts.device
        return {
            "outcome": outcome,
            "code": None,
            "message": message,
            "device": None if device is None else device.title,
            "device_key": None if device is None else device.key,
            "readback": None,
            "bodies": [],
            "retry_after_seconds": None,
            "choices": [],
            "api_calls_used": _calls(),
            "notes": list(self.notes),
            "notice": NOTICE,
        }


_WHY_NOT_OFF = {
    "rate_limited": "FireBoard is limiting calls",
    "over_budget": "the shared budget of FireBoard calls is used up",
}


def _state_known(facts: _Facts, now: datetime) -> bool:
    """Whether what is known about a device is from the last 2 minutes, its Drive's log included."""
    if facts.drive is not None and not _fresh(facts.drive.observed_at, now):
        return False
    return any(c.reading is not None and _fresh(c.reading.observed_at, now) for c in facts.device.channels)


def _stopped(drive: Drive) -> bool:
    """A setpoint of 0, a fan at 0, and no mode that says otherwise. Anything missing is not proof."""
    # ASSUMPTION F-OFF-REARM: after this the old setpoint does not come back by itself.
    return (
        drive.setpoint is not None
        and drive.setpoint.value == 0
        and drive.output_raw == 0
        and drive.mode not in ("auto", "manual")
    )


async def _record_off(store: Store, device_key: str | None) -> bool:
    try:
        async with asyncio.timeout(OFF_LEDGER_S):
            await asyncio.to_thread(store.record_off, device_key)
    except Exception as e:  # off is sent all the same
        log.warning("drive: off could not be recorded: %s", type(e).__name__)
        return False
    return True


async def _record_off_later(store: Store, device_key: str | None) -> None:
    """Keep trying for as long as a target change in another process can run. It looks again after its write."""
    for pause in RECORD_AGAIN_S:
        await wait(pause)
        if await _record_off(store, device_key):
            return
