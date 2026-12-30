"""Raw FireBoard JSON to models: lenient, record by record, and only the fields named here.

Every parser takes an already decoded JSON value and never raises on any of them. A bad field makes that field
unknown. A bad record is dropped and adds one line to the problems; the line names the record by its position,
never by anything FireBoard sent, because titles, labels, and ids are data. Nothing else in a payload is read:
``device_log`` holds network details, and its allow-list is empty.

No field name, shape, or meaning below has been seen on hardware. Each is an assumption, cited where the code
depends on it.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .config import MAX_CHANNEL
from .models import Channel, Device, Drive, Note, Reading, Series, Session

Unit = Literal["F", "C"]

_TEXT_MAX = 80
NOTE_MAX = 500  # characters of one note
_FUTURE = timedelta(minutes=2)  # a reading dated further ahead than this is unknown
_DEGREES = (-460.0, 3000.0)  # outside this it is not a temperature, in either unit
_EPOCH = (946_684_800.0, 4_102_444_800.0)  # 2000 to 2100: what a chart time may be
_ID_MAX = 2**63 - 1  # what SQLite holds
_UNITS: dict[int, Unit] = {1: "C", 2: "F"}
# A UUID goes into a URL path, so only these characters are usable.
_USABLE_UUID = re.compile(r"[A-Za-z0-9-]{1,64}")
_UUID_SHAPE = re.compile(r"[0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}")
# ASSUMPTION F-DRIVE-MODE: the strings are guesses, and the integers' meaning is unknown.
_MODES = ("off", "auto", "manual")
_DRIVE_FIELDS = ("driveper", "modetype", "setpoint", "tiedchannel", "lidpaused", "created", "degreetype")
# ASSUMPTION F-CHART-DRIVE: with drive=1 the Drive output is a series with no channel_id and one of these labels.
_DRIVE_LABELS = ("drive", "drive output", "fan", "fan output")


def device_key(uuid: str) -> str:
    """The short name of a device: the first 8 hex digits of the SHA-256 of its UUID (design section 4)."""
    return hashlib.sha256(uuid.lower().encode("utf-8", "replace")).hexdigest()[:8]


# --- fields -----------------------------------------------------------------------------------


def _number(value: Any, low: float = -1e12, high: float = 1e12) -> float | None:
    """A finite number from a number or a numeric string, inside the limits. Booleans are not numbers."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    if isinstance(value, str) and len(value) > 32:
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and low <= number <= high else None


def _whole(value: Any, low: int = 0, high: int = _ID_MAX) -> int | None:
    """A whole number inside the limits. Integers and digit strings are read exactly, never through a float."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if len(value) > 20:
            return None
        try:
            value = int(value)
        except ValueError:
            return None
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def _channel_number(value: Any) -> int | None:
    return _whole(value, 1, MAX_CHANNEL)


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _text(value: Any) -> str:
    """A title or label: control and format characters removed, cut at 80. Anything but a string is empty."""
    if not isinstance(value, str):
        return ""
    return _printable(value).strip()[:_TEXT_MAX].rstrip()


def _printable(value: str) -> str:
    """Without control and format characters."""
    return "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))


def _time(value: Any) -> datetime | None:
    """An aware UTC time from ISO 8601 with Z or an offset, or "YYYY-MM-DD HH:MM:SS UTC"."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    text = value.strip()
    if text.endswith(" UTC"):
        text = text.removesuffix(" UTC") + "+00:00"
    try:
        when = datetime.fromisoformat(text)
        return when.astimezone(UTC) if when.tzinfo else None  # a time with no zone could be any time
    except (ValueError, OverflowError):
        return None


def _past(value: Any, now: datetime) -> datetime | None:
    """A time that is not more than 2 minutes ahead of now."""
    when = _time(value)
    return when if when is not None and when - now <= _FUTURE else None


def _unit(value: Any) -> Unit | None:
    number = _whole(value)
    return None if number is None else _UNITS.get(number)


