"""Entry point: ``mcp-server-fireboard [serve|call] [--version]``.

serve   speak MCP: stdio by default (the client launches it), or --http for a long-lived service behind
        Cloudflare Access (remote.py). --dry-run makes Drive tools report what they would send.
call    call one tool exactly as the model would (through an in-process MCP client, so arguments are
        validated the same way) and print the result: ``call fireboard_get_status``, ``call tools``.

A new command is a function that adds its parser, and one line in ``COMMANDS``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
from collections.abc import Callable
from typing import Any

from . import __version__, redaction, remote
from .logsafe import setup_logging

PROG = "mcp-server-fireboard"
DEFAULT_PORT = 8722
DEFAULT_PATH = "/fireboard/mcp"


def _setup_logging(args: argparse.Namespace, default: int = logging.INFO) -> None:
    redaction.install()
    setup_logging(logging.DEBUG if getattr(args, "verbose", 0) else default)


def _apply_dry_run(args: argparse.Namespace) -> None:
    if getattr(args, "dry_run", False):
        os.environ["FIREBOARD_DRY_RUN"] = "1"  # read by load_settings in the server's lifespan


# --- serve ----------------------------------------------------------------------------------
def _run_serve(args: argparse.Namespace) -> None:
    _apply_dry_run(args)
    _setup_logging(args)
    # Imported here so `--version` and argument errors don't pay for the MCP server's imports.
    from .server import mcp

    if getattr(args, "http", False):
        try:
            remote.serve_http(mcp, remote.http_config(args))
        except remote.ConfigError as exc:
            print(f"{PROG}: {exc}", file=sys.stderr)
            sys.exit(2)
    else:
        mcp.run()  # stdio: JSON-RPC over stdin and stdout


def _add_serve(sub: Any, common: argparse.ArgumentParser) -> None:
    serve = sub.add_parser("serve", parents=[common], help="Run the MCP server (stdio by default, or --http)")
    serve.add_argument("--dry-run", action="store_true", help="Drive tools send nothing (FIREBOARD_DRY_RUN=1)")
    remote.add_http_arguments(serve, default_port=DEFAULT_PORT, default_path=DEFAULT_PATH)
    serve.set_defaults(run=_run_serve)


# --- call -----------------------------------------------------------------------------------
async def _call(args: argparse.Namespace) -> int:
    from mcp import Client

    from .server import mcp

    tool_args: dict[str, object] = {}
    for pair in args.args:
        key, sep, raw = pair.partition("=")
        if not sep:
            print(f"arguments are key=value, got {pair!r}", file=sys.stderr)
            return 2
        try:
            tool_args[key] = json.loads(raw)  # limit=3 -> 3, target=null -> None
        except json.JSONDecodeError:
            tool_args[key] = raw  # probe=Brisket -> a string
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
        if args.tool == "tools":
            for tool in tools:
                print(f"{tool.name:<32} {(tool.description or '').splitlines()[0]}")
            return 0
        names = {tool.name for tool in tools}
        short = f"fireboard_{args.tool}"
        result = await client.call_tool(short if args.tool not in names and short in names else args.tool, tool_args)
    if result.is_error:
        print(" ".join(getattr(part, "text", "") for part in result.content) or "error", file=sys.stderr)
        return 1
    body = result.structured_content
    if isinstance(body, dict) and set(body) == {"result"}:
        body = body["result"]
    print(json.dumps(body, indent=2))
    return 0


def _run_call(args: argparse.Namespace) -> None:
    _apply_dry_run(args)
    _setup_logging(args, default=logging.WARNING)
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run(_call(args)))
    sys.exit(130)


def _add_call(sub: Any, common: argparse.ArgumentParser) -> None:
    call = sub.add_parser("call", parents=[common], help="Call one tool as the model would and print the result")
    call.add_argument("tool", help="tool name, or 'tools' to list them")
    call.add_argument("args", nargs="*", metavar="key=value", help="tool arguments (values are JSON if they parse)")
    call.add_argument("--dry-run", action="store_true", help="Drive tools send nothing")
    call.set_defaults(run=_run_call)


# --- main -----------------------------------------------------------------------------------
# One command per line.
COMMANDS: tuple[Callable[[Any, argparse.ArgumentParser], None], ...] = (
    _add_serve,
    _add_call,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="MCP server for FireBoard")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.set_defaults(run=_run_serve)  # no command: serve over stdio
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="count", default=0, help="debug logging")
    sub = parser.add_subparsers(dest="cmd")
    for add in COMMANDS:
        add(sub, common)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.run(args)
