"""Counts, before a scan starts, how many of its sweep points a limit will
refuse (experience update plan, item 2.2).

A refused point is measured as NaN, so the operator is asked before the start.
Nothing is read from or written to a device here. The count covers the scan
and device limits of every swept channel and, for the artificial channel, the
limits of its two original channels. It leaves out the points of
``compensated_target_*`` channels, because their correction depends on values
that only exist during the scan; the report at the end of the scan has them.

Where only one channel of the artificial pair is swept, the other one counts
with its present value. The count looks at the targets, not at the ramps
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
    for group, preview in service.coupled_previews():
        coupled |= group
        found.append(_count_pair(service, group, preview, rows, sizes))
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


def _count_pair(service, group, preview, rows, sizes) -> SkippedPoints | None:
    """The artificial pair is one target. It is complete at the innermost
    level that writes one of its channels."""
    first, second = sorted(group, key=lambda channel: channel.full)
    used = [index for index, level in enumerate(rows) if first in level or second in level]
    if not used:
        return None
    inner = used[0]
    outer = next(
        (index for index in used[1:] if (set(rows[index]) & group) - set(rows[inner])), None
    )
    targets = {}
    for channel in (first, second):
        if channel in rows[inner]:
            targets[channel.name] = _hold(rows[inner][channel])[np.newaxis, :]
        elif outer is not None:
            targets[channel.name] = _hold(rows[outer][channel])[:, np.newaxis]
    refused, originals = preview(targets)
    for name, values in originals.items():
        try:
            spec = service.spec(name)
        except KeyError:
            continue
        refused = refused | service.gate.refused(spec, values, WriteSource.SCAN)
    written = np.zeros(sizes[inner], dtype=bool)
    for channel in (first, second):
        if channel in rows[inner]:
            written |= ~np.isnan(rows[inner][channel])
    outer_points = 1 if outer is None else sizes[outer]
    refused = np.broadcast_to(refused, (outer_points, sizes[inner])) & written
    runs = prod(sizes[inner + 1 :]) // outer_points
    names = [channel.full for channel in (first, second) if any(channel in level for level in rows)]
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
