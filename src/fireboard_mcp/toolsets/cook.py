"""fireboard_get_cook: the live cook. fireboard_set_probe_target: a target kept here, never sent to FireBoard.

The current cook is worked out from readings (``targets.py``), and trends from ``analysis.py``, in degrees F.
Every temperature in a result is in the device's own unit, which each device states.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field
from typing_extensions import TypedDict

from .. import analysis, food_safety, reads, targets
from ..app import get_settings, get_source, mcp
from ..errors import FireBoardError
from ..models import Channel, Device, Drive, Points, Snapshot
from ..remote import tier
from ..store import KEEP_HISTORY_S, StateUnavailable, Target, utc
from ..tools import ACT_IDEMPOTENT, READ_ONLY

ALERTS_UNCHANGED = "This target is kept by this server only. FireBoard's own alerts are unchanged."
_STORED_LIST_S = 24 * 3600.0  # set_probe_target only needs names, so a stored list this young will do
_DEVICE = Field(description="A device's title or key.", max_length=80)


class Temperature(TypedDict):
    value: float
    unit: reads.Unit


class EtaOut(TypedDict):
    earliest: str | None  # both None: no estimate, and reason says why
    latest: str | None  # None with an earliest: no upper end
    reason: analysis.EtaReason | None
    explanation: str


class FoodProbe(TypedDict):
    channel: int
    label: str
    temperature: float | None  # the newest reading of this cook
    age_seconds: int | None
    target: float | None
    target_source: Literal["local", "fireboard_alert"] | None
    target_set_as: Temperature | None  # a local target, in the unit the person gave
    food: str | None
    rate_per_hour: float | None
    stalled: bool
    eta: EtaOut
    warnings: list[str]


class PitOut(TypedDict):
    channel: int
    label: str
    rule: reads.PitRule
    temperature: float | None
    age_seconds: int | None
    setpoint: float | None  # None: the Drive is not holding this probe
    fan_percent: float | None
    lid_paused: bool | None
    state: analysis.PitState
    mean: float | None  # these three are of the last 60 minutes
    spread: float | None
    percent_within_band: int | None  # share of the time within 15 F (8.3 C) of the setpoint


class ProblemOut(TypedDict):
    code: analysis.ProblemCode
    message: str


class CookOut(TypedDict):
    title: str | None  # FireBoard's session title, where one is known
    state: Literal["active", "ended"]
    started_at: str
    last_reading_at: str
    elapsed_minutes: int


class Dropped(TypedDict):
    channel: int
    label: str
    target: float
    unit: reads.Unit
    reason: str


class DeviceCook(TypedDict):
    title: str
    key: str
    online: bool
    unit: reads.Unit  # of every temperature, rate (degrees per hour), and spread for this device
    cook: CookOut | None
    reason: str | None  # why there is no cook, or why it is shown as ended
    probes: list[FoodProbe]
    pit: PitOut | None
    pit_reason: str | None
    dropped_targets: list[Dropped]  # ended with their cook, said once
    problems: list[ProblemOut]


class LiveCook(reads.Envelope):
    answered_for: str  # which devices this answers for, and in what order
    devices: list[DeviceCook]
    notes: list[str]


class TargetSet(TypedDict):
    device: str
    device_key: str
    channel: int
    label: str
    target: Temperature | None  # None: cleared
    food: str | None
    applies_to: Literal["this_cook", "next_cook"] | None
    message: str
    warnings: list[str]
    fireboard_alerts: str  # always unchanged
    api_calls_used: int


async def _blocking[T](work: Callable[[], T]) -> T:
    try:
        return await asyncio.to_thread(work)
    except StateUnavailable as e:
        raise FireBoardError("state_unavailable", "The state file cannot be read or written.") from e


def _profile_fan_max(device: Device, devices: tuple[Device, ...], channel: int) -> float:
    for cooker in get_settings().cookers:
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


def _cook_of(
    device: Device, pit: reads.PitProbe | None, points: dict[int, Points], now: float
) -> targets.CurrentCook | None:
    numbers = {c.number for c in device.channels} | set(points)
    return targets.current_cook(points, now, numbers - ({pit.channel} if pit else set()))


async def _title(device: Device, cook: targets.CurrentCook) -> str | None:
    """The title of the newest stored session of this device that overlaps the cook. No call."""
    stored = await _blocking(get_source().store.sessions)
    refs = {device.uuid.lower(), str(device.numeric_id)}
    mine = [
        s
        for s in (stored[0] if stored else ())
        if any(ref.lower() in refs for ref in s.device_refs)
        and s.started.timestamp() <= cook.last + 60
        and (s.ended is None or s.ended.timestamp() >= cook.started)
    ]
    return max(mine, key=lambda s: s.started).title if mine else None


def _ago(seconds: float) -> str:
    if seconds < 7200:
        return f"{int(seconds // 60)} minutes"
    return f"{int(seconds // 3600)} hours" if seconds < 172800 else f"{int(seconds // 86400)} days"


def _why_no_cook(cook: targets.CurrentCook | None, newest: datetime | None, now: float) -> str | None:
    if cook is not None:
        if cook.active:
            return None
        return (
            f"No data for {_ago(now - cook.last)}, so the cook is shown as ended. It resumes if data returns "
            "within 4 hours of the last reading."
        )
    if newest is None:
        return "No cook: no reading is stored for this device. It may be off or offline, or have no probe plugged in."
    return (
        f"No cook now: the last reading was {_ago(now - newest.timestamp())} ago, and a cook can resume only "
        "within 4 hours."
    )


def _warnings(target: float, unit: reads.Unit, food: str) -> list[str]:
    """What the USDA table says about a target for this food. It never calls anything safe."""
    row = food_safety.safe_minimum(food)
    if row is None:
        return ["This food is not in the USDA table here, so the target has not been checked against any minimum."]
    if row.temperature_f is None:
        return [f"The USDA gives no temperature for this food ({row.food}). {row.note}"]
    minimum = reads.from_f(row.temperature_f, unit)
    if target >= minimum:
        return []
    rest = f", with a rest of {row.rest_minutes} minutes" if row.rest_minutes else ""
    return [f"This target is below the USDA safe minimum of {minimum:g} {unit} for {row.food}{rest}."]


def _probe(
    channel: Channel,
    points: Points,
    pit: Points,
    local: Target | None,
    unit: reads.Unit,
    now: float,
) -> FoodProbe:
    last = points[-1] if points else None
    target_f: float | None = None
    source: Literal["local", "fireboard_alert"] | None = None
    if local is not None:
        target_f, source = reads.to_f(local.value, local.unit), "local"
    elif channel.alert_max is not None:
        # ASSUMPTION F-ALERT: an enabled alert's upper limit on a food probe is what the person is waiting for.
        high = reads.to_f(channel.alert_max.value, channel.alert_max.unit)
        if last is None or high > last[1]:
            target_f, source = high, "fireboard_alert"
    eta = analysis.eta(points, target_f, pit, now)
    explanation = eta.basis
    if eta.reason == "no_target":
        explanation += " Set one with fireboard_set_probe_target."
    rate = analysis.rate(points, now)
    return {
        "channel": channel.number,
        "label": channel.label,
        "temperature": None if last is None else reads.from_f(last[1], unit),
        "age_seconds": None if last is None else max(0, int(now - last[0])),
        "target": None if target_f is None else reads.from_f(target_f, unit),
        "target_source": source,
        "target_set_as": None if local is None else {"value": local.value, "unit": local.unit},
        "food": None if local is None else local.food,
        "rate_per_hour": None if rate is None else reads.rate_from_f(rate.f_per_hour, unit),
        "stalled": eta.reason == "stalled" or analysis.stalled(points, pit, now),
        "eta": {
            "earliest": None if eta.earliest is None else reads.iso(eta.earliest),
            "latest": None if eta.latest is None else reads.iso(eta.latest),
            "reason": eta.reason,
            "explanation": explanation,
        },
        "warnings": [] if local is None or local.food is None else _warnings(local.value, local.unit, local.food),
    }


_DROPPED: dict[targets.Fate, str] = {
    "cook_over": "Its cook is over.",
    "no_cook": "No cook began within 12 hours of when it was set.",
}


async def _device(device: Device, snapshot: Snapshot, freshness: reads.Freshness) -> DeviceCook:
    store = get_source().store
    now = freshness.now.timestamp()
    drive: Drive | None = await reads.drive_state(device, snapshot.fetched_at)
    pit = reads.pit_probe(device, snapshot.devices, get_settings().cookers, drive)
    unit = reads.device_unit(device, drive)
    # The whole of what is kept, to find where the cook began; only the live chart can add to it.
    points = await reads.history(device.key, utc(now - KEEP_HISTORY_S))
    newest = await _blocking(lambda: store.newest_reading(device.key))
    cook = _cook_of(device, pit, points, now)
    of_cook = {} if cook is None else {n: [p for p in s if cook.started <= p[0] <= now] for n, s in points.items()}

    stamp = None if newest is None else newest.timestamp()
    ended = await _blocking(lambda: targets.settle(store, device.key, cook, stamp, now))
    local = {t.channel: t for t in await _blocking(lambda: store.targets(device.key))}

    labels = {c.number: c.label for c in device.channels}
    pit_points: Points = () if pit is None else of_cook.get(pit.channel, ())
    probes = [
        _probe(c, of_cook.get(c.number, []), pit_points, local.get(c.number), unit, now)
        for c in device.channels
        if (pit is None or c.number != pit.channel) and (c.reading or of_cook.get(c.number) or c.number in local)
    ]

    active = reads.drive_active(drive)
    series = await reads.drive_series(device.key, utc(now if cook is None else cook.started))
    setpoint_f: float | None = None
    if pit is not None and drive is not None and active and drive.setpoint and drive.channel == pit.channel:
        setpoint_f = reads.to_f(drive.setpoint.value, drive.setpoint.unit)
    fan_max = 100.0 if pit is None else _profile_fan_max(device, snapshot.devices, pit.channel)
    found = analysis.problems(
        now,
        last_reading_at=stamp,
        pit=pit_points if active else (),
        setpoint_f=setpoint_f,
        drive_active=active,
        fan=series.fan,
        fan_max_percent=fan_max,
        lid_pauses=series.lid_pauses,
        battery_percent=device.battery_percent,
    )

    pit_out: PitOut | None = None
    if pit is not None:
        held = analysis.stability(pit_points, setpoint_f, now, series.lid_pauses)
        last = pit_points[-1] if pit_points else None
        fan = drive.output_percent if drive is not None else None
        pit_out = {
            "channel": pit.channel,
            "label": labels.get(pit.channel, ""),
            "rule": pit.rule,
            "temperature": None if last is None else reads.from_f(last[1], unit),
            "age_seconds": None if last is None else max(0, int(now - last[0])),
            "setpoint": None if setpoint_f is None else reads.from_f(setpoint_f, unit),
            "fan_percent": None if fan is None else round(fan, 1),
            "lid_paused": None if drive is None else drive.lid_paused,
            "state": held.state,
            "mean": None if held.mean_f is None else reads.from_f(held.mean_f, unit),
            "spread": None if held.spread_f is None else reads.rate_from_f(held.spread_f, unit),
            "percent_within_band": None if held.share_within is None else round(100 * held.share_within),
        }

    out: CookOut | None = None
    if cook is not None:
        out = {
            "title": await _title(device, cook),
            "state": "active" if cook.active else "ended",
            "started_at": reads.iso(utc(cook.started)),
            "last_reading_at": reads.iso(utc(cook.last)),
            "elapsed_minutes": int(((now if cook.active else cook.last) - cook.started) // 60),
        }
    return {
        "title": device.title,
        "key": device.key,
        "online": reads.online(freshness, device.key),
        "unit": unit,
        "cook": out,
        "reason": _why_no_cook(cook, newest, now),
        "probes": probes,
        "pit": pit_out,
        "pit_reason": None if pit is not None else reads.PIT_HINT,
        "dropped_targets": [
            {
                "channel": t.channel,
                "label": labels.get(t.channel, ""),
                "target": t.value,
                "unit": t.unit,
                "reason": _DROPPED[why],
            }
            for t, why in ended
        ],
        "problems": [{"code": p.code, "message": p.message} for p in found],
    }


@mcp.tool(title="Get the live cook", annotations=READ_ONLY)
@tier("read")
async def fireboard_get_cook(
    device: Annotated[str | None, _DEVICE] = None,
) -> LiveCook:
    """Returns the live cook on each device: elapsed time, each food probe's temperature, target, rate, stall,
    and estimated finish as a range, the pit's temperature, setpoint, stability, and fan, and what is wrong.

    Use it when asked "how's the brisket doing?", "when will it be done?", "is it stalled?", or "is the pit,
    grill, egg, or kettle holding?".

    Temperatures are in each device's unit, stated as unit; rates are degrees per hour. data_age_seconds is the
    age of the newest reading: say so when stale is true. An eta with no times has a reason: give it, and do not
    guess. It costs no FireBoard API call while track runs, else up to 3 (devices, sessions, and the live chart),
    and one more chart call for each other device that is cooking.
    """
    with reads.counting() as call:
        snapshot, freshness = await reads.current()
        found = reads.find_devices(snapshot.devices, device)
        freshness = freshness.for_devices(d.key for d in found)
        try:
            devices = [await _device(d, snapshot, freshness) for d in found]
        except StateUnavailable as e:  # history is read by reads.py, which lets this through
            raise FireBoardError("state_unavailable", "The state file cannot be read or written.") from e
        devices.sort(key=lambda d: d["cook"] is None or d["cook"]["state"] != "active")
        cooking = [d for d in devices if d["cook"] is not None and d["cook"]["state"] == "active"]
        if not devices:
            call.note("The account has no devices.")
        unread = any(d["probes"] and all(p["rate_per_hour"] is None for p in d["probes"]) for d in cooking)
        if unread and not await reads.tracking():
            call.note(
                "Trends need history: a rate or a finish time needs 10 minutes of unbroken readings. They come "
                "from track, which is not running, or from FireBoard's live chart, which has too few here."
            )
        if device is not None and devices:
            answered = "The device that was named."
        elif len(devices) == 1:
            answered = "The only device."
        else:
            answered = f"All {len(devices)} devices, with the {len(cooking)} that are cooking first."
        return {
            **reads.envelope(freshness),
            "answered_for": answered,
            "devices": devices,
            "notes": list(call.notes),
        }


@mcp.tool(title="Set a probe's target", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def fireboard_set_probe_target(
    probe: Annotated[str | int, Field(description="The probe's exact label, or its channel number.")],
    target: Annotated[
        float | None,
        Field(description="The temperature to reach; null clears the target.", ge=0, le=1000, allow_inf_nan=False),
    ],
    unit: Annotated[Literal["F", "C"], Field(description="The unit of target: F or C.")],
    food: Annotated[
        str | None,
        Field(
            description="What is on the probe, such as brisket or chicken, to check the USDA minimum.", max_length=60
        ),
    ] = None,
    device: Annotated[str | None, _DEVICE] = None,
) -> TargetSet:
    """Returns the probe's new target, which cook it belongs to, and any USDA warning. The target is kept by this
    server for finish times; it does not change FireBoard's own alerts, and nothing is sent to FireBoard.

    Use it when someone says "the brisket is done at 203", "tell me when the pork will be done at 95 C", or "clear
    the chicken's target". The probe and device must be named exactly.

    target is in the unit given. It uses the stored device list, so it has no reading to age, and it costs no
    FireBoard API call, or 1 when that list is over a day old or missing. The target lasts as long as the current
    cook; one set before a cook waits up to 12 hours for it.
    """
    with reads.counting() as call:
        snapshot, freshness = await reads.current(max_age_s=_STORED_LIST_S)
        found, channel = reads.probe_for_write(snapshot.devices, probe, device)
        store = get_source().store
        now = freshness.now.timestamp()
        drive = await reads.drive_state(found, snapshot.fetched_at)
        pit = reads.pit_probe(found, snapshot.devices, get_settings().cookers, drive)
        warnings: list[str] = []
        applies: Literal["this_cook", "next_cook"] | None = None
        if target is None:
            had = await _blocking(lambda: store.clear_target(found.key, channel.number))
            message = "The target is cleared." if had else "That probe had no target kept here."
            food = None
        else:
            food = food.strip() or None if food else None
            points: dict[int, list[tuple[float, float]]] = await _blocking(
                lambda: store.history(found.key, utc(now - KEEP_HISTORY_S))
            )
            cook = _cook_of(found, pit, dict(points), now)
            # A cook that is shown as ended may give way to a new one, so the target waits to see which.
            started = utc(cook.started) if cook is not None and cook.active else None
            kept = Target(found.key, channel.number, target, unit, food, freshness.now, started)
            await _blocking(lambda: store.save_target(kept))
            applies = "next_cook" if started is None else "this_cook"
            message = (
                "The target is set for the current cook."
                if started
                else "The target is set. It waits up to 12 hours for a cook, or for the last one to resume."
            )
            if food:
                warnings = _warnings(target, unit, food)
            if pit is not None and pit.channel == channel.number:
                warnings.append("This is the pit probe, which gets no finish time.")
        return {
            "device": found.title,
            "device_key": found.key,
            "channel": channel.number,
            "label": channel.label,
            "target": None if target is None else {"value": target, "unit": unit},
            "food": food,
            "applies_to": applies,
            "message": message,
            "warnings": warnings,
            "fireboard_alerts": ALERTS_UNCHANGED,
            "api_calls_used": call.calls,
        }
