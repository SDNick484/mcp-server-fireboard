"""fireboard_get_status: what is set up, how the devices are now, and what the server may do.

It always answers: with nothing configured, with a broken state file, and while FireBoard refuses calls. The only
error it raises is for a device name that matches nothing, or two devices.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, NotRequired

from pydantic import Field
from typing_extensions import TypedDict

from .. import ble, drive, reads
from ..app import get_settings, get_source, mcp
from ..config import Cooker
from ..errors import FireBoardError
from ..models import Device, Snapshot
from ..remote import tier
from ..store import DRIVE_LOCK_S, StateUnavailable
from ..tools import READ_ONLY

NOT_CONFIGURED = (
    "No FireBoard token is configured. Run mcp-server-fireboard login in a terminal, or set FIREBOARD_TOKEN, "
    "then restart. The README has the settings."
)


class CookerProfile(TypedDict):
    name: str
    type: str  # kettle, kamado, or other
    channel: int  # the channel its pit probe is plugged into
    device: str | None
    minimum_f: int
    maximum_f: int
    max_increase_f: int
    max_fan_percent: int
    advice: str


class Probe(TypedDict):
    channel: int
    label: str
    enabled: bool
    reading: reads.ReadingOut | None  # None: unplugged, or the device is not reporting


class Pit(TypedDict):
    channel: int
    rule: reads.PitRule


class DriveOut(TypedDict):
    mode: str  # off, auto, manual, or unknown
    mode_raw: str | None
    setpoint: float | None
    unit: reads.Unit  # of the setpoint
    channel: int | None  # the control probe
    output_percent: float | None  # the fan
    output_raw: float | None
    lid_paused: bool | None
    observed_at: str | None
    age_seconds: int | None


class DeviceOut(TypedDict):
    title: str
    key: str
    model: str | None
    online: bool  # a reading in the last 5 minutes
    last_reading_at: str | None
    unit: reads.Unit
    probes: list[Probe]
    pit: Pit | None  # which probe is the pit, and which rule said so
    drive: DriveOut | None  # None: idle or not connected
    battery_percent: float | None


class BudgetOut(TypedDict):
    used: int  # in the last 5 minutes, by every process on this state directory
    left: int  # how many more a read may make now
    blocked_until: str | None  # FireBoard refused calls: none before this


class LastDriveChange(TypedDict):
    """How far the last target change got, whoever asked for it."""

    cooker: str
    device_key: str
    target: float
    unit: reads.Unit
    step: str  # the step it reached: sending_target, waiting_for_target, and so on
    outcome: str  # running, interrupted (the server stopped in the middle), or an outcome of the tool
    code: str | None
    channel_command_sent: bool
    at: str
    off_asked_at: str | None  # someone asked for off after that
    summary: str


class Status(reads.Envelope):
    configured: bool  # false: there is no token
    writes_enabled: bool  # FIREBOARD_ALLOW_WRITES; off by default
    dry_run: bool  # true: Drive tools report what they would send and send nothing
    mqtt_configured: bool
    call_budget: int  # FireBoard calls this server may make in 5 minutes
    tracking: bool  # track is running
    devices: list[DeviceOut]
    budget: BudgetOut | None  # None: the state file cannot be read
    cookers: list[CookerProfile]
    last_drive_change: LastDriveChange | None  # None: there was none, or the state file cannot be read
    problems: list[str]  # what is wrong with the configuration or FireBoard's answer, one sentence each
    notes: list[str]  # what else to tell the person
    hint: NotRequired[str]  # only when nothing is configured: what to do


def _profile(cooker: Cooker) -> CookerProfile:
    return {
        "name": cooker.name,
        "type": cooker.type,
        "channel": cooker.channel,
        "device": cooker.device,
        "minimum_f": cooker.minimum_f,
        "maximum_f": cooker.maximum_f,
        "max_increase_f": cooker.max_increase_f,
        "max_fan_percent": cooker.max_fan_percent,
        "advice": cooker.advice,
    }


async def _device(device: Device, snapshot: Snapshot, freshness: reads.Freshness, call: reads.Tally) -> DeviceOut:
    now = freshness.now
    drive = await reads.drive_state(device, snapshot.fetched_at)
    pit = reads.pit_probe(device, snapshot.devices, get_settings().cookers, drive)
    newest = freshness.newest.get(device.key)
    near = await reads.bluetooth(device.key)
    # The newest of each probe, for showing only: the pit, the unit, and what is online go by the cloud's.
    shown = {c.number: reads.freshest(c.reading, near.get(c.number), now) for c in device.channels}
    if any(reading is not None and reading.source == ble.SOURCE for reading in shown.values()):
        call.note(reads.BLUETOOTH_NOTE)
    unit = reads.device_unit(device, drive)
    out: DriveOut | None = None
    if drive is not None:
        at = drive.observed_at
        setpoint = drive.setpoint
        out = {
            "mode": drive.mode,
            "mode_raw": drive.mode_raw,
            "setpoint": None if setpoint is None else setpoint.value,
            "unit": unit if setpoint is None else setpoint.unit,
            "channel": drive.channel,
            "output_percent": None if drive.output_percent is None else round(drive.output_percent, 1),
            "output_raw": drive.output_raw,
            "lid_paused": drive.lid_paused,
            "observed_at": None if at is None else reads.iso(at),
            "age_seconds": None if at is None else max(0, int((now - at).total_seconds())),
        }
    return {
        "title": device.title,
        "key": device.key,
        "model": device.model,
        "online": reads.online(freshness, device.key),
        "last_reading_at": None if newest is None else reads.iso(newest),
        "unit": unit,
        "probes": [
            {
                "channel": c.number,
                "label": c.label,
                "enabled": c.enabled,
                "reading": None if (reading := shown[c.number]) is None else reads.reading_out(reading, now),
            }
            for c in device.channels
        ],
        "pit": None if pit is None else {"channel": pit.channel, "rule": pit.rule},
        "drive": out,
        "battery_percent": None if device.battery_percent is None else round(device.battery_percent),
    }


async def _budget() -> BudgetOut | None:
    try:
        state = await get_source().client.budget.state()
    except StateUnavailable:
        return None
    until = state.blocked_until
    return {
        "used": state.used,
        "left": 0 if until else state.left("read"),
        "blocked_until": None if until is None else reads.iso(until),
    }


_SO_FAR = {
    "running": "It is running now.",
    "confirmed": "The Drive reported the target.",
    "sent_unconfirmed": "FireBoard accepted the target, and the Drive was not seen to apply it.",
    "refused": "The target was not applied.",
}
_NOT_KNOWN = "The target may or may not have been applied."


async def _last_drive_change() -> LastDriveChange | None:
    store = get_source().store
    try:
        change = await asyncio.to_thread(store.last_change)
        off = await asyncio.to_thread(store.last_off)
    except StateUnavailable:
        return None
    if change is None or change.at is None:
        return None
    outcome = change.outcome
    if outcome is None:
        age = (get_source().client.now() - change.at).total_seconds()
        outcome = "running" if age < DRIVE_LOCK_S else "interrupted"
    summary = _SO_FAR.get(outcome, _NOT_KNOWN)
    if outcome == "interrupted" and drive.before_the_target(change.step):
        summary = "It ended before the target was sent."
    elif change.code == "superseded_by_off" and outcome == "refused":
        summary = "Someone asked for off, so it stopped."
    return {
        "cooker": change.cooker,
        "device_key": change.device_key,
        "target": change.target,
        "unit": change.unit,
        "step": change.step,
        "outcome": outcome,
        "code": change.code,
        "channel_command_sent": change.channel_sent,
        "at": reads.iso(change.at),
        "off_asked_at": reads.iso(off[0]) if off is not None and off[0] >= change.at else None,
        "summary": summary,
    }


@mcp.tool(title="Get server status", annotations=READ_ONLY)
@tier("read")
async def fireboard_get_status(
    device: Annotated[
        str | None, Field(description="A device's title or key; leave out for all of them.", max_length=80)
    ] = None,
) -> Status:
    """Returns each FireBoard device (online, probe temperatures, pit probe, Drive fan, battery), the call budget,
    cooker profiles, how far the last change of the Drive target got, and configuration problems.

    Use it when asked "what is the pit, grill, egg, or kettle at?", "is the FireBoard on?", "is the fan or blower
    running?", or "is the FireBoard set up?"; call it first when unsure.

    Temperatures are in each device's own unit, stated with each value; cooker limits are in degrees Fahrenheit.
    data_age_seconds is the age of the newest reading: say so when stale is true. It costs no FireBoard API call
    while track runs, else at most 1, and it always answers. writes_enabled false means nothing is sent to the
    Drive until the person sets FIREBOARD_ALLOW_WRITES=1.
    """
    s = get_settings()
    with reads.counting() as call:
        snapshot: Snapshot | None = None
        try:
            snapshot, freshness = await reads.current()
        except FireBoardError as e:
            freshness = reads.Freshness(get_source().client.now(), "cache", {}, e)
        devices: list[DeviceOut] = []
        problems = list(s.problems)
        if snapshot is not None:
            found = reads.find_devices(snapshot.devices, device)
            freshness = freshness.for_devices(d.key for d in found)
            devices = [await _device(d, snapshot, freshness, call) for d in found]
            problems += [f"FireBoard's answer: {line}." for line in snapshot.problems[:5]]
        if any(d["pit"] is None for d in devices):
            call.note(reads.PIT_HINT)
        if any(d["drive"] is None and d["online"] for d in devices):
            call.note("A device with no Drive state has its Drive idle or not connected.")
        budget = await _budget()
        if budget is None:
            problems.append("The state file in the config directory cannot be read or written.")
        status: Status = {
            # mypy wants the NotRequired hint in what is spread; it is added below.
            **reads.envelope(freshness),  # type: ignore[typeddict-item]
            "configured": s.token is not None,
            "writes_enabled": s.allow_writes,
            "dry_run": s.dry_run,
            "mqtt_configured": s.mqtt_url is not None,
            "call_budget": s.call_budget,
            "tracking": await reads.tracking(),
            "devices": devices,
            "budget": budget,
            "cookers": [_profile(c) for c in s.cookers],
            "last_drive_change": await _last_drive_change(),
            "problems": problems,
            "notes": list(call.notes),
        }
    if s.token is None:
        status["hint"] = NOT_CONFIGURED
    return status
