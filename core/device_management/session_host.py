"""The Session's host on top of ``DeviceManager`` (ADR 005, decision 8).

``zcore.session.Session`` is Qt-free and reaches the devices only through this
host. Every method runs on the GUI thread (the manager's owner thread), and
every status report reaches the Session on the GUI thread too: Runner
callbacks are queued to it, so a Runner thread never waits on the Session.

Two kinds of device:

* **Declarative** (a ``BridgeWidget`` with a ``zcore`` Runner): connect and
  disconnect go to the Runner without waiting. The Runner reads
  ``identify()`` and checks ``identity_contains`` (ADR 004), so the outcome
  is ``connected`` with the identity, ``wrong instrument`` or ``failed``.
* **Old-style**: connect calls the registration's startup callback. ``True``
  means connected; ``None`` means accepted, and the ``is_connected`` probe is
  polled every 0.5 s until the registration's connect timeout. Either way the
  status is ``connected (not verified)``, because nothing checked which
  instrument answered.

Repeat connects: before freeze, an old-style device that has had a connect
attempt is terminated and rebuilt before the next one, so each instance sees
at most one startup callback (the callbacks were
not written to be called twice; see the table in phase 2 PR 5). After freeze
no device is rebuilt, because scans hold its channels, so such a device is
connected again from its own panel.

An address change rebuilds the device (the Session terminates and builds it).

Panel connects: ``watch(observer)`` makes the Session follow a connect or
disconnect made in a device's own panel. Declarative devices report through
their Runner's ``StateChanged`` events on the shared bus; old-style devices
are probed with ``is_connected`` every ``WATCH_INTERVAL_MS``. The observer
(``Session.observe``) is always called on the GUI thread.

The probe runs on the GUI thread once a second for the whole run, also while
a scan starts or ends on a worker thread. So it does not use the manager: it
calls the probe it took from the manager when the device was built, and goes
to the manager only when the flag has changed.
"""

from __future__ import annotations

import time
from collections.abc import Mapping

from PyQt6 import QtCore

from zcore.device_config import DeviceEntry
from zcore.events import EventBus, StateChanged
from zcore.runner import WRONG_INSTRUMENT, DeviceState, Operation, Runner, Source
from zcore.scan_settings import DeviceChannels
from zcore.session import DeviceStatus, Reporter

from .channel_host import DeviceChannelHost
from .channel_info import device_channels
from .manager import DeviceLifecycleError, DeviceManager
from .models import ChannelFilters, DeviceConfig

POLL_INTERVAL_MS = 500
WATCH_INTERVAL_MS = 1000

# Runner states that mean the driver holds a connection.
_RUNNER_CONNECTED = frozenset({DeviceState.IDLE.value, DeviceState.BUSY.value})


def device_config_for(entry: DeviceEntry) -> DeviceConfig:
    """The manager's configuration for one Session entry."""
    connection = {} if entry.address in ("", None) else {"address": entry.address}
    channels = entry.scan_channels
    return DeviceConfig(
        id=entry.name,
        driver=entry.driver,
        connection=connection,
        scan_channels=ChannelFilters(
            setters=None if channels is None else channels.control,
            getters=None if channels is None else channels.readout,
        ),
    )


def runner_of(instance) -> Runner | None:
    """The zcore Runner of a declarative device's panel, else None."""
    runner = getattr(instance, "runner", None)
    return runner if isinstance(runner, Runner) else None


class _Poll:
    __slots__ = ("timer", "deadline", "report", "timeout_s")

    def __init__(self, timer, deadline, report, timeout_s):
        self.timer = timer
        self.deadline = deadline
        self.report = report
        self.timeout_s = timeout_s


