"""``check`` and ``doctor``, for a person at a terminal.

``check`` answers three questions with one call: is it configured, does the token work, and which devices are there.
``doctor`` reports the setup, the budget, what is unverified, and the last errors, from this machine alone; with
``online`` it also makes one call. Neither prints a token, UUID, or serial, and doctor prints no device title either,
since its output gets pasted into issues.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from . import __version__, api, reads
from .assumptions import contradicted, doctor_lines, unverified
from .config import Settings
from .errors import FireBoardError
from .logsafe import redact
from .models import Device, Snapshot
from .source import CloudSource
from .store import StateUnavailable, Store


async def _ask(source: CloudSource) -> Snapshot:
    """The device list from FireBoard itself, never the stored one: the question is whether the token works."""
    try:
        return await source.snapshot("read")
    except FireBoardError as e:
        await reads.note_error(source.store, e)
        raise


def _describe(device: Device, position: int, *, titled: bool) -> str:
    name = f"{device.title} ({device.key})" if titled else f"device {position}"
    reading = sum(c.reading is not None for c in device.channels)
    drive = "Drive reporting" if device.drive else "Drive idle or not connected"
    state = f"{reading} of {len(device.channels)} channels reading" if reading else "not reporting"
    return f"   {name}: {device.model or 'unknown model'}, {state}, {drive}"


async def run_check(settings: Settings) -> tuple[bool, list[str]]:
    """Whether it all works, and the lines that say so."""
    if settings.token is None:
        lines = ["Not configured: there is no FireBoard token. Run mcp-server-fireboard login, or set FIREBOARD_TOKEN."]
        return False, lines + [f"   {p}" for p in settings.problems]
    lines = [f"Config problem: {p}" for p in settings.problems]
    try:
        snapshot = await _ask(CloudSource(api.connect(settings)))
    except FireBoardError as e:
        return False, [*lines, f"Configured, but the devices could not be read: {e}"]
    lines.append(f"Configured, and FireBoard accepts the token. Devices: {len(snapshot.devices)}.")
    lines += [_describe(d, n, titled=True) for n, d in enumerate(snapshot.devices, 1)]
    lines += [f"   FireBoard's answer: {p}." for p in snapshot.problems[:5]]
    return True, lines


def _token_from(settings: Settings) -> str:
    if settings.token is None:
        return "none"
    return "FIREBOARD_TOKEN" if os.environ.get("FIREBOARD_TOKEN", "").strip() else "the token file"


def _short_path(path: Path) -> str:
    """Without the home directory, which names the user."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except (ValueError, RuntimeError):
        return str(path)


def _stored_lines(store: Store) -> list[str]:
    """What the state file knows. Blocks."""
    now = store.clock()
    seen = store.tracker_seen()
    lines = [
        "track: never seen" if seen is None else f"track: last seen {max(0, int(now - seen.timestamp()))} seconds ago"
    ]
    snapshot = store.snapshot()
    if snapshot is None:
        lines.append("Stored device list: none")
    else:
        age = max(0, int(now - snapshot.fetched_at.timestamp()))
        lines.append(f"Stored device list: {len(snapshot.devices)} devices, fetched {age} seconds ago")
        lines += [_describe(d, n, titled=False) for n, d in enumerate(snapshot.devices, 1)]
    errors = reads.last_errors(store)
    lines.append("Last errors: none" if not errors else "Last errors:")
    lines += [f"   {reads.iso(at)} {redact(message)}" for at, message in errors]
    return lines


async def run_doctor(settings: Settings, *, online: bool = False, verbose: bool = False) -> tuple[bool, list[str]]:
    """Whether nothing is wrong, and the report."""
    source = CloudSource(api.connect(settings))
    ok = settings.token is not None and not settings.problems
    cookers = ", ".join(f"{c.name} ({c.type}, channel {c.channel})" for c in settings.cookers)
    lines = [
        f"mcp-server-fireboard {__version__}, Python {sys.version.split()[0]}",
        f"Config directory: {_short_path(settings.config_dir)}",
        f"Signed in from {_token_from(settings)}",
        f"Writes to the Drive: {'on' if settings.allow_writes else 'off'}{', dry run' if settings.dry_run else ''}",
        f"MQTT: {'configured' if settings.mqtt_url else 'not configured'}",
        f"Feedback tool: {'on' if settings.feedback else 'off'}",
        f"Cooker profiles: {cookers or 'none'}",
    ]
    lines += [redact(f"Config problem: {p}") for p in settings.problems]
    if online:
        if settings.token is None:
            lines.append("FireBoard: not tried, because there is no token.")
        else:
            try:
                snapshot = await _ask(source)
                lines.append(f"FireBoard: reachable, and the token is accepted. Devices: {len(snapshot.devices)}.")
            except FireBoardError as e:
                ok = False
                lines.append(redact(f"FireBoard: {e}"))
    else:
        lines.append("FireBoard: not tried (doctor --online makes one call).")
    try:
        state = await source.client.budget.state()
        blocked = "" if state.blocked_until is None else f", blocked until {reads.iso(state.blocked_until)}"
        lines.append(
            f"Budget: {state.used} of {settings.call_budget} calls used in 5 minutes, "
            f"{0 if state.blocked_until else state.left('read')} left for reads{blocked}"
        )
        lines += await asyncio.to_thread(_stored_lines, source.store)
    except StateUnavailable as e:
        ok = False
        lines.append(redact(f"State: {e}"))
    lines += doctor_lines(
        [f"{a.id} ({a.confidence}): {a.claim}" for a in unverified()],
        [f"{a.id}: {a.note}" for a in contradicted()],
        verbose,
    )
    return ok, lines
