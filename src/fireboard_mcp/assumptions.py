"""Every FireBoard behavior this server relies on, and whether real hardware has confirmed it.

Each entry has an id (``F-...``, from the design's section 3) that:
  - code cites next to where it depends on it (``# ASSUMPTION F-...``),
  - README's verification table lists with its confidence and status,
  - HARDWARE_VALIDATION.md lists under the step that confirms it.

tests/test_assumptions.py fails if the three drift apart. To record a hardware result, change ``status``
to "hardware-verified" (or "hardware-contradicted") and say what was seen in ``note``.

Only the list is about FireBoard. The record, its statuses, and the queries come from the shared
``registry.py``. Confidence is about the claim, judged from its source:
  high   - read directly in FireBoard's documentation or in code that implements it
  medium - read in another project's code, or depends on things we cannot see
  low    - our own guess
"""

from __future__ import annotations

from collections.abc import Iterable

from .registry import Assumption, by_id, doctor_lines
from .registry import contradicted as _contradicted
from .registry import unverified as _unverified

__all__ = ["ASSUMPTIONS", "BY_ID", "Assumption", "contradicted", "doctor_lines", "unverified"]

# What each run was, once. A note begins with its run.
_RUN_1 = (
    "2026-12-25, FireBoard 2 Drive (FBX2D), version 4.2.34, with no Drive fan and two probes, driven by this "
    "repo's command line from a Linux laptop, with a person at the device: "
)
_RUN_2 = (
    "2026-12-26 and 27, the same device, version, and probes, left on, driven the same way with reads only, and the "
    "person away with the app on a phone: "
)
_RUN_3 = "2026-12-28, the same device and probes, still left on, driven the same way with reads only: "
_RUN_4 = "2026-12-29, the same device and probes, driven the same way with reads only, with a person at the device: "

