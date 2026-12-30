"""Channel providers (ADR 006, section 6).

A provider is how the channel service reaches the channels of a set of
devices. ``LegacyProvider`` wraps today's reflected setter and getter
callables of the channel catalog. The service does the checks (NaN, safety
gate) and keeps the value record; a provider only finds and calls the device.

``RunnerProvider`` (phase 2 PR 13) submits the reads and writes of declarative
devices to their Runner with the real write source, as the bridge facade does
for the old catalog. The system device (``default``) is in ``system.py``, the
provider of virtual channels in ``virtual.py``.

A provider's ``write`` returns when the write ran; it raises for an unknown
channel and for a device error.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from zcore.results import DeviceOperationError, Status
from zcore.runner import Operation, Priority, Source

from .ids import ChannelId
from .results import WriteSource
from .specs import Access, ChannelKind, ChannelSpec, Origin

# The readback choice "History": the last value ZMeter set on the channel
# itself (``ChannelService.history``). It is not a channel, so it never shows
# in a scan's readout list.
HISTORY = "History"


class HistoryUnknownError(RuntimeError):
    """A channel has no History, or its value is not known."""


CallableMaps = Mapping[str, Mapping[str, Callable[..., Any]]]


def _access(writable: bool, readable: bool) -> Access:
    if writable:
        return Access.READ_WRITE if readable else Access.WRITE
    return Access.READ


class LegacyProvider:
    """Today's reflected callables: ``{device: {channel: callable}}`` maps for
    the setters and the getters.

    The maps are read through ``setters()`` and ``getters()`` at every call,
    because the session replaces its channel catalog as a whole
    (``session_channels.py``).
    """

    origin = Origin.LEGACY

    def __init__(
        self,
        setters: Callable[[], CallableMaps],
        getters: Callable[[], CallableMaps],
    ):
        self._setters = setters
        self._getters = getters

    # --- device names --------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        """Every device name with a setter or a getter, setters' order first."""
        names = dict.fromkeys(self._setters())
        names.update(dict.fromkeys(self._getters()))
        return tuple(names)

    # --- calls -----------------------------------------------------------

    def write(self, device: str, name: str, value, full: str, source: WriteSource = WriteSource.SCAN) -> None:
        """Call the setter; its return value carries no meaning. ``full`` is
        the name the caller used, for the error text. Reflected callables take
        no source."""
        _callable(self._setters(), device, name, full)(value)

    def read(self, device: str, name: str, full: str):
        return _callable(self._getters(), device, name, full)()

    def spec(self, device: str, name: str, full: str | None = None) -> ChannelSpec:
        """A legacy spec: access from the maps, no unit, no limits."""
        writable = name in self._setters().get(device, {})
        readable = name in self._getters().get(device, {})
        if not (writable or readable):
            raise missing_channel_error(device, name, full or f"{device}_{name}")
        return ChannelSpec(
            ChannelId(device, name), access=_access(writable, readable), origin=Origin.LEGACY
        )

    def specs(self) -> tuple[ChannelSpec, ...]:
        """One spec per channel."""
        setters, getters = self._setters(), self._getters()
        return tuple(
            self.spec(device, name)
            for device in self.devices()
            for name in dict.fromkeys([*setters.get(device, {}), *getters.get(device, {})])
        )


RUNNER_SOURCES = {
    WriteSource.SCAN: Source.SCAN,
    WriteSource.QUEUE: Source.QUEUE,
    WriteSource.ROUTER: Source.ROUTER,
    WriteSource.PANEL: Source.PANEL,
    # A one-off set in a ZMeter window acts like a queue manual set.
    WriteSource.WINDOW: Source.QUEUE,
}


