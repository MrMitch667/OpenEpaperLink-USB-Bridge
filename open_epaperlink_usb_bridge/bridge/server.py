"""HTTP/WebSocket facade consumed by the unmodified OEPL Home Assistant integration."""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import struct
import time
from pathlib import Path
import aiohttp
from aiohttp import web, WSMsgType

from . import protocol as p
from .image_converter import convert_jpeg
from .image_store import ImageStore

_LOGGER = logging.getLogger(__name__)

# Values from oepl-definitions.h in the OpenEPaperLink firmware.
CMD_DO_REBOOT = 0
CMD_DO_SCAN = 1
CMD_DO_RESET_SETTINGS = 2
CMD_DO_DEEPSLEEP = 3
CMD_DO_LEDFLASH = 4
DATATYPE_COMMAND_DATA = 0xAF
DATATYPE_FW_UPDATE = 0x03
TAG_FW_APP_START = 0x4000
TAG_FW_MIN_SIZE = 8192
TAG_FW_MAX_SIZE = 196608 - TAG_FW_APP_START
TAG_FW_RAM_START = 0x20000000
TAG_FW_RAM_END = 0x20006000
TAG_FW_MAPPING_URL = "https://raw.githubusercontent.com/OpenEPaperLink/OpenEPaperLink/master/binaries/Tag/tagotaversions.json"
TAG_FW_FILES_URL = "https://api.github.com/repos/OpenEPaperLink/OpenEPaperLink/contents/binaries/Tag?ref=master&per_page=100"
TAG_FW_RAW_BASE_URL = "https://raw.githubusercontent.com/OpenEPaperLink/OpenEPaperLink/master/binaries/Tag"
TAG_FW_CATALOG_CACHE_SECONDS = 600

DEFAULT_LED_PATTERN = bytes((0x81, 0x3C, 0x13, 10, 0xE4, 0x53, 10, 0x03, 0xA3, 10, 2, 0))
LONG_LED_PATTERN = bytes((0x11, 0xE4, 0x33, 50, 0, 0, 0, 0, 0, 0, 60, 0))


