# OpenEpaperLink USB Bridge

A Home Assistant add-on that connects an **ESP32-H2 running OpenEPaperLink firmware** to the existing OpenEPaperLink Home Assistant integration over USB.

The goal is to let the original integration use the H2 as though it were talking to a regular network-connected OpenEPaperLink access point (AP). The add-on will provide the AP-compatible HTTP and WebSocket interface while communicating with the H2 over its native USB Serial/JTAG connection.

> **Project status: initial repository / design stage.**
>
> The bridge is not implemented yet. This repository currently documents the intended architecture and project direction. Do not expect a working add-on or a compatible AP endpoint from this revision.

## Why this project exists

The ESP32-H2 can provide the OpenEPaperLink radio functionality, but it does not provide the same network AP interface as the ESP32-S3 AP firmware. The existing Home Assistant integration expects to communicate with an AP over HTTP and WebSocket; it does not directly speak the H2 USB protocol.

Rather than changing or replacing the existing integration, this project puts a small bridge between the integration and the H2:

- The existing OpenEPaperLink integration remains responsible for Home Assistant entities, services, configuration and display management.
- This add-on owns the USB serial connection and implements the AP-facing network interface expected by the existing integration.
- The ESP32-H2 continues to handle radio communication, tag check-ins, its local block cache and timing-sensitive radio work.

## Intended architecture

```text
                  Home Assistant
                         |
             Existing OpenEPaperLink
                  integration
                         |
                  HTTP + WebSocket
                         |
             OpenEpaperLink USB Bridge
                  Home Assistant
                      add-on
                         |
                USB Serial/JTAG
                         |
                   ESP32-H2
                         |
               OpenEPaperLink tags
```

The add-on is intended to expose an HTTP API and WebSocket endpoint compatible with the existing AP interface. The initial proposed listener port is **8080**, allowing the existing integration to be configured with the bridge host and port (for example, `192.168.1.20:8080`) without occupying Home Assistant's normal HTTP port.

The exact API compatibility, endpoint behavior and discovery mechanism must be verified against the current integration and AP firmware before the bridge can be considered compatible.

## Responsibilities

### ESP32-H2 firmware

The H2 should retain the work that needs to happen close to the radio:

- OpenEPaperLink radio communication with tags.
- Tag check-in handling and time-sensitive responses.
- Local block/image cache.
- Serving cached blocks to tags.
- Reporting tag events and requesting missing data from the host over USB.

### Bridge add-on

The add-on will provide the host-side AP behavior:

- Open and maintain the USB Serial/JTAG connection to the H2.
- Implement the host side of the H2 USB protocol.
- Track AP state and tag information received from the H2.
- Handle requests for image data and transfer missing blocks to the H2.
- Expose the HTTP endpoints and WebSocket messages expected by the existing integration.
- Accept image uploads and AP/tag commands from the existing integration.
- Report connection state and useful diagnostics in the add-on logs.

The bridge should not duplicate Home Assistant entities or services that already exist in the original integration.

## USB connection

The add-on will need access to the ESP32-H2 USB Serial/JTAG device. On the Home Assistant host, the device should be selected using its stable `/dev/serial/by-id/` path where possible, rather than relying on a changing `/dev/ttyACM0` name.

Example device path (the serial identifier will differ between boards):

```text
/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_<board-id>-if00
```

The add-on configuration will expose the serial device selection and serial settings once implemented. USB device access and permissions must be tested on Home Assistant OS.

## Related projects and protocol

- [OpenEpaperLink firmware](https://github.com/MrMitch667/OpenEpaperLink)
- [H2 USB Home Assistant firmware branch](https://github.com/MrMitch667/OpenEpaperLink/tree/feature/h2-usb-homeassistant)
- [Existing Home Assistant integration](https://github.com/MrMitch667/Home_Assistant_Integration)
- [Existing integration's H2 USB experiment](https://github.com/MrMitch667/Home_Assistant_Integration/tree/feature/h2-usb-homeassistant)
- [Radio protocol v2 design](https://github.com/MrMitch667/OpenEpaperLink/blob/feature/h2-usb-homeassistant/docs/design/radio-protocol-v2.md)

The bridge should follow the firmware's documented protocol rather than inventing a second, incompatible serial protocol. Protocol framing, message types, acknowledgements, flow control and reconnect behavior need to be implemented and tested together with the H2 firmware.

## Development plan

1. **Verify the AP interface contract**
   - Inventory the HTTP routes, request/response formats and WebSocket events used by the existing integration.
   - Compare those with the ESP32-S3 AP firmware behavior.
   - Define the minimum compatible interface and add protocol/API tests.

2. **Implement the USB host**
   - Implement protocol-v2 serial framing, handshake, configuration and message handling.
   - Handle disconnects, reconnects, partial frames, timeouts and back-pressure.
   - Add tests using captured or simulated H2 messages.

3. **Implement the AP-compatible server**
   - Implement the HTTP routes and WebSocket behavior required by the existing integration.
   - Implement image upload, pending-image handling, tag commands and block-data transfer.
   - Verify behavior against the unmodified integration.

4. **Package as a Home Assistant add-on**
   - Add the add-on manifest, configuration schema, Docker image and startup script.
   - Provide configurable USB device selection and network port.
   - Add health reporting and useful diagnostics.

5. **End-to-end validation**
   - Test on Home Assistant OS with the ESP32-H2 connected over USB.
   - Confirm existing integration setup, tag discovery, status updates, image uploads and display refreshes.
   - Verify reconnect and recovery behavior after either side restarts.

## Development principles

- Keep the existing Home Assistant integration unchanged unless a concrete compatibility limitation makes a change unavoidable.
- Preserve the existing OpenEPaperLink protocol-v2 behavior.
- Keep radio timing and the local tag block cache on the H2.
- Keep host-side scheduling, image handling and AP-facing API behavior in the bridge.
- Do not claim compatibility until tested with the real H2 firmware and the original integration.
