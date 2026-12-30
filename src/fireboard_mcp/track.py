"""``mcp-server-fireboard track``: the only routine poller, which keeps the snapshot and the history.

``Tracker.step`` makes the polls that are due and says how long to wait for the next one. ``run`` calls it until a
signal comes. Every poll is class ``poll`` in the shared budget (design, section 5):

    devices.json    every 60 seconds, and every 300 while no device has reported for 5 minutes
    drivelog.json   every 120 seconds, the Drives in turn, and only while the log nested in devices.json is old
    sessions.json   every 600 seconds, and when a device comes back
    chart.json      when a device comes back, which includes the start, and its live session has a gap here

**Due times are in the store, not here.** A poll is due when the last one, by anyone, is long enough ago, so a tool's
own fetch delays the next poll, and a restart does not bring it forward. The poll is claimed after the budget has
counted the call and right before it is sent (``_claimed``). A second ``track`` that wanted the same poll loses the
claim, and its counted call is given back. So a poll that the budget, a block, or a missing token held up was never
claimed and stays due. A claim is only the time of the last try, and there is nothing to clean up: when a process
dies right after one, that poll is skipped, and the next is due one interval after the claim.

**Trouble never ends the process.** A failed poll was claimed, so it is tried again no sooner than a good one. What
failed before a claim cost no call and is tried again within ``LOOK_S``. With no token, or a refused one, it waits and
reads the token again at each look: ``login`` is then enough, and no service manager gives up on it meanwhile. Each
kind of trouble is logged when it begins, changes, and ends.

**Where MQTT plugs in.** With a broker set, ``run`` hands a ``Listener`` (``ha.HomeAssistant``) to ``Tracker``, and
starts and stops its tasks beside the polling. It gets each new snapshot, each Drive state read apart from one, and
each problem as it begins and ends, whoever fetched them: this process, a tool, or another ``track``. A listener's
methods are called on the event loop and must return at once.

**Bluetooth** (``ble_merge.py``) runs beside the polling too, only with ``FIREBOARD_BLE_MERGE=1`` and a broker. What it
takes from the broker goes into a place of its own in the state file, which nothing in this module reads. So no poll
is made, put off, or left out because of it.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Protocol

from . import api, ble_merge, budget, ha, reads, source, store
from .api import Spend
from .budget import Blocked, OverBudget, Spent, limits
from .config import MAX_CALL_BUDGET, Settings, load_settings
from .errors import FireBoardError
from .models import Device, Drive, Session, Snapshot
from .source import REPORTING, CloudSource, drivelog_needed
from .store import DAY_S, PollKind, StateUnavailable
from .tasks import stop_tasks

log = logging.getLogger(__name__)

DEVICES_S = 60.0
QUIET_S = 300.0
DRIVE_S = 120.0  # one Drive each time
SESSIONS_S = 600.0
PRUNE_S = DAY_S / 4
LOOK_S = 60.0  # the longest wait between two steps; reads.py takes track for stopped after 6 minutes without one
SHORTEST_S = 1.0  # and the shortest, so that nothing can make it spin
ROOM_S = 5.0  # until the budget is looked at again when a poll other than devices.json has no room
FILL_TRIES = 2  # charts fetched for one gap: a device that was offline may send what it stored a little later
STOP_S = 3.0
REPEAT_S = 3600.0
TOKEN_CODES = ("not_configured", "auth_failed")


class Listener(Protocol):
    """Who else wants to know. See the module docstring."""

    def snapshot(self, snapshot: Snapshot) -> None:
        """A new device list, with the Drive logs nested in it. An outage brings none, so the last one gets old.

        A nested log can be older than what ``drive`` was given before: go by ``observed_at``.
        """

    def drive(self, device: Device, drive: Drive | None) -> None:
        """A Drive's state from ``drivelog.json``. None: idle, or not connected."""

    def problem(self, what: str, error: FireBoardError | None) -> None:
        """``what`` is a kind of poll, ``limit`` (a 429), or ``state`` (the file). None: that problem is over."""


Polls = Mapping[tuple[str, str], datetime]  # when each (kind, device key) was last polled, by anyone


class _NotDue(Exception):
    """Another process has just made this poll."""


