"""Bluetooth readings from the device to an answer: the ``ble`` command, the broker, the merge, and what it may touch.

No test uses a radio. A fake device stands in for the library's client, and has only the three methods that may be
used. The broker is real, on loopback, as in test_ha.py. Every reading and address here is made up.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tomllib
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiomqtt
import pytest
from mcp import Client

from fireboard_mcp import ble, ble_host, ble_merge, cli, link, reads, server, track
from fireboard_mcp.ble import ChannelReading, parse_notification, to_message
from fireboard_mcp.config import Settings
from fireboard_mcp.models import Reading
from fireboard_mcp.sim import Simulator
from fireboard_mcp.sim.broker import Broker
from fireboard_mcp.store import StateUnavailable, Store, utc

from . import simulated, test_ha
from .drive_kit import Run, runner
from .test_cook import probe
from .test_drive import REFUSALS, TWO
from .test_ha import MINUTE, Home, Rig, until

pytestmark = pytest.mark.anyio

broker = test_ha.broker  # with MQTT_TEST_BROKER=mosquitto, the real one
threads_inline = test_ha.threads_inline

ROOT = Path(__file__).parent.parent
KEY = "1a2b3c4d"
ADDRESS = "AA:BB:CC:DD:EE:FF"
T0 = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)


def notification(temp: float = 65.8, channel: int = 1, at: datetime = T0, degreetype: int = 2) -> bytes:
    """In the form recorded on hardware."""
    date = at.strftime("%Y-%m-%d %H:%M:%S UTC")
    message = {"date": date, "p": True, "temp": temp, "channel": channel, "degreetype": degreetype}
    return json.dumps(message, separators=(",", ":")).encode()


# --- the rule: the newer reading, whole -----------------------------------------------------------------


def reading(value: float, age: float, source: str, unit: Any = "F") -> Reading:
    return Reading(value, unit, T0 - timedelta(seconds=age), source)


@pytest.mark.parametrize(
    ("cloud_age", "near_age", "shown"),
    [
        (30, 5, "bluetooth"),
        (5, 30, "cloud"),
        (10, 10, "cloud"),  # a tie
        (200, 59, "bluetooth"),
        (200, 61, "cloud"),  # quiet: the cloud's reading again, however old
        (None, 5, "bluetooth"),
        (None, 61, None),  # quiet, and the cloud has none: unplugged stays unplugged
        (30, None, "cloud"),
        (None, None, None),
        (30, -60, "cloud"),  # from after now
        (-60, 5, "cloud"),
    ],
)
def test_the_freshest_reading_is_shown_with_its_source(cloud_age, near_age, shown):
    cloud = None if cloud_age is None else reading(200, cloud_age, "cloud")
    near = None if near_age is None else reading(210, near_age, "bluetooth")
    found = reads.freshest(cloud, near, T0)
    assert found is {"cloud": cloud, "bluetooth": near, None: None}[shown]


def test_after_a_change_of_unit_each_reading_keeps_its_own():
    cloud, near = reading(212, 40, "cloud", "F"), reading(100, 2, "bluetooth", "C")
    assert reads.freshest(cloud, near, T0) is near
    assert reads.freshest(cloud, near, T0 + timedelta(minutes=2)) is cloud


def test_a_reading_comes_through_the_topic_as_it_was():
    for unit, value in (("F", 65.8), ("C", 18.0)):
        found = ChannelReading(3, Reading(value, unit, T0, "bluetooth"))  # type: ignore[arg-type]
        assert parse_notification(to_message(found)) == found
    # The device's own message is one too, so something else than the command may forward it.
    assert parse_notification(notification()) == ChannelReading(1, Reading(65.8, "F", T0, "bluetooth"))


# --- what track takes from the broker ---------------------------------------------------------------------


@pytest.fixture
def sim() -> Simulator:
    return Simulator(at="holding")


class Track:
    """A state file with the simulator's one device in it, and the merge beside it."""

    def __init__(self, sim: Simulator, config_dir: Path, port: int = 1) -> None:
        self.sim = sim
        self.client = simulated.connect(sim, config_dir)
        self.store: Store = self.client.budget.store
        self.settings = Settings(config_dir=config_dir, mqtt_url=f"mqtt://127.0.0.1:{port}", ble_merge=True)
        self.merge = ble_merge.Merge(self.settings, self.store)
        self.key = ""

    async def poll(self) -> None:
        self.key = (await track.CloudSource(self.client).snapshot("poll")).devices[0].key

    def now(self, ahead: float = 0) -> datetime:
        return utc(self.sim.clock() + ahead)

    async def take(self, payload: bytes, key: str | None = None, retained: bool = False) -> None:
        await self.merge.take(ble.topic("fireboard", key or self.key), payload, retained)

    async def saved(self) -> dict[int, Reading]:
        await self.merge.save()
        stored = self.store.bluetooth()
        assert set(stored) <= {self.key}
        return stored.get(self.key, {})


