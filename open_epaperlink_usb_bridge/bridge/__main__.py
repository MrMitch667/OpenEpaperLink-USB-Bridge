"""Application entry point."""
from __future__ import annotations

import asyncio
import logging
import os

from .serial_link import SerialLink
from .server import APServer

logging.basicConfig(
    level=getattr(logging, os.getenv("OEPL_LOG_LEVEL", "info").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


async def main():
    device = os.environ.get("OEPL_DEVICE")
    if not device:
        raise RuntimeError("OEPL_DEVICE is required")
    baudrate = int(os.environ.get("OEPL_BAUDRATE", "2000000"))
    host = os.environ.get("OEPL_HOST", "0.0.0.0")
    port = int(os.environ.get("OEPL_PORT", "8080"))

    server = APServer(radio=None, host=host, port=port)

    async def on_event(event):
        await server.publish_radio_event(event)

    radio = SerialLink(device, baudrate, on_event)
    server.radio = radio
    runner = await server.run()
    radio_task = asyncio.create_task(radio.run_forever(), name="oepl-usb-radio")
    try:
        await asyncio.Event().wait()
    finally:
        radio_task.cancel()
        await radio.close()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
