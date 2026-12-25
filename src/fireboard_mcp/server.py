"""The server: ``mcp`` (from app.py) with every tool module registered.

One import line per tool module below, written ``import fireboard_mcp.toolsets.<area>``. It is a plain
``import`` and not ``from .toolsets import <area>`` because ruff's isort rule merges the ``from`` form
into one line, which parallel branches would all edit. ``trim_tools`` runs last, once every tool is
registered. ``mcp`` is exported at module level: the shared authorization test imports it.
"""

from __future__ import annotations

import fireboard_mcp.toolsets.cook  # noqa: F401
import fireboard_mcp.toolsets.cooks  # noqa: F401
import fireboard_mcp.toolsets.drive  # noqa: F401
import fireboard_mcp.toolsets.feedback  # noqa: F401
import fireboard_mcp.toolsets.status  # noqa: F401

from .app import mcp
from .tools import trim_tools

__all__ = ["mcp"]

trim_tools(mcp)
