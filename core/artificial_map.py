"""The coordinate lines that the plot of an artificial channel shows (phase 2
U8). Qt-free: each function returns ``MapLines`` in the units of the outputs,
cut at ``region`` (``(x_low, x_high, y_low, y_high)``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

LINES = 8  # about this many lines of each coordinate across the region


@dataclass
class MapLines:
    grid: list[np.ndarray] = field(default_factory=list)  # (points, 2) each
    axes: list[tuple[str, np.ndarray]] = field(default_factory=list)  # (channel name, line)
    # (x, y, text, index of its axis)
    numbers: list[tuple[float, float, str, int]] = field(default_factory=list)


def linear_lines(channel, region) -> MapLines:
    """Lines of equal value of the two artificial channels; each axis is the
    line where the other channel is 0."""
    lines = MapLines()
    names = channel.movers
    center = np.array(channel.center)
    units = [np.array(channel.outputs_at({**dict.fromkeys(names, 0.0), name: 1.0})) - center for name in names]
    corners = [channel.values_at((x, y)) for x in region[:2] for y in region[2:]]
    for index, name in enumerate(names):
        along, other = units[index], units[1 - index]
        for value, text in _steps(min(c[name] for c in corners), max(c[name] for c in corners)):
            point = center + value * along
            if value != 0.0:
                _add_line(lines.grid, _cut(point, other, region))
                if _inside(point, region):
                    lines.numbers.append((*point, text, index))
        _add_axis(lines, name, _cut(center, along, region))
    return lines


def polar_lines(channel, region) -> MapLines:
    """Circles around the center, a line every 30 degrees, and the two
    directions of ``along`` and ``across`` at the angle of the channel."""
    lines = MapLines()
    center = np.array(channel.center)
    corners = [math.dist(center, (x, y)) for x in region[:2] for y in region[2:]]
    nearest = math.dist(center, (np.clip(center[0], *region[:2]), np.clip(center[1], *region[2:])))
    turn = np.linspace(*_visible_angles(center, region), 361)
    circle = np.column_stack((np.cos(turn), np.sin(turn)))
    angle_name = channel.movers[2]
    units = []
    for name in channel.movers[:2]:
        values = {**dict.fromkeys(channel.movers, 0.0), angle_name: channel.angle, name: 1.0}
        units.append(np.array(channel.outputs_at(values)) - center)
    for degrees in range(0, 180, 30):
        direction = np.array((math.cos(math.radians(degrees)), math.sin(math.radians(degrees))))
        _add_line(lines.grid, _cut(center, direction, region))
    for radius, text in _steps(nearest, max(corners)):
        if radius <= 0.0:
            continue
        points = center + radius * circle
        x_low, x_high, y_low, y_high = region
        outside = (
            (points[:, 0] < x_low) | (points[:, 0] > x_high) | (points[:, 1] < y_low) | (points[:, 1] > y_high)
        )
        points[outside] = np.nan
        lines.grid.append(points)
        for index, unit in enumerate(units):
            for sign, prefix in ((1.0, ""), (-1.0, "-")):
                point = center + sign * radius * unit
                if _inside(point, region):
                    lines.numbers.append((*point, prefix + text, index))
    for name, unit in zip(channel.movers, units):
        _add_axis(lines, name, _cut(center, unit, region))
    return lines


def _visible_angles(center, region) -> tuple[float, float]:
    """The directions from ``center`` in which ``region`` lies. A part of a
    large circle needs all its points there to look round."""
    if _inside(center, region):
        return 0.0, 2.0 * math.pi
    middle = math.atan2(sum(region[2:]) / 2 - center[1], sum(region[:2]) / 2 - center[0])
    corners = [math.atan2(y - center[1], x - center[0]) for x in region[:2] for y in region[2:]]
    turns = [(corner - middle + math.pi) % (2.0 * math.pi) - math.pi for corner in corners]
    return middle + min(turns), middle + max(turns)


def _steps(low: float, high: float) -> list[tuple[float, str]]:
    """Round values from ``low`` to ``high`` with their text."""
    span = high - low
    if not math.isfinite(span) or span <= 0.0:
        return []
    size = 10.0 ** math.floor(math.log10(span / LINES))
    step = next(size * factor for factor in (1, 2, 5, 10) if span / (size * factor) <= LINES)
    first, last = math.ceil(low / step - 1e-9), math.floor(high / step + 1e-9)
    return [(number * step, f"{number * step:.6g}") for number in range(first, last + 1)]


def _cut(point, direction, region) -> np.ndarray | None:
    """The part of the line through ``point`` that lies in ``region``, from
    the negative to the positive end."""
    start, end = -math.inf, math.inf
    for value, step, low, high in zip(point, direction, region[::2], region[1::2]):
        if step == 0.0:
            if not low <= value <= high:
                return None
            continue
        ends = sorted(((low - value) / step, (high - value) / step))
        start, end = max(start, ends[0]), min(end, ends[1])
    if not start < end or math.isinf(end - start):
        return None
    return np.array([point + start * direction, point + end * direction])


def _inside(point, region) -> bool:
    return region[0] <= point[0] <= region[1] and region[2] <= point[1] <= region[3]


def _add_line(target: list, line) -> None:
    if line is not None:
        target.append(line)


def _add_axis(lines: MapLines, name: str, line) -> None:
    lines.axes.append((name, np.empty((0, 2)) if line is None else line))
