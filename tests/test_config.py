"""Where settings come from, what a bad one does, the cooker profiles, and that the README agrees."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fireboard_mcp.config import (
    COOKER_TYPES,
    ENVIRONMENT_ONLY,
    SETTINGS_ENV,
    Cooker,
    Settings,
    load_settings,
)
from fireboard_mcp.logsafe import redact

README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


def write(config_dir: Path, data: object) -> None:
    (config_dir / "config.json").write_text(json.dumps(data))


def test_defaults(config_dir):
    s = load_settings()
    assert s == Settings(config_dir=config_dir)
    assert (s.token, s.allow_writes, s.dry_run, s.call_budget, s.feedback) == (None, False, False, 15, False)
    assert (s.mqtt_topic_prefix, s.mqtt_discovery_prefix) == ("fireboard", "homeassistant")
    assert (s.ble_merge, s.ble_device, s.ble_address) == (False, None, None)
    assert s.api_url == "https://fireboard.io" and s.cookers == () and s.problems == ()


def test_the_config_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("FIREBOARD_CONFIG_DIR", str(tmp_path / "x"))
    assert load_settings().config_dir == tmp_path / "x"
    monkeypatch.delenv("FIREBOARD_CONFIG_DIR")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert load_settings().config_dir == tmp_path / "xdg" / "mcp-server-fireboard"


ENVIRONMENT = {
    "FIREBOARD_TOKEN": "test-token",
    "FIREBOARD_ALLOW_WRITES": "1",
    "FIREBOARD_DRY_RUN": "on",
    "FIREBOARD_CALL_BUDGET": "12",
    "FIREBOARD_MQTT_URL": "mqtts://broker.example.com:8883",
    "FIREBOARD_MQTT_USERNAME": "user",
    "FIREBOARD_MQTT_PASSWORD": "secret",
    "FIREBOARD_MQTT_PASSWORD_FILE": "/run/password",
    "FIREBOARD_MQTT_TOPIC_PREFIX": "home/bbq",
    "FIREBOARD_MQTT_DISCOVERY_PREFIX": "ha",
    "FIREBOARD_BLE_MERGE": "1",
    "FIREBOARD_BLE_DEVICE": "1a2b3c4d",
    "FIREBOARD_BLE_ADDRESS": "aa:bb:cc:dd:ee:ff",
    "FIREBOARD_FEEDBACK": "on",
    "FIREBOARD_API_URL": "http://127.0.0.1:8099/",
}


def test_environment_sets_every_setting(config_dir, monkeypatch):
    assert set(ENVIRONMENT) == set(SETTINGS_ENV) - {"FIREBOARD_CONFIG_DIR"}
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    assert load_settings() == Settings(
        token="test-token",
        config_dir=config_dir,
        allow_writes=True,
        dry_run=True,
        call_budget=12,
        mqtt_url="mqtts://broker.example.com:8883",
        mqtt_username="user",
        mqtt_password="secret",
        mqtt_password_file="/run/password",
        mqtt_topic_prefix="home/bbq",
        mqtt_discovery_prefix="ha",
        ble_merge=True,
        ble_device="1a2b3c4d",
        ble_address="AA:BB:CC:DD:EE:FF",
        feedback=True,
        api_url="http://127.0.0.1:8099",
    )


def test_config_json_is_read_and_the_environment_beats_it(config_dir, monkeypatch):
    write(config_dir, {"allow_writes": True, "call_budget": 13, "mqtt_url": "mqtt://broker.example.com"})
    monkeypatch.setenv("FIREBOARD_CALL_BUDGET", "14")
    monkeypatch.setenv("FIREBOARD_ALLOW_WRITES", "  ")  # blank: falls through to the file
    s = load_settings()
    assert (s.allow_writes, s.call_budget, s.mqtt_url, s.problems) == (True, 14, "mqtt://broker.example.com", ())


def test_secrets_stay_out_of_the_repr(monkeypatch):
    monkeypatch.setenv("FIREBOARD_TOKEN", "marker-token")
    monkeypatch.setenv("FIREBOARD_MQTT_URL", "mqtt://user:marker-url@broker.example.com")
    monkeypatch.setenv("FIREBOARD_MQTT_PASSWORD", "marker-password")
    monkeypatch.setenv("FIREBOARD_BLE_ADDRESS", "AA:BB:CC:DD:EE:FF")
    assert "marker" not in repr(load_settings()) and "AA:BB" not in repr(load_settings())


def test_a_bluetooth_address_is_not_repeated_or_logged(monkeypatch):
    monkeypatch.setenv("FIREBOARD_BLE_ADDRESS", "AA:BB:CC:DD:EE:F")
    assert "AA:BB" not in load_settings().problems[0]
    monkeypatch.setenv("FIREBOARD_BLE_ADDRESS", "AA:BB:CC:DD:EE:FF")
    load_settings()
    for text in ("AA:BB:CC:DD:EE:FF", "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "aabbccddeeff", "aa-bb-cc-dd-ee-ff"):
        assert redact(text).endswith("[address redacted]"), text


def test_the_token_file_is_used_without_the_variable(config_dir, monkeypatch):
    (config_dir / "token").write_text("file-token\n")
    assert load_settings().token == "file-token"
    monkeypatch.setenv("FIREBOARD_TOKEN", "env-token")
    assert load_settings().token == "env-token"


def test_the_token_is_not_read_from_config_json(config_dir):
    assert ENVIRONMENT_ONLY == ("FIREBOARD_TOKEN", "FIREBOARD_CONFIG_DIR")
    write(config_dir, {"token": "in-the-wrong-file"})
    s = load_settings()
    assert s.token is None and len(s.problems) == 1 and "in-the-wrong-file" not in s.problems[0]


@pytest.mark.parametrize("text", ["", "two words", "line\nbreak"])
def test_a_token_that_is_not_one_is_ignored(config_dir, text):
    (config_dir / "token").write_text(text)
    s = load_settings()
    assert s.token is None and len(s.problems) == 1


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", ""])
def test_a_corrupt_config_file_is_a_problem_not_a_crash(config_dir, text):
    (config_dir / "config.json").write_text(text)
    s = load_settings()
    assert s == Settings(config_dir=config_dir, problems=s.problems)
    assert len(s.problems) == 1 and "config.json" in s.problems[0]


@pytest.mark.parametrize(
    ("name", "value", "field", "used"),
    [
        ("FIREBOARD_CALL_BUDGET", "11", "call_budget", 15),
        ("FIREBOARD_CALL_BUDGET", "16", "call_budget", 15),
        ("FIREBOARD_CALL_BUDGET", "12.5", "call_budget", 15),
        ("FIREBOARD_ALLOW_WRITES", "maybe", "allow_writes", False),
        ("FIREBOARD_DRY_RUN", "ture", "dry_run", True),
        ("FIREBOARD_FEEDBACK", "maybe", "feedback", False),
        ("FIREBOARD_BLE_MERGE", "maybe", "ble_merge", False),
        ("FIREBOARD_BLE_MERGE", "1", "ble_merge", True),  # with no broker
        ("FIREBOARD_BLE_DEVICE", "Backyard", "ble_device", None),
        ("FIREBOARD_BLE_ADDRESS", "Backyard", "ble_address", None),
        ("FIREBOARD_BLE_ADDRESS", "AA:BB:CC:DD:EE", "ble_address", None),
        ("FIREBOARD_MQTT_URL", "http://broker.example.com", "mqtt_url", None),
        ("FIREBOARD_MQTT_URL", "mqtt://", "mqtt_url", None),
        ("FIREBOARD_MQTT_URL", "mqtt://broker.example.com:port", "mqtt_url", None),
        ("FIREBOARD_MQTT_TOPIC_PREFIX", "a/#", "mqtt_topic_prefix", "fireboard"),
        ("FIREBOARD_MQTT_TOPIC_PREFIX", "/a", "mqtt_topic_prefix", "fireboard"),
        ("FIREBOARD_MQTT_DISCOVERY_PREFIX", "a b", "mqtt_discovery_prefix", "homeassistant"),
    ],
)
def test_a_bad_value_is_a_problem_and_does_no_harm(monkeypatch, name, value, field, used):
    monkeypatch.setenv(name, value)
    s = load_settings()
    assert getattr(s, field) == used
    assert len(s.problems) == 1 and name in s.problems[0]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8099",
        "http://localhost:8099",
        "http://[::1]:8099",
        "https://127.0.0.1",
    ],
)
def test_a_loopback_api_url_is_accepted(monkeypatch, url):
    monkeypatch.setenv("FIREBOARD_API_URL", url)
    s = load_settings()
    assert (s.api_url, s.problems) == (url, ())


@pytest.mark.parametrize(
    "url",
    [
        "https://fireboard.io.example.com",
        "http://127.0.0.1.example.com",
        "http://192.0.2.10:8099",
        "http://127.0.0.1@example.com",
        "http://example.com\\@127.0.0.1",
        "http://127.0.0.1/api",
        "http://127.0.0.1:port",
        "ftp://127.0.0.1",
        "127.0.0.1:8099",
    ],
)
def test_any_other_api_url_means_no_calls_at_all(monkeypatch, url):
    monkeypatch.setenv("FIREBOARD_API_URL", url)
    s = load_settings()
    assert s.api_url is None and len(s.problems) == 1


# --- cooker profiles ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kind", "limits"),
    [
        ("kettle", (180, 325, 75, 100)),
        ("kamado", (180, 300, 50, 30)),
        ("other", (180, 275, 50, 100)),
    ],
)
def test_the_type_fills_in_the_profile(config_dir, kind, limits):
    write(config_dir, {"cookers": {"pit": {"type": kind, "channel": 2}}})
    (cooker,) = load_settings().cookers
    assert (cooker.name, cooker.type, cooker.channel, cooker.device) == ("pit", kind, 2, None)
    assert (cooker.minimum_f, cooker.maximum_f, cooker.max_increase_f, cooker.max_fan_percent) == limits
    assert cooker.advice == COOKER_TYPES[kind].advice


def test_any_field_can_be_overridden(config_dir):
    profile = {
        "type": "kamado",
        "channel": 6,
        "device": "Backyard",
        "minimum_f": 200,
        "maximum_f": 350,
        "max_increase_f": 25,
        "max_fan_percent": 40,
        "advice": "Watch it",
    }
    write(config_dir, {"cookers": {"egg": profile}})
    s = load_settings()
    assert s.cookers == (Cooker("egg", "kamado", 6, "Backyard", 200, 350, 25, 40, "Watch it"),)
    assert s.problems == ()


@pytest.mark.parametrize(
    "change",
    [
        {"type": "smoker"},
        {"type": None},
        {"channel": None},
        {"channel": 0},
        {"channel": True},
        {"minimum_f": 179},
        {"maximum_f": 351},
        {"maximum_f": "25O"},
        {"minimum_f": 300, "maximum_f": 200},
        {"max_increase_f": 0},
        {"max_fan_percent": 101},
        {"device": ""},
        {"advice": 3},
        {"max_f": 250},
    ],
)
def test_a_profile_with_anything_wrong_is_left_out_whole(config_dir, change):
    write(config_dir, {"cookers": {"egg": {"type": "kamado", "channel": 1} | change, "kettle": KETTLE}})
    s = load_settings()
    assert [c.name for c in s.cookers] == ["kettle"]
    assert len(s.problems) == 1 and "egg" in s.problems[0]


KETTLE = {"type": "kettle", "channel": 1}


def test_names_that_differ_only_in_case_and_spaces_are_both_left_out(config_dir):
    write(config_dir, {"cookers": {"Big Egg": KETTLE, "bigegg": KETTLE, "kettle": KETTLE}})
    s = load_settings()
    assert [c.name for c in s.cookers] == ["kettle"]
    assert len(s.problems) == 2


@pytest.mark.parametrize("cookers", [[], "egg", {"egg": "kamado"}, {" ": KETTLE}])
def test_cookers_of_the_wrong_shape_are_a_problem(config_dir, cookers):
    write(config_dir, {"cookers": cookers})
    s = load_settings()
    assert s.cookers == () and len(s.problems) == 1


# --- the README's settings table is the code's defaults ---------------------------------------
def readme_settings() -> dict[str, str]:
    """The README's settings table: variable -> the default cell, backticks removed."""
    section = README.split("\n## Configuration\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(FIREBOARD_[A-Z_]+)`\s*\| (.+?)\s*\|", section, re.M)
    assert len(rows) == len(dict(rows)), "a setting is listed twice"
    return {name: default.strip("`").strip() for name, default in rows}


