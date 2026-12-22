"""Dua grafik dengan sumbu waktu bersama: percepatan dan kecepatan sudut."""

from __future__ import annotations

import os
from typing import Any

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

os.environ["PYQTGRAPH_QT_LIB"] = "PySide6"
import pyqtgraph as pg  # noqa: E402

from ..samples import LiveWindow  # noqa: E402
from . import theme  # noqa: E402

# Skala Y tampilan langsung melompat antar nilai tetap supaya sumbu tidak bergetar.
_ACCEL_STEPS = (2.0, 4.0, 8.0, 17.0)
_GYRO_STEPS = (50.0, 125.0, 250.0, 500.0, 1000.0, 2100.0, 2400.0)


class _Plot(QWidget):
    """Satu grafik tiga sumbu dengan legenda yang juga menjadi pembacaan nilai."""

    def __init__(self, title: str, unit: str, decimals: int, steps: tuple[float, ...]) -> None:
        super().__init__()
        self._decimals = decimals
        self._steps = steps
        self._events: list[Any] = []

        heading = QLabel(f"{title} ({unit})")
        heading.setProperty("role", "heading")
        self._legend = QLabel()
        self._legend.setTextFormat(Qt.TextFormat.RichText)
        header = QHBoxLayout()
        header.setContentsMargins(4, 0, 4, 0)
        header.addWidget(heading)
        header.addStretch(1)
        header.addWidget(self._legend)

        self.view = pg.PlotWidget(background=theme.CHART_SURFACE)
        item = self.view.getPlotItem()
        item.setMenuEnabled(False)
        item.hideButtons()
        item.showGrid(x=True, y=True, alpha=0.18)
        for name in ("left", "bottom"):
            axis = item.getAxis(name)
            axis.setPen(pg.mkPen(theme.CHART_AXIS))
            axis.setTextPen(pg.mkPen(theme.MUTED))
            axis.enableAutoSIPrefix(False)
        item.getAxis("left").setWidth(58)  # lebar tetap agar kedua sumbu waktu sejajar
        item.addItem(pg.InfiniteLine(0, angle=0, pen=pg.mkPen(theme.CHART_AXIS)))
        self._curves = [
            item.plot(pen=pg.mkPen(color, width=2), connect="finite") for color in theme.AXIS_COLORS
        ]
        self.crosshair = pg.InfiniteLine(angle=90, pen=pg.mkPen(theme.MUTED))
        self.crosshair.setVisible(False)
        item.addItem(self.crosshair, ignoreBounds=True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addLayout(header)
        layout.addWidget(self.view, 1)
        self.show_values(None)

    def set_values(self, t: np.ndarray, values: np.ndarray) -> None:
        for axis, curve in enumerate(self._curves):
            curve.setData(t, values[:, axis], connect="finite")

    def scale_live(self, values: np.ndarray) -> None:
        peak = 0.0
        if values.size and np.isfinite(values).any():
            peak = float(np.nanmax(np.abs(values)))
        limit = next((step for step in self._steps if peak <= step * 0.97), self._steps[-1])
        self.view.setYRange(-limit, limit, padding=0)

    def show_values(self, row: np.ndarray | None) -> None:
        parts = []
        for axis, (name, color) in enumerate(zip("XYZ", theme.AXIS_COLORS)):
            text = f"<span style='color:{color}'>&#9644;</span>&nbsp;{name}"
            if row is not None:
                text += f"&nbsp;{row[axis]:+.{self._decimals}f}"
            parts.append(text)
        self._legend.setText("&nbsp;&nbsp;&nbsp;&nbsp;".join(parts))

    def set_events(self, events: list[tuple[float, str]]) -> None:
        for line in self._events:
            self.view.removeItem(line)
        self._events = []
        for time_s, label in events:
            line = pg.InfiniteLine(
                time_s,
                angle=90,
                pen=pg.mkPen(theme.TEXT, style=Qt.PenStyle.DashLine),
                label=label.replace("{", "{{").replace("}", "}}"),  # pyqtgraph memformat teks ini
                labelOpts={"position": 0.92, "color": theme.TEXT, "fill": theme.CHART_SURFACE},
            )
            self.view.addItem(line, ignoreBounds=True)
            self._events.append(line)


class SignalPlots(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._accel = _Plot("Percepatan", "g", 3, _ACCEL_STEPS)
        self._gyro = _Plot("Kecepatan sudut", "dps", 2, _GYRO_STEPS)
        self._gyro.view.setXLink(self._accel.view)
        self._gyro.view.getPlotItem().setLabel(
            "bottom", "Waktu perangkat sejak sampel pertama (detik)", color=theme.MUTED
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self._accel, 1)
        layout.addWidget(self._gyro, 1)

        self._t = np.zeros(0)
        self._accel_values = np.zeros((0, 3))
        self._gyro_values = np.zeros((0, 3))
        self._event_key: list[tuple[float, str]] = []
        self._explore = False
        self._proxies = [
            pg.SignalProxy(plot.view.scene().sigMouseMoved, rateLimit=30, slot=slot)
            for plot, slot in ((self._accel, self._hover_accel), (self._gyro, self._hover_gyro))
        ]
        self.set_explore(False)

    # --- Data ---------------------------------------------------------------

    def clear(self) -> None:
        empty = np.zeros((0, 3))
        self._assign(np.zeros(0), empty, empty)
        self.set_events([])

    def show_live(self, window: LiveWindow, seconds: float) -> None:
        """Gambar seluruh titik di jendela bergulir. Seq hilang tetap menjadi celah."""
        self._assign(window.t_s, window.accel_g, window.gyro_dps)
        end = seconds
        if len(window.t_s):
            end = max(seconds, float(np.nanmax(window.t_s)))
        self._accel.view.setXRange(end - seconds, end, padding=0)
        self._accel.scale_live(window.accel_g)
        self._gyro.scale_live(window.gyro_dps)

    def show_recording(self, t_s: np.ndarray, accel: np.ndarray, gyro: np.ndarray, gap_s: float) -> None:
        """Gambar satu rekaman utuh. Baris NaN disisipkan di celah agar garis terputus."""
        cuts = np.flatnonzero(np.diff(t_s) > gap_s) + 1
        self._assign(
            np.insert(t_s, cuts, np.nan),
            np.insert(accel, cuts, np.nan, axis=0),
            np.insert(gyro, cuts, np.nan, axis=0),
        )
        self.reset_view()

    def show_window(self, window: LiveWindow) -> None:
        self._assign(window.t_s, window.accel_g, window.gyro_dps)
        self.reset_view()

    def reset_view(self) -> None:
        if not np.isfinite(self._t).any():
            return
        start, end = float(np.nanmin(self._t)), float(np.nanmax(self._t))
        self._accel.view.setXRange(start, max(end, start + 0.1), padding=0.01)
        self._accel.scale_live(self._accel_values)
        self._gyro.scale_live(self._gyro_values)

    def set_events(self, events: list[tuple[float, str]]) -> None:
        if events != self._event_key:
            self._event_key = list(events)
            self._accel.set_events(events)
            self._gyro.set_events(events)

    def _assign(self, t: np.ndarray, accel: np.ndarray, gyro: np.ndarray) -> None:
        self._t, self._accel_values, self._gyro_values = t, accel, gyro
        self._accel.set_values(t, accel)
        self._gyro.set_values(t, gyro)

    # --- Penjelajahan -------------------------------------------------------

    def set_explore(self, enabled: bool) -> None:
        """Zoom, geser, dan pembacaan nilai. Mati saat grafik bergulir."""
        self._explore = enabled
        for plot in (self._accel, self._gyro):
            plot.view.setMouseEnabled(x=enabled, y=enabled)
            if not enabled:
                plot.crosshair.setVisible(False)
                plot.show_values(None)

    def _hover_accel(self, args: tuple[Any, ...]) -> None:
        self._hover(self._accel, args[0])

    def _hover_gyro(self, args: tuple[Any, ...]) -> None:
        self._hover(self._gyro, args[0])

    def _hover(self, plot: _Plot, position: Any) -> None:
        if not self._explore or not len(self._t):
            return
        box = plot.view.getPlotItem().getViewBox()
        if not box.sceneBoundingRect().contains(position):
            return
        distance = np.abs(self._t - box.mapSceneToView(position).x())
        if not np.isfinite(distance).any():
            return
        nearest = int(np.nanargmin(distance))
        for target, values in ((self._accel, self._accel_values), (self._gyro, self._gyro_values)):
            target.crosshair.setPos(float(self._t[nearest]))
            target.crosshair.setVisible(True)
            target.show_values(values[nearest])
