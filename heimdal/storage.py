"""Berkas di disk: penamaan, CSV sensor, metadata JSON, dan indeks metadata.csv."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import secrets
import shutil
import threading
import unicodedata
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .models import CLASSES, SessionPaths, TrialLabels, UserError

log = logging.getLogger(__name__)

CSV_HEADER = ["timestamp", "ax", "ay", "az", "gx", "gy", "gz"]
MIN_FREE_BYTES = 200 * 1024 * 1024
MAX_PATH_LENGTH = 245
INDEX_NAME = "metadata.csv"

INDEX_COLUMNS = [
    "pc_session_id",
    "base_name",
    "firmware_session_id",
    "volunteer",
    "label",
    "activity",
    "trial",
    "orientation",
    "start_time",
    "end_time",
    "duration_s",
    "samples_firmware",
    "samples_unique",
    "csv_rows",
    "samples_missing",
    "duplicates",
    "conflicts",
    "integrity_status",
    "integrity_reasons",
    "export_ready",
    "label_review",
    "odr_nominal_hz",
    "measured_rate_hz",
    "firmware_version",
    "protocol_version",
    "origin",
    "recovered_from",
    "csv_file",
    "metadata_file",
    "journal_file",
    "notes",
]

_index_lock = threading.Lock()


def now_iso() -> str:
    """Waktu lokal PC dengan offset zona waktu."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# --- Penamaan ---------------------------------------------------------------


