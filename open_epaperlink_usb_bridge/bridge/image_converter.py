"""Convert uploaded JPEGs to the OpenEPaperLink tag image format.

The initial profiles cover the Solum M3 5.85-inch BWR and BW panels. The
quantizer follows ESP32_AP-Flasher's colorquant.h bit-plane layout and
dithering modes so the output is consumable by the stock tag firmware.
"""
from __future__ import annotations

import hashlib
import io
import struct
import zlib
from dataclasses import dataclass

from PIL import Image


DATATYPE_IMG_ZLIB = 0x30


@dataclass(frozen=True)
class TagProfile:
    name: str
    bpp: int
    rotatebuffer: int
    palette: tuple[tuple[int, int, int], ...]
    compressed: bool = True


@dataclass(frozen=True)
class ConvertedImage:
    data: bytes
    data_type: int
    data_version: int
    md5_hex: str
    width: int
    height: int
    uncompressed_size: int


PROFILES = {
    # resources/tagtypes/41.json: M3 5.85", 792x272, white/black/red.
    0x41: TagProfile(
        "M3 5.85-inch BWR",
        2,
        0,
        ((255, 255, 255), (0, 0, 0), (255, 0, 0)),
    ),
    # resources/tagtypes/42.json: M3 5.85-inch monochrome.
    0x42: TagProfile(
        "M3 5.85-inch BW",
        1,
        0,
        ((255, 255, 255), (0, 0, 0)),
    ),
}


