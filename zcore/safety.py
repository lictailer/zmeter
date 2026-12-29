"""The safety gate and the write audit log (ADR 006, section 9).

``SafetyGate`` is the one check before every write to a channel. The channel
service asks it; nothing else decides whether a value may be written. The
checks, in this order:

1. A value that is not finite is refused. (A NaN sweep value means "leave this
   channel" and never reaches the gate.)
2. The device limit (the maximum range its driver declares) applies to every
   source.
3. The scan limit (the scan range the user set) applies to every source except
   a device panel.
4. A missing limit refuses nothing. A missing scan limit is a warning only, for
   good (owner's decision of 2026-12-23); the channel service logs it.

When both limits exist, a value must pass both, so the narrower one applies.
The Runner of a declarative device keeps its own device-limit check behind the
gate; both read the same declaration.

``AuditLog`` appends every refused write and every write that is not part of a
scan to one text file.

Qt-free.
"""

from __future__ import annotations

import datetime
import math
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

import numpy as np

from zcore.channels.results import (
    NON_FINITE,
    OUTSIDE_DEVICE_LIMIT,
    OUTSIDE_SCAN_LIMIT,
    WriteResult,
    WriteSource,
)
from zcore.channels.specs import ChannelSpec

ScanLimits = Mapping[tuple[str, str], tuple[float, float]]

AUDIT_LOG_NAME = "zmeter_writes.log"
OLD_AUDIT_LOG_NAME = "zmeter_writes.old.log"
MAX_AUDIT_LOG_BYTES = 5 * 1024 * 1024
"""A log larger than this is kept as ``OLD_AUDIT_LOG_NAME`` and a new one begun."""


class SafetyGate:
    """``scan_limits()`` returns the scan ranges in force as
    ``{(device, channel): (low, high)}``; it is read at every check."""

    def __init__(self, scan_limits: Callable[[], ScanLimits] = dict):
        self._scan_limits = scan_limits

    def scan_limit(self, spec: ChannelSpec) -> tuple[float, float] | None:
        return self._scan_limits().get((spec.id.device, spec.id.name))

    def limits(self, spec: ChannelSpec, source: WriteSource) -> list[tuple[str, float, float]]:
        """The limits a write from ``source`` must pass, as ``(reason phrase,
        low, high)`` in the order they are checked."""
        limits = []
        if spec.limits is not None:
            low, high = spec.limits
            limits.append(
                (OUTSIDE_DEVICE_LIMIT, -math.inf if low is None else low, math.inf if high is None else high)
            )
        if WriteSource(source) is not WriteSource.PANEL:
            scan_limit = self.scan_limit(spec)
            if scan_limit is not None:
                limits.append((OUTSIDE_SCAN_LIMIT, *scan_limit))
        return limits

    def check(self, spec: ChannelSpec, value, source: WriteSource) -> WriteResult | None:
        """``None`` when ``value`` may be written, else the refused result."""
        full = spec.id.full
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            # An option name or a path. The device checks the type; a value
            # that cannot be compared with a limit does not pass one.
            for phrase, low, high in self.limits(spec, source):
                return WriteResult.refusal(
                    full, value, f"{phrase}: {value!r} is not a number in [{low}, {high}]", source
                )
            return None
        if not math.isfinite(number):
            return WriteResult.refusal(full, value, NON_FINITE, source)
        for phrase, low, high in self.limits(spec, source):
            if not low <= number <= high:
                unit = f" {spec.unit}" if spec.unit else ""
                return WriteResult.refusal(
                    full, value, f"{phrase}: {number} not in [{low}, {high}]{unit}", source
                )
        return None

    def refused(self, spec: ChannelSpec, values, source: WriteSource) -> np.ndarray:
        """``check`` for an array of numbers: True where a value would be
        refused. NaN is not (it leaves the channel alone)."""
        values = np.asarray(values, dtype=float)
        refused = np.isinf(values)
        for _phrase, low, high in self.limits(spec, source):
            refused |= (values < low) | (values > high)
        return refused


class AuditLog:
    """One text file with a line per refused write and per write that is not
    part of a scan: time, source, channel, value, what happened, reason. The
    fields are separated by tabs.

    A file that cannot be written never stops a write: ``on_error(message)``
    is called once, and logging is tried again at the next line.
    """

    def __init__(
        self,
        folder,
        *,
        on_error: Callable[[str], None] | None = None,
        max_bytes: int = MAX_AUDIT_LOG_BYTES,
    ):
        self.path = Path(folder) / AUDIT_LOG_NAME
        self._on_error = on_error
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._failed = False

    def record(self, source: str, channel: str, value, outcome: str, reason: str = "") -> None:
        now = datetime.datetime.now().isoformat(sep=" ", timespec="milliseconds")
        fields = (now, source, channel, repr(value) if isinstance(value, str) else value, outcome, reason)
        line = "\t".join(" ".join(str(field).split()) for field in fields) + "\n"
        failure = None
        with self._lock:
            try:
                self._append(line)
                self._failed = False
            except OSError as exc:
                if not self._failed:
                    failure = f"The write audit log {self.path} cannot be written: {exc}"
                self._failed = True
        if failure is not None and self._on_error is not None:
            self._on_error(failure)

    def _append(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size > self._max_bytes:
            self.path.replace(self.path.with_name(OLD_AUDIT_LOG_NAME))
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(line)
