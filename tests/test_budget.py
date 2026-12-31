"""The call budget: every limit at its edge, the 429 block, and two real processes on one file."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fireboard_mcp import budget as budget_module
from fireboard_mcp.budget import Blocked, Budget, OverBudget, limits
from fireboard_mcp.store import StateUnavailable, Store, SupersededByOff

pytestmark = pytest.mark.anyio

START = 1_800_000_000.0


class Clock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture
def budget(path: Path, clock: Clock) -> Budget:
    return Budget(Store(path, clock))


def at(offset: float) -> datetime:
    return datetime.fromtimestamp(START + offset, UTC)


def rows(path: Path) -> list[tuple[str, float]]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT kind, at FROM calls ORDER BY id").fetchall()


async def fill(budget: Budget, **kinds: int) -> None:
    for kind, count in kinds.items():
        for _ in range(count):
            await budget.spend(kind)  # type: ignore[arg-type]


# --- limits ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "kind", "allowed"),
    [
        ({"poll": 8}, "poll", True),
        ({"poll": 9}, "poll", False),
        ({"read": 9}, "poll", False),
        ({"poll": 9}, "read", True),
        ({"poll": 9, "read": 1}, "read", False),
        ({"write": 12}, "poll", True),
        ({"write": 13}, "poll", False),
        ({"write": 12}, "read", True),
        ({"write": 13}, "read", False),
        ({"poll": 9, "read": 1, "write": 4}, "write", True),
        ({"poll": 9, "read": 1, "write": 5}, "write", False),
        ({"write": 15, "off": 1}, "off", True),
        ({"write": 15, "off": 2}, "off", False),
    ],
)
async def test_each_limit_at_its_edge(budget, before, kind, allowed):
    await fill(budget, **before)
    if allowed:
        assert (await budget.spend(kind)).counted
    else:
        with pytest.raises(OverBudget) as refused:
            await budget.spend(kind)
        assert refused.value.code == "over_budget"
        assert refused.value.wait_s == 305


def test_every_limit_moves_with_the_budget():
    # ASSUMPTION F-LIMIT-APP: with the default, the largest total is all 17 calls.
    for total in range(12, 16):
        found = {kind: (limit.total, limit.polling) for kind, limit in limits(total).items()}
        assert found == {
            "poll": (total - 2, total - 6),
            "read": (total - 2, total - 5),
            "write": (total, None),
            "off": (total + 2, None),
        }


async def test_the_window_slides(budget, clock):
    for _ in range(9):
        await budget.spend("poll")
        clock.now += 10
    with pytest.raises(OverBudget) as refused:
        await budget.spend("poll")
    assert refused.value.wait_s == 305 - 90
    clock.now = START + 304.9
    with pytest.raises(OverBudget):
        await budget.spend("poll")
    clock.now = START + 305
    await budget.spend("poll")
    with pytest.raises(OverBudget):
        await budget.spend("poll")


async def test_the_wait_is_long_enough(budget, clock):
    await fill(budget, poll=3)
    clock.now += 100.4
    await fill(budget, poll=6, write=2)
    with pytest.raises(OverBudget) as refused:
        async with budget.reserve("write", 5):
            raise AssertionError
    clock.now += refused.value.wait_s
    async with budget.reserve("write", 5):
        pass


async def test_state_reports_the_window(budget, clock):
    await fill(budget, poll=8, write=2)
    state = await budget.state()
    assert (state.used, state.polling, state.blocked_until) == (10, 8, None)
    assert {kind: state.left(kind) for kind in state.ceilings} == {"poll": 1, "read": 2, "write": 5, "off": 7}
    clock.now += 305
    assert (await budget.state()).used == 0


async def test_a_restart_keeps_the_ledger_and_the_block(budget, path, clock):
    await fill(budget, poll=9)
    await budget.block(None)
    again = Budget(Store(path, clock))
    assert (await again.state()).used == 9
    with pytest.raises(Blocked):
        await again.spend("read")


async def test_a_target_change_costs_polling_at_most_one_call(tmp_path):
    async def polls_made(change_at: int | None) -> int:
        clock = Clock()
        budget = Budget(Store(tmp_path / f"{change_at}.db", clock))
        every = {"devices": 60, "drivelog": 120, "sessions": 600}
        due = dict.fromkeys(every, 0)
        made = 0
        for second in range(0, 1500, 5):
            clock.now = START + second
            if second == change_at:
                async with budget.reserve("write", 5) as reservation:
                    for _ in range(5):
                        await reservation.spend()
            for name, interval in every.items():
                if second >= due[name]:
                    try:
                        await budget.spend("poll")
                    except OverBudget:
                        break
                    made += 1
                    due[name] = second + interval
        return made

    undisturbed = await polls_made(None)
    for change_at in (595, 605, 660):
        assert undisturbed - await polls_made(change_at) <= 1


# --- reservations and refunds ---------------------------------------------------------------------


async def test_a_reservation_is_whole_or_nothing(budget, path):
    await fill(budget, write=11)
    with pytest.raises(OverBudget):
        async with budget.reserve("write", 5):
            raise AssertionError
    assert len(rows(path)) == 11
    async with budget.reserve("write", 4):
        with pytest.raises(OverBudget):
            await budget.spend("write")
        await fill(budget, off=2)
        with pytest.raises(OverBudget):
            await budget.spend("off")


async def test_a_reserved_call_is_dated_when_it_is_spent(budget, path, clock):
    async with budget.reserve("write", 3) as reservation:
        clock.now += 40
        spent = await reservation.spend()
        assert spent.at == at(40)
        assert (await budget.state()).used == 3
        assert reservation.left == 2
    assert rows(path) == [("write", START + 40)]


async def test_no_more_calls_than_were_reserved(budget):
    async with budget.reserve("write", 1) as reservation:
        await reservation.spend()
        with pytest.raises(RuntimeError):
            await reservation.spend()


@pytest.mark.parametrize(("kind", "calls"), [("write", 0), ("write", 16), ("poll", 10), ("off", 1)])
async def test_a_reservation_that_makes_no_sense(budget, kind, calls):
    with pytest.raises(ValueError):
        async with budget.reserve(kind, calls):
            raise AssertionError


async def test_a_reservation_that_expired_takes_the_ordinary_way(budget, clock):
    async with budget.reserve("write", 2) as reservation:
        clock.now += 150
        await fill(budget, write=14)
        await reservation.spend()
        with pytest.raises(OverBudget):
            await reservation.spend()


async def test_a_block_stops_a_reservation(budget):
    async with budget.reserve("write", 2) as reservation:
        await (await reservation.spend()).rate_limited()
        with pytest.raises(Blocked):
            await reservation.spend()
    assert (await budget.state()).used == 1


async def test_a_guard_that_objects_spends_nothing(budget, clock):
    store = budget.store
    lock = store.take_drive_lock("k1")
    async with budget.reserve("write", 2) as reservation:
        await reservation.spend(store.drive_guard(lock))
        store.record_off("k1")
        with pytest.raises(SupersededByOff):
            await reservation.spend(store.drive_guard(lock))
        assert reservation.left == 1
    assert (await budget.state()).used == 1


async def test_a_refund_gives_the_call_back_once(budget, path):
    spent = await budget.spend("read")
    kept = await budget.spend("read")
    await spent.refund()
    await spent.refund()
    assert (await budget.state()).used == 1
    await kept.accepted()  # nothing to do for a read
    assert len(rows(path)) == 1


async def test_giving_up_while_waiting_for_the_ledger_spends_nothing(budget, path):
    await budget.spend("read")
    with closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as other:
        other.execute("BEGIN IMMEDIATE")
        tasks = [asyncio.ensure_future(budget.spend(kind)) for kind in ("write", "off")]
        await asyncio.sleep(0.05)
        for task in tasks:
            task.cancel()
        assert [type(r) for r in await asyncio.gather(*tasks, return_exceptions=True)] == [asyncio.CancelledError] * 2
        other.execute("ROLLBACK")
    # Both threads go on, get the lock, and undo what they wrote: the highest id shows that they wrote it.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with closing(sqlite3.connect(path)) as db:
            written = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'calls'").fetchone()[0]
        if written == 3 and len(rows(path)) == 1:
            break
        await asyncio.sleep(0.01)
    assert (written, len(rows(path))) == (3, 1)


# --- the block ------------------------------------------------------------------------------------


async def test_a_429_blocks_everything_for_five_minutes(budget, clock):
    await (await budget.spend("poll")).rate_limited()
    assert (await budget.state()).blocked_until == at(300)
    clock.now += 100
    for kind in ("poll", "read", "write"):
        with pytest.raises(Blocked) as refused:
            await budget.spend(kind)
        assert (refused.value.code, refused.value.until, refused.value.wait_s) == ("rate_limited", at(300), 200)
    with pytest.raises(Blocked):
        async with budget.reserve("write", 2):
            raise AssertionError
    clock.now = START + 300
    await budget.spend("poll")


@pytest.mark.parametrize(
    ("retry_after", "seconds"),
    [(None, 300), (10, 300), (900, 900), (86400, 1800), (-5, 300), (float("nan"), 300), (float("inf"), 1800)],
)
async def test_retry_after(budget, retry_after, seconds):
    await budget.block(retry_after)
    assert (await budget.state()).blocked_until == at(seconds)


async def test_a_429_soon_after_a_block_doubles_it_up_to_30_minutes(budget, clock):
    expected = [300, 600, 1200, 1800, 1800]
    for seconds in expected:
        await budget.block(None)
        until = clock.now + seconds
        assert (await budget.state()).blocked_until == datetime.fromtimestamp(until, UTC)
        clock.now = until + 600
    clock.now += 1
    await budget.block(None)
    assert (await budget.state()).blocked_until == datetime.fromtimestamp(clock.now + 300, UTC)


async def test_two_calls_that_get_the_same_429_do_not_double_it(budget, clock):
    first, second = await budget.spend("poll"), await budget.spend("read")
    await first.rate_limited()
    clock.now += 2
    await second.rate_limited()
    assert (await budget.state()).blocked_until == at(302)
    clock.now = START + 310
    await budget.block(None)
    assert (await budget.state()).blocked_until == at(310 + 600)


# --- off during a block -----------------------------------------------------------------------------


async def test_off_gets_one_attempt_a_minute_in_a_block(budget, clock):
    await budget.block(1800)
    clock.now += 10
    await budget.spend("off")
    clock.now += 59
    with pytest.raises(Blocked) as refused:
        await budget.spend("off")
    assert (refused.value.until, refused.value.wait_s) == (at(70), 1)
    clock.now += 1
    await budget.spend("off")


async def test_off_in_a_block_may_pass_the_ceiling(budget, clock):
    await fill(budget, write=15, off=2)
    with pytest.raises(OverBudget):
        await budget.spend("off")
    await budget.block(None)
    await budget.spend("off")
    clock.now += 60
    await budget.spend("off")
    assert (await budget.state()).used == 19


async def test_an_accepted_off_ends_the_block(budget, clock):
    await budget.block(1200)
    clock.now += 30
    await (await budget.spend("off")).accepted()
    assert (await budget.state()).blocked_until is None
    await budget.spend("write")
    # A new block soon after is a second one, and off does not wait for the minute of the first.
    await budget.block(None)
    assert (await budget.state()).blocked_until == at(30 + 1800)
    await budget.spend("off")


async def test_an_off_that_gets_a_429_moves_the_block_and_does_not_double_it(budget, clock):
    await budget.block(None)
    clock.now += 200
    spent = await budget.spend("off")
    clock.now += 5
    await spent.rate_limited()
    assert (await budget.state()).blocked_until == at(505)
    clock.now += 60
    await (await budget.spend("off")).rate_limited(700)
    assert (await budget.state()).blocked_until == at(265 + 700)


async def test_an_off_answered_after_the_block_would_have_ended_does_not_double_it(budget, clock):
    await budget.block(None)
    clock.now += 299
    spent = await budget.spend("off")
    clock.now += 301
    await spent.rate_limited()
    assert (await budget.state()).blocked_until == at(600 + 300)


async def test_an_off_with_no_answer_leaves_the_block_five_minutes_longer(budget, clock):
    # ASSUMPTION F-BLOCK
    await budget.block(None)
    clock.now += 200
    await budget.spend("off")  # a timeout, a 5xx, or a process that died: nobody reports anything
    assert (await budget.state()).blocked_until == at(500)
    with pytest.raises(Blocked):
        await budget.spend("poll")


async def test_an_off_whose_connection_never_opened_may_be_tried_again_at_once(budget, clock):
    await budget.block(None)
    clock.now += 200
    await (await budget.spend("off")).refund()
    assert (await budget.state()).blocked_until == at(300)
    await budget.spend("off")


async def test_the_off_that_started_the_block_was_its_attempt_for_the_minute(budget, clock):
    await (await budget.spend("off")).rate_limited()
    clock.now += 59
    with pytest.raises(Blocked) as refused:
        await budget.spend("off")
    assert refused.value.until == at(60)
    clock.now += 1
    await budget.spend("off")


async def test_an_off_accepted_before_the_block_neither_ends_it_nor_counts_as_an_attempt(budget, clock):
    spent = await budget.spend("off")
    await budget.block(None)
    clock.now += 1
    await spent.accepted()
    assert (await budget.state()).blocked_until == at(300)
    await budget.spend("off")


# --- a clock that moves back ------------------------------------------------------------------------


async def test_rows_in_the_future_are_moved_to_now(budget, path, clock):
    await fill(budget, poll=9)
    clock.now -= 3600
    with pytest.raises(OverBudget) as refused:
        await budget.spend("poll")
    assert refused.value.wait_s == 305
    assert {when for _, when in rows(path)} == {START - 3600}  # kept, although the call was refused
    clock.now += 305
    await budget.spend("poll")


async def test_a_block_in_the_future_is_cut_to_30_minutes(budget, clock):
    await budget.block(None)
    clock.now -= 7200
    assert (await budget.state()).blocked_until == at(-7200 + 1800)
    with pytest.raises(Blocked):
        await budget.spend("poll")
    clock.now += 1800
    await budget.spend("poll")


# --- a broken ledger --------------------------------------------------------------------------------


async def everything_but_off_is_refused(budget: Budget) -> None:
    for kind in ("poll", "read", "write"):
        with pytest.raises(StateUnavailable) as refused:
            await budget.spend(kind)
        assert refused.value.code == "state_unavailable"
    with pytest.raises(StateUnavailable):
        async with budget.reserve("write", 2):
            raise AssertionError
    with pytest.raises(StateUnavailable):
        await budget.state()
    for _ in range(3):
        spent = await budget.spend("off")
        assert (spent.kind, spent.counted) == ("off", False)
        await spent.accepted()
        await spent.rate_limited()
        await spent.refund()


async def test_a_damaged_file_stops_everything_but_off(budget, path):
    path.write_bytes(b"this is not a database, and it is longer than a header" * 50)
    await everything_but_off_is_refused(budget)


async def test_a_value_that_is_not_a_number_stops_everything_but_off(budget):
    budget.store.set_meta("block.until", "soon")
    await everything_but_off_is_refused(budget)


async def test_a_file_that_cannot_be_opened_stops_everything_but_off(budget, path):
    path.mkdir()
    await everything_but_off_is_refused(budget)


async def test_a_file_locked_for_too_long_stops_everything_but_off(path, clock):
    budget = Budget(Store(path, clock, busy_timeout=0.02))
    await budget.spend("poll")
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")
        await everything_but_off_is_refused(budget)
        other.execute("ROLLBACK")
    await budget.spend("poll")


async def test_off_does_not_wait_for_a_disk_that_hangs(budget, monkeypatch):
    hanging = threading.Event()
    monkeypatch.setattr(budget_module, "OFF_LEDGER_S", 0.05)
    spend = budget._spend
    # When the disk answers after all, the late call is a real one, and it is given back.
    monkeypatch.setattr(budget, "_spend", lambda kind: hanging.wait(10) and spend(kind))
    try:
        assert not (await budget.spend("off")).counted
    finally:
        hanging.set()


FULL_DISK = """
import asyncio, resource, sys
from pathlib import Path
from fireboard_mcp.budget import Budget
from fireboard_mcp.store import StateUnavailable, Store

