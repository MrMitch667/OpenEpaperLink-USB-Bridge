# Changelog

## 0.2.15

- Keep timed-out tag image transfers pending instead of clearing the pending state.
- Automatically retry image transfers after a timeout, or restore them when the radio reconnects.
- Fix a syntax error in the firmware OTA check-in handler.
- Fix a syntax error in the tag firmware queue handler.

## 0.2.14

- Fix the firmware OTA check-in handler syntax error.
