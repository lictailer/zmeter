"""The Session: the device list, its connections and its channels (ADR 005,
decision 8; ADR 006, section 10).

The Session owns the ordered device entries of the JSON device config and the
status of each device, before any window exists. The Device Manager window
(phase 2 call 2) calls its operations and follows its events; the main window
is built from the same devices after ``freeze()`` (Enter ZMeter). From then on
``channels`` holds the channel service, the safety gate and the channel
catalog of these devices (``zcore/channels/session_channels.py``).

Qt-free: the Session reaches the device lifecycle only through a
``SessionHost`` (``core/device_management/session_host.py`` implements it on
top of ``DeviceManager``).

Rules:

* Every valid entry is built when it is loaded or added; building opens no
  connection. A bad entry keeps its reason, is shown as ``build failed`` and
  is never built. Nothing connects by itself.
* ``connect_all`` connects every built device that is disconnected or failed,
  in list order, without waiting for the previous one; one failure does not
  stop the others. It leaves a wrong instrument alone: the operator decides
  in that row between Retry (``connect``: the checked connect again at the
  same address, for example after fixing a cable), Connect anyway
  (``connect`` with ``accept_identity``) and a new address.
* After ``freeze()`` devices are only added: remove, rename, move, set address
  and replace are refused (Disconnect stops using a device). Connect and
  disconnect stay allowed. While no scan and no queue runs, a device can be
  added and the scan settings ("Use in scans" ticks and scan ranges) can be
  changed; both replace the channel catalog, and a refused replacement (a
  queued scan still uses the channel) changes nothing.
* A device that is connecting or connected must be disconnected before it is
  renamed or its address changes. Its place in the list can change while it is
  connected (``move``): the device itself is not touched. ``freeze()`` hands
  the order to the host, so the main window lists the devices in it.
* Status reports from the host may arrive on any thread. A report for an
  earlier connect or disconnect of the same device is ignored.

Events go to one ``EventBus`` (``bus``): ``DeviceListChanged``,
``DeviceStatusChanged``, ``ScanSettingsChanged``, ``SessionFrozen`` and
``LogEntry`` for failures the
operator should see. Each declarative device's Runner is built with the same
bus, so the window and the panels see one stream, told apart by device name.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Protocol

from .device_config import (
    DeviceConfig,
    DeviceEntry,
    ScanChannels,
    ScanRange,
    default_device_name,
    new_name_problem,
    save_device_config,
)
from .channels.catalog import DeviceCatalogReferenceError
from .channels.session_channels import ChannelHost, SessionChannels
from .events import ERROR, WARNING, EventBus, LogEntry
from .scan_settings import DeviceChannels, scan_limits, wider_than_device


class DeviceStatus(str, Enum):
    """The status of one device (ADR 005, decision 7)."""

    BUILD_FAILED = "build failed"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CONNECTED_NOT_VERIFIED = "connected (not verified)"
    FAILED = "failed"
    WRONG_INSTRUMENT = "wrong instrument"


CONNECTED_STATUSES = frozenset({DeviceStatus.CONNECTED, DeviceStatus.CONNECTED_NOT_VERIFIED})
# Statuses in which the device may hold a connection.
LIVE_STATUSES = CONNECTED_STATUSES | {DeviceStatus.CONNECTING}
# Statuses from which Connect starts a new connection.
CONNECTABLE_STATUSES = frozenset(
    {DeviceStatus.DISCONNECTED, DeviceStatus.FAILED, DeviceStatus.WRONG_INSTRUMENT}
)


@dataclass(frozen=True)
class DeviceStatusChanged:
    """A device's status changed. ``identity`` is what the instrument
    answered (empty unless connected and verified)."""

    device: str
    status: str
    reason: str = ""
    identity: str = ""


@dataclass(frozen=True)
class DeviceListChanged:
    """Devices were added, removed, renamed or moved, or the whole list was
    replaced."""

    names: tuple[str, ...]


@dataclass(frozen=True)
class SessionFrozen:
    """Enter ZMeter: from now on devices are only added."""

    names: tuple[str, ...]


@dataclass(frozen=True)
class ScanSettingsChanged:
    """A device's scan ranges or "Use in scans" ticks changed."""

    device: str


