"""Heimdal Data Collector: titik masuk aplikasi desktop."""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType

from PySide6.QtCore import QCoreApplication, QLockFile, QSettings, QStandardPaths
from PySide6.QtWidgets import QApplication, QMessageBox

from heimdal import APP_NAME, APP_VERSION
from heimdal.controller import Controller
from heimdal.gui.main_window import MainWindow
from heimdal.gui.theme import apply_theme


def default_root() -> Path:
    if getattr(sys, "frozen", False):
        documents = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation
        )
        return Path(documents) / "HeimdalRecordings"
    return Path(__file__).resolve().parent / "recordings"


def configure_logging(folder: Path) -> None:
    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            folder / "aplikasi.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
    ]
    if sys.stderr is not None:  # tidak ada konsol pada build --windowed
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s",
        handlers=handlers,
    )


def log_uncaught(
    kind: type[BaseException], value: BaseException, trace: TracebackType | None
) -> None:
    logging.getLogger("heimdal").critical("kesalahan tak tertangani", exc_info=(kind, value, trace))


def main() -> int:
    QCoreApplication.setOrganizationName("Heimdal")
    QCoreApplication.setApplicationName("DataCollector")
    app = QApplication(sys.argv)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    apply_theme(app)

    data = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    data.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(data / "aplikasi.lock"))
    if not lock.tryLock(200):
        QMessageBox.warning(
            None, APP_NAME, "Aplikasi sudah berjalan. Pakai jendela yang sudah terbuka."
        )
        return 1

    configure_logging(data)
    sys.excepthook = log_uncaught
    threading.excepthook = lambda args: log_uncaught(
        args.exc_type, args.exc_value or args.exc_type(), args.exc_traceback
    )

    settings = QSettings(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, "Heimdal", "DataCollector"
    )
    root = Path(str(settings.value("root") or default_root()))
    controller = Controller()
    window = MainWindow(controller, settings, root)
    window.show()
    code = app.exec()
    controller.shutdown()  # tidak berefek bila jendela sudah menutupnya dengan benar
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
