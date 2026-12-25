"""The command line: --version, `call`, and `serve --http`'s arguments."""

from __future__ import annotations

import argparse
import json
import os

import httpx2
import pytest

from fireboard_mcp import __version__, cli, remote, server

pytestmark = pytest.mark.anyio


def args(tool: str, *pairs: str) -> argparse.Namespace:
    return argparse.Namespace(tool=tool, args=list(pairs))


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"mcp-server-fireboard {__version__}"


def test_no_command_serves():
    assert cli.build_parser().parse_args([]).run is cli._run_serve
    assert cli.build_parser().parse_args(["serve"]).run is cli._run_serve


def test_http_defaults_are_this_servers_port_and_path():
    cfg = remote.http_config(cli.build_parser().parse_args(["serve", "--http"]), env={})
    assert (cfg.port, cfg.path) == (8722, "/fireboard/mcp")


def test_the_http_flags_are_the_shared_ones():
    parsed = cli.build_parser().parse_args(["serve", "--http", "--port", "9000", "--path", "/x/mcp"])
    cfg = remote.http_config(parsed, env={})
    assert (cfg.port, cfg.path) == (9000, "/x/mcp")


async def test_healthz_answers_over_http():
    app = remote.build_app(server.mcp, remote.HttpConfig())
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1") as http:
        response = await http.get(remote.HEALTH_PATH)
    assert response.status_code == 200


async def test_call_tools_lists_the_tools(capsys):
    assert await cli._call(args("tools")) == 0
    assert "fireboard_get_status" in capsys.readouterr().out


async def test_call_runs_a_tool_by_full_or_short_name(capsys):
    for name in ("fireboard_get_status", "get_status"):
        assert await cli._call(args(name)) == 0
        body = json.loads(capsys.readouterr().out)
        assert body["configured"] is False and body["writes_enabled"] is False


async def test_call_rejects_an_argument_without_an_equals_sign(capsys):
    assert await cli._call(args("fireboard_get_status", "oops")) == 2
    assert "key=value" in capsys.readouterr().err


async def test_call_reports_an_unknown_tool(capsys):
    assert await cli._call(args("fireboard_no_such_tool")) == 1
    assert capsys.readouterr().err.strip()


def test_dry_run_flag_sets_the_environment(monkeypatch):
    monkeypatch.setenv("FIREBOARD_DRY_RUN", "0")  # monkeypatch restores it; main() overwrites it
    monkeypatch.setattr(cli, "_call", lambda parsed: _done())
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    with pytest.raises(SystemExit):
        cli.main(["call", "--dry-run", "tools"])
    assert os.environ["FIREBOARD_DRY_RUN"] == "1"


async def _done() -> int:
    return 0