@dataclass(frozen=True)
class ScanLimitReport:
    """The scan ranges in use: how many channels have one, how many of those
    are in the channel catalog, and what could not be applied."""

    configured: int
    active: int
    problems: tuple[str, ...] = ()


class SessionError(RuntimeError):
    """An operation the Session refuses; nothing was changed."""


@dataclass(frozen=True)
class SessionDevice:
    """One device as the Session sees it."""

    entry: DeviceEntry
    status: DeviceStatus
    reason: str = ""
    identity: str = ""

    @property
    def name(self) -> str:
        return self.entry.name

    @property
    def driver(self) -> str:
        return self.entry.driver

    @property
    def address(self) -> Any:
        return self.entry.address


# The host calls report(status, reason="", identity="") when a connect or a
# disconnect it started has an outcome.
Reporter = Callable[..., None]


class SessionHost(Protocol):
    """What the Session needs from the device lifecycle.

    ``build`` and ``terminate`` raise when they fail. ``connect`` and
    ``disconnect`` may report their outcome later, from any thread, through
    ``report``; raising means the operation failed at once.
    """

    def build(self, entry: DeviceEntry) -> None: ...

    def terminate(self, name: str) -> None: ...

    def connect(self, entry: DeviceEntry, accept_identity: bool, report: Reporter) -> None: ...

    def disconnect(self, name: str, report: Reporter) -> None: ...

    def freeze(self, order: tuple[str, ...] = ()) -> None:
        """Enter ZMeter. ``order`` is the device list's order; the devices
        are listed in it from now on."""

    def rename_saved_settings(self, name: str, new_name: str) -> None:
        """The saved panel settings of ``name`` now belong to ``new_name``."""

    def forget_saved_settings(self, name: str) -> None:
        """Drop the saved panel settings that a removed device ``name`` left."""

    def update_scan_channels(self, entry: DeviceEntry) -> None:
        """The entry's "Use in scans" ticks changed. The device is not
        rebuilt; its connection stays."""

    def channel_info(self, name: str) -> DeviceChannels:
        """The control and readout channels of a built device."""

    def channel_host(self) -> ChannelHost:
        """What ``SessionChannels`` needs from the devices."""


class _Item:
    __slots__ = ("entry", "status", "reason", "identity", "built", "attempt")

    def __init__(self, entry: DeviceEntry):
        self.entry = entry
        self.status = DeviceStatus.DISCONNECTED
        self.reason = ""
        self.identity = ""
        self.built = False
        self.attempt = 0

    def view(self) -> SessionDevice:
        return SessionDevice(self.entry, self.status, self.reason, self.identity)

    def event(self) -> DeviceStatusChanged:
        return DeviceStatusChanged(self.entry.name, self.status.value, self.reason, self.identity)


def _text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


