"""fireboard_get_cook and fireboard_set_probe_target through an MCP client, against the simulator."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from mcp import Client

from fireboard_mcp import server
from fireboard_mcp.sim import Simulator

from . import simulated

pytestmark = pytest.mark.anyio

SECRETS = ("MARKER", "00000000-0000-0000", "192.0.2.77", "simulated-token")


class Server:
    def __init__(self, client: Client, sim: Simulator) -> None:
        self.client, self.sim = client, sim

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self.client.call_tool(tool, arguments)
        assert not result.is_error, result.content
        assert result.structured_content is not None
        assert not any(secret in json.dumps(result.structured_content) for secret in SECRETS)
        return result.structured_content

    async def cook(self, **arguments: Any) -> dict[str, Any]:
        """The first device's part of the answer."""
        return (await self.call("fireboard_get_cook", **arguments))["devices"][0]

    async def set(self, probe: str | int, target: float | None, unit: str = "F", **more: Any) -> dict[str, Any]:
        out = await self.call("fireboard_set_probe_target", probe=probe, target=target, unit=unit, **more)
        assert "FireBoard's own alerts are unchanged" in out["fireboard_alerts"] and self.sim.writes == []
        return out


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Callable[..., contextlib.AbstractAsyncContextManager[Server]]:
    @contextlib.asynccontextmanager
    async def started(cook: str = "steady", at: str = "start") -> AsyncIterator[Server]:
        sim = Simulator(cook, at=at)
        simulated.install(sim, monkeypatch)
        async with Client(server.mcp) as client:
            yield Server(client, sim)

    return started


def probe(device: dict[str, Any], label: str) -> dict[str, Any]:
    return next(p for p in device["probes"] if p["label"] == label)


async def test_a_stall_has_no_finish_time_and_says_why(run):
    async with run("stall", at="stalled") as on:
        answer = await on.call("fireboard_get_cook")
    device = answer["devices"][0]
    brisket = probe(device, "Brisket")
    assert brisket["stalled"] and brisket["eta"]["reason"] == "stalled"
    assert brisket["eta"]["earliest"] is None and brisket["eta"]["latest"] is None
    assert "stall" in brisket["eta"]["explanation"]
    assert (brisket["target"], brisket["target_source"]) == (203, "fireboard_alert")
    assert (device["cook"]["title"], device["cook"]["state"]) == ("Weekend Brisket", "active")
    assert device["cook"]["elapsed_minutes"] == 330
    assert (device["pit"]["state"], device["pit"]["setpoint"], device["pit"]["fan_percent"]) == ("holding", 250, 25)
    assert [p["label"] for p in device["probes"]] == ["Brisket"]  # the pit gets no finish time
    assert answer["api_calls_used"] == 3 and "points" not in json.dumps(answer)


async def test_a_rising_probe_gets_a_range_and_a_local_target_replaces_the_alert(run):
    async with run("steady", at="holding") as on:
        alert = probe(await on.cook(), "Brisket")
        await on.set("brisket", 150)
        local = probe(await on.cook(), "Brisket")
        await on.set(2, None)
        cleared = probe(await on.cook(), "Brisket")
    assert alert["target_source"] == "fireboard_alert" and alert["rate_per_hour"] > 0
    assert (local["target"], local["target_source"]) == (150, "local")
    assert local["eta"]["earliest"] < local["eta"]["latest"]
    assert cleared["target_source"] == "fireboard_alert"


async def test_celsius_in_and_out(run):
    async with run("celsius", at="holding") as on:
        await on.set("Brisket", 95, "C")
        device = await on.cook()
    assert device["unit"] == "C" and device["pit"]["setpoint"] == pytest.approx(121.1, abs=0.1)
    brisket = probe(device, "Brisket")
    assert brisket["target"] == 95 and brisket["target_set_as"] == {"value": 95, "unit": "C"}


async def test_a_celsius_target_on_a_fahrenheit_device_comes_back_as_given(run):
    async with run("steady", at="holding") as on:
        await on.set("Pork", 95, "C")
        pork = probe(await on.cook(), "Pork")
    assert pork["target"] == 203 and pork["target_set_as"] == {"value": 95, "unit": "C"}


@pytest.mark.parametrize(
    ("food", "target", "unit", "expected"),
    [
        ("ground beef", 65, "C", "71.1 C"),
        ("ground beef", 71.1, "C", None),
        ("chicken", 160, "F", "165 F"),
        ("brisket", 203, "F", None),
        ("alligator", 120, "F", "not in the USDA table"),
        ("shrimp", 120, "F", "gives no temperature"),
    ],
)
async def test_the_usda_warning(run, food, target, unit, expected):
    async with run(at="holding") as on:
        out = await on.set("Brisket", target, unit, food=food)
        brisket = probe(await on.cook(), "Brisket")
    assert out["warnings"] == brisket["warnings"] and brisket["food"] == food
    assert out["target"] == {"value": target, "unit": unit}
    if expected is None:
        assert out["warnings"] == []
    else:
        assert expected in out["warnings"][0]
    assert "is safe" not in json.dumps(out)


