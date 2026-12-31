# CLAUDE.md

## What this is

`mcp-server-fireboard`: an MCP server for FireBoard thermometers and the FireBoard Drive fan, through
FireBoard's cloud API, which allows 17 calls in 5 minutes per IP address. Sibling of `mcp-server-omv`,
`-misterfpga`, `-sofabaton`, and the others that share code through `mcp-server-shared`. The design is
`docs/specs/v1.md` and the task list is `docs/plans/v1.md`; where they disagree, the design wins. Section 1 of
the plan (conventions and the interfaces between tasks) applies to every change.

## The gate

Run it before every commit, through the repo's virtualenv. CI runs the same checks.

```sh
pytest && ruff check . && ruff format --check . && mypy && python scripts/sync_shared.py --check
```

A skipped test because a tool is missing is not a pass. Never skip, xfail, or loosen a test.

## Layout

One bullet per file or area, so a task adds its own line and touches no other.

- `src/fireboard_mcp/__init__.py`: the version, and the only place it lives (`pyproject.toml` reads it)
- `src/fireboard_mcp/__main__.py`: `python -m fireboard_mcp`
- `src/fireboard_mcp/app.py`: the `MCPServer` instance `mcp`, its instructions, its lifespan (loads `Settings`
  and calls `api.connect`; nothing calls FireBoard at startup), `get_settings()`, and `get_source()`. Tool modules import `mcp` from here
- `src/fireboard_mcp/server.py`: one `import fireboard_mcp.toolsets.<area>` line per tool module, then
  `trim_tools(mcp)`
- `src/fireboard_mcp/toolsets/status.py`: `fireboard_get_status`: setup, devices, and budget; it always answers
- `src/fireboard_mcp/toolsets/cook.py`: `fireboard_get_cook` and `fireboard_set_probe_target`
- `src/fireboard_mcp/targets.py`: `current_cook` (by readings; "cook active" is its `active`) and when a kept target binds or ends
- `src/fireboard_mcp/reads.py`: what tools share: `current`, `history`, the envelope, name lookup for reads and for
  writes, the pit probe, units, and `counting()`, which every tool wraps its work in
- `src/fireboard_mcp/earlier.py`: `fill`: the live cook's part in sessions that FireBoard has ended, one chart call for each, once; `tests/test_earlier.py`
- `src/fireboard_mcp/doctor.py`: `check`, `doctor`, and `doctor --dump`: its allow-list (`DUMPS`) says which values stay in a
  dump, by path, and `Scrubber` replaces the rest
- `src/fireboard_mcp/cooks.py`: past cooks: sessions joined into cooks, their charts (fetched once and kept when
  finished) and notes (fetched again until a day after), probe matching, and statistics; `toolsets/cooks.py` is `fireboard_list_cooks` and `fireboard_get_cook_history`
- `src/fireboard_mcp/track.py`: the `track` command, the only routine poller: `Tracker.step` makes what is due and returns
  the wait, and `run` adds the signals. Its docstring has the claim rules and where MQTT plugs in (`Listener`). Tests
  move a virtual clock by what `step` returns
- `src/fireboard_mcp/ha.py`: Home Assistant over MQTT, the `Listener` that `track.run` starts when a broker is set. Publish
  only: no subscription and no command topic. Its docstring has the topics and when an old one is cleared
- `src/fireboard_mcp/link.py`: what the long-lived connections share: the broker client, `again` (a growing wait), and `Troubles`
- `src/fireboard_mcp/ble.py`: one Bluetooth reading to and from its message, and the MQTT topic. Pure
- `src/fireboard_mcp/ble_host.py`: the `ble` command: device to broker, read only. `Connection` is all it may do with a device.
  `bleak` is loaded only in `prepare`. Tests use a fake device: never run it on a radio
- `src/fireboard_mcp/ble_merge.py`: `track`'s one subscription, off by default. Its docstring has what a false message can reach.
  Its readings are only shown, through `reads.freshest`; `drive.py`, polling, and trends never use them (`tests/test_ble_source.py`)
- `src/fireboard_mcp/live.py`: the live cook's rules that `toolsets/cook.py` and `ha.py` share: target, finish, problems
- `src/fireboard_mcp/sim/broker.py`: a small MQTT broker for tests. `tests/test_ha.py` runs on it, and on real mosquitto with
  `MQTT_TEST_BROKER=mosquitto`, as CI's `mqtt-mosquitto` job does