async def main():
    budget = Budget(Store(Path(sys.argv[1])))
    await budget.spend("poll")
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # from here on every write to a file fails
    try:
        await budget.spend("poll")
    except StateUnavailable:
        print("refused", (await budget.spend("off")).counted)

asyncio.run(main())
"""


def test_a_full_disk_stops_everything_but_off(path):
    pytest.importorskip("resource", reason="Windows has no file size limit to stand in for a full disk")
    done = subprocess.run([sys.executable, "-c", FULL_DISK, str(path)], capture_output=True, text=True, timeout=60)
    assert done.stdout.split() == ["refused", "False"], done.stderr


# --- real processes ---------------------------------------------------------------------------------

# Time runs 3000 times faster in the workers, so in a run of two seconds the window slides on by hundreds of calls.
SPEED = 3000
WORKER = """
import asyncio, json, random, sys, time
from pathlib import Path
from fireboard_mcp.budget import Budget, OverBudget
from fireboard_mcp.store import StateUnavailable, Store

path, start, speed, seconds, seed = Path(sys.argv[1]), *map(float, sys.argv[2:])
clock = lambda: start + (time.time() - start) * speed
choose = random.Random(seed)

class Quick(Store):
    def _open(self):  # no fsync: far more calls in the same time, and the locking is the same
        db = super()._open()
        db.execute("PRAGMA synchronous = OFF")
        return db

