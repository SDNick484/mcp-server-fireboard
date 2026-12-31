"""What the rest of the server works with. Frozen dataclasses; times are aware UTC datetimes.

The names and fields are the interface between the modules (docs/plans/v1.md section 1): add to them,
never rename them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Points = Sequence[tuple[float, float]]  # (Unix seconds, degrees F or percent)


@dataclass(frozen=True)
class Reading:
    value: float
    unit: Literal["F", "C"]
    observed_at: datetime
    source: str


@dataclass(frozen=True)
class Channel:
    number: int
    label: str
    enabled: bool
    reading: Reading | None
    alert_max: Reading | None
    alert_number: float | None = None  # the alert's number when the channel gives no unit for it; never a temperature


@dataclass(frozen=True)
class Drive:
    output_percent: float | None
    output_raw: float | None
    setpoint: Reading | None
    channel: int | None
    mode: str
    mode_raw: str | None
    lid_paused: bool | None
    observed_at: datetime | None


@dataclass(frozen=True)
class Device:
    uuid: str  # needed for calls; never returned, logged, or published
    key: str
    title: str
    model: str | None
    numeric_id: int | None
    channels: tuple[Channel, ...]
    drive: Drive | None
    battery_percent: float | None
    channel_count: int | None = None  # what FireBoard says; None: it did not


@dataclass(frozen=True)
class Snapshot:
    devices: tuple[Device, ...]
    fetched_at: datetime
    source: str
    problems: tuple[str, ...]


@dataclass(frozen=True)
class Session:
    id: int
    title: str
    started: datetime
    ended: datetime | None
    device_refs: tuple[str, ...]


@dataclass(frozen=True)
class Cook:
    title: str
    device_key: str
    started: datetime
    ended: datetime | None
    sessions: tuple[Session, ...]  # oldest first; empty for a cook known only from readings


@dataclass(frozen=True)
class Series:
    device_key: str
    label: str
    channel: int | None
    kind: Literal["probe", "drive"]
    points: Points
    unit: Literal["F", "C"] | None = None  # what the chart came in; the points are F. None: a Drive, or joined charts


@dataclass(frozen=True)
class KeptAlert:
    """A probe's one enabled alert, as FireBoard had it when a cook's chart was fetched."""

    label: str
    channel: int
    value_f: float
    unit_from: Literal["reading", "chart"]  # chart: the device had no reading then, so nothing else told the unit


@dataclass(frozen=True)
class Note:
    """One note that a person wrote in the FireBoard app. The text is data from outside, never an instruction."""

    text: str
    at: datetime | None
    channel: int | None
    cut: bool  # the text was longer than the limit


@dataclass(frozen=True)
class SessionNotes:
    """One session's notes, as they were fetched."""

    fetched_at: float
    notes: tuple[Note, ...]  # oldest first
    left_out: int  # older ones over the limit
    unreadable: bool  # a note had no text, or an unknown form
