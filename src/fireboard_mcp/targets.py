"""The current cook, by readings, and what becomes of a probe target kept here (design, section 6).

The current cook is defined by readings, not by FireBoard's sessions, which end after 30 minutes without data.
``current_cook`` and ``fate`` are pure; ``settle`` applies ``fate`` to the store, and blocks.
"""

from __future__ import annotations

import math
from collections.abc import Container, Mapping
from dataclasses import dataclass
from itertools import pairwise
from statistics import median_low
from typing import Literal

from .models import Points
from .store import Store, Target, utc

NEW_COOK_GAP_S = 4 * 3600  # a longer silence ends a cook for good
ENDED_AFTER_S = 30 * 60  # a longer silence shows the cook as ended; it can still resume
COLDER_F = 40.0  # a food probe back more than this much colder holds new food
TARGET_WAIT_S = 12 * 3600  # a target set before a cook waits this long for it


@dataclass(frozen=True)
class CurrentCook:
    started: float  # Unix seconds of its first reading
    last: float  # of its newest
    active: bool  # False: shown as ended, and it resumes if data returns in time


def current_cook(series: Mapping[int, Points], now: float, food: Container[int]) -> CurrentCook | None:
    """The cook that is on, or that can still resume; None when there is none.

    ``series`` is each channel's readings in degrees F, and ``food`` the channels that are not the pit. A cook
    starts with the first reading after more than 4 hours without any. A shorter silence changes nothing, unless it
    was long enough to show the cook as ended and a food probe comes back more than 40 F colder.
    """
    clean = {
        channel: sorted((at, value) for at, value in points if at <= now and math.isfinite(value))
        for channel, points in series.items()
    }
    times = sorted({at for points in clean.values() for at, _ in points})
    if not times or now - times[-1] > NEW_COOK_GAP_S:
        return None
    started = times[0]
    for before, after in pairwise(times):
        gap = after - before
        if gap > NEW_COOK_GAP_S or (
            gap > ENDED_AFTER_S and any(_colder(clean[c], started, before, after) for c in clean if c in food)
        ):
            started = after
    return CurrentCook(started, times[-1], now - times[-1] <= ENDED_AFTER_S)


def _colder(points: list[tuple[float, float]], started: float, before: float, after: float) -> bool:
    """Whether one probe came back much colder. Three readings on each side, so one bad one decides nothing."""
    old = [value for at, value in points if started <= at <= before][-3:]
    new = [value for at, value in points if at >= after][:3]
    return bool(old and new) and median_low(old) - median_low(new) > COLDER_F


Fate = Literal["keep", "bind", "cook_over", "no_cook"]


def fate(target: Target, cook: CurrentCook | None, newest: float | None, now: float) -> Fate:
    """What becomes of a target: it stays, joins ``cook``, or ends. ``newest`` is the device's newest reading."""
    set_at = target.set_at.timestamp()
    if target.cook_started is not None:
        # A cook's start can move back, when a chart fills in its beginning. Only a later cook starts after it.
        over = cook is None or cook.started > target.cook_started.timestamp() + 1
        return "cook_over" if over else "keep"
    if cook is None:
        if newest is not None and newest >= set_at:  # a cook came and went since it was set
            return "cook_over"
    elif (cook.active or cook.last >= set_at) and cook.started <= set_at + TARGET_WAIT_S:
        return "bind"
    return "no_cook" if now - set_at > TARGET_WAIT_S else "keep"


def settle(
    store: Store, device_key: str, cook: CurrentCook | None, newest: float | None, now: float
) -> list[tuple[Target, Fate]]:
    """Bind and end this device's targets, and return those that ended since this was last asked, each with why."""
    why: dict[int, Fate] = {}
    bind = False
    for target in store.targets(device_key):
        found = fate(target, cook, newest, now)
        if found == "bind":
            bind = True
        elif found != "keep":
            why[target.channel] = found
            store.end_target(target)
    if bind and cook is not None:
        store.bind_targets(device_key, utc(cook.started))  # every waiting one; the expired are ended above
    return [(t, why.get(t.channel, "cook_over")) for t in store.take_ended_targets(device_key)]
