"""Channel providers (ADR 006, section 6).

A provider is how the channel service reaches the channels of a set of
devices. ``LegacyProvider`` wraps today's reflected setter and getter
callables of the main window's catalog. The service does the checks that
``MainWindow.write_info`` did (NaN, scan range, value record); a provider only
finds and calls the device.

``ArtificialScanProvider`` is the thin provider of phase 2 PR 12: the scan
engine's sweep-point writes and reads of the artificial channel reach the
artificial channel logic through it (an ADR 003 transition interface, replaced
by the virtual channel of PR 14).

``RunnerProvider`` (phase 2 PR 13) submits the reads and writes of declarative
devices to their Runner with the real write source, as the bridge facade does
for the old catalog. The system device (``default``) is in ``system.py``.

A provider's ``write`` returns True for a write that ran, False for a partial
write; it raises for an unknown channel and for a device error.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

from zcore.results import DeviceOperationError, Status
from zcore.runner import Operation, Priority, Source

from .ids import ChannelId
from .results import WriteResult, WriteSource
from .specs import Access, ChannelKind, ChannelSpec, Origin

CallableMaps = Mapping[str, Mapping[str, Callable[..., Any]]]


class LegacyProvider:
    """Today's reflected callables: ``{device: {channel: callable}}`` maps for
    the setters and the getters.

    The maps are read through ``setters()`` and ``getters()`` at every call,
    because the main window replaces them whenever its channel catalog
    changes (artificial channel names, Shift Compensation mappings).

    For devices in ``incomplete_on_false`` a setter that returns ``False``
    reports a partial write (the compensated groups of Shift Compensation);
    the return value of any other setter carries no meaning.
    """

    origin = Origin.LEGACY

    def __init__(
        self,
        setters: Callable[[], CallableMaps],
        getters: Callable[[], CallableMaps],
        *,
        incomplete_on_false: Collection[str] = (),
    ):
        self._setters = setters
        self._getters = getters
        self._incomplete_on_false = frozenset(incomplete_on_false)

    # --- device names --------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        """Every device name with a setter or a getter, setters' order first."""
        names = dict.fromkeys(self._setters())
        names.update(dict.fromkeys(self._getters()))
        return tuple(names)

    def write_device(self, full: str) -> str | None:
        """The device a full channel name is written to: the first device of
        the setter map that the name starts with, followed by ``_`` (the
        first-match rule of the old ``write_info``). ``None`` when none."""
        return _first_match(self._setters(), full)

    def read_device(self, full: str) -> str | None:
        """As ``write_device``, for the getter map (old ``read_info``)."""
        return _first_match(self._getters(), full)

    # --- calls -----------------------------------------------------------

    def write(self, device: str, name: str, value, full: str, source: WriteSource = WriteSource.SCAN) -> bool:
        """Call the setter. Returns False only for a partial write of a
        device in ``incomplete_on_false``. ``full`` is the name the caller
        used, for the error text. Reflected callables take no source."""
        setter = _callable(self._setters(), device, name, full)
        result = setter(value)
        return not (device in self._incomplete_on_false and result is False)

    def read(self, device: str, name: str, full: str):
        return _callable(self._getters(), device, name, full)()

    def specs(self) -> tuple[ChannelSpec, ...]:
        """One legacy spec per channel: access from the maps, no unit, no
        limits."""
        setters, getters = self._setters(), self._getters()
        specs = []
        for device in self.devices():
            writable = setters.get(device, {})
            readable = getters.get(device, {})
            for name in dict.fromkeys([*writable, *readable]):
                if name in writable and name in readable:
                    access = Access.READ_WRITE
                elif name in writable:
                    access = Access.WRITE
                else:
                    access = Access.READ
                specs.append(ChannelSpec(ChannelId(device, name), access=access, origin=Origin.LEGACY))
        return tuple(specs)


ARTIFICIAL_DEVICE = "artificial_channel"


