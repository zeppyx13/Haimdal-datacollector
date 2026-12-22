"""Halaman Rekam: koneksi, identitas percobaan, kontrol sesi, dan grafik langsung."""

from __future__ import annotations

import html
import time
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..controller import Controller, ControllerState, ForeignSession, Notice, Phase, StartRequest
from ..models import Integrity, SessionResult, TrialLabels
from ..protocol import FULL_MTU, state_text
from ..recorder import SessionRecorder
from ..storage import label_problems, next_trial_number, preview_name
from . import theme
from .dialogs import LabelDialog, LabelFields, ask
from .plots import SignalPlots
from .system import beep, reveal
from .widgets import MetricGrid, NoticeArea, StatusBand, button, clock, muted, number, panel

LIVE_SECONDS = 10.0
CUE_HOLD_S = 2.5
MAX_REVIEW_SECONDS = 300.0  # sesi lebih panjang ditinjau di halaman Riwayat

METRICS = [
    ("duration", "Durasi data", "Waktu perangkat pada sampel terakhir yang diterima"),
    ("unique", "Sampel unik", "Sampel dengan nomor urut berbeda yang sudah diterima"),
    ("written", "Baris tertulis", "Selama merekam: sampel yang sudah masuk jurnal. Setelah selesai: baris CSV."),
    ("missing", "Seq hilang", "Nomor urut yang belum diterima di antara sampel yang sudah ada"),
    ("duplicates", "Duplikat", "Kiriman ulang yang identik. Tidak ditulis dua kali."),
    ("errors", "Error", "Konflik isi, paket cacat, dan paket yang hilang karena antrean penuh"),
    ("queue", "Antrean PC", "Paket yang menunggu ditulis, dibanding kapasitas antrean"),
    ("storage", "Penyimpanan", "Keadaan penulisan jurnal mentah"),
    ("odr", "ODR nominal", "Konfigurasi firmware, bukan hasil pengukuran"),
    ("pc_rate", "Laju terima PC", "Sampel per detik menurut jam PC. Wajar naik turun karena pengiriman berkelompok."),
    ("measured", "Laju akuisisi terukur", "Diukur firmware dengan TIMER3 dari kristal, terpisah dari ODR nominal"),
    ("markers", "Penanda", "Penanda manual operator, bukan waktu benturan terukur"),
]


class RecordPage(QWidget):
    session_saved = Signal()
    root_changed = Signal(Path)

    def __init__(self, controller: Controller, settings: QSettings, root: Path) -> None:
        super().__init__()
        self._controller = controller
        self._settings = settings
        self._root = root
        self._state: ControllerState | None = None
        self._epoch = 0
        self._paused = False
        self._cue_played_for: float | None = None
        self._last_count: int | None = None
        self._last_recorder: SessionRecorder | None = None
        self._last_metrics = 0.0
        self._recovered = False

        self.band = StatusBand()
        self.notices = NoticeArea()
        actions = self._build_actions()
        side = self._build_side()
        self.plots = SignalPlots()
        self._result_view = QTextBrowser()
        self._result_view.setOpenLinks(False)
        self._result_view.setMinimumHeight(110)
        self._result_view.setMaximumHeight(170)
        self._result_view.hide()
        self._metrics = MetricGrid(METRICS, columns=6)

        charts = QWidget()
        chart_layout = QVBoxLayout(charts)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        chart_layout.setSpacing(8)
        chart_layout.addWidget(self.plots, 1)
        chart_layout.addWidget(self._result_view)
        chart_layout.addWidget(self._metrics)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(side)
        splitter.addWidget(charts)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([350, 1000])
        splitter.setChildrenCollapsible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(self.band)
        layout.addWidget(self.notices)
        layout.addLayout(actions)
        layout.addWidget(splitter, 1)

        self._trial_timer = QTimer(self)
        self._trial_timer.setSingleShot(True)
        self._trial_timer.setInterval(300)
        self._trial_timer.timeout.connect(self._suggest_trial)
        fields = self.fields
        fields.volunteer.textChanged.connect(self._identity_changed)
        fields.fall.toggled.connect(self._identity_changed)
        fields.non_fall.toggled.connect(self._identity_changed)
        fields.activity.currentTextChanged.connect(self._identity_changed)
        fields.trial.valueChanged.connect(self._update_preview)

        self._controller.set_storage_root(root)
        self._root_edit.setText(str(root))
        self._update_preview()

    # ======================================================================
    # Susunan
    # ======================================================================

    def _build_actions(self) -> QHBoxLayout:
        # Posisi tombol tetap di semua keadaan supaya klik ganda tidak mengenai aksi lain.
        self._start = button("Mulai rekam", "primary", "F6")
        self._stop = button("Berhenti", "stop", "F8")
        self._mark = button("Tandai kejadian", "action", "F7. Mencatat penanda tanpa memotong sinyal.")
        self._next = button("Percobaan berikutnya", "action", "Tutup sesi di perangkat dan siapkan nomor berikutnya")
        self._open = button("Buka lokasi", "action", "Tampilkan berkas sesi terakhir di Explorer")
        self._retry = button("Coba simpan lagi", "primary")
        self._partial = button(
            "Simpan sebagian", "", "Akhiri sekarang dengan data yang sudah diterima. Koneksi akan diputus."
        )
        self._pause = button(
            "Jeda tampilan", "", "Perekaman tetap berjalan. Saat dijeda, grafik bisa digeser dan diperbesar."
        )
        self._pause.setCheckable(True)

        self._start.clicked.connect(self._start_clicked)
        self._stop.clicked.connect(self._stop_clicked)
        self._mark.clicked.connect(self._mark_clicked)
        self._next.clicked.connect(self._controller.next_trial)
        self._open.clicked.connect(self._open_clicked)
        self._retry.clicked.connect(self._controller.retry_save)
        self._partial.clicked.connect(self._partial_clicked)
        self._pause.toggled.connect(self._pause_toggled)
        for key, target in (("F6", self._start), ("F7", self._mark), ("F8", self._stop)):
            QShortcut(QKeySequence(key), self).activated.connect(target.click)

        row = QHBoxLayout()
        row.setSpacing(8)
        for item in (self._start, self._stop, self._mark, self._next, self._open, self._retry, self._partial):
            row.addWidget(item)
        row.addStretch(1)
        row.addWidget(self._pause)
        return row

    def _build_side(self) -> QScrollArea:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_device_panel())
        layout.addWidget(self._build_trial_panel())
        layout.addStretch(1)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setMinimumWidth(330)
        area.setWidget(content)
        return area

    def _build_device_panel(self) -> QWidget:
        frame, layout = panel("Perangkat")
        self._devices = QListWidget()
        self._devices.setFixedHeight(78)
        self._devices.itemSelectionChanged.connect(self._refresh_buttons)
        self._devices.itemDoubleClicked.connect(lambda _item: self._connect_clicked())
        self._scan = button("Pindai")
        self._connect = button("Hubungkan")
        self._refresh = button("Muat ulang status")
        self._scan.clicked.connect(self._controller.scan)
        self._connect.clicked.connect(self._connect_clicked)
        self._refresh.clicked.connect(self._controller.refresh_status)
        first = QHBoxLayout()
        first.addWidget(self._scan)
        first.addWidget(self._connect)
        self._device_info = muted()
        self._reinit = button("Inisialisasi ulang sensor")
        self._reinit.clicked.connect(self._controller.reinit_sensor)

        self._foreign_text = muted()
        self._recover = button("Pulihkan sesi lama")
        self._recover.clicked.connect(self._recover_clicked)
        self._close_old = button("Tutup sesi lama")
        self._close_old.clicked.connect(self._close_old_clicked)

        layout.addWidget(self._devices)
        layout.addLayout(first)
        layout.addWidget(self._refresh)
        layout.addWidget(self._device_info)
        layout.addWidget(self._reinit)
        layout.addWidget(self._foreign_text)
        layout.addWidget(self._recover)
        layout.addWidget(self._close_old)
        return frame

    def _build_trial_panel(self) -> QWidget:
        frame, layout = panel("Percobaan")
        self.fields = LabelFields()
        self.fields.orientation.setText(str(self._settings.value("orientation", "")))

        self._root_edit = QLineEdit()
        self._root_edit.setReadOnly(True)
        self._browse = button("Pilih…")
        self._browse.clicked.connect(self._browse_clicked)
        location = QHBoxLayout()
        location.addWidget(self._root_edit, 1)
        location.addWidget(self._browse)
        self._preview = muted()

        self._countdown = QSpinBox()
        self._countdown.setRange(0, 60)
        self._countdown.setSuffix(" detik")
        self._countdown.setValue(int(self._settings.value("countdown", 5)))
        self._countdown.setToolTip("Waktu bersiap sebelum START dikirim. Bisa dibatalkan.")
        self._lead = QDoubleSpinBox()
        self._lead.setRange(0.0, 30.0)
        self._lead.setSingleStep(0.5)
        self._lead.setDecimals(1)
        self._lead.setSuffix(" detik")
        self._lead.setValue(float(self._settings.value("lead", 2.0)))
        self._lead.setToolTip("Jeda diam setelah perekaman terkonfirmasi, sebelum isyarat bergerak.")
        self._manual = QRadioButton("Manual")
        self._automatic = QRadioButton("Otomatis")
        automatic = str(self._settings.value("automatic", "false")) == "true"
        self._automatic.setChecked(automatic)
        self._manual.setChecked(not automatic)
        self._duration = QSpinBox()
        self._duration.setRange(3, 3600)
        self._duration.setSuffix(" detik")
        self._duration.setValue(int(self._settings.value("duration", 15)))
        self._duration.setEnabled(automatic)
        self._automatic.toggled.connect(self._duration.setEnabled)
        length = QHBoxLayout()
        length.addWidget(self._manual)
        length.addWidget(self._automatic)
        length.addWidget(self._duration, 1)
        self._sound = QCheckBox("Bunyikan hitung mundur dan isyarat")
        self._sound.setChecked(str(self._settings.value("sound", "true")) == "true")

        timing = QFormLayout()
        timing.addRow("Simpan di", location)
        timing.addRow("Hitung mundur", self._countdown)
        timing.addRow("Jeda awal", self._lead)
        timing.addRow("Durasi", length)
        layout.addWidget(self.fields)
        layout.addLayout(timing)
        layout.addWidget(self._sound)
        layout.addWidget(self._preview)
        self._trial_inputs: list[QWidget] = [
            self.fields, self._browse, self._countdown, self._lead, self._manual, self._automatic, self._duration,
        ]
        return frame

    # ======================================================================
    # Identitas percobaan
    # ======================================================================

    @property
    def root(self) -> Path:
        return self._root

    def _identity_changed(self, *_args: object) -> None:
        self._trial_timer.start()
        self._update_preview()

    def _suggest_trial(self) -> None:
        labels = self.fields.labels()
        if labels.volunteer and labels.label and labels.activity:
            self.fields.trial.setValue(
                next_trial_number(self._root, labels.volunteer, labels.label, labels.activity)
            )

    def _advance_trial(self) -> None:
        labels = self.fields.labels()
        used = next_trial_number(self._root, labels.volunteer, labels.label, labels.activity)
        self.fields.trial.setValue(max(labels.trial + 1, used))
        self.fields.notes.clear()

    def _update_preview(self, *_args: object) -> None:
        labels = self.fields.labels()
        self._preview.setText(f"Berkas akan dibuat di {self._root}\\sesi dengan nama {preview_name(labels)}")

    def _browse_clicked(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Pilih lokasi penyimpanan", str(self._root))
        if not chosen:
            return
        self._root = Path(chosen)
        self._root_edit.setText(str(self._root))
        self._settings.setValue("root", str(self._root))
        self._controller.set_storage_root(self._root)
        self._update_preview()
        self._trial_timer.start()
        self.root_changed.emit(self._root)

    def save_settings(self) -> None:
        values = {
            "root": str(self._root),
            "orientation": self.fields.orientation.text().strip(),
            "countdown": self._countdown.value(),
            "lead": self._lead.value(),
            "automatic": "true" if self._automatic.isChecked() else "false",
            "duration": self._duration.value(),
            "sound": "true" if self._sound.isChecked() else "false",
        }
        for key, value in values.items():
            self._settings.setValue(key, value)

    # ======================================================================
    # Tombol
    # ======================================================================

    def _start_clicked(self) -> None:
        labels = self.fields.labels()
        problems = label_problems(labels)
        duration = float(self._duration.value()) if self._automatic.isChecked() else None
        if duration is not None and duration <= self._lead.value():
            problems.append("Durasi otomatis harus lebih panjang daripada jeda awal.")
        if problems:
            self.notices.add(Notice("warning", "Isian belum lengkap.", " ".join(problems)))
            return
        self.save_settings()
        self._pause.setChecked(False)
        self._start.setEnabled(False)  # cegah klik kedua sebelum status berikutnya terbaca
        self._controller.start(
            StartRequest(labels, self._root, self._countdown.value(), self._lead.value(), duration)
        )
        QTimer.singleShot(500, self._refresh_buttons)  # bila permintaan ditolak tanpa perubahan status

    def _stop_clicked(self) -> None:
        self._stop.setEnabled(False)
        if self._state is not None and self._state.phase is Phase.PREPARING:
            self._controller.cancel_prepare()
        else:
            self._controller.stop()
        QTimer.singleShot(500, self._refresh_buttons)

    def _mark_clicked(self) -> None:
        if self._controller.mark(""):
            return
        self.notices.add(Notice("warning", "Penanda tidak tercatat.", "Penanda hanya bisa dibuat saat merekam."))

    def _partial_clicked(self) -> None:
        answer = ask(
            self,
            "Simpan sebagian",
            "Perangkat belum selesai mengirim data. Bila diakhiri sekarang, sesi disimpan sebagai rekaman "
            "sebagian dan koneksi diputus. Sisa data tetap di perangkat selama perangkat tidak dimatikan.",
            [("wait", "Tunggu"), ("save", "Simpan sebagian")],
            "wait",
        )
        if answer == "save":
            self._controller.abort_session("Diakhiri operator sebelum pengiriman selesai")

    def _open_clicked(self) -> None:
        result = self._state.result if self._state else None
        target = self._root
        if result is not None:
            target = result.csv_path or result.metadata_path or result.folder
        if not reveal(target):
            self.notices.add(Notice("warning", "Lokasi tidak ditemukan.", str(target)))

    def _pause_toggled(self, paused: bool) -> None:
        self._paused = paused
        self._pause.setText("Lanjutkan tampilan" if paused else "Jeda tampilan")
        self.plots.set_explore(paused)

    def _connect_clicked(self) -> None:
        state = self._state
        if state is None:
            return
        if state.connected or state.phase is Phase.CONNECTING:
            self.request_disconnect()
            return
        item = self._devices.currentItem()
        if item is not None:
            self._controller.connect(item.data(Qt.ItemDataRole.UserRole))

    def request_disconnect(self) -> None:
        state = self._controller.state
        if not state.session_active:
            self._controller.disconnect()
            return
        answer = ask(
            self,
            "Putuskan koneksi",
            "Sesi masih berjalan. Memutus koneksi sekarang membuat rekaman tersimpan sebagian.",
            [("stay", "Lanjutkan merekam"), ("stop", "Hentikan dan simpan"), ("cut", "Putuskan sekarang")],
            "stay",
        )
        if answer == "stop":
            self._controller.stop()
        elif answer == "cut":
            self._controller.disconnect()

    def _recover_clicked(self) -> None:
        foreign = self._state.foreign if self._state else None
        if foreign is None:
            return
        labels = foreign.matches[0].labels if foreign.matches else None
        if labels is None or label_problems(labels):
            dialog = LabelDialog(
                self,
                "Pulihkan sesi lama",
                "Identitas sesi ini tidak ditemukan di PC. Isi sesuai percobaan yang dulu direkam, "
                "bukan percobaan berikutnya.",
                TrialLabels("", "", "", 1),
                ask_reason=False,
            )
            if not dialog.exec():
                return
            labels = dialog.fields.labels()
        self._controller.recover_foreign(labels, self._root)

    def _close_old_clicked(self) -> None:
        foreign = self._state.foreign if self._state else None
        if foreign is None:
            return
        if not foreign.saved_complete:
            answer = ask(
                self,
                "Tutup sesi lama",
                "Tidak ada rekaman lengkap sesi ini di lokasi penyimpanan sekarang. Setelah ditutup, "
                "perangkat menghapusnya dan sesi tidak dapat dipulihkan dari perangkat. "
                "Hanya Summary yang akan disimpan.",
                [("keep", "Batal"), ("close", "Tutup sesi lama")],
                "keep",
            )
            if answer != "close":
                return
        self._controller.close_foreign(self._root)

    # ======================================================================
    # Pembaruan berkala, sekitar 25 kali per detik
    # ======================================================================

    def tick(self, state: ControllerState) -> None:
        now = time.monotonic()
        previous = self._state
        if state is not previous:
            self._state = state
            self._apply_state(previous, state)
        self._update_band(state, now)
        self._play_cues(state, now)
        self.notices.expire()
        recorder = self._controller.recorder
        if recorder is not self._last_recorder:
            self._last_recorder = recorder
            self._pause.setChecked(False)
            self.plots.set_explore(False)
            self.plots.clear()
        if recorder is not None:
            if not self._paused and (state.session_active or state.phase is Phase.WAITING_START):
                self.plots.show_live(recorder.live_window(LIVE_SECONDS), LIVE_SECONDS)
                self.plots.set_events(recorder.event_times())
            if now - self._last_metrics >= 0.2:
                self._last_metrics = now
                self._update_metrics(state, recorder)

    def _apply_state(self, previous: ControllerState | None, state: ControllerState) -> None:
        if previous is None or state.devices != previous.devices:
            self._show_devices(state)
        if previous is None or state.result is not previous.result:
            self._show_result(state.result)
            if state.result is not None:
                self._recovered = state.result.metadata["session"]["origin"] != "recording"
                self._show_whole_session()
                self.session_saved.emit()
        if state.trial_epoch != self._epoch:
            self._epoch = state.trial_epoch
            if self._recovered:
                self._suggest_trial()  # pemulihan bukan percobaan baru
            else:
                self._advance_trial()
        self._show_device_info(state)
        self._show_foreign(state.foreign)
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        state = self._state
        if state is None:
            return
        phase = state.phase
        idle = not state.busy and not state.session_active
        self._start.setEnabled(phase is Phase.READY and idle)
        preparing = phase is Phase.PREPARING
        self._stop.setText("Batalkan" if preparing else "Berhenti")
        self._stop.setEnabled(preparing or state.can_stop)
        self._mark.setEnabled(phase is Phase.RECORDING)
        self._next.setEnabled(phase is Phase.DONE and state.connected and idle)
        self._open.setEnabled(not state.session_active)
        self._retry.setVisible(state.can_retry_save and idle)
        self._partial.setVisible(
            state.session_active and (phase is Phase.FINISHING or not state.connected)
        )
        self._pause.setEnabled(state.session_active)

        connecting = phase is Phase.CONNECTING
        self._scan.setText("Memindai…" if state.scanning else "Pindai")
        self._scan.setEnabled(idle and not state.scanning and not state.connected)
        self._connect.setText("Putuskan" if state.connected else "Batalkan" if connecting else "Hubungkan")
        self._connect.setEnabled(
            state.connected
            or connecting
            or (idle and self._devices.currentItem() is not None)
        )
        self._refresh.setEnabled(state.connected and idle)
        self._reinit.setVisible(state.sensor_error)
        self._reinit.setEnabled(idle)
        self._recover.setEnabled(idle)
        self._close_old.setEnabled(idle)
        locked = state.session_active or phase in (Phase.PREPARING, Phase.WAITING_START)
        for item in self._trial_inputs:
            item.setEnabled(not locked)
        if not locked:
            self._duration.setEnabled(self._automatic.isChecked())

    def _show_devices(self, state: ControllerState) -> None:
        """Perbarui daftar tanpa memilih perangkat untuk operator."""
        listed = [self._devices.item(row) for row in range(self._devices.count())]
        items = {item.data(Qt.ItemDataRole.UserRole): item for item in listed}
        for device in state.devices:
            item = items.pop(device.address, None)
            if item is None:
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, device.address)
                self._devices.addItem(item)
            signal = f"{device.rssi} dBm" if device.rssi is not None else "RSSI tidak tersedia"
            item.setText(f"{device.name or 'Heimdal tanpa nama'}\n{device.address}   {signal}")
        for item in items.values():
            self._devices.takeItem(self._devices.row(item))

    def _show_device_info(self, state: ControllerState) -> None:
        config, status = state.config, state.status
        if not state.connected or config is None:
            self._device_info.setText("Pindai, pilih perangkat dari daftar, lalu hubungkan.")
            return
        lines = [
            f"Terhubung ke {state.address}",
            f"Firmware {config.firmware_version}, protokol {config.version}, sensor {config.sensor_name}",
            f"±{config.accel_fs_g} g, ±{config.gyro_fs_dps} dps, "
            f"{config.accel_ug_per_lsb / 1e6:.6f} g/LSB, {config.gyro_udps_per_lsb / 1e6:.3f} dps/LSB",
        ]
        if status is not None:
            low = " (di bawah 247, pengiriman lebih lambat)" if status.att_mtu < FULL_MTU else ""
            lines.append(f"Keadaan perangkat: {state_text(status.state)}. MTU {status.att_mtu}{low}")
        if state.mismatches:
            lines.append("! Tidak sesuai target dataset, CSV masuk folder tinjauan:")
            lines.extend(state.mismatches)
        self._device_info.setText("\n".join(lines))

    def _show_whole_session(self) -> None:
        """Setelah selesai, tampilkan seluruh sesi supaya operator bisa langsung meninjaunya."""
        recorder = self._controller.recorder
        if recorder is None:
            return
        seconds = recorder.stats().device_seconds
        if seconds <= MAX_REVIEW_SECONDS:
            self.plots.show_window(recorder.live_window(seconds + 1.0))
            self.plots.set_events(recorder.event_times())
        self._pause.setChecked(False)
        self.plots.set_explore(True)

    def _show_foreign(self, foreign: ForeignSession | None) -> None:
        for widget in (self._foreign_text, self._recover, self._close_old):
            widget.setVisible(foreign is not None)
        if foreign is None:
            return
        text = f"Sesi lama 0x{foreign.session_id:08X}, {number(foreign.records_acquired)} sampel menurut perangkat. "
        if foreign.matches:
            best = foreign.matches[0]
            text += f"Di PC ada {best.base} berisi {number(best.unique)} sampel ({theme.status_text(best.status)}). "
        else:
            text += "Tidak ada rekaman sesi ini di lokasi penyimpanan sekarang. "
        if foreign.saved_complete:
            text += "Sesi sudah tersimpan lengkap dan aman ditutup."
        elif foreign.finished:
            text += "Semua data sudah terkirim dari perangkat, jadi pemulihan hanya mengambil Summary akhirnya."
        else:
            text += "Sebagian data mungkin masih ada di perangkat. Pulihkan sebelum perangkat dimatikan."
        self._foreign_text.setText(text)
        self._close_old.setVisible(foreign.finished)

    def _show_result(self, result: SessionResult | None) -> None:
        self._result_view.setVisible(result is not None)
        if result is None:
            return
        mark, color = theme.STATUS_MARKS[str(result.status)]
        parts = [
            f"<p style='font-size:13pt'><b><span style='color:{color}'>{mark}</span> "
            f"{result.status}: {theme.status_text(str(result.status))}</b></p>",
            f"<p>{html.escape(result.base)}<br>{number(result.csv_rows)} baris CSV"
            + (f" di {html.escape(result.csv_path.parent.name)}" if result.csv_path else ", CSV tidak dibuat")
            + "</p>",
            "<ul>" + "".join(f"<li>{html.escape(reason)}</li>" for reason in result.reasons) + "</ul>",
        ]
        if result.warnings:
            items = "".join(f"<li>{html.escape(item)}</li>" for item in result.warnings)
            parts.append(f"<p>Untuk ditinjau:</p><ul>{items}</ul>")
        parts.append("<p>Status ini tidak menilai kebenaran label. Tinjau label di halaman Riwayat.</p>")
        self._result_view.setHtml("".join(parts))

    def _update_band(self, state: ControllerState, now: float) -> None:
        phase = state.phase
        style, title, detail = theme.BAND_STYLES[phase], str(phase), state.detail
        time_text = note = ""
        if phase is Phase.PREPARING and state.countdown is not None:
            time_text, note = str(state.countdown), "detik lagi, belum merekam"
        elif phase is Phase.RECORDING and state.recording_since is not None:
            time_text = clock(now - state.recording_since)
            if state.stop_at is not None:
                note = f"berhenti otomatis {clock(state.stop_at - now)} lagi"
            if not state.connected:
                style, title = theme.BAND_STYLES[Phase.PROBLEM], "Merekam, koneksi putus"
            elif state.cue_at is not None:
                if now < state.cue_at:
                    title = "Merekam, tetap diam"
                    detail = f"Isyarat bergerak dalam {number(state.cue_at - now, 1)} detik."
                elif now < state.cue_at + CUE_HOLD_S:
                    title = "Mulai bergerak"
        elif phase is Phase.DONE and state.result is not None:
            if state.result.status is not Integrity.COMPLETE:
                style = theme.DONE_WITH_ISSUES
            title = f"Selesai: {theme.status_text(str(state.result.status))}"
        self.band.show_state(style, title, detail, time_text, note)

    def _play_cues(self, state: ControllerState, now: float) -> None:
        if state.countdown != self._last_count:
            self._last_count = state.countdown
            if state.countdown is not None and state.countdown <= 3 and self._sound.isChecked():
                beep(660, 90)
        cue = state.cue_at
        if cue is not None and cue != self._cue_played_for and now >= cue:
            self._cue_played_for = cue
            if state.phase is Phase.RECORDING and self._sound.isChecked():
                beep(1320, 450)

    def _update_metrics(self, state: ControllerState, recorder: SessionRecorder) -> None:
        stats = recorder.stats()
        config = state.config or recorder.data.config
        show = self._metrics.set
        show("duration", f"{number(stats.device_seconds, 2)} s")
        show("unique", number(stats.unique))
        if state.result is not None:
            show("written", f"{number(state.result.csv_rows)} CSV", state.result.csv_rows != stats.unique)
        else:
            show("written", f"{number(stats.journaled_records)} jurnal")
        show("missing", number(stats.missing), stats.missing > 0)
        show("duplicates", number(stats.duplicates))
        errors = stats.conflicts + stats.malformed + stats.lost_packets
        show("errors", number(errors), errors > 0)
        self._metrics.set_tip(
            "errors",
            f"Konflik isi {stats.conflicts}, paket atau nomor cacat {stats.malformed}, "
            f"paket hilang karena antrean penuh {stats.lost_packets}",
        )
        show(
            "queue",
            f"{number(stats.queue_size)} / {number(stats.queue_capacity)}",
            stats.queue_size > stats.queue_capacity // 2,
        )
        if stats.storage_error:
            show("storage", "Gagal menulis", True)
        else:
            show("storage", f"Normal, {number(stats.journal_bytes / 1024)} KB")
        show("odr", f"{number(config.odr_nominal_mhz / 1000)} Hz" if config else "–")
        live = state.session_active and stats.receive_rate_hz is not None
        show("pc_rate", f"{number(stats.receive_rate_hz or 0, 1)} Hz" if live else "–")
        measured = state.measured_rate_hz
        show("measured", f"{number(measured, 3)} Hz" if measured else "tidak tersedia")
        show("markers", number(stats.markers))

