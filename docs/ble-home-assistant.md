# Bluetooth through Home Assistant: build an integration?

An evaluation for [issue 20](https://github.com/SDNick484/mcp-server-fireboard/issues/20), following section 14 of the
[design](specs/v1.md). **Nothing here was tried on hardware**, and no configuration was compiled. All links were read on
2026-12-30. Statements from source code are from the branch named in the link, on that day, and may change.

## Recommendation

**Do not build the integration now.** Keep the `ble` command and the MQTT discovery that `track` already has. Where an
ESP32 near the cooker would replace a Linux machine there, try an ESPHome configuration that connects by itself and
publishes to the existing topic. It looks possible with no code in this project. An integration would use proxies as
they are, pick whichever hears the FireBoard, and need no broker or FireBoard login. That does not yet justify a second
codebase that follows Home Assistant's monthly releases, for a connection that has never been tried.

What would change the answer:

- The ESPHome configuration fails on hardware, but Home Assistant holds a connection through a proxy.
- People want probe entities in Home Assistant without MQTT or a FireBoard account, and someone will maintain that.
- `F-BLE-DRIVE` or `F-BLE-LINK` fails. Then neither the integration nor any other Bluetooth route should be built.

## Comparison

| | Custom integration | `ble` command (built) | ESPHome as the client | `ble` as a Home Assistant app |
| --- | --- | --- | --- | --- |
| Radio | HA's adapters and proxies | A Linux machine's adapter | One ESP32 | The HA host's adapter |
| New code here | A lot | None | None; a documented example at most | Packaging |
| Needs an MQTT broker | No, unless it feeds `track` | Yes | Yes, to feed `track` | Yes |
| Works without `track` and the cloud | Yes | No entities (messages only) | Only with more ESPHome work | No entities (messages only) |
| Proven | No | No | No | No |
| Upkeep | Highest | Low | Low | Medium |

## Evidence

### Active connections through proxies

- A proxy must be connectable, which ESPHome on ESP32 is by default. Some proxies, such as Shelly's, only listen
  ([Home Assistant Bluetooth](https://www.home-assistant.io/connectivity/bluetooth/),
  [ESPHome proxy](https://esphome.io/components/bluetooth_proxy/)).
- **Slots, proxy:** 3 by default on ESP32, at most 9, with a warning not to exceed 5. The page also says Ethernet
  proxies can generally handle 4 reliably ([ESPHome proxy](https://esphome.io/components/bluetooth_proxy/)).
- **Slots, adapter:** Home Assistant says most CSR adapters hold 5 and most Broadcom adapters 7
  ([Home Assistant Bluetooth](https://www.home-assistant.io/connectivity/bluetooth/)). I found no BlueZ document that
  gives a number.
- **A connection held for a cook** (12 to 24 hours) uses one slot the whole time
  ([ESPHome proxy](https://esphome.io/components/bluetooth_proxy/)). On a default proxy that is one of three.
  Advertisement-only sensors need no slot. The radio is also shared: a proxy scanning with a window close to its interval
  "can starve active connections of radio time"
  ([ESPHome tracker](https://esphome.io/components/esp32_ble_tracker/)). The documentation does not say how much a held
  connection reduces what a proxy or an adapter hears from other devices.
- **Subscribing within about 21 seconds:** not settled. An integration connects, resolves services, and subscribes over
  the network. Home Assistant asks for a connection timeout of at least 10 seconds and notes that BlueZ must resolve
  services on a first connection
  ([developer documentation](https://contributors.home-assistant.io/core/integrations/bluetooth/)). Proxies cache
  services by default, which speeds later connections
  ([ESPHome proxy](https://esphome.io/components/bluetooth_proxy/)). ESPHome's own client subscribes as soon as it has
  found the services
  ([source](https://github.com/esphome/esphome/blob/release/esphome/components/ble_client/text_sensor/ble_text_sensor.cpp)).
- **MTU (messages of about 82 bytes):** the user documentation says nothing about it. The source suggests it works:
  ESPHome asks for an MTU exchange on connecting
  ([source](https://github.com/esphome/esphome/blob/release/esphome/components/esp32_ble_client/ble_client_base.cpp)),
  and ESP-IDF's own side starts at 517
  ([source](https://github.com/espressif/esp-idf/blob/master/components/bt/host/bluedroid/stack/gatt/gatt_main.c);
  the version ESPHome builds with was not checked). The result also depends on what the FireBoard accepts. BlueZ's
  `ExchangeMTU` defaults to 517 ([main.conf](https://github.com/bluez/bluez/blob/master/src/main.conf)).

### One client at a time

Recorded on one device (`HARDWARE_VALIDATION.md`, step 6): no pairing, one client held a connection for 25 minutes, it
was dropped after 21 seconds with nothing subscribed, and WiFi uploads went on meanwhile. **Not recorded:** whether a
second client can connect, whether the device still advertises while one is connected, who wins, and what the Drive fan
does. The app, the `ble` command, an integration, and an ESPHome client may therefore compete. Plan for only one of
them until this is checked. This limit applies to every column of the table.

### Upkeep

- Home Assistant releases on the first Wednesday of every month
  ([release FAQ](https://www.home-assistant.io/faq/release/)).
- The [quality scale](https://contributors.home-assistant.io/core/quality-scale/) asks for a tested config flow at
  Bronze, over 95% test coverage at Silver, and discovery at Gold. The page covers core integrations and does not say
  how custom ones are treated, so treat it as a yardstick, not a requirement.
- HACS wants one integration in a repository, all its files under `custom_components/<name>/`, a manifest with a
  version and other keys, and brand assets ([HACS](https://www.hacs.xyz/docs/publish/integration/)). So it would be a
  new repository.
- Discovery takes a `bluetooth` matcher in the manifest
  ([developer documentation](https://contributors.home-assistant.io/core/integrations/bluetooth/)). That a FireBoard
  advertises was seen, but not whether it names its service there, which a matcher could use.
- The same page asks for a new client for each connection and for retries, and recommends `bleak-retry-connector`. The
  integration would also need this project's parser, as a copy or a new shared package.
- By comparison, the `ble` command and the discovery in `track` are already written and tested against fakes.

### What the readings would be for

Two choices, not exclusive:

1. **Entities in Home Assistant only.** Independent of `track`, but beside `track` it gives two temperature entities for
   each probe, which can disagree.
2. **A feed to `<prefix>/<device key>/bluetooth/reading`**, which `track` already merges. Each reading
   goes in the FireBoard's own form, never retained, under the device key that the person gives. An integration would
   publish through Home Assistant's MQTT integration (a design idea, not checked). This needs `FIREBOARD_BLE_MERGE=1`
   and a broker user that may publish there.

If anything is built, choose 2: one entity for each probe, with the rules that `track` already has. Either way,
**Bluetooth can never control the Drive, and no Drive decision uses a Bluetooth reading.**

### Without an integration

- **The `ble` command on any small Linux machine** with BlueZ 5.55 or newer. Built, and needs nothing new.
- **A Home Assistant app** (add-ons were
  [renamed to apps in 2026.2](https://www.home-assistant.io/blog/2026/02/04/release-20262/)). Apps run only on Home
  Assistant OS ([apps](https://www.home-assistant.io/apps/)). `host_dbus` mounts the host's D-Bus read-only
  ([app configuration](https://contributors.home-assistant.io/apps/reference/configuration/)). The documentation does
  not say that this is enough for a Bluetooth client, and the app would share the adapter's slots with Home Assistant.
- **ESPHome as the client.** By the documentation and source, it can, on an ESP32:
  - [`ble_client`](https://esphome.io/components/ble_client/) connects to one address and reconnects by default, with at
    most three devices. Connections are shared with the proxy's slots
    ([`esp32_ble`](https://esphome.io/components/esp32_ble/)).
  - Use the [text sensor](https://esphome.io/components/text_sensor/ble_client/), not the number
    [sensor](https://esphome.io/components/sensor/ble_client/), which reads only the first byte unless a lambda parses
    the rest. With `notify` on, `on_notify` hands over the message as a string.
  - [`mqtt.publish`](https://esphome.io/components/mqtt/) can send that string to the topic, and does not retain by
    default. `track` ignores the extra `p` field, and the date is the FireBoard's, so the ESP32 needs no clock for it.
  - Watch for: MQTT's own discovery is on by default (turn it off, and mark the sensor internal, to avoid stray
    entities), and a node with MQTT but no native API connection must drop `api:` or set `reboot_timeout: 0s`, or it
    reboots periodically ([MQTT](https://esphome.io/components/mqtt/)).
  - Not checked: that it compiles, that it subscribes in time, that the MTU is large enough, and that the same ESP32 can
    be a proxy at once without trouble.

## Open questions

| Question | How to check |
| --- | --- |
| Can two clients connect, and does a connected FireBoard still advertise? | With one client connected, scan and connect from the app, then from a second machine. Then try the reverse order |
| Does the Drive carry on while a client is connected (`F-BLE-DRIVE`)? | Step 6 of `HARDWARE_VALIDATION.md`, before any long run |
| Does an ESPHome client subscribe in time and get whole messages? | Flash one ESP32, and watch the topic for 30 minutes and again after the FireBoard is off and on. Read the log for the MTU |
| Does it last a whole cook? | Leave it for 24 hours, count the gaps over one minute, and see how it comes back |
| Can a proxy connection from Home Assistant do the same? | Only if the ESPHome client fails: a throwaway script in a development instance, not an integration |
| What does the FireBoard advertise? | `bluetoothctl info` on its address. Keep the address and name private |

## For the owner to decide

1. Build the integration, or not. The recommendation is not.
2. Whether to try the ESPHome route, after `F-BLE-DRIVE`. If it works, add an example to the README in its own change.
3. Whether entities without `track` or a FireBoard account are a goal at all. Without that, there is little reason for
   an integration.
