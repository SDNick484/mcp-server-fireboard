"""What test_drive.py and test_drive_off.py share: a started server on the simulator, with virtual waits.

``On.elsewhere_off`` is an off that another process asks for: it goes into the state file and to the simulator, and
nothing in this process knows of it but the state file.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import cache, partial
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx2
import pytest

from fireboard_mcp import api, app, drive, reads, server
from fireboard_mcp.models import Device
from fireboard_mcp.sim import Simulator
from fireboard_mcp.store import Store

from . import simulated

KETTLE = {"kettle": {"type": "kettle", "channel": 1}}
KAMADO = {"egg": {"type": "kamado", "channel": 1}}
MQ = "mq.json"
DRIVELOG = "drivelog.json"
Hook = Callable[[str], Awaitable[None]]


class Gate(httpx2.AsyncBaseTransport):
    """The simulator's transport, which stops at each request before it arrives and after it was answered."""

    def __init__(self, on: On) -> None:
        self.on = on
        self.inner = simulated.transport(on.sim)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        self.on.sending += name == MQ
        await self.on.hook(f"before {name}")
        response = await self.inner.handle_async_request(request)
        await self.on.hook(f"after {name}")
        return response


async def nothing(_: str) -> None:
    return None


def careful(result: Any) -> Any:
    """What holds for every result of either tool."""
    text = json.dumps(result)
    assert not any(secret in text for secret in ("00000000-0000", "simulated-token", "MARKER")), text
    assert "fire is out" not in text and "safe" not in text, text
    assert result["notice"] == drive.NOTICE and result["message"].endswith(".")
    assert (result["code"] is not None) or result["outcome"] != "refused"
    return result


@dataclass
class On:
    """A running server, its simulator, and what the tests watch and set."""

    sim: Simulator
    waits: list[float] = field(default_factory=list)
    said: list[str] = field(default_factory=list)  # progress messages
    sending: int = 0  # writes handed to the network
    hook: Hook = nothing

    @property
    def store(self) -> Store:
        return app.get_source().store

    async def stored(self) -> Device:
        """Fetch the device list into the store; the first device."""
        snapshot, _ = await reads.current(max_age_s=0)
        return snapshot.devices[0]

    async def target(self, target: float = 275, unit: Any = "F", cooker: str | None = None, **more: Any) -> Any:
        with reads.counting():
            return careful(await drive.set_target(target, unit, cooker, more.pop("device", None), self.progress))

    async def off(self, device: str | None = None) -> Any:
        with reads.counting():
            return careful(await drive.turn_off(device, self.progress))

    async def progress(self, done: float, total: float, message: str) -> None:
        self.said.append(message)

    def bodies(self) -> list[dict[str, str]]:
        """The control part of every write the simulator accepted, in order."""
        return [{k: v for k, v in body["payload"].items() if k != "request_type"} for _, body in self.sim.writes]

    def elsewhere_off(self, record: bool = True) -> None:
        box = self.sim.script.boxes[0]
        if record:
            Store.record_off(self.store, None)
        headers = {"user-agent": "x", "authorization": f"Token {self.sim.token}", "content-type": "application/json"}
        path = f"/api/v1/devices/{box.uuid}/mq.json"
        self.sim._route_answer("POST", path, "", headers, json.dumps(api.off_body()).encode())

    def running(self) -> bool:
        """Whether the first device's Drive follows a setpoint, half a minute from now."""
        self.sim.advance(30)
        log = self.sim._drivelog(self.sim.script.boxes[0])
        assert log is not None
        return bool(log["setpoint"])

    async def settled(self) -> None:
        """Until nothing that a tool left running is running."""
        for _ in range(2000):
            if not any(t.get_name().startswith("fireboard") for t in asyncio.all_tasks()):
                return
            await asyncio.sleep(0.001)
        raise AssertionError("a background task never ended")

    async def nothing_held(self) -> None:
        """The lock and every reserved call were given back. ``budget.py`` may still be doing that in a thread."""
        for _ in range(1000):
            with self.store.read() as db:
                locks = db.execute("SELECT COUNT(*) FROM drive_lock").fetchone()[0]
                calls = db.execute("SELECT COUNT(*) FROM calls WHERE reservation IS NOT NULL").fetchone()[0]
            assert locks == 0
            if calls == 0:
                return
            await asyncio.sleep(0.001)
        raise AssertionError("reserved calls were never released")


