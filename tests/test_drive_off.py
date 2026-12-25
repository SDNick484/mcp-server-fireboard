"""Off: it is recorded and then sent, whatever else is broken, old, used up, or running."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from mcp import Client

from fireboard_mcp import app, drive, reads, server
from fireboard_mcp.models import Device
from fireboard_mcp.remote import DEFAULT_AUTOMATION_TIERS
from fireboard_mcp.store import StateUnavailable, Store

from .drive_kit import MQ, Run, preparer, runner
from .test_remote import automation_cfg, http_client, running, service_token

pytestmark = pytest.mark.anyio

OFF = {"t": "fan", "setpoint": "0"}


@pytest.fixture
def run(monkeypatch, config_dir) -> Run:
    return runner(monkeypatch, config_dir)


def requests(on: Any) -> list[str]:
    return [path.rsplit("/", 1)[-1] for _, path in on.sim.requests]


# --- it is sent ---------------------------------------------------------------------------------


async def test_off_is_recorded_first_then_sent_and_read_back(run):
    recorded = []

    async def hook(name: str) -> None:
        if name == "before mq.json":
            recorded.append(on.store.last_off())

    async with run() as on:
        await on.stored()
        on.hook = hook
        result = await on.off()
        assert on.bodies() == [OFF] and on.waits == [20] and not on.running()
    assert recorded[0] is not None
    assert (result["outcome"], result["code"], result["api_calls_used"]) == ("confirmed", None, 2)
    assert (result["device"], result["readback"]["setpoint"]) == ("Backyard", 0)
    assert "told to stop" in result["message"] and "still hot" in result["message"]


async def test_old_data_no_profile_and_no_stored_list_do_not_stop_it(run):
    async with run(cookers={}) as on:
        assert (await on.off())["outcome"] == "confirmed"  # nothing stored: the list is fetched
        assert requests(on)[:2] == ["devices.json", MQ]
    async with run(cookers={}) as on:
        await on.stored()
        on.sim.advance(hours=2)
        assert (await on.off())["outcome"] == "confirmed"  # an old list with one device will do
        assert requests(on)[:2] == ["devices.json", MQ]


async def test_an_unreadable_stored_list_is_fetched_again(run):
    async with run() as on:
        await on.stored()
        with on.store.write() as db:
            db.execute("UPDATE snapshot SET data = '{}'")
        assert (await on.off())["outcome"] == "confirmed"


async def test_a_broken_state_file_does_not_stop_it(run, config_dir):
    async with run() as on:
        (config_dir / "state.db").write_bytes(b"not a database, " * 100)
        result = await on.off()
        assert on.bodies() == [OFF]
        await on.settled()
    assert result["outcome"] == "sent_unconfirmed" and "nothing could be read back" in result["message"]
    assert "could not be recorded" in result["notes"][0]


async def test_a_state_file_that_hangs_does_not_hold_it_up(run, monkeypatch):
    monkeypatch.setattr(drive, "OFF_LEDGER_S", 0.02)

    async with run() as on:
        await on.stored()
        read = Store.snapshot
        released = asyncio.Event()
        loop = asyncio.get_running_loop()

        def hangs(self: Store) -> Any:
            asyncio.run_coroutine_threadsafe(released.wait(), loop).result(5)
            return read(self)

        monkeypatch.setattr(Store, "snapshot", hangs)
        result = await on.off()
        released.set()
        assert on.bodies() == [OFF] and result["outcome"] in ("confirmed", "sent_unconfirmed")


async def test_a_full_budget_does_not_stop_it_and_is_not_used_for_the_readback(run):
    async with run() as on:
        await on.stored()
        for _ in range(14):
            await app.get_source().client.budget.spend("write")
        result = await on.off()
        assert result["outcome"] == "sent_unconfirmed" and on.bodies() == [OFF]
        assert on.waits == [] and result["api_calls_used"] == 1  # and no wait for a readback that cannot be made
        assert (await on.off())["outcome"] == "sent_unconfirmed"  # the person may repeat it once
        third = await on.off()
        assert third["code"] == "over_budget" and third["retry_after_seconds"] and drive.BY_HAND in third["message"]


async def test_a_token_that_was_refused_before_is_still_tried(run):
    async with run() as on:
        await on.stored()
        on.sim.fail(401)
        await reads.current(max_age_s=0)
        assert (await reads.current(max_age_s=0))[1].failure.code == "auth_failed"
        assert (await on.off())["outcome"] == "confirmed"


async def test_a_refusal_of_the_token_is_told(run):
    async with run() as on:
        await on.stored()
        on.sim.token = "another"
        result = await on.off()
    assert (result["outcome"], result["code"]) == ("refused", "rejected") and "token" in result["message"]
    assert drive.BY_HAND in result["message"]


# --- once more only when nothing left -----------------------------------------------------------


@pytest.mark.parametrize(("failures", "outcome"), [(1, "confirmed"), (2, "refused")])
async def test_one_retry_after_a_connection_that_never_opened(run, failures, outcome):
    async with run() as on:
        await on.stored()
        on.sim.fail(httpx2.ConnectError("x"), path=MQ, times=failures)
        result = await on.off()
        assert result["outcome"] == outcome and on.sending == 2
        assert result["code"] == (None if outcome == "confirmed" else "unreachable")


async def test_the_list_is_also_asked_for_twice_only_after_no_connection(run):
    async with run() as on:
        on.sim.fail(httpx2.ConnectError("x"), path="devices.json")
        assert (await on.off())["outcome"] == "confirmed"
    async with run() as on:
        on.sim.fail(503, path="devices.json")
        result = await on.off()
        assert result["code"] == "unreachable" and requests(on) == ["devices.json"]


@pytest.mark.parametrize("fault", [httpx2.ReadTimeout("x"), httpx2.RemoteProtocolError("x"), 503])
async def test_a_lost_answer_is_unknown_and_not_retried(run, fault):
    async with run() as on:
        await on.stored()
        on.sim.fail(fault, path=MQ)
        result = await on.off()
        assert (result["outcome"], on.sending) == ("unknown", 1)
    assert "may still be running" in result["message"] and drive.BY_HAND in result["message"]


# --- during a block -----------------------------------------------------------------------------


async def test_during_a_block_one_attempt_a_minute_and_an_accepted_one_ends_it(run):
    async with run() as on:
        await on.stored()
        budget = app.get_source().client.budget
        await budget.block(None)
        on.sim.fail(429, path=MQ, times=2)
        first = await on.off()
        assert (first["code"], first["retry_after_seconds"], on.sending) == ("rate_limited", 60, 1)
        assert "in 60 seconds" in first["message"] and drive.BY_HAND in first["message"]
        on.sim.advance(20)
        early = await on.off()
        assert (early["code"], early["retry_after_seconds"], on.sending) == ("rate_limited", 40, 1)
        on.sim.advance(40)
        assert (await on.off())["code"] == "rate_limited" and on.sending == 2
        on.sim.advance(60)
        accepted = await on.off()
        assert accepted["outcome"] == "sent_unconfirmed" and "unplug it" in accepted["message"]
        assert on.waits == [] and accepted["api_calls_used"] == 1  # never a readback
        assert (await budget.state()).blocked_until is None and on.bodies() == [OFF]


async def test_a_429_that_begins_the_block_says_when_to_ask_again(run):
    async with run() as on:
        await on.stored()
        on.sim.fail(429, path=MQ)
        result = await on.off()
    assert (result["code"], result["retry_after_seconds"]) == ("rate_limited", 60)


async def test_a_lost_answer_during_a_block_says_when_to_ask_again(run):
    async with run() as on:
        await on.stored()
        await app.get_source().client.budget.block(None)
        on.sim.fail(httpx2.ReadTimeout("x"), path=MQ)
        result = await on.off()
    assert (result["outcome"], result["retry_after_seconds"]) == ("unknown", 60)
    assert "ask again in 60 seconds" in result["message"]


# --- which device -------------------------------------------------------------------------------


async def test_the_only_active_drive_is_found_in_fresh_data_only(run):
    async with run("two-devices") as on:
        await on.stored()
        both = await on.off()
        assert both["code"] == "ambiguous_device" and both["choices"] == ["Backyard", "Patio"]
        assert on.sending == 0 and on.store.last_off()[1] is None  # and a target change stops all the same
        assert (await on.off("patio"))["device"] == "Patio"
        await on.stored()
        assert (await on.off())["device"] == "Backyard"
        await on.off("Patio")
        on.sim.advance(121)
        assert (await on.off())["code"] == "ambiguous_device"


async def test_one_old_or_silent_device_makes_it_uncertain(run):
    async with run("two-devices") as on:
        await on.off("Patio")
        await on.stored()
        snapshot = on.store.snapshot()
        silent = replace(
            snapshot.devices[1],
            drive=None,
            channels=tuple(replace(c, reading=None) for c in snapshot.devices[1].channels),
        )
        with on.store.write() as db:
            db.execute("DELETE FROM drive")
        on.store.save_snapshot(replace(snapshot, devices=(snapshot.devices[0], silent)))
        result = await on.off()  # its fan may be running while its WiFi is down
        assert result["code"] == "ambiguous_device" and on.bodies() == [OFF]


async def test_a_name_is_matched_exactly_or_not_at_all(run):
    async with run("same-title") as on:
        await on.stored()
        unknown, shared = await on.off("Backyrd"), await on.off("Backyard")
        assert (unknown["code"], shared["code"], on.sending) == ("unknown_device", "ambiguous_device", 0)
        assert (await on.off(shared["choices"][1]))["device_key"] == shared["choices"][1]


async def test_a_name_that_an_old_list_lacks_is_looked_up_again(run):
    async with run("two-devices") as on:
        await on.stored()
        snapshot = on.store.snapshot()
        on.sim.advance(121)
        on.store.save_snapshot(replace(snapshot, devices=snapshot.devices[:1]))
        assert (await on.off("Patio"))["outcome"] == "confirmed"


# --- what it says -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "words"),
    [
        ({"ignore": True}, "does not report that it stopped"),
        ({"wrong": True}, "does not report that it stopped"),
        ({"apply_after": 40.0}, "does not report that it stopped"),
        ({"silent_when_idle": True}, "idle Drive may do"),
    ],
)
async def test_an_off_that_is_not_seen_is_not_confirmed(run, fault, words):
    async with run() as on:
        await on.stored()
        for name, value in fault.items():
            setattr(on.sim.drive, name, value)
        result = await on.off()
    assert result["outcome"] == "sent_unconfirmed" and words in result["message"]
    assert "unplug it" in result["message"] and "still hot" in result["message"]


async def test_a_setpoint_of_0_with_a_fan_that_turns_is_not_stopped(run):
    async with run() as on:
        await on.off()
        stopped: Device = (await on.stored()).drive
        assert drive._stopped(stopped)
        assert not drive._stopped(replace(stopped, output_raw=0.4))
        assert not drive._stopped(replace(stopped, output_raw=None))
        assert not drive._stopped(replace(stopped, mode="manual"))
        assert not drive._stopped(replace(stopped, setpoint=None))


async def test_writes_off_no_token_and_a_dry_run_send_and_record_nothing(run, monkeypatch):
    async with run(writes=False) as on:
        assert (await on.off())["code"] == "writes_disabled"
        assert on.sim.requests == [] and on.store.last_off() is None
    async with run() as on:
        source = app.get_source()
        source.client.settings = replace(source.client.settings, token=None)
        assert (await on.off())["code"] == "not_configured" and on.sim.requests == []
    async with run(dry_run=True) as on:
        await on.stored()
        result = await on.off()
        assert result["outcome"] == "dry_run" and result["bodies"][0]["payload"]["setpoint"] == "0"
        assert on.sending == 0 and on.store.last_off() is None


# --- off does not depend on its caller, or on being recorded at once ----------------------------


async def test_a_caller_that_gives_up_does_not_take_off_back(run):
    async with run() as on:
        await on.stored()
        caller = asyncio.ensure_future(on.off())

        async def hook(name: str) -> None:
            if name == "before mq.json":
                caller.cancel()
                await asyncio.sleep(0)

        on.hook = hook
        await asyncio.wait({caller})
        await on.settled()
        assert caller.cancelled() and on.bodies() == [OFF]
        assert requests(on) == ["devices.json", MQ]  # nobody is left to read it back for


async def test_an_off_that_could_not_be_recorded_is_recorded_as_soon_as_it_can(run, monkeypatch):
    record, tries = Store.record_off, []

    def sometimes(self: Store, device_key: str | None = None) -> None:
        tries.append(device_key)
        if len(tries) < 4:
            raise StateUnavailable
        record(self, device_key)

    async with run() as on:
        await on.stored()
        monkeypatch.setattr(Store, "record_off", sometimes)
        await on.off("Backyard")
        await on.settled()
        key = on.store.snapshot().devices[0].key
        assert tries == [key] * 4 and on.store.last_off()[1] == key


async def test_it_does_not_wait_for_a_target_change(run):
    async with run() as on:
        await on.stored()
        assert on.store.take_drive_lock("another") is not None
        assert (await on.off())["outcome"] == "confirmed"


# --- who may call it ----------------------------------------------------------------------------


async def test_an_automated_caller_can_turn_it_off_and_cannot_set_a_target(monkeypatch, config_dir):
    """With the default tiers, over HTTP, with a service token."""
    on = preparer(monkeypatch, config_dir)()
    assert automation_cfg().automation_tiers == DEFAULT_AUTOMATION_TIERS
    async with running(automation_cfg(), [], server=server.mcp) as base, http_client(base, service_token()) as client:
        refused = await client.call_tool("fireboard_set_drive_target", {"target": 250, "unit": "F"})
        assert refused.is_error and "needs a person" in refused.content[0].text and on.sim.requests == []
        off = await client.call_tool("fireboard_drive_off", {})
        assert off.structured_content["outcome"] == "confirmed" and on.bodies() == [OFF]


async def test_a_person_in_process_can_do_both(monkeypatch, config_dir):
    on = preparer(monkeypatch, config_dir)()
    async with Client(server.mcp) as client:
        for name, arguments in (
            ("set_drive_target", {"target": 275, "unit": "F"}),
            ("drive_off", {"device": "backyard"}),
        ):
            result = await client.call_tool(f"fireboard_{name}", arguments)
            assert result.structured_content["outcome"] == "confirmed"
    assert not on.running()
