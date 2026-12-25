"""Every FireBoard behavior this server relies on, and whether real hardware has confirmed it.

Each entry has an id (``F-...``, from the design's section 3) that:
  - code cites next to where it depends on it (``# ASSUMPTION F-...``),
  - README's verification table lists with its confidence and status,
  - HARDWARE_VALIDATION.md lists under the step that confirms it.

tests/test_assumptions.py fails if the three drift apart. To record a hardware result, change ``status``
to "hardware-verified" (or "hardware-contradicted") and say what was seen in ``note``.

Only the list is about FireBoard. The record, its statuses, and the queries come from the shared
``registry.py``. Confidence is about the claim, judged from its source:
  high   - read directly in FireBoard's documentation or in code that implements it
  medium - read in another project's code, or depends on things we cannot see
  low    - our own guess
"""

from __future__ import annotations

from collections.abc import Iterable

from .registry import Assumption, by_id, doctor_lines
from .registry import contradicted as _contradicted
from .registry import unverified as _unverified

__all__ = ["ASSUMPTIONS", "BY_ID", "Assumption", "contradicted", "doctor_lines", "unverified"]

ASSUMPTIONS: tuple[Assumption, ...] = (
    # One Assumption(...) after another; append new ones at the end.
    Assumption(
        "F-LIMIT-ALL",
        "Logins and writes count toward the limit of 17 calls in 5 minutes, like reads",
        "docs.fireboard.io/app/app-api/ gives one limit for all calls and names no exception",
        "medium",
    ),
    Assumption(
        "F-LIMIT-APP",
        "The FireBoard app and website on the same network do not use up the same limit",
        "our guess: the documentation says only that the limit is per IP address",
        "low",
    ),
    Assumption(
        "F-BLOCK",
        "A call made during a 429 block fails and makes the block longer",
        "docs.fireboard.io/app/app-api/: calls are blocked until the request rate falls below the threshold",
        "medium",
    ),
)

BY_ID = by_id(ASSUMPTIONS)


def unverified(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Not checked on hardware yet."""
    return _unverified(assumptions)


def contradicted(assumptions: Iterable[Assumption] = ASSUMPTIONS) -> list[Assumption]:
    """Checked on hardware and found wrong."""
    return _contradicted(assumptions)