@dataclass(frozen=True)
class _Trouble:
    code: str
    since: float


@dataclass(frozen=True)
class _Next:
    """A poll other than devices.json, and how long until it is due."""

    wait: float
    what: PollKind
    poll: Callable[[], Awaitable[None]]


class Tracker:
    def __init__(
        self,
        source: CloudSource,
        listener: Listener | None = None,
        load: Callable[[], Settings] = load_settings,
    ) -> None:
        self.source = source
        self.listener = listener
        self._load = load
        self._budget = source.client.budget
        self._store = source.store
        # A smaller FIREBOARD_CALL_BUDGET spaces the polls further apart.
        room = self._budget.limits["poll"].polling
        full = limits(MAX_CALL_BUDGET)["poll"].polling
        assert room is not None and full is not None
        self._stretch = full / room
        self._last: Snapshot | None = None
        self._fetched: datetime | None = None  # the stored time of the last poll whose list was looked at
        self._quiet = False
        self._newest: dict[str, datetime] = {}  # each device's newest reading, as this process saw it
        self._back_at: float | None = None  # when a device came back, until the sessions were fetched after that
        self._gaps: dict[str, int] = {}  # devices whose history may have a gap: charts it may still cost
        self._told: dict[str, datetime] = {}  # the time of each Drive's newest state that was handed on
        self._pruned: float | None = None
        self._trouble: dict[str, _Trouble] = {}
        self._listener_failed = False

    async def run(self) -> None:
        while True:
            await asyncio.sleep(await self.step())

    async def step(self) -> float:
        """Make what is due, at most two polls. Returns the seconds to wait. Never raises an ``Exception``."""
        try:
            wait = await self._step()
        except StateUnavailable as e:
            self._wrong("state", e)
            wait = LOOK_S
        except Exception as e:
            name = type(e).__name__
            if (known := self._trouble.get("internal")) is None or known.code != name:
                log.exception("track: something unexpected failed; polling goes on")
            self._wrong("internal", FireBoardError(name, "something unexpected failed in track; see its log."))
            wait = LOOK_S
        else:
            self._over("state")
            self._over("internal")
        return min(max(wait, SHORTEST_S), LOOK_S)

    # --- one step -------------------------------------------------------------------------------

    async def _step(self) -> float:
        await self._look_for_token()
        polls = await asyncio.to_thread(self._store.last_polls)
        if polls.get(("devices", "")) != self._fetched:  # a tool's fetch, another track's, or this is the start
            stored = await asyncio.to_thread(self._store.snapshot)
            self._fetched = polls.get(("devices", ""))
            if stored is not None and (self._last is None or stored.fetched_at > self._last.fetched_at):
                self._saw(stored)
                self._over("devices")
        # What reads.py may take the stored list for: with trouble, a tool asks by itself and says what is wrong.
        await asyncio.to_thread(self._store.note_tracker, None if "devices" in self._trouble else self._every())

        devices = self._due(polls, "devices", self._every())
        if devices <= 0:
            wait = await self._make("devices", self._poll_devices())
            if wait is not None:
                return wait
            polls = await asyncio.to_thread(self._store.last_polls)
            self._fetched = polls.get(("devices", ""))
            devices = self._due(polls, "devices", self._every())
        if "devices" in self._trouble or self._last is None:
            return devices  # the others would only fail too

        await self._look_for_drives(self._last)
        waiting = await asyncio.to_thread(self._others, self._last, polls)
        first = next((n for n in waiting if n.wait <= 0), None)
        if first is None:
            return min([devices, *(n.wait for n in waiting)])
        state = await self._budget.state()
        if state.blocked_until is not None:
            return (state.blocked_until - self.source.client.now()).total_seconds()
        # The device list goes first: the last free call is left for its next poll.
        if state.left("poll") < 2:
            return min(devices, ROOM_S)
        wait = await self._make(first.what, first.poll())
        return 0 if wait is None else min(devices, wait)

    def _every(self) -> float:
        """Seconds between two polls of the device list."""
        # A 401 is not sent again at all (api.py). This is for a 403, which may be about something else.
        refused = (t := self._trouble.get("devices")) is not None and t.code == "auth_failed"
        return QUIET_S if self._quiet or refused else DEVICES_S * self._stretch

    def _due(self, polls: Polls, what: PollKind, every_s: float, device_key: str = "") -> float:
        """Seconds until then; 0 or less is now."""
        last = polls.get((what, device_key))
        return 0.0 if last is None else last.timestamp() + every_s - self._store.clock()

    async def _make(self, what: PollKind, poll: Awaitable[None]) -> float | None:
        """One poll. None when it was made, by this process or another, else how long to wait."""
        try:
            await poll
        except _NotDue:
            return None
        except StateUnavailable:
            raise
        except OverBudget as e:
            log.debug("track: %s waits %.0f seconds for the budget", what, e.wait_s)
            return e.wait_s
        except FireBoardError as e:
            blocked = isinstance(e, Blocked)
            self._wrong("limit" if blocked else what, e)
            await reads.note_error(self._store, e)
            return (e.until - self.source.client.now()).total_seconds() if isinstance(e, Blocked) else LOOK_S
        self._over("limit")
        self._over(what)
        return None

    def _claimed(self, claim: Callable[[], bool]) -> Spend:
        """Count the call, then claim the poll. Whoever claims it first makes it."""

        async def spend() -> Spent:
            spent = await self._budget.spend("poll")
            try:
                if not await asyncio.to_thread(claim):
                    raise _NotDue
            except BaseException:
                await spent.refund()  # nothing was sent
                raise
            return spent

        return spend

    # --- the device list ------------------------------------------------------------------------

    async def _poll_devices(self) -> None:
        claim = partial(self._store.claim_poll, "devices", self._every())
        self._saw(await self.source.snapshot("poll", spend=self._claimed(claim)))
        now = self._store.clock()
        # Only while a device reports: its times agree with this clock, so a clock that is years ahead cannot make
        # a week of readings look old. With nothing reporting there is nothing new to make room for.
        if not self._quiet and (self._pruned is None or abs(now - self._pruned) >= PRUNE_S):
            self._pruned = now
            try:
                await asyncio.to_thread(self._store.prune)
            except StateUnavailable:
                log.warning("track: old readings could not be removed; trying again in %.0f hours", PRUNE_S / 3600)

    def _saw(self, snapshot: Snapshot) -> None:
        before, self._last = self._last, snapshot
        was_quiet, self._quiet = self._quiet, True
        for device in snapshot.devices:
            self._note_told(device, device.drive)
            times = [c.reading.observed_at for c in device.channels if c.reading is not None]
            known = self._newest.get(device.key)
            newest = max(times, default=known)
            if newest is None:
                continue
            self._newest[device.key] = newest
            # As of the fetch and not of now, so that an outage does not look like a quiet device.
            if snapshot.fetched_at - newest > REPORTING:
                continue
            self._quiet = False
            if known is None or newest - known > REPORTING:
                self._back_at = self._store.clock()
                self._gaps[device.key] = FILL_TRIES
        if before is None or was_quiet != self._quiet:
            state = "no device is reporting" if self._quiet else "at least one device is reporting"
            log.info(
                "track: of %d in the account, %s; polling every %.0f seconds",
                len(snapshot.devices),
                state,
                self._every(),
            )
        if snapshot.problems != (() if before is None else before.problems):
            for problem in snapshot.problems[:5]:  # these hold nothing from FireBoard
                log.warning("track: FireBoard's answer: %s", problem)
        self._tell(lambda to: to.snapshot(snapshot))

    # --- the other polls ------------------------------------------------------------------------

    def _others(self, last: Snapshot, polls: Polls) -> list[_Next]:
        """In the order they are made when several are due. Blocks."""
        found = (self._next_sessions(polls), self._next_chart(last, polls), self._next_drive(last, polls))
        return [n for n in found if n is not None]

    def _next_sessions(self, polls: Polls) -> _Next:
        every = SESSIONS_S
        last = polls.get(("sessions", ""))
        if self._back_at is not None:
            self._back_at = min(self._back_at, self._store.clock())  # the clock was set back
            if last is not None and last.timestamp() >= self._back_at:
                self._back_at = None
            else:
                every = reads.SESSIONS_RETRY_S

        async def poll() -> None:
            claim = partial(self._store.claim_poll, "sessions", every)
            await self.source.sessions("poll", spend=self._claimed(claim))

        return _Next(self._due(polls, "sessions", every), "sessions", poll)

    def _next_chart(self, last: Snapshot, polls: Polls) -> _Next | None:
        """The live chart of the first device that came back and has a gap which that chart can fill."""
        found = self._store.sessions() if self._gaps and self._back_at is None else None
        if found is None:
            return None
        for device in last.devices:
            if device.key not in self._gaps:
                continue
            live = _live_session(found[0], device)
            if live is not None:
                have = self._store.history(device.key, live.started)
                if reads._holes(have, live.started.timestamp(), self._store.clock()):
                    wait = self._due(polls, "chart", reads.CHART_AGAIN_S, device.key)
                    return _Next(wait, "chart", partial(self._poll_chart, last, device, live))
            del self._gaps[device.key]
        self._gaps.clear()  # what is left has gone from the account
        return None

    async def _poll_chart(self, last: Snapshot, device: Device, live: Session) -> None:
        claim = partial(self._store.claim_poll, "chart", reads.CHART_AGAIN_S, device.key)
        # ASSUMPTION F-CHART-LIVE: it holds the session up to a few minutes ago.
        series = await self.source.chart(live.id, "poll", spend=self._claimed(claim))
        await asyncio.to_thread(reads._save_chart, self._store, last.devices, series, device.key)
        log.info("track: filled a gap in the history from the live chart")
        self._gaps[device.key] -= 1
        if self._gaps[device.key] <= 0:
            del self._gaps[device.key]

    def _next_drive(self, last: Snapshot, polls: Polls) -> _Next | None:
        """The Drive whose log was read the longest ago, of those that need it."""
        if self.source.client.now() - last.fetched_at > REPORTING:
            return None
        # ASSUMPTION F-DRIVE-NESTED: then this list is empty. Judged as of the fetch: the log was as old as that
        # when FireBoard sent it, however long ago the last poll was.
        drives = [d for d in last.devices if drivelog_needed(d, last.fetched_at)]
        if not drives:
            return None
        every = DRIVE_S * self._stretch
        waits = [self._due(polls, "drivelog", every, d.key) if ("drivelog", d.key) in polls else None for d in drives]
        device = min(zip(waits, drives, strict=True), key=lambda pair: float("-inf") if pair[0] is None else pair[0])[1]
        # One turn for all of them, and a tool that read any of these logs took it.
        wait = max(w for w in (self._due(polls, "drivelog", every), *waits) if w is not None)
        return _Next(wait, "drivelog", partial(self._poll_drive, device))

    async def _poll_drive(self, device: Device) -> None:
        def claim() -> bool:
            if not self._store.claim_poll("drivelog", DRIVE_S * self._stretch):
                return False
            self._store.note_poll("drivelog", device.key)  # a Drive whose log fails loses its turn as well
            return True

        self._tell_drive(device, await self.source.drive(device, "poll", force=True, spend=self._claimed(claim)))

    async def _look_for_drives(self, last: Snapshot) -> None:
        """Hand on what someone else read from a Drive's log since: a tool that changed its target, say."""
        if self.listener is None:
            return
        for device in last.devices:
            drive = await asyncio.to_thread(self._store.latest_drive, device.key)
            if drive is None or drive.observed_at is None:
                continue
            if drive.observed_at > self._told.get(device.key, last.fetched_at - REPORTING):
                self._tell_drive(device, drive)

    def _tell_drive(self, device: Device, drive: Drive | None) -> None:
        self._note_told(device, drive)
        self._tell(lambda to: to.drive(device, drive))

    def _note_told(self, device: Device, drive: Drive | None) -> None:
        if drive is not None and drive.observed_at is not None:
            self._told[device.key] = max(drive.observed_at, self._told.get(device.key, drive.observed_at))

    # --- the token ------------------------------------------------------------------------------

    async def _look_for_token(self) -> None:
        """While there is none that works, take up a new one from ``login`` without a restart."""
        trouble = self._trouble.get("devices")
        if trouble is None or trouble.code not in TOKEN_CODES:
            return
        client = self.source.client
        fresh = await asyncio.to_thread(self._load)
        if (fresh.token, fresh.api_url) != (client.settings.token, client.settings.api_url):
            client.settings = replace(client.settings, token=fresh.token, api_url=fresh.api_url)
            self._trouble["devices"] = _Trouble("token_changed", trouble.since)
            log.info("track: the token changed; trying it")

    # --- trouble --------------------------------------------------------------------------------

    def _wrong(self, what: str, error: FireBoardError) -> None:
        known = self._trouble.get(what)
        if known is not None and known.code == error.code:
            return
        self._trouble[what] = _Trouble(error.code, self._store.clock() if known is None else known.since)
        hint = " track waits, and takes up a new login by itself." if error.code in TOKEN_CODES else ""
        log.warning("track: %s: %s%s", what, error, hint)
        self._tell(lambda to: to.problem(what, error))

    def _over(self, what: str) -> None:
        trouble = self._trouble.pop(what, None)
        if trouble is not None:
            minutes = max(0.0, self._store.clock() - trouble.since) / 60
            log.info("track: %s: working again after %.0f minutes", what, minutes)
            self._tell(lambda to: to.problem(what, None))

    def _tell(self, call: Callable[[Listener], None]) -> None:
        if self.listener is None:
            return
        try:
            call(self.listener)
            self._listener_failed = False
        except Exception:
            if not self._listener_failed:
                log.exception("track: a listener failed; polling goes on")
            self._listener_failed = True


