"""Jurnal mentah per sesi (.hmj).

Berkas hanya bertambah di akhir. Setiap payload BLE disimpan utuh sebagai satu frame,
sehingga batas paket, urutan penerimaan, panjang, dan sumber characteristic tetap ada.

    berkas : MAGIC (8 byte) lalu frame berurutan
    frame  : SYNC 4s | source u8 | flags u8 | conn u16 | index u32 | length u32 | t_mono_ns u64
             | payload | crc32 u32 (header + payload)

Semua angka little-endian. `index` naik 1 per frame, `t_mono_ns` adalah jam monoton PC
dan hanya untuk diagnosis penerimaan.
"""

from __future__ import annotations

import json
import os
import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any

MAGIC = b"HMDJRNL1"
SYNC = b"HMF1"
_HEADER = struct.Struct("<4sBBHIIQ")
_CRC = struct.Struct("<I")
MAX_PAYLOAD = 1 << 20

FLAG_INDICATION = 0x01  # datang dari notify/indicate, bukan hasil Read
FLAG_OUTSIDE_SESSION = 0x02  # Data yang tiba sebelum START ditulis


class Source(IntEnum):
    HEADER = 0
    DATA = 1
    CONTROL = 2
    STATUS = 3
    CONFIG = 4
    SUMMARY = 5
    EVENT = 6


@dataclass(frozen=True, slots=True)
class Frame:
    index: int
    source: int
    flags: int
    conn: int
    t_mono_ns: int
    payload: bytes

    def json(self) -> dict[str, Any]:
        value = json.loads(self.payload.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("isi frame bukan objek JSON")
        return value


def encode_frame(frame: Frame) -> bytes:
    header = _HEADER.pack(
        SYNC,
        frame.source,
        frame.flags,
        frame.conn & 0xFFFF,
        frame.index & 0xFFFFFFFF,
        len(frame.payload),
        frame.t_mono_ns,
    )
    crc = zlib.crc32(frame.payload, zlib.crc32(header))
    return b"".join((header, frame.payload, _CRC.pack(crc)))


class JournalWriter:
    """Penulis append-only yang dapat pulih dari tulisan setengah jadi (disk penuh)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        # 'x' menolak menimpa berkas yang sudah ada.
        self._file = open(path, "xb", buffering=0)
        self._good_size = 0
        self._dirty = False
        try:
            self.append(MAGIC)
        except OSError:
            self._file.close()
            raise

    @property
    def size(self) -> int:
        return self._good_size

    def append(self, data: bytes | bytearray) -> None:
        """Tulis seluruh data atau lempar OSError tanpa meninggalkan sisa tulisan."""
        if self._dirty:
            self._file.seek(self._good_size)
            self._file.truncate()
            self._dirty = False
        try:
            view = memoryview(data)
            while view:
                written = self._file.write(view)
                if not written:
                    raise OSError("penulisan jurnal tidak bertambah")
                view = view[written:]
        except OSError:
            self._dirty = True
            raise
        self._good_size += len(data)

    def sync(self) -> None:
        os.fsync(self._file.fileno())

    def close(self) -> None:
        if self._file.closed:
            return
        try:
            if self._dirty:
                self._file.seek(self._good_size)
                self._file.truncate()
            self.sync()
        finally:
            self._file.close()


@dataclass
class JournalContent:
    frames: list[Frame]
    truncated_tail: bool = False
    damaged_bytes: int = 0
    index_gaps: int = 0

    @property
    def damaged(self) -> bool:
        return self.damaged_bytes > 0 or self.index_gaps > 0


class JournalFormatError(Exception):
    """Berkas bukan jurnal Heimdal."""


def _frame_at(data: bytes, offset: int) -> tuple[Frame, int] | None:
    end_header = offset + _HEADER.size
    if end_header > len(data):
        return None
    sync, source, flags, conn, index, length, t_ns = _HEADER.unpack_from(data, offset)
    if sync != SYNC or length > MAX_PAYLOAD:
        return None
    end_payload = end_header + length
    end = end_payload + _CRC.size
    if end > len(data):
        return None
    if _CRC.unpack_from(data, end_payload)[0] != zlib.crc32(data[offset:end_payload]):
        return None
    return Frame(index, source, flags, conn, t_ns, data[end_header:end_payload]), end


def read_journal(path: Path) -> JournalContent:
    """Baca seluruh frame yang utuh. Bagian rusak dilewati dan dihitung, tidak ditebak."""
    data = path.read_bytes()
    if not data.startswith(MAGIC):
        raise JournalFormatError(f"{path.name} bukan jurnal Heimdal")
    content = JournalContent(frames=[])
    offset = len(MAGIC)
    expected = 0
    while offset < len(data):
        parsed = _frame_at(data, offset)
        if parsed is None:
            search = data.find(SYNC, offset + 1)
            while search != -1 and _frame_at(data, search) is None:
                search = data.find(SYNC, search + 1)
            if search == -1:
                # Ekor terpotong adalah akibat wajar bila aplikasi atau PC mati mendadak.
                content.truncated_tail = True
                break
            content.damaged_bytes += search - offset
            offset = search
            continue
        frame, offset = parsed
        if frame.index != expected:
            content.index_gaps += 1
        expected = (frame.index + 1) & 0xFFFFFFFF
        content.frames.append(frame)
    return content
