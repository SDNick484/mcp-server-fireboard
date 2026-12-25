"""Home Assistant over MQTT: real clients and a real broker on loopback, with the simulator in virtual time.

With ``MQTT_TEST_BROKER=mosquitto`` every test that takes ``broker`` starts its own mosquitto, as CI's
``mqtt-mosquitto`` job does. A mosquitto that is not installed or does not start then fails the tests; nothing is
skipped. Without the variable they use the package's own small broker (``sim/broker.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import socket
import ssl
import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiomqtt
import pytest
from mcp import Client

from fireboard_mcp import analysis, ha, live, server, track
from fireboard_mcp.config import Settings
from fireboard_mcp.ha import Message, Outbox
from fireboard_mcp.sim import COOKS, Simulator, cooks
from fireboard_mcp.sim.broker import Broker, matches
from fireboard_mcp.source import CloudSource
from fireboard_mcp.store import StateUnavailable, Store, Target, utc
from fireboard_mcp.targets import CurrentCook

from . import simulated
from .test_track import keep_open

pytestmark = pytest.mark.anyio

MINUTE = 60.0
HOUR = 3600.0
SECRETS = ("MARKER", "00000000-0000", "192.0.2.77", "simulated-token", "broker-password")


# --- the brokers ------------------------------------------------------------------------------------


class Mosquitto:
    """The real one. With no config file, mosquitto 2 listens on loopback only, takes anyone, and keeps nothing."""

    def __init__(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = int(free.getsockname()[1])
        self._process: subprocess.Popen[bytes] | None = None

    async def start(self) -> None:
        self._process = subprocess.Popen(["mosquitto", "-p", str(self.port)])
        async with asyncio.timeout(10):
            while True:
                assert self._process.poll() is None, "mosquitto did not start"
                with contextlib.suppress(OSError):
                    _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                    writer.close()
                    return
                await asyncio.sleep(0.01)

    async def stop(self) -> None:
        if self._process is not None:
            self._process.kill()
            await asyncio.get_running_loop().run_in_executor(None, self._process.wait)
            self._process = None


@pytest.fixture
async def broker() -> AsyncIterator[Broker | Mosquitto]:
    which = os.environ.get("MQTT_TEST_BROKER", "")
    assert which in ("", "mosquitto"), "MQTT_TEST_BROKER is mosquitto or unset"
    one = Mosquitto() if which else Broker()
    try:
        await one.start()
        yield one
    finally:
        await one.stop()


# --- the rig ------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def threads_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in test_track.py: thousands of small store calls run in place."""

    async def inline(work: Callable[..., Any], *args: Any, **named: Any) -> Any:
        return work(*args, **named)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(ha, "RETRY_S", 0.01)


