"""OpenEPaperLink radio protocol v2 framing and message definitions.

Protocol source of truth:
https://github.com/MrMitch667/OpenEpaperLink/blob/feature/h2-usb-homeassistant/docs/design/radio-protocol-v2.md
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass

MAX_PAYLOAD = 256
HEADER = struct.Struct("<BBB")
CRC = struct.Struct("<H")

HELLO = 0x01
HEARTBEAT = 0x02
SET_CONFIG = 0x03
SET_PENDING = 0x04
CANCEL_PENDING = 0x05
DATA_CHUNK = 0x06
DATA_DROP = 0x07
GET_STATS = 0x08
ALLOW_CLEAR = 0x09
ALLOW_ADD = 0x0A
ALLOW_REMOVE = 0x0B

HELLO_REPLY = 0x81
STATUS = 0x82
CHECKIN = 0x40
DATA_NEEDED = 0x41
BLOCK_SERVED = 0x42
XFER_COMPLETE = 0x43
XFER_TIMEOUT = 0x44
TAG_RETURN_DATA = 0x45
LOG = 0x46
ACK = 0x7E
NAK = 0x7F

RESPONSE_TYPES = {HELLO_REPLY, STATUS, ACK, NAK}


def parse_capabilities(response: bytes | str) -> int:
    """Extract the four-digit CAP bitmask from an ASCII NFO response.

    Firmware builds may concatenate fields (for example NOP>00CAP>004B)
    rather than separating them with whitespace.
    """
    text = response.decode("ascii", errors="replace") if isinstance(response, bytes) else response
    match = re.search(r"CAP>([0-9A-Fa-f]{4})(?![0-9A-Fa-f])", text)
    if not match:
        raise ValueError("NFO response does not contain a valid four-digit CAP field")
    return int(match.group(1), 16)


class FrameError(ValueError):
    """Invalid or corrupted protocol frame."""


@dataclass(slots=True)
class Frame:
    message_type: int
    sequence: int
    flags: int
    payload: bytes


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def cobs_encode(data: bytes) -> bytes:
    output = bytearray([0])
    code_index = 0
    code = 1
    for byte in data:
        if byte == 0:
            output[code_index] = code
            code_index = len(output)
            output.append(0)
            code = 1
        else:
            output.append(byte)
            code += 1
            if code == 0xFF:
                output[code_index] = code
                code_index = len(output)
                output.append(0)
                code = 1
    output[code_index] = code
    return bytes(output)


def cobs_decode(data: bytes) -> bytes:
    if not data:
        raise FrameError("empty COBS frame")
    output = bytearray()
    index = 0
    while index < len(data):
        code = data[index]
        if code == 0:
            raise FrameError("zero byte inside COBS frame")
        index += 1
        end = index + code - 1
        if end > len(data):
            raise FrameError("COBS code exceeds frame length")
        output.extend(data[index:end])
        index = end
        if code != 0xFF and index < len(data):
            output.append(0)
    return bytes(output)


def encode_frame(frame: Frame) -> bytes:
    if len(frame.payload) > MAX_PAYLOAD:
        raise FrameError(f"payload exceeds {MAX_PAYLOAD} bytes")
    body = HEADER.pack(frame.message_type, frame.sequence, frame.flags) + frame.payload
    body += CRC.pack(crc16_ccitt(body))
    return cobs_encode(body) + b"\x00"


def decode_frame(encoded: bytes) -> Frame:
    raw = cobs_decode(encoded)
    if len(raw) < HEADER.size + CRC.size:
        raise FrameError("frame is shorter than header and CRC")
    body, supplied_crc = raw[:-2], CRC.unpack(raw[-2:])[0]
    if crc16_ccitt(body) != supplied_crc:
        raise FrameError("CRC mismatch")
    message_type, sequence, flags = HEADER.unpack(body[:HEADER.size])
    payload = body[HEADER.size:]
    if len(payload) > MAX_PAYLOAD:
        raise FrameError("payload too large")
    return Frame(message_type, sequence, flags, payload)


def decode_hello_reply(payload: bytes) -> dict:
    if len(payload) != 21:
        raise FrameError(f"HELLO_REPLY must be 21 bytes, got {len(payload)}")
    major, minor, fw, hw, mac, caps, max_payload, cache_kb, pending_slots = struct.unpack(
        "<BBHB8sHHHH", payload
    )
    return {
        "protocol_major": major,
        "protocol_minor": minor,
        "firmware_version": fw,
        "hardware_type": hw,
        "mac": mac.hex(":"),
        "capabilities": caps,
        "max_payload": max_payload,
        "cache_kb": cache_kb,
        "pending_slots": pending_slots,
    }


def decode_status(payload: bytes) -> dict:
    if len(payload) != 31:
        raise FrameError(f"STATUS must be 31 bytes, got {len(payload)}")
    values = struct.unpack("<IBBbBHHHIIHHHHB", payload)
    keys = (
        "uptime_ms", "channel", "subghz_channel", "tx_power_dbm",
        "last_reset_reason", "pending", "pending_idle", "cache_used_kb",
        "rx_frames", "tx_frames", "late_requests_skipped",
        "serial_crc_errors", "serial_overflows", "retransmits", "events_queued",
    )
    return dict(zip(keys, values, strict=True))


def decode_avail_data_req(payload: bytes) -> dict:
    """Decode the 21-byte tag AvailDataReq carried in a full CHECKIN.

    The radio envelope also contains receiver-side RSSI/LQI. These fields are
    the tag's own reported status and are what the standard AP stores in its
    tag database. Short check-ins carry an all-zero ADR.
    """
    if len(payload) != 21:
        raise FrameError(f"AvailDataReq must be 21 bytes, got {len(payload)}")
    (
        checksum, last_packet_lqi, last_packet_rssi, temperature, battery_mv,
        hw_type, wakeup_reason, capabilities, software_version, current_channel,
        custom_mode, reserved,
    ) = struct.unpack("<BBbbHBBBHBB8s", payload)
    return {
        "checksum": checksum,
        "last_packet_lqi": last_packet_lqi,
        "last_packet_rssi": last_packet_rssi,
        "temperature": temperature,
        "battery_mv": battery_mv,
        "hw_type": hw_type,
        "wakeup_reason": wakeup_reason,
        "capabilities": capabilities,
        "software_version": software_version,
        "current_channel": current_channel,
        "custom_mode": custom_mode,
        "reserved": reserved.hex(),
    }


def decode_checkin(payload: bytes) -> dict:
    if len(payload) != 49:
        raise FrameError(f"CHECKIN must be 49 bytes, got {len(payload)}")
    mac, timestamp, rssi, lqi, radio, channel, pan, kind, answered_ver, answered_type, adr = struct.unpack(
        "<8sIbBBBHBQB21s", payload
    )
    return {
        "mac": mac.hex().upper(),
        "timestamp_us": timestamp,
        "rssi": rssi,
        "lqi": lqi,
        "radio": radio,
        "channel": channel,
        "pan": pan,
        "kind": kind,
        "answered_version": answered_ver,
        "answered_type": answered_type,
        "adr": adr.hex(),
        "tag_data": decode_avail_data_req(adr),
    }


def decode_data_needed(payload: bytes) -> dict:
    if len(payload) != 26:
        raise FrameError(f"DATA_NEEDED must be 26 bytes, got {len(payload)}")
    mac, version, offset, length, wait_ms = struct.unpack("<8sQIIH", payload)
    return {
        "mac": mac.hex(":").upper(),
        "data_version": version,
        "offset": offset,
        "length": length,
        "please_wait_ms": wait_ms,
    }


def decode_event(frame: Frame) -> dict | None:
    """Decode a radio event into a JSON-safe event dictionary."""
    if frame.message_type == STATUS:
        return {"type": "status", **decode_status(frame.payload)}
    if frame.message_type == CHECKIN:
        return {"type": "checkin", **decode_checkin(frame.payload)}
    if frame.message_type == DATA_NEEDED:
        return {"type": "data_needed", **decode_data_needed(frame.payload)}
    if frame.message_type in (XFER_COMPLETE, XFER_TIMEOUT):
        if len(frame.payload) != 16:
            raise FrameError("transfer event must be 16 bytes")
        mac, version = struct.unpack("<8sQ", frame.payload)
        return {
            "type": "transfer_complete" if frame.message_type == XFER_COMPLETE else "transfer_timeout",
            "mac": mac.hex(":").upper(),
            "data_version": version,
        }
    if frame.message_type == BLOCK_SERVED:
        if len(frame.payload) != 21:
            raise FrameError("BLOCK_SERVED must be 21 bytes")
        mac, version, block_id, parts, sent, late = struct.unpack("<8sQBBBh", frame.payload)
        return {
            "type": "block_served", "mac": mac.hex(":").upper(),
            "data_version": version, "block_id": block_id,
            "parts_requested": parts, "frames_sent": sent, "late_ms": late,
        }
    if frame.message_type == TAG_RETURN_DATA:
        if len(frame.payload) < 15:
            raise FrameError("TAG_RETURN_DATA too short")
        mac, timestamp, rssi, lqi, length = struct.unpack("<8sIbBB", frame.payload[:15])
        data = frame.payload[15:]
        if len(data) != length:
            raise FrameError("TAG_RETURN_DATA length mismatch")
        return {
            "type": "tag_return_data", "mac": mac.hex(":").upper(),
            "timestamp_us": timestamp, "rssi": rssi, "lqi": lqi, "data": data.hex(),
        }
    if frame.message_type == LOG:
        if not frame.payload:
            return {"type": "log", "level": 0, "text": ""}
        return {
            "type": "log", "level": frame.payload[0],
            "text": frame.payload[1:].decode("utf-8", errors="replace"),
        }
    return None
