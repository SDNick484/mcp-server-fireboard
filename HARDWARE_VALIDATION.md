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

## 4. Unlit, fan running: WiFi off and control probe pulled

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
