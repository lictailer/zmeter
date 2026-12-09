"""Reader of ``scan_range_limits.json``, the scan limits of the workbook start.

Moved out of ``MainWindow`` unchanged so the Excel import (ADR 005) and the
main window parse the file the same way. Part of the workbook-start
transition interface in ADR 003; removed with it in phase 2 call 5.
"""

from __future__ import annotations

SCAN_RANGE_CONFIG_FILENAME = "scan_range_limits.json"


def parse_scan_range_bound(value, default):
    if value is None:
        return float(default)

    if isinstance(value, str):
        text = value.strip().lower()
        if text == "":
            return float(default)
        if text in {"+inf", "inf", "+infinity", "infinity"}:
            return float("inf")
        if text in {"-inf", "-infinity"}:
            return float("-inf")
        return float(text)

    return float(value)


def parse_scan_range_entries(payload):
    """``({(device_name, channel): (low, high)}, warnings)``; open bounds are
    infinite floats. Raises ``ValueError`` for a file of the wrong shape."""
    if isinstance(payload, dict):
        entries = payload.get("limits", [])
    elif isinstance(payload, list):
        entries = payload
    else:
        raise ValueError("scan-range JSON must be a list or a dict with a 'limits' list.")

    if not isinstance(entries, list):
        raise ValueError("'limits' must be a list.")

    parsed_limits = {}
    warnings = []

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            warnings.append(f"entry[{index}] ignored: not an object.")
            continue

        device_name = str(entry.get("device_name", "")).strip()
        channel = str(entry.get("channel", "")).strip()
        if device_name == "" or channel == "":
            warnings.append(
                f"entry[{index}] ignored: device_name/channel is required."
            )
            continue

        try:
            low_limit = parse_scan_range_bound(
                entry.get("low_limit"), default=float("-inf")
            )
            high_limit = parse_scan_range_bound(
                entry.get("high_limit"), default=float("inf")
            )
        except (TypeError, ValueError) as exc:
            warnings.append(f"entry[{index}] ignored: invalid bound value ({exc}).")
            continue

        if low_limit > high_limit:
            warnings.append(
                f"entry[{index}] ignored: low_limit {low_limit} > high_limit {high_limit}."
            )
            continue

        parsed_limits[(device_name, channel)] = (low_limit, high_limit)

    return parsed_limits, warnings
