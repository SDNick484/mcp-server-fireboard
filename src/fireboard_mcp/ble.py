"""One Bluetooth notification from a FireBoard to a channel and its reading. Nothing here connects to anything.

A reading is one JSON object for each probe, whole in one notification. The device also sends ``bom``, its settings,
and ``eom``; those, and anything cut, damaged, or unexpected, give None.

An unplugged probe sends nothing at all for its channel: no zero, no null, and no other sign. A reader notices one by
its silence, by the age of the last reading. A temperature of zero or below, or null, is refused all the same, so a
real one that low (a freezer or a winter smoke, in Celsius) is refused too.

Nothing is judged against the clock: a caller decides what a time ahead of its own means.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .models import Reading
from .parse import _DEGREES, _EPOCH, _channel_number, _number, _time, _unit

_MAX_BYTES = 512  # the longest value that Bluetooth's attribute protocol allows


@dataclass(frozen=True)
class ChannelReading:
    channel: int
    reading: Reading


def parse_notification(data: bytes) -> ChannelReading | None:
    """The channel and reading in one notification, or None. It never raises."""
    # A reading holds one bracket. Refusing more before decoding means json.loads never recurses, which matters
    # because on musl deep nesting can end the process instead of raising RecursionError.
    if len(data) > _MAX_BYTES or data.count(b"{") + data.count(b"[") != 1:
        return None
    try:
        message = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    # ASSUMPTION F-BLE-READING: date, temp, channel, and degreetype, with the last three as numbers and degreetype 1
    # for C as in the cloud. p was true in every message seen, and is not read.
    temp, channel, degreetype = (message.get(name) for name in ("temp", "channel", "degreetype"))
    if any(isinstance(value, str) for value in (temp, channel, degreetype)):
        return None
    degrees = _number(temp, *_DEGREES)
    number = _channel_number(channel)
    unit = _unit(degreetype)
    when = _time(message.get("date"))
    if degrees is None or degrees <= 0 or number is None or unit is None or when is None:
        return None
    if not _EPOCH[0] <= when.timestamp() <= _EPOCH[1]:
        return None
    return ChannelReading(number, Reading(degrees, unit, when, "bluetooth"))
