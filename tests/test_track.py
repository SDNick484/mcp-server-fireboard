"""``track`` against the simulator, in virtual time: the pace, the budget, restarts, trouble, and stopping."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx2
import pytest

from fireboard_mcp import api, app, reads, server, track
from fireboard_mcp.config import Settings, load_settings, write_token
from fireboard_mcp.errors import FireBoardError
from fireboard_mcp.models import Device, Drive, Snapshot
from fireboard_mcp.sim import COOKS, Simulator, cooks
from fireboard_mcp.source import CloudSource
from fireboard_mcp.store import StateUnavailable, Store

from . import simulated

pytestmark = pytest.mark.anyio

HOUR = 3600.0
DAY = 24 * HOUR
WINDOW = 305.0
POLLS = {"devices.json": "devices", "drivelog.json": "drivelog", "sessions.json": "sessions", "chart.json": "chart"}


@pytest.fixture(autouse=True)
def threads_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thousands of small store calls run in place: a thread for each is most of the time a day would take."""

    async def inline(work: Callable[..., Any], *args: Any, **named: Any) -> Any:
        return work(*args, **named)

    monkeypatch.setattr(asyncio, "to_thread", inline)


class Cloud(Simulator):
    """The simulator, and when it was asked for what."""

    def __init__(self, cook: str = "steady", **options: Any) -> None:
        super().__init__(cook, **options)
        self.calls: list[tuple[float, str, int]] = []

    def _answer(self, method: str, path: str, *rest: Any) -> Any:
        answer = super()._answer(method, path, *rest)
        self.calls.append((self.clock(), POLLS[path.rsplit("/", 1)[1]], answer[0]))
        return answer

    def times(self, what: str) -> list[float]:
        return [at for at, kind, _ in self.calls if kind == what]

    def gaps(self, what: str) -> list[float]:
        return [b - a for a, b in pairwise(self.times(what))]


class Heard:
    """A listener that keeps what it was given."""

    def __init__(self) -> None:
        self.snapshots: list[Snapshot] = []
        self.drives: list[tuple[str, Drive | None]] = []
        self.problems: list[tuple[str, str | None]] = []

    def snapshot(self, snapshot: Snapshot) -> None:
        self.snapshots.append(snapshot)

    def drive(self, device: Device, drive: Drive | None) -> None:
        self.drives.append((device.key, drive))

    def problem(self, what: str, error: FireBoardError | None) -> None:
        self.problems.append((what, None if error is None else error.code))


def tracker(sim: Simulator, config_dir: Path, listener: Heard | None = None) -> track.Tracker:
    client = simulated.connect(sim, config_dir)
    return track.Tracker(CloudSource(client), listener, load=lambda: client.settings)


async def follow(sim: Simulator, seconds: float, *trackers: track.Tracker, writable: bool = True) -> int:
    """Let them run that long, side by side. Returns how many steps they made."""
    end = sim.clock() + seconds
    wake = {t: sim.clock() for t in trackers}
    store = trackers[0].source.store
    steps = 0
    while (first := min(wake, key=lambda t: wake[t])) and wake[first] <= end:
        sim.advance(max(0.0, wake[first] - sim.clock()))
        wait = await first.step()
        assert track.SHORTEST_S <= wait <= track.LOOK_S
        if writable:  # then it says that it is alive, whatever else is wrong
            seen = store.tracker_seen()
            assert seen is not None and abs(store.clock() - seen.timestamp()) <= track.LOOK_S
        wake[first] = sim.clock() + wait
        steps += 1
    sim.advance(max(0.0, end - sim.clock()))
    return steps


def windows(sim: Cloud) -> tuple[float, int]:
    """Calls in a 305 second window: the average, and the most in any."""
    times = [at for at, _, _ in sim.calls]
    peak = max(sum(1 for other in times[n : n + 30] if other < at + WINDOW) for n, at in enumerate(times))
    return len(times) / (times[-1] - times[0]) * WINDOW, peak


