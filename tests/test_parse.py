"""parse.py: lenient, record by record, allow-listed fields only, and it never raises."""

from __future__ import annotations

import hashlib
import json
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fireboard_mcp.models import Note
from fireboard_mcp.parse import (
    NOTE_MAX,
    device_key,
    parse_chart,
    parse_devices,
    parse_drivelog,
    parse_notes,
    parse_sessions,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 1, 2, 3, 5, 0, tzinfo=UTC)
SEEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-0000000000{n:02d}"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["payload"]


def devices(name: str):
    return parse_devices(load(name), now=NOW)


def one_channel(**fields: Any):
    """A device with one channel record, parsed; the channel."""
    record = {"uuid": uuid(1), "channel_count": 1, "channels": [{"channel": 1, **fields}]}
    return parse_devices([record], now=NOW)[0][0].channels[0]


def log(temp: Any = 200, created: Any = "2026-01-02T03:04:05Z", degreetype: Any = 2) -> dict[str, Any]:
    return {"last_templog": {"temp": temp, "created": created, "degreetype": degreetype}}


def test_every_fixture_says_where_it_came_from_and_is_listed():
    index = (FIXTURES / "README.md").read_text(encoding="utf-8")
    files = sorted(FIXTURES.glob("*.json"))
    assert files
    for path in files:
        assert json.loads(path.read_text(encoding="utf-8"))["_source"]
        assert f"`{path.name}`" in index


def test_the_device_key_is_eight_hex_digits_of_sha_256():
    assert device_key(uuid(1)) == hashlib.sha256(uuid(1).encode()).hexdigest()[:8]
    assert device_key("ABCDEF") == device_key("abcdef")


# --- devices ----------------------------------------------------------------------------------


def test_six_channels_in_f():
    (device,), problems = devices("devices_six_f.json")
    assert problems == ()
    assert (device.title, device.model, device.numeric_id, device.key) == (
        "Backyard",
        "FBX2D",
        101,
        device_key(uuid(1)),
    )
    assert device.battery_percent == pytest.approx(82)
    assert [c.number for c in device.channels] == [1, 2, 3, 4, 5, 6]
    pit, brisket, pork, empty, off, _ = device.channels
    assert (pit.label, pit.reading.value, pit.reading.unit, pit.reading.observed_at) == ("Pit", 251.5, "F", SEEN)
    assert pit.reading.source == "cloud"
    assert pit.alert_max is None  # its one alert is off
    assert (brisket.alert_max.value, brisket.alert_max.unit) == (203, "F")
    assert pork.reading.value == 142.5  # a string
    assert empty.reading is None and empty.enabled
    assert not off.enabled
    drive = device.drive
    assert (drive.output_percent, drive.output_raw, drive.channel, drive.mode) == (35, 0.35, 1, "auto")
    assert (drive.setpoint.value, drive.setpoint.unit, drive.lid_paused, drive.observed_at) == (250, "F", False, SEEN)


def test_a_device_in_c_and_one_in_f_keep_their_own_units():
    both, problems = parse_devices(load("devices_six_f.json") + load("devices_celsius.json"), now=NOW)
    assert problems == ()
    assert [d.channels[0].reading.unit for d in both] == ["F", "C"]
    assert both[1].channels[0].reading.value == 121.1


def test_leftover_and_repeated_channels_are_dropped_quietly():
    (device,), problems = devices("devices_leftovers.json")
    assert problems == ()
    assert [(c.number, c.label, c.reading.value) for c in device.channels] == [(1, "Pit", 225)]


def test_the_newest_repeat_wins_in_either_order():
    old = {"channel": 1, "channel_label": "Old", **log(90, "2025-01-01T00:00:00Z")}
    new = {"channel": 1, "channel_label": "Pit", **log()}
    empty = {"channel": 1, "channel_label": "Empty"}
    for records in ([old, new, empty], [empty, new, old]):
        (device,), _ = parse_devices([{"uuid": uuid(1), "channels": records}], now=NOW)
        assert [c.label for c in device.channels] == ["Pit"]


def test_with_no_count_a_channel_needs_to_be_enabled_or_reading():
    records = [
        {"channel": 1, "enabled": True},
        {"channel": 2, "enabled": False},
        {"channel": 3, "enabled": False, **log()},
        {"channel": 4},
        {"channel": 500, "enabled": True},
    ]
    (device,), problems = parse_devices([{"uuid": uuid(1), "channels": records}], now=NOW)
    assert [c.number for c in device.channels] == [1, 3]
    assert problems == ()


