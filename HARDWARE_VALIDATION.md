# Hardware validation (FireBoard)

Steps 1, 2, and 6 have run once, on 2026-12-25, on a FireBoard 2 Drive with no Drive fan, and the parts of step 1 that
need more than a day on 2026-12-26 to 29. Step 5 was tried on 2026-12-29 and met no limit. What was seen is under each
of them. Still open: in step 1, what needs the fan, how long a login lasts, leftover channels, and a long list of
sessions; in step 6, the fan; and all of steps 3, 4, and 5, where step 5 needs a limit to test against.

The steps below go from reads to writes, and each one depends only on
the ones before it. Each step lists the assumptions it confirms (ids and sources in
`src/fireboard_mcp/assumptions.py`).

Drive writes stay experimental until step 3 passes. No test with a lit fire happens before steps 3 and 4 pass.

## Before you start

You need the FireBoard with its Drive fan, two or more probes, a mug, a way to boil water, a phone with the FireBoard
app, and a Linux machine on the same network. Keep the cooker cold: every step here is unlit.

Only put a probe in water if its maker says that it may go in. An ambient probe, the kind that clips to a grate, may not
be made for it. Use two food probes for the steps with hot water.

Install from a checkout, log in, and see that it works. Run these in a terminal on the Linux machine:

```sh
python -m venv .venv && . .venv/bin/activate && python -m pip install .
mcp-server-fireboard login
mcp-server-fireboard check
```

- **Stop everything else that calls FireBoard**: `track`, `serve`, Home Assistant, and other integrations. FireBoard
  allows 17 calls in 5 minutes for each network. Close the app too, except where a step says to use it.
- **Count the calls.** `check` costs 1, `call get_status` at most 1, and `doctor --dump` up to 8, so wait 5 minutes
  after a dump. The server counts its own calls and refuses past its limit. A `curl` command is not counted, so after
  one, leave room by hand.
- **Two kinds of saved files.** `mcp-server-fireboard doctor --dump DIR` writes scrubbed copies, which may be shared
  once you have read them. A `curl` answer is raw: it holds your UUIDs, network names, and addresses. Keep raw files
  in `~/fireboard-raw`, never in the checkout, and never paste one into an issue.
- **A dump hides what it does not know.** A field or word that the server has not heard of shows as its name and a
  stand-in such as `<text>` or `<integer>`. That is a finding: look at the raw answer, write down what kind of value it
  is, and only then add it to the list in `src/fireboard_mcp/doctor.py`.
- **A token file for `curl`**, so the token stays out of the process list and the shell history. Make it when a step
  uses `curl`, and remove it after:

```sh
umask 077
mkdir -p ~/fireboard-raw
printf 'Authorization: Token %s\n' "$(cat "${XDG_CONFIG_HOME:-$HOME/.config}/mcp-server-fireboard/token")" > ~/fireboard-raw/auth.txt
# ... the step's curl commands, then:
rm ~/fireboard-raw/auth.txt
```

**Recording a result.** For each item, write the date, what you saw, and confirmed or refuted under the step. When a
step confirms an assumption, set its `status` to `"hardware-verified"` in `src/fireboard_mcp/assumptions.py` and in the
README table. When it refutes one, set `"hardware-contradicted"`, put what you saw in `note`, and open an issue. An
item that could not be run stays `simulator-only`.

## 1. Model, documented GETs, and the nested Drive log

Reads only. Power the device, plug in two probes, and set it to Fahrenheit. Set one alert on the channel 2 probe in the
app. For `F-DRIVE-NESTED`, take the Drive fan off the cooker, lay it on a table, and set 180 F on the device with the
control probe at room temperature, so the fan turns.

Write down the model printed on the device, the firmware version the app shows, and the date. Then save the scrubbed
dump and the raw device list, and note its UUID for step 3:

```sh
mcp-server-fireboard doctor --dump ~/fireboard-dumps/1
mcp-server-fireboard call get_status
# with the token file from "Before you start":
curl -sS -H @"$HOME/fireboard-raw/auth.txt" -o ~/fireboard-raw/devices.json https://fireboard.io/api/v1/devices.json
```

The dump writes `devices.json`, `drivelog.json`, `device.json`, `temps.json`, `sessions.json`, `session.json`,
`chart.json`, and `chart_drive.json`. A file that is missing names an endpoint that did not answer: write down the
line that the command printed about it.

