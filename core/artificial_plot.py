"""The plot on the pages of the Artificial Channel window (phase 2 U8): the two
outputs on the axes, the area their limits allow, the lines of the artificial
coordinates in it, the center, and where the outputs are and will go.

Drag to move the view, turn the wheel to zoom. ``sig_cursor`` follows the
mouse, ``sig_clicked`` is a click; both give output values.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

INK, MUTED, GRID = "#333333", "#666666", "#c9d1da"
AREA, AREA_EDGE = "#eef4fb", "#8fa3b8"
AXIS_COLORS = ("#257de0", "#00a383")
MARK = "#f47230"
LEGEND = (
    f'<span style="color:{MARK}">●</span> now &nbsp;&nbsp; '
    f'<span style="color:{MARK}">○</span> last target &nbsp;&nbsp; '
    f'<span style="color:{INK}">◇</span> new value &nbsp;&nbsp; '
    f'<span style="color:{INK}">✚</span> center (0, 0) &nbsp;&nbsp; '
    f'<span style="color:{AREA_EDGE}">■</span> allowed by the limits'
)


class ArtificialPlot(pg.PlotWidget):
    """``lines(channel, region)`` gives the coordinate lines
    (``artificial_map.py``). ``equal_axes``: one unit is as long on both axes,
    so that angles look right."""

    sig_cursor = QtCore.pyqtSignal(object)  # (x, y), None outside the plot
    sig_clicked = QtCore.pyqtSignal(float, float)

    def __init__(self, lines: Callable, *, equal_axes: bool = False):
        super().__init__(background="white")
        self._lines = lines
        self._channel = None
        self._drawn_region = None
        self.setMinimumSize(320, 260)
        item = self.getPlotItem()
        item.hideButtons()
        item.setMenuEnabled(False)
        for side in ("left", "bottom"):
            axis = item.getAxis(side)
            axis.enableAutoSIPrefix(False)
            axis.setPen(pg.mkPen("#9aa5b1"))
            axis.setTextPen(pg.mkPen(MUTED))
        self._view = item.getViewBox()
        self._view.setAspectLocked(equal_axes)
        self._view.disableAutoRange()

        self._area = QtWidgets.QGraphicsRectItem()
        self._area.setBrush(pg.mkBrush(AREA))
        self._area.setPen(pg.mkPen(AREA_EDGE, width=1.5))
        self._area.setZValue(-20)
        self._grid = pg.PlotCurveItem(pen=pg.mkPen(GRID, width=1), connect="finite")
        self._grid.setZValue(-10)
        self._axes = [pg.PlotCurveItem(pen=pg.mkPen(color, width=2)) for color in AXIS_COLORS]
        self._axis_names = [pg.TextItem(color=color, anchor=(1.1, 1.0)) for color in AXIS_COLORS]
        self._numbers: list[pg.TextItem] = []
        self._cursor_lines = [
            pg.InfiniteLine(angle=angle, pen=pg.mkPen("#9aa5b1", style=QtCore.Qt.PenStyle.DashLine))
            for angle in (90, 0)
        ]
        self.points = {
            "center": pg.ScatterPlotItem(symbol="+", size=17, pen=pg.mkPen(INK, width=1), brush=pg.mkBrush(INK)),
            "new": pg.ScatterPlotItem(symbol="d", size=13, pen=pg.mkPen(INK, width=1.5), brush=None),
            "target": pg.ScatterPlotItem(symbol="o", size=17, pen=pg.mkPen(MARK, width=2), brush=None),
            "now": pg.ScatterPlotItem(symbol="o", size=10, pen=pg.mkPen("white", width=1), brush=pg.mkBrush(MARK)),
        }
        for thing in (
            self._area,
            self._grid,
            *self._axes,
            *self._axis_names,
            *self._cursor_lines,
            *self.points.values(),
        ):
            self.addItem(thing, ignoreBounds=True)
        for line in self._cursor_lines:
            line.hide()
        self._view.sigRangeChanged.connect(lambda *_args: self._draw_lines())
        self.scene().sigMouseMoved.connect(self._on_mouse_moved)
        self.scene().sigMouseClicked.connect(self._on_mouse_clicked)

    def show_channel(self, channel, *, fit: bool) -> None:
        """Draw the map of ``channel``. ``fit``: show the whole area too."""
        self._channel = channel
        (x_low, x_high), (y_low, y_high) = self._limits()
        self._area.setRect(QtCore.QRectF(x_low, y_low, x_high - x_low, y_high - y_low))
        for side, name in zip(("bottom", "left"), channel.original_channels):
            self.getPlotItem().setLabel(side, name)
        self.show_point("center", channel.center)
        self._drawn_region = None
        if fit:
            self.fit()
        self._draw_lines()

    def show_point(self, kind: str, outputs) -> None:
        """Put the mark ``kind`` (a key of ``points``) at ``outputs``, None
        hides it."""
        x, y = ([], []) if outputs is None else ([outputs[0]], [outputs[1]])
        self.points[kind].setData(x=x, y=y)

    def fit(self) -> None:
        """Show the whole area and the center."""
        ranges = []
        for (low, high), center in zip(self._limits(), self._channel.center):
            low, high = min(low, center), max(high, center)
            ranges.append((low, high) if high > low else (low - 1.0, high + 1.0))
        self._view.setRange(xRange=ranges[0], yRange=ranges[1], padding=0.06)

    def _limits(self):
        return [self._channel.original_channel_limits[name] for name in self._channel.original_channels]

    def _draw_lines(self) -> None:
        """The coordinate lines of the part of the area in view."""
        if self._channel is None:
            return
        region = []
        for (low, high), (view_low, view_high) in zip(self._limits(), self._view.viewRange()):
            region += [max(low, view_low), min(high, view_high)]
        if region == self._drawn_region:
            return
        self._drawn_region = region
        if region[0] < region[1] and region[2] < region[3]:
            lines = self._lines(self._channel, region)
        else:
            lines = None
        gap = np.full((1, 2), np.nan)
        pieces = [piece for line in (lines.grid if lines else ()) for piece in (line, gap)]
        grid = np.concatenate(pieces) if pieces else np.empty((0, 2))
        self._grid.setData(grid[:, 0], grid[:, 1])
        for index, (curve, label) in enumerate(zip(self._axes, self._axis_names)):
            name, line = lines.axes[index] if lines else ("", np.empty((0, 2)))
            curve.setData(line[:, 0], line[:, 1])
            label.setVisible(len(line) > 0)
            if len(line):
                label.setText(name)
                label.setPos(*line[1])
        numbers = lines.numbers if lines else []
        while len(self._numbers) < len(numbers):
            label = pg.TextItem(color=MUTED, anchor=(0.5, 0.0))
            font = label.textItem.font()
            font.setPointSizeF(max(6.0, font.pointSizeF() - 1.0))
            label.setFont(font)
            label.setZValue(-5)
            self.addItem(label, ignoreBounds=True)
            self._numbers.append(label)
        for label, number in zip(self._numbers, numbers):
            label.setText(number[2])
            label.setPos(number[0], number[1])
        for index, label in enumerate(self._numbers):
            label.setVisible(index < len(numbers))

    # --- the mouse ---------------------------------------------------------

    def _at(self, position) -> tuple[float, float] | None:
        """The output values at a position of the scene."""
        if self._channel is None or not self._view.sceneBoundingRect().contains(position):
            return None
        point = self._view.mapSceneToView(position)
        return point.x(), point.y()

    def _on_mouse_moved(self, position) -> None:
        self._show_cursor(self._at(position))

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self._show_cursor(None)

    def _show_cursor(self, outputs) -> None:
        for line, value in zip(self._cursor_lines, outputs or (0.0, 0.0)):
            line.setVisible(outputs is not None)
            line.setValue(value)
        self.sig_cursor.emit(outputs)

    def _on_mouse_clicked(self, event) -> None:
        outputs = self._at(event.scenePos())
        if outputs is not None and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.sig_clicked.emit(*outputs)
