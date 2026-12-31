"""Where readings come from: the ``TemperatureSource`` protocol, and FireBoard's cloud.

A ``CloudSource`` fetches, parses, and saves. It decides nothing about when: ``reads.py`` and ``track`` do that, from
the times it saves. What it fetched is returned even when it could not be saved.

Every method takes the class its call is counted as. ``spend`` counts it instead, for a call that a target change
reserved: ``await source.snapshot("write", spend=reservation.spend)``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from .api import FireBoardClient, Spend
from .budget import CallClass
from .errors import FireBoardError
from .models import Device, Drive, Note, Series, Session, Snapshot
from .parse import parse_chart, parse_devices, parse_drivelog, parse_notes, parse_sessions
from .store import StateUnavailable, Store

log = logging.getLogger(__name__)

NESTED_LOG_OLD = timedelta(seconds=90)
REPORTING = timedelta(minutes=5)  # a device with no reading this recent is off
_SAVE_S = 5.0  # how long saving may hold up what was fetched


class TemperatureSource(Protocol):
    name: str

    async def snapshot(self, kind: CallClass) -> Snapshot: ...


def drivelog_needed(device: Device, now: datetime) -> bool:
    """Whether ``drivelog.json`` would say more than the log nested in ``devices.json``.

    Only for a Drive that is active, on a device that is reporting, whose nested log is over 90 seconds old.
    """
    # ASSUMPTION F-DRIVE-NESTED: the nested log is as fresh as drivelog.json, so this is normally False. Its own
    # time is checked on every snapshot, so nothing has to change if the claim is wrong.
    drive = device.drive
    if drive is None or drive.mode == "off":
        return False
    if not drive.output_raw and not (drive.setpoint and drive.setpoint.value) and drive.mode == "unknown":
        return False
    if drive.observed_at is not None and now - drive.observed_at <= NESTED_LOG_OLD:
        return False
    return any(c.reading is not None and now - c.reading.observed_at <= REPORTING for c in device.channels)


class CloudSource:
    name = "cloud"

    def __init__(self, client: FireBoardClient) -> None:
        self.client = client

    @property
    def store(self) -> Store:
        return self.client.budget.store

    async def snapshot(self, kind: CallClass, *, spend: Spend | None = None) -> Snapshot:
        """Every device, as of now. One call."""
        raw = await self.client.devices(kind, spend=spend)
        now = self.client.now()
        devices, problems = await asyncio.to_thread(parse_devices, raw, now=now, source=self.name)
        # An answer in which nothing can be read must not replace the stored list, which off depends on.
        if not isinstance(raw, list) or (raw and not devices):
            raise _bad("device list", problems)
        snapshot = Snapshot(devices=devices, fetched_at=now, source=self.name, problems=problems)

        def save() -> None:
            self.store.save_snapshot(snapshot)
            self.store.note_poll("devices")

        await self._save(save)
        return snapshot

    async def drive(
        self, device: Device, kind: CallClass, *, force: bool = False, spend: Spend | None = None
    ) -> Drive | None:
        """The Drive's state: the nested log when it will do, else one call. None: idle or not connected.

        ``force`` always makes the call, for reading back a command.
        """
        if not force and not drivelog_needed(device, self.client.now()):
            return device.drive
        raw = await self.client.drivelog(device.uuid, kind, spend=spend)
        drive, problems = parse_drivelog(raw, now=self.client.now(), source=self.name)
        if raw is not None and not isinstance(raw, dict):
            raise _bad("Drive log", problems)
        _log_problems("Drive log", problems)

        def save() -> None:
            if drive is not None:
                self.store.add_drive(device.key, [drive])
            self.store.note_poll("drivelog", device.key)

        await self._save(save)
        return drive

    async def sessions(self, kind: CallClass, *, spend: Spend | None = None) -> tuple[Session, ...]:
        """In the order received. One call."""
        raw = await self.client.sessions(kind, spend=spend)
        now = self.client.now()
        sessions, problems = await asyncio.to_thread(parse_sessions, raw)
        if not isinstance(raw, list) or (raw and not sessions):
            raise _bad("session list", problems)
        _log_problems("session list", problems)

        def save() -> None:
            self.store.save_sessions(sessions, now)
            self.store.note_poll("sessions")

        await self._save(save)
        return sessions

    async def chart(self, session_id: int, kind: CallClass, *, spend: Spend | None = None) -> tuple[Series, ...]:
        """One session's whole chart, with the Drive's output. One call.

        It is not saved here: a live chart tops up the readings and a finished one becomes a cook, and only the
        caller knows which it asked for.
        """
        raw = await self.client.chart(session_id, kind, drive=True, spend=spend)
        try:
            stored = await asyncio.to_thread(self.store.snapshot)
        except StateUnavailable:
            stored = None
        devices = () if stored is None else stored.devices
        series, problems = await asyncio.to_thread(parse_chart, raw, devices=devices)
        if not isinstance(raw, list):
            raise _bad("chart", problems)
        _log_problems("chart", problems)
        return series

    async def notes(
        self, session_id: int, kind: CallClass, *, device_key: str | None, spend: Spend | None = None
    ) -> tuple[tuple[Note, ...], bool]:
        """One session's notes, of this device or of none, and whether some could not be read. One call.

        It is not saved here: the caller keeps it with its cook.
        """
        raw = await self.client.session(session_id, kind, spend=spend)
        # ASSUMPTION F-NOTES: a session with no notes has no such field. Anything that is not this session is a failure,
        # because it must not look like one with no notes.
        if not isinstance(raw, dict) or raw.get("id") != session_id or not isinstance(raw.get("notes"), list | None):
            raise _bad("session detail", ())
        notes, problems = await asyncio.to_thread(parse_notes, raw, device_key_wanted=device_key)
        _log_problems("session notes", problems)
        return notes, bool(problems)

    async def _save(self, work: Callable[[], None]) -> None:
        try:
            async with asyncio.timeout(_SAVE_S):
                await asyncio.to_thread(work)
        except (StateUnavailable, TimeoutError):
            log.warning("source: what FireBoard sent could not be saved")


def _log_problems(what: str, problems: tuple[str, ...]) -> None:
    # The parser names a record by its position, so these lines hold nothing from FireBoard.
    for problem in problems[:5]:
        log.warning("source: %s: %s", what, problem)


def _bad(what: str, problems: tuple[str, ...]) -> FireBoardError:
    _log_problems(what, problems)
    return FireBoardError("bad_response", f"FireBoard's {what} was not in the expected form.")