@pytest.fixture
async def on(sim, config_dir) -> Track:
    one = Track(sim, config_dir)
    await one.poll()
    return one


async def test_a_good_message_is_kept_with_its_source(on):
    await on.take(notification(221.5, 1, on.now(-3)))
    await on.take(notification(150, 2, on.now(-2)))
    found = await on.saved()
    assert {n: (r.value, r.unit, r.source) for n, r in found.items()} == {
        1: (221.5, "F", "bluetooth"),
        2: (150.0, "F", "bluetooth"),
    }


async def test_an_older_message_does_not_replace_a_newer_one(on):
    await on.take(notification(221, 1, on.now(-2)))
    await on.take(notification(215, 1, on.now(-20)))
    assert (await on.saved())[1].value == 221


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"bom",
        b"offline",
        b"225",
        b"\xff\xfe",
        b"[" * 100_000,
        b'{"command":"off"}',
        b'{"date":"2026-01-02 12:00:00 UTC","temp":' + b"9" * 2_000_000 + b"}",
        None,
        "text",
        225,
    ],
)
async def test_a_message_that_is_not_a_reading_is_dropped(on, caplog, payload, retained):
    for _ in range(3):
        await on.take(payload, retained=retained)
    assert await on.saved() == {}
    (line,) = caplog.records  # said once, with nothing of it
    assert line.name == "fireboard_mcp.ble_merge" and len(line.message) < 200


@pytest.mark.parametrize(
    "changed", [{"temp": 0}, {"temp": 5000}, {"temp": "225"}, {"degreetype": 3}, {"extra": "x" * 600}]
)
async def test_a_message_is_checked_as_a_notification_is(on, changed):
    await on.take(json.dumps({**json.loads(notification(at=on.now())), **changed}).encode())
    assert await on.saved() == {}


async def test_a_retained_message_is_dropped(on, caplog):
    await on.take(notification(at=on.now()), retained=True)
    assert await on.saved() == {} and "retained" in caplog.text


@pytest.mark.parametrize("key", ["00000000", "", "+", "a/b", "x" * 10_000])
async def test_an_unknown_device_is_dropped(on, caplog, key):
    await on.merge.take(ble.topic("fireboard", key), notification(at=on.now()), False)
    assert await on.saved() == {} and "not in the account" in caplog.text
    assert not key or key == "+" or key not in caplog.text


async def test_an_unknown_channel_is_dropped(on):
    await on.take(notification(channel=1, at=on.now()))
    await on.take(notification(channel=99, at=on.now()))
    assert set(await on.saved()) == {1}


async def test_nothing_is_known_before_the_first_device_list_and_a_new_one_is_seen(sim, config_dir):
    one = Track(sim, config_dir)
    one.key = "1a2b3c4d"
    await one.take(notification(at=one.now()))
    assert await one.saved() == {}
    await one.poll()
    sim.advance(ble_merge.KNOWN_S)
    await one.take(notification(at=one.now()))
    assert set(await one.saved()) == {1}


async def test_a_clock_that_is_a_little_ahead_does_not_make_a_reading_last_longer(on):
    await on.take(notification(230, 1, on.now(90)))
    kept = (await on.saved())[1]
    assert kept.observed_at == on.now()  # when it arrived
    cloud = Reading(225, "F", on.now(-30), "cloud")
    assert reads.freshest(cloud, kept, on.now()) is kept
    assert reads.freshest(cloud, kept, on.now(61)) is cloud


