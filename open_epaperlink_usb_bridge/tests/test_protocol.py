import unittest

from bridge.protocol import (
    Frame, cobs_decode, cobs_encode, crc16_ccitt,
    decode_frame, encode_frame,
)


class ProtocolTests(unittest.TestCase):
    def test_crc_known_vector(self):
        self.assertEqual(crc16_ccitt(b"123456789"), 0x29B1)

    def test_cobs_roundtrip(self):
        for payload in (b"", b"\x00", b"abc", bytes(range(256)), b"a\x00b\x00c"):
            self.assertEqual(cobs_decode(cobs_encode(payload)), payload)

    def test_frame_roundtrip(self):
        frame = Frame(0x01, 0xFE, 0, b"\x00hello\xff")
        decoded = decode_frame(encode_frame(frame)[:-1])
        self.assertEqual(decoded.message_type, frame.message_type)
        self.assertEqual(decoded.sequence, frame.sequence)
        self.assertEqual(decoded.flags, frame.flags)
        self.assertEqual(decoded.payload, frame.payload)

    def test_crc_rejects_corruption(self):
        encoded = bytearray(encode_frame(Frame(1, 1, 0, b"payload"))[:-1])
        encoded[-1] ^= 0x01
        with self.assertRaises(ValueError):
            decode_frame(bytes(encoded))


if __name__ == "__main__":
    unittest.main()
