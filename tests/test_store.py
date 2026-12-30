"""state.db: the file itself, and what each later part of the server keeps in it."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fireboard_mcp import store as store_module
from fireboard_mcp.models import Channel, Cook, Device, Drive, KeptAlert, Reading, Series, Session, Snapshot
from fireboard_mcp.store import (
    DiscoveryTopic,
    DriveChange,
    DriveLockLost,
    StateUnavailable,
    Store,
    SupersededByOff,
    Target,
)

START = 1_800_000_000.0
NOW = datetime.fromtimestamp(START, UTC)
HOUR = timedelta(hours=1)
TABLES = {
    "calls",
    "meta",
    "snapshot",
    "readings",
    "drive",
    "targets",
    "cooks",
    "discovery",
    "drive_lock",
    "drive_events",
}


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Store:
    return Store(tmp_path / "state.db", clock)


def drive(when: datetime | None = NOW, percent: float = 20.0) -> Drive:
    return Drive(percent, percent / 100, Reading(225.0, "F", NOW, "cloud"), 1, "auto", "auto", False, when)


def snapshot(when: datetime = NOW, value: float = 225.0) -> Snapshot:
    channels = (
        Channel(1, "Pit", True, Reading(value, "F", when, "cloud"), None),
        Channel(2, "Brisket", True, Reading(100.0, "C", when, "cloud"), Reading(95.0, "C", when, "cloud")),
        Channel(3, "Empty", False, None, None),
    )
    device = Device("00000000-0000-0000-0000-000000000001", "k1", "Backyard", "FBX2D", 7, channels, drive(when), 80.0)
    return Snapshot((device,), when, "cloud", ("one problem",))


# --- the file ---------------------------------------------------------------------------------------


def test_every_table_is_there_from_the_start(store):
    with store.read() as db:
        names = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert names - {"sqlite_sequence"} == TABLES
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(store_module.MIGRATIONS)


def test_rollback_journal_and_the_two_second_wait(tmp_path):
    store = Store(tmp_path / "state.db")
    with store.read() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000


@pytest.mark.skipif(os.name != "posix", reason="Windows has no file modes")
def test_only_the_owner_can_read_it(tmp_path):
    path = tmp_path / "new" / "state.db"
    store = Store(path)
    before = os.umask(0)
    try:
        store.set_meta("a", "b")
    finally:
        os.umask(before)
    assert (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    path.chmod(0o644)
    assert store.get_meta("a") == "b"
    assert path.stat().st_mode & 0o777 == 0o600


def test_an_exception_undoes_the_whole_transaction(store):
    with pytest.raises(KeyError), store.write() as db:
        db.execute("INSERT INTO meta (key, value) VALUES ('a', 'b')")
        raise KeyError
    assert store.get_meta("a") is None


def test_migrations_run_once_and_in_order(store, monkeypatch):
    store.set_meta("a", "b")
    monkeypatch.setattr(store_module, "MIGRATIONS", (*store_module.MIGRATIONS, ("CREATE TABLE later (x)",)))
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM later").fetchone()[0] == 0
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(store_module.MIGRATIONS)
    assert store.get_meta("a") == "b"


def test_a_migration_that_fails_changes_nothing(store, monkeypatch):
    store.set_meta("a", "b")
    released = store_module.MIGRATIONS
    monkeypatch.setattr(store_module, "MIGRATIONS", (*released, ("CREATE TABLE later (x)", "NOT SQL")))
    with pytest.raises(StateUnavailable):
        store.get_meta("a")
    monkeypatch.setattr(store_module, "MIGRATIONS", released)
    assert store.get_meta("a") == "b"


def test_a_file_from_a_newer_version_is_left_alone(store):
    store.set_meta("a", "b")
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(StateUnavailable, match="newer version"):
        store.set_meta("a", "c")


def test_an_error_names_no_path(store, tmp_path):
    store.path.mkdir()
    with pytest.raises(StateUnavailable) as failed:
        store.get_meta("a")
    assert str(failed.value).startswith("state_unavailable: ")
    assert str(tmp_path) not in str(failed.value)


def test_threads_that_open_a_new_file_together(store):
    failures: list[BaseException] = []

    def add(channel: int) -> None:
        try:
            for i in range(10):
                store.add_readings("k1", channel, [(START + i, 200.0)], "cloud")
        except BaseException as e:
            failures.append(e)

    threads = [threading.Thread(target=add, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    assert [len(points) for points in store.history("k1", NOW).values()] == [10] * 6


FIRST_OPEN = """
import sys
from pathlib import Path
from fireboard_mcp.store import Store
store = Store(Path(sys.argv[1]))
print("ready", flush=True)
sys.stdin.readline()
for i in range(20):
    store.set_meta(f"{sys.argv[2]}.{i}", "x")
