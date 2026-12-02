import unittest

from bridge.serial_link import parse_capabilities
from bridge.protocol import (
    Frame, cobs_decode, cobs_encode, crc16_ccitt,
    decode_frame, encode_frame,
)


class CapabilityParsingTests(unittest.TestCase):
    def test_parses_concatenated_firmware_nfo_response(self):
        response = (
            b"ACK> TYP>C6 VER>0025 MAC>DDA1C2FEFFB73148 "
            b"ZCH>19ZPW>0APEN>00NOP>00CAP>004B"
        )
        self.assertEqual(parse_capabilities(response), 0x004B)

    def test_parses_capability_field_with_whitespace(self):
        self.assertEqual(parse_capabilities("ACK> TYP>C6 CAP>000B"), 0x000B)

    def test_rejects_missing_or_malformed_capability_field(self):
        for response in ("ACK> TYP>C6", "CAP>00ZZ", "CAP>004"):
            with self.subTest(response=response):
                with self.assertRaises(ValueError):
                    parse_capabilities(response)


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