def test_null_and_missing_fields():
    found, problems = devices("devices_nulls.json")
    assert problems == ()
    bare, nulls, side = found
    for device in (bare, nulls):
        assert (device.title, device.model, device.channels, device.drive) == (device.key, None, (), None)
        assert device.battery_percent is None
    assert [c.number for c in side.channels] == [1, 2, 3, 4]
    assert side.channels[0].reading.value == 180  # from latest_temps
    assert [c.reading for c in side.channels[1:]] == [None, None, None]  # current_temp has no time
    assert side.channels[1].label == ""


def test_the_newer_of_last_templog_and_latest_temps_wins():
    def read(created: str) -> float:
        latest = [{"temp": 300, "channel": 1, "created": created, "degreetype": 2}]
        record = {"uuid": uuid(1), "channels": [{"channel": 1, "enabled": True, **log()}], "latest_temps": latest}
        return parse_devices([record], now=NOW)[0][0].channels[0].reading.value

    assert read("2026-01-02T03:04:30Z") == 300
    assert read("2026-01-02T03:00:00Z") == 200


def test_latest_temps_alone_makes_a_channel():
    latest = [{"temp": 88, "channel": 2, "created": "2026-01-02 03:04:05 UTC", "degreetype": 2}, "junk"]
    (device,), problems = parse_devices([{"uuid": uuid(1), "channel_count": 2, "latest_temps": latest}], now=NOW)
    assert problems == ()
    assert [(c.number, c.label, c.enabled, c.reading.value) for c in device.channels] == [(2, "", True, 88)]


@pytest.mark.parametrize(
    "bad",
    [math.nan, math.inf, -math.inf, "nan", "Infinity", True, False, 1e30, 10**400, "9" * 500, "hot", None, [], {}],
    ids=repr,
)
def test_a_bad_number_is_an_unknown_reading(bad):
    assert one_channel(**log(temp=bad)).reading is None


@pytest.mark.parametrize(
    "bad", [None, "", "soon", 1767323045, "2026-01-02T03:04:05", "2026-01-02", "x" * 100], ids=repr
)
def test_a_reading_with_no_usable_time_is_unknown(bad):
    assert one_channel(**log(created=bad)).reading is None


@pytest.mark.parametrize(
    "text",
    ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00", "2026-01-01T19:04:05-08:00", "2026-01-02 03:04:05 UTC"],
)
def test_each_time_format(text):
    assert one_channel(**log(created=text)).reading.observed_at == SEEN


def test_a_time_more_than_two_minutes_ahead_is_unknown():
    assert one_channel(**log(created=(NOW + timedelta(seconds=120)).isoformat())).reading is not None
    assert one_channel(**log(created=(NOW + timedelta(seconds=121)).isoformat())).reading is None


@pytest.mark.parametrize("bad", [None, 0, 3, True, "F"], ids=repr)
def test_a_temperature_with_no_known_unit_is_unknown(bad):
    assert one_channel(**log(degreetype=bad)).reading is None


def test_the_channels_degreetype_serves_a_log_without_one():
    assert one_channel(degreetype=1, **log(degreetype=None)).reading.unit == "C"


def test_alerts():
    def alert_max(*alerts: Any):
        found = one_channel(alerts=list(alerts), **log(temp=150))
        return None if found.alert_max is None else found.alert_max.value

    on = {"enabled": True, "temp_max": 203}
    assert alert_max(on) == 203
    assert alert_max(on, {"enabled": True, "temp_max": 100}) == 203  # the other is already passed
    assert alert_max(on, {"enabled": True, "temp_max": 210}) is None  # two candidates: not guessed
    assert alert_max({"enabled": False, "temp_max": 203}) is None
    assert alert_max({"enabled": True, "temp_max": None}, "junk", {"enabled": "yes", "temp_max": 203}) is None


def test_an_alert_keeps_its_number_when_the_unit_changes_and_has_none_on_an_empty_channel():
    # Seen on a FireBoard 2 Drive: 150 in F stayed 150 after a change to C, and an empty channel has no unit.
    alerts = [{"enabled": True, "temp_max": 150.0, "temp_min": None}]
    celsius = one_channel(alerts=alerts, degreetype=1, **log(temp=19.5, degreetype=1)).alert_max
    assert (celsius.value, celsius.unit) == (150, "C")
    empty = one_channel(alerts=alerts)
    assert (empty.alert_max, empty.alert_number) == (None, 150)  # the number, and no temperature
    assert one_channel(alerts=alerts, **log(temp=70)).alert_number is None
    assert one_channel(alerts=[*alerts, {"enabled": True, "temp_max": 160}]).alert_number is None