async def main():
    budget, spent = Budget(Quick(path, clock)), []
    print("ready", flush=True)
    sys.stdin.readline()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        kind = choose.choice(["poll", "read", "write", "off", "reserve"])
        try:
            if kind == "reserve":
                async with budget.reserve("write", 3) as reservation:
                    for _ in range(3):
                        spent.append(await reservation.spend())
            else:
                spent.append(await budget.spend(kind))
        except (OverBudget, StateUnavailable):
            pass
    print(json.dumps([[s.kind, s.at.timestamp()] for s in spent if s.counted]))

asyncio.run(main())
"""


@pytest.fixture
def workers(path: Path) -> Iterator[list[subprocess.Popen[str]]]:
    start = str(time.time())
    command = [sys.executable, "-c", WORKER, str(path), start, str(SPEED), "2"]
    started = [
        subprocess.Popen([*command, seed], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for seed in "12"
    ]
    yield started
    for process in started:
        process.kill()
        process.communicate()


def test_two_processes_never_pass_a_ceiling_together(workers):
    for process in workers:
        assert process.stdout.readline() == "ready\n"
    for process in workers:
        process.stdin.write("go\n")
        process.stdin.flush()
    each = [json.loads(process.communicate(timeout=60)[0]) for process in workers]
    assert all(each), "one process never got a call in"
    calls = sorted((when, kind) for calls in each for kind, when in calls)
    assert calls[-1][0] - calls[0][0] > 2 * 305, "the run was too short to slide the window"

    fullest = 0
    for i, (now, _) in enumerate(calls):
        window = [kind for when, kind in calls[: i + 1] if when > now - 305]
        assert len(window) <= 17
        assert sum(kind != "off" for kind in window) <= 15
        assert sum(kind in ("poll", "read") for kind in window) <= 10
        fullest = max(fullest, len(window))
    assert fullest == 17, "the processes never reached the ceiling, so this shows nothing"


HOLDER = """
import asyncio, sys
from pathlib import Path
from fireboard_mcp.budget import Budget
from fireboard_mcp.store import Store

