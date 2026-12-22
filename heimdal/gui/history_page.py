"""Halaman Riwayat: cari sesi, tinjau grafik dari CSV, koreksi label, pulihkan, dan ekspor."""

from __future__ import annotations

import html
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QDate, QItemSelectionModel, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..controller import Notice
from ..library import (
    SessionEntry,
    export_sessions,
    list_sessions,
    load_csv,
    recover_journal,
    relabel,
    set_review,
)
from ..models import REVIEW_TEXT, Integrity, LabelReview, SessionResult, UserError
from ..storage import label_problems, rebuild_index, storage_advice
from . import theme
from .dialogs import LabelDialog, ReviewDialog, ask
from .plots import SignalPlots
from .system import Background, reveal
from .widgets import button, muted, number

COLUMNS = ("Waktu", "Relawan", "Kelas", "Aktivitas", "Ke-", "Durasi", "Sampel", "Integritas", "Label")
ANY = "Semua"


@dataclass(frozen=True)
class _Preview:
    base: str
    t_s: np.ndarray
    values: np.ndarray
    gap_s: float
    events: list[tuple[float, str]]


def _load_preview(entry: SessionEntry) -> _Preview:
    path = entry.csv_path
    if path is None:
        raise UserError("Sesi ini tidak punya CSV.", "Pulihkan dari jurnal bila jurnalnya masih ada.")
    table = load_csv(path)
    nominal = float(entry.get("sampling", "odr_nominal_hz") or 208.0)
    events = []
    meta = entry.meta or {}
    marked = [(meta.get("movement_cue"), "isyarat gerak")]
    marked += [(marker, marker.get("note") or "tanda") for marker in meta.get("markers", [])]
    for event, label in marked:
        stamp = event.get("last_received_timestamp_ms") if event else None
        if stamp is not None:
            events.append((float(stamp) / 1000, label))
    return _Preview(entry.base, table[:, 0] / 1000, table[:, 1:], 1.5 / nominal, events)