@pytest.mark.parametrize(("raw", "expected"), [(0, 0), (0.125, 12.5), (0.5, 50), (1, 100), (55, 55), ("80", 80)])
def test_battery_fraction_or_percentage(raw, expected):
    (device,), _ = parse_devices([{"uuid": uuid(1), "last_battery_reading": raw}], now=NOW)
    assert device.battery_percent == expected


@pytest.mark.parametrize("raw", [-1, 101, True, "full", math.nan])
def test_a_bad_battery_is_unknown(raw):
    (device,), _ = parse_devices([{"uuid": uuid(1), "last_battery_reading": raw}], now=NOW)
    assert device.battery_percent is None


def test_titles_and_labels_are_cleaned_and_cut():
    title = "Back\x00yard\x1b[31m \u202eok\n" + "a" * 200
    (device,), _ = parse_devices([{"uuid": uuid(1), "title": title}], now=NOW)
    assert device.title.startswith("Backyard[31m ok")
    assert len(device.title) == 80
    assert one_channel(channel_label="Pit\r\n\t", **log()).label == "Pit"


def test_one_bad_device_or_channel_never_hides_the_others():
    bad = [None, "x", 3, [], {}, {"uuid": 5}, {"uuid": ""}, {"uuid": "../login"}]
    channels = [None, "x", {}, {"channel": True}, {"channel": "one"}, {"channel": 0}, {"channel": 1, **log()}]
    good = {"uuid": uuid(1), "title": "Backyard", "channels": channels, "last_drivelog": "junk"}
    found, problems = parse_devices([*bad, good, {"uuid": uuid(1)}, {"uuid": uuid(2), "channels": 7}], now=NOW)
    assert [d.uuid for d in found] == [uuid(1), uuid(2)]
    assert [c.number for c in found[0].channels] == [1]
    assert len([p for p in problems if "no usable uuid" in p]) == len(bad)
    assert len([p for p in problems if "no channel number" in p]) == 5  # channel 0 is a leftover
    assert any("Drive log is not an object" in p for p in problems)
    assert any("repeats" in p for p in problems)
    assert any("channels are not a list" in p for p in problems)
    assert not any("Backyard" in p or uuid(1) in p or "login" in p for p in problems)


@pytest.mark.parametrize("raw", [None, {}, "x", 3, True])
def test_a_device_list_that_is_not_a_list(raw):
    assert parse_devices(raw, now=NOW) == ((), ("the device list is not a list",))


# --- allow-listed fields only -----------------------------------------------------------------


def test_no_marker_survives_parsing():
    result = devices("devices_secrets.json")
    assert result[0][0].drive.setpoint.value == 225
    assert "MARKER" not in repr(result) and "192.0.2.77" not in repr(result)


class Watched(dict):
    """A record that remembers which keys were read."""

    read: set[str] = set()

    def get(self, key, default=None):
        Watched.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        Watched.read.add(key)
        return super().__getitem__(key)


def test_device_log_is_never_read():
    Watched.read = set()
    raw = json.loads((FIXTURES / "devices_secrets.json").read_text(), object_hook=Watched)
    Watched.read = set()
    parse_devices(dict.__getitem__(raw, "payload"), now=NOW)
    assert "uuid" in Watched.read
    assert not Watched.read & {"device_log", "owner", "hardware_id", "probe_config", "notes", "jsonlog", "ssid"}


# --- the Drive log ----------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, {}])
def test_an_empty_drive_log_is_no_drive_and_no_problem(raw):
    assert parse_drivelog(raw, now=NOW) == (None, ())
    assert load("drivelog_empty.json") == {}


def test_a_mode_as_a_string_and_as_an_integer():
    drive, problems = parse_drivelog(load("drivelog_string_mode.json"), now=NOW, source="track")
    assert problems == ()
    assert (drive.mode, drive.mode_raw, drive.output_percent, drive.lid_paused) == ("auto", "auto", 50, True)
    assert (drive.setpoint.value, drive.setpoint.source) == (225, "track")
    drive, problems = parse_drivelog(load("drivelog_int_mode.json"), now=NOW)
    assert problems == ()
    assert (drive.mode, drive.mode_raw, drive.output_percent, drive.output_raw) == ("unknown", "2", 45, 45)


