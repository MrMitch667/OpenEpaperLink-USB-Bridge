import hashlib
import io
import unittest
import zlib

from PIL import Image

from bridge.image_converter import convert_jpeg


def make_png(pixels, size):
    image = Image.new("RGB", size)
    image.putdata(pixels)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class ImageConverterTests(unittest.TestCase):
    def test_bwr_image_uses_oepl_header_and_bit_planes(self):
        pixels = [
            (255, 255, 255), (0, 0, 0), (255, 0, 0), (255, 255, 255),
            (255, 255, 255), (0, 0, 0), (255, 0, 0), (255, 255, 255),
        ]
        converted = convert_jpeg(
            make_png(pixels, (8, 1)), hw_type=0x41, dither=0
        )

        self.assertEqual(converted.data_type, 0x30)
        self.assertEqual(
            converted.data_version,
            int.from_bytes(hashlib.md5(converted.data).digest()[:8], "little"),
        )
        expected_size = int.from_bytes(converted.data[:4], "little")
        decoded = zlib.decompress(converted.data[4:])
        self.assertEqual(expected_size, 8)
        self.assertEqual(len(decoded), expected_size)
        self.assertEqual(decoded[:6], bytes((6, 8, 0, 1, 0, 2)))
        self.assertEqual(decoded[6], 0x44)  # black pixels at x=1 and x=5
        self.assertEqual(decoded[7], 0x22)  # red pixels at x=2 and x=6

    def test_monochrome_image_omits_unused_red_plane(self):
        pixels = [
            (255, 255, 255), (0, 0, 0), (255, 255, 255), (0, 0, 0),
            (255, 255, 255), (0, 0, 0), (255, 255, 255), (0, 0, 0),
        ]
        converted = convert_jpeg(
            make_png(pixels, (8, 1)), hw_type=0x41, dither=0
        )
        decoded = zlib.decompress(converted.data[4:])
        self.assertEqual(decoded[:6], bytes((6, 8, 0, 1, 0, 1)))
        self.assertEqual(decoded[6], 0x55)
        self.assertEqual(len(decoded), 7)


    def test_burkes_and_ordered_dithering_produce_valid_payloads(self):
        pixels = []
        for y in range(8):
            for x in range(16):
                value = int((x + y) / 22 * 255)
                pixels.append((value, value, value))
        image_data = make_png(pixels, (16, 8))

        for dither in (1, 2):
            with self.subTest(dither=dither):
                converted = convert_jpeg(
                    image_data, hw_type=0x41, dither=dither
                )
                decoded = zlib.decompress(converted.data[4:])
                self.assertEqual(decoded[0], 6)
                self.assertEqual(int.from_bytes(decoded[1:3], "little"), 16)
                self.assertEqual(int.from_bytes(decoded[3:5], "little"), 8)
                self.assertIn(decoded[5], (1, 2))

    def test_unknown_hardware_type_is_rejected(self):
        with self.assertRaises(ValueError):
            convert_jpeg(make_png([(255, 255, 255)], (1, 1)), hw_type=0x99)


if __name__ == "__main__":
    unittest.main()
