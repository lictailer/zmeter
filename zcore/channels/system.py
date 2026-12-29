"""The system device (ADR 006, section 6; phase 2 PR 13).

Built-in channels that belong to no instrument: ``wait`` (sleep for the
written number of seconds), ``count`` (a short pause; a counter axis for
scans) and ``slack_notification`` (a Slack ping to the operator). Its device
name stays ``default``, so ``default_wait`` in saved scans and queue files
keeps working.

The Slack sender is injected (``core.slack_notify`` owns the Slack client and
its settings); the clock is injected so tests need not sleep. Qt-free.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from .ids import ChannelId
from .providers import missing_channel_error
from .results import WriteSource
from .specs import Access, ChannelSpec, Origin

SYSTEM_DEVICE = "default"
COUNT_PAUSE_S = 0.01


class SystemDevice:
    """The ``default`` device as a channel provider. Write-only: it has no
    readouts."""

    device = SYSTEM_DEVICE
    origin = Origin.VIRTUAL
    CHANNELS = ("wait", "count", "slack_notification")

    def __init__(
        self,
        slack_sender: Callable[[object], None],
        *,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._slack_sender = slack_sender
        self._sleep = sleep

    def devices(self) -> tuple[str, ...]:
        return (self.device,)

    def setters(self) -> dict[str, Callable[[object], None]]:
        """``{channel: callable(value)}`` for the main window's catalog maps,
        which list and reflect channels by these callables."""
        return {name: self._writer(name) for name in self.CHANNELS}

    def _writer(self, name):
        def write(value):
            self.write(self.device, name, value, f"{self.device}_{name}")

        write.__name__ = f"set_{name}"
        return write

    def write(self, device: str, name: str, value, full: str, source: WriteSource = WriteSource.SCAN) -> None:
        if name == "wait":
            self._sleep(float(value))
        elif name == "count":
            self._sleep(COUNT_PAUSE_S)
        elif name == "slack_notification":
            self._slack_sender(value)
        else:
            raise missing_channel_error(device, name, full)

    def read(self, device: str, name: str, full: str):
        raise missing_channel_error(device, name, full)

    def spec(self, device: str, name: str, full: str | None = None) -> ChannelSpec:
        if name not in self.CHANNELS:
            raise missing_channel_error(device, name, full or f"{device}_{name}")
        return ChannelSpec(ChannelId(self.device, name), access=Access.WRITE, origin=self.origin)

    def specs(self) -> tuple[ChannelSpec, ...]:
        return tuple(self.spec(self.device, name) for name in self.CHANNELS)
