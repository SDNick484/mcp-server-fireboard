"""The Bluetooth readings that ``track`` takes from the broker, with ``FIREBOARD_BLE_MERGE=1`` (design, section 14).

It subscribes to ``<prefix>/+/bluetooth/reading``, the only subscription in this server and not a command topic: what
arrives is read as one probe's reading (``ble.py`` has the form) or dropped.

**Whoever can publish to the broker can send a false temperature.** So:

- A message is checked by the parser that checks a notification, which also bounds its size. A retained message, an
  unknown device or channel, and more than ``MOST`` messages in ``WINDOW_S`` seconds are dropped.
- A reading goes into one value of its own in the state file, apart from the snapshot and the history. It is only ever
  shown as a probe's temperature now (``reads.freshest``): in ``fireboard_get_status``, ``fireboard_get_cook``, and Home
  Assistant. No rate, finish time, cook, target, problem, poll, or Drive decision rests on one.

**Time.** A reading has the device's own time. One dated ahead of this machine's clock counts from when it arrived, so
it cannot outlast its source, and one over 2 minutes ahead is dropped, as from the cloud. One over a minute old is
dropped too. The rest is ``reads.freshest``: the newer reading of a channel is shown, and after a minute without a new
one the cloud's answer stands, whatever it is. Nothing is concluded from silence.

**Units.** A reading keeps the unit it came in. Just after a change of unit the two sources differ for a minute, and
each is still right by itself: a number is never read in the other's unit.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import aiomqtt

from . import link
from .ble import parse_notification, topic
from .config import Settings
from .models import Reading
from .parse import _FUTURE
from .reads import BLUETOOTH_S
from .store import StateUnavailable, Store, utc

log = logging.getLogger(__name__)

SAVE_S = 10.0  # the state file is written at most this often
KNOWN_S = 30.0  # and the device list looked at again
WINDOW_S = 10.0
MOST = 200  # messages in one window: three devices with six probes each send 36
QUEUE = 100  # messages that may wait to be looked at; more are dropped
FADE_S = 300.0  # a kind of bad message is over when none came for this long


class Merge:
    def __init__(self, settings: Settings, store: Store) -> None:
        self._settings = settings
        self._store = store
        self._before, self._after = topic(settings.mqtt_topic_prefix, "+").split("+")
        self._latest: dict[tuple[str, int], Reading] = {}  # only of known channels, so it stays small
        self._unsaved = False
        self._known: Mapping[str, frozenset[int]] = {}
        self._known_at: float | None = None
        self._window = 0.0
        self._count = 0
        self._troubles = link.Troubles(log, "bluetooth", store.clock)

    def start(self) -> tuple[asyncio.Task[None], ...]:
        """Cancel them to stop."""
        return (
            asyncio.create_task(link.again(self._listen, self._lost), name="Bluetooth readings"),
            asyncio.create_task(self._save_forever(), name="saving Bluetooth readings"),
        )

    async def _listen(self) -> None:
        client = await link.broker(self._settings, queue=QUEUE)
        async with link.connected(client):
            granted = await client.subscribe(topic(self._settings.mqtt_topic_prefix, "+"), qos=0)
            if any(getattr(code, "value", code) >= 128 for code in granted):
                raise aiomqtt.MqttError("the broker does not let this user subscribe")
            self._troubles.over("broker")
            async for message in client.messages:
                await self.take(message.topic.value, message.payload, bool(message.retain))

    def _lost(self, error: Exception) -> None:
        self._troubles.wrong("broker", f"no working connection ({type(error).__name__}: {error}); it is tried again")

    # --- one message --------------------------------------------------------------------------------

    async def take(self, name: str, payload: Any, retained: bool) -> None:
        """Check one message from the broker, and keep its reading if it is the channel's newest."""
        now = self._store.clock()
        if abs(now - self._window) >= WINDOW_S:
            self._window, self._count = now, 0
        self._count += 1
        if self._count > MOST:
            return self._drop("flood", "too many messages, so some are dropped unread")
        if retained:
            return self._drop("retained", "a retained message was dropped: it may be of any age")
        key = name.removeprefix(self._before).removesuffix(self._after)
        found = parse_notification(payload) if isinstance(payload, bytes) else None
        if found is None:
            return self._drop("message", "a message that is not a reading was dropped")
        if found.channel not in (await self._channels(now)).get(key, ()):
            return self._drop("unknown", "a reading of a device or channel that is not in the account was dropped")
        at = found.reading.observed_at.timestamp()
        if not now - BLUETOOTH_S.total_seconds() <= at <= now + _FUTURE.total_seconds():
            return self._drop("clock", "a reading was dropped for its time; see that both clocks are right")
        reading = replace(found.reading, observed_at=utc(min(at, now)))
        known = self._latest.get((key, found.channel))
        # An entry from after now is from before the clock was set back.
        if known is None or known.observed_at <= reading.observed_at or known.observed_at > utc(now):
            self._latest[key, found.channel] = reading
            self._unsaved = True

    def _drop(self, what: str, sentence: str) -> None:
        self._troubles.wrong(what, sentence)  # with nothing from the message in it

    async def _channels(self, now: float) -> Mapping[str, frozenset[int]]:
        """The channels of each device in FireBoard's last list."""
        if self._known_at is None or abs(now - self._known_at) >= KNOWN_S:
            self._known_at = now
            try:
                snapshot = await asyncio.to_thread(self._store.snapshot)
            except StateUnavailable:  # track says so
                return self._known
            devices = () if snapshot is None else snapshot.devices
            self._known = {d.key: frozenset(c.number for c in d.channels) for d in devices}
        return self._known

    # --- the state file -----------------------------------------------------------------------------

    async def _save_forever(self) -> None:
        while True:
            await asyncio.sleep(SAVE_S)
            try:
                await self.save()
            except Exception as e:
                self._troubles.wrong("internal", f"something unexpected failed ({type(e).__name__})")
            else:
                self._troubles.over("internal")

    async def save(self) -> None:
        """Write the readings that still count, if there is a new one."""
        now = utc(self._store.clock())
        for what in ("flood", "retained", "message", "unknown", "clock"):
            self._troubles.fade(what, FADE_S)
        if not self._unsaved:
            return
        self._latest = {k: r for k, r in self._latest.items() if r.observed_at <= now <= r.observed_at + BLUETOOTH_S}
        nested: dict[str, dict[int, Reading]] = {}
        for (key, channel), reading in self._latest.items():
            nested.setdefault(key, {})[channel] = reading
        self._unsaved = False  # before the wait, in which another reading may come
        try:
            await asyncio.to_thread(self._store.save_bluetooth, nested)
        except StateUnavailable:  # track says so
            self._unsaved = True
