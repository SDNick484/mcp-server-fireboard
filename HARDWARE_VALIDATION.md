# Hardware validation (FireBoard)

Nothing has been checked on hardware yet. The steps below go from reads to writes, and each one depends only on
the ones before it. Each step lists the assumptions it confirms (ids and sources in
`src/fireboard_mcp/assumptions.py`).

Drive writes stay experimental until step 3 passes. No test with a lit fire happens before steps 3 and 4 pass.

## Before you start

The detailed instructions are written when the tools they exercise exist.

## 1. Model, documented GETs, and the nested Drive log

- `F-DEVICES`: save `devices.json` and compare its field names and time format with what `parse.py` reads.
- `F-PHANTOM`: count the channel records, and see that those past `channel_count` or repeated are dead.
- `F-SESSIONS`: save `sessions.json` during a cook and after it, and check the field names and what `device_ids` holds. Leave one cook running for over 24 hours: the first session gets an `end_time`, the second starts on the same device within 10 minutes of it, and the first one's chart holds its whole day. Compare the number of sessions in the list with the app: none is missing, however old.
- `F-CHART`: save one chart, check the field names, and see whether `channel_id` is the channel number.
- `F-ALERT`: set an alert in the app, and find it and its unit on the channel in `devices.json`.
- `F-BATTERY`: compare `last_battery_reading` with the battery level the app shows.
- `F-DRIVE-NESTED`: with the Drive running, fetch `devices.json` and `drivelog.json` within a few seconds of each other, three times, a minute apart. The two `created` times are within 20 seconds of each other, and `last_drivelog` is never missing.
- `F-TOKEN`: write down the date of the login, and keep using that token. It is wrong if a call answers `auth_failed` when nobody changed the password, logged out everywhere, or logged in again. Note how many days it lasted, and whether a second `login` ends the first token.

## 2. Unplugged probe, device off, and temperature units

## 3. Drive, unlit, fan visible

- `F-DRIVE-EMPTY`: save the Drive log with the Drive off, idle, and running.
- `F-DRIVE-SCALE`: compare `driveper` with the output the device shows.
- `F-DRIVE-MODE`: record `modetype` from both endpoints in each mode, and the names of the other Drive log fields.
- `F-CHART-DRIVE`: save a chart with `drive=1`, and see what marks the Drive series.

### The writes

Nothing is lit in this step. Take the fan off the cooker and lay it on a table, where you can see it turn and reach its
plug. In place of a fire, put the metal tips of two probes, on channels 1 and 2, in a mug of hot water: at 120 F or
more, a `kettle` profile allows every target below, up to 190 F, and the fan runs because the water is colder than that.
Refill the mug when it cools. Set the device to Fahrenheit, set `FIREBOARD_ALLOW_WRITES=1`, and stop everything else that calls
FireBoard. If the fan does something you did not ask for, unplug it, and write down what the device showed.

For each item, note the tool's whole result, what the device's screen showed, and what the fan did.

