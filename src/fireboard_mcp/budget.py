"""The call budget: every call to FireBoard is counted here before it is sent.

FireBoard allows 17 calls in any 5 minutes per IP address, and ``track`` and ``serve`` share that. The ledger is
the ``calls`` table of ``state.db``, and each decision is one transaction that holds the file's lock, so no mix of
processes on one state directory can pass a limit (design, section 5).

Around every request::

    spent = await budget.spend("poll")          # OverBudget, Blocked, or StateUnavailable: do not send
    try:
        response = await client.get(...)
    except ConnectError:                        # the connection never opened, so FireBoard saw nothing
        await spent.refund()
        raise
    if response.status_code == 429:
        await spent.rate_limited(retry_after)   # starts or extends the block
    elif response.is_success:
        await spent.accepted()                  # an accepted off ends a block

Off is the exception to most rules, because a fan that keeps running costs more than a longer block. During a
block it still gets one attempt a minute, whatever the count is. When the ledger itself is broken, off is sent
uncounted, and nothing else is sent.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .config import MAX_CALL_BUDGET
from .errors import FireBoardError
from .store import StateUnavailable, Store, read_number, utc, write_number

log = logging.getLogger(__name__)

CallClass = Literal["poll", "read", "write", "off"]
Guard = Callable[[sqlite3.Connection], None]  # raises to stop a call in the transaction that would spend it

WINDOW_S = 305.0  # FireBoard's 5 minutes, and 5 seconds for clock and network differences
RESERVATION_S = 150.0  # what a process that died had reserved is free again after this
BLOCK_S = 300.0
MAX_BLOCK_S = 1800.0
REPEAT_S = 600.0  # a 429 this soon after a block doubles the wait
OFF_RETRY_S = 60.0  # during a block
OFF_LEDGER_S = 5.0  # off waits no longer than this for the ledger, even on a disk that hangs


class OverBudget(FireBoardError):
    """No room in the window. ``wait_s`` is when to try again: an estimate while a target change is running."""

    def __init__(self, wait_s: float) -> None:
        self.wait_s = wait_s
        super().__init__(
            "over_budget", f"the shared budget of FireBoard calls is used up; try again in {math.ceil(wait_s)} seconds."
        )


class Blocked(FireBoardError):
    """FireBoard answered 429 not long ago. ``until`` is when this class of call may be tried again."""

    def __init__(self, until: datetime, wait_s: float | None = None) -> None:
        self.until = until
        self.wait_s = wait_s
        when = f"at {until:%H:%M:%S} UTC" if wait_s is None else f"in {math.ceil(wait_s)} seconds"
        super().__init__(
            "rate_limited",
            f"FireBoard refused calls for being over its limit; try again {when}. "
            "Another FireBoard client on the same network may be using the limit.",
        )


@dataclass(frozen=True)
class Limits:
    """The most rows a class may see in the window, counting the new one."""

    total: int  # rows of every class
    polling: int | None = None  # poll and read rows together


# ASSUMPTION F-LIMIT-ALL: logins and writes use up the limit too, so they are rows like any other.
# ASSUMPTION F-LIMIT-APP: the FireBoard app on the same network does not, so 15 of the 17 are ours to use.
def limits(call_budget: int) -> dict[CallClass, Limits]:
    return {
        "poll": Limits(total=call_budget - 2, polling=call_budget - 6),
        "read": Limits(total=call_budget - 2, polling=call_budget - 5),
        "write": Limits(total=call_budget),
        "off": Limits(total=call_budget + 2),
    }


@dataclass(frozen=True)
class BudgetState:
    used: int  # rows in the window, the reserved ones included
    polling: int  # those of them that are polls and reads
    ceilings: Mapping[CallClass, Limits]
    blocked_until: datetime | None  # None when there is no block

    def left(self, kind: CallClass) -> int:
        """How many more calls of this class fit now, leaving a block aside."""
        ceiling = self.ceilings[kind]
        room = ceiling.total - self.used
        if ceiling.polling is not None:
            room = min(room, ceiling.polling - self.polling)
        return max(0, room)


class Spent:
    """One counted call. Tell it what became of the request; each method may be left out."""

    def __init__(self, budget: Budget, kind: CallClass, at: float, row: int | None, *, in_block: bool = False) -> None:
        self._budget = budget
        self._row = row
        self._at = at
        self._refunded = False
        # Off during a block: the block's end before this attempt moved it.
        self._in_block = in_block
        self._until_before = 0.0
        self.kind: CallClass = kind
        self.at = utc(at)

    @property
    def counted(self) -> bool:
        """False only for an off that was sent while the ledger was broken."""
        return self._row is not None

    @property
    def in_block(self) -> bool:
        """An off that was sent during a 429 block: the one attempt of its minute."""
        return self._in_block

    @property
    def refunded(self) -> bool:
        """True once the call was given back, so it was never made."""
        return self._refunded

    async def refund(self) -> None:
        """The connection never opened, so FireBoard saw no call. Never raises: at worst the call stays counted."""
        await self._report(self._budget._refund)

    async def accepted(self) -> None:
        """FireBoard answered with a 2xx. For an off sent during a block, that ends the block."""
        if self._in_block:
            await self._report(self._budget._accepted)

    async def rate_limited(self, retry_after: float | None = None) -> None:
        """FireBoard answered 429: starts the block, or extends it. An off sent during a block never doubles it."""
        await self._report(lambda spent: self._budget._start_block(retry_after, spent))

    async def _report(self, record: Callable[[Spent], None]) -> None:
        # The answer from FireBoard matters more to the caller than a note that could not be written.
        try:
            await asyncio.to_thread(record, self)
        except StateUnavailable:
            log.warning("budget: the result of a call could not be recorded")


class Reservation:
    """Calls set aside for one target change. ``spend`` takes them one at a time."""

    def __init__(self, budget: Budget, kind: CallClass, calls: int) -> None:
        self._budget = budget
        self._kind: CallClass = kind
        self._id = secrets.token_hex(8)
        self.left = calls

    async def spend(self, guard: Guard | None = None) -> Spent:
        """Turn one reserved call into a spent one, as of now.

        ``guard`` runs first in the same transaction. If it raises, nothing is spent and the error comes out
        here (``Store.drive_guard`` is made for this). A block that began meanwhile raises ``Blocked``.
        """
        if self.left < 1:
            raise RuntimeError("every reserved call has been spent")
        spent = await _in_thread(lambda: self._budget._spend(self._kind, self._id, guard), self._budget._refund)
        self.left -= 1
        return spent


@dataclass(frozen=True)
class _Block:
    since: float
    until: float
    wait: float  # what the next 429 would double


class Budget:
    def __init__(self, store: Store, call_budget: int = MAX_CALL_BUDGET) -> None:
        self.store = store
        self.limits = limits(call_budget)

    async def spend(self, kind: CallClass) -> Spent:
        """Count one call, before it is sent. Raises ``OverBudget``, ``Blocked``, or ``StateUnavailable``."""
        if kind != "off":
            return await _in_thread(lambda: self._spend(kind), self._refund)
        try:
            async with asyncio.timeout(OFF_LEDGER_S):
                return await _in_thread(lambda: self._spend("off"), self._refund)
        except (OverBudget, Blocked):
            raise
        except Exception as e:  # whatever is wrong with the ledger, it does not keep the fan running
            log.warning("budget: off is sent uncounted: %s", type(e).__name__)
            return Spent(self, "off", self.store.clock(), None)

    @asynccontextmanager
    async def reserve(self, kind: CallClass, calls: int) -> AsyncIterator[Reservation]:
        """Set aside ``calls`` calls, all or none. What is left at the end is released."""
        if kind == "off":
            raise ValueError("off is never reserved: it is spent when it is sent")
        if calls < 1 or calls > min(n for n in (self.limits[kind].total, self.limits[kind].polling) if n is not None):
            raise ValueError(f"{calls} calls can never be reserved")
        reservation = Reservation(self, kind, calls)

        def release(_: object = None) -> None:
            with self.store.write() as db:
                db.execute("DELETE FROM calls WHERE reservation = ?", (reservation._id,))

        await _in_thread(lambda: self._reserve(kind, calls, reservation._id), release)
        try:
            yield reservation
        finally:
            try:
                await asyncio.to_thread(release)
            except StateUnavailable:
                log.warning("budget: unused calls could not be released; they expire by themselves")

    async def block(self, retry_after: float | None) -> None:
        """FireBoard answered 429. ``Spent.rate_limited`` does this too, and also knows about off."""
        await asyncio.to_thread(self._start_block, retry_after)

    async def state(self) -> BudgetState:
        return await asyncio.to_thread(self._state)

    # --- the transactions. Each one runs in a thread. ---------------------------------------------

    def _spend(self, kind: CallClass, reservation: str | None = None, guard: Guard | None = None) -> Spent:
        refusal: FireBoardError
        with self.store.write() as db:
            now = self.store.clock()  # read under the lock, so the rows are in order across processes
            block = _tidy(db, now)
            if guard is not None:
                guard(db)
            if block.until > now:
                if kind == "off":
                    last = db.execute("SELECT MAX(at) FROM calls WHERE in_block = 1").fetchone()[0]
                    if last is None or now >= last + OFF_RETRY_S:
                        return self._off_in_block(db, now, block)
                    until = last + OFF_RETRY_S
                else:
                    until = block.until
                refusal = Blocked(utc(until), until - now)
            elif reservation is not None and (row := _reserved_row(db, reservation)) is not None:
                db.execute("UPDATE calls SET at = ?, reservation = NULL WHERE id = ?", (now, row))
                return Spent(self, kind, now, row)
            elif wait := self._wait(db, kind, 1, now):  # also a reservation that expired
                refusal = OverBudget(wait)
            else:
                return Spent(self, kind, now, _insert(db, kind, now))
        # Raised out here and not above, so that what _tidy corrected is kept.
        raise refusal

    def _off_in_block(self, db: sqlite3.Connection, now: float, block: _Block) -> Spent:
        spent = Spent(self, "off", now, _insert(db, "off", now, in_block=True), in_block=True)
        spent._until_before = block.until
        # ASSUMPTION F-BLOCK: the attempt makes the block longer. That is written before the request is sent, so
        # it holds when the answer is a timeout, or never comes. accepted() and refund() take it back.
        write_number(db, "block.until", max(block.until, now + BLOCK_S))
        return spent

    def _reserve(self, kind: CallClass, calls: int, reservation: str) -> None:
        refusal: FireBoardError
        with self.store.write() as db:
            now = self.store.clock()
            block = _tidy(db, now)
            if block.until > now:
                refusal = Blocked(utc(block.until), block.until - now)
            elif wait := self._wait(db, kind, calls, now):
                refusal = OverBudget(wait)
            else:
                for _ in range(calls):
                    _insert(db, kind, now, reservation)
                return
        raise refusal

    def _wait(self, db: sqlite3.Connection, kind: CallClass, calls: int, now: float) -> float:
        """0 when ``calls`` more fit, else the whole seconds until enough rows have left the window."""
        rows = db.execute("SELECT at, kind FROM calls ORDER BY at").fetchall()
        everything = [at for at, _ in rows]
        polling = [at for at, k in rows if k in ("poll", "read")]
        wait = 0.0
        for ceiling, times in ((self.limits[kind].total, everything), (self.limits[kind].polling, polling)):
            if ceiling is not None and (excess := len(times) + calls - ceiling) > 0:
                wait = max(wait, math.ceil(times[excess - 1] + WINDOW_S - now), 1)
        return wait

    def _refund(self, spent: Spent) -> None:
        if spent._row is None or spent._refunded:
            return
        spent._refunded = True
        with self.store.write() as db:
            db.execute("DELETE FROM calls WHERE id = ?", (spent._row,))
            moved_to = max(spent._until_before, spent._at + BLOCK_S)
            if spent._in_block and read_number(db, "block.until") == moved_to:
                write_number(db, "block.until", spent._until_before)

    def _accepted(self, spent: Spent) -> None:
        with self.store.write() as db:
            now = self.store.clock()
            block = _tidy(db, now)
            if block.until > now and block.since <= spent._at:  # and not a block that began since
                write_number(db, "block.until", now)
                db.execute("UPDATE calls SET in_block = 0")  # the next block starts with an attempt

    def _start_block(self, retry_after: float | None, spent: Spent | None = None) -> None:
        with self.store.write() as db:
            now = self.store.clock()
            block = _tidy(db, now)
            wait = min(max(BLOCK_S, retry_after or 0.0), MAX_BLOCK_S)
            recent = now - block.until <= REPEAT_S and block.wait > 0
            if block.until > now:
                # The same 429 seen by another call that was already on its way, or by off: nothing is doubled.
                write_number(db, "block.until", max(block.until, now + wait))
            else:
                if recent and not (spent is not None and spent._in_block):
                    wait = min(max(wait, 2 * block.wait), MAX_BLOCK_S)
                write_number(db, "block.since", now)
                write_number(db, "block.until", now + wait)
            write_number(db, "block.wait", max(wait, block.wait) if recent else wait)
            if spent is not None and spent.kind == "off":  # it was this block's attempt for the minute
                db.execute("UPDATE calls SET in_block = 1 WHERE id = ?", (spent._row,))

    def _state(self) -> BudgetState:
        with self.store.read() as db:
            now = self.store.clock()
            rows = db.execute(
                "SELECT kind FROM calls WHERE at > CASE WHEN reservation IS NULL THEN ? ELSE ? END",
                (now - WINDOW_S, now - RESERVATION_S),
            ).fetchall()
            until = min(_block(db).until, now + MAX_BLOCK_S)
        return BudgetState(
            used=len(rows),
            polling=sum(kind in ("poll", "read") for (kind,) in rows),
            ceilings=self.limits,
            blocked_until=utc(until) if until > now else None,
        )


def _insert(
    db: sqlite3.Connection, kind: CallClass, at: float, reservation: str | None = None, in_block: bool = False
) -> int:
    row = db.execute(
        "INSERT INTO calls (kind, at, reservation, in_block) VALUES (?, ?, ?, ?)", (kind, at, reservation, in_block)
    ).lastrowid
    assert row is not None
    return row


def _reserved_row(db: sqlite3.Connection, reservation: str) -> int | None:
    row = db.execute("SELECT MIN(id) FROM calls WHERE reservation = ?", (reservation,)).fetchone()[0]
    return None if row is None else int(row)


def _block(db: sqlite3.Connection) -> _Block:
    return _Block(
        since=read_number(db, "block.since") or 0.0,
        until=read_number(db, "block.until") or 0.0,
        wait=read_number(db, "block.wait") or 0.0,
    )


def _tidy(db: sqlite3.Connection, now: float) -> _Block:
    """Drop the rows that no longer count, and correct the times a clock set back left in the future."""
    db.execute("UPDATE calls SET at = ? WHERE at > ?", (now, now))
    db.execute(
        "DELETE FROM calls WHERE at <= CASE WHEN reservation IS NULL THEN ? ELSE ? END",
        (now - WINDOW_S, now - RESERVATION_S),
    )
    block = _block(db)
    fixed = _Block(min(block.since, now), min(block.until, now + MAX_BLOCK_S), block.wait)
    if fixed != block:
        write_number(db, "block.since", fixed.since)
        write_number(db, "block.until", fixed.until)
    return fixed


async def _in_thread[T](work: Callable[[], T], undo: Callable[[T], None]) -> T:
    """Run ``work`` in a thread. If the caller gives up meanwhile, ``undo`` its result: no call will be sent."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:

        def finished(done: asyncio.Future[T]) -> None:
            if not done.cancelled() and done.exception() is None:
                loop.run_in_executor(None, undo, done.result())

        task.add_done_callback(finished)
        raise


# --- the process's own budget ---------------------------------------------------------------------

_budget: Budget | None = None


def configure(store: Store, call_budget: int = MAX_CALL_BUDGET) -> Budget:
    """Set the budget that the functions below use. Each command does this once, before its first call."""
    global _budget
    _budget = Budget(store, call_budget)
    return _budget


def _configured() -> Budget:
    if _budget is None:
        raise RuntimeError("budget.configure() has not been called")
    return _budget


async def spend(kind: CallClass) -> Spent:
    return await _configured().spend(kind)


def reserve(kind: CallClass, calls: int) -> AbstractAsyncContextManager[Reservation]:
    return _configured().reserve(kind, calls)


async def block(retry_after: float | None) -> None:
    await _configured().block(retry_after)


async def state() -> BudgetState:
    return await _configured().state()
