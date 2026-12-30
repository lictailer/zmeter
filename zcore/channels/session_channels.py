"""The channels of one session (ADR 006, section 10; phase 2 PR 17).

``SessionChannels`` holds the ``ChannelService`` with its ``SafetyGate``, the
virtual channels (the artificial channels and Shift Compensation), the
scan ranges and the channel catalog. ``zcore.session.Session`` owns it after
Enter ZMeter; the old workbook start, which has no Session, gives the main
window one of its own until phase 2 call 5.

The catalog is one immutable snapshot (``catalog.py``). It is replaced as a
whole when the artificial channel names, a Shift Compensation mapping, the
"Use in scans" ticks or the device list change. A replacement

1. is refused while a scan, the queue, a shutdown or another replacement runs
   (``DeviceCatalogBusyError``),
2. is built completely before anything changes,
3. is refused when a queued scan or an open window still names a channel that
   would disappear (``DeviceCatalogReferenceError``),
4. is installed together with the windows that list channels (``consumer``);
   when one of them fails, everything goes back to the previous catalog,
5. is announced with ``CatalogChanged`` on ``bus``.

What it needs from the devices comes through a ``ChannelHost``
(``core/device_management/channel_host.py``). Qt-free. The catalog is replaced
on the thread that created this object (the GUI thread); any thread may read.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Protocol

from zcore.events import EventBus
from zcore.safety import AuditLog, SafetyGate

from .artificial import ARTIFICIAL_DEVICE, ArtificialChannelPair
from .artificial_set import ArtificialChannels
from .polar import PolarChannel
from .catalog import (
    CatalogChanged,
    DeviceCatalogBusyError,
    DeviceCatalogReferenceError,
    DeviceCatalogRollbackError,
    DeviceCatalogSnapshot,
    full_channels,
)
from .ids import ChannelId, UnknownChannelError
from .providers import HISTORY, LegacyProvider, RunnerProvider
from .results import WriteSource
from .service import ChannelService
from .shift_compensation.logic import (
    GROUPS as COMPENSATION_GROUPS,
    SOURCE_GROUP,
    TARGET_GROUP,
    ShiftCompensationLogic,
    compensation_providers,
)
from .system import SYSTEM_DEVICE, SystemDevice

Limits = Mapping[tuple[str, str], tuple[float, float]]


class ChannelHost(Protocol):
    """What the channels need from the devices."""

    def snapshot(self) -> Any:
        """The current devices: ``profile_name``, ``equipment`` (``{name:
        device}``), ``setter_filters`` and ``getter_filters`` (``{name: ticked
        channels or None}``) and ``records`` (``device_id``, ``generation``)."""

    def discover(self, device: object) -> tuple[Mapping[str, Callable], Mapping[str, Callable]]:
        """``(setters, getters)`` of one device by channel name."""

    def runner(self, device: object) -> Any | None:
        """The Runner of a declarative device, else None."""

    def array_names(self, device: object) -> frozenset[str]:
        """The readouts that return arrays (spectra, frames)."""

    def bind(self, name: str, generation: int | None, call: Callable) -> Callable:
        """``call`` under the device manager's call guard (admission, catalog
        generation, in-flight accounting)."""

    def blockers(self) -> tuple[str, ...]:
        """Why the devices do not allow a catalog replacement now."""


class CatalogConsumer(Protocol):
    """The windows that list channels (``core/catalog_view.py``). They take
    part in a replacement, so a failing window undoes it."""

    def blockers(self) -> tuple[str, ...]:
        """Why the catalog cannot be replaced now (a scan, the queue)."""

    def references(self, setters: set[str], getters: set[str], devices: set[str]) -> tuple[str, ...]:
        """Where these channels and devices are still used."""

    def prepare(self, staged: DeviceCatalogSnapshot) -> object:
        """Get ready to show ``staged``; returns a plan. Undoes its own work
        when it raises."""

    def install(self, plan: object, staged: DeviceCatalogSnapshot) -> None:
        """Show ``staged``, which is the current catalog now."""

    def restore(self, plan: object, previous: DeviceCatalogSnapshot) -> list[tuple[str, Exception]]:
        """Undo ``prepare`` and a failed ``install``; ``previous`` is the
        current catalog again. Returns the steps that failed."""

    def finish(self, plan: object) -> None:
        """The replacement is final."""


def ticked_channels(channels: Mapping[str, Callable], ticks) -> dict[str, Callable]:
    """The channels a scan may use. ``ticks`` None keeps all of them; names
    may carry the old ``set_`` / ``get_`` prefix; unknown names are ignored."""
    if ticks is None:
        return dict(channels)
    names = set()
    for tick in ticks:
        name = tick.strip() if isinstance(tick, str) else ""
        names.add(name[4:] if name.startswith(("set_", "get_")) else name)
    return {name: call for name, call in channels.items() if name in names}


class SessionChannels:
    """See the module docstring.

    Set by the main window: ``consumer`` (the windows that list channels),
    ``log`` (``log(level, message)`` for the lines of the channel service, from
    any thread), ``slack_sender`` (the ``default_slack_notification`` channel)
    and ``stop_requested`` (a force stop, which ends an artificial ramp).
    """

    def __init__(self, host: ChannelHost, *, bus: EventBus | None = None):
        self.host = host
        self.bus = bus if bus is not None else EventBus()
        self.consumer: CatalogConsumer | None = None
        self.log: Callable[[str, str], None] | None = None
        self.slack_sender: Callable[[object], None] | None = None
        self.stop_requested = False
        self._owner_thread = threading.get_ident()
        self._replacing = False
        self._scan_range_limits: Limits = {}
        self._devices = host.snapshot()
        self._catalog = _empty_catalog(self._devices)

        self.gate = SafetyGate(lambda: self._catalog.active_scan_range_limits)
        self.service = ChannelService(
            LegacyProvider(lambda: self._catalog.setter_callables, lambda: self._catalog.getter_callables),
            gate=self.gate,
            log=self._log,
        )
        self.system_device = SystemDevice(self._send_slack)
        self.service.add_provider(self.system_device)
        self.service.add_provider(
            RunnerProvider(
                self.runners,
                lambda: self._catalog.setter_callables,
                lambda: self._catalog.getter_callables,
                guard=self._guarded_call,
            )
        )
        self.artificial = ArtificialChannels(
            {"linear": self._linear_channel, "polar": self._polar_channel}
        )
        self.service.add_provider(self.artificial.provider)
        self.compensation = ShiftCompensationLogic(value_record=self.service.record)
        for provider in compensation_providers(self.compensation):
            self.service.add_provider(provider)
        self._install(self._build(self._devices), self._devices)

    def _linear_channel(self) -> ArtificialChannelPair:
        return ArtificialChannelPair(
            # Set Value of the 2D window. A write through the service (scan,
            # queue, router) reaches the original channels with its own
            # context instead.
            lambda value, channel: self.service.write(channel, value, WriteSource.WINDOW).written,
            self.service.read,
            original_channel_x_limits=(-1.0, 1.0),
            original_channel_y_limits=(-1.0, 1.0),
            **self._output_callbacks(),
        )

    def _polar_channel(self) -> PolarChannel:
        return PolarChannel(
            lambda value, channel: self.service.write(channel, value, WriteSource.WINDOW).written,
            self.service.read,
            **self._output_callbacks(),
        )

    def _output_callbacks(self) -> dict[str, Callable]:
        return {
            "readback": self.service.readback,
            "output_mark": self.service.output_mark,
            "default_readback": self.default_readback,
            "ramp_together": self._ramp_from_window,
            "declares_ramp": lambda output: self.service.ramps_together([output]),
            "should_abort_ramp": lambda: self.stop_requested,
            "resolve_device_label": self.device_of,
            "center_devices": self._center_devices,
        }

    # --- centers from autoposition --------------------------------------
    # A device that finds a position (devices/auto_position) can set the
    # center of one artificial channel after each run. Its logic has
    # ``center_target()``: the name of that artificial channel, "" for none,
    # and ``artificial_renamed(old, new)``, which raises ``RuntimeError``
    # during a run.

    def rename_artificial(self, entry_id: int, name: str) -> None:
        """Another name in the list. The devices that set the center of this
        entry follow, so not while a scan can start a run of them."""
        entry = self.artificial.entry(entry_id)
        old, devices = entry.name, self._center_devices(entry.channel)
        if devices:
            self.require_idle()
        self.artificial.rename(entry_id, name)
        logics = [getattr(panel, "logic", None) for panel in self._catalog.equipment.values()]
        told = []
        try:
            for logic in logics:
                if callable(getattr(logic, "artificial_renamed", None)):
                    logic.artificial_renamed(old, entry.name)
                    told.append(logic)
        except RuntimeError:
            for logic in told:
                logic.artificial_renamed(entry.name, old)
            entry.name = old
            raise

    def _center_devices(self, channel) -> tuple[str, ...]:
        """The devices that set the center of ``channel``."""
        name = next((entry.name for entry in self.artificial.entries if entry.channel is channel), None)
        found = []
        for device, panel in self._catalog.equipment.items():
            target = getattr(getattr(panel, "logic", None), "center_target", None)
            if name is not None and callable(target) and target() == name:
                found.append(device)
        return tuple(found)

    def center_channel(self, name: str, outputs):
        """The artificial channel ``name``, whose center a device that moves
        ``outputs`` wants to set. Raises ``ValueError`` when it cannot."""
        channel = next((entry.channel for entry in self.artificial.entries if entry.name == name), None)
        if channel is None:
            raise ValueError(f"There is no artificial channel named '{name}'.")
        corrected = self.compensation.published_channels()[1]
        for output in (*outputs, *channel.original_channels):
            if output in corrected:
                raise ValueError(
                    f"Shift Compensation corrects {output}. Use {TARGET_GROUP}_{output} "
                    f"both in '{name}' and in autoposition."
                )
        if set(outputs) != set(channel.original_channels):
            raise ValueError(
                f"Autoposition moves {' and '.join(outputs)}, '{name}' moves "
                f"{' and '.join(channel.original_channels)}. Both must move the same two outputs."
            )
        return channel

    # --- reading --------------------------------------------------------

    @property
    def catalog(self) -> DeviceCatalogSnapshot:
        return self._catalog

    @property
    def devices(self) -> Any:
        """The device snapshot the catalog was built from (``host.snapshot``)."""
        return self._devices

    @property
    def record(self):
        """The newest value of each channel written or read."""
        return self.service.record

    @property
    def replacing(self) -> bool:
        return self._replacing

    def control_channels(self) -> dict[str, list[str]]:
        """``{device: control channel names}``, a copy."""
        return {device: list(names) for device, names in self._catalog.setter_channels.items()}

    def readout_channels(self) -> dict[str, list[str]]:
        """``{device: readout channel names}``, a copy."""
        return {device: list(names) for device, names in self._catalog.getter_channels.items()}

    def default_readback(self, channel: str) -> str:
        """The readback of control channel ``channel`` when none was chosen:
        ``HISTORY`` for a declarative device, else the readout of the same
        name, "" when it has neither."""
        catalog = self._catalog
        if channel in catalog.history_channels:
            return HISTORY
        return channel if channel in full_channels(catalog.getter_channels) else ""

    def router_catalog(self) -> dict[str, dict[str, list[str]]]:
        """``{device: {"readable": [...], "writable": [...]}}``, a copy.
        Array readouts are scan-only and not listed."""
        return {
            device: {access: list(names) for access, names in channels.items()}
            for device, channels in self._catalog.router_catalog.items()
        }

    def device_of(self, channel: str) -> str:
        """The device part of a full channel name, also for a channel of a
        device that is not in the list (everything before the last ``_``)."""
        catalog = self._catalog
        try:
            return ChannelId.parse(channel, [*catalog.setter_channels, *catalog.getter_channels]).device
        except UnknownChannelError:
            return channel.rsplit("_", 1)[0]

    def device_logic(self, channel: str) -> tuple[object, str] | None:
        """``(logic object, channel name)`` of an instrument channel."""
        equipment = self._catalog.equipment
        try:
            found = ChannelId.parse(channel, equipment)
        except UnknownChannelError:
            return None
        logic = getattr(equipment[found.device], "logic", None)
        return None if logic is None else (logic, found.name)

    def runners(self) -> dict[str, Any]:
        """``{name: Runner}`` of the declarative devices."""
        found = {name: self.host.runner(device) for name, device in self._catalog.equipment.items()}
        return {name: runner for name, runner in found.items() if runner is not None}

    # --- scan ranges ----------------------------------------------------

    @property
    def scan_range_limits(self) -> dict[tuple[str, str], tuple[float, float]]:
        """Every configured scan range, a copy. The gate checks those of the
        channels in the catalog (``catalog.active_scan_range_limits``)."""
        return dict(self._scan_range_limits)

    def set_scan_range_limits(self, limits: Limits) -> None:
        self._scan_range_limits = dict(limits)
        self._catalog = replace(
            self._catalog, active_scan_range_limits=self._active_limits(self._catalog.setter_channels)
        )

    def _active_limits(self, setter_channels) -> dict:
        return {
            (device, channel): bounds
            for (device, channel), bounds in self._scan_range_limits.items()
            if channel in setter_channels.get(device, ())
        }

    # --- replacing the catalog ------------------------------------------

    def blockers(self) -> tuple[str, ...]:
        """Why the catalog cannot be replaced now; empty when it can."""
        if self._replacing:
            return ("catalog replacement in progress",)
        moving = ("an artificial channel is moving",) if self.artificial.moving else ()
        found = [*moving, *self.host.blockers(), *(() if self.consumer is None else self.consumer.blockers())]
        return tuple(dict.fromkeys(found))

    def require_idle(self) -> None:
        if threading.get_ident() != self._owner_thread:
            raise RuntimeError(
                "device catalog snapshots must be prepared and applied on the UI thread"
            )
        blockers = self.blockers()
        if blockers:
            raise DeviceCatalogBusyError(blockers)

    def refresh(self) -> DeviceCatalogSnapshot:
        """Rebuild the catalog from the current devices and virtual channels."""
        return self.replace_devices(self.host.snapshot())

    def replace_devices(self, devices) -> DeviceCatalogSnapshot:
        """Replace the catalog by the one of ``devices`` (see the module
        docstring). Raises and changes nothing when it is refused or fails."""
        self.require_idle()
        self._replacing = True
        try:
            staged = self._build(devices)
            self._check_references(staged)
            consumer = self.consumer
            plan = None if consumer is None else consumer.prepare(staged)
            previous, previous_devices = self._catalog, self._devices
            mappings = self.compensation.capture_state()
            try:
                self._install(staged, devices)
                if consumer is not None:
                    consumer.install(plan, staged)
            except Exception as error:
                failures = []
                try:
                    self._install(previous, previous_devices)
                    self.compensation.restore_state(mappings)
                except Exception as rollback_error:
                    failures.append(("restore the previous catalog", rollback_error))
                if consumer is not None:
                    failures.extend(consumer.restore(plan, previous))
                if failures:
                    raise DeviceCatalogRollbackError(error, failures) from error
                raise
            if consumer is not None:
                try:
                    consumer.finish(plan)
                except Exception as error:  # the new catalog is in use already
                    self._log("ERROR", f"Cleaning up after a channel list change failed: {type(error).__name__}: {error}")
        finally:
            self._replacing = False
        self.bus.publish(CatalogChanged(staged))
        return staged

    def change_artificial(self, mutate: Callable[[], Any]) -> Any:
        """Run ``mutate()`` on the artificial channels (a new entry, another
        configuration) and replace the catalog. When it is refused or fails
        everything goes back."""
        self.require_idle()
        previous = self.artificial.capture_state()
        try:
            result = mutate()
            self.artificial.check_channel_names()
            self.refresh()
        except Exception:
            self.artificial.restore_state(previous)
            raise
        return result

    def change_compensation(self, mutate: Callable[[], Any]) -> Any:
        """Run ``mutate()`` on the Shift Compensation mappings and replace the
        catalog. When it is refused or fails the mappings go back."""
        self.require_idle()
        previous = self.compensation.capture_state()
        try:
            result = mutate()
            self.refresh()
        except Exception:
            self.compensation.restore_state(previous)
            raise
        return result

    def artificial_in_scan(self, channels, written) -> tuple[list[dict], list[str]]:
        """For a scan that uses ``channels`` (full names) and sets those in
        ``written``: the record of each artificial channel for the scan file,
        and one sentence for each output or center that is set twice."""
        shared = self.artificial.shared_outputs(
            self._with_dependencies(written),
            lambda output: self.service.device_channel(output) or output,
        )
        devices = {channel.device for channel in map(self._known_channel, written) if channel is not None}
        for entry in self.artificial.used_by(written):
            swept = [
                name
                for name in entry.channel.settings_channels
                if f"{self.artificial.provider.device}_{name}" in written
            ]
            for device in devices & set(entry.channel.center_devices):
                shared += [f"{name} is set by the scan and by {device}" for name in swept]
        return self.artificial.record(self._with_dependencies(channels)), shared

    def _known_channel(self, name: str):
        try:
            return self.service.channel_id(name)
        except KeyError:
            return None

    def _with_dependencies(self, channels) -> set[str]:
        found, waiting = set(), list(channels)
        while waiting:
            channel = waiting.pop()
            if channel not in found:
                found.add(channel)
                waiting.extend(self.service.depends_on(channel))
        return found

    def close(self) -> None:
        self.service.close()

    # --- internals ------------------------------------------------------

    def _log(self, level: str, message: str) -> None:
        if self.log is not None:
            self.log(level, message)

    def open_audit_log(self, folder) -> None:
        """Record refused writes and writes outside a scan in ``folder``."""
        self.service.audit = AuditLog(folder, on_error=lambda message: self._log("WARNING", message))

    def _ramp_from_window(self, targets, **options):
        return self.service.ramp_together(targets, WriteSource.WINDOW, **options)

    def _send_slack(self, value) -> None:
        if self.slack_sender is not None:
            self.slack_sender(value)

    def _guarded_call(self, device: str, call: Callable) -> Any:
        return self.host.bind(device, _generations(self._devices).get(device), call)()

    def _check_references(self, staged: DeviceCatalogSnapshot) -> None:
        current = self._catalog
        setters = full_channels(current.setter_channels) - full_channels(staged.setter_channels)
        getters = full_channels(current.getter_channels) - full_channels(staged.getter_channels)
        devices = set(current.equipment) - set(staged.equipment)
        if self.consumer is None or not (setters or getters or devices):
            return
        references = tuple(dict.fromkeys(self.consumer.references(setters, getters, devices)))
        if references:
            raise DeviceCatalogReferenceError(setters, getters, references, devices)

    def _install(self, catalog: DeviceCatalogSnapshot, devices) -> None:
        self._catalog = catalog
        self._devices = devices
        # Mappings whose channels are gone are switched off (and named in the
        # log); their compensated channels were not in the catalog any more.
        self.compensation.set_available_channels(
            self._raw_channels(catalog.setter_channels),
            self._raw_channels(catalog.getter_channels),
            catalog.history_channels,
        )

    @staticmethod
    def _raw_channels(channel_maps) -> set[str]:
        """Full names that may be a mapping's source or target."""
        return full_channels(
            {
                device: channels
                for device, channels in channel_maps.items()
                if device not in COMPENSATION_GROUPS and device != SYSTEM_DEVICE
            }
        )

    def _build(self, devices) -> DeviceCatalogSnapshot:
        generations = _generations(devices)
        equipment = dict(devices.equipment)
        setters: dict[str, Mapping[str, Callable]] = {}
        getters: dict[str, Mapping[str, Callable]] = {}
        for name, device in equipment.items():
            found = self.host.discover(device)
            for target, calls, ticks in (
                (setters, found[0], devices.setter_filters.get(name)),
                (getters, found[1], devices.getter_filters.get(name)),
            ):
                target[name] = {
                    channel: self.host.bind(name, generations.get(name), call)
                    for channel, call in ticked_channels(calls, ticks).items()
                }
        setters[SYSTEM_DEVICE] = self.system_device.setters()
        getters[SYSTEM_DEVICE] = {}
        history = {
            f"{name}_{channel}"
            for name, device in equipment.items()
            for channel in self._history_names(device)
            if channel in setters[name]
        }
        published = self.compensation.published_channels(
            self._raw_channels(setters), self._raw_channels(getters), history
        )
        # The service reaches the virtual channels through their providers, so
        # the catalog has their names and no callables.
        artificial = self.artificial.channel_names()
        virtual = {ARTIFICIAL_DEVICE: artificial} if artificial else {}
        virtual.update((group, tuple(found)) for group, found in zip((SOURCE_GROUP, TARGET_GROUP), published) if found)
        history |= {
            f"{group}_{channel}"
            for group in COMPENSATION_GROUPS
            for channel in virtual.get(group, ())
            if channel in history
        }
        setter_channels = {device: tuple(channels) for device, channels in setters.items()} | virtual
        getter_channels = {device: tuple(channels) for device, channels in getters.items()} | virtual
        return DeviceCatalogSnapshot(
            profile_name=devices.profile_name,
            equipment=equipment,
            setter_filters=devices.setter_filters,
            getter_filters=devices.getter_filters,
            setter_callables=setters,
            getter_callables=getters,
            setter_channels=setter_channels,
            getter_channels=getter_channels,
            router_catalog=self._router_channels(equipment, setter_channels, getter_channels),
            active_scan_range_limits=self._active_limits(setter_channels),
            history_channels=history,
        )

    def _history_names(self, device) -> tuple[str, ...]:
        """The control channels of ``device`` with a History."""
        runner = self.host.runner(device)
        if runner is None:
            return ()
        return tuple(name for name in runner.spec.controls if runner.has_history(name))

    def _router_channels(self, equipment, setter_channels, getter_channels) -> dict:
        catalog = {}
        for name in sorted(set(setter_channels) | set(getter_channels)):
            arrays = self.host.array_names(equipment[name]) if name in equipment else ()
            catalog[name] = {
                "readable": [channel for channel in getter_channels.get(name, ()) if channel not in arrays],
                "writable": list(setter_channels.get(name, ())),
            }
        return catalog


def _generations(devices) -> dict[str, int]:
    return {str(record.device_id): int(record.generation) for record in devices.records}


def _empty_catalog(devices) -> DeviceCatalogSnapshot:
    return DeviceCatalogSnapshot(devices.profile_name, {}, {}, {}, {}, {}, {}, {}, {}, {})
