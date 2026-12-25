"""A fake FireBoard cloud that plays scripted cooks, for tests and for ``mcp-server-fireboard simulate``.

It is an ASGI app. In a test nothing opens a socket, and nothing sleeps: ``tests/simulated.py`` puts the real
client on it through httpx2's ASGI transport. Pick a cook, then move its time::

    sim = Simulator("stall")                               # COOKS lists them all; sim.moments names its times
    source = CloudSource(simulated.connect(sim, tmp_path)) # client, store, and budget on sim.clock
    sim.goto("stalled")                                    # or sim.advance(minutes=10)
    snapshot = await source.snapshot("read")

For a command or a tool that calls ``api.connect`` itself, call ``simulated.install(sim, monkeypatch)`` first.
For what goes
wrong there are ``sim.drive`` (how a write is taken), ``sim.fail`` (a status, or a lost request), ``sim.token``,
and ``sim.nested_log_age``; ``sim.requests`` and ``sim.writes`` say what arrived.
"""

from .cloud import LIMIT, TOKEN, Clock, DriveFaults, Simulator
from .cooks import COOKS

__all__ = ["COOKS", "LIMIT", "TOKEN", "Clock", "DriveFaults", "Simulator"]
