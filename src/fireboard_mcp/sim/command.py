"""``mcp-server-fireboard simulate``: the simulator on a loopback port.

It binds 127.0.0.1 and nothing else, with no option to change that. The settings it prints give the other commands
their own config directory, so a simulated cook never reaches the real state.db or token file. That directory is
made for this run and removed at its end.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cloud import TOKEN, Simulator
from .cooks import COOKS

HOST = "127.0.0.1"
DEFAULT_PORT = 8723


def add_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    parser = sub.add_parser("simulate", parents=[common], help="Run a fake FireBoard cloud on this machine")
    parser.add_argument("--cook", choices=tuple(COOKS), default="steady", help="which cook to play")
    parser.add_argument("--speed", type=float, default=1.0, metavar="N", help="play N times faster")
    parser.add_argument("--at", default="start", metavar="MOMENT", help="where in the cook to begin")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"on {HOST}; 0 picks one (%(default)s)")
    parser.set_defaults(run=run)


def settings(port: int, config_dir: Path) -> dict[str, str]:
    return {
        "FIREBOARD_API_URL": f"http://{HOST}:{port}",
        "FIREBOARD_CONFIG_DIR": str(config_dir),
        "FIREBOARD_TOKEN": TOKEN,  # so that a real one in the shell is not used
    }


def write_config(sim: Simulator, config_dir: Path) -> None:
    """A cooker profile for each Drive, so that the Drive tools have one."""
    driven = [box for box in sim.script.boxes if any(run.fire for run in box.runs)]
    cookers = {}
    for box in driven:
        profile: dict[str, Any] = {"type": "kettle", "channel": 1}
        if len(sim.script.boxes) > 1:
            profile["device"] = box.title
        cookers[f"kettle {box.number}" if len(driven) > 1 else "kettle"] = profile
    (config_dir / "config.json").write_text(json.dumps({"cookers": cookers}, indent=2) + "\n", encoding="utf-8")


async def serve(sim: Simulator, port: int, ready: Callable[[int, Any], None]) -> None:
    """Listen on loopback until stopped. ``ready`` gets the port and the uvicorn server."""
    import uvicorn

    class Server(uvicorn.Server):
        async def startup(self, sockets: Any = None) -> None:
            await super().startup(sockets)
            if self.started:
                ready(self.servers[0].sockets[0].getsockname()[1], self)

    config = uvicorn.Config(sim, host=HOST, port=port, lifespan="off", log_config=None, access_log=False, ws="none")
    await Server(config).serve()


def run(args: argparse.Namespace) -> None:
    config_dir = Path(tempfile.mkdtemp(prefix="fireboard-sim-"))
    try:
        try:
            sim = Simulator(args.cook, at=args.at, speed=args.speed, clock=time.time)
        except ValueError as e:
            sys.exit(f"mcp-server-fireboard: {e}")
        write_config(sim, config_dir)

        def ready(port: int, _server: Any) -> None:
            print(f"Simulating the {sim.cook} cook: {sim.script.shows}.")
            print(f"Moments: {', '.join(sim.moments)}. Nothing here reaches FireBoard.")
            print("In another terminal, set these, then run any command:\n")
            for name, value in settings(port, config_dir).items():
                print(f"export {name}={shlex.quote(value)}")
            print("\nCtrl-C stops it.", flush=True)

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve(sim, args.port, ready))
    except (OSError, OverflowError) as e:
        sys.exit(f"mcp-server-fireboard: cannot listen on {HOST}:{args.port}: {e}")
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)
