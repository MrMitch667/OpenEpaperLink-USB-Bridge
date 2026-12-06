import unittest

from bridge.protocol import (
    parse_capabilities,
    Frame, cobs_decode, cobs_encode, crc16_ccitt,
    decode_frame, encode_frame, decode_avail_data_req, decode_checkin,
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



class CheckinDecodeTests(unittest.TestCase):
    def test_decodes_full_tag_avail_data_request(self):
        import struct

        adr = struct.pack(
            "<BBbbHBBBHBB8s",
            0x5A, 180, -61, 23, 2970, 0x41, 0xFC, 0x03,
            0x002B, 25, 0, bytes(range(8)),
        )
        decoded = decode_avail_data_req(adr)
        self.assertEqual(decoded["last_packet_lqi"], 180)
        self.assertEqual(decoded["last_packet_rssi"], -61)
        self.assertEqual(decoded["temperature"], 23)
        self.assertEqual(decoded["battery_mv"], 2970)
        self.assertEqual(decoded["hw_type"], 0x41)
        self.assertEqual(decoded["wakeup_reason"], 0xFC)
        self.assertEqual(decoded["capabilities"], 0x03)
        self.assertEqual(decoded["software_version"], 0x002B)
        self.assertEqual(decoded["current_channel"], 25)
        self.assertEqual(decoded["reserved"], "0001020304050607")

    def test_checkin_includes_decoded_tag_data(self):
        import struct

        adr = struct.pack("<BBbbHBBBHBB8s", 0, 170, -55, 21, 3000, 0x41, 0, 3, 0x2B, 25, 0, bytes(8))
        payload = struct.pack(
            "<8sIbBBBHBQB21s",
            bytes.fromhex("0102030405060708"), 1234, -70, 200, 0, 25,
            0x4447, 0, 0, 0, adr,
        )
        decoded = decode_checkin(payload)
        self.assertEqual(decoded["mac"], "0102030405060708")
        self.assertEqual(decoded["tag_data"]["battery_mv"], 3000)
        self.assertEqual(decoded["tag_data"]["hw_type"], 0x41)

    def test_rejects_invalid_avail_data_request_length(self):
        with self.assertRaises(ValueError):
            decode_avail_data_req(bytes(20))

if __name__ == "__main__":
    unittest.main()