- `F-DEVICES`: save `devices.json` and compare its field names and time format with what `parse.py` reads.
- `F-PHANTOM`: count the channel records, and see that those past `channel_count` or repeated are dead.
- `F-SESSIONS`: save `sessions.json` during a cook and after it, and check the field names and what `device_ids` holds. Leave one cook running for over 24 hours: the first session gets an `end_time`, the second starts on the same device within 20 minutes of it, and the first one's chart holds its whole day.
- `F-SESSIONS-ALL`: on an account with many sessions, 50 or more if there is one, compare the number of sessions in `sessions.json` with the app. Confirmed: none is missing, however old. Refuted: the oldest ones are missing, or the answer has a count or a link to more.
- `F-CHART`: save one chart, check the field names, and see whether `channel_id` is the channel number. Save another from a session of a day, and see how far apart its points are.
- `F-ALERT`: set an alert in the app, and find it and its unit on the channel in `devices.json`. Allow the app's notifications on the phone, make one new alert 2 degrees over what the probe reads, and warm the probe past it: the message says the temperature at which it went off. Do the same in Celsius, with the probe over the number in Fahrenheit all the time: 26 C will do in a cool room, and a hand warms the probe past it. Before another try, let the probe cool under the number, because an alert that went off is quiet for its repeat time while the probe stays over it.
- `F-NOTES`: write a note in the app on a live session, then run `doctor --dump`, and compare the fields of `notes` in `session.json` with what `parse.py` reads. The dump shows the names and not your words. Then add a second note, edit the first, add one with a picture and one with no channel, and one after the session has ended, and ask `get_cook_history` after 10 minutes. Confirmed: every note is in the answer, oldest first, with its new words and its channel. Refuted: one is missing or garbled, or the answer says that a note is left out though it has words.
- `F-BATTERY`: compare `last_battery_reading` with the battery level the app shows.
- `F-DRIVE-NESTED`: with the Drive running, run `doctor --dump` three times, 6 minutes apart, into three directories. Each fetches `devices.json` and `drivelog.json` within seconds of each other, and keeps the distance between their times. Confirmed: in every dump the `created` in `last_drivelog` and the one in `drivelog.json` are within 20 seconds of each other, and `last_drivelog` is never missing. Refuted: they are further apart, or `last_drivelog` is missing while `drivelog.json` has a log.
- `F-TOKEN`: write down the date of the login, and keep using that token. It is wrong if a call answers `auth_failed` when nobody changed the password, logged out everywhere, or logged in again. Note how many days it lasted, and whether a second `login` ends the first token.
- `F-CHART-LIVE`: with a session that has run for 20 minutes or more, run `doctor --dump`, and compare `chart.json` with `session.json` and `devices.json` from the same dump. Confirmed: the first `x` is within a few minutes of the session's `start_time`, and the last within a few minutes of the newest `created` in `devices.json`. Refuted: the chart ends more than 5 minutes back, or does not start at the start.

What each other item means: confirmed when what you saw is what the line says, and the field names and value types in
the dump are the ones that `src/fireboard_mcp/parse.py` reads. Refuted when a name, type, or meaning differs; write down
both. A `model` that shows as `<text>` in the dump is a model the server has not heard of: write it down.

### Step 1 results

**2026-12-25**, FireBoard 2 Drive (FBX2D), version 4.2.34, on its charger, no Drive fan. An ambient probe in channel 1,
and a food probe with an alert at 150 F in channel 2. One dump with a session 22 minutes old, and the dumps of step 2.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-DEVICES` | confirmed | Every field that `parse.py` reads, with its type and time format. An empty channel has no `last_templog` and no `degreetype` |
| `F-PHANTOM` | not settled | Exactly 6 channel records, 1 to 6, all `enabled`. Nothing to drop on this account |
| `F-SESSIONS` | partly seen | The field names, a null `end_time`, UUIDs in `device_ids`, and one session, as in the app. The rollover came a day later (below) |
| `F-CHART` | confirmed, claim reworded | `channel_id` is the channel number. Only a channel that had a reading has a series |
| `F-ALERT` | partly seen | The shape, and what a change of unit does to it (step 2). Not when it goes off |
| `F-BATTERY` | confirmed, claim reworded | A fraction: 0.129 about 8 minutes after the app showed 11%, on the charger. No percentage was seen |
| `F-DRIVE-NESTED` | not run | It needs the fan |
| `F-TOKEN` | partly seen | The token of that day's login worked for the whole run |
| `F-CHART-LIVE` | confirmed | The first point was at the session's start, and the last within 3 seconds of the newest reading |

With nothing in the fan port the device shows no Drive settings, `drivelog.json` answers `{}`, and `last_drivelog` is null.
With `drive=1` the chart then has no extra series.

**2026-12-26 and 27**, the same device, left on, with reads only and nobody at it.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-SESSIONS` | partly seen | The first session ended 3 minutes and 12 seconds short of 24 hours, and the next began 5 minutes and 19 seconds later. That one lasted 3 minutes and 37 seconds over 24 hours, with a pause of 4 minutes and 29 seconds. The server shows all three as one cook. The first chart holds the whole day. The app and the list both had 2 sessions. A list with pages was not seen |
| `F-CHART` | confirmed, claim extended | The chart is thinned: a point every 60 seconds up to 5 hours, 120 at 8, 180 at 12, 245 at 20, and 305 at 23 |
| `F-CHART-LIVE` | confirmed | Up to 23 hours, from the start, and the last point at most 232 seconds old |
| `F-ALERT` | partly seen | One alert at 67 F: the phone got "High Temp: 67.1" about 2 minutes after the first 67.0. Not tried in Celsius |
| `F-TOKEN` | partly seen | It still worked after 46 hours |

