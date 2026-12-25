"""Shared fixtures. Tests never use the network and never read the developer's own settings."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from fireboard_mcp import logsafe
from fireboard_mcp.config import SETTINGS_ENV
from fireboard_mcp.store import Store


# Async tests use anyio's plugin (pytest.mark.anyio), not pytest-asyncio: the MCP SDK's in-process Client
# needs fixture setup and teardown in one task.
@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def clean_log_rules() -> Iterator[None]:
    """The redactor's added rules are process-wide; a test starts with the shared ones only."""
    logsafe.clear_custom_patterns()
    logsafe.clear_identifier_patterns()
    yield


@pytest.fixture(autouse=True)
def clean_settings_environment(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """No FIREBOARD_* variable from the developer's shell reaches a test, and the config directory is empty.

    Returns the config directory, so a test can write a ``config.json`` or a token file into it.
    """
    for name in SETTINGS_ENV:
        monkeypatch.delenv(name, raising=False)
    # Its own directory, not tmp_path: a test that lists tmp_path (the synced ones do) must not see it.
    config = tmp_path_factory.mktemp("fireboard-config")
    monkeypatch.setenv("FIREBOARD_CONFIG_DIR", str(config))
    yield config


@pytest.fixture
def config_dir(clean_settings_environment: Path) -> Path:
    return clean_settings_environment


@pytest.fixture(autouse=True)
def store_without_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    """The state file is not forced to disk after each change, which is most of the time a test would take."""
    opened = Store._open

    def without_fsync(self: Store) -> sqlite3.Connection:
        db = opened(self)
        db.execute("PRAGMA synchronous = OFF")
        return db

    monkeypatch.setattr(Store, "_open", without_fsync)