async def main():
    async with Budget(Store(Path(sys.argv[1]), lambda: float(sys.argv[2]))).reserve("write", 5) as reservation:
        await reservation.spend()
        print("held", flush=True)
        sys.stdin.read()

asyncio.run(main())
"""


async def test_what_a_killed_process_reserved_expires(budget, path, clock):
    command = [sys.executable, "-c", HOLDER, str(path), str(START)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout.readline() == "held\n"
        process.kill()
    clock.now += 149
    assert (await budget.state()).used == 5
    await fill(budget, write=10)
    with pytest.raises(OverBudget):
        await budget.spend("write")
    clock.now += 1
    assert (await budget.state()).used == 11  # the call that was spent still counts
    await budget.spend("write")


# --- the module's own functions ----------------------------------------------------------------------


async def test_the_functions_use_the_configured_budget(path, clock, monkeypatch):
    monkeypatch.setattr(budget_module, "_budget", None)
    with pytest.raises(RuntimeError):
        await budget_module.spend("off")
    budget_module.configure(Store(path, clock), 12)
    await budget_module.spend("poll")
    async with budget_module.reserve("write", 2) as reservation:
        await reservation.spend()
    state = await budget_module.state()
    assert (state.used, state.left("write")) == (2, 10)
    await budget_module.block(None)
    with pytest.raises(Blocked):
        await budget_module.spend("poll")


def test_an_error_says_when_to_try_again():
    assert "in 43 seconds" in str(OverBudget(42.2))
    assert "at 12:05:00 UTC" in str(Blocked(datetime(2026, 1, 1, 12, 5, tzinfo=UTC)))
    # ASSUMPTION F-LIMIT-ALL: nothing here says which calls were counted, because all of them are.
    assert str(Blocked(at(0), 9)).startswith("rate_limited: ")