**Found**: with points that far apart, the server gave no finish time after 12 to 16 hours and no rate after 20, unless
`track` ran, and a comparison missed two moments out of three. Fixed, and seen to work on the device 23 hours in.

**Found**: without `track`, a cook that went over the rollover counted its time from the rollover, because only the live
session's chart was fetched. Fixed: `get_cook` fetches the charts of the sessions before too, once. Seen to work
on the device on 2026-12-29, with an empty history, no `track`, and a cook of 5 sessions and 102 hours. The first answer took
6 calls, went back 3 sessions, and said that it was not all there. The second took 1 more and had the whole cook, from 3
minutes after the start that `list_cooks` gives, where the first chart begins.

**2026-12-28**, the same device, still on, with one dump and one `list_cooks`, both reads.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-SESSIONS` | confirmed, claim reworded | The third session lasted 23 hours, 59 minutes, and 31 seconds, and the next began 9 minutes and 11 seconds later. The server shows all four as one live cook. The claim said 10 minutes and now says 20. No numeric id was seen |
| `F-SESSIONS-ALL` | partly seen | Split from `F-SESSIONS`. All four sessions were in the list. Too few to show whether a long list has pages |
| `F-TOKEN` | partly seen | It still worked after 80 hours |

**Found**: the pause at a rollover can be close to 10 minutes, which was the most that the server joined into one cook. It
joins up to 20 minutes now.

**Seen once, not explained**: both probes had no readings in the chart for about 26 minutes that evening. The session went on.

**2026-12-29**, the same device, set to Celsius by the person at it, with an alert at 26 on channel 2, and set back after.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-ALERT` | confirmed, claim reworded | The phone got "High Temp: 26.8", "30.1", and "29.0", each with the probe over 26 C. None came in the 12 minutes that it was at 19 to 24 C, which is over 26 F. What a person waits for is no longer part of the claim |

The last alert came within 2 minutes of passing 26 C, about 16 minutes after the one before. So one that went off is ready
again when the probe has been under its number.

**Seen once, not explained**: a rise over 26 C that lasted more than a minute brought no alert of its own, or a late one. The
probe dipped to 24 and rose again, and the "30.1" came then.

**Seen**: after the change to Celsius, the device's own `degreetype` was behind its channels again, for less than 5 minutes.

