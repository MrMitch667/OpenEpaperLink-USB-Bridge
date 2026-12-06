"""Persistent storage for prepared tag-format image payloads."""
from __future__ import annotations

import os
from pathlib import Path


class ImageStore:
    """Store prepared image data so DATA_NEEDED can be served after reconnects."""

    def __init__(self, data_dir: str | os.PathLike = "/data"):
        self.directory = Path(data_dir) / "images"
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _filename(mac: str, data_version: int) -> str:
        normalized = mac.replace(":", "").replace("-", "").upper()
        if len(normalized) != 16 or any(c not in "0123456789ABCDEF" for c in normalized):
            raise ValueError("Invalid tag MAC for image storage")
        if not 0 <= int(data_version) <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("Invalid image data version")
        return f"{normalized}_{int(data_version):016X}.bin"

    def save(self, mac: str, data_version: int, data: bytes) -> Path:
        path = self.directory / self._filename(mac, data_version)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)
        return path

    def get(self, mac: str, data_version: int) -> bytes | None:
        path = self.directory / self._filename(mac, data_version)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

