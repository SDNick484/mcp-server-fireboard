"""The service files, the container files, and the release workflow.

The install, the upgrades that keep what is the operator's, OpenRC, `login` as the service user, /healthz, and
an MCP call over HTTP are proven by deploy/alpine/smoke-test.sh (CI's `alpine` job); ha-deploy by
deploy/release/rehearse.sh (`release`); and the image by deploy/docker/smoke-test.sh (`docker`). These tests
cover what needs no container: the files are OpenRC and never systemd, they agree on names, paths, and ports,
the stop timeouts allow `track` to leave, the settings template holds placeholders only, and release.yml
publishes only on a version tag.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from fireboard_mcp import app, cli, remote, track
from fireboard_mcp.config import SETTINGS_ENV, load_settings

ROOT = Path(__file__).parent.parent
ALPINE = ROOT / "deploy" / "alpine"
DOCKER = ROOT / "deploy" / "docker"
SERVICES = ("mcp-server-fireboard", "mcp-server-fireboard-track")
INITD = tuple(f"{name}.initd" for name in SERVICES)
SCRIPTS = (
    "alpine/install.sh",
    "alpine/run.sh",
    "alpine/smoke-test.sh",
    "alpine/commit.sh",
    *(f"alpine/{name}" for name in INITD),
    "docker/smoke-test.sh",
    "release/build.sh",
    "release/rehearse.sh",
)
SH = shutil.which("sh")

# Names the services' environment file may set besides the FIREBOARD_* settings: the shared HTTP and Access ones.
HTTP_NAMES = {
    "MCP_HTTP_BIND",
    "MCP_HTTP_PORT",
    "MCP_HTTP_PATH",
    "MCP_PUBLIC_HOSTS",
    "MCP_ALLOWED_EMAILS",
    "MCP_ALLOWED_SERVICE_TOKENS",
    "MCP_AUTOMATION_TIERS",
    "MCP_SERVE_ARGS",
    "CF_ACCESS_TEAM_DOMAIN",
    "CF_ACCESS_AUD",
}


def alpine(name: str) -> str:
    return (ALPINE / name).read_text()


def env_lines(*, commented: bool) -> list[tuple[str, str]]:
    """(name, value) for the template's live settings, or for its commented-out examples."""
    prefix = "#" if commented else ""
    return re.findall(rf"^{prefix}([A-Z][A-Z0-9_]*)=(\S*)", alpine("env.example"), re.M)


def stop_timeout(initd: str) -> int:
    """The seconds OpenRC waits after SIGTERM before SIGKILL."""
    found = re.search(r'^retry="SIGTERM/(\d+)/SIGKILL/\d+"$', alpine(initd), re.M)
    assert found, initd
    return int(found[1])


# --- OpenRC, never systemd ----------------------------------------------------------------------
@pytest.mark.parametrize("name", SERVICES)
def test_the_service_scripts_are_openrc_and_run_as_the_service_user(name):
    initd = alpine(f"{name}.initd")
    assert initd.startswith("#!/sbin/openrc-run\n")
    assert f'name="{name}"' in initd
    assert 'command="/opt/mcp-server-fireboard/run.sh"' in initd
    assert 'command_user="mcp-fireboard:mcp-fireboard"' in initd
    assert 'directory="/var/lib/mcp-server-fireboard"' in initd
    assert 'supervisor="supervise-daemon"' in initd
    assert "depend()" in initd and "need net" in initd


def test_only_the_poller_passes_a_command():
    assert 'command_args="track"' in alpine("mcp-server-fireboard-track.initd")
    assert "command_args" not in alpine("mcp-server-fireboard.initd")


def test_nothing_in_the_repository_is_a_systemd_unit():
    assert not [p for p in ROOT.rglob("*.service") if ".venv" not in p.parts and ".git" not in p.parts]
    for name in SCRIPTS:
        text = (ROOT / "deploy" / name).read_text().lower()
        assert "systemd" not in text and "systemctl" not in text, name


