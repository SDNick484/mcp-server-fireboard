"""MCP tools, called through a real MCP client connected in-process.

This tests the contract the model sees: tools/list (names, titles, annotations, tiers, schemas) and results,
and that the README's tool and tier tables say the same. Every tool added later appends one line to
TOOL_NAMES.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp import Client

from fireboard_mcp import __version__, server
from fireboard_mcp.remote import tier_of

pytestmark = pytest.mark.anyio

# One name per line: each tool's task adds its own line and touches no other.
TOOL_NAMES = {
    "fireboard_get_status",
    "fireboard_get_cook",
    "fireboard_set_probe_target",
    "fireboard_list_cooks",
    "fireboard_get_cook_history",
    "fireboard_set_drive_target",
    "fireboard_drive_off",
}

# The one tool that is listed only with FIREBOARD_FEEDBACK=on. Not in TOOL_NAMES (the always-on list); the README
# tables list it, and test_send_feedback.py checks it with the switch on.
SWITCHED_TOOL = "fireboard_send_feedback"

# Nothing here is costly enough to need a person's yes.
TIERS = {"read", "power-off", "everyday"}
README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


async def tools(c: Client) -> dict:
    return {t.name: t for t in (await c.list_tools()).tools}


async def test_tool_names():
    async with Client(server.mcp) as c:
        assert set(await tools(c)) == TOOL_NAMES


async def test_every_tool_follows_the_naming_rule():
    async with Client(server.mcp) as c:
        for name in await tools(c):
            assert re.fullmatch(r"fireboard_[a-z]+(_[a-z]+)+", name), name


async def test_every_tool_has_title_description_and_annotations():
    # Without annotations a client must assume the worst. State them all.
    async with Client(server.mcp) as c:
        for t in (await tools(c)).values():
            assert t.title and t.description, t.name
            a = t.annotations
            assert a is not None and a.read_only_hint is not None and a.open_world_hint is False, t.name
            if not a.read_only_hint:
                assert a.destructive_hint is not None and a.idempotent_hint is not None, t.name


async def test_every_tool_description_says_when_to_use_it():
    async with Client(server.mcp) as c:
        for t in (await tools(c)).values():
            assert "Use it when" in (t.description or ""), t.name


async def test_every_tool_has_a_tier():
    registered = {t.name: t for t in server.mcp._tool_manager.list_tools()}
    assert set(registered) == TOOL_NAMES
    for name, t in registered.items():
        spec = tier_of(t.fn)
        assert spec is not None, f"{name} has no @tier"
        assert callable(spec.tier) or spec.tier in TIERS, f"{name}: {spec.tier!r}"


async def test_initialize_reports_the_package_version():
    async with Client(server.mcp) as c:
        assert c.server_info.version == __version__


def test_the_instructions_are_under_120_words_and_name_only_real_tools():
    text = server.mcp.instructions or ""
    assert len(text.split()) < 120
    assert set(re.findall(r"fireboard_[a-z_]+", text)) <= TOOL_NAMES


async def test_status_with_nothing_configured_still_answers():
    async with Client(server.mcp) as c:
        result = await c.call_tool("fireboard_get_status", {})
    assert not result.is_error
    status = result.structured_content
    assert status is not None
    assert status["configured"] is False and status["writes_enabled"] is False and status["dry_run"] is False
    assert status["call_budget"] == 15 and status["cookers"] == [] and status["problems"] == []
    assert "FIREBOARD_TOKEN" in status["hint"]


async def test_status_reports_the_configuration_and_never_the_token(config_dir, monkeypatch):
    monkeypatch.setenv("FIREBOARD_TOKEN", "marker-token-value")
    monkeypatch.setenv("FIREBOARD_ALLOW_WRITES", "1")
    monkeypatch.setenv("FIREBOARD_MQTT_URL", "mqtt://user:marker-password@broker.example.com")
    monkeypatch.setenv("FIREBOARD_CALL_BUDGET", "99")
    (config_dir / "config.json").write_text('{"cookers": {"egg": {"type": "kamado", "channel": 1}}}')
    async with Client(server.mcp) as c:
        result = await c.call_tool("fireboard_get_status", {})
    status = result.structured_content
    assert status is not None
    assert (status["configured"], status["writes_enabled"], status["mqtt_configured"]) == (True, True, True)
    assert "hint" not in status
    assert status["cookers"][0]["name"] == "egg" and status["cookers"][0]["maximum_f"] == 300
    assert len(status["problems"]) == 1 and "FIREBOARD_CALL_BUDGET" in status["problems"][0]
    assert "marker" not in str(result)


# --- the README's tool and tier tables --------------------------------------------------------
def table_rows(heading: str) -> dict[str, str]:
    """Rows of the table under ``## heading`` whose first cell is a tool name: name -> the second cell."""
    section = README.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(fireboard_[a-z_]+)` \| (.+?) \|$", section, re.M)
    names = [name for name, _ in rows]
    assert len(names) == len(set(names)), "a tool is listed twice"
    return dict(rows)


def test_the_readme_tool_table_is_the_tool_list():
    assert set(table_rows("Tools")) == TOOL_NAMES | {SWITCHED_TOOL}


def test_the_readme_tier_table_has_each_tools_tier():
    rows = table_rows("Who may call what")
    assert set(rows) == TOOL_NAMES | {SWITCHED_TOOL}
    registered = {t.name: t for t in server.mcp._tool_manager.list_tools()}
    for name, cell in rows.items():
        if name == SWITCHED_TOOL:  # not registered at import: test_send_feedback.py checks its tier
            assert cell == "`everyday`", cell
            continue
        spec = tier_of(registered[name].fn)
        assert spec is not None, name
        if not callable(spec.tier):
            assert cell == f"`{spec.tier}`", f"{name}: README says {cell}, the code says {spec.tier}"
