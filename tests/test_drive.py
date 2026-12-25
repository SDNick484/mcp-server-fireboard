"""Setting the pit target: every refusal first, then the sequence, and off or a caller that gives up at any point."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from mcp import Client

from fireboard_mcp import app, drive, server
from fireboard_mcp.sim import Simulator
from fireboard_mcp.store import StateUnavailable, Store

from .drive_kit import DRIVELOG, KAMADO, KETTLE, MQ, Points, Run, preparer, runner

pytestmark = pytest.mark.anyio

TWO = {
    "egg": {"type": "kamado", "channel": 1, "device": "Backyard"},
    "kettle": {"type": "kettle", "channel": 1, "device": "Patio"},
}


@pytest.fixture
def run(monkeypatch, config_dir) -> Run:
    return runner(monkeypatch, config_dir)


# --- the refusals, in the design's order. Each case has later problems too, so the order is tested.


async def block(on: Any) -> None:
    await app.get_source().client.budget.block(None)


async def use_up(on: Any) -> None:
    for _ in range(14):
        await app.get_source().client.budget.spend("write")


async def another_change(on: Any) -> None:
    assert on.store.take_drive_lock("another") is not None


REFUSALS: list[tuple[str, dict[str, Any], dict[str, Any], tuple[Any, ...]]] = [
    # code, the server, the arguments, what happens first
    ("writes_disabled", {"writes": False, "cookers": {}}, {"cooker": "nope", "target": 0}, ()),
    ("unknown_cooker", {"cookers": {}}, {"cooker": "nope", "device": "nope", "target": 0}, ()),
    ("unknown_cooker", {"cookers": KETTLE}, {"cooker": "kettl", "device": "nope", "target": 0}, ()),
    ("no_cooker_profile", {"cookers": {}}, {"device": "nope", "target": 0}, ()),
    ("ambiguous_cooker", {"cookers": TWO}, {"device": "nope", "target": 0}, ()),
    ("unknown_device", {"cookers": TWO}, {"cooker": "egg", "device": "Patoi", "target": 0}, ()),
    ("cooker_device_mismatch", {"cookers": TWO}, {"cooker": "egg", "device": "Patio", "target": 0}, ()),
    ("use_drive_off", {"at": "start"}, {"target": 0}, (another_change,)),
    ("use_drive_off", {"at": "start"}, {"target": 0, "unit": "C"}, (another_change,)),
    ("below_minimum", {"at": "start"}, {"target": 179}, (another_change,)),
    ("below_minimum", {"at": "start"}, {"target": -5}, (another_change,)),
    ("below_minimum", {"at": "start"}, {"target": -17.8, "unit": "C"}, (another_change,)),
    ("above_maximum", {"at": "start"}, {"target": 326}, (another_change,)),
    ("above_maximum", {"at": "start"}, {"target": 230, "unit": "C"}, (another_change,)),
    ("probe_stale", {"cook": "probe-unplugged", "at": "unplugged"}, {}, ()),
    ("unit_unverified", {"cook": "celsius", "at": "start"}, {"target": 325}, (another_change,)),
    ("step_too_large", {"at": "start"}, {"target": 325}, (another_change,)),
    ("busy", {}, {}, (another_change, block)),
    ("rate_limited", {}, {}, (use_up, block)),
    ("over_budget", {}, {}, (use_up,)),
]


@pytest.mark.parametrize(("code", "options", "arguments", "first"), REFUSALS, ids=[r[0] for r in REFUSALS])
async def test_each_refusal_sends_nothing(run, code, options, arguments, first):
    options = {"cook": "two-devices" if options.get("cookers") is TWO else "steady", **options}
    async with run(options.pop("cook"), **options) as on:
        await on.stored()
        for happen in first:
            await happen(on)
        result = await on.target(**arguments)
        assert (result["outcome"], result["code"]) == ("refused", code), result
        assert on.sending == 0 and on.sim.writes == []
    assert result["message"] and result["channel_command_sent"] is False
    assert result["target"] == arguments.get("target", 275) and result["unit"] == arguments.get("unit", "F")
    assert "does not watch the fire" in result["notice"]


async def test_the_refusal_table_covers_the_design_in_its_order():
    design = (
        "writes_disabled unknown_cooker no_cooker_profile ambiguous_cooker unknown_device cooker_device_mismatch "
        "use_drive_off below_minimum above_maximum probe_stale unit_unverified step_too_large busy rate_limited "
        "over_budget"
    )
    assert list(dict.fromkeys(code for code, *_ in REFUSALS)) == design.split()


async def test_a_refusal_that_needs_no_new_data_makes_no_call_at_all(run):
    async with run(at="start") as on:
        await on.stored()
        calls = len(on.sim.requests)
        assert (await on.target(325))["code"] == "step_too_large"
        assert (await on.target(100))["code"] == "below_minimum"
        assert len(on.sim.requests) == calls


async def test_no_token_is_a_refusal(run, monkeypatch):
    async with run() as on:
        source = app.get_source()
        source.client.settings = replace(source.client.settings, token=None)
        monkeypatch.setattr(app, "_settings", source.client.settings)
        assert (await on.target())["code"] == "not_configured"
        assert on.sim.requests == []


async def test_a_profile_without_a_device_never_reaches_one_of_several(run):
    async with run("two-devices") as on:
        for device in (None, "Backyard", "Patio"):
            result = await on.target(device=device)
            assert result["code"] == "ambiguous_device" and result["choices"] == ["Backyard", "Patio"]
        assert on.sending == 0


async def test_a_shared_title_is_never_guessed_between(run):
    cookers = {"kettle": {"type": "kettle", "channel": 1, "device": "Backyard"}}
    async with run("same-title", cookers=cookers) as on:
        result = await on.target()
        assert result["code"] == "ambiguous_device" and len(result["choices"]) == 2
        assert on.sending == 0


async def test_one_cookers_limits_never_reach_another_device(run):
    async with run("two-devices", at=600, cookers=TWO) as on:
        assert (await on.target(325, cooker="egg"))["code"] == "above_maximum"
        result = await on.target(250, cooker="Kettle")  # the patio's setpoint is 300: lowering it
        assert result["outcome"] == "confirmed", result
        assert [title for title, _ in on.sim.writes] == ["Patio"]


# --- the step limit -------------------------------------------------------------------------------


async def test_the_limit_cannot_be_walked_up_while_the_pit_is_cold(run):
    """The pit is near 180 with a setpoint of 250: asking again and again never gets past what 180 allows."""
    async with run(at="start", cookers=KAMADO) as on:
        for target in (260, 255, 251):
            result = await on.target(target)
            assert result["code"] == "step_too_large" and "first" in result["message"], result
        assert on.sending == 0
        assert (await on.target(225))["outcome"] == "confirmed"  # under the setpoint: lowering is allowed
        assert (await on.target(240))["code"] == "step_too_large"


async def test_the_step_is_measured_from_the_setpoint_once_the_pit_is_there(run):
    async with run(cookers=KAMADO) as on:  # the pit holds 250
        assert (await on.target(300))["outcome"] == "confirmed"
        on.sim.advance(minutes=5)
        # The pit is still at 250 and the setpoint is 300: the pit counts again.
        assert (await on.target(300))["outcome"] == "confirmed"


async def test_the_messages_say_how_far_the_pit_has_to_come(run):
    cookers = {"egg": {"type": "kamado", "channel": 2}}  # the brisket, near 40 F
    async with run(at="start", cookers=cookers) as on:
        result = await on.target(260)
    assert result["code"] == "step_too_large" and "210 F first" in result["message"]


@pytest.mark.parametrize(
    ("mode", "output", "allowed"), [("auto", 0.0, True), ("unknown", 0.5, True), ("unknown", 0.0, False)]
)
async def test_an_idle_drives_old_setpoint_does_not_make_a_cold_start_a_lowering(run, mode, output, allowed):
    async with run(at="start", cookers=KAMADO) as on:
        await on.stored()
        snapshot = on.store.snapshot()
        device = snapshot.devices[0]
        idle = replace(device.drive, mode=mode, output_raw=output)
        with on.store.write() as db:
            db.execute("DELETE FROM drive")
        on.store.save_snapshot(replace(snapshot, devices=(replace(device, drive=idle),)))
        result = await on.target(245)  # under the old setpoint of 250, and 65 over the pit
        assert (result["outcome"] == "confirmed") is allowed, result
        assert allowed or result["code"] == "step_too_large"


async def test_an_old_reading_is_fetched_again_and_then_checked(run):
    async with run(at=1800) as on:
        await on.stored()
        on.sim.advance(121)
        result = await on.target(275)
        assert result["outcome"] == "confirmed" and result["api_calls_used"] == 3
        on.sim.goto("holding")
        snapshot = on.store.snapshot()
        assert on.sim.clock() - snapshot.fetched_at.timestamp() > timedelta(minutes=2).total_seconds()


# --- the sequence ---------------------------------------------------------------------------------

FAR = {"egg": {"type": "kamado", "channel": 2}}  # the brisket's probe plays the pit, and the Drive follows channel 1
LATE = 8 * 3600  # when it is at 175 F
CHANNEL = {"cc": "2"}
OFF = {"t": "fan", "setpoint": "0"}


def fan(setpoint: int) -> dict[str, str]:
    return {"t": "fan", "setpoint": str(setpoint)}


def old_list(on: Any) -> None:
    """The stored reading is too old, so a change begins with a fetch: with another channel, the longest sequence."""
    on.sim.advance(121)


async def test_a_target_on_the_right_channel_is_one_write_and_one_readback(run):
    async with run() as on:
        await on.stored()
        result = await on.target(275)
        assert (result["outcome"], result["code"]) == ("confirmed", None)
        assert on.bodies() == [fan(275)] and on.waits == [20]
        await on.nothing_held()
    assert result["api_calls_used"] == 2 and result["channel_command_sent"] is False
    assert (result["target"], result["unit"], result["setpoint_f"]) == (275, "F", 275)
    assert (result["cooker"], result["channel"], result["device"]) == ("kettle", 1, "Backyard")
    assert "vents" in result["advice"]
    assert result["readback"]["setpoint"] == 275 and result["readback"]["after_command"] is True


async def test_another_channel_is_changed_and_verified_before_the_target(run):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        assert (await on.target(225))["api_calls_used"] == 4
        assert on.bodies() == [CHANNEL, fan(225)] and on.waits == [20, 20]
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        old_list(on)
        result = await on.target(225)
        assert (result["outcome"], result["api_calls_used"], result["channel_command_sent"]) == ("confirmed", 5, True)
        assert on.said == [drive._SAY[step] for step in drive.STEPS]
        assert [path.rsplit("/", 1)[-1] for _, path in on.sim.requests[1:]] == [
            "devices.json",
            MQ,
            "devices.json",
            MQ,
            "devices.json",
        ]


async def test_with_nothing_stored_the_list_is_fetched_first(run):
    async with run() as on:
        result = await on.target(275)
        assert result["outcome"] == "confirmed" and result["api_calls_used"] == 3


async def test_an_old_nested_log_means_the_drive_log_is_read(run):
    async with run() as on:
        on.sim.nested_log_age = 100
        await on.stored()
        assert (await on.target(275))["outcome"] == "confirmed"
        assert on.sim.requests[-1][1].endswith(DRIVELOG)


async def test_celsius_is_converted_and_both_numbers_are_told(run):
    async with run() as on:
        result = await on.target(135, "C")
        assert on.bodies() == [fan(275)]
    assert (result["target"], result["unit"], result["setpoint_f"]) == (135, "C", 275)
    assert "135 C (275 F)" in result["message"]


async def test_the_calls_are_set_aside_whole_or_not_at_all(run):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        for _ in range(11):
            await app.get_source().client.budget.spend("write")
        result = await on.target(225)  # needs 4, and 3 are left
        assert (result["code"], on.sending) == ("over_budget", 0) and result["retry_after_seconds"] > 200
        await on.nothing_held()


async def test_a_dry_run_checks_everything_and_shows_the_bodies(run):
    async with run(at=LATE, cookers=FAR, dry_run=True) as on:
        await on.stored()
        result = await on.target(225)
        assert result["outcome"] == "dry_run" and on.sending == 0
        assert [b["payload"] for b in result["bodies"]] == [
            {"request_type": "control", **CHANNEL},
            {"request_type": "control", **fan(225)},
        ]
        assert (await on.target(300))["code"] == "step_too_large"
        assert on.store.last_change() is None
        await on.nothing_held()
        await another_change(on)
        assert (await on.target(225))["code"] == "busy"


# --- what is not certain is not called certain ----------------------------------------------------


@pytest.mark.parametrize("fault", [{"ignore": True}, {"wrong": True}, {"apply_after": 40.0}, {"channel": 3}])
async def test_a_slow_ignored_or_wrong_target_is_not_confirmed(run, fault):
    async with run() as on:
        await on.stored()
        if "channel" in fault:

            async def someone_else(name: str) -> None:
                if name == "wait begins":
                    client = app.get_source().client
                    device = on.store.snapshot().devices[0]
                    await client.set_control_channel(device.uuid, 3, spend=lambda: client.budget.spend("write"))

            on.hook = someone_else
        for name, value in fault.items():
            setattr(on.sim.drive, name, value)
        result = await on.target(275)
        assert result["outcome"] == "sent_unconfirmed" and "fireboard_drive_off" in result["message"], result
        assert on.bodies().count(fan(275)) == 1
    shown = {"ignore": 250, "wrong": 300, "apply_after": 250, "channel": 275}[next(iter(fault))]
    assert result["readback"]["setpoint"] == shown


async def test_the_same_number_in_a_log_from_before_the_command_is_no_proof(run):
    async with run() as on:
        on.sim.nested_log_age = 60  # old, and still what a poll would accept
        await on.stored()
        result = await on.target(250)
        assert result["outcome"] == "sent_unconfirmed" and "older than the command" in result["message"]
        assert result["readback"]["setpoint"] == 250 and result["readback"]["after_command"] is False


@pytest.mark.parametrize("fault", [{"ignore": True}, {"wrong": True}, {"apply_after": 40.0}])
async def test_a_channel_that_cannot_be_verified_means_no_target(run, fault):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        for name, value in fault.items():
            setattr(on.sim.drive, name, value)
        result = await on.target(225)
        assert result["code"] == "channel_unverified" and on.bodies() == [CHANNEL]
        assert on.store.last_change().code == "channel_unverified" and on.store.last_change().channel_sent
    assert result["channel_command_sent"] is True and "already sent" in result["notes"][0]


async def test_an_idle_drive_that_reports_nothing_gets_no_first_target(run):
    async with run() as on:
        on.sim.drive.silent_when_idle = True
        await on.off()
        await on.stored()
        result = await on.target(250)
        assert result["code"] == "channel_unverified" and "on the device" in result["message"]
        assert fan(250) not in on.bodies()


async def test_a_probe_pulled_during_the_channel_change_means_no_target(run):
    async with run("probe-unplugged", at=2 * 3600 - 20) as on:
        client = app.get_source().client
        device = await on.stored()
        await client.set_control_channel(device.uuid, 2, spend=lambda: client.budget.spend("write"))
        on.sim.advance(10)
        await on.stored()
        result = await on.target(250)
        assert result["code"] == "probe_stale" and result["channel_command_sent"]
        assert on.bodies() == [CHANNEL, {"cc": "1"}]


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("fault", [httpx2.ReadTimeout("x"), httpx2.RemoteProtocolError("x"), 503])
async def test_a_lost_answer_is_unknown_and_nothing_is_sent_again(run, fault, applied):
    async with run() as on:
        await on.stored()
        on.sim.fail(fault, path=MQ, applied=applied)
        result = await on.target(275)
        assert (result["outcome"], result["code"], on.sending) == ("unknown", None, 1)
        assert "may or may not" in result["message"]
        assert on.store.last_change().outcome == "unknown"
        await on.nothing_held()


@pytest.mark.parametrize("which", ["channel", "target"])
@pytest.mark.parametrize(
    ("fault", "code"),
    [(400, "rejected"), (401, "rejected"), (429, "rate_limited"), (httpx2.ConnectError("x"), "unreachable")],
)
async def test_a_command_that_was_turned_down_is_refused_and_not_repeated(run, which, fault, code):
    async with run(at=LATE, cookers=FAR if which == "channel" else {"egg": {"type": "kamado", "channel": 1}}) as on:
        await on.stored()
        on.sim.fail(fault, path=MQ)
        result = await on.target(225)
        assert (result["outcome"], result["code"]) == ("refused", code), result
        assert on.sending == 1 and on.sim.writes == [] and result["channel_command_sent"] is False
        assert (result["retry_after_seconds"] == 300) is (code == "rate_limited")
        await on.nothing_held()


async def test_a_lost_answer_to_the_channel_command_means_no_target(run):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        on.sim.fail(httpx2.ReadTimeout("x"), path=MQ, applied=True)
        result = await on.target(225)
        assert result["code"] == "channel_unverified" and result["channel_command_sent"] and on.sending == 1


async def test_a_readback_that_fails_leaves_it_unconfirmed(run):
    async with run() as on:
        await on.stored()
        on.sim.fail(503, path="devices.json")
        result = await on.target(275)
        assert result["outcome"] == "sent_unconfirmed" and result["readback"] is None
        assert "unreachable" in result["notes"][0]


async def test_a_fault_of_our_own_after_the_target_left_is_unknown(run, monkeypatch):
    async def broken(*_: Any) -> None:
        raise RuntimeError("a bug")

    async with run() as on:
        await on.stored()
        monkeypatch.setattr(drive, "_read_back", broken)
        assert (await on.target(275))["outcome"] == "unknown"
        await on.nothing_held()


# --- what can go wrong between the steps ----------------------------------------------------------


def at_wait(on: Any, number: int, do: Any) -> None:
    async def hook(name: str) -> None:
        if name == "wait begins" and len(on.waits) == number:
            found = do()
            if asyncio.iscoroutine(found):
                await found

    on.hook = hook


async def test_two_changes_never_interleave(run):
    others = []

    async def another() -> None:
        others.append(await on.target(200))

    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        for number in (1, 2):
            at_wait(on, number, another)
            assert (await on.target(225))["outcome"] == "confirmed"
            on.sim.advance(130)
            on.waits.clear()
            await app.get_source().client.set_control_channel(
                on.store.snapshot().devices[0].uuid, 1, spend=lambda: app.get_source().client.budget.spend("write")
            )
            on.sim.advance(400)
        assert [o["code"] for o in others] == ["busy", "busy"]
        assert fan(200) not in on.bodies()


async def test_a_change_that_outlives_its_lock_sends_nothing_more(run):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        at_wait(on, 1, lambda: on.sim.advance(150))
        result = await on.target(225)
        assert result["code"] == "busy" and on.bodies() == [CHANNEL]


async def test_a_block_that_begins_after_the_channel_command_means_no_target(run):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        at_wait(on, 1, lambda: app.get_source().client.budget.block(None))
        result = await on.target(225)
        assert result["code"] == "rate_limited" and on.bodies() == [CHANNEL]


async def test_a_state_file_that_breaks_stops_the_change(run, config_dir):
    """Then no off could be seen, so nothing more is sent, and the person is told."""

    def damage() -> None:
        (config_dir / "state.db").write_bytes(b"not a database, " * 100)

    async with run(cookers={}) as on:
        damage()
        assert (await on.target(275))["code"] == "no_cooker_profile"
    async with run() as on:
        damage()
        assert (await on.target(100))["code"] == "below_minimum"
        assert (await on.target(275))["code"] == "state_unavailable" and on.sim.requests == []
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        at_wait(on, 1, damage)
        result = await on.target(225)
        assert result["code"] == "state_unavailable" and on.bodies() == [CHANNEL]
    async with run() as on:
        await on.stored()
        at_wait(on, 1, damage)
        result = await on.target(275)
        assert result["outcome"] == "sent_unconfirmed" and drive.MISSED in result["notes"]


async def test_a_progress_message_that_fails_or_hangs_stops_nothing(run, monkeypatch):
    monkeypatch.setattr(drive, "PROGRESS_S", 0.005)

    async def fails(*_: Any) -> None:
        raise RuntimeError("the client is gone")

    async def hangs(*_: Any) -> None:
        await asyncio.Event().wait()

    async with run() as on:
        await on.stored()
        for broken in (fails, hangs):
            on.progress = broken
            assert (await on.target(275))["outcome"] == "confirmed"


# --- off at every point ---------------------------------------------------------------------------


async def test_every_step_is_part_of_the_longest_sequence(run, monkeypatch):
    """So the tests below, which go through that sequence, cover a step that is added later."""
    entered: list[str] = []
    enter = drive._Change._enter

    async def watched(self: Any, step: Any) -> None:
        entered.append(step)
        await enter(self, step)

    monkeypatch.setattr(drive._Change, "_enter", watched)
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        old_list(on)
        await on.target(225)
    assert tuple(entered) == drive.STEPS and set(drive._SAY) == set(drive.STEPS)


async def points_of_the_longest_sequence(run: Run) -> int:
    with pytest.MonkeyPatch.context() as patch:
        async with run(at=LATE, cookers=FAR) as on:
            await on.stored()
            old_list(on)
            points = Points(on, patch)
            assert (await on.target(225))["outcome"] == "confirmed"
            assert len(points.names) > 60 and set(drive._SAY.values()) <= set(points.names)
            return len(points.names)


@pytest.mark.parametrize("gives_up", [False, True])
async def test_an_off_from_another_process_at_every_point_ends_with_the_fan_off(run, gives_up):
    """Before and after each transaction, request, and wait. The other process shares only the state file.

    Then the same with a caller that gives up at that same moment.
    """
    ends = []
    for at in range(await points_of_the_longest_sequence(run)):
        with pytest.MonkeyPatch.context() as patch:
            async with run(at=LATE, cookers=FAR) as on:
                await on.stored()
                old_list(on)
                loop = asyncio.get_running_loop()
                caller = asyncio.ensure_future(on.target(225))

                def happens(on: Any = on, caller: Any = caller, loop: Any = loop) -> None:
                    on.elsewhere_off()
                    if gives_up:
                        loop.call_soon_threadsafe(caller.cancel)

                points = Points(on, patch, at, happens)
                await asyncio.wait({caller})
                await on.settled()
                points.quiet = True
                assert not on.running(), (points.names[at], on.bodies())
                await on.nothing_held()
                ends.append("cancelled" if caller.cancelled() else caller.result()["code"])
    if gives_up:
        assert set(ends) == {"cancelled"}
        return
    # Only an off that came after the last look finds the change done, and then off is the later command by itself.
    done = ends.index(None)
    assert set(ends[:done]) == {"superseded_by_off"} and set(ends[done:]) == {None} and len(ends) - done < 10


@pytest.mark.parametrize("step", drive.STEPS)
async def test_the_off_tool_at_every_step_ends_with_the_fan_off(run, step):
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        old_list(on)
        offs: list[asyncio.Task[Any]] = []

        async def told(done: float, total: float, message: str) -> None:
            if message == drive._SAY[step] and not offs:
                offs.append(asyncio.ensure_future(on.off()))

        on.progress = told
        result = await on.target(225)
        assert (await offs[0])["outcome"] in ("confirmed", "sent_unconfirmed")
        assert result["code"] == "superseded_by_off", result
        assert on.bodies()[-1] == OFF and not on.running()


@pytest.mark.parametrize("applied_first", ["the target", "off"])
async def test_an_off_while_the_target_is_on_its_way_is_sent_once_more_after_it(run, applied_first):
    async with run() as on:
        await on.stored()

        async def hook(name: str) -> None:
            if name == ("after mq.json" if applied_first == "the target" else "before mq.json"):
                on.hook = drive_nothing
                on.elsewhere_off()

        async def drive_nothing(_: str) -> None:
            return None

        on.hook = hook
        result = await on.target(275)
        assert (result["outcome"], result["code"]) == ("refused", "superseded_by_off")
        assert "once more" in result["message"] and on.bodies()[-1] == OFF and not on.running()


async def test_a_second_off_that_is_not_accepted_is_never_called_stopped(run):
    async with run() as on:
        await on.stored()

        async def hook(name: str) -> None:
            if name == "after mq.json" and on.sending == 1:
                on.elsewhere_off()
                on.sim.fail(503, path=MQ)

        on.hook = hook
        result = await on.target(275)
        assert (result["outcome"], result["code"]) == ("unknown", "superseded_by_off")
        assert drive.BY_HAND in result["message"] and on.store.last_change().outcome == "unknown"


async def test_the_second_off_waits_for_its_minute_during_a_block(run):
    async with run() as on:
        await on.stored()

        async def hook(name: str) -> None:
            if name == "after mq.json" and on.sending == 1:
                on.elsewhere_off()
                budget = app.get_source().client.budget
                await budget.block(None)
                await budget.spend("off")  # the other process used this minute's attempt

        on.hook = hook
        result = await on.target(275)
        assert (result["outcome"], result["code"], on.waits) == ("refused", "superseded_by_off", [60])
        assert not on.running()


async def test_an_off_for_another_device_stops_nothing(run):
    cookers = {"egg": {"type": "kamado", "channel": 1, "device": "Backyard"}}
    async with run("two-devices", cookers=cookers) as on:
        await on.stored()
        at_wait(on, 1, lambda: on.off("Patio"))
        assert (await on.target(275))["outcome"] == "confirmed"


async def test_an_off_from_a_real_process_stops_the_change(run, config_dir):
    program = (
        "import pathlib, sys; from fireboard_mcp.store import Store; Store(pathlib.Path(sys.argv[1])).record_off()"
    )
    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        command = [sys.executable, "-c", program, str(config_dir / "state.db")]
        at_wait(on, 1, lambda: subprocess.run(command, check=True, timeout=30) and None)
        assert (await on.target(225))["code"] == "superseded_by_off" and on.bodies() == [CHANNEL]


def test_an_off_recorded_between_the_start_of_a_change_and_its_first_look_counts(tmp_path):
    now = [Simulator().clock()]
    store = Store(tmp_path / "state.db", clock=lambda: now[0])
    store.record_off("a")
    now[0] += 1
    began = datetime.fromtimestamp(now[0], UTC)
    before = store.take_drive_lock("a", store.drive_mark(began))
    assert before is not None and not store.off_since(before)  # that off was for what came before
    store.release_drive_lock(before)
    now[0] += 1
    store.record_off("a")
    after = store.take_drive_lock("a", store.drive_mark(began))
    assert after is not None and store.off_since(after)


# --- an off that the state file could not take ----------------------------------------------------


async def test_an_off_in_this_process_needs_no_state_file_to_be_seen(run, monkeypatch):
    def cannot(self: Store, device_key: str | None = None) -> None:
        raise StateUnavailable

    async with run(at=LATE, cookers=FAR) as on:
        await on.stored()
        monkeypatch.setattr(Store, "record_off", cannot)
        at_wait(on, 1, on.off)
        result = await on.target(225)
        assert result["code"] == "superseded_by_off" and fan(225) not in on.bodies()
        await on.settled()


async def test_an_off_recorded_late_still_stops_a_change_whose_target_went_out_after_it(run):
    """Another process sent off and could not record it at once. Its record arrives while the target settles."""
    async with run(at=LATE, cookers={"kettle": {"type": "kettle", "channel": 2}}) as on:
        await on.stored()

        async def hook(name: str) -> None:
            if name == "wait begins" and len(on.waits) == 1:
                on.elsewhere_off(record=False)
            if name == "wait begins" and len(on.waits) == 2:
                on.store.record_off(None)

        on.hook = hook
        result = await on.target(225)
        assert result["code"] == "superseded_by_off"
        assert on.bodies() == [CHANNEL, OFF, fan(225), OFF] and not on.running()


# --- a caller that gives up -----------------------------------------------------------------------


async def test_a_caller_that_gives_up_at_every_point_causes_no_further_write(run):
    outcomes = set()
    for at in range(await points_of_the_longest_sequence(run)):
        with pytest.MonkeyPatch.context() as patch:
            async with run(at=LATE, cookers=FAR) as on:
                await on.stored()
                old_list(on)
                loop, sent = asyncio.get_running_loop(), []
                caller = asyncio.ensure_future(on.target(225))

                def give_up(caller: Any = caller, sent: list[int] = sent, on: Any = on) -> None:
                    sent.append(on.sending)
                    caller.cancel()

                points = Points(on, patch, at, lambda loop=loop, stop=give_up: loop.call_soon_threadsafe(stop))
                await asyncio.wait({caller})
                await on.settled()
                points.quiet = True
                where = points.names[at]
                assert on.sending == sent[0], where
                await on.nothing_held()
                change = on.store.last_change()
                if change is not None:
                    outcomes.add((change.outcome, change.code))
                    left = fan(225) in on.bodies()
                    assert left is (change.outcome in ("unknown", "sent_unconfirmed", "confirmed")), (where, change)
                    assert change.channel_sent is (CHANNEL in on.bodies()), (where, change)
    assert outcomes == {
        ("refused", "cancelled"),
        ("unknown", "cancelled"),
        ("sent_unconfirmed", "cancelled"),
        ("confirmed", None),
    }


@pytest.mark.parametrize("off_first", [True, False])
async def test_a_second_off_goes_out_also_when_the_caller_has_given_up(run, off_first):
    async with run() as on:
        await on.stored()
        answered = asyncio.Event()

        async def hook(name: str) -> None:
            if name == "before mq.json" and on.sending == 1:
                await answered.wait()

        on.hook = hook
        caller = asyncio.ensure_future(on.target(275))
        while not on.sending:
            await asyncio.sleep(0.001)
        for happens in (on.elsewhere_off, caller.cancel) if off_first else (caller.cancel, on.elsewhere_off):
            happens()
            await asyncio.sleep(0.01)
        assert caller.cancelled()
        assert on.store.last_change().outcome == "unknown"  # recorded at once, in case this process ends
        assert await asyncio.to_thread(on.store.take_drive_lock, "x") is None  # and nobody else may begin
        answered.set()
        await on.settled()
        assert on.bodies() == [OFF, fan(275), OFF] and not on.running()
        assert on.store.last_change().code == "superseded_by_off"
        await on.nothing_held()


async def test_stopping_the_server_ends_a_change_the_same_way(run, monkeypatch):
    """The lifespan cancels the task itself, and does so again and again until it is over."""
    async with run() as on:
        await on.stored()

        async def hook(name: str) -> None:
            if name == "after mq.json" and on.sending == 1:
                on.elsewhere_off()
                task = next(t for t in asyncio.all_tasks() if t.get_name() == "fireboard target change")
                for _ in range(3):
                    task.cancel()
                    await asyncio.sleep(0)

        on.hook = hook
        with pytest.raises(asyncio.CancelledError):
            await on.target(275)
        await on.settled()
        assert on.bodies() == [fan(275), OFF, OFF]
        await on.nothing_held()


# --- the tool and the status ----------------------------------------------------------------------


async def call(client: Client, name: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(f"fireboard_{name}", arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def test_the_tool_reports_progress_and_the_status_shows_the_last_change(monkeypatch, config_dir):
    on = preparer(monkeypatch, config_dir)()
    seen, during = [], []

    async def progress(done: float, total: float | None, message: str | None) -> None:
        seen.append((done, total, message))

    async with Client(server.mcp) as client:
        assert (await call(client, "get_status"))["last_drive_change"] is None

        async def hook(name: str) -> None:
            if name == "wait begins":
                during.append((await call(client, "get_status"))["last_drive_change"])

        on.hook = hook
        result = await client.call_tool(
            "fireboard_set_drive_target", {"target": 275, "unit": "F"}, progress_callback=progress
        )
        assert result.structured_content["outcome"] == "confirmed"
        after = (await call(client, "get_status"))["last_drive_change"]
        refused = await call(client, "set_drive_target", target=0, unit="F")
        assert refused["code"] == "use_drive_off"
        assert (await call(client, "get_status"))["last_drive_change"] == after  # a refusal hides nothing
        on.sim.advance(5)
        await call(client, "drive_off")
        assert (await call(client, "get_status"))["last_drive_change"]["off_asked_at"]
        for bad in ({"target": 275}, {"target": 275, "unit": "K"}, {"unit": "F"}):
            assert (await client.call_tool("fireboard_set_drive_target", bad)).is_error
    assert (during[0]["outcome"], during[0]["step"]) == ("running", "waiting_for_target")
    assert (after["outcome"], after["cooker"], after["target"], after["unit"]) == ("confirmed", "kettle", 275, "F")
    assert after["off_asked_at"] is None
    assert [message for _, _, message in seen][-1] == "Reading the target back"
    assert [done for done, _, _ in seen] == sorted({done for done, _, _ in seen})


@pytest.mark.parametrize(("number", "words"), [(1, "before the target"), (2, "may or may not")])
async def test_the_status_after_a_server_that_died_in_the_middle(monkeypatch, config_dir, number, words):
    on = preparer(monkeypatch, config_dir)(at=LATE, cookers=FAR)
    async with Client(server.mcp) as client:
        await call(client, "get_status")

        class Died(BaseException):
            pass

        records: list[Any] = []
        at_wait(on, number, lambda: records.append(app.get_source().store.last_change()))
        await call(client, "set_drive_target", target=225, unit="F")
        app.get_source().store.record_change(records[0])  # what a process that died there leaves behind
        on.sim.advance(150)
        shown = (await call(client, "get_status"))["last_drive_change"]
    assert shown["outcome"] == "interrupted" and words in shown["summary"]


async def test_both_descriptions_say_experimental_until_the_hardware_step_passes():
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in ("fireboard_set_drive_target", "fireboard_drive_off"):
        assert "Experimental" in tools[name].description
    target = tools["fireboard_set_drive_target"]
    assert target.annotations.destructive_hint and set(target.input_schema["required"]) == {"target", "unit"}
    off = tools["fireboard_drive_off"]
    assert off.annotations.idempotent_hint and not off.annotations.destructive_hint
