"""Scan settings of one device: which channels scans use, and scan ranges.

Qt-free and hardware-free (phase 2 PR 7, ADR 005). The scan settings popup
of the Device Manager and of the main window's Scan Range window edit these
values on a ``DeviceEntry``:

* ``scan_channels``: the channels ticked "Use in scans". ``None`` for a kind
  means every channel of that kind is used, so a file stays short and a
  channel added to a driver later is used too. The ticks are fixed after
  Enter ZMeter (the main window's channel lists are built once).
* ``scan_ranges``: the scan range of a control channel, ``[low, high]`` with
  ``null`` for an open bound. An empty scan range (or an open bound) means
  the default range, which is the driver's maximum range. Scan ranges may be
  changed in the main window too, but not while a scan or the queue runs.

The maximum range is declared by the driver: a declarative device's
``Parameter(limits=...)`` (``unlimited("reason")`` declares that there is
none). Old-style drivers declare nothing ("not declared"), so their default
range is open.

``devices/channel_defaults.json`` lists, per driver, the channels ticked when
a device is added. A driver that is not listed starts with every channel
ticked. The file is shipped with ZMeter and read-only for it.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .device_config import DeviceConfigFileError, DeviceEntry, DriverInfo, ScanChannels, ScanRange, _Drivers

CHANNEL_DEFAULTS_PATH = Path("devices") / "channel_defaults.json"

NOT_DECLARED = "not declared"


# --- what a device offers -------------------------------------------------


@dataclass(frozen=True)
class ControlChannel:
    """A control (writable) channel as the scan settings popup shows it.

    ``max_range`` is the driver's maximum range ``(low, high)``; ``None`` when
    the driver declares none (old-style drivers) or declares it unlimited.
    ``note`` says which: ``"not declared"`` or the unlimited reason.
    """

    name: str
    unit: str = ""
    max_range: tuple[float, float] | None = None
    note: str = NOT_DECLARED

    def max_range_text(self) -> str:
        if self.max_range is None:
            return self.note or NOT_DECLARED
        low, high = self.max_range
        return f"{low:g} to {high:g}"


@dataclass(frozen=True)
class ReadoutChannel:
    name: str
    unit: str = ""


@dataclass(frozen=True)
class DeviceChannels:
    """The control and readout channels a built device offers to scans."""

    controls: tuple[ControlChannel, ...] = ()
    readouts: tuple[ReadoutChannel, ...] = ()
    problem: str = ""  # set when the channels could not be read

    def control(self, name: str) -> ControlChannel | None:
        for channel in self.controls:
            if channel.name == name:
                return channel
        return None

    @property
    def control_names(self) -> tuple[str, ...]:
        return tuple(channel.name for channel in self.controls)

    @property
    def readout_names(self) -> tuple[str, ...]:
        return tuple(channel.name for channel in self.readouts)


# --- ticks -----------------------------------------------------------------


def plain_channel_name(name: str) -> str:
    """``set_AO0`` and ``get_AO0`` name the channel ``AO0``, as the main
    window's channel filter reads them (workbook scan set/get columns may
    carry the prefix)."""
    name = name.strip()
    return name[4:] if name.startswith(("set_", "get_")) else name


def ticked(channels: ScanChannels | None, kind: str, offered: Iterable[str]) -> tuple[str, ...]:
    """The names of ``offered`` that are ticked for ``kind``, in offered order.
    A stored name may carry a ``set_``/``get_`` prefix."""
    offered = tuple(offered)
    chosen = None if channels is None else getattr(channels, kind)
    if chosen is None:
        return offered
    chosen = {plain_channel_name(name) for name in chosen}
    return tuple(name for name in offered if name in chosen)


def scan_channels_from_ticks(
    channels: DeviceChannels,
    control: Iterable[str],
    readout: Iterable[str],
    *,
    previous: ScanChannels | None = None,
) -> ScanChannels | None:
    """The ``scan_channels`` value for the ticked names.

    A kind with every offered channel ticked is left out (``None``: use all).
    Unknown keys of ``previous`` are kept. Returns ``None`` when both kinds
    use every channel and nothing else needs keeping.
    """
    control = tuple(control)
    readout = tuple(readout)
    control_value = None if set(channels.control_names) <= set(control) else control
    readout_value = None if set(channels.readout_names) <= set(readout) else readout
    extra = previous.extra if previous is not None else {}
    if control_value is None and readout_value is None and not extra:
        return None
    return ScanChannels(control=control_value, readout=readout_value, extra=extra)


# --- scan ranges -----------------------------------------------------------


def _number(text: Any) -> float | None:
    """``None`` for an empty bound; raises ``ValueError`` for other text."""
    if text is None:
        return None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        value = float(text)
    else:
        stripped = str(text).strip()
        if not stripped:
            return None
        value = float(stripped)
    if not math.isfinite(value):
        raise ValueError("bounds must be finite numbers (leave a bound empty for the default)")
    return value


def scan_range_from_text(low: Any, high: Any, channel: ControlChannel | None = None) -> ScanRange | None:
    """Read one row of the popup. ``None`` when both bounds are empty (the
    default range). Raises ``ValueError`` with an operator message for a
    bound that is not a number, ``low > high`` or a bound outside the
    driver's maximum range."""
    try:
        low_value = _number(low)
    except ValueError:
        raise ValueError(f"low bound {str(low).strip()!r} is not a number") from None
    try:
        high_value = _number(high)
    except ValueError:
        raise ValueError(f"high bound {str(high).strip()!r} is not a number") from None
    if low_value is None and high_value is None:
        return None
    scan_range = ScanRange(low_value, high_value)  # raises for low > high
    if channel is not None and channel.max_range is not None:
        max_low, max_high = channel.max_range
        for value in (low_value, high_value):
            if value is not None and not (max_low <= value <= max_high):
                raise ValueError(
                    f"{value:g} is outside the maximum range {max_low:g} to {max_high:g}"
                )
    return scan_range


