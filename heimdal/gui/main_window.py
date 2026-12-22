"""Jendela utama: menyatukan halaman, membaca snapshot, dan mengatur penutupan yang aman."""

from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMainWindow, QTabWidget

from .. import APP_NAME, APP_VERSION
from ..controller import Controller, ControllerState, Notice, Phase
from . import theme
from .dialogs import ask
from .history_page import HistoryPage
from .record_page import RecordPage
from .system import keep_awake

log = logging.getLogger(__name__)

TICK_MS = 40  # sekitar 25 pembaruan per detik
STOP_CHECK_S = 2.0
_BUSY_PHASES = (Phase.PREPARING, Phase.WAITING_START)


class MainWindow(QMainWindow):
    def __init__(self, controller: Controller, settings: QSettings, root: Path) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setMinimumSize(1100, 680)
        self._controller = controller
        self._settings = settings
        self._record = RecordPage(controller, settings, root)
        self._history = HistoryPage(root)
        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.addTab(self._record, "Rekam")
        self._tabs.addTab(self._history, "Riwayat")
        self.setCentralWidget(self._tabs)

        self._record.root_changed.connect(self._history.set_root)
        self._record.session_saved.connect(self._history.mark_stale)
        self._history.notice.connect(self._show_notice)

        self._awake = False
        self._exit_requested_at: float | None = None
        self._stop_repeated = False
        self._shutdown: threading.Thread | None = None
        geometry = settings.value("geometry")
        if geometry is None or not self.restoreGeometry(geometry):
            self.resize(1440, 860)

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # --- Pembaruan berkala --------------------------------------------------

    def _tick(self) -> None:
        if self._shutdown is not None:
            if not self._shutdown.is_alive():
                self._timer.stop()
                self.close()
            return
        state = self._controller.state
        while True:
            try:
                self._show_notice(self._controller.notices.get_nowait())
            except queue.Empty:
                break
        self._record.tick(state)
        self._history.set_active_session(state.session_base if state.session_active else "")
        awake = state.session_active or state.phase in _BUSY_PHASES
        if awake != self._awake:
            self._awake = awake
            keep_awake(awake)
        if self._exit_requested_at is not None:
            self._continue_exit(state)

    def _show_notice(self, notice: Notice) -> None:
        self._record.notices.add(notice)
        if self._tabs.currentWidget() is not self._record:
            self.statusBar().showMessage(f"{notice.title} {notice.text}".strip(), 12000)

    # --- Penutupan ----------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutdown is not None:
            if self._shutdown.is_alive():
                event.ignore()
                return
            self._history.close_background()
            keep_awake(False)
            event.accept()
            return
        event.ignore()
        state = self._controller.state
        if state.session_active or state.phase in _BUSY_PHASES:
            self._ask_exit_during_session()
        elif state.can_retry_save and (state.result is None or not state.result.saved):
            answer = ask(
                self,
                "Rekaman belum tersimpan",
                "Sesi terakhir belum tersimpan utuh. Bila aplikasi ditutup, bagian yang hanya ada di "
                "memori hilang.",
                [("stay", "Kembali"), ("quit", "Tutup tanpa menyimpan")],
                "stay",
            )
            if answer == "quit":
                self._begin_shutdown()
        else:
            self._begin_shutdown()

    def _ask_exit_during_session(self) -> None:
        answer = ask(
            self,
            "Rekaman masih berjalan",
            "Menutup aplikasi sekarang membuat rekaman tersimpan sebagian. Pilih hentikan dan simpan "
            "untuk menunggu semua data diterima sebelum aplikasi ditutup.",
            [
                ("stay", "Lanjutkan merekam"),
                ("stop", "Hentikan, simpan, lalu tutup"),
                ("quit", "Tutup sekarang"),
            ],
            "stay",
        )
        if answer == "quit":
            self._begin_shutdown()
        elif answer == "stop":
            self._controller.cancel_prepare()
            self._controller.stop()
            self._stop_repeated = False
            self._exit_requested_at = time.monotonic()

    def _continue_exit(self, state: ControllerState) -> None:
        """Tutup setelah sesi benar-benar tersimpan. Batalkan bila ada yang perlu diputuskan."""
        if time.monotonic() - (self._exit_requested_at or 0) < STOP_CHECK_S:
            return
        if state.phase is Phase.RECORDING and state.can_stop:
            if self._stop_repeated:
                self._exit_requested_at = None  # STOP belum terkonfirmasi, operator perlu tahu
                return
            # Permintaan pertama bisa datang saat START masih ditunggu, sebelum ada sesi.
            self._stop_repeated = True
            self._exit_requested_at = time.monotonic()
            self._controller.stop()
        elif not state.session_active and not state.busy and state.phase not in _BUSY_PHASES:
            self._exit_requested_at = None
            if state.result is not None and not state.result.saved:
                return
            self._begin_shutdown()

    def _begin_shutdown(self) -> None:
        self._record.save_settings()
        self._settings.setValue("geometry", self.saveGeometry())
        self._settings.sync()
        self._tabs.setEnabled(False)
        self._record.band.show_state(
            theme.BAND_STYLES[Phase.FINISHING], "Menutup", "Menyimpan data dan memutus koneksi…"
        )
        self._shutdown = threading.Thread(target=self._controller.shutdown, name="penutupan", daemon=True)
        self._shutdown.start()