def slug(text: str) -> str:
    """Bagian nama berkas yang aman di Windows: huruf, angka, dan tanda hubung."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9]+", "-", ascii_text).strip("-")


def label_problems(labels: TrialLabels) -> list[str]:
    problems = []
    if not slug(labels.volunteer):
        problems.append("Isi kode relawan dengan huruf atau angka, misalnya S01.")
    elif len(labels.volunteer) > 24:
        problems.append("Kode relawan paling panjang 24 karakter. Jangan memakai nama lengkap.")
    if labels.label not in CLASSES:
        problems.append("Pilih kelas fall atau non_fall.")
    if not slug(labels.activity):
        problems.append("Isi aktivitas, misalnya jatuh depan.")
    elif len(labels.activity) > 48:
        problems.append("Nama aktivitas paling panjang 48 karakter.")
    if labels.trial < 1:
        problems.append("Nomor percobaan mulai dari 1.")
    return problems


def plan_paths(root: Path, labels: TrialLabels, suffix: str = "") -> SessionPaths:
    """Susun nama dasar unik. Belum membuat apa pun di disk."""
    pc_id = f"{datetime.now():%Y%m%dT%H%M%S}-{secrets.token_hex(2)}"
    parts = [slug(labels.volunteer), labels.label, slug(labels.activity), f"{labels.trial:03d}", pc_id]
    if suffix:
        parts.append(suffix)
    paths = SessionPaths(root=root, base="_".join(parts), pc_session_id=pc_id)
    longest = max(len(str(paths.csv_partial)), len(str(paths.csv_final(False))))
    if longest > MAX_PATH_LENGTH:
        raise UserError(
            "Lokasi penyimpanan terlalu panjang.",
            "Pilih folder yang lebih dekat ke akar drive, misalnya D:\\HeimdalData.",
        )
    if paths.folder.exists():
        raise UserError("Folder sesi sudah ada.", "Coba mulai lagi, nama baru akan dibuat.")
    return paths


def preview_name(labels: TrialLabels) -> str:
    return "_".join(
        [
            slug(labels.volunteer) or "RELAWAN",
            labels.label or "kelas",
            slug(labels.activity) or "aktivitas",
            f"{labels.trial:03d}",
            "<id sesi>",
        ]
    )


def next_trial_number(root: Path, volunteer: str, label: str, activity: str) -> int:
    """Nomor percobaan berikutnya menurut nama folder sesi yang sudah ada."""
    prefix = f"{slug(volunteer)}_{label}_{slug(activity)}_".lower()
    highest = 0
    try:
        for entry in (root / "sesi").iterdir():
            name = entry.name.lower()
            if name.startswith(prefix):
                number = name[len(prefix) :].split("_", 1)[0]
                if number.isdigit():
                    highest = max(highest, int(number))
    except OSError:
        return 1
    return highest + 1


# --- Pemeriksaan lokasi -----------------------------------------------------


def check_storage(root: Path) -> int:
    """Pastikan lokasi dapat ditulis dan punya ruang. Mengembalikan byte kosong."""
    probe = root / f".heimdal_uji_tulis_{secrets.token_hex(4)}.tmp"
    try:
        root.mkdir(parents=True, exist_ok=True)
        with open(probe, "xb") as handle:
            handle.write(b"heimdal")
            handle.flush()
            os.fsync(handle.fileno())
        probe.unlink()
        free = shutil.disk_usage(root).free
    except OSError as exc:
        raise UserError("Lokasi penyimpanan tidak dapat ditulis.", storage_advice(exc)) from exc
    if free < MIN_FREE_BYTES:
        raise UserError(
            f"Ruang kosong tinggal {free // (1024 * 1024)} MB.",
            "Kosongkan disk atau pilih lokasi lain dengan ruang minimal 200 MB.",
        )
    return free


def storage_advice(exc: OSError) -> str:
    if exc.errno == 28 or getattr(exc, "winerror", None) in (39, 112):
        return "Disk penuh. Kosongkan ruang, lalu coba lagi."
    if isinstance(exc, PermissionError):
        return "Akses tulis ditolak. Pilih folder lain atau tutup program yang memakai berkas itu."
    if isinstance(exc, FileNotFoundError):
        return "Folder atau drive tidak ditemukan. Periksa apakah drive masih terpasang."
    return f"Detail: {exc}"


# --- JSON -------------------------------------------------------------------


def write_json_atomic(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    text = json.dumps(value, ensure_ascii=False, indent=2)
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def read_json(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} bukan objek JSON")
    return value


# --- CSV sensor -------------------------------------------------------------
# Semua konversi memakai integer: ug dan udps per LSB adalah bilangan bulat, sehingga
# enam desimal sudah eksak dan dua nilai mentah berbeda tidak pernah menjadi sama.


class CsvVerificationError(Exception):
    """Isi CSV di disk tidak sama dengan sampel sumber."""


def _format_micro(value: int) -> str:
    whole, fraction = divmod(abs(value), 1_000_000)
    return f"{'-' if value < 0 else ''}{whole}.{fraction:06d}"


def _format_ms(t_us: int) -> str:
    return f"{t_us // 1000}.{t_us % 1000:03d}"


def _parse_fixed(text: str, decimals: int) -> int:
    match = re.fullmatch(r"(-?)(\d+)\.(\d+)", text)
    if match is None or len(match[3]) != decimals:
        raise ValueError(text)
    value = int(match[2]) * 10**decimals + int(match[3])
    return -value if match[1] else value


def write_csv(
    path: Path, t_us: np.ndarray, values: np.ndarray, accel_ug: int, gyro_udps: int
) -> None:
    """Tulis CSV sensor ke berkas baru. Gagal bila berkas sudah ada."""
    scales = (accel_ug,) * 3 + (gyro_udps,) * 3
    with open(path, "x", encoding="utf-8", newline="") as handle:
        handle.write(",".join(CSV_HEADER) + "\n")
        for start in range(0, len(t_us), 4096):
            times = t_us[start : start + 4096].tolist()
            rows = values[start : start + 4096].tolist()
            handle.writelines(
                _format_ms(t)
                + ","
                + ",".join(_format_micro(raw * scale) for raw, scale in zip(row, scales))
                + "\n"
                for t, row in zip(times, rows)
            )
        handle.flush()
        os.fsync(handle.fileno())


def verify_csv(
    path: Path, t_us: np.ndarray, values: np.ndarray, accel_ug: int, gyro_udps: int
) -> int:
    """Baca ulang CSV dari disk dan cocokkan setiap sel dengan sampel mentah."""
    scales = (accel_ug,) * 3 + (gyro_udps,) * 3
    count = 0
    with open(path, encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        if next(reader, None) != CSV_HEADER:
            raise CsvVerificationError("header CSV tidak sesuai")
        for row in reader:
            if count >= len(t_us):
                raise CsvVerificationError("jumlah baris CSV melebihi jumlah sampel")
            if len(row) != len(CSV_HEADER):
                raise CsvVerificationError(f"baris {count + 2} berisi {len(row)} kolom")
            try:
                t = _parse_fixed(row[0], 3)
                cells = [_parse_fixed(cell, 6) for cell in row[1:]]
            except ValueError as exc:
                raise CsvVerificationError(f"baris {count + 2} bukan angka: {exc}") from exc
            expected = [raw * scale for raw, scale in zip(values[count].tolist(), scales)]
            if t != int(t_us[count]) or cells != expected:
                raise CsvVerificationError(f"baris {count + 2} berbeda dari sampel sumber")
            count += 1
    if count != len(t_us):
        raise CsvVerificationError(f"CSV berisi {count} baris, sampel sumber {len(t_us)}")
    return count


def move_without_overwrite(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"{target} sudah ada")
    os.rename(source, target)  # di Windows os.rename juga gagal bila target ada


# --- Indeks metadata.csv ----------------------------------------------------


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return " | ".join(str(item) for item in value)
    return str(value)


def index_row(meta: dict[str, Any]) -> dict[str, str]:
    session = meta.get("session", {})
    labels = meta.get("labels", {})
    times = meta.get("time", {})
    counts = meta.get("counts", {})
    integrity = meta.get("integrity", {})
    sampling = meta.get("sampling", {})
    device = meta.get("device", {})
    files = meta.get("files", {})
    values = {
        "pc_session_id": session.get("pc_session_id"),
        "base_name": session.get("base_name"),
        "firmware_session_id": session.get("firmware_session_id"),
        "volunteer": labels.get("volunteer"),
        "label": labels.get("label"),
        "activity": labels.get("activity"),
        "trial": labels.get("trial"),
        "orientation": labels.get("orientation"),
        "start_time": times.get("start"),
        "end_time": times.get("end"),
        "duration_s": times.get("duration_s"),
        "samples_firmware": counts.get("firmware_acquired"),
        "samples_unique": counts.get("unique"),
        "csv_rows": counts.get("csv_rows"),
        "samples_missing": counts.get("missing"),
        "duplicates": counts.get("duplicates"),
        "conflicts": counts.get("conflicts"),
        "integrity_status": integrity.get("status"),
        "integrity_reasons": integrity.get("reasons"),
        "export_ready": integrity.get("export_ready"),
        "label_review": meta.get("label_review", {}).get("status"),
        "odr_nominal_hz": sampling.get("odr_nominal_hz"),
        "measured_rate_hz": sampling.get("measured_rate_hz"),
        "firmware_version": device.get("firmware_version"),
        "protocol_version": device.get("protocol_version"),
        "origin": session.get("origin"),
        "recovered_from": session.get("recovered_from"),
        "csv_file": files.get("csv"),
        "metadata_file": files.get("metadata"),
        "journal_file": files.get("journal"),
        "notes": labels.get("notes"),
    }
    return {column: _cell(values[column]) for column in INDEX_COLUMNS}


def write_index(path: Path, rows: Iterable[dict[str, str]]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, INDEX_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def update_index(root: Path, meta: dict[str, Any]) -> None:
    """Tambah atau ganti satu baris sesi di metadata.csv."""
    path = root / INDEX_NAME
    row = index_row(meta)
    with _index_lock:
        rows: list[dict[str, str]] = []
        if path.exists():
            with open(path, encoding="utf-8", newline="") as handle:
                rows = [old for old in csv.DictReader(handle)]
        key = row["pc_session_id"]
        for position, old in enumerate(rows):
            if old.get("pc_session_id") == key:
                rows[position] = row
                break
        else:
            rows.append(row)
        write_index(path, ({c: r.get(c) or "" for c in INDEX_COLUMNS} for r in rows))


def iter_metadata(root: Path) -> Iterable[tuple[Path, dict[str, Any]]]:
    """Semua metadata JSON sesi di bawah root. Berkas rusak dilewati dan dicatat."""
    folder = root / "sesi"
    try:
        children = sorted(entry for entry in folder.iterdir() if entry.is_dir())
    except OSError:
        return
    for child in children:
        path = child / f"{child.name}.json"
        if not path.is_file():
            continue
        try:
            yield path, read_json(path)
        except (OSError, ValueError) as exc:
            log.warning("metadata %s tidak dapat dibaca: %s", path, exc)


def rebuild_index(root: Path) -> int:
    """Bangun ulang metadata.csv dari berkas JSON, yang menjadi acuan."""
    rows = [index_row(meta) for _, meta in iter_metadata(root)]
    with _index_lock:
        write_index(root / INDEX_NAME, rows)
    return len(rows)
