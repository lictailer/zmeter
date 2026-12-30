"""Virtual channels (ADR 006, section 7; phase 2 PR 14).

A virtual channel is computed from other channels: the artificial channel, and
the compensated channels of Shift Compensation. It has a ``spec``, the full
names of the channels it depends on (``depends_on``), and ``read(ctx)`` and
``write(value, ctx)``. The context reaches only the declared dependencies, and
only through the channel service, so a write to a dependency passes the same
checks as any other write. When such a write is refused, the service reports
the virtual write as refused, with the reason of the dependency.

``VirtualProvider`` publishes the virtual channels of one device name to the
service.

Qt-free.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from .ids import ChannelId
from .providers import HISTORY, missing_channel_error
from .results import WriteResult, WriteSource, WriteStatus
from .specs import ChannelSpec, Origin


class VirtualChannel(Protocol):
    """What a virtual channel provides."""

    @property
    def spec(self) -> ChannelSpec: ...

    @property
    def depends_on(self) -> tuple[str, ...]:
        """Full names of every channel the reads and writes of this channel
        touch. Names, not ``ChannelId``: the device of a configured name may
        not be in the device list."""

    def read(self, ctx: "VirtualContext"): ...

    def write(self, value, ctx: "VirtualContext") -> WriteResult: ...

    # Optional, for a channel that passes its value on to one device channel
    # (the compensated channels): ``writes_to``, its full name, whose History
    # it shares, and ``requested_value(value, ctx)``, the request that gives
    # ``value`` on that channel. A channel that adds something to the value
    # (a compensated target) has ``device_value(value, ctx)``, the value that
    # goes to that channel, and ``write_lock``, held while it is written.


class UndeclaredDependencyError(RuntimeError):
    """A virtual channel used a channel that is not in its ``depends_on``."""


class VirtualContext:
    """What a virtual channel sees during one read or write: its declared
    dependencies through ``service``, who asked (``source``), and whether the
    call is a sweep point of a scan (``scan_point``)."""

    def __init__(
        self,
        service,
        channel: str,
        depends_on,
        *,
        value=None,
        source: WriteSource = WriteSource.SCAN,
        scan_point: bool = False,
    ):
        self._service = service
        self._depends_on = frozenset(depends_on)
        self.channel = channel
        self.value = value
        self.source = source
        self.scan_point = scan_point
        # Results of dependency writes that did not run as asked. Appended
        # from several threads (list.append is atomic).
        self.unfinished: list[WriteResult] = []

    def _declared(self, name: str) -> str:
        if name not in self._depends_on:
            raise UndeclaredDependencyError(
                f"'{self.channel}' uses '{name}', which it does not declare as a dependency."
            )
        return name

    def read(self, name: str):
        return self._service.read(self._declared(name))

    def readback(self, output: str, source: str):
        """The present value of the dependency ``output`` from its readback
        ``source`` (``HISTORY`` or a readout channel, also a dependency)."""
        if source != HISTORY:
            self._declared(source)
        return self._service.readback(self._declared(output), source)

    def output_mark(self, name: str):
        return self._service.output_mark(self._declared(name))

    def write(self, name: str, value) -> WriteResult:
        result = self._service.write_dependency(self._declared(name), value, self.source)
        if not result.written:
            self.unfinished.append(result)
        return result

    def ramp_together(self, targets, *, should_stop=None, on_step=None) -> list[WriteResult] | None:
        """``ChannelService.ramp_together`` over dependencies; None when they
        cannot ramp together."""
        for name in targets:
            self._declared(name)
        results = self._service.ramp_together(
            targets, self.source, should_stop=should_stop, on_step=on_step, dependency=True
        )
        self.unfinished.extend(result for result in results or () if not result.written)
        return results

    # --- the outcome of this write --------------------------------------

    def ok(self) -> WriteResult:
        return WriteResult.ok(self.channel, self.value, self.source)

    def refusal(self, reason: str) -> WriteResult:
        return WriteResult.refusal(self.channel, self.value, reason, self.source)

    def aborted(self, reason: str) -> WriteResult:
        return WriteResult.aborted(self.channel, self.value, reason, self.source)

    def incomplete(self, reason: str) -> WriteResult:
        return WriteResult.incomplete(self.channel, self.value, reason, self.source)

    def settle(self, result: WriteResult) -> WriteResult:
        """The outcome the service reports: a refused dependency write is the
        refusal of this write, unless the channel itself refused or was
        aborted."""
        if result.status in (WriteStatus.REFUSED, WriteStatus.ABORTED):
            return result
        for dependency in self.unfinished:
            if dependency.refused:
                return self.refusal(
                    f"{dependency.reason} (channel '{dependency.channel}', value {dependency.value})"
                )
        return result


@dataclass(frozen=True)
class CoupledGroup:
    """Channels ``names`` of one device that form one point together (an
    artificial channel). ``preview(targets)``, or None, tells which targets the
    group would refuse and where they put its original channels
    (``zcore/channels/skip_count.py``). A scan that writes one of ``settings``,
    or a channel of one of ``devices``, changes that, so ``preview`` says
    nothing about it."""

    names: tuple[str, ...]
    preview: Callable | None = None
    settings: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()


class VirtualProvider:
    """The virtual channels of one device name.

    ``channels()`` returns ``{name: VirtualChannel}``; it is read at every
    call, because a configuration change can rename or replace them.
    ``groups()`` returns the ``CoupledGroup``s among them. ``reset()`` is
    called at scan start and end.
    """

    origin = Origin.VIRTUAL

    def __init__(
        self,
        device: str,
        channels: Callable[[], Mapping[str, VirtualChannel]],
        *,
        groups: Callable[[], list[CoupledGroup]] | None = None,
        reset: Callable[[], None] | None = None,
    ):
        self.device = device
        self._channels = channels
        self._groups = groups or (lambda: [])
        self._reset = reset

    def devices(self) -> tuple[str, ...]:
        """The device name while it has channels (Shift Compensation has none
        without an active mapping)."""
        return (self.device,) if self._channels() else ()

    def channel(self, name: str, full: str | None = None) -> VirtualChannel:
        try:
            return self._channels()[name]
        except KeyError:
            raise missing_channel_error(
                self.device, name, full or f"{self.device}_{name}"
            ) from None

    def reset(self) -> None:
        if self._reset is not None:
            self._reset()

    def coupled_groups(self) -> tuple[frozenset[ChannelId], ...]:
        return tuple(self._ids(group.names) for group in self._groups() if len(group.names) > 1)

    def coupled_previews(self) -> tuple[tuple, ...]:
        """``(channels, preview, settings, devices)`` of each coupled group."""
        return tuple(
            (self._ids(group.names), group.preview, self._ids(group.settings), frozenset(group.devices))
            for group in self._groups()
            if len(group.names) > 1
        )

    def _ids(self, names) -> frozenset[ChannelId]:
        return frozenset(ChannelId(self.device, name) for name in names)

    def spec(self, device: str, name: str, full: str | None = None) -> ChannelSpec:
        return self.channel(name, full).spec

    def specs(self) -> tuple[ChannelSpec, ...]:
        return tuple(channel.spec for channel in self._channels().values())
