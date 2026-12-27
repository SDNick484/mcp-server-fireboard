"""``check`` and ``doctor``, for a person at a terminal.

``check`` answers three questions with one call: is it configured, does the token work, and which devices are there.
``doctor`` reports the setup, the budget, what is unverified, and the last errors, from this machine alone; with
``online`` it also makes one call. Neither prints a token, UUID, or serial, and doctor prints no device title either,
since its output gets pasted into issues.

``doctor --dump DIR`` asks FireBoard for one of each documented GET and writes the answers, scrubbed, as files that can
become test fixtures. The scrubbing (``Scrubber``) is an allow-list: field names and the shape stay, and a value stays
only where this file says that the field is a reading or a setting. Everything else is a stand-in that shows its form.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import re
import sys
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__, api, reads
from .assumptions import contradicted, doctor_lines, unverified
from .config import Settings
from .errors import FireBoardError
from .logsafe import redact
from .models import Device, Session, Snapshot
from .parse import parse_devices, parse_sessions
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


# --- what may stay in a dump ----------------------------------------------------------------------
# A schema is a dict (an object, by field name), a list of one schema (a list), or a kind of value. A field that is not
# here is unknown, and an unknown value never goes through. To let one through, add it here with the kind it is, after
# looking at the real value. A field name alone is not enough: "y" is a temperature in a chart and could be a latitude
# somewhere else, so the rules follow the path.

_READING = {"channel": "channel", "temp": "degrees", "created": "time", "degreetype": "unit"}
_DRIVELOG = {
    "setpoint": "degrees",
    "driveper": "share",
    "modetype": "mode",
    "tiedchannel": "channel",
    "lidpaused": "flag",
    "degreetype": "unit",
    "created": "time",
}
_DEVICE: dict[str, Any] = {
    "uuid": "id",
    "id": "id",
    "title": "title",
    "model": "model",
    "model_name": "model",
    "channel_count": "channel",
    "last_battery_reading": "share",
    "degreetype": "unit",
    "last_templog": "time",
    "channels": [
        {
            "channel": "channel",
            "channel_label": "label",
            "enabled": "flag",
            "degreetype": "unit",
            "current_temp": "degrees",
            "last_templog": _READING,
            "alerts": [{"channel": "channel", "temp_min": "degrees", "temp_max": "degrees", "enabled": "flag"}],
        }
    ],
    "latest_temps": [_READING],
    "last_drivelog": _DRIVELOG,
}
_SESSION = {
    "id": "id",
    "title": "title",
    "start_time": "time",
    "created": "time",
    "end_time": "time",
    "device_ids": ["device"],
    "devices": ["device"],
}
_SERIES = {
    "device": "device",
    "label": "label",
    "degreetype": "unit",
    "channel_id": "channel",
    "x": ["time"],
    "y": ["degrees"],  # a Drive series holds shares of 1, which are inside these limits too
}

# One call per file, in the order they are made: the Drive log right after the device list, so that their two times
# can be compared.
DUMPS: dict[str, Any] = {
    "devices": [_DEVICE],
    "drivelog": _DRIVELOG,
    "device": _DEVICE,
    "temps": [_READING],
    "sessions": [_SESSION],
    "session": _SESSION,
    "chart": [_SERIES],
    "chart_drive": [_SERIES],
}

_NUMBER_KINDS = {
    "degrees": (-460.0, 3000.0),
    "share": (0.0, 100.0),
    "channel": (0.0, 999.0),
    "unit": (0.0, 9.0),
    "mode": (-99.0, 99.0),
}
_WORDS = {
    "unit": ("f", "c"),
    "mode": ("off", "auto", "manual"),
    "label": ("drive", "drive output", "fan", "fan output"),
}
_ALL_WORDS = frozenset(word for words in _WORDS.values() for word in words)
_MODELS = ("FBX11", "FBX11D", "FBX11E", "FBX2", "FBX2D", "FireBoard 2 Drive", "YS640", "YS640S")

_UUID_TEXT = re.compile(r"[0-9a-fA-F]{8}(?:-?[0-9a-fA-F]{4}){3}-?[0-9a-fA-F]{12}")
_DIGITS = re.compile(r"[0-9]{1,19}")
_NUMERIC = re.compile(r"-?[0-9]{1,4}(?:\.[0-9]{1,6})?")
_TIME_TEXT = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"(?:([T ])([0-9]{2}):([0-9]{2})(?::([0-9]{2})(\.[0-9]{1,9})?)?(Z| UTC|[+-][0-9]{2}(?::?[0-9]{2})?)?)?"
)
_MAC_TEXT = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
_EMAIL_TEXT = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# A field name, as opposed to a name that is data: it starts in lower case, has no space, and has few digits.
_FIELD_NAME = re.compile(r"[a-z_][A-Za-z0-9_]{0,39}")
_HEX_NAME = re.compile(r"[0-9a-f_]{8,}")

_EPOCH = (946_684_800.0, 4_102_444_800.0)  # 2000 to 2100: what a time may be
ANCHOR = datetime(2020, 1, 1, 12, tzinfo=UTC)  # the newest time of a dump becomes this one
_MAX_DEPTH = 100


def _field_names(schema: Any) -> Iterable[str]:
    if isinstance(schema, dict):
        for name, inner in schema.items():
            yield name
            yield from _field_names(inner)
    elif isinstance(schema, list):
        yield from _field_names(schema[0])


_KNOWN_NAMES = frozenset(name for schema in DUMPS.values() for name in _field_names(schema))


def _holds_ids(name: str) -> bool:
    return name in ("id", "uuid") or name.endswith(("_id", "_ids", "_uuid", "ID", "Id"))


class Scrubber:
    """Turns FireBoard's answers into ones that are safe to publish. Use one for every file of a dump.

    The same id, title, or label gets the same stand-in everywhere, so that the links between files survive. Times
    move by one offset, so that the distances between them survive, and are written in UTC.
    """

    def __init__(self) -> None:
        self._ids: dict[str, int] = {}
        self._uuids: dict[str, int] = {}
        self._titles: dict[str, int] = {}
        self._labels: dict[str, int] = {}
        self._keys: dict[str, int] = {}
        self._seen: set[str] = set()  # every string value, so that none comes back as a field name
        self._newest: float | None = None
        self._offset = 0

    def scrub(self, documents: dict[str, Any]) -> dict[str, Any]:
        """Scrubbed copies of the answers, by the names in ``DUMPS``."""
        # Twice: first to find the newest time and every value, and then to write.
        for name, raw in documents.items():
            self._walk(DUMPS[name], raw, 0)
        if self._newest is not None:
            self._offset = int(ANCHOR.timestamp()) - math.floor(self._newest)
        return {name: self._walk(DUMPS[name], raw, 0) for name, raw in documents.items()}

    def _walk(self, schema: Any, value: Any, depth: int) -> Any:
        if value is None:
            return None
        if depth > _MAX_DEPTH:
            return "<nested too deep>"
        if schema == "device":
            if not isinstance(value, dict):
                return self._device_ref(value)
            schema = _DEVICE
        if isinstance(value, dict):
            fields = schema if isinstance(schema, dict) else {}
            found: dict[str, Any] = {}
            for name, child in value.items():
                inner = fields.get(name)
                if inner is None and _holds_ids(name):
                    inner = "id"
                found[self._name(name)] = self._walk(inner, child, depth + 1)
            return found
        if isinstance(value, list):
            inner = schema[0] if isinstance(schema, list) else "id" if schema == "id" else None
            return [self._walk(inner, child, depth + 1) for child in value]
        if isinstance(value, str) and len(value) >= 3 and value.casefold() not in _ALL_WORDS:
            self._seen.add(value.casefold())
        kept = self._keep(schema, value) if isinstance(schema, str) else None
        return self._stand_in(value) if kept is None else kept

    def _keep(self, kind: str, value: Any) -> Any:
        """What stays of a value in a field of a known kind; None when it is not what that kind holds."""
        if kind == "id":
            return self._identifier(value)
        if kind == "time":
            return self._time(value)
        if isinstance(value, bool):
            return value if kind == "flag" else None
        if isinstance(value, str):
            if value == "":
                return value
            if kind == "title":
                return f"<title {self._titles.setdefault(value, len(self._titles) + 1)}>"
            if value.casefold() in _WORDS.get(kind, ()):
                return value
            if kind == "label":
                return f"<label {self._labels.setdefault(value, len(self._labels) + 1)}>"
            if kind == "model":
                return value if value in _MODELS else None
        if kind not in _NUMBER_KINDS:
            return None
        low, high = _NUMBER_KINDS[kind]
        if isinstance(value, str):
            return value if _NUMERIC.fullmatch(value) and low <= float(value) <= high else None
        return value if low <= value <= high else None

    def _identifier(self, value: Any) -> Any:
        if isinstance(value, bool):
            return None
        if isinstance(value, float):
            if not value.is_integer():
                return None
            value = int(value)
        if isinstance(value, int):
            return self._number_id(str(value)) if abs(value) < 2**63 else None
        if not isinstance(value, str) or value == "":
            return "" if value == "" else None
        if _DIGITS.fullmatch(value):
            return str(self._number_id(value))
        uuid = _UUID_TEXT.fullmatch(value)
        folded = value.lower().replace("-", "") if uuid else value.lower()
        stand_in = f"00000000-0000-0000-0000-{self._uuids.setdefault(folded, len(self._uuids) + 1):012d}"
        return stand_in.replace("-", "") if uuid and "-" not in value else stand_in

    def _number_id(self, digits: str) -> int:
        return self._ids.setdefault(digits, 1001 + len(self._ids))

    def _device_ref(self, value: Any) -> Any:
        """A device named by a number, a UUID, or its title."""
        if isinstance(value, str) and value and not _DIGITS.fullmatch(value):
            known = value.lower() in self._uuids or _UUID_TEXT.fullmatch(value)
            if value in self._titles or not known:
                return self._keep("title", value)
        kept = self._identifier(value)
        return self._stand_in(value) if kept is None else kept

    def _time(self, value: Any) -> Any:
        """The same form, moved by the offset. A number is Unix seconds, or milliseconds."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            for scale in (1, 1000):
                if _EPOCH[0] * scale <= value <= _EPOCH[1] * scale:
                    self._note_time(value / scale)
                    return value + self._offset * scale
            return None
        found = _TIME_TEXT.fullmatch(value) if isinstance(value, str) else None
        if found is None:
            return None
        year, month, day, between, hour, minute, second, fraction, zone = found.groups()
        ahead = timedelta()
        if zone and zone[0] in "+-":
            digits = zone[1:].replace(":", "")
            ahead = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0)) * (-1 if zone[0] == "-" else 1)
        try:
            when = datetime(
                int(year),
                int(month),
                int(day),
                int(hour or 0),
                int(minute or 0),
                int(second or 0),
                tzinfo=timezone(ahead),
            ).astimezone(UTC)
            if not _EPOCH[0] <= when.timestamp() <= _EPOCH[1]:
                return None
            self._note_time(when.timestamp())
            when += timedelta(seconds=self._offset)
        except (ValueError, OverflowError):
            return None
        text = f"{when:%Y-%m-%d}"
        if between:
            text += f"{between}{when:%H:%M}"
            if second is not None:
                text += f":{when:%S}{fraction or ''}"
            # An offset names a region, so the time is written in UTC, in the same style.
            if zone and zone[0] in "+-":
                zone = "+" + re.sub(r"[0-9]", "0", zone[1:])
            text += zone or ""
        return text

    def _note_time(self, seconds: float) -> None:
        self._newest = seconds if self._newest is None else max(self._newest, seconds)

    def _stand_in(self, value: Any) -> str:
        """The form of a value that does not go through."""
        if isinstance(value, bool):
            return "<boolean>"
        if isinstance(value, int):
            return "<integer>"
        if isinstance(value, float):
            return "<decimal>"
        if not isinstance(value, str):
            return "<value>"
        if value == "":
            return ""
        if _UUID_TEXT.fullmatch(value):
            return str(self._identifier(value))
        if _TIME_TEXT.fullmatch(value):
            return f"<time {re.sub('[0-9]', '9', value)}>"
        if _MAC_TEXT.fullmatch(value):
            return "<mac address>"
        try:
            ipaddress.ip_address(value)
            return "<ip address>"
        except ValueError:
            pass
        if _EMAIL_TEXT.fullmatch(value):
            return "<email>"
        if value.startswith(("http://", "https://")):
            return "<url>"
        return "<number as text>" if _NUMERIC.fullmatch(value) or _DIGITS.fullmatch(value) else "<text>"

    def _name(self, name: str) -> str:
        """A field name, or a stand-in when the name looks like data: an object keyed by a serial or a title."""
        if name in _KNOWN_NAMES:
            return name
        folded = name.casefold()
        data = (
            not _FIELD_NAME.fullmatch(name)
            or sum(c.isdigit() for c in name) > 2
            or _HEX_NAME.fullmatch(name) is not None
            or folded in self._seen
            or any(len(value) >= 6 and value in folded for value in self._seen)
        )
        return f"<name {self._keys.setdefault(name, len(self._keys) + 1)}>" if data else name


