# Hardware validation (FireBoard)

Nothing has been checked on hardware yet. The steps below go from reads to writes, and each one depends only on
the ones before it. Each step lists the assumptions it confirms (ids and sources in
`src/fireboard_mcp/assumptions.py`).

Drive writes stay experimental until step 3 passes. No test with a lit fire happens before steps 3 and 4 pass.

## Before you start

The detailed instructions are written when the tools they exercise exist.

## 1. Model, documented GETs, and the nested Drive log

## 2. Unplugged probe, device off, and temperature units

## 3. Drive, unlit, fan visible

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