**2026-12-30**, the same device, one note written in the app by its owner on the live session, and reads only.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-NOTES` | partly seen | The session's detail had the note, with its time and channel, and `sessions.json` did not. `get_cook_history` showed it with the right words, time, and channel, for a cook of 5 sessions. Several notes, an edited one, one with a picture, one without a channel, and one on a finished session were not tried |

**Found, and fixed before it was merged**: a session without notes has no `notes` field at all. The first version took that for
a damaged answer, and showed no note of the cook.

## 2. Unplugged probe, device off, and temperature units

Reads only. This step settles `F-ALERT-OFF`. It also checks that a missing reading stays missing, and that each
unit is read as itself. Put two probes, on channels 1 and 2, in a mug of hot water. Run `doctor --dump` into a new
directory for each state, 5 minutes apart, and `call get_status` costs 1 more call each.

```sh
mcp-server-fireboard doctor --dump ~/fireboard-dumps/2-unplugged
mcp-server-fireboard call get_status
```

- **Probe unplugged**: pull the channel 2 probe, wait 2 minutes, and dump. Confirmed: channel 2 has no
  `last_templog` (absent or null) and no entry in `temps.json`, and `get_status` gives it no temperature. Refuted: it
  shows 0, the last temperature with an old time, or a special number; write down which.
- **Device off**: turn the device off, wait 5 minutes, and dump. Confirmed: the device is still listed, `temps.json`
  is empty, and `get_status` calls it offline, with no temperature shown as current. Refuted: it is gone from the list,
  or an old temperature is shown as current. Note what `drivelog.json` holds.
- **Fahrenheit, then Celsius**: turn the device on, set it to F, and dump. Set it to C, wait 2 minutes, and dump.
  Confirmed: `degreetype` is 2 in F and 1 in C, the temperatures are in that unit, `get_status` states the unit that the
  screen shows, and the alert is the same as in the app. Refuted: another number, a mix of units, or an alert that
  differs from the app's. FireBoard does not convert an alert: 150 F becomes 150 C. Set the device back to F, and see
  that the alert is right again. Do not trust the device's own `degreetype` (the one beside `model`) for this: it can be
  a day behind.
- `F-ALERT-OFF`: with an alert set and a session of 10 minutes or more, change the unit to C, wait 2 minutes, turn the device off, wait 5 minutes, and dump. Confirmed: the channels in `devices.json` have no `degreetype`, the alert has the number that the app shows, and every probe in `chart.json` has `degreetype` 1. Refuted: the chart is still in F, or the app shows the alert in another unit than the chart. Do it again from C to F. If the app can change the unit while the device is off, change it there, dump again, and write down which of the two followed.

### Step 2 results

**2026-12-25**, the device of step 1, with the probes in the air of the room and not in hot water.

- **Probe unplugged**: as expected. Channel 2 had no `last_templog`, no `current_temp`, and no `degreetype`, and was not in
  `temps.json`. `get_status` gave it no temperature, and its place on the screen was blank.
- **Device off**: as expected. It was still listed, `temps.json` was empty, `drivelog.json` was `{}`, and `get_status` called
  it offline and stale, with no temperature. The session stayed open, and went on when the device was back after about 7
  minutes. The age that `get_status` gives counts from this server's own last fetch, so it can be over the real one.
- **Fahrenheit, then Celsius**: `degreetype` was 2, then 1, and the temperatures in C were exactly the ones on the screen.
  The whole chart came in C, also the part recorded in F. The alert stayed at 150.0: the app showed 150 C, `get_status`
  read the same, and back in F the app showed 150 F at once. That an alert goes off in the
  device's unit was seen on 2026-12-29 (step 1).
- **Found**: with the device off, its channels have no unit, so an alert on one could not be read, and a past cook had no
  target from it. Fixed since for a cook whose chart is fetched from then on: the unit is the one of the chart fetched
  along with the alert, which `F-ALERT-OFF` above has yet to confirm. A cook that was kept before has no target from an
  alert until the device is on, and the answer says so. The device's own `degreetype` cannot stand in: on 2026-12-26 it
  still said C, a day after the change back to F, while both channels said F.

## 3. Drive, unlit, fan visible

- `F-DRIVE-EMPTY`: save the Drive log with the Drive off, idle, and running.
- `F-DRIVE-SCALE`: compare `driveper` with the output the device shows.
- `F-DRIVE-MODE`: record `modetype` from both endpoints in each mode, and the names of the other Drive log fields.
- `F-CHART-DRIVE`: save a chart with `drive=1`, and see what marks the Drive series.

For these reads, take the Drive fan off the cooker and lay it on a table, and put two probes in hot water. Set the
Drive from the device or the app, not from this server: off, a target under the water's temperature (idle), a target
over it (running), and manual mode if the device has it. The Drive's lowest target is 180 F, so idle needs water that is
hotter than that, just off the boil. In each state wait 2 minutes, note the screen and the fan, and
run `mcp-server-fireboard doctor --dump ~/fireboard-dumps/3-STATE` (a new name for each state) and `mcp-server-fireboard call get_status`, 5 minutes
apart from the last. To see a word that the dump hides, read the log itself:

```sh
# with the token file, and UUID from the raw devices.json of step 1
curl -sS -H @"$HOME/fireboard-raw/auth.txt" "https://fireboard.io/api/v1/devices/$UUID/drivelog.json"
```

- `F-DRIVE-EMPTY` is confirmed when the log is `{}` with the Drive off, and refuted when it then holds fields. Write down which states answer `{}`.
- `F-DRIVE-SCALE` is confirmed when `driveper` times 100 is the output on the screen, and refuted when it is the percentage itself or goes over 1.
- `F-DRIVE-MODE` is confirmed when `modetype` is `off`, `auto`, or `manual` in one endpoint and a number in the other. Write down the word and the number for each state.
- `F-CHART-DRIVE` is confirmed when the Drive series in `chart_drive.json` has no `channel_id` and the label `Drive`, `Drive Output`, `Fan`, or `Fan Output`. Anything else is refuted: write down what tells it apart.

### The writes

Nothing is lit in this step. Take the fan off the cooker and lay it on a table, where you can see it turn and reach its
plug. In place of a fire, put the metal tips of two probes, on channels 1 and 2, in a mug of hot water: at 120 F or
more, a `kettle` profile allows every target below, up to 190 F, and the fan runs because the water is colder than that.
Refill the mug when it cools. Set the device to Fahrenheit, set `FIREBOARD_ALLOW_WRITES=1`, and stop everything else that calls
FireBoard. If the fan does something you did not ask for, unplug it, and write down what the device showed.

For each item, note the tool's whole result, what the device's screen showed, and what the fan did.

The tools are run from the terminal. The profile goes in `config.json` in the config directory
(`vim ~/.config/mcp-server-fireboard/config.json`):

```json
{"cookers": {"kettle": {"type": "kettle", "channel": 1}}}
```

See what would be sent before anything is, then send:

```sh
export FIREBOARD_ALLOW_WRITES=1
mcp-server-fireboard call fireboard_set_drive_target target=185 unit=F --dry-run
mcp-server-fireboard call fireboard_set_drive_target target=185 unit=F
mcp-server-fireboard call fireboard_drive_off
```

For `F-WRITE-ORDER`, run the target with `-v`. The line `fireboard: target: 200` means that FireBoard has taken the
target: run off in the second terminal then (with `FIREBOARD_ALLOW_WRITES=1` set there too):

```sh
mcp-server-fireboard call fireboard_set_drive_target target=185 unit=F -v
```

- `F-WRITE-TARGET`: set 180 F on the device, wait a minute, and ask `fireboard_set_drive_target` for 185 F with the profile on the channel that the Drive follows. Confirmed: the screen shows 185 F and the fan runs. Refuted: any other setpoint, a fixed fan speed, or no change after 2 minutes.
- `F-WRITE-OFF`: with the fan running, call `fireboard_drive_off`. Confirmed: the fan stops within a minute, and the screen shows the Drive as off or a setpoint of 0. Refuted: the fan still turns after a minute, or starts again. Unplug it then, and use neither tool until that is understood.
- `F-WRITE-CHANNEL`: with the Drive on channel 1 at 180 F, change the profile to channel 2, restart the server, and ask for 185 F. Confirmed: the screen shows channel 2 as the control channel before the setpoint changes, and the result is `confirmed` with `channel_command_sent`. Refuted: the channel stays, or the command changed the setpoint or the fan speed too. Repeat it after `fireboard_drive_off`: if the result is `channel_unverified`, an idle Drive reports no channel, and the first target of a cook has to be set by hand.
- `F-WRITE-ACK`: with 185 F in force, turn the device's WiFi off, and within a minute ask for 180 F. Confirmed: the result is `sent_unconfirmed` and the screen keeps the old setpoint, so accepted did not mean applied. Refuted: the result is `refused` with `rejected`, so FireBoard knows whether the device took it. Turn WiFi on again, watch for 5 minutes whether the target is applied late, and note it. Then turn the fan off.
- `F-WRITE-LAG`: ask for 180 F, 185 F, and 190 F, 5 minutes apart. Confirmed: all three are `confirmed`. Refuted: one is `sent_unconfirmed` while the screen already shows the target; then ask for the status every 20 seconds, and note after how long it shows.
- `F-WRITE-ORDER`: with 180 F in force, ask for 185 F, and call `fireboard_drive_off` from a second terminal as soon as the first one, run with `-v`, prints `fireboard: target: 200`. Do it five times, with 180 F in force again before each. Confirmed: the fan is off a minute later every time. Refuted: the screen shows 185 F after an off, even once. Turn the Drive off on the device then, and use neither tool until that is understood.
- `F-OFF-REARM`: with 180 F in force and the fan running, call `fireboard_drive_off`. Watch for 10 minutes with the probe under 180 F, then pull the control probe and put it back, then turn the device off and on. Confirmed: the fan never starts, and the old setpoint is not in force after any of these. Refuted: it is, after one of them; note which.
- `F-PROGRAM`: in the FireBoard app, start a Drive Program with two steps, 180 F for 10 minutes and then 200 F. After 2 minutes ask for 190 F. Confirmed: the screen shows 190 F, and it is still in force 15 minutes later. Refuted: the program puts its own setpoint back, at once or at its next step, or the target is not taken. End with `fireboard_drive_off`, and note whether the program starts the fan again.
- `F-WRITE-UNIT`: do this one last. The tool refuses a device set to Celsius, so this command is sent by hand. Turn the fan off, set the device to Celsius, unplug the fan, and send a setpoint of 180 with the commands below. Confirmed: the screen shows 180 C. Refuted: it shows 82 C, so a setpoint is always in Fahrenheit. Send it again with a setpoint of 0, see that the screen shows the Drive as off, set the device back to Fahrenheit, and only then plug the fan in.

Run these from `~/fireboard-raw`, so that `auth.txt` is never made in the checkout.

```sh
# UUID: the device's uuid in the devices.json saved in step 1. The token stays out of the process list.
umask 077
printf 'Authorization: Token %s\n' "$(cat "${XDG_CONFIG_HOME:-$HOME/.config}/mcp-server-fireboard/token")" > auth.txt
curl -sS -H @auth.txt -H 'Content-Type: application/json' \
  -d '{"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "180"}}' \
  "https://fireboard.io/api/v1/devices/$UUID/mq.json"
