"""FireBoard tokens and device UUIDs never reach a log line."""

from __future__ import annotations

import argparse
import logging

import pytest

from fireboard_mcp import cli, redaction
from fireboard_mcp.config import load_settings
from fireboard_mcp.logsafe import redact, redact_secrets

HEX_TOKEN = "0123456789abcdef" * 2 + "01234567"
UUID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def installed() -> None:
    redaction.install()


def test_setting_up_logging_installs_the_rules(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(redaction, "install", lambda: calls.append(True))
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    cli._setup_logging(argparse.Namespace(), default=logging.INFO)
    assert calls == [True]


def test_a_token_is_masked_even_with_address_redaction_off():
    for line in (f"token is {HEX_TOKEN}.", f"sent Token {HEX_TOKEN}", '{"key": "abcdefghij0123456789xyz"}'):
        assert HEX_TOKEN not in redact_secrets(line) and "abcdefghij0123456789" not in redact_secrets(line), line


def test_a_uuid_is_masked():
    assert UUID not in redact(f"GET devices/{UUID}/temps.json")


def test_the_configured_token_is_masked_whatever_its_shape(monkeypatch):
    monkeypatch.setenv("FIREBOARD_TOKEN", "odd+shaped/token")
    load_settings()
    assert "odd+shaped" not in redact_secrets("failed with odd+shaped/token")
