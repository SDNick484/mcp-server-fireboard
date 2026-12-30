"""The live cook past FireBoard's rollover, without ``track``: its start is in sessions that have ended."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import pytest
from mcp import Client

from fireboard_mcp import app, server, track
from fireboard_mcp.sim import COOKS, Simulator
from fireboard_mcp.sim.cooks import HOUR, MINUTE, Box, Interval, Probe, Run, Script, backyard, flat, line, pit
from fireboard_mcp.store import utc

from . import simulated

pytestmark = pytest.mark.anyio

BRISKET = Probe(2, "Brisket", line((0, 40), (6, 150), (100, 203)))
Started = Callable[..., contextlib.AbstractAsyncContextManager[tuple[Client, Simulator]]]


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Started:
    """``async with run(hours, box, ...)`` for a cook of the test's own, or ``run(hours)`` for the 26 hour one."""

    @contextlib.asynccontextmanager
    async def started(hours: float, *boxes: Box) -> AsyncIterator[tuple[Client, Simulator]]:
        if boxes:
            monkeypatch.setitem(COOKS, "own", lambda: Script("the test's own", boxes, {}))
        sim = Simulator("own" if boxes else "long-cook", at=hours * HOUR)
        simulated.install(sim, monkeypatch)
        async with Client(server.mcp) as client:
            yield client, sim

    return started


