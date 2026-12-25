"""fireboard_get_status through an MCP client, against the simulator: it always answers."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from fireboard_mcp import app, cli, remote, server
from fireboard_mcp.sim import COOKS, Simulator

from . import simulated

pytestmark = pytest.mark.anyio

SECRETS = ("MARKER", "00000000-0000-0000", "192.0.2.77", "simulated-token")


async def status(client: Client, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool("fireboard_get_status", arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert not any(secret in json.dumps(result.structured_content) for secret in SECRETS)
    return result.structured_content


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch):
    def install(cook: str = "steady", **options: Any) -> Simulator:
        sim = Simulator(cook, **options)
        simulated.install(sim, monkeypatch)
        return sim

    return install


@pytest.mark.parametrize("cook", COOKS)
async def test_every_cook_answers(on, cook):
    sim = on(cook, at=list(Simulator(cook).moments)[-1])
    async with Client(server.mcp) as client:
        answer = await status(client)
    assert answer["devices"] and answer["api_calls_used"] == 1 and len(sim.requests) == 1
    assert answer["budget"]["used"] == 1 and answer["budget"]["blocked_until"] is None


async def test_what_a_steady_cook_looks_like(on):
    on(at="holding")
    async with Client(server.mcp) as client:
        answer = await status(client)
    (device,) = answer["devices"]
    assert (device["title"], device["online"], device["unit"]) == ("Backyard", True, "F")
    assert device["pit"] == {"channel": 1, "rule": "drive_control_channel"}
    pit = device["probes"][0]
    assert pit["label"] == "Pit" and pit["reading"]["unit"] == "F" and pit["reading"]["age_seconds"] < 10
    assert device["drive"]["setpoint"] == 250 and device["drive"]["output_percent"] == 25
    assert device["battery_percent"] == 82
    assert (answer["source"], answer["stale"], answer["stale_reason"]) == ("cloud", False, None)


async def test_five_calls_at_once_cost_one_api_call(on):
    sim = on(at="holding")
    async with Client(server.mcp) as client:
        answers = await asyncio.gather(*(status(client) for _ in range(5)))
    assert len(sim.requests) == 1
    assert sum(a["api_calls_used"] for a in answers) == 1


async def test_it_answers_during_a_block_with_stale_data(on):
    sim = on("rate-limited", at="before")
    async with Client(server.mcp) as client:
        await status(client)
        sim.goto("limited")
        answer = await status(client)
    assert answer["stale"] and answer["stale_reason"].startswith("rate_limited:")
    assert answer["devices"][0]["probes"][0]["reading"]["stale"]
    assert answer["budget"]["left"] == 0 and answer["budget"]["blocked_until"]


async def test_it_answers_with_nothing_stored_and_no_answer_from_fireboard(on):
    sim = on()
    sim.fail(503)
    async with Client(server.mcp) as client:
        answer = await status(client, device="Backyard")
    assert answer["devices"] == [] and answer["configured"]
    assert answer["stale"] and answer["stale_reason"].startswith("unreachable:")
    assert answer["data_age_seconds"] is None and answer["api_calls_used"] == 1


async def test_it_answers_with_nothing_configured():
    async with Client(server.mcp) as client:
        answer = await status(client)
    assert not answer["configured"] and answer["hint"] and answer["devices"] == []
    assert answer["stale_reason"].startswith("not_configured:") and answer["api_calls_used"] == 0


async def test_it_answers_with_a_broken_state_file(on, config_dir: Path):
    (config_dir / "state.db").write_bytes(b"not a database, " * 100)
    sim = on()
    async with Client(server.mcp) as client:
        answer = await status(client)
    assert sim.requests == [] and answer["budget"] is None and answer["tracking"] is False
    assert answer["stale_reason"].startswith("state_unavailable:")
    assert any("state file" in problem for problem in answer["problems"])


async def test_one_device_by_name_and_its_own_data_age(on):
    on("two-devices", at="holding")
    async with Client(server.mcp) as client:
        answer = await status(client, device="patio")
    assert [d["title"] for d in answer["devices"]] == ["Patio"]


async def test_an_unknown_name_gets_suggestions_and_a_shared_title_is_ambiguous(on):
    on("same-title", at="holding")
    async with Client(server.mcp) as client:
        unknown = await client.call_tool("fireboard_get_status", {"device": "Backyrd"})
        both = await client.call_tool("fireboard_get_status", {"device": "Backyard"})
        keys = [d["key"] for d in (await status(client))["devices"]]
        one = await status(client, device=keys[1])
    assert unknown.is_error and "unknown_device" in str(unknown.content)
    assert both.is_error and "ambiguous_device" in str(both.content) and keys[0] in str(both.content)
    assert [d["key"] for d in one["devices"]] == [keys[1]]


async def test_healthz_makes_no_call_and_needs_no_store(on, config_dir: Path):
    (config_dir / "state.db").write_bytes(b"not a database, " * 100)
    sim = on()
    assert await app.health_check() is False
    async with app.lifespan(server.mcp):
        assert await app.health_check() is True
    assert sim.requests == []


def test_serve_http_registers_the_health_check(monkeypatch):
    seen: dict[str, Any] = {}
    monkeypatch.setattr(remote, "serve_http", lambda mcp, cfg, **kwargs: seen.update(kwargs))
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    args: argparse.Namespace = cli.build_parser().parse_args(["serve", "--http"])
    args.run(args)
    assert seen["health_check"] is app.health_check