@pytest.mark.parametrize("off_by", [121, 86400, -61, -86400])
async def test_a_clock_that_is_far_off_makes_a_reading_count_for_nothing(on, caplog, off_by):
    for _ in range(5):
        await on.take(notification(at=on.now(off_by)))
        on.sim.advance(5)
    assert await on.saved() == {}
    assert [r.message for r in caplog.records if "clocks" in r.message] == [caplog.records[0].message]


async def test_a_clock_set_back_does_not_shut_out_what_comes_after(on, monkeypatch):
    await on.take(notification(230, 1, on.now()))
    now = on.store.clock() - 3600
    monkeypatch.setattr(on.store, "clock", lambda: now)
    await on.take(notification(200, 1, utc(now)))
    assert (await on.saved())[1].value == 200


async def test_a_flood_is_dropped_unread_and_ends(on, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    read = 0

    def counted(data: bytes) -> Any:
        nonlocal read
        read += 1
        return parse_notification(data)

    monkeypatch.setattr(ble_merge, "parse_notification", counted)
    for _ in range(5000):
        await on.take(b"{}")
    assert read == ble_merge.MOST
    on.sim.advance(ble_merge.WINDOW_S)
    await on.take(notification(at=on.now()))
    assert set(await on.saved()) == {1}
    assert len([r for r in caplog.records if "too many" in r.message]) == 1
    on.sim.advance(ble_merge.FADE_S)
    await on.merge.save()
    assert len([r for r in caplog.records if "flood: over after 5 minutes" in r.message]) == 1


async def test_a_state_file_that_cannot_be_written_is_tried_again(on, monkeypatch):
    await on.take(notification(at=on.now()))
    with monkeypatch.context() as broken:
        broken.setattr(on.store, "save_bluetooth", lambda _: (_ for _ in ()).throw(StateUnavailable()))
        await on.merge.save()
    assert set(await on.saved()) == {1}


async def test_a_value_that_another_version_wrote_is_no_reading(on):
    on.store.set_meta("bluetooth", '{"x": 1}')
    assert on.store.bluetooth() == {}


# --- through the broker -------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def running(tasks: tuple[asyncio.Task[None], ...]) -> AsyncIterator[None]:
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=5)
        assert not pending


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No wait between two tries takes any time. Returns how long each would have been."""
    waits: list[float] = []

    async def pause(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(0.005)

    monkeypatch.setattr(link, "pause", pause)
    monkeypatch.setattr(ble_merge, "SAVE_S", 0.01)
    return waits


async def test_the_merge_subscribes_to_the_one_topic_and_ignores_the_rest(broker, sim, config_dir, quick):
    one = Track(sim, config_dir, broker.port)
    await one.poll()
    async with aiomqtt.Client("127.0.0.1", broker.port) as sender:
        # Kept by the broker from before: hostile, or only old.
        await sender.publish(ble.topic("fireboard", one.key), notification(999, 1, one.now()), qos=1, retain=True)
        async with running(one.merge.start()):

            async def arrives() -> None:
                while not one.store.bluetooth():
                    await sender.publish(f"fireboard/{one.key}/drive/set", b"225", qos=1)
                    await sender.publish(ble.topic("fireboard", one.key), notification(150, 2, one.now()), qos=1)
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(arrives(), 10)
    assert {n: r.value for n, r in one.store.bluetooth()[one.key].items()} == {2: 150}
    if isinstance(broker, Broker):
        assert [pattern for _, pattern in broker.subscribed] == ["fireboard/+/bluetooth/reading"]
    assert sim.writes == [] and len(sim.requests) == 1


async def test_the_merge_comes_back_after_the_broker(broker, sim, config_dir, quick, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp")
    one = Track(sim, config_dir, broker.port)
    await one.poll()

    async def send_until_saved(value: float) -> None:
        async with aiomqtt.Client("127.0.0.1", broker.port) as sender:
            while one.store.bluetooth().get(one.key, {1: reading(0, 0, "")})[1].value != value:
                await sender.publish(ble.topic("fireboard", one.key), notification(value, 1, one.now()), qos=1)
                await asyncio.sleep(0.01)

    async with running(one.merge.start()):
        await asyncio.wait_for(send_until_saved(200), 10)
        await broker.stop()
        await until(lambda: len(quick) >= 4)
        await broker.start()
        await asyncio.wait_for(send_until_saved(210), 10)
    assert len([r for r in caplog.records if "bluetooth: broker: over" in r.message]) == 1


async def test_a_refused_subscription_is_trouble(sim, config_dir, quick, caplog, monkeypatch):
    async def refused(*_: Any, **__: Any) -> tuple[int]:
        return (128,)

    monkeypatch.setattr(aiomqtt.Client, "subscribe", refused)
    async with test_ha.small() as small:
        one = Track(sim, config_dir, small.port)
        async with running(one.merge.start()):
            await until(lambda: "does not let this user subscribe" in caplog.text)


@pytest.mark.parametrize(
    ("merge", "url", "subscribes"), [(False, True, False), (True, False, False), (True, True, True)]
)
async def test_track_subscribes_only_when_the_merge_is_on(config_dir, monkeypatch, merge, url, subscribes):
    simulated.install(Simulator(at="holding"), monkeypatch)
    async with test_ha.small() as small:
        settings = Settings(
            token="simulated-token",
            config_dir=config_dir,
            ble_merge=merge,
            mqtt_url=f"mqtt://127.0.0.1:{small.port}" if url else None,
        )
        stop = asyncio.Event()
        polling = asyncio.create_task(track.run(settings, stop))
        if url:
            await until(lambda: "fireboard/_tracker/status" in small.retained)
        if subscribes:
            await until(lambda: small.subscribed)
        stop.set()
        await asyncio.wait_for(polling, 5)
        assert [pattern for _, pattern in small.subscribed] == ["fireboard/+/bluetooth/reading"] * subscribes


# --- what it changes, and what it does not --------------------------------------------------------------------


def hear(store: Store, value: float, age: float = 2, unit: Any = "F", channels: Any = range(1, 7)) -> None:
    """As if the merge had taken these for every device."""
    snapshot = store.snapshot()
    assert snapshot is not None
    one = Reading(value, unit, utc(store.clock() - age), "bluetooth")
    store.save_bluetooth({d.key: dict.fromkeys(channels, one) for d in snapshot.devices})


async def answers(sim: Simulator, monkeypatch: pytest.MonkeyPatch, before: Callable[[Store], None]) -> tuple[Any, Any]:
    from fireboard_mcp import app

    simulated.install(sim, monkeypatch)
    async with Client(server.mcp) as client:
        await reads.current()
        sim.advance(30)
        before(app.get_source().store)
        status = await client.call_tool("fireboard_get_status", {})
        cook = await client.call_tool("fireboard_get_cook", {})
    assert status.structured_content is not None and cook.structured_content is not None
    return status.structured_content, cook.structured_content


async def test_the_tools_show_the_fresher_reading_and_name_its_source(monkeypatch, config_dir):
    def near(store: Store) -> None:
        store.save_bluetooth({next(iter(keys(store))): {2: Reading(70.0, "C", utc(store.clock() - 1), "bluetooth")}})

    status, cook = await answers(Simulator(at="holding"), monkeypatch, near)
    pit, brisket = status["devices"][0]["probes"][:2]
    assert pit["reading"]["source"] == "cloud"
    assert (brisket["reading"]["value"], brisket["reading"]["unit"]) == (70.0, "C")  # its own unit
    assert brisket["reading"]["source"] == "bluetooth" and status["devices"][0]["unit"] == "F"
    shown = probe(cook["devices"][0], "Brisket")
    assert (shown["temperature"], shown["age_seconds"], shown["source"]) == (158.0, 1, "bluetooth")
    assert cook["devices"][0]["unit"] == "F" and cook["devices"][0]["pit"]["source"] == "cloud"
    assert reads.BLUETOOTH_NOTE in status["notes"] and reads.BLUETOOTH_NOTE in cook["notes"]


def keys(store: Store) -> list[str]:
    snapshot = store.snapshot()
    assert snapshot is not None
    return [d.key for d in snapshot.devices]


async def test_a_quiet_source_leaves_every_answer_as_it_was(monkeypatch, config_dir):
    without = await answers(Simulator(at="holding"), monkeypatch, lambda _: None)
    for path in config_dir.iterdir():
        path.unlink()
    quiet = await answers(Simulator(at="holding"), monkeypatch, lambda store: hear(store, 33, age=61))
    assert quiet == without


async def test_a_false_reading_changes_a_probes_temperature_and_nothing_else(monkeypatch, config_dir):
    """Not the finish time, the rate, the stall, the target, the pit's state, a problem, the cook, or a call."""
    without = await answers(Simulator("stall", at="stalled"), monkeypatch, lambda _: None)
    for path in config_dir.iterdir():
        path.unlink()
    false = await answers(Simulator("stall", at="stalled"), monkeypatch, lambda store: hear(store, 32.5))
    changed = {"temperature", "age_seconds", "source", "notes", "reading"}

    def rest(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: rest(v) for k, v in value.items() if k not in changed}
        return [rest(v) for v in value] if isinstance(value, list) else value

    assert probe(false[1]["devices"][0], "Brisket")["temperature"] == 32.5
    assert rest(list(false)) == rest(list(without))