class Session:
    """The ordered device list and the status of each device.

    ``drivers``, when given, are the driver ids that ``add`` accepts. Call
    the operations from one thread (the GUI thread); status reports from the
    host may come from any thread.
    """

    def __init__(
        self,
        host: SessionHost,
        *,
        bus: EventBus | None = None,
        drivers: Iterable[str] = (),
        channel_defaults: Mapping[str, ScanChannels] | None = None,
    ):
        self.host = host
        self.bus = bus if bus is not None else EventBus()
        self._drivers = frozenset(drivers)
        # devices/channel_defaults.json: the ticks of a device when added.
        self._channel_defaults = dict(channel_defaults or {})
        self._lock = threading.RLock()
        self._items: list[_Item] = []
        self._config = DeviceConfig()
        self._frozen = False
        self._channels: SessionChannels | None = None
        self.scan_limits = ScanLimitReport(0, 0)
        self._dirty = False
        self._outbox: deque = deque()
        self._operation_thread: int | None = None
        self._flush_lock = threading.RLock()
        self._flushing = False

    # --- reading ------------------------------------------------------------

    @property
    def frozen(self) -> bool:
        with self._lock:
            return self._frozen

    @property
    def dirty(self) -> bool:
        """True when the list changed since the last load or save."""
        with self._lock:
            return self._dirty

    @property
    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(item.entry.name for item in self._items)

    def devices(self) -> tuple[SessionDevice, ...]:
        with self._lock:
            return tuple(item.view() for item in self._items)

    def device(self, name: str) -> SessionDevice:
        with self._lock:
            return self._item(name).view()

    def connected_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(item.entry.name for item in self._items if item.status in CONNECTED_STATUSES)

    def unconnected_names(self) -> tuple[str, ...]:
        """Every device that is not connected, in list order (the warning
        line at Enter ZMeter)."""
        with self._lock:
            return tuple(item.entry.name for item in self._items if item.status not in CONNECTED_STATUSES)

    def config(self) -> DeviceConfig:
        """The list as a device config, bad entries included, for saving."""
        with self._lock:
            return replace(self._config, devices=tuple(item.entry for item in self._items))

    @property
    def channels(self) -> SessionChannels:
        """The channels of the devices, built on first use after ``freeze()``
        (by the main window, on the GUI thread)."""
        with self._lock:
            if self._channels is None:
                if not self._frozen:
                    raise SessionError("the session has channels only after Enter ZMeter")
                self._channels = SessionChannels(self.host.channel_host(), bus=self.bus)
                self.update_scan_limits()
            return self._channels

    # --- the list (after freeze only add) -----------------------------------

    def replace(
        self,
        config: DeviceConfig,
        *,
        dirty: bool = False,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Load: tear down every device, then build ``config``'s list.
        Connects nothing. Afterwards the Session is clean, or ``dirty`` when
        the list did not come from the working file (Load from another file,
        a previous folder). ``progress(index, count, name)`` is called before
        each build (the start's progress bar)."""
        with self._operation():
            self._require_editable("load a device list")
            old = list(self._items)
            self._items = []
            for item in old:
                item.attempt += 1  # a late report for it is ignored
                self._terminate(item)
            self._config = replace(config, devices=())
            count = len(config.devices)
            for index, entry in enumerate(config.devices):
                if progress is not None:
                    progress(index, count, entry.name)
                item = _Item(entry)
                self._items.append(item)
                self._build(item)
            self._dirty = bool(dirty)
            self._emit(DeviceListChanged(self._names()))

    def add(self, driver: str, *, name: str | None = None, address: Any = "") -> SessionDevice:
        """Add a device at the end of the list and build it. ``name``
        defaults to ``<driver>_<n>`` with the smallest free ``n``. Its
        "Use in scans" ticks come from the channel defaults (every channel
        when the driver has none).

        After Enter ZMeter this needs an idle ZMeter, and a device that
        cannot be built or whose channels cannot be published is not kept:
        it could not be removed any more."""
        with self._operation():
            self._require_idle_session("add a device")
            if self._drivers and driver not in self._drivers:
                raise SessionError(f"unknown driver {driver!r}")
            taken = self._names()
            if name is None:
                name = default_device_name(driver, taken)
            problem = new_name_problem(name, taken)
            if problem:
                raise SessionError(problem)
            item = _Item(
                DeviceEntry(
                    name=name,
                    driver=driver,
                    address=address,
                    scan_channels=self._channel_defaults.get(driver),
                )
            )
            self.host.forget_saved_settings(name)
            self._items.append(item)
            self._build(item)
            if self._channels is not None:
                try:
                    if not item.built:
                        raise SessionError(item.reason)
                    self._replace_catalog()
                except Exception as exc:
                    self._items.remove(item)
                    item.attempt += 1
                    self._terminate(item)
                    self.update_scan_limits()
                    raise SessionError(_text(exc)) from exc
            self._dirty = True
            self._emit(DeviceListChanged(self._names()))
            view = item.view()
        return view

    def remove(self, name: str, *, index: int | None = None) -> None:
        """Tear the device down and drop it from the list. ``index`` (its
        position) picks one of several entries with the same name: a bad
        entry may repeat a valid entry's name."""
        with self._operation():
            self._require_editable("remove a device")
            item = self._item_at(name, index)
            self._items.remove(item)
            item.attempt += 1  # a late report for it is ignored
            self._terminate(item)
            self._dirty = True
            self._emit(DeviceListChanged(self._names()))

    def rename(self, name: str, new_name: str) -> SessionDevice:
        """Give a disconnected device a new name (it is rebuilt)."""
        with self._operation():
            self._require_editable("rename a device")
            item = self._item(name)
            self._require_valid(item, "renamed")
            self._require_idle(item, "renaming it")
            if new_name == name:
                return item.view()
            problem = new_name_problem(new_name, [n for n in self._names() if n != name])
            if problem:
                raise SessionError(problem)
            self.host.rename_saved_settings(name, new_name)
            self._rebuild(item, replace(item.entry, name=new_name))
            self._dirty = True
            self._emit(DeviceListChanged(self._names()))
            view = item.view()
        return view

    def move(self, name: str, steps: int, *, index: int | None = None) -> int:
        """Move a device ``steps`` places down the list (up when negative),
        at most to its end; ``index`` as in ``remove``. Nothing is sent to
        the device, so a connected one can be moved. Returns the new
        position."""
        with self._operation():
            self._require_editable("move a device")
            item = self._item_at(name, index)
            old = self._items.index(item)
            new = min(max(old + int(steps), 0), len(self._items) - 1)
            if new != old:
                self._items.insert(new, self._items.pop(old))
                self._dirty = True
                self._emit(DeviceListChanged(self._names()))
        return new

    def set_address(self, name: str, address: Any) -> SessionDevice:
        """Change a disconnected device's address. The device is rebuilt, so
        the next connect starts on a fresh instance, and a failed or wrong
        instrument status is cleared."""
        with self._operation():
            self._require_editable("change an address")
            item = self._item(name)
            self._require_valid(item, "given an address")
            self._require_idle(item, "changing its address")
            if address == item.entry.address and item.built:
                return item.view()
            self._rebuild(item, replace(item.entry, address=address))
            self._dirty = True
            view = item.view()
        return view

    def set_scan_settings(
        self,
        name: str,
        *,
        scan_ranges: Mapping[str, ScanRange],
        scan_channels: ScanChannels | None,
    ) -> SessionDevice:
        """Set one device's scan ranges and "Use in scans" ticks (the scan
        settings popup). The device is not rebuilt and stays connected.

        After Enter ZMeter the scan range of a channel that the running scan
        writes stays, and a tick cannot be taken away from a channel that the
        running scan, an artificial channel or a device still uses."""
        with self._operation():
            item = self._item(name)
            self._require_valid(item, "given scan settings")
            entry = item.entry
            ticks_changed = scan_channels != entry.scan_channels
            new_entry = replace(entry, scan_ranges=dict(scan_ranges), scan_channels=scan_channels)
            if new_entry == entry:
                return item.view()
            self._require_ranges_free(entry, new_entry)
            if ticks_changed and item.built:
                self.host.update_scan_channels(new_entry)
            item.entry = new_entry
            if self._channels is not None:
                try:
                    if ticks_changed:
                        self._replace_catalog()
                    else:
                        self.update_scan_limits()
                except Exception as exc:
                    item.entry = entry
                    if ticks_changed and item.built:
                        self.host.update_scan_channels(entry)
                    self.update_scan_limits()
                    raise SessionError(_text(exc)) from exc
            self._dirty = True
            self._emit(ScanSettingsChanged(name))
            view = item.view()
        return view

    def update_scan_limits(self) -> ScanLimitReport:
        """Hand the scan ranges of every device to the safety gate, an empty
        side taken from the device's maximum range. The Session does this
        itself after each change; ``scan_limits`` is the last report."""
        with self._lock:
            limits = {}
            problems = []
            for item in self._items:
                entry = item.entry
                if entry.problem or item.status is DeviceStatus.BUILD_FAILED:
                    continue
                try:
                    found = self.host.channel_info(entry.name)
                except Exception as exc:
                    problems.append(f"Scan ranges not applied for {entry.name}: {_text(exc)}")
                    continue
                if found.problem:
                    if entry.scan_ranges:
                        problems.append(f"Scan ranges not applied for {entry.name}: {found.problem}")
                    continue
                limits.update(scan_limits(entry, found))
                problems.extend(wider_than_device(entry, found))
            channels = self.channels
            channels.set_scan_range_limits(limits)
            active = len(channels.catalog.active_scan_range_limits)
            self.scan_limits = ScanLimitReport(len(limits), active, tuple(problems))
            return self.scan_limits

    def _replace_catalog(self) -> None:
        """The devices or ticks changed after Enter ZMeter. The scan ranges go
        first, so a new channel is never in the catalog without its range."""
        self.update_scan_limits()
        try:
            self._channels.refresh()
        except DeviceCatalogReferenceError as exc:
            raise SessionError(str(exc)) from exc
        self.update_scan_limits()

    def in_use(self, name: str) -> tuple[Mapping[str, str], Mapping[str, str]]:
        """``({control channel: running scan}, {readout channel: running
        scan})`` of device ``name``: what keeps its scan range and tick now."""
        with self._lock:
            return ({}, {}) if self._channels is None else self._channels.device_users(name)

    def closed(self) -> tuple[str, ...]:
        """Why no scan setting can change now (a shutdown); empty when it
        can."""
        with self._lock:
            return () if self._channels is None else self._channels.closed()

    def _require_ranges_free(self, entry: DeviceEntry, new_entry: DeviceEntry) -> None:
        if self._channels is None:
            return
        try:
            self._channels.require_open()
        except RuntimeError as exc:
            raise SessionError(_text(exc)) from exc
        users = self.in_use(entry.name)[0]
        for channel in sorted(set(entry.scan_ranges) | set(new_entry.scan_ranges)):
            if channel in users and entry.scan_ranges.get(channel) != new_entry.scan_ranges.get(channel):
                raise SessionError(f"{users[channel]} writes {entry.name}_{channel}")

    def busy(self) -> tuple[str, ...]:
        """Why no device can be added now (a scan or the queue runs); empty
        when one can."""
        with self._lock:
            return () if self._channels is None else self._channels.blockers()

    def _require_idle_session(self, what: str) -> None:
        blockers = self.busy()
        if blockers:
            raise SessionError(f"cannot {what} while ZMeter is busy ({', '.join(blockers)})")

    def save(self, path) -> None:
        """Write the list to ``path`` (atomic). The Session is clean after."""
        config = self.config()
        save_device_config(config, path)
        with self._lock:
            self._dirty = False

    def freeze(self) -> None:
        """Enter ZMeter: from now on devices are only added."""
        with self._operation():
            if self._frozen:
                return
            self.host.freeze(tuple(item.entry.name for item in self._items if item.built))
            self._frozen = True
            self._emit(SessionFrozen(self._names()))

    # --- connections (allowed after freeze) ---------------------------------

    def connect(self, name: str, *, accept_identity: bool = False) -> SessionDevice:
        """Start connecting one device that is disconnected, failed or a
        wrong instrument (Retry: the identity is checked again at the same
        address). ``accept_identity`` is Connect anyway: connect once with
        the identity check skipped."""
        with self._operation():
            item = self._item(name)
            if not item.built:
                raise SessionError(f"{name} is not built: {item.reason or item.status.value}")
            if item.status not in CONNECTABLE_STATUSES:
                raise SessionError(f"{name} is {item.status.value}")
            self._start_connect(item, accept_identity)
            view = item.view()
        return view

    def connect_all(self) -> tuple[str, ...]:
        """Connect every built device that is disconnected or failed, in list
        order. Returns the names it started."""
        started = []
        with self._operation():
            for item in list(self._items):
                if item.built and item.status in (DeviceStatus.DISCONNECTED, DeviceStatus.FAILED):
                    started.append(item.entry.name)
                    self._start_connect(item, False)
        return tuple(started)

    def disconnect(self, name: str) -> SessionDevice:
        with self._operation():
            item = self._item(name)
            if item.status not in LIVE_STATUSES:
                raise SessionError(f"{name} is {item.status.value}")
            self._start_disconnect(item)
            view = item.view()
        return view

    def disconnect_all(self) -> tuple[str, ...]:
        started = []
        with self._operation():
            for item in list(self._items):
                if item.status in LIVE_STATUSES:
                    started.append(item.entry.name)
                    self._start_disconnect(item)
        return tuple(started)

    def observe(self, name: str, connected: bool, identity: str = "") -> None:
        """A device's own state changed outside a Session operation, for
        example Connect or Disconnect in its panel. The host reports it; the
        status follows so the window and setup capture stay right.

        Ignored while a Session connect is running (``connecting``) and for
        an unknown or unbuilt device. A connected report makes a device that
        is not connected ``connected`` (with an identity) or ``connected (not
        verified)``; a disconnected report makes a connected device
        ``disconnected``. An outcome of an earlier Session connect or
        disconnect that arrives later is ignored."""
        with self._operation():
            try:
                item = self._item(name)
            except SessionError:
                return
            if item is None or not item.built or item.status is DeviceStatus.CONNECTING:
                return
            if connected:
                if identity:
                    status = DeviceStatus.CONNECTED
                elif item.status in CONNECTED_STATUSES:
                    return
                else:
                    status = DeviceStatus.CONNECTED_NOT_VERIFIED
                if status is item.status and identity == item.identity:
                    return
            else:
                if item.status not in CONNECTED_STATUSES:
                    return
                status = DeviceStatus.DISCONNECTED
            item.attempt += 1
            self._set(item, status, "", identity if connected else "")

    # --- internals (called with the lock held) ------------------------------

    def _names(self) -> tuple[str, ...]:
        return tuple(item.entry.name for item in self._items)

    def _item(self, name: str) -> _Item:
        """The valid entry with ``name`` (names of valid entries are
        unique), else the first bad entry with it."""
        matches = [item for item in self._items if item.entry.name == name]
        for item in matches:
            if not item.entry.problem:
                return item
        if matches:
            return matches[0]
        raise SessionError(f"no device named {name!r}")

    def _item_at(self, name: str, index: int | None) -> _Item:
        """The entry ``name``; ``index`` picks one of several with that name."""
        if index is None:
            return self._item(name)
        if 0 <= index < len(self._items) and self._items[index].entry.name == name:
            return self._items[index]
        raise SessionError(f"no device named {name!r} at position {index}")

    def _require_editable(self, what: str) -> None:
        if self._frozen:
            raise SessionError(f"cannot {what}: after Enter ZMeter devices can only be added")

    @staticmethod
    def _require_valid(item: _Item, what: str) -> None:
        if item.entry.problem:
            raise SessionError(
                f"{item.entry.name} cannot be {what}: {item.entry.problem}; remove it or fix the file"
            )

    @staticmethod
    def _require_idle(item: _Item, what: str) -> None:
        if item.status in LIVE_STATUSES:
            raise SessionError(f"disconnect {item.entry.name} before {what}")

    def _set(self, item: _Item, status: DeviceStatus, reason: str, identity: str) -> None:
        item.status = status
        item.reason = reason
        item.identity = identity
        self._emit(item.event())

    def _build(self, item: _Item) -> None:
        item.built = False
        if item.entry.problem:
            self._set(item, DeviceStatus.BUILD_FAILED, item.entry.problem, "")
            return
        try:
            self.host.build(item.entry)
        except Exception as exc:
            self._set(item, DeviceStatus.BUILD_FAILED, _text(exc), "")
            self._emit(LogEntry(item.entry.name, ERROR, f"Could not build {item.entry.name}: {_text(exc)}"))
            return
        item.built = True
        self._set(item, DeviceStatus.DISCONNECTED, "", "")

    def _terminate(self, item: _Item) -> None:
        if not item.built:
            return
        item.built = False
        try:
            self.host.terminate(item.entry.name)
        except Exception as exc:
            self._emit(
                LogEntry(item.entry.name, ERROR, f"Teardown of {item.entry.name} failed: {_text(exc)}")
            )

    def _rebuild(self, item: _Item, entry: DeviceEntry) -> None:
        item.attempt += 1
        self._terminate(item)
        item.entry = entry
        self._build(item)

    def _start_connect(self, item: _Item, accept_identity: bool) -> None:
        item.attempt += 1
        report = self._reporter(item, item.attempt)
        self._set(item, DeviceStatus.CONNECTING, "", "")
        if accept_identity:
            self._emit(
                LogEntry(
                    item.entry.name,
                    WARNING,
                    f"Connect anyway: {item.entry.name} connects once without the identity check",
                )
            )
        try:
            self.host.connect(item.entry, accept_identity, report)
        except Exception as exc:
            if item.attempt == report.attempt:
                self._set(item, DeviceStatus.FAILED, _text(exc), "")

    def _start_disconnect(self, item: _Item) -> None:
        item.attempt += 1
        report = self._reporter(item, item.attempt)
        try:
            self.host.disconnect(item.entry.name, report)
        except Exception as exc:
            if item.attempt == report.attempt:
                self._set(item, DeviceStatus.FAILED, f"disconnect failed: {_text(exc)}", "")

    def _reporter(self, item: _Item, attempt: int) -> Reporter:
        session = self

        def report(status, reason: str = "", identity: str = "") -> None:
            status = DeviceStatus(status)
            with session._lock:
                if item.attempt != attempt or item not in session._items:
                    return  # an earlier connect or disconnect, or removed
                if (
                    status is item.status
                    and reason == item.reason
                    and identity == item.identity
                ):
                    return
                session._set(item, status, reason, identity)
                # During an operation on this thread (a host that reports at
                # once), the operation publishes when it ends, in order.
                in_operation = session._operation_thread == threading.get_ident()
            if not in_operation:
                session._flush()

        report.attempt = attempt
        return report

    @contextmanager
    def _operation(self):
        """Hold the lock for one operation, then publish its events."""
        try:
            with self._lock:
                outer = self._operation_thread
                self._operation_thread = threading.get_ident()
                try:
                    yield
                finally:
                    self._operation_thread = outer
        finally:
            self._flush()

    def _emit(self, event) -> None:
        self._outbox.append(event)

    def _flush(self) -> None:
        """Publish queued events in order, outside the lock. A subscriber
        that calls back into the Session only queues more events; the loop
        here publishes them."""
        with self._flush_lock:
            if self._flushing:
                return
            self._flushing = True
            try:
                while True:
                    with self._lock:
                        if not self._outbox:
                            return
                        event = self._outbox.popleft()
                    self.bus.publish(event)
            finally:
                self._flushing = False