rm auth.txt
```

Also write down what `mq.json` answered to that command: add `-i` to see the status line with the body. A 2xx with
`{}` is what the simulator answers. The server reads only the status, so another body changes nothing, but a status
other than 2xx for a command that the device took is a finding for `F-WRITE-ACK`.

When all of these pass, take "Experimental" out of the two descriptions in `src/fireboard_mcp/toolsets/drive.py`, and out
of the README.

## 4. Unlit, fan running: WiFi off and control probe pulled

Nothing is lit here either: the fan on the table and the probes in hot water, as in step 3. Start each item with a
target of 180 F in force, water under that, and the fan running.

- `F-OFFLINE`: turn the device's WiFi off, and watch for 10 minutes. Then put the control probe in boiling water. Confirmed: the fan keeps running, and stops when the probe is above 180 F. Refuted: it stops when WiFi drops, or keeps running with the probe above 180 F. Before turning WiFi on again, put the probe back in colder water and call `fireboard_drive_off`. The fan should keep running, and the result must not be `confirmed`. Turn the Drive off on the device, and write down the buttons that did it: that is what a person needs when the server cannot reach the device.
- `F-UNPLUG`: pull the control probe out of the device. Confirmed: the fan stops, and stays off for 5 minutes; note after how many seconds it stopped. Refuted: it keeps running or speeds up. Put the probe back, and note whether the fan starts again by itself. End with `fireboard_drive_off`.

## 5. What counts toward the call limit

This step goes over the documented limit on purpose, so FireBoard may refuse your network for a while. Nothing is lit, the
Drive is off, and nothing may depend on this server or the app during it.

**Start with reads only**: run the loop below as `seq 1 20`, without the login and the write. If there is no 429, stop, and
write that down: none of the items can be settled without one, and the login and the write would show nothing. That is what
happened on 2026-12-29. Do not go on to look for the real limit, because the server keeps to the documented one either way.
If there is a 429, wait 10 minutes and go on.
 Every `curl` here is uncounted by the server, so wait
10 minutes before using the server again.

With `UUID` from step 1 and 10 quiet minutes behind you:

```sh
cd ~/fireboard-raw
mcp-server-fireboard login   # call 1; it stores a new token, so auth.txt is made after it
umask 077
printf 'Authorization: Token %s\n' "$(cat "${XDG_CONFIG_HOME:-$HOME/.config}/mcp-server-fireboard/token")" > auth.txt
curl -sS -o /dev/null -w '%{http_code}\n' -H @auth.txt -H 'Content-Type: application/json' \
  -d '{"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "0"}}' \
  "https://fireboard.io/api/v1/devices/$UUID/mq.json"   # call 2, a write: off