async def test_home_assistant_shows_the_fresher_reading_and_the_cloud_again(broker, config_dir):
    sim = Simulator(at="holding")
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)

        async def shown() -> tuple[str, str]:
            await rig.publisher.compose()
            await rig.delivered()
            await home.sync()
            state = json.loads(home.now[f"fireboard/{rig.key().removeprefix('fireboard_')}/probe/2/state"])
            return home.shows(f"{rig.key()}_probe_2_temperature"), state["source"]

        assert (await shown())[1] == "cloud"
        entities = set(home.configs)
        sim.advance(30)
        hear(rig.store, 100, unit="C", age=0)
        assert await shown() == ("212.0", "bluetooth")
        assert set(home.configs) == entities  # a channel with nothing plugged in gets no entity from it
        sim.advance(61)
        assert (await shown())[1] == "cloud"


async def test_home_assistant_does_not_take_a_reading_for_a_device_that_is_back(broker, config_dir):
    """The cloud is away: the probe shows what is heard nearby, and the device still says that its data is old."""
    sim = Simulator(at="holding")
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        sim.advance(20 * MINUTE)
        hear(rig.store, 150, age=0)
        await rig.publisher.compose()
        await rig.delivered()
        await home.sync()
        assert home.shows(f"{rig.key()}_probe_2_temperature") == "150.0"
        assert home.shows(f"{rig.key()}_device_data_stale") == "ON"
        assert home.shows(f"{rig.key()}_device_online") == "OFF"
        sim.advance(61)
        await rig.publisher.compose()
        await rig.delivered()
        await home.sync()
        assert home.shows(f"{rig.key()}_probe_2_temperature") == "unavailable"