class RunnerProvider:
    """Declarative devices through their Runner (ADR 006, section 6).

    ``runners()`` returns ``{device: runner}`` for the declarative devices of
    the session; it is read at every call, as the catalog maps are.
    ``setters()`` and ``getters()`` are the maps of the channel catalog: a
    name the catalog does not list as a scan control (or readout) is refused
    with the old "Variable ... not found" error, so panel-only parameters stay
    out of scans, as with the facade.

    ``guard(device, call)`` runs ``call()`` under the device manager's call
    guard (admission, catalog generation, in-flight accounting), as the
    manager-bound catalog callables of the facade did; the default runs it
    directly. Every call is submitted at scan priority and waits for the
    Runner's answer (the Runner answers by the operation's deadline), as the
    facade does. A
    result other than ok raises ``DeviceOperationError``; a write that a scan
    Stop halted (cancelled while the Runner is halted) is not an error, as in
    the facade. The channel service turns a device-limit rejection into a
    refused ``WriteResult``.
    """

    origin = Origin.PHYSICAL

    def __init__(
        self,
        runners: Callable[[], Mapping[str, Any]],
        setters: Callable[[], CallableMaps],
        getters: Callable[[], CallableMaps],
        *,
        guard: Callable[[str, Callable[[], Any]], Any] | None = None,
    ):
        self._runners = runners
        self._setters = setters
        self._getters = getters
        self._guard = guard if guard is not None else (lambda _device, call: call())

    def devices(self) -> tuple[str, ...]:
        return tuple(self._runners())

    def _runner(self, maps, device, name, full):
        _callable(maps, device, name, full)
        return self._runners()[device]

    def write(self, device: str, name: str, value, full: str, source: WriteSource = WriteSource.SCAN) -> None:
        runner = self._runner(self._setters(), device, name, full)
        try:
            runner_source = RUNNER_SOURCES[WriteSource(source)]
        except KeyError:
            raise ValueError(f"No Runner source for write source {source!r}") from None
        operation = Operation.set(name, value, source=runner_source)
        result = self._guard(device, lambda: runner.submit(operation, Priority.SCAN).result())
        if result.status is Status.CANCELLED and runner.halted:
            # A scan Stop halted this write (a ramp stops where it is), as an
            # old device's force stop ends its ramp early: not an error.
            return
        if not result.is_ok:
            raise DeviceOperationError(runner.name, operation.describe(), result)

    def read(self, device: str, name: str, full: str):
        runner = self._runner(self._getters(), device, name, full)
        operation = Operation.get(name, source=Source.SCAN)
        result = self._guard(device, lambda: runner.submit(operation, Priority.SCAN).result())
        if not result.is_ok:
            raise DeviceOperationError(runner.name, operation.describe(), result)
        return result.value

    def ramps(self, device: str, name: str) -> bool:
        """True for a scan control that declares a ramp."""
        return name in self._setters().get(device, {}) and self._runners()[device].ramps(name)

    def ramp_together(self, device: str, values: Mapping[str, Any], group, index: int, source: WriteSource):
        """Run the part of ``device`` in a ``RampGroup`` move and return the
        Runner's ``Result``; the other members see how it ended."""
        runner = self._runners()[device]
        operation = Operation.ramp_together(values, group, index, source=RUNNER_SOURCES[WriteSource(source)])

        def run():
            future = runner.submit(operation, Priority.SCAN)
            group.attach(index, future)
            result = future.result()
            if result.status is Status.TIMEOUT and index in group.reading:
                group.cannot_read(index)
            return result

        try:
            return self._guard(device, run)
        except Exception as exc:  # the device manager refused the call
            if not runner.is_connected:
                group.cannot_read(index)
            group.abort(f"{device}: {exc}")
            raise

    def halted(self, device: str) -> bool:
        """A scan Stop or force stop ended the writes of ``device``."""
        return self._runners()[device].halted

    def has_history(self, device: str, name: str) -> bool:
        """Scan controls with a value have a History; a trigger has none."""
        runner = self._runners()[device]
        return name in type(runner.device).spec().controls and runner.has_history(name)

    def history(self, device: str, name: str, *, fresh: bool = False):
        """The last value set on ``name`` since the connect, whoever set it;
        read when nothing was set yet or with ``fresh`` (``Runner.history``)."""
        runner = self._runners()[device]
        result = self._guard(device, lambda: runner.history(name, source=Source.SCAN, fresh=fresh))
        if not result.is_ok:
            raise HistoryUnknownError(f"{device}_{name}: {result.reason}")
        return result.value

    def known_history(self, device: str, name: str):
        """``history`` without asking the instrument; None when unknown."""
        return self._runners()[device].known_history(name)

    def submit_panel_write(self, device: str, operation):
        """Submit a ``set`` operation of ``device``'s own panel and return the
        Runner's future at once. Panel-only parameters are allowed here."""
        return self._runners()[device].submit(operation)

    def spec(self, device: str, name: str, full: str | None = None) -> ChannelSpec:
        """The spec from the device's declaration: unit, device limit, access,
        scalar or array. Panel-only parameters have one too (a panel writes
        them)."""
        declared = type(self._runners()[device].device).spec()
        channel = ChannelId(device, name)
        array = declared.arrays.get(name)
        if array is not None:
            return ChannelSpec(
                channel,
                kind=ChannelKind.ARRAY,
                access=Access.READ,
                unit=array.unit or None,
                origin=self.origin,
            )
        parameter = declared.parameters.get(name)
        writable = name in declared.controls
        readable = name in declared.readouts or name in declared.snapshot
        if not (writable or readable or parameter is not None or name in declared.triggers):
            raise missing_channel_error(device, name, full or channel.full)
        return ChannelSpec(
            channel,
            access=_access(writable, readable),
            unit=getattr(parameter, "unit", None) or None,
            limits=_numeric_limits(getattr(parameter, "limits", None)),
            origin=self.origin,
        )

    def specs(self) -> tuple[ChannelSpec, ...]:
        """The specs of the channels scans can use."""
        specs = []
        for device, runner in self._runners().items():
            declared = type(runner.device).spec()
            names = [*declared.controls, *declared.readouts, *declared.snapshot, *declared.arrays]
            specs.extend(self.spec(device, name) for name in dict.fromkeys(names))
        return tuple(specs)


def _numeric_limits(limits):
    """A declared ``(low, high)`` device limit, or None (``Unlimited``, a
    choice, no declaration)."""
    if (
        isinstance(limits, tuple)
        and len(limits) == 2
        and all(isinstance(bound, (int, float)) and not isinstance(bound, bool) for bound in limits)
    ):
        return (float(limits[0]), float(limits[1]))
    return None


def missing_channel_error(device: str, name: str, full: str) -> KeyError:
    """The error for a channel name the device does not have (``full`` is the
    name the caller used)."""
    return KeyError(
        f"Variable '{name}' not found in equipment '{device}'. "
        f"Check your channel name '{full}'."
    )


def _callable(maps: CallableMaps, device: str, name: str, full: str):
    """The callable of ``device``'s channel ``name``, with the old error text
    when it is missing (``full`` is the name the caller used)."""
    try:
        return maps[device][name]
    except KeyError:
        raise missing_channel_error(device, name, full) from None
