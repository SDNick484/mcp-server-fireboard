"""``doctor --dump``: its files become fixtures in a public repository, so nothing identifying may be in them.

The identifiers planted here are invented. UUIDs are put together at run time, so that this file holds none.
"""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fireboard_mcp import api, cli
from fireboard_mcp.config import load_settings
from fireboard_mcp.doctor import ANCHOR, DUMPS, Scrubber, run_dump
from fireboard_mcp.parse import parse_chart, parse_devices, parse_drivelog, parse_sessions
from fireboard_mcp.sim import Simulator, cooks

from . import simulated
from .fake_cloud import payload


def uuid_of(tail: str) -> str:
    return "-".join(("7f3c9a12", "4b8e", "4d2a", "9c61", f"0a5e8d1f2b{tail}"))


DEVICE_UUID = uuid_of("34")
ACCOUNT_UUID = uuid_of("99")
TOKEN_LIKE = "0123456789abcdef" * 2 + "01234567"
PLANTS = (
    "PLANT-SSID",
    "PLANT-TITLE",
    "PLANT-SERIAL",
    "user@example.com",
    "198.51.100.23",
    "00:00:5e:00:53:af",
    TOKEN_LIKE,
    ACCOUNT_UUID,
)
LATITUDE = 37.123456
IP_NUMBER = 3325256727
ACCOUNT_NUMBER = 88812345
# What an endpoint might hold that nothing here has heard of.
UNKNOWN = {
    "owner": {"email": "user@example.com", "id": ACCOUNT_NUMBER, "uuid": ACCOUNT_UUID},
    "user_id": ACCOUNT_NUMBER,
    "account": ACCOUNT_NUMBER,
    "latitude": LATITUDE,
    "location": {"x": LATITUDE, "y": -LATITUDE, "temp": "PLANT-TITLE"},
    "ip_as_number": IP_NUMBER,
    "public": False,
    "joined": "2019-05-06T07:08:09.123456-07:00",
    "notes": f"call user@example.com about {ACCOUNT_UUID} on PLANT-SSID",
    "hosts": ["198.51.100.23", "00:00:5e:00:53:af", TOKEN_LIKE, "https://app.example.com/PLANT-SERIAL"],
    "by_uuid": {ACCOUNT_UUID: {"name": "PLANT-SSID"}, "PLANT-SERIAL": 1, "S2F123456": 2, "00005e0053af": 3},
    "by_address": {"198.51.100.23": 1, "00:00:5e:00:53:af": 2, "user@example.com": 3},
}


def plant(value: Any, name: str = "") -> Any:
    """Every string that is not an id or a time gets identifiers, and every object gets unknown fields."""
    if isinstance(value, list):
        return [plant(v, name) for v in value]
    if isinstance(value, dict):
        return {**{k: plant(v, k) for k, v in value.items()}, **UNKNOWN}
    if not isinstance(value, str) or name in ("uuid", "device", "created", "start_time", "end_time"):
        return value
    return f"{value} {' '.join(PLANTS)}"


class Planted(Simulator):
    def _route(self, *args: Any) -> Any:
        return plant(super()._route(*args))


@pytest.fixture
def real_uuid(monkeypatch):
    monkeypatch.setattr(cooks.Box, "uuid", property(lambda box: DEVICE_UUID))


async def dump(sim: Simulator, monkeypatch, directory: Path) -> tuple[bool, str, dict[str, Any]]:
    simulated.install(sim, monkeypatch)
    said: list[str] = []
    ok, lines = await run_dump(load_settings(), directory, say=said.append)
    files = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))}
    return ok, "\n".join(said + lines), {name: doc["payload"] for name, doc in files.items()}