class APServer:
    def __init__(
        self, radio, host: str = "0.0.0.0", port: int = 8080, image_store=None
    ):
        self.radio = radio
        self.host = host
        self.port = port
        self.image_store = image_store or ImageStore(
            os.environ.get("OEPL_DATA_DIR", "/data")
        )
        self.started = time.time()
        self.data_dir = (
            image_store.directory.parent if image_store is not None
            else Path(os.environ.get("OEPL_DATA_DIR", "/data"))
        )
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "ap_config.json"
        self.config = {
            "alias": "OpenEpaperLink USB Bridge",
            "channel": 25,
            "subghzchannel": 255,
            "subghzspeed": 0,
            "led": 255,
            "tft": 0,
            "language": 0,
            "maxsleep": 60,
            "stopsleep": 0,
            "preview": 0,
            "nightlyreboot": 0,
            "lock": 0,
            "ble": 0,
            "sleeptime1": 0,
            "sleeptime2": 0,
            "wifipower": 0,
            "timezone": "UTC0",
            "discovery": 0,
            "showtimestamp": 0,
            "repo": "",
            "env": "OpenEpaperLink_ESP32_H2_USB_BRIDGE",
            "tx_power": 127,
            "log": 0,
        }
        try:
            self.config.update(json.loads(self.config_path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            _LOGGER.exception("Could not load persisted AP configuration")
        self._firmware_catalog_cache = None
        self._firmware_catalog_cache_at = 0.0
        self.firmware_updates_path = self.data_dir / "firmware_updates.json"
        try:
            loaded_updates = json.loads(self.firmware_updates_path.read_text(encoding="utf-8"))
            self.firmware_updates: dict[str, dict] = loaded_updates if isinstance(loaded_updates, dict) else {}
        except FileNotFoundError:
            self.firmware_updates = {}
        except (OSError, ValueError):
            _LOGGER.exception("Could not load persisted firmware update state")
            self.firmware_updates = {}
        self._restored_pending_firmware = {
            mac for mac, job in self.firmware_updates.items()
            if job.get("status") in ("queued", "transferring")
        }
        self.tags_path = self.data_dir / "tags.json"
        try:
            loaded_tags = json.loads(self.tags_path.read_text(encoding="utf-8"))
            self.tags: dict[str, dict] = loaded_tags if isinstance(loaded_tags, dict) else {}
        except FileNotFoundError:
            self.tags = {}
        except (OSError, ValueError):
            _LOGGER.exception("Could not load persisted tag database")
            self.tags = {}
        self.pending_commands: dict[str, int] = {}
        self.pending_images: dict[str, dict] = {}
        for mac, record in self.tags.items():
            try:
                mode_config = json.loads(record.get("modecfgjson") or "{}")
                if record.get("pending", 0) and "data_version" in mode_config:
                    self.pending_images[mac] = {
                        "data_version": int(mode_config["data_version"]),
                        "md5_hex": mode_config["md5"],
                        "data_type": int(mode_config["data_type"]),
                    }
            except (TypeError, ValueError, KeyError):
                _LOGGER.warning("Ignoring invalid pending image metadata for %s", mac)
        self._restored_pending_images = set(self.pending_images)
        self._image_retry_tasks: dict[str, asyncio.Task] = {}
        self.websockets: set[web.WebSocketResponse] = set()
        self.app = web.Application(client_max_size=16 * 1024 * 1024)
        self.app.add_routes([
            web.get("/", self.root),
            web.get("/sysinfo", self.sysinfo),
            web.get("/get_ap_config", self.get_ap_config),
            web.get("/get_wifi_config", self.get_wifi_config),
            web.get("/get_db", self.get_db),
            web.get("/current/{mac}.raw", self.current_image),
            web.get("/tagtypes/{filename}", self.tag_type),
            web.get("/get_ssid_list", self.get_ssid_list),
            web.get("/backup_db", self.backup_db),
            web.get("/ws", self.websocket),
            web.post("/save_apcfg", self.save_ap_config),
            web.post("/save_cfg", self.save_tag_config),
            web.post("/save_wifi_config", self.save_wifi_config),
            web.post("/restore_db", self.restore_db),
            web.post("/tag_cmd", self.tag_command),
            web.post("/reboot", self.reboot),
            web.post("/imgupload", self.image_upload),
            web.get("/led_flash", self.led_flash),
            web.get("/firmware", self.firmware_page),
            web.get("/firmware/versions", self.firmware_versions),
            web.get("/firmware/status", self.firmware_status),
            web.post("/firmware/fetch", self.firmware_fetch),
            web.post("/firmware/update", self.firmware_upload),
        ])
        self.app.on_startup.append(self._startup)
        self.app.on_cleanup.append(self._cleanup)

    async def _startup(self, app):
        app["status_task"] = asyncio.create_task(self._status_broadcast())

    async def _cleanup(self, app):
        task = app.get("status_task")
        if task:
            task.cancel()
        for retry_task in tuple(self._image_retry_tasks.values()):
            retry_task.cancel()
        self._image_retry_tasks.clear()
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
        config = dict(self.config)
        config.update({
            "C6": "0",
            "H2": "1",
            "TLSR": "0",
            "savespace": "0",
            "hasFlasher": "0",
            "hasBLE": "0",
            "hasSubGhz": "0",
            "apstate": "1" if self.radio.connected.is_set() else "0",
        })
        return web.json_response(config)

    async def get_wifi_config(self, request):
        """Return the standard AP Wi-Fi configuration shape.

        The USB bridge uses an ESP32-H2, which has no Wi-Fi interface. The
        official HA integration nevertheless probes this endpoint during AP
        setup, so return empty values rather than a 404 or fabricated
        network credentials.
        """
        radio_mac = self.radio.radio_info.get("mac", "") if self.radio.connected.is_set() else ""
        return web.json_response({
            "ssid": "",
            "pw": "",
            "ip": "",
            "mask": "",
            "gw": "",
            "dns": "",
            "mac": radio_mac,
        })

    async def get_db(self, request):
        """Return a single tag or an AP-compatible page of the tag database."""
        if "mac" in request.query:
            mac = str(request.query.get("mac", "")).replace(":", "").replace("-", "").upper()
            if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
                raise web.HTTPBadRequest(text="Invalid tag MAC")
            record = self.tags.get(mac)
            return web.json_response({
                "tags": [record] if record is not None else [],
                "continu": 0,
            })

        # The stock integration requests subsequent pages with ?pos=<index>.
        # Keep each response close to the stock AP's 5 KB JSON page size.
        try:
            position = int(request.query.get("pos", "0"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid database position")
        if position < 0:
            raise web.HTTPBadRequest(text="Database position cannot be negative")

        tags = list(self.tags.values())
        if position >= len(tags):
            return web.json_response({"tags": [], "continu": 0})

        page = []
        next_position = position
        for index in range(position, len(tags)):
            candidate = page + [tags[index]]
            continuation = index + 1 if index + 1 < len(tags) else 0
            encoded = json.dumps(
                {"tags": candidate, "continu": continuation},
                separators=(",", ":"),
            )
            if page and len(encoded.encode("utf-8")) > 5000:
                break
            page.append(tags[index])
            next_position = index + 1

        continuation = next_position if next_position < len(tags) else 0
        return web.json_response({"tags": page, "continu": continuation})

    async def current_image(self, request):
        """Return the last image successfully delivered to a tag.

        The stock Home Assistant integration fetches this AP-compatible
        endpoint and decodes the OEPL image payload into a preview. The
        record hash is only advanced after transfer_complete, so queued or
        failed uploads are never exposed as the tag's current display.
        """
        mac = str(request.match_info.get("mac", "")).replace(":", "").replace("-", "").upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")

        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")

        try:
            digest = bytes.fromhex(str(record.get("hash", "")))
        except ValueError:
            digest = b""
        if len(digest) != 16 or not any(digest):
            raise web.HTTPNotFound(text="No image has been delivered to this tag")

        # ImageStore keys files by the little-endian first eight bytes of
        # the MD5 digest, matching the data_version used for radio delivery.
        data_version = int.from_bytes(digest[:8], "little")
        image_data = self.image_store.get(mac, data_version)
        if image_data is None:
            _LOGGER.warning(
                "Current image for %s is missing from persistent storage (version %016X)",
                mac, data_version,
            )
            raise web.HTTPNotFound(text="Stored image for this tag is unavailable")

        return web.Response(
            body=image_data,
            content_type="application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )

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
            "uptime": int(time.time() - self.started),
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
        event_type = event.get("type")
        if event_type == "connected":
            await self._apply_radio_config()
            # A radio reset clears its pending table and cache. Requeue a
            # pending image when that tag next checks in, rather than trying
            # to refill the finite cache for every tag at once.
            self._restored_pending_images = set(self.pending_images)
            self._restored_pending_firmware = {
                mac for mac, job in self.firmware_updates.items()
                if job.get("status") in ("queued", "transferring")
            }
            return
        if event_type == "checkin":
            mac = str(event["mac"]).replace(":", "").upper()
            now = int(time.time())
            record = self.tags.setdefault(mac, {
                "mac": mac,
                "hash": "0" * 32,
                "lastseen": now,
                "nextupdate": 0,
                "nextcheckin": now + 60,
                "pending": 0,
                "alias": mac,
                "contentMode": 0,
                "LQI": 0,
                "RSSI": 0,
                "temperature": 0,
                "batteryMv": 0,
                "hwType": 0,
                "wakeupReason": 0,
                "capabilities": 0,
                "modecfgjson": "",
                "isexternal": False,
                "apip": "0.0.0.0",
                "rotate": 0,
                "lut": 0,
                "invert": 0,
                "updatecount": 0,
                "updatelast": 0,
                "ch": event.get("channel", 0),
                "ver": 0,
                "imgtype": 0,
                "imgcrc": -1,
            })
            record["lastseen"] = now
            record["nextcheckin"] = now + 60
            record["radioRSSI"] = event.get("rssi", 0)
            record["radioLQI"] = event.get("lqi", 0)

            # Short check-ins have an all-zero ADR. Match the stock AP: only
            # replace tag-reported metadata when a full ADR contains a valid
            # last-packet RSSI value.
            tag_data = event.get("tag_data") or {}
            if event.get("kind") == 0 and tag_data.get("last_packet_rssi", 0) != 0:
                record.update({
                    "LQI": tag_data["last_packet_lqi"],
                    "RSSI": tag_data["last_packet_rssi"],
                    "temperature": tag_data["temperature"],
                    "batteryMv": tag_data["battery_mv"],
                    "hwType": tag_data["hw_type"],
                    "wakeupReason": tag_data["wakeup_reason"],
                    "capabilities": tag_data["capabilities"],
                    "ch": tag_data["current_channel"],
                    "ver": tag_data["software_version"],
                })

            self._save_tags()
            firmware_job = self.firmware_updates.get(mac)
            if firmware_job and firmware_job.get("status") == "transferred" and record.get("ver"):
                previous_version = self._as_int(firmware_job.get("from_version"), -1)
                firmware_job["reported_version"] = record["ver"]
                firmware_job["checked_in_at"] = now
                if record["ver"] != previous_version:
                    firmware_job["status"] = "completed"
                    firmware_job["result"] = "Firmware version changed after OTA"
                else:
                    # The same binary/version may legitimately be re-flashed. A
                    # returning tag proves it rebooted, but not that its image changed.
                    firmware_job["status"] = "returned_same_version"
                    firmware_job["result"] = "Tag checked in after OTA, but reported the same firmware version"
                firmware_job["completed_at"] = now
                self._save_firmware_updates()
                _LOGGER.info(
                    "Tag returned after firmware OTA for %s: reported 0x%04X (before 0x%04X)",
                    mac, record["ver"], previous_version & 0xFFFF,
                )
                await self._broadcast(json.dumps({"firmware": firmware_job}))
            if mac in self._restored_pending_firmware:
                self._restored_pending_firmware.discard(mac)
                asyncio.create_task(self._resend_pending_firmware(mac))
            if mac in self._restored_pending_images:
                self._restored_pending_images.discard(mac)
                asyncio.create_task(self._resend_pending_image(mac))
            await self._broadcast(json.dumps({"tags": [record]}))
            _LOGGER.info(
                "Tag check-in: %s (kind=%s, RSSI=%s dBm, LQI=%s, hwType=0x%02X)",
                mac, event.get("kind"), record["RSSI"], record["LQI"],
                record["hwType"],
            )

        elif event_type == "data_needed":
            mac = str(event.get("mac", "")).replace(":", "").upper()
            data_version = int(event.get("data_version", 0))
            offset = int(event.get("offset", 0))
            length = int(event.get("length", 0))
            _LOGGER.info(
                "Radio requests image data for %s (version %016X, offset %d, length %d)",
                mac, data_version, offset, length,
            )
            # Do not await the transfer in the serial reader callback: the reader
            # must remain free to receive the DATA_CHUNK acknowledgements.
            asyncio.create_task(
                self._serve_requested_data(mac, data_version, offset, length)
            )
        elif event_type == "block_served":
            mac = str(event.get("mac", "")).replace(":", "").upper()
            firmware_job = self.firmware_updates.get(mac)
            if firmware_job and firmware_job.get("status") == "queued":
                firmware_job["status"] = "transferring"
                firmware_job["last_block_at"] = int(time.time())
                self._save_firmware_updates()
                await self._broadcast(json.dumps({"firmware": firmware_job}))
            _LOGGER.debug("Radio served block %s for %s", event.get("block_id"), mac)
            await self._broadcast(json.dumps({
                "logMsg": f"{mac} block served block {event.get('block_id')}, "
                          f"{event.get('frames_sent', 0)} frames"
            }))
        elif event_type in ("transfer_complete", "transfer_timeout"):
            mac = str(event.get("mac", "")).replace(":", "").upper()
            _LOGGER.info("Radio reported %s for %s", event_type, mac)
            record = self.tags.get(mac)
            command = self.pending_commands.pop(mac, None)
            # Keep image metadata until a successful transfer is reported.
            # A timeout is a failed attempt, not completion of the HA update.
            image = (
                self.pending_images.pop(mac, None)
                if event_type == "transfer_complete"
                else self.pending_images.get(mac)
            )
            firmware_job = self.firmware_updates.get(mac)
            if event_type == "transfer_complete":
                self._restored_pending_images.discard(mac)
            elif image is not None:
                _LOGGER.warning(
                    "Image transfer timed out for %s (version %016X); keeping it pending for retry",
                    mac, image["data_version"],
                )
                self._schedule_image_retry(mac)
            if record is not None:
                # Do not clear the HA pending indicator for a timed-out image.
                # Commands and firmware retain their existing completion semantics.
                if event_type == "transfer_complete" or image is None:
                    record["pending"] = max(0, int(record.get("pending", 0)) - 1)
                if event_type == "transfer_complete" and command == CMD_DO_DEEPSLEEP:
                    record["nextcheckin"] = 3216153600
                if event_type == "transfer_complete" and image is not None:
                    record["hash"] = image["md5_hex"]
                    record["imgtype"] = image["data_type"]
                    record["updatecount"] = int(record.get("updatecount", 0)) + 1
                    record["updatelast"] = int(time.time())
                    # No further content refresh is scheduled by the USB bridge.
                    record["nextupdate"] = 3216153600
                if firmware_job and firmware_job.get("status") in ("queued", "transferring"):
                    if event_type == "transfer_complete":
                        firmware_job["status"] = "transferred"
                        firmware_job["transferred_at"] = int(time.time())
                        _LOGGER.info("Firmware payload transferred to %s; waiting for its next version report", mac)
                    else:
                        firmware_job["status"] = "failed"
                        firmware_job["error"] = "Tag did not complete the firmware transfer"
                    self._save_firmware_updates()
                    await self._broadcast(json.dumps({"firmware": firmware_job}))
                if event_type == "transfer_complete" and image is not None:
                    try:
                        mode_config = json.loads(record.get("modecfgjson") or "{}")
                    except (TypeError, ValueError):
                        mode_config = {}
                    for key in ("data_version", "md5", "data_type"):
                        mode_config.pop(key, None)
                    record["modecfgjson"] = json.dumps(mode_config)
                self._save_tags()
                await self._broadcast(json.dumps({"tags": [record]}))
            if event_type == "transfer_complete":
                await self._broadcast(json.dumps({"logMsg": f"{mac} reports xfer complete"}))
            else:
                await self._broadcast(json.dumps({"logMsg": f"{mac} reports xfer timeout; image remains pending"}))
        elif event_type == "log":
            _LOGGER.info("Radio: %s", event.get("text", ""))

    async def _broadcast(self, message: str):
        await asyncio.gather(
            *(ws.send_str(message) for ws in tuple(self.websockets) if not ws.closed),
            return_exceptions=True,
        )

    async def save_ap_config(self, request):
        data = await self._request_data(request)
        # Keep AP-side settings even when this H2-only bridge cannot act on
        # them. The stock integration can still read and edit the same keys.
        self.config.update(data)
        channel = self._as_int(self.config.get("channel"), 25)
        subghz = self._as_int(self.config.get("subghzchannel"), 255)
        tx_power = self._as_int(self.config.get("tx_power"), 127)
        flags = self._as_int(self.config.get("log"), 0) & 1
        lock = self._as_int(self.config.get("lock"), 0)
        flags |= (lock & 0x03) << 1
        led = self._as_int(self.config.get("led"), 255)
        if self.radio.connected.is_set():
            await self.radio.set_config(channel, subghz, tx_power, flags, led)
        temporary = self.config_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.config, indent=2), encoding="utf-8")
        os.replace(temporary, self.config_path)
        await self._broadcast(json.dumps({"apitem": {"type": "change"}}))
        return web.json_response({"success": True})

    async def tag_command(self, request):
        data = await self._request_data(request)
        mac = str(data.get("mac", "")).replace(":", "").replace("-", "").upper()
        command = str(data.get("cmd", ""))
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        if mac not in self.tags:
            raise web.HTTPNotFound(text="Tag not found")
        if not self.radio.connected.is_set():
            raise web.HTTPServiceUnavailable(text="H2 radio is not connected")

        record = self.tags[mac]
        if command == "clear":
            await self.radio.cancel_pending(mac)
            self.pending_commands.pop(mac, None)
            self.pending_images.pop(mac, None)
            self._restored_pending_images.discard(mac)
            if mac in self.firmware_updates and self.firmware_updates[mac].get("status") in ("queued", "transferring"):
                self.firmware_updates[mac]["status"] = "cancelled"
                self.firmware_updates[mac]["cancelled_at"] = int(time.time())
                self._save_firmware_updates()
            self._restored_pending_firmware.discard(mac)
            record["pending"] = 0
            try:
                mode_config = json.loads(record.get("modecfgjson") or "{}")
            except (TypeError, ValueError):
                mode_config = {}
            for key in ("data_version", "md5", "data_type"):
                mode_config.pop(key, None)
            record["modecfgjson"] = json.dumps(mode_config)
        elif command == "refresh":
            await self._refresh_tag(mac, record)
        else:
            commands = {
                "reboot": (CMD_DO_REBOOT, None),
                "scan": (CMD_DO_SCAN, None),
                "reset": (CMD_DO_RESET_SETTINGS, None),
                "deepsleep": (CMD_DO_DEEPSLEEP, None),
                "ledflash": (CMD_DO_LEDFLASH, DEFAULT_LED_PATTERN),
                "ledflash_long": (CMD_DO_LEDFLASH, LONG_LED_PATTERN),
                "ledflash_stop": (CMD_DO_LEDFLASH, bytes(12)),
            }
            if command not in commands:
                raise web.HTTPNotImplemented(text=f"Tag command '{command}' is not supported")
            command_id, payload = commands[command]
            await self.radio.send_tag_command(mac, command_id, payload)
            self.pending_commands[mac] = command_id
            record["pending"] = int(record.get("pending", 0)) + 1
            if command == "deepsleep":
                record["nextcheckin"] = 3216153600

        self._save_tags()
        await self._broadcast(json.dumps({"tags": [record]}))
        return web.json_response({"success": True})

    async def _refresh_tag(self, mac: str, record: dict) -> None:
        try:
            digest = bytes.fromhex(str(record.get("hash", "")))
        except ValueError:
            digest = b""
        if len(digest) != 16:
            raise web.HTTPNotFound(text="No previously delivered image is available to refresh")
        data_version = int.from_bytes(digest[:8], "little")
        image_data = self.image_store.get(mac, data_version)
        if image_data is None:
            raise web.HTTPNotFound(text="The previously delivered image is no longer stored")
        try:
            mode_config = json.loads(record.get("modecfgjson") or "{}")
        except (TypeError, ValueError):
            mode_config = {}
        ttl_min = max(1, self._as_int(mode_config.get("ttl"), 1))
        data_type = self._as_int(record.get("imgtype"), 0x30)
        preload_type = self._as_int(mode_config.get("preload_type"), 0)
        preload_lut = self._as_int(mode_config.get("preload_lut"), 0) & 0x03
        data_type_arg = (
            ((preload_type & 0x1F) << 3) | 0x04 | preload_lut
            if preload_type > 0 else self._as_int(record.get("lut"), 1) & 0x03
        )
        await self.radio.set_pending(
            mac, data_version, len(image_data), data_type, data_type_arg, 0, ttl_min, True
        )
        preloaded = await self.radio.send_data(data_version, image_data)
        self.pending_commands.pop(mac, None)
        self.pending_images[mac] = {
            "data_version": data_version,
            "md5_hex": record["hash"],
            "data_type": data_type,
        }
        mode_config.update({
            "data_version": data_version,
            "md5": record["hash"],
            "data_type": data_type,
        })
        record["modecfgjson"] = json.dumps(mode_config)
        record["pending"] = 1
        record["nextupdate"] = 0
        if not preloaded:
            _LOGGER.warning("Refresh for %s will use on-demand block serving", mac)

    async def save_tag_config(self, request):
        data = await self._request_data(request)
        mac = str(data.get("mac", "")).replace(":", "").replace("-", "").upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")
        if "alias" in data:
            record["alias"] = str(data["alias"])[:31] or mac
        for key in ("contentmode", "rotate", "lut", "invert"):
            if key in data:
                target = "contentMode" if key == "contentmode" else key
                record[target] = self._as_int(data[key], record.get(target, 0))
        if "modecfgjson" in data:
            record["modecfgjson"] = str(data["modecfgjson"])
        record["nextupdate"] = 0
        self._save_tags()
        await self._broadcast(json.dumps({"tags": [record]}))
        return web.Response(text="Ok, saved")

    def _save_tags(self) -> None:
        temporary = self.tags_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.tags, indent=2), encoding="utf-8")
        os.replace(temporary, self.tags_path)

    def _save_firmware_updates(self) -> None:
        temporary = self.firmware_updates_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.firmware_updates, indent=2), encoding="utf-8")
        os.replace(temporary, self.firmware_updates_path)

    @staticmethod
    def validate_tag_firmware(data: bytes) -> None:
        """Validate an application-only nRF52811 image, not a full-flash image."""
        if isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if not isinstance(data, bytes):
            raise ValueError(
                "Uploaded firmware payload is not binary data "
                f"(received {type(data).__name__})"
            )
        if not TAG_FW_MIN_SIZE <= len(data) <= TAG_FW_MAX_SIZE:
            raise ValueError(
                f"Received {len(data)} bytes; firmware must be an application-only "
                f"nRF52811 OTA image between {TAG_FW_MIN_SIZE} and {TAG_FW_MAX_SIZE} "
                "bytes. Check the selected file and do not use a full-flash image."
            )
        stack_pointer, reset_handler = struct.unpack_from("<II", data)
        if stack_pointer <= TAG_FW_RAM_START or stack_pointer > TAG_FW_RAM_END or stack_pointer & 0x03:
            raise ValueError("Invalid nRF52811 application stack pointer")
        reset_address = reset_handler & ~1
        if not (reset_handler & 1) or not TAG_FW_APP_START <= reset_address < TAG_FW_APP_START + len(data):
            raise ValueError("Invalid nRF52811 application reset vector; select the -ota.bin file")

    async def _fetch_firmware_catalog(self):
        """Fetch the upstream tag-type mapping and available tag firmware binaries."""
        now = asyncio.get_running_loop().time()
        if (
            self._firmware_catalog_cache is not None
            and now - self._firmware_catalog_cache_at < TAG_FW_CATALOG_CACHE_SECONDS
        ):
            return self._firmware_catalog_cache

        timeout = aiohttp.ClientTimeout(total=20)
        headers = {"User-Agent": "OpenEpaperLink-USB-Bridge"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(TAG_FW_MAPPING_URL) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Could not fetch OpenEPaperLink tag firmware mapping (HTTP {response.status})"
                    )
                mapping = await response.json(content_type=None)

            files = []
            for page in range(1, 6):
                async with session.get(f"{TAG_FW_FILES_URL}&page={page}") as response:
                    if response.status != 200:
                        raise RuntimeError(
                            f"Could not list OpenEPaperLink tag firmware files (HTTP {response.status})"
                        )
                    page_files = await response.json()
                if not isinstance(page_files, list):
                    raise RuntimeError("OpenEPaperLink returned an invalid firmware file list")
                files.extend(page_files)
                if len(page_files) < 100:
                    break

        if not isinstance(mapping, list):
            raise RuntimeError("OpenEPaperLink returned an invalid tag firmware mapping")
        catalog = (mapping, files)
        self._firmware_catalog_cache = catalog
        self._firmware_catalog_cache_at = now
        return catalog

    @staticmethod
    def build_firmware_options(hw_type: int, mapping, files) -> dict:
        """Resolve the AP's official OTA mapping to available versioned .bin files."""
        key = f"{hw_type & 0xFF:02X}"
        tag_mapping = next(
            (entry[key] for entry in mapping if isinstance(entry, dict) and key in entry),
            None,
        )
        if not isinstance(tag_mapping, dict):
            raise ValueError(f"No official OTA firmware mapping exists for hardware type 0x{key}")

        firmware_type = str(tag_mapping.get("type", ""))
        latest_version = str(tag_mapping.get("version", "")).upper()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", firmware_type):
            raise ValueError(
                f"Hardware type 0x{key} does not have a supported application OTA image"
            )
        if not re.fullmatch(r"[0-9A-Fa-f]+", latest_version):
            raise ValueError(f"OpenEPaperLink has no valid latest firmware version for type 0x{key}")

        prefix = firmware_type + "_"
        versions = {}
        for item in files:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("name", ""))
            if not filename.startswith(prefix) or not filename.lower().endswith(".bin"):
                continue
            version = filename[len(prefix):-4].upper()
            if not re.fullmatch(r"[0-9A-F]+", version):
                continue
            versions[version] = {
                "version": version,
                "filename": filename,
                "url": f"{TAG_FW_RAW_BASE_URL}/{filename}",
                "latest": version == latest_version,
            }

        if latest_version not in versions:
            raise ValueError(
                f"Latest mapped firmware {firmware_type}_{latest_version}.bin is not available upstream"
            )

        ordered = sorted(
            versions.values(),
            key=lambda item: (item["version"] != latest_version, -int(item["version"], 16)),
        )
        return {
            "hw_type": hw_type,
            "firmware_type": firmware_type,
            "latest_version": latest_version,
            "versions": ordered,
        }

    async def _firmware_options_for_tag(self, mac: str) -> dict:
        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")
        hw_type = self._as_int(record.get("hwType"), 0)
        try:
            mapping, files = await self._fetch_firmware_catalog()
            options = self.build_firmware_options(hw_type, mapping, files)
        except ValueError as err:
            raise web.HTTPNotImplemented(text=str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as err:
            _LOGGER.exception("Could not load upstream tag firmware catalog")
            raise web.HTTPBadGateway(text=f"Could not load OpenEPaperLink firmware catalog: {err}") from err

        options.update({
            "mac": mac,
            "alias": record.get("alias") or mac,
            "current_version": self._as_int(record.get("ver"), 0),
        })
        return options

    async def firmware_versions(self, request):
        mac = str(request.query.get("mac", "")).replace(":", "").replace("-", "").upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        return web.json_response(await self._firmware_options_for_tag(mac))

    async def _queue_tag_firmware(self, mac: str, firmware: bytes, filename: str):
        if not self.radio.connected.is_set():
            raise web.HTTPServiceUnavailable(text="H2 radio is not connected")
        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")
        if int(record.get("pending", 0)) > 0:
            raise web.HTTPConflict(text="The tag already has a pending transfer; clear or complete it first")
        try:
            self.validate_tag_firmware(firmware)
        except (ValueError, struct.error) as err:
            raise web.HTTPBadRequest(text=str(err)) from err

        digest = hashlib.md5(firmware).digest()
        data_version = int.from_bytes(digest[:8], "little")
        filename = str(filename or "downloaded-tag-ota.bin")[:128]
        self.image_store.save(mac, data_version, firmware)
        try:
            await self.radio.set_pending(mac, data_version, len(firmware), DATATYPE_FW_UPDATE, 0, 0, 10, True)
            preloaded = await self.radio.send_data(data_version, firmware)
        except Exception as err:
            try:
                await self.radio.cancel_pending(mac)
            except Exception:
                _LOGGER.debug("Could not cancel failed firmware update for %s", mac, exc_info=True)
            raise web.HTTPBadGateway(text=f"Could not queue tag firmware update: {err}") from err

        now = int(time.time())
        job = {
            "mac": mac, "filename": filename, "size": len(firmware),
            "md5": digest.hex(), "data_version": data_version,
            "data_type": DATATYPE_FW_UPDATE,
            "from_version": self._as_int(record.get("ver"), 0),
            "status": "queued", "created_at": now, "preloaded": bool(preloaded),
        }
        self.firmware_updates[mac] = job
        self._restored_pending_firmware.discard(mac)
        record["pending"] = int(record.get("pending", 0)) + 1
        record["nextupdate"] = 0
        self._save_firmware_updates()
        self._save_tags()
        await self._broadcast(json.dumps({"tags": [record], "firmware": job}))
        if not preloaded:
            _LOGGER.warning("Firmware for %s exceeds available radio cache; blocks will be served on demand", mac)
        _LOGGER.info(
            "Queued tag OTA firmware %s for %s (%d bytes, MD5 %s)",
            filename, mac, len(firmware), digest.hex(),
        )
        return web.json_response({"success": True, "update": job}, status=202)

    async def _download_upstream_firmware(self, url: str) -> bytes:
        timeout = aiohttp.ClientTimeout(total=30)
        headers = {"User-Agent": "OpenEpaperLink-USB-Bridge"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    raise RuntimeError(f"Firmware server returned HTTP {response.status}")
                if (
                    response.content_length is not None
                    and response.content_length > TAG_FW_MAX_SIZE
                ):
                    raise ValueError("Downloaded firmware exceeds the supported size limit")

                chunks = []
                total = 0
                async for chunk in response.content.iter_chunked(8192):
                    total += len(chunk)
                    if total > TAG_FW_MAX_SIZE:
                        raise ValueError("Downloaded firmware exceeds the supported size limit")
                    chunks.append(chunk)

                return b"".join(chunks)

    async def firmware_fetch(self, request):
        data = await self._request_data(request)
        mac = str(data.get("mac", "")).replace(":", "").replace("-", "").upper()
        version = str(data.get("version", "")).upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        if not re.fullmatch(r"[0-9A-F]+", version):
            raise web.HTTPBadRequest(text="Invalid firmware version")
        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")
        if not self.radio.connected.is_set():
            raise web.HTTPServiceUnavailable(text="H2 radio is not connected")
        if int(record.get("pending", 0)) > 0:
            raise web.HTTPConflict(text="The tag already has a pending transfer; clear or complete it first")

        options = await self._firmware_options_for_tag(mac)
        selected = next(
            (item for item in options["versions"] if item["version"] == version),
            None,
        )
        if selected is None:
            raise web.HTTPBadRequest(text="That firmware version is not available for the selected tag type")

        try:
            firmware = await self._download_upstream_firmware(selected["url"])
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as err:
            _LOGGER.exception("Could not download upstream tag firmware %s", selected["filename"])
            raise web.HTTPBadGateway(text=f"Firmware download failed: {err}") from err

        _LOGGER.info(
            "Downloaded upstream tag OTA %s for %s (hardware type 0x%02X, %d bytes)",
            selected["filename"], mac, options["hw_type"], len(firmware),
        )
        return await self._queue_tag_firmware(mac, firmware, selected["filename"])

    async def firmware_page(self, request):
        options = []
        for mac, record in sorted(self.tags.items()):
            label = f"{record.get('alias') or mac} — {mac} — HW 0x{self._as_int(record.get('hwType'), 0):02X} — FW 0x{self._as_int(record.get('ver'), 0):04X}"
            options.append(f'<option value="{html.escape(mac, quote=True)}">{html.escape(label)}</option>')
        if not options:
            options.append('<option value="">No tags discovered yet</option>')
        page = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenEPaperLink tag firmware update</title>
<style>body{font:16px system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;color:#222}label{display:block;margin:1rem 0 .35rem}input,select,button{font:inherit;padding:.65rem;max-width:100%}button{cursor:pointer;margin-top:1rem}fieldset{margin-top:1rem}pre{white-space:pre-wrap;background:#f3f3f3;padding:1rem;border-radius:6px}small{color:#555}</style>
<h1>Tag firmware update</h1>
<p>Choose a discovered tag. The updater looks up its hardware type in the official OpenEPaperLink OTA mapping, selects the latest compatible application image by default, and lets you choose an older available version if needed. The firmware is downloaded by the bridge and validated before it is queued.</p>
<form id="update"><label for="mac">Target tag</label><select id="mac" name="mac" required>__OPTIONS__</select>
<label for="version">Firmware version</label><select id="version" name="version" required disabled><option value="">Select a tag first</option></select>
<small id="fileinfo">Select a tag to load compatible OTA versions from OpenEPaperLink.</small>
<button id="submit" type="submit" disabled>Fetch and queue firmware</button></form>
<details><summary>Manual firmware upload (advanced)</summary>
<form id="manual"><label for="firmware">Firmware file</label><input id="firmware" name="firmware" type="file" accept=".bin,application/octet-stream" required>
<small id="manualinfo">Application-only nRF52811 OTA binary; full-flash images are rejected.</small>
<label><input type="checkbox" required> I confirmed this is an application-only OTA image compatible with the selected tag.</label>
<button type="submit">Upload selected file</button></form></details>
<pre id="result">Ready.</pre><h2>Update status</h2><pre id="status">Loading…</pre>
<script>
const form=document.querySelector('#update'),manual=document.querySelector('#manual'),macSelect=document.querySelector('#mac'),versionSelect=document.querySelector('#version'),submit=document.querySelector('#submit'),fileinfo=document.querySelector('#fileinfo'),result=document.querySelector('#result'),status=document.querySelector('#status'),file=document.querySelector('#firmware');
const apiUrl=path=>new URL(path,new URL('.',location.href));
const query=new URLSearchParams(location.search);
const requestedMac=query.get('mac');
let catalog=null;
async function loadVersions(){const mac=macSelect.value;versionSelect.disabled=true;submit.disabled=true;versionSelect.innerHTML='<option value="">Loading compatible versions…</option>';fileinfo.textContent='Checking the official OpenEPaperLink firmware mapping…';catalog=null;if(!mac){versionSelect.innerHTML='<option value="">Select a tag first</option>';fileinfo.textContent='Select a tag to load compatible OTA versions.';return}try{const response=await fetch(apiUrl('firmware/versions?mac='+encodeURIComponent(mac)));const responseText=await response.text();let data;try{data=JSON.parse(responseText)}catch{data={error:responseText||'The server returned an empty response'}}if(!response.ok)throw new Error(data.error||data.message||('HTTP '+response.status+': '+responseText));if(!data||!Array.isArray(data.versions))throw new Error('The server returned an invalid firmware catalogue');catalog=data;versionSelect.innerHTML='';for(const item of data.versions){const option=document.createElement('option');option.value=item.version;option.textContent='0x'+item.version+(item.latest?' — latest':'');versionSelect.appendChild(option)}versionSelect.value=data.latest_version;versionSelect.disabled=false;submit.disabled=false;fileinfo.textContent=data.alias+' — HW 0x'+data.hw_type.toString(16).toUpperCase().padStart(2,'0')+' — installed FW 0x'+data.current_version.toString(16).toUpperCase().padStart(4,'0')+'. Latest compatible: '+data.firmware_type+' '+data.latest_version+'. '+data.versions.length+' version(s) available.';}catch(error){versionSelect.innerHTML='<option value="">No compatible firmware available</option>';fileinfo.textContent=String(error);result.textContent='Could not load firmware versions: '+error;}}
macSelect.addEventListener('change',loadVersions);versionSelect.addEventListener('change',()=>{if(catalog){const selected=catalog.versions.find(item=>item.version===versionSelect.value);if(selected)fileinfo.textContent=selected.filename+(selected.latest?' (latest)':' (older version)');}});
form.addEventListener('submit',async event=>{event.preventDefault();if(!catalog||!versionSelect.value)return;submit.disabled=true;result.textContent='Downloading '+versionSelect.value+' for '+macSelect.value+' and validating the image…';try{const body=new URLSearchParams({mac:macSelect.value,version:versionSelect.value});const response=await fetch(apiUrl('firmware/fetch'),{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body});const text=await response.text();result.textContent='HTTP '+response.status+': '+text;if(response.ok)await refresh();}catch(error){result.textContent='Firmware update failed: '+error;}finally{submit.disabled=false;}});
manual.addEventListener('submit',async event=>{event.preventDefault();const selected=file.files&&file.files[0];if(!selected){result.textContent='Select a firmware file first.';return}const body=new FormData(manual);body.append('mac',macSelect.value);body.append('confirm','yes');result.textContent='Uploading '+selected.name+'…';try{const response=await fetch(apiUrl('firmware/update'),{method:'POST',body});const text=await response.text();result.textContent='HTTP '+response.status+': '+text;if(response.ok){manual.reset();await refresh();}}catch(error){result.textContent='Upload failed: '+error;}});
async function refresh(){try{const response=await fetch(apiUrl('firmware/status'));status.textContent=JSON.stringify(await response.json(),null,2)}catch(error){status.textContent=String(error)}}
if(requestedMac&&Array.from(macSelect.options).some(option=>option.value===requestedMac))macSelect.value=requestedMac;
if(macSelect.value)loadVersions();
refresh();setInterval(refresh,5000);
</script>
</html>""".replace("__OPTIONS__", "".join(options))
        return web.Response(text=page, content_type="text/html")

    async def firmware_status(self, request):
        return web.json_response({
            "radio_connected": self.radio.connected.is_set(),
            "updates": self.firmware_updates,
        })

    async def firmware_upload(self, request):
        data = await self._request_data(request)
        files = data.pop("_files", {})
        filenames = data.pop("_filenames", {})
        firmware = files.get("firmware")
        firmware_field = "firmware"
        if firmware is None:
            firmware = files.get("file")
            firmware_field = "file"
        if firmware is None:
            _LOGGER.warning(
                "Firmware upload contained no firmware file (fields=%s, file_fields=%s)",
                sorted(data.keys()), sorted(files.keys()),
            )
            raise web.HTTPBadRequest(
                text="No firmware file was received. Select the .bin file again and retry."
            )
        filename = str(filenames.get(firmware_field) or "uploaded-tag-ota.bin")[:128]
        _LOGGER.info(
            "Received firmware upload: field=%s filename=%r size=%d bytes content_type=%s",
            firmware_field, filename, len(firmware), request.content_type,
        )
        if str(data.get("confirm", "")).lower() not in ("yes", "true", "1", "on"):
            raise web.HTTPBadRequest(text="Explicit firmware compatibility confirmation is required")
        mac = str(data.get("mac", "")).replace(":", "").replace("-", "").upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        return await self._queue_tag_firmware(mac, firmware, filename)

    async def reboot(self, request):
        raise web.HTTPNotImplemented(text="The current H2 USB protocol has no radio reboot command")

    async def led_flash(self, request):
        mac = str(request.query.get("mac", "")).replace(":", "").replace("-", "").upper()
        pattern = str(request.query.get("pattern", "00" * 12))
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        if mac not in self.tags:
            raise web.HTTPNotFound(text="Tag not found")
        if len(pattern) != 24 or any(char not in "0123456789abcdefABCDEF" for char in pattern):
            raise web.HTTPBadRequest(text="LED pattern must contain exactly 12 bytes (24 hex characters)")
        if not self.radio.connected.is_set():
            raise web.HTTPServiceUnavailable(text="H2 radio is not connected")

        await self.radio.send_tag_command(mac, CMD_DO_LEDFLASH, bytes.fromhex(pattern))
        self.pending_commands[mac] = CMD_DO_LEDFLASH
        record = self.tags[mac]
        record["pending"] = int(record.get("pending", 0)) + 1
        await self._broadcast(json.dumps({"tags": [record]}))
        return web.Response(text="ok, request transmitted")

    async def image_upload(self, request):
        if not self.radio.connected.is_set():
            raise web.HTTPServiceUnavailable(text="H2 radio is not connected")

        data = await self._request_data(request)
        files = data.pop("_files", {})
        image_data = files.get("image")
        if image_data is None and files:
            image_data = next(iter(files.values()))
        if not image_data:
            raise web.HTTPBadRequest(text="Multipart image file is required")

        mac = str(data.get("mac", "")).replace(":", "").replace("-", "").upper()
        if len(mac) != 16 or any(char not in "0123456789ABCDEF" for char in mac):
            raise web.HTTPBadRequest(text="Invalid tag MAC")
        record = self.tags.get(mac)
        if record is None:
            raise web.HTTPNotFound(text="Tag not found")

        hw_type = self._as_int(record.get("hwType"), 0)
        dither = self._as_int(data.get("dither"), 1)
        rotate = self._as_int(data.get("rotate"), record.get("rotate", 0))
        invert = self._as_int(data.get("invert"), record.get("invert", 0))
        lut = self._as_int(data.get("lut"), record.get("lut", 1)) & 0x03
        ttl_min = max(1, min(65535, self._as_int(data.get("ttl"), 1)))
        content_mode = self._as_int(data.get("contentmode"), 24)
        preload_type = max(0, min(31, self._as_int(data.get("preloadtype"), 0)))
        preload_lut = self._as_int(data.get("preloadlut"), 0) & 0x03
        data_type_arg = (
            ((preload_type & 0x1F) << 3) | 0x04 | preload_lut
            if preload_type > 0 else lut
        )

        try:
            converted = convert_jpeg(
                image_data, hw_type, dither=dither, rotate=rotate, invert=invert
            )
        except ValueError as err:
            if "not yet supported" in str(err):
                raise web.HTTPNotImplemented(text=str(err)) from err
            raise web.HTTPBadRequest(text=str(err)) from err

        self.image_store.save(mac, converted.data_version, converted.data)
        try:
            await self.radio.set_pending(
                mac, converted.data_version, len(converted.data),
                converted.data_type, data_type_arg, 0, ttl_min, True,
            )
            preloaded = await self.radio.send_data(
                converted.data_version, converted.data
            )
        except Exception as err:
            try:
                await self.radio.cancel_pending(mac)
            except Exception:
                _LOGGER.debug("Could not cancel failed image upload for %s", mac, exc_info=True)
            raise web.HTTPBadGateway(text=f"Could not queue image for tag: {err}") from err

        if not preloaded:
            _LOGGER.warning(
                "Image %016X for %s exceeds available radio cache; blocks will be served on demand",
                converted.data_version, mac,
            )

        self.pending_commands.pop(mac, None)
        self.pending_images[mac] = {
            "data_version": converted.data_version,
            "md5_hex": converted.md5_hex,
            "data_type": converted.data_type,
        }
        record.update({
            "pending": 1,
            "nextupdate": 0,
            "contentMode": content_mode,
            "lut": lut,
            "imgtype": converted.data_type,
            "modecfgjson": json.dumps({
                "dither": dither, "ttl": ttl_min,
                "preload_type": preload_type, "preload_lut": preload_lut,
                "data_version": converted.data_version,
                "md5": converted.md5_hex,
                "data_type": converted.data_type,
            }),
        })
        self._save_tags()
        await self._broadcast(json.dumps({"tags": [record]}))
        _LOGGER.info(
            "Queued image for %s: %dx%d, %d bytes, type 0x%02X, version %016X",
            mac, converted.width, converted.height, len(converted.data),
            converted.data_type, converted.data_version,
        )
        return web.Response(text="Ok, saved")

    async def _apply_radio_config(self) -> None:
        if not self.radio.connected.is_set():
            return
        channel = self._as_int(self.config.get("channel"), 25)
        subghz = self._as_int(self.config.get("subghzchannel"), 255)
        tx_power = self._as_int(self.config.get("tx_power"), 127)
        flags = self._as_int(self.config.get("log"), 0) & 1
        flags |= (self._as_int(self.config.get("lock"), 0) & 0x03) << 1
        led = self._as_int(self.config.get("led"), 255)
        try:
            await self.radio.set_config(channel, subghz, tx_power, flags, led)
            _LOGGER.info("Applied persisted H2 radio configuration")
        except Exception:
            _LOGGER.exception("Could not apply persisted H2 radio configuration")

    def _schedule_image_retry(self, mac: str) -> None:
        """Retry a timed-out image transfer without clearing HA pending state."""
        task = self._image_retry_tasks.get(mac)
        if task is not None and not task.done():
            return
        self._image_retry_tasks[mac] = asyncio.create_task(
            self._retry_pending_image(mac)
        )

    async def _retry_pending_image(self, mac: str) -> None:
        try:
            # Give the radio/tag time to leave the failed transfer before
            # re-arming it. Subsequent timeouts schedule another attempt.
            await asyncio.sleep(5)
            if mac not in self.pending_images:
                return
            if not self.radio.connected.is_set():
                self._restored_pending_images.add(mac)
                _LOGGER.warning(
                    "Image retry for %s deferred until the H2 radio reconnects", mac
                )
                return
            _LOGGER.info("Retrying pending image transfer for %s", mac)
            await self._resend_pending_image(mac)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Unexpected error retrying pending image for %s", mac)
            self._restored_pending_images.add(mac)
        finally:
            if self._image_retry_tasks.get(mac) is asyncio.current_task():
                self._image_retry_tasks.pop(mac, None)

    async def _resend_pending_image(self, mac: str) -> None:
        pending = self.pending_images.get(mac)
        record = self.tags.get(mac)
        if pending is None or record is None or not self.radio.connected.is_set():
            return
        data_version = pending["data_version"]
        data = self.image_store.get(mac, data_version)
        if data is None:
            _LOGGER.error("Cannot restore pending image for %s: image file is missing", mac)
            self.pending_images.pop(mac, None)
            record["pending"] = 0
            self._save_tags()
            await self._broadcast(json.dumps({"tags": [record]}))
            return
        try:
            mode_config = json.loads(record.get("modecfgjson") or "{}")
        except (TypeError, ValueError):
            mode_config = {}
        preload_type = self._as_int(mode_config.get("preload_type"), 0)
        preload_lut = self._as_int(mode_config.get("preload_lut"), 0) & 0x03
        data_type_arg = (
            ((preload_type & 0x1F) << 3) | 0x04 | preload_lut
            if preload_type > 0 else self._as_int(record.get("lut"), 1) & 0x03
        )
        ttl_min = max(1, min(65535, self._as_int(mode_config.get("ttl"), 1)))
        try:
            await self.radio.set_pending(
                mac, data_version, len(data), pending["data_type"],
                data_type_arg, 0, ttl_min, True,
            )
            preloaded = await self.radio.send_data(data_version, data)
            if not preloaded:
                _LOGGER.warning("Restored pending image for %s will use on-demand blocks", mac)
            else:
                _LOGGER.info("Restored pending image for %s after radio reconnect", mac)
        except Exception:
            self._restored_pending_images.add(mac)
            _LOGGER.exception("Could not restore pending image for %s", mac)

    async def _resend_pending_firmware(self, mac: str) -> None:
        job = self.firmware_updates.get(mac)
        record = self.tags.get(mac)
        if not job or not record or not self.radio.connected.is_set():
            return
        if job.get("status") not in ("queued", "transferring"):
            return
        data_version = self._as_int(job.get("data_version"), -1)
        firmware = self.image_store.get(mac, data_version)
        if firmware is None:
            job["status"] = "failed"
            job["error"] = "Stored firmware image is missing; upload it again"
            record["pending"] = 0
            self._save_firmware_updates()
            self._save_tags()
            await self._broadcast(json.dumps({"tags": [record], "firmware": job}))
            return
        try:
            await self.radio.set_pending(mac, data_version, len(firmware), DATATYPE_FW_UPDATE, 0, 0, 10, True)
            preloaded = await self.radio.send_data(data_version, firmware)
            job["status"] = "queued"
            job["preloaded"] = bool(preloaded)
            job.pop("error", None)
            self._save_firmware_updates()
            _LOGGER.info("Restored pending firmware update for %s after radio reconnect", mac)
        except Exception:
            self._restored_pending_firmware.add(mac)
            _LOGGER.exception("Could not restore pending firmware update for %s", mac)

    async def _serve_requested_data(
        self, mac: str, data_version: int, offset: int, length: int
    ) -> None:
        try:
            data = self.image_store.get(mac, data_version)
            if data is None:
                _LOGGER.error(
                    "No stored image for DATA_NEEDED from %s (version %016X)",
                    mac, data_version,
                )
                return
            sent = await self.radio.send_data_range(
                data_version, data, offset, length
            )
            if not sent:
                _LOGGER.warning(
                    "Radio cache rejected requested image range for %s (version %016X)",
                    mac, data_version,
                )
        except Exception:
            _LOGGER.exception(
                "Failed to serve image data for %s (version %016X)", mac, data_version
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
            files = {}
            filenames = {}
            file_sizes = {}
            async for part in reader:
                # A browser may submit a file part with an empty filename. Treat
                # the known upload fields as files regardless of filename truthiness.
                is_file = part.filename is not None or part.name in ("firmware", "file", "image")
                if is_file:
                    payload = await part.read(decode=False)
                    # Keep upload payloads as immutable bytes regardless of the
                    # concrete bytes-like type returned by the multipart reader.
                    if isinstance(payload, (bytearray, memoryview)):
                        payload = bytes(payload)
                    files[part.name] = payload
                    file_sizes[part.name] = len(payload)
                    if part.filename:
                        filenames[part.name] = part.filename
                else:
                    data[part.name] = await part.text()
            if files:
                data["_files"] = files
                data["_file_sizes"] = file_sizes
            if filenames:
                data["_filenames"] = filenames
            return data
        return {}

    @staticmethod
    def _as_int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def tag_type(self, request):
        """Serve the same tag-type JSON files as the official AP.

        py-oepl requests /tagtypes/{HWTYPE}.json and expects the AP to be the
        source of truth. The H2 has no local web filesystem, so cache the
        official definitions persistently and serve them with AP semantics.
        """
        filename = str(request.match_info.get("filename", ""))
        if not re.fullmatch(r"[0-9A-Fa-f]{2,4}\.json", filename):
            raise web.HTTPBadRequest(text="Invalid tag type filename")

        cache_dir = self.data_dir / "tagtypes"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached = cache_dir / filename.upper()
        if cached.is_file():
            return web.Response(
                body=cached.read_bytes(),
                content_type="application/json",
                headers={"Cache-Control": "public, max-age=300"},
            )

        url = (
            "https://raw.githubusercontent.com/OpenEPaperLink/"
            f"OpenEPaperLink/master/resources/tagtypes/{filename[:-5].upper()}.json"
        )
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    if response.status == 404:
                        raise web.HTTPNotFound(text=f"No tag type definition for {filename}")
                    response.raise_for_status()
                    payload = await response.read()
            # Do not cache arbitrary upstream content as a tag definition.
            parsed = json.loads(payload)
            if not isinstance(parsed, dict) or not {"width", "height"} <= parsed.keys():
                raise ValueError("Invalid tag type definition")
            cached.write_bytes(payload)
            return web.Response(
                body=payload,
                content_type="application/json",
                headers={"Cache-Control": "public, max-age=300"},
            )
        except web.HTTPException:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as err:
            _LOGGER.warning("Could not load tag type %s from upstream: %s", filename, err)
            raise web.HTTPBadGateway(text="Could not load tag type definition") from err

    async def get_ssid_list(self, request):
        """Return the official response shape; ESP32-H2 has no Wi-Fi scanner."""
        return web.json_response({"scanstatus": -2, "networks": []})

    async def save_wifi_config(self, request):
        """Keep the official path explicit while reporting the H2 limitation."""
        raise web.HTTPNotImplemented(
            text="The ESP32-H2 USB bridge has no Wi-Fi interface; configure networking on the Home Assistant host"
        )

    async def backup_db(self, request):
        """Download the persistent tag database in the AP backup format."""
        payload = json.dumps(self.tags, indent=2).encode("utf-8")
        return web.Response(
            body=payload,
            content_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="tagDB.json"'},
        )

    async def restore_db(self, request):
        """Restore tag records from an AP-compatible JSON database backup."""
        parsed = await self._request_data(request)
        payload = parsed.get("_files", {}).get("file") or parsed.get("_files", {}).get("json")
        if payload is None and isinstance(parsed.get("json"), str):
            payload = parsed["json"].encode("utf-8")
        if payload is None:
            raw = await request.read()
            payload = raw if raw else None
        if not payload:
            raise web.HTTPBadRequest(text="No tag database JSON file supplied")
        try:
            restored = json.loads(payload)
        except (TypeError, ValueError) as err:
            raise web.HTTPBadRequest(text="Invalid tag database JSON") from err
        if isinstance(restored, dict) and isinstance(restored.get("tags"), list):
            records = restored["tags"]
        elif isinstance(restored, dict):
            records = list(restored.values())
        elif isinstance(restored, list):
            records = restored
        else:
            raise web.HTTPBadRequest(text="Unsupported tag database format")

        validated = {}
        for record in records:
            if not isinstance(record, dict):
                raise web.HTTPBadRequest(text="Invalid tag database record")
            mac = str(record.get("mac", "")).replace(":", "").replace("-", "").upper()
            if not re.fullmatch(r"[0-9A-F]{16}", mac):
                raise web.HTTPBadRequest(text="Invalid tag MAC in database")
            record = dict(record)
            record["mac"] = mac
            validated[mac] = record

        self.tags.update(validated)
        self._save_tags()
        await self._broadcast(json.dumps({"tags": list(validated.values())}))
        return web.json_response({"restored": len(validated)})

    async def run(self):
        runner = web.AppRunner(self.app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        _LOGGER.info("AP-compatible HTTP/WebSocket server listening on %s:%d", self.host, self.port)
        return runner