# OpenEpaperLink USB Bridge

A Home Assistant add-on that connects an **ESP32-H2 running OpenEPaperLink firmware** to the existing OpenEPaperLink Home Assistant integration over USB.

The bridge runs an AP-style HTTP and WebSocket service on port **8080** and communicates with the H2 through its native USB Serial/JTAG interface. The Home Assistant integration itself does not need to be modified.

<sub>Current release: 0.1.0 — early development. This is a working protocol/API foundation, not yet a complete AP replacement.</sub>

## Install

1. In Home Assistant, open **Settings → Add-ons → Add-on Store**.
2. Open the menu in the top-right and choose **Repositories**.
3. Add this repository:
   `https://github.com/MrMitch667/OpenEpaperLink-USB-Bridge`
4. Find **OpenEpaperLink USB Bridge** and install it.
5. Connect the ESP32-H2 to the Home Assistant host over USB.
6. In the add-on **Configuration**, select the ESP32-H2 device. Prefer the stable `/dev/serial/by-id/...` entry.
7. Start the add-on and inspect its log. A successful radio connection should report the H2 MAC, firmware version and cache size.
8. Add the existing **OpenEPaperLink** integration in Home Assistant. Enter the Home Assistant host address with port `:8080`, for example `192.168.1.20:8080`.

The add-on listens on all container interfaces and publishes TCP port 8080. Do not configure the integration to connect to the ESP32-H2 USB device path; it connects to the bridge over the network.

## What is implemented

- Home Assistant add-on repository metadata and add-on packaging.
- Selectable USB serial device using the Supervisor device selector.
- USB serial reconnect loop.
- ASCII radio negotiation (`RDY?`, `NFO?`, `FRM1`) and switch to protocol-v2 framing.
- COBS framing and CRC-16/CCITT-FALSE validation.
- Protocol-v2 HELLO, heartbeat, ACK/NAK handling and retransmission.
- Decoding of STATUS, CHECKIN, DATA_NEEDED, BLOCK_SERVED, transfer and tag-return events.
- AP-facing HTTP endpoints: `/`, `/sysinfo`, `/get_ap_config`, `/get_db`, `/save_apcfg`, `/tag_cmd`.
- AP-facing WebSocket endpoint `/ws`, including periodic system status and tag check-in updates.
- H2 channel/power/LED configuration message support and cancel-pending support.
- Host-side helpers for SET_PENDING and DATA_CHUNK transfer of already-prepared tag-format data.

## Important limitations in 0.1.0

This release is **not yet feature-complete** and should be treated as an integration-development build:

- **Image uploads are not implemented.** `POST /imgupload` deliberately returns HTTP 501. The bridge does not yet convert the integration's uploaded JPEG into the binary image format expected by tags, schedule the pending update, or serve DATA_NEEDED blocks. It will not report a false successful upload.
- The current H2 CHECKIN message does not contain the full AP tag database record. The bridge can expose the MAC and signal information from a check-in, but battery, hardware type, dimensions, tag configuration and other metadata remain unknown until the firmware protocol provides them or a compatible metadata source is implemented.
- Reboot, per-tag LED flash and most AP tag commands are not implemented by the current H2 USB protocol and return HTTP 501.
- Full compatibility with all entities and services in the existing integration has not been demonstrated.
- Physical USB/H2 and Home Assistant end-to-end testing has not yet been completed.

The API intentionally implements only behavior that can be represented by the current firmware protocol. Unsupported operations return an explicit error instead of silently succeeding.

## Architecture

```text
Home Assistant
  └─ Existing OpenEPaperLink integration
       └─ HTTP + WebSocket :8080
            └─ OpenEpaperLink USB Bridge add-on
                 └─ USB Serial/JTAG
                      └─ ESP32-H2 OpenEPaperLink firmware
                           └─ OpenEPaperLink tags
```

The H2 remains responsible for radio timing, tag check-ins and its local block cache. The bridge owns USB protocol handling and the AP-facing network API.

## Configuration

| Option | Default | Description |
| --- | --- | --- |
| USB device | Required | Select the ESP32-H2 serial device in the add-on UI |
| Baud rate | 2000000 | Protocol-v2 serial baud setting after negotiation |
| Log level | info | Add-on log verbosity |

The add-on uses the selected device mapping rather than granting the container unrestricted USB access. Use the `/dev/serial/by-id/` path when available.

## Development

From `open_epaperlink_usb_bridge/`:

```sh
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
python3 -m compileall -q bridge
```

Protocol framing and message definitions are implemented in `bridge/protocol.py`; USB negotiation and reliable transport are in `bridge/serial_link.py`; the AP-facing server is in `bridge/server.py`.

## Related projects

- [OpenEpaperLink firmware](https://github.com/MrMitch667/OpenEpaperLink)
- [H2 USB Home Assistant firmware branch](https://github.com/MrMitch667/OpenEpaperLink/tree/feature/h2-usb-homeassistant)
- [Existing Home Assistant integration](https://github.com/MrMitch667/Home_Assistant_Integration)
- [Radio protocol v2 design](https://github.com/MrMitch667/OpenEpaperLink/blob/feature/h2-usb-homeassistant/docs/design/radio-protocol-v2.md)

## Compatibility principle

Keep the existing Home Assistant integration unchanged. Extend the bridge and, where necessary, the H2 protocol to supply the AP behavior that the integration expects. Do not claim full AP compatibility until image upload, pending scheduling, block delivery, tag metadata and the complete integration service set have been tested against real hardware.
