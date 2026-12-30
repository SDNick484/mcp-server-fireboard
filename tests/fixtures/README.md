# Fixtures

Every file is written by hand, holds its origin in `_source`, and the body FireBoard would send in `payload`.
A real FireBoard 2 Drive (2026-12-25) sent the same field names for devices, a live session, and its chart, among many
more. No Drive log with anything in it has been seen on hardware. Nothing is copied from another project.

| File | What it is for |
| --- | --- |
| `chart_channel_ids.json` | a chart with `channel_id` |
| `chart_drive.json` | a chart with a Drive series |
| `chart_no_channel_ids.json` | a chart without it |
| `devices_celsius.json` | one device in C |
| `devices_leftovers.json` | 165 leftover channels and a repeat |
| `devices_nulls.json` | null and missing fields |
| `devices_secrets.json` | marker secrets everywhere the parser must not look |
| `devices_six_f.json` | six channels in F, a Drive, a battery, and alerts |
| `drivelog_empty.json` | the `{}` Drive log |
| `drivelog_int_mode.json` | a mode as an integer, and output above 1 |
| `drivelog_string_mode.json` | a mode as a string |
| `session_notes.json` | one session's detail, with a note |
| `sessions_numeric_ids.json` | sessions that name devices by number |
| `sessions_uuids.json` | sessions that name devices by UUID |