def everything_in(directory: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.json")))


def forbidden(sim: Simulator) -> list[str]:
    titles = [box.title for box in sim.script.boxes]
    titles += [run.title for box in sim.script.boxes for run in box.runs]
    labels = [probe.label for box in sim.script.boxes for run in box.runs for probe in run.probes]
    return [*titles, *labels, "MARKER", DEVICE_UUID, DEVICE_UUID.replace("-", ""), sim.token, "192.0.2.", "2026-"]


@pytest.mark.anyio
async def test_a_dump_holds_every_endpoint_and_nothing_that_identifies(real_uuid, monkeypatch, tmp_path):
    sim = Simulator(at="holding")
    out = tmp_path / "dump"
    ok, shown, files = await dump(sim, monkeypatch, out)
    assert ok, shown
    assert set(files) == set(DUMPS)
    text = everything_in(out)
    for secret in forbidden(sim):
        assert secret.lower() not in text.lower(), secret
        if secret not in ("Drive", "2026-"):
            assert secret not in shown, secret
    assert [method for method, _ in sim.requests] == ["GET"] * len(DUMPS)
    assert f"up to {len(DUMPS)} calls" in shown and "Read every file before you share it" in shown
    # The names and the shape stay, so that an unknown field is found.
    assert set(files["device"]["device_log"]) == {"ssid", "macaddr", "internalIP", "publicIP", "serial"}
    assert set(files["device"]["device_log"].values()) == {"<text>", "<ip address>"}


@pytest.mark.anyio
async def test_identifiers_planted_everywhere_do_not_come_out(real_uuid, monkeypatch, tmp_path):
    sim = Planted(at="holding")
    out = tmp_path / "dump"
    ok, shown, files = await dump(sim, monkeypatch, out)
    assert ok, shown
    assert set(files) == set(DUMPS)
    text = everything_in(out)
    for secret in [*forbidden(sim), *PLANTS, str(LATITUDE), str(IP_NUMBER), str(ACCOUNT_NUMBER), "2019-", "-07:00"]:
        assert secret.lower() not in text.lower(), secret
    for secret in ("7f3c9a12", "S2F123456", "00005e0053af", "about"):
        assert secret.lower() not in text.lower(), secret
    device = files["device"]
    assert device["latitude"] == "<decimal>" and device["ip_as_number"] == "<integer>"
    assert device["public"] == "<boolean>" and device["account"] == "<integer>"
    assert device["location"] == {"x": "<decimal>", "y": "<decimal>", "temp": "<text>"}
    assert device["joined"] == "<time 9999-99-99T99:99:99.999999-99:99>"
    assert device["notes"] == "<text>"
    assert device["hosts"] == ["<ip address>", "<mac address>", "<text>", "<url>"]
    # A name that is data is replaced too.
    assert all(re.fullmatch(r"<name \d+>|name", k) for k in device["by_address"])
    assert all(re.fullmatch(r"<name \d+>", k) for k in device["by_uuid"])
    # One id, one stand-in, in every field and every file.
    assert device["user_id"] == device["owner"]["id"] == files["sessions"][0]["owner"]["id"]
    assert device["owner"]["uuid"] == files["chart"][0]["owner"]["uuid"] != device["uuid"]


@pytest.mark.anyio
async def test_the_parsers_read_a_dump_and_the_files_stay_linked(real_uuid, monkeypatch, tmp_path):
    sim = Simulator(at="holding")
    _, _, files = await dump(sim, monkeypatch, tmp_path / "dump")

    devices, problems = parse_devices(files["devices"], now=ANCHOR)
    assert problems == ()
    (device,) = devices
    assert device.model == "FBX2D" and device.channel_count == 6
    assert sum(c.reading is not None for c in device.channels) == 3
    assert device.drive is not None and device.drive.mode == "auto" and device.drive.setpoint is not None
    assert device.drive.setpoint.value == 250

    drive, problems = parse_drivelog(files["drivelog"], now=ANCHOR)
    assert problems == () and drive is not None and drive.channel == 1
    # The newest time is the anchor, and nothing is in the future.
    assert drive.observed_at == device.drive.observed_at == ANCHOR

    sessions, problems = parse_sessions(files["sessions"])
    assert problems == () and sessions[0].ended is None
    assert sessions[0].device_refs == (device.uuid,)
    assert ANCHOR - sessions[0].started == timedelta(seconds=sim.elapsed)
    assert files["session"]["id"] == sessions[0].id

    for name in ("chart", "chart_drive"):
        series, problems = parse_chart(files[name], devices=devices)
        assert problems == ()
        assert {s.device_key for s in series} == {device.key}
    assert [s.kind for s in series] == ["probe", "probe", "probe", "drive"]
    assert [s.label for s in series[:3]] == [c.label for c in device.channels[:3]]
    assert series[0].points[0][0] == sessions[0].started.timestamp()
    assert files["device"]["title"] == device.title
    assert {t["channel"] for t in files["temps"]} == {1, 2, 3}


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("devices_secrets", "devices"),
        ("devices_six_f", "devices"),
        ("devices_celsius", "devices"),
        ("devices_leftovers", "devices"),
        ("devices_nulls", "devices"),
        ("drivelog_string_mode", "drivelog"),
        ("drivelog_int_mode", "drivelog"),
        ("drivelog_empty", "drivelog"),
        ("sessions_uuids", "sessions"),
        ("sessions_numeric_ids", "sessions"),
        ("chart_channel_ids", "chart"),
        ("chart_no_channel_ids", "chart"),
        ("chart_drive", "chart"),
    ],
)
def test_the_parsers_read_a_scrubbed_fixture_like_the_original(name, kind):
    raw = payload(name)
    clean = Scrubber().scrub({kind: raw})[kind]
    assert "MARKER" not in json.dumps(clean)

    def shape(value: Any) -> Any:
        if kind == "devices":
            devices, problems = parse_devices(value, now=datetime.now(ANCHOR.tzinfo))
            return len(problems), [
                (
                    d.channel_count,
                    d.battery_percent,
                    [(c.number, c.enabled, c.reading and c.reading.value) for c in d.channels],
                )
                for d in devices
            ]
        if kind == "drivelog":
            drive, problems = parse_drivelog(value, now=datetime.now(ANCHOR.tzinfo))
            return problems, drive and (drive.output_percent, drive.mode, drive.mode_raw, drive.channel)
        if kind == "sessions":
            sessions, problems = parse_sessions(value)
            return problems, [(len(s.device_refs), s.ended and s.ended - s.started) for s in sessions]
        series, problems = parse_chart(value)
        return len(problems), [(s.channel, s.kind, [y for _, y in s.points]) for s in series]

    assert shape(clean) == shape(raw)


