# OpenEpaperLink USB Bridge

A Home Assistant add-on that connects an **ESP32-H2 running OpenEPaperLink firmware** to the existing OpenEPaperLink Home Assistant integration over USB.

The bridge runs an AP-style HTTP and WebSocket service on port **8080** and communicates with the H2 through its native USB Serial/JTAG interface. The Home Assistant integration itself does not need to be modified.

<sub>Current development version: 0.2.19 — early development. Tag discovery, image delivery for supported hardware, common tag commands, and nRF52811 Newton M3 OTA firmware transfer are implemented. The OTA page runs its upload/status JavaScript correctly, honors the tag/firmware query parameters, and normalizes bytes-like firmware payloads, and splits DATA_CHUNK transfers at the radio's 4 KB block boundaries; this is not yet a complete AP replacement.</sub>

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

The add-on listens on all container interfaces and publishes TCP port 8080. Do not configure the integration to connect to the ESP32-H2 USB device path; it connects to the bridge over the network. The add-on web interface is also available through Home Assistant Ingress: use **Open Web UI** on the add-on page or enable its **OpenEpaperLink** sidebar panel. The existing port 8080 mapping remains available for the OpenEPaperLink integration.

## What is implemented

- Home Assistant add-on repository metadata and add-on packaging.
- Selectable USB serial device using the Supervisor device selector.
- USB serial reconnect loop.
- ASCII radio negotiation (`RDY?`, `NFO?`, `FRM1`) and switch to protocol-v2 framing.
- COBS framing and CRC-16/CCITT-FALSE validation.
- Protocol-v2 HELLO, heartbeat, ACK/NAK handling and retransmission.
- Decoding of STATUS, full and short CHECKIN, DATA_NEEDED, BLOCK_SERVED, transfer and tag-return events.
- Tag database fields populated from the tag's 21-byte `AvailDataReq`, including hardware type, firmware version, battery, temperature, signal quality, channel and wake-up reason.
- AP-compatible tag database pagination (`/get_db?pos=...`) and persistent tag inventory.
- AP-facing HTTP endpoints used by py-oepl and the official Home Assistant integration: `/`, `/sysinfo`, `/get_ap_config`, `/get_wifi_config`, `/get_ssid_list`, `/get_db`, `/tagtypes/{HWTYPE}.json`, `/current/{MAC}.raw`, `/save_apcfg`, `/save_cfg`, `/save_wifi_config`, `/backup_db`, `/restore_db`, `/reboot`, `/tag_cmd`, `/led_flash`, and `/imgupload`. Tag-type definitions are fetched from the official OpenEPaperLink repository and cached persistently. Wi-Fi scan/configuration endpoints return the correct unsupported response because the ESP32-H2 has no Wi-Fi hardware.
- AP-facing WebSocket endpoint `/ws`, including periodic system status, tag check-in updates and transfer-complete notifications.
- H2 channel/power/LED configuration and cancel-pending support.
- Tag commands: clear pending, refresh the last delivered image, reboot tag, scan, reset settings, deep sleep and LED flash patterns.
- Home Assistant Ingress web UI, with an add-on **Open Web UI** button and optional sidebar panel.
- Tag OTA firmware updates through `http://<HA-host>:8080/firmware`: the bridge resolves each discovered tag's `hwType` against the official OpenEPaperLink `tagotaversions.json`, defaults to the latest mapped OTA binary, offers older matching binaries still present upstream, downloads and validates the selected image server-side, and queues it for the tag. Manual binary upload remains available as an advanced fallback.
- Multipart JPEG upload, OEPL image conversion, pending scheduling and DATA_CHUNK transfer.
- Four-chunk DATA_CHUNK window, 240-byte chunk alignment restarted at every 4 KB block boundary, and on-demand DATA_NEEDED block serving.
- Persistent prepared-image storage under the add-on's `/data/images` directory and persistent AP/tag configuration.
- AP-compatible `/current/{MAC}.raw` endpoint serving the last successfully delivered image to the Home Assistant image entity; queued images are not reported as current until the tag transfer completes.
- Reapply saved H2 radio settings after USB reconnects and restore interrupted pending image transfers when the tag checks in again.
- Initial image-conversion profiles for Solum M3 5.85-inch BWR (`hwType 0x41`) and BW (`hwType 0x42`) displays.

## Important limitations in 0.2.19

This release is still an integration-development build:

- Image conversion currently supports only `hwType 0x41` (Solum M3 5.85-inch BWR) and `hwType 0x42` (Solum M3 5.85-inch BW). Other hardware types return HTTP 501 rather than receiving a potentially incompatible image.
- The H2 CHECKIN provides the core tag metadata, but not every field maintained by a full AP (for example, complete display configuration, all hardware capabilities, and the AP's full content-manager state).
- `/reboot` for the AP is not implemented because protocol v2 currently has no H2 radio reset command. Tag reboot is supported separately through `/tag_cmd`.
- AP configuration keys are persisted and exposed to the integration. Only settings supported by the H2 radio (channel, transmit power, lock and LED brightness) are applied to the radio; Wi-Fi, TFT, sub-GHz and other S3/C6-specific options have no effect.
- Full compatibility with every entity and service in the existing integration has not been demonstrated.
- Tag OTA uses the official hardware-type-to-firmware mapping from OpenEPaperLink. The updater only offers versioned `.bin` files matching the selected tag's mapped firmware type and validates the downloaded image before queueing. The advanced manual upload path retains the nRF52811 application-vector checks and rejects full-flash images. Upload one tag at a time and verify the tag reports its new firmware version after reboot.
- OTA transfer is queued until the tag checks in; it is not an immediate push. The status changes to `completed` when the tag reports a different firmware version after reboot. If it returns with the same version, status is `returned_same_version`: the tag came back, but the bridge cannot prove that the running image changed.

Unsupported operations return an explicit HTTP error instead of silently reporting success.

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
