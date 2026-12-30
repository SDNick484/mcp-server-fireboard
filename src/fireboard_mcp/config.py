"""Settings and cooker profiles.

Every setting is an environment variable. Each one except ``FIREBOARD_TOKEN`` and ``FIREBOARD_CONFIG_DIR``
can also be a key in ``config.json`` in the config directory: the variable's name without ``FIREBOARD_``,
in lower case (``allow_writes``, ``mqtt_url``). The environment wins. The token comes from
``FIREBOARD_TOKEN``, else from the ``token`` file that ``login`` writes. Cooker profiles are the
``cookers`` object in ``config.json``.

Loading never fails. Anything wrong becomes a sentence in ``Settings.problems``, and the setting falls
back to a value that does no harm:

- A bad ``FIREBOARD_DRY_RUN`` turns dry run on, and a bad ``FIREBOARD_ALLOW_WRITES`` leaves writes off.
- A bad ``FIREBOARD_API_URL`` leaves no API address at all, so nothing is sent anywhere.
- A cooker profile with anything wrong in it is left out whole, so a typo never loosens a limit. A Drive
  target without a profile is refused.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .redaction import hide_address, hide_token

# Environment variable -> Settings field. One per line: a new setting adds a line here, a field below, and a
# row in the README settings table. tests/test_config.py checks that the three agree.
SETTINGS_ENV: dict[str, str] = {
    "FIREBOARD_TOKEN": "token",
    "FIREBOARD_CONFIG_DIR": "config_dir",
    "FIREBOARD_ALLOW_WRITES": "allow_writes",
    "FIREBOARD_DRY_RUN": "dry_run",
    "FIREBOARD_CALL_BUDGET": "call_budget",
    "FIREBOARD_MQTT_URL": "mqtt_url",
    "FIREBOARD_MQTT_USERNAME": "mqtt_username",
    "FIREBOARD_MQTT_PASSWORD": "mqtt_password",
    "FIREBOARD_MQTT_PASSWORD_FILE": "mqtt_password_file",
    "FIREBOARD_MQTT_TOPIC_PREFIX": "mqtt_topic_prefix",
    "FIREBOARD_MQTT_DISCOVERY_PREFIX": "mqtt_discovery_prefix",
    "FIREBOARD_BLE_MERGE": "ble_merge",
    "FIREBOARD_BLE_DEVICE": "ble_device",
    "FIREBOARD_BLE_ADDRESS": "ble_address",
    "FIREBOARD_FEEDBACK": "feedback",
    "FIREBOARD_API_URL": "api_url",
}
# Never read from config.json: the token has its own 0600 file, and the directory is where config.json is.
ENVIRONMENT_ONLY = (
    "FIREBOARD_TOKEN",
    "FIREBOARD_CONFIG_DIR",
)

TOKEN_FILE = "token"  # in the config directory
DEFAULT_API_URL = "https://fireboard.io"
MIN_CALL_BUDGET = 12
MAX_CALL_BUDGET = 15
TOP_SETPOINT_F = 350  # the top of the device's own setpoint list
MAX_CHANNEL = 99

_ON = ("1", "true", "yes", "on")
_OFF = ("0", "false", "no", "off")


@dataclass(frozen=True)
class Cooker:
    """One cooker profile: which probe is its pit, and how far a Drive target may go. Temperatures are F."""

    name: str
    type: str
    channel: int
    device: str | None
    minimum_f: int
    maximum_f: int
    max_increase_f: int
    max_fan_percent: int
    advice: str


@dataclass(frozen=True)
class CookerType:
    minimum_f: int
    maximum_f: int
    max_increase_f: int
    max_fan_percent: int
    advice: str


# Design, section 8. One type per entry.
COOKER_TYPES: dict[str, CookerType] = {
    "kettle": CookerType(180, 325, 75, 100, "Close the bottom vents and leave the top vent slightly open"),
    "kamado": CookerType(
        180,
        300,
        50,
        30,
        "It cools slowly, so an overshoot cannot be undone quickly. Top vent 1/8 to 1/4 inch. "
        "Cap the fan near 30% on the device",
    ),
    "other": CookerType(180, 275, 50, 100, ""),
}


def default_config_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mcp-server-fireboard"


@dataclass(frozen=True)
class Settings:
    token: str | None = field(default=None, repr=False)
    config_dir: Path = field(default_factory=default_config_dir)
    allow_writes: bool = False  # the Drive tools send nothing unless this is explicitly on
    dry_run: bool = False
    call_budget: int = MAX_CALL_BUDGET  # calls per 5 minutes
    mqtt_url: str | None = field(default=None, repr=False)  # may hold a password
    mqtt_username: str | None = None
    mqtt_password: str | None = field(default=None, repr=False)
    mqtt_password_file: str | None = None
    mqtt_topic_prefix: str = "fireboard"
    mqtt_discovery_prefix: str = "homeassistant"
    ble_merge: bool = False  # track takes Bluetooth readings from the broker
    ble_device: str | None = None  # the key of the device that the ble command reads
    ble_address: str | None = field(default=None, repr=False)  # and where it is on the air: private, never shown
    feedback: bool = False
    api_url: str | None = DEFAULT_API_URL  # None: a bad FIREBOARD_API_URL, so no call is made
    cookers: tuple[Cooker, ...] = ()
    # What was wrong while loading, one sentence each; logged at startup and shown by fireboard_get_status.
    problems: tuple[str, ...] = ()


def _short(value: Any) -> str:
    return repr(str(value)[:20])


def _read_file(directory: Path, problems: list[str]) -> dict[str, Any]:
    try:
        text = (directory / "config.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        problems.append("config.json could not be read, so it was ignored.")
        return {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        problems.append("config.json is not valid JSON, so it was ignored.")
        return {}
    if not isinstance(data, dict):
        problems.append("config.json must hold a JSON object, so it was ignored.")
        return {}
    return data


def _raw(env: Mapping[str, str], data: Mapping[str, Any], name: str) -> Any:
    """The environment's value if it is set and not blank, else config.json's, else None."""
    value = env.get(name)
    if value is not None and value.strip():
        return value.strip()
    if name in ENVIRONMENT_ONLY:
        return None
    found = data.get(SETTINGS_ENV[name])
    return None if isinstance(found, str) and not found.strip() else found


def _flag(raw: Any, name: str, default: bool, on_error: bool, problems: list[str]) -> bool:
    if raw is None:
        return default
    word = str(raw).strip().lower()
    if word in _ON:
        return True
    if word in _OFF:
        return False
    problems.append(f"{name} must be 1 or 0 (or on, off, true, false), not {_short(raw)}; using {int(on_error)}.")
    return on_error


def _whole(raw: Any) -> int | None:
    """A whole number from a number or a digit string; None for anything else, true and false included."""
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _text(raw: Any, name: str, problems: list[str]) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip()
    problems.append(f"{name} must be text, so it was ignored.")
    return None


def _budget(raw: Any, problems: list[str]) -> int:
    if raw is None:
        return MAX_CALL_BUDGET
    value = _whole(raw)
    if value is None or not MIN_CALL_BUDGET <= value <= MAX_CALL_BUDGET:
        problems.append(
            f"FIREBOARD_CALL_BUDGET must be a whole number from {MIN_CALL_BUDGET} to {MAX_CALL_BUDGET}, "
            f"not {_short(raw)}; using {MAX_CALL_BUDGET}."
        )
        return MAX_CALL_BUDGET
    return value


def _mqtt_url(raw: Any, problems: list[str]) -> str | None:
    url = _text(raw, "FIREBOARD_MQTT_URL", problems)
    if url is None:
        return None
    try:
        parts = urlsplit(url)
        good = parts.scheme in ("mqtt", "mqtts") and bool(parts.hostname) and parts.port != 0
    except ValueError:
        good = False
    if not good:  # the value is not repeated: it may hold a password
        problems.append("FIREBOARD_MQTT_URL must look like mqtt://host or mqtts://host:port; MQTT is off.")
        return None
    return url


def _prefix(raw: Any, name: str, default: str, problems: list[str]) -> str:
    value = _text(raw, name, problems)
    if value is None:
        return default
    if any(c in "+#" or c.isspace() or not c.isprintable() for c in value) or "" in value.split("/"):
        problems.append(f"{name} must be a topic with no wildcard, space, or empty level; using {default}.")
        return default
    return value


def _device_key(raw: Any, problems: list[str]) -> str | None:
    key = _text(raw, "FIREBOARD_BLE_DEVICE", problems)
    if key is None or re.fullmatch(r"[0-9a-f]{8}", key):
        return key
    problems.append(
        "FIREBOARD_BLE_DEVICE must be a device's key, the 8 characters that fireboard_get_status shows; it was ignored."
    )
    return None


def _address(raw: Any, problems: list[str]) -> str | None:
    address = _text(raw, "FIREBOARD_BLE_ADDRESS", problems)
    if address is None:
        return None
    if not re.fullmatch(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", address):  # not repeated: it may be a real one
        problems.append("FIREBOARD_BLE_ADDRESS must be six pairs of hex digits with colons; it was ignored.")
        return None
    hide_address(address)
    return address.upper()


def is_loopback_url(url: str) -> bool:
    """A plain address on this machine, with nothing after the host and port."""
    if any(c in "\\@" or c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises on a port that is not a number
        if parts.scheme not in ("http", "https") or not host or parts.path not in ("", "/"):
            return False
        if parts.query or parts.fragment:
            return False
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _api_url(raw: Any, problems: list[str]) -> str | None:
    if raw is None:
        return DEFAULT_API_URL
    url = str(raw).strip()
    if is_loopback_url(url):
        return url.rstrip("/")
    problems.append(
        "FIREBOARD_API_URL accepts only a loopback address, for the simulator, so no call will be made. "
        "Unset it to use FireBoard."
    )
    return None


def is_token(text: str) -> bool:
    """Whether this can be sent as a token: printable ASCII with no space."""
    return bool(text) and all("!" <= c <= "~" for c in text)


def write_token(directory: Path, token: str) -> Path:
    """Store the token for ``load_settings``, readable by its owner only. The old one stays until the new is whole."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / TOKEN_FILE
    new = directory / f".{TOKEN_FILE}.{secrets.token_hex(8)}"
    try:
        with open(os.open(new, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
            file.write(token + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, path)
    except BaseException:
        new.unlink(missing_ok=True)
        raise
    return path


def _token(env: Mapping[str, str], data: Mapping[str, Any], directory: Path, problems: list[str]) -> str | None:
    if "token" in data:
        problems.append("config.json's token is not read; use FIREBOARD_TOKEN or the login command.")
    token = _raw(env, data, "FIREBOARD_TOKEN")
    source = "FIREBOARD_TOKEN"
    if token is None:
        source = "The token file"
        try:
            token = (directory / TOKEN_FILE).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError):
            problems.append("The token file could not be read.")
            return None
    if not is_token(token):
        problems.append(f"{source} does not hold a token, so it was ignored.")
        return None
    hide_token(token)
    return str(token)


# The fields of a profile in config.json besides "type". One per line.
_COOKER_KEYS = (
    "channel",
    "device",
    "minimum_f",
    "maximum_f",
    "max_increase_f",
    "max_fan_percent",
    "advice",
)


def _cooker(name: str, raw: Any) -> Cooker | str:
    """The profile, or what is wrong with it."""
    if not isinstance(raw, dict):
        return "it must be an object"
    unknown = sorted(set(raw) - {"type", *_COOKER_KEYS})
    if unknown:
        return f"it has an unknown field {_short(unknown[0])}"
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in COOKER_TYPES:
        return f"type must be one of {', '.join(COOKER_TYPES)}"
    base = COOKER_TYPES[kind]

    numbers: dict[str, int] = {}
    # field, default, lowest, highest
    for key, default, low, high in (
        ("channel", None, 1, MAX_CHANNEL),
        ("minimum_f", base.minimum_f, base.minimum_f, TOP_SETPOINT_F),
        ("maximum_f", base.maximum_f, base.minimum_f, TOP_SETPOINT_F),
        ("max_increase_f", base.max_increase_f, 1, TOP_SETPOINT_F - base.minimum_f),
        ("max_fan_percent", base.max_fan_percent, 1, 100),
    ):
        value = _whole(raw.get(key, default))
        if value is None or not low <= value <= high:
            return f"{key} must be a whole number from {low} to {high}"
        numbers[key] = value
    if numbers["minimum_f"] > numbers["maximum_f"]:
        return "minimum_f is above maximum_f"

    device = raw.get("device")
    if device is not None and (not isinstance(device, str) or not device.strip()):
        return "device must be a device's title or key"
    advice = raw.get("advice", base.advice)
    if not isinstance(advice, str):
        return "advice must be text"
    return Cooker(
        name=name,
        type=kind,
        device=device.strip() if isinstance(device, str) else None,
        advice=advice,
        **numbers,
    )


def _cookers(data: Mapping[str, Any], problems: list[str]) -> tuple[Cooker, ...]:
    raw = data.get("cookers")
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        problems.append("config.json's cookers must be an object of name to profile, so none were loaded.")
        return ()
    # Writes match a name ignoring case and spaces, so two names that differ only in those are ambiguous.
    folded = [_fold(name) for name in raw]
    cookers: list[Cooker] = []
    for (name, profile), key in zip(raw.items(), folded, strict=True):
        clean = name.strip()
        if not key or len(clean) > 80 or not clean.isprintable():
            problems.append(f"A cooker name {_short(name)} is not usable, so that profile was left out.")
        elif folded.count(key) > 1:
            problems.append(f"Cooker {_short(name)} is named twice, so neither profile was loaded.")
        elif isinstance(result := _cooker(clean, profile), str):
            problems.append(f"Cooker {_short(name)} was left out: {result}.")
        else:
            cookers.append(result)
    return tuple(cookers)


def _fold(name: str) -> str:
    return "".join(name.split()).casefold()


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    problems: list[str] = []
    override = (env.get("FIREBOARD_CONFIG_DIR") or "").strip()
    directory = Path(override).expanduser() if override else default_config_dir(env)
    data = _read_file(directory, problems)
    defaults = Settings(config_dir=directory)

    def flag(name: str, on_error: bool) -> bool:
        return _flag(_raw(env, data, name), name, False, on_error, problems)

    def text(name: str) -> str | None:
        return _text(_raw(env, data, name), name, problems)

    def prefix(name: str, default: str) -> str:
        return _prefix(_raw(env, data, name), name, default, problems)

    mqtt_url = _mqtt_url(_raw(env, data, "FIREBOARD_MQTT_URL"), problems)
    ble_merge = flag("FIREBOARD_BLE_MERGE", on_error=False)
    if ble_merge and mqtt_url is None:
        problems.append("FIREBOARD_BLE_MERGE needs a broker in FIREBOARD_MQTT_URL, so no Bluetooth reading is merged.")

    return Settings(
        token=_token(env, data, directory, problems),
        config_dir=directory,
        allow_writes=flag("FIREBOARD_ALLOW_WRITES", on_error=False),
        dry_run=flag("FIREBOARD_DRY_RUN", on_error=True),
        call_budget=_budget(_raw(env, data, "FIREBOARD_CALL_BUDGET"), problems),
        mqtt_url=mqtt_url,
        mqtt_username=text("FIREBOARD_MQTT_USERNAME"),
        mqtt_password=text("FIREBOARD_MQTT_PASSWORD"),
        mqtt_password_file=text("FIREBOARD_MQTT_PASSWORD_FILE"),
        mqtt_topic_prefix=prefix("FIREBOARD_MQTT_TOPIC_PREFIX", defaults.mqtt_topic_prefix),
        mqtt_discovery_prefix=prefix("FIREBOARD_MQTT_DISCOVERY_PREFIX", defaults.mqtt_discovery_prefix),
        ble_merge=ble_merge,
        ble_device=_device_key(_raw(env, data, "FIREBOARD_BLE_DEVICE"), problems),
        ble_address=_address(_raw(env, data, "FIREBOARD_BLE_ADDRESS"), problems),
        feedback=flag("FIREBOARD_FEEDBACK", on_error=False),
        api_url=_api_url(_raw(env, data, "FIREBOARD_API_URL"), problems),
        cookers=_cookers(data, problems),
        problems=tuple(problems),
    )
