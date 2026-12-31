"""The cloud client: exactly what can be sent, where the token goes, and what each answer becomes."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
import sqlite3
import ssl
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import httpx2
import pytest
from mcp import Client as McpClient

from fireboard_mcp import api, app, budget, parse, server
from fireboard_mcp.api import ALLOWED, Call, FireBoardClient, control_channel_body, off_body, target_body
from fireboard_mcp.budget import Blocked, Budget, OverBudget
from fireboard_mcp.config import Settings
from fireboard_mcp.errors import FireBoardError
from fireboard_mcp.store import StateUnavailable, Store, SupersededByOff

from .fake_cloud import TOKEN, UUID, FakeCloud

pytestmark = pytest.mark.anyio

SRC = Path(api.__file__).parent
START = 1_800_000_000.0
READS = ("devices", "drivelog", "sessions", "chart")
BAD_IDENTIFIERS = ("", "../sessions", "a/b", "a.json", "a?x=1", "a#b", "a%2fb", "a b", "a\n", "x" * 65, "é", None, 7)


@pytest.fixture
def cloud() -> FakeCloud:
    return FakeCloud()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture
def make(cloud: FakeCloud, path: Path):
    def build(clock=lambda: START, **settings) -> FireBoardClient:
        values = {"token": TOKEN, "allow_writes": True, "config_dir": path.parent, **settings}
        return FireBoardClient(Settings(**values), Budget(Store(path, clock)), cloud.transport)

    return build


@pytest.fixture
def client(make) -> FireBoardClient:
    return make()


def rows(path: Path) -> list[str]:
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as db:
        return [kind for (kind,) in db.execute("SELECT kind FROM calls ORDER BY id")]


def write(client: FireBoardClient):
    return lambda: client.budget.spend("write")


async def every_read(client: FireBoardClient) -> None:
    await client.devices("read")
    await client.drivelog(UUID, "read")
    await client.sessions("read")
    await client.chart(7, "read")


# --- the allow-list -------------------------------------------------------------------------------


def test_the_exact_set_of_allowed_calls():
    assert [(c.name, c.method, c.path, c.use) for c in ALLOWED] == [
        ("login", "POST", "/api/rest-auth/login/", "login"),
        ("devices", "GET", "/api/v1/devices.json", "read"),
        ("drivelog", "GET", "/api/v1/devices/{uuid}/drivelog.json", "read"),
        ("sessions", "GET", "/api/v1/sessions.json", "read"),
        ("chart", "GET", "/api/v1/sessions/{session}/chart.json", "read"),
        ("chart with the Drive", "GET", "/api/v1/sessions/{session}/chart.json?drive=1", "read"),
        ("target", "POST", "/api/v1/devices/{uuid}/mq.json", "write"),
        ("off", "POST", "/api/v1/devices/{uuid}/mq.json", "write"),
        ("control channel", "POST", "/api/v1/devices/{uuid}/mq.json", "write"),
        ("device", "GET", "/api/v1/devices/{uuid}.json", "dump"),
        ("temps", "GET", "/api/v1/devices/{uuid}/temps.json", "dump"),
        ("session", "GET", "/api/v1/sessions/{session}.json", "read"),
    ]


async def test_every_method_sends_its_own_call_and_nothing_else(client, cloud, path):
    cloud.answers["/api/rest-auth/login/"] = httpx2.Response(200, json={"key": "marker-new-token"})
    # Every public coroutine of the client is here, so a new one fails this test until it is added.
    calls = {
        "login": lambda: client.login("user@example.com", "marker-password"),
        "devices": lambda: client.devices("read"),
        "drivelog": lambda: client.drivelog(UUID, "read"),
        "sessions": lambda: client.sessions("read"),
        "chart": lambda: client.chart(7, "read"),
        "session": lambda: client.session(7, "read"),
        "set_target": lambda: client.set_target(UUID, 225, spend=write(client)),
        "turn_off": lambda: client.turn_off(UUID),
        "set_control_channel": lambda: client.set_control_channel(UUID, 2, spend=write(client)),
        "dump_device": lambda: client.dump_device(UUID),
        "dump_temps": lambda: client.dump_temps(UUID),
        "dump_session": lambda: client.dump_session(7),
    }
    public = {n for n, f in vars(FireBoardClient).items() if not n.startswith("_") and inspect.iscoroutinefunction(f)}
    assert set(calls) == public
    for call in calls.values():
        await call()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM calls")
    await client.chart(7, "read", drive=True)

    device = f"/api/v1/devices/{UUID}"
    control = {"topic": "device", "payload": {"request_type": "control"}}
    assert list(zip(cloud.sent, cloud.bodies, strict=True)) == [
        (("POST", "/api/rest-auth/login/"), {"username": "user@example.com", "password": "marker-password"}),
        (("GET", "/api/v1/devices.json"), None),
        (("GET", f"{device}/drivelog.json"), None),
        (("GET", "/api/v1/sessions.json"), None),
        (("GET", "/api/v1/sessions/7/chart.json"), None),
        (("GET", "/api/v1/sessions/7.json"), None),
        (
            ("POST", f"{device}/mq.json"),
            {**control, "payload": {"request_type": "control", "t": "fan", "setpoint": "225"}},
        ),
        (
            ("POST", f"{device}/mq.json"),
            {**control, "payload": {"request_type": "control", "t": "fan", "setpoint": "0"}},
        ),
        (("POST", f"{device}/mq.json"), {**control, "payload": {"request_type": "control", "cc": "2"}}),
        (("GET", f"{device}.json"), None),
        (("GET", f"{device}/temps.json"), None),
        (("GET", "/api/v1/sessions/7.json"), None),
        (("GET", "/api/v1/sessions/7/chart.json?drive=1"), None),
    ]


async def test_a_call_that_is_not_on_the_list_is_not_sent(client, cloud, path):
    other = Call("reset", "POST", "/api/v1/devices/{uuid}/reset.json", "write")
    with pytest.raises(ValueError, match="allow-list"):
        await client._send(other, other.path, write(client), None, False)
    assert cloud.sent == [] and rows(path) == []


def imported(tree: ast.AST) -> set[str]:
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    return names | {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and not n.level}


def test_no_other_module_imports_an_http_client():
    clients = {"httpx", "httpx2", "httpcore2", "requests", "aiohttp", "http.client", "urllib.request", "socket"}
    users = {p.name for p in SRC.rglob("*.py") if imported(ast.parse(p.read_text(encoding="utf-8"))) & clients}
    assert users == {"api.py"}


# --- the three bodies -----------------------------------------------------------------------------


def test_no_body_can_set_a_fan_speed():
    bodies = [off_body(), *(target_body(n) for n in range(180, 351)), *(control_channel_body(n) for n in range(1, 100))]
    assert {frozenset(b) for b in bodies} == {frozenset({"topic", "payload"})}
    assert {frozenset(b["payload"]) for b in bodies} == {
        frozenset({"request_type", "t", "setpoint"}),
        frozenset({"request_type", "cc"}),
    }
    # The key of the fixed-speed body is nowhere in the module, so nothing there can build it.
    constants = {n.value for n in ast.walk(ast.parse((SRC / "api.py").read_text())) if isinstance(n, ast.Constant)}
    assert "p" not in constants and "setpoint" in constants


@pytest.mark.parametrize("setpoint", [0, 1, 179, 351, -225, 225.0, "225", True, None, float("nan")])
def test_a_target_outside_the_drives_range_has_no_body(setpoint):
    with pytest.raises(ValueError):
        target_body(setpoint)


@pytest.mark.parametrize("channel", [0, 100, -1, 1.0, "1", True, None])
def test_a_channel_that_cannot_exist_has_no_body(channel):
    with pytest.raises(ValueError):
        control_channel_body(channel)


# --- arguments ------------------------------------------------------------------------------------


@pytest.mark.parametrize("uuid", BAD_IDENTIFIERS)
async def test_an_identifier_that_is_not_well_formed_never_reaches_a_url(client, cloud, path, uuid):
    for call in (
        lambda: client.drivelog(uuid, "read"),
        lambda: client.dump_device(uuid),
        lambda: client.dump_temps(uuid),
        lambda: client.set_target(uuid, 225, spend=write(client)),
        lambda: client.set_control_channel(uuid, 1, spend=write(client)),
        lambda: client.turn_off(uuid),
    ):
        with pytest.raises(ValueError):
            await call()
    assert cloud.sent == [] and rows(path) == []


@pytest.mark.parametrize("session", ["7", -1, 2**63, True, 7.0, None, "../devices"])
async def test_a_session_id_is_a_whole_number(client, cloud, path, session):
    for call in (lambda: client.chart(session, "read"), lambda: client.dump_session(session)):
        with pytest.raises(ValueError):
            await call()
    assert cloud.sent == [] and rows(path) == []


def test_a_device_the_parser_keeps_can_be_turned_off():
    assert api._IDENTIFIER.pattern == parse._USABLE_UUID.pattern


# --- where the token goes ---------------------------------------------------------------------------


async def test_the_token_goes_to_fireboard_and_not_with_a_login(client, cloud):
    cloud.answers["/api/rest-auth/login/"] = httpx2.Response(200, json={"key": "marker-new-token"})
    await client.login("user@example.com", "marker-password")
    await client.devices("read")
    login, devices = cloud.requests
    assert "authorization" not in login.headers
    assert devices.headers["authorization"] == f"Token {TOKEN}"
    assert {(r.url.scheme, r.url.host, r.url.port) for r in cloud.requests} == {("https", "fireboard.io", None)}
    assert all(r.headers["user-agent"].startswith("mcp-server-fireboard/") for r in cloud.requests)


async def test_the_simulators_loopback_address_works(make, cloud):
    await make(api_url="http://127.0.0.1:8999").devices("read")
    assert str(cloud.requests[0].url) == "http://127.0.0.1:8999/api/v1/devices.json"


@pytest.mark.parametrize("url", [None, "https://fireboard.io.example.com", "http://fireboard.io", "http://192.0.2.5"])
async def test_no_other_address_gets_a_call(make, cloud, path, url):
    client = make(api_url=url)
    for call in (
        lambda: client.devices("read"),
        lambda: client.login("user@example.com", "marker-password"),
        lambda: client.turn_off(UUID),
    ):
        with pytest.raises(FireBoardError) as refused:
            await call()
        assert refused.value.code == "not_configured"
    assert cloud.sent == [] and rows(path) == []


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_a_redirect_is_not_followed(client, cloud, status):
    cloud.answers[""] = httpx2.Response(status, headers={"location": "https://other.example.com/"})
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == "bad_response"
    assert (await client.set_target(UUID, 225, spend=write(client))).result == "unknown"
    assert [r.url.host for r in cloud.requests] == ["fireboard.io", "fireboard.io"]


async def test_no_token_means_no_call(make, cloud, path):
    client = make(token=None)
    for call in (lambda: client.devices("read"), lambda: client.turn_off(UUID)):
        with pytest.raises(FireBoardError) as refused:
            await call()
        assert refused.value.code == "not_configured" and "login" in str(refused.value)
    assert cloud.sent == [] and rows(path) == []


def test_certificates_are_always_checked(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent")  # ignored, or this would fail
    context = api.open_transport()._pool._ssl_context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


class Loopback:
    """A real server on this machine, for the real transport."""

    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.received: list[bytes] = []

    async def __aenter__(self) -> str:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *_: object) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = next((int(h.split(b":")[1]) for h in head.lower().split(b"\r\n") if h.startswith(b"content-len")), 0)
        self.received.append(head + await reader.readexactly(length))
        writer.write(self.answer)
        await writer.drain()
        writer.close()


async def test_the_real_transport_ignores_a_proxy_in_the_environment(path, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    loopback = Loopback(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]")
    async with loopback as url:
        client = FireBoardClient(Settings(token=TOKEN, api_url=url), Budget(Store(path)))
        assert await client.devices("read") == []
    assert loopback.received[0].startswith(b"GET /api/v1/devices.json HTTP/1.1\r\n")


async def test_the_real_transport_tells_never_sent_from_maybe_sent(path):
    loopback = Loopback(b"")  # it takes the request and hangs up
    async with loopback as url:
        client = FireBoardClient(Settings(token=TOKEN, api_url=url, allow_writes=True), Budget(Store(path)))
        assert (await client.turn_off(UUID)).result == "unknown"
        assert rows(path) == ["off"] and len(loopback.received) == 1
    assert (await client.turn_off(UUID)).result == "not_sent"  # nothing listens now
    assert rows(path) == ["off"]


# --- the budget -------------------------------------------------------------------------------------


async def test_the_ledger_row_is_written_before_the_request(client, cloud, path):
    seen: list[list[str]] = []

    def answer(_: httpx2.Request) -> httpx2.Response:
        seen.append(rows(path))
        return httpx2.Response(200, json={"key": "marker-new-token"})

    cloud.answers[""] = answer
    await client.login("user@example.com", "marker-password")
    await client.devices("poll")
    await client.set_target(UUID, 225, spend=write(client))
    await client.turn_off(UUID)
    assert seen == [["read"], ["read", "poll"], ["read", "poll", "write"], ["read", "poll", "write", "off"]]


async def test_a_full_budget_sends_nothing(client, cloud):
    for _ in range(10):
        await client.budget.spend("read")
    with pytest.raises(OverBudget):
        await client.devices("read")
    with pytest.raises(OverBudget):
        await client.login("user@example.com", "marker-password")
    assert cloud.sent == []


@pytest.mark.parametrize("error", [httpx2.ConnectError("x"), httpx2.ConnectTimeout("x"), httpx2.PoolTimeout("x")])
async def test_a_connection_that_never_opened_is_given_back(client, cloud, path, error):
    cloud.answers[""] = error
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == "unreachable"
    assert (await client.set_target(UUID, 225, spend=write(client))).result == "not_sent"
    assert rows(path) == [] and len(cloud.sent) == 2


LOST = [
    httpx2.ReadTimeout("x"),
    httpx2.WriteTimeout("x"),
    httpx2.ReadError("x"),
    httpx2.WriteError("x"),
    httpx2.RemoteProtocolError("x"),
    OSError("x"),
    RuntimeError("x"),
]


@pytest.mark.parametrize("error", LOST, ids=lambda e: type(e).__name__)
async def test_anything_later_stays_counted_and_may_have_been_applied(client, cloud, path, error):
    cloud.answers[""] = error
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == "unreachable"
    outcome = await client.set_target(UUID, 225, spend=write(client))
    assert (outcome.result, outcome.http_status) == ("unknown", None)
    assert rows(path) == ["read", "write"] and len(cloud.sent) == 2


async def test_an_answer_that_never_ends_is_given_up_on(client, cloud, monkeypatch):
    monkeypatch.setattr(api, "WRITE_DEADLINE_S", 0.01)

    async def never(_: httpx2.Request) -> httpx2.Response:
        await asyncio.Event().wait()
        raise AssertionError

    cloud.answers[""] = never
    assert (await client.turn_off(UUID)).result == "unknown"


@pytest.mark.parametrize(
    ("header", "wait"),
    [
        (None, 300),
        ("600", 600),
        ("5", 300),
        (format_datetime(datetime.fromtimestamp(START + 900, UTC), usegmt=True), 900),
        ("soon", 300),
        ("-1", 300),
        ("nan", 300),
        ("9" * 400, 1800),
    ],
)
async def test_a_429_starts_the_block(client, cloud, header, wait):
    cloud.answers[""] = httpx2.Response(429, headers={} if header is None else {"retry-after": header})
    with pytest.raises(Blocked) as refused:
        await client.devices("read")
    assert refused.value.code == "rate_limited"
    assert refused.value.until.timestamp() == START + wait
    with pytest.raises(Blocked):
        await client.sessions("poll")
    assert len(cloud.sent) == 1


async def test_an_accepted_off_ends_a_block(client, cloud):
    await client.budget.block(None)
    assert (await client.turn_off(UUID)).result == "accepted"
    assert (await client.budget.state()).blocked_until is None


async def test_a_broken_ledger_stops_everything_but_off(client, cloud, path):
    path.write_bytes(b"not a database, and long enough to be one" * 100)
    for call in (
        lambda: client.sessions("read"),
        lambda: client.set_target(UUID, 225, spend=write(client)),
        lambda: client.login("user@example.com", "marker-password"),
    ):
        with pytest.raises(StateUnavailable):
            await call()
    assert cloud.sent == []
    # Off finds the device and turns it off, although no list of devices can be read from the store.
    await client.devices("off")
    assert (await client.turn_off(UUID)).result == "accepted"


async def test_no_other_read_may_use_what_is_kept_for_off(client, cloud, path):
    for call in (lambda: client.sessions("off"), lambda: client.drivelog(UUID, "off"), lambda: client.chart(7, "off")):
        with pytest.raises(ValueError):
            await call()
    assert cloud.sent == [] and rows(path) == []


# --- what each answer becomes ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx2.Response(401), "auth_failed"),
        (httpx2.Response(403), "auth_failed"),
        (httpx2.Response(429), "rate_limited"),
        (httpx2.Response(500), "unreachable"),
        (httpx2.Response(503), "unreachable"),
        (httpx2.Response(404), "bad_response"),
        (httpx2.Response(200, text="<html>"), "bad_response"),
        (httpx2.Response(200, content=b"\xff\xfe"), "bad_response"),
        (httpx2.Response(200, content=b"[" * 200_000), "bad_response"),
        (httpx2.Response(200, content=b""), "bad_response"),
    ],
)
async def test_each_error_code(client, cloud, answer, code):
    cloud.answers[""] = answer
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == code and str(refused.value).startswith(f"{code}: ")
    assert "html" not in str(refused.value)


def test_too_many_levels_are_refused_before_the_parser_sees_them(monkeypatch):
    """On musl with Python 3.12 or 3.13, the parser would end the process."""

    def nested(levels: int, inside: bytes = b"1") -> bytes:
        return b'{"a":[' * (levels // 2) + inside + b"]}" * (levels // 2)

    assert api._loads(nested(api.MAX_DEPTH)) == json.loads(nested(api.MAX_DEPTH))
    # Brackets in a string are no levels, also after an escaped quote, and many short lists are no deep one.
    title = {"title": '\\" [[[[ \\\\' + "[{" * 500, "next": [[]] * 500}
    assert api._loads(json.dumps(title).encode()) == title
    assert api._loads(b"\xef\xbb\xbf[1]") == [1]

    monkeypatch.setattr(api.json, "loads", lambda _: pytest.fail("the parser ran"))
    for hostile in (nested(api.MAX_DEPTH + 2), b"[" * 200_000, nested(300, b'"]]]]"'), b'["]]", ' * 200):
        with pytest.raises(ValueError, match="too many levels"):
            api._loads(hostile)


async def test_a_large_body_is_dropped_while_it_arrives(client, cloud, monkeypatch):
    monkeypatch.setattr(api, "MAX_BODY", 1000)
    pieces = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal pieces
        while True:
            pieces += 1
            yield b"x" * 100

    cloud.answers[""] = lambda _: httpx2.Response(200, content=endless())
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == "bad_response" and "too large" in str(refused.value)
    assert pieces == 11


def test_the_limit_on_a_body_is_32_mb():
    assert api.MAX_BODY == 32 * 1024 * 1024


async def test_a_compressed_body_is_not_unpacked(client, cloud):
    async def body() -> AsyncIterator[bytes]:
        raise AssertionError("it was read")
        yield b""

    cloud.answers[""] = lambda _: httpx2.Response(200, headers={"content-encoding": "gzip"}, content=body())
    with pytest.raises(FireBoardError) as refused:
        await client.devices("read")
    assert refused.value.code == "bad_response"
    assert cloud.requests[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    ("status", "result"),
    [
        (200, "accepted"),
        (204, "accepted"),
        (302, "unknown"),
        (400, "rejected"),
        (401, "rejected"),
        (404, "rejected"),
        (429, "rate_limited"),
        (500, "unknown"),
        (504, "unknown"),
    ],
)
async def test_each_outcome_of_a_write_and_no_retry(make, cloud, path, status, result):
    cloud.answers[""] = httpx2.Response(status)
    for send in (
        lambda c: c.set_target(UUID, 225, spend=write(c)),
        lambda c: c.set_control_channel(UUID, 2, spend=write(c)),
        lambda c: c.turn_off(UUID),
    ):
        cloud.requests.clear()
        path.unlink(missing_ok=True)
        outcome = await send(make())
        assert (outcome.result, outcome.http_status) == (result, status)
        assert outcome.body == cloud.bodies[0] and len(cloud.sent) == 1


async def test_a_write_is_accepted_whatever_happens_to_its_body(client, cloud):
    async def broken() -> AsyncIterator[bytes]:
        yield b"{"
        raise httpx2.ReadError("x")

    cloud.answers[""] = lambda _: httpx2.Response(200, content=broken())
    assert (await client.set_target(UUID, 225, spend=write(client))).result == "accepted"


# --- a refused token ------------------------------------------------------------------------------------


async def test_a_401_stops_reads_until_the_token_changes(make, cloud, path):
    cloud.answers[""] = httpx2.Response(401)
    with pytest.raises(FireBoardError):
        await make().devices("poll")
    cloud.answers.clear()
    again = make()  # another process, or this one after a restart
    for call in (
        lambda: again.devices("poll"),
        lambda: again.sessions("read"),
        lambda: again.set_target(UUID, 225, spend=write(again)),
    ):
        with pytest.raises(FireBoardError) as refused:
            await call()
        assert refused.value.code == "auth_failed" and "login" in str(refused.value)
    assert len(cloud.sent) == 1 and rows(path) == ["poll"]
    assert TOKEN.encode() not in path.read_bytes()
    await make(token="marker-another-token").devices("poll")
    assert len(cloud.sent) == 2


async def test_off_is_tried_with_a_refused_token_and_can_clear_it(client, cloud):
    # ASSUMPTION F-TOKEN: normally that token never works again, but the fan is worth one try.
    cloud.answers[""] = httpx2.Response(401)
    with pytest.raises(FireBoardError):
        await client.devices("poll")
    assert (await client.turn_off(UUID)).result == "rejected"
    with pytest.raises(FireBoardError):
        await client.devices("poll")
    cloud.answers.clear()
    assert (await client.turn_off(UUID)).result == "accepted"
    await client.devices("poll")
    assert len(cloud.sent) == 4


async def test_a_403_is_not_remembered(client, cloud):
    cloud.answers[""] = httpx2.Response(403)
    with pytest.raises(FireBoardError):
        await client.devices("poll")
    cloud.answers.clear()
    await client.devices("poll")


async def test_what_the_simulator_says_about_a_token_does_not_count_for_fireboard(make, cloud):
    cloud.answers[""] = httpx2.Response(401)
    with pytest.raises(FireBoardError):
        await make(api_url="http://127.0.0.1:8999").devices("poll")
    cloud.answers.clear()
    await make().devices("poll")


async def test_a_login_that_gives_the_same_token_makes_it_good_again(client, cloud):
    cloud.answers["/api/v1/devices.json"] = httpx2.Response(401)
    with pytest.raises(FireBoardError):
        await client.devices("poll")
    cloud.answers = {"/api/rest-auth/login/": httpx2.Response(200, json={"key": TOKEN})}
    assert await client.login("user@example.com", "marker-password") == TOKEN
    await client.devices("poll")


# --- writes: check, spend, send ----------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
async def test_no_write_leaves_while_writes_are_off(make, cloud, path, dry_run):
    client = make(allow_writes=False, dry_run=dry_run)
    for call in (
        lambda: client.set_target(UUID, 225, spend=write(client)),
        lambda: client.set_control_channel(UUID, 1, spend=write(client)),
        lambda: client.turn_off(UUID),
        lambda: client._send(api.OFF, "/x", write(client), off_body(), True),
    ):
        with pytest.raises(FireBoardError) as refused:
            await call()
        assert refused.value.code == "writes_disabled"
    assert cloud.sent == [] and rows(path) == []


async def test_a_dry_run_counts_and_sends_nothing(make, cloud, path):
    client = make(dry_run=True)
    outcome = await client.set_target(UUID, 225, spend=write(client))
    assert (outcome.result, outcome.body) == ("dry_run", target_body(225))
    assert (await client.set_control_channel(UUID, 1, spend=write(client))).result == "dry_run"
    assert (await client.turn_off(UUID)).result == "dry_run"
    with pytest.raises(ValueError):
        await client._send(api.OFF, "/x", write(client), off_body(), True)
    assert cloud.sent == [] and rows(path) == []


async def test_a_reserved_call_is_spent_with_its_guard_right_before_the_write(client, cloud, path):
    store = client.budget.store
    lock = store.take_drive_lock("a1b2c3d4")
    async with client.budget.reserve("write", 3) as reservation:

        def spend():
            return reservation.spend(store.drive_guard(lock))

        assert (await client.set_control_channel(UUID, 2, spend=spend)).result == "accepted"
        await client.devices("write", spend=reservation.spend)
        store.record_off("a1b2c3d4")
        with pytest.raises(SupersededByOff):
            await client.set_target(UUID, 225, spend=spend)
    assert len(cloud.sent) == 2 and rows(path) == ["write", "write"]


@pytest.mark.parametrize("kind", ["off", "read", "poll"])
async def test_a_target_counted_as_anything_but_a_write_is_not_sent(client, cloud, path, kind):
    with pytest.raises(ValueError):
        await client.set_target(UUID, 225, spend=lambda: client.budget.spend(kind))
    assert cloud.sent == [] and rows(path) == []


async def test_a_caller_that_gives_up_while_the_call_is_counted_sends_nothing(client, cloud):
    counting = asyncio.Event()

    async def spend():
        counting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(client.set_target(UUID, 225, spend=spend))
    await counting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cloud.sent == []


# --- login ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_a_refused_login(client, cloud, status):
    cloud.answers["/api/rest-auth/login/"] = httpx2.Response(status, json={"non_field_errors": ["marker-text"]})
    with pytest.raises(FireBoardError) as refused:
        await client.login("user@example.com", "marker-password")
    assert refused.value.code == "auth_failed" and "marker" not in str(refused.value)
    await client.devices("read")  # it says nothing about the token in use


@pytest.mark.parametrize("answer", [{}, [], {"key": ""}, {"key": None}, {"key": "a b"}, {"key": "a\nb"}, {"key": 7}])
async def test_a_login_answer_with_no_usable_token(client, cloud, answer):
    cloud.answers["/api/rest-auth/login/"] = httpx2.Response(200, json=answer)
    with pytest.raises(FireBoardError) as refused:
        await client.login("user@example.com", "marker-password")
    assert refused.value.code == "bad_response"


# --- logs, and starting up ---------------------------------------------------------------------------------------


async def test_no_log_line_holds_a_secret(cloud, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(api, "open_transport", cloud.transport)
    caplog.set_level(logging.DEBUG)
    client = api.connect(Settings(token=TOKEN, config_dir=tmp_path, allow_writes=True))
    cloud.answers["/api/rest-auth/login/"] = httpx2.Response(200, json={"key": "marker-new-token"})
    await client.login("marker@example.com", "marker-password")
    await every_read(client)
    await client.turn_off(UUID)
    cloud.answers[""] = httpx2.ReadError(f"marker {UUID}")
    assert (await client.turn_off(UUID)).result == "unknown"
    assert "drivelog" in caplog.text and "ReadError" in caplog.text
    assert "marker" not in caplog.text and UUID not in caplog.text


async def test_connect_sets_up_the_shared_budget_and_sends_nothing(cloud, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "open_transport", cloud.transport)
    client = api.connect(Settings(token=TOKEN, config_dir=tmp_path / "new", call_budget=12))
    assert not (tmp_path / "new").exists() and cloud.sent == []
    await client.devices("read")
    state = await budget.state()
    assert (state.used, state.ceilings["write"].total) == (1, 12)
    assert (tmp_path / "new" / "state.db").exists()


async def test_the_running_server_has_a_source_and_calls_nothing(cloud, config_dir, monkeypatch):
    monkeypatch.setattr(api, "open_transport", cloud.transport)
    monkeypatch.setenv("FIREBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("FIREBOARD_CALL_BUDGET", "13")
    async with McpClient(server.mcp):
        source = app.get_source()
        assert source.client.settings is app.get_settings()
        assert (await budget.state()).ceilings["write"].total == 13
        assert cloud.sent == []
    with pytest.raises(AssertionError):
        app.get_source()
