"""Counts, before a scan starts, how many of its sweep points a limit will
refuse (experience update plan, item 2.2).

A refused point is measured as NaN, so the operator is asked before the start.
Nothing is read from or written to a device here. The count covers the scan
and device limits of every swept channel and, for the artificial channel, the
limits of its two original channels. It leaves out the points of
``compensated_target_*`` channels, because their correction depends on values
that only exist during the scan, and of an artificial channel whose center the
scan moves, itself or with an autoposition run; the report at the end of the
scan has them.

A channel of an artificial channel that is not swept counts with its present
value. The count looks at the targets, not at the ramps
between them: after a target that a scan range refused, the ramp to the next
one can start outside the range, and that point is refused as well.

Qt-free.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import prod

import numpy as np

from .ids import ChannelId
from .results import WriteSource
from .shift_compensation.logic import SOURCE_GROUP
from .specs import Origin


@dataclass(frozen=True)
class SkippedPoints:
    """``skipped`` of the ``total`` points that write ``channel`` are refused."""

    channel: str
    skipped: int
    total: int
    reason: str

    def text(self) -> str:
        return f"{self.channel}: {self.skipped} of {self.total} points, {self.reason}"


def count_skipped_points(service, levels: Sequence[tuple[Sequence[str], np.ndarray]]) -> list[SkippedPoints]:
    """``levels`` is ``[(setter channels, target array), ...]`` from level 0
    (the innermost) up; a target array has one row per setter and one column
    per point, NaN meaning "leave this channel". Returns the channels with at
    least one refused point."""
    rows = [_rows(service, setters, targets) for setters, targets in levels]
    sizes = [np.asarray(targets).shape[1] for _setters, targets in levels]
    found = []
    coupled = set()
    swept = {channel for level in rows for channel in level}
    for group, preview, settings, devices in service.coupled_previews():
        coupled |= group
        moved = settings & swept or devices & {channel.device for channel in swept}
        if preview is not None and not moved:
            found.append(_count_group(service, group, preview, rows, sizes))
    for index, level in enumerate(rows):
        runs = prod(sizes[index + 1 :])
        for channel, values in level.items():
            if channel not in coupled:
                found.append(_count_channel(service, channel, values, runs))
    return [count for count in found if count is not None and count.skipped]


def _rows(service, setters, targets) -> dict[ChannelId, np.ndarray]:
    """The value of each channel at each point of one level. As in the scan,
    the first setter with a value wins when a channel is listed twice."""
    rows: dict[ChannelId, np.ndarray] = {}
    for name, values in zip(setters, np.asarray(targets, dtype=float)):
        try:
            channel = service.channel_id(name)
        except KeyError:  # "none", or a name the scan itself reports
            continue
        if channel in rows:
            values = np.where(np.isnan(rows[channel]), values, rows[channel])
        rows[channel] = values
    return rows


def _count_channel(service, channel, values, runs) -> SkippedPoints | None:
    try:
        spec = service.spec(channel)
        if channel.device == SOURCE_GROUP:
            # compensated_source_<name> writes its value to <name> unchanged.
            spec = service.spec(channel.name)
    except KeyError:
        return None
    if spec.origin is Origin.VIRTUAL:
        return None
    refused = service.gate.refused(spec, values, WriteSource.SCAN)
    return SkippedPoints(
        channel.full,
        int(refused.sum()) * runs,
        int(np.count_nonzero(~np.isnan(values))) * runs,
        _limits_text(service, spec, values),
    )


def _limits_text(service, spec, values) -> str:
    """The limits that refuse some of ``values``."""
    return " and ".join(
        f"{phrase} [{low:g}, {high:g}]"
        for phrase, low, high in service.gate.limits(spec, WriteSource.SCAN)
        if np.any((values < low) | (values > high))
    ) or "not a finite number"


def _count_group(service, group, preview, rows, sizes) -> SkippedPoints | None:
    """The channels of one artificial channel are one target. It is complete
    at the innermost level that writes one of them; a channel counts with its
    innermost sweep, and one that is not swept with its present value."""
    level_of: dict[ChannelId, int] = {}
    for index, level in enumerate(rows):
        for channel in group & level.keys():
            level_of.setdefault(channel, index)
    if not level_of:
        return None
    used = sorted(set(level_of.values()), reverse=True)  # outermost first
    inner = used[-1]
    targets = {}
    for channel, index in level_of.items():
        shape = [1] * len(used)
        shape[used.index(index)] = sizes[index]
        targets[channel.name] = _hold(rows[index][channel]).reshape(shape)
    refused, originals = preview(targets)
    for name, values in originals.items():
        try:
            spec = service.spec(name)
        except KeyError:
            continue
        refused = refused | service.gate.refused(spec, values, WriteSource.SCAN)
    written = np.zeros(sizes[inner], dtype=bool)
    for channel in group & rows[inner].keys():
        written |= ~np.isnan(rows[inner][channel])
    outer_points = prod(sizes[index] for index in used[:-1])
    refused = np.broadcast_to(refused, [sizes[index] for index in used]) & written
    runs = prod(sizes[inner + 1 :]) // outer_points
    names = sorted(channel.full for channel in group if any(channel in level for level in rows))
    return SkippedPoints(
        " and ".join(names),
        int(refused.sum()) * runs,
        int(np.count_nonzero(written)) * outer_points * runs,
        "outside the limits of " + " and ".join(originals),
    )


def _hold(values: np.ndarray) -> np.ndarray:
    """``values`` with every NaN replaced by the value before it."""
    indexes = np.where(np.isnan(values), 0, np.arange(len(values)))
    return values[np.maximum.accumulate(indexes)]