- `src/fireboard_mcp/toolsets/feedback.py`: `fireboard_send_feedback`, listed only with `FIREBOARD_FEEDBACK=on`; `register` in the lifespan, `unregister` on stop
- `src/fireboard_mcp/config.py`: `Settings` from `FIREBOARD_*`, `config.json`, and the token file; `Cooker`
  profiles and `COOKER_TYPES`. A bad value is a sentence in `Settings.problems`. `api_url` is None after a bad
  `FIREBOARD_API_URL`: make no call then
- `src/fireboard_mcp/models.py`: the frozen dataclasses every module shares. Add to them, never rename
- `src/fireboard_mcp/analysis.py`: pure functions over `Points`, in F and Unix seconds; its numbers are at the top
- `src/fireboard_mcp/ble.py`: `parse_notification`, one Bluetooth notification to a channel and its `Reading`, or None.
  Pure: nothing connects. An unplugged probe is silent, so a reader goes by the age of the last reading
- `src/fireboard_mcp/food_safety.py`: the USDA table and, never mixed with it, the tenderness targets
- `src/fireboard_mcp/parse.py`: raw JSON to models, never raises; `device_key()`; payloads in `tests/fixtures/`
- `src/fireboard_mcp/errors.py`: `FireBoardError(code, message)`, shown as `<code>: <sentence>`
- `src/fireboard_mcp/store.py`: `Store`, all of `state.db`: every table (`MIGRATIONS`) and typed functions for each. It blocks: call it with `asyncio.to_thread`
- `src/fireboard_mcp/budget.py`: `spend`, `reserve`, `block`, and `state`, after `configure(store, call_budget)`. No request is sent without a `Spent`, which is then told how it went
- `src/fireboard_mcp/api.py`: the only code that opens a connection to FireBoard. `ALLOWED` lists every call that can be sent;
  `connect(settings)` sets up the budget and returns the `FireBoardClient`, once in each process. A write returns a
  `WriteOutcome`, and nothing is retried here
- `src/fireboard_mcp/source.py`: `TemperatureSource`, and `CloudSource`, which fetches, parses, and saves to the store.
  In a tool: `app.get_source()`, and its `.client` for the Drive
- `src/fireboard_mcp/drive.py`: the Drive's refusals, the target change, and off; its docstring says what must never happen.
  A new step goes in `Step` and begins with `_enter`; every call goes through `_spend`, and every wait through `wait()`
- `src/fireboard_mcp/toolsets/drive.py`: `fireboard_set_drive_target` and `fireboard_drive_off`
- `src/fireboard_mcp/redaction.py`: the token and UUID rules for the shared log redactor; `install()` runs when the
  command line sets up logging, and `config.py` masks the configured token itself
- `src/fireboard_mcp/assumptions.py`: `ASSUMPTIONS`, one `Assumption(...)` after another
- `src/fireboard_mcp/cli.py`: `serve` (stdio, or `--http` on port 8722, path `/fireboard/mcp`), `call`, `login`, `check`, `doctor`,
  and `--version`; a new command is a function and one line in `COMMANDS`
- `src/fireboard_mcp/sim/`: the simulated cloud (`cloud.py`, an ASGI app), its scripted cooks
  (`cooks.py`, one line each in `COOKS`), and `simulate` (`command.py`). Tests use it in
  process through `tests/simulated.py`; its docstring shows how
- **Shared with the siblings. Do not edit these.** `src/fireboard_mcp/remote.py`, `logsafe.py`, `tasks.py`,
  `ratelimit.py`, `registry.py`, `lookup.py`, `tools.py`, `feedback.py`; `tests/test_remote.py`,
  `test_authorization.py`, `test_logsafe.py`, `test_tasks.py`, `test_ratelimit.py`, `test_registry.py`,
  `test_lookup.py`, `test_feedback.py`, `test_tool_annotations.py`; `scripts/sync_shared.py`;
  `deploy/alpine/commit.sh`; `shared.lock`. To change one, change it in mcp-server-shared, then run
  `python scripts/sync_shared.py --update` here
- `scripts/smoke_stdio.py`: launches an installed server over stdio and checks the first exchange (CI's
  `wheel-smoke` job)