class Points:
    """Every point of a target change where something else can happen, in the order they are passed.

    Before and after each transaction on the state file, each request, and each wait, and at each progress message. A
    step added later has some of these, so a test that goes through ``count`` of them covers it. ``do`` runs at one.
    """

    def __init__(self, on: On, monkeypatch: pytest.MonkeyPatch, at: int = -1, do: Callable[[], Any] = lambda: None):
        self.names: list[str] = []
        self.at, self.do = at, do
        self.quiet = False
        real = Store._transaction

        @contextmanager
        def transaction(store: Store, begin: str) -> Iterator[Any]:
            self.reach("before a transaction")
            with real(store, begin) as db:
                yield db
            self.reach("after a transaction")

        monkeypatch.setattr(Store, "_transaction", transaction)
        on.hook = self.hook
        progress = on.progress

        async def told(done: float, total: float, message: str) -> None:
            await progress(done, total, message)
            self.reach(message)

        on.progress = told  # type: ignore[method-assign]

    async def hook(self, name: str) -> None:
        self.reach(name)

    def reach(self, name: str) -> None:
        if self.quiet:
            return
        self.names.append(name)
        if len(self.names) - 1 == self.at:
            self.quiet = True
            self.do()
            self.quiet = False


Run = Callable[..., Any]


@cache
def _empty_state() -> bytes:
    """Made once: creating the tables is forced to disk, which would be most of the time these tests take."""
    with TemporaryDirectory() as directory:
        made = Path(directory) / "state.db"
        with Store(made).read():
            pass
        return made.read_bytes()


def preparer(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> Callable[..., On]:
    """Everything but the running server. ``cookers`` is config.json's object."""
    started = count()

    def prepared(
        cook: str = "steady",
        *,
        at: str | float = "holding",
        cookers: dict[str, Any] | None = None,
        writes: bool = True,
        dry_run: bool = False,
        **options: Any,
    ) -> On:
        # A test may start several, each on its own clock and in its own directory: a thread of the one before may
        # still be giving a call back, and must not find its state file half written. The first has ``config_dir``.
        number = next(started)
        home = config_dir / f"again-{number}" if number else config_dir
        home.mkdir(mode=0o700, exist_ok=True)
        monkeypatch.setenv("FIREBOARD_CONFIG_DIR", str(home))
        (home / "state.db").write_bytes(_empty_state())
        sim = Simulator(cook, at=at, **options)
        on = On(sim)
        simulated.install(sim, monkeypatch)
        monkeypatch.setattr(api, "open_transport", partial(Gate, on))
        monkeypatch.setenv("FIREBOARD_ALLOW_WRITES", str(int(writes)))
        monkeypatch.setenv("FIREBOARD_DRY_RUN", str(int(dry_run)))
        (home / "config.json").write_text(json.dumps({"cookers": KETTLE if cookers is None else cookers}))

        async def wait(seconds: float) -> None:
            on.waits.append(seconds)
            await on.hook("wait begins")
            sim.advance(seconds)
            await asyncio.sleep(0)
            await on.hook("wait ends")

        monkeypatch.setattr(drive, "wait", wait)
        return on

    return prepared


def runner(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> Run:
    """``async with run("steady", at="holding") as on``, with ``preparer``'s arguments."""
    prepare = preparer(monkeypatch, config_dir)

    @asynccontextmanager
    async def started(cook: str = "steady", **options: Any) -> AsyncIterator[On]:
        on = prepare(cook, **options)
        async with app.lifespan(server.mcp):
            yield on

    return started
