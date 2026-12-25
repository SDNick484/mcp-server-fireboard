"""Home Assistant entities over MQTT discovery (design, section 9). ``track.run`` starts it when a broker is set.

    <prefix>/_tracker/status              retained  online | offline: this process, and the MQTT last will
    <prefix>/<key>/device/state                     JSON: online, battery, cook_active, data_stale, pit problems
    <prefix>/<key>/drive/state                      JSON: output, setpoint, mode, lid_paused
    <prefix>/<key>/probe/<channel>/state            JSON: temperature, target, rate, eta_earliest, eta_latest, stalled
    <prefix>/<key>/<one of those>/availability      retained  online | offline
    <discovery prefix>/<component>/fireboard_<key>/<entity>/config    retained

**It only publishes.** Nothing here subscribes, no config names a command topic, and it has no way to call FireBoard:
it is given the state file and what ``track`` hears, and nothing else. A topic holds the device's key and a channel
number. FireBoard's titles and labels are data, and appear only as the names of devices and entities.

**Two tasks, beside the polling and never in its way.** The ``Listener`` methods note what they are told and return.
``_compose_forever`` works out every message, at each piece of news and once a minute, in a thread. ``_deliver_forever``
holds the connection and sends what waits in the ``Outbox``, which keeps one message for each topic: the latest.
So a broker that is away, refuses, or hangs costs neither memory nor a poll, and gets the latest of everything when it
is back.

**States are not retained**, as Home Assistant advises for entities with ``expire_after``: a broker that comes back
after a power cut would hand out an old temperature as a new one. They are sent every minute, changed or not, and
expire after 5. A reading that is itself over 5 minutes old is not sent as current: its probe becomes unavailable.

**What was published is remembered in the store**, every retained topic with its device and channel, before it is sent.
A topic is cleared only when its device has left the account, its channel is past the device's channel count, or this
version or prefix no longer uses it. The first two must hold in three device lists in a row. A probe that is unplugged,
or a channel that is only missing from the list, keeps its entities and is unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import ssl
from collections import deque
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import aiomqtt

from . import __version__, live, reads
from .analysis import FAN_GAP_S
from .config import Settings
from .errors import FireBoardError
from .models import Channel, Device, Drive, Points, Snapshot
from .source import REPORTING
from .store import KEEP_HISTORY_S, DiscoveryTopic, StateUnavailable, Store, utc
from .targets import CurrentCook, fate
from .tasks import stop_task

log = logging.getLogger(__name__)
# The library's own lines are left out: each kind of trouble is logged here once, when it begins and when it ends.
_wire = logging.getLogger(f"{__name__}.wire")
_wire.setLevel(logging.CRITICAL)

EVERY_S = 60.0  # everything is worked out and sent again this often
SETTLE_S = 10.0  # and this soon after a new config: Home Assistant subscribes to a state only after reading one
EXPIRE_S = 300
DRIVE_OLD = timedelta(seconds=FAN_GAP_S)  # with three Drives, each log is read only every 6 minutes
GONE_AFTER = 3  # device lists in a row without it
RETRY_S = 1.0  # then twice as long each time, up to
RETRY_MAX_S = 60.0
ANSWER_S = 10.0  # for the broker to acknowledge anything
KEEPALIVE_S = 30
# Saying goodbye once and leaving twice fit in the second that stop_tasks leaves a task before it cancels it again.
GOODBYE_S = 0.4
LEAVE_S = 0.25


# --- messages -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    topic: str
    payload: str  # empty and retained: the broker forgets the topic
    retain: bool

    @property
    def clears(self) -> bool:
        return self.retain and not self.payload


class Outbox:
    """The latest message of every topic, and which of them the broker has not acknowledged yet."""

    def __init__(self, status_topic: str) -> None:
        self.waiting: dict[str, Message] = {}
        self.filled = asyncio.Event()
        self._latest: dict[str, Message] = {}
        self._status = status_topic

    def put(self, messages: list[Message]) -> None:
        for message in messages:
            # The status is repeated, because another track that stops says offline on the same topic.
            again = not message.retain or message.clears or message.topic == self._status
            if again or message != self._latest.get(message.topic):
                self._latest[message.topic] = self.waiting[message.topic] = message
        if self.waiting:
            self.filled.set()

    def refill(self) -> None:
        """A new connection: the broker may have lost everything. The status goes last, when all else is right."""
        self.waiting = dict(self._latest)
        if (status := self.waiting.pop(self._status, None)) is not None:
            self.waiting[self._status] = status

    def next(self) -> Message | None:
        message = next(iter(self.waiting.values()), None)
        if message is None:
            self.filled.clear()
        return message

    def sent(self, message: Message) -> bool:
        """The broker has it. True when that was the last word on a topic that was cleared."""
        if self.waiting.get(message.topic) == message:
            del self.waiting[message.topic]
        if message.clears and self._latest.get(message.topic) == message:
            del self._latest[message.topic]
            return True
        return False


# --- the entities ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entity:
    component: str
    value: str  # its place in the state's JSON, and the end of its id
    name: str
    needs_group: bool = True  # unavailable along with its probe, Drive, or device
    config: Mapping[str, Any] = field(default_factory=dict)


_TEMPERATURE = {"device_class": "temperature", "unit_of_measurement": "°F", "suggested_display_precision": 0}
_MEASURED = {"state_class": "measurement"}
_PROBLEM = {"device_class": "problem"}

# One entity per line.
PROBE = (
    Entity("sensor", "temperature", "temperature", config={**_TEMPERATURE, **_MEASURED}),
    Entity("sensor", "target", "target", config=_TEMPERATURE),
    Entity("sensor", "rate", "rate", config={"unit_of_measurement": "°F/h", "icon": "mdi:trending-up", **_MEASURED}),
    Entity("sensor", "eta_earliest", "earliest finish", config={"device_class": "timestamp"}),
    Entity("sensor", "eta_latest", "latest finish", config={"device_class": "timestamp"}),
    Entity("binary_sensor", "stalled", "stalled", config={"icon": "mdi:pause-circle-outline"}),
)
DRIVE = (
    Entity("sensor", "output", "Drive output", config={"unit_of_measurement": "%", "icon": "mdi:fan", **_MEASURED}),
    Entity("sensor", "setpoint", "Drive setpoint", config=_TEMPERATURE),
    Entity("sensor", "mode", "Drive mode", config={"device_class": "enum", "options": ["off", "auto", "manual"]}),
    Entity("binary_sensor", "lid_paused", "Drive lid paused", config={"icon": "mdi:pot-steam-outline"}),
)
DEVICE = (
    Entity("sensor", "battery", "Battery", config={"device_class": "battery", "unit_of_measurement": "%", **_MEASURED}),
    Entity("binary_sensor", "online", "Online", needs_group=False, config={"device_class": "connectivity"}),
    Entity("binary_sensor", "cook_active", "Cook active", needs_group=False, config={"icon": "mdi:grill"}),
    Entity("binary_sensor", "data_stale", "Data stale", needs_group=False, config=_PROBLEM),
    Entity("binary_sensor", "pit_runaway", "Pit runaway", config=_PROBLEM),
    Entity("binary_sensor", "pit_falling_fan_max", "Pit falling with the fan at maximum", config=_PROBLEM),
)


def _on(value: bool | None) -> str | None:
    """Home Assistant takes a rendered null for unknown, in sensors and binary sensors alike."""
    return None if value is None else "ON" if value else "OFF"


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


@dataclass(frozen=True)
class Group:
    """Entities that share one state topic and are there, or not, together."""

    device: Device
    device_name: str
    path: str  # after the device's key
    entities: tuple[Entity, ...]
    available: bool
    state: Mapping[str, Any]
    channel: Channel | None = None  # a probe's

    @property
    def node(self) -> str:
        return f"fireboard_{self.device.key}"

    def topic(self, prefix: str, last: str) -> str:
        return f"{prefix}/{self.device.key}/{self.path}/{last}"

    def config(self, entity: Entity, prefix: str) -> tuple[str, dict[str, Any]]:
        """The entity's id, and its discovery config."""
        own, name = f"{self.path.split('/')[0]}_{entity.value}", entity.name
        if self.channel is not None:
            own = f"probe_{self.channel.number}_{entity.value}"
            name = f"{self.channel.label or f'Probe {self.channel.number}'} {entity.name}"
        availability = [{"topic": status_topic(prefix)}]
        if entity.needs_group:
            availability.append({"topic": self.topic(prefix, "availability")})
        about = {
            "identifiers": [self.node],
            "name": self.device_name,
            "manufacturer": "FireBoard",
            **({"model": self.device.model} if self.device.model else {}),
        }
        return own, {
            "name": name,
            "unique_id": f"{self.node}_{own}",
            # Not from the names: a probe's label changes from cook to cook, and automations go by this.
            "default_entity_id": f"{entity.component}.{self.node}_{own}",
            "state_topic": self.topic(prefix, "state"),
            "value_template": f"{{{{ value_json.{entity.value} }}}}",
            "availability": availability,
            "availability_mode": "all",
            "expire_after": EXPIRE_S,
            **entity.config,
            "device": about,
            "origin": {"name": "mcp-server-fireboard", "sw_version": __version__},
        }


