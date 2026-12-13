# ha-currentlink: TP-Link Powerline – PG (G.hn)

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/default)
[![GitHub Release](https://img.shields.io/badge/release-v0.2.0-blue.svg)](https://github.com/petrouv/ha-currentlink/releases)
[![Home Assistant](https://img.shields.io/badge/home--assistant-2024.11+-green.svg)](https://www.home-assistant.io/)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=petrouv&repository=ha-currentlink&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=currentlink)

A custom Home Assistant integration for **TP-Link Powerline – PG (G.hn)** adapters (including the TP-Link PG2400P G.hn Wave-2 kit).

This integration interfaces directly with the adapter's local web administration service using authenticated HTTP/AJAX protocol reverse-engineering. It unlocks 20 internal telemetry metrics—including physical line attenuation, estimated wire length, PHY link rates, block error rate (BLER), retransmission rate, and per-peer connection diagnostics—along with full local device control and Home Assistant diagnostics export.

---

## Features

- **100% Local Polling**: Direct communication with the adapter over your local network. No cloud accounts, external internet access, or proprietary apps required.
- **Rich Line Telemetry**: Exposes hidden ITU-T G.hn Wave-2 parameters:
  - Physical Link PHY RX / TX rates (up to 2400 Mbps)
  - Estimated line throughput and payload data rates
  - Average channel attenuation (dB) and estimated wire length (meters)
  - Packet error rate (BLER %) and LLC retransmission rate (%)
  - Interface error counters and packet/byte throughput metrics
- **Dynamic Peer Topology**: Automatically discovers all active Powerline nodes in your domain and dynamically creates peer-specific link metrics for each remote adapter.
- **Port Speed Sensing**: Real-time diagnostic sensing of the dual physical RJ45 Gigabit Ethernet ports (Disconnected, 100M Full, 1000M Full).
- **Comprehensive Controls**:
  - Front-panel LED indicator toggle (`switch.led`)
  - Automatic VDSL interference mitigation switch (`switch.automatic_compatibility`)
  - The adapter's own scheduled reboot: on/off (`switch.reboot_schedule`) and time of day (`time.reboot_time`)
  - Radio PHY mode selector (`select.phy_mode`: MIMO vs. SISO)
  - VDSL coexistence profile selector (`select.vdsl_compatibility_mode`: Full Power, VDSL 17a, VDSL 35b)
  - Quality of Service (QoS) priority selector (`select.qos_mode`: Fair, Gaming, Streaming, Voice)
  - Device restart command (`button.reboot`)
- **Seamless Setup & Options**: Full Home Assistant UI Config Flow with re-authentication and adjustable scan interval (30 to 3600 seconds, default 300).
- **Diagnostics Support**: Native Home Assistant diagnostics export (`async_get_config_entry_diagnostics`) with automatic redaction of sensitive credentials, tokens, IP, and MAC addresses.

---

## Supported Hardware & Compatibility

> **Verification Notice**: This integration is currently tested and verified exclusively on **TP-Link PG2400P** (hardware revision **v1.0**, firmware **1.1.0 Build 20250710 Rel.56841** / `1.1.0 Build 20250710 (HW v1.0)`).
>
> Support for other TP-Link G.hn models (e.g. PGW2440, PG1200, etc.) is planned and contributions/testing from the community are welcomed via GitHub issues and pull requests, but guaranteed verification currently applies to PG2400P.

- **TP-Link PG2400P** (KIT / Single units)
  - ITU-T G.hn Wave-2 Powerline Standard (G.9960 / G.9962 / G.9963)
  - 2x Gigabit Ethernet Ports
  - Pass-through AC power socket with noise filtering
  - Verified hardware: v1.0
  - Verified firmware: `1.1.0 Build 20250710 Rel.56841`

---

## Prerequisites

- Home Assistant **2024.11.0** or newer.
- TP-Link PG2400P adapter reachable on your local network by IPv4 address or local DNS hostname.
- Web administration password of the adapter.

---

## Installation

### Method 1: Via Marketplace / HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=petrouv&repository=ha-currentlink&category=integration)

1. Click the **Open repository in HACS** button above, or navigate to **Settings** -> **Marketplace** (or **HACS** -> **Integrations** on Home Assistant 2026.10 and older).
2. Click the three dots in the top right corner and select **Custom repositories**.
3. Enter the repository URL: `https://github.com/petrouv/ha-currentlink`
4. Select category: **Integration**.
5. Click **Add**, locate **TP-Link Powerline – PG (G.hn)**, and click **Download**.
6. Restart Home Assistant.

### Method 2: Manual Installation

1. Download the latest release archive or clone this repository (`ha-currentlink`).
2. Copy the `custom_components/currentlink` folder into your Home Assistant configuration directory under `config/custom_components/`:
   ```text
   config/
   └── custom_components/
       └── currentlink/
           ├── __init__.py
           ├── manifest.json
           ├── diagnostics.py
           ├── icons.json
           ├── ...
   ```
3. Restart Home Assistant.

---

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=currentlink)

1. Click the **Add Integration** button above, or navigate to **Settings** -> **Devices & Services** -> **Add Integration**.
2. Search for **TP-Link Powerline – PG (G.hn)** and select it.
3. Enter the adapter's details:
   - **Host / IP address**: The local IPv4 address (e.g., `192.0.2.10`) or hostname (e.g., `plc-main.local`).
   - **Password**: The web administration password for the device.
4. Click **Submit**. Home Assistant will authenticate, discover device information, and create your entities.

### Integration Options

To adjust the polling frequency:
1. Navigate to **Settings** -> **Devices & Services**.
2. Click **Configure** on the **TP-Link Powerline – PG (G.hn)** card.
3. Adjust the **Polling interval (seconds)** (default is 300 seconds; minimum is 30 seconds, maximum is 3600 seconds).

### Polling cost and adapter lifetime

Every poll is a set of HTTP requests to the adapter's small web daemon, and the budget is not unlimited: firmware `1.1.0 Build 20250710` reboots the adapter after roughly **9 600 HTTP requests**. The request counter only resets on a reboot, so a short polling interval makes the adapter restart on its own (a few minutes of lost data each time).

The integration polls in two tiers to keep the cost low:

- **Fast tier (every poll):** 2 GET requests — the live link counters and the peer table.
- **Slow tier (once an hour, and right after the integration detects an adapter reboot):** static values such as firmware, MAC addresses, port status, LED state, the reboot schedule and column descriptions — about 6 extra requests.

The first poll after start-up reads everything (about 21 requests). Only data needed by **enabled** entities is requested, so disabling entities you do not use can remove whole requests from every poll.

Approximate time until the request limit is reached (2 requests per poll + ~6 per hour):

| Polling interval | Requests per day | Lifetime without scheduled reboot | With a daily reboot |
|---|---|---|---|
| 30 s | ~5 900 | ~1.6 days | fine (~60% of the limit) |
| 60 s | ~3 000 | ~3.2 days | fine |
| 120 s | ~1 600 | ~6 days | fine |
| 300 s (default) | ~700 | ~14 days | fine |

**Recommendation:** enable the adapter's own scheduled reboot, every day, at night (for example 04:00). Use the *Scheduled reboot* switch and the *Scheduled reboot time* entity of this integration, or the adapter's web interface (System → Reboot → Reboot Schedule). It requires working NTP time (System → Time Settings); the `ntp_synchronized` attribute of the switch shows whether the clock is synchronized. Writing the schedule from Home Assistant has been verified against a real adapter (firmware 1.1.0 Build 20250710): the change was accepted and read back unchanged. This resets the request counter before it reaches the limit. An open adapter web page also spends requests (about 1 GET every 10 seconds on the status tab), so close it when you are done.

The *Requests since adapter boot* sensor counts the requests this integration has sent since the adapter's last detected reboot; its attributes show the ~9 600 limit and the share used. The time before Home Assistant started is estimated from the adapter's uptime and the polling interval (the adapter reports uptime modulo one day, so the integration remembers each adapter's boot moment in Home Assistant's storage and survives restarts); the adapter's own web interface is not counted, so the figure is still a lower bound. If the integration is first set up while an adapter has already been up for days, the whole days are unknown and the figure stays understated until the adapter's next reboot.

The retransmission rate and Receive BLER are shares of block counters over a window of at least 5 minutes (see their `window_seconds` attribute), because shares over a single 30-second interval are noisy and biased low.

### Note on "Estimated throughput"

The *Estimated throughput* sensor is the adapter's estimate of the line capacity. It is neither the PHY rate of the link nor the actual traffic; for real traffic use the transmit/receive throughput sensors.

---

## Lovelace Dashboard Example

Below is a complete Lovelace Dashboard YAML example featuring modern **Tile cards**, a **conditional warning banner** when the Powerline link is disconnected, and a **telemetry speed graph**:

```yaml
type: vertical-stack
cards:
  # Warning banner displayed only when powerline link is offline
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.plc_main_powerline_link
        state: "off"
    card:
      type: markdown
      content: >
        ### ⚠️ Powerline Link Disconnected
        The G.hn link between adapters is currently down. Check physical power connections.

  # Primary device status tile cards
  - type: horizontal-stack
    cards:
      - type: tile
        entity: binary_sensor.plc_main_powerline_link
        name: G.hn Link
      - type: tile
        entity: sensor.plc_main_estimated_throughput
        name: Est. throughput

  - type: horizontal-stack
    cards:
      - type: tile
        entity: sensor.plc_main_phy_receive_rate
        name: PHY RX Rate
      - type: tile
        entity: sensor.plc_main_phy_transmit_rate
        name: PHY TX Rate

  - type: horizontal-stack
    cards:
      - type: tile
        entity: sensor.plc_main_line_attenuation
        name: Attenuation
      - type: tile
        entity: sensor.plc_main_estimated_wire_length
        name: Wire Length

  # Ethernet port states
  - type: horizontal-stack
    cards:
      - type: tile
        entity: sensor.plc_main_ethernet_port_1_speed
        name: Port 1
      - type: tile
        entity: sensor.plc_main_ethernet_port_2_speed
        name: Port 2

  # Hardware controls
  - type: horizontal-stack
    cards:
      - type: tile
        entity: switch.plc_main_led_indicators
        name: Front LEDs
      - type: tile
        entity: switch.plc_main_automatic_compatibility
        name: Auto VDSL

  # Live throughput history graph
  - type: history-graph
    title: Powerline Throughput (Last 24h)
    hours_to_show: 24
    entities:
      - entity: sensor.plc_main_estimated_throughput
        name: Estimated throughput (Mbps)
      - entity: sensor.plc_main_receive_throughput
        name: RX Throughput (Mbps)
      - entity: sensor.plc_main_transmit_throughput
        name: TX Throughput (Mbps)
```

---

## Entities Provided

### Sensors

| Entity Key | Name | Device Class | Unit | Category |
| :--- | :--- | :--- | :--- | :--- |
| `port1_speed` | Ethernet port 1 speed | `enum` | — | Diagnostic |
| `port2_speed` | Ethernet port 2 speed | `enum` | — | Diagnostic |
| `uptime` | Uptime | `timestamp` | — | Diagnostic |
| `attenuation` | Line attenuation | `signal_strength` | `dB` | Diagnostic |
| `wire_length` | Estimated wire length | `distance` | `m` | Diagnostic |
| `throughput` | Estimated throughput | `data_rate` | `Mbit/s` | Primary |
| `retransmission_rate` | Retransmission rate (over a 5-minute window) | — | `%` | Diagnostic |
| `receive_bler` | Receive BLER (over a 5-minute window) | — | `%` | Diagnostic |
| `throughput_tx` | Transmit throughput | `data_rate` | `Mbit/s` | Diagnostic |
| `throughput_rx` | Receive throughput | `data_rate` | `Mbit/s` | Diagnostic |
| `bytes_tx` | Transmit bytes | `data_size` | `B` | Diagnostic |
| `bytes_rx` | Receive bytes | `data_size` | `B` | Diagnostic |
| `pkts_tx` | Transmit packets | — | `pkts` | Diagnostic |
| `pkts_rx` | Receive packets | — | `pkts` | Diagnostic |
| `blocks_tx` | G.9962 TX blocks | — | `blocks` | Diagnostic |
| `blocks_rx` | G.9962 RX blocks | — | `blocks` | Diagnostic |
| `blocks_rtx` | G.9962 RTX blocks | — | `blocks` | Diagnostic |
| `blocks_error_rx` | G.9962 RX error blocks | — | `blocks` | Diagnostic |
| `channel_adaptations` | Channel adaptations | — | `events` | Diagnostic |
| `master_losses` | Domain master losses | — | `losses` | Diagnostic |
| `requests_since_boot` | Requests since adapter boot | — | `requests` | Diagnostic |
| `ethernet_errors` | Ethernet interface errors | — | `errors` | Diagnostic |
| `qos_discarded_pkts` | QoS discarded packets | — | `pkts` | Diagnostic |
| `llc_errors` | LLC errors | — | `errors` | Diagnostic |
| `active_peers` | Active peers | — | `peers` | Primary |
| `phy_mode` | PHY mode | — | — | Diagnostic |
| `compatibility_mode` | VDSL compatibility mode | — | — | Diagnostic |
| `qos_mode` | QoS mode | — | — | Diagnostic |
| `tx_rate` | PHY transmit rate (per peer) | `data_rate` | `Mbit/s` | Peer Sensor |
| `rx_rate` | PHY receive rate (per peer) | `data_rate` | `Mbit/s` | Peer Sensor |

### Binary Sensors

| Entity Key | Name | Device Class | Description |
| :--- | :--- | :--- | :--- |
| `plc_link` | Powerline link | `connectivity` | Active when at least one remote peer is linked |
| `power_saving` | Power saving | `power` | Active during LAN/traffic power-saving standby |
| `xdsl_mitigation` | xDSL interference mitigation | — | Diagnostic indicator for VDSL notch mitigation |

### Controls

| Entity Key | Type | Name | Description |
| :--- | :--- | :--- | :--- |
| `led` | `switch` | LED indicators | Turn front panel status LEDs on or off |
| `automatic_compatibility` | `switch` | Automatic compatibility | Toggle automatic VDSL coexistence mitigation |
| `reboot_schedule` | `switch` | Scheduled reboot | Turn the adapter's own scheduled reboot on or off; attributes show the repeat mode, time and NTP status |
| `reboot_time` | `time` | Scheduled reboot time | Time of day of the scheduled reboot (adapter local time) |
| `phy_mode` | `select` | PHY mode | Switch between `MIMO` and `SISO` operation |
| `vdsl_compatibility_mode` | `select` | VDSL compatibility mode | Choose VDSL notch profile (`Full Power`, `VDSL 17a`, `VDSL 35b`) |
| `qos_mode` | `select` | QoS mode | Select QoS priority profile (`Fair`, `Gaming`, `Streaming`, `Voice`) |
| `reboot` | `button` | Reboot | Issue a soft restart command to the adapter |

---

## Troubleshooting

- **Invalid Password (Error `006`)**: Double-check the web administration password. If you recently changed it, use the **Re-authenticate** option in Home Assistant.
- **Session Warmup (Error `004`)**: The TP-Link PG2400P web daemon occasionally returns error `004` during cold boot or when a previous session is cleared. The client automatically handles retry and token re-acquisition.
- **Cannot Connect**: Ensure the adapter has a static or DHCP-reserved IP address. Powerline adapters may take 30–60 seconds after a power outage to re-establish the G.hn link and DHCP lease.

---

## Credits & Acknowledgments

- Based on reverse-engineering work by **[@MikeeI](https://github.com/MikeeI)**: [https://github.com/MikeeI/tp-link-pg2400p-reverse-engineering](https://github.com/MikeeI/tp-link-pg2400p-reverse-engineering) as the source of truth for the API structure, G.hn Wave-2 telemetry, and communication protocol.
- Inspired by the Home Assistant community and related Powerline projects including [ha-tplink-powerline](https://github.com/crivabene/ha-tplink-powerline).

---

## License

This project is licensed under the MIT License.
