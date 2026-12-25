"""The cloud source: what it fetches, when the Drive's own log is worth a call, and what it saves."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest

from fireboard_mcp import source as source_module
from fireboard_mcp.api import FireBoardClient
from fireboard_mcp.budget import Budget
from fireboard_mcp.config import Settings
from fireboard_mcp.errors import FireBoardError
from fireboard_mcp.models import Channel, Device, Drive, Reading
from fireboard_mcp.source import CloudSource, drivelog_needed
from fireboard_mcp.store import Store

from .fake_cloud import TOKEN, UUID, FakeCloud, payload

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 1, 2, 3, 5, 0, tzinfo=UTC)  # the fixtures' readings are 55 seconds old
DEVICES = "/api/v1/devices.json"
DRIVELOG = f"/api/v1/devices/{UUID}/drivelog.json"
SESSIONS = "/api/v1/sessions.json"


@pytest.fixture
def cloud() -> FakeCloud:
    cloud = FakeCloud()
    cloud.answers = {
        DEVICES: httpx2.Response(200, json=payload("devices_six_f")),
        DRIVELOG: httpx2.Response(200, json=payload("drivelog_string_mode")),
        SESSIONS: httpx2.Response(200, json=payload("sessions_numeric_ids")),
    }
    return cloud


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db", NOW.timestamp)


@pytest.fixture
def source(cloud: FakeCloud, store: Store) -> CloudSource:
    return CloudSource(FireBoardClient(Settings(token=TOKEN), Budget(store), cloud.transport))


def reading(value: float, age: float) -> Reading:
    return Reading(value, "F", NOW - timedelta(seconds=age), "cloud")


def device(drive: Drive | None, age: float = 10) -> Device:
    channels = (Channel(1, "Pit", True, reading(225, age), None),)
    return Device(UUID, "a1b2c3d4", "Backyard", "FBX2D", 101, channels, drive, None)


def drive(age: float | None, mode: str = "auto", output: float | None = 0.4, setpoint: float | None = 225) -> Drive:
    return Drive(
        output_percent=None,
        output_raw=output,
        setpoint=None if setpoint is None else reading(setpoint, age or 0),
        channel=1,
        mode=mode,
        mode_raw=mode,
        lid_paused=False,
        observed_at=None if age is None else NOW - timedelta(seconds=age),
    )


# --- the snapshot -------------------------------------------------------------------------------------


async def test_a_snapshot_is_one_call_and_is_saved(source, store, cloud):
    snapshot = await source.snapshot("poll")
    assert cloud.sent == [("GET", DEVICES)]
    assert (snapshot.source, snapshot.fetched_at) == ("cloud", NOW)
    assert snapshot.devices[0].title == "Backyard" and snapshot.devices[0].uuid == UUID
    assert store.snapshot() == snapshot
    assert store.last_poll("devices") == NOW
    assert store.history(snapshot.devices[0].key, NOW - timedelta(hours=1))[1][0][1] == 251.5
    assert TOKEN.encode() not in store.path.read_bytes()


@pytest.mark.parametrize("answer", [{}, None, "x", [{"title": "no uuid"}], [1, 2]])
async def test_an_answer_nothing_can_be_read_from_keeps_the_stored_list(source, store, cloud, answer):
    before = await source.snapshot("poll")
    cloud.answers[DEVICES] = httpx2.Response(200, content=json.dumps(answer))
    with pytest.raises(FireBoardError) as refused:
        await source.snapshot("poll")
    assert refused.value.code == "bad_response"
    assert store.snapshot() == before


async def test_an_account_with_no_devices_is_an_answer(source, cloud):
    cloud.answers[DEVICES] = httpx2.Response(200, json=[])
    assert (await source.snapshot("read")).devices == ()


async def test_one_bad_device_does_not_hide_the_others(source, cloud):
    cloud.answers[DEVICES] = httpx2.Response(200, json=[None, *payload("devices_six_f")])
    snapshot = await source.snapshot("read")
    assert len(snapshot.devices) == 1 and len(snapshot.problems) == 1


async def test_what_cannot_be_saved_is_still_returned(source, store, caplog):
    store.path.write_bytes(b"not a database, and long enough to be one" * 100)
    assert (await source.snapshot("off")).devices[0].uuid == UUID
    assert "could not be saved" in caplog.text


async def test_a_reserved_call_can_be_used(source, cloud):
    async with source.client.budget.reserve("write", 2) as reservation:
        found = await source.snapshot("write", spend=reservation.spend)
        await source.drive(found.devices[0], "write", force=True, spend=reservation.spend)
        assert reservation.left == 0
    assert (await source.client.budget.state()).used == 2


# --- the Drive ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nested", "reported", "needed"),
    [
        (drive(89), 10, False),
        (drive(90), 10, False),
        (drive(91), 10, True),
        (drive(None), 10, True),  # of unknown age
        (drive(91), 300, True),
        (drive(91), 301, False),  # the device itself is off
        (None, 10, False),  # no Drive, or an idle one
        (drive(91, "off"), 10, False),
        (drive(91, "manual", 0, None), 10, True),
        (drive(91, "unknown", 0, None), 10, False),
        (drive(91, "unknown", None, 0), 10, False),
        (drive(91, "unknown", 0, 225), 10, True),
        (drive(91, "unknown", 0.1, None), 10, True),
    ],
)
async def test_the_drive_log_is_fetched_only_when_it_says_more(source, cloud, nested, reported, needed):
    # ASSUMPTION F-DRIVE-NESTED: with a fresh nested log there is never a second call.
    it = device(nested, reported)
    assert drivelog_needed(it, NOW) is needed
    found = await source.drive(it, "poll")
    assert cloud.sent == ([("GET", DRIVELOG)] if needed else [])
    assert needed or found is nested


async def test_a_fetched_drive_log_is_saved(source, store):
    found = await source.drive(device(drive(500)), "poll")
    assert found is not None and (found.mode, found.output_percent) == ("auto", 50)
    assert store.latest_drive("a1b2c3d4") == found
    assert store.last_poll("drivelog", "a1b2c3d4") == NOW


async def test_a_readback_always_asks(source, cloud):
    await source.drive(device(drive(1)), "read", force=True)
    await source.drive(device(None), "read", force=True)
    assert cloud.sent == [("GET", DRIVELOG)] * 2


@pytest.mark.parametrize("answer", [{}, None])
async def test_an_empty_drive_log_is_no_drive(source, store, cloud, answer):
    cloud.answers[DRIVELOG] = httpx2.Response(200, content=json.dumps(answer))
    assert await source.drive(device(drive(500)), "poll") is None
    assert store.latest_drive("a1b2c3d4") is None
    assert store.last_poll("drivelog", "a1b2c3d4") == NOW


async def test_a_drive_log_that_is_not_an_object(source, cloud):
    cloud.answers[DRIVELOG] = httpx2.Response(200, json=[1])
    with pytest.raises(FireBoardError) as refused:
        await source.drive(device(drive(500)), "poll")
    assert refused.value.code == "bad_response"


# --- sessions and charts --------------------------------------------------------------------------------------


async def test_sessions_are_saved(source, store):
    sessions = await source.sessions("poll")
    assert sessions and store.sessions() == (sessions, NOW)
    assert store.last_poll("sessions") == NOW


async def test_a_session_list_nothing_can_be_read_from_is_not_saved(source, store, cloud):
    before = await source.sessions("poll")
    for answer in ({"detail": "x"}, [{"title": "no id"}]):
        cloud.answers[SESSIONS] = httpx2.Response(200, json=answer)
        with pytest.raises(FireBoardError) as refused:
            await source.sessions("poll")
        assert refused.value.code == "bad_response"
    stored = store.sessions()
    assert stored is not None and stored[0] == before


async def test_a_chart_asks_for_the_drive_and_uses_the_stored_devices(source, cloud):
    key = (await source.snapshot("read")).devices[0].key
    cloud.answers["/api/v1/sessions/7/chart.json"] = httpx2.Response(
        200, json=[{"device": 101, "label": "Pit", "degreetype": 2, "x": [NOW.timestamp()], "y": [225]}]
    )
    (series,) = await source.chart(7, "read")
    assert cloud.sent[-1] == ("GET", "/api/v1/sessions/7/chart.json?drive=1")
    assert (series.device_key, series.label, len(series.points)) == (key, "Pit", 1)


async def test_a_chart_that_is_not_a_list(source, cloud):
    cloud.answers[""] = httpx2.Response(200, json={"detail": "marker-text"})
    with pytest.raises(FireBoardError) as refused:
        await source.chart(7, "read")
    assert refused.value.code == "bad_response" and "marker" not in str(refused.value)


async def test_nothing_secret_is_saved_or_logged(source, store, cloud, caplog):
    cloud.answers[DEVICES] = httpx2.Response(200, json=payload("devices_secrets"))
    await source.snapshot("read")
    stored = store.path.read_bytes().lower()
    assert b"marker" not in stored and "marker" not in caplog.text.lower()


def test_the_protocol_is_met():
    source: source_module.TemperatureSource = CloudSource.__new__(CloudSource)
    assert source.name == "cloud"