def status_topic(prefix: str) -> str:
    return f"{prefix}/_tracker/status"


# --- one look at a device ---------------------------------------------------------------------------------


_Alerts = dict[tuple[str, int], tuple[float, float]]  # each probe's last FireBoard alert: the cook's start, and F


@dataclass(frozen=True)
class _Heard:
    """What ``track`` has told, as of one moment."""

    snapshot: Snapshot
    lists: tuple[Mapping[str, int | None], ...]  # the last whole device lists: each device's channel count
    drive_silent: Mapping[str, float]  # when a Drive's own log was last found empty

    def has_left(self, device_key: str) -> bool:
        return len(self.lists) == GONE_AFTER and not any(device_key in seen for seen in self.lists)

    def has_lost(self, device_key: str, channel: int) -> bool:
        """The device has fewer channels than that. A channel that is only missing from its list is not lost."""
        counts = [seen.get(device_key) for seen in self.lists]
        return len(counts) == GONE_AFTER and all(count is not None and channel > count for count in counts)


def _groups(
    store: Store,
    settings: Settings,
    heard: _Heard,
    device: Device,
    now: float,
    published: set[int],
    had_drive: bool,
    alerts: _Alerts,
) -> list[Group]:
    """Every group of a device, from the store and with no call. ``published`` are its probes that have entities."""
    devices, at = heard.snapshot.devices, utc(now)
    drive = reads.newest_drive(device.drive, store.latest_drive(device.key), heard.snapshot.fetched_at)
    pit = reads.pit_probe(device, devices, settings.cookers, drive)
    points: dict[int, Points] = dict(store.history(device.key, utc(now - KEEP_HISTORY_S)))
    newest = store.newest_reading(device.key)
    stamp = None if newest is None else newest.timestamp()
    cook = live.cook_of(device, pit, points, now)
    of_cook = live.points_of(cook, points, now)
    pit_points = () if pit is None else of_cook.get(pit.channel, ())
    # Only looked at: ending a target is left to the tool, which says so once.
    local = {t.channel: t for t in store.targets(device.key) if fate(t, cook, stamp, now) in ("keep", "bind")}
    series = reads.series_of(store.drive_history(device.key, utc(now if cook is None else cook.started)), now)
    problems = live.problems_now(
        device,
        devices,
        settings.cookers,
        pit,
        drive,
        pit_points=pit_points,
        series=series,
        last_reading_at=stamp,
        now=now,
    )
    codes = {p.code for p in problems}

    titles = [d.title.casefold() for d in devices]
    name = f"{device.title} ({device.key})" if titles.count(device.title.casefold()) > 1 else device.title
    online = newest is not None and at - newest <= REPORTING
    groups = [
        Group(
            device,
            name,
            "device",
            DEVICE,
            online,
            {
                "battery": _round(device.battery_percent),
                "online": _on(online),
                "cook_active": _on(cook is not None and cook.active),
                "data_stale": _on("data_stale" in codes),
                "pit_runaway": _on("pit_runaway" in codes),
                "pit_falling_fan_max": _on("pit_falling_fan_max" in codes),
            },
        )
    ]
    if drive is not None or had_drive:
        groups.append(_drive_group(device, name, drive, now, heard.drive_silent.get(device.key)))
    for channel in device.channels:
        if channel.reading is None and channel.number not in published:
            continue  # nothing has been plugged in here yet
        reading = channel.reading if channel.reading and at - channel.reading.observed_at <= REPORTING else None
        is_pit = pit is not None and pit.channel == channel.number
        # The pit is not waiting for anything, so it gets no target and no finish time, as in fireboard_get_cook.
        waits = Channel(channel.number, channel.label, channel.enabled, channel.reading, None) if is_pit else channel
        food = live.food_now(
            waits, of_cook.get(channel.number, ()), pit_points, None if is_pit else local.get(channel.number), now
        )
        temperature = None if reading is None else reads.to_f(reading.value, reading.unit)
        state = {
            "temperature": _round(temperature),
            "target": _round(_target(alerts, (device.key, channel.number), cook, food, temperature)),
            "rate": None if food.rate is None else _round(food.rate.f_per_hour),
            "eta_earliest": None if food.eta.earliest is None else reads.iso(food.eta.earliest),
            "eta_latest": None if food.eta.latest is None else reads.iso(food.eta.latest),
            "stalled": _on(food.stalled and not is_pit),
        }
        path = f"probe/{channel.number}"
        groups.append(Group(device, name, path, PROBE, reading is not None, state, channel))
    return groups


