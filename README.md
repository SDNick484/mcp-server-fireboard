# mcp-server-fireboard

[![CI](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml/badge.svg)](https://github.com/SDNick484/mcp-server-fireboard/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server for [FireBoard](https://www.fireboard.com/) thermometers and the
FireBoard Drive fan. It lets an MCP client such as Claude answer "how is the brisket doing?", compare a cook with an
earlier one, and, only if you allow it, set the pit target or turn the fan off. The same package can keep a local
history and publish your probes to Home Assistant.

It goes through FireBoard's cloud API, which allows 17 calls in 5 minutes for each IP address. The server's processes that
share one config directory count their calls together and stay under that.

Not affiliated with FireBoard Labs.

## Status

> **Pre-release. Only part of the reading side has been checked on hardware:** devices, probe readings, the battery,
> session charts, alerts, and the 24 hour rollover, on one FireBoard 2 Drive with no fan attached (2026-12-25 to 29). The
> call limit was not met in 21 quick reads, so what happens at it, and everything about the Drive fan, are tested only
> against a simulated FireBoard cloud. What is assumed about the real one is listed under [Verification status](#verification-status). The two Drive tools are experimental. There is no release, and the package is not on PyPI. The design is
> [docs/specs/v1.md](docs/specs/v1.md).

## One installation for each network

**Run one installation of this server on a network, and no other FireBoard cloud integration on it.** FireBoard's call
limit is for each IP address, so a second installation or another integration (in Home Assistant, say) uses up the
calls that this one counts on. If you use it from several machines or clients, run it once as a
[service](#run-it-as-services) and connect them all to that one.

## Install

You need Python 3.12 or newer. From a checkout:

```sh
git clone https://github.com/SDNick484/mcp-server-fireboard.git
cd mcp-server-fireboard
python -m venv .venv && .venv/bin/python -m pip install .
```

Or without a checkout, straight from GitHub into a venv of your own:

```sh
python -m venv .venv && .venv/bin/python -m pip install git+https://github.com/SDNick484/mcp-server-fireboard
```

The commands in this file are for Linux and macOS. On Windows, in PowerShell, the programs are in `.venv\Scripts\`
instead of `.venv/bin/`.

## Log in

```sh
.venv/bin/mcp-server-fireboard login
.venv/bin/mcp-server-fireboard check
```

`login` asks for your FireBoard email and password in the terminal, sends them once to `https://fireboard.io`, and
stores only the token it gets back, in the file `token` in the config directory (mode 0600 on Linux and macOS). The
password is never stored or logged, and no option or variable takes it. If you sign in to FireBoard with another
account, such as Google or Apple, set a FireBoard password first. A login counts as one of the calls in the limit.

FireBoard is reached directly: `HTTPS_PROXY`, `SSL_CERT_FILE`, and the like are ignored for it, so that no variable
can send the token elsewhere.

`check` says whether a token is configured, whether FireBoard takes it, and which devices are there. It makes one
call. `doctor` reports the setup, the call budget, what is unverified, and the last errors, without the token, UUIDs,
serials, or device titles; `doctor --online` also makes one call to try FireBoard.

`doctor --dump DIR` asks FireBoard for one of each documented read (up to 8 calls) and writes the answers to a new
directory that only you can read, for bug reports and test fixtures. Field names are kept. Values are kept only for
readings and settings: titles, labels, ids, and everything else become stand-ins, and dates are moved. Read the files
before you share them.

## Connect a client

Claude Code and Claude Desktop can start the server themselves and talk to it over stdio. Give them the full path of
the program in your venv. It reads the token that `login` stored for your user.

For Claude Code:

```sh
claude mcp add fireboard -- /path/to/mcp-server-fireboard/.venv/bin/mcp-server-fireboard
```

For Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "fireboard": {
      "command": "/path/to/mcp-server-fireboard/.venv/bin/mcp-server-fireboard"
    }
  }
}
```

Claude Desktop does not see your shell's variables. Put [settings](#configuration) in `config.json`, or in an `env`
object in that entry.

Then ask things like:

- *"Is the FireBoard on, and what is the pit at?"*
- *"How is the brisket doing, and when will it be done?"*
- *"Are we ahead of last time?"*
- *"The brisket is done at 203."*

### Over HTTP

`serve --http` listens on port 8722 at `/fireboard/mcp`, so that one server can stay on and serve every client:

```sh
.venv/bin/mcp-server-fireboard serve --http
claude mcp add --transport http fireboard http://127.0.0.1:8722/fireboard/mcp
```

Without Cloudflare Access it serves only the machine it runs on, and refuses anything a tunnel or proxy forwards. To
use it from claude.ai or the mobile app:

1. Publish the port with a Cloudflare Tunnel, on a host name such as `mcp.example.com`.
2. Put a Cloudflare Access application with Managed OAuth in front of it, with a policy that admits only you.
3. Set `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `MCP_PUBLIC_HOSTS` (`mcp.example.com`), and `MCP_ALLOWED_EMAILS`
   for the server, which then checks the Access assertion on every request itself.
4. Add `https://mcp.example.com/fireboard/mcp` as a connector.

Never use `--insecure-no-auth` for a server that stays on: with writes on, it moves a fan that feeds a fire.
`/healthz` and `/fireboard/mcp/healthz` answer without sign-in: `ok`, and the installed commit where the installer
recorded one.

## Cooker profiles

`config.json`, in the config directory (`~/.config/mcp-server-fireboard` unless you set another), says which probe is
each cooker's pit. A Drive target needs a profile.

```json
{"cookers": {"egg": {"type": "kamado", "channel": 1}}}
```

`type` and `channel` are required. `device` (a title or key) is needed when the account has more than one device, so
each profile then names its own. Add a second cooker as another entry, such as `kettle`, beside `egg`.
`type` fills in the rest, in degrees Fahrenheit, and `minimum_f`, `maximum_f`, `max_increase_f`, `max_fan_percent`,
and `advice` override it. A profile with anything wrong in it is left out whole.

| Type | Minimum | Maximum | Largest increase | Fan maximum |
| --- | --- | --- | --- | --- |
| `kettle` | 180 F | 325 F | 75 F | 100% |
| `kamado` | 180 F | 300 F | 50 F | 30% |
| `other` | 180 F | 275 F | 50 F | 100% |

The minimum can be raised and never lowered. The maximum can be set up to 350 F. The server does not set the fan's
maximum on the device: the profile's figure goes with its advice, for you to set there.

To tell which probe is the pit, the server takes the Drive's control channel while the Drive is running, else a
profile's channel, else a probe whose label holds pit, grill, ambient, smoker, egg, kettle, or kamado.

## Tools

| Tool | What it does | FireBoard calls |
| --- | --- | --- |
| `fireboard_get_status` | Says what is set up and how the devices are now: probes, Drive, battery, and the call budget | 0 with `track`, else at most 1 |
| `fireboard_get_cook` | The live cook: each probe's temperature, target, rate, stall, and finish range, and whether the pit is holding | 0 with `track`, else up to 3, and 1 for each other device that is cooking. For a cook of over a day, or with a break, also 1 for each earlier session, once, at most 3 in one answer |
| `fireboard_set_probe_target` | Keeps a probe's target here for finish times; FireBoard's own alerts are unchanged | 0, or 1 when the device list is over a day old |
| `fireboard_list_cooks` | Lists past and live cooks, newest first, with FireBoard's 24 hour sessions joined into one | 0 to 2 |
| `fireboard_get_cook_history` | One cook's statistics, pit stability, thinned series, and the notes written in the FireBoard app, alone or beside another cook at the same elapsed time | 1 for each day of cooking not yet saved, 1 when the list is old, and 1 when a chart was fetched and an alert's unit is not known. For notes, 1 more for each day of cooking, again when over 10 minutes old, until a day after the cook |
| `fireboard_send_feedback` | Off unless `FIREBOARD_FEEDBACK=on`: saves a report about a flaw in these tools on this machine, and returns a prefilled issue link for the person to read and open | 0 |
| `fireboard_set_drive_target` | Experimental: sets the pit target that the Drive holds, within the cooker profile's limits, and reads it back | 2 to 5 |
| `fireboard_drive_off` | Experimental: tells the Drive fan to stop, and stops a target change that is running | 1, 1 to read it back, and 1 if no device list is stored |

A probe target is separate from the Drive: it is what finish times and Home Assistant count toward. Where you set none,
an alert that FireBoard has on a food probe is used.

**Check your alerts after you change the unit on the device.** FireBoard keeps an alert's number and does not convert
it: an alert at 150 F becomes 150 C, in its app too, and this server counts toward the same number.

**A past cook's target** is the alert that FireBoard had when this server first fetched the whole cook, and it is kept
with the cook. While a FireBoard is off, it gives no unit for an alert. The unit is then taken from the chart fetched
within a minute of it, and the answer says so. A cook that was kept without its alert, as every version before this one
did, shows no target until the FireBoard is on with a probe plugged in, and the answer says that too.

## Who may call what

Over HTTP, a person signed in through Cloudflare Access may call every tool. An Access service token (an automated
caller) is refused unless its client ID is in `MCP_ALLOWED_SERVICE_TOKENS`, and then gets the tiers in
`MCP_AUTOMATION_TIERS`, by default `read` and `power-off`.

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

## The Drive tools

**Experimental: no FireBoard has confirmed any of this yet.** Do not use them on a lit fire before steps 3 and 4 of
[HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) pass on your device. Both do nothing until
`FIREBOARD_ALLOW_WRITES=1`. With `FIREBOARD_DRY_RUN=1` as well, they go through their checks and show what they would
send.

The server does not watch the fire. The FireBoard itself holds the temperature, so the last target stays in force when
this server stops, and nobody turns the fan off for you.

By default an automated caller can turn the fan off and cannot set a target. **Adding `everyday` to
`MCP_AUTOMATION_TIERS` lets every admitted service token set the pit target of a live fire, with no person asked.**

### Setting a target

`fireboard_set_drive_target` needs a [cooker profile](#cooker-profiles), which decides the device and the channel of the
pit probe. It refuses, and sends no target, when:

- writes are off, or there is no usable profile or token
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

A change takes 20 to 60 seconds. A target is sent once and never repeated. `fireboard_get_status` shows how far the
last change got.

| Outcome | What it means |
| --- | --- |
| `confirmed` | The Drive reported it, in a log written after the command |
| `sent_unconfirmed` | FireBoard accepted the command, and the Drive was not seen to apply it. Look at the device |
| `unknown` | The answer was lost, so it may or may not have been applied. Look at the device, and turn the fan off if in doubt |
| `dry_run` | Every check passed, and nothing was sent |
| `refused` | It was not applied; `code` and `message` say why, and `channel_command_sent` whether the control channel may have changed |

### Turning the fan off

`fireboard_drive_off` needs writes on and a token, but no profile, no fresh reading, and no room in the ordinary call
budget. It stops a target change that is running, and if that target was already on its way, off is sent once more
after it.

- It tells the fan to stop. It does not put the fire out: the coals stay hot, and air still gets in through the vents.
- It goes through FireBoard's cloud. It cannot reach a device that is offline, whose fan may go on running.
- Unless the outcome is `confirmed`, check the fan, and turn the Drive off on the device or unplug the fan.
- With several devices it asks which one, unless fresh data shows that only one Drive is running.
- While FireBoard is limiting calls, it can try once a minute and reads nothing back. The result says when the next
  attempt is possible. Do not wait for it: use the device, or unplug the fan.

## Try it without a fire

`simulate` plays a scripted cook on a fake FireBoard cloud at `127.0.0.1`. It is made up: it shows how this server
behaves, not how FireBoard does.

```sh
.venv/bin/mcp-server-fireboard simulate --cook history --at now
```

It prints three `export` lines. Run them in a second terminal. They point at the simulator and at a config directory of
its own, with a cooker profile in it, so nothing simulated reaches your state or token. Then, in that terminal:

```sh
.venv/bin/mcp-server-fireboard call get_status
.venv/bin/mcp-server-fireboard call get_cook
.venv/bin/mcp-server-fireboard call set_probe_target probe=Brisket target=203 unit=F food=brisket
.venv/bin/mcp-server-fireboard call list_cooks query=brisket
.venv/bin/mcp-server-fireboard call get_cook_history cook=latest compare_to=previous
FIREBOARD_FEEDBACK=on .venv/bin/mcp-server-fireboard call send_feedback kind=improvement summary="A test report."
FIREBOARD_API_URL=http://127.0.0.1:8723 FIREBOARD_ALLOW_WRITES=1 .venv/bin/mcp-server-fireboard call set_drive_target target=275 unit=F
FIREBOARD_API_URL=http://127.0.0.1:8723 FIREBOARD_ALLOW_WRITES=1 .venv/bin/mcp-server-fireboard call drive_off
```

The last two name the simulator's address themselves, so that a copied line turns writes on for the simulator only.
Each takes about 20 seconds. `call tools` lists the tools, and `simulate --help` the other cooks, such as `stall`,
`fuel-out`, and `rate-limited`.

## Keep the history: `track`

`track` is the only part that polls FireBoard by itself. Run it as a service next to `serve`, on the same config
directory. Status and the live cook then normally cost no FireBoard calls, and trends have a history to work from.

```sh
.venv/bin/mcp-server-fireboard track
```

It fetches the device list every minute, or every 5 minutes while no device is reporting, and the list of sessions
every 10 minutes. It asks for a Drive's own log only when the copy in the device list is old. After a restart it fills
the gap from the live session's chart, and only from that one: started over a day into a cook, it does not know the days
before until someone asks for the live cook once. It stays inside its share of the call budget, and a second `track`
started by mistake costs nothing more. It keeps 7 days of readings.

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

`mqtts://` uses TLS, on port 8883 unless the address names another, and always checks the certificate and the host
name. For a broker with your own certificate authority, point `SSL_CERT_FILE` at its certificate. A password file wins
over a password.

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
- It takes no commands. Nothing in Home Assistant can change a target or the fan through it. `track` subscribes to
  nothing, except to [Bluetooth](#bluetooth-experimental) readings if you turn that on.

Do not also add another FireBoard cloud integration to Home Assistant: see
[One installation for each network](#one-installation-for-each-network).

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

## Bluetooth (experimental)

**The code here has never run against a real FireBoard. With a Drive running, do not use it** until `F-BLE-DRIVE` in
[HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) is checked: nobody knows yet what the fan does while something is
connected over Bluetooth. Whether the FireBoard app can connect at the same time is not known either.

A FireBoard also sends its probe readings over Bluetooth, every 5 seconds. The `ble` command runs on a Linux machine with
a radio near the FireBoard, and publishes them to your MQTT broker. `track`, which can be anywhere, merges them, so a
probe's temperature is seconds old, also while FireBoard's cloud or your internet connection is away. It is off by
default, in both places.

On the machine with the radio, which needs BlueZ 5.55 or newer running, but no FireBoard login:

```sh
.venv/bin/python -m pip install ".[ble]"
FIREBOARD_MQTT_URL=mqtt://192.0.2.10 FIREBOARD_BLE_DEVICE=1a2b3c4d FIREBOARD_BLE_ADDRESS=AA:BB:CC:DD:EE:FF .venv/bin/mcp-server-fireboard ble
```

- `FIREBOARD_BLE_DEVICE` is the device's key, which `fireboard_get_status` shows. `FIREBOARD_BLE_ADDRESS` is where it is
  on the air: `bluetoothctl --timeout 30 scan le` lists what is in range. Give both, because the messages do not say which
  FireBoard they come from. The command never picks one by itself, not even when only one is in range.
- `FIREBOARD_MQTT_USERNAME`, `FIREBOARD_MQTT_PASSWORD_FILE`, and `FIREBOARD_MQTT_TOPIC_PREFIX` work as they do for `track`.
  All of these can go in `config.json`, which keeps the address out of the shell's history.

Then set `FIREBOARD_BLE_MERGE=1` for `track`, beside `FIREBOARD_MQTT_URL`, and restart it.

**It only reads.** The one thing it sends to the FireBoard is the request for notifications. The Drive cannot be
controlled over Bluetooth, and asking the command for that is an error.

**What is merged.** For each probe, the newer of the two readings is its temperature in `fireboard_get_status`,
`fireboard_get_cook`, and Home Assistant, and its `source` is `cloud` or `bluetooth`. A Bluetooth reading counts for one
minute. After that the cloud's answer stands, so a radio that goes quiet never makes a probe look current, unplugged, or
cold. Each reading keeps its own unit. Rates, finish times, stalls, the cook, the pit's stability, problems, whether a
device is online, and the age of the data still go by the cloud's readings only, and FireBoard is asked just as often.

**What a false reading can do.** Whoever can publish to your broker can send one. It can change a probe's
temperature in those three places for a minute, and so set off, or hold back, a Home Assistant automation that goes by that
temperature, such as "Brisket reached its target". It cannot change a finish time, a target, or a problem that is reported.
**No Drive decision uses a Bluetooth reading**: every check before a target is sent, and every readback, goes by what
FireBoard's cloud says. Give the `ble` command a broker user of its own, and let only that one publish to
`fireboard/+/bluetooth/#`. Limit the size of messages on the broker too: `track` drops one over 512 bytes, but only once it
has arrived.

The topic is `<prefix>/<device key>/bluetooth/reading`, never retained, with one probe's reading in each message, in the
form that the FireBoard itself sends (`degreetype` 1 is Celsius and 2 is Fahrenheit):

```json
{"date":"2026-01-02 12:00:00 UTC","temp":65.8,"channel":1,"degreetype":2}
```

`track` drops anything else, a retained message, a device or channel that is not in your account, more than 200 messages in
10 seconds, and a reading dated over a minute back or over 2 minutes ahead of its own clock. One dated less far ahead
counts from when it arrived.

## Run it as services

### Run it as services on Alpine

`deploy/alpine/` installs two OpenRC services on an always-on Alpine machine, such as a Proxmox LXC: `serve --http`
(`mcp-server-fireboard`) and `track` (`mcp-server-fireboard-track`). Both run as the user `mcp-fireboard`. From a
checkout, as root:

```sh
sh deploy/alpine/install.sh .
su -s /bin/sh mcp-fireboard -c '/opt/mcp-server-fireboard/run.sh login'
rc-update add mcp-server-fireboard default && rc-service mcp-server-fireboard start
rc-update add mcp-server-fireboard-track default && rc-service mcp-server-fireboard-track start
```

Without the `.`, the script installs `main` from GitHub. Run every command this way, as the service user: `run.sh`
refuses to run as root, so that root never leaves a file the services cannot read. The poller can be started before
`login`; it goes on by itself within a minute of it. The MCP service reads the token when it starts, so after a later
`login`, run `rc-service mcp-server-fireboard restart`.

| What | Where |
| --- | --- |
| Settings, HTTP, Access, and MQTT | `/etc/mcp-server-fireboard/env` (`root:mcp-fireboard`, 0640) |
| `config.json`, the token, and the history | `/var/lib/mcp-server-fireboard` (0700) |
| Logs | `/var/log/mcp-server-fireboard/server.log` and `track.log` |

Edit settings with `vim /etc/mcp-server-fireboard/env`, then restart both services. To upgrade, run `install.sh`
again. It keeps the settings, the token, and the history, stops both services while it replaces the code, and starts
the ones that were running. The service listens on `127.0.0.1:8722/fireboard/mcp`: see [Over HTTP](#over-http).

`deploy/app.toml` lets [ha-deploy](https://github.com/SDNick484/ha-deploy) deploy both services from one release.

### Docker

`deploy/docker/` runs the two as containers from one image, which you build, on one volume:

```sh
docker compose -f deploy/docker/docker-compose.yml build
docker compose -f deploy/docker/docker-compose.yml run --rm track login
docker compose -f deploy/docker/docker-compose.yml up -d
```

After a later `login`, run `docker compose -f deploy/docker/docker-compose.yml restart serve`. `serve` uses the host
network and listens on loopback only.

## Configuration

Settings are environment variables. All but `FIREBOARD_TOKEN` and `FIREBOARD_CONFIG_DIR` can also go in
`config.json` in the config directory, under the name without `FIREBOARD_`, in lower case (`allow_writes`). The
environment wins. A bad value is reported by `fireboard_get_status` and never stops the server. Restart the services
after a change. The variables for HTTP and Access are described under [Over HTTP](#over-http) and, all of them, in
[`deploy/alpine/env.example`](deploy/alpine/env.example).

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
| `FIREBOARD_BLE_MERGE` | `0` | `1` lets `track` take [Bluetooth](#bluetooth-experimental) readings from the broker |
| `FIREBOARD_BLE_DEVICE` | `none` | For the `ble` command: the key of the device it reads |
| `FIREBOARD_BLE_ADDRESS` | `none` | For the `ble` command: that device's Bluetooth address |
| `FIREBOARD_FEEDBACK` | `off` | `on` lists `fireboard_send_feedback` |
| `FIREBOARD_API_URL` | `https://fireboard.io` | Accepts only a loopback address, for the simulator |

`XDG_CONFIG_HOME` is `~/.config` when it is not set.

## Troubleshooting

Start with `fireboard_get_status` (or `call get_status`), which answers even when nothing works, then `doctor`.

| You see | What to do |
| --- | --- |
| `not_configured` | Run `login`, as the user the server runs as |
| `auth_failed` | FireBoard refused the token, and it is not sent again. Run `login`, then restart `serve` |
| `rate_limited` | FireBoard answered that there were too many calls. Look for a second installation or another integration on your network |
| `over_budget` | This server is holding back to stay under the limit. Wait the seconds it names; with `track` running, reads rarely hit it |
| `unreachable` or `bad_response` | FireBoard is down, unreachable, or answered oddly. `get_status` and `get_cook` show stored data, marked stale |
| `state_unavailable` | `state.db` in the config directory cannot be read or written. Check its owner: run every command as the service user |
| `unknown_device`, `unknown_probe`, or `unknown_cook` | The message lists close or valid names. A write takes only an exact name, or a channel number for a probe |
| `stale` is true | The device is off or offline, or no probe is plugged in. `stale_reason` says why |
| No rate or finish time | Trends need 10 minutes of unbroken readings, and a finish time needs a target. Run `track`; the result gives the reason |
| The rate is slow to change on a long cook | Without `track`, history comes from FireBoard's chart, which has a point only every 5 minutes after a day. Run `track` from the start |
| The cook's elapsed time starts again after a day | FireBoard starts a new session after 24 hours, and the one before could not be fetched yet. `get_cook` says so in a note, with when to ask again. `list_cooks` has the whole cook |
| The pit probe is not known | Add a [cooker profile](#cooker-profiles), or label the probe Pit in the FireBoard app |
| `writes_disabled` | Set `FIREBOARD_ALLOW_WRITES=1`, after reading [The Drive tools](#the-drive-tools) |
| `no_cooker_profile` or `unknown_cooker` | Fix `config.json`; `get_status` lists the profiles it loaded and what is wrong with the others |
| `unit_unverified` | The device is set to Celsius. Set the target on the device |
| `probe_stale` or `step_too_large` | The pit probe has no fresh reading, or the pit has to get nearer first |
| `channel_unverified` | The Drive did not show the profile's channel. Set the channel and the first target on the device |
| 403 over HTTP | No valid Access assertion, an email or service token that is not listed, or a forwarded request without Access |
| No probe has `bluetooth` as its source | See that `FIREBOARD_BLE_MERGE=1` is set for `track`. The logs of `track` and `ble` say what is wrong: the connection, the device's key, or a clock |
| Home Assistant shows unavailable | See that `track` runs and `FIREBOARD_MQTT_URL` is set; its log says what the broker refused |

## Verification status

What the server relies on about FireBoard, and whether real hardware has confirmed it. The ids are in
`src/fireboard_mcp/assumptions.py`, with what was seen, and [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) says how
each one is checked.

| Assumption | Confidence | Status |
| --- | --- | --- |
| `F-LIMIT-ALL` | medium | simulator-only |
| `F-LIMIT-APP` | low | simulator-only |
| `F-BLOCK` | medium | simulator-only |
| `F-DEVICES` | medium | hardware-verified |
| `F-PHANTOM` | medium | simulator-only |
| `F-SESSIONS` | medium | hardware-verified |
| `F-CHART` | medium | hardware-verified |
| `F-ALERT` | low | hardware-verified |
| `F-BATTERY` | low | hardware-verified |
| `F-DRIVE-EMPTY` | medium | simulator-only |
| `F-DRIVE-SCALE` | medium | simulator-only |
| `F-DRIVE-MODE` | low | simulator-only |
| `F-CHART-DRIVE` | low | simulator-only |
| `F-DRIVE-NESTED` | low | simulator-only |
| `F-TOKEN` | medium | simulator-only |
| `F-CHART-LIVE` | low | hardware-verified |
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
| `F-SESSIONS-ALL` | medium | simulator-only |
| `F-BLE-READING` | medium | simulator-only |
| `F-BLE-LINK` | medium | simulator-only |
| `F-BLE-DRIVE` | low | simulator-only |
| `F-ALERT-OFF` | low | simulator-only |
| `F-NOTES` | medium | simulator-only |

## MCP practices

How this server meets the practices in
[awesome-mcp-best-practices](https://github.com/lirantal/awesome-mcp-best-practices), and where it differs.

| Practice | Here |
| --- | --- |
| 1.1 Tool names | Differs: the list prefers camelCase. These are `fireboard_<verb>_<noun>` in snake_case, which the list allows, like the sibling servers. A test checks it |
| 1.2 Aliases | No second names for a tool. Each description has a "Use it when" sentence in words people say, and those about the pit or fan name grill, egg, kettle, or blower |
| 1.3 Descriptions | Each says what it returns and when to use it, with the unit, the data age, and the FireBoard call cost where they apply. Read-only and destructive hints are set |
| 1.4 No bare "not found" | A read of an unknown name answers with close or valid names, and an empty cook search with the nearest titles. Differs for writes: an unknown name is refused, and never matched to the nearest, because the wrong probe or cooker matters |
| 2.1 Server instructions | Differs from "rich": they are under 120 words and hold the rules that span tools. The detail is in each tool's description |
| 3.1 Separate capabilities | The tools know nothing of the transport: stdio and HTTP are chosen at start. Differs in form: tool modules register on one shared server object, as in the siblings |
| 3.2 Not one tool for each API call | Eight tools for what a cook asks. Devices, sessions, charts, and Drive logs are combined behind them |
| Docker | `deploy/docker/` builds one non-root image for both processes, and CI starts it. No image is published, and the main install is OpenRC on Alpine |
| Secure server code | Arguments are bounded and checked in the server, the calls it can send to FireBoard are a fixed list, writes are off by default, HTTP checks Access and each tool's tier, names from FireBoard are treated as data, and tokens are kept out of logs. Tests cover refusals as well as successes |
| Secure dependencies | CI runs `pip-audit` on each pull request and weekly, Dependabot proposes updates, actions are pinned to commits, and shared files are checked against their source. No SBOM is published |

## License

MIT. See [LICENSE](LICENSE).
