"""What a series says: how fast, whether it stalled, when it may be done, and whether the pit is holding.

Pure functions over ``Points``. Rules for every one of them (design, section 7):
- Temperatures are degrees Fahrenheit and rates are degrees Fahrenheit per hour. Callers convert.
- ``now``, ``last_reading_at``, and the ends of a lid pause are Unix seconds, the clock of the series itself.
  Readings after ``now`` are ignored, so a past moment can be asked about by passing its time.
- A series may be unsorted, hold repeats, or hold NaN. A gap (``is_gap``) splits it, and nothing is worked
  out across the gap.
- Sentences (``basis``, ``message``) carry no temperatures and no names, so they are right in either unit.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from statistics import median, median_low
from typing import Literal

from .models import Points

# --- the numbers, all of them starting values to tune on real cooks -----------------------------
GAP_S = 5 * 60  # a longer silence splits a series, unless the readings around it are as thin
# FireBoard thins the chart of a long session, to a point every 305 seconds after a day (F-CHART), and now and then one
# is missing. There a silence is a gap when it is over this many times the usual step, and always when over THIN_GAP_S.
THIN_STEPS = 2.2
THIN_GAP_S = 12 * 60
STALE_S = 120  # a reading older than this is not the current temperature
WILD_F = 10.0  # a newest reading this far from the median of the last three waits for the next one to agree

RATE_WINDOW_S = 30 * 60
RATE_MIN_SPAN_S = 10 * 60
RATE_MIN_POINTS = 8
RATE_REACH_S = 60 * 60  # how far back a rate may look for those, where the readings are thin
MAX_SLOPE_POINTS = 64  # a window is thinned to this many before slopes are taken: at most 2016 pairs

STALL_LOW_F = 140.0
STALL_HIGH_F = 185.0
STALL_RATE = 4.0  # F per hour: rising less than this is stalled
STALL_WINDOW_S = 40 * 60
STALL_PIT_MARGIN_F = 30.0
FALLING_RATE = -4.0  # F per hour: food below this is falling, and between the two it is flat

ETA_WINDOWS_S = (20 * 60, 40 * 60, 60 * 60)
ETA_CURVE_WINDOW_S = 40 * 60  # the exponential approach is fitted over this
ETA_PIT_WINDOW_S = 20 * 60  # "the pit temperature" is the median over this, so an open lid does not move it
ETA_WIDEN = 0.15
ETA_MIN_WIDTH_S = 10 * 60
ETA_MAX_S = 24 * 3600
STALL_AHEAD_BELOW_F = 150.0  # food under this, with a target over the next, still has its stall to come
STALL_AHEAD_TARGET_F = 175.0

PIT_WINDOW_S = 60 * 60
PIT_BAND_F = 15.0
PIT_TREND_WINDOW_S = 15 * 60
PIT_TREND_RATE = 10.0  # F per hour: a pit moving less than this is flat
PIT_HOLDING_SHARE = 0.75
PIT_SPIKE_F = 50.0  # one reading this far from both its neighbors is a bad reading
RUNAWAY_OVER_F = 40.0
RUNAWAY_WINDOW_S = 10 * 60
RUNAWAY_MIN_POINTS = 5

FAN_MAX_MARGIN = 5.0  # percentage points
FAN_MAX_WINDOW_S = 15 * 60
FAN_GAP_S = 10 * 60  # with three Drives, each one's log is read only every 6 minutes (design, section 5)
BATTERY_LOW_PERCENT = 20.0

MIN_DOWNSAMPLE = 4  # the first, the last, and one time slice's two extremes

# --- what the functions return ------------------------------------------------------------------
EtaReason = Literal[
    "no_target",
    "reached",
    "not_enough_history",
    "stalled",
    "falling",
    "pit_below_target",
    "stale",
    "too_far",
]
PitState = Literal[
    "holding",
    "warming_up",
    "recovering",
    "drifting",
    "runaway",
    "falling",
    "unknown",
]
ProblemCode = Literal[
    "pit_runaway",
    "pit_falling_fan_max",
    "data_stale",
    "control_probe_missing",
    "battery_low",
]
Pauses = Sequence[tuple[float, float]]  # lid pauses as (start, end); one still open ends at ``now``


@dataclass(frozen=True)
class Rate:
    f_per_hour: float
    points: int  # readings it rests on
    span_s: float  # the time they cover


@dataclass(frozen=True)
class Eta:
    """A range, or a reason for none. ``earliest`` without ``latest`` means there is no upper end."""

    earliest: datetime | None
    latest: datetime | None
    reason: EtaReason | None
    basis: str


@dataclass(frozen=True)
class Stability:
    state: PitState
    mean_f: float | None
    spread_f: float | None  # from the 10th to the 90th percentile, so one bad reading does not set it
    share_within: float | None  # share of the time within PIT_BAND_F of the setpoint, 0 to 1


@dataclass(frozen=True)
class Problem:
    code: ProblemCode
    message: str


@dataclass(frozen=True)
class Comparison:
    """Two cooks at the same elapsed time. ``earlier_f`` is None where the earlier one has no reading."""

    elapsed_s: float
    current_f: float
    earlier_f: float | None
    difference_f: float | None


# --- series helpers -----------------------------------------------------------------------------
_Clean = list[tuple[float, float]]


def _clean(points: Points, start: float = -math.inf, end: float = math.inf) -> _Clean:
    """Finite readings from start to end, in time order, one for each time (the last one given wins)."""
    return sorted({t: v for t, v in points if start <= t <= end and math.isfinite(t) and math.isfinite(v)}.items())


def is_gap(times: Sequence[float], i: int) -> bool:
    """Whether the silence before ``times[i]`` is a gap, and not how far apart the readings around it are anyway."""
    step = times[i] - times[i - 1]
    if step <= GAP_S or step > THIN_GAP_S:
        return step > GAP_S
    near = [b - a for part in (times[max(i - 5, 0) : i], times[i : i + 5]) for a, b in pairwise(part)]
    return not near or step > THIN_STEPS * median(near)


def _latest_run(points: Points, now: float, window_s: float) -> _Clean:
    """The unbroken readings that lead up to now: at least window_s of them, where the data goes that far back.

    Empty when the newest is over GAP_S old. A run whose first reading is at or before ``now - window_s``
    covers the whole window.
    """
    run = _clean(points, now - max(window_s, RATE_REACH_S) - THIN_GAP_S, now)
    if not run or now - run[-1][0] > GAP_S:
        return []
    times = [t for t, _ in run]
    for i in range(len(run) - 1, 0, -1):
        if is_gap(times, i):
            return run[i:]
    return run


def _since(run: _Clean, start: float) -> _Clean:
    return [p for p in run if p[0] >= start]


def _level(run: _Clean) -> tuple[float, float]:
    """The current (time, value): the newest reading, or the median of the last three if it is far from it."""
    at, newest = run[-1]
    middle = median_low(v for _, v in run[-3:])
    return at, newest if abs(newest - middle) <= WILD_F else middle


def _thin(run: _Clean, limit: int = MAX_SLOPE_POINTS) -> _Clean:
    """At most ``limit`` points: the median time and value of equal slices of the time."""
    if len(run) <= limit:
        return run
    start, span = run[0][0], run[-1][0] - run[0][0]
    slices: dict[int, _Clean] = {}
    for t, v in run:
        slices.setdefault(min(int((t - start) / span * limit), limit - 1), []).append((t, v))
    return [(median(t for t, _ in s), median(v for _, v in s)) for s in slices.values()]


def _slope(run: _Clean) -> float:
    """Theil-Sen: the median slope of every pair of points, per hour. Needs two points or more."""
    thin = _thin(run)
    return 3600 * median((v2 - v1) / (t2 - t1) for i, (t1, v1) in enumerate(thin) for t2, v2 in thin[i + 1 :])


def _run_rate(run: _Clean, start: float) -> Rate | None:
    used = _since(run, start)
    if len(used) < RATE_MIN_POINTS or used[-1][0] - used[0][0] < RATE_MIN_SPAN_S:
        return None
    return Rate(_slope(used), len(used), used[-1][0] - used[0][0])


def _enough(run: _Clean, start: float) -> float:
    """Where to start for a rate since ``start``: further back when the readings since then are too few for one."""
    return min(start, run[-RATE_MIN_POINTS][0]) if len(run) >= RATE_MIN_POINTS else start


def _pit_level(pit: Points, now: float, window_s: float) -> float | None:
    used = _since(_latest_run(pit, now, window_s), now - window_s)
    return median(v for _, v in used) if used else None


# --- food ---------------------------------------------------------------------------------------
def rate(points: Points, now: float, window_s: float = RATE_WINDOW_S) -> Rate | None:
    """How fast it changes, over the readings since the last gap. None without 10 minutes and 8 readings."""
    run = _latest_run(points, now, window_s)
    return _run_rate(run, _enough(run, now - window_s))


def _stall_range(food_f: float, pit_f: float | None) -> bool:
    """Whether slow food here would be a stall. An unknown pit counts as hot: assume the stall."""
    return STALL_LOW_F <= food_f <= STALL_HIGH_F and (pit_f is None or pit_f - food_f >= STALL_PIT_MARGIN_F)


def _flat(f_per_hour: float) -> bool:
    return FALLING_RATE <= f_per_hour < STALL_RATE


def stalled(points: Points, pit: Points, now: float) -> bool:
    """Whether a food probe is in a stall: 40 unbroken minutes of it, under a pit that is hot enough.

    False when that cannot be shown, for example with no pit readings or just after a gap. ``eta`` is stricter:
    it also gives no time to food that looks stalled and has not been for long enough to say so here.
    """
    run = _latest_run(points, now, STALL_WINDOW_S)
    pit_f = _pit_level(pit, now, STALL_WINDOW_S)
    if not run or pit_f is None or run[0][0] > now - STALL_WINDOW_S or not _stall_range(_level(run)[1], pit_f):
        return False
    found = _run_rate(run, _enough(run, now - STALL_WINDOW_S))
    return found is not None and _flat(found.f_per_hour)


def _none(reason: EtaReason, basis: str) -> Eta:
    return Eta(None, None, reason, basis)


def eta(points: Points, target_f: float | None, pit: Points, now: float) -> Eta:
    """When a food probe may reach its target: a range, or None with a reason. Never a time during a stall.

    ``pit`` may be empty. Then only straight lines are used, and the basis says so.
    """
    if target_f is None or not math.isfinite(target_f):
        return _none("no_target", "No target is set for this probe.")
    known = _clean(points, end=now)
    if not known:
        return _none("not_enough_history", "There are no readings for this probe yet.")
    if now - known[-1][0] > STALE_S:
        return _none("stale", "The last reading is too old to work from.")
    run = _latest_run(known, now, max(ETA_WINDOWS_S))
    at, food_f = _level(known)  # across a gap too: the first reading after one may be a bad one
    if food_f >= target_f:
        return _none("reached", "The probe is at or above its target.")

    found = [_run_rate(run, _enough(run, now - window)) for window in ETA_WINDOWS_S]
    rates = [r.f_per_hour for r in found if r is not None]
    if len(rates) < len(ETA_WINDOWS_S):
        return _none("not_enough_history", "It needs 10 minutes of unbroken readings to see a trend.")
    pit_f = _pit_level(pit, now, ETA_PIT_WINDOW_S)
    # The 20 and 40 minute rates, because after a gap there are not yet the 40 minutes that stalled() asks for.
    if stalled(known, pit, now) or (_stall_range(food_f, pit_f) and any(_flat(r) for r in rates[:2])):
        return _none("stalled", "It has almost stopped rising, as in a stall, and nobody can say how long one lasts.")
    if rates[0] < FALLING_RATE:
        return _none("falling", "The probe is getting colder.")
    if pit_f is not None and pit_f <= target_f:
        return _none("pit_below_target", "The pit is not hotter than the target, so the food cannot reach it.")
    if rates[0] <= 0:
        return _none("too_far", "The probe is not rising, so there is no finish in sight.")
    if min(rates) <= 0:
        return _none("not_enough_history", "It has only just started to rise, so the trend is not settled.")

    left = [(target_f - food_f) / r * 3600 for r in rates]
    if pit_f is not None:
        # dT/dt = k (pit - T), so log(pit - T) falls in a straight line, with slope -k.
        used = _since(run, _enough(run, now - ETA_CURVE_WINDOW_S))
        curve = [(t, math.log(pit_f - v)) for t, v in used if v < pit_f]
        k = -_slope(curve) if len(curve) >= RATE_MIN_POINTS else 0.0
        if k > 0:
            left.append(math.log((pit_f - food_f) / (pit_f - target_f)) / k * 3600)

    earliest = max(at + min(left) * (1 - ETA_WIDEN), now)
    latest = at + max(left) * (1 + ETA_WIDEN)
    if food_f < STALL_AHEAD_BELOW_F and target_f > STALL_AHEAD_TARGET_F:
        if earliest - now > ETA_MAX_S:
            return _none("too_far", "At the recent rates it is more than 24 hours away.")
        basis = "The earliest finish at the recent rates; a stall is still ahead, and it usually adds hours."
        return Eta(datetime.fromtimestamp(earliest, UTC), None, None, basis)
    if latest - now > ETA_MAX_S:
        return _none("too_far", "At the slowest of the recent rates it is more than 24 hours away.")
    if latest - earliest < ETA_MIN_WIDTH_S:
        earliest = max((earliest + latest - ETA_MIN_WIDTH_S) / 2, now)
        latest = earliest + ETA_MIN_WIDTH_S
    minutes = min(int((now - run[0][0]) / 60), max(ETA_WINDOWS_S) // 60)
    basis = f"From the rise over the last {minutes} minutes" + (
        " and the pit temperature, if both stay as they are."
        if pit_f is not None
        else " alone, because the pit temperature is not known."
    )
    return Eta(datetime.fromtimestamp(earliest, UTC), datetime.fromtimestamp(latest, UTC), None, basis)


# --- the pit ------------------------------------------------------------------------------------
def _without_spikes(run: _Clean) -> _Clean:
    """Leave out single readings far from both neighbors. Two in a row are taken as real."""
    if len(run) < 3:
        return run
    kept = []
    for i, (t, v) in enumerate(run):
        first = min(max(i - 1, 0), len(run) - 3)
        if abs(v - median(value for _, value in run[first : first + 3])) <= PIT_SPIKE_F:
            kept.append((t, v))
    return kept


def _weights(run: _Clean) -> list[float]:
    return time_weights([t for t, _ in run])


def time_weights(times: Sequence[float]) -> list[float]:
    """The time each reading stands for: half the way to each neighbor, and nothing across a gap."""
    weights = [0.0] * len(times)
    for i in range(1, len(times)):
        if not is_gap(times, i):
            weights[i - 1] += (times[i] - times[i - 1]) / 2
            weights[i] += (times[i] - times[i - 1]) / 2
    return weights


def _percentile(run: _Clean, weights: list[float], share: float) -> float:
    total, so_far = sum(weights), 0.0
    ordered = sorted(zip((v for _, v in run), weights, strict=True))
    for value, weight in ordered:
        so_far += weight
        if so_far >= share * total:
            return value
    return ordered[-1][0]


def _running_away(pit: Points, setpoint_f: float, now: float) -> bool:
    """Over the setpoint by RUNAWAY_OVER_F, after rising for RUNAWAY_WINDOW_S. A lid pause is no excuse."""
    run = _latest_run(pit, now, RUNAWAY_WINDOW_S)
    if not run or now - run[-1][0] > STALE_S or run[0][0] > now - RUNAWAY_WINDOW_S:
        return False
    used = _since(run, now - RUNAWAY_WINDOW_S)
    if len(used) < RUNAWAY_MIN_POINTS or _level(used)[1] <= setpoint_f + RUNAWAY_OVER_F:
        return False
    # The first half has to rise too, or a steep last few minutes would pass for ten.
    return _slope(used) >= PIT_TREND_RATE and _slope(used[: len(used) // 2 + 1]) > 0


def stability(pit: Points, setpoint_f: float | None, now: float, lid_pauses: Pauses = ()) -> Stability:
    """How the pit did over the last 60 minutes, leaving out lid pauses, and what it is doing now.

    Pass the pit's whole cook where there is one: that is how a first warm-up is told from a recovery. The
    state is "unknown" without a setpoint, with old readings, or with under 10 minutes of them.
    """
    every = _clean(pit, end=now)
    if not every or now - every[-1][0] > STALE_S:
        return Stability("unknown", None, None, None)
    steady = _without_spikes([p for p in every if not any(start <= p[0] <= end for start, end in lid_pauses)])
    used = _since(steady, now - PIT_WINDOW_S)
    weights = _weights(used)
    total = sum(weights)
    if len(used) < RATE_MIN_POINTS or total < RATE_MIN_SPAN_S:
        return Stability("unknown", None, None, None)
    mean = sum(v * w for (_, v), w in zip(used, weights, strict=True)) / total
    spread = _percentile(used, weights, 0.9) - _percentile(used, weights, 0.1)
    if setpoint_f is None:
        return Stability("unknown", mean, spread, None)
    share = sum(w for (_, v), w in zip(used, weights, strict=True) if abs(v - setpoint_f) <= PIT_BAND_F) / total
    state = _pit_state(every, steady, setpoint_f, share, now, lid_pauses)
    return Stability(state, mean, spread, share)


def _pit_state(
    every: _Clean, steady: _Clean, setpoint_f: float, share: float, now: float, lid_pauses: Pauses
) -> PitState:
    if _running_away(every, setpoint_f, now):
        return "runaway"
    recent = _since(steady, now - PIT_TREND_WINDOW_S)
    if not recent:
        return "unknown"  # the lid has been open for longer than the trend looks back
    over = _level(recent)[1] - setpoint_f
    inside = [abs(v - setpoint_f) <= PIT_BAND_F for _, v in steady]
    if abs(over) <= PIT_BAND_F:
        settled = steady[0][0] <= now - PIT_TREND_WINDOW_S and all(inside[-len(recent) :])
        if share >= PIT_HOLDING_SHARE or settled:
            return "holding"
        # Back in the band, and not for long. It is a first arrival if it has not left the band since entering it.
        return "warming_up" if True in inside and all(inside[inside.index(True) :]) else "recovering"

    trend = _run_rate(_latest_run(steady, now, PIT_TREND_WINDOW_S), now - PIT_TREND_WINDOW_S)
    if trend is None:
        paused = any(start <= now and end >= now - PIT_TREND_WINDOW_S for start, end in lid_pauses)
        return "recovering" if paused else "unknown"
    rising, falling = trend.f_per_hour >= PIT_TREND_RATE, trend.f_per_hour <= -PIT_TREND_RATE
    if over > 0:
        return "recovering" if falling else "drifting"
    if falling:
        return "falling"
    if rising:
        return "recovering" if any(inside) else "warming_up"
    return "drifting"


def _fan_at_maximum(fan: Points, fan_max_percent: float, now: float) -> bool:
    """Whether every fan reading of the last 15 minutes, and the one before them, was near the maximum."""
    run = _clean(fan, now - FAN_MAX_WINDOW_S - FAN_GAP_S, now)
    before = [i for i, (t, _) in enumerate(run) if t <= now - FAN_MAX_WINDOW_S]
    if not before or now - run[-1][0] > FAN_GAP_S:
        return False
    used = run[before[-1] :]
    if any(t2 - t1 > FAN_GAP_S for (t1, _), (t2, _) in pairwise(used)):
        return False
    return all(v >= fan_max_percent - FAN_MAX_MARGIN for _, v in used)


def problems(
    now: float,
    *,
    last_reading_at: float | None,
    pit: Points = (),
    setpoint_f: float | None = None,
    drive_active: bool = False,
    fan: Points = (),
    fan_max_percent: float = 100.0,
    lid_pauses: Pauses = (),
    battery_percent: float | None = None,
) -> tuple[Problem, ...]:
    """What is wrong with a device or its pit right now.

    ``last_reading_at`` is the newest reading of any probe on the device, and None counts as stale. ``pit`` is the
    Drive's control probe while a Drive is active. ``fan`` is in percent, and ``fan_max_percent`` is the cooker
    profile's: a fan capped at 30% on the device never reads 100%.
    """
    found = []
    pit_run = _latest_run(pit, now, PIT_TREND_WINDOW_S)
    pit_fresh = bool(pit_run) and now - pit_run[-1][0] <= STALE_S
    if setpoint_f is not None and _running_away(pit, setpoint_f, now):
        found.append(Problem("pit_runaway", "The pit is far over its setpoint and still rising."))
    lid_open = any(start <= now and end >= now - FAN_MAX_WINDOW_S for start, end in lid_pauses)
    if pit_fresh and not lid_open and _fan_at_maximum(fan, fan_max_percent, now):
        trend = _run_rate(pit_run, now - PIT_TREND_WINDOW_S)
        if trend is not None and trend.f_per_hour <= -PIT_TREND_RATE:
            found.append(
                Problem("pit_falling_fan_max", "The pit is falling with the fan at its maximum; check the fuel.")
            )
    if last_reading_at is None or now - last_reading_at > STALE_S:
        found.append(Problem("data_stale", "The device has sent no reading in the last 2 minutes."))
    elif drive_active and not pit_fresh:
        found.append(
            Problem("control_probe_missing", "The Drive's control probe has no current reading; check that it is in.")
        )
    if battery_percent is not None and battery_percent < BATTERY_LOW_PERCENT:
        found.append(Problem("battery_low", "The battery is under 20%."))
    return tuple(found)


# --- past cooks ---------------------------------------------------------------------------------
def _value_at(run: _Clean, t: float) -> float | None:
    """The reading at t, or on the line between two readings with no gap between them."""
    for i, (t2, v2) in enumerate(run):
        if t2 == t:
            return v2
        if t2 > t:
            if i == 0 or is_gap([at for at, _ in run], i):
                return None
            t1, v1 = run[i - 1]
            return v1 + (v2 - v1) * (t - t1) / (t2 - t1)
    return None


def compare(
    current: Points,
    current_started: float,
    earlier: Points,
    earlier_started: float,
    elapsed_s: float | None = None,
) -> Comparison | None:
    """Two cooks at the same time since their start: by default at the current one's newest reading.

    None when the current cook has no reading there.
    """
    run = _clean(current)
    if elapsed_s is None:
        if not run:
            return None
        elapsed_s = run[-1][0] - current_started
        current_f: float | None = run[-1][1]
    else:
        current_f = _value_at(run, current_started + elapsed_s)
    if current_f is None:
        return None
    earlier_f = _value_at(_clean(earlier), earlier_started + elapsed_s)
    return Comparison(elapsed_s, current_f, earlier_f, None if earlier_f is None else current_f - earlier_f)


def downsample(points: Points, max_points: int) -> tuple[tuple[float, float], ...]:
    """At most ``max_points`` of the readings themselves: the first, the last, and each time slice's extremes.

    So the highest and lowest readings are always kept. ``max_points`` is at least MIN_DOWNSAMPLE.
    """
    if max_points < MIN_DOWNSAMPLE:
        raise ValueError(f"max_points must be at least {MIN_DOWNSAMPLE}")
    run = _clean(points)
    if len(run) <= max_points:
        return tuple(run)
    first, *middle, last = run
    count = (max_points - 2) // 2
    start, span = first[0], last[0] - first[0]
    slices: dict[int, _Clean] = {}
    for p in middle:
        slices.setdefault(min(int((p[0] - start) / span * count), count - 1), []).append(p)
    kept = {first, last}
    for s in slices.values():
        kept |= {min(s, key=lambda p: p[1]), max(s, key=lambda p: p[1])}
    return tuple(sorted(kept))
