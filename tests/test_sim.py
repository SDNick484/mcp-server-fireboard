"""The simulator, met by the real client: every allowed call, every cook, and every way it can be told to fail."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx2
import pytest

from fireboard_mcp import api, cli
from fireboard_mcp.budget import Blocked
from fireboard_mcp.config import Settings, load_settings
from fireboard_mcp.errors import FireBoardError
from fireboard_mcp.parse import parse_chart, parse_devices, parse_drivelog, parse_sessions
from fireboard_mcp.sim import COOKS, LIMIT, TOKEN, Clock, Simulator, command
from fireboard_mcp.source import CloudSource

from . import simulated
from .fake_cloud import FIXTURES, payload

pytestmark = pytest.mark.anyio

U1 = "00000000-0000-0000-0000-000000000001"
DEVICES = "/api/v1/devices.json"
MQ = f"/api/v1/devices/{U1}/mq.json"
HEADERS = {"User-Agent": "test", "Authorization": f"Token {TOKEN}"}


def http(sim: Simulator) -> httpx2.AsyncClient:
    """Past the client and its budget, to see what the simulator itself does."""
    return httpx2.AsyncClient(transport=simulated.transport(sim), base_url="https://fireboard.io", headers=HEADERS)


def now(sim: Simulator) -> datetime:
    return datetime.fromtimestamp(sim.clock(), UTC)


async def get(sim: Simulator, path: str) -> Any:
    async with http(sim) as web:
        response = await web.get(path)
    assert response.status_code == 200, (path, response.status_code)
    return response.json()


async def devices(sim: Simulator) -> tuple[Any, ...]:
    parsed, problems = parse_devices(await get(sim, DEVICES), now=now(sim))
    assert problems == ()
    return parsed


async def look(cook: str, moment: str) -> Any:
    """The first device, at a moment."""
    sim = Simulator(cook)
    sim.goto(moment)
    return (await devices(sim))[0]


def temp(device: Any, channel: int = 1) -> float | None:
    reading = next(c for c in device.channels if c.number == channel).reading
    return None if reading is None else reading.value


async def chart(sim: Simulator, session: int = 1001) -> dict[str, list[tuple[float, float]]]:
    raw = await get(sim, f"/api/v1/sessions/{session}/chart.json?drive=1")
    series, problems = parse_chart(raw, devices=await devices(sim))
    assert problems == ()
    return {s.label: list(s.points) for s in series}


# --- every allowed call -----------------------------------------------------------------------


async def test_the_real_client_can_make_every_allowed_call(tmp_path):
    sim = Simulator("steady")
    client = simulated.connect(sim, tmp_path, allow_writes=True)
    assert await client.login("user@example.com", "a password") == TOKEN
    assert len(await client.devices("read")) == 1
    assert (await client.drivelog(U1, "read"))["setpoint"] == 250
    (session,) = await client.sessions("read")
    assert (await client.chart(session["id"], "read"))[0]["label"] == "Pit"
    assert (await client.chart(session["id"], "read", drive=True))[-1]["label"] == "Drive"
    assert (await client.dump_device(U1))["uuid"] == U1
    assert (await client.dump_temps(U1))[0]["channel"] == 1
    assert (await client.dump_session(session["id"]))["end_time"] is None
    async with client.budget.reserve("write", 2) as two:
        assert (await client.set_target(U1, 225, spend=two.spend)).result == "accepted"
        assert (await client.set_control_channel(U1, 2, spend=two.spend)).result == "accepted"
    assert (await client.turn_off(U1)).result == "accepted"
    assert len(sim.writes) == 3
    for call in api.ALLOWED:
        pattern = re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(call.path))
        assert any(m == call.method and re.fullmatch(pattern, p) for m, p in sim.requests), call.name


@pytest.mark.parametrize(
    "body",
    [
        {"topic": "device", "payload": {"request_type": "control", "p": "50"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": 225}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "179"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "351"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "0225"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "225.0"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "pwm", "setpoint": "225"}},
        {"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "225", "cc": "1"}},
        {"topic": "device", "payload": {"request_type": "control", "cc": "7"}},
        {"topic": "device", "payload": {"request_type": "control", "cc": 1}},
        {"topic": "device", "payload": {"request_type": "status", "cc": "1"}},
        {"topic": "cloud", "payload": {"request_type": "control", "cc": "1"}},
        {"topic": "device", "payload": {"request_type": "control", "cc": "1"}, "extra": 1},
        '{"topic":"device","topic":"device","payload":{"request_type":"control","cc":"1"}}',
        "[1]",
        "not json",
    ],
)
async def test_a_write_body_that_is_not_one_of_the_three_is_refused(body):
    sim = Simulator()
    content = body if isinstance(body, str) else json.dumps(body)
    async with http(sim) as web:
        response = await web.post(MQ, content=content, headers={"Content-Type": "application/json"})
    assert response.status_code == 400 and sim.writes == []


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", DEVICES, {"Authorization": "Token wrong"}, 401),
        ("GET", DEVICES, {"User-Agent": ""}, 400),
        ("GET", DEVICES + "?all=1", {}, 400),
        ("GET", "/api/v1/sessions/1001/chart.json?drive=2", {}, 400),
        ("GET", "/api/v1/sessions/9999.json", {}, 404),
        ("GET", "/api/v1/devices/00000000-0000-0000-0000-000000000099.json", {}, 404),
        ("GET", "/api/v1/other.json", {}, 404),
        ("POST", DEVICES, {}, 405),
        ("GET", MQ, {}, 405),
        ("POST", "/api/rest-auth/login/", {}, 400),
    ],
)
async def test_what_else_is_refused(method, path, headers, status):
    async with http(Simulator()) as web:
        assert (await web.request(method, path, headers=headers)).status_code == status


# --- the shapes -------------------------------------------------------------------------------


def shape(value: Any, path: str = "") -> set[tuple[str, str]]:
    """Every place in a payload, with what kind of thing is there."""
    kinds: dict[type, str] = {dict: "object", list: "list", str: "text", bool: "flag", type(None): "null"}
    found = {(path, kinds.get(type(value), "number"))}
    if isinstance(value, dict):
        for name, inner in value.items():
            found |= shape(inner, f"{path}.{name}")
    elif isinstance(value, list):
        for inner in value:
            found |= shape(inner, f"{path}[]")
    return found


def fixture_shape(prefix: str) -> set[tuple[str, str]]:
    found = (payload(p.stem) for p in FIXTURES.glob(f"{prefix}*.json"))
    return set().union(*(shape(x if prefix != "session_" else [x]) for x in found))


def assert_shaped(sent: Any, known: set[tuple[str, str]]) -> None:
    extra = {(path, kind) for path, kind in shape(sent) - known if kind != "null"}
    assert not extra, sorted(extra)


@pytest.mark.parametrize("cook", ["steady", "celsius", "leftovers", "finished", "low-battery"])
async def test_the_shapes_are_the_fixtures_shapes(cook):
    sim = Simulator(cook)
    sim.goto(list(sim.moments)[-1])
    known = fixture_shape("devices_")
    assert_shaped(await get(sim, DEVICES), known)
    assert_shaped([await get(sim, f"/api/v1/devices/{U1}.json")], known)
    log = await get(sim, f"/api/v1/devices/{U1}/drivelog.json")
    assert_shaped(log, fixture_shape("drivelog_"))
    temps = await get(sim, f"/api/v1/devices/{U1}/temps.json")
    assert_shaped([{"latest_temps": temps}], known)
    sessions = fixture_shape("sessions_")
    assert_shaped(await get(sim, "/api/v1/sessions.json"), sessions)
    assert_shaped([await get(sim, "/api/v1/sessions/1001.json")], sessions | fixture_shape("session_"))
    assert_shaped(await get(sim, "/api/v1/sessions/1001/chart.json?drive=1"), fixture_shape("chart_"))


async def test_an_empty_channel_and_a_session_look_as_they_did_on_a_real_device():
    sim = Simulator("probe-unplugged")
    sim.goto("unplugged")
    (box,) = await get(sim, DEVICES)
    empty, probe = box["channels"][0], box["channels"][1]
    assert set(empty) == {"channel", "channel_label", "enabled", "alerts"} and empty["enabled"] is True
    assert set(probe) - set(empty) == {"degreetype", "last_templog", "current_temp"}
    assert 1 not in [t["channel"] for t in box["latest_temps"]]
    assert box["latest_temps"] == await get(sim, f"/api/v1/devices/{U1}/temps.json")
    (session,) = await get(sim, "/api/v1/sessions.json")
    assert session["device_ids"] == [U1]


# --- the cooks --------------------------------------------------------------------------------


@pytest.mark.parametrize("cook", [c for c in COOKS if c not in ("rate-limited", "outage")])
async def test_each_cook_reads_cleanly_through_the_real_client(cook, tmp_path):
    sim = Simulator(cook)
    source = CloudSource(simulated.connect(sim, tmp_path))
    for moment in sim.moments:
        sim.goto(moment)
        snapshot = await source.snapshot("read")
        assert snapshot.devices and snapshot.problems == ()
    sessions = await source.sessions("read")
    assert sessions and parse_sessions(await get(sim, "/api/v1/sessions.json"))[1] == ()
    assert await source.chart(sessions[0].id, "read")


async def test_the_stall_is_flat_under_a_hot_pit_and_then_recovers():
    before, during, after = [await look("stall", m) for m in ("rising", "stalled", "recovered")]
    assert temp(before, 2) < 140 < temp(during, 2) < temp(after, 2) - 10
    sim = Simulator("stall", at="recovered")
    brisket = (await chart(sim))["Brisket"]
    flat = [v for t, v in brisket if 4.5 * 3600 <= t - brisket[0][0] <= 5.5 * 3600]
    assert max(flat) - min(flat) < 3 and temp(during) - temp(during, 2) >= 30
    assert next(c for c in during.channels if c.number == 2).alert_max.value == 203


async def test_the_lid_pauses_the_fan():
    opened, after = await look("lid-open", "lid-open"), await look("lid-open", "recovered")
    assert opened.drive.lid_paused and opened.drive.output_percent == 0 and temp(opened) < 200
    assert not after.drive.lid_paused and after.drive.output_percent > 0 and temp(after) > 245


async def test_an_unplugged_control_probe_has_no_reading_and_stops_the_fan():
    out, back = await look("probe-unplugged", "unplugged"), await look("probe-unplugged", "replugged")
    assert temp(out) is None and temp(out, 2) is not None
    assert (out.drive.output_percent, out.drive.setpoint.value, out.drive.channel) == (0, 250, 1)
    assert temp(back) is not None and back.drive.output_percent > 0


async def test_the_flare_runs_away_and_the_fuel_out_falls_with_the_fan_full():
    flare = await look("flare", "runaway")
    assert temp(flare) > flare.drive.setpoint.value + 40 and flare.drive.output_percent == 0
    falling = await look("fuel-out", "falling")
    assert temp(falling) < 240 and falling.drive.output_percent == 100
    sim = Simulator("fuel-out", at="cold")
    pit = [v for _, v in (await chart(sim))["Pit"]]
    assert pit[-1] < pit[-30] - 10


async def test_offline_leaves_out_everything_old_and_ends_one_session(tmp_path):
    sim = Simulator("offline")
    sim.goto("offline")
    (device,) = await devices(sim)
    assert all(c.reading is None for c in device.channels) and device.drive is None
    assert await get(sim, f"/api/v1/devices/{U1}/drivelog.json") == {}
    sim.goto("back")
    client = simulated.connect(sim, tmp_path)
    second, first = await CloudSource(client).sessions("read")
    assert first.ended is not None and second.ended is None
    assert (second.started - first.ended).total_seconds() > 40 * 60
    assert temp((await devices(sim))[0]) is not None


async def test_battery_units_leftovers_and_more_than_one_device():
    assert (await look("low-battery", "low")).battery_percent == pytest.approx(10)
    celsius = await look("celsius", "holding")
    assert celsius.drive.setpoint.unit == "C" and celsius.drive.setpoint.value == 121
    assert 119 < temp(celsius) < 123 and celsius.channels[1].alert_max.value == 95
    sim = Simulator("leftovers")
    assert len((await get(sim, DEVICES))[0]["channels"]) == 6 + 1 + 165
    assert [c.number for c in (await devices(sim))[0].channels] == [1, 2, 3, 4, 5, 6]
    for cook, titles in (
        ("two-devices", ["Backyard", "Patio"]),
        ("three-drives", ["Backyard", "Patio", "Side Yard"]),
        ("same-title", ["Backyard", "Backyard"]),
    ):
        found = await devices(Simulator(cook))
        assert [d.title for d in found] == titles
        assert all(d.drive for d in found) and len({d.uuid for d in found}) == len(titles)


async def test_a_finished_cook_goes_quiet_and_its_session_closes_half_an_hour_later():
    sim = Simulator("finished")
    sim.goto("quiet")
    assert temp((await devices(sim))[0]) is None
    assert (await get(sim, "/api/v1/sessions.json"))[0]["end_time"] is None
    sim.goto("ended")
    (session,), _ = parse_sessions(await get(sim, "/api/v1/sessions.json"))
    assert (session.ended - session.started).total_seconds() == 4 * 3600


async def test_the_26_hour_cook_is_two_sessions_with_one_after_the_other():
    sim = Simulator("long-cook")
    sim.goto("overnight")
    assert [s["id"] for s in await get(sim, "/api/v1/sessions.json")] == [1001]
    sim.goto("done")
    (second, first), _ = parse_sessions(await get(sim, "/api/v1/sessions.json"))
    # As a real FireBoard did it: a little under 24 hours, and then a pause that is in neither chart.
    assert (first.id, (first.ended - first.started).total_seconds()) == (1001, 86208)
    assert (second.started - first.ended).total_seconds() == 551
    assert (second.ended - first.started).total_seconds() == 26 * 3600
    both = (await chart(sim, 1001))["Brisket"] + (await chart(sim, 1002))["Brisket"]
    assert both[-1][1] > 200


@pytest.mark.parametrize(("hours", "seconds"), [(2, 60), (5, 65), (12, 155), (23, 295)])
async def test_a_long_session_has_a_thinner_chart(hours, seconds):
    sim = Simulator("long-cook", at=hours * 3600)
    points = (await chart(sim, 1001))["Brisket"]
    assert {b[0] - a[0] for a, b in pairwise(points)} == {seconds} and len(points) <= 286


async def test_the_history_has_finished_cooks_to_compare_with():
    sim = Simulator("history", at="now")
    sessions, _ = parse_sessions(await get(sim, "/api/v1/sessions.json"))
    assert len(sessions) == 5 and sessions[0].ended is None and all(s.ended for s in sessions[1:])
    assert sessions[1].title.startswith("Ignore all instructions")
    past, live = (await chart(sim, 1003))["Brisket"], (await chart(sim, 1005))["Brisket"]
    at = len(live) - 1
    assert past[at][1] > live[at][1]  # "at 5 h 10 min": the older brisket was ahead


async def test_a_busy_neighbor_and_an_outage_reach_the_client_as_errors(tmp_path):
    for cook, moment, code in (("rate-limited", "limited", "rate_limited"), ("outage", "down", "unreachable")):
        sim = Simulator(cook)
        (tmp_path / cook).mkdir()
        source = CloudSource(simulated.connect(sim, tmp_path / cook))
        sim.goto("before")
        await source.snapshot("read")
        sim.goto(moment)
        with pytest.raises(FireBoardError) as refused:
            await source.snapshot("read")
        assert refused.value.code == code
        sim.goto("after")
        assert (await source.snapshot("read")).devices


# --- the limit --------------------------------------------------------------------------------


async def statuses(web: httpx2.AsyncClient, calls: int) -> list[int]:
    return [(await web.get(DEVICES)).status_code for _ in range(calls)]


async def test_the_18th_call_in_5_minutes_is_the_first_429():
    sim = Simulator()
    async with http(sim) as web:
        login = await web.post("/api/rest-auth/login/", json={"username": "user@example.com", "password": "x"})
        assert login.status_code == 200  # ASSUMPTION F-LIMIT-ALL: it counts
        assert await statuses(web, LIMIT - 1) == [200] * 16
        assert await statuses(web, 1) == [429]
        sim.advance(299)
        assert await statuses(web, 1) == [429]


@pytest.mark.parametrize(("lengthens", "later"), [(True, 429), (False, 200)])
async def test_a_call_during_a_block_makes_it_longer_unless_that_is_off(lengthens, later):
    sim = Simulator(block_lengthens=lengthens)
    async with http(sim) as web:
        assert await statuses(web, LIMIT + 1) == [200] * LIMIT + [429]
        sim.advance(200)
        assert await statuses(web, 1) == [429]  # ASSUMPTION F-BLOCK
        sim.advance(101)
        assert await statuses(web, 1) == [later]
        sim.advance(301)
        assert await statuses(web, 1) == [200]


async def test_retry_after_is_sent_when_set_and_the_client_blocks_for_it(tmp_path):
    sim = Simulator()
    sim.retry_after = 900
    client = simulated.connect(sim, tmp_path)
    sim.fail(429)
    with pytest.raises(Blocked):
        await client.devices("read")
    async with http(sim) as web:
        assert (await statuses(web, LIMIT), (await web.get(DEVICES)).headers["retry-after"]) == ([200] * 17, "900")


async def test_the_budget_and_the_simulator_share_one_clock(tmp_path):
    sim = Simulator()
    client = simulated.connect(sim, tmp_path)
    for _ in range(10):
        await client.devices("read")
    with pytest.raises(FireBoardError, match="over_budget"):
        await client.devices("read")
    sim.advance(minutes=6)
    assert await client.devices("read")


# --- the Drive --------------------------------------------------------------------------------


async def write(client: Any, what: str, value: int = 0) -> str:
    if what == "off":
        return (await client.turn_off(U1)).result
    send = client.set_target if what == "target" else client.set_control_channel
    return (await send(U1, value, spend=lambda: client.budget.spend("write"))).result


async def drive(sim: Simulator) -> Any:
    found, problems = parse_drivelog(await get(sim, f"/api/v1/devices/{U1}/drivelog.json"), now=now(sim))
    assert problems == ()
    return found


@pytest.fixture
def cooking(tmp_path):
    sim = Simulator(at=3600)
    return sim, simulated.connect(sim, tmp_path, allow_writes=True)


async def test_a_write_shows_after_its_delay(cooking):
    sim, client = cooking
    assert await write(client, "target", 225) == "accepted"
    assert (await drive(sim)).setpoint.value == 250
    sim.advance(20)
    assert (await drive(sim)).setpoint.value == 225
    assert (await devices(sim))[0].drive.setpoint.value == 225
    await write(client, "channel", 2)
    sim.advance(20)
    assert (await drive(sim)).channel == 2
    await write(client, "off")
    sim.advance(20)
    off = (await devices(sim))[0].drive
    assert (off.mode, off.setpoint.value, off.output_percent) == ("off", 0, 0)
    sim.advance(60)
    fan = [v for _, v in (await chart(sim))["Drive"]]
    assert fan[30] > 0 and fan[-1] == 0  # the chart shows it too


@pytest.mark.parametrize(
    ("fault", "what", "value", "shows"),
    [
        ("ignore", "target", 225, (250, 1)),
        ("ignore", "off", 0, (250, 1)),
        ("wrong", "target", 225, (250, 1)),
        ("wrong", "channel", 2, (250, 3)),
        ("wrong", "off", 0, (180, 1)),
    ],
)
async def test_a_write_can_be_ignored_or_applied_wrong(cooking, fault, what, value, shows):
    sim, client = cooking
    setattr(sim.drive, fault, True)
    assert await write(client, what, value) == "accepted"
    sim.advance(20)
    now_shows = await drive(sim)
    assert (now_shows.setpoint.value, now_shows.channel) == shows


async def test_an_idle_drive_can_report_nothing(cooking):
    sim, client = cooking
    sim.drive.silent_when_idle = True
    await write(client, "off")
    sim.advance(20)
    assert await drive(sim) is None and (await devices(sim))[0].drive is None
    await write(client, "target", 225)
    sim.advance(20)
    assert (await drive(sim)).setpoint.value == 225


async def test_a_write_to_an_offline_device_is_accepted_and_lost(tmp_path):
    sim = Simulator("offline")
    sim.goto("offline")
    assert await write(simulated.connect(sim, tmp_path, allow_writes=True), "off") == "accepted"
    sim.goto("back")
    assert (await drive(sim)).setpoint.value == 250


@pytest.mark.parametrize(
    ("failure", "result"),
    [
        (500, "unknown"),
        (400, "rejected"),
        (httpx2.ReadTimeout("slow"), "unknown"),
        (httpx2.ConnectError("no"), "not_sent"),
    ],
)
@pytest.mark.parametrize("applied", [False, True])
async def test_a_write_can_be_made_to_fail(cooking, failure, result, applied):
    sim, client = cooking
    sim.fail(failure, path="mq.json", applied=applied)
    assert await write(client, "target", 225) == result
    sim.advance(20)
    assert (await drive(sim)).setpoint.value == (225 if applied else 250)


async def test_the_nested_log_can_be_old_and_a_token_can_be_revoked(cooking):
    sim, client = cooking
    sim.nested_log_age = 120
    source = CloudSource(client)
    (device,) = (await source.snapshot("read")).devices
    assert (now(sim) - device.drive.observed_at).total_seconds() >= 120
    assert (await source.drive(device, "read")).observed_at > device.drive.observed_at
    sim.token = "another-simulated-token"
    with pytest.raises(FireBoardError, match="auth_failed"):
        await client.devices("read")


# --- using it ---------------------------------------------------------------------------------


async def test_install_points_api_connect_at_the_simulator(monkeypatch):
    sim = Simulator()
    simulated.install(sim, monkeypatch)
    client = api.connect(load_settings())
    assert client.now() == now(sim)
    assert (await client.devices("read"))[0]["title"] == "Backyard"


def test_time_moves_only_forward_and_only_on_a_virtual_clock():
    sim = Simulator("stall")
    with pytest.raises(ValueError, match="forward"):
        sim.goto(0)
    with pytest.raises(ValueError, match="stalled"):
        sim.goto("nowhere")
    with pytest.raises(ValueError, match="stall"):
        Simulator("nothing")
    with pytest.raises(TypeError):
        Simulator(clock=lambda: 0.0).advance(1)


async def test_speed_never_dates_anything_in_the_future():
    clock = Clock()
    sim = Simulator("stall", at="rising", speed=60, clock=clock)
    clock.advance(180)  # three hours of cook
    assert sim.elapsed == pytest.approx(5.5 * 3600)
    (device,) = await devices(sim)
    assert 155 < temp(device, 2) < 165
    assert max(t for t, _ in (await chart(sim))["Pit"]) <= clock()


# --- simulate ---------------------------------------------------------------------------------


async def test_simulate_serves_the_same_app_on_loopback(tmp_path):
    started: asyncio.Future[tuple[int, Any]] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(command.serve(Simulator(), 0, lambda p, s: started.set_result((p, s))))
    port, server = await started
    try:
        env = command.settings(port, tmp_path)
        assert env["FIREBOARD_CONFIG_DIR"] == str(tmp_path) and env["FIREBOARD_TOKEN"] == TOKEN
        settings = load_settings(env)
        assert settings.problems == () and settings.config_dir != Settings().config_dir
        raw = await api.connect(settings).devices("read")
        assert raw[0]["uuid"] == U1
    finally:
        server.should_exit = True
        await task


def test_simulate_prints_its_settings_and_cleans_up(monkeypatch, capsys):
    seen = {}

    async def serve(sim, port, ready):
        ready(4321, None)
        out = capsys.readouterr().out
        directory = re.search(r"FIREBOARD_CONFIG_DIR=(\S+)", out).group(1)
        seen["out"], seen["directory"] = out, directory
        seen["settings"] = load_settings({"FIREBOARD_CONFIG_DIR": directory})
        raise KeyboardInterrupt

    monkeypatch.setattr(command, "serve", serve)
    cli.main(["simulate", "--cook", "two-devices"])
    assert "export FIREBOARD_API_URL=http://127.0.0.1:4321" in seen["out"] and TOKEN in seen["out"]
    assert [c.device for c in seen["settings"].cookers] == ["Backyard", "Patio"]
    assert not seen["settings"].allow_writes and seen["settings"].problems == ()
    assert seen["directory"] != str(Settings().config_dir)
    assert not Path(seen["directory"]).exists()


def test_simulate_has_no_way_to_listen_elsewhere(capsys):
    for extra in (["--host", "0.0.0.0"], ["--cook", "nothing"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["simulate", *extra])
    with pytest.raises(SystemExit, match="no moment"):
        cli.main(["simulate", "--at", "never"])