async def test_a_name_that_is_not_exact_is_refused_with_the_valid_names_and_nothing_is_kept(run):
    async with run("two-devices", at="holding") as on:
        wrong = await on.client.call_tool(
            "fireboard_set_probe_target", {"probe": "Briske", "target": 203, "unit": "F", "device": "Backyard"}
        )
        unnamed = await on.client.call_tool("fireboard_set_probe_target", {"probe": "Pork", "target": 1, "unit": "F"})
        kept = probe(await on.cook(device="Backyard"), "Brisket")
    assert wrong.is_error and "unknown_probe" in str(wrong.content) and "Brisket" in str(wrong.content)
    assert unnamed.is_error and "ambiguous_device" in str(unnamed.content)
    assert kept["target_source"] == "fireboard_alert"


async def test_a_target_costs_at_most_one_call_and_the_pit_is_pointed_out(run):
    async with run(at="holding") as on:
        first = await on.set("Pit", 250)
        second = await on.set("Pit", None)
        third = await on.set("Pit", None)
    assert (first["api_calls_used"], second["api_calls_used"]) == (1, 0) and len(on.sim.requests) == 1
    assert "pit probe" in first["warnings"][0]
    assert second["message"] == "The target is cleared." and "had no target" in third["message"]


async def test_a_target_survives_a_45_minute_outage(run):
    async with run("offline", at="online") as on:
        await on.cook()
        assert (await on.set("Brisket", 195))["applies_to"] == "this_cook"
        on.sim.goto("offline")
        away = await on.cook()
        on.sim.goto("back")
        back = await on.cook()
    assert not away["online"]
    for device in (away, back):
        assert device["dropped_targets"] == [] and probe(device, "Brisket")["target_source"] == "local"
    assert back["cook"]["started_at"] == away["cook"]["started_at"] and back["cook"]["elapsed_minutes"] == 180


async def test_a_target_ends_with_its_cook_and_that_is_said_once(run):
    async with run("finished", at="cooking") as on:
        await on.cook()
        await on.set("Brisket", 195)
        on.sim.goto("ended")
        ended = await on.cook()
        on.sim.advance(hours=4)
        gone = await on.cook()
        again = await on.cook()
    assert ended["cook"]["state"] == "ended" and "shown as ended" in ended["reason"]
    assert probe(ended, "Brisket")["eta"]["reason"] == "stale" and ended["dropped_targets"] == []
    assert gone["cook"] is None and "4 hours" in gone["reason"]
    assert gone["dropped_targets"] == [
        {"channel": 2, "label": "Brisket", "target": 195, "unit": "F", "reason": "Its cook is over."}
    ]
    assert again["dropped_targets"] == []


async def test_a_target_set_between_cooks_waits_12_hours(run):
    async with run("finished", at="ended") as on:
        await on.cook()
        assert (await on.set("Brisket", 195))["applies_to"] == "next_cook"
        on.sim.advance(hours=12)
        waiting = await on.cook()
        on.sim.advance(minutes=1)
        expired = await on.cook()
    assert waiting["dropped_targets"] == []
    assert "12 hours" in expired["dropped_targets"][0]["reason"]


async def test_no_track_and_no_chart_says_trends_need_history(run):
    async with run(at="holding") as on:
        on.sim.fail(503, path="chart", times=1)
        answer = await on.call("fireboard_get_cook")
    brisket = probe(answer["devices"][0], "Brisket")
    assert brisket["eta"]["reason"] == "not_enough_history" and brisket["rate_per_hour"] is None
    assert any("Trends need history" in note for note in answer["notes"])
    assert any("live chart could not be fetched" in note for note in answer["notes"])


async def test_several_devices_are_all_answered_and_one_can_be_named(run):
    async with run("two-devices", at="holding") as on:
        every = await on.call("fireboard_get_cook")
        one = await on.call("fireboard_get_cook", device="patio")
        unknown = await on.client.call_tool("fireboard_get_cook", {"device": "Garage"})
    assert [d["title"] for d in every["devices"]] == ["Backyard", "Patio"]
    assert every["answered_for"] == "All 2 devices, with the 2 that are cooking first."
    assert [d["title"] for d in one["devices"]] == ["Patio"]
    assert unknown.is_error and "unknown_device" in str(unknown.content)


async def test_what_is_wrong_is_listed(run):
    async with run("fuel-out", at="falling") as on:
        device = await on.cook()
    assert "pit_falling_fan_max" in [p["code"] for p in device["problems"]]
    assert device["pit"]["state"] == "falling"


async def test_a_long_cook_has_a_trend_without_track_and_its_thin_chart_is_not_fetched_again(run):
    async with run("long-cook") as on:
        on.sim.goto(23 * 3600)
        first = probe(await on.cook(), "Brisket")
        assert first["rate_per_hour"] is not None and first["eta"]["reason"] != "not_enough_history"
        for _ in range(2):  # asked every 6 minutes, and by then the chart is old enough to fetch again
            on.sim.advance(minutes=6)
            again = await on.call("fireboard_get_cook")
    assert probe(again["devices"][0], "Brisket")["rate_per_hour"] is not None
    assert sum("chart.json" in path for _, path in on.sim.requests) == 1
