"""Import ``device_config.xlsx`` and ``scan_range_limits.json`` into the JSON
device config (ADR 005, decision 5).

The workbook is read with today's loader and is never changed. Every row
becomes a ``DeviceEntry`` with its name unchanged; rows enabled in the
workbook are the ones selected by default (the Device Manager pre-ticks
them), and the ``enabled`` and ``connect_on_start`` columns are dropped.
``scan_range_limits.json`` is merged into each entry's ``scan_ranges`` by
device name; infinite bounds become ``null``. Entries that match no row are
reported, never dropped silently.

Part of the workbook-start transition interface in ADR 003; removed in
phase 2 call 5. Command line, for a check that touches no instrument::

    python -m core.device_management.excel_import device_config.xlsx out.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from zcore.device_config import (
    DeviceConfig,
    DeviceEntry,
    ScanChannels,
    ScanRange,
    dumps_device_config,
    save_device_config,
)

from .config import load_profile, repository_root_from_module
from .registry import DriverRegistry, build_default_registry
from .scan_range_limits import SCAN_RANGE_CONFIG_FILENAME, parse_scan_range_entries


@dataclass(frozen=True)
class ImportedDevice:
    """One workbook row as a device config entry."""

    entry: DeviceEntry
    enabled_in_workbook: bool


@dataclass(frozen=True)
class UnmatchedScanRange:
    """A ``scan_range_limits.json`` entry whose device name has no row."""

    device_name: str
    channel: str
    low: float
    high: float


@dataclass(frozen=True)
class ExcelImport:
    devices: tuple[ImportedDevice, ...]
    unmatched_scan_ranges: tuple[UnmatchedScanRange, ...]
    warnings: tuple[str, ...]

    def config(self, selected: set[str] | None = None) -> DeviceConfig:
        """The device config of the selected rows, in workbook order. By
        default the rows enabled in the workbook."""
        if selected is None:
            selected = {device.entry.name for device in self.devices if device.enabled_in_workbook}
        unknown = selected - {device.entry.name for device in self.devices}
        if unknown:
            raise KeyError(f"not in the workbook: {', '.join(sorted(unknown))}")
        return DeviceConfig(devices=tuple(d.entry for d in self.devices if d.entry.name in selected))


def _json_bound(value: float) -> float | None:
    return None if math.isinf(value) else value


def import_workbook(
    workbook_path: str | Path,
    scan_ranges_path: str | Path | None = None,
    *,
    registry: DriverRegistry | None = None,
) -> ExcelImport:
    """Read the workbook and the scan-range file; write nothing.

    ``scan_ranges_path`` defaults to ``scan_range_limits.json`` next to the
    workbook; a missing file adds a warning. Raises ``ProfileValidationError``
    for a workbook today's loader refuses.
    """
    registry = registry or build_default_registry()
    workbook_path = Path(workbook_path)
    profile = load_profile(workbook_path, driver_specs=registry.config_specs,
                           repository_root=repository_root_from_module())
    warnings: list[str] = []

    limits: dict[tuple[str, str], tuple[float, float]] = {}
    ranges_path = Path(scan_ranges_path) if scan_ranges_path else profile.source_path.parent / SCAN_RANGE_CONFIG_FILENAME
    try:
        payload = json.loads(ranges_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        warnings.append(f"{ranges_path} not found; no scan ranges imported")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        warnings.append(f"{ranges_path} could not be read ({exc}); no scan ranges imported")
    else:
        try:
            limits, entry_warnings = parse_scan_range_entries(payload)
        except ValueError as exc:
            warnings.append(f"{ranges_path}: {exc}; no scan ranges imported")
        else:
            warnings.extend(f"{ranges_path}: {warning}" for warning in entry_warnings)

    names = {device.id for device in profile.devices}
    ranges_by_device: dict[str, dict[str, ScanRange]] = {}
    unmatched = []
    for (device_name, channel), (low, high) in limits.items():
        if device_name in names:
            ranges_by_device.setdefault(device_name, {})[channel] = ScanRange(_json_bound(low), _json_bound(high))
        else:
            unmatched.append(UnmatchedScanRange(device_name, channel, low, high))

    devices = []
    for device in profile.devices:
        filters = device.scan_channels
        scan_channels = None
        if filters.setters is not None or filters.getters is not None:
            scan_channels = ScanChannels(control=filters.setters, readout=filters.getters)
        entry = DeviceEntry(
            name=device.id,
            driver=device.driver,
            address=device.connection.get("address", ""),
            scan_ranges=ranges_by_device.get(device.id, {}),
            scan_channels=scan_channels,
        )
        devices.append(ImportedDevice(entry, device.enabled))
    return ExcelImport(tuple(devices), tuple(unmatched), tuple(warnings))


def _summary(result: ExcelImport, config: DeviceConfig) -> str:
    chosen = set(config.names)
    lines = [f"{len(config.devices)} of {len(result.devices)} workbook rows imported:"]
    for device in result.devices:
        mark = "x" if device.entry.name in chosen else " "
        ranges = len(device.entry.scan_ranges)
        lines.append(
            f"  [{mark}] {device.entry.name} ({device.entry.driver}, address {device.entry.address!r}"
            f"{', enabled in workbook' if device.enabled_in_workbook else ''}"
            f"{f', {ranges} scan range(s)' if ranges else ''})"
        )
    for item in result.unmatched_scan_ranges:
        lines.append(
            f"Scan range for '{item.device_name}' / '{item.channel}' [{item.low}, {item.high}] matches no "
            "workbook row; not imported. Add it by hand to the right device."
        )
    lines.extend(f"Warning: {warning}" for warning in result.warnings)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert device_config.xlsx (+ scan_range_limits.json) to a JSON device config. "
        "Reads two files and touches no instrument.")
    parser.add_argument("workbook", help="device_config.xlsx to read")
    parser.add_argument("output", nargs="?", help="JSON file to write; omitted: print it")
    parser.add_argument("--scan-ranges", help="scan_range_limits.json (default: next to the workbook)")
    parser.add_argument("--all", action="store_true", help="import every row, not only enabled ones")
    parser.add_argument("--force", action="store_true", help="overwrite an existing output file")
    args = parser.parse_args(argv)

    result = import_workbook(args.workbook, args.scan_ranges)
    config = result.config({d.entry.name for d in result.devices} if args.all else None)
    print(_summary(result, config), file=sys.stderr)
    if args.output is None:
        sys.stdout.write(dumps_device_config(config))
        return 0
    output = Path(args.output)
    if output.exists() and not args.force:
        print(f"{output} exists; use --force to overwrite it", file=sys.stderr)
        return 1
    save_device_config(config, output)
    print(f"Wrote {output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