- `.github/workflows/ci.yml`: `test`, `wheel-smoke`, `audit`, and `shared-drift`. A new job is a whole new block
  at the end
- `deploy/`: `alpine/` (`install.sh`, two OpenRC scripts, `run.sh`, `env.example`, and CI's `smoke-test.sh`), `docker/`,
  `release/` (ha-deploy's build and rehearsal), and `app.toml`; `tests/test_deploy.py` pins them.
  `.github/workflows/release.yml` publishes, on a `v*` tag only
- `tests/`: `conftest.py` (clears `FIREBOARD_*` and gives each test its own config directory), `test_tools.py`
  (`TOOL_NAMES`, annotations, tiers, and the README tool tables), `test_config.py` (settings, cooker profiles,
  and the README settings table), `test_models.py`, `test_cli.py`, `test_stdio.py`, `test_main_module.py`,
  `test_redaction.py`, `test_assumptions.py`, and `test_private_data.py`. Async tests use anyio's plugin
- `tests/test_instructions.py`: the server instructions, and every tool run as the README's `call` examples show it, on the simulator
- `tests/drive_kit.py`: runs a target change or off against the simulator in virtual time, and can do something else (an
  off, a caller that gives up) at every point of it. `test_drive.py` and `test_drive_off.py` use it
- `tests/fake_cloud.py`: `FakeCloud`, which answers the client and records what it was sent. Pass its `transport` to
  `FireBoardClient`, or put it in place of `api.open_transport`. `test_api.py` pins the allow-list

## What changes together with a tool

A tool is not done until all of these are in the same PR:

1. its module under `src/fireboard_mcp/toolsets/`
2. one import line in `src/fireboard_mcp/server.py`
3. one line in `TOOL_NAMES` (`tests/test_tools.py`)
4. one row in the README `## Tools` table and one in `## Who may call what`
5. a `CHANGELOG.md` `[Unreleased]` line
6. any new assumption: the `Assumption(...)` in `assumptions.py`, a row in the README verification table, and a
   line under its step in `HARDWARE_VALIDATION.md` (with a row in "Which step confirms what")
7. a line in this file's Layout

## One entry per line

Every list, table, registry, and import block that several tasks add to is written one entry per line, so
parallel branches add lines and do not conflict: the imports in `server.py`, `TOOL_NAMES`, `ASSUMPTIONS`,
`SETTINGS_ENV`, `COOKER_TYPES`, `COMMANDS`, `dependencies` in `pyproject.toml`, and the README and
`HARDWARE_VALIDATION.md` tables. Add your line. Do not reflow, sort, or reorder anyone else's.

## Rules for changes

- Every tool: name `fireboard_<verb>_<noun>`, a `title`, a `ToolAnnotations` preset from the shared `tools.py`,
  `@tier(...)` directly under `@mcp.tool`, arguments as `Annotated[T, Field(...)]`, a `TypedDict` result (from
  `typing_extensions`), and a docstring that says what it returns, has a "Use it when" sentence in the words
  people say (pit, grill, egg, kettle, blower), and states the unit, the data age, and the API cost.
- **Writes are off by default** (`FIREBOARD_ALLOW_WRITES=0`).
- **Don't invent FireBoard behavior.** Anything not confirmed on hardware is an `Assumption` with its `F-` id
  from section 3 of the design, cited as `# ASSUMPTION <id>` where code depends on it.
  `tests/test_assumptions.py` enforces it.
- Names from FireBoard are data: they go in data fields, never in an instruction or an error sentence.
- Never return, log, or publish a token, UUID, serial number, or network detail.
- Log to **stderr only**, through `logsafe`. Stdout is the MCP stdio transport.
- Tests use `anyio`, virtual time, and no network. **Never call fireboard.io**, in a test or by hand.
- Write fresh code. Copy nothing from any FireBoard project.
- Init is OpenRC, never systemd. Use `vim` in any instruction.
- Prose uses plain words, the Oxford comma, and no en or em dashes.

## This repository is public

No real name, address, host name, email, UUID, serial number, or token in code, tests, fixtures, docs, or
commit messages. Use `192.0.2.0/24`, `mcp.example.com`, `user@example.com`, device titles such as "Backyard",
and UUIDs of the form `00000000-0000-0000-0000-0000000000NN`.
