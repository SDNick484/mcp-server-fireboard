"""The only module that opens a connection to FireBoard, and only for the calls in ``ALLOWED``.

``connect(settings)`` is the one call that a command or the server makes first: it sets up the shared budget and
returns the ``FireBoardClient``. Creating a client sends nothing and touches no file.

Every request goes through ``FireBoardClient._send``, in this order: check, spend, send, report. The checks need no
new data: a usable address, a token that FireBoard has not refused before, writes switched on, and well-formed
arguments. Then the call is counted, then it is sent once, and then the budget is told how it went. Nothing is ever
retried here.

A read returns decoded JSON or raises a ``FireBoardError``. A write returns a ``WriteOutcome``, and raises only when
it was refused before it was sent: ``writes_disabled``, ``not_configured``, ``auth_failed``, or whatever ``spend``
raised.

Where the token goes: to https://fireboard.io, or to the loopback address the simulator listens on. Redirects are
not followed. Proxies, and certificate files named in the environment, are not used, so no variable can send the
token somewhere else. Each request has its own connection, so a write never goes out on one the server has already
closed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx2

from . import __version__, budget
from .budget import BLOCK_S, Blocked, Budget, CallClass, Spent
from .config import DEFAULT_API_URL, MAX_CHANNEL, TOP_SETPOINT_F, Settings, is_loopback_url, is_token
from .errors import FireBoardError
from .redaction import hide_token
from .store import FILE_NAME, StateUnavailable, Store, utc

log = logging.getLogger(__name__)

USER_AGENT = f"mcp-server-fireboard/{__version__}"
TIMEOUT_S = 15.0  # to connect, to send, and for each part of the answer
READ_DEADLINE_S = 60.0  # a whole read, so that an answer in small pieces cannot go on forever
WRITE_DEADLINE_S = 30.0  # a whole write
MAX_BODY = 32 * 1024 * 1024
MAX_DEPTH = 100  # lists and objects inside each other; FireBoard's answers have fewer than 10
LOWEST_SETPOINT_F = 180  # documented as the Drive's lowest setpoint; 0 turns the fan off
_NOTE_S = 5.0  # how long a note in the store may hold up an answer
_ID_MAX = 2**63 - 1
_REFUSED_TOKEN = "auth.refused"  # meta: the fingerprint of the token that got a 401

Spend = Callable[[], Awaitable[Spent]]  # counts one call; raises when it may not be sent


@dataclass(frozen=True)
class Call:
    name: str
    method: Literal["GET", "POST"]
    path: str
    use: Literal["login", "read", "write", "dump"]  # dump: only ``doctor --dump``


# The complete list of what can be sent, one call per line. tests/test_api.py pins it.
LOGIN = Call("login", "POST", "/api/rest-auth/login/", "login")
DEVICES = Call("devices", "GET", "/api/v1/devices.json", "read")
DRIVELOG = Call("drivelog", "GET", "/api/v1/devices/{uuid}/drivelog.json", "read")
SESSIONS = Call("sessions", "GET", "/api/v1/sessions.json", "read")
CHART = Call("chart", "GET", "/api/v1/sessions/{session}/chart.json", "read")
CHART_DRIVE = Call("chart with the Drive", "GET", "/api/v1/sessions/{session}/chart.json?drive=1", "read")
TARGET = Call("target", "POST", "/api/v1/devices/{uuid}/mq.json", "write")
OFF = Call("off", "POST", "/api/v1/devices/{uuid}/mq.json", "write")
CONTROL_CHANNEL = Call("control channel", "POST", "/api/v1/devices/{uuid}/mq.json", "write")
DEVICE = Call("device", "GET", "/api/v1/devices/{uuid}.json", "dump")
TEMPS = Call("temps", "GET", "/api/v1/devices/{uuid}/temps.json", "dump")
SESSION = Call("session", "GET", "/api/v1/sessions/{session}.json", "read")  # for its notes

ALLOWED: tuple[Call, ...] = (
    LOGIN,
    DEVICES,
    DRIVELOG,
    SESSIONS,
    CHART,
    CHART_DRIVE,
    TARGET,
    OFF,
    CONTROL_CHANNEL,
    DEVICE,
    TEMPS,
    SESSION,
)


# --- the three write bodies -------------------------------------------------------------------
Body = dict[str, Any]


def _control(fields: dict[str, str]) -> Body:
    return {"topic": "device", "payload": {"request_type": "control", **fields}}


def target_body(setpoint: int) -> Body:
    """The pit target, a whole number in the device's own unit, which v1 requires to be Fahrenheit."""
    if type(setpoint) is not int or not LOWEST_SETPOINT_F <= setpoint <= TOP_SETPOINT_F:
        raise ValueError(f"a target is a whole number from {LOWEST_SETPOINT_F} to {TOP_SETPOINT_F}")
    return _control({"t": "fan", "setpoint": str(setpoint)})