def effective_scan_range(scan_range: ScanRange | None, channel: ControlChannel | None) -> tuple[float, float] | None:
    """The bounds scans use for one control channel: the scan range, with an
    empty side taken from the driver's maximum range. ``None`` when neither
    gives a bound. Open sides are infinite."""
    max_low, max_high = (None, None) if channel is None or channel.max_range is None else channel.max_range
    low = scan_range.low if scan_range is not None and scan_range.low is not None else max_low
    high = scan_range.high if scan_range is not None and scan_range.high is not None else max_high
    if low is None and high is None:
        return None
    return (
        float("-inf") if low is None else float(low),
        float("inf") if high is None else float(high),
    )


def scan_limits(entry: DeviceEntry, channels: DeviceChannels) -> dict[tuple[str, str], tuple[float, float]]:
    """``{(device, control channel): (low, high)}`` for one device, as the
    main window's write check uses them. Channels with neither a scan range
    nor a declared maximum range are left out. Scan ranges of channels the
    driver does not offer are left out too."""
    limits = {}
    for channel in channels.controls:
        bounds = effective_scan_range(entry.scan_ranges.get(channel.name), channel)
        if bounds is not None:
            limits[(entry.name, channel.name)] = bounds
    return limits


def wider_than_device(entry: DeviceEntry, channels: DeviceChannels) -> list[str]:
    """One line for each stored scan range that reaches beyond the driver's
    maximum range (a hand-edited file, or a driver whose range changed). Both
    limits are checked at every write, so the narrower one applies."""
    lines = []
    for channel in channels.controls:
        scan_range = entry.scan_ranges.get(channel.name)
        if scan_range is None or channel.max_range is None:
            continue
        low, high = channel.max_range
        if any(
            value is not None and not low <= value <= high
            for value in (scan_range.low, scan_range.high)
        ):
            lines.append(
                f"The scan range of {entry.name}_{channel.name} reaches beyond the "
                f"device's range {low:g} to {high:g}; the narrower limit applies."
            )
    return lines


# --- channel defaults file ---------------------------------------------------


def parse_channel_defaults(
    payload: Any, drivers: Iterable[DriverInfo]
) -> tuple[dict[str, ScanChannels], tuple[str, ...]]:
    """``(scan_channels by canonical driver id, warnings)``. A bad driver
    entry is skipped with a warning; only a file of the wrong shape fails."""
    if not isinstance(payload, Mapping) or payload.get("schema_version") != 1:
        raise DeviceConfigFileError("channel defaults must be an object with schema_version 1")
    lists = payload.get("drivers")
    if not isinstance(lists, Mapping):
        raise DeviceConfigFileError("channel defaults need a 'drivers' object")
    known = _Drivers(drivers)
    result: dict[str, ScanChannels] = {}
    warnings: list[str] = []
    for driver, value in lists.items():
        info = known.lookup(driver) if isinstance(driver, str) else None
        if info is None:
            warnings.append(f"channel defaults: driver {driver!r} is not registered; skipped")
            continue
        if not isinstance(value, Mapping) or not set(value) <= {"control", "readout"}:
            warnings.append(f"channel defaults: {driver!r} must be an object with 'control' and/or 'readout' lists; skipped")
            continue
        try:
            result[info.driver_id] = ScanChannels(control=value.get("control"), readout=value.get("readout"))
        except ValueError as exc:
            warnings.append(f"channel defaults: {driver!r}: {exc}; skipped")
    return result, tuple(warnings)


def load_channel_defaults(
    path: str | os.PathLike, drivers: Iterable[DriverInfo]
) -> tuple[dict[str, ScanChannels], tuple[str, ...]]:
    """Read ``devices/channel_defaults.json`` (or another file). Never writes."""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeviceConfigFileError(f"{path} is not valid JSON: {exc}") from None
    try:
        return parse_channel_defaults(payload, drivers)
    except DeviceConfigFileError as exc:
        raise DeviceConfigFileError(f"{path}: {exc}") from None