def test_what_a_real_device_showed_to_be_safe_stays():
    raw = {
        "model": "FBX2D",
        "model_name": "FireBoard 2 Drive",
        "degreetype": 2,
        "last_templog": "2024-07-04T18:30:00Z",
        "channels": [{"channel": 2, "alerts": [{"channel": 2, "temp_max": 150.0, "id": 77}]}],
    }
    clean = Scrubber().scrub({"device": raw})["device"]
    assert (clean["model_name"], clean["degreetype"]) == ("FireBoard 2 Drive", 2)
    assert clean["last_templog"] == "2020-01-01T12:00:00Z"
    assert clean["channels"][0]["alerts"] == [{"channel": 2, "temp_max": 150.0, "id": 1001}]
    assert Scrubber().scrub({"device": {"model_name": "PLANT-TITLE"}})["device"]["model_name"] == "<text>"


def test_times_keep_their_form_and_distances_and_lose_their_date():
    times = [
        "2024-07-04T18:30:00Z",
        "2024-07-04 18:30:05 UTC",
        "2024-07-04T11:30:10.250000-07:00",
        "2024-07-04T20:30:15+0200",
        "2024-07-04T18:30:20",
    ]
    clean = Scrubber().scrub({"sessions": [{"created": t} for t in times]})["sessions"]
    assert [c["created"] for c in clean] == [
        "2020-01-01T11:59:40Z",
        "2020-01-01 11:59:45 UTC",
        "2020-01-01T11:59:50.250000+00:00",
        "2020-01-01T11:59:55+0000",
        "2020-01-01T12:00:00",
    ]


def test_unix_times_move_with_the_others():
    start = 1_720_000_000
    clean = Scrubber().scrub({"chart": [{"x": [start, start + 60, (start + 120) * 1000], "y": [1, 2, 3]}]})["chart"]
    first, second, third = clean[0]["x"]
    assert second == int(ANCHOR.timestamp()) - 60 and second - first == 60
    assert third == int(ANCHOR.timestamp()) * 1000


@pytest.mark.parametrize(
    "value",
    [
        "PLANT-SSID",
        "x" * 100_000,
        10**30,
        -(10**30),
        float("nan"),
        float("inf"),
        IP_NUMBER,
        ["PLANT-SSID", [IP_NUMBER]],
        {"PLANT-SSID": IP_NUMBER},
        "2024-99-99T00:00:00Z",
        f"probe {ACCOUNT_UUID}",
        "٣٧٫١٢",
    ],
)
def test_a_hostile_value_in_any_known_field_does_not_come_out(value):
    fields = list(DUMPS["device"]) + ["channels", "last_drivelog", "latest_temps"]
    raw = {name: value for name in fields}
    raw["channels"] = [{name: value for name in DUMPS["device"]["channels"][0]}]
    raw["last_drivelog"] = {name: value for name in DUMPS["drivelog"]}
    documents = {
        "device": raw,
        "chart": [{name: value for name in DUMPS["chart"][0]} | {"x": [value], "y": [value]}],
        "sessions": [{name: value for name in DUMPS["session"]} | {"device_ids": [value], "devices": [value]}],
    }
    text = json.dumps(Scrubber().scrub(documents), allow_nan=False)
    for secret in ("PLANT", str(IP_NUMBER), "x" * 100, "1" + "0" * 30, "7f3c9a12", "2024-", "\\u0663"):
        assert secret not in text, secret


def test_unexpected_shapes_and_deep_nesting():
    deep: Any = "PLANT-SSID"
    for _ in range(3000):
        deep = {"inner": [deep]}
    wrapped = {"count": 2, "results": [{"title": "PLANT-TITLE", "temp": 37}]}
    clean = Scrubber().scrub({"devices": wrapped, "device": deep, "temps": "PLANT-SSID", "session": None})
    text = json.dumps(clean)
    assert "PLANT" not in text and "<nested too deep>" in text
    # A wrapper around the list is not the shape that is known, so its values stay out and its names show.
    assert clean["devices"] == {"count": "<integer>", "results": [{"title": "<text>", "temp": "<integer>"}]}
    assert clean["temps"] == "<text>" and clean["session"] is None