def off_body() -> Body:
    return _control({"t": "fan", "setpoint": "0"})


def control_channel_body(channel: int) -> Body:
    if type(channel) is not int or not 1 <= channel <= MAX_CHANNEL:
        raise ValueError(f"a channel is a whole number from 1 to {MAX_CHANNEL}")
    return _control({"cc": str(channel)})


@dataclass(frozen=True)
class WriteOutcome:
    """What became of one write.

    accepted      a 2xx: FireBoard took it, which does not mean the device applied it
    rejected      a 4xx: not applied
    rate_limited  a 429: not applied, and the block has begun
    not_sent      the connection never opened, so FireBoard saw nothing, and the call was given back
    unknown       a timeout, a dropped connection, a 5xx, or an odd answer: it may have been applied
    dry_run       FIREBOARD_DRY_RUN: nothing was counted or sent
    """

    result: Literal["accepted", "rejected", "rate_limited", "not_sent", "unknown", "dry_run"]
    body: Mapping[str, Any]
    http_status: int | None = None  # None when no answer came


# --- arguments that go into a path --------------------------------------------------------------
# The same rule as the parser's: no character that means anything in a URL.
_IDENTIFIER = re.compile(r"[A-Za-z0-9-]{1,64}")


def _uuid(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("not a device identifier")
    return value


def _session(value: int) -> int:
    if type(value) is not int or not 0 <= value <= _ID_MAX:
        raise ValueError("not a session id")
    return value


# --- one request --------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Answer:
    status: int
    retry_after: str | None
    body: bytes

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class _NeverLeft(Exception):
    """No connection was opened."""


class _Lost(Exception):
    """Something went wrong after the request may have left."""


class _Unreadable(Exception):
    """The body is over the limit, or compressed although we asked for plain."""


def open_transport() -> httpx2.AsyncBaseTransport:
    """The real network. Tests replace this function."""
    return httpx2.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)


async def _read_body(response: httpx2.Response) -> bytes:
    # A small compressed piece can unpack to a very large one, so only plain bodies are read.
    if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
        raise _Unreadable("it is compressed")
    body = bytearray()
    async for piece in response.aiter_bytes():
        if len(body) + len(piece) > MAX_BODY:
            raise _Unreadable("it is too large")
        body += piece
    return bytes(body)


async def _exchange(
    transport: httpx2.AsyncBaseTransport, call: Call, url: str, headers: dict[str, str], body: Body | None
) -> _Answer:
    """Send one request, once. A write's answer is its status, so its body is not waited for."""
    answer: _Answer | None = None
    try:
        async with (
            asyncio.timeout(WRITE_DEADLINE_S if call.use == "write" else READ_DEADLINE_S),
            httpx2.AsyncClient(transport=transport, timeout=TIMEOUT_S, follow_redirects=False, trust_env=False) as http,
            http.stream(call.method, url, headers=headers, json=body) as response,
        ):
            wanted = call.use != "write" and response.is_success
            answer = _Answer(
                response.status_code,
                response.headers.get("retry-after"),
                await _read_body(response) if wanted else b"",
            )
    except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout) as e:
        log.warning("fireboard: %s: no connection: %s", call.name, type(e).__name__)
        raise _NeverLeft from None
    except _Unreadable:
        raise
    except Exception as e:  # whatever it was, the request may have left
        if answer is None:
            log.warning("fireboard: %s: no answer: %s", call.name, type(e).__name__)
            raise _Lost from None
        # Only closing the connection failed: the answer is complete.
    assert answer is not None
    return answer


