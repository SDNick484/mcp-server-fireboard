"""The one SQLite file, ``state.db``, that holds everything the server remembers.

``track`` and ``serve`` share it, sometimes from two containers, so SQLite is also the lock between them:
rollback journal and never WAL, ``BEGIN IMMEDIATE`` for every change, and a 2 second wait for the lock.

A ``Store`` holds no open connection, only the path: each call opens the file, does one transaction, and
closes it. That makes it safe to use from any thread and process, and a file that was replaced or repaired is
picked up by the next call. The methods block, so async code calls them in a thread::

    await asyncio.to_thread(store.save_snapshot, snapshot)

Every table is created here, in ``MIGRATIONS``. ``budget.py`` reads and writes ``calls``, and the block in
``meta``, itself. Anything that goes wrong with the file is a ``StateUnavailable``.
"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from .errors import FireBoardError
from .models import Cook, Device, Drive, KeptAlert, Points, Reading, Series, Session, SessionNotes, Snapshot

log = logging.getLogger(__name__)

FILE_NAME = "state.db"
BUSY_TIMEOUT_S = 2.0

DAY_S = 86400.0
KEEP_HISTORY_S = 7 * DAY_S  # readings, the Drive's history, and targets whose end nobody asked about
KEEP_COOKS = 200
KEEP_DRIVE_EVENTS = 500
DRIVE_LOCK_S = 150.0  # a target change takes about 45 seconds, and two minutes at the worst
_BATCH = 5000  # rows written in one transaction, so a long backfill never holds the lock for 2 seconds

# Times are Unix seconds and temperatures are degrees F, unless a column says otherwise. ``data`` columns hold a
# model as JSON, so a field added to a model needs no new column.
# One tuple of statements for each schema version. Add a tuple; never change one that was released.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        # budget.py: one row for each call. A row with a reservation has not been spent yet.
        "CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, at REAL NOT NULL,"
        " reservation TEXT, in_block INTEGER NOT NULL DEFAULT 0)",
        # Single values: the block (budget.py), the time of each kind of poll, the tracker's last sign of life, and
        # the latest Bluetooth readings.
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID",
        # The latest answer of each list FireBoard gives: 'devices' and 'sessions'.
        "CREATE TABLE snapshot (name TEXT PRIMARY KEY, at REAL NOT NULL, data TEXT NOT NULL)",
        "CREATE TABLE readings (device_key TEXT NOT NULL, channel INTEGER NOT NULL, at REAL NOT NULL,"
        " value_f REAL NOT NULL, source TEXT NOT NULL, PRIMARY KEY (device_key, channel, at)) WITHOUT ROWID",
        "CREATE TABLE drive (device_key TEXT NOT NULL, at REAL NOT NULL, data TEXT NOT NULL,"
        " PRIMARY KEY (device_key, at)) WITHOUT ROWID",
        # cook_started is null while a target waits for its cook. ended is set once that cook is over.
        "CREATE TABLE targets (device_key TEXT NOT NULL, channel INTEGER NOT NULL, value REAL NOT NULL,"
        " unit TEXT NOT NULL, food TEXT, set_at REAL NOT NULL, cook_started REAL, ended REAL,"
        " PRIMARY KEY (device_key, channel))",
        "CREATE TABLE cooks (device_key TEXT NOT NULL, started REAL NOT NULL, ended REAL, title TEXT NOT NULL,"
        " data TEXT NOT NULL, PRIMARY KEY (device_key, started))",
        "CREATE TABLE discovery (topic TEXT PRIMARY KEY, device_key TEXT, channel INTEGER, prefix TEXT NOT NULL,"
        " published REAL NOT NULL)",
        # At most one row: the target change that is running.
        "CREATE TABLE drive_lock (id INTEGER PRIMARY KEY CHECK (id = 1), owner TEXT NOT NULL,"
        " device_key TEXT NOT NULL, acquired REAL NOT NULL)",
        # event is 'off' (off was asked for; a null device_key means it is not known yet) or 'change' (how far a
        # target change got, one row for each step). The ids only grow, so they give the order when the clock moves.
        "CREATE TABLE drive_events (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, event TEXT NOT NULL,"
        " device_key TEXT, data TEXT)",
    ),
)

PollKind = Literal["devices", "drivelog", "sessions", "chart"]
# The mode of a Drive entry that came from a chart: only its time and output are known, so it is history and
# never the Drive's state.
CHART_MODE = "chart"


class StateUnavailable(FireBoardError):
    """state.db cannot be read or written: locked for over 2 seconds, damaged, or the disk is full."""

    def __init__(self, reason: str = "it could not be read or written") -> None:
        super().__init__("state_unavailable", f"{FILE_NAME} in the config directory could not be used: {reason}.")


class SupersededByOff(Exception):
    """Off was asked for after this target change began, so it must send nothing more."""


class DriveLockLost(Exception):
    """This target change ran past the lock's 150 seconds, so another one may be running."""