class HistoryPage(QWidget):
    notice = Signal(object)

    def __init__(self, root: Path) -> None:
        super().__init__()
        self._root = root
        self._entries: list[SessionEntry] = []
        self._shown: list[SessionEntry] = []
        self._active_base = ""
        self._preview_base = ""
        self._stale = True
        self._loading = False
        self._working = False
        self._background = Background(self)

        self._volunteer = QComboBox()
        self._activity = QComboBox()
        self._status = QComboBox()
        self._status.addItem(ANY, "")
        for status in (*Integrity, "BELUM_SELESAI"):
            self._status.addItem(theme.status_text(str(status)), str(status))
        self._from = QDateEdit()
        self._until = QDateEdit()
        for editor in (self._from, self._until):
            editor.setCalendarPopup(True)
            editor.setDisplayFormat("dd/MM/yyyy")
        self._from.setDate(QDate.currentDate().addYears(-1))
        self._until.setDate(QDate.currentDate())
        self._reload = button("Muat ulang")
        filters = QHBoxLayout()
        filters.setSpacing(8)
        for caption, editor in (
            ("Relawan", self._volunteer),
            ("Aktivitas", self._activity),
            ("Integritas", self._status),
            ("Dari", self._from),
            ("Sampai", self._until),
        ):
            filters.addWidget(QLabel(caption))
            filters.addWidget(editor)
        filters.addStretch(1)
        filters.addWidget(self._reload)

        self._table = QTableWidget(0, len(COLUMNS))
        self._table.setHorizontalHeaderLabels(COLUMNS)
        self._table.verticalHeader().hide()
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._summary = muted()

        self._open = button("Buka lokasi")
        self._edit = button("Koreksi label", "", "Perubahan dicatat di metadata. Sinyal, CSV, dan jurnal tidak berubah.")
        self._review = button("Tinjau label")
        self._recover = button("Pulihkan dari jurnal", "", "Membuat sesi baru dari jurnal mentah. Sumber tidak diubah.")
        self._export = button("Ekspor terpilih", "", "Menyalin sesi terpilih ke folder baru")
        self._rebuild = button("Bangun ulang indeks", "", "Tulis ulang metadata.csv dari metadata JSON semua sesi")
        actions = QHBoxLayout()
        actions.setSpacing(8)
        for item in (self._open, self._edit, self._review, self._recover, self._export):
            actions.addWidget(item)
        actions.addStretch(1)
        actions.addWidget(self._rebuild)

        self._details = QTextBrowser()
        self._details.setMinimumWidth(320)
        self.plots = SignalPlots()
        self.plots.set_explore(True)
        self._whole = button("Lihat seluruh rekaman")
        self._whole.clicked.connect(self.plots.reset_view)
        chart_side = QWidget()
        chart_layout = QVBoxLayout(chart_side)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        chart_layout.addWidget(self.plots, 1)
        chart_layout.addWidget(self._whole, 0, Qt.AlignmentFlag.AlignRight)
        bottom = QSplitter(Qt.Orientation.Horizontal)
        bottom.addWidget(self._details)
        bottom.addWidget(chart_side)
        bottom.setStretchFactor(1, 1)
        bottom.setSizes([360, 1000])
        top = QWidget()
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(self._table, 1)
        top_layout.addWidget(self._summary)
        top_layout.addLayout(actions)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(top)
        splitter.addWidget(bottom)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([320, 420])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(filters)
        layout.addWidget(splitter, 1)

        for box in (self._volunteer, self._activity, self._status):
            box.currentIndexChanged.connect(self._apply_filters)
        for editor in (self._from, self._until):
            editor.dateChanged.connect(self._apply_filters)
        self._table.itemSelectionChanged.connect(self._selection_changed)
        self._reload.clicked.connect(self.reload)
        self._open.clicked.connect(self._open_clicked)
        self._edit.clicked.connect(self._edit_clicked)
        self._review.clicked.connect(self._review_clicked)
        self._recover.clicked.connect(self._recover_clicked)
        self._export.clicked.connect(self._export_clicked)
        self._rebuild.clicked.connect(self._rebuild_clicked)
        self._selection_changed()

    # --- Daftar -------------------------------------------------------------

    def set_root(self, root: Path) -> None:
        self._root = root
        self.mark_stale()

    def mark_stale(self) -> None:
        self._stale = True
        if self.isVisible():
            self.reload()

    def set_active_session(self, base: str) -> None:
        """Sesi yang sedang ditulis tidak boleh dipulihkan atau diekspor."""
        if base != self._active_base:
            self._active_base = base
            self.mark_stale()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._stale:
            self.reload()

    def reload(self) -> None:
        if self._loading:
            return  # tetap ditandai usang, dimuat lagi setelah pemuatan ini selesai
        self._loading = True
        self._stale = False
        root = self._root
        self._background.run(lambda: list_sessions(root), self._loaded, self._load_failed)

    def _load_failed(self, error: BaseException) -> None:
        self._loading = False
        self._report(error)

    def _loaded(self, entries: list[SessionEntry]) -> None:
        self._loading = False
        self._entries = entries
        for box, names in (
            (self._volunteer, {entry.labels.volunteer for entry in entries}),
            (self._activity, {entry.labels.activity for entry in entries}),
        ):
            chosen = box.currentText()
            box.blockSignals(True)
            box.clear()
            box.addItem(ANY)
            box.addItems(sorted(name for name in names if name))
            box.setCurrentIndex(max(0, box.findText(chosen)))
            box.blockSignals(False)
        self._apply_filters()
        if self._stale and self.isVisible():
            self.reload()

    def _apply_filters(self, *_args: object) -> None:
        volunteer = self._volunteer.currentText() if self._volunteer.currentIndex() > 0 else ""
        activity = self._activity.currentText() if self._activity.currentIndex() > 0 else ""
        status = self._status.currentData()
        first, last = self._from.date().toPython(), self._until.date().toPython()
        chosen = {entry.base for entry in self._selected()}
        self._shown = [
            entry
            for entry in self._entries
            if (not volunteer or entry.labels.volunteer == volunteer)
            and (not activity or entry.labels.activity == activity)
            and (not status or entry.status == status)
            and first <= entry.started.date() <= last
        ]
        self._table.blockSignals(True)
        self._table.clearSelection()
        self._table.setRowCount(len(self._shown))
        for row, entry in enumerate(self._shown):
            for column, text in enumerate(self._cells(entry)):
                item = QTableWidgetItem(text)
                if column in (4, 5, 6):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                item.setToolTip(entry.base)
                self._table.setItem(row, column, item)
        selection = self._table.selectionModel()
        flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        for row, entry in enumerate(self._shown):
            if entry.base in chosen:
                selection.select(self._table.model().index(row, 0), flags)
        self._table.blockSignals(False)
        complete = sum(entry.status == Integrity.COMPLETE for entry in self._shown)
        self._summary.setText(
            f"{len(self._shown)} dari {len(self._entries)} sesi, {complete} lengkap. Lokasi: {self._root}"
            if self._entries
            else f"Belum ada sesi di {self._root}. Rekam percobaan pertama di halaman Rekam."
        )
        self._selection_changed()

    def _cells(self, entry: SessionEntry) -> tuple[str, ...]:
        labels = entry.labels
        duration = entry.get("time", "duration_s")
        unique = entry.get("counts", "unique")
        if entry.base == self._active_base:
            integrity = "… Sedang direkam"
        else:
            integrity = f"{theme.STATUS_MARKS.get(entry.status, ('?', ''))[0]} {theme.status_text(entry.status)}"
        try:
            review = REVIEW_TEXT[LabelReview(entry.review)]
        except ValueError:
            review = entry.review
        return (
            f"{entry.started:%d/%m/%Y %H:%M:%S}",
            labels.volunteer,
            labels.label,
            labels.activity,
            str(labels.trial) if labels.trial else "–",
            f"{number(duration, 2)} s" if duration is not None else "–",
            number(unique) if unique is not None else "–",
            integrity,
            review if entry.meta is not None else "–",
        )

    # --- Pilihan dan rincian ------------------------------------------------

    def _selected(self) -> list[SessionEntry]:
        model = self._table.selectionModel()
        rows = sorted(index.row() for index in model.selectedRows())
        return [self._shown[row] for row in rows if row < len(self._shown)]

    def _selection_changed(self) -> None:
        chosen = self._selected()
        single = chosen[0] if len(chosen) == 1 else None
        finished = [entry for entry in chosen if entry.meta is not None]
        idle = not self._working
        self._open.setEnabled(single is not None)
        self._edit.setEnabled(idle and single is not None and single.meta is not None)
        self._review.setEnabled(idle and bool(finished))
        self._recover.setEnabled(
            idle
            and single is not None
            and single.base != self._active_base
            and single.journal_path.is_file()
        )
        self._export.setEnabled(idle and bool(finished))
        self._rebuild.setEnabled(idle)
        if single is None:
            self._preview_base = ""
            self.plots.clear()
            self._details.setPlainText(
                f"{len(chosen)} sesi dipilih." if chosen else "Pilih satu sesi untuk melihat rincian dan grafiknya."
            )
            return
        self._details.setHtml(self._describe(single))
        if single.base == self._preview_base:
            return
        self._preview_base = single.base
        self.plots.clear()
        if single.csv_path is not None:
            self._background.run(lambda: _load_preview(single), self._show_preview, self._report)

    def _show_preview(self, preview: _Preview) -> None:
        if preview.base != self._preview_base:
            return  # operator sudah memilih sesi lain
        self.plots.show_recording(
            preview.t_s, preview.values[:, 0:3], preview.values[:, 3:6], preview.gap_s
        )
        self.plots.set_events(preview.events)

    def _describe(self, entry: SessionEntry) -> str:
        mark, color = theme.STATUS_MARKS.get(entry.status, ("?", theme.TEXT))
        parts = [
            f"<p style='font-size:12pt'><b><span style='color:{color}'>{mark}</span> "
            f"{html.escape(theme.status_text(entry.status))}</b></p><p>{html.escape(entry.base)}</p>"
        ]
        if entry.meta is None:
            parts.append(f"<p>{html.escape(entry.problem)} Pilih Pulihkan dari jurnal untuk membuat CSV-nya.</p>")
            return "".join(parts)
        for title, key in (("Alasan", "reasons"), ("Untuk ditinjau", "warnings")):
            items = entry.get("integrity", key) or []
            if items:
                parts.append(
                    f"<p>{title}</p><ul>" + "".join(f"<li>{html.escape(str(i))}</li>" for i in items) + "</ul>"
                )
        labels = entry.labels
        measured = entry.get("sampling", "measured_rate_hz")
        csv_folder = entry.csv_path.parent.name if entry.csv_path else "tidak dibuat"
        rows = [
            ("Orientasi", labels.orientation or "tidak dicatat"),
            ("Catatan", labels.notes or "tidak ada"),
            ("Sampel firmware", self._count(entry, "firmware_acquired")),
            ("Sampel unik", self._count(entry, "unique")),
            ("Baris CSV", self._count(entry, "csv_rows")),
            ("Seq hilang", self._count(entry, "missing")),
            ("Duplikat", self._count(entry, "duplicates")),
            ("Konflik", self._count(entry, "conflicts")),
            ("Laju akuisisi terukur", f"{number(measured, 3)} Hz" if measured else "tidak tersedia"),
            ("Firmware", entry.get("device", "firmware_version") or "tidak tersedia"),
            ("Folder CSV", csv_folder),
            ("Penanda", str(len((entry.meta or {}).get("markers", [])))),
            ("Koreksi label", str(len((entry.meta or {}).get("label_history", [])))),
        ]
        note = entry.get("label_review", "note")
        if note:
            rows.append(("Catatan tinjauan", note))
        source = entry.get("session", "recovered_from")
        if source:
            rows.append(("Dipulihkan dari", ", ".join(source)))
        parts.append(
            "<table cellpadding='3'>"
            + "".join(
                f"<tr><td style='color:{theme.MUTED}'>{html.escape(name)}</td><td>{html.escape(str(value))}</td></tr>"
                for name, value in rows
            )
            + "</table>"
        )
        return "".join(parts)

    @staticmethod
    def _count(entry: SessionEntry, key: str) -> str:
        value = entry.get("counts", key)
        return number(value) if value is not None else "tidak tersedia"

    # --- Aksi ---------------------------------------------------------------

    def _report(self, error: BaseException) -> None:
        if isinstance(error, UserError):
            self.notice.emit(Notice("error", error.title, error.advice))
        elif isinstance(error, OSError):
            self.notice.emit(Notice("error", "Berkas tidak dapat diproses.", storage_advice(error)))
        else:
            self.notice.emit(Notice("error", "Operasi gagal.", f"{type(error).__name__}: {error}"))

    def _work(self, task: Callable[[], Any], on_done: Callable[[Any], None]) -> None:
        """Satu pekerjaan yang menulis disk pada satu waktu."""
        self._working = True
        self._selection_changed()

        def done(value: Any) -> None:
            self._working = False
            on_done(value)
            self._selection_changed()
            self.mark_stale()

        def failed(error: BaseException) -> None:
            self._working = False
            self._report(error)
            self._selection_changed()

        self._background.run(task, done, failed)

    def _open_clicked(self) -> None:
        entry = self._selected()[0]
        target = entry.csv_path if entry.csv_path is not None and entry.csv_path.is_file() else entry.folder
        if not reveal(target):
            self.notice.emit(Notice("warning", "Lokasi tidak ditemukan.", str(target)))

    def _edit_clicked(self) -> None:
        entry = self._selected()[0]
        dialog = LabelDialog(
            self,
            "Koreksi label",
            "Label lama tetap tersimpan di riwayat perubahan. Nama berkas dan sinyal tidak berubah.",
            entry.labels,
            ask_reason=True,
        )
        if dialog.exec():
            labels, reason = dialog.fields.labels(), dialog.reason.text().strip()
            self._work(lambda: relabel(entry, labels, reason), self._edited)

    def _review_clicked(self) -> None:
        entries = [entry for entry in self._selected() if entry.meta is not None]
        dialog = ReviewDialog(self, len(entries), entries[0].review)
        if not dialog.exec():
            return
        review, note = dialog.review, dialog.note.text().strip()

        def apply() -> list[str]:
            problems: list[str] = []
            for entry in entries:
                problems.extend(set_review(entry, review, note))
            return problems[:1]

        self._work(apply, self._edited)

    def _edited(self, problems: list[str]) -> None:
        for problem in problems:
            self.notice.emit(Notice("warning", "Perubahan tersimpan, indeks belum.", problem))

    def _recover_clicked(self) -> None:
        entry = self._selected()[0]
        root = self._root
        labels = entry.labels if entry.meta is not None else None
        if labels is not None and label_problems(labels):
            labels = None

        def failed_without_labels(error: BaseException) -> None:
            self._working = False
            self._selection_changed()
            self._report(error)
            if not isinstance(error, UserError) or "identitas" not in error.title:
                return
            dialog = LabelDialog(
                self,
                "Pulihkan dari jurnal",
                "Identitas di jurnal ini rusak. Isi sesuai percobaan yang direkam.",
                entry.labels,
                ask_reason=False,
            )
            if dialog.exec():
                chosen = dialog.fields.labels()
                self._work(lambda: recover_journal(entry.journal_path, root, chosen), self._recovered)

        self._working = True
        self._selection_changed()
        self._background.run(
            lambda: recover_journal(entry.journal_path, root, labels),
            self._recovery_done,
            failed_without_labels,
        )

    def _recovery_done(self, result: SessionResult) -> None:
        self._working = False
        self._recovered(result)
        self.mark_stale()

    def _recovered(self, result: SessionResult) -> None:
        status = theme.status_text(str(result.status))
        self.notice.emit(Notice("info", f"Jurnal dipulihkan: {status}.", f"Sesi baru {result.base}"))
        for problem in result.problems:
            self.notice.emit(Notice("error", "Penyimpanan bermasalah.", problem))

    def _export_clicked(self) -> None:
        entries = [entry for entry in self._selected() if entry.meta is not None]
        target = QFileDialog.getExistingDirectory(self, "Pilih folder tujuan ekspor")
        if not target:
            return
        answer = ask(
            self,
            "Ekspor sesi",
            f"{len(entries)} sesi akan disalin. Sesi yang belum terbukti lengkap masuk folder perlu_tinjauan. "
            "Sertakan jurnal mentah juga?",
            [("cancel", "Batal"), ("csv", "CSV dan metadata"), ("all", "Sertakan jurnal")],
            "cancel",
        )
        if answer == "cancel":
            return
        destination = Path(target)
        self._work(
            lambda: export_sessions(entries, destination, include_journal=answer == "all"), self._exported
        )

    def _exported(self, folder: Path) -> None:
        self.notice.emit(Notice("info", "Ekspor selesai.", str(folder)))
        reveal(folder)

    def _rebuild_clicked(self) -> None:
        root = self._root
        self._work(
            lambda: rebuild_index(root),
            lambda count: self.notice.emit(Notice("info", "metadata.csv dibangun ulang.", f"{count} sesi")),
        )

    def close_background(self) -> None:
        self._background.close()