def test_an_id_that_is_a_serial_is_replaced_and_still_linked():
    documents = {
        "devices": [{"uuid": "PLANTSERIAL1", "id": "4471"}],
        "sessions": [{"device_ids": ["PLANTSERIAL1", 4471]}],
    }
    clean = Scrubber().scrub(documents)
    device = clean["devices"][0]
    assert "PLANT" not in json.dumps(clean) and "4471" not in json.dumps(clean)
    assert clean["sessions"][0]["device_ids"] == [device["uuid"], int(device["id"])]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
@pytest.mark.parametrize("umask", [0o000, 0o277])
@pytest.mark.anyio
async def test_only_the_user_can_read_the_files(monkeypatch, tmp_path, umask):
    out = tmp_path / "dump"
    simulated.install(Simulator(at="holding"), monkeypatch)
    settings = load_settings()
    api.connect(settings).budget.store.tracker_seen()  # the state file exists before the umask changes
    before = os.umask(umask)
    try:
        ok, _ = await run_dump(settings, out, say=lambda _: None)
    finally:
        os.umask(before)
    assert ok
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in out.iterdir()} == {0o600}


@pytest.mark.anyio
async def test_an_existing_directory_is_left_alone_and_no_call_is_made(monkeypatch, tmp_path):
    sim = Simulator()
    out = tmp_path / "dump"
    out.mkdir()
    (out / "devices.json").write_text("mine")
    simulated.install(sim, monkeypatch)
    ok, lines = await run_dump(load_settings(), out, say=lambda _: None)
    shown = "\n".join(lines)
    assert not ok and "already there" in shown and sim.requests == []
    assert (out / "devices.json").read_text() == "mine" and len(list(out.iterdir())) == 1


@pytest.mark.anyio
async def test_a_second_dump_stops_at_the_budget_with_what_it_has(monkeypatch, tmp_path):
    sim = Simulator(at="holding")
    await dump(sim, monkeypatch, tmp_path / "first")
    ok, lines = await run_dump(load_settings(), tmp_path / "second", say=lambda _: None)
    shown = "\n".join(lines)
    written = {p.stem for p in (tmp_path / "second").glob("*.json")}
    assert not ok and "over_budget" in shown and "Stopped there" in shown
    assert {"devices", "drivelog"} <= written < set(DUMPS)
    assert len(sim.requests) == len(DUMPS) + len(written)


@pytest.mark.anyio
async def test_a_429_stops_the_dump(monkeypatch, tmp_path):
    sim = Simulator(at="holding")
    sim.fail(429, path="drivelog")
    ok, shown, files = await dump(sim, monkeypatch, tmp_path / "dump")
    assert not ok and set(files) == {"devices"} and "rate_limited" in shown
    assert len(sim.requests) == 2


@pytest.mark.anyio
async def test_one_endpoint_that_fails_does_not_hide_the_others(monkeypatch, tmp_path):
    sim = Simulator(at="holding")
    sim.fail(404, path="temps.json")
    ok, shown, files = await dump(sim, monkeypatch, tmp_path / "dump")
    assert not ok and set(files) == set(DUMPS) - {"temps"} and "temps.json was not written" in shown


@pytest.mark.anyio
async def test_a_refused_token_leaves_no_directory(monkeypatch, tmp_path):
    sim = Simulator()
    simulated.install(sim, monkeypatch)
    sim.token = "another"
    out = tmp_path / "dump"
    ok, lines = await run_dump(load_settings(), out, say=lambda _: None)
    assert not ok and "auth_failed" in "\n".join(lines) and not out.exists() and len(sim.requests) == 1


@pytest.mark.anyio
async def test_without_a_token_nothing_is_made(tmp_path):
    ok, lines = await run_dump(load_settings(), tmp_path / "dump", say=pytest.fail)
    assert not ok and "no FireBoard token" in lines[0] and not (tmp_path / "dump").exists()


def test_the_command(monkeypatch, tmp_path, capsys):
    sim = Simulator(at="holding")
    simulated.install(sim, monkeypatch)
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)  # it would replace pytest's handlers
    out = tmp_path / "dump"
    with pytest.raises(SystemExit) as done:
        cli.main(["doctor", "--dump", str(out)])
    printed = capsys.readouterr()
    assert done.value.code == 0 and (out / "devices.json").is_file()
    assert sim.token not in printed.out + printed.err + everything_in(out)
    with pytest.raises(SystemExit) as refused:
        cli.main(["doctor", "--dump", str(out), "--online"])
    assert refused.value.code == 2