async def test_track_makes_the_same_calls_with_and_without_it(config_dir, tmp_path):
    def rig(directory: Path) -> tuple[Simulator, track.Tracker, Store]:
        sim = Simulator("outage", at="before")
        client = simulated.connect(sim, directory)
        tracker = track.Tracker(track.CloudSource(client), load=lambda: client.settings)
        return sim, tracker, client.budget.store

    made = []
    for directory, near in ((config_dir, False), (tmp_path, True)):
        sim, tracker, store = rig(directory)
        end, times = sim.clock() + 3 * 3600, []
        while sim.clock() < end:
            wait = await tracker.step()
            times.append((sim.clock(), len(sim.requests)))
            if near and store.snapshot() is not None:
                hear(store, 500, age=0)
            sim.advance(wait)
        made.append((times, sim.requests))
    assert made[0] == made[1] and len(made[0][1]) > 100


# --- the Drive goes by the cloud alone ---------------------------------------------------------------------------


@pytest.fixture
def run(monkeypatch, config_dir) -> Run:
    return runner(monkeypatch, config_dir)


@pytest.mark.parametrize(("value", "unit"), [(240, "F"), (32, "F"), (120, "C")])
@pytest.mark.parametrize(("code", "options", "arguments", "first"), REFUSALS, ids=[r[0] for r in REFUSALS])
async def test_no_refusal_is_changed_by_a_bluetooth_reading(run, code, options, arguments, first, value, unit):
    options = {"cook": "two-devices" if options.get("cookers") is TWO else "steady", **options}
    async with run(options.pop("cook"), **options) as on:
        await on.stored()
        hear(on.store, value, age=0, unit=unit)
        for happen in first:
            await happen(on)
        result = await on.target(**arguments)
        assert (result["outcome"], result["code"]) == ("refused", code), result
        assert on.sending == 0


