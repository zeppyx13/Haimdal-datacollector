"""Hal khusus Windows: suara isyarat, cegah sleep, buka Explorer, dan kerja latar."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal

log = logging.getLogger(__name__)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


def keep_awake(active: bool) -> None:
    """Cegah PC tidur selama sesi. Berlaku untuk thread pemanggil, jadi panggil dari GUI."""
    if sys.platform != "win32":
        return
    flags = _ES_CONTINUOUS
    if active:
        flags |= _ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED
    ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))


def beep(frequency: int, milliseconds: int) -> None:
    """Bunyikan nada tanpa menahan GUI."""

    def play() -> None:
        try:
            import winsound

            winsound.Beep(frequency, milliseconds)
        except (ImportError, RuntimeError) as exc:
            log.warning("isyarat suara gagal: %s", exc)

    threading.Thread(target=play, name="isyarat", daemon=True).start()


def reveal(path: Path) -> bool:
    """Tampilkan berkas atau folder di Explorer. False bila sudah tidak ada."""
    if path.is_file():
        # Explorer mem-parsing argumennya sendiri, sehingga tanda kutip harus tepat di sini.
        subprocess.Popen(f'explorer /select,"{path}"')
        return True
    if path.is_dir():
        subprocess.Popen(["explorer", str(path)])
        return True
    return False


class Background(QObject):
    """Jalankan pekerjaan disk di luar thread GUI dan kembalikan hasilnya ke thread GUI."""

    _finished = Signal(object, object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="latar")
        self._finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def run(
        self,
        work: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        def finished(future: Future[Any]) -> None:
            try:
                self._finished.emit(future, on_done, on_error)
            except RuntimeError:
                pass  # jendela sudah ditutup

        self._pool.submit(work).add_done_callback(finished)

    def _deliver(
        self,
        future: Future[Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        error = future.exception()
        if error is None:
            on_done(future.result())
        else:
            on_error(error)

    def close(self) -> None:
        # Pekerjaan yang sudah berjalan (pemulihan, ekspor) diselesaikan dulu.
        self._pool.shutdown(wait=True, cancel_futures=True)
