# Contributing

## Working on the code

```sh
git clone https://github.com/SDNick484/mcp-server-fireboard.git && cd mcp-server-fireboard
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest && ruff check . && ruff format --check . && mypy && python scripts/sync_shared.py --check
```

The rules the code follows (writes are off by default, every unconfirmed FireBoard detail is recorded as an
assumption, and the lists that stay one entry per line) are in [CLAUDE.md](CLAUDE.md). The files marked
"Shared by the sibling servers" come from [mcp-server-shared](https://github.com/SDNick484/mcp-server-shared);
change them there.

Tests never use the network. Never call fireboard.io from a test or while developing: the call limit is shared
by everything behind your IP address.

The `audit` job scans the runtime dependencies for known vulnerabilities with `pip-audit` and fails on any
advisory. An `--ignore-vuln` entry needs the advisory id and a reason next to the command that uses it.

This repository is public. Do not put a real host, address, account, device, or person in code, tests, docs,
commit messages, or issues: use `mcp.example.com`, `192.0.2.0/24`, `user@example.com`, and UUIDs of the form
`00000000-0000-0000-0000-0000000000NN`.

## Releasing

The version lives only in `src/fireboard_mcp/__init__.py`. Releases are the owner's: nothing here publishes or
tags.

Once, before the first release, the owner sets up PyPI trusted publishing (no token is stored): on pypi.org, add a
pending publisher with project `mcp-server-fireboard`, owner `SDNick484`, repository `mcp-server-fireboard`,
workflow `release.yml`, and environment `pypi`; then create the `pypi` environment in the GitHub repository's
settings.

For each release, the owner bumps `__version__`, moves the `[Unreleased]` lines of `CHANGELOG.md` under
`## [x.y.z] - YYYY-MM-DD`, merges that, and pushes the tag `vx.y.z` on the merge commit. `release.yml` checks the tag
against both, builds, publishes to PyPI, and makes the GitHub release.