def test_the_service_files_agree_on_names_and_paths():
    install, run = alpine("install.sh"), alpine("run.sh")
    assert "USER_NAME=mcp-fireboard" in install and f'SERVICES="{" ".join(SERVICES)}"' in install
    assert "PREFIX=/opt/mcp-server-fireboard" in install and "STATE=/var/lib/mcp-server-fireboard" in install
    assert "ETC=/etc/mcp-server-fireboard" in install
    assert '"$HERE/$service.initd" "/etc/init.d/$service"' in install
    assert '"$BIN" -m fireboard_mcp serve --http' in run
    assert 'export FIREBOARD_CONFIG_DIR="${FIREBOARD_CONFIG_DIR:-/var/lib/mcp-server-fireboard}"' in run
    assert "/etc/mcp-server-fireboard/env" in run


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
@pytest.mark.parametrize("name", SCRIPTS)
def test_the_shell_scripts_parse(name):
    assert SH is not None
    done = subprocess.run([SH, "-n", str(ROOT / "deploy" / name)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_the_scripts_are_executable():
    for name in SCRIPTS:
        if not name.endswith("commit.sh"):  # sourced, never run
            assert (ROOT / "deploy" / name).stat().st_mode & 0o111, name


# --- stopping -----------------------------------------------------------------------------------
def test_the_stop_timeouts_allow_the_poller_and_the_server_to_leave():
    poller = track.STOP_S + cli.LEAVE_S
    assert poller < stop_timeout("mcp-server-fireboard-track.initd")
    assert stop_timeout("mcp-server-fireboard.initd") > 2 + app.SHUTDOWN_TIMEOUT  # 2: uvicorn's drain
    grace = [int(s) for s in re.findall(r"stop_grace_period: (\d+)s", (DOCKER / "docker-compose.yml").read_text())]
    assert len(grace) == 2 and min(grace) > poller


# --- an upgrade never replaces what is the operator's ---------------------------------------------
def test_install_writes_no_setting_token_or_history():
    install = alpine("install.sh")
    assert '[ -e "$ETC/env" ] || install -m 0640 -o root -g "$USER_NAME" "$HERE/env.example" "$ETC/env"' in install
    code = "\n".join(line.split("#", 1)[0] for line in install.splitlines())
    assert not re.search(r"\brm\b|\btruncate\b|\bmv\b|\bcp\b", code)
    assert not re.search(r">\s*\"?\$(STATE|ETC)", code)
    assert "/token" not in code and "state.db" not in code


def test_install_stops_the_services_before_pip_and_starts_the_same_ones():
    install = alpine("install.sh")
    order = ["trap start_again EXIT", 'rc-service "$service" stop', 'pip" install --quiet --upgrade "$SRC"']
    assert [install.index(part) for part in order] == sorted(install.index(part) for part in order)
    assert "for service in $RUNNING; do" in install


def test_install_says_how_to_log_in_and_asks_for_no_token():
    install = alpine("install.sh")
    assert "$AS_SERVICE '$PREFIX/run.sh login'" in install
    assert not re.search(r"^\s*read\b", install, re.M)
    assert "FIREBOARD_TOKEN" not in install


# --- the settings template ------------------------------------------------------------------------
def test_the_template_has_only_comments_and_settings():
    for line in alpine("env.example").splitlines():
        assert not line.strip() or line.startswith("#") or re.match(r"^[A-Z][A-Z0-9_]*=\S*$", line), line


def test_every_name_in_the_template_is_one_the_server_reads():
    names = {n for n, _ in env_lines(commented=False)} | {n for n, _ in env_lines(commented=True)}
    assert names, "the template sets nothing"
    unknown = names - set(SETTINGS_ENV) - HTTP_NAMES
    assert not unknown, f"the template names settings nothing reads: {sorted(unknown)}"


def test_the_template_holds_placeholders_only():
    text = alpine("env.example")
    for host in re.findall(r"(?:@|://)([a-z0-9.-]+)|(?:HOSTS|DOMAIN)=(\S+)", text):
        name = host[0] or host[1]
        assert name.endswith(("example.com", "cloudflareaccess.com")), name
    assert "<the Access application's AUD tag>" in text
    # No live setting is a credential, an account, or an identity: those are the operator's to add.
    live = dict(env_lines(commented=False))
    assert set(live) == {"MCP_HTTP_BIND", "MCP_HTTP_PORT", "MCP_HTTP_PATH"}
    assert "FIREBOARD_TOKEN=" not in text


def test_the_template_listens_where_the_server_does_by_default():
    live = dict(env_lines(commented=False))
    args = cli.build_parser().parse_args(["serve", "--http"])
    cfg = remote.http_config(args, env=live)
    assert (cfg.bind, cfg.port, cfg.path) == ("127.0.0.1", cli.DEFAULT_PORT, cli.DEFAULT_PATH)
    assert cfg.access is None  # loopback needs no Access; a wider bind asks for it (the template says so)


@pytest.mark.skipif(SH is None, reason="needs a POSIX sh")
def test_run_sh_reads_the_template_as_the_server_would():
    """Source the template the way run.sh does, then load settings from what it exported: no problems."""
    assert SH is not None
    env = subprocess.run(
        [SH, "-c", f"set -a; . '{ALPINE / 'env.example'}'; set +a; env"], capture_output=True, text=True, check=True
    ).stdout
    exported = dict(line.split("=", 1) for line in env.splitlines() if re.match(r"^(FIREBOARD|MCP|CF)_[A-Z_]+=", line))
    settings = load_settings({**exported, "FIREBOARD_CONFIG_DIR": "/nonexistent"})
    assert settings.problems == ()
    assert settings.allow_writes is False and settings.dry_run is False and settings.mqtt_url is None


# --- continuous deployment and the container ------------------------------------------------------
def test_the_manifest_deploys_both_services_and_keeps_the_state():
    manifest = tomllib.loads((ROOT / "deploy" / "app.toml").read_text())
    assert manifest["services"] == list(SERVICES)
    assert manifest["service_user"] == "mcp-fireboard"
    assert manifest["data_dirs"] == ["/var/lib/mcp-server-fireboard"]
    assert set(manifest["init_scripts"]) == set(SERVICES)
    for path in (*manifest["init_scripts"].values(), manifest["build"][1]):
        assert (ROOT / path).is_file(), path


def test_compose_runs_the_server_and_the_poller_on_one_volume():
    compose = (DOCKER / "docker-compose.yml").read_text()
    assert compose.count("- fireboard-data:/data") == 2
    assert 'command: ["track"]' in compose and "disable: true" in compose
    dockerfile = (DOCKER / "Dockerfile").read_text()
    assert "FIREBOARD_CONFIG_DIR=/data" in dockerfile and "mkdir -m 0700 /data" in dockerfile
    assert "\nUSER 10001\n" in dockerfile


# --- the release workflow -------------------------------------------------------------------------
def test_release_runs_only_on_a_version_tag():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    on_block = re.search(r"^on:\n((?:[ ]+.*\n|\n)+)", text, re.M)
    assert on_block, "release.yml has no `on:` block"
    assert re.sub(r"\s+", " ", on_block.group(1)).strip() == 'push: tags: ["v*"]'


def test_release_checks_the_tag_the_changelog_and_publishes_without_a_token():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "src/fireboard_mcp/__init__.py" in text
    assert '"v$version" != "$GITHUB_REF_NAME"' in text
    assert 'grep -q "^## \\[$version\\]" CHANGELOG.md' in text
    assert "id-token: write" in text and "environment:" in text and "name: pypi" in text
    assert not re.search(r"(?i)password|api[-_]?token|PYPI_TOKEN|secrets\.", text)
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", use) for use in re.findall(r"uses: (\S+)", text))


@pytest.mark.parametrize(
    ("job", "run"),
    [
        ("alpine", "python:3.12-alpine sh /src/deploy/alpine/smoke-test.sh"),
        ("release", "alpine:3.24 sh /src/deploy/release/rehearse.sh"),
        ("docker", "sh deploy/docker/smoke-test.sh"),
    ],
)
def test_ci_has_the_deploy_jobs(job, run):
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    body = re.search(rf"^  {job}:\n((?:    .*\n|\n)+)", text, re.M)
    assert body, f"ci.yml has no {job} job"
    assert run in body.group(1) and "timeout-minutes:" in body.group(1)
