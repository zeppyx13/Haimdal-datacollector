"""Sesi yang sudah ada di disk: daftar riwayat, pemulihan jurnal, koreksi label, ekspor.

Sampel dan jurnal sumber tidak pernah diubah. Koreksi label hanya menyentuh metadata JSON
dan indeks, dengan riwayat perubahan.
"""

from __future__ import annotations

import csv
import logging
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .finalizer import finalize_session
from .journal import Frame, JournalContent, JournalFormatError, Source, read_journal
from .models import Integrity, LabelReview, SessionResult, TrialLabels, UserError
from .session_data import SessionData
from .storage import (
    CSV_HEADER,
    index_row,
    now_iso,
    plan_paths,
    read_json,
    storage_advice,
    update_index,
    write_index,
    write_json_atomic,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionEntry:
    """Satu folder sesi. `meta` None berarti sesi belum pernah difinalisasi."""

    root: Path
    folder: Path
    meta: dict[str, Any] | None = field(repr=False)
    problem: str = ""

    @property
    def base(self) -> str:
        return self.folder.name

    @property
    def journal_path(self) -> Path:
        return self.folder / f"{self.base}.hmj"

    @property
    def metadata_path(self) -> Path:
        return self.folder / f"{self.base}.json"

    def get(self, section: str, key: str) -> Any:
        return (self.meta or {}).get(section, {}).get(key)

    @property
    def labels(self) -> TrialLabels:
        if self.meta is not None:
            return TrialLabels.from_dict(self.meta.get("labels", {}))
        parts = self.base.split("_")
        volunteer = parts[0] if parts else ""
        return TrialLabels(volunteer=volunteer, label="", activity="", trial=0)

    @property
    def status(self) -> str:
        return self.get("integrity", "status") or "BELUM_SELESAI"

    @property
    def review(self) -> str:
        return self.get("label_review", "status") or str(LabelReview.PENDING)

    @property
    def started(self) -> datetime:
        text = self.get("time", "start") or self.get("app", "finalized_at")
        if text:
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                pass
        try:
            return datetime.fromtimestamp(self.folder.stat().st_mtime).astimezone()
        except OSError:
            return datetime.now().astimezone()

    @property
    def csv_path(self) -> Path | None:
        relative = self.get("files", "csv")
        return self.root / relative if relative else None

    @property
    def firmware_session_id(self) -> int | None:
        text = self.get("session", "firmware_session_id")
        return int(text, 16) if text else None


def list_sessions(root: Path) -> list[SessionEntry]:
    """Semua folder sesi di bawah root, terbaru lebih dulu."""
    try:
        folders = [entry for entry in (root / "sesi").iterdir() if entry.is_dir()]
    except OSError:
        return []
    entries = []
    for folder in folders:
        path = folder / f"{folder.name}.json"
        if path.is_file():
            try:
                entries.append(SessionEntry(root, folder, read_json(path)))
            except (OSError, ValueError) as exc:
                entries.append(SessionEntry(root, folder, None, f"Metadata rusak: {exc}"))
        elif (folder / f"{folder.name}.hmj").is_file():
            entries.append(SessionEntry(root, folder, None, "Rekaman belum difinalisasi."))
    entries.sort(key=lambda entry: entry.started, reverse=True)
    return entries


# --- Pemulihan --------------------------------------------------------------


def load_journal(path: Path) -> tuple[SessionData, JournalContent]:
    """Bangun ulang keadaan sesi dari jurnal. Berkas hanya dibaca."""
    try:
        content = read_journal(path)
    except JournalFormatError as exc:
        raise UserError("Berkas bukan jurnal Heimdal.", str(exc)) from exc
    except OSError as exc:
        raise UserError("Jurnal tidak dapat dibaca.", storage_advice(exc)) from exc
    data = SessionData()
    for frame in content.frames:
        try:
            data.apply(frame)
        except (ValueError, KeyError, TypeError) as exc:
            data.value_errors += 1
            log.warning("frame %s di %s dilewati: %s", frame.index, path.name, exc)
    return data, content


def recover_journal(source: Path, root: Path, labels: TrialLabels | None = None) -> SessionResult:
    """Finalisasi ulang dari jurnal ke folder sesi baru. Sumber tidak disentuh."""
    data, content = load_journal(source)
    chosen = labels or data.labels
    if chosen is None:
        raise UserError(
            "Jurnal tidak memuat identitas percobaan.",
            "Bagian awal berkas rusak sehingga label tidak dapat dipulihkan otomatis.",
        )
    data.labels = chosen
    data.header = dict(data.header, origin="journal_recovery", recovered_from=[_display(source, root)])
    paths = plan_paths(root, chosen, suffix="pulihan")
    try:
        paths.folder.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(source, paths.journal)
    except OSError as exc:
        raise UserError("Salinan jurnal gagal dibuat.", storage_advice(exc)) from exc
    return finalize_session(data, paths, storage_errors=[], journal_damaged=content.damaged)


def _display(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


@dataclass(frozen=True)
class LocalMatch:
    """Jurnal lokal yang memuat sesi perangkat tertentu."""

    journal: Path
    base: str
    status: str
    unique: int
    labels: TrialLabels | None


def find_local_matches(root: Path, session_id: int, address: str) -> list[LocalMatch]:
    """Jurnal lokal dengan ID sesi firmware dan alamat perangkat yang sama."""
    matches = []
    for entry in list_sessions(root):
        if not entry.journal_path.is_file():
            continue
        if entry.meta is not None:
            if entry.firmware_session_id != session_id or entry.get("device", "address") != address:
                continue
            unique = int(entry.get("counts", "unique") or 0)
            matches.append(
                LocalMatch(entry.journal_path, entry.base, entry.status, unique, entry.labels)
            )
            continue
        try:
            data, _ = load_journal(entry.journal_path)
        except UserError as exc:
            log.warning("%s dilewati: %s", entry.base, exc)
            continue
        if data.session_id == session_id and data.header.get("device", {}).get("address") == address:
            matches.append(
                LocalMatch(
                    entry.journal_path,
                    entry.base,
                    entry.status,
                    data.store.counters.unique,
                    data.labels,
                )
            )
    matches.sort(key=lambda m: (m.status == Integrity.COMPLETE, m.unique), reverse=True)
    return matches


def seed_frames(journal: Path) -> list[Frame]:
    """Frame yang boleh disalin ke jurnal sesi lanjutan, tanpa header lamanya."""
    return [frame for frame in read_journal(journal).frames if frame.source != Source.HEADER]


# --- Label ------------------------------------------------------------------


def relabel(entry: SessionEntry, labels: TrialLabels, reason: str) -> list[str]:
    """Catat koreksi label. Nama berkas, CSV, dan jurnal tidak berubah."""
    meta = _load_for_edit(entry)
    old = meta.get("labels", {})
    new = labels.to_dict()
    if new != old:
        meta.setdefault("labels_original", old)
        meta.setdefault("label_history", []).append(
            {"changed_at": now_iso(), "reason": reason, "from": old, "to": new}
        )
        meta["labels"] = new
    return _save_edit(entry, meta)


def set_review(entry: SessionEntry, review: LabelReview, note: str) -> list[str]:
    meta = _load_for_edit(entry)
    meta["label_review"] = {"status": str(review), "note": note, "reviewed_at": now_iso()}
    return _save_edit(entry, meta)


def _load_for_edit(entry: SessionEntry) -> dict[str, Any]:
    try:
        return read_json(entry.metadata_path)
    except (OSError, ValueError) as exc:
        raise UserError("Metadata sesi tidak dapat dibaca.", str(exc)) from exc


def _save_edit(entry: SessionEntry, meta: dict[str, Any]) -> list[str]:
    try:
        write_json_atomic(entry.metadata_path, meta)
    except OSError as exc:
        raise UserError("Perubahan tidak tersimpan.", storage_advice(exc)) from exc
    try:
        update_index(entry.root, meta)
    except OSError as exc:
        return [f"metadata.csv belum diperbarui. {storage_advice(exc)}"]
    return []


# --- Ekspor dan tampilan ulang ----------------------------------------------


def export_sessions(entries: list[SessionEntry], target: Path, include_journal: bool) -> Path:
    """Salin sesi terpilih ke folder baru. Yang belum lengkap dipisahkan dari yang lengkap."""
    folder = target / f"heimdal_ekspor_{datetime.now():%Y%m%dT%H%M%S}"
    rows = []
    try:
        folder.mkdir(parents=True, exist_ok=False)
        for entry in entries:
            if entry.meta is None:
                continue
            files: dict[str, str | None] = {"csv": None, "journal": None}
            group = "lengkap" if entry.get("integrity", "export_ready") else "perlu_tinjauan"
            if entry.csv_path is not None and entry.csv_path.is_file():
                files["csv"] = _copy(entry.csv_path, folder, group)
            files["metadata"] = _copy(entry.metadata_path, folder, "metadata")
            if include_journal and entry.journal_path.is_file():
                files["journal"] = _copy(entry.journal_path, folder, "jurnal")
            rows.append(index_row(dict(entry.meta, files=files)))
        write_index(folder / "metadata.csv", rows)
    except OSError as exc:
        raise UserError("Ekspor gagal.", storage_advice(exc)) from exc
    return folder


def _copy(source: Path, folder: Path, group: str) -> str:
    destination = folder / group / source.name
    destination.parent.mkdir(exist_ok=True)
    shutil.copy2(source, destination)
    return destination.relative_to(folder).as_posix()


def load_csv(path: Path) -> np.ndarray:
    """Baca CSV sensor menjadi larik (N, 7) untuk digambar ulang."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            if next(reader, None) != CSV_HEADER:
                raise UserError("CSV tidak dikenal.", "Header berkas tidak sesuai format Heimdal.")
            rows = [[float(cell) for cell in row] for row in reader]
    except OSError as exc:
        raise UserError("CSV tidak dapat dibaca.", storage_advice(exc)) from exc
    except ValueError as exc:
        raise UserError("CSV berisi nilai yang bukan angka.", str(exc)) from exc
    if any(len(row) != len(CSV_HEADER) for row in rows):
        raise UserError("CSV rusak.", "Ada baris dengan jumlah kolom yang salah.")
    return np.array(rows, dtype=np.float64).reshape(-1, len(CSV_HEADER))
