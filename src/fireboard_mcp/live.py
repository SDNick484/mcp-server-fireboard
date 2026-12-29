"""The rules of the live cook that more than one place shows: ``fireboard_get_cook``, and Home Assistant (``ha.py``).

Both use these, so they never disagree about a finish time or a problem. Pure functions, in degrees F and Unix
seconds; whoever calls them brings the readings, and converts what comes back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from . import analysis, reads, targets
from .config import Cooker
from .errors import FireBoardError
from .models import Channel, Device, Drive, Points
from .store import Target


def fan_maximum(device: Device, devices: tuple[Device, ...], cookers: Sequence[Cooker], channel: int) -> float:
    """The most the fan can read, in percent: the profile's of the cooker whose pit is ``channel``, else 100."""
    for cooker in cookers:
        if cooker.channel != channel:
            continue
        if cooker.device is None:
            if len(devices) == 1:
                return cooker.max_fan_percent
            continue
        try:
            if reads.find_devices(devices, cooker.device)[0].key == device.key:
                return cooker.max_fan_percent
        except FireBoardError:
            continue
    return 100.0


def cook_of(
    device: Device, pit: reads.PitProbe | None, points: Mapping[int, Points], now: float
) -> targets.CurrentCook | None:
    numbers = {c.number for c in device.channels} | set(points)
    return targets.current_cook(points, now, numbers - ({pit.channel} if pit else set()))


def points_of(cook: targets.CurrentCook | None, points: Mapping[int, Points], now: float) -> dict[int, Points]:
    """The readings that belong to the cook."""
    if cook is None:
        return {}
    return {n: [p for p in s if cook.started <= p[0] <= now] for n, s in points.items()}


@dataclass(frozen=True)
class FoodNow:
    """One food probe: what it waits for, and when that may be."""

    target_f: float | None
    target_source: Literal["local", "fireboard_alert"] | None
    rate: analysis.Rate | None
    stalled: bool
    eta: analysis.Eta


def food_now(channel: Channel, points: Points, pit: Points, local: Target | None, now: float) -> FoodNow:
    """``points`` and ``pit`` are the readings of this cook, and ``local`` the target kept by this server."""
    target_f: float | None = None
    source: Literal["local", "fireboard_alert"] | None = None
    if local is not None:
        target_f, source = reads.to_f(local.value, local.unit), "local"
    elif channel.alert_max is not None:
        # ASSUMPTION F-ALERT: it is in the channel's unit. That the person is waiting for it is our choice (design, 7).
        high = reads.to_f(channel.alert_max.value, channel.alert_max.unit)
        if not points or high > points[-1][1]:
            target_f, source = high, "fireboard_alert"
    eta = analysis.eta(points, target_f, pit, now)
    return FoodNow(
        target_f=target_f,
        target_source=source,
        rate=analysis.rate(points, now),
        stalled=eta.reason == "stalled" or analysis.stalled(points, pit, now),
        eta=eta,
    )


def held_setpoint(pit: reads.PitProbe | None, drive: Drive | None) -> float | None:
    """The setpoint, when an active Drive is holding the pit probe to it."""
    if pit is None or drive is None or not reads.drive_active(drive) or not drive.setpoint:
        return None
    return reads.to_f(drive.setpoint.value, drive.setpoint.unit) if drive.channel == pit.channel else None


def problems_now(
    device: Device,
    devices: tuple[Device, ...],
    cookers: Sequence[Cooker],
    pit: reads.PitProbe | None,
    drive: Drive | None,
    *,
    pit_points: Points,
    series: reads.DriveSeries,
    last_reading_at: float | None,
    now: float,
) -> tuple[analysis.Problem, ...]:
    """What is wrong with the device or its pit right now."""
    active = reads.drive_active(drive)
    return analysis.problems(
        now,
        last_reading_at=last_reading_at,
        pit=pit_points if active else (),
        setpoint_f=held_setpoint(pit, drive),
        drive_active=active,
        fan=series.fan,
        fan_max_percent=100.0 if pit is None else fan_maximum(device, devices, cookers, pit.channel),
        lid_pauses=series.lid_pauses,
        battery_percent=device.battery_percent,
    )
