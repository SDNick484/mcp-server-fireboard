"""``check`` and ``doctor``: what a person sees at a terminal, and what they cost."""

from __future__ import annotations

from typing import Any

import pytest

from fireboard_mcp import cli
from fireboard_mcp.assumptions import unverified
from fireboard_mcp.config import load_settings
from fireboard_mcp.doctor import run_check, run_doctor
from fireboard_mcp.sim import Simulator

from . import simulated

pytestmark = pytest.mark.anyio

NEVER = ("MARKER", "00000000-0000-0000", "192.0.2.77", "simulated-token")


@pytest.fixture
def sim(monkeypatch: pytest.MonkeyPatch) -> Simulator:
    sim = Simulator(at="holding")
    simulated.install(sim, monkeypatch)
    return sim


def text(lines: list[str]) -> str:
    out = "\n".join(lines)
    assert not any(secret in out for secret in NEVER)
    return out


async def test_check_without_a_token_makes_no_call(monkeypatch):
    ok, lines = await run_check(load_settings())
    assert not ok and "Not configured" in text(lines)


async def test_check_names_the_devices_with_one_call(sim):
    ok, lines = await run_check(load_settings())
    assert ok and len(sim.requests) == 1
    assert "FireBoard accepts the token. Devices: 1." in text(lines) and "Backyard (" in text(lines)


async def test_check_says_when_the_token_is_refused(sim):
    sim.token = "another"
    ok, lines = await run_check(load_settings())
    assert not ok and "auth_failed:" in text(lines)


async def test_doctor_makes_no_call_unless_asked(sim):
    ok, lines = await run_doctor(load_settings())
    report = text(lines)
    assert ok and sim.requests == []
    assert "Signed in from FIREBOARD_TOKEN" in report and "Budget: 0 of 15 calls" in report
    assert "Stored device list: none" in report and "Last errors: none" in report
    pending = [f"{a.id} ({a.confidence})" for a in unverified()]  # which ones changes with each hardware run
    assert f"Not yet confirmed on hardware: {len(pending)}" in report and not any(p in report for p in pending)
    _, verbose = await run_doctor(load_settings(), verbose=True)
    assert all(p in text(verbose) for p in pending)


async def test_doctor_online_makes_one_call_and_prints_no_title(sim):
    ok, lines = await run_doctor(load_settings(), online=True)
    report = text(lines)
    assert ok and len(sim.requests) == 1
    assert "reachable, and the token is accepted. Devices: 1." in report and "device 1: FBX2D" in report
    assert "Backyard" not in report


async def test_doctor_reports_the_last_error(sim):
    sim.fail(503)
    ok, _ = await run_doctor(load_settings(), online=True)
    _, lines = await run_doctor(load_settings())
    assert not ok and "unreachable:" in text(lines).split("Last errors:")[1]


async def test_doctor_reports_a_broken_state_file(sim, config_dir):
    (config_dir / "state.db").write_bytes(b"not a database, " * 100)
    ok, lines = await run_doctor(load_settings(), online=True)
    assert not ok and "state_unavailable:" in text(lines) and sim.requests == []


@pytest.mark.parametrize(("command", "expected"), [("check", "accepts the token"), ("doctor", "Budget:")])
def test_the_commands_print_and_exit(sim, monkeypatch, capsys: Any, command, expected):
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    with pytest.raises(SystemExit) as exit_:
        cli.main([command])
    assert exit_.value.code == 0 and expected in capsys.readouterr().out