def _reading(value: Any, unit: Unit | None, created: Any, now: datetime, source: str) -> Reading | None:
    degrees = _number(value, *_DEGREES)
    when = _past(created, now)
    if degrees is None or unit is None or when is None:
        return None
    return Reading(degrees, unit, when, source)


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


# --- devices ----------------------------------------------------------------------------------


def parse_devices(raw: Any, *, now: datetime, source: str = "cloud") -> tuple[tuple[Device, ...], tuple[str, ...]]:
    """``devices.json``. ``now`` is an aware time; ``source`` is what each reading says it came from."""
    # ASSUMPTION F-DEVICES: a list of objects with the fields read here and in the two functions below.
    if not isinstance(raw, list):
        return (), ("the device list is not a list",)
    devices: list[Device] = []
    problems: list[str] = []
    seen: set[str] = set()
    for position, record in enumerate(raw, 1):
        where = f"device {position}"
        uuid = record.get("uuid") if isinstance(record, dict) else None
        if not isinstance(uuid, str) or not _USABLE_UUID.fullmatch(uuid):
            problems.append(f"{where} was dropped: it has no usable uuid")
            continue
        if uuid.lower() in seen:
            problems.append(f"{where} was dropped: it repeats an earlier device")
            continue
        seen.add(uuid.lower())
        devices.append(_device(record, uuid, where, problems, now, source))
    return tuple(devices), tuple(problems)


def _device(record: dict[str, Any], uuid: str, where: str, problems: list[str], now: datetime, source: str) -> Device:
    key = device_key(uuid)
    drive = None
    if record.get("last_drivelog") is not None:
        drive, drive_problems = parse_drivelog(record["last_drivelog"], now=now, source=source)
        problems.extend(f"{where}: {line}" for line in drive_problems)
    return Device(
        uuid=uuid,
        key=key,
        title=_text(record.get("title")) or key,
        model=_text(record.get("model")) or _text(record.get("model_name")) or None,
        numeric_id=_whole(record.get("id")),
        channels=_channels(record, where, problems, now, source),
        drive=drive,
        battery_percent=_battery(record.get("last_battery_reading")),
        channel_count=_channel_number(record.get("channel_count")),
    )


def _battery(value: Any) -> float | None:
    # ASSUMPTION F-BATTERY: a fraction. A larger value has not been seen, and is read as a percentage.
    number = _number(value, 0, 100)
    if number is None:
        return None
    return number * 100 if number <= 1 else number


def _channels(
    record: dict[str, Any], where: str, problems: list[str], now: datetime, source: str
) -> tuple[Channel, ...]:
    # ASSUMPTION F-PHANTOM: records outside 1 to channel_count, or repeated, are leftovers. They are dropped
    # without a problem line, since one device may carry well over a hundred.
    count = _channel_number(record.get("channel_count"))
    limit = count or MAX_CHANNEL

    latest: dict[int, Reading] = {}
    for entry in _list(record.get("latest_temps")):
        if not isinstance(entry, dict):
            continue
        number = _channel_number(entry.get("channel"))
        if number is None or number > limit:
            continue
        reading = _reading(entry.get("temp"), _unit(entry.get("degreetype")), entry.get("created"), now, source)
        if reading is not None and (number not in latest or reading.observed_at > latest[number].observed_at):
            latest[number] = reading

    records = record.get("channels")
    if records is not None and not isinstance(records, list):
        problems.append(f"{where}: its channels are not a list")
    found: dict[int, Channel] = {}
    for position, entry in enumerate(_list(records), 1):
        number = _channel_number(entry.get("channel")) if isinstance(entry, dict) else None
        if number is None:
            # A number outside the range is a leftover, not a fault.
            if not isinstance(entry, dict) or _whole(entry.get("channel"), -_ID_MAX) is None:
                problems.append(f"{where}, channel record {position} was dropped: it has no channel number")
            continue
        if number > limit:
            continue
        channel = _channel(entry, number, latest.get(number), now, source)
        # With no count, an idle and disabled record says nothing about a probe.
        if count is None and entry.get("enabled") is not True and channel.reading is None:
            continue
        if number not in found or _newer(channel.reading, found[number].reading):
            found[number] = channel

    for number, reading in latest.items():
        if number not in found:
            found[number] = Channel(number, "", True, reading, None)
    return tuple(found[number] for number in sorted(found))


