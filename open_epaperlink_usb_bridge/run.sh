#!/usr/bin/with-contenv bashio
set -e

DEVICE="$(bashio::config 'device')"
BAUDRATE="$(bashio::config 'baudrate')"
LOG_LEVEL="$(bashio::config 'log_level')"

if [ -z "${DEVICE}" ] || [ "${DEVICE}" = "null" ]; then
  bashio::log.fatal "No USB serial device selected. Choose the ESP32-H2 device in the add-on configuration."
  exit 1
fi

export OEPL_DEVICE="${DEVICE}"
export OEPL_BAUDRATE="${BAUDRATE}"
export OEPL_LOG_LEVEL="${LOG_LEVEL}"
export OEPL_HOST="0.0.0.0"
export OEPL_PORT="8080"

exec python3 -m bridge
