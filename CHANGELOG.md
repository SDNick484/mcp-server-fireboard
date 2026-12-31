# Changelog

## [Unreleased]

- Package, command line (`serve`, `call`, `--version`), stdio and HTTP transports, and CI.
- `fireboard_get_status`: the configuration and its problems.
- Settings, cooker profiles, and the models the rest of the server is built on.
- `fireboard_send_feedback`: off unless `FIREBOARD_FEEDBACK=on`; saves a scrubbed local report and returns an issue link.
- Analysis: rates, stalls, ETA ranges, pit stability, and problems, plus the USDA safe minimum temperatures.
- The state file `state.db`, and one budget of FireBoard calls that every process on it shares.
- Lenient parsers for devices, the Drive log, sessions, and charts, where one bad record never hides the others.
- `login`: asks for the FireBoard email and password, and stores only the token.
- The FireBoard cloud client: a fixed list of calls, each counted before it is sent. A token that FireBoard refused is not tried again until it changes.
- `simulate`: a fake FireBoard cloud on this machine that plays scripted cooks, which the tests use too.
- `fireboard_get_status` also reports the devices, probe readings, the Drive, battery, the call budget, and how old the data is.
- `track`: the long-running poller, which keeps the latest readings and the history inside the call budget. While it runs, `fireboard_get_status` costs no FireBoard call, also when every device is off.
- `check` and `doctor`, for a person at a terminal, and a `/healthz` answer that makes no FireBoard call.
- Services: an Alpine installer with two OpenRC services (`serve --http` and `track`) that upgrades without touching the settings, the token, or the history, a Docker image and compose file, a ha-deploy manifest, and a release workflow that runs only on a `v*` tag.
- `fireboard_get_cook`: the live cook, worked out from readings, with targets, rates, stalls, finish ranges, pit stability, and problems.
- `fireboard_set_probe_target`: a probe target kept by this server, with a USDA warning. It never changes FireBoard's alerts.
- `fireboard_list_cooks` and `fireboard_get_cook_history`: past cooks, with rolled-over sessions joined, a comparison at the same elapsed time, and finished cooks fetched once and kept.
- `fireboard_set_drive_target` and `fireboard_drive_off`, experimental and off by default: they refuse rather than guess, read back what they sent, and off wins over a target change.
- `fireboard_get_status` shows how far the last change of the Drive target got.
- A FireBoard answer that is nested absurdly deep is an error, and no longer ends the process on Alpine with Python 3.12 or 3.13.
- Home Assistant entities over MQTT, published by `track`: probes, finish times, the Drive, and problems. It only publishes.
- The server instructions point to `fireboard_get_cook` for a live cook, and the README is rewritten in one order, with troubleshooting, simulator examples that a test runs, and how the server follows the common MCP practices.
- `doctor --dump DIR` records one of each documented read in a new private directory, scrubbed by an allow-list, for test fixtures. The hardware checklist has steps 1 to 6.
- The first run on a real device, a FireBoard 2 Drive with no fan: the device list, the battery, and the chart of a live session are as assumed (`F-DEVICES`, `F-BATTERY`, `F-CHART`, and `F-CHART-LIVE`). Partly seen: `F-SESSIONS`, `F-ALERT`, `F-TOKEN`, and `F-DRIVE-EMPTY`. The call limit and everything the Drive fan does are still untried.
- Fixed, found in that run: while a FireBoard is off, its alerts have no unit, so a past cook had no target from one. The alerts are now kept with a cook when its chart is fetched, with the unit from that chart if nothing else tells it (`F-ALERT-OFF`, still unchecked), and `target_source` is then `fireboard_alert_kept`. A cook kept before this has no target until the FireBoard is on, and the answer says why.
- Fixed, found in that run: a cook over about 12 hours lost its finish time, its rate, and its comparison unless `track` ran, because FireBoard thins the chart of a long session to a point every few minutes. The simulator does the same now, and rolls a session over as the device did.
- Fixed, found in that run: without `track`, a live cook over 24 hours counted its elapsed time from FireBoard's new session. `fireboard_get_cook` now also fetches the charts of the sessions before, each once and at most 3 in one answer, and a note says when a part is still missing. A probe target is no longer dropped while a part is missing.
- Fixed, found a day later: a pause of up to 20 minutes between two sessions is a rollover, and no longer only 10. A real FireBoard paused for 9 minutes and 11 seconds, and a little more would have split the cook in two.
- `F-SESSIONS` is now verified on that device, over three rollovers. Whether a long list of sessions comes in pages is its own assumption, `F-SESSIONS-ALL`, still unchecked.
- `F-ALERT` is now verified on that device: an alert goes off in the unit that the device is set to, in Fahrenheit and in Celsius.
- The call limit was tried on that device's account: 21 reads in 20 seconds were all answered, where FireBoard documents 17 calls in 5 minutes. The server keeps to the documented limit, and `F-LIMIT-ALL`, `F-LIMIT-APP`, and `F-BLOCK` stay unchecked.
- A parser for one Bluetooth notification (`ble.parse_notification`).
- `ble`, experimental and never run against a real FireBoard: a command for a Linux machine with a radio, in the `[ble]` extra, that reads the probes over Bluetooth and publishes them to MQTT. With `FIREBOARD_BLE_MERGE=1`, `track` merges them: each probe shows its freshest reading and names its source. It only reads, no Drive decision uses it, and it is off by default. Do not use it with a Drive running until `F-BLE-DRIVE` is checked.
- A written evaluation of a small Home Assistant integration for Bluetooth (`docs/ble-home-assistant.md`). It recommends not to build one for now. Nothing in it was tried on hardware.
- `fireboard_get_cook_history` includes the notes written in the FireBoard app, for the cook and for the one compared with (`F-NOTES`, not confirmed on hardware). It costs one more call for each day of cooking, again when the kept copy is over 10 minutes old, until a day after the cook.