def test_the_readme_lists_exactly_the_settings_the_code_reads():
    assert set(readme_settings()) == set(SETTINGS_ENV)


def test_every_settings_field_is_read_from_an_environment_variable():
    fields = set(Settings.__dataclass_fields__) - {"cookers", "problems"}
    assert set(SETTINGS_ENV.values()) == fields


def test_every_readme_default_equals_config_py():
    defaults = Settings()
    documented = readme_settings()
    for name, field in SETTINGS_ENV.items():
        raw, current = documented[name], getattr(defaults, field)
        if field == "config_dir":
            assert raw == f"$XDG_CONFIG_HOME/{current.name}"
        elif current is None:
            assert raw == "none", name
        elif isinstance(current, bool):
            assert {"0": False, "off": False, "1": True, "on": True}[raw] is current, name
        else:
            assert raw == str(current), name


def test_the_readme_cooker_table_is_the_cooker_types():
    rows = re.findall(r"^\| `([a-z]+)` \| (\d+) F \| (\d+) F \| (\d+) F \| (\d+)% \|$", README, re.M)
    assert {r[0]: tuple(map(int, r[1:])) for r in rows} == {
        name: (t.minimum_f, t.maximum_f, t.max_increase_f, t.max_fan_percent) for name, t in COOKER_TYPES.items()
    }
