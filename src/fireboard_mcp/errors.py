"""The error tools raise.

A read error reaches the model as ``<code>: <one sentence>``. The codes are stable (design, section 6):
``not_configured``, ``auth_failed``, ``rate_limited``, ``over_budget``, ``unreachable``, ``bad_response``,
``state_unavailable``, ``unknown_device``, ``ambiguous_device``, ``unknown_probe``, ``unknown_cook``, and
``no_cook``. The Drive tools answer a refusal in their result instead, because a refusal is an answer.

The sentence never holds a name that came from FireBoard: those stay in data fields.
"""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError


class FireBoardError(ToolError):
    """Something the model or the person can act on: a stable ``code`` and one sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
