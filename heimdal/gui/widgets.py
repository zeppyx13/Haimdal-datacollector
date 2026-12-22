"""Widget kecil yang dipakai bersama: pita status, pemberitahuan, dan deret angka."""

from __future__ import annotations

import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen, QPolygonF
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..controller import Notice
from . import theme

MAX_NOTICES = 3
INFO_SECONDS = 8.0


def panel(title: str = "") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("role", "panel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 12)
    layout.setSpacing(8)
    if title:
        heading = QLabel(title)
        heading.setProperty("role", "heading")
        layout.addWidget(heading)
    return frame, layout


def muted(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setProperty("role", "muted")
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def button(text: str, role: str = "", tip: str = "") -> QPushButton:
    result = QPushButton(text)
    if role:
        result.setProperty("role", role)
    if tip:
        result.setToolTip(tip)
    return result


def number(value: int | float, decimals: int = 0) -> str:
    """Format angka Indonesia: titik ribuan, koma desimal."""
    return f"{value:,.{decimals}f}".translate(str.maketrans(",.", ".,"))


def clock(seconds: float) -> str:
    tenths = max(0, int(seconds * 10))
    minutes, rest = divmod(tenths, 600)
    return f"{minutes:02d}:{rest // 10:02d},{rest % 10}"


class PhaseIcon(QWidget):
    """Bentuk berbeda untuk tiap keadaan, supaya status terbaca tanpa mengandalkan warna."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(44, 44)
        self._shape = "ring"
        self._color = QColor(theme.TEXT)

    def set_shape(self, shape: str, color: str) -> None:
        self._shape, self._color = shape, QColor(color)
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self._color, 4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        area = QRectF(6, 6, 32, 32)
        match self._shape:
            case "dot":
                painter.setBrush(self._color)
                painter.drawEllipse(area)
            case "check":
                painter.drawPolyline(QPolygonF([QPointF(9, 23), QPointF(19, 33), QPointF(36, 12)]))
            case "triangle":
                painter.drawPolygon(QPolygonF([QPointF(22, 7), QPointF(38, 36), QPointF(6, 36)]))
                painter.drawLine(QPointF(22, 18), QPointF(22, 26))
                painter.drawPoint(QPointF(22, 31))
            case "clock":
                painter.drawEllipse(area)
                painter.drawPolyline(QPolygonF([QPointF(22, 13), QPointF(22, 22), QPointF(29, 26)]))
            case _:
                painter.drawEllipse(area)
        painter.end()


class StatusBand(QFrame):
    """Pita keadaan besar. Dirancang terbaca dari jarak dua sampai tiga meter."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("statusBand")
        self.setMinimumHeight(92)
        self._icon = PhaseIcon()
        self._title = QLabel()
        self._title.setObjectName("bandTitle")
        self._detail = QLabel()
        self._detail.setObjectName("bandDetail")
        self._detail.setTextFormat(Qt.TextFormat.PlainText)
        self._detail.setWordWrap(True)
        self._clock = QLabel()
        self._clock.setObjectName("bandClock")
        self._clock_note = QLabel()
        self._clock_note.setObjectName("bandNote")
        for label in (self._clock, self._clock_note):
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self._title)
        text.addWidget(self._detail)
        timing = QVBoxLayout()
        timing.setSpacing(0)
        timing.addWidget(self._clock)
        timing.addWidget(self._clock_note)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 10, 22, 10)
        layout.setSpacing(16)
        layout.addWidget(self._icon)
        layout.addLayout(text, 1)
        layout.addLayout(timing)
        self._style: theme.BandStyle | None = None

    def show_state(
        self, style: theme.BandStyle, title: str, detail: str, clock_text: str = "", note: str = ""
    ) -> None:
        if style != self._style:
            self._style = style
            self._icon.set_shape(style.icon, style.text)
            self.setStyleSheet(
                f"#statusBand {{ background: {style.background}; border-radius: 6px; }}"
                f"#statusBand QWidget, #statusBand QLabel {{ background: transparent; color: {style.text}; }}"
                f"#bandTitle {{ font-family: {theme.DISPLAY_FONT}; font-size: 26pt; font-weight: 600; }}"
                "#bandDetail { font-size: 12pt; }"
                f"#bandClock {{ font-family: {theme.DISPLAY_FONT}; font-size: 32pt; font-weight: 600; }}"
                "#bandNote { font-size: 11pt; }"
            )
        for label, value in (
            (self._title, title),
            (self._detail, detail),
            (self._clock, clock_text),
            (self._clock_note, note),
        ):
            if label.text() != value:
                label.setText(value)


class NoticeArea(QWidget):
    """Pesan terbaru di bawah pita status. Peringatan tetap ada sampai ditutup."""

    _MARKS = {"info": ("i", theme.TEXT), "warning": ("!", theme.WARNING), "error": ("✖", theme.CRITICAL)}

    def __init__(self) -> None:
        super().__init__()
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._rows: list[tuple[QFrame, float | None]] = []
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

    def add(self, notice: Notice) -> None:
        row = QFrame()
        row.setProperty("role", "panel")
        mark_text, color = self._MARKS.get(notice.level, self._MARKS["info"])
        mark = QLabel(mark_text)
        mark.setStyleSheet(f"color: {color}; font-size: 14pt; font-weight: 700;")
        mark.setFixedWidth(20)
        text = QLabel(f"{notice.title} {notice.text}".strip())
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        close = button("Tutup")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(12, 6, 8, 6)
        layout.addWidget(mark)
        layout.addWidget(text, 1)
        layout.addWidget(close)
        close.clicked.connect(lambda: self._remove(row))
        expires = time.monotonic() + INFO_SECONDS if notice.level == "info" else None
        self._rows.append((row, expires))
        self._layout.addWidget(row)
        while len(self._rows) > MAX_NOTICES:
            self._remove(self._rows[0][0])

    def expire(self) -> None:
        now = time.monotonic()
        for row, expires in list(self._rows):
            if expires is not None and now >= expires:
                self._remove(row)

    def _remove(self, row: QFrame) -> None:
        self._rows = [item for item in self._rows if item[0] is not row]
        self._layout.removeWidget(row)
        row.hide()
        row.deleteLater()


class MetricGrid(QFrame):
    """Deret angka dengan label di atasnya, tersusun dalam kolom tetap."""

    def __init__(self, names: list[tuple[str, str, str]], columns: int) -> None:
        super().__init__()
        self.setProperty("role", "panel")
        grid = QGridLayout(self)
        grid.setContentsMargins(14, 8, 14, 10)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(0)
        self._values: dict[str, QLabel] = {}
        for index, (key, title, tip) in enumerate(names):
            row, column = divmod(index, columns)
            caption = QLabel(title)
            caption.setProperty("role", "muted")
            value = QLabel("–")
            value.setProperty("role", "value")
            for label in (caption, value):
                label.setToolTip(tip)
            grid.addWidget(caption, row * 2, column)
            grid.addWidget(value, row * 2 + 1, column)
            grid.setColumnStretch(column, 1)
            self._values[key] = value

    def set_tip(self, key: str, text: str) -> None:
        if self._values[key].toolTip() != text:
            self._values[key].setToolTip(text)

    def set(self, key: str, text: str, alert: bool = False) -> None:
        label = self._values[key]
        if alert:
            text = f"! {text}"
        if label.text() != text:
            label.setText(text)
        if bool(label.property("alert")) != alert:
            label.setProperty("alert", alert)
            label.style().unpolish(label)
            label.style().polish(label)
