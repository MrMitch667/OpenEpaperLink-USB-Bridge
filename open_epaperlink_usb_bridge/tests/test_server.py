import asyncio
import json
import unittest
from types import SimpleNamespace

from bridge.server import APServer


class FakeRadio:
    def __init__(self):
        self.connected = asyncio.Event()
        self.status = {}


class APServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = APServer(FakeRadio())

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


if __name__ == "__main__":
    unittest.main()