def _newer(first: Reading | None, second: Reading | None) -> bool:
    return first is not None and (second is None or first.observed_at > second.observed_at)


def _channel(entry: dict[str, Any], number: int, latest: Reading | None, now: datetime, source: str) -> Channel:
    reading = None
    log = entry.get("last_templog")
    unit = _unit(entry.get("degreetype"))
    if isinstance(log, dict):
        log_unit = _unit(log["degreetype"]) if log.get("degreetype") is not None else unit
        reading = _reading(log.get("temp"), log_unit, log.get("created"), now, source)
    # current_temp has no time of its own, so it is not read: a number of unknown age is unknown.
    if latest is not None and _newer(latest, reading):
        reading = latest
    enabled = _flag(entry.get("enabled"))
    # ASSUMPTION F-ALERT: an alert is in the channel's unit, and goes off over its temp_max. The number stays when
    # the device's unit changes, so 150 F becomes 150 C, in FireBoard's app too.
    high = _alert_high(entry.get("alerts"), reading)
    high_unit = reading.unit if reading else unit
    return Channel(
        number=number,
        label=_text(entry.get("channel_label")),
        enabled=reading is not None if enabled is None else enabled,
        reading=reading,
        alert_max=None if high is None or high_unit is None else Reading(high, high_unit, now, source),
        # A device that is off gives no unit, and its own degreetype can be a day behind, so it is not read.
        alert_number=high if high_unit is None else None,
    )


def _alert_high(alerts: Any, reading: Reading | None) -> float | None:
    """The one enabled alert's ``temp_max`` above the current temperature; None when there are none or several."""
    highs: list[float] = []
    for alert in _list(alerts):
        if isinstance(alert, dict) and alert.get("enabled") is True:
            high = _number(alert.get("temp_max"), *_DEGREES)
            if high is not None and (reading is None or high > reading.value):
                highs.append(high)
    return highs[0] if len(highs) == 1 else None


# --- the Drive log ----------------------------------------------------------------------------


def parse_drivelog(raw: Any, *, now: datetime, source: str = "cloud") -> tuple[Drive | None, tuple[str, ...]]:
    """``drivelog.json``, or a device's ``last_drivelog``. None with no problem for ``{}`` and null."""
    # ASSUMPTION F-DRIVE-EMPTY: {} means no Drive, a stale log, or an idle Drive. None of those is a fault.
    if raw is None or raw == {}:
        return None, ()
    if not isinstance(raw, dict):
        return None, ("the Drive log is not an object",)
    if all(raw.get(name) is None for name in _DRIVE_FIELDS):
        return None, ("the Drive log has no known field",)

    observed_at = _past(raw.get("created"), now)
    # ASSUMPTION F-DRIVE-SCALE: driveper up to 1 is a fraction, and a larger one is a percentage.
    output_raw = _number(raw.get("driveper"))
    percent = None
    if output_raw is not None and 0 <= output_raw <= 100:
        percent = output_raw * 100 if output_raw <= 1 else output_raw
    mode, mode_raw = _mode(raw.get("modetype"))
    drive = Drive(
        output_percent=percent,
        output_raw=output_raw,
        setpoint=_reading(raw.get("setpoint"), _unit(raw.get("degreetype")), raw.get("created"), now, source),
        channel=_channel_number(raw.get("tiedchannel")),
        mode=mode,
        mode_raw=mode_raw,
        lid_paused=_flag(raw.get("lidpaused")),
        observed_at=observed_at,
    )
    return drive, ()