"""


def test_two_processes_that_create_the_file_together(store):
    command = [sys.executable, "-c", FIRST_OPEN, str(store.path)]
    started = [
        subprocess.Popen([*command, name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for name in "ab"
    ]
    for process in started:
        assert process.stdout.readline() == "ready\n"
    for process in started:
        process.stdin.write("go\n")
        process.stdin.flush()
    for process in started:
        process.communicate(timeout=60)
    assert [process.returncode for process in started] == [0, 0]
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 40


# --- the latest answers, and polls --------------------------------------------------------------------


def test_a_snapshot_comes_back_whole_and_feeds_the_history(store):
    assert store.snapshot() is None
    store.save_snapshot(snapshot())
    store.save_snapshot(snapshot())  # the same one again adds nothing
    assert store.snapshot() == snapshot()
    assert store.history("k1", NOW) == {1: [(START, 225.0)], 2: [(START, 212.0)]}
    assert store.drive_history("k1", NOW) == (drive(),)


def test_the_slower_of_two_fetches_does_not_win(store, clock):
    store.save_snapshot(snapshot(NOW, 250.0))
    store.save_snapshot(snapshot(NOW - HOUR, 200.0))
    assert store.snapshot().fetched_at == NOW
    clock.now -= 7200  # but a time in the future cannot be true
    store.save_snapshot(snapshot(NOW - 2 * HOUR, 200.0))
    assert store.snapshot().fetched_at == NOW - 2 * HOUR


def test_a_snapshot_this_version_cannot_read_is_no_snapshot(store):
    store.save_snapshot(snapshot())
    with store.write() as db:
        db.execute("UPDATE snapshot SET data = '{\"devices\": 1}'")
    assert store.snapshot() is None


def test_sessions_come_back_with_their_time(store):
    assert store.sessions() is None
    sessions = (Session(5, "Brisket", NOW - HOUR, None, ("7",)), Session(4, "Ribs", NOW - 9 * HOUR, NOW, ("7",)))
    store.save_sessions(sessions, NOW)
    assert store.sessions() == (sessions, NOW)


def test_a_poll_is_due_by_the_time_of_the_last_one(store, clock):
    assert store.last_poll("devices") is None
    assert store.claim_poll("devices", 60)
    assert not store.claim_poll("devices", 60)  # a second tracker
    clock.now += 50
    store.note_poll("devices")  # a tool fetched
    clock.now += 59
    assert not store.claim_poll("devices", 60)
    assert store.last_poll("devices") == NOW + timedelta(seconds=50)
    clock.now += 1
    assert store.claim_poll("devices", 60)


def test_each_drive_and_each_kind_has_its_own_time(store):
    assert store.claim_poll("drivelog", 120, "k1")
    assert store.claim_poll("drivelog", 120, "k2")
    assert store.claim_poll("sessions", 600)
    assert not store.claim_poll("drivelog", 120, "k1")


def test_a_poll_in_the_future_is_due(store, clock):
    store.note_poll("devices")
    clock.now -= 3600
    assert store.last_poll("devices") is None
    assert store.claim_poll("devices", 60)
    assert not store.claim_poll("devices", 60)


def test_all_the_poll_times_in_one_look(store, clock):
    store.note_poll("sessions")
    store.note_poll("drivelog", "k1")
    clock.now += 100
    store.note_poll("devices")
    clock.now -= 50  # the clock was set back, so that last one cannot be true
    assert store.last_polls() == {("sessions", ""): NOW, ("drivelog", "k1"): NOW}


def test_the_tracker_leaves_a_sign_of_life(store):
    assert store.tracker_seen() is None
    store.note_tracker()
    assert store.tracker_seen() == NOW
    assert store.tracker_every() is None
    store.note_tracker(300)
    assert store.tracker_every() == 300


def test_a_single_value_can_be_removed(store):
    store.set_meta("a", "b")
    store.set_meta("a", None)
    assert store.get_meta("a") is None


# --- history --------------------------------------------------------------------------------------------


def test_a_backfill_joins_what_is_there(store, monkeypatch):
    monkeypatch.setattr(store_module, "_BATCH", 3)
    store.add_readings("k1", 1, [(START + 10, 201.0)], "cloud")
    store.add_readings("k1", 1, [(START + i, 100.0 + i) for i in range(0, 50, 5)], "chart")
    store.add_readings("k2", 1, [(START, 70.0)], "cloud")
    points = store.history("k1", NOW)[1]
    assert [at - START for at, _ in points] == list(range(0, 50, 5))
    assert points[2] == (START + 10, 201.0)  # the first one stays
    since, until = NOW + timedelta(seconds=5), NOW + timedelta(seconds=15)
    assert store.history("k1", since, until) == {1: points[1:4]}


def test_the_drives_history(store):
    later = NOW + timedelta(minutes=2)
    store.add_drive("k1", [drive(later, 30.0), drive(NOW, 20.0), drive(None)])
    assert store.drive_history("k1", NOW) == (drive(NOW, 20.0), drive(later, 30.0))
    assert store.drive_history("k1", NOW, NOW) == (drive(NOW, 20.0),)
    assert store.latest_drive("k1") == drive(later, 30.0)
    assert store.latest_drive("k2") is None


def test_a_time_without_a_zone_is_refused(store):
    with pytest.raises(ValueError):
        store.history("k1", datetime(2026, 1, 1))


# --- targets ----------------------------------------------------------------------------------------------


def test_a_target_waits_for_its_cook_and_ends_with_it(store, clock):
    waiting = Target("k1", 2, 203.0, "F", "brisket", NOW)
    store.save_target(waiting)
    assert store.targets("k1") == (waiting,)
    store.bind_targets("k1", NOW + HOUR)
    (bound,) = store.targets("k1")
    assert bound.cook_started == NOW + HOUR
    store.bind_targets("k1", NOW + 9 * HOUR)  # it already has a cook
    assert store.targets("k1") == (bound,)

    clock.now += 86400
    store.end_target(bound)
    assert store.targets("k1") == ()
    (ended,) = store.take_ended_targets("k1")
    assert (ended.value, ended.ended) == (203.0, NOW + 24 * HOUR)
    assert store.take_ended_targets("k1") == ()


def test_ending_an_old_target_leaves_a_new_one(store):
    old = Target("k1", 2, 203.0, "F", None, NOW)
    store.save_target(old)
    new = Target("k1", 2, 95.0, "C", None, NOW + HOUR)
    store.save_target(new)
    store.end_target(old)
    assert store.targets("k1") == (new,)


def test_clearing_a_target(store):
    store.save_target(Target("k1", 2, 203.0, "F", None, NOW))
    assert not store.clear_target("k1", 1)
    assert store.clear_target("k1", 2)
    assert store.targets("k1") == ()


# --- finished cooks -----------------------------------------------------------------------------------------


def cook(started: datetime, title: str = "Brisket") -> Cook:
    ended = started + 10 * HOUR
    return Cook(title, "k1", started, ended, (Session(5, title, started, ended, ("7",)),))


def test_a_finished_cook_is_kept_with_its_chart(store):
    series = (Series("k1", "Pit", 1, "probe", [(START, 225.0), (START + 60, 226.5)]),)
    store.save_cook(cook(NOW), series, {"pit": {"mean": 225.7}})
    found = store.cook("k1", NOW)
    assert (found.cook, found.statistics) == (cook(NOW), {"pit": {"mean": 225.7}})
    assert [(s.label, [tuple(p) for p in s.points]) for s in found.series] == [
        ("Pit", [(START, 225.0), (START + 60, 226.5)])
    ]
    assert store.cook("k1", NOW + HOUR) is None


def test_the_alerts_of_a_finished_cook_are_kept_and_an_older_cook_has_none(store):
    alerts = (KeptAlert("Brisket", 2, 203.0, "chart"),)
    store.save_cook(cook(NOW), (), None, alerts)
    assert store.cook("k1", NOW).alerts == alerts
    with store.write() as db:
        db.execute("UPDATE cooks SET data = json_remove(data, '$.alerts')")
    assert store.cook("k1", NOW).alerts == ()


def test_a_snapshot_from_before_alert_numbers_still_loads(store):
    store.save_snapshot(snapshot())
    with store.write() as db:
        for number in range(3):
            db.execute(f"UPDATE snapshot SET data = json_remove(data, '$.devices[0].channels[{number}].alert_number')")
    with store.read() as db:
        assert "alert_number" not in db.execute("SELECT data FROM snapshot").fetchone()[0]
    assert store.snapshot() == snapshot()


def test_cooks_are_newest_first(store):
    for days, title in ((2, "Ribs"), (1, "Brisket"), (3, "Pork")):
        store.save_cook(cook(NOW - timedelta(days=days), title), ())
    assert [c.cook.title for c in store.cooks()] == ["Brisket", "Ribs", "Pork"]
    assert [c.cook.title for c in store.cooks(limit=1)] == ["Brisket"]


# --- discovery -----------------------------------------------------------------------------------------------


def test_discovery_topics_are_remembered_until_forgotten(store):
    probe = DiscoveryTopic("homeassistant/sensor/k1_1/config", "k1", 1, "fireboard")
    tracker = DiscoveryTopic("homeassistant/binary_sensor/tracker/config", None, None, "fireboard")
    store.save_discovery([probe, tracker])
    store.save_discovery([probe])
    assert store.discovery() == (tracker, probe)
    store.forget_discovery([probe.topic])
    assert store.discovery() == (tracker,)


# --- the Drive ------------------------------------------------------------------------------------------------


def check(store: Store, lock: store_module.DriveLock) -> None:
    with store.write() as db:
        store.drive_guard(lock)(db)


def test_one_target_change_at_a_time(store, clock):
    lock = store.take_drive_lock("k1")
    check(store, lock)
    assert store.take_drive_lock("k2") is None
    store.release_drive_lock(lock)
    assert store.take_drive_lock("k2") is not None


def test_the_lock_expires_and_its_old_holder_may_not_write(store, clock):
    old = store.take_drive_lock("k1")
    clock.now += 149
    assert store.take_drive_lock("k1") is None
    check(store, old)
    clock.now += 1
    with pytest.raises(DriveLockLost):
        check(store, old)
    new = store.take_drive_lock("k1")
    with pytest.raises(DriveLockLost):
        check(store, old)
    store.release_drive_lock(old)
    check(store, new)


def test_a_lock_from_the_future_still_expires(store, clock):
    store.take_drive_lock("k1")
    clock.now -= 3600
    assert store.take_drive_lock("k1") is None
    clock.now += 150
    assert store.take_drive_lock("k1") is not None


@pytest.mark.parametrize(("device", "stops"), [("k1", True), (None, True), ("k2", False)])
def test_off_stops_the_change_that_is_running(store, clock, device, stops):
    store.record_off("k1")  # before the change: it does not count
    lock = store.take_drive_lock("k1")
    assert not store.off_since(lock)
    clock.now -= 3600  # the order counts, not the clock
    store.record_off(device)
    assert store.off_since(lock) is stops
    if stops:
        with pytest.raises(SupersededByOff):
            check(store, lock)
    else:
        check(store, lock)


def test_how_far_the_last_change_got(store, clock):
    assert (store.last_change(), store.last_off()) == (None, None)
    store.record_change(DriveChange("k1", "egg", 250.0, "F", "channel sent"))
    clock.now += 20
    store.record_change(DriveChange("k1", "egg", 250.0, "F", "target sent", "confirmed"))
    store.record_off(None)
    assert store.last_change() == DriveChange(
        "k1", "egg", 250.0, "F", "target sent", "confirmed", NOW + timedelta(seconds=20)
    )
    assert store.last_off() == (NOW + timedelta(seconds=20), None)


# --- pruning ----------------------------------------------------------------------------------------------------


def test_pruning_by_age(store, clock):
    store.save_snapshot(snapshot())
    store.save_target(Target("k1", 2, 203.0, "F", None, NOW))
    store.end_target(store.targets("k1")[0])
    store.save_target(Target("k1", 1, 225.0, "F", None, NOW))
    clock.now += 7 * 86400
    store.prune()
    assert (len(store.history("k1", NOW)), len(store.drive_history("k1", NOW))) == (2, 1)
    clock.now += 1
    store.prune()
    assert (store.history("k1", NOW), store.drive_history("k1", NOW)) == ({}, ())
    assert store.take_ended_targets("k1") == ()
    assert len(store.targets("k1")) == 1  # one in force has no age
    assert store.snapshot() is not None


def test_pruning_by_count(store, monkeypatch):
    monkeypatch.setattr(store_module, "KEEP_COOKS", 2)
    monkeypatch.setattr(store_module, "KEEP_DRIVE_EVENTS", 3)
    for day in range(4):
        store.save_cook(cook(NOW + timedelta(days=day), f"Cook {day}"), ())
    store.record_off("k1")
    for step in range(5):
        store.record_change(DriveChange("k1", "egg", 250.0, "F", str(step)))
    store.prune()
    assert [c.cook.title for c in store.cooks()] == ["Cook 3", "Cook 2"]
    assert store.last_off() == (NOW, "k1")
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM drive_events").fetchone()[0] == 4