- `F-WRITE-TARGET`: set 180 F on the device, wait a minute, and ask `fireboard_set_drive_target` for 185 F with the profile on the channel that the Drive follows. Confirmed: the screen shows 185 F and the fan runs. Refuted: any other setpoint, a fixed fan speed, or no change after 2 minutes.
- `F-WRITE-OFF`: with the fan running, call `fireboard_drive_off`. Confirmed: the fan stops within a minute, and the screen shows the Drive as off or a setpoint of 0. Refuted: the fan still turns after a minute, or starts again. Unplug it then, and use neither tool until that is understood.
- `F-WRITE-CHANNEL`: with the Drive on channel 1 at 180 F, change the profile to channel 2, restart the server, and ask for 185 F. Confirmed: the screen shows channel 2 as the control channel before the setpoint changes, and the result is `confirmed` with `channel_command_sent`. Refuted: the channel stays, or the command changed the setpoint or the fan speed too. Repeat it after `fireboard_drive_off`: if the result is `channel_unverified`, an idle Drive reports no channel, and the first target of a cook has to be set by hand.
- `F-WRITE-ACK`: with 185 F in force, turn the device's WiFi off, and within a minute ask for 180 F. Confirmed: the result is `sent_unconfirmed` and the screen keeps the old setpoint, so accepted did not mean applied. Refuted: the result is `refused` with `rejected`, so FireBoard knows whether the device took it. Turn WiFi on again, watch for 5 minutes whether the target is applied late, and note it. Then turn the fan off.
- `F-WRITE-LAG`: ask for 180 F, 185 F, and 190 F, 5 minutes apart. Confirmed: all three are `confirmed`. Refuted: one is `sent_unconfirmed` while the screen already shows the target; then ask for the status every 20 seconds, and note after how long it shows.
- `F-WRITE-ORDER`: with 180 F in force, ask for 185 F, and call `fireboard_drive_off` from a second terminal as soon as the first one reports "Sending the target". Do it five times, with 180 F in force again before each. Confirmed: the fan is off a minute later every time. Refuted: the screen shows 185 F after an off, even once. Turn the Drive off on the device then, and use neither tool until that is understood.
- `F-OFF-REARM`: with 180 F in force and the fan running, call `fireboard_drive_off`. Watch for 10 minutes with the probe under 180 F, then pull the control probe and put it back, then turn the device off and on. Confirmed: the fan never starts, and the old setpoint is not in force after any of these. Refuted: it is, after one of them; note which.
- `F-PROGRAM`: in the FireBoard app, start a Drive Program with two steps, 180 F for 10 minutes and then 200 F. After 2 minutes ask for 190 F. Confirmed: the screen shows 190 F, and it is still in force 15 minutes later. Refuted: the program puts its own setpoint back, at once or at its next step, or the target is not taken. End with `fireboard_drive_off`, and note whether the program starts the fan again.
- `F-WRITE-UNIT`: do this one last. The tool refuses a device set to Celsius, so this command is sent by hand. Turn the fan off, set the device to Celsius, unplug the fan, and send a setpoint of 180 with the commands below. Confirmed: the screen shows 180 C. Refuted: it shows 82 C, so a setpoint is always in Fahrenheit. Send it again with a setpoint of 0, see that the screen shows the Drive as off, set the device back to Fahrenheit, and only then plug the fan in.

```sh
# UUID: the device's uuid in the devices.json saved in step 1. The token stays out of the process list.
umask 077
printf 'Authorization: Token %s\n' "$(cat "${XDG_CONFIG_HOME:-$HOME/.config}/mcp-server-fireboard/token")" > auth.txt
curl -sS -H @auth.txt -H 'Content-Type: application/json' \
  -d '{"topic": "device", "payload": {"request_type": "control", "t": "fan", "setpoint": "180"}}' \
  "https://fireboard.io/api/v1/devices/$UUID/mq.json"
rm auth.txt
```

When all of these pass, take "Experimental" out of the two descriptions in `src/fireboard_mcp/toolsets/drive.py`, and out
of the README.

## 4. Unlit, fan running: WiFi off and control probe pulled

Nothing is lit here either: the fan on the table and the probes in hot water, as in step 3. Start each item with a
target of 180 F in force, water under that, and the fan running.

- `F-OFFLINE`: turn the device's WiFi off, and watch for 10 minutes. Then put the control probe in boiling water. Confirmed: the fan keeps running, and stops when the probe is above 180 F. Refuted: it stops when WiFi drops, or keeps running with the probe above 180 F. Before turning WiFi on again, put the probe back in colder water and call `fireboard_drive_off`. The fan should keep running, and the result must not be `confirmed`. Turn the Drive off on the device, and write down the buttons that did it: that is what a person needs when the server cannot reach the device.
- `F-UNPLUG`: pull the control probe out of the device. Confirmed: the fan stops, and stays off for 5 minutes; note after how many seconds it stopped. Refuted: it keeps running or speeds up. Put the probe back, and note whether the fan starts again by itself. End with `fireboard_drive_off`.

## 5. What counts toward the call limit

- `F-LIMIT-ALL`: with nothing else calling, make 17 calls in 5 minutes, one of them a login and one a write. The 18th gets a 429.
- `F-LIMIT-APP`: use the FireBoard app on the same network for 5 minutes, then make 17 calls. None of them gets a 429.
- `F-BLOCK`: after a 429, make one call each minute, and note when one is accepted. Repeat with no calls for 5 minutes, and compare.

## 6. Bluetooth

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