def _rgb565(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def _from_rgb565(value: int) -> tuple[int, int, int]:
    return (
        ((value >> 8) & 0xF8) | ((value >> 13) & 0x07),
        ((value >> 3) & 0xFC) | ((value >> 9) & 0x03),
        ((value << 3) & 0xF8) | ((value >> 2) & 0x07),
    )


def _is_grey(r: int, g: int, b: int) -> bool:
    return abs(r - g) < 20 and abs(b - g) < 20


def _is_coloured(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return abs(r - g) > 20 or abs(b - g) > 20


def _distance(
    r: int,
    g: int,
    b: int,
    pixel_grey: bool,
    palette: tuple[int, int, int],
    palette_coloured: bool,
) -> int:
    if pixel_grey and palette_coloured:
        return 0xFFFFFFFF
    dr, dg, db = r - palette[0], g - palette[1], b - palette[2]
    return (300 * dr * dr + 547 * dg * dg + 153 * db * db) // 100


def _ordered_mix(
    rgb: tuple[int, int, int],
    palette: list[tuple[int, int, int]],
    coloured: list[bool],
) -> tuple[int, int, int]:
    r, g, b = rgb
    grey = _is_grey(r, g, b)
    ranked = sorted(
        (
            _distance(r, g, b, grey, color, coloured[index]),
            index,
        )
        for index, color in enumerate(palette)
    )
    closest_dist, closest = ranked[0]
    second_dist, second = ranked[1]
    # The AP orders the two inks by RGB value before applying the Bayer pattern.
    if palette[second] > palette[closest]:
        closest, second = second, closest
        closest_dist, second_dist = second_dist, closest_dist
    d1 = struct.unpack("<f", struct.pack("<f", float(closest_dist)))[0]
    d2 = struct.unpack("<f", struct.pack("<f", float(second_dist)))[0]
    denominator = struct.unpack("<f", struct.pack("<f", d1 + d2))[0]
    weight = (
        struct.unpack("<f", struct.pack("<f", d1 / denominator))[0]
        if denominator else 0.0
    )
    if weight <= 0.03:
        level = 0
    elif weight < 0.30:
        level = 1
    elif weight < 0.70:
        level = 2
    elif weight < 0.97:
        level = 3
    else:
        level = 4
    return closest, second, level


def _quantize(
    image: Image.Image,
    profile: TagProfile,
    dither: int,
    rotate: int,
    invert: int,
) -> tuple[bytes, bytes, bool, int, int]:
    source_width, source_height = image.size
    rotatebuffer = profile.rotatebuffer
    if rotatebuffer % 2:
        width, height = source_height, source_width
        rotation = ((rotate + 3) % 4 + (rotatebuffer - 1)) % 4
    else:
        width, height = source_width, source_height
        rotation = (rotate + rotatebuffer) % 4

    palette = list(profile.palette)
    if invert == 1 and len(palette) >= 2:
        palette[0], palette[1] = palette[1], palette[0]
    exact = [_rgb565(color) for color in palette]
    coloured = [_is_coloured(color) for color in palette]
    pixels = list(image.getdata())

    def read_pixel(x: int, y: int) -> int:
        if rotation == 0:
            sx, sy = x, y
        elif rotation == 1:
            sx, sy = y, width - 1 - x
        elif rotation == 2:
            sx, sy = source_width - 1 - x, source_height - 1 - y
        else:
            sx, sy = height - 1 - y, x
        r, g, b = pixels[sy * source_width + sx]
        value = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        return value

    row_bytes = (width + 7) // 8
    buffer_size = row_bytes * height
    black_plane = bytearray(buffer_size)
    red_plane = bytearray(buffer_size) if profile.bpp > 1 else bytearray()
    has_red = False
    dither = dither if dither in (0, 1, 2) else 1
    error_old = [[0, 0, 0] for _ in range(width + 4)] if dither == 1 else None
    error_new = [[0, 0, 0] for _ in range(width + 4)] if dither == 1 else None
    exact_count = len(palette)
    cached_value = -1
    cached_exact = -1
    cached_mix_value = -1
    cached_mix = (0, 0, 0)

    for y in range(height):
        reverse = error_old is not None and (y % 2 == 1)
        direction = -1 if reverse else 1
        if error_new is not None:
            for entry in error_new:
                entry[0] = entry[1] = entry[2] = 0

        for i in range(width):
            x = width - 1 - i if reverse else i
            value = read_pixel(x, y)
            rgb = _from_rgb565(value)

            if value != cached_value:
                cached_value = value
                cached_exact = next(
                    (index for index in range(exact_count) if exact[index] == value),
                    -1,
                )

            if cached_exact >= 0:
                best = cached_exact
                error = (0, 0, 0)
            elif dither == 2:
                if value != cached_mix_value:
                    cached_mix = _ordered_mix(rgb, palette, coloured)
                    cached_mix_value = value
                c1, c2, level = cached_mix
                checker = (x + y) % 2
                sparse = bool((y % 2) and ((y // 2 + x) % 2))
                if level == 0:
                    best = c1
                elif level == 1:
                    best = c2 if sparse else c1
                elif level == 2:
                    best = c2 if checker else c1
                elif level == 3:
                    best = c1 if sparse else c2
                else:
                    best = c2
                error = (0, 0, 0)
            else:
                r, g, b = rgb
                grey = _is_grey(r, g, b)
                if error_old is not None:
                    incoming = error_old[x + 2]
                    adjusted = (
                        r + ((incoming[0] + 16) >> 5),
                        g + ((incoming[1] + 16) >> 5),
                        b + ((incoming[2] + 16) >> 5),
                    )
                else:
                    adjusted = (r, g, b)
                best = 0
                best_distance = _distance(
                    *adjusted, grey, palette[0], coloured[0]
                )
                for index in range(1, len(palette)):
                    if best_distance == 0:
                        break
                    distance = _distance(
                        *adjusted, grey, palette[index], coloured[index]
                    )
                    if distance < best_distance:
                        best_distance = distance
                        best = index
                if error_old is not None:
                    chosen = palette[best]
                    er = adjusted[0] - chosen[0]
                    eg = adjusted[1] - chosen[1]
                    eb = adjusted[2] - chosen[2]
                    maximum = max(abs(er), abs(eg), abs(eb))
                    if maximum > 255:
                        scale = 255.0 / maximum
                        er, eg, eb = int(er * scale), int(eg * scale), int(eb * scale)
                    error = (er, eg, eb)
                else:
                    error = (0, 0, 0)

            byte_index = y * row_bytes + x // 8
            mask = 1 << (7 - (x % 8))
            if best in (1, 3):
                black_plane[byte_index] |= mask
            if best in (2, 3):
                has_red = True
                if red_plane:
                    red_plane[byte_index] |= mask

            if error_old is not None and (error[0] or error[1] or error[2]):
                current = error_old
                following = error_new
                weights = (
                    (x + 2 + direction, 8, current),
                    (x + 2 + 2 * direction, 4, current),
                    (x, 2, following),
                    (x + 1, 4, following),
                    (x + 2, 8, following),
                    (x + 3, 4, following),
                    (x + 4, 2, following),
                )
                for index, weight, target in weights:
                    target[index][0] += error[0] * weight
                    target[index][1] += error[1] * weight
                    target[index][2] += error[2] * weight

        if error_old is not None:
            error_old, error_new = error_new, error_old

    return bytes(black_plane), bytes(red_plane), has_red, source_width, source_height


def convert_jpeg(
    image_data: bytes,
    hw_type: int,
    dither: int = 2,
    rotate: int = 0,
    invert: int = 0,
) -> ConvertedImage:
    """Convert a JPEG to a compressed OEPL image ready for DATA_CHUNK transfer."""
    profile = PROFILES.get(int(hw_type))
    if profile is None:
        raise ValueError(f"Image conversion is not yet supported for tag hardware type 0x{int(hw_type):02X}")

    try:
        with Image.open(io.BytesIO(image_data)) as opened:
            image = opened.convert("RGB")
    except Exception as err:
        raise ValueError(f"Invalid JPEG image: {err}") from err

    width, height = image.size
    if not (1 <= width <= 65535 and 1 <= height <= 65535):
        raise ValueError("Image dimensions must be between 1 and 65535 pixels")

    black, red, has_red, width, height = _quantize(
        image, profile, int(dither), int(rotate) % 4, int(invert)
    )
    header = bytearray(6)
    header[0] = 6
    if profile.rotatebuffer % 2:
        header[1:3] = height.to_bytes(2, "little")
        header[3:5] = width.to_bytes(2, "little")
    else:
        header[1:3] = width.to_bytes(2, "little")
        header[3:5] = height.to_bytes(2, "little")
    header[5] = 2 if has_red and profile.bpp > 1 else 1

    uncompressed = bytes(header) + black
    if header[5] == 2:
        uncompressed += red

    if profile.compressed:
        compressor = zlib.compressobj(level=9, wbits=12)
        compressed = compressor.compress(uncompressed) + compressor.flush()
        output = len(uncompressed).to_bytes(4, "little") + compressed
    else:
        output = uncompressed

    digest = hashlib.md5(output).digest()
    return ConvertedImage(
        data=output,
        data_type=DATATYPE_IMG_ZLIB if profile.compressed else 0x20 + (header[5] - 1),
        data_version=int.from_bytes(digest[:8], "little"),
        md5_hex=digest.hex(),
        width=width,
        height=height,
        uncompressed_size=len(uncompressed),
    )