@dataclass(frozen=True)
class Target:
    """A probe target kept here and not on FireBoard."""

    device_key: str
    channel: int
    value: float
    unit: Literal["F", "C"]
    food: str | None
    set_at: datetime
    cook_started: datetime | None = None  # None: it waits for a cook to begin
    ended: datetime | None = None  # when its cook was found to be over


@dataclass(frozen=True)
class FinishedCook:
    cook: Cook
    series: tuple[Series, ...]  # thinned
    statistics: Mapping[str, Any]  # what was worked out from the whole chart before it was thinned
    alerts: tuple[KeptAlert, ...] = ()  # none in a cook that an earlier version kept
    # One for each session, None where it has not been fetched; empty before any was, as an earlier version left it.
    notes: tuple[SessionNotes | None, ...] = ()


@dataclass(frozen=True)
class DiscoveryTopic:
    topic: str
    device_key: str | None  # None: the tracker's own entities
    channel: int | None
    prefix: str  # the topic prefix its config points to


@dataclass(frozen=True)
class DriveLock:
    owner: str
    device_key: str
    mark: int  # the last Drive event before the change began


@dataclass(frozen=True)
class DriveChange:
    """How far a target change got. A new one is recorded for each step."""

    device_key: str
    cooker: str
    target: float
    unit: Literal["F", "C"]
    step: str
    outcome: str | None = None  # None while it runs
    at: datetime | None = None  # filled in when it is recorded
    code: str | None = None  # why it stopped, when it did
    channel_sent: bool = False  # a control channel command left, or may have


_SNAPSHOT = TypeAdapter(Snapshot)
_SESSIONS = TypeAdapter(tuple[Session, ...])
_DRIVE = TypeAdapter(Drive)
_COOK = TypeAdapter(FinishedCook)
_CHANGE = TypeAdapter(DriveChange)
_BLUETOOTH = TypeAdapter(dict[str, dict[int, Reading]])


def _json(adapter: TypeAdapter[Any], value: Any) -> str:
    return adapter.dump_json(value).decode()


def _load[T](adapter: TypeAdapter[T], text: str, what: str) -> T | None:
    """The stored model, or None when another version wrote something this one cannot read."""
    try:
        return adapter.validate_json(text)
    except ValidationError:
        log.warning("state: a stored %s could not be read, so it was ignored", what)
        return None


def _seconds(when: datetime) -> float:
    if when.tzinfo is None:
        raise ValueError("times are aware UTC datetimes")
    return when.timestamp()


