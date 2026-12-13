# Changelog

## 0.2.19

- Add the AP-compatible `/tagtypes/{HWTYPE}.json` endpoint used by py-oepl and the official Home Assistant integration. Definitions are fetched from the official OpenEPaperLink repository and cached persistently.
- Add the remaining HTTP paths exposed by py-oepl: `/get_ssid_list`, `/save_wifi_config`, `/backup_db` and `/restore_db`. Wi-Fi scanning/configuration explicitly reports the ESP32-H2 hardware limitation.
- Keep the tag database backup and restore paths available for AP-compatible management tools.

## 0.2.18

- Return the H2 radio's hardware MAC address from `/get_wifi_config` so newer versions of the official Home Assistant integration can identify the AP-compatible bridge. Wi-Fi-specific fields remain empty because the ESP32-H2 has no Wi-Fi interface.

## 0.2.17

- Add the AP-compatible `/get_wifi_config` endpoint required by newer versions of the official Home Assistant integration. Return empty Wi-Fi fields because the ESP32-H2 USB bridge has no Wi-Fi interface.

## 0.2.16

- Fix upstream tag OTA downloads being incorrectly rejected when the HTTP response stream had not reached EOF after a bounded read.
- Enforce the nRF52811 OTA size limit against the actual streamed byte count, including responses without Content-Length.

## 0.2.15

- Keep timed-out tag image transfers pending instead of clearing the pending state.
- Automatically retry image transfers after a timeout, or restore them when the radio reconnects.
- Fix a syntax error in the firmware OTA check-in handler.
- Fix a syntax error in the tag firmware queue handler.

## 0.2.14

- Fix the firmware OTA check-in handler syntax error.
