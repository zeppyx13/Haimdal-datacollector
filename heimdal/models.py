"""Tipe data bersama: identitas percobaan, status integritas, dan lokasi berkas."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

CLASS_FALL = "fall"
CLASS_NON_FALL = "non_fall"
CLASSES = (CLASS_FALL, CLASS_NON_FALL)


class UserError(Exception):
    """Masalah yang dapat diperbaiki operator. Pesannya ditampilkan apa adanya."""

    def __init__(self, title: str, advice: str) -> None:
        super().__init__(f"{title} {advice}".strip())
        self.title = title
        self.advice = advice


class Integrity(StrEnum):
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    UNVERIFIED = "UNVERIFIED"


class LabelReview(StrEnum):
    PENDING = "belum_ditinjau"
    MATCHES = "sesuai"
    PROBLEM = "bermasalah"


INTEGRITY_TEXT = {
    Integrity.COMPLETE: "Lengkap",
    Integrity.INCOMPLETE: "Tidak lengkap",
    Integrity.UNVERIFIED: "Belum terbukti lengkap",
}

REVIEW_TEXT = {
    LabelReview.PENDING: "Belum ditinjau",
    LabelReview.MATCHES: "Label sesuai",
    LabelReview.PROBLEM: "Bermasalah",
}


@dataclass(frozen=True)
class TrialLabels:
    volunteer: str
    label: str
    activity: str
    trial: int
    orientation: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> TrialLabels:
        return cls(
            volunteer=str(value.get("volunteer", "")),
            label=str(value.get("label", "")),
            activity=str(value.get("activity", "")),
            trial=int(value.get("trial") or 0),
            orientation=str(value.get("orientation", "")),
            notes=str(value.get("notes", "")),
        )


@dataclass(frozen=True)
class SessionPaths:
    root: Path
    base: str
    pc_session_id: str

    @property
    def folder(self) -> Path:
        return self.root / "sesi" / self.base

    @property
    def journal(self) -> Path:
        return self.folder / f"{self.base}.hmj"

    @property
    def metadata(self) -> Path:
        return self.folder / f"{self.base}.json"

    @property
    def csv_partial(self) -> Path:
        return self.folder / f"{self.base}.csv.partial"

    def csv_final(self, ready: bool) -> Path:
        return self.root / ("csv_lengkap" if ready else "csv_perlu_tinjauan") / f"{self.base}.csv"


@dataclass(frozen=True)
class SessionResult:
    """Hasil finalisasi satu sesi."""

    base: str
    status: Integrity
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    export_ready: bool
    metadata: dict[str, Any] = field(repr=False)
    csv_path: Path | None
    metadata_path: Path | None
    folder: Path
    csv_rows: int
    problems: tuple[str, ...] = ()
    retryable: bool = False  # ada bagian yang belum tersimpan dan masih bisa dicoba lagi

    @property
    def saved(self) -> bool:
        return self.metadata_path is not None
