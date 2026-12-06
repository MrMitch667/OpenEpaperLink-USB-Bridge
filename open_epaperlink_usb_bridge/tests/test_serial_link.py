import unittest

from bridge.serial_link import SerialLink


class CapturingLink:
    def __init__(self):
        import asyncio
        self._request_lock = asyncio.Lock()
        self.active = 0
        self.max_active = 0
        self.chunks = []

    async def set_pending(self, *args):
        self.args = args

    async def _request_unlocked(self, message_type, payload):
        import asyncio
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.chunks.append((message_type, payload))
        await asyncio.sleep(0)
        self.active -= 1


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



    async def test_data_range_uses_four_chunk_window_and_absolute_offsets(self):
        import struct
        link = CapturingLink()
        data = bytes((index % 251 for index in range(1200)))

        result = await SerialLink.send_data_range(
            link, 0x1122334455667788, data, 240, 960
        )

        self.assertTrue(result)
        self.assertEqual(len(link.chunks), 4)
        self.assertEqual(link.max_active, 4)
        offsets = [
            struct.unpack("<QII", payload[:16])[1]
            for _, payload in link.chunks
        ]
        self.assertEqual(offsets, [240, 480, 720, 960])
        self.assertTrue(all(message_type == 0x06 for message_type, _ in link.chunks))

    async def test_data_range_restarts_chunk_alignment_at_each_4k_boundary(self):
        import struct
        link = CapturingLink()
        data = bytes((index % 251 for index in range(5000)))

        result = await SerialLink.send_data_range(
            link, 0x1122334455667788, data, 0, len(data)
        )

        self.assertTrue(result)
        offsets_and_lengths = [
            (struct.unpack("<QII", payload[:16])[1], len(payload) - 16)
            for _, payload in link.chunks
        ]
        self.assertEqual(
            [offset for offset, _ in offsets_and_lengths],
            list(range(0, 4081, 240)) + [4096, 4336, 4576, 4816],
        )
        for offset, length in offsets_and_lengths:
            block_offset = offset % 4096
            self.assertEqual(block_offset % 240, 0)
            self.assertLessEqual(block_offset + length, 4096)
            self.assertGreater(length, 0)
            self.assertLessEqual(length, 240)

if __name__ == "__main__":
    unittest.main()