# --- the dump ---------------------------------------------------------------------------------------

# A refusal: nothing more is asked. Anything else is one endpoint's answer, and the others are still worth having.
_STOP = ("over_budget", "rate_limited", "auth_failed", "not_configured", "state_unavailable", "unreachable")
_README_FIRST = (
    "Read every file before you share it. The scrubbing keeps only what it knows to be harmless, but it cannot know "
    "that a field name is not somebody's name."
)


class _Stopped(Exception):
    pass


def _write_private(path: Path, text: str) -> None:
    """A new file that only the user can read."""
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        os.chmod(path, 0o600)  # whatever the umask was
        out.write(text)


def _pick_device(raw: Any) -> Device | None:
    """The one to ask about: the first with a Drive log, else the first."""
    devices, _ = parse_devices(raw, now=datetime.now(UTC))
    return next((d for d in devices if d.drive is not None), devices[0] if devices else None)


def _pick_session(raw: Any, device: Device | None) -> Session | None:
    """The newest session of that device, else the newest."""
    sessions, _ = parse_sessions(raw)
    refs = set() if device is None else {device.uuid, str(device.numeric_id)}
    own = [s for s in sessions if refs & set(s.device_refs)]
    return max(own or sessions, key=lambda s: s.started, default=None)


async def _fetch(source: CloudSource, raw: dict[str, Any], notes: list[str]) -> None:
    """One of each documented GET into ``raw``, through the budget."""
    client = source.client

    async def get(name: str, call: Callable[[], Awaitable[Any]]) -> None:
        try:
            raw[name] = await call()
        except FireBoardError as e:
            await reads.note_error(source.store, e)
            notes.append(f"{name}.json was not written: {e}")
            if e.code in _STOP:
                raise _Stopped from None

    await get("devices", lambda: client.devices("read"))
    device = _pick_device(raw.get("devices"))
    if device is None:
        notes.append("No device was found in the device list, so nothing was asked about one.")
    else:
        uuid = device.uuid
        await get("drivelog", lambda: client.drivelog(uuid, "read"))
        await get("device", lambda: client.dump_device(uuid))
        await get("temps", lambda: client.dump_temps(uuid))
    await get("sessions", lambda: client.sessions("read"))
    session = _pick_session(raw.get("sessions"), device)
    if session is None:
        notes.append("No session was found in the session list, so no session or chart was asked for.")
    else:
        number = session.id
        await get("session", lambda: client.dump_session(number))
        await get("chart", lambda: client.chart(number, "read"))
        await get("chart_drive", lambda: client.chart(number, "read", drive=True))


