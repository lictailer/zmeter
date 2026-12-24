"""Channel layer (phase 2, ADR 006): channel ids, specs, write results and,
from phase 2 PR 11, the channel service and its providers.

Qt-free and hardware-free, like the rest of ``zcore``.
"""

from .ids import ChannelId, UnknownChannelError
from .results import (
    NON_FINITE,
    OUTSIDE_DEVICE_LIMIT,
    OUTSIDE_SCAN_LIMIT,
    REFUSED_BY,
    WriteResult,
    WriteSource,
    WriteStatus,
)
from .specs import Access, ChannelKind, ChannelSpec, Origin

__all__ = [
    "Access",
    "ChannelId",
    "ChannelKind",
    "ChannelSpec",
    "NON_FINITE",
    "OUTSIDE_DEVICE_LIMIT",
    "OUTSIDE_SCAN_LIMIT",
    "Origin",
    "REFUSED_BY",
    "UnknownChannelError",
    "WriteResult",
    "WriteSource",
    "WriteStatus",
]
