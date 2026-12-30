"""The part of the live cook that is in sessions FireBoard has ended.

FireBoard ends a session after about a day, or after 30 minutes without data, and starts another. The live chart then
begins at the new session, and the cook would seem to begin there too, unless ``track`` saw it all. ``fill`` fetches
the charts of the sessions before, newest first, into the history, which everything about the cook is worked out from.
An ended session's chart does not change, so each is fetched once, and the store remembers which were.

Which sessions belong is decided as ``targets.current_cook`` decides it, by readings: one can only matter while it
ended within 4 hours of where the cook now begins, with no reading in between. So a session that ran on through a new
cook does not make that cook older.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from datetime import datetime

from . import analysis, app, reads
from .errors import FireBoardError
from .models import Device, Points, Session
from .source import CloudSource
from .store import Store, read_meta, utc, write_meta
from .targets import NEW_COOK_GAP_S, CurrentCook

MOST_AT_ONCE = 3  # charts in one answer, for all its devices: a cook of over 3 days
AGAIN_S = 600.0  # a chart that failed is not asked for again sooner
_TRIED = "charts.ended"  # meta: session id to the time of its last failure, or null once it is in the history
_TRIED_KEPT = 64


async def fill(
    device: Device,
    points: Mapping[int, Points],
    since: datetime,
    cook_of: Callable[[Mapping[int, Points]], CurrentCook | None],
) -> dict[int, Points]:
    """``points``, which is the history since then, with what the sessions before the live one can add to the cook.

    When something is missing it says so in a note, and names the device in ``Tally.partial``.
    """
    source = app.get_source()
    have = dict(points)
    listed = await reads._stored(source.store.sessions)
    if listed is None:
        return have
    ended = [(s, s.ended) for s in reads.sessions_of(device, listed[0]) if s.ended is not None and s.ended > since]
    with reads.counting() as tally:
        for session, end in sorted(ended, key=lambda pair: pair[1], reverse=True):
            cook = cook_of(have)
            if cook is None or cook.started - end.timestamp() > NEW_COOK_GAP_S:
                break
            if any(end.timestamp() < at < cook.started for series in have.values() for at, _ in series):
                break  # these readings are not in the cook, so nothing before them is
            if not _lacks(have, max(session.started, since).timestamp(), session, end):
                continue
            tried = await asyncio.to_thread(_tried, source.store)
            if session.id in tried and tried[session.id] is None:
                continue  # its chart has the same hole
            why = None
            failed = tried.get(session.id)
            if failed is not None and 0 <= source.store.clock() - failed < AGAIN_S:
                why = (
                    f"Its chart could not be fetched, and is asked for again after {reads.iso(utc(failed + AGAIN_S))}."
                )
            elif tally.earlier >= MOST_AT_ONCE:
                why = f"One answer fetches at most {MOST_AT_ONCE} earlier charts. Ask again to go on."
            else:
                tally.earlier += 1
                try:
                    for note in await _fetch(source, device.key, session.id):
                        tally.note(note)
                except FireBoardError as e:
                    await reads.note_error(source.store, e)
                    why = f"Its chart could not be fetched. {e}"
            if why is not None:
                tally.partial.add(device.key)
                tally.note(
                    f"The cook on device {device.key} may have begun earlier than shown, or have a gap: FireBoard's "
                    f"session from {reads.iso(session.started)} to {reads.iso(end)} is not all here. {why}"
                )
                break
            have = dict(await asyncio.to_thread(source.store.history, device.key, since))
    return have


def _lacks(have: Mapping[int, Points], start: float, session: Session, end: datetime) -> bool:
    """Whether the history has a hole in the session that its chart could fill. ``start`` is what to look from."""
    stop = end.timestamp()
    inside = {channel: [p for p in series if start <= p[0] <= stop] for channel, series in have.items()}
    # ASSUMPTION F-CHART: about this many points, however long the session, so its own chart has holes too.
    step = (stop - session.started.timestamp()) / reads.CHART_POINTS
    enough = max(analysis.GAP_S, min(analysis.THIN_STEPS * step, analysis.THIN_GAP_S))
    return any(b - a > enough for a, b in reads._holes(inside, start, stop))


async def _fetch(source: CloudSource, device_key: str, session_id: int) -> tuple[str, ...]:
    """One call, shared by all who ask at once. Returns what to tell."""

    async def flight() -> tuple[str, ...]:
        store = source.store
        tried = await asyncio.to_thread(_tried, store)
        if session_id in tried and tried[session_id] is None:
            return ()  # another caller has just fetched it
        try:
            series = await source.chart(session_id, "read", spend=reads.spend_for(source))
        except FireBoardError as e:
            if e.code in ("unreachable", "bad_response"):  # the others sent nothing, or have a wait of their own
                await asyncio.to_thread(_note, store, session_id, store.clock())
            raise
        snapshot = await asyncio.to_thread(store.snapshot)
        devices = () if snapshot is None else snapshot.devices
        notes = await asyncio.to_thread(lambda: reads._save_chart(store, devices, series, device_key, live=False))
        await asyncio.to_thread(_note, store, session_id, None)
        return notes

    return await reads._shared((id(source), "ended chart", session_id), flight)


def _read(text: str | None) -> dict[int, float | None]:
    try:
        return {int(key): None if at is None else float(at) for key, at in json.loads(text or "{}").items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def _tried(store: Store) -> dict[int, float | None]:
    return _read(store.get_meta(_TRIED))


def _note(store: Store, session_id: int, failed_at: float | None) -> None:
    with store.write() as db:
        tried = _read(read_meta(db, _TRIED))
        tried.pop(session_id, None)
        tried[session_id] = failed_at
        write_meta(db, _TRIED, json.dumps(dict(list(tried.items())[-_TRIED_KEPT:])))
