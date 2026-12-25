# mcp-server-fireboard

[![CI](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml/badge.svg)](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server for [FireBoard](https://www.fireboard.com/) thermometers and the
FireBoard Drive fan.

> **Status: being built. Nothing here has been checked on hardware.** Today the server installs, serves over
> stdio and HTTP, logs in to FireBoard, reports what the devices read now, follows the live cook, and compares it
> with past ones. It can set the Drive's target and turn the fan off, but only after you allow it, and both are
> experimental. The design is [docs/specs/v1.md](docs/specs/v1.md).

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
ends. Without a token it waits: run `login` as the same user, and it goes on by itself within a minute. Ctrl-C or
SIGTERM stops it.

## Home Assistant

With an MQTT broker, `track` also publishes each device to Home Assistant through MQTT discovery. This costs no
FireBoard call. Set the broker, and restart `track`:

```sh
FIREBOARD_MQTT_URL=mqtt://192.0.2.10
FIREBOARD_MQTT_USERNAME=fireboard
FIREBOARD_MQTT_PASSWORD_FILE=/run/secrets/mqtt-password
```

`mqtts://` uses TLS on port 8883, and always checks the certificate and the host name. For a broker with your own
certificate authority, point `SSL_CERT_FILE` at its certificate. A password file wins over a password.

| For | Entities |
| --- | --- |
| Each probe | temperature, target, rate, earliest and latest finish, stalled |
| The Drive | output, setpoint, mode, lid paused |
| Each device | battery, online, cook active, data stale, pit runaway, pit falling with the fan at maximum |

- An entity's name has the probe's label. Its id does not, because labels change from cook to cook:
  `sensor.fireboard_1a2b3c4d_probe_2_temperature` is channel 2 of the device with that key, which
  `fireboard_get_status` shows.
- A probe's entities appear when it is first plugged in. When it is unplugged they are unavailable, and they stay.
- Temperatures are published in Fahrenheit, and Home Assistant converts them. It does not convert the rate, which
  stays in degrees Fahrenheit per hour.
- Everything is sent again each minute, and expires after 5. With `track` or the broker gone, nothing old is shown.
- When a device leaves the account, or `FIREBOARD_MQTT_TOPIC_PREFIX` or `FIREBOARD_MQTT_DISCOVERY_PREFIX` changes,
  what was left on the broker is removed.
- It only publishes. Nothing in Home Assistant can change a target or the fan through it.

**Run no other FireBoard cloud integration on the same network.** FireBoard's call limit is for each IP address, so a
second one uses up the calls that this one counts on.

Three automations to start from:

```yaml
- alias: Brisket reached its target
  triggers:
    - trigger: template
      value_template: >
        {{ states('sensor.fireboard_1a2b3c4d_probe_2_temperature') | float(0)
           >= states('sensor.fireboard_1a2b3c4d_probe_2_target') | float(9999) }}
  conditions:  # once: a probe wavers around its target
    - "{{ this.attributes.last_triggered is none or now() - this.attributes.last_triggered > timedelta(hours=4) }}"
  actions:
    - action: notify.notify
      data:
        message: The brisket has reached its target.

- alias: Pit is out of range
  triggers:
    - trigger: template
      value_template: >
        {% set pit = states('sensor.fireboard_1a2b3c4d_probe_1_temperature') %}
        {% set setpoint = states('sensor.fireboard_1a2b3c4d_drive_setpoint') %}
        {{ is_number(pit) and is_number(setpoint) and (pit | float - setpoint | float) | abs > 25 }}
      for: "00:15:00"
  actions:
    - action: notify.notify
      data:
        message: The pit has been more than 25 degrees from its setpoint for 15 minutes.

- alias: FireBoard data went stale
  triggers:
    - trigger: state
      entity_id: binary_sensor.fireboard_1a2b3c4d_device_data_stale
      to: ["on", unavailable]
      for: "00:05:00"
  conditions:
    - "{{ not is_state('binary_sensor.fireboard_1a2b3c4d_device_cook_active', 'off') }}"
  actions:
    - action: notify.notify
      data:
        message: There has been no new FireBoard data for 5 minutes. Check the cooker.
```

The last one also fires when you switch the device off at the end of a cook, and when `track` stops.

## Try it without a fire

`simulate` plays a scripted cook on a fake FireBoard cloud at `127.0.0.1`, and prints the three settings to set in
another terminal. They include a config directory of their own, so nothing simulated reaches your state or token.

```sh
.venv/bin/mcp-server-fireboard simulate --cook stall --at rising --speed 30
```

`simulate --help` lists the cooks. It is made up: it shows how this server behaves, not how FireBoard does.

## Run it as services on Alpine

`deploy/alpine/` installs two OpenRC services on an always-on Alpine machine, such as a Proxmox LXC: `serve --http`
(`mcp-server-fireboard`) and `track` (`mcp-server-fireboard-track`). Both run as the user `mcp-fireboard`. From a
checkout, as root:

```sh
sh deploy/alpine/install.sh .
su -s /bin/sh mcp-fireboard -c '/opt/mcp-server-fireboard/run.sh login'
rc-update add mcp-server-fireboard default && rc-service mcp-server-fireboard start
rc-update add mcp-server-fireboard-track default && rc-service mcp-server-fireboard-track start
```

Without the `.`, the script installs `main` from GitHub. `login` asks for your FireBoard email and password and
stores only the token. Run every command this way, as the service user: `run.sh` refuses to run as root, so that
root never leaves a file the services cannot read. The poller can be started before `login`; it goes on by itself
within a minute of it. The MCP service reads the token when it starts, so after a later `login`, run
`rc-service mcp-server-fireboard restart`.

| What | Where |
| --- | --- |
| Settings, HTTP, Access, and MQTT | `/etc/mcp-server-fireboard/env` (`root:mcp-fireboard`, 0640) |
| `config.json`, the token, and the history | `/var/lib/mcp-server-fireboard` (0700) |
| Logs | `/var/log/mcp-server-fireboard/server.log` and `track.log` |

Edit settings with `vim /etc/mcp-server-fireboard/env`, then restart both services. To upgrade, run `install.sh`
again. It keeps the settings, the token, and the history, stops both services while it replaces the code, and starts
the ones that were running.

The service listens on `127.0.0.1:8722/fireboard/mcp`. To reach it from claude.ai, publish it with a Cloudflare
Tunnel behind Cloudflare Access, and set `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `MCP_PUBLIC_HOSTS` (for example
`mcp.example.com`), and `MCP_ALLOWED_EMAILS` in the env file. Without Access it serves only the machine it runs on,
and refuses anything a tunnel forwards. `/healthz` and `/fireboard/mcp/healthz` answer without sign-in, with the
version and the installed commit.

`deploy/app.toml` lets [ha-deploy](https://github.com/SDNick484/ha-deploy) deploy both services from one release.

### Docker

`deploy/docker/` runs the two as containers from one image, on one volume:

```sh
docker compose -f deploy/docker/docker-compose.yml build
docker compose -f deploy/docker/docker-compose.yml run --rm track login
docker compose -f deploy/docker/docker-compose.yml up -d
```

After a later `login`, run `docker compose -f deploy/docker/docker-compose.yml restart serve`. `serve` uses the host network and listens on loopback only.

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
| `fireboard_set_drive_target` | Experimental: sets the pit target that the Drive holds, within the cooker profile's limits, and reads it back |
| `fireboard_drive_off` | Experimental: tells the Drive fan to stop, and stops a target change that is running |

## The Drive tools

**Experimental: no FireBoard has confirmed any of this yet.** Do not use them on a lit fire before steps 3 and 4 of
[HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) pass on your device. Both do nothing until `FIREBOARD_ALLOW_WRITES=1`. With
`FIREBOARD_DRY_RUN=1` as well, they go through every check and show what they would send.

The server does not watch the fire. The FireBoard itself holds the temperature, so the last target stays in force when
this server stops, and nobody turns the fan off for you.

### Setting a target

`fireboard_set_drive_target` needs a [cooker profile](#cooker-profiles), which decides the device and the channel of the
pit probe. It refuses, and sends no target, when:

- the target is outside the profile's minimum and maximum
- the target is too far above the pit. The step is measured from the pit's temperature, or from the setpoint in force
  once the pit is within 15 F of it, so let the pit catch up first. Lowering a target that the Drive is following is
  always allowed, down to the minimum
- the pit probe has no reading from the last 2 minutes
- the device does not report in Fahrenheit throughout. You may ask in Celsius, and the target is converted
- another target change is running, or there are not enough calls left for the whole sequence

If the Drive follows another channel, that is changed first and read back, and the target is sent only when the Drive
reports the right one. A Drive that reports nothing while idle cannot pass that check. Then set the channel and the
first target of the cook on the device or in the FireBoard app.

A change takes 20 to 60 seconds and 2 to 5 calls. A target is sent once and never repeated. `fireboard_get_status` shows
how far the last change got.

| Outcome | What it means |
| --- | --- |
| `confirmed` | The Drive reported it, in a log written after the command |
| `sent_unconfirmed` | FireBoard accepted the command, and the Drive was not seen to apply it. Look at the device |
| `unknown` | The answer was lost, so it may or may not have been applied. Look at the device, and turn the fan off if in doubt |
| `dry_run` | Every check passed, and nothing was sent |
| `refused` | It was not applied; `code` and `message` say why, and `channel_command_sent` whether the control channel may have changed |

### Turning the fan off

`fireboard_drive_off` needs no profile, no fresh reading, and no room in the ordinary call budget. It stops a target change
that is running, and if that target was already on its way, off is sent once more after it.

- It tells the fan to stop. It does not put the fire out: the coals stay hot, and air still gets in through the vents.
- It goes through FireBoard's cloud. It cannot reach a device that is offline, whose fan may go on running.
- Unless the outcome is `confirmed`, check the fan, and turn the Drive off on the device or unplug the fan.
- With several devices it asks which one, unless fresh data shows that only one Drive is running.
- While FireBoard is limiting calls, it can try once a minute and reads nothing back. The result says when the next
  attempt is possible. Do not wait for it: use the device, or unplug the fan.

### Automated callers

By default an automated caller can turn the fan off and cannot set a target. **Adding `everyday` to
`MCP_AUTOMATION_TIERS` lets every admitted service token set the pit target of a live fire, with no person asked.**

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
| `fireboard_set_drive_target` | `everyday` |
| `fireboard_drive_off` | `power-off` |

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
| `F-WRITE-TARGET` | medium | simulator-only |
| `F-WRITE-OFF` | medium | simulator-only |
| `F-WRITE-CHANNEL` | medium | simulator-only |
| `F-WRITE-ACK` | medium | simulator-only |
| `F-WRITE-LAG` | low | simulator-only |
| `F-WRITE-UNIT` | low | simulator-only |
| `F-WRITE-ORDER` | low | simulator-only |
| `F-OFF-REARM` | low | simulator-only |
| `F-PROGRAM` | low | simulator-only |
| `F-OFFLINE` | medium | simulator-only |
| `F-UNPLUG` | medium | simulator-only |

## License

MIT. See [LICENSE](LICENSE).
