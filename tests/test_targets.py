"""The current cook by readings, at each of its edges, and what becomes of a kept target."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from fireboard_mcp import targets
from fireboard_mcp.store import Target

MIN = 60.0
HOUR = 3600.0
PIT, FOOD = 1, 2


def run(start: float, end: float, value: float) -> list[tuple[float, float]]:
    return [(start + 60 * i, value) for i in range(int((end - start) // 60) + 1)]


def cook(after_gap: float, *, before: float = 150, after: float = 150, pit_after: float = 250) -> float:
    """Where the cook starts, after an hour of readings, a silence, and ten more minutes."""
    back = HOUR + after_gap
    series = {
        PIT: run(0, HOUR, 250) + run(back, back + 10 * MIN, pit_after),
        FOOD: run(0, HOUR, before) + run(back, back + 10 * MIN, after),
    }
    found = targets.current_cook(series, back + 10 * MIN, {FOOD})
    assert found is not None
    return found.started


@pytest.mark.parametrize(("gap", "new"), [(4 * HOUR, False), (4 * HOUR + 1, True), (45 * MIN, False)])
def test_more_than_four_hours_without_a_reading_starts_a_new_cook(gap, new):
    assert cook(gap) == (HOUR + gap if new else 0)


@pytest.mark.parametrize(
    ("gap", "after", "new"),
    [
        (45 * MIN, 110, False),  # 40 F colder, and not more
        (45 * MIN, 109.9, True),
        (30 * MIN, 40, False),  # never shown as ended, so nothing came back
        (30 * MIN + 1, 40, True),
        (45 * MIN, 200, False),
    ],
)
def test_food_that_comes_back_much_colder_is_a_new_cook(gap, after, new):
    assert cook(gap, after=after) == (HOUR + gap if new else 0)


def test_a_cold_pit_and_one_bad_reading_start_nothing():
    assert cook(2 * HOUR, pit_after=60) == 0
    series = {FOOD: [*run(0, HOUR, 150), (2 * HOUR, 40.0), *run(2 * HOUR + 60, 2 * HOUR + 600, 150)]}
    found = targets.current_cook(series, 2 * HOUR + 600, {FOOD})
    assert found is not None and found.started == 0


def test_ended_after_thirty_minutes_and_gone_after_four_hours():
    series = {FOOD: [*run(0, HOUR, 150), (HOUR + 60, float("nan"))]}

    def at(silence: float) -> targets.CurrentCook | None:
        return targets.current_cook(series, HOUR + silence, {FOOD})

    assert at(30 * MIN) == targets.CurrentCook(0, HOUR, True)
    assert at(30 * MIN + 1) == targets.CurrentCook(0, HOUR, False)
    assert at(4 * HOUR) == targets.CurrentCook(0, HOUR, False)
    assert at(4 * HOUR + 1) is None
    assert targets.current_cook({}, 0, {FOOD}) is None
    assert targets.current_cook(series, -1, {FOOD}) is None  # readings after now are ignored


SET = 100 * HOUR


def target(started: float | None) -> Target:
    when = None if started is None else datetime.fromtimestamp(started, UTC)
    return Target("k", FOOD, 203, "F", None, datetime.fromtimestamp(SET, UTC), when)


def on(started: float, last: float, active: bool = True) -> targets.CurrentCook:
    return targets.CurrentCook(started, last, active)


@pytest.mark.parametrize(
    ("cook", "newest", "now", "expected"),
    [
        (None, None, SET + 12 * HOUR, "keep"),
        (None, None, SET + 12 * HOUR + 1, "no_cook"),
        (None, SET - 1, SET + 60, "keep"),
        (None, SET + 60, SET + 6 * HOUR, "cook_over"),
        (on(SET + 12 * HOUR, SET + 13 * HOUR), None, SET + 13 * HOUR, "bind"),
        (on(SET + 12 * HOUR + 1, SET + 13 * HOUR), None, SET + 13 * HOUR, "no_cook"),
        (on(SET - 5 * HOUR, SET - HOUR, False), None, SET + 60, "keep"),  # over before it was set
        (on(SET - 5 * HOUR, SET + 60, False), None, SET + HOUR, "bind"),  # it resumed
    ],
)
def test_a_waiting_target(cook, newest, now, expected):
    assert targets.fate(target(None), cook, newest, now) == expected


@pytest.mark.parametrize(
    ("cook", "expected"),
    [
        (on(SET, SET + HOUR), "keep"),
        (on(SET - HOUR, SET + HOUR), "keep"),  # a chart filled in the beginning
        (on(SET, SET + HOUR, False), "keep"),
        (on(SET + HOUR, SET + 2 * HOUR), "cook_over"),
        (None, "cook_over"),
    ],
)
def test_a_bound_target_ends_with_its_cook(cook, expected):
    assert targets.fate(target(SET), cook, SET + HOUR, SET + 2 * HOUR) == expected