for n in $(seq 3 20); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' -H @auth.txt https://fireboard.io/api/v1/devices.json)
  echo "$n $code"
  [ "$code" = 429 ] && break
done
```

Remove `auth.txt` when the step is done.

- `F-LIMIT-ALL`: with nothing else calling, make 17 calls in 5 minutes, one of them a login and one a write. The 18th gets a 429. Refuted: the first 429 is call 19 or 20, so a login or a write is free. Not settled: there is none. Note which call it was. It is also refuted, the other way, when a 429 comes before call 18: then something else uses the limit, or the limit is lower.
- `F-LIMIT-APP`: use the FireBoard app on the same network for 5 minutes, then make 17 calls. None of them gets a 429. Refuted: one does, so the app shares the limit, the default `FIREBOARD_CALL_BUDGET` is too high, and the README has to say so. Not settled: there is no 429 without the app either, by call 20. Turn off a VPN on the phone and keep it on the WiFi, or its calls come from another address. Wait 10 minutes before this item, and run only the loop above, as `seq 1 17`.
- `F-BLOCK`: after a 429, make one call each minute, and note when one is accepted. Repeat with no calls for 5 minutes, and compare. Confirmed: with a call each minute the 429s go on longer than with silence. Refuted: a call is accepted at about the same time either way; write down both times.

### Step 5 results

**2026-12-29**, reads only. A person used the app for 4 minutes, over 20 screens, on the same WiFi with the phone's VPN off.
Then `devices.json` was read 20 times in 3 seconds with `curl`, and once more 16 seconds later.

| Assumption | Outcome | What was seen |
| --- | --- | --- |
| `F-LIMIT-ALL` | not settled | All 21 reads got 200, where the documentation allows 17. No login or write was sent |
| `F-LIMIT-APP` | not settled | No 429 and no error in the app. With no limit met, that says nothing about sharing one |
| `F-BLOCK` | not settled | There was no 429 to try it with |

**Found**: the limit is not strictly held at 17 calls in 5 minutes, or not for such a burst. What the real one is was not looked
for. The answers had no `Retry-After` and no header about a rate limit. The server still keeps to the documented 17.

## 6. Bluetooth

This step gathers data, and tries the `ble` command at its end. Nothing on the device is changed by it. It needs a Linux
machine with BlueZ near the device, with the FireBoard app closed on every phone. Raw captures hold the device's
Bluetooth address and maybe its name and network, so keep them in `~/fireboard-raw` and share only what you have read
and edited. Do not use `write` on any characteristic.

In one terminal, record everything on the air (root is needed):

```sh
sudo btmon -w ~/fireboard-raw/ble.btsnoop
```

In another, find the device and connect. `AA:BB:CC:DD:EE:FF` stands for its address:

```sh
bluetoothctl --timeout 30 scan le
bluetoothctl
```

The FireBoard ends a connection after about 20 seconds when nothing has subscribed to a notification. So turn on
`notify` right after `connect`, and stay in the same `bluetoothctl`: leaving it ends the connection too. The first
connection, for the listing, may drop.

At the `[bluetoothctl]>` prompt:

```text
connect AA:BB:CC:DD:EE:FF
info AA:BB:CC:DD:EE:FF
menu gatt
list-attributes AA:BB:CC:DD:EE:FF
```

- **GATT listing**: save the whole `list-attributes` output: every service, characteristic, and descriptor with its
  UUID. For each characteristic run `select-attribute` with its path and then `attribute-info`, and note its flags. Run
  `read` on the ones flagged `read`.
- **Raw notifications**: for each characteristic flagged `notify`, run `select-attribute` with its path, then
  `notify on`, watch for a minute, and run `notify off`. Meanwhile write down, with the time, what the screen shows for
  each probe and the fan. Then move one probe from hot to cold water, and unplug and replug it, noting the times.
- **WiFi and the Drive meanwhile**: stay connected for 10 minutes with the fan running on the table. Every few minutes
  run `mcp-server-fireboard call get_status` in a third terminal. Note whether `data_age_seconds` stays small (WiFi
  uploads go on), and whether the fan and the screen keep following the setpoint. Then `disconnect`, and note whether
  anything changes.

- `F-BLE-READING`: set the device to Celsius, turn `notify` on for the characteristic that sends the readings, and
  compare a message with the screen, then do the same in Fahrenheit. Confirmed: each probe's message has the form in
  the results below, with `degreetype` 1 in Celsius and 2 in Fahrenheit. Refuted: a name, type, or number differs.
- `F-BLE-LINK`: with `bluetoothctl` closed, two probes plugged in, and nothing in the fan port, run the `ble` command as the README says, on the address found above and with a broker, and watch `fireboard/+/bluetooth/reading` with any MQTT client. Confirmed: messages for both probes come every 5 seconds for 30 minutes, with the temperatures on the screen, and again after the device was off for 5 minutes and after the command was restarted the next day, with the same address. Refuted: the log says that what the FireBoard sends cannot be read or arrives cut, the connection drops again and again, or the address is another one. Write down what the log said, without the address, and whether the FireBoard app could connect meanwhile.
- `F-BLE-DRIVE`: with the fan running on the table and nothing lit, as in step 3, run the `ble` command for 10 minutes, and do what "WiFi and the Drive meanwhile" above says. Then stop the command with Ctrl-C, start it again, and at last stop it with the machine's Bluetooth turned off. Confirmed: the fan and the screen follow the setpoint all the time, also as the connection begins and ends, and `data_age_seconds` stays small. Refuted: the fan stops, changes speed, or ignores the probe, or the uploads stop. Unplug the fan then, and do not use the command with a Drive.

Stop `btmon` with Ctrl-C. Record in the Bluetooth issue: the listing with the address removed, which characteristic
changed with which probe, a few sample values with what the screen showed, and the two answers above.

### Step 6 results

**2026-12-25**, the device of step 1, under a foot from the laptop. Nothing was written to it but turning notifications on.

- **Connecting**: no pairing and no encryption. It dropped a client after 21 seconds, twice, when nothing was subscribed. With
  subscriptions made at once, a connection held for 25 minutes, until we ended it.
- **Listing**: one service of the maker's own, with 11 characteristics: 10 can be read, written, and subscribed to, and 1 only
  written. All 10 reads came back empty.
- **Readings**: one characteristic sends a JSON message for each probe every 5 seconds, each in one notification of about 82
  bytes, so a client needs a larger MTU than the default. The form, with made-up values:
  `{"date":"2026-01-02 12:00:00 UTC","p":true,"temp":65.8,"channel":1,"degreetype":2}`. A whole temperature comes with no
  decimal, as `66`. The values were the ones on the screen and in the cloud.
- **Settings**: on subscribing, another characteristic sends `bom`, then a JSON message with the unit and the probes' setup, then
  `eom`. A third sent a lone `bom` now and then, and two more sent one each, with nothing after them.
- **Probe unplugged**: no message at all for its channel, and no zero, null, or `p` of false, for the 46 seconds that it was out.
  The screen was blank for it.
- **WiFi meanwhile**: uploads went on. The newest reading was 1 to 3 seconds old at the start, over 10 minutes in, and
  after disconnecting.
- **Not run**: what the fan does meanwhile.

## Which step confirms what

| Assumption | Step |
| --- | --- |
| `F-LIMIT-ALL` | 5 |
| `F-LIMIT-APP` | 5 |
| `F-BLOCK` | 5 |
| `F-DEVICES` | 1 |
| `F-PHANTOM` | 1 |
| `F-SESSIONS` | 1 |
| `F-CHART` | 1 |
| `F-ALERT` | 1 |
| `F-BATTERY` | 1 |
| `F-DRIVE-EMPTY` | 3 |
| `F-DRIVE-SCALE` | 3 |
| `F-DRIVE-MODE` | 3 |
| `F-CHART-DRIVE` | 3 |
| `F-DRIVE-NESTED` | 1 |
| `F-TOKEN` | 1 |
| `F-CHART-LIVE` | 1 |
| `F-WRITE-TARGET` | 3 |
| `F-WRITE-OFF` | 3 |
| `F-WRITE-CHANNEL` | 3 |
| `F-WRITE-ACK` | 3 |
| `F-WRITE-LAG` | 3 |
| `F-WRITE-UNIT` | 3 |
| `F-WRITE-ORDER` | 3 |
| `F-OFF-REARM` | 3 |
| `F-PROGRAM` | 3 |
| `F-OFFLINE` | 4 |
| `F-UNPLUG` | 4 |
| `F-SESSIONS-ALL` | 1 |
| `F-BLE-READING` | 6 |
| `F-BLE-LINK` | 6 |
| `F-BLE-DRIVE` | 6 |
| `F-ALERT-OFF` | 2 |
| `F-NOTES` | 1 |