def _target(
    alerts: _Alerts, probe: tuple[str, int], cook: CurrentCook | None, food: live.FoodNow, temperature: float | None
) -> float | None:
    """The target to show: the live cook's, or a FireBoard alert that this probe has reached in this cook.

    A reached alert is no target to the live cook, because it is no longer above the temperature. Without this the
    target would be unknown from the very moment that an automation waits for.
    """
    if cook is None or food.target_f is not None:
        alerts.pop(probe, None)
        if cook is not None and food.target_f is not None and food.target_source == "fireboard_alert":
            alerts[probe] = (cook.started, food.target_f)
        return food.target_f
    if probe not in alerts or temperature is None:
        return None
    started, alert = alerts[probe]
    if temperature >= alert and cook.started <= started + 1:  # a chart can move a start back, never forward
        return alert
    del alerts[probe]
    return None


def _drive_group(device: Device, name: str, drive: Drive | None, now: float, silent: float | None) -> Group:
    seen = None if drive is None else drive.observed_at
    # ASSUMPTION F-DRIVE-EMPTY: an empty log may mean idle or not connected, so then its state is not known.
    fresh = seen is not None and utc(now) - seen <= DRIVE_OLD
    known = fresh and (silent is None or (seen is not None and seen.timestamp() > silent))
    setpoint = drive.setpoint if drive is not None and reads.drive_active(drive) else None
    state = {
        "output": None if drive is None else _round(drive.output_percent),
        "setpoint": None if not setpoint or not setpoint.value else _round(reads.to_f(setpoint.value, setpoint.unit)),
        "mode": None if drive is None or drive.mode == "unknown" else drive.mode,
        "lid_paused": None if drive is None else _on(drive.lid_paused),
    }
    return Group(device, name, "drive", DRIVE, known, state)


