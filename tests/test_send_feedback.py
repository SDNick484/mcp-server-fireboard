"""fireboard_send_feedback: off unless FIREBOARD_FEEDBACK=on, and what one call writes and returns.

The shared module's own behavior (caps, scrubbing rules, rate limit, the link's shape) is tested in the shared
test_feedback.py. This file covers the wiring: the switch, the lifespan, the redaction rules, and the link.
Nothing here touches the network.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp import Client

from fireboard_mcp import __version__, server
from fireboard_mcp.remote import tier_of
from fireboard_mcp.toolsets.feedback import FEEDBACK_FILE, FEEDBACK_TOOL

from .test_tools import TOOL_NAMES

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parent.parent
REPO = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["urls"]["Homepage"]

# Placeholders only: this repository is public.
TOKEN = "marker-token-value-0123456789"
UUID = "00000000-0000-0000-0000-000000000042"
HEX40 = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def feedback_file(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FIREBOARD_FEEDBACK", "on")
    return config_dir / FEEDBACK_FILE


@pytest.fixture
async def client(feedback_file: Path):
    async with Client(server.mcp) as c:
        yield c


async def tools(c: Client) -> dict:
    return {t.name: t for t in (await c.list_tools()).tools}


async def send(c: Client, **args) -> dict:
    result = await c.call_tool(FEEDBACK_TOOL, args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def link_text(link: str) -> tuple[str, str]:
    query = parse_qs(urlsplit(link).query)
    return query["title"][0], query["body"][0]


# --- the switch --------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "   ", "off", "maybe"])
async def test_unset_off_or_bad_switch_leaves_the_tool_out(config_dir, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("FIREBOARD_FEEDBACK", value)
    async with Client(server.mcp) as c:
        listed = set(await tools(c))
    assert FEEDBACK_TOOL not in listed
    assert listed == TOOL_NAMES  # the always-on list is unchanged


async def test_on_lists_the_tool_while_the_server_runs_and_removes_it_on_stop(feedback_file, monkeypatch):
    assert server.mcp._tool_manager.get_tool(FEEDBACK_TOOL) is None
    async with Client(server.mcp) as c:
        assert FEEDBACK_TOOL in await tools(c)
    assert server.mcp._tool_manager.get_tool(FEEDBACK_TOOL) is None
    monkeypatch.delenv("FIREBOARD_FEEDBACK")  # the next start has the switch off
    async with Client(server.mcp) as c:
        assert FEEDBACK_TOOL not in await tools(c)


async def test_nothing_is_written_at_startup(feedback_file):
    async with Client(server.mcp):
        assert not feedback_file.exists()


async def test_the_tool_is_everyday_tier_with_the_act_annotations(client):
    listed = await tools(client)
    t = listed[FEEDBACK_TOOL]
    assert t.title and t.description and "Use it when" in t.description
    a = t.annotations
    assert (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint) == (False, False, False, False)
    registered = server.mcp._tool_manager.get_tool(FEEDBACK_TOOL)
    spec = tier_of(registered.fn)
    assert spec is not None and spec.tier == "everyday"


async def test_arguments_are_constrained(client):
    props = (await tools(client))[FEEDBACK_TOOL].input_schema["properties"]
    assert props["kind"]["enum"] == ["bug", "improvement", "feature"]
    assert props["source"]["enum"] == ["agent", "user"]
    assert props["summary"]["maxLength"] == 200 and props["detail"]["maxLength"] == 2000
    for bad in (
        {"kind": "rant", "summary": "x"},
        {"kind": "bug", "summary": ""},
        {"kind": "bug", "summary": "x", "tool": "a b"},
    ):
        assert (await client.call_tool(FEEDBACK_TOOL, bad)).is_error, bad


# --- one call ----------------------------------------------------------------------------------
async def test_a_call_writes_one_line_and_returns_a_link(client, feedback_file):
    out = await send(
        client,
        kind="improvement",
        summary="status has no unit field",
        tool="fireboard_get_status",
        detail="Cooker at 192.0.2.7, probe on AA:BB:CC:DD:EE:FF, token 0123456789abcdef0123456789abcdef01234567",
    )
    assert (out["saved"], out["status"], out["occurrences"]) == (True, "new", 1)
    (rec,) = lines(feedback_file)
    assert rec["kind"] == "improvement" and rec["tool"] == "fireboard_get_status" and rec["source"] == "agent"
    assert rec["server"] == "mcp-server-fireboard" and rec["version"] == __version__
    title, body = link_text(out["link"])
    assert out["link"].startswith(f"{REPO}/issues/new?")
    assert title.startswith("[improvement] fireboard_get_status: status has no unit field")
    assert "status has no unit field" in body
    assert "do not open it" in out["hint"] and "read the whole text first" in out["hint"]


async def test_a_repeat_is_counted_not_written_again(client, feedback_file):
    await send(client, kind="bug", summary="status is unclear")
    out = await send(client, kind="bug", summary="Status is unclear!")
    assert (out["status"], out["occurrences"]) == ("duplicate", 2)
    assert len(lines(feedback_file)) == 1


# --- the redaction rules apply here, without the command line's logging setup -----------------
async def test_the_token_the_uuids_and_token_shaped_values_are_scrubbed(config_dir, monkeypatch):
    # clean_log_rules (conftest) has cleared every rule, as a fresh process would have it: nothing
    # has called redaction.install() yet. The server must install the FireBoard rules itself.
    monkeypatch.setenv("FIREBOARD_FEEDBACK", "on")
    monkeypatch.setenv("FIREBOARD_TOKEN", TOKEN)
    async with Client(server.mcp) as c:
        out = await send(
            c,
            kind="bug",
            summary=f"token {TOKEN} was echoed",
            detail=f"device {UUID} and hash {HEX40} and Token abcdefghijklmnop1234 in one report",
        )
    stored = (config_dir / FEEDBACK_FILE).read_text()
    for secret in (TOKEN, UUID, HEX40, "abcdefghijklmnop1234"):
        assert secret not in stored, secret
        assert secret not in out["link"], secret
    assert "[uuid redacted]" in stored and "[token redacted]" in stored


async def test_the_token_is_scrubbed_when_it_has_no_token_shape(config_dir, monkeypatch):
    # The configured token is masked whatever its shape: a FireBoard token is an assumption until hardware
    # confirms it, so no rule may depend on its format.
    monkeypatch.setenv("FIREBOARD_FEEDBACK", "on")
    monkeypatch.setenv("FIREBOARD_TOKEN", TOKEN)
    async with Client(server.mcp) as c:
        await send(c, kind="bug", summary="plain words", detail=f"copied {TOKEN} by mistake")
    assert TOKEN not in (config_dir / FEEDBACK_FILE).read_text()
