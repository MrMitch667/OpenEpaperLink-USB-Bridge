import unittest

from bridge.serial_link import SerialLink


class CapturingLink:
    async def set_pending(self, *args):
        self.args = args


class TagCommandTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_embeds_twelve_byte_payload_in_pending_metadata(self):
        link = CapturingLink()
        payload = bytes(range(12))

        await SerialLink.send_tag_command(
            link, "0102030405060708", 4, payload
        )

        self.assertEqual(
            link.args,
            (
                "0102030405060708",
                int.from_bytes(payload[:8], "little"),
                int.from_bytes(payload[8:], "little"),
                0xAF,
                4,
                0,
                10,
                False,
            ),
        )

    async def test_command_without_payload_uses_zero_data_fields(self):
        link = CapturingLink()

        await SerialLink.send_tag_command(
            link, "0102030405060708", 0
        )

        self.assertEqual(
            link.args,
            ("0102030405060708", 0, 0, 0xAF, 0, 0, 10, False),
        )

    async def test_rejects_payload_with_wrong_length(self):
        link = CapturingLink()
        with self.assertRaises(ValueError):
            await SerialLink.send_tag_command(
                link, "0102030405060708", 4, b"too short"
            )


if __name__ == "__main__":
    unittest.main()
