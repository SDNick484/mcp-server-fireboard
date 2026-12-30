"""Entry point: ``mcp-server-fireboard [serve|track|ble|call|login|check|doctor] [--version]``.

serve   speak MCP: stdio by default (the client launches it), or --http for a long-lived service behind
        Cloudflare Access (remote.py). --dry-run makes Drive tools report what they would send.
track   poll FireBoard and keep the history, until stopped: the service to run next to serve.
ble     experimental: read a FireBoard over Bluetooth and publish its readings to MQTT, for ``track`` to merge.
        For a machine with a radio near the FireBoard. It only reads.
call    call one tool exactly as the model would (through an in-process MCP client, so arguments are
        validated the same way) and print the result: ``call fireboard_get_status``, ``call tools``.
login   ask for a FireBoard email and password, and store the token that FireBoard gives for them.
check   say whether a token is configured, whether it works, and which devices are there (one call).
doctor  report the setup, the budget, what is unverified, and the last errors (--online: one call too).
        --dump DIR writes FireBoard's answers, scrubbed, to a new directory instead (up to 8 calls).

A new command is a function that adds its parser, and one line in ``COMMANDS``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import sys
import threading
import warnings
from collections.abc import Callable, Coroutine
from pathlib import Path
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
    from .app import health_check
    from .server import mcp

    if getattr(args, "http", False):
        try:
            remote.serve_http(mcp, remote.http_config(args), health_check=health_check)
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


# --- track ----------------------------------------------------------------------------------
LEAVE_S = 2.0


def _until_stopped(work: Coroutine[Any, Any, None]) -> None:
    """Run a service, and leave soon after it has stopped."""
    # aiomqtt needs a loop that can watch a socket, and the default one on Windows cannot.
    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with contextlib.suppress(KeyboardInterrupt), asyncio.Runner(loop_factory=loop) as runner:  # a second Ctrl-C
        runner.run(work)
        # Python waits for every thread before it exits, and one may hang in a name lookup or on a dead disk.
        # The state file takes that: each change is one transaction.
        leave = threading.Timer(LEAVE_S, os._exit, (0,))
        leave.daemon = True
        leave.start()


def _run_track(args: argparse.Namespace) -> None:
    _setup_logging(args)
    from . import track
    from .config import load_settings

    _until_stopped(track.run(load_settings()))


def _add_track(sub: Any, common: argparse.ArgumentParser) -> None:
    track = sub.add_parser("track", parents=[common], help="Poll FireBoard and keep the history, until stopped")
    track.set_defaults(run=_run_track)


# --- ble ------------------------------------------------------------------------------------
BLE = """\
Experimental: this command has never run against a real FireBoard. It reads the probes of one FireBoard over Bluetooth
and publishes them to the MQTT broker, where track merges them when FIREBOARD_BLE_MERGE is on. Run it on a Linux
machine with a Bluetooth radio near the FireBoard. It only reads, and cannot control the Drive.

With a Drive running, do not use it until F-BLE-DRIVE in HARDWARE_VALIDATION.md is checked: nobody knows yet what the
fan does while something is connected over Bluetooth.

