# Home Assistant publishes this as a multi-architecture image for amd64 and aarch64.
# Pin the Alpine base version so builds are reproducible.
FROM ghcr.io/home-assistant/base:3.24

ARG BUILD_VERSION
ARG BUILD_ARCH

LABEL \
  io.hass.name="OpenEpaperLink USB Bridge" \
  io.hass.description="USB Serial/JTAG bridge for OpenEpaperLink ESP32-H2" \
  io.hass.type="app" \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.arch="${BUILD_ARCH}"

WORKDIR /app

RUN apk add --no-cache python3 py3-pip

COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir --break-system-packages -r requirements.txt

COPY bridge /app/bridge
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
