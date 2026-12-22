"""Buat salinan jurnal yang sengaja dirusak untuk uji pemulihan offline.

Alat bantu PENGUJIAN_MANUAL.md, tidak dipakai aplikasi dan tidak menyentuh BLE. Jurnal sumber
hanya dibaca. Semua keluaran masuk ke folder baru yang terpisah dari dataset.

    .venv\\Scripts\\python.exe test\\testcase01.py <jurnal.hmj> <folder_baru>
"""

from __future__ import annotations

import struct
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from heimdal.journal import FLAG_OUTSIDE_SESSION, MAGIC, Frame, Source, encode_frame, read_journal
from heimdal.protocol import RECORD_SIZE, SUMMARY_FINAL

Frames = list[Frame]


def is_data(frame: Frame) -> bool:
    return frame.source == Source.DATA and not frame.flags & FLAG_OUTSIDE_SESSION


def records(frame: Frame) -> list[bytes]:
    return [frame.payload[i : i + RECORD_SIZE] for i in range(0, len(frame.payload), RECORD_SIZE)]


def seq_of(record: bytes) -> int:
    return struct.unpack_from("<I", record)[0]


def drop(frames: Frames, unwanted: Callable[[int], bool]) -> Frames:
    result = []
    for frame in frames:
        if is_data(frame):
            payload = b"".join(r for r in records(frame) if not unwanted(seq_of(r)))
            if not payload:
                continue
            frame = replace(frame, payload=payload)
        result.append(frame)
    return result


def after_middle(frames: Frames, change: Callable[[Frame], list[Frame]]) -> Frames:
    """Ganti satu frame Data di tengah jurnal dengan keluaran `change`."""
    positions = [i for i, frame in enumerate(frames) if is_data(frame)]
    middle = positions[len(positions) // 2]
    return frames[:middle] + change(frames[middle]) + frames[middle + 1 :]


def conflicting(frame: Frame) -> list[Frame]:
    payload = bytearray(frame.payload)
    payload[8] ^= 0x01  # bit terendah ax pada record pertama
    return [frame, replace(frame, payload=bytes(payload))]


def shift_clock(frames: Frames, offset: int) -> Frames:
    result = []
    for frame in frames:
        if is_data(frame):
            moved = []
            for record in records(frame):
                seq, t_us = struct.unpack_from("<II", record)
                moved.append(struct.pack("<II", seq, (t_us + offset) & 0xFFFFFFFF) + record[8:])
            frame = replace(frame, payload=b"".join(moved))
        result.append(frame)
    return result


def write_case(target: Path, name: str, frames: Frames, keep: float = 1.0) -> None:
    folder = target / "sesi" / name
    folder.mkdir(parents=True)
    content = bytearray(MAGIC)
    for index, frame in enumerate(frames):
        content += encode_frame(replace(frame, index=index))
    with open(folder / f"{name}.hmj", "xb") as handle:
        handle.write(content[: int(len(content) * keep)])
    print(folder)


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    if target.exists():
        print(f"{target} sudah ada. Pilih folder baru.")
        return 2
    frames = read_journal(source).frames
    last = max(seq_of(record) for frame in frames if is_data(frame) for record in records(frame))
    if last < 100:
        print("Pakai rekaman nyata yang berisi lebih dari 100 sampel.")
        return 2
    middle = last // 2

    write_case(target, "asli", frames)
    write_case(target, "hilang-awal", drop(frames, lambda seq: seq < 5))
    write_case(target, "hilang-tengah", drop(frames, lambda seq: middle <= seq < middle + 10))
    write_case(target, "hilang-akhir", drop(frames, lambda seq: seq > last - 3))
    write_case(target, "duplikat", after_middle(frames, lambda frame: [frame, frame]))
    write_case(target, "konflik", after_middle(frames, conflicting))
    write_case(
        target,
        "paket-rusak",
        after_middle(frames, lambda frame: [replace(frame, payload=frame.payload[:-1])]),
    )
    write_case(
        target,
        "tanpa-summary-final",
        [f for f in frames if not (f.source == Source.SUMMARY and f.payload[1:2] and f.payload[1] & SUMMARY_FINAL)],
    )
    write_case(target, "rollover", shift_clock(frames, (1 << 32) - 200_000))
    write_case(target, "ekor-terpotong", frames, keep=0.6)
    return 0


if __name__ == "__main__":
    sys.exit(main())