def _mode(value: Any) -> tuple[str, str | None]:
    # ASSUMPTION F-DRIVE-MODE: a string in one endpoint and an integer in the other.
    if isinstance(value, str):
        text = _text(value)
        folded = text.casefold()
        return folded if folded in _MODES else "unknown", text or None
    number = _whole(value, -_ID_MAX)
    return "unknown", None if number is None else str(number)


# --- sessions ---------------------------------------------------------------------------------


def parse_sessions(raw: Any) -> tuple[tuple[Session, ...], tuple[str, ...]]:
    """``sessions.json``, in the order received. ``ended`` None means live."""
    # ASSUMPTION F-SESSIONS: a list with id, title, start_time (or created), end_time, and device_ids or devices.
    if not isinstance(raw, list):
        return (), ("the session list is not a list",)
    sessions: list[Session] = []
    problems: list[str] = []
    for position, record in enumerate(raw, 1):
        where = f"session {position}"
        if not isinstance(record, dict) or (number := _whole(record.get("id"))) is None:
            problems.append(f"{where} was dropped: it has no usable id")
            continue
        started = _time(record.get("start_time")) or _time(record.get("created"))
        if started is None:
            problems.append(f"{where} was dropped: it has no usable start time")
            continue
        ended = _time(record.get("end_time"))
        if ended is None and record.get("end_time") is not None:
            # None would call a finished session live.
            problems.append(f"{where} was dropped: its end time cannot be read")
            continue
        refs = record.get("device_ids")
        if refs is None:
            refs = record.get("devices")
        sessions.append(Session(number, _text(record.get("title")), started, ended, _device_refs(refs)))
    return tuple(sessions), tuple(problems)


def _ref(value: Any) -> str | None:
    """A numeric id or a UUID as a string: what ``Device.numeric_id`` or ``Device.uuid`` is matched against."""
    if isinstance(value, str) and _USABLE_UUID.fullmatch(value):
        return value
    number = _whole(value)
    return None if number is None else str(number)


def _device_refs(value: Any) -> tuple[str, ...]:
    refs: dict[str, None] = {}  # in order, without repeats
    for entry in _list(value):
        ref = _ref(entry.get("uuid")) or _ref(entry.get("id")) if isinstance(entry, dict) else _ref(entry)
        if ref is not None:
            refs[ref] = None
    return tuple(refs)


# --- the chart --------------------------------------------------------------------------------


def parse_chart(raw: Any, *, devices: Sequence[Device] = ()) -> tuple[tuple[Series, ...], tuple[str, ...]]:
    """``sessions/{id}/chart.json``: probe points in degrees F, Drive points in percent, oldest first.

    ``devices`` resolves a series that names its device by numeric id or title and not by UUID.
    """
    # ASSUMPTION F-CHART: a list of objects with device, label, degreetype, x, y, and sometimes channel_id.
    if not isinstance(raw, list):
        return (), ("the chart is not a list",)
    series: list[Series] = []
    problems: list[str] = []
    for position, record in enumerate(raw, 1):
        where = f"chart series {position}"
        if not isinstance(record, dict):
            problems.append(f"{where} was dropped: it is not an object")
            continue
        key = _series_device(record.get("device"), devices)
        if key is None:
            problems.append(f"{where} was dropped: its device is not known")
            continue
        times, values = record.get("x"), record.get("y")
        if not isinstance(times, list) or not isinstance(values, list):
            problems.append(f"{where} was dropped: it has no points")
            continue
        label = _text(record.get("label"))
        channel = _channel_number(record.get("channel_id"))
        kind: Literal["probe", "drive"] = "probe"
        # ASSUMPTION F-CHART-DRIVE: see _DRIVE_LABELS.
        if record.get("channel_id") is None and label.casefold() in _DRIVE_LABELS:
            kind = "drive"
        unit = _unit(record.get("degreetype"))
        if kind == "probe" and unit is None:
            problems.append(f"{where} was dropped: its unit is not known")
            continue
        points = _points(times, values, kind, unit)
        sent_in = unit if kind == "probe" else None
        series.append(Series(device_key=key, label=label, channel=channel, kind=kind, points=points, unit=sent_in))
    return tuple(series), tuple(problems)