def utc(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _optional_utc(seconds: float | None) -> datetime | None:
    return None if seconds is None else utc(seconds)


def _fahrenheit(reading: Reading) -> float:
    return reading.value if reading.unit == "F" else reading.value * 9 / 5 + 32


def read_meta(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def write_meta(db: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def read_number(db: sqlite3.Connection, key: str) -> float | None:
    text = read_meta(db, key)
    try:
        return None if text is None else float(text)
    except ValueError:
        raise StateUnavailable("it is damaged") from None


def write_number(db: sqlite3.Connection, key: str, value: float) -> None:
    write_meta(db, key, repr(float(value)))


def _reason(error: Exception) -> str:
    """What went wrong, in words. The error's own text can hold a path, so it is only logged."""
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return "another process kept it locked"
    if "full" in text:
        return "the disk is full"
    if "malformed" in text or "not a database" in text:
        return "it is damaged"
    return "it could not be read or written"


# Closing any descriptor of a file drops this process's POSIX locks on it, SQLite's included. So the file is
# created, and closed, only while no other thread of this process can be opening it.
_creating = threading.Lock()


class Store:
    def __init__(
        self, path: Path, clock: Callable[[], float] = time.time, busy_timeout: float = BUSY_TIMEOUT_S
    ) -> None:
        self.path = path
        self.clock = clock
        self.busy_timeout = busy_timeout

    # --- the file -----------------------------------------------------------------------------

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """One transaction that holds the file's lock. An exception undoes all of it."""
        with self._transaction("BEGIN IMMEDIATE") as db:
            yield db

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """One consistent view. Use ``write`` for anything that changes the file."""
        with self._transaction("BEGIN") as db:
            yield db

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self._open()) as db:
                db.execute(begin)
                try:
                    yield db
                    db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
        except (sqlite3.Error, OSError) as e:
            log.warning("state: %s: %s", type(e).__name__, e)
            raise StateUnavailable(_reason(e)) from e

    def _open(self) -> sqlite3.Connection:
        self._ensure_file()
        db = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        try:
            if self._version(db) != len(MIGRATIONS):
                self._migrate(db)
        except BaseException:
            db.close()
            raise
        return db

    def _ensure_file(self) -> None:
        with _creating:
            try:
                mode = self.path.stat().st_mode
            except FileNotFoundError:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with suppress(FileExistsError):  # another process was first
                    os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
                return
            if os.name == "posix" and mode & 0o077:
                try:
                    self.path.chmod(0o600)
                except OSError:
                    log.warning("state: %s is readable by other users and its mode could not be changed", FILE_NAME)

    @staticmethod
    def _version(db: sqlite3.Connection) -> int:
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version > len(MIGRATIONS):
            raise StateUnavailable("a newer version of this server wrote it")
        return version

    def _migrate(self, db: sqlite3.Connection) -> None:
        db.execute("BEGIN IMMEDIATE")
        try:
            # Read again: another process may have done it while this one waited for the lock.
            for statements in MIGRATIONS[self._version(db) :]:
                for statement in statements:
                    db.execute(statement)
            db.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    # --- single values ------------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self.read() as db:
            return read_meta(db, key)

    def set_meta(self, key: str, value: str | None) -> None:
        """None removes the key."""
        with self.write() as db:
            write_meta(db, key, value)

    def note_tracker(self, every_s: float | None = None) -> None:
        """``track`` says it is running, and how often it fetches the device list now."""
        with self.write() as db:
            write_number(db, "tracker.seen", self.clock())
            write_meta(db, "tracker.every", None if every_s is None else repr(float(every_s)))

    def tracker_seen(self) -> datetime | None:
        with self.read() as db:
            return _optional_utc(read_number(db, "tracker.seen"))

    def tracker_every(self) -> float | None:
        """Seconds between ``track``'s fetches of the device list, as it last said."""
        with self.read() as db:
            return read_number(db, "tracker.every")

    # --- Bluetooth ----------------------------------------------------------------------------

    def save_bluetooth(self, readings: Mapping[str, Mapping[int, Reading]]) -> None:
        """The latest reading over Bluetooth of each device's channels, in place of what was there.

        It is one value, apart from the snapshot and the history, so that nothing that polls, counts calls, works out
        a cook, or controls the Drive can take one for FireBoard's word.
        """
        self.set_meta("bluetooth", _json(_BLUETOOTH, readings))

    def bluetooth(self) -> dict[str, dict[int, Reading]]:
        """By device key and channel. Judge each by its age: nothing removes one that got old."""
        text = self.get_meta("bluetooth")
        return {} if text is None else _load(_BLUETOOTH, text, "Bluetooth reading") or {}

    # --- when each kind of poll was last made ---------------------------------------------------

    def note_poll(self, kind: PollKind, device_key: str = "") -> None:
        """Record that ``kind`` was just fetched, by anyone. ``device_key`` is for a Drive log."""
        with self.write() as db:
            write_number(db, _poll_key(kind, device_key), self.clock())

    def last_poll(self, kind: PollKind, device_key: str = "") -> datetime | None:
        """None when never, and also when the time is in the future, because the clock was set back."""
        with self.read() as db:
            last = read_number(db, _poll_key(kind, device_key))
        return None if last is None or last > self.clock() else utc(last)

    def last_polls(self) -> dict[tuple[str, str], datetime]:
        """``last_poll`` of every (kind, device key) that has one, in one look."""
        now = self.clock()
        with self.read() as db:
            keys = [key for (key,) in db.execute("SELECT key FROM meta WHERE key LIKE 'poll.%'")]
            found = {key: read_number(db, key) for key in keys}
        polls = {}
        for key, at in found.items():
            _, kind, device_key = f"{key}.".split(".")[:3]
            if at is not None and at <= now:
                polls[kind, device_key] = utc(at)
        return polls

    def claim_poll(self, kind: PollKind, every_s: float, device_key: str = "") -> bool:
        """True when the poll is due, and then it is recorded as made now, so a second tracker finds it done."""
        with self.write() as db:
            now = self.clock()
            last = read_number(db, _poll_key(kind, device_key))
            if last is not None and last <= now < last + every_s:
                return False
            write_number(db, _poll_key(kind, device_key), now)
            return True

    # --- the latest answers ---------------------------------------------------------------------

    def _save_latest(self, db: sqlite3.Connection, name: str, at: datetime, data: str) -> None:
        # The slower of two fetches does not replace the newer one, unless the newer one's time cannot be true.
        db.execute(
            "INSERT INTO snapshot (name, at, data) VALUES (:name, :at, :data) ON CONFLICT (name) DO UPDATE"
            " SET at = excluded.at, data = excluded.data WHERE excluded.at >= snapshot.at OR snapshot.at > :now",
            {"name": name, "at": _seconds(at), "data": data, "now": self.clock()},
        )

    def _latest(self, name: str) -> tuple[datetime, str] | None:
        with self.read() as db:
            row = db.execute("SELECT at, data FROM snapshot WHERE name = ?", (name,)).fetchone()
        return None if row is None else (utc(row[0]), row[1])

    def save_snapshot(self, snapshot: Snapshot) -> None:
        """Keep the latest snapshot, and add its readings and Drives to the history."""
        with self.write() as db:
            self._save_latest(db, "devices", snapshot.fetched_at, _json(_SNAPSHOT, snapshot))
            for device in snapshot.devices:
                _add_readings(db, _device_rows(device))
                if device.drive is not None:
                    _add_drive(db, device.key, [device.drive])

    def snapshot(self) -> Snapshot | None:
        found = self._latest("devices")
        return None if found is None else _load(_SNAPSHOT, found[1], "snapshot")

    def save_sessions(self, sessions: tuple[Session, ...], fetched_at: datetime) -> None:
        with self.write() as db:
            self._save_latest(db, "sessions", fetched_at, _json(_SESSIONS, sessions))

    def sessions(self) -> tuple[tuple[Session, ...], datetime] | None:
        """The last list of sessions, and when it was fetched."""
        found = self._latest("sessions")
        sessions = None if found is None else _load(_SESSIONS, found[1], "list of sessions")
        return None if found is None or sessions is None else (sessions, found[0])

    # --- history --------------------------------------------------------------------------------

    def add_readings(self, device_key: str, channel: int, points: Points, source: str) -> None:
        """Add points in degrees F, from a chart for example. A point already there is left alone."""
        for some in batched(points, _BATCH):
            with self.write() as db:
                _add_readings(db, ((device_key, channel, at, value, source) for at, value in some))

    def history(
        self, device_key: str, since: datetime, until: datetime | None = None
    ) -> dict[int, list[tuple[float, float]]]:
        """Each channel's points in degrees F, oldest first."""
        end = float("inf") if until is None else _seconds(until)
        found: dict[int, list[tuple[float, float]]] = {}
        with self.read() as db:
            for channel, at, value in db.execute(
                "SELECT channel, at, value_f FROM readings WHERE device_key = ? AND at >= ? AND at <= ?"
                " ORDER BY channel, at",
                (device_key, _seconds(since), end),
            ):
                found.setdefault(channel, []).append((at, value))
        return found

    def newest_reading(self, device_key: str) -> datetime | None:
        """When the device's newest stored reading was taken."""
        with self.read() as db:
            row = db.execute("SELECT MAX(at) FROM readings WHERE device_key = ?", (device_key,)).fetchone()
        return _optional_utc(row[0])

    def add_drive(self, device_key: str, drives: Iterable[Drive]) -> None:
        """Add to the Drive's history. One with no time is left out, as is one for a time already there."""
        for some in batched(drives, _BATCH):
            with self.write() as db:
                _add_drive(db, device_key, some)

    def drive_history(self, device_key: str, since: datetime, until: datetime | None = None) -> tuple[Drive, ...]:
        """Oldest first."""
        end = float("inf") if until is None else _seconds(until)
        with self.read() as db:
            rows = db.execute(
                "SELECT data FROM drive WHERE device_key = ? AND at >= ? AND at <= ? ORDER BY at",
                (device_key, _seconds(since), end),
            ).fetchall()
        return tuple(d for (data,) in rows if (d := _load(_DRIVE, data, "Drive reading")) is not None)

    def latest_drive(self, device_key: str) -> Drive | None:
        with self.read() as db:
            row = db.execute(
                "SELECT data FROM drive WHERE device_key = ? AND json_extract(data, '$.mode') != ?"
                " ORDER BY at DESC LIMIT 1",
                (device_key, CHART_MODE),
            ).fetchone()
        return None if row is None else _load(_DRIVE, row[0], "Drive reading")

    # --- probe targets --------------------------------------------------------------------------

    def save_target(self, target: Target) -> None:
        """Set a probe's target, replacing the one it had."""
        with self.write() as db:
            db.execute(
                "INSERT OR REPLACE INTO targets (device_key, channel, value, unit, food, set_at, cook_started, ended)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    target.device_key,
                    target.channel,
                    target.value,
                    target.unit,
                    target.food,
                    _seconds(target.set_at),
                    None if target.cook_started is None else _seconds(target.cook_started),
                    None if target.ended is None else _seconds(target.ended),
                ),
            )

    def targets(self, device_key: str) -> tuple[Target, ...]:
        """The targets in force, by channel: waiting for a cook, or part of one."""
        with self.read() as db:
            return _targets(db, device_key, ended=False)

    def clear_target(self, device_key: str, channel: int) -> bool:
        """False when that probe had no target."""
        with self.write() as db:
            return bool(
                db.execute(
                    "DELETE FROM targets WHERE device_key = ? AND channel = ? AND ended IS NULL", (device_key, channel)
                ).rowcount
            )

    def bind_targets(self, device_key: str, cook_started: datetime) -> None:
        """A cook began: the waiting targets are now part of it."""
        with self.write() as db:
            db.execute(
                "UPDATE targets SET cook_started = ? WHERE device_key = ? AND cook_started IS NULL AND ended IS NULL",
                (_seconds(cook_started), device_key),
            )

    def end_target(self, target: Target) -> None:
        """Its cook is over, or none came. A target set since ``target`` was read is left alone."""
        with self.write() as db:
            db.execute(
                "UPDATE targets SET ended = ? WHERE device_key = ? AND channel = ? AND set_at = ? AND ended IS NULL",
                (self.clock(), target.device_key, target.channel, _seconds(target.set_at)),
            )

    def take_ended_targets(self, device_key: str) -> tuple[Target, ...]:
        """The targets that ended since this was last asked, so that a tool can say so once."""
        with self.write() as db:
            ended = _targets(db, device_key, ended=True)
            db.execute("DELETE FROM targets WHERE device_key = ? AND ended IS NOT NULL", (device_key,))
            return ended

    # --- finished cooks ---------------------------------------------------------------------------

    def save_cook(
        self,
        cook: Cook,
        series: tuple[Series, ...],
        statistics: Mapping[str, Any] | None = None,
        alerts: tuple[KeptAlert, ...] = (),
    ) -> None:
        """Keep a finished cook with its thinned chart. ``statistics`` is any JSON object."""
        finished = FinishedCook(cook, series, statistics or {}, alerts)
        with self.write() as db:
            db.execute(
                "INSERT OR REPLACE INTO cooks (device_key, started, ended, title, data) VALUES (?, ?, ?, ?, ?)",
                (
                    cook.device_key,
                    _seconds(cook.started),
                    None if cook.ended is None else _seconds(cook.ended),
                    cook.title,
                    _json(_COOK, finished),
                ),
            )

    def save_notes(self, device_key: str, started: datetime, notes: tuple[SessionNotes | None, ...]) -> None:
        """Put these notes with a kept cook. Without one, nothing happens."""
        where = (device_key, _seconds(started))
        with self.write() as db:
            row = db.execute("SELECT data FROM cooks WHERE device_key = ? AND started = ?", where).fetchone()
            found = None if row is None else _load(_COOK, row[0], "cook")
            if found is not None:
                data = _json(_COOK, replace(found, notes=notes))
                db.execute("UPDATE cooks SET data = ? WHERE device_key = ? AND started = ?", (data, *where))

    def cook(self, device_key: str, started: datetime) -> FinishedCook | None:
        with self.read() as db:
            row = db.execute(
                "SELECT data FROM cooks WHERE device_key = ? AND started = ?", (device_key, _seconds(started))
            ).fetchone()
        return None if row is None else _load(_COOK, row[0], "cook")

    def cooks(self, limit: int = KEEP_COOKS) -> tuple[FinishedCook, ...]:
        """Newest first."""
        with self.read() as db:
            rows = db.execute("SELECT data FROM cooks ORDER BY started DESC LIMIT ?", (limit,)).fetchall()
        return tuple(c for (data,) in rows if (c := _load(_COOK, data, "cook")) is not None)

    # --- published discovery configs --------------------------------------------------------------

    def save_discovery(self, topics: Iterable[DiscoveryTopic]) -> None:
        with self.write() as db:
            db.executemany(
                "INSERT OR REPLACE INTO discovery (topic, device_key, channel, prefix, published)"
                " VALUES (?, ?, ?, ?, ?)",
                [(t.topic, t.device_key, t.channel, t.prefix, self.clock()) for t in topics],
            )

    def discovery(self) -> tuple[DiscoveryTopic, ...]:
        with self.read() as db:
            rows = db.execute("SELECT topic, device_key, channel, prefix FROM discovery ORDER BY topic").fetchall()
        return tuple(DiscoveryTopic(*row) for row in rows)

    def forget_discovery(self, topics: Iterable[str]) -> None:
        with self.write() as db:
            db.executemany("DELETE FROM discovery WHERE topic = ?", [(t,) for t in topics])

    # --- the Drive: one target change at a time, and off above everything ---------------------------

    def drive_mark(self, began: datetime) -> int:
        """The last Drive event before a target change that began then, so that no later off is missed.

        An off recorded while this waited for the file is after the mark. The order is what counts from here on.
        """
        with self.read() as db:
            first = db.execute(
                "SELECT MIN(id) FROM drive_events WHERE event = 'off' AND at BETWEEN ? AND ?",
                (_seconds(began), self.clock()),
            ).fetchone()[0]
            return _last_event(db) if first is None else int(first) - 1

    def take_drive_lock(self, device_key: str, mark: int | None = None) -> DriveLock | None:
        """The lock for one target change, or None while another holds it. It expires after 150 seconds.

        ``mark`` is the ``drive_mark`` of when the change began. Without it, the change begins now.
        """
        with self.write() as db:
            now = self.clock()
            row = db.execute("SELECT acquired FROM drive_lock").fetchone()
            if row is not None and row[0] > now:  # the clock was set back
                db.execute("UPDATE drive_lock SET acquired = ?", (now,))
                return None
            if row is not None and now < row[0] + DRIVE_LOCK_S:
                return None
            began = _last_event(db) if mark is None else mark
            lock = DriveLock(owner=secrets.token_hex(8), device_key=device_key, mark=began)
            db.execute(
                "INSERT OR REPLACE INTO drive_lock (id, owner, device_key, acquired) VALUES (1, ?, ?, ?)",
                (lock.owner, device_key, now),
            )
            return lock

    def release_drive_lock(self, lock: DriveLock) -> None:
        """Does nothing if it expired and another change has it now."""
        with self.write() as db:
            db.execute("DELETE FROM drive_lock WHERE owner = ?", (lock.owner,))

    def drive_guard(self, lock: DriveLock) -> Callable[[sqlite3.Connection], None]:
        """The check to pass to ``Reservation.spend`` before each write of a target change.

        It runs in the transaction that spends the call, so an off recorded before that is always seen. Raises
        ``SupersededByOff`` or ``DriveLockLost``, and then nothing is spent.
        """

        def check(db: sqlite3.Connection) -> None:
            if _off_since(db, lock):
                raise SupersededByOff
            row = db.execute("SELECT acquired FROM drive_lock WHERE owner = ?", (lock.owner,)).fetchone()
            if row is None or self.clock() >= row[0] + DRIVE_LOCK_S:
                raise DriveLockLost

        return check

    def record_off(self, device_key: str | None = None) -> None:
        """Off was asked for. Call it before sending. None means any device: it is not known yet which."""
        with self.write() as db:
            db.execute(
                "INSERT INTO drive_events (at, event, device_key) VALUES (?, 'off', ?)", (self.clock(), device_key)
            )

    def off_since(self, lock: DriveLock) -> bool:
        """Whether off was asked for since the change that holds ``lock`` began."""
        with self.read() as db:
            return _off_since(db, lock)

    def last_off(self) -> tuple[datetime, str | None] | None:
        """When off was last asked for, and for which device."""
        with self.read() as db:
            row = db.execute(
                "SELECT at, device_key FROM drive_events WHERE event = 'off' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return None if row is None else (utc(row[0]), row[1])

    def record_change(self, change: DriveChange) -> None:
        with self.write() as db:
            db.execute(
                "INSERT INTO drive_events (at, event, device_key, data) VALUES (?, 'change', ?, ?)",
                (self.clock(), change.device_key, _json(_CHANGE, change)),
            )

    def last_change(self) -> DriveChange | None:
        """The last step of the last target change."""
        with self.read() as db:
            row = db.execute(
                "SELECT at, data FROM drive_events WHERE event = 'change' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        change = None if row is None else _load(_CHANGE, row[1], "target change")
        return None if change is None else replace(change, at=utc(row[0]))

    # --- cleaning up --------------------------------------------------------------------------------

    def prune(self) -> None:
        """Remove what is past its age or count. The newest off and the newest change always stay."""
        with self.write() as db:
            old = self.clock() - KEEP_HISTORY_S
            db.execute("DELETE FROM readings WHERE at < ?", (old,))
            db.execute("DELETE FROM drive WHERE at < ?", (old,))
            db.execute("DELETE FROM targets WHERE ended < ?", (old,))
            db.execute(
                "DELETE FROM cooks WHERE (device_key, started) NOT IN"
                " (SELECT device_key, started FROM cooks ORDER BY started DESC LIMIT ?)",
                (KEEP_COOKS,),
            )
            db.execute(
                "DELETE FROM drive_events WHERE id NOT IN (SELECT id FROM drive_events ORDER BY id DESC LIMIT ?)"
                " AND id NOT IN (SELECT MAX(id) FROM drive_events GROUP BY event)",
                (KEEP_DRIVE_EVENTS,),
            )


def _poll_key(kind: PollKind, device_key: str) -> str:
    return f"poll.{kind}.{device_key}" if device_key else f"poll.{kind}"


def _device_rows(device: Device) -> Iterator[tuple[str, int, float, float, str]]:
    for channel in device.channels:
        reading = channel.reading
        if reading is not None:
            at = _seconds(reading.observed_at)
            yield device.key, channel.number, at, _fahrenheit(reading), reading.source


def _add_readings(db: sqlite3.Connection, rows: Iterable[tuple[str, int, float, float, str]]) -> None:
    db.executemany(
        "INSERT OR IGNORE INTO readings (device_key, channel, at, value_f, source) VALUES (?, ?, ?, ?, ?)", rows
    )


def _add_drive(db: sqlite3.Connection, device_key: str, drives: Iterable[Drive]) -> None:
    db.executemany(
        "INSERT OR IGNORE INTO drive (device_key, at, data) VALUES (?, ?, ?)",
        [(device_key, _seconds(d.observed_at), _json(_DRIVE, d)) for d in drives if d.observed_at is not None],
    )


def _targets(db: sqlite3.Connection, device_key: str, ended: bool) -> tuple[Target, ...]:
    rows = db.execute(
        "SELECT device_key, channel, value, unit, food, set_at, cook_started, ended FROM targets"
        " WHERE device_key = ? AND (ended IS NOT NULL) = ? ORDER BY channel",
        (device_key, ended),
    ).fetchall()
    return tuple(
        Target(key, channel, value, unit, food, utc(set_at), _optional_utc(cook_started), _optional_utc(ended_at))
        for key, channel, value, unit, food, set_at, cook_started, ended_at in rows
    )


def _last_event(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT COALESCE(MAX(id), 0) FROM drive_events").fetchone()[0])


def _off_since(db: sqlite3.Connection, lock: DriveLock) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM drive_events WHERE event = 'off' AND id > ? AND (device_key IS NULL OR device_key = ?)"
            " LIMIT 1",
            (lock.mark, lock.device_key),
        ).fetchone()
        is not None
    )
