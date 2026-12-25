"""The real client against the simulator, in process. ``fireboard_mcp.sim`` shows how to use these.

They live here because only ``api.py`` imports an HTTP client in the package (tests/test_api.py).
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import httpx2
import pytest

from fireboard_mcp import api, budget
from fireboard_mcp.config import Settings
from fireboard_mcp.sim import Simulator
from fireboard_mcp.store import FILE_NAME, Store


def transport(sim: Simulator) -> httpx2.ASGITransport:
    """Put this in place of ``api.open_transport``, or give it to ``FireBoardClient``."""
    return httpx2.ASGITransport(app=sim)


def connect(sim: Simulator, config_dir: Path, *, allow_writes: bool = False) -> api.FireBoardClient:
    """A client of this simulator, its store in ``config_dir`` and its budget on the same clock."""
    settings = Settings(token=sim.token, config_dir=config_dir, allow_writes=allow_writes)
    shared = budget.configure(Store(config_dir / FILE_NAME, sim.clock), settings.call_budget)
    return api.FireBoardClient(settings, shared, partial(transport, sim))


def install(sim: Simulator, monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test of a command or a tool: ``api.connect`` then talks to the simulator, on its clock."""
    monkeypatch.setattr(api, "open_transport", partial(transport, sim))
    monkeypatch.setattr(api, "Store", partial(Store, clock=sim.clock))
    monkeypatch.setenv("FIREBOARD_TOKEN", sim.token)
