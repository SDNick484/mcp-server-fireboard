"""The repository is public: its files hold no address outside the documentation ranges, no UUID outside the
zero form, and no en or em dash.

Files synced from mcp-server-shared are checked there, not here: they cannot be edited here.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SHARED_MARKER = (
    "Shared by the " + "sibling servers"
)  # in two parts, or the sync script takes this file for a synced one

DOCUMENTATION_RANGES = [
    ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]
# Nobody's address: where a server binds, and the loopback it is reached on.
ALLOWED = {ipaddress.ip_address(a) for a in ("127.0.0.1", "0.0.0.0", "::1", "::")}

IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.]*\w)")
IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
UUID = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")
ZERO_UUID = re.compile(r"00000000-0000-0000-0000-0000000000[0-9]{2}")
DASHES = ("\u2013", "\u2014")

# Tests that need a private or malformed address on purpose list it here, one per line.
EXCEPTIONS: tuple[tuple[str, str], ...] = (
    # (file, text)
    # FireBoard's own ids, the same on every device: the service, and the characteristic that sends the readings.
    ("src/fireboard_mcp/ble_host.py", "-".join(("d6131640", "d7de", "11e4", "b9d6", "1681e6b88ec1"))),
    ("src/fireboard_mcp/ble_host.py", "-".join(("c2f780ec", "45e1", "452b", "a879", "327e3140d1f1"))),
)


def bad_addresses(text: str) -> list[str]:
    found = []
    for candidate in IPV4.findall(text) + IPV6.findall(text):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address not in ALLOWED and not any(address in net for net in DOCUMENTATION_RANGES):
            found.append(candidate)
    return found


def bad_uuids(text: str) -> list[str]:
    return [u for u in UUID.findall(text) if not ZERO_UUID.fullmatch(u)]


def repository_files() -> list[Path]:
    """Tracked files and new ones git does not ignore. Without git (a bare copy), every file that is not a cache."""
    command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    try:
        out = subprocess.run(command, cwd=ROOT, capture_output=True, check=True, timeout=60).stdout
        files = [ROOT / name for name in out.decode().split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", ".venv", ".queue", ".worktrees", "build", "dist", "__pycache__"}
        files = [p for p in ROOT.rglob("*") if not skip & set(p.relative_to(ROOT).parts)]
        files = [p for p in files if not any(part.endswith(("_cache", ".egg-info")) for part in p.parts)]
    return [p for p in files if p.is_file()]


def findings() -> list[str]:
    found = []
    for path in repository_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if path.suffix in (".py", ".sh") and SHARED_MARKER in text[:2000]:
            continue
        name = path.relative_to(ROOT).as_posix()
        for bad in bad_addresses(text) + bad_uuids(text) + [d for d in DASHES if d in text]:
            if (name, bad) not in EXCEPTIONS:
                found.append(f"{name}: {bad!r}")
    return found


def test_no_private_data_in_the_repository():
    assert findings() == []


def test_the_scan_reads_the_files():
    names = {p.relative_to(ROOT).as_posix() for p in repository_files()}
    assert {"README.md", "docs/specs/v1.md", "src/fireboard_mcp/config.py"} <= names


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (".".join(("10", "1", "2", "3")), True),
        (".".join(("192", "168", "7", "7")), True),
        ("fd00" + "::1", True),
        ("192.0.2.10", False),
        ("2001:db8::7", False),
        ("127.0.0.1", False),
    ],
)
def test_the_address_rule(address, expected):
    assert bool(bad_addresses(f"at {address} now")) is expected


def test_the_uuid_rule():
    assert bad_uuids("-".join(("1234abcd", "0000", "0000", "0000", "000000000001")))
    assert bad_uuids("00000000-0000-0000-0000-000000000001") == []
