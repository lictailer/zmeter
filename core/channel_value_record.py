"""Moved to ``zcore.channels.value_record`` (phase 2 PR 11). This re-export is
an ADR 003 transition interface, removed in phase 2 call 5."""

from zcore.channels.value_record import (  # noqa: F401
    ORIGIN_READ,
    ORIGIN_SNAPSHOT,
    ORIGIN_WRITE,
    ChannelValue,
    ChannelValueRecord,
)