@pytest.mark.parametrize(("value", "unit"), [(32, "F"), (500, "F"), (120, "C")])
async def test_a_target_and_off_go_through_as_without_one(run, monkeypatch, value, unit):
    bodies, results = [], []
    for near in (False, True):
        async with run() as on:
            await on.stored()
            if near:
                hear(on.store, value, age=0, unit=unit)
            results += [await on.target(), await on.off()]
            bodies.append(on.bodies())
    assert bodies[0] == bodies[1] and len(bodies[0]) == 2
    assert [r["outcome"] for r in results] == ["confirmed"] * 4


async def test_the_drive_never_looks_at_one(run, monkeypatch):
    def looked(*_: Any) -> Any:
        raise AssertionError("a Drive decision looked at a Bluetooth reading")

    async with run() as on:
        await on.stored()
        monkeypatch.setattr(Store, "bluetooth", looked)
        monkeypatch.setattr(reads, "freshest", looked)
        assert (await on.target())["outcome"] == "confirmed"
        assert (await on.off())["outcome"] == "confirmed"


def test_only_what_shows_a_temperature_may_look_at_one():
    package = ROOT / "src" / "fireboard_mcp"
    using = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if re.search(r"\.bluetooth\b|\bfreshest\(|save_bluetooth", path.read_text(encoding="utf-8"))
    }
    assert using == {"reads.py", "store.py", "ha.py", "ble_merge.py", "toolsets/status.py", "toolsets/cook.py"}


# --- the command, with a device that is not one ---------------------------------------------------------------------


class Air:
    """What is in range: one made-up FireBoard. ``asked`` is everything that was ever done with it."""

    def __init__(self) -> None:
        self.asked: list[tuple[Any, ...]] = []
        self.refuses: Exception | None = None
        self.now: Device | None = None

    def connect(self, lost: Callable[[object], None]) -> Device:
        return Device(self, lost)

    @property
    def tries(self) -> int:
        return self.asked.count(("connect",))

    async def subscribed(self) -> Device:
        await until(lambda: self.now is not None)
        assert self.now is not None
        return self.now

    def drop(self) -> None:
        assert self.now is not None
        device, self.now = self.now, None
        device.lost(device)


class Device:
    """Not a ``Mock``: anything but these three is an AttributeError."""

    def __init__(self, air: Air, lost: Callable[[object], None]) -> None:
        self.air, self.lost = air, lost
        self.say: Callable[[bytes], None] = lambda _: None

    async def connect(self) -> None:
        self.air.asked.append(("connect",))
        if self.air.refuses is not None:
            raise self.air.refuses

    async def start_notify(self, characteristic: str, callback: Callable[[Any, bytearray], None]) -> None:
        self.air.asked.append(("start_notify", characteristic))
        self.say = lambda data: callback(None, bytearray(data))
        self.air.now = self

    async def disconnect(self) -> None:
        self.air.asked.append(("disconnect",))


def host_settings(port: int, **more: Any) -> Settings:
    return Settings(**{"mqtt_url": f"mqtt://127.0.0.1:{port}", "ble_device": KEY, "ble_address": ADDRESS, **more})


@contextlib.asynccontextmanager
async def relaying(air: Air, port: int) -> AsyncIterator[ble_host.Relay]:
    relay = ble_host.Relay(host_settings(port), air.connect)
    async with running(relay.start()):
        yield relay


async def test_a_reading_goes_from_the_device_to_the_topic_and_nothing_is_retained(broker, quick):
    air = Air()
    async with Home(broker.port) as home, relaying(air, broker.port):
        device = await air.subscribed()
        for noise in (b"bom", b'{"t":2,"p":"8|0|0.0"}', b"eom", notification()[:20]):
            device.say(noise)
        device.say(notification(65.8, 1))
        device.say(notification(66, 2))
        await until(lambda: len(home.log) == 2)
        assert {topic for topic, _, _ in home.log} == {f"fireboard/{KEY}/bluetooth/reading"}
        assert [parse_notification(payload.encode()) for _, payload, _ in home.log] == [
            ChannelReading(1, Reading(65.8, "F", T0, "bluetooth")),
            ChannelReading(2, Reading(66.0, "F", T0, "bluetooth")),
        ]
        async with Home(broker.port) as late:
            assert late.log == []