async def until(true: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not true():
            await asyncio.sleep(0.001)


class Home:
    """What Home Assistant would know: every message, the configs, and what each entity shows."""

    def __init__(self, port: int) -> None:
        self.log: list[tuple[str, str, bool]] = []
        self.now: dict[str, str] = {}
        self.retained: set[str] = set()  # the topics that arrived with the retain flag: the broker had kept them
        self._client = aiomqtt.Client("127.0.0.1", port, identifier=f"home-{secrets.token_hex(4)}")

    async def __aenter__(self) -> Home:
        await self._client.__aenter__()
        await self._client.subscribe("#", qos=1)
        self._reading = asyncio.create_task(self._read())
        await self.sync()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._reading.cancel()
        await asyncio.wait({self._reading})
        with contextlib.suppress(aiomqtt.MqttError):
            await self._client.__aexit__(None, None, None)

    async def _read(self) -> None:
        with contextlib.suppress(aiomqtt.MqttError):
            async for message in self._client.messages:
                topic, payload = message.topic.value, bytes(message.payload).decode()  # type: ignore[arg-type]
                self.now[topic] = payload
                if topic.startswith("sync/"):
                    continue
                self.log.append((topic, payload, bool(message.retain)))
                if message.retain:
                    self.retained.add(topic)

    async def sync(self) -> None:
        """Wait for everything the broker has taken so far."""
        topic = f"sync/{secrets.token_hex(4)}"
        await self._client.publish(topic, "x", qos=1)
        await until(lambda: topic in self.now)

    @property
    def configs(self) -> dict[str, dict[str, Any]]:
        """By the entity's id."""
        found = [json.loads(text) for topic, text in self.now.items() if topic.endswith("/config") and text]
        return {config["unique_id"]: config for config in found}

    def shows(self, entity: str) -> str:
        """An entity's state, as Home Assistant works it out from its config."""
        config = self.configs[entity]
        assert config["availability_mode"] == "all" and config["expire_after"] == 300
        if any(self.now.get(a["topic"]) != "online" for a in config["availability"]):
            return "unavailable"
        name = re.fullmatch(r"\{\{ value_json\.(\w+) \}\}", config["value_template"])
        assert name is not None
        value = json.loads(self.now.get(config["state_topic"], "{}")).get(name[1])
        return "unknown" if value is None else str(value)


class Rig:
    def __init__(self, sim: Simulator, config_dir: Path, port: int, **settings: Any) -> None:
        self.sim = sim
        self.settings = Settings(
            token=sim.token, config_dir=config_dir, **{"mqtt_url": f"mqtt://127.0.0.1:{port}", **settings}
        )
        client = simulated.connect(sim, config_dir)
        self.publisher = ha.HomeAssistant(self.settings, client.budget.store)
        self.tracker = track.Tracker(CloudSource(client), self.publisher, load=lambda: client.settings)
        self.store: Store = client.budget.store
        self._tasks: list[asyncio.Task[None]] = []

    async def __aenter__(self) -> Rig:
        """Only the delivery runs by itself. ``play`` works out the messages, in virtual time."""
        self._tasks = [asyncio.create_task(self.publisher._deliver_forever())]
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.wait(self._tasks)

    async def play(self, seconds: float, each: Callable[[], Any] | None = None) -> None:
        """Poll, and work out the messages after every step. ``each`` is called every 5 minutes, once all is sent."""
        end = self.sim.clock() + seconds
        due = self.sim.clock()
        while True:
            wait = min(await self.tracker.step(), end - self.sim.clock())
            await self.publisher.compose()
            if each is not None and self.sim.clock() >= due:
                await self.delivered()
                await each()
                due = self.sim.clock() + 5 * MINUTE
            if wait <= 0:
                break
            self.sim.advance(wait)
        await self.delivered()

    async def delivered(self) -> None:
        await until(lambda: not self.publisher.outbox.waiting)

    def key(self, number: int = 0) -> str:
        snapshot = self.store.snapshot()
        assert snapshot is not None
        return f"fireboard_{snapshot.devices[number].key}"


# --- a cook, on either broker -----------------------------------------------------------------------------


async def test_a_full_cook(broker, config_dir, monkeypatch):
    keep_open(monkeypatch)
    sim = Simulator("stall")
    seen: list[tuple[float, dict[str, str]]] = []
    begin = sim.clock() - sim.elapsed
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:

        async def look() -> None:
            await home.sync()
            node = f"{rig.key()}_"
            seen.append((sim.elapsed / HOUR, {e.removeprefix(node): home.shows(e) for e in home.configs}))

        await rig.play(13 * HOUR, look)

    def at(hours: float) -> dict[str, str]:
        return next(shown for when, shown in seen if when >= hours)

    # Two probes are plugged in, so there are entities for two, and for the Drive and the device.
    assert set(at(1)) == {
        *(f"probe_{n}_{e.value}" for n in (1, 2) for e in ha.PROBE),
        *(f"drive_{e.value}" for e in ha.DRIVE),
        *(f"device_{e.value}" for e in ha.DEVICE),
    }
    rising = at(2.5)
    assert float(rising["probe_2_temperature"]) == pytest.approx(137.5, abs=1)
    assert float(rising["probe_2_rate"]) == pytest.approx(25, abs=6) and rising["probe_2_target"] == "203.0"
    assert rising["probe_2_eta_earliest"].endswith("Z") and rising["probe_2_eta_latest"] == "unknown"  # a stall ahead
    assert rising["probe_2_stalled"] == "OFF"
    stall = at(5.5)
    assert (stall["probe_2_stalled"], stall["probe_2_eta_earliest"]) == ("ON", "unknown")
    late = at(8)
    earliest, latest = (datetime.fromisoformat(late[f"probe_2_eta_{end}"]) for end in ("earliest", "latest"))
    assert earliest < datetime.fromtimestamp(begin + 10 * HOUR, UTC) < latest + timedelta(minutes=30)
    # The pit waits for nothing.
    assert {late[f"probe_1_{name}"] for name in ("target", "eta_earliest", "eta_latest")} == {"unknown"}
    assert (late["drive_output"], late["drive_setpoint"]) == ("25.0", "250.0")
    assert (late["drive_mode"], late["drive_lid_paused"]) == ("auto", "OFF")
    assert (late["device_online"], late["device_cook_active"], late["device_battery"]) == ("ON", "ON", "82.0")
    assert {late[f"device_{p}"] for p in ("data_stale", "pit_runaway", "pit_falling_fan_max")} == {"OFF"}
    # The target is still there once it is reached, though FireBoard's alert is then no target to the live cook.
    done = [shown for when, shown in seen if 10.1 < when < 11.9]
    assert {shown["probe_2_target"] for shown in done} == {"203.0"}
    assert any(float(shown["probe_2_temperature"]) >= 203 for shown in done)
    # The cook ends after 12 hours, and what is known of it gets old.
    after = at(12.2)
    assert (after["device_online"], after["device_data_stale"], after["device_cook_active"]) == ("OFF", "ON", "ON")
    assert {after[f"probe_2_{e.value}"] for e in ha.PROBE} == {"unavailable"} == {after["drive_output"]}
    assert seen[-1][1]["device_cook_active"] == "OFF" and seen[-1][1]["device_battery"] == "unavailable"


async def test_it_costs_no_call(broker, config_dir, tmp_path):
    with_mqtt, without = Simulator("steady"), Simulator("steady")
    async with Rig(with_mqtt, config_dir, broker.port) as rig:
        await rig.play(2 * HOUR)
    async with Rig(without, tmp_path, broker.port) as rig:
        rig.tracker.listener = None
        await rig.play(2 * HOUR)
    assert with_mqtt.requests == without.requests and len(without.requests) > 120 and with_mqtt.writes == []


async def test_only_configs_availability_and_the_status_are_retained(broker, config_dir):
    async with Rig(Simulator(at="holding"), config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        async with Home(broker.port) as late:
            assert late.retained == set(late.now) - {t for t in late.now if t.startswith("sync/")}
            assert {t.rsplit("/", 1)[1] for t in late.retained} == {"config", "availability", "status"}
            # Whatever is retained is recorded, so it can be cleared one day.
            assert late.retained == {row.topic for row in rig.store.discovery()}


async def test_the_last_will_marks_everything_unavailable_until_it_is_back(broker, config_dir, monkeypatch):
    made: list[aiomqtt.Client] = []
    async with Home(broker.port) as home, Rig(Simulator(at="holding"), config_dir, broker.port) as rig:
        original = rig.publisher._client
        back = asyncio.Event()

        async def client() -> aiomqtt.Client:
            if made:
                await back.wait()
            made.append(await original())
            return made[-1]

        monkeypatch.setattr(rig.publisher, "_client", client)
        await rig.play(MINUTE)
        await home.sync()
        probe = f"{rig.key()}_probe_2_temperature"
        assert home.shows(probe) != "unavailable"
        connection = made[0]._client.socket()
        assert connection is not None
        connection.shutdown(socket.SHUT_RDWR)  # as when the process dies: no goodbye
        await until(lambda: home.now["fireboard/_tracker/status"] == "offline")
        assert {home.shows(entity) for entity in home.configs} == {"unavailable"}
        back.set()
        await until(lambda: home.now["fireboard/_tracker/status"] == "online")
        assert home.shows(probe) != "unavailable"


async def test_a_clean_stop_says_offline(broker, config_dir):
    async with Home(broker.port) as home:
        async with Rig(Simulator(at="holding"), config_dir, broker.port) as rig:
            await rig.play(MINUTE)
        await until(lambda: home.now["fireboard/_tracker/status"] == "offline")


async def test_a_broker_that_restarts_gets_the_latest_of_everything(broker, config_dir, monkeypatch, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp.ha")
    sim = Simulator(at="holding")
    async with Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        ready = asyncio.Event()
        original = rig.publisher._client

        async def client() -> aiomqtt.Client:
            if not ready.is_set():
                raise aiomqtt.MqttError("not yet")
            return await original()

        monkeypatch.setattr(rig.publisher, "_client", client)
        await broker.stop()
        waiting = 0
        for _ in range(60):  # an hour without it
            sim.advance(MINUTE)
            await rig.tracker.step()
            await rig.publisher.compose()
            waiting = max(waiting, len(rig.publisher.outbox.waiting))
        await broker.start()
        async with Home(broker.port) as home:
            assert home.log == []  # it forgot everything
            ready.set()
            await until(lambda: "fireboard/_tracker/status" in home.now)
            await home.sync()
            snapshot = rig.store.snapshot()
            assert snapshot is not None
            brisket = next(c.reading for c in snapshot.devices[0].channels if c.number == 2)
            assert brisket is not None
            assert float(home.shows(f"{rig.key()}_probe_2_temperature")) == pytest.approx(brisket.value, abs=0.1)
            assert home.log[-1][:2] == ("fireboard/_tracker/status", "online")  # last, when all else is right
            topics = [topic for topic, _, _ in home.log]
            assert len(topics) == len(set(topics)) >= waiting > 0  # one message for each topic, and no backlog
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert sum("connected to the broker again" in line for line in said) == 1 and len(said) <= 5


async def test_an_unplugged_probe_is_unavailable_and_keeps_its_entities(broker, config_dir):
    sim = Simulator("probe-unplugged", at=1.9 * HOUR)
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        await home.sync()
        pit = f"{rig.key()}_probe_1_temperature"
        before = dict(home.configs)
        assert float(home.shows(pit)) == pytest.approx(250, abs=1)
        await rig.play(15 * MINUTE)
        await home.sync()
        assert home.shows(pit) == "unavailable" != home.shows(f"{rig.key()}_probe_2_temperature")
        assert home.configs == before and not any(t.endswith("/config") and not p for t, p, _ in home.log)
        await rig.play(25 * MINUTE)
        await home.sync()
        assert float(home.shows(pit)) == pytest.approx(250, abs=1)
        assert len([t for t, _, _ in home.log if t.endswith("probe_1_temperature/config")]) == 1  # sent once


async def test_a_device_that_left_the_account_is_cleared_after_three_lists(broker, config_dir):
    sim = Simulator("two-devices", at="holding")
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        backyard, patio = rig.key(0), rig.key(1)
        both = sim.script
        sim.script = replace(both, boxes=both.boxes[:1])
        await rig.play(70)
        await home.sync()
        assert home.shows(f"{patio}_probe_2_temperature") == "unavailable"  # and still there
        sim.script = both
        await rig.play(2 * MINUTE)
        await home.sync()
        assert home.shows(f"{patio}_probe_2_temperature") != "unavailable"
        sim.script = replace(both, boxes=both.boxes[:1])
        await rig.play(4 * MINUTE)
        await home.sync()
        assert {config["device"]["identifiers"][0] for config in home.configs.values()} == {backyard}
        async with Home(broker.port) as late:
            assert not any(patio.removeprefix("fireboard_") in topic for topic in late.now)
        assert {row.device_key for row in rig.store.discovery()} == {None, backyard.removeprefix("fireboard_")}
        sim.script = both  # and it can come back
        await rig.play(2 * MINUTE)
        await home.sync()
        assert home.shows(f"{patio}_probe_2_temperature") != "unavailable"


async def test_a_new_prefix_clears_what_the_old_one_left(broker, config_dir):
    sim = Simulator(at="holding")
    async with Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
    names = {"mqtt_topic_prefix": "bbq/home", "mqtt_discovery_prefix": "ha"}
    async with Rig(sim, config_dir, broker.port, **names) as rig:
        await rig.play(2 * MINUTE)
        async with Home(broker.port) as home:
            assert home.now and {t.split("/")[0] for t in home.now if not t.startswith("sync/")} == {"bbq", "ha"}
            assert home.retained == {row.topic for row in rig.store.discovery()}


async def test_nothing_is_subscribed_to_and_no_config_takes_a_command(broker, config_dir, monkeypatch):
    asked: list[str] = []
    original = aiomqtt.Client.subscribe

    async def subscribe(self: aiomqtt.Client, *args: Any, **named: Any) -> Any:
        asked.append(self.identifier)
        return await original(self, *args, **named)

    monkeypatch.setattr(aiomqtt.Client, "subscribe", subscribe)
    async with Home(broker.port) as home, Rig(Simulator("three-drives"), config_dir, broker.port) as rig:
        await rig.play(HOUR)
        await home.sync()
        assert len(home.configs) > 60
        for config in home.configs.values():
            assert not [name for name in config if "command" in name or name in ("cmd_t", "command_topic")]
        assert {topic.split("/")[1] for topic in home.now if "/fireboard_" in topic} == {"sensor", "binary_sensor"}
    assert len(asked) == 1 and asked[0].startswith("home-")
    if isinstance(broker, Broker):  # what really arrived
        assert [name for name, _ in broker.subscribed] == asked
    assert "subscribe(" not in Path(ha.__file__).read_text(encoding="utf-8")


async def test_nothing_secret_is_sent_or_logged(broker, config_dir, caplog):
    caplog.set_level(logging.DEBUG)
    sim = Simulator("three-drives")
    sim.nested_log_age = 120
    named = {"mqtt_username": "track", "mqtt_password": "broker-password"} if isinstance(broker, Broker) else {}
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port, **named) as rig:
        await rig.play(HOUR, home.sync)
        sim.fail(503, times=5)
        await rig.play(10 * MINUTE)
        await broker.stop()
        await rig.tracker.step()
        await until(lambda: "no working connection" in caplog.text)
    sent = "\n".join(f"{topic} {payload}" for topic, payload, _ in home.log)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("fireboard_mcp"))
    assert len(home.log) > 300 and len(home.configs) > 60
    for text in (sent, ours):
        assert not [secret for secret in SECRETS if secret in text]


async def test_names_from_fireboard_are_only_names(broker, config_dir, monkeypatch):
    title, label = "a/b/#/+ {{ 1 }}", "homeassistant/+/x"
    box = replace(
        cooks.backyard(cooks.pit(), replace(cooks.BRISKET, label=label), title="A session title"), title=title
    )
    monkeypatch.setitem(COOKS, "odd", lambda: cooks.Script("odd names", (box, replace(box, number=2)), {}))
    async with Home(broker.port) as home, Rig(Simulator("odd", at=HOUR), config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        await home.sync()
        assert len(home.log) > 40
        for topic, payload, _ in home.log:
            assert re.fullmatch(r"[a-z0-9_/]+", topic)
            if topic.endswith("/config"):
                config = json.loads(payload)
                config["name"] = config["device"]["name"] = ""
                payload = json.dumps(config)
            assert title not in payload and label not in payload and "A session title" not in payload
        names = {config["device"]["name"] for config in home.configs.values()}
        assert names == {f"{title} ({rig.key(n).removeprefix('fireboard_')})" for n in (0, 1)}
        assert home.configs[f"{rig.key()}_probe_2_temperature"]["name"] == f"{label} temperature"


# --- what the entities say ----------------------------------------------------------------------------


async def test_it_says_what_fireboard_get_cook_says(broker, monkeypatch, config_dir):
    sim = Simulator("celsius", at=1.5 * HOUR)
    simulated.install(sim, monkeypatch)
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(30 * MINUTE)
        now = utc(sim.clock())
        device_key = rig.key().removeprefix("fireboard_")
        rig.store.save_target(Target(device_key, 2, 85.0, "C", None, now))  # as the tool does, in another process
        await rig.play(MINUTE)
        await home.sync()
        async with Client(server.mcp) as client:
            answer = await client.call_tool("fireboard_get_cook", {})
        assert answer.structured_content is not None and answer.structured_content["api_calls_used"] == 0
        cook = answer.structured_content["devices"][0]
        brisket = cook["probes"][0]
        shown = {e.value: home.shows(f"{rig.key()}_probe_2_{e.value}") for e in ha.PROBE}
        assert float(shown["temperature"]) == pytest.approx(brisket["temperature"] * 9 / 5 + 32, abs=0.1)
        assert (brisket["target"], shown["target"]) == (85.0, "185.0")
        assert float(shown["rate"]) == pytest.approx(brisket["rate_per_hour"] * 9 / 5, abs=0.1)
        assert shown["eta_earliest"] == brisket["eta"]["earliest"] is not None
        assert shown["eta_latest"] == (brisket["eta"]["latest"] or "unknown")
        assert float(home.shows(f"{rig.key()}_drive_setpoint")) == pytest.approx(250, abs=1)


async def test_the_pit_problems(broker, config_dir):
    for number, (cook, at, problem) in enumerate(
        (("flare", 2.2 * HOUR, "pit_runaway"), ("fuel-out", 5.5 * HOUR, "pit_falling_fan_max"))
    ):
        folder = config_dir / str(number)
        async with Home(broker.port) as home, Rig(Simulator(cook, at=at), folder, broker.port) as rig:
            await rig.play(16 * MINUTE)
            await home.sync()
            assert home.shows(f"{rig.key()}_device_{problem}") == "ON"


async def test_an_outage_makes_everything_old_and_only_the_device_sensors_say_so(broker, config_dir):
    sim = Simulator(at="holding")
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        sim.fail(503, times=10**6)
        await rig.play(12 * MINUTE)
        await home.sync()
        shown = {e.removeprefix(f"{rig.key()}_"): home.shows(e) for e in home.configs}
        said = {name: value for name, value in shown.items() if value != "unavailable"}
        assert said == {"device_online": "OFF", "device_data_stale": "ON", "device_cook_active": "ON"}


async def test_a_drive_whose_own_log_is_empty_is_unavailable_until_it_speaks(broker, config_dir):
    sim = Simulator(at="holding")
    async with Home(broker.port) as home, Rig(sim, config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        await home.sync()
        output = f"{rig.key()}_drive_output"
        assert home.shows(output) == "25.0"
        snapshot = rig.store.snapshot()
        assert snapshot is not None
        rig.publisher.drive(snapshot.devices[0], None)
        await rig.publisher.compose()
        await rig.delivered()
        await home.sync()
        assert home.shows(output) == "unavailable"
        await rig.play(2 * MINUTE)
        await home.sync()
        assert home.shows(output) == "25.0"


async def test_a_channel_is_cleared_only_when_the_device_has_fewer(config_dir):
    sim = Simulator(at="holding")
    rig = Rig(sim, config_dir, 1)
    await rig.tracker.step()
    await rig.publisher.compose()
    snapshot = rig.store.snapshot()
    assert snapshot is not None
    device = snapshot.devices[0]

    async def cleared(problems: tuple[str, ...] = (), **changes: Any) -> set[int | None]:
        """The channels whose topics are cleared once this has been the list three times."""
        rig.publisher.outbox.waiting.clear()
        for _ in range(3):
            changed = replace(device, **changes)
            rig.publisher.snapshot(replace(snapshot, devices=(changed,), problems=problems))
            await rig.publisher.compose()
        rows = {row.topic: row.channel for row in rig.store.discovery()}
        return {rows[m.topic] for m in rig.publisher.outbox.waiting.values() if m.clears}

    two = device.channels[:2]
    assert await cleared(channels=two) == set()  # only missing: channel 3 is unplugged, or its record was bad
    assert await cleared(channels=two, channel_count=None) == set()
    assert await cleared(channels=two, channel_count=2, problems=("device 1: something",)) == set()
    away = f"fireboard/{device.key}/probe/3/availability"
    assert rig.publisher.outbox.waiting.get(away) is None  # it was said the first time, and is not repeated
    assert rig.publisher.outbox._latest[away].payload == "offline"
    assert await cleared(channels=two, channel_count=2) == {3}


async def test_with_a_broken_state_file_nothing_new_is_said(config_dir, monkeypatch):
    rig = Rig(Simulator(at="holding"), config_dir, 1)
    await rig.tracker.step()

    def broken(self: Store) -> Any:
        raise StateUnavailable("it is damaged")

    monkeypatch.setattr(Store, "discovery", broken)
    await rig.publisher.compose()
    assert rig.publisher.outbox.waiting == {}


# --- the outbox -----------------------------------------------------------------------------------------


def test_the_outbox_keeps_the_latest_of_each_topic():
    box = Outbox("s")
    kept, state = Message("a", "online", True), Message("b", "1", False)
    box.put([kept, state, Message("s", "online", True)])
    assert box.next() == kept
    box.put([kept, Message("b", "2", False)])
    assert len(box.waiting) == 3
    while (message := box.next()) is not None:
        assert not box.sent(message)
    assert not box.filled.is_set()
    box.put([kept, Message("b", "2", False), Message("s", "online", True)])
    # An unchanged retained message is not repeated. The status is: another track may have said offline there.
    assert list(box.waiting) == ["b", "s"] and box.filled.is_set()
    box.put([Message("c", "x", True)])
    box.refill()
    assert list(box.waiting) == ["a", "b", "c", "s"]


def test_a_newer_message_is_not_lost_while_the_older_one_is_sent():
    box = Outbox("s")
    old, new = Message("b", "1", False), Message("b", "2", False)
    box.put([old])
    box.put([new])
    assert not box.sent(old) and box.next() == new


def test_a_cleared_topic_is_done_with_once_the_broker_has_it_and_not_if_it_is_used_again():
    box = Outbox("s")
    clear, config = Message("c", "", True), Message("c", "{}", True)
    box.put([config, clear])
    assert box.sent(clear)
    box.refill()
    assert box.waiting == {}
    box.put([clear])
    box.put([config])
    assert not box.sent(clear) and box.next() == config


@pytest.mark.parametrize(
    ("pattern", "topic", "expected"),
    [("#", "a/b", True), ("a/+", "a/b", True), ("a/+", "a/b/c", False), ("a/b", "a", False), ("a", "a", True)],
)
def test_the_small_brokers_wildcards(pattern, topic, expected):
    assert matches(pattern, topic) is expected


# --- the connection: these need a broker that misbehaves, so always the small one ------------------------


@contextlib.asynccontextmanager
async def small(**options: Any) -> AsyncIterator[Broker]:
    one = Broker(**options)
    await one.start()
    try:
        yield one
    finally:
        await one.stop()


async def test_a_refused_password_is_logged_once_and_a_new_one_in_the_file_is_taken_up(config_dir, tmp_path, caplog):
    secret = tmp_path / "password"
    named = {"mqtt_username": "track", "mqtt_password": "ignored", "mqtt_password_file": str(secret)}
    async with (
        small(users={"track": "broker-password"}) as broker,
        Rig(Simulator(at="holding"), config_dir, broker.port, **named) as rig,
    ):
        await until(lambda: "could not be read" in caplog.text)
        assert broker.attempts == 0
        secret.write_text("wrong\n")
        await until(lambda: broker.attempts >= 3)
        secret.write_text("broker-password\n")
        await rig.play(MINUTE)
        assert broker.retained["fireboard/_tracker/status"] == b"online"
    lines = [r.getMessage() for r in caplog.records if r.name == "fireboard_mcp.ha"]
    assert len(lines) == 2 and "ot authorized" in lines[1]
    assert not any(word in caplog.text for word in ("broker-password", "wrong", str(tmp_path)))


async def test_a_user_and_password_in_the_url(config_dir):
    async with small(users={"track": "p@ss/word"}) as broker:
        url = f"mqtt://track:p%40ss%2Fword@127.0.0.1:{broker.port}"
        async with Rig(Simulator(at="holding"), config_dir, broker.port, mqtt_url=url) as rig:
            await rig.play(MINUTE)
            assert broker.retained


def certificate(folder: Path) -> tuple[ssl.SSLContext, Path]:
    """A server for ``localhost``, and the file that vouches for it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    public, private = folder / "cert.pem", folder / "key.pem"
    public.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(public, private)
    return context, public


async def test_tls_needs_a_certificate_that_checks_out(config_dir, tmp_path, monkeypatch, caplog):
    context, vouches = certificate(tmp_path)
    async with small(tls=context) as broker:
        url = f"mqtts://localhost:{broker.port}"
        async with Rig(Simulator(at="holding"), config_dir, 1, mqtt_url=url):
            await until(lambda: "CERTIFICATE_VERIFY_FAILED" in caplog.text)
        assert broker.retained == {}
        monkeypatch.setenv("SSL_CERT_FILE", str(vouches))
        async with Rig(Simulator(at="holding"), config_dir, 1, mqtt_url=url) as rig:
            await rig.play(MINUTE)
            assert broker.retained["fireboard/_tracker/status"] == b"online"
        wrong_name = f"mqtts://127.0.0.1:{broker.port}"
        caplog.clear()
        async with Rig(Simulator(at="holding"), config_dir, 1, mqtt_url=wrong_name):
            await until(lambda: "CERTIFICATE_VERIFY_FAILED" in caplog.text)


async def test_a_broker_that_never_answers_does_not_hold_up_a_poll_or_the_stop(config_dir, monkeypatch, caplog):
    monkeypatch.setattr(ha, "ANSWER_S", 0.05)
    sim = Simulator(at="holding")
    async with small(silent=True) as broker:
        rig = Rig(sim, config_dir, broker.port)
        tasks = rig.publisher.start()
        begin = len(sim.requests)
        for _ in range(60):
            sim.advance(await rig.tracker.step())
        assert len(sim.requests) - begin >= 55
        await until(lambda: broker.attempts >= 2)
        monkeypatch.setattr(ha, "ANSWER_S", 10.0)
        before = broker.attempts
        await until(lambda: broker.attempts > before)  # and it waits for the answer to this one
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=1.0)  # what stop_tasks gives before it cancels again
        assert not pending
        await until(lambda: not broker._open)  # and no connection is left behind
    assert len([r for r in caplog.records if r.name == "fireboard_mcp.ha"]) <= 1


async def test_a_broker_that_stops_answering_is_left_for_a_new_connection(config_dir, monkeypatch):
    monkeypatch.setattr(ha, "ANSWER_S", 0.1)
    async with small() as broker, Rig(Simulator(at="holding"), config_dir, broker.port) as rig:
        await rig.play(MINUTE)
        broker.silent = True
        await rig.publisher.compose()
        await until(lambda: broker.attempts >= 2)
        broker.silent = False
        await rig.play(MINUTE)
        assert broker.retained["fireboard/_tracker/status"] == b"online"


async def test_messages_are_worked_out_at_each_piece_of_news_and_once_in_a_while(config_dir, monkeypatch):
    monkeypatch.setattr(ha, "EVERY_S", 0.02)
    rig = Rig(Simulator(at="holding"), config_dir, 1)
    made = 0

    async def compose() -> None:
        nonlocal made
        made += 1

    monkeypatch.setattr(rig.publisher, "compose", compose)
    composing = asyncio.create_task(rig.publisher._compose_forever())
    await until(lambda: made >= 3)
    monkeypatch.setattr(ha, "EVERY_S", 1000.0)
    before = made + 1  # the wait that has begun is still a short one
    await until(lambda: made == before)
    snapshot = await rig.tracker.source.snapshot("read")
    assert made == before
    rig.publisher.snapshot(snapshot)
    await until(lambda: made == before + 1)
    composing.cancel()


async def test_a_reached_alert_stays_the_target_until_the_probe_is_colder_or_the_cook_is_over():
    alerts: ha._Alerts = {}
    cook, later = CurrentCook(1000.0, 2000.0, True), CurrentCook(9000.0, 9500.0, True)
    eta = analysis.eta((), None, (), 0)
    none = live.FoodNow(None, None, None, False, eta)

    def shown(food: live.FoodNow, temperature: float | None, during: CurrentCook | None = cook) -> float | None:
        return ha._target(alerts, ("k", 2), during, food, temperature)

    alert = replace(none, target_f=203.0, target_source="fireboard_alert")
    assert shown(none, 210) is None  # never seen
    assert shown(alert, 202) == 203 == shown(none, 203) == shown(none, 210)
    assert shown(none, None) is None  # unplugged
    assert shown(none, 204) == 203
    assert shown(none, 190) is None is shown(none, 204)  # it was taken away
    assert shown(alert, 202) == 203 and shown(none, 210, later) is None
    assert shown(replace(alert, target_source="local"), 210) == 203 and shown(none, 210) is None  # it was cleared


@pytest.mark.parametrize("silent", [False, True])
async def test_track_stops_in_time_whatever_the_broker_does(config_dir, monkeypatch, silent):
    sim = Simulator(at="holding")
    simulated.install(sim, monkeypatch)
    async with small(silent=silent) as broker:
        settings = Settings(token=sim.token, config_dir=config_dir, mqtt_url=f"mqtt://127.0.0.1:{broker.port}")
        stop = asyncio.Event()
        running = asyncio.create_task(track.run(settings, stop))
        await until(lambda: broker.attempts and sim.requests)
        stop.set()
        async with asyncio.timeout(track.STOP_S):
            await running


async def test_track_publishes_and_says_goodbye(config_dir, monkeypatch):
    sim = Simulator(at="holding")
    simulated.install(sim, monkeypatch)
    async with small() as broker:
        settings = Settings(token=sim.token, config_dir=config_dir, mqtt_url=f"mqtt://127.0.0.1:{broker.port}")
        stop = asyncio.Event()
        running = asyncio.create_task(track.run(settings, stop))
        await until(lambda: any(topic.endswith("/config") for topic in broker.retained))
        stop.set()
        async with asyncio.timeout(2):
            await running
        assert broker.retained["fireboard/_tracker/status"] == b"offline"
