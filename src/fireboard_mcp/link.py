"""What the long-lived connections share: a client for the MQTT broker, trying again, and saying each trouble once.

``ha.py`` publishes to the broker, ``ble_host.py`` publishes there what it hears over Bluetooth, and ``ble_merge.py``
reads that. Each has a connection of its own, so trouble with one never holds up another.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn
from urllib.parse import unquote, urlsplit

import aiomqtt

from .config import Settings

# The MQTT library's own lines are left out: whoever uses a connection logs its trouble once.
_wire = logging.getLogger(f"{__name__}.wire")
_wire.setLevel(logging.CRITICAL)

RETRY_S = 1.0  # then twice as long each time, up to
RETRY_MAX_S = 60.0
ANSWER_S = 10.0  # for the broker to acknowledge anything
KEEPALIVE_S = 30
LEAVE_S = 0.25


async def pause(seconds: float) -> None:
    """Every wait between two tries goes through this. Tests replace it."""
    await asyncio.sleep(seconds)


async def again(
    attempt: Callable[[], Awaitable[None]], failed: Callable[[Exception], None], first_s: float = RETRY_S
) -> NoReturn:
    """Run ``attempt`` for as long as it lasts, and then again after a growing wait. One that lasted starts it over."""
    loop = asyncio.get_running_loop()
    wait = first_s
    while True:
        begun = loop.time()
        try:
            await attempt()
        except Exception as e:
            failed(e)
        if loop.time() - begun > RETRY_MAX_S:
            wait = first_s
        await pause(wait)
        wait = min(2 * wait, RETRY_MAX_S)


# --- the broker -------------------------------------------------------------------------------------------


async def broker(
    settings: Settings, *, will: aiomqtt.Will | None = None, answer_s: float = ANSWER_S, queue: int = 0
) -> aiomqtt.Client:
    """A new client for one connection. The password file is read each time, so it can change.

    ``queue`` is how many messages may wait to be read before more are dropped; 0 is no limit.
    """
    url = urlsplit(settings.mqtt_url or "")
    secure = url.scheme == "mqtts"
    password = unquote(url.password) if url.password else settings.mqtt_password
    if settings.mqtt_password_file:
        password = await asyncio.to_thread(_read_password, settings.mqtt_password_file)
    return aiomqtt.Client(
        url.hostname or "",
        url.port or (8883 if secure else 1883),
        username=unquote(url.username) if url.username else settings.mqtt_username,
        password=password,
        # Its own for each connection: a broker drops the older of two clients with one name.
        identifier=f"fireboard-{secrets.token_hex(6)}",
        will=will,
        keepalive=KEEPALIVE_S,
        timeout=answer_s,
        max_queued_incoming_messages=queue,
        # The system's authorities, or those in SSL_CERT_FILE. Certificates and host names are always checked.
        tls_context=await asyncio.to_thread(ssl.create_default_context) if secure else None,
        logger=_wire,
    )


@contextlib.asynccontextmanager
async def connected(client: aiomqtt.Client) -> AsyncIterator[None]:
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


def _read_password(name: str) -> str:
    try:
        return Path(name).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as e:
        raise aiomqtt.MqttError(f"FIREBOARD_MQTT_PASSWORD_FILE could not be read: {type(e).__name__}") from None


# --- trouble ----------------------------------------------------------------------------------------------


@dataclass
class _Trouble:
    sentence: str
    since: float
    last: float


class Troubles:
    """Logs each kind of trouble when it begins, when it changes, and when it is over."""

    def __init__(self, log: logging.Logger, name: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._log = log
        self._name = name
        self._clock = clock
        self._known: dict[str, _Trouble] = {}

    def wrong(self, what: str, sentence: str) -> None:
        now = self._clock()
        known = self._known.get(what)
        if known is None or known.sentence != sentence:
            self._log.warning("%s: %s: %s", self._name, what, sentence)
        self._known[what] = _Trouble(sentence, now if known is None else known.since, now)

    def over(self, what: str) -> None:
        known = self._known.pop(what, None)
        if known is not None:
            minutes = max(0.0, self._clock() - known.since) / 60
            self._log.info("%s: %s: over after %.0f minutes", self._name, what, minutes)

    def fade(self, what: str, after_s: float) -> None:
        """For trouble that nothing says the end of: it is over when it was not seen for that long."""
        known = self._known.get(what)
        if known is not None and abs(self._clock() - known.last) >= after_s:
            self.over(what)