async def ask(client: Client, tool: str = "fireboard_get_cook", **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


def elapsed(answer: dict[str, Any], device: int = 0) -> float:
    """Hours."""
    return answer["devices"][device]["cook"]["elapsed_minutes"] / 60


def charts(sim: Simulator) -> list[int]:
    """The session of each chart that was asked for, in order."""
    return [int(path.split("/")[-2]) for _, path in sim.requests if "chart.json" in path]


def long(hours: float, *, offline: tuple[Interval, ...] = (), number: int = 1, title: str = "Backyard") -> Box:
    return replace(backyard(pit(), BRISKET, hours=hours), offline=offline, number=number, title=title)


async def test_a_cook_past_the_rollover_counts_from_its_start_and_a_second_answer_costs_nothing_more(run):
    async with run(25) as (client, sim):
        first = await ask(client)
        again = await ask(client)
        sim.advance(minutes=11)
        later = await ask(client)
    cook = first["devices"][0]["cook"]
    assert elapsed(first) == 25 and cook["started_at"] == f"{utc(sim._stamp(0)):%Y-%m-%dT%H:%M:%SZ}"
    assert cook["state"] == "active" and first["notes"] == []
    assert first["api_calls_used"] == 4 and again["api_calls_used"] == 0  # devices, sessions, and two charts
    assert elapsed(later) == pytest.approx(25 + 11 / 60, abs=0.02)
    assert charts(sim).count(1001) == 1  # a finished session's chart is asked for once


async def test_right_after_the_rollover_the_trend_goes_on(run):
    async with run(24 + 20 / 60) as (client, _):
        answer = await ask(client)
    (brisket,) = answer["devices"][0]["probes"]
    assert brisket["rate_per_hour"] == pytest.approx(3.7, abs=1.5) and elapsed(answer) > 24


async def test_in_the_pause_of_the_rollover_no_session_is_live_and_the_start_is_still_right(run):
    async with run(23.95 + 4 / 60) as (client, sim):
        answer = await ask(client)
    assert elapsed(answer) == pytest.approx(24, abs=0.05) and charts(sim) == [1001]


async def test_a_chain_of_several_rollovers_is_fetched_newest_first(run):
    async with run(80, long(81)) as (client, sim):
        first = await ask(client)
        again = await ask(client)
    assert elapsed(first) == 80 and charts(sim) == [1004, 1003, 1002, 1001]
    assert first["api_calls_used"] == 6 and again["api_calls_used"] == 0 and first["notes"] == []


async def test_one_answer_fetches_three_earlier_sessions_and_the_next_goes_on(run):
    async with run(120, long(121)) as (client, sim):
        first = await ask(client)
        second = await ask(client)
    assert charts(sim) == [1005, 1004, 1003, 1002, 1001]
    assert 95 < elapsed(first) < 97 and any("Ask again" in note for note in first["notes"])
    assert elapsed(second) == 120 and second["api_calls_used"] == 1 and second["notes"] == []


async def test_a_cook_longer_than_what_is_kept_asks_for_nothing_older(run):
    async with run(9 * 24, long(10 * 24)) as (client, sim):
        for _ in range(4):
            answer = await ask(client)
            sim.advance(minutes=6)
    assert elapsed(answer) == pytest.approx(7 * 24, abs=0.2)
    assert min(charts(sim)) == 1003  # the second session ended a few minutes inside the 7 days, too few to matter


async def test_with_no_budget_left_the_answer_says_what_is_missing_and_the_next_one_has_it(run):
    async with run(25) as (client, sim):
        budget = app.get_source().client.budget
        for _ in range(7):
            await budget.spend("read")
        short = await ask(client)
        sim.advance(minutes=11)
        whole = await ask(client)
    assert elapsed(short) < 1.1 and short["devices"][0]["probes"][0]["temperature"] is not None
    (note,) = short["notes"]
    began = f"{utc(sim._stamp(0)):%Y-%m-%dT%H:%M:%SZ}"
    assert "may have begun earlier" in note and began in note and "over_budget" in note
    assert elapsed(whole) > 25 and charts(sim) == [1002, 1002, 1001] and whole["notes"] == []


async def test_a_chart_that_fails_is_a_note_and_is_not_tried_again_for_ten_minutes(run):
    async with run(25) as (client, sim):
        sim.fail(503, path="1001/chart", times=1)
        failed = await ask(client)
        sim.advance(minutes=2)
        soon = await ask(client)
        sim.advance(minutes=9)
        whole = await ask(client)
    assert elapsed(failed) < 1.1 and "unreachable" in failed["notes"][0]
    assert elapsed(soon) < 1.1 and "may have begun earlier" in soon["notes"][0] and soon["api_calls_used"] == 1
    assert elapsed(whole) > 25 and charts(sim).count(1001) == 2


@pytest.mark.parametrize("failing", ["1001/chart", "1002/chart"])
async def test_a_target_is_not_dropped_because_a_chart_is_missing(run, failing):
    async with run(10) as (client, sim):
        await ask(client)
        target = {"probe": "Brisket", "target": 195, "unit": "F"}
        assert (await ask(client, "fireboard_set_probe_target", **target))["applies_to"] == "this_cook"
        sim.goto(25 * HOUR)
        sim.fail(503, path=failing, times=1)
        failed = await ask(client)
        sim.advance(minutes=11)
        whole = await ask(client)
    assert elapsed(whole) > 25
    for answer in (failed, whole):
        (device,) = answer["devices"]
        assert device["dropped_targets"] == [] and device["probes"][0]["target_source"] == "local"


async def test_what_was_stored_a_day_ago_is_filled_up_to_the_rollover(run):
    async with run(10) as (client, sim):
        await ask(client)
        sim.goto(25 * HOUR)
        answer = await ask(client)
    assert elapsed(answer) == 25 and charts(sim) == [1001, 1002, 1001]


async def test_a_dropout_before_the_rollover_changes_nothing_and_costs_nothing_more(run):
    async with run(25, long(26, offline=((20 * HOUR, 20 * HOUR + 25 * MINUTE),))) as (client, sim):
        first = await ask(client)
        sim.advance(minutes=2)
        second = await ask(client)
    assert elapsed(first) == 25 and second["api_calls_used"] == 1  # the device list
    assert charts(sim) == [1002, 1001]  # the hole is still there, and is not asked for again


async def test_a_dropout_that_ended_a_session_is_the_same_cook(run):
    """45 minutes without data end the session, and not the cook. The rollover comes a day after the second one."""
    async with run(28, long(29, offline=((2 * HOUR, 2.75 * HOUR),))) as (client, sim):
        answer = await ask(client)
    assert elapsed(answer) == 28 and charts(sim) == [1003, 1002, 1001]


async def test_new_food_after_a_pause_inside_the_earlier_session_is_a_new_cook(run):
    """The session ran on, and the cook must not be older than its food."""
    pause = ((20 * HOUR, 20.75 * HOUR),)
    brisket = Probe(2, "Brisket", line((0, 40), (12, 203), (20.4, 203), (20.41, 40), (30, 190)), unplugged=pause)
    async with run(26, backyard(pit(flat(250), unplugged=pause), brisket, hours=27)) as (client, sim):
        answer = await ask(client)
    assert elapsed(answer) == pytest.approx(5.25, abs=0.1) and charts(sim) == [1002, 1001]


async def test_a_new_cook_soon_after_a_long_one_is_new_and_looks_no_further_back(run):
    runs = (
        Run("First", 0, 26 * HOUR, (pit(flat(250)), Probe(2, "Brisket", flat(200)))),
        Run("Second", 28 * HOUR, 9 * HOUR, (pit(flat(250)), Probe(2, "Brisket", line((0, 40), (9, 190))))),
    )
    async with run(29, Box(1, "Backyard", runs)) as (client, sim):
        answer = await ask(client)
        sim.advance(minutes=2)
        again = await ask(client)
    assert elapsed(answer) == 1 and charts(sim) == [1003, 1002] and again["api_calls_used"] == 1


async def test_a_session_over_four_hours_ago_is_not_asked_for(run):
    runs = tuple(Run(t, at * HOUR, 5 * HOUR, (pit(), BRISKET)) for t, at in (("First", 0), ("Second", 9.5)))
    async with run(10.5, Box(1, "Backyard", runs)) as (client, sim):
        answer = await ask(client)
    assert elapsed(answer) == 1 and charts(sim) == [1002] and answer["api_calls_used"] == 3


async def test_two_devices_each_get_their_own_start_inside_one_limit(run):
    boxes = (long(75), long(75, number=2, title="Patio"))
    async with run(74, *boxes) as (client, sim):
        first = await ask(client)
        sim.advance(minutes=6)  # until the budget has room again
        second = await ask(client)
    assert first["api_calls_used"] == 7  # the list, the sessions, two live charts, and three earlier ones
    assert (elapsed(first, 0), elapsed(first, 1)) == (74, pytest.approx(2, abs=0.5))
    key = first["devices"][1]["key"]
    assert [key in note for note in first["notes"]] == [True]
    assert elapsed(second, 0) == elapsed(second, 1) == pytest.approx(74.1)
    assert not any("may have begun earlier" in note for note in second["notes"])
    assert len(charts(sim)) == len(set(charts(sim))) == 8


async def test_two_questions_at_once_fetch_an_earlier_chart_once(run):
    async with run(25) as (client, sim):
        answers = await asyncio.gather(ask(client), ask(client))
    assert [elapsed(a) for a in answers] == [25, 25] and sorted(charts(sim)) == [1001, 1002]


async def test_an_earlier_chart_does_not_put_off_the_next_live_one(run):
    async with run(25) as (client, sim):
        sim.fail(503, path="1002/chart", times=1)
        await ask(client)
        await ask(client)
    assert charts(sim) == [1002, 1001, 1002]


async def test_a_cook_that_track_saw_whole_costs_nothing(run):
    async with run(22) as (client, sim):
        tracker = track.Tracker(app.get_source())
        while sim.elapsed < 25 * HOUR:
            sim.advance(await tracker.step())
        await tracker.step()  # what is due by now
        polled = len(sim.requests)
        answer = await ask(client)
    assert elapsed(answer) == pytest.approx(25, abs=0.05) and answer["api_calls_used"] == 0
    assert len(sim.requests) == polled and answer["notes"] == []


async def test_a_cook_that_track_joined_late_costs_one_call_for_the_part_before(run):
    async with run(25) as (client, sim):
        tracker = track.Tracker(app.get_source())
        while sim.elapsed < 25.2 * HOUR:
            sim.advance(await tracker.step())
        answer = await ask(client)
        again = await ask(client)
    assert elapsed(answer) == pytest.approx(25.2, abs=0.05)
    assert (answer["api_calls_used"], again["api_calls_used"]) == (1, 0) and charts(sim) == [1002, 1001]