class Kept:
    """A connection that stays open: opening the file 50,000 times is most of the time a day would take."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)

    def close(self) -> None:
        pass


def keep_open(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = Store._open
    kept: dict[Path, Any] = {}

    def once(self: Store) -> Any:
        if self.path not in kept:
            kept[self.path] = Kept(opened(self))
        return kept[self.path]

    monkeypatch.setattr(Store, "_open", once)


def busy(monkeypatch: pytest.MonkeyPatch, drives: int) -> Cloud:
    """All Drives running for over a day, and the log nested in devices.json never fresh: the most calls there are."""
    boxes = tuple(replace(cooks.backyard(hours=30), number=n, title=f"Kettle {n}") for n in range(1, drives + 1))
    monkeypatch.setitem(COOKS, "busy", lambda: cooks.Script("a busy day", boxes, {}))
    sim = Cloud("busy")
    sim.nested_log_age = 120
    return sim


# --- the pace and the budget --------------------------------------------------------------------


@pytest.mark.parametrize("drives", [1, 3])
async def test_a_busy_day_stays_inside_the_poll_ceiling(monkeypatch, config_dir, drives):
    keep_open(monkeypatch)
    sim = busy(monkeypatch, drives)
    await follow(sim, DAY, tracker(sim, config_dir))
    average, peak = windows(sim)
    assert {status for _, _, status in sim.calls} == {200}  # never a 429
    assert peak <= 9 and 7.5 < average < 8.5
    # Device polls go first: none waited for the others.
    assert max(sim.gaps("devices")) < 62
    logs = [path for _, path in sim.requests if "drivelog" in path]
    assert len(logs) == pytest.approx(DAY / 130, rel=0.05)
    turns = {path: logs.count(path) for path in logs}
    assert len(turns) == drives and max(turns.values()) - min(turns.values()) <= 1
    assert min(sim.gaps("sessions")[1:]) > 595 and max(sim.gaps("sessions")) < 700


async def test_a_smaller_budget_spaces_the_polls_and_starves_none(monkeypatch, config_dir):
    keep_open(monkeypatch)
    sim = busy(monkeypatch, 1)
    settings = Settings(token=sim.token, config_dir=config_dir, call_budget=12)
    monkeypatch.setattr(api, "Store", lambda path: Store(path, sim.clock))
    monkeypatch.setattr(api, "open_transport", lambda: simulated.transport(sim))
    await follow(sim, 4 * HOUR, track.Tracker(CloudSource(api.connect(settings))))
    assert windows(sim)[1] <= 6
    assert max(sim.gaps("devices")) < 92 and max(sim.gaps("drivelog")) < 400 and max(sim.gaps("sessions")) < 700


async def test_no_drive_log_is_asked_for_while_the_nested_one_is_fresh(config_dir):
    sim = Cloud(at="holding")
    await follow(sim, HOUR, tracker(sim, config_dir))
    assert sim.times("drivelog") == []
    assert len(sim.times("devices")) == 61
    sim.nested_log_age = 120
    await follow(sim, HOUR, tracker(sim, config_dir))
    assert len(sim.times("drivelog")) >= 26


async def test_when_every_device_is_quiet_it_polls_every_five_minutes_until_one_is_back(monkeypatch, config_dir):
    off = cooks.backyard(hours=2)
    box = replace(off, runs=(*off.runs, replace(off.runs[0], title="Second", begin=5 * HOUR)))
    monkeypatch.setitem(COOKS, "twice", lambda: cooks.Script("two cooks", (box,), {}))
    sim = Cloud("twice", at=HOUR)
    begin = sim.clock() - HOUR
    await follow(sim, 5 * HOUR, tracker(sim, config_dir))
    gaps = [(a - begin, b - a) for a, b in pairwise(sim.times("devices"))]
    assert {round(gap) for at, gap in gaps if at < 2 * HOUR} == {60}
    assert {round(gap) for at, gap in gaps if 2 * HOUR + 420 < at < 5 * HOUR - 300} == {300}
    assert {round(gap) for at, gap in gaps if at > 5 * HOUR + 300} == {60}
    back = next(at for at in sim.times("devices") if at >= begin + 5 * HOUR)
    assert any(back <= at <= back + 90 for at in sim.times("sessions"))  # and not up to 10 minutes later


async def test_a_tools_fetch_delays_the_next_poll(config_dir):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    await follow(sim, 50, one)
    await one.source.snapshot("read")
    fetched = sim.clock()
    await follow(sim, 200, one)
    first, tools, following = sim.times("devices")[:3]
    assert (tools, following) == (fetched, fetched + 60) and first < tools


async def test_two_trackers_cost_the_same_as_one(monkeypatch, config_dir, tmp_path):
    keep_open(monkeypatch)
    alone, shared = busy(monkeypatch, 3), busy(monkeypatch, 3)
    await follow(alone, 2 * HOUR, tracker(alone, tmp_path))
    await follow(shared, 2 * HOUR, tracker(shared, config_dir), tracker(shared, config_dir))
    for what in ("devices", "drivelog", "sessions", "chart"):
        assert abs(len(alone.times(what)) - len(shared.times(what))) <= 1, what
    assert windows(shared)[1] <= 9


async def test_two_trackers_at_the_same_instant_send_one_call_and_give_the_other_back(config_dir):
    sim = Cloud(at="holding")
    both = [tracker(sim, config_dir), tracker(sim, config_dir)]
    await asyncio.gather(*(t.step() for t in both))
    assert len(sim.times("devices")) == 1
    assert (await both[0].source.client.budget.state()).used == len(sim.calls)


# --- restarts -----------------------------------------------------------------------------------


async def test_a_restart_leaves_no_gap_and_costs_one_chart(config_dir):
    sim = Cloud()
    await follow(sim, HOUR, tracker(sim, config_dir))
    sim.advance(minutes=40)
    one = tracker(sim, config_dir)
    await follow(sim, HOUR, one)
    assert len(sim.times("chart")) == 1
    snapshot = one.source.store.snapshot()
    assert snapshot is not None
    history = one.source.store.history(snapshot.devices[0].key, snapshot.fetched_at - track.REPORTING * 32)
    assert set(history) == {1, 2, 3}
    for points in history.values():
        assert max(b - a for (a, _), (b, _) in pairwise(points)) <= 120
    assert history[1][-1][0] - history[1][0][0] > 2.5 * HOUR


async def test_a_start_in_the_middle_of_a_cook_brings_its_history(config_dir):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    await follow(sim, 10, one)
    assert [what for _, what, _ in sim.calls] == ["devices", "sessions", "chart"]
    snapshot = one.source.store.snapshot()
    assert snapshot is not None
    assert len(one.source.store.history(snapshot.devices[0].key, snapshot.fetched_at - track.REPORTING * 24)[1]) > 110


async def test_a_process_that_keeps_dying_does_not_use_up_the_budget(config_dir):
    sim = Cloud(at="holding")
    for _ in range(60):  # restarted every 5 seconds
        await tracker(sim, config_dir).step()
        sim.advance(5)
    assert len(sim.times("devices")) == 5 and len(sim.calls) <= 9


async def test_a_claim_whose_process_died_costs_one_interval(config_dir):
    sim = Cloud(at="holding")
    dead = tracker(sim, config_dir)
    assert dead.source.store.claim_poll("devices", 60)
    begin = sim.clock()
    await follow(sim, 200, tracker(sim, config_dir))
    assert sim.times("devices")[0] == pytest.approx(begin + 60, abs=1.5)


async def test_a_poll_without_room_in_the_budget_is_not_claimed(config_dir):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    for _ in range(9):
        await one.source.client.budget.spend("read")
    begin = sim.clock()
    await follow(sim, 400, one)
    assert sim.times("devices")[0] == pytest.approx(begin + WINDOW, abs=1.5)


# --- trouble ------------------------------------------------------------------------------------


async def test_a_429_costs_one_call_and_polling_resumes(config_dir, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp.track")
    sim = Cloud("rate-limited", at="before")
    heard = Heard()
    await follow(sim, HOUR, tracker(sim, config_dir, heard))
    refused = [at for at, _, status in sim.calls if status == 429]
    # 20 minutes of it: the block ends after 5, and doubles after each 429 that follows.
    assert 1 <= len(refused) <= 3 and min(b - a for a, b in pairwise(refused)) >= 300
    assert sim.calls[-1][2] == 200 and sim.clock() - sim.times("devices")[-1] <= 60
    assert heard.problems == [("limit", "rate_limited"), ("limit", None)]
    assert len([r for r in caplog.records if r.name == "fireboard_mcp.track" and "limit" in r.message]) == 2


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        (503, "unreachable"),
        (403, "auth_failed"),
        (200, "bad_response"),  # JSON, and not a list
        (httpx2.ConnectError("x"), "unreachable"),
        (httpx2.ReadTimeout("x"), "unreachable"),
    ],
)
async def test_an_outage_is_logged_once_and_never_spins(config_dir, caplog, fault, code):
    caplog.set_level(logging.INFO, "fireboard_mcp.track")
    sim = Cloud(at="holding")
    heard = Heard()
    one = tracker(sim, config_dir, heard)
    await follow(sim, 600, one)
    before = len(sim.requests)
    sim.fail(fault, times=10**6)
    steps = await follow(sim, HOUR, one)
    assert steps <= 62 and len(sim.requests) - before <= 61
    assert heard.problems == [("devices", code)]
    sim._faults.clear()
    await follow(sim, 400, one)
    assert heard.problems == [("devices", code), ("devices", None)]
    assert sim.clock() - sim.times("devices")[-1] <= 60
    assert len([r for r in caplog.records if r.name == "fireboard_mcp.track" and "devices: " in r.message]) == 2


async def test_a_refused_token_stops_the_calls_until_login_stores_another(monkeypatch, config_dir):
    sim = Cloud(at="holding")
    simulated.install(sim, monkeypatch)
    monkeypatch.delenv("FIREBOARD_TOKEN")
    write_token(config_dir, sim.token)
    heard = Heard()
    one = track.Tracker(CloudSource(api.connect(load_settings())), heard)
    await follow(sim, 300, one)
    sim.token = "another-simulated-token"
    before = len(sim.calls)
    await follow(sim, 2 * HOUR, one)
    assert [status for _, _, status in sim.calls[before:]] == [401]
    write_token(config_dir, sim.token)
    await follow(sim, 130, one)
    assert [status for _, _, status in sim.calls[before + 1 :]][:2] == [200, 200]
    assert heard.problems == [("devices", "auth_failed"), ("devices", None)]


async def test_without_a_token_it_waits_for_login_and_says_so_once(monkeypatch, config_dir, caplog):
    sim = Cloud(at="holding")
    simulated.install(sim, monkeypatch)
    monkeypatch.delenv("FIREBOARD_TOKEN")
    one = track.Tracker(CloudSource(api.connect(load_settings())))
    assert await follow(sim, HOUR, one) <= 61
    assert sim.requests == []
    assert len([r for r in caplog.records if "there is no FireBoard token" in r.message]) == 1
    write_token(config_dir, sim.token)
    await follow(sim, 60, one)
    assert sim.times("devices")


async def test_a_broken_state_file_stops_the_calls_and_not_the_process(config_dir):
    sim = Cloud(at="holding")
    heard = Heard()
    one = tracker(sim, config_dir, heard)
    await follow(sim, 300, one)
    good = (config_dir / "state.db").read_bytes()
    before = len(sim.calls)
    (config_dir / "state.db").write_bytes(b"not a database, " * 100)
    assert await follow(sim, HOUR, one, writable=False) <= 62
    assert len(sim.calls) == before
    (config_dir / "state.db").write_bytes(good)
    await follow(sim, 120, one)
    assert len(sim.calls) > before
    assert heard.problems == [("state", "state_unavailable"), ("state", None)]


async def test_a_full_disk_stops_the_calls_and_not_the_process(monkeypatch, config_dir):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    await follow(sim, 300, one)
    before = len(sim.calls)

    @contextlib.contextmanager
    def full(self: Store) -> Any:
        raise StateUnavailable("the disk is full")
        yield

    with monkeypatch.context() as broken:
        broken.setattr(Store, "write", full)
        assert await follow(sim, HOUR, one, writable=False) <= 62
        assert len(sim.calls) == before
    await follow(sim, 120, one)
    assert len(sim.calls) > before


@pytest.mark.parametrize("jump", [-DAY, 9 * DAY])
async def test_a_clock_that_jumps_and_comes_back_loses_no_history_and_never_spins(config_dir, jump):
    sim = Cloud("long-cook", at="overnight")
    one = tracker(sim, config_dir)
    store = one.source.store
    shift = [0.0]
    store.clock = lambda: sim.clock() + shift[0]  # this machine's clock; the cloud's stays right
    await follow(sim, HOUR, one)
    snapshot = store.snapshot()
    assert snapshot is not None
    key, since = snapshot.devices[0].key, snapshot.fetched_at - track.REPORTING * 12
    had = len(store.history(key, since)[1])
    for seconds in (jump, 0.0):
        shift[0] = seconds
        before = len(sim.calls)
        assert await follow(sim, HOUR, one) <= 200
        assert 12 <= len(sim.calls) - before <= 90
    assert windows(sim)[1] <= 11  # each jump makes everything due once more
    assert {status for _, _, status in sim.calls} == {200}
    assert len(store.history(key, since)[1]) > had
    assert min(sim.gaps("sessions")[-3:]) > 500


async def test_an_unexpected_error_is_logged_once_and_polling_goes_on(monkeypatch, config_dir, caplog):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    with monkeypatch.context() as broken:
        broken.setattr(one.source, "snapshot", lambda *_, **__: 1 / 0)
        assert await follow(sim, HOUR, one) <= 62
    assert len([r for r in caplog.records if r.exc_info]) == 1
    await follow(sim, 120, one)
    assert sim.times("devices")


async def test_old_readings_are_removed_while_a_device_reports(config_dir):
    sim = Cloud(at="holding")
    one = tracker(sim, config_dir)
    store = one.source.store
    store.add_readings("0" * 8, 1, [(sim.clock() - 8 * DAY, 200.0)], "cloud")
    await one.step()
    assert store.newest_reading("0" * 8) is None


# --- what others see ------------------------------------------------------------------------------


async def test_the_listener_hears_of_what_a_tool_fetched_too(config_dir):
    sim = Cloud(at="holding")
    heard = Heard()
    one = tracker(sim, config_dir, heard)
    await follow(sim, 30, one)
    assert len(heard.snapshots) == 1 and heard.drives == []  # the nested log came with it
    device = heard.snapshots[0].devices[0]
    fetched = await one.source.snapshot("read")
    read = await one.source.drive(device, "read", force=True)
    await follow(sim, 60, one)
    assert heard.snapshots[1] == fetched
    sim.advance(20)
    read = await one.source.drive(device, "read", force=True)
    await one.step()
    assert heard.drives == [(device.key, read)]


async def test_the_listener_gets_each_drive_log_once(config_dir):
    sim = Cloud(at="holding")
    sim.nested_log_age = 120
    heard = Heard()
    await follow(sim, HOUR, tracker(sim, config_dir, heard))
    assert len(heard.drives) == len(sim.times("drivelog")) > 20
    assert len(heard.snapshots) == len(sim.times("devices"))


async def test_a_listener_that_fails_does_not_stop_the_polling(config_dir, caplog):
    class Broken(Heard):
        def snapshot(self, snapshot: Snapshot) -> None:
            raise RuntimeError("no")

    sim = Cloud(at="holding")
    await follow(sim, HOUR, tracker(sim, config_dir, Broken()))
    assert len(sim.times("devices")) == 61
    assert len([r for r in caplog.records if r.exc_info]) == 1


async def test_a_quiet_devices_status_costs_no_call_while_track_runs(monkeypatch, config_dir):
    sim = Cloud("finished", at="ended")
    simulated.install(sim, monkeypatch)
    async with app.lifespan(server.mcp):
        one = track.Tracker(app.get_source())
        await follow(sim, 100, one)
        for _ in range(20):
            await follow(sim, 55, one)
            _, freshness = await reads.current()
            assert freshness.api_calls_used == 0 and freshness.source == "track"
        _, strict = await reads.current(max_age_s=0)
        assert strict.api_calls_used == 1
        sim.advance(200)  # still within track's 5 minutes
        assert (await reads.current())[1].api_calls_used == 0
        sim.advance(170)  # and now track has stopped
        assert (await reads.current())[1].api_calls_used == 1


async def test_a_quiet_devices_status_asks_by_itself_when_track_is_in_trouble(monkeypatch, config_dir):
    sim = Cloud("finished", at="ended")
    simulated.install(sim, monkeypatch)
    async with app.lifespan(server.mcp):
        one = track.Tracker(app.get_source())
        await follow(sim, 100, one)
        sim.fail(403, times=50)
        await follow(sim, 400, one)
        _, freshness = await reads.current()
    assert freshness.stale_reason is not None and freshness.stale_reason.startswith("auth_failed:")


async def test_nothing_secret_reaches_the_log_or_the_state_file(config_dir, caplog):
    caplog.set_level(logging.DEBUG, "fireboard_mcp")
    sim = Cloud("outage", at="before")
    sim.nested_log_age = 120
    await follow(sim, HOUR, tracker(sim, config_dir))
    sim.token = "another-simulated-token"
    await follow(sim, 300, tracker(sim, config_dir))
    stored = (config_dir / "state.db").read_bytes().decode("latin-1")
    for text in (caplog.text, stored):
        assert not any(secret in text for secret in ("MARKER", "192.0.2.77", "simulated-token"))
    assert "00000000-0000" not in caplog.text and "Backyard" not in caplog.text


# --- the process ----------------------------------------------------------------------------------


async def silent(request: httpx2.Request) -> httpx2.Response:
    await asyncio.Event().wait()
    raise AssertionError


async def test_it_stops_in_the_middle_of_a_request_and_says_that_mqtt_waits(monkeypatch, config_dir, caplog):
    caplog.set_level(logging.INFO, "fireboard_mcp.track")
    asked = asyncio.Event()

    async def ask(request: httpx2.Request) -> httpx2.Response:
        asked.set()
        return await silent(request)

    monkeypatch.setattr(api, "open_transport", lambda: httpx2.MockTransport(ask))
    settings = Settings(token="simulated-token", config_dir=config_dir, mqtt_url="mqtt://192.0.2.1")
    stop = asyncio.Event()
    running = asyncio.create_task(track.run(settings, stop))
    await asked.wait()
    stop.set()
    async with asyncio.timeout(2):
        await running
    assert len([r for r in caplog.records if "does not publish to MQTT yet" in r.message]) == 1
    assert Store(config_dir / "state.db").tracker_seen() is not None


async def test_signals_stop_it_where_the_loop_takes_no_handlers(monkeypatch):
    """Windows: the loop refuses add_signal_handler, so a plain handler sets the event."""

    def refuse(*_: Any) -> None:
        raise NotImplementedError

    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", refuse, raising=False)
    before = signal.getsignal(signal.SIGTERM)
    for number in (signal.SIGTERM, signal.SIGINT):
        stop = asyncio.Event()
        with track._stop_on_signals(stop):
            signal.raise_signal(number)
            async with asyncio.timeout(2):
                await stop.wait()
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_repeated_line_is_dropped_for_an_hour(monkeypatch, caplog):
    now = [0.0]
    monkeypatch.setattr(track.time, "monotonic", lambda: now[0])
    caplog.set_level(logging.INFO, "fireboard_mcp")
    with track._without_repeats():
        for seconds in (0.0, 60.0, 3000.0, 6000.0, 9700.0):
            now[0] = seconds
            api.log.warning("no connection")
        api.log.warning("something else")
    api.log.warning("no connection")
    assert [r.message for r in caplog.records].count("no connection") == 3
    assert "something else" in caplog.text


def test_the_command_stops_cleanly_on_sigterm_during_a_request(config_dir):
    """The one real process: its request is answered by nobody."""
    with socket.create_server(("127.0.0.1", 0)) as listening:
        listening.settimeout(20)
        env = {
            **os.environ,
            "FIREBOARD_API_URL": f"http://127.0.0.1:{listening.getsockname()[1]}",
            "FIREBOARD_TOKEN": "simulated-token",
        }
        command = [sys.executable, "-m", "fireboard_mcp", "track"]
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            connection, _ = listening.accept()
            with connection:
                process.send_signal(signal.SIGTERM)
                out, err = process.communicate(timeout=5)
        finally:
            process.kill()
            process.wait()
    assert process.returncode == 0, err
    assert out == "" and "track: stopping" in err and "Traceback" not in err