def _live_session(found: tuple[Session, ...], device: Device) -> Session | None:
    refs = {device.uuid.lower(), str(device.numeric_id)}
    mine = [s for s in found if s.ended is None and any(ref.lower() in refs for ref in s.device_refs)]
    return max(mine, key=lambda s: s.started, default=None)


# --- the process ----------------------------------------------------------------------------------


class _Repeats(logging.Filter):
    """Drops a line that was already logged in the last hour, for the modules that log each failed call."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        if logging.getLogger(record.name).isEnabledFor(logging.DEBUG):
            return True
        now = time.monotonic()
        self._seen = {line: at for line, at in self._seen.items() if now - at < REPEAT_S}
        line = f"{record.name}: {record.getMessage()}"
        new = line not in self._seen
        self._seen[line] = now
        return new


@contextmanager
def _without_repeats() -> Iterator[None]:
    repeats = _Repeats()
    loggers = [module.log for module in (api, budget, source, store)]
    for logger in loggers:
        logger.addFilter(repeats)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(repeats)


@contextmanager
def _stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    loop = asyncio.get_running_loop()
    undo: list[Callable[[], object]] = []
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            try:
                loop.add_signal_handler(number, stop.set)
                undo.append(partial(loop.remove_signal_handler, number))
            except NotImplementedError:  # Windows, whose event loop wakes up for a plain handler
                before = signal.signal(number, lambda *_: loop.call_soon_threadsafe(stop.set))
                undo.append(partial(signal.signal, number, before))
        except (ValueError, RuntimeError):  # not the main thread: whoever runs it there stops it
            log.debug("track: no handler for %s", name)
    try:
        yield
    finally:
        for put_back in undo:
            put_back()


async def run(settings: Settings, stop: asyncio.Event | None = None) -> None:
    """Poll until ``stop``, or a signal. Then return within ``STOP_S`` seconds, whatever was going on."""
    for problem in settings.problems:
        log.warning("config: %s", problem)
    stop = stop or asyncio.Event()
    cloud = CloudSource(api.connect(settings))
    publisher = ha.HomeAssistant(settings, cloud.store) if settings.mqtt_url is not None else None
    merge = ble_merge.Merge(settings, cloud.store) if settings.ble_merge and settings.mqtt_url is not None else None
    tracker = Tracker(cloud, publisher)
    with _without_repeats(), _stop_on_signals(stop):
        log.info("track: started, with a budget of %d calls in 5 minutes", settings.call_budget)
        polling = asyncio.create_task(tracker.run(), name="polling")
        stopping = asyncio.create_task(stop.wait(), name="waiting to stop")
        publishing = () if publisher is None else publisher.start()
        merging = () if merge is None else merge.start()
        try:
            await asyncio.wait({polling, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if polling.done():
                polling.result()
        finally:
            log.info("track: stopping")
            await stop_tasks((polling, stopping, *publishing, *merging), STOP_S, "polling")