# --- the connection -------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _connected(client: aiomqtt.Client) -> AsyncIterator[None]:
    """``async with client``, but an attempt that fails or is cancelled leaves no open socket behind.

    The attempt is shielded, because aiomqtt cannot close a connection whose attempt was cancelled first.
    """
    entering = asyncio.ensure_future(client.__aenter__())
    try:
        await asyncio.shield(entering)
        yield
    finally:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(LEAVE_S):
                await client.__aexit__(None, None, None)
        entering.cancel()


async def _until_closed(client: aiomqtt.Client) -> None:
    """Raises when the connection ends. Nothing is subscribed to, so no message ever comes."""
    async for _ in client.messages:
        pass


class HomeAssistant:
    """A ``track.Listener`` that publishes what it hears. Start it on the event loop with ``start``."""

    def __init__(self, settings: Settings, store: Store) -> None:
        assert settings.mqtt_url is not None
        self._settings = settings
        self._store = store
        self._prefix = settings.mqtt_topic_prefix
        self._status = status_topic(self._prefix)
        self.outbox = Outbox(self._status)
        self._news = asyncio.Event()
        self._snapshot: Snapshot | None = None
        self._lists: deque[Mapping[str, int | None]] = deque(maxlen=GONE_AFTER)
        self._drive_silent: dict[str, float] = {}
        self._alerts: _Alerts = {}
        self._new_config = False
        self._compose_failed = False
        self._tls: ssl.SSLContext | None = None
        self._trouble: str | None = None

    # --- what track tells. Each returns at once ---------------------------------------------------

    def snapshot(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        # A list with a problem may lack a device that could not be read, so it says nothing about who has left.
        if not snapshot.problems:
            self._lists.append({d.key: d.channel_count for d in snapshot.devices})
        self._news.set()

    def drive(self, device: Device, drive: Drive | None) -> None:
        if drive is None:
            self._drive_silent[device.key] = self._store.clock()
        self._news.set()  # the state itself is in the store

    def problem(self, what: str, error: FireBoardError | None) -> None:
        """Nothing to do: readings get old by themselves, and that is what the entities show."""

    # --- the tasks ----------------------------------------------------------------------------------

    def start(self) -> tuple[asyncio.Task[None], ...]:
        """Cancel them to stop. Within a second they have said offline and left, if the broker lets them."""
        return (
            asyncio.create_task(self._compose_forever(), name="MQTT messages"),
            asyncio.create_task(self._deliver_forever(), name="MQTT delivery"),
        )

    async def _compose_forever(self) -> None:
        while True:
            self._news.clear()
            await self.compose()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(SETTLE_S if self._new_config else EVERY_S):
                    await self._news.wait()

    async def compose(self) -> None:
        """Work out every message as of now, and put them in the outbox. Never raises an ``Exception``."""
        heard = None
        if self._snapshot is not None:
            heard = _Heard(self._snapshot, tuple(self._lists), dict(self._drive_silent))
        try:
            messages = await asyncio.to_thread(self._messages, heard)
        except StateUnavailable:  # track says so. Nothing is sent, so the entities expire
            log.debug("mqtt: nothing new to send while the state file cannot be used")
        except Exception:
            if not self._compose_failed:
                log.exception("mqtt: something unexpected failed; polling goes on")
            self._compose_failed = True
        else:
            self._compose_failed = False
            self.outbox.put(messages)

    def _messages(self, heard: _Heard | None) -> list[Message]:
        """Clearing first, then configs, availability, states, and the status. Blocks."""
        recorded = {row.topic: row for row in self._store.discovery()}
        found = [] if heard is None else self._look(heard, recorded)
        configs: list[Message] = []
        availability: list[Message] = []
        states: list[Message] = []
        rows = [DiscoveryTopic(self._status, None, None, self._prefix)]
        for group in found:
            number = None if group.channel is None else group.channel.number
            mine = []
            for entity in group.entities:
                own, config = group.config(entity, self._prefix)
                topic = f"{self._settings.mqtt_discovery_prefix}/{entity.component}/{group.node}/{own}/config"
                mine.append(Message(topic, json.dumps(config, ensure_ascii=False), True))
            configs += mine
            there = Message(group.topic(self._prefix, "availability"), _available(group.available), True)
            availability.append(there)
            if group.available or not all(e.needs_group for e in group.entities):
                states.append(Message(group.topic(self._prefix, "state"), json.dumps(group.state), False))
            rows += [DiscoveryTopic(m.topic, group.device.key, number, self._prefix) for m in (*mine, there)]

        # Recorded before anything is sent, so that whatever the broker keeps can be cleared later.
        new = [row for row in rows if recorded.get(row.topic) != row]
        if new:
            self._store.save_discovery(new)
        self._new_config = any(row.topic.endswith("/config") for row in new)

        clearing: list[Message] = []
        used = {row.topic for row in rows}
        for row in recorded.values():
            if row.topic in used:
                continue
            if row.device_key is None or (heard is not None and self._unused(heard, row, found)):
                clearing.append(Message(row.topic, "", True))
            elif heard is not None and row.topic.endswith("/availability"):
                availability.append(Message(row.topic, _available(False), True))
        return [*clearing, *configs, *availability, *states, Message(self._status, _available(True), True)]

    def _look(self, heard: _Heard, recorded: Mapping[str, DiscoveryTopic]) -> list[Group]:
        now = self._store.clock()
        groups: list[Group] = []
        for device in heard.snapshot.devices:
            mine = [row for row in recorded.values() if row.device_key == device.key]
            published = {row.channel for row in mine if row.channel is not None}
            had_drive = any(row.topic.endswith(f"/{device.key}/drive/availability") for row in mine)
            groups += _groups(self._store, self._settings, heard, device, now, published, had_drive, self._alerts)
        return groups

    @staticmethod
    def _unused(heard: _Heard, row: DiscoveryTopic, found: list[Group]) -> bool:
        """Whether a recorded topic that was not published this time is one to clear."""
        assert row.device_key is not None
        mine = [group for group in found if group.device.key == row.device_key]
        if not mine:
            return heard.has_left(row.device_key)
        if row.channel is None or any(g.channel is not None and g.channel.number == row.channel for g in mine):
            return True  # the entities are there under other topics: an earlier prefix, or an earlier version
        return heard.has_lost(row.device_key, row.channel)

    # --- delivery -------------------------------------------------------------------------------------

    async def _deliver_forever(self) -> None:
        loop = asyncio.get_running_loop()
        wait = RETRY_S
        while True:
            begun = loop.time()
            try:
                client = await self._client()
                async with _connected(client):
                    self._say(None)
                    self.outbox.refill()
                    await self._send(client)
            except Exception as e:
                self._say(e)
            if loop.time() - begun > RETRY_MAX_S:
                wait = RETRY_S
            await asyncio.sleep(wait)
            wait = min(2 * wait, RETRY_MAX_S)

    async def _client(self) -> aiomqtt.Client:
        """A new client for one connection. The password file is read each time, so it can change."""
        url = urlsplit(self._settings.mqtt_url or "")
        secure = url.scheme == "mqtts"
        password = unquote(url.password) if url.password else self._settings.mqtt_password
        if self._settings.mqtt_password_file:
            password = await asyncio.to_thread(_read_password, self._settings.mqtt_password_file)
        if secure and self._tls is None:
            # The system's authorities, or those in SSL_CERT_FILE. Certificates and host names are always checked.
            self._tls = await asyncio.to_thread(ssl.create_default_context)
        return aiomqtt.Client(
            url.hostname or "",
            url.port or (8883 if secure else 1883),
            username=unquote(url.username) if url.username else self._settings.mqtt_username,
            password=password,
            # Its own for each connection: a broker drops the older of two clients with one name.
            identifier=f"fireboard-{secrets.token_hex(6)}",
            will=aiomqtt.Will(self._status, _available(False), qos=1, retain=True),
            keepalive=KEEPALIVE_S,
            timeout=ANSWER_S,
            tls_context=self._tls if secure else None,
            logger=_wire,
        )

    async def _send(self, client: aiomqtt.Client) -> None:
        """Send what waits, and what comes, until the connection ends."""
        watching = asyncio.create_task(_until_closed(client), name="MQTT connection watch")
        try:
            while True:
                while (message := self.outbox.next()) is not None:
                    await client.publish(message.topic, message.payload, qos=1, retain=message.retain)
                    if self.outbox.sent(message):
                        await self._forget(message.topic)
                filled = asyncio.create_task(self.outbox.filled.wait())
                try:
                    await asyncio.wait({filled, watching}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    filled.cancel()
                if watching.done():
                    watching.result()
                    raise aiomqtt.MqttError("the connection ended")
        except asyncio.CancelledError:
            # Leaving politely does not trigger the last will.
            with contextlib.suppress(Exception):
                async with asyncio.timeout(GOODBYE_S):
                    await client.publish(self._status, _available(False), qos=1, retain=True)
            raise
        finally:
            await stop_task(watching, LEAVE_S, "MQTT connection watch")

    async def _forget(self, topic: str) -> None:
        try:
            await asyncio.to_thread(self._store.forget_discovery, [topic])
        except StateUnavailable:
            log.debug("mqtt: a cleared topic is still recorded; it is cleared again")

    def _say(self, error: Exception | None) -> None:
        """Log trouble with the broker when it begins, when it changes, and when it is over."""
        if error is None:
            log.info("mqtt: connected to the broker%s", "" if self._trouble is None else " again")
            self._trouble = None
            return
        text = f"{type(error).__name__}: {error}"
        if text != self._trouble:
            log.warning("mqtt: no working connection to the broker (%s); polling goes on, and it is tried again", text)
        self._trouble = text


def _available(yes: bool) -> str:
    return "online" if yes else "offline"


def _read_password(name: str) -> str:
    try:
        return Path(name).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as e:
        raise aiomqtt.MqttError(f"FIREBOARD_MQTT_PASSWORD_FILE could not be read: {type(e).__name__}") from None
