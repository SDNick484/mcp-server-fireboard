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

ASSUMPTIONS: tuple[Assumption, ...] = (
    # One Assumption(...) after another; append new ones at the end.
    Assumption(
        "F-LIMIT-ALL",
        "Logins and writes count toward the limit of 17 calls in 5 minutes, like reads",
        "docs.fireboard.io/app/app-api/ gives one limit for all calls and names no exception",
        "medium",
    ),
    Assumption(
        "F-LIMIT-APP",
        "The FireBoard app and website on the same network do not use up the same limit",
        "our guess: the documentation says only that the limit is per IP address",
        "low",
    ),
    Assumption(
        "F-BLOCK",
        "A call made during a 429 block fails and makes the block longer",
        "docs.fireboard.io/app/app-api/: calls are blocked until the request rate falls below the threshold",
        "medium",
    ),
    Assumption(
        "F-DEVICES",
        "devices.json is a list of objects with uuid, id, title, model or model_name, channel_count, and channels[] "
        "with channel, channel_label, enabled, and last_templog or latest_temps readings of temp, created, and "
        "degreetype",
        "other projects' code, by way of the design, section 3",
        "medium",
    ),
    Assumption(
        "F-PHANTOM",
        "Channel records outside 1 to channel_count, or repeated, are leftovers and can be dropped",
        "another project's report of 165 leftover channels",
        "medium",
    ),
    Assumption(
        "F-SESSIONS",
        "sessions.json is a list with id, title, start_time or created, end_time (null means live), and device_ids "
        "or devices holding numeric ids or UUIDs; at the 24 hour rollover end_time is set on the old session and the "
        "new one, on the same device, starts within 10 minutes of it; the list holds every session and not one page",
        "other projects' code",
        "medium",
    ),
    Assumption(
        "F-CHART",
        "chart.json is one object per channel with device, label, degreetype, x (Unix seconds), y, and sometimes "
        "channel_id, which is the channel number",
        "other projects' code; what channel_id holds is a guess",
        "medium",
    ),
    Assumption(
        "F-ALERT",
        "A channel's alerts are a list of temp_min, temp_max, and enabled in the channel's unit, and an enabled "
        "temp_max on a food probe is the temperature the person is waiting for",
        "other projects' code for the shape; the meaning is our own guess",
        "low",
    ),
    Assumption(
        "F-BATTERY",
        "last_battery_reading is a fraction or a percentage, told apart by its size",
        "our own guess",
        "low",
    ),
    Assumption(
        "F-DRIVE-EMPTY",
        "drivelog.json answers {} when there is no Drive, its log is stale, or possibly when the Drive is idle",
        "another project's code",
        "medium",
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
    ),
    Assumption(
        "F-CHART-LIVE",
        "The chart of a live session is up to date within a few minutes and holds the session from its start",
        "our own guess; the design, section 2",
        "low",
    ),
)

BY_ID = by_id(ASSUMPTIONS)


def unverified(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Not checked on hardware yet."""
    return _unverified(assumptions)


def contradicted(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Checked on hardware and found wrong."""
    return _contradicted(assumptions)