class ManagerSessionHost(QtCore.QObject):
    """``SessionHost`` for ``zcore.session.Session``. ``bus`` is the
    Session's bus; declarative devices are built with it and their name."""

    _sig_report = QtCore.pyqtSignal(object, object, str, str)
    _sig_observed = QtCore.pyqtSignal(str, bool, str, int)

    def __init__(
        self,
        manager: DeviceManager,
        *,
        bus: EventBus,
        poll_interval_ms: int = POLL_INTERVAL_MS,
        parent: QtCore.QObject | None = None,
    ):
        super().__init__(parent)
        self.manager = manager
        self.bus = bus
        self.poll_interval_ms = int(poll_interval_ms)
        self._entries: dict[str, DeviceEntry] = {}
        self._attempted: set[str] = set()
        self._polls: dict[str, _Poll] = {}
        self._sig_report.connect(self._deliver, QtCore.Qt.ConnectionType.QueuedConnection)
        self._observer = None
        self._watch_timer: QtCore.QTimer | None = None
        # Panel-connect following: a build number per name, so an event of a
        # torn-down instance is not applied to the next device of that name;
        # the last Runner state (None: its error state) and old-style probe
        # seen, so only changes count.
        self._builds: dict[str, int] = {}
        self._build_counter = 0
        self._runner_seen: dict[str, tuple[int, bool | None]] = {}
        self._probed: dict[str, bool] = {}
        # The latest time (time.monotonic()) each device was known to be not
        # connected. The manager needs it to end a lock after an error: only
        # a connect that follows a moment without connection counts.
        self._off_at: dict[str, float] = {}
        # The ``is_connected`` probe of each built old-style device that has
        # one (``DeviceManager.connection_probe``), for ``probe_old_style``.
        self._probes: dict[str, object] = {}
        self._sig_observed.connect(self._deliver_observed, QtCore.Qt.ConnectionType.QueuedConnection)

    # --- SessionHost --------------------------------------------------------

    def build(self, entry: DeviceEntry) -> None:
        self._build(entry)

    def terminate(self, name: str) -> None:
        self._stop_poll(name)
        self._attempted.discard(name)
        self._entries.pop(name, None)
        self._forget_instance(name)
        if not self._has_record(name):
            return  # an old-style rebuild failed; nothing is left to tear down
        # After Enter ZMeter the Session terminates only a device whose adding
        # failed half-way.
        report = self.manager.terminate_device(name, undo_build=self.manager.frozen)
        if not report.succeeded:
            raise DeviceLifecycleError(report)

    def connect(self, entry: DeviceEntry, accept_identity: bool, report: Reporter) -> None:
        name = entry.name
        if not self._has_record(name):
            # An earlier old-style rebuild terminated the device and then
            # failed to build it; try the build again.
            self._attempted.discard(name)
            self._build(entry)
        instance = self.manager.device_instance(name)
        runner = runner_of(instance)
        if runner is not None:
            self._connect_declarative(instance, runner, entry.address, accept_identity, report)
            return
        if name in self._attempted:
            if self.manager.frozen:
                raise RuntimeError(
                    f"{name} was connected before; after Enter ZMeter connect it from its own panel"
                )
            self._rebuild(entry)
        self._attempted.add(name)
        result = self.manager.connect_device(name)
        if result is True:
            report(DeviceStatus.CONNECTED_NOT_VERIFIED)
            return
        self._start_poll(name, report)

    def disconnect(self, name: str, report: Reporter) -> None:
        self._stop_poll(name)
        instance = self.manager.device_instance(name)
        runner = runner_of(instance)
        if runner is not None:
            future = runner.submit(Operation.disconnect(source=Source.PANEL))
            future.add_done_callback(lambda done: self._queue_result(report, done.result(), disconnect=True))
            return
        self.manager.disconnect_device(name)
        report(DeviceStatus.DISCONNECTED)

    def freeze(self, order: tuple[str, ...] = ()) -> None:
        self.manager.freeze(order)

    def rename_saved_settings(self, name: str, new_name: str) -> None:
        self.manager.rename_saved_settings(name, new_name)

    def forget_saved_settings(self, name: str) -> None:
        self.manager.forget_saved_settings(name)

    def update_scan_channels(self, entry: DeviceEntry) -> None:
        channels = device_config_for(entry).scan_channels
        self.manager.set_scan_filters(entry.name, channels.setters, channels.getters)
        self._entries[entry.name] = entry

    def channel_info(self, name: str) -> DeviceChannels:
        return device_channels(self.manager.device_instance(name))

    def channel_host(self) -> DeviceChannelHost:
        return DeviceChannelHost(self.manager)

    # --- panel connects -----------------------------------------------------

    def watch(self, observer, *, interval_ms: int = WATCH_INTERVAL_MS) -> None:
        """Report connects and disconnects made outside the Session (a
        device's own panel) to ``observer(name, connected, identity)``."""
        self.stop_watching()
        self._observer = observer
        self.manager.set_panel_watch(True)
        self.bus.subscribe(self._on_bus_event, StateChanged)
        timer = QtCore.QTimer(self)
        timer.setInterval(int(interval_ms))
        timer.timeout.connect(self.probe_old_style)
        timer.start()
        self._watch_timer = timer

    def stop_watching(self) -> None:
        """Stop following panel connects (before the final teardown)."""
        self._observer = None
        self.manager.set_panel_watch(False)
        self.bus.unsubscribe(self._on_bus_event)
        timer, self._watch_timer = self._watch_timer, None
        if timer is not None:
            timer.stop()
            timer.deleteLater()

    def _on_bus_event(self, event) -> None:
        # Any thread (a Runner's). Only devices this host built count, and
        # only a change between connected and disconnected (busy and idle
        # both mean connected).
        failed = event.state == DeviceState.ERROR.value
        if event.state in _RUNNER_CONNECTED:
            connected = True
        elif event.state == DeviceState.DISCONNECTED.value or failed:
            connected = False
        else:
            return
        build = self._builds.get(event.device)
        if build is None:
            return
        seen = (build, None if failed else connected)
        previous = self._runner_seen.get(event.device)
        if previous == seen:
            return
        if not connected or previous is not None:
            # The Runner is not connected from now on (a disconnect, or a
            # failed connect/disconnect), or it was not until this connect.
            # The first state seen of a device says nothing about before.
            self._off_at[event.device] = time.monotonic()
        self._runner_seen[event.device] = seen
        if failed:
            # The Runner's error state (a connect or disconnect that failed)
            # is not reported to the observer; it only makes the next connect
            # or disconnect count as a change.
            return
        self._sig_observed.emit(event.device, connected, "", build)

    @QtCore.pyqtSlot(str, bool, str, int)
    def _deliver_observed(self, name: str, connected: bool, identity: str, build: int) -> None:
        observer = self._observer
        if observer is None or name not in self._entries or self._builds.get(name) != build:
            return  # torn down, or an event of an earlier instance of that name
        if connected and not identity:
            try:
                runner = runner_of(self.manager.device_instance(name))
            except Exception:
                runner = None
            if runner is not None:
                identity = runner.identity or ""
        self._tell_manager(name, connected)
        observer(name, connected, identity)

    def _tell_manager(self, name: str, connected: bool) -> None:
        """The manager records a panel connect or disconnect: a device it
        holds as connecting becomes connected, and a device locked after an
        error is usable again once it was not connected after the lock and
        is connected now."""
        off_at = self._off_at.get(name)
        try:
            if off_at is not None:
                self.manager.device_disconnected(name, off_at)
            if connected:
                self.manager.device_connected(name)
        except Exception:
            pass  # torn down meanwhile; the observer ignores it too

    def probe_old_style(self) -> None:
        """Probe each built old-style device that no Session connect is
        polling, and report its flag to the observer."""
        observer = self._observer
        if observer is None:
            return
        for name in list(self._entries):
            if name in self._polls:
                continue
            probe = self._probes.get(name)
            if probe is None:
                continue  # declarative, or nothing to follow: the status stands
            try:
                connected = bool(probe())
            except Exception:
                continue  # a probe that failed: keep the status
            if not connected:
                self._off_at[name] = time.monotonic()
            # Only a change of the flag counts, so a driver whose flag lags
            # behind a Session connect is not shown as disconnected.
            last = self._probed.get(name)
            self._probed[name] = connected
            if connected == last or (last is None and not connected):
                continue
            if connected:
                # A panel connect used the instance's one startup attempt.
                self._attempted.add(name)
            self._tell_manager(name, connected)
            observer(name, connected, "")

    # --- declarative devices ------------------------------------------------

    def connect_running(self, name: str) -> bool:
        """True while the Runner of declarative device ``name`` is in its
        connecting state, however the connect was started (the Session or the
        device's own panel). False for an old-style device, which has no such
        state, and for a name that is not built."""
        try:
            runner = runner_of(self.manager.device_instance(name))
        except Exception:
            return False
        return runner is not None and runner.state is DeviceState.CONNECTING

    def _connect_declarative(self, instance, runner, address, accept_identity, report) -> None:
        set_address = getattr(instance, "set_address", None)
        if callable(set_address):
            set_address(address)  # the panel shows where it connects
        operation = Operation.connect(address, source=Source.PANEL, accept_identity=accept_identity)
        future = runner.submit(operation)
        future.add_done_callback(lambda done: self._queue_result(report, done.result(), runner=runner))

    def _queue_result(self, report, result, *, runner=None, disconnect=False) -> None:
        # A Runner thread: hand the outcome to the GUI thread and return.
        if disconnect:
            status = DeviceStatus.DISCONNECTED if result.is_ok else DeviceStatus.FAILED
            reason = "" if result.is_ok else f"disconnect failed: {result.reason}"
            self._sig_report.emit(report, status, reason, "")
            return
        if result.is_ok:
            self._sig_report.emit(report, DeviceStatus.CONNECTED, "", runner.identity)
        elif str(result.reason).startswith(WRONG_INSTRUMENT):
            self._sig_report.emit(report, DeviceStatus.WRONG_INSTRUMENT, str(result.reason), "")
        else:
            reason = result.reason or result.status.value
            self._sig_report.emit(report, DeviceStatus.FAILED, str(reason), "")

    @QtCore.pyqtSlot(object, object, str, str)
    def _deliver(self, report, status, reason, identity) -> None:
        report(status, reason, identity)

    # --- old-style devices --------------------------------------------------

    def _start_poll(self, name: str, report: Reporter) -> None:
        timeout_s = self._connect_timeout_s(name)
        timer = QtCore.QTimer(self)
        timer.setInterval(self.poll_interval_ms)
        poll = _Poll(timer, time.monotonic() + timeout_s, report, timeout_s)
        self._polls[name] = poll
        timer.timeout.connect(lambda name=name, poll=poll: self._poll(name, poll))
        timer.start()

    def _poll(self, name: str, poll: _Poll) -> None:
        if self._polls.get(name) is not poll:
            return
        try:
            connected = self.manager.device_connected(name)
        except Exception as exc:
            self._stop_poll(name)
            poll.report(DeviceStatus.FAILED, f"connection check failed: {exc}")
            return
        if connected:
            self._stop_poll(name)
            poll.report(DeviceStatus.CONNECTED_NOT_VERIFIED)
        elif time.monotonic() >= poll.deadline:
            self._stop_poll(name)
            poll.report(DeviceStatus.FAILED, f"not connected within {poll.timeout_s:g} s")

    def _stop_poll(self, name: str) -> None:
        poll = self._polls.pop(name, None)
        if poll is not None:
            poll.timer.stop()
            poll.timer.deleteLater()

    def _connect_timeout_s(self, name: str) -> float:
        entry = self._entries.get(name)
        timeout_ms = 10_000
        if entry is not None:
            registry = getattr(self.manager, "_registry", None)
            if registry is not None:
                timeout_ms = registry.registration(entry.driver).connect_timeout_ms
        return timeout_ms / 1000.0

    # --- building -----------------------------------------------------------

    def _has_record(self, name: str) -> bool:
        return any(record.device_id == name for record in self.manager.snapshot().records)

    def _forget_instance(self, name: str) -> None:
        self._builds.pop(name, None)
        self._runner_seen.pop(name, None)
        self._probed.pop(name, None)
        self._probes.pop(name, None)
        self._off_at.pop(name, None)

    def _build(self, entry: DeviceEntry) -> None:
        self._forget_instance(entry.name)
        self._build_counter += 1
        self._builds[entry.name] = self._build_counter
        context: Mapping[str, object] = {"device_name": entry.name, "event_bus": self.bus}
        self.manager.build_device(device_config_for(entry), context=context)
        self._entries[entry.name] = entry
        if runner_of(self.manager.device_instance(entry.name)) is None:
            probe = self.manager.connection_probe(entry.name)
            if probe is not None:
                self._probes[entry.name] = probe

    def _rebuild(self, entry: DeviceEntry) -> None:
        report = self.manager.terminate_device(entry.name)
        self._entries.pop(entry.name, None)
        self._forget_instance(entry.name)
        if not report.succeeded:
            raise DeviceLifecycleError(report)
        self._build(entry)