def _retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds, from a number or an HTTP date. None for anything else."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value[:9])
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


# --- reading an answer --------------------------------------------------------------------------

# A whole string, closed or not, or one bracket. It never goes back, so a hostile body takes no longer than another.
_NESTING = re.compile(r'"(?:[^"\\]+|\\.)*+"?|[\[\]{}]', re.DOTALL)


def _loads(body: bytes) -> Any:
    """``json.loads``, but too many levels are a ``ValueError``, and are found before it runs.

    It calls itself for each level. On musl a thread's stack is small, and Python 3.12 and 3.13 end the whole process
    there instead of raising ``RecursionError``.
    """
    text = body.decode("utf-8-sig")
    depth = 0
    for found in _NESTING.finditer(text):
        if found[0] in ("[", "{"):
            depth += 1
            if depth > MAX_DEPTH:
                raise ValueError("too many levels")
        elif found[0] in ("]", "}"):
            depth -= 1
    return json.loads(text)


# --- the client ---------------------------------------------------------------------------------


class FireBoardClient:
    def __init__(
        self, settings: Settings, budget: Budget, transport: Callable[[], httpx2.AsyncBaseTransport] | None = None
    ) -> None:
        self.settings = settings
        self.budget = budget
        self._transport = transport

    def now(self) -> datetime:
        return utc(self.budget.store.clock())

    # --- reads. ``spend`` replaces ``kind`` in counting the call, for one that was reserved. ------

    async def devices(self, kind: CallClass, *, spend: Spend | None = None) -> Any:
        """``devices.json``. The only read that may be made as ``off``: to find the device when no list is stored."""
        return await self._read(DEVICES, kind, spend)

    async def drivelog(self, uuid: str, kind: CallClass, *, spend: Spend | None = None) -> Any:
        return await self._read(DRIVELOG, kind, spend, uuid=_uuid(uuid))

    async def sessions(self, kind: CallClass, *, spend: Spend | None = None) -> Any:
        return await self._read(SESSIONS, kind, spend)

    async def chart(self, session_id: int, kind: CallClass, *, drive: bool = False, spend: Spend | None = None) -> Any:
        """``drive`` adds the Drive's output."""
        return await self._read(CHART_DRIVE if drive else CHART, kind, spend, session=_session(session_id))

    async def session(self, session_id: int, kind: CallClass, *, spend: Spend | None = None) -> Any:
        """One session's detail, which holds its notes."""
        return await self._read(SESSION, kind, spend, session=_session(session_id))

    # The rest of the documented GETs, for ``doctor --dump`` and nothing else.

    async def dump_device(self, uuid: str) -> Any:
        return await self._read(DEVICE, "read", uuid=_uuid(uuid))

    async def dump_temps(self, uuid: str) -> Any:
        return await self._read(TEMPS, "read", uuid=_uuid(uuid))

    async def dump_session(self, session_id: int) -> Any:
        return await self._read(SESSION, "read", session=_session(session_id))

    # --- the three writes --------------------------------------------------------------------------

    def check_ready(self) -> None:
        """What every write needs, checked with no call and no look at the store: writes on, an address, a token."""
        self._check_writes()
        self._address()
        self._token()

    # ``spend`` counts the call, after every check here and right before it is sent. For a target change it is
    # ``lambda: reservation.spend(guard)``; what the guard raises comes out here, and nothing was sent.

    async def set_target(self, uuid: str, setpoint: int, *, spend: Spend) -> WriteOutcome:
        return await self._write(TARGET, uuid, target_body(setpoint), spend)

    async def set_control_channel(self, uuid: str, channel: int, *, spend: Spend) -> WriteOutcome:
        return await self._write(CONTROL_CHANNEL, uuid, control_channel_body(channel), spend)

    async def turn_off(self, uuid: str, *, spend: Spend | None = None) -> WriteOutcome:
        """Also tried with a token that FireBoard has refused before."""
        return await self._write(OFF, uuid, off_body(), spend or (lambda: self.budget.spend("off")))

    # --- login ---------------------------------------------------------------------------------------

    async def login(self, email: str, password: str) -> str:
        """Exchange the password for a token. Neither is kept or logged here."""
        answer = await self._ask(
            LOGIN, lambda: self.budget.spend("read"), body={"username": email, "password": password}
        )
        if answer.status in (400, 401, 403):
            raise FireBoardError("auth_failed", "FireBoard did not accept that email and password.")
        found = await self._decode(answer)
        token = found.get("key") if isinstance(found, dict) else None
        if not isinstance(token, str) or not is_token(token):
            raise FireBoardError("bad_response", "FireBoard's answer to the login held no token.")
        hide_token(token)
        # FireBoard may give the same token again, and it has just said that it is good.
        await self._note_token(token, refused=False)
        return token

    # --- how each kind of call reads its answer -------------------------------------------------------

    async def _read(
        self,
        call: Call,
        kind: CallClass,
        spend: Spend | None = None,
        *,
        uuid: str = "",
        session: int = 0,
    ) -> Any:
        if kind == "off" and call is not DEVICES:
            raise ValueError("off is for turning the fan off")
        path = call.path.format(uuid=uuid, session=session)
        answer = await self._ask(
            call, spend or (lambda: self.budget.spend(kind)), path=path, even_if_refused=kind == "off"
        )
        if answer.status in (401, 403):
            raise FireBoardError("auth_failed", _AUTH_FAILED)
        return await self._decode(answer)

    async def _ask(
        self,
        call: Call,
        spend: Spend,
        *,
        path: str | None = None,
        body: Body | None = None,
        even_if_refused: bool = False,
    ) -> _Answer:
        """A login or a read: what kept it from an answer becomes a ``FireBoardError``."""
        try:
            answer = await self._send(call, path or call.path, spend, body, even_if_refused)
        except _NeverLeft:
            raise FireBoardError("unreachable", "FireBoard could not be reached; nothing was sent.") from None
        except _Lost:
            raise FireBoardError("unreachable", "FireBoard did not answer in time, or the connection broke.") from None
        except _Unreadable as e:
            raise FireBoardError("bad_response", f"FireBoard's answer was not read: {e}.") from None
        if answer.status == 429:
            raise await self._blocked()
        if answer.status >= 500:
            raise FireBoardError("unreachable", f"FireBoard is having trouble: it answered {answer.status}.")
        return answer

    async def _decode(self, answer: _Answer) -> Any:
        if not answer.ok:
            raise FireBoardError("bad_response", f"FireBoard answered {answer.status}, which was not expected.")
        try:
            return await asyncio.to_thread(_loads, answer.body)
        except (ValueError, RecursionError):
            raise FireBoardError("bad_response", "FireBoard's answer was not JSON.") from None

    async def _write(self, call: Call, uuid: str, body: Body, spend: Spend) -> WriteOutcome:
        path = call.path.format(uuid=_uuid(uuid))
        off = call is OFF

        async def checked() -> Spent:
            spent = await spend()
            if not off and spent.kind != "write":  # what is kept free for off is for off
                await spent.refund()
                raise ValueError(f"{call.name} must be counted as a write")
            return spent

        self._check_writes()
        if self.settings.dry_run:
            return WriteOutcome("dry_run", body)
        try:
            answer = await self._send(call, path, checked, body, even_if_refused=off)
        except _NeverLeft:
            return WriteOutcome("not_sent", body)
        except _Lost:
            return WriteOutcome("unknown", body)
        result: Literal["accepted", "rejected", "rate_limited", "unknown"] = "unknown"
        if answer.ok:
            result = "accepted"
        elif answer.status == 429:
            result = "rate_limited"
        elif 400 <= answer.status < 500:
            result = "rejected"
        return WriteOutcome(result, body, answer.status)

    # --- the one way out -------------------------------------------------------------------------------

    async def _send(self, call: Call, path: str, spend: Spend, body: Body | None, even_if_refused: bool) -> _Answer:
        """Check, spend, send, and report."""
        if call not in ALLOWED:
            raise ValueError("this call is not on the allow-list")
        if call.use == "write":  # _write checked too; nothing may get past this one
            self._check_writes()
            if self.settings.dry_run:
                raise ValueError("a dry run sends nothing")
        url = self._address() + path
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "identity"}
        token = None
        if call is not LOGIN:
            token = self._token()
            if not even_if_refused and await self._refused_before(token):
                raise FireBoardError("auth_failed", _AUTH_FAILED)
            headers["Authorization"] = f"Token {token}"
        transport = (self._transport or open_transport)()

        spent = await spend()
        try:
            answer = await _exchange(transport, call, url, headers, body)
        except _NeverLeft:
            await spent.refund()
            raise
        log.debug("fireboard: %s: %s", call.name, answer.status)
        if answer.status == 429:
            await spent.rate_limited(_retry_after(answer.retry_after, self.now()))
        elif answer.ok:
            await spent.accepted()
        # ASSUMPTION F-TOKEN: a token lasts until it is revoked, so one that got a 401 will not work again.
        if token is not None and answer.status == 401:
            await self._note_token(token, refused=True)
        elif token is not None and answer.ok and even_if_refused:
            await self._note_token(token, refused=False)
        return answer

    # --- the checks ---------------------------------------------------------------------------------------

    def _check_writes(self) -> None:
        if self.settings.allow_writes is not True:
            raise FireBoardError(
                "writes_disabled", "commands to the Drive are off; FIREBOARD_ALLOW_WRITES=1 allows them."
            )

    def _address(self) -> str:
        url = self.settings.api_url
        if url is None or (url != DEFAULT_API_URL and not is_loopback_url(url)):
            raise FireBoardError(
                "not_configured", "FIREBOARD_API_URL is not usable, so no call is made; unset it to use FireBoard."
            )
        return url.rstrip("/")

    def _token(self) -> str:
        if self.settings.token is None:
            raise FireBoardError(
                "not_configured", "there is no FireBoard token; run mcp-server-fireboard login, or set FIREBOARD_TOKEN."
            )
        return self.settings.token

    def _fingerprint(self, token: str) -> str:
        # With the address, so that what the simulator says about a token does not count for FireBoard.
        return hashlib.sha256(f"{self.settings.api_url}\n{token}".encode()).hexdigest()

    async def _refused_before(self, token: str) -> bool:
        stored = await asyncio.to_thread(self.budget.store.get_meta, _REFUSED_TOKEN)
        return stored == self._fingerprint(token)

    async def _note_token(self, token: str, *, refused: bool) -> None:
        """Remember a 401 against this token, or forget it. The answer matters more than the note."""
        store, mark = self.budget.store, self._fingerprint(token)

        def note() -> None:
            if refused:
                store.set_meta(_REFUSED_TOKEN, mark)
            elif store.get_meta(_REFUSED_TOKEN) == mark:
                store.set_meta(_REFUSED_TOKEN, None)

        try:
            async with asyncio.timeout(_NOTE_S):
                await asyncio.to_thread(note)
        except (StateUnavailable, TimeoutError):
            log.warning("fireboard: whether the token works could not be recorded")

    async def _blocked(self) -> Blocked:
        try:
            until = (await self.budget.state()).blocked_until
        except StateUnavailable:
            until = None
        return Blocked(until or self.now() + timedelta(seconds=BLOCK_S))


_AUTH_FAILED = "FireBoard refused the token; run mcp-server-fireboard login, or change FIREBOARD_TOKEN, and restart."


def connect(settings: Settings, *, store: Store | None = None) -> FireBoardClient:
    """Set up this process's budget and return the client. Every command does this once, and so does the server."""
    # httpx2 logs each URL, which holds a UUID, and httpcore2 logs headers when debugging.
    for name in ("httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    store = store or Store(settings.config_dir / FILE_NAME)
    return FireBoardClient(settings, budget.configure(store, settings.call_budget))
