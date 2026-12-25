"""A small MQTT 3.1.1 broker on loopback, for tests. Not for real use.

It speaks as much of the OASIS standard as ``ha.py`` and a test's own client need: CONNECT with a user, a password,
and a last will, PUBLISH at QoS 0 and 1, retained messages, SUBSCRIBE with wildcards, PINGREQ, and DISCONNECT. It
delivers at QoS 0. The tests in ``tests/test_ha.py`` run against mosquitto too, in CI, so nothing can come to rest on
how this one behaves.

    broker = Broker()
    await broker.start()          # broker.port
    broker.subscribed             # (client id, filter) of every SUBSCRIBE there was
    await broker.stop()           # and start() again is a restart: the port stays, and nothing is remembered

``users`` turns on the check of passwords, ``tls`` is a server's ``SSLContext``, and with ``silent`` it takes
connections and never answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field

CONNECT, CONNACK, PUBLISH, PUBACK, SUBSCRIBE, SUBACK, PINGREQ, PINGRESP, DISCONNECT = 1, 2, 3, 4, 8, 9, 12, 13, 14
NOT_AUTHORIZED = 5


def matches(pattern: str, topic: str) -> bool:
    """``+`` is one level, and ``#`` is the rest."""
    wanted, levels = pattern.split("/"), topic.split("/")
    for i, part in enumerate(wanted):
        if part == "#":
            return True
        if i >= len(levels) or part not in ("+", levels[i]):
            return False
    return len(wanted) == len(levels)


def _packet(kind: int, body: bytes, flags: int = 0) -> bytes:
    length, size = bytearray(), len(body)
    while True:
        size, low = size >> 7, size & 0x7F
        length.append(low | (0x80 if size else 0))
        if not size:
            return bytes([kind << 4 | flags]) + bytes(length) + body


class _Fields:
    """Reads a packet's body from the front."""

    def __init__(self, body: bytes) -> None:
        self.rest = body

    def take(self, count: int) -> bytes:
        if len(self.rest) < count:
            raise ValueError("a packet ended early")
        taken, self.rest = self.rest[:count], self.rest[count:]
        return taken

    def number(self) -> int:
        return int(struct.unpack("!H", self.take(2))[0])

    def data(self) -> bytes:
        return self.take(self.number())

    def text(self) -> str:
        return self.data().decode()


@dataclass(eq=False)
class _Client:
    name: str
    writer: asyncio.StreamWriter
    will: tuple[str, bytes, bool] | None = None
    filters: list[str] = field(default_factory=list)

    def send(self, topic: str, payload: bytes, retain: bool) -> None:
        name = topic.encode()
        body = struct.pack("!H", len(name)) + name + payload
        self.writer.write(_packet(PUBLISH, body, flags=int(retain)))


class Broker:
    def __init__(
        self, users: Mapping[str, str] | None = None, tls: ssl.SSLContext | None = None, silent: bool = False
    ) -> None:
        self.port = 0
        self.users = users  # None: anyone may connect
        self.silent = silent
        self.retained: dict[str, bytes] = {}
        self.subscribed: list[tuple[str, str]] = []
        self.attempts = 0
        self._tls = tls
        self._clients: list[_Client] = []
        self._open: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port, ssl=self._tls)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        """As if the machine lost its power: no last will is sent."""
        self.retained.clear()
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            for writer in tuple(self._open):
                writer.transport.abort()
            await self._server.wait_closed()
            self._server = None

    def _publish(self, topic: str, payload: bytes, retain: bool) -> None:
        if retain and payload:
            self.retained[topic] = payload
        elif retain:
            self.retained.pop(topic, None)
        for client in self._clients:
            if any(matches(pattern, topic) for pattern in client.filters):
                client.send(topic, payload, retain=False)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.attempts += 1
        self._open.add(writer)
        client: _Client | None = None
        try:
            while True:
                kind, flags, body = await _read(reader)
                if self.silent:
                    continue
                if client is None:
                    client = self._connect(_Fields(body), writer) if kind == CONNECT else None
                    if client is None:
                        break
                elif kind == DISCONNECT:
                    client.will = None
                    break
                else:
                    self._answer(client, kind, flags, _Fields(body))
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError, ValueError):
            pass
        finally:
            self._open.discard(writer)
            if client in self._clients:
                self._clients.remove(client)
                if client.will is not None:
                    self._publish(*client.will)
            with contextlib.suppress(OSError):
                writer.close()

    def _connect(self, body: _Fields, writer: asyncio.StreamWriter) -> _Client | None:
        body.data()  # the protocol's name
        body.take(1)  # its level
        flags = body.take(1)[0]
        body.take(2)  # the keepalive time, which this broker does not enforce
        client = _Client(body.text(), writer)
        if flags & 0x04:
            client.will = (body.text(), body.data(), bool(flags & 0x20))
        user = body.text() if flags & 0x80 else None
        password = body.text() if flags & 0x40 else None
        welcome = self.users is None or (user is not None and self.users.get(user) == password)
        writer.write(_packet(CONNACK, bytes([0, 0 if welcome else NOT_AUTHORIZED])))
        if not welcome:
            return None
        self._clients.append(client)
        return client

    def _answer(self, client: _Client, kind: int, flags: int, body: _Fields) -> None:
        if kind == PUBLISH:
            topic = body.text()
            if flags & 0x06:
                client.writer.write(_packet(PUBACK, body.take(2)))
            self._publish(topic, body.rest, bool(flags & 0x01))
        elif kind == SUBSCRIBE:
            number, patterns = body.take(2), []
            while body.rest:
                patterns.append(body.text())
                body.take(1)  # the QoS it asks for
            client.writer.write(_packet(SUBACK, number + bytes(len(patterns))))
            client.filters += patterns
            self.subscribed += [(client.name, pattern) for pattern in patterns]
            for topic, payload in self.retained.items():
                if any(matches(pattern, topic) for pattern in patterns):
                    client.send(topic, payload, retain=True)
        elif kind == PINGREQ:
            client.writer.write(_packet(PINGRESP, b""))


async def _read(reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
    first = (await reader.readexactly(1))[0]
    length = shift = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        length |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return first >> 4, first & 0x0F, await reader.readexactly(length)
        if shift > 21:
            raise ValueError("a length of more than four bytes")