class ArtificialScanProvider:
    """Sweep-point writes and reads of the artificial channel (device
    ``artificial_channel``), as the scan engine made them before PR 12.

    ``logic`` is the artificial channel logic (duck-typed:
    ``artificial_channels``, ``set_channel_value(name, value,
    is_scan_write=True)``, ``read_channel_value(name)``,
    ``consume_skip_read_for_scan()``, ``reset_skip_next_scan_read()``).
    Reads that are not sweep points still go through the legacy catalog
    callables. A write that is not a sweep point makes the catalog callable's
    call (the same logic without ``is_scan_write``) through ``write``, so the
    service can report a value the artificial channel refused; the service
    records it in the value record when it was written, as before. Sweep
    points are not recorded, as before.
    """

    device = ARTIFICIAL_DEVICE

    def __init__(self, logic):
        self._logic = logic

    def _check(self, name: str) -> None:
        if name not in tuple(self._logic.artificial_channels):
            full = f"{self.device}_{name}"
            raise missing_channel_error(self.device, name, full)

    def write_point(self, name: str, value, source: WriteSource) -> WriteResult:
        return self._write(name, value, source, is_scan_write=True)

    def write(self, name: str, value, source: WriteSource) -> WriteResult:
        """A write that is not a sweep point (a queue manual set, the router,
        a scan's manual set): the call the catalog callable makes, with the
        logic's answer kept, so a refused value is reported as refused."""
        return self._write(name, value, source, is_scan_write=False)

    def _write(self, name: str, value, source: WriteSource, *, is_scan_write: bool) -> WriteResult:
        self._check(name)
        full = f"{self.device}_{name}"
        if is_scan_write:
            result = self._logic.set_channel_value(name, value, is_scan_write=True)
        else:
            result = self._logic.set_channel_value(name, value)
        if result.get("aborted", False):
            return WriteResult.aborted(full, value, "ramp stopped by a force stop", source)
        if result.get("skipped", False):
            reason = result.get("reason") or "refused"
            return WriteResult.refusal(full, value, f"refused by the artificial channel: {reason}", source)
        return WriteResult.ok(full, value, source)

    def read_point(self, name: str):
        self._check(name)
        return self._logic.read_channel_value(name)

    def refusal_pending(self) -> bool:
        """The artificial channel's own skip flag: set by a refused sweep-point
        write, cleared by the next artificial write that succeeds (ADR 006
        section 8; not consumed by reading it)."""
        return bool(self._logic.consume_skip_read_for_scan())

    def reset(self) -> None:
        self._logic.reset_skip_next_scan_read()

    def coupled_groups(self) -> tuple[frozenset[ChannelId], ...]:
        """The artificial pair: its two channels are written as one point."""
        names = tuple(self._logic.artificial_channels)
        if len(names) != 2:
            return ()
        return (frozenset(ChannelId(self.device, name) for name in names),)


RUNNER_SOURCES = {
    WriteSource.SCAN: Source.SCAN,
    WriteSource.QUEUE: Source.QUEUE,
    WriteSource.ROUTER: Source.ROUTER,
    WriteSource.PANEL: Source.PANEL,
}


class RunnerProvider:
    """Declarative devices through their Runner (ADR 006, section 6).

    ``runners()`` returns ``{device: runner}`` for the declarative devices of
    the session; it is read at every call, as the catalog maps are.
    ``setters()`` and ``getters()`` are the main window's catalog maps: a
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
    the facade. The channel service turns a device-limit rejection of a sweep
    point into a refused ``WriteResult``.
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

    def write(self, device: str, name: str, value, full: str, source: WriteSource = WriteSource.SCAN) -> bool:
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
            return True
        if not result.is_ok:
            raise DeviceOperationError(runner.name, operation.describe(), result)
        return True

    def read(self, device: str, name: str, full: str):
        runner = self._runner(self._getters(), device, name, full)
        operation = Operation.get(name, source=Source.SCAN)
        result = self._guard(device, lambda: runner.submit(operation, Priority.SCAN).result())
        if not result.is_ok:
            raise DeviceOperationError(runner.name, operation.describe(), result)
        return result.value

    def specs(self) -> tuple[ChannelSpec, ...]:
        """Specs from each device's declaration: unit, device limit, access,
        scalar or array."""
        specs = []
        for device, runner in self._runners().items():
            spec = type(runner.device).spec()
            writable = set(spec.controls)
            readable = [*spec.readouts, *(n for n in spec.snapshot if n not in spec.readouts)]
            names = list(dict.fromkeys([*spec.controls, *readable, *spec.arrays]))
            for name in names:
                array = spec.arrays.get(name)
                if array is not None:
                    specs.append(
                        ChannelSpec(
                            ChannelId(device, name),
                            kind=ChannelKind.ARRAY,
                            access=Access.READ,
                            unit=array.unit or None,
                            origin=self.origin,
                        )
                    )
                    continue
                if name in writable and name in readable:
                    access = Access.READ_WRITE
                elif name in writable:
                    access = Access.WRITE
                else:
                    access = Access.READ
                parameter = spec.parameters.get(name)
                specs.append(
                    ChannelSpec(
                        ChannelId(device, name),
                        access=access,
                        unit=getattr(parameter, "unit", None) or None,
                        limits=_numeric_limits(getattr(parameter, "limits", None)),
                        origin=self.origin,
                    )
                )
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
    """The old error of ``write_info`` / ``read_info`` for a channel name the
    device does not have (``full`` is the name the caller used)."""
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


def _first_match(maps: Mapping[str, Any], full: str) -> str | None:
    for device in maps:
        if full.startswith(f"{device}_"):
            return device
    return None
