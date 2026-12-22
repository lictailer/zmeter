"""Channel service (ADR 006, section 5).

The one place where channels are read and written. Phase 2 PR 11 moves the
body of ``MainWindow.write_info`` and ``read_info`` here unchanged: the NaN
skip, the device lookup by the first-match rule, the scan-range check, the
scan-range refusal flag (consumed by the scan engine after the writes of each
point; ADR 006 section 8) and the value record. The main window's methods of
the same names forward to it.

Qt-free; callbacks are plain callables.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Mapping

from .ids import ChannelId
from .providers import LegacyProvider
from .results import OUTSIDE_SCAN_LIMIT, WriteResult, WriteSource
from .value_record import ChannelValueRecord

ScanLimits = Mapping[tuple[str, str], tuple[float, float]]


def is_nan(value) -> bool:
    """True for a NaN number (a NaN sweep value means "leave this channel");
    False for anything that is not a number."""
    try:
        return math.isnan(value)
    except (TypeError, ValueError):
        return False


class ChannelService:
    """Reads and writes channels through a provider.

    ``scan_limits()`` returns the active scan ranges as
    ``{(device, channel): (low, high)}``; it is read at every write.
    ``on_scan_limit_refusal(message)`` is called with the log line of every
    write that a scan range refuses.
    """

    def __init__(
        self,
        provider: LegacyProvider,
        *,
        scan_limits: Callable[[], ScanLimits] = dict,
        record: ChannelValueRecord | None = None,
        on_scan_limit_refusal: Callable[[str], None] | None = None,
    ):
        self._provider = provider
        self._scan_limits = scan_limits
        self.record = ChannelValueRecord() if record is None else record
        self._on_scan_limit_refusal = on_scan_limit_refusal
        self._lock = threading.Lock()
        self._scan_limit_refused = False

    # --- single channel ------------------------------------------------

    def write(self, channel: ChannelId | str, value, source: WriteSource = WriteSource.SCAN) -> WriteResult:
        """Write ``value``. Returns the ``WriteResult``; raises ``KeyError``
        for an unknown channel and whatever the device raises."""
        source = WriteSource(source)
        full = _full(channel)
        if is_nan(value):
            return WriteResult.skipped(full, value, source)
        if isinstance(channel, ChannelId):
            device, name = channel.device, channel.name
        else:
            device = self._provider.write_device(full)
            if device is None:
                raise KeyError(f"No equipment found that matches channel '{full}'.")
            name = full[len(device) + 1 :]
        limits = self._scan_limits().get((device, name))
        if limits is not None:
            low, high = limits
            number = float(value)
            if number < low or number > high:
                message = f"[ScanRange] Denied write '{full}'={number} outside [{low}, {high}]."
                if self._on_scan_limit_refusal is not None:
                    self._on_scan_limit_refusal(message)
                self.mark_scan_limit_refusal()
                return WriteResult.refusal(
                    full, value, f"{OUTSIDE_SCAN_LIMIT}: {number} not in [{low}, {high}]", source
                )
        if not self._provider.write(device, name, value, full):
            return WriteResult.incomplete(full, value, "the write ran only partly", source)
        self.record.record_write(full, value)
        return WriteResult.ok(full, value, source)

    def read(self, channel: ChannelId | str):
        """Read one channel. The name ``none`` reads NaN (an empty readout)."""
        full = _full(channel)
        if full == "none":
            return math.nan
        if isinstance(channel, ChannelId):
            device, name = channel.device, channel.name
        else:
            device = self._provider.read_device(full)
            if device is None:
                raise KeyError(f"No equipment found that matches channel '{full}'.")
            name = full[len(device) + 1 :]
        value = self._provider.read(device, name, full)
        self.record.record_read(full, value)
        return value

    # --- several channels ------------------------------------------------

    def write_many(
        self, values: Mapping[ChannelId | str, object], source: WriteSource = WriteSource.SCAN
    ) -> dict[str, WriteResult]:
        """Write each value in order; returns ``{full name: WriteResult}``."""
        return {_full(channel): self.write(channel, value, source) for channel, value in values.items()}

    def read_many(self, channels: Iterable[ChannelId | str]) -> dict[str, object]:
        """Read each channel in order; returns ``{full name: value}``."""
        return {_full(channel): self.read(channel) for channel in channels}

    # --- the scan-range refusal flag (ADR 006 section 8) ----------------

    def mark_scan_limit_refusal(self) -> None:
        with self._lock:
            self._scan_limit_refused = True

    def consume_scan_limit_refusal(self) -> bool:
        """True when a write was refused by a scan range since the last
        call (or the last reset); clears the flag."""
        with self._lock:
            refused, self._scan_limit_refused = self._scan_limit_refused, False
            return refused

    def reset_scan_limit_refusal(self) -> None:
        with self._lock:
            self._scan_limit_refused = False

    # --- catalog ---------------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        return self._provider.devices()


def _full(channel: ChannelId | str) -> str:
    return channel.full if isinstance(channel, ChannelId) else str(channel)
