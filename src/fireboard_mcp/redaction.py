"""What this server adds to the shared log redactor: FireBoard tokens and device UUIDs.

``install()`` registers the rules with ``logsafe``; the command line calls it whenever it sets up logging,
and calling it again adds nothing. A token is masked even when address redaction is off; a UUID is an
identifier, so it is masked whenever addresses are. It is not done at import, so the shared log tests see
the shared rules only.
"""

from __future__ import annotations

import re

from .logsafe import register_custom_pattern, register_identifier_pattern


def install() -> None:
    # A run of 40 hex digits, the word "Token" before a long value, and the login reply's {"key": "..."}.
    register_custom_pattern(r"(?<![0-9A-Za-z])[0-9a-fA-F]{40}(?![0-9A-Za-z])", "[token redacted]")
    register_custom_pattern(r"(\bToken\s+)[A-Za-z0-9._-]{16,}", r"\1[redacted]")
    register_custom_pattern(r"""(["']key["']\s*:\s*["'])[A-Za-z0-9._-]{16,}""", r"\1***")
    register_identifier_pattern(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b", "[uuid redacted]")


def hide_token(token: str) -> None:
    """Mask this exact token too, whatever its shape."""
    register_custom_pattern(re.escape(token), "[token redacted]")


def hide_address(address: str) -> None:
    """Mask this Bluetooth address whole, also as BlueZ writes it in a D-Bus path, with underscores."""
    register_custom_pattern("(?i)" + "[:_-]?".join(address.split(":")), "[address redacted]")
