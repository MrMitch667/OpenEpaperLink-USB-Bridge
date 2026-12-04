"""HTTP/WebSocket facade consumed by the unmodified OEPL Home Assistant integration."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from aiohttp import web, WSMsgType

from . import protocol as p

_LOGGER = logging.getLogger(__name__)


class APServer:
    def __init__(self, radio, host: str = "0.0.0.0", port: int = 8080):
        self.radio = radio
        self.host = host
        self.port = port
        self.started = time.time()
        self.config = {
            "channel": 25,
            "subghz_channel": 255,
            "tx_power": 127,
            "led": 255,
            "lock": 0,
            "log": 0,
        }
        self.tags: dict[str, dict] = {}
        self.websockets: set[web.WebSocketResponse] = set()
        self.app = web.Application(client_max_size=16 * 1024 * 1024)
        self.app.add_routes([
            web.get("/", self.root),
            web.get("/sysinfo", self.sysinfo),
            web.get("/get_ap_config", self.get_ap_config),
            web.get("/get_db", self.get_db),
            web.get("/ws", self.websocket),
            web.post("/save_apcfg", self.save_ap_config),
            web.post("/tag_cmd", self.tag_command),
            web.post("/reboot", self.reboot),
            web.post("/imgupload", self.image_upload),
            web.get("/led_flash", self.led_flash),
        ])
        self.app.on_startup.append(self._startup)
        self.app.on_cleanup.append(self._cleanup)

    async def _startup(self, app):
        app["status_task"] = asyncio.create_task(self._status_broadcast())

    async def _cleanup(self, app):
        task = app.get("status_task")
        if task:
            task.cancel()
        for ws in tuple(self.websockets):
            await ws.close()

    async def root(self, request):
        return web.json_response({"name": "OpenEpaperLink USB Bridge", "api": "AP-compatible subset"})

    async def sysinfo(self, request):
        status = self.radio.status
        return web.json_response({
            "env": "OpenEpaperLink_ESP32_H2_USB_BRIDGE",
            "currtime": int(time.time()),
            "uptime": int(time.time() - self.started),
            "heap": 0,
            "recordcount": len(self.tags),
            "dbsize": 0,
            "littlefsfree": 0,
            "psfree": 0,
            "rssi": 0,
            "apstate": 1 if self.radio.connected.is_set() else 0,
            "radio_connected": self.radio.connected.is_set(),
            "radio": status,
            "uptime": int(time.time() - self.started),
        })

    async def get_ap_config(self, request):
        return web.json_response(self.config)

    async def get_db(self, request):
        # The integration expects {tags: [...], continu: 0}; tag metadata
        # is deliberately not fabricated until the full AP tag-record schema is mapped.
        return web.json_response({"tags": list(self.tags.values()), "continu": 0})

    async def websocket(self, request):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.websockets.add(ws)
        await ws.send_str(json.dumps({"sys": await self._sys_message()}))
        try:
            async for message in ws:
                if message.type == WSMsgType.ERROR:
                    _LOGGER.warning("WebSocket error: %s", ws.exception())
                    break
        finally:
            self.websockets.discard(ws)
        return ws

    async def _sys_message(self):
        return {
            "currtime": int(time.time()),
            "heap": 0,
            "recordcount": len(self.tags),
            "dbsize": 0,
            "littlefsfree": 0,
            "psfree": 0,
            "rssi": 0,
            "apstate": 1 if self.radio.connected.is_set() else 0,
        }

    async def _status_broadcast(self):
        while True:
            if self.websockets:
                message = json.dumps({"sys": await self._sys_message()})
                await asyncio.gather(
                    *(ws.send_str(message) for ws in tuple(self.websockets) if not ws.closed),
                    return_exceptions=True,
                )
            await asyncio.sleep(10)

    async def publish_radio_event(self, event: dict):
        if event.get("type") == "checkin":
            mac = event["mac"]
            # The existing integration consumes the AP database field names.
            # Protocol v2 CHECKIN does not contain battery, hardware type, or
            # display metadata, so those values are intentionally left unknown.
            record = self.tags.setdefault(mac, {
                "mac": mac,
                "alias": mac,
                "hwType": None,
                "contentMode": None,
            })
            record.update({
                "lastseen": int(time.time()),
                "RSSI": event.get("rssi", 0),
                "LQI": event.get("lqi", 0),
            })
            message = json.dumps({"tags": [record]})
            await self._broadcast(message)
        elif event.get("type") == "data_needed":
            _LOGGER.warning(
                "Radio needs image data for %s (version %s, offset %s, length %s), "
                "but image conversion and block serving are not implemented yet",
                event.get("mac"), event.get("data_version"),
                event.get("offset"), event.get("length"),
            )
        elif event.get("type") == "block_served":
            _LOGGER.debug("Radio served block %s for %s", event.get("block_id"), event.get("mac"))
        elif event.get("type") in ("transfer_complete", "transfer_timeout"):
            _LOGGER.info("Radio reported %s for %s", event["type"], event.get("mac"))
        elif event.get("type") == "log":
            _LOGGER.info("Radio: %s", event.get("text", ""))

    async def _broadcast(self, message: str):
        await asyncio.gather(
            *(ws.send_str(message) for ws in tuple(self.websockets) if not ws.closed),
            return_exceptions=True,
        )

    async def save_ap_config(self, request):
        data = await self._request_data(request)
        self.config.update(data)
        channel = self._as_int(self.config.get("channel"), 0xFF)
        subghz = self._as_int(self.config.get("subghz_channel"), 0xFF)
        tx_power = self._as_int(self.config.get("tx_power"), 0x7F)
        flags = self._as_int(self.config.get("log"), 0) & 1
        lock = self._as_int(self.config.get("lock"), 0)
        flags |= (lock & 0x03) << 1
        led = self._as_int(self.config.get("led"), 255)
        if self.radio.connected.is_set():
            await self.radio.set_config(channel, subghz, tx_power, flags, led)
        return web.json_response({"success": True})

    async def tag_command(self, request):
        data = await self._request_data(request)
        mac = str(data.get("mac", "")).replace(":", "").upper()
        command = str(data.get("cmd", ""))
        if len(mac) != 16:
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        if command == "clear":
            if self.radio.connected.is_set():
                await self.radio.cancel_pending(mac)
            return web.json_response({"success": True})
        raise web.HTTPNotImplemented(text=f"Tag command '{command}' is not implemented by the H2 USB protocol")

    async def reboot(self, request):
        raise web.HTTPNotImplemented(text="The current H2 USB protocol has no radio reboot command")

    async def led_flash(self, request):
        raise web.HTTPNotImplemented(text="Per-tag LED flash is not supported by the H2 USB protocol")

    async def image_upload(self, request):
        # Do not acknowledge an upload that cannot actually be displayed.
        raise web.HTTPNotImplemented(
            text="Image upload is not implemented yet: JPEG-to-tag-format conversion, "
                 "AP pending scheduling and DATA_CHUNK transfer are still required."
        )

    @staticmethod
    async def _request_data(request):
        if request.content_type == "application/json":
            return await request.json()
        if request.content_type == "application/x-www-form-urlencoded":
            return dict(await request.post())
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            data = {}
            async for part in reader:
                if part.filename:
                    # Consume the upload to avoid leaving unread request bytes.
                    while await part.read_chunk():
                        pass
                else:
                    data[part.name] = await part.text()
            return data
        return {}

    @staticmethod
    def _as_int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def run(self):
        runner = web.AppRunner(self.app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        _LOGGER.info("AP-compatible HTTP/WebSocket server listening on %s:%d", self.host, self.port)
        return runner