ASSUMPTIONS: tuple[Assumption, ...] = (
    # One Assumption(...) after another; append new ones at the end.
    Assumption(
        "F-LIMIT-ALL",
        "Logins and writes count toward the limit of 17 calls in 5 minutes, like reads",
        "docs.fireboard.io/app/app-api/ gives one limit for all calls and names no exception",
        "medium",
        note=_RUN_4
        + "not settled, because no limit was met. 21 reads of devices.json with curl, 20 of them within 3 seconds, "
        "were all answered with 200, and the documentation allows 17. So the limit is not strictly held at 17 in 5 "
        "minutes, or not for such a burst. What the real one is was not looked for. No login or write was sent.",
    ),
    Assumption(
        "F-LIMIT-APP",
        "The FireBoard app and website on the same network do not use up the same limit",
        "our guess: the documentation says only that the limit is per IP address",
        "low",
        note=_RUN_4
        + "not settled. The person used the app on the same WiFi for 4 minutes, over 20 screens, and then 21 reads "
        "were all answered. That says nothing about sharing, because no limit was met at all (F-LIMIT-ALL).",
    ),
    Assumption(
        "F-BLOCK",
        "A call made during a 429 block fails and makes the block longer",
        "docs.fireboard.io/app/app-api/: calls are blocked until the request rate falls below the threshold",
        "medium",
        note=_RUN_4 + "not settled. There was no 429 to try it with (F-LIMIT-ALL).",
    ),
    Assumption(
        "F-DEVICES",
        "devices.json is a list of objects with uuid, id, title, model or model_name, channel_count, and channels[] "
        "with channel, channel_label, enabled, and last_templog or latest_temps readings of temp, created, and "
        "degreetype; an empty channel has no last_templog and no degreetype",
        "other projects' code, by way of the design, section 3",
        "medium",
        status="hardware-verified",
        note=_RUN_1
        + "every field was there with these names and types, model and model_name both, and the readings in "
        "last_templog and latest_temps. The temperatures were the ones on the screen, as the person read it: "
        "the same in C, and in F but for a probe that was still warming up. The part about an empty channel was "
        "added after this run. One device on the account; no other model tried.",
    ),
    Assumption(
        "F-PHANTOM",
        "Channel records outside 1 to channel_count, or repeated, are leftovers and can be dropped",
        "another project's report of 165 leftover channels",
        "medium",
        note=_RUN_1
        + "nothing to drop was seen. The device had exactly 6 channel records, 1 to 6, all enabled, also the "
        "empty ones. It takes an account that has leftovers to settle this.",
    ),
    Assumption(
        "F-SESSIONS",
        "sessions.json is a list with id, title, start_time and created, end_time (null means live), and device_ids "
        "holding the UUID of each device; after about 24 hours end_time is set on the session, and a new one starts "
        "on the same device within 20 minutes",
        "other projects' code",
        "medium",
        status="hardware-verified",
        note=_RUN_1
        + "the field names are right, a live session has a null end_time, and device_ids holds UUIDs. The session "
        "went on after the device was off for about 7 minutes. "
        + _RUN_2
        + "the first session got an end_time 23 hours, 56 minutes, and 48 seconds after its start, and the next one "
        "began 5 minutes and 19 seconds later, on the same device. The next rollover came after 24 hours, 3 minutes, "
        "and 37 seconds, with a pause of 4 minutes and 29 seconds. The first one's chart held its whole day. "
        + _RUN_3
        + "the third rollover came after 23 hours, 59 minutes, and 31 seconds, with a pause of 9 minutes and 11 "
        "seconds. The claim used to say 10 minutes, which left 49 seconds to spare, so it and the server now say 20. "
        "The server showed the four sessions as one cook. Not seen: numeric device ids or a devices field, which "
        "other projects' code reads and the parser still accepts, and one session with two devices.",
    ),
    Assumption(
        "F-CHART",
        "chart.json is one object per channel that had a reading, with device, label, degreetype, x (Unix seconds), y, "
        "and sometimes channel_id, which is the channel number. It is thinned to under 300 points, so in a session "
        "of a day they are about 5 minutes apart",
        "other projects' code; what channel_id holds is a guess",
        "medium",
        status="hardware-verified",
        note=_RUN_1
        + "both probes had an object with these fields, device was the UUID, and channel_id was 1 and 2. The four "
        "empty channels had none; the claim used to say one object per channel. All of a chart is in the unit "
        "that the device is set to now, also the part recorded in the other unit. A chart with no channel_id "
        "was not seen. "
        + _RUN_2
        + "the usual step was 60 seconds up to 5 hours, 120 at 8 and 10, 180 at 12, 185 at 16, 245 at 20, and 305 "
        "at 23 and in the finished session, with 250 to 299 points from 5 hours on. The claim about thinning was added "
        "then. A short peak can be missing: 85 F, held for seconds, was not in the chart a day later.",
    ),
    Assumption(
        "F-ALERT",
        "A channel's alerts are a list of temp_min, temp_max, and enabled, with the numbers in the unit that the "
        "device is set to now, and an enabled alert goes off when the probe is over its temp_max",
        "other projects' code for the shape; the meaning is our own guess",
        "low",
        status="hardware-verified",
        note=_RUN_1 + "an alert at 150 F set in the app had this shape. When the device was changed to C the number "
        "stayed 150.0, the app then showed 150 C, and this server read 150 C too; back in F, the app showed 150 "
        "F. So the number is relabeled and not converted. "
        + _RUN_2
        + "with one alert at 67 F, the phone got 'High Temp: 67.1' within about 2 minutes of the first 67.0 that this "
        "server read, and no earlier one was reported. An alert of 64 F seems to have come again 30 minutes "
        "after it was passed, its minutes_repeat. The alert went over to the new session at the rollover. The "
        "device's own degreetype is no unit for an alert: it still said C a day after the change back to F. "
        + _RUN_4
        + "with the device in C and an alert at 26, the phone got 'High Temp: 26.8', '30.1', and '29.0', each with the "
        "probe over 26 C. None came in the 12 minutes that it was at 19 to 24 C, which is over 26 F. The last came "
        "within 2 minutes of passing 26, and about 16 minutes after the one before, so an alert that went off is "
        "ready again once the probe is under its number. The claim used to add that the alert is what the person is "
        "waiting for. That is this server's choice and nothing FireBoard says, so it is in the design now. Not seen: "
        "temp_min, and several alerts on one channel going off.",
    ),
    Assumption(
        "F-BATTERY",
        "last_battery_reading is a fraction of a full battery, from 0 to 1",
        "our own guess",
        "low",
        status="hardware-verified",
        note=_RUN_1
        + "0.129 about 8 minutes after the app showed 11%, then 0.155, 0.181, 0.320, and 0.324 while it charged. "
        "The claim used to allow a percentage as well, which was not seen. The parser still reads a value over "
        "1 as one. A full battery was not seen.",
    ),
    Assumption(
        "F-DRIVE-EMPTY",
        "drivelog.json answers {} when there is no Drive, its log is stale, or possibly when the Drive is idle",
        "another project's code",
        "medium",
        note=_RUN_1
        + "partial. It answered {} with nothing in the fan port, and with the device off, and last_drivelog was "
        "null both times. Not seen: a Drive that is off, idle, or running.",
    ),
    Assumption(
        "F-DRIVE-SCALE",
        "driveper runs from 0 to 1, and a larger value is already a percentage",
        "another project's code",
        "medium",
    ),
    Assumption(
        "F-DRIVE-MODE",
        "modetype is a string (off, auto, or manual) in one endpoint and an integer of unknown meaning in the "
        "other; the Drive log's other fields are setpoint, tiedchannel, lidpaused, created, and degreetype",
        "other projects' code for the field names and the two types; the three strings are guesses",
        "low",
    ),
    Assumption(
        "F-CHART-DRIVE",
        "With drive=1 the Drive output is a separate series with no channel_id, labeled Drive or Fan",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-DRIVE-NESTED",
        "last_drivelog in devices.json is as fresh as drivelog.json",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-TOKEN",
        "A token lasts until it is revoked, so one that got a 401 never works again",
        "docs.fireboard.io/app/app-api/ documents no expiry",
        "medium",
        note=_RUN_1 + "partial. The token of that day's login still worked 80 hours later, and is still in use. Not "
        "seen: how long it lasts, and whether another login ends it.",
    ),
    Assumption(
        "F-CHART-LIVE",
        "The chart of a live session is up to date within a few minutes and holds the session from its start",
        "our own guess; the design, section 2",
        "low",
        status="hardware-verified",
        note=_RUN_1
        + "with a session 22 minutes old, the first point was at its start_time and the last within 3 seconds of "
        "the newest reading (15 in a later one). A probe plugged in later began when the person had plugged it "
        "in. The same start was there 48 minutes in, after the device had been off for a while. "
        + _RUN_2
        + "up to 23 hours into a session, the chart still began at its start, and its last point was 7 to 232 seconds "
        "old, the oldest where the points were furthest apart (F-CHART).",
    ),
    Assumption(
        "F-WRITE-TARGET",
        "The body with t = fan and a setpoint sets the temperature that the Drive holds",
        "other projects' code",
        "medium",
    ),
    Assumption(
        "F-WRITE-OFF",
        "The same body with a setpoint of 0 stops the fan",
        "other projects' code",
        "medium",
    ),
    Assumption(
        "F-WRITE-CHANNEL",
        "The body with cc changes the channel whose probe the Drive follows, and nothing else",
        "other projects' code",
        "medium",
    ),
    Assumption(
        "F-WRITE-ACK",
        "A 2xx answer to a write means that FireBoard accepted it, not that the device applied it",
        "our reading of the design, section 3: the cloud passes the command on to the device",
        "medium",
    ),
    Assumption(
        "F-WRITE-LAG",
        "A change that the device applied shows in the Drive log within 20 seconds",
        "our own guess, from the app's lag of about 15 seconds",
        "low",
    ),
    Assumption(
        "F-WRITE-UNIT",
        "The device reads a setpoint in the unit it is set to",
        "one project's code says so, and the others do not say",
        "low",
    ),
    Assumption(
        "F-WRITE-ORDER",
        "The device gets commands in the order in which FireBoard accepted them",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-OFF-REARM",
        "After off, the old setpoint does not come back by itself",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-PROGRAM",
        "A target sent during a Drive Program behaves as it does without one",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-OFFLINE",
        "The fan keeps following its setpoint when WiFi drops",
        "docs.fireboard.io/bluetooth/bluetooth-faq/: without WiFi the device still runs the fan",
        "medium",
    ),
    Assumption(
        "F-UNPLUG",
        "Pulling the control probe while the fan is running stops the fan",
        "docs.fireboard.io/drive/: without a probe in the control channel the fan speed is 0%",
        "medium",
    ),
    Assumption(
        "F-SESSIONS-ALL",
        "sessions.json holds every session of the account, and not only the first page of them",
        "other projects' code",
        "medium",
        note=_RUN_2
        + "partial. The list and the app agreed when there were two sessions. "
        + _RUN_3
        + "it held all four that this device had made. The answer is a bare list, with no count and no link to more. "
        "It takes an account with a long list of sessions to settle this.",
    ),
    Assumption(
        "F-BLE-READING",
        'A Bluetooth reading is one JSON object in one notification, with date ("YYYY-MM-DD HH:MM:SS UTC"), temp, '
        "channel, and degreetype as numbers, 1 for Celsius and 2 for Fahrenheit",
        "the hardware run of 2026-12-25 (HARDWARE_VALIDATION.md, step 6 results); degreetype 1 is what the cloud uses",
        "medium",
        note="Fahrenheit messages in this form were seen on 2026-12-25. Celsius was not.",
    ),
    Assumption(
        "F-BLE-LINK",
        "Over Bluetooth, one characteristic of FireBoard's own service sends every reading, each whole in one "
        "notification, to a client that subscribes at once and does not pair, and the device keeps its address",
        "the hardware run of 2026-12-25 (HARDWARE_VALIDATION.md, step 6 results), with BlueZ's own tools",
        "medium",
        note="2026-12-25: a client that subscribed to nothing was dropped after about 21 seconds. One that subscribed "
        "at once held for 25 minutes, with no gap over 9 seconds, and messages of about 82 bytes came whole. Not seen: "
        "this repo's ble command on a real device, and the same address on another day.",
    ),
    Assumption(
        "F-BLE-DRIVE",
        "The Drive fan keeps following its setpoint, and WiFi uploads go on, while a client is connected over "
        "Bluetooth",
        "our guess: the control loop is on the device; the uploads were seen in the hardware run of 2026-12-25",
        "low",
        note="2026-12-25, with nothing in the fan port: WiFi uploads went on through a connection of 25 minutes. The "
        "fan was not there to be seen. Until it is, the ble command must not be used with a Drive running.",
    ),
    Assumption(
        "F-ALERT-OFF",
        "While a device is off, or has no probe, a chart fetched then is in the unit that its alerts are in",
        "our guess, from what F-CHART and F-ALERT showed with the device on: both follow the unit it is set to now",
        "low",
        note="Not seen: a chart fetched while the device was off, soon after a change of unit. The device's own "
        "degreetype was a day behind such a change, so a chart could be behind too.",
    ),
    Assumption(
        "F-NOTES",
        "sessions/{id}.json has the notes that a person wrote in the app as notes, a list of objects with note_text, "
        'note_time and created ("YYYY-MM-DDTHH:MM:SSZ"), updated, channel, media, session_id, device (the UUID of '
        "the device), and note_uuid; a session without notes has no such field, and sessions.json never has it",
        "one note on a real FireBoard 2 Drive",
        "medium",
        note="2026-12-30, the same device, one note on one live session, read once from the cloud: the detail had it "
        "in this form, with updated null, channel 1, media an empty list, and note_time equal to created. "
        "sessions.json did not have it: its description stayed FireBoard's own 'Auto-created session', and "
        "share_remarks was null or empty. Eight details of sessions without notes, from 2026-12-25 on, had no notes "
        "field at all. Not seen: several notes, an edited note, a note with a picture, a note "
        "without a channel, a note on a finished session, and the order of the list.",
    ),
)

BY_ID = by_id(ASSUMPTIONS)


def unverified(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Not checked on hardware yet."""
    return _unverified(assumptions)


def contradicted(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Checked on hardware and found wrong."""
    return _contradicted(assumptions)