async def test_the_one_thing_sent_to_the_device_is_the_subscription(quick):
    """At once after connecting: a client that is slow about it is dropped."""
    air = Air()
    async with test_ha.small() as small, relaying(air, small.port):
        (await air.subscribed()).say(notification())
        await asyncio.sleep(0.05)
    assert air.asked == [("connect",), ("start_notify", ble_host.READINGS), ("disconnect",)]


def test_the_command_has_no_way_to_write():
    """Its type for a connection has three methods, and the module names no other of the library's."""
    methods = {name for name in vars(ble_host.Connection) if not name.startswith("_")}
    assert methods == {"connect", "start_notify", "disconnect"}
    for module in (ble_host, ble_merge, ble):
        assert module.__file__ is not None
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        named = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        named |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not [n for n in named if re.fullmatch(r"(write|read)_gatt\w*|stop_notify|(un)?pair", n)]


async def test_it_connects_again_after_a_growing_wait(quick, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp")
    air = Air()
    air.refuses = OSError(f"no {ADDRESS} (Backyard) at /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF")
    async with test_ha.small() as small, relaying(air, small.port):
        await until(lambda: air.tries >= 8)
        air.refuses = None
        (await air.subscribed()).say(notification())
        await until(lambda: "ble: device: over" in caplog.text)
        air.drop()
        (await air.subscribed()).say(notification())
        await until(lambda: caplog.text.count("ble: device: over") == 2)
    assert quick[:8] == [1, 2, 4, 8, 16, 32, 60, 60]
    said = [r.message for r in caplog.records if "ble: device: no connection" in r.message]
    assert len(said) == 2  # each trouble once, however many tries it took
    assert "AA" not in caplog.text and "Backyard" not in caplog.text


async def test_a_device_that_cannot_be_read_is_said_once(quick, caplog):
    air = Air()
    async with test_ha.small() as small, relaying(air, small.port):
        device = await air.subscribed()
        for _ in range(20):
            device.say(notification()[:20])  # as a small MTU would cut it
    assert len([r for r in caplog.records if "arrives cut" in r.message]) == 1


async def test_a_broker_outage_does_not_end_the_connection_to_the_device(broker, quick, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp")
    air = Air()
    async with relaying(air, broker.port) as relay:
        device = await air.subscribed()
        device.say(notification(60, 1))
        await until(lambda: not relay._waiting)
        await broker.stop()
        for temp in (61, 62, 63):
            device.say(notification(temp, 1))
            device.say(notification(temp + 100, 2))
        await until(lambda: len(quick) >= 5)
        assert len(relay._waiting) == 2  # the latest of each channel, however long it lasts
        at, old = relay._waiting[2]
        relay._waiting[2] = (at - 61, old)  # and this one has waited for over a minute
        await broker.start()
        async with Home(broker.port) as home:
            await until(lambda: not relay._waiting)
            device.say(notification(64, 1))
            await until(lambda: any('"temp":64' in payload for _, payload, _ in home.log))
            assert not any('"channel":2' in payload for _, payload, _ in home.log)
    assert air.asked == [("connect",), ("start_notify", ble_host.READINGS), ("disconnect",)]
    said = [r.message for r in caplog.records if "ble: broker: no working connection" in r.message]
    assert 1 <= len(said) == len(set(said)) <= 2  # that it was lost, and why it cannot be had
    assert len([r for r in caplog.records if "ble: broker: over" in r.message]) == 1


async def test_it_stops_with_the_device_let_go(caplog, quick):
    caplog.set_level(logging.INFO, "fireboard_mcp")
    air = Air()
    async with test_ha.small() as small:
        stop = asyncio.Event()
        command = asyncio.create_task(ble_host.run(host_settings(small.port), air.connect, stop))
        await air.subscribed()
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(command, 2)
    assert air.asked[-1] == ("disconnect",) and caplog.records[-1].message == "ble: stopping"
    assert "experimental" in caplog.text and ADDRESS not in caplog.text


async def test_from_the_device_to_an_answer(sim, config_dir, quick):
    """The whole way: the command, the broker, the merge, and the state file."""
    air = Air()
    async with test_ha.small() as small:
        one = Track(sim, config_dir, small.port)
        await one.poll()
        relay = ble_host.Relay(host_settings(small.port, ble_device=one.key), air.connect)
        async with running((*one.merge.start(), *relay.start())):
            device = await air.subscribed()
            await until(lambda: small.subscribed)
            device.say(notification(201.5, 1, one.now()))
            await until(lambda: one.store.bluetooth())
    assert one.store.bluetooth()[one.key][1].value == 201.5
    assert ADDRESS.encode() not in one.store.path.read_bytes()


# --- the command line and the extra --------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _logging_stays_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command line sets up the process's logging, which would outlast the test."""
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)


class Library:
    """In place of ``bleak``: it only notes how a client would be made."""

    made: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    @staticmethod
    def BleakClient(*args: Any, **named: Any) -> object:  # noqa: N802
        Library.made.append((args, named))
        return object()


def refused(capsys: pytest.CaptureFixture[str], *arguments: str) -> str:
    with pytest.raises(SystemExit) as left:
        cli.main(["ble", *arguments])
    assert left.value.code == 2
    printed = capsys.readouterr()
    assert printed.out == "" and "Traceback" not in printed.err and printed.err.count("\n") == 1
    return printed.err


def test_without_the_extra_it_says_what_to_install(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "bleak", None)
    said = refused(capsys)
    assert "[ble] extra" in said and "pip install" in said


def test_it_says_which_settings_are_missing(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "bleak", Library)
    said = refused(capsys)
    assert all(name in said for name in ("FIREBOARD_MQTT_URL", "FIREBOARD_BLE_DEVICE", "FIREBOARD_BLE_ADDRESS"))
    monkeypatch.setenv("FIREBOARD_MQTT_URL", "mqtt://192.0.2.10")
    monkeypatch.setenv("FIREBOARD_BLE_DEVICE", KEY)
    said = refused(capsys)
    assert "needs FIREBOARD_BLE_ADDRESS." in said  # it never looks for one by itself


@pytest.mark.parametrize("request_", [["drive_off"], ["target=225", "unit=F"]])
def test_drive_control_over_bluetooth_is_refused(monkeypatch, capsys, request_):
    said = refused(capsys, *request_)
    assert "the Drive cannot be controlled over Bluetooth" in said and "fireboard_drive_off" in said


def test_the_client_is_made_for_the_one_address(monkeypatch):
    monkeypatch.setitem(sys.modules, "bleak", Library)
    Library.made.clear()

    def lost(_: object) -> None: ...

    ble_host.prepare(host_settings(1883))(lost)
    assert Library.made == [((ADDRESS, lost), {"services": [ble_host.SERVICE], "timeout": ble_host.FIND_S})]
    assert not logging.getLogger("bleak.backends").isEnabledFor(logging.CRITICAL)


def test_the_help_says_that_it_is_experimental(capsys):
    with pytest.raises(SystemExit):
        cli.main(["ble", "--help"])
    said = " ".join(capsys.readouterr().out.split())
    assert "Experimental" in said and "has never run against a real FireBoard" in said
    assert "With a Drive running, do not use it until F-BLE-DRIVE" in said


def test_the_library_is_only_in_the_extra():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert not [d for d in project["dependencies"] if "bleak" in d]
    assert [d for d in project["optional-dependencies"]["ble"] if d.startswith("bleak>=")]


def test_nothing_else_loads_the_library(tmp_path):
    (tmp_path / "bleak.py").write_text("raise SystemExit('bleak was loaded')\n")
    code = "import fireboard_mcp.server, fireboard_mcp.cli, fireboard_mcp.track, fireboard_mcp.ble_host"
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_the_settings_reach_the_command(monkeypatch, config_dir):
    """It opens no state file and needs no token."""
    started = []

    async def run(settings: Settings, connect: Any) -> None:
        started.append(settings)

    monkeypatch.setitem(sys.modules, "bleak", Library)
    monkeypatch.setattr(ble_host, "run", run)
    monkeypatch.setattr(cli.threading, "Timer", lambda *_: type("Never", (), {"start": lambda self: None})())
    (config_dir / "config.json").write_text(
        json.dumps({"mqtt_url": "mqtt://192.0.2.10", "ble_device": KEY, "ble_address": ADDRESS.lower()})
    )
    cli.main(["ble"])
    assert started == [replace(host_settings(1883), mqtt_url="mqtt://192.0.2.10", config_dir=config_dir)]
    assert [p.name for p in config_dir.iterdir()] == ["config.json"]
