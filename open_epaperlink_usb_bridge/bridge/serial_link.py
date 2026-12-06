"""USB Serial/JTAG transport and reliable protocol-v2 host."""
from __future__ import annotations

import asyncio
import logging
import struct
from collections import deque
from typing import Awaitable, Callable

import serial_asyncio

from . import protocol as p

_LOGGER = logging.getLogger(__name__)
EventHandler = Callable[[dict], Awaitable[None]]




class SerialLink:
    def __init__(self, device: str, baudrate: int, on_event: EventHandler):
        self.device = device
        self.baudrate = baudrate
        self.on_event = on_event
        self.reader = None
        self.writer = None
        self.connected = asyncio.Event()
        self.stopping = asyncio.Event()
        self._sequence = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        # Protocol v2 uses stop-and-wait for control messages in each direction.
        self._request_lock = asyncio.Lock()
        self._event_queue: deque[dict] = deque(maxlen=128)
        self.radio_info: dict = {}
        self.status: dict = {}
        self._reader_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None

    async def run_forever(self) -> None:
        delay = 2
        while not self.stopping.is_set():
            try:
                await self._connect_and_run()
                delay = 2
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("USB radio connection failed; retrying in %s seconds", delay)
                self.connected.clear()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def close(self) -> None:
        self.stopping.set()
        self.connected.clear()
        if self.writer:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass

    async def _connect_and_run(self) -> None:
        _LOGGER.info("Opening USB serial device %s", self.device)
        self.reader, self.writer = await serial_asyncio.open_serial_connection(
            url=self.device, baudrate=115200
        )
        try:
            await self._ascii_handshake()
            # The protocol specification requires a 20 ms quiet period before switching.
            self.writer.transport.serial.baudrate = self.baudrate
            await asyncio.sleep(0.020)
            self._reader_task = asyncio.create_task(self._read_frames(), name="oepl-serial-reader")
            try:
                hello = await self.request(
                    p.HELLO, struct.pack("<BBH", 2, 1, 0x004F), expected=p.HELLO_REPLY
                )
                self.radio_info = p.decode_hello_reply(hello.payload)
                if self.radio_info["protocol_major"] != 2:
                    raise RuntimeError(
                        f"Unsupported radio protocol major version {self.radio_info['protocol_major']}"
                    )
                self.connected.set()
                _LOGGER.info(
                    "Connected to OpenEPaperLink radio %s, firmware 0x%04X, cache %d KiB",
                    self.radio_info["mac"], self.radio_info["firmware_version"],
                    self.radio_info["cache_kb"],
                )
                await self.on_event({"type": "connected", "radio": self.radio_info})
                self._heartbeat_task = asyncio.create_task(
                    self._heartbeat(), name="oepl-heartbeat"
                )
                await self._reader_task
            finally:
                self.connected.clear()
                if self._heartbeat_task:
                    self._heartbeat_task.cancel()
                    await asyncio.gather(self._heartbeat_task, return_exceptions=True)
                if self._reader_task and not self._reader_task.done():
                    self._reader_task.cancel()
                    await asyncio.gather(self._reader_task, return_exceptions=True)
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(ConnectionError("serial link disconnected"))
                self._pending.clear()
        finally:
            if self.writer:
                self.writer.close()
                try:
                    await self.writer.wait_closed()
                except Exception:
                    pass

    async def _ascii_handshake(self) -> None:
        async def read_until_ack(timeout: float = 2.0, quiet_period: float = 0.0) -> bytes:
            data = bytearray()
            async with asyncio.timeout(timeout):
                while b"ACK>" not in data:
                    chunk = await self.reader.read(128)
                    if not chunk:
                        raise ConnectionError("USB serial closed during ASCII negotiation")
                    data.extend(chunk)
                    if len(data) > 1024:
                        data = data[-512:]

            # ACK> is emitted before the NFO fields on some firmware builds.
            # Collect the remainder until the serial stream has been quiet.
            if quiet_period:
                while len(data) <= 1024:
                    try:
                        async with asyncio.timeout(quiet_period):
                            chunk = await self.reader.read(128)
                    except TimeoutError:
                        break
                    if not chunk:
                        raise ConnectionError("USB serial closed during ASCII negotiation")
                    data.extend(chunk)
            return bytes(data)

        self.writer.write(b"RDY?")
        await self.writer.drain()
        await read_until_ack()
        self.writer.write(b"NFO?")
        await self.writer.drain()
        info = await read_until_ack(quiet_period=0.10)
        _LOGGER.debug("Radio NFO response: %r", info)
        try:
            caps = p.parse_capabilities(info)
        except ValueError as err:
            raise RuntimeError(
                f"Could not read radio capabilities from NFO response ({info!r}): {err}"
            ) from err
        if not (caps & 1):
            raise RuntimeError(f"Radio does not advertise protocol-v2 framing (CAP={caps:04X})")
        self.writer.write(b"FRM1")
        await self.writer.drain()
        await read_until_ack()

    async def _read_frames(self) -> None:
        buffer = bytearray()
        while not self.stopping.is_set():
            chunk = await self.reader.read(1024)
            if not chunk:
                raise ConnectionError("USB serial device disconnected")
            buffer.extend(chunk)
            while b"\x00" in buffer:
                encoded, _, rest = buffer.partition(b"\x00")
                buffer = bytearray(rest)
                if not encoded:
                    continue
                try:
                    frame = p.decode_frame(encoded)
                    await self._handle_frame(frame)
                except p.FrameError as err:
                    _LOGGER.warning(
                        "Discarding invalid radio frame: %s (length=%d, raw=%s)",
                        err,
                        len(encoded),
                        encoded.hex(" "),
                    )

    async def _handle_frame(self, frame: p.Frame) -> None:
        if frame.flags & 0x01:
            future = self._pending.get(frame.sequence)
            if future and not future.done():
                future.set_result(frame)
            elif frame.message_type == p.STATUS:
                self.status = p.decode_status(frame.payload)
            return

        event = p.decode_event(frame)
        # All radio events except LOG must be acknowledged, including events we do not expose.
        if frame.message_type != p.LOG:
            await self._send_response(p.ACK, frame.sequence)
        if event:
            if event["type"] == "status":
                self.status = {k: v for k, v in event.items() if k != "type"}
            await self.on_event(event)

    async def _send_response(self, message_type: int, sequence: int, payload: bytes = b"") -> None:
        packet = p.encode_frame(p.Frame(message_type, sequence, 0x01, payload))
        async with self._write_lock:
            self.writer.write(packet)
            await self.writer.drain()

    async def request(self, message_type: int, payload: bytes = b"", expected: int = p.ACK) -> p.Frame:
        async with self._request_lock:
            return await self._request_unlocked(message_type, payload, expected)

    async def _request_unlocked(
        self, message_type: int, payload: bytes = b"", expected: int = p.ACK
    ) -> p.Frame:
        if not self.writer:
            raise ConnectionError("serial device is not open")
        self._sequence = (self._sequence + 1) & 0xFF
        sequence = self._sequence
        packet = p.encode_frame(p.Frame(message_type, sequence, 0, payload))
        future = asyncio.get_running_loop().create_future()
        self._pending[sequence] = future
        try:
            for attempt in range(4):
                async with self._write_lock:
                    self.writer.write(packet if attempt == 0 else p.encode_frame(
                        p.Frame(message_type, sequence, 0x02, payload)
                    ))
                    await self.writer.drain()
                try:
                    async with asyncio.timeout(0.030):
                        response = await asyncio.shield(future)
                    if response.message_type == p.NAK:
                        code = response.payload[0] if response.payload else -1
                        raise RuntimeError(f"Radio rejected message 0x{message_type:02X}, NAK {code}")
                    if response.message_type != expected:
                        raise RuntimeError(
                            f"Expected response 0x{expected:02X}, got 0x{response.message_type:02X}"
                        )
                    return response
                except TimeoutError:
                    if attempt == 3:
                        raise TimeoutError(f"No response to radio message 0x{message_type:02X}")
            raise TimeoutError("radio request timed out")
        finally:
            self._pending.pop(sequence, None)

    async def set_pending(
        self, mac: str, data_version: int, data_size: int, data_type: int,
        data_type_arg: int, next_checkin: int, ttl_min: int, preload: bool = False
    ) -> None:
        payload = struct.pack(
            "<8sQIBBHHB",
            bytes.fromhex(mac.replace(":", "")), data_version, data_size,
            data_type, data_type_arg, next_checkin, ttl_min, 1 if preload else 0,
        )
        await self.request(p.SET_PENDING, payload)

    async def send_data(self, data_version: int, data: bytes) -> bool:
        """Preload a complete image, with up to four DATA_CHUNKs in flight."""
        return await self.send_data_range(data_version, data, 0, len(data))

    async def send_data_range(
        self, data_version: int, data: bytes, offset: int, length: int
    ) -> bool:
        """Send a requested image range using the protocol's four-chunk window."""
        if offset < 0 or length < 0 or offset > len(data):
            raise ValueError("Invalid image data range")
        end = min(len(data), offset + length)
        chunks = []
        # DATA_CHUNK offsets are aligned to 240-byte intervals within each
        # 4 KB block, not across the whole file. 4096 is not divisible by
        # 240, so a single range(..., 240) over the complete file eventually
        # creates a chunk that crosses a block boundary and is rejected by
        # the radio with NAK INVALID_PARAM.
        chunk_offset = offset
        while chunk_offset < end:
            block_end = min(
                ((chunk_offset // 4096) + 1) * 4096,
                end,
            )
            chunk_end = min(chunk_offset + 240, block_end)
            chunk = data[chunk_offset:chunk_end]
            payload = struct.pack("<QII", data_version, chunk_offset, len(data)) + chunk
            chunks.append(payload)
            chunk_offset = chunk_end

        async with self._request_lock:
            for index in range(0, len(chunks), 4):
                window = chunks[index:index + 4]
                results = await asyncio.gather(
                    *(self._request_unlocked(p.DATA_CHUNK, payload) for payload in window),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, RuntimeError) and "NAK 5" in str(result):
                        # The radio could not cache this block. It will request
                        # the missing block again and the bridge can serve it
                        # from persistent storage through DATA_NEEDED.
                        return False
                    if isinstance(result, BaseException):
                        raise result
        return True

    async def set_config(
        self, channel: int = 0xFF, subghz_channel: int = 0xFF,
        tx_power_dbm: int = 0x7F, flags: int = 0, led_brightness: int = 255
    ) -> None:
        payload = struct.pack("<BBbBB", channel, subghz_channel, tx_power_dbm, flags, led_brightness)
        await self.request(p.SET_CONFIG, payload)

    async def send_tag_command(self, mac: str, command: int, payload: bytes | None = None) -> None:
        """Queue a standard OEPL tag command through the radio's pending table.

        The AP's command-data format stores the first eight payload bytes in
        AvailDataInfo.dataVer and the next four in dataSize. Current tag
        commands use either no payload or a 12-byte LED pattern.
        """
        data = payload or b""
        if len(data) not in (0, 12):
            raise ValueError("Tag command payload must be empty or exactly 12 bytes")
        data_version = int.from_bytes(data[:8], "little") if data else 0
        data_size = int.from_bytes(data[8:12], "little") if data else 0
        await self.set_pending(
            mac, data_version, data_size, 0xAF, command, 0, 10, False
        )

    async def cancel_pending(self, mac: str) -> None:
        await self.request(p.CANCEL_PENDING, bytes.fromhex(mac.replace(":", "")))

    async def _heartbeat(self) -> None:
        while self.connected.is_set() and not self.stopping.is_set():
            try:
                response = await self.request(p.HEARTBEAT, expected=p.STATUS)
                self.status = p.decode_status(response.payload)
            except Exception:
                _LOGGER.exception("Radio heartbeat failed")
                if self.writer:
                    self.writer.close()
                raise
            await asyncio.sleep(1)
