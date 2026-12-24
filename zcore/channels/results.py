"""Write results and write sources (ADR 006, sections 3 and 4).

Every write returns a ``WriteResult``. Only ``refused`` makes a scan record
NaN for the readouts of that point; a NaN sweep value is ``skipped``, which
means "leave this channel" and is never a refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

# A refusal's reason starts with one of these phrases.
OUTSIDE_SCAN_LIMIT = "outside scan limit"
OUTSIDE_DEVICE_LIMIT = "outside device limit"  # the same phrase as zcore.runner
NON_FINITE = "non-finite value"
REFUSED_BY = "refused by"  # followed by the virtual channel that refused


class WriteSource(str, Enum):
    """Who asked for a write."""

    SCAN = "scan"
    QUEUE = "queue"
    ROUTER = "router"
    PANEL = "panel"
    WINDOW = "window"  # a one-off set in a ZMeter window (Artificial Channel)
    BENCH = "bench"


class WriteStatus(str, Enum):
    WRITTEN = "written"
    SKIPPED = "skipped"  # NaN value: nothing written, not a refusal
    REFUSED = "refused"  # a limit or a virtual channel refused the value
    INCOMPLETE = "incomplete"  # a compound write ran only partly
    ABORTED = "aborted"  # a force stop interrupted the write


@dataclass(frozen=True)
class WriteResult:
    """Outcome of one write of ``value`` to ``channel`` (a full name)."""

    channel: str
    value: Any
    status: WriteStatus
    reason: str = ""
    source: WriteSource = WriteSource.SCAN

    def __post_init__(self):
        object.__setattr__(self, "status", WriteStatus(self.status))
        object.__setattr__(self, "source", WriteSource(self.source))
        if not isinstance(self.reason, str):
            raise TypeError(f"WriteResult reason must be a string, got {self.reason!r}")
        if self.status is WriteStatus.REFUSED and not self.reason:
            raise ValueError("A refused WriteResult needs a reason")

    @property
    def written(self) -> bool:
        return self.status is WriteStatus.WRITTEN

    @property
    def refused(self) -> bool:
        return self.status is WriteStatus.REFUSED

    @property
    def refused_by_virtual(self) -> bool:
        """A virtual channel refused the value itself (the target lies outside
        the Artificial Channel limits), not a limit of a channel."""
        return self.refused and self.reason.startswith(REFUSED_BY)

    @classmethod
    def ok(cls, channel, value, source=WriteSource.SCAN) -> "WriteResult":
        return cls(str(channel), value, WriteStatus.WRITTEN, "", source)

    @classmethod
    def skipped(cls, channel, value, source=WriteSource.SCAN) -> "WriteResult":
        return cls(str(channel), value, WriteStatus.SKIPPED, "value is NaN", source)

    @classmethod
    def refusal(cls, channel, value, reason, source=WriteSource.SCAN) -> "WriteResult":
        return cls(str(channel), value, WriteStatus.REFUSED, reason, source)

    @classmethod
    def incomplete(cls, channel, value, reason="", source=WriteSource.SCAN) -> "WriteResult":
        return cls(str(channel), value, WriteStatus.INCOMPLETE, reason, source)

    @classmethod
    def aborted(cls, channel, value, reason="", source=WriteSource.SCAN) -> "WriteResult":
        return cls(str(channel), value, WriteStatus.ABORTED, reason, source)
