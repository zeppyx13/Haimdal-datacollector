"""Penyimpanan sampel mentah per seq, deteksi celah, dan rekonstruksi waktu.

Nilai int16 dan timestamp disimpan persis seperti yang dikirim perangkat. Tidak ada
resampling, interpolasi, atau koreksi nilai di modul ini.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

import numpy as np

from .protocol import RECORD_SIZE, TIMESTAMP_WRAP_US, data_payload_valid

# Sama dengan struct '<II6h': 20 byte tanpa padding.
RECORD_DTYPE = np.dtype([("seq", "<u4"), ("t_us", "<u4"), ("v", "<i2", (6,))])
assert RECORD_DTYPE.itemsize == RECORD_SIZE

AXES = ("ax", "ay", "az", "gx", "gy", "gz")

# 13 jam pada 208 Hz. Nomor di atas ini pasti rusak dan tidak boleh memicu alokasi besar.
MAX_SEQ = 10_000_000
MAX_LISTED_CONFLICTS = 200
_SEQ = struct.Struct("<I")


@dataclass
class IngestCounters:
    packets: int = 0
    records: int = 0
    unique: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    conflicts: int = 0
    malformed_packets: int = 0
    malformed_bytes: int = 0
    invalid_seq: int = 0


@dataclass
class Timeline:
    """Waktu absolut (us, int64) untuk baris yang sudah urut seq."""

    t_us: np.ndarray
    rollovers: int = 0
    backwards: int = 0
    ambiguous_gaps: int = 0
    interval_outliers: int = 0
    epoch_estimated: bool = False
    examples: list[dict] = field(default_factory=list)

    @property
    def reliable(self) -> bool:
        return self.backwards == 0 and self.ambiguous_gaps == 0


class SampleStore:
    """Record unik, diindeks langsung oleh seq. Pemanggil bertanggung jawab atas locking."""

    def __init__(self) -> None:
        self._rec = np.zeros(8192, dtype=RECORD_DTYPE)
        self._have = np.zeros(8192, dtype=bool)
        self.highest = -1
        self.counters = IngestCounters()
        self.conflict_list: list[dict] = []

    def _ensure(self, size: int) -> None:
        capacity = len(self._have)
        if size <= capacity:
            return
        capacity = min(max(size, capacity * 2), MAX_SEQ + 1)
        rec = np.zeros(capacity, dtype=RECORD_DTYPE)
        have = np.zeros(capacity, dtype=bool)
        used = self.highest + 1
        rec[:used] = self._rec[:used]
        have[:used] = self._have[:used]
        self._rec, self._have = rec, have

    def ingest(self, payload: bytes, packet_index: int) -> int:
        """Masukkan satu notifikasi Data. Mengembalikan jumlah sampel baru."""
        c = self.counters
        c.packets += 1
        if not data_payload_valid(len(payload)):
            c.malformed_packets += 1
            c.malformed_bytes += len(payload)
            return 0
        added = 0
        rows = np.frombuffer(payload, dtype=RECORD_DTYPE)
        for i, offset in enumerate(range(0, len(payload), RECORD_SIZE)):
            c.records += 1
            seq = _SEQ.unpack_from(payload, offset)[0]
            if seq > MAX_SEQ:
                c.invalid_seq += 1
                continue
            self._ensure(seq + 1)
            if self._have[seq]:
                if self._rec[seq].tobytes() == payload[offset : offset + RECORD_SIZE]:
                    c.duplicates += 1
                else:
                    self._add_conflict(seq, payload[offset : offset + RECORD_SIZE], packet_index)
                continue
            self._rec[seq] = rows[i]
            self._have[seq] = True
            c.unique += 1
            added += 1
            if seq > self.highest:
                self.highest = seq
            else:
                c.out_of_order += 1
        return added

    def _add_conflict(self, seq: int, other: bytes, packet_index: int) -> None:
        # Nilai pertama dipertahankan. Kedua versi tetap ada di jurnal mentah.
        self.counters.conflicts += 1
        if len(self.conflict_list) < MAX_LISTED_CONFLICTS:
            self.conflict_list.append(
                {
                    "seq": seq,
                    "kept_hex": self._rec[seq].tobytes().hex(),
                    "other_hex": other.hex(),
                    "journal_frame": packet_index,
                }
            )

    def missing_below(self, count: int) -> int:
        """Jumlah seq yang belum ada di 0..count-1."""
        if count <= 0:
            return 0
        present = int(np.count_nonzero(self._have[: min(count, self.highest + 1)]))
        return count - present

    def missing_ranges(self, count: int) -> list[tuple[int, int]]:
        """Rentang [awal, akhir] inklusif yang belum ada di 0..count-1."""
        if count <= 0:
            return []
        have = np.zeros(count, dtype=bool)
        known = min(count, self.highest + 1)
        have[:known] = self._have[:known]
        edges = np.diff(np.concatenate(([0], (~have).view(np.int8), [0])))
        starts = np.flatnonzero(edges == 1)
        ends = np.flatnonzero(edges == -1) - 1
        return [(int(a), int(b)) for a, b in zip(starts, ends)]

    def beyond(self, count: int) -> int:
        """Jumlah seq yang tersimpan tetapi >= count."""
        if count > self.highest:
            return 0
        return int(np.count_nonzero(self._have[max(count, 0) : self.highest + 1]))

    def rows(self) -> np.ndarray:
        """Salinan seluruh record unik, urut seq."""
        used = self.highest + 1
        return self._rec[:used][self._have[:used]].copy()

    def first_seq(self) -> int | None:
        if self.highest < 0:
            return None
        return int(np.argmax(self._have[: self.highest + 1]))

    def record(self, seq: int) -> np.void | None:
        if 0 <= seq <= self.highest and self._have[seq]:
            return self._rec[seq]
        return None

    def tail(self, count: int) -> tuple[np.ndarray, np.ndarray]:
        """Salinan `count` seq terakhir: (record, tersedia)."""
        end = self.highest + 1
        start = max(0, end - count)
        return self._rec[start:end].copy(), self._have[start:end].copy()


def _estimated_epoch(seq: int, t32: int, period_us: float) -> int:
    if period_us <= 0:
        return 0
    return max(0, round((seq * period_us - t32) / TIMESTAMP_WRAP_US))


def build_timeline(rows: np.ndarray, period_us: float) -> Timeline:
    """Unwrap uint32 mikrodetik pada baris yang sudah urut seq.

    Rollover hanya diterima bila kemajuan modulo 2^32 masuk akal terhadap selisih seq.
    Waktu mundur lain dibiarkan apa adanya dan dilaporkan.
    """
    count = len(rows)
    if count == 0:
        return Timeline(np.zeros(0, dtype=np.int64))
    seq = rows["seq"].astype(np.int64)
    raw = rows["t_us"].astype(np.int64)
    base = _estimated_epoch(int(seq[0]), int(raw[0]), period_us)
    result = Timeline(raw + base * TIMESTAMP_WRAP_US, epoch_estimated=base > 0)
    if count == 1:
        return result

    step = np.diff(raw)
    expected = np.diff(seq) * period_us
    forward = np.mod(step, TIMESTAMP_WRAP_US)
    rollover = (step < 0) & (forward <= expected * 2 + 100_000)
    backwards = (step <= 0) & ~rollover
    ambiguous = expected >= TIMESTAMP_WRAP_US / 2

    result.t_us = result.t_us + np.concatenate(([0], np.cumsum(rollover))) * TIMESTAMP_WRAP_US
    result.rollovers = int(np.count_nonzero(rollover))
    result.backwards = int(np.count_nonzero(backwards))
    result.ambiguous_gaps = int(np.count_nonzero(ambiguous))

    actual = np.diff(result.t_us)
    outlier = np.abs(actual - expected) > expected * 0.15
    result.interval_outliers = int(np.count_nonzero(outlier))
    for i in np.flatnonzero(backwards | outlier)[:20]:
        result.examples.append(
            {
                "seq_before": int(seq[i]),
                "seq_after": int(seq[i + 1]),
                "delta_us": int(actual[i]),
                "expected_us": round(float(expected[i]), 1),
            }
        )
    return result


@dataclass(frozen=True)
class LiveWindow:
    """Data siap gambar. Seq yang hilang menjadi NaN supaya garis terputus di sana."""

    t_s: np.ndarray
    accel_g: np.ndarray
    gyro_dps: np.ndarray


EMPTY_WINDOW = LiveWindow(np.zeros(0), np.zeros((0, 3)), np.zeros((0, 3)))


def make_live_window(
    rec: np.ndarray,
    have: np.ndarray,
    seconds: float,
    period_us: float,
    accel_scale: float,
    gyro_scale: float,
) -> LiveWindow:
    """Ubah potongan akhir store menjadi larik untuk grafik. Hanya untuk tampilan."""
    if len(rec) == 0 or not have.any():
        return EMPTY_WINDOW
    present = np.flatnonzero(have)
    timeline = build_timeline(rec[present], period_us)
    t = np.full(len(rec), np.nan)
    t[present] = timeline.t_us / 1e6
    values = rec["v"].astype(np.float64)
    values[~have] = np.nan
    end_time = t[present[-1]]
    begin = int(np.flatnonzero(t >= end_time - seconds)[0])
    return LiveWindow(
        t[begin:],
        values[begin:, 0:3] * accel_scale,
        values[begin:, 3:6] * gyro_scale,
    )