def _series_device(value: Any, devices: Sequence[Device]) -> str | None:
    """The device key for a chart's ``device``: a UUID, a numeric id, a title, or an object holding one."""
    if isinstance(value, dict):
        value = value.get("uuid") or value.get("id")
    if isinstance(value, str):
        for device in devices:
            if value.lower() == device.uuid.lower():
                return device.key
        if _UUID_SHAPE.fullmatch(value):
            return device_key(value)
    number = _whole(value)
    matches = [d for d in devices if number is not None and d.numeric_id == number]
    if not matches and isinstance(value, str):
        matches = [d for d in devices if d.title == _text(value)]
    return matches[0].key if len(matches) == 1 else None


def _points(times: list[Any], values: list[Any], kind: str, unit: Unit | None) -> tuple[tuple[float, float], ...]:
    """Pairs of x and y; a pair with a bad half is left out, as are the extras of a longer list."""
    limits = _DEGREES if kind == "probe" else (0.0, 100.0)
    points: list[tuple[float, float]] = []
    for x, y in zip(times, values, strict=False):
        when, value = _number(x, *_EPOCH), _number(y, *limits)
        if when is not None and value is not None:
            points.append((when, value))
    points.sort(key=lambda point: point[0])
    if kind == "drive":
        # ASSUMPTION F-DRIVE-SCALE: judged over the whole series, so a 1 among percentages stays 1 percent.
        if points and max(value for _, value in points) <= 1:
            points = [(when, value * 100) for when, value in points]
    elif unit == "C":
        points = [(when, value * 9 / 5 + 32) for when, value in points]
    return tuple(points)


# --- the notes of a session -------------------------------------------------------------------


def parse_notes(raw: Any, *, device_key_wanted: str | None) -> tuple[tuple[Note, ...], tuple[str, ...]]:
    """The ``notes`` of ``sessions/{id}.json``, oldest first, and those with no time last.

    Only the notes of the wanted device, or that name none; None wants every one. A note's UUID, its device, and its
    session are not kept.
    """
    # ASSUMPTION F-NOTES: a list of objects with note_text, note_time or created, channel, and device, a UUID.
    notes: list[Note] = []
    problems: list[str] = []
    for position, record in enumerate(_list(raw.get("notes") if isinstance(raw, dict) else None), 1):
        where = f"note {position}"
        if not isinstance(record, dict):
            problems.append(f"{where} was dropped: it is not an object")
            continue
        device = record.get("device")
        if device_key_wanted is not None and device not in (None, ""):
            if not isinstance(device, str) or not _UUID_SHAPE.fullmatch(device):
                problems.append(f"{where} was dropped: its device cannot be read")
                continue
            if device_key(device) != device_key_wanted:
                continue
        text, cut = _note_text(record.get("note_text"))
        if not text:
            problems.append(f"{where} was dropped: it has no text")
            continue
        at = _time(record.get("note_time")) or _time(record.get("created"))
        notes.append(Note(text, at, _channel_number(record.get("channel")), cut))
    notes.sort(key=note_order)
    return tuple(notes), tuple(problems)


def note_order(note: Note) -> tuple[bool, float]:
    return note.at is None, 0.0 if note.at is None else note.at.timestamp()


def _note_text(value: Any) -> tuple[str, bool]:
    """One line, without control characters, cut at ``NOTE_MAX``; and whether it was cut."""
    if not isinstance(value, str):
        return "", False
    head = value[: 4 * NOTE_MAX]
    text = _printable(" ".join(head.split())).strip()
    return text[:NOTE_MAX].rstrip(), len(text) > NOTE_MAX or len(value) > len(head)