async def run_dump(
    settings: Settings, directory: Path, *, say: Callable[[str], None] = print
) -> tuple[bool, list[str]]:
    """Whether every call was answered, and what was written. ``say`` is told the cost before the first call."""
    if settings.token is None:
        lines = ["Not configured: there is no FireBoard token. Run mcp-server-fireboard login, or set FIREBOARD_TOKEN."]
        return False, lines + [redact(f"   {p}") for p in settings.problems]
    directory = directory.expanduser().absolute()
    shown = _short_path(directory)
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(mode=0o700)
    except FileExistsError:
        return False, [f"{shown} is already there. A dump goes into a new directory, so that nothing is overwritten."]
    except OSError as e:
        return False, [f"{shown} could not be created: {e.strerror}."]
    written: list[str] = []
    raw: dict[str, Any] = {}
    notes: list[str] = []
    try:
        directory.chmod(0o700)  # whatever the umask was
        source = CloudSource(api.connect(settings))
        try:
            state = await source.client.budget.state()
        except StateUnavailable as e:
            return False, [redact(f"State: {e}")]
        free = 0 if state.blocked_until else state.left("read")
        say(
            f"A dump makes up to {len(DUMPS)} calls to FireBoard. {free} of the {settings.call_budget} calls in "
            "5 minutes are free for it now."
        )
        try:
            await _fetch(source, raw, notes)
        except _Stopped:
            notes.append("Stopped there. What came before is written. Wait 5 minutes and dump into another directory.")
        for name, payload in Scrubber().scrub(raw).items():
            document = {"_source": "Recorded by mcp-server-fireboard doctor --dump, and scrubbed", "payload": payload}
            _write_private(directory / f"{name}.json", json.dumps(document, indent=1, allow_nan=False) + "\n")
            written.append(f"{name}.json")
    except OSError as e:
        notes.append(f"A file could not be written: {e.strerror}.")
    finally:
        if not written and not any(directory.iterdir()):
            directory.rmdir()
    if not written:
        return False, [*notes, "Nothing was written."]
    lines = [*notes, f"Wrote {len(written)} files to {shown}: {', '.join(written)}", _README_FIRST]
    return len(written) == len(DUMPS), lines