It needs the [ble] extra, FIREBOARD_MQTT_URL, FIREBOARD_BLE_DEVICE, and FIREBOARD_BLE_ADDRESS. It needs no FireBoard
login, and makes no call to FireBoard."""


def _run_ble(args: argparse.Namespace) -> None:
    _setup_logging(args)
    from . import ble_host
    from .config import load_settings

    settings = load_settings()
    try:
        if args.request:
            raise ble_host.CannotStart(ble_host.READ_ONLY)
        connect = ble_host.prepare(settings)
    except ble_host.CannotStart as e:
        print(f"{PROG}: {e}", file=sys.stderr)
        sys.exit(2)
    _until_stopped(ble_host.run(settings, connect))


def _add_ble(sub: Any, common: argparse.ArgumentParser) -> None:
    ble = sub.add_parser(
        "ble",
        parents=[common],
        help="Experimental: read a FireBoard over Bluetooth and publish to MQTT, until stopped",
        description=BLE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Whatever is asked of it, such as a Drive target, gets an answer that says why not.
    ble.add_argument("request", nargs="*", help=argparse.SUPPRESS)
    ble.set_defaults(run=_run_ble)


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


# --- login ----------------------------------------------------------------------------------
NO_PASSWORD = (
    "If you sign in to FireBoard with another account, such as Google or Apple, yours may have no password. "
    "Set one with the password reset at fireboard.io, then run login again."
)


def _run_login(args: argparse.Namespace) -> None:
    _setup_logging(args, default=logging.WARNING)
    try:
        sys.exit(_login())
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. Nothing was stored.", file=sys.stderr)
        sys.exit(130)


def _login() -> int:
    from . import api
    from .config import DEFAULT_API_URL, load_settings, write_token
    from .errors import FireBoardError

    def fail(message: str) -> int:
        print(f"{PROG}: {message}", file=sys.stderr)
        return 1

    settings = load_settings()
    if settings.api_url is None:
        return fail("FIREBOARD_API_URL is not usable, so nothing can be sent; unset it to use FireBoard.")
    # Without a terminal the password would come from a pipe or a file, or be shown as it is typed.
    if not sys.stdin.isatty():
        return fail("login asks for a password, so it needs a terminal.")
    if settings.api_url != DEFAULT_API_URL:
        print(f"FIREBOARD_API_URL is set: this logs in to {settings.api_url} and not to FireBoard.")
    email = input("FireBoard email: ").strip()
    if not email:
        return fail("no email was given, so nothing was sent.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("FireBoard password (sent once, never stored): ")
    except getpass.GetPassWarning:
        return fail("this terminal cannot hide a password, so none was asked for.")
    if not password:
        return fail(f"no password was given, so nothing was sent. {NO_PASSWORD}")
    try:
        token = asyncio.run(api.connect(settings).login(email, password))
    except FireBoardError as e:
        return fail(f"{e} {NO_PASSWORD}" if e.code == "auth_failed" else str(e))
    try:
        path = write_token(settings.config_dir, token)
    except OSError as e:
        return fail(f"logged in, but the token could not be stored in {settings.config_dir}: {e.strerror}.")
    print(f"Logged in. The token is stored in {path}, readable only by you. Restart the server if it is running.")
    if os.environ.get("FIREBOARD_TOKEN", "").strip():
        print("FIREBOARD_TOKEN is also set, and it is used instead of the stored token.")
    return 0


def _add_login(sub: Any, common: argparse.ArgumentParser) -> None:
    login = sub.add_parser("login", parents=[common], help="Log in to FireBoard and store the token")
    login.set_defaults(run=_run_login)


# --- check and doctor -----------------------------------------------------------------------
def _report(args: argparse.Namespace) -> None:
    _setup_logging(args, default=logging.CRITICAL)  # what went wrong is in the report
    from .config import load_settings
    from .doctor import run_check, run_doctor, run_dump

    settings = load_settings()
    if args.cmd == "check":
        work = run_check(settings)
    elif args.dump is not None:
        work = run_dump(settings, Path(args.dump), say=lambda line: print(line, flush=True))
    else:
        work = run_doctor(settings, online=args.online, verbose=bool(args.verbose))
    with contextlib.suppress(KeyboardInterrupt):
        ok, lines = asyncio.run(work)
        print("\n".join(lines))
        sys.exit(0 if ok else 1)
    sys.exit(130)


def _add_check(sub: Any, common: argparse.ArgumentParser) -> None:
    check = sub.add_parser("check", parents=[common], help="Is it configured, does the token work, what is there")
    check.set_defaults(run=_report)


def _add_doctor(sub: Any, common: argparse.ArgumentParser) -> None:
    doctor = sub.add_parser("doctor", parents=[common], help="Report the setup, budget, and last errors")
    what = doctor.add_mutually_exclusive_group()
    what.add_argument("--online", action="store_true", help="also try FireBoard, with one call")
    what.add_argument("--dump", metavar="DIR", help="write FireBoard's answers, scrubbed, to a new directory")
    doctor.set_defaults(run=_report)


# --- simulate -------------------------------------------------------------------------------
def _add_simulate(sub: Any, common: argparse.ArgumentParser) -> None:
    from .sim import command  # its arguments and what it runs live with the simulator

    command.add_parser(sub, common)


# --- main -----------------------------------------------------------------------------------
# One command per line.
COMMANDS: tuple[Callable[[Any, argparse.ArgumentParser], None], ...] = (
    _add_serve,
    _add_track,
    _add_ble,
    _add_call,
    _add_login,
    _add_simulate,
    _add_check,
    _add_doctor,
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
