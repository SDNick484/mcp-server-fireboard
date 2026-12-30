"""ble.py: one Bluetooth notification to a channel and its reading, or nothing. It never raises.

Every message here is made up, in the form recorded on hardware (HARDWARE_VALIDATION.md, step 6 results).
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from typing import Any

import pytest

from fireboard_mcp.ble import ChannelReading, parse_notification
from fireboard_mcp.config import MAX_CHANNEL
from fireboard_mcp.models import Reading

WHEN = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)
GOOD: dict[str, Any] = {"date": "2026-01-02 12:00:00 UTC", "p": True, "temp": 65.8, "channel": 1, "degreetype": 2}


def raw(message: Any) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode()


def changed(**fields: Any) -> bytes:
    return raw({**GOOD, **fields})


def test_a_reading_in_the_recorded_form():
    data = b'{"date":"2026-01-02 12:00:00 UTC","p":true,"temp":65.8,"channel":1,"degreetype":2}'
    assert parse_notification(data) == ChannelReading(1, Reading(65.8, "F", WHEN, "bluetooth"))


def test_a_whole_temperature_has_no_decimal():
    found = parse_notification(changed(temp=66, channel=2))
    assert found == ChannelReading(2, Reading(66.0, "F", WHEN, "bluetooth"))
    assert found is not None and isinstance(found.reading.value, float)


def test_degreetype_1_is_celsius():
    found = parse_notification(changed(degreetype=1, temp=18.8))
    assert found is not None and found.reading == Reading(18.8, "C", WHEN, "bluetooth")


@pytest.mark.parametrize("p", [False, None])
def test_p_is_not_read(p):
    assert parse_notification(changed(p=p)) == parse_notification(raw(GOOD))


@pytest.mark.parametrize("temp", [0, 0.0, -0.0, -1, -40.0, None])
def test_zero_below_zero_and_null_are_refused(temp):
    assert parse_notification(changed(temp=temp)) is None


@pytest.mark.parametrize("name", ["date", "temp", "channel", "degreetype"])
def test_a_missing_field_gives_nothing(name):
    assert parse_notification(raw({k: v for k, v in GOOD.items() if k != name})) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"temp": True},
        {"temp": "65.8"},
        {"temp": [65.8]},
        {"temp": {}},
        {"temp": 3000.5},
        {"temp": 1e300},
        {"temp": 10**400},
        {"temp": float("nan")},
        {"temp": float("inf")},
        {"temp": float("-inf")},
        {"channel": True},
        {"channel": "1"},
        {"channel": 1.5},
        {"channel": 0},
        {"channel": -1},
        {"channel": MAX_CHANNEL + 1},
        {"channel": 10**400},
        {"channel": None},
        {"degreetype": True},
        {"degreetype": "2"},
        {"degreetype": 0},
        {"degreetype": 3},
        {"degreetype": 2.5},
        {"degreetype": None},
        {"date": None},
        {"date": 1767355200},
        {"date": ""},
        {"date": "yesterday"},
        {"date": "2026-13-02 12:00:00 UTC"},
        {"date": "2026-01-02 12:00:00"},
        {"date": "1999-12-31 23:59:59 UTC"},
        {"date": "2101-01-01 00:00:00 UTC"},
        {"date": "0001-01-01T00:00:00+01:00"},
        {"date": "9999-12-31T23:59:59-01:00"},
    ],
)
def test_a_bad_field_gives_nothing(fields):
    assert parse_notification(changed(**fields)) is None


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"bom",
        b"eom",
        b'{"t":2,"p":"8|0|0.0|8|0|0.0|8|0|0.0|8|0|0.0|8|0|0.0|8|0|0.0"}',  # the settings message
        b"null",
        b"65.8",
        b'"temp"',
        raw([GOOD]),
        raw(GOOD)[1:],
        raw(GOOD)[:-1],
        raw(GOOD) + raw(GOOD),
        raw(GOOD).replace(b":", b"", 1),
        b"\xff\xfe\x00",
        raw(GOOD).replace(b"UTC", b"UT\xff"),
        raw(GOOD).decode().encode("utf-16"),
        b"[" * 100_000,
        b'{"a":' * 100_000,
        b"[" * 500,
        changed(extra=[[[[1]]]]),
        changed(extra="x" * 600),  # longer than a notification can be
        b"1" * 5000,
    ],
)
def test_anything_else_gives_nothing(data):
    assert parse_notification(data) is None


def test_every_cut_of_a_message_gives_nothing():
    data = raw(GOOD)
    assert [n for n in range(len(data)) if parse_notification(data[:n]) is not None] == []


def checked(data: bytes) -> None:
    found = parse_notification(data)
    if found is not None:
        assert 1 <= found.channel <= MAX_CHANNEL
        assert 0 < found.reading.value <= 3000
        assert found.reading.unit in ("F", "C")
        assert found.reading.observed_at.tzinfo is UTC


def anything(rng: random.Random, depth: int = 0) -> Any:
    scalars: list[Any] = [None, True, False, 0, -1, 1, 2, 99, 100, 65.8, 1e308, 10**30, float("nan"), float("inf")]
    scalars += ["", "1", "bom", GOOD["date"], "2026-01-02T12:00:00Z", "\ud800"]
    if depth > 2 or rng.random() < 0.7:
        return rng.choice(scalars)
    if rng.random() < 0.5:
        return [anything(rng, depth + 1) for _ in range(rng.randrange(3))]
    return {rng.choice(list(GOOD)): anything(rng, depth + 1) for _ in range(rng.randrange(6))}


@pytest.mark.parametrize("seed", range(20))
def test_random_bytes_and_random_json_never_raise(seed):
    rng = random.Random(seed)
    for _ in range(500):
        checked(rng.randbytes(rng.randrange(200)))
        checked(raw(anything(rng)))
        checked(raw({**GOOD, rng.choice(list(GOOD)): anything(rng)}))
        damaged = bytearray(raw(GOOD))
        damaged[rng.randrange(len(damaged))] = rng.randrange(256)
        checked(bytes(damaged))
