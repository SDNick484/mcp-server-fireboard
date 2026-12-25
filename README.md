# mcp-server-fireboard

[![CI](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml/badge.svg)](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server for [FireBoard](https://www.fireboard.com/) thermometers and the
FireBoard Drive fan.

> **Status: being built. Nothing here has been checked on hardware.** Today the server installs, serves over
> stdio and HTTP, logs in to FireBoard, and reports what the devices read now. It does not follow a cook or
> control a Drive yet. The design is [docs/specs/v1.md](docs/specs/v1.md).

Not affiliated with FireBoard Labs.

## Install

Not on PyPI yet. From a checkout, with Python 3.12 or newer:

```sh
python -m venv .venv && .venv/bin/python -m pip install .
.venv/bin/mcp-server-fireboard login
.venv/bin/mcp-server-fireboard call get_status
```

`login` asks for your FireBoard email and password in the terminal, sends them once to `https://fireboard.io`, and
stores only the token it gets back, in the file `token` in the config directory (mode 0600). The password is never
stored or logged, and no option or variable takes it. If you sign in to FireBoard with another account, such as
Google or Apple, set a FireBoard password first. A login counts as one of the calls FireBoard allows in 5 minutes.

FireBoard is reached directly: `HTTPS_PROXY`, `SSL_CERT_FILE`, and the like are ignored, so that no variable can send
the token elsewhere.

`check` says whether a token is configured, whether FireBoard takes it, and which devices are there. It makes one
call. `doctor` reports the setup, the call budget, what is unverified, and the last errors, without the token, UUIDs,
serials, or device titles; `doctor --online` also makes one call to try FireBoard.

`serve` (the default) speaks MCP over stdio. `serve --http` listens on port 8722 at `/fireboard/mcp`, for use
behind Cloudflare Access.

## Keep the history: `track`

`track` is the only part that polls FireBoard by itself. Run it as a service next to `serve`, on the same config
directory. Tools then normally cost no FireBoard calls, and trends have a history to work from.

```sh
.venv/bin/mcp-server-fireboard track
```

It fetches the device list every minute, or every 5 minutes while no device is reporting, and the list of sessions
every 10 minutes. It asks for a Drive's own log only when the copy in the device list is old. After a restart it fills
the gap from the live session's chart. It stays inside its share of the call budget, and a second `track` started by
mistake costs nothing more.

It keeps running through outages, refused calls, and a refused token, and logs each of those when it begins and when it
ends. Without a token it waits: run `login` as the same user, and it goes on by itself within a minute. Publishing to
MQTT is not there yet. Ctrl-C or SIGTERM stops it.

## Try it without a fire

`simulate` plays a scripted cook on a fake FireBoard cloud at `127.0.0.1`, and prints the three settings to set in
another terminal. They include a config directory of their own, so nothing simulated reaches your state or token.

```sh
.venv/bin/mcp-server-fireboard simulate --cook stall --at rising --speed 30
```

`simulate --help` lists the cooks. It is made up: it shows how this server behaves, not how FireBoard does.

## Configuration

Settings are environment variables. All but `FIREBOARD_TOKEN` and `FIREBOARD_CONFIG_DIR` can also go in
`config.json` in the config directory, under the name without `FIREBOARD_`, in lower case (`allow_writes`). The
environment wins. A bad value is reported by `fireboard_get_status` and never stops the server.

| Setting | Default | What it does |
| --- | --- | --- |
| `FIREBOARD_TOKEN` | `none` | API token. Without it, the token file written by `login` is used |
| `FIREBOARD_CONFIG_DIR` | `$XDG_CONFIG_HOME/mcp-server-fireboard` | Where `config.json`, the token, and the state live |
| `FIREBOARD_ALLOW_WRITES` | `0` | `1` lets the Drive tools send commands |
| `FIREBOARD_DRY_RUN` | `0` | Drive tools report what they would send |
| `FIREBOARD_CALL_BUDGET` | `15` | Calls per 5 minutes, 12 to 15. Turning the fan off may use 2 more |
| `FIREBOARD_MQTT_URL` | `none` | The broker. Without it, `track` only polls |
| `FIREBOARD_MQTT_USERNAME` | `none` | Broker user |
| `FIREBOARD_MQTT_PASSWORD` | `none` | Broker password |
| `FIREBOARD_MQTT_PASSWORD_FILE` | `none` | File holding the broker password |
| `FIREBOARD_MQTT_TOPIC_PREFIX` | `fireboard` | First part of every topic |
| `FIREBOARD_MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home Assistant's discovery prefix |
| `FIREBOARD_FEEDBACK` | `off` | `on` lists `fireboard_send_feedback` |
| `FIREBOARD_API_URL` | `https://fireboard.io` | Accepts only a loopback address, for the simulator |

### Cooker profiles

`config.json` says which probe is each cooker's pit. A Drive target needs a profile.

```json
{"cookers": {"egg": {"type": "kamado", "channel": 1}, "kettle": {"type": "kettle", "channel": 1}}}
```

`type` and `channel` are required. `device` (a title or key) is needed when the account has more than one device.
`type` fills in the rest, in degrees Fahrenheit, and `minimum_f`, `maximum_f`, `max_increase_f`,
`max_fan_percent`, and `advice` override it. A profile with anything wrong in it is left out whole.

| Type | Minimum | Maximum | Largest increase | Fan maximum |
| --- | --- | --- | --- | --- |
| `kettle` | 180 F | 325 F | 75 F | 100% |
| `kamado` | 180 F | 300 F | 50 F | 30% |
| `other` | 180 F | 275 F | 50 F | 100% |

The minimum can be raised and never lowered. The maximum can be set up to 350 F.

## Tools

| Tool | What it does |
| --- | --- |
| `fireboard_get_status` | Says what is set up and how the devices are now: probes, Drive, battery, and the call budget |
| `fireboard_get_cook` | The live cook: each probe's temperature, target, rate, stall, and finish range, and whether the pit is holding |
| `fireboard_set_probe_target` | Keeps a probe's target here for finish times; FireBoard's own alerts are unchanged |
| `fireboard_list_cooks` | Lists past and live cooks, newest first, with FireBoard's 24 hour sessions joined into one |
| `fireboard_get_cook_history` | One cook's statistics, pit stability, and thinned series, alone or beside another cook at the same elapsed time |
| `fireboard_send_feedback` | Off unless `FIREBOARD_FEEDBACK=on`: saves a report about a flaw in these tools on this machine, and returns a prefilled issue link for the person to read and open |

## Who may call what

Over HTTP, a person signed in through Cloudflare Access may call every tool. An admitted service token gets the
tiers in `MCP_AUTOMATION_TIERS`, by default `read` and `power-off`.

| Tool | Tier |
| --- | --- |
| `fireboard_get_status` | `read` |
| `fireboard_get_cook` | `read` |
| `fireboard_set_probe_target` | `everyday` |
| `fireboard_list_cooks` | `read` |
| `fireboard_get_cook_history` | `read` |
| `fireboard_send_feedback` | `everyday` |

## Verification status

What the server relies on about FireBoard that real hardware has not confirmed yet. The ids are in
`src/fireboard_mcp/assumptions.py`, and [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) says how each one is
checked.

| Assumption | Confidence | Status |
| --- | --- | --- |
| `F-LIMIT-ALL` | medium | simulator-only |
| `F-LIMIT-APP` | low | simulator-only |
| `F-BLOCK` | medium | simulator-only |
| `F-DEVICES` | medium | simulator-only |
| `F-PHANTOM` | medium | simulator-only |
| `F-SESSIONS` | medium | simulator-only |
| `F-CHART` | medium | simulator-only |
| `F-ALERT` | low | simulator-only |
| `F-BATTERY` | low | simulator-only |
| `F-DRIVE-EMPTY` | medium | simulator-only |
| `F-DRIVE-SCALE` | medium | simulator-only |
| `F-DRIVE-MODE` | low | simulator-only |
| `F-CHART-DRIVE` | low | simulator-only |
| `F-DRIVE-NESTED` | low | simulator-only |
| `F-TOKEN` | medium | simulator-only |
| `F-CHART-LIVE` | low | simulator-only |

## License

MIT. See [LICENSE](LICENSE).
