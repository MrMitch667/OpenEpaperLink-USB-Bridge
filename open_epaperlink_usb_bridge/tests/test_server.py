import asyncio
import hashlib
import io
import json
import tempfile
import unittest
from types import SimpleNamespace

from PIL import Image

from bridge.image_store import ImageStore
from bridge.server import APServer


class FakeRadio:
    def __init__(self):
        self.connected = asyncio.Event()
        self.connected.set()
        self.status = {}
        self.commands = []
        self.cancelled = []
        self.pending = []
        self.sent_data = []
        self.data_ranges = []
        self.configs = []

    async def set_config(self, *args):
        self.configs.append(args)

    async def send_tag_command(self, mac, command, payload=None):
        self.commands.append((mac, command, payload))

    async def cancel_pending(self, mac):
        self.cancelled.append(mac)

    async def set_pending(self, *args):
        self.pending.append(args)

    async def send_data(self, data_version, data):
        self.sent_data.append((data_version, data))
        return True

    async def send_data_range(self, data_version, data, offset, length):
        self.data_ranges.append((data_version, offset, length))
        return True


class FormRequest:
    content_type = "application/x-www-form-urlencoded"

    def __init__(self, values):
        self.values = values

    async def post(self):
        return self.values


class MultipartPart:
    def __init__(self, name, value=None, filename=None):
        self.name = name
        self.value = value
        self.filename = filename

    async def read(self, decode=False):
        return self.value

    async def text(self):
        return self.value


class MultipartReader:
    def __init__(self, parts):
        self.parts = parts

    def __aiter__(self):
        self._iterator = iter(self.parts)
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration


class MultipartRequest:
    content_type = "multipart/form-data"

    def __init__(self, parts):
        self.parts = parts

    async def multipart(self):
        return MultipartReader(self.parts)


class APServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.server = APServer(
            FakeRadio(), image_store=ImageStore(self.temp_dir.name)
        )
        self.addCleanup(self.temp_dir.cleanup)

    async def test_full_checkin_populates_stock_ap_tag_fields(self):
        event = {
            "type": "checkin",
            "mac": "0102030405060708",
            "kind": 0,
            "channel": 25,
            "rssi": -70,
            "lqi": 200,
            "tag_data": {
                "last_packet_lqi": 180,
                "last_packet_rssi": -61,
                "temperature": 22,
                "battery_mv": 2970,
                "hw_type": 0x41,
                "wakeup_reason": 0xFC,
                "capabilities": 3,
                "current_channel": 25,
                "software_version": 0x002B,
            },
        }

        await self.server.publish_radio_event(event)
        tag = self.server.tags["0102030405060708"]

        self.assertEqual(tag["mac"], "0102030405060708")
        self.assertEqual(tag["hwType"], 0x41)
        self.assertEqual(tag["batteryMv"], 2970)
        self.assertEqual(tag["temperature"], 22)
        self.assertEqual(tag["RSSI"], -61)
        self.assertEqual(tag["LQI"], 180)
        self.assertEqual(tag["wakeupReason"], 0xFC)
        self.assertEqual(tag["ver"], 0x002B)
        self.assertEqual(len(tag["hash"]), 32)

    async def test_short_checkin_does_not_erase_tag_metadata(self):
        await self.server.publish_radio_event({
            "type": "checkin",
            "mac": "0102030405060708",
            "kind": 0,
            "tag_data": {
                "last_packet_rssi": -55,
                "last_packet_lqi": 170,
                "temperature": 20,
                "battery_mv": 3000,
                "hw_type": 0x41,
                "wakeup_reason": 0,
                "capabilities": 3,
                "current_channel": 25,
                "software_version": 0x002B,
            },
        })
        await self.server.publish_radio_event({
            "type": "checkin",
            "mac": "0102030405060708",
            "kind": 1,
            "tag_data": {},
        })

        tag = self.server.tags["0102030405060708"]
        self.assertEqual(tag["hwType"], 0x41)
        self.assertEqual(tag["batteryMv"], 3000)
        self.assertEqual(tag["RSSI"], -55)

    async def test_get_db_supports_stock_ap_pagination(self):
        for index in range(20):
            mac = f"{index:016X}"
            self.server.tags[mac] = {
                "mac": mac,
                "alias": f"tag-{index}-" + ("x" * 450),
            }

        first = await self.server.get_db(SimpleNamespace(query={}))
        first_data = json.loads(first.text)
        self.assertGreater(first_data["continu"], 0)
        self.assertLess(len(first_data["tags"]), 20)

        second = await self.server.get_db(
            SimpleNamespace(query={"pos": str(first_data["continu"])})
        )
        second_data = json.loads(second.text)
        self.assertEqual(second_data["continu"], 0)

        first_macs = {tag["mac"] for tag in first_data["tags"]}
        second_macs = {tag["mac"] for tag in second_data["tags"]}
        self.assertFalse(first_macs.intersection(second_macs))
        self.assertEqual(len(first_macs | second_macs), 20)

    async def test_get_db_rejects_negative_position(self):
        with self.assertRaises(Exception):
            await self.server.get_db(SimpleNamespace(query={"pos": "-1"}))



    async def test_tag_command_uses_radio_command_data(self):
        await self.server.publish_radio_event({
            "type": "checkin", "mac": "0102030405060708", "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        response = await self.server.tag_command(
            FormRequest({"mac": "0102030405060708", "cmd": "reboot"})
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            self.server.radio.commands,
            [("0102030405060708", 0, None)],
        )

    async def test_clear_cancels_radio_pending_data(self):
        await self.server.publish_radio_event({
            "type": "checkin", "mac": "0102030405060708", "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        response = await self.server.tag_command(
            FormRequest({"mac": "0102030405060708", "cmd": "clear"})
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.server.radio.cancelled, ["0102030405060708"])

    async def test_led_flash_accepts_exactly_twelve_bytes(self):
        await self.server.publish_radio_event({
            "type": "checkin", "mac": "0102030405060708", "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        pattern = "0102030405060708090a0b0c"
        response = await self.server.led_flash(
            SimpleNamespace(query={"mac": "0102030405060708", "pattern": pattern})
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            self.server.radio.commands[-1],
            ("0102030405060708", 4, bytes.fromhex(pattern)),
        )


    async def test_image_upload_converts_and_queues_tag_data(self):
        image = Image.new("RGB", (8, 1))
        image.putdata([
            (255, 255, 255), (0, 0, 0), (255, 0, 0), (255, 255, 255),
            (255, 255, 255), (0, 0, 0), (255, 0, 0), (255, 255, 255),
        ])
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        await self.server.publish_radio_event({
            "type": "checkin", "mac": "0102030405060708", "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        request = MultipartRequest([
            MultipartPart("mac", "0102030405060708"),
            MultipartPart("dither", "0"),
            MultipartPart("lut", "2"),
            MultipartPart("ttl", "5"),
            MultipartPart("contentmode", "24"),
            MultipartPart("preloadtype", "3"),
            MultipartPart("preloadlut", "2"),
            MultipartPart("image", buffer.getvalue(), "test.png"),
        ])

        response = await self.server.image_upload(request)

        self.assertEqual(response.status, 200)
        self.assertEqual(len(self.server.radio.pending), 1)
        pending = self.server.radio.pending[0]
        self.assertEqual(pending[0], "0102030405060708")
        self.assertEqual(pending[3], 0x30)
        self.assertEqual(pending[4], 0x1E)  # preload flag, special type 3, LUT 2
        self.assertEqual(pending[5], 0)
        self.assertEqual(pending[6], 5)
        self.assertTrue(pending[7])
        self.assertEqual(len(self.server.radio.sent_data), 1)
        version, image_data = self.server.radio.sent_data[0]
        self.assertEqual(
            self.server.image_store.get("0102030405060708", version),
            image_data,
        )
        self.assertEqual(self.server.tags["0102030405060708"]["pending"], 1)

    async def test_data_needed_is_served_from_persistent_image_store(self):
        image_data = b"prepared-tag-image"
        version = 0x1122334455667788
        self.server.image_store.save("0102030405060708", version, image_data)

        await self.server._serve_requested_data(
            "0102030405060708", version, 0, len(image_data)
        )

        self.assertEqual(
            self.server.radio.data_ranges,
            [(version, 0, len(image_data))],
        )


    async def test_ap_config_is_persisted_and_radio_settings_are_applied(self):
        response = await self.server.save_ap_config(FormRequest({
            "channel": "20",
            "led": "100",
            "lock": "1",
            "alias": "Test H2 AP",
        }))
        self.assertEqual(response.status, 200)
        self.assertEqual(self.server.radio.configs, [(20, 255, 127, 2, 100)])

        reloaded = APServer(
            FakeRadio(), image_store=ImageStore(self.temp_dir.name)
        )
        self.assertEqual(reloaded.config["channel"], "20")
        self.assertEqual(reloaded.config["alias"], "Test H2 AP")
        config_response = await reloaded.get_ap_config(None)
        config = json.loads(config_response.text)
        self.assertEqual(config["H2"], "1")
        self.assertEqual(config["C6"], "0")
        self.assertEqual(config["apstate"], "1")


    async def test_refresh_requeues_last_delivered_image(self):
        mac = "0102030405060708"
        await self.server.publish_radio_event({
            "type": "checkin", "mac": mac, "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        image_data = b"previously-delivered-tag-image"
        digest = hashlib.md5(image_data).digest()
        version = int.from_bytes(digest[:8], "little")
        self.server.image_store.save(mac, version, image_data)
        record = self.server.tags[mac]
        record.update({
            "hash": digest.hex(),
            "imgtype": 0x30,
            "lut": 2,
            "modecfgjson": json.dumps({"ttl": 5}),
        })

        response = await self.server.tag_command(
            FormRequest({"mac": mac, "cmd": "refresh"})
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(self.server.radio.pending[-1][1], version)
        self.assertEqual(self.server.radio.pending[-1][3:7], (0x30, 2, 0, 5))
        self.assertEqual(self.server.radio.sent_data[-1], (version, image_data))
        reloaded = APServer(
            FakeRadio(), image_store=ImageStore(self.temp_dir.name)
        )
        self.assertIn(mac, reloaded.pending_images)
        self.assertEqual(reloaded.pending_images[mac]["data_version"], version)

    async def test_tag_alias_is_persisted_by_save_cfg(self):
        mac = "0102030405060708"
        await self.server.publish_radio_event({
            "type": "checkin", "mac": mac, "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002B,
            },
        })
        response = await self.server.save_tag_config(
            FormRequest({"mac": mac, "alias": "Kitchen display"})
        )
        self.assertEqual(response.status, 200)

        reloaded = APServer(
            FakeRadio(), image_store=ImageStore(self.temp_dir.name)
        )
        self.assertEqual(reloaded.tags[mac]["alias"], "Kitchen display")


    async def test_get_db_can_lookup_one_tag_by_mac(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "alias": "test"}
        response = await self.server.get_db(
            SimpleNamespace(query={"mac": mac})
        )
        result = json.loads(response.text)
        self.assertEqual(result["tags"], [{"mac": mac, "alias": "test"}])
        self.assertEqual(result["continu"], 0)


    async def test_radio_reconnect_applies_config_and_marks_pending_images(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 1}
        self.server.pending_images[mac] = {
            "data_version": 123, "md5_hex": "00" * 16, "data_type": 0x30,
        }

        await self.server.publish_radio_event({"type": "connected"})

        self.assertEqual(self.server.radio.configs[-1], (25, 255, 127, 0, 255))
        self.assertIn(mac, self.server._restored_pending_images)

    async def test_restores_pending_image_from_store(self):
        mac = "0102030405060708"
        image_data = b"pending-image-data"
        version = 0x12345678
        self.server.tags[mac] = {
            "mac": mac, "pending": 1, "lut": 2,
            "modecfgjson": json.dumps({"ttl": 4}),
        }
        self.server.pending_images[mac] = {
            "data_version": version, "md5_hex": "00" * 16, "data_type": 0x30,
        }
        self.server.image_store.save(mac, version, image_data)

        await self.server._resend_pending_image(mac)

        self.assertEqual(self.server.radio.pending[-1][1], version)
        self.assertEqual(self.server.radio.pending[-1][4], 2)
        self.assertEqual(self.server.radio.sent_data[-1], (version, image_data))


    @staticmethod
    def make_nrf52811_ota_image():
        import struct
        image = bytearray([0xFF] * 8192)
        struct.pack_into("<II", image, 0, 0x20005000, 0x00004001)
        return bytes(image)

    async def test_multipart_parser_keeps_firmware_file_even_with_empty_filename(self):
        payload = self.make_nrf52811_ota_image()
        request = MultipartRequest([
            MultipartPart("mac", "0102030405060708"),
            MultipartPart("firmware", payload, ""),
        ])

        parsed = await self.server._request_data(request)

        self.assertEqual(parsed["_files"]["firmware"], payload)
        self.assertEqual(parsed["_file_sizes"]["firmware"], len(payload))
        self.assertNotIn("_filenames", parsed)


    async def test_build_firmware_options_uses_hardware_mapping_and_only_ota_images(self):
        mapping = [{
            "41": {"type": "SOL_M3_Uni_ota", "version": "002D", "md5": "0" * 32}
        }]
        files = [
            {"name": "SOL_M3_Uni_ota_0027.bin"},
            {"name": "SOL_M3_Uni_ota_0029.bin"},
            {"name": "SOL_M3_Uni_ota_002D.bin"},
            {"name": "SOL_M3_Uni_full_002D.bin"},
            {"name": "SOL_M3_Uni_ota_002D.hex"},
            {"name": "OTHER_ota_002D.bin"},
        ]

        options = self.server.build_firmware_options(0x41, mapping, files)

        self.assertEqual(options["firmware_type"], "SOL_M3_Uni_ota")
        self.assertEqual(options["latest_version"], "002D")
        self.assertEqual(
            [item["version"] for item in options["versions"]],
            ["002D", "0029", "0027"],
        )
        self.assertTrue(options["versions"][0]["latest"])
        self.assertFalse(any("full" in item["filename"] for item in options["versions"]))

    async def test_build_firmware_options_supports_mapping_names_without_ota_suffix(self):
        mapping = [{"00": {"type": "SOL_M2_154_SSD", "version": "0029"}}]
        files = [
            {"name": "SOL_M2_154_SSD_0027.bin"},
            {"name": "SOL_M2_154_SSD_0029.bin"},
            {"name": "SOL_M2_154_SSD_full_0029.bin"},
        ]

        options = self.server.build_firmware_options(0x00, mapping, files)

        self.assertEqual(
            [item["version"] for item in options["versions"]],
            ["0029", "0027"],
        )

    async def test_firmware_versions_returns_versions_for_selected_tag_type(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {
            "mac": mac, "alias": "Kitchen", "hwType": 0x41, "ver": 0x002B,
        }
        mapping = [{"41": {"type": "SOL_M3_Uni_ota", "version": "002D"}}]
        files = [{"name": "SOL_M3_Uni_ota_002B.bin"}, {"name": "SOL_M3_Uni_ota_002D.bin"}]

        async def fake_catalog():
            return mapping, files

        self.server._fetch_firmware_catalog = fake_catalog
        response = await self.server.firmware_versions(
            SimpleNamespace(query={"mac": mac})
        )
        result = json.loads(response.text)

        self.assertEqual(result["mac"], mac)
        self.assertEqual(result["hw_type"], 0x41)
        self.assertEqual(result["current_version"], 0x002B)
        self.assertEqual(result["latest_version"], "002D")
        self.assertEqual(result["versions"][0]["version"], "002D")

    async def test_firmware_fetch_downloads_and_queues_selected_official_version(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 0, "ver": 0x002B, "hwType": 0x41}
        mapping = [{"41": {"type": "SOL_M3_Uni_ota", "version": "002D"}}]
        files = [{"name": "SOL_M3_Uni_ota_002B.bin"}, {"name": "SOL_M3_Uni_ota_002D.bin"}]

        async def fake_catalog():
            return mapping, files

        async def fake_download(url):
            self.assertTrue(url.endswith("/SOL_M3_Uni_ota_002B.bin"))
            return self.make_nrf52811_ota_image()

        self.server._fetch_firmware_catalog = fake_catalog
        self.server._download_upstream_firmware = fake_download
        response = await self.server.firmware_fetch(
            FormRequest({"mac": mac, "version": "002B"})
        )
        result = json.loads(response.text)

        self.assertEqual(response.status, 202)
        self.assertEqual(result["update"]["filename"], "SOL_M3_Uni_ota_002B.bin")
        self.assertEqual(self.server.radio.pending[0][3], 0x03)
        self.assertEqual(self.server.firmware_updates[mac]["status"], "queued")

    async def test_firmware_fetch_rejects_version_not_for_selected_tag(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 0, "ver": 0x002B, "hwType": 0x41}

        async def fake_catalog():
            return (
                [{"41": {"type": "SOL_M3_Uni_ota", "version": "002D"}}],
                [{"name": "SOL_M3_Uni_ota_002D.bin"}],
            )

        self.server._fetch_firmware_catalog = fake_catalog
        with self.assertRaises(Exception) as context:
            await self.server.firmware_fetch(FormRequest({"mac": mac, "version": "FFFF"}))
        self.assertEqual(context.exception.status, 400)

    async def test_firmware_upload_queues_nrf52811_ota_data_type(self):
        mac = "0102030405060708"
        await self.server.publish_radio_event({
            "type": "checkin", "mac": mac, "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002D,
            },
        })
        firmware = self.make_nrf52811_ota_image()
        request = MultipartRequest([
            MultipartPart("mac", mac),
            MultipartPart("confirm", "yes"),
            MultipartPart("firmware", firmware, "Newton_M3_Universal-ota.bin"),
        ])

        response = await self.server.firmware_upload(request)

        self.assertEqual(response.status, 202)
        self.assertEqual(self.server.radio.pending[-1], (
            mac, int.from_bytes(hashlib.md5(firmware).digest()[:8], "little"),
            len(firmware), 0x03, 0, 0, 10, True,
        ))
        self.assertEqual(self.server.radio.sent_data[-1][1], firmware)
        self.assertEqual(self.server.firmware_updates[mac]["status"], "queued")
        self.assertEqual(self.server.tags[mac]["pending"], 1)

    async def test_firmware_validator_accepts_bytearray_payload(self):
        image = bytearray(self.make_nrf52811_ota_image())
        self.server.validate_tag_firmware(image)

    async def test_firmware_upload_rejects_full_flash_or_invalid_vectors(self):
        image = bytearray(self.make_nrf52811_ota_image())
        image[4:8] = (0x00001001).to_bytes(4, "little")
        with self.assertRaisesRegex(ValueError, "reset vector"):
            self.server.validate_tag_firmware(bytes(image))

    async def test_firmware_upload_requires_confirmation(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 0, "ver": 0x002D}
        request = MultipartRequest([
            MultipartPart("mac", mac),
            MultipartPart("firmware", self.make_nrf52811_ota_image(), "firmware.bin"),
        ])
        with self.assertRaises(Exception) as context:
            await self.server.firmware_upload(request)
        self.assertEqual(context.exception.status, 400)
        self.assertIn("Explicit firmware compatibility confirmation", context.exception.text)

    async def test_firmware_update_completes_after_new_version_checks_in(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 0, "ver": 0x002D}
        request = MultipartRequest([
            MultipartPart("mac", mac),
            MultipartPart("confirm", "yes"),
            MultipartPart("firmware", self.make_nrf52811_ota_image(), "firmware.bin"),
        ])
        await self.server.firmware_upload(request)
        await self.server.publish_radio_event({"type": "transfer_complete", "mac": mac})
        self.assertEqual(self.server.firmware_updates[mac]["status"], "transferred")
        self.assertEqual(self.server.tags[mac]["pending"], 0)

        await self.server.publish_radio_event({
            "type": "checkin", "mac": mac, "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002E,
            },
        })
        self.assertEqual(self.server.firmware_updates[mac]["status"], "completed")
        self.assertEqual(self.server.firmware_updates[mac]["reported_version"], 0x002E)


    async def test_firmware_update_reports_return_with_same_version(self):
        mac = "0102030405060708"
        self.server.tags[mac] = {"mac": mac, "pending": 0, "ver": 0x002D}
        request = MultipartRequest([
            MultipartPart("mac", mac),
            MultipartPart("confirm", "yes"),
            MultipartPart("firmware", self.make_nrf52811_ota_image(), "firmware.bin"),
        ])
        await self.server.firmware_upload(request)
        await self.server.publish_radio_event({"type": "transfer_complete", "mac": mac})
        await self.server.publish_radio_event({
            "type": "checkin", "mac": mac, "kind": 0,
            "tag_data": {
                "last_packet_rssi": -50, "last_packet_lqi": 180,
                "temperature": 21, "battery_mv": 3000, "hw_type": 0x41,
                "wakeup_reason": 0, "capabilities": 3,
                "current_channel": 25, "software_version": 0x002D,
            },
        })
        job = self.server.firmware_updates[mac]
        self.assertEqual(job["status"], "returned_same_version")
        self.assertEqual(job["reported_version"], 0x002D)

if __name__ == "__main__":
    unittest.main()