def test_bad_drive_fields_are_unknown():
    raw = {"modetype": "warp", "setpoint": True, "driveper": -1, "tiedchannel": 0, "lidpaused": 1, "created": "later"}
    drive, problems = parse_drivelog(raw, now=NOW)
    assert problems == ()
    assert (drive.mode, drive.mode_raw, drive.output_percent, drive.output_raw) == ("unknown", "warp", None, -1)
    assert (drive.setpoint, drive.channel, drive.lid_paused, drive.observed_at) == (None, None, None, None)


@pytest.mark.parametrize("raw", [[], "x", 3, {"other": 1}])
def test_a_drive_log_that_is_not_one(raw):
    drive, problems = parse_drivelog(raw, now=NOW)
    assert drive is None and len(problems) == 1


# --- sessions ---------------------------------------------------------------------------------


def test_sessions_with_numeric_ids():
    sessions, problems = parse_sessions(load("sessions_numeric_ids.json"))
    assert problems == ()
    assert [(s.id, s.title, s.device_refs) for s in sessions] == [
        (11, "Brisket", ("101", "102")),
        (12, "Ribs", ("101",)),
    ]
    assert sessions[0].ended == datetime(2026, 1, 2, 9, tzinfo=UTC)
    assert sessions[1].ended is None


def test_sessions_with_uuids_and_device_objects():
    sessions, problems = parse_sessions(load("sessions_uuids.json"))
    assert problems == ()
    assert [s.device_refs for s in sessions] == [(uuid(1),), (uuid(1), "102")]


def test_one_bad_session_never_hides_the_others():
    good = {"id": "7", "created": "2026-01-02 03:04:05 UTC", "device_ids": [None, True, {}, 4, 4]}
    bad = [None, {}, {"id": True}, {"id": 1}, {"id": 2, "start_time": "2026-01-02T03:04:05Z", "end_time": "later"}]
    sessions, problems = parse_sessions([*bad, good])
    assert [(s.id, s.started, s.device_refs) for s in sessions] == [(7, SEEN, ("4",))]
    assert len(problems) == len(bad)
    assert parse_sessions({}) == ((), ("the session list is not a list",))


# --- the chart --------------------------------------------------------------------------------


def test_a_chart_with_channel_ids_converts_celsius_to_f():
    (pit, brisket), problems = parse_chart(load("chart_channel_ids.json"))
    assert problems == ()
    assert (pit.device_key, pit.label, pit.channel, pit.kind) == (device_key(uuid(1)), "Pit", 1, "probe")
    assert pit.points == ((1767322800, 225), (1767322860, 226), (1767322920, 227))
    assert [round(v, 1) for _, v in brisket.points] == [140, 141.8, 143.6]


def test_a_chart_without_channel_ids():
    (pit, brisket), problems = parse_chart(load("chart_no_channel_ids.json"))
    assert problems == ()
    assert (pit.channel, brisket.channel) == (None, None)
    assert pit.points == ((1767322800, 225), (1767322920, 227))  # the null is left out


def test_a_drive_series_is_in_percent():
    (pit, drive), problems = parse_chart(load("chart_drive.json"))
    assert problems == ()
    assert (pit.kind, drive.kind, drive.channel) == ("probe", "drive", None)
    assert [v for _, v in drive.points] == [0, 50, 100]
    record = {"label": "Drive", "device": uuid(1), "x": [1767322800, 1767322860], "y": [1, 80]}
    assert [v for _, v in parse_chart([record])[0][0].points] == [1, 80]


def test_a_chart_device_by_id_title_or_object():
    (device,), _ = devices("devices_six_f.json")
    for name in (101, "101", "Backyard", {"uuid": uuid(1)}, {"id": 101}, uuid(1)):
        record = {"device": name, "degreetype": 2, "x": [], "y": []}
        series, problems = parse_chart([record], devices=[device])
        assert [s.device_key for s in series] == [device.key] and problems == (), name


def test_one_bad_series_or_point_never_hides_the_others():
    good = {"device": uuid(1), "degreetype": 2, "x": [1767322860, "bad", 1767322800, 5, 1767322920], "y": [2, 3, 1]}
    bad = [None, {}, {**good, "device": "Elsewhere"}, {**good, "x": None}, {**good, "degreetype": 9}]
    series, problems = parse_chart([*bad, good])
    assert [s.points for s in series] == [((1767322800, 1), (1767322860, 2))]
    assert len(problems) == len(bad)
    assert not any("Elsewhere" in p for p in problems)
    assert parse_chart(None) == ((), ("the chart is not a list",))


# --- never raises -----------------------------------------------------------------------------

KEYS = (
    "uuid",
    "id",
    "title",
    "model",
    "model_name",
    "channel_count",
    "channels",
    "channel",
    "channel_label",
    "enabled",
    "last_templog",
    "temp",
    "created",
    "degreetype",
    "current_temp",
    "latest_temps",
    "alerts",
    "temp_min",
    "temp_max",
    "last_battery_reading",
    "device_log",
    "last_drivelog",
    "driveper",
    "modetype",
    "setpoint",
    "tiedchannel",
    "lidpaused",
    "start_time",
    "end_time",
    "device_ids",
    "devices",
    "device",
    "label",
    "x",
    "y",
    "channel_id",
)
SCALARS: tuple[Any, ...] = (
    None,
    True,
    False,
    0,
    1,
    2,
    -1,
    6,
    10**400,
    -(10**5000),
    1.5,
    1e308,
    math.nan,
    math.inf,
    1767322800,
    "",
    "1",
    "9" * 5000,
    "\udcff\x00",
    "Drive",
    "2026-01-02T03:04:05Z",
    "0001-01-01T00:00:00+14:00",
    "9999-12-31T23:59:59-14:00",
    uuid(1),
)


def value(rng: random.Random, depth: int) -> Any:
    kind = rng.random()
    if depth > 3 or kind < 0.5:
        return rng.choice(SCALARS)
    if kind < 0.7:
        return [value(rng, depth + 1) for _ in range(rng.randrange(4))]
    return record(rng, depth)


def record(rng: random.Random, depth: int) -> dict[str, Any]:
    made = {key: value(rng, depth + 1) for key in rng.sample(KEYS, rng.randrange(14))}
    if rng.random() < 0.6:  # often enough usable to reach the deeper fields
        made |= {"uuid": uuid(rng.randrange(3)), "id": 1, "device": uuid(1), "start_time": "2026-01-02T03:04:05Z"}
    if depth < 2 and rng.random() < 0.6:
        made["channels"] = [record(rng, depth + 2) | {"channel": rng.randrange(8)} for _ in range(3)]
        made["x"] = [rng.choice(SCALARS) for _ in range(4)]
        made["y"] = [rng.choice(SCALARS) for _ in range(4)]
    return made


def test_random_json_never_raises():
    rng = random.Random(3)
    for _ in range(1500):
        raw = [record(rng, 0), value(rng, 0)] if rng.random() < 0.8 else value(rng, 0)
        found, _ = parse_devices(raw, now=NOW)
        parse_sessions(raw)
        parse_chart(raw, devices=found)
        parse_drivelog(raw, now=NOW)
        parse_drivelog(record(rng, 1), now=NOW)


# --- notes ------------------------------------------------------------------------------------


def test_a_note_keeps_its_text_time_and_channel_and_no_identifier():
    (found,), problems = parse_notes(load("session_notes.json"), device_key_wanted=device_key(uuid(1)))
    assert problems == ()
    assert found == Note("Spritzed with cider vinegar.", datetime(2026, 1, 2, 3, tzinfo=UTC), 1, False)
    assert parse_notes(load("session_notes.json"), device_key_wanted=device_key(uuid(2))) == ((), ())


def test_bad_notes_are_dropped_one_by_one_and_the_rest_are_oldest_first():
    records = [
        {"note_text": "no time"},
        {"note_text": "later", "note_time": None, "created": "2026-01-02T04:00:00Z"},
        {"note_text": "earlier", "note_time": "2026-01-02T03:00:00Z", "channel": "x"},
        {"note_text": "", "media": [{}]},
        {"note_text": 5},
        {"note_text": "whose?", "device": 101},
        None,
    ]
    notes, problems = parse_notes({"notes": records}, device_key_wanted=device_key(uuid(1)))
    assert [(n.text, n.channel) for n in notes] == [("earlier", None), ("later", None), ("no time", None)]
    assert len(problems) == 4 and not any("whose" in line for line in problems)
    assert parse_notes({"notes": records}, device_key_wanted=None)[0][-1].text == "whose?"


@pytest.mark.parametrize("raw", [None, [], "notes", {"notes": None}, {"notes": {}}, {}])
def test_no_payload_of_notes_raises(raw):
    assert parse_notes(raw, device_key_wanted=None) == ((), ())


def test_a_long_note_is_cut_and_says_so():
    (long, short), _ = parse_notes(
        {"notes": [{"note_text": "a" * (NOTE_MAX + 1)}, {"note_text": "b" * NOTE_MAX}]}, device_key_wanted=None
    )
    assert (len(long.text), long.cut, len(short.text), short.cut) == (NOTE_MAX, True, NOTE_MAX, False)
