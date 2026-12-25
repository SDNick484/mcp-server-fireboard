"""``login``: the password is asked for, sent once, and kept nowhere; only the token is stored."""

from __future__ import annotations

import getpass
import json
import os
import sqlite3
import stat
import warnings
from contextlib import closing
from pathlib import Path

import httpx2
import pytest

from fireboard_mcp import api, cli
from fireboard_mcp.config import load_settings, write_token

from .fake_cloud import FakeCloud

EMAIL = "user@example.com"
PASSWORD = "marker-password"
NEW_TOKEN = "marker-new-token-0123456789"
LOGIN = "/api/rest-auth/login/"


class Terminal:
    """The person at the keyboard."""

    def __init__(self) -> None:
        self.email = EMAIL
        self.password = PASSWORD
        self.is_terminal = True
        self.asked: list[str] = []


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> FakeCloud:
    cloud = FakeCloud()
    cloud.answers[LOGIN] = httpx2.Response(200, json={"key": NEW_TOKEN})
    monkeypatch.setattr(api, "open_transport", cloud.transport)
    return cloud


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Terminal:
    terminal = Terminal()

    def ask(prompt: str, answer: str) -> str:
        terminal.asked.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", lambda prompt="": ask(prompt, terminal.email))
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": ask(prompt, terminal.password))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: terminal.is_terminal, raising=False)
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    return terminal


def login() -> int:
    with pytest.raises(SystemExit) as done:
        cli.main(["login"])
    return done.value.code


def test_a_login_stores_the_token_and_only_the_token(terminal, cloud, monkeypatch, tmp_path, capsys):
    directory = tmp_path / "new" / "config"
    monkeypatch.setenv("FIREBOARD_CONFIG_DIR", str(directory))
    assert login() == 0
    assert cloud.sent == [("POST", LOGIN)] and cloud.bodies == [{"username": EMAIL, "password": PASSWORD}]
    assert load_settings().token == NEW_TOKEN
    if os.name == "posix":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE((directory / "token").stat().st_mode) == 0o600
    assert {p.name for p in directory.iterdir()} == {"state.db", "token"}
    for file in directory.iterdir():
        assert PASSWORD.encode() not in file.read_bytes() and EMAIL.encode() not in file.read_bytes()
    assert NEW_TOKEN.encode() not in (directory / "state.db").read_bytes()
    said = capsys.readouterr()
    assert str(directory / "token") in said.out
    assert "marker" not in said.out + said.err


def test_a_login_is_counted_as_a_read(terminal, cloud, config_dir):
    assert login() == 0
    with closing(sqlite3.connect(config_dir / "state.db")) as db:
        assert db.execute("SELECT kind FROM calls").fetchall() == [("read",)]


def test_the_password_has_no_option_and_no_variable(terminal, cloud, monkeypatch, capsys):
    parser = cli.build_parser()
    for words in (["--password", "x"], ["--email", "x"], ["x"]):
        with pytest.raises(SystemExit) as refused:
            parser.parse_args(["login", *words])
        assert refused.value.code == 2
    for name in ("FIREBOARD_PASSWORD", "FIREBOARD_EMAIL", "FIREBOARD_USERNAME", "PASSWORD"):
        monkeypatch.setenv(name, "from-the-environment")
    assert login() == 0
    assert len(terminal.asked) == 2 and "from-the-environment" not in json.dumps(cloud.bodies)


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_login_explains_an_account_without_a_password(terminal, cloud, config_dir, capsys, status):
    write_token(config_dir, "the-old-token")
    cloud.answers[LOGIN] = httpx2.Response(status, json={"non_field_errors": ["marker-text"]})
    assert login() == 1
    said = capsys.readouterr().err
    assert "auth_failed" in said and "Google" in said and "password reset" in said and "marker" not in said
    assert load_settings().token == "the-old-token" and len(cloud.sent) == 1


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx2.ConnectError("x"), "unreachable"),
        (httpx2.ReadTimeout("x"), "unreachable"),
        (httpx2.Response(429), "rate_limited"),
        (httpx2.Response(200, json={}), "bad_response"),
    ],
)
def test_other_failures_are_one_line_and_store_nothing(terminal, cloud, config_dir, capsys, answer, code):
    cloud.answers[LOGIN] = answer
    assert login() == 1
    said = capsys.readouterr().err
    assert said.startswith(f"mcp-server-fireboard: {code}: ") and said.count("\n") == 1
    assert not (config_dir / "token").exists() and len(cloud.sent) == 1


@pytest.mark.parametrize("missing", ["email", "password"])
def test_an_empty_answer_sends_nothing(terminal, cloud, capsys, missing):
    setattr(terminal, missing, "")
    assert login() == 1
    assert f"no {missing} was given" in capsys.readouterr().err and cloud.sent == []


def test_without_a_terminal_nothing_is_asked(terminal, cloud, capsys):
    terminal.is_terminal = False
    assert login() == 1
    assert "needs a terminal" in capsys.readouterr().err
    assert terminal.asked == [] and cloud.sent == []


def test_a_password_that_would_be_shown_is_not_asked_for(terminal, cloud, monkeypatch, capsys):
    def shown(prompt: str = "") -> str:
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, stacklevel=2)
        return PASSWORD

    monkeypatch.setattr(getpass, "getpass", shown)
    assert login() == 1
    assert "cannot hide a password" in capsys.readouterr().err and cloud.sent == []


@pytest.mark.parametrize("stop", [KeyboardInterrupt, EOFError])
def test_giving_up_at_the_prompt(terminal, cloud, monkeypatch, capsys, stop):
    def give_up(prompt: str = "") -> str:
        raise stop

    monkeypatch.setattr(getpass, "getpass", give_up)
    assert login() == 130
    assert "Nothing was stored" in capsys.readouterr().err and cloud.sent == []


def test_a_bad_address_sends_the_password_nowhere(terminal, cloud, monkeypatch, capsys):
    monkeypatch.setenv("FIREBOARD_API_URL", "https://other.example.com")
    assert login() == 1
    assert "FIREBOARD_API_URL" in capsys.readouterr().err
    assert terminal.asked == [] and cloud.sent == []


def test_a_login_to_the_simulator_says_so_first(terminal, cloud, monkeypatch, capsys):
    monkeypatch.setenv("FIREBOARD_API_URL", "http://127.0.0.1:8999")
    assert login() == 0
    assert "http://127.0.0.1:8999 and not to FireBoard" in capsys.readouterr().out
    assert cloud.requests[0].url.host == "127.0.0.1"


def test_a_token_in_the_environment_is_pointed_out(terminal, cloud, monkeypatch, capsys):
    monkeypatch.setenv("FIREBOARD_TOKEN", "marker-environment-token")
    assert login() == 0
    said = capsys.readouterr().out
    assert "FIREBOARD_TOKEN is also set" in said and "marker" not in said


def test_a_token_that_cannot_be_stored_is_said_and_not_shown(terminal, cloud, config_dir, capsys):
    (config_dir / "token").mkdir()  # a file cannot replace it
    assert login() == 1
    said = capsys.readouterr().err
    assert "could not be stored" in said and "marker" not in said
    assert {p.name for p in config_dir.iterdir()} == {"state.db", "token"}


def test_a_new_token_replaces_the_old_one_whole(tmp_path: Path, monkeypatch):
    path = write_token(tmp_path, "first")
    path.chmod(0o644)
    write_token(tmp_path, "second")
    assert path.read_text() == "second\n"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        write_token(tmp_path, "third")
    assert path.read_text() == "second\n" and [p.name for p in tmp_path.iterdir()] == ["token"]
