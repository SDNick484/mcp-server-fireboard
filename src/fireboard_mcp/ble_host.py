"""``mcp-server-fireboard ble``: reads one FireBoard over Bluetooth and publishes its readings to the broker.

**Experimental: it has never run against a real FireBoard.** It is for a Linux machine with a radio near the device,
apart from ``serve`` and ``track``. It needs no FireBoard login, makes no call to FireBoard, and opens no state file.

**It only reads.** ``Connection`` is all that this module knows of a Bluetooth connection: connect, subscribe to the
readings, and leave. It has no way to write to the device, so none to control the Drive.

**Which device.** A message does not say which FireBoard it came from, so the person gives both the key that the
readings are published under (``FIREBOARD_BLE_DEVICE``) and the address to connect to (``FIREBOARD_BLE_ADDRESS``).
There is no search for "a FireBoard nearby": the only one in range may still be the wrong one, and its readings would
then go out under the other's key. The address is never logged or published.

**Two loops that do not wait for each other.** ``_listen`` holds the connection to the device and ``_deliver`` the one
to the broker. Between them is the latest reading of each channel, so an outage of one costs the other nothing, and a
reading that waited for over a minute is dropped and not sent.

An unplugged probe sends nothing, and neither does a FireBoard with no probe, so silence is not trouble.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any, Protocol

from . import link
from .ble import ChannelReading, parse_notification, to_message, topic
from .config import Settings
from .reads import BLUETOOTH_S
from .tasks import stop_tasks
from .track import _stop_on_signals

log = logging.getLogger(__name__)

# ASSUMPTION F-BLE-LINK: the service, and the one characteristic that sends the readings.
SERVICE = "d6131640-d7de-11e4-b9d6-1681e6b88ec1"
READINGS = "c2f780ec-45e1-452b-a879-327e3140d1f1"

FIND_S = 20.0  # to find the device on the air, and as long again to connect
CONNECT_S = 60.0  # for all of it, the subscription included
LEAVE_S = 3.0  # BlueZ keeps a connection that nobody ends, and ending one can take over a second
STOP_S = 5.0
UNREADABLE = 5  # messages in a row that are not readings: more than a stray one

NOT_INSTALLED = (
    "the ble command needs the Bluetooth library, which is not installed: install this package with its [ble] extra, "
    'for example with pip install ".[ble]" in a checkout.'
)
READ_ONLY = (
    "ble only reads, and takes no request: the Drive cannot be controlled over Bluetooth. fireboard_set_drive_target "
    "and fireboard_drive_off go through FireBoard's cloud."
)


class CannotStart(Exception):
    """Why the command does not run, in one sentence."""


class Connection(Protocol):
    """All that is ever done with a device. ``bleak.BleakClient`` has these."""

    async def connect(self) -> None: ...

    async def start_notify(self, char_specifier: str, callback: Callable[[Any, bytearray], None], /) -> None: ...

    async def disconnect(self) -> None: ...


# Makes a connection that is not open yet, from what to call when it is lost.
Connect = Callable[[Callable[[object], None]], Connection]


def prepare(settings: Settings) -> Connect:
    """Check what the command needs, and load the library. Raises ``CannotStart``."""
    try:
        from bleak import BleakClient
    except ImportError:
        raise CannotStart(NOT_INSTALLED) from None
    missing = [
        name
        for name, value in (
            ("FIREBOARD_MQTT_URL", settings.mqtt_url),
            ("FIREBOARD_BLE_DEVICE", settings.ble_device),
            ("FIREBOARD_BLE_ADDRESS", settings.ble_address),
        )
        if value is None
    ]
    if missing:
        wrong = "".join(f" {problem}" for problem in settings.problems if any(name in problem for name in missing))
        raise CannotStart(f"ble needs {' and '.join(missing)}.{wrong}")
    for name in ("bleak", "dbus_fast"):  # their lines hold the device's address
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)

    address = settings.ble_address
    assert address is not None

    def connect(lost: Callable[[object], None]) -> Connection:
        client: Connection = BleakClient(address, lost, services=[SERVICE], timeout=FIND_S)
        return client

    return connect


class Relay:
    def __init__(self, settings: Settings, connect: Connect) -> None:
        assert settings.ble_device is not None
        self._settings = settings
        self._connect = connect
        self._topic = topic(settings.mqtt_topic_prefix, settings.ble_device)
        self._waiting: dict[int, tuple[float, ChannelReading]] = {}  # each channel's latest, and when it was heard
        self._news = asyncio.Event()
        self._unreadable = 0
        self._troubles = link.Troubles(log, "ble")

    def start(self) -> tuple[asyncio.Task[None], ...]:
        return (
            asyncio.create_task(link.again(self._listen, self._lost_device), name="Bluetooth"),
            asyncio.create_task(link.again(self._deliver, self._lost_broker), name="MQTT delivery"),
        )

    # --- the device -------------------------------------------------------------------------------

    async def _listen(self) -> None:
        """One connection, from finding the device to losing it."""
        lost = asyncio.Event()
        device = self._connect(lambda _: lost.set())
        try:
            async with asyncio.timeout(CONNECT_S):
                await device.connect()
                # ASSUMPTION F-BLE-LINK: at once, because it drops a client that subscribes to nothing after 21 s.
                # ASSUMPTION F-BLE-DRIVE: the fan and the WiFi uploads go on while this is connected.
                await device.start_notify(READINGS, self._heard)
            log.debug("ble: connected and subscribed")
            await lost.wait()
            raise ConnectionError
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(LEAVE_S):
                    await device.disconnect()

    def _heard(self, _: object, data: bytearray) -> None:
        """One notification. Called on the event loop."""
        # ASSUMPTION F-BLE-LINK: each message is whole in one notification, which takes a larger MTU than the default.
        # BlueZ agrees on one by itself. With a small one the messages are cut, and none can be read.
        found = parse_notification(bytes(data))
        if found is None:
            self._unreadable += 1
            if self._unreadable >= UNREADABLE:
                self._troubles.wrong("readings", "what the FireBoard sends cannot be read, or arrives cut")
            return
        self._unreadable = 0
        self._troubles.over("readings")
        self._troubles.over("device")
        self._waiting[found.channel] = (asyncio.get_running_loop().time(), found)
        self._news.set()

    def _lost_device(self, error: Exception) -> None:
        # Only the kind of error: its text can hold the device's address or name.
        kind = type(error).__name__
        self._troubles.wrong("device", f"no connection to the FireBoard ({kind}); it is tried again")

    # --- the broker -------------------------------------------------------------------------------

    async def _deliver(self) -> None:
        """One connection to the broker: send what waits, and what comes."""
        loop = asyncio.get_running_loop()
        client = await link.broker(self._settings)
        async with link.connected(client):
            self._troubles.over("broker")
            while True:
                self._news.clear()
                for channel, (at, found) in tuple(self._waiting.items()):
                    if loop.time() - at <= BLUETOOTH_S.total_seconds():
                        # Never retained: a broker would hand it out later as if it were new.
                        await client.publish(self._topic, to_message(found), qos=1, retain=False)
                    if self._waiting.get(channel) == (at, found):
                        del self._waiting[channel]
                await self._news.wait()

    def _lost_broker(self, error: Exception) -> None:
        self._troubles.wrong("broker", f"no working connection ({type(error).__name__}: {error}); it is tried again")


async def run(settings: Settings, connect: Connect, stop: asyncio.Event | None = None) -> None:
    """Relay until ``stop``, or a signal. Then return within ``STOP_S`` seconds."""
    for problem in settings.problems:
        log.warning("config: %s", problem)
    stop = stop or asyncio.Event()
    relay = Relay(settings, connect)
    with _stop_on_signals(stop):
        log.warning("ble: experimental, and never run against a real FireBoard; do not use it with a Drive running")
        log.info("ble: started; a FireBoard with no probe plugged in sends nothing")
        relaying = relay.start()
        stopping = asyncio.create_task(stop.wait(), name="waiting to stop")
        try:
            done, _ = await asyncio.wait({*relaying, stopping}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            log.info("ble: stopping")
            await stop_tasks((stopping, *relaying), STOP_S, "the Bluetooth relay", grace=LEAVE_S + 1)
