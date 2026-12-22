"""Warna, huruf, dan QSS tema gelap."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from ..controller import Phase
from ..models import INTEGRITY_TEXT, Integrity

WINDOW = "#20242a"
PANEL = "#282d34"
FIELD = "#1b1f24"
BORDER = "#434a54"
TEXT = "#efefef"
MUTED = "#a9b0b9"

CHART_SURFACE = "#191919"
CHART_GRID = "#303030"
CHART_AXIS = "#474747"
# X, Y, Z. Urutan ini sudah divalidasi aman untuk buta warna di atas CHART_SURFACE.
AXIS_COLORS = ("#338ced", "#e76624", "#00a888")

GOOD = "#0aac23"
WARNING = "#fbb315"
SERIOUS = "#f18a59"
CRITICAL = "#dc3c3d"

DISPLAY_FONT = '"Bahnschrift", "Segoe UI"'


@dataclass(frozen=True)
class BandStyle:
    icon: str
    background: str
    text: str


_NEUTRAL = BandStyle("ring", "#39404a", TEXT)
_PENDING = BandStyle("clock", WARNING, "#1d1a12")
_TROUBLE = BandStyle("triangle", SERIOUS, "#22150e")
_FINE = BandStyle("check", "#0b6a1d", "#ffffff")

BAND_STYLES = {
    Phase.DISCONNECTED: _NEUTRAL,
    Phase.CONNECTING: BandStyle("clock", "#39404a", TEXT),
    Phase.READY: _FINE,
    Phase.PREPARING: _PENDING,
    Phase.WAITING_START: _PENDING,
    Phase.RECORDING: BandStyle("dot", "#c02a2c", "#ffffff"),
    Phase.FINISHING: BandStyle("clock", "#2b5a8c", "#ffffff"),
    Phase.DONE: _FINE,
    Phase.PROBLEM: _TROUBLE,
}
DONE_WITH_ISSUES = _TROUBLE

# Status integritas selalu tampil sebagai simbol dan teks, tidak hanya warna.
STATUS_MARKS = {
    str(Integrity.COMPLETE): ("✔", GOOD),
    str(Integrity.INCOMPLETE): ("✖", CRITICAL),
    str(Integrity.UNVERIFIED): ("?", WARNING),
    "BELUM_SELESAI": ("…", SERIOUS),
}


def status_text(status: str) -> str:
    if status == "BELUM_SELESAI":
        return "Belum difinalisasi"
    try:
        return INTEGRITY_TEXT[Integrity(status)]
    except ValueError:
        return status


STYLESHEET = f"""
QWidget {{
    color: {TEXT};
    font-family: "Segoe UI";
    font-size: 10pt;
}}
QLabel[role="muted"] {{ color: {MUTED}; }}
QLabel[role="heading"] {{ font-size: 12pt; font-weight: 600; }}
QLabel[role="value"] {{ font-family: {DISPLAY_FONT}; font-size: 14pt; }}
QLabel[role="value"][alert="true"] {{ color: {WARNING}; }}

QFrame[role="panel"] {{ background: {PANEL}; border-radius: 6px; }}

QLineEdit, QPlainTextEdit, QTextBrowser, QSpinBox, QDoubleSpinBox, QComboBox, QDateEdit,
QListWidget, QTableWidget {{
    background: {FIELD};
    border: 1px solid {BORDER};
    border-radius: 4px;
    padding: 4px 6px;
    selection-background-color: #2b5a8c;
    selection-color: #ffffff;
}}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
QDateEdit:focus, QListWidget:focus, QTableWidget:focus {{ border: 1px solid #7fb4ea; }}
QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
QComboBox:disabled {{ color: #7f8791; }}
QComboBox QAbstractItemView {{ background: {FIELD}; selection-background-color: #2b5a8c; }}

QPushButton {{
    background: #3a414b;
    border: 1px solid #505863;
    border-radius: 4px;
    padding: 6px 12px;
}}
QPushButton:hover {{ background: #464e59; }}
QPushButton:pressed {{ background: #313740; }}
QPushButton:focus {{ border: 1px solid #7fb4ea; }}
QPushButton:disabled {{ color: #767e88; background: #2b3037; border-color: #3a414a; }}
QPushButton:checked {{ background: #2b5a8c; border-color: #7fb4ea; }}

QPushButton[role="primary"], QPushButton[role="stop"], QPushButton[role="action"] {{
    font-size: 12pt;
    font-weight: 600;
    padding: 10px 20px;
}}
QPushButton[role="primary"] {{ background: #f0f0ec; color: #1a1d21; border-color: #f0f0ec; }}
QPushButton[role="primary"]:hover {{ background: #ffffff; }}
QPushButton[role="primary"]:focus {{ border: 2px solid #7fb4ea; }}
QPushButton[role="stop"] {{ background: #c02a2c; color: #ffffff; border-color: #c02a2c; }}
QPushButton[role="stop"]:hover {{ background: #d53436; }}
QPushButton[role="stop"]:focus {{ border: 2px solid #ffffff; }}
QPushButton[role="primary"]:disabled, QPushButton[role="stop"]:disabled {{
    color: #767e88; background: #2b3037; border-color: #3a414a;
}}

QTabWidget::pane {{ border: 0; }}
QTabBar::tab {{ background: transparent; padding: 8px 18px; color: {MUTED}; font-size: 11pt; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {TEXT}; }}
QTabBar::tab:focus {{ color: #7fb4ea; }}

QHeaderView::section {{
    background: {PANEL}; color: {MUTED}; border: 0; border-bottom: 1px solid {BORDER}; padding: 6px;
}}
QTableWidget {{ gridline-color: #2c3138; padding: 0; }}
QScrollArea {{ border: 0; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; }}
QScrollBar::handle {{ background: #4a525d; border-radius: 4px; min-height: 28px; min-width: 28px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QSplitter::handle {{ background: {WINDOW}; }}
QToolTip {{ background: {FIELD}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}
"""


def apply_theme(app: QApplication) -> None:
    """Palet mengisi latar jendela dan popup, QSS hanya mengatur bentuk kontrol."""
    role = QPalette.ColorRole
    colors = {
        role.Window: WINDOW,
        role.WindowText: TEXT,
        role.Base: FIELD,
        role.AlternateBase: PANEL,
        role.Text: TEXT,
        role.PlaceholderText: "#858d97",
        role.Button: "#3a414b",
        role.ButtonText: TEXT,
        role.ToolTipBase: FIELD,
        role.ToolTipText: TEXT,
        role.Highlight: "#2b5a8c",
        role.HighlightedText: "#ffffff",
        role.Link: "#7fb4ea",
    }
    palette = QPalette()
    for target, color in colors.items():
        palette.setColor(target, QColor(color))
    for target in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, target, QColor("#7f8791"))
    app.setStyle("Fusion")
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)
