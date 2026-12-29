from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from functools import wraps
from threading import Event, RLock, get_ident
import time
from types import MappingProxyType
from typing import Callable, Iterable, Mapping
import weakref

from PyQt6 import QtCore

from .models import ChannelFilters, DeviceConfig, ProfileConfig
from .registry import (
    DriverAdapter,
    DriverConfigurationError,
    DriverConstructionError,
    DriverRegistry,
    DriverUnavailableError,
)


class DeviceState(str, Enum):
    """Manager-owned lifecycle state for one configured device."""

    DISABLED = "disabled"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"
    REMOVING = "removing"
    REMOVED = "removed"


class StartupDeviceStatus(str, Enum):
    """One ordered profile-startup outcome suitable for a sanitized UI log."""

    READY = "ready"
    CONNECTED = "connected"
    PENDING = "pending"
    CONNECTION_FAILED = "connection_failed"
    CONSTRUCTION_SKIPPED = "construction_skipped"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class StartupDeviceResult:
    device_id: str
    driver_id: str
    status: StartupDeviceStatus


@dataclass(frozen=True, slots=True)
class StartupReport:
    profile_name: str
    results: tuple[StartupDeviceResult, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "results", tuple(self.results))

    def count(self, status: StartupDeviceStatus) -> int:
        return sum(result.status is status for result in self.results)


@dataclass(frozen=True, slots=True)
class LifecycleFailure:
    device_id: str
    action: str
    error_type: str
    message: str

    @classmethod
    def from_exception(
        cls,
        device_id: str,
        action: str,
        error: Exception,
    ) -> "LifecycleFailure":
        return cls(
            device_id=device_id,
            action=action,
            error_type=type(error).__name__,
            message=str(error),
        )

    def describe(self) -> str:
        detail = f": {self.message}" if self.message else ""
        return (
            f"device '{self.device_id}' {self.action} failed "
            f"({self.error_type}{detail})"
        )


@dataclass(frozen=True, slots=True)
class LifecycleReport:
    operation: str
    failures: tuple[LifecycleFailure, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "failures", tuple(self.failures))

    @property
    def succeeded(self) -> bool:
        return not self.failures

    def __bool__(self) -> bool:
        return self.succeeded


class DeviceManagerError(RuntimeError):
    pass


class DeviceManagerLoadError(DeviceManagerError):
    pass


class DeviceManagerTerminatedError(DeviceManagerError):
    """Raised when a lifecycle call reaches a sealed manager."""


class DeviceManagerThreadError(DeviceManagerError):
    """Raised when UI-owned work runs off the manager's owner thread."""


class DeviceMutationError(DeviceManagerError):
    """Base class for a refused or failed manager lifecycle operation."""


class DeviceMutationHooksError(DeviceMutationError):
    """Raised when teardown is attempted without the UI shutdown hooks."""


class DeviceMutationBusyError(DeviceMutationError):
    def __init__(self, blockers: Iterable[str]) -> None:
        self.blockers = tuple(dict.fromkeys(str(item) for item in blockers if item))
        detail = ", ".join(self.blockers) or "unknown active work"
        super().__init__(f"the device manager requires an idle session: {detail}")


class DeviceHookCallbackError(DeviceMutationError):
    def __init__(
        self,
        operation: str,
        primary_error: Exception | None,
        hook_name: str,
        hook_error: Exception,
    ) -> None:
        self.operation = operation
        self.primary_error = primary_error
        self.hook_name = hook_name
        self.hook_error = hook_error
        prior = (
            f"; primary error: {type(primary_error).__name__}: {primary_error}"
            if primary_error is not None
            else ""
        )
        super().__init__(
            f"manager operation '{operation}' {hook_name} hook failed "
            f"({type(hook_error).__name__}: {hook_error}){prior}"
        )


class DeviceCallRejectedError(DeviceManagerError):
    """Base error for a manager-gated device or session call."""

    def __init__(
        self,
        device_id: str | None,
        reason: str,
        *,
        message: str | None = None,
    ) -> None:
        self.device_id = device_id
        self.reason = reason
        target = f"device '{device_id}'" if device_id is not None else "device session"
        super().__init__(message or f"{target} is unavailable: {reason}")


class StaleDeviceGenerationError(DeviceCallRejectedError):
    def __init__(self, device_id: str | None, expected: int, current: int) -> None:
        self.expected_generation = expected
        self.current_generation = current
        super().__init__(
            device_id,
            f"catalog generation {expected} is stale; current generation is {current}",
        )


class DeviceUnavailableError(DeviceCallRejectedError):
    pass


def _locked_device_message(device_id: str, step: str, reconnect_seen: bool) -> str:
    """The sentence the user reads when a call reaches a device that is
    locked after ``step`` failed (see ``DeviceManager._lock_after_error_locked``).

    ``reconnect_seen`` is False when nothing reports this device's panel
    reconnect to the manager (the old workbook start, or a device without a
    connection probe): then only a restart ends a lock that needs a reconnect.
    """

    if step == "stop_scan":
        return f"{device_id} had an error when the last scan started. Start the scan again, or " + (
            "click Disconnect on its panel, wait a moment, then Connect."
            if reconnect_seen
            else "close ZMeter and start it again."
        )
    when = {
        "start_scan": "when the last scan ended",
        "force_stop": "when it was stopped",
        "connect": "while connecting",
        "disconnect": "while disconnecting",
    }.get(step, "in its last scan step")
    return f"{device_id} had an error {when}. " + (
        "Click Disconnect on its panel, wait a moment, then Connect."
        if reconnect_seen
        else "Close ZMeter and start it again."
    )


class DeviceLifecycleError(DeviceManagerError):
    """One manager-wide lifecycle operation completed with failures."""

    def __init__(self, report: LifecycleReport) -> None:
        self.report = report
        details = "; ".join(failure.describe() for failure in report.failures)
        super().__init__(f"{report.operation} failed: {details}")


class DeviceStartupError(DeviceManagerError):
    """Startup failed and every already-created adapter was torn down."""

    def __init__(
        self,
        failure: LifecycleFailure,
        cleanup_report: LifecycleReport,
    ) -> None:
        self.failure = failure
        self.cleanup_report = cleanup_report
        details = [failure.describe()]
        details.extend(
            f"rollback: {cleanup_failure.describe()}"
            for cleanup_failure in cleanup_report.failures
        )
        super().__init__("; ".join(details))

    @property
    def failures(self) -> tuple[LifecycleFailure, ...]:
        return (self.failure, *self.cleanup_report.failures)


@dataclass(frozen=True, slots=True)
class DeviceRecordView:
    """Stable immutable view of one mutable manager-owned record."""

    device_id: str
    driver_id: str
    state: DeviceState
    instance: object
    connect_on_start: bool
    setter_filter: tuple[str, ...] | None
    getter_filter: tuple[str, ...] | None
    error: str | None
    generation: int = 0


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    """Ordered, immutable catalog input for one committed generation."""

    profile_name: str
    records: tuple[DeviceRecordView, ...]
    equipment: Mapping[str, object]
    setter_filters: Mapping[str, tuple[str, ...] | None]
    getter_filters: Mapping[str, tuple[str, ...] | None]
    generation: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "records", tuple(self.records))
        object.__setattr__(self, "generation", int(self.generation))
        object.__setattr__(
            self,
            "equipment",
            MappingProxyType(dict(self.equipment)),
        )
        object.__setattr__(
            self,
            "setter_filters",
            MappingProxyType(dict(self.setter_filters)),
        )
        object.__setattr__(
            self,
            "getter_filters",
            MappingProxyType(dict(self.getter_filters)),
        )


@dataclass(frozen=True, slots=True)
class DeviceOperationResult:
    operation: str
    device_id: str | None
    base_generation: int
    generation: int
    snapshot: DeviceSnapshot
    error: Exception | None = None
    failures: tuple[LifecycleFailure, ...] = ()
    committed: bool = False
    acknowledged: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "failures", tuple(self.failures))

    @property
    def succeeded(self) -> bool:
        return (
            self.error is None
            and not self.failures
            and self.committed
            and self.acknowledged
        )

    def raise_for_error(self) -> "DeviceOperationResult":
        if self.error is not None:
            raise self.error
        if self.failures:
            raise DeviceLifecycleError(
                LifecycleReport(self.operation, self.failures)
            )
        return self


class DeviceOperation(QtCore.QObject):
    """Qt-safe completion handle for one nonblocking manager operation."""

    sig_finished = QtCore.pyqtSignal(object)

    def __init__(
        self,
        operation_id: int,
        operation: str,
        device_id: str | None,
        parent: QtCore.QObject,
    ) -> None:
        super().__init__(parent)
        self.operation_id = operation_id
        self.operation_nonce = object()
        self.operation = operation
        self.device_id = device_id
        self._done_event = Event()
        self._result: DeviceOperationResult | None = None

    @property
    def done(self) -> bool:
        return self._done_event.is_set()

    @property
    def result(self) -> DeviceOperationResult | None:
        return self._result

    def wait(self, timeout: float | None = None) -> DeviceOperationResult:
        if (
            not self._done_event.is_set()
            and QtCore.QThread.currentThread() is self.thread()
        ):
            raise DeviceManagerThreadError(
                "an unfinished device operation cannot be waited from its UI "
                "owner thread; observe sig_finished or keep processing events"
            )
        if not self._done_event.wait(timeout):
            raise TimeoutError(
                f"operation '{self.operation}' did not finish within {timeout} seconds"
            )
        assert self._result is not None
        return self._result

    def _finish(self, result: DeviceOperationResult) -> None:
        if self._done_event.is_set():
            return
        self._result = result
        self._done_event.set()
        self.sig_finished.emit(result)


class DeviceActivityReservation:
    """Explicit activity token; shutdown waits until it is released."""

    def __init__(
        self,
        manager: "DeviceManager",
        reservation_id: int,
        kind: str,
        description: str,
    ) -> None:
        self._manager_ref = weakref.ref(manager)
        self.reservation_id = reservation_id
        self.kind = kind
        self.description = description
        self._released = False
        self._release_lock = RLock()

    @property
    def released(self) -> bool:
        with self._release_lock:
            return self._released

    def release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
        manager = self._manager_ref()
        if manager is not None:
            manager._release_activity(self.reservation_id)

    def __enter__(self) -> "DeviceActivityReservation":
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.release()


class DeviceShutdownReservation:
    """Owner-thread token that closes admission before workers are quiesced."""

    def __init__(self, manager: "DeviceManager", nonce: object) -> None:
        self._manager_ref = weakref.ref(manager)
        self._nonce = nonce
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        manager = self._manager_ref()
        if manager is not None:
            manager._release_shutdown_reservation(self)
        self._released = True


@dataclass(slots=True)
class _DeviceRecord:
    config: DeviceConfig
    adapter: DriverAdapter
    state: DeviceState = DeviceState.DISCONNECTED
    error: str | None = None
    in_flight: int = 0
    removing: bool = False
    delete_scheduled: bool = False
    delete_error: Exception | None = None
    ownership_order: int = 0
    # The step whose failure locked a live device ("stop_scan", "start_scan",
    # "force_stop", "connect" or "disconnect") and the state it had before;
    # None when it is not locked. A failed teardown also leaves the error
    # state but never sets this.
    locked_after: str | None = None
    state_before_lock: DeviceState = DeviceState.DISCONNECTED
    # When the lock was set (time.monotonic()), and whether the device has
    # been seen not connected since then (``device_disconnected``): only a
    # connect after that ends the lock.
    locked_at: float = 0.0
    disconnect_seen: bool = False


@dataclass(frozen=True, slots=True)
class _WorkerOutcome:
    phase: str
    failures: tuple[LifecycleFailure, ...] = ()
    terminate_attempted: bool = False


@dataclass(slots=True)
class _AsyncTeardownContext:
    operation: DeviceOperation
    base_generation: int
    records: tuple[_DeviceRecord, ...]
    failures: list[LifecycleFailure]
    previous_public_state: tuple[tuple[DeviceState, str | None, bool], ...]
    next_terminate_index: int = 0
    preamble_complete: bool = False


@dataclass(frozen=True, slots=True)
class _WorkerEnvelope:
    operation_id: int
    payload: object


class _LifecycleWorker(QtCore.QObject):
    finished = QtCore.pyqtSignal(object)

    def __init__(self, operation_id: int, callback: Callable[[], object]) -> None:
        super().__init__()
        self._operation_id = operation_id
        self._callback = callback

    @QtCore.pyqtSlot()
    def run(self) -> None:
        try:
            payload = self._callback()
        except Exception as exc:
            payload = exc
        self.finished.emit(_WorkerEnvelope(self._operation_id, payload))


BlockersHook = Callable[[], Iterable[str]]
SealHook = Callable[[DeviceOperation], None]
UnsealHook = Callable[[DeviceOperationResult], None]


class DeviceManager(QtCore.QObject):
    """Own device instances, gated calls, scan lifecycle and teardown.

    There is no runtime remove (ADR 005): a profile's list is fixed once it
    loads, and a Device Manager start only adds devices after Enter ZMeter
    (``build_device``), while the manager is idle. The only manager operation is the final
    teardown, which runs its slow driver callbacks on worker threads.
    """

    sig_operation_started = QtCore.pyqtSignal(object)
    sig_operation_finished = QtCore.pyqtSignal(object)
    _sig_worker_thread_stopped = QtCore.pyqtSignal(int)

    def __init__(self, registry: DriverRegistry, runtime_services: object) -> None:
        super().__init__()
        self._registry = registry
        self._runtime_services = runtime_services
        self._lock = RLock()
        self._records: dict[str, _DeviceRecord] = {}
        self._profile_name = ""
        self._startup_results: tuple[StartupDeviceResult, ...] = ()
        self._startup_connections_requested = False
        self._generation = 0
        self._load_attempted = False
        self._loaded = False
        # Device Manager start (ADR 005): devices are built one at a time with
        # build_device() instead of load_profile(), until freeze().
        self._per_device = False
        self._frozen = False
        self._panel_watch = False
        self._teardown_report: LifecycleReport | None = None
        self._teardown_in_progress = False
        self._teardown_operation: DeviceOperation | None = None
        self._shutdown_intent = False
        self._shutdown_nonce: object | None = None
        self._owner_thread_id = get_ident()

        self._blockers_hook: BlockersHook | None = None
        self._seal_hook: SealHook | None = None
        self._unseal_hook: UnsealHook | None = None

        self._operation_active = False
        self._active_operation: _AsyncTeardownContext | None = None
        self._next_operation_id = 1
        self._session_calls = 0
        self._device_calls = 0
        # Bulk lifecycle calls (stop/start/force stop) whose device callbacks
        # are running. They run without ``_lock`` (see ``_run_bulk``), so this
        # count is what keeps teardown and disconnect out while they run.
        self._lifecycle_calls = 0
        self._activities: dict[int, tuple[str, str]] = {}
        self._next_activity_id = 1
        self._next_record_order = 1
        self._next_worker_id = 1
        self._worker_threads: dict[int, tuple[QtCore.QThread, _LifecycleWorker]] = {}
        self._worker_results: dict[int, _WorkerEnvelope] = {}
        self._sig_worker_thread_stopped.connect(
            self._worker_thread_finished,
            QtCore.Qt.ConnectionType.QueuedConnection,
        )

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._loaded

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def catalog_generation(self) -> int:
        return self.generation

    @property
    def operation_in_progress(self) -> bool:
        """True while the final teardown runs."""

        with self._lock:
            return self._operation_active or self._teardown_in_progress

    @property
    def shutdown_started(self) -> bool:
        with self._lock:
            return self._shutdown_intent or self._teardown_in_progress

    @property
    def teardown_report(self) -> LifecycleReport | None:
        with self._lock:
            return self._teardown_report

    @property
    def frozen(self) -> bool:
        """True after Enter ZMeter: devices are only added."""
        with self._lock:
            return self._frozen

    @property
    def startup_report(self) -> StartupReport:
        with self._lock:
            return StartupReport(self._profile_name, self._startup_results)

    def set_shutdown_hooks(
        self,
        blockers: BlockersHook,
        seal: SealHook,
        unseal: UnsealHook,
    ) -> None:
        """Install the UI boundary that the final teardown runs inside.

        ``blockers`` lists UI work that must finish first, ``seal`` disables
        the UI before the teardown starts and ``unseal`` receives the result.
        """

        self._require_owner_thread("set_shutdown_hooks")
        callbacks = (blockers, seal, unseal)
        if not all(callable(callback) for callback in callbacks):
            raise TypeError("shutdown blockers, seal, and unseal hooks must be callable")
        with self._lock:
            if self._operation_active or self._teardown_in_progress:
                raise DeviceMutationBusyError(("manager operation in progress",))
            self._blockers_hook = blockers
            self._seal_hook = seal
            self._unseal_hook = unseal

    def load_profile(self, profile: ProfileConfig) -> DeviceSnapshot:
        """Construct enabled entries once, skipping independent device failures."""

        self._require_owner_thread("load_profile")
        with self._lock:
            if self._load_attempted or self._teardown_report is not None:
                raise DeviceManagerLoadError(
                    "a DeviceManager accepts exactly one profile load attempt"
                )
            self._load_attempted = True
            self._profile_name = profile.profile
            startup_results: list[StartupDeviceResult] = []

            duplicate = self._first_duplicate_id(profile)
            if duplicate is not None:
                failure = LifecycleFailure(
                    duplicate,
                    "profile validation",
                    "DuplicateDeviceId",
                    "configured device IDs must be unique",
                )
                cleanup = LifecycleReport("startup_rollback")
                self._teardown_report = cleanup
                raise DeviceStartupError(failure, cleanup)

            # Profile parsing normally proves every driver ID before the
            # manager is created. Repeat that invariant check up front for
            # direct ProfileConfig callers so a fatal unknown ID cannot appear
            # after earlier widgets have already been constructed.
            for config in profile.devices:
                self._registry.registration(config.driver)

            for config in profile.devices:
                if not config.enabled:
                    startup_results.append(
                        StartupDeviceResult(
                            config.id,
                            config.driver,
                            StartupDeviceStatus.DISABLED,
                        )
                    )
                    continue
                try:
                    adapter = self._registry.create(
                        config,
                        self._runtime_services,
                        context={"device_name": config.id},
                    )
                except (
                    DriverConfigurationError,
                    DriverConstructionError,
                    DriverUnavailableError,
                ):
                    startup_results.append(
                        StartupDeviceResult(
                            config.id,
                            config.driver,
                            StartupDeviceStatus.CONSTRUCTION_SKIPPED,
                        )
                    )
                    continue

                record = _DeviceRecord(
                    config=config,
                    adapter=adapter,
                    ownership_order=self._take_record_order_locked(),
                )
                self._records[config.id] = record
                startup_results.append(
                    StartupDeviceResult(
                        config.id,
                        config.driver,
                        StartupDeviceStatus.READY,
                    )
                )

            self._startup_results = tuple(startup_results)
            self._generation += 1
            self._loaded = True
            return self._snapshot_locked()

    def request_startup_connections(self) -> StartupReport:
        """Issue each opted-in profile connection once without rolling back.

        The method runs on the manager's owner/UI thread. Synchronous failures
        are recorded and later requests still run; asynchronous callbacks return
        ``None`` and remain owned by their existing device panels.
        """

        self._require_owner_thread("request_startup_connections")
        with self._lock:
            self._require_loaded_locked("request startup connections")
            if self._startup_connections_requested:
                raise DeviceManagerLoadError(
                    "profile startup connections may be requested only once"
                )
            if self._shutdown_intent or self._teardown_in_progress:
                raise DeviceManagerTerminatedError(
                    "profile startup connections cannot begin during shutdown"
                )
            self._startup_connections_requested = True
            records = tuple(self._records.values())

        for record in records:
            if not record.config.connect_on_start:
                continue
            try:
                result = record.adapter.startup_connect()
                if result is True:
                    if (
                        record.adapter.registration.is_connected is not None
                        and not record.adapter.connected()
                    ):
                        raise RuntimeError(
                            "startup connection reported success without a "
                            "connected device"
                        )
                    status = StartupDeviceStatus.CONNECTED
                    with self._lock:
                        record.state = DeviceState.CONNECTED
                        record.error = None
                elif result is None:
                    status = StartupDeviceStatus.PENDING
                elif result is False:
                    raise RuntimeError(
                        "startup connection callback reported an immediate failure"
                    )
                else:
                    raise TypeError(
                        "startup connection callback must return True, False, or None; "
                        f"received {result!r}"
                    )
            except Exception:
                self._replace_startup_result(
                    record.config.id,
                    StartupDeviceStatus.CONNECTION_FAILED,
                )
                continue

            self._replace_startup_result(record.config.id, status)

        return self.startup_report

    def _replace_startup_result(
        self,
        device_id: str,
        status: StartupDeviceStatus,
    ) -> None:
        with self._lock:
            updated = []
            for result in self._startup_results:
                if result.device_id != device_id:
                    updated.append(result)
                    continue
                updated.append(
                    StartupDeviceResult(
                        result.device_id,
                        result.driver_id,
                        status,
                    )
                )
            self._startup_results = tuple(updated)

    def snapshot(self) -> DeviceSnapshot:
        with self._lock:
            return self._snapshot_locked()

    # --- Device Manager start: one device at a time (ADR 005) ---------------
    #
    # The Session (zcore/session.py) drives these through
    # core/device_management/session_host.py. After freeze() (Enter ZMeter)
    # build_device and set_scan_filters need an idle manager, and
    # terminate_device only undoes a build; connect_device and
    # disconnect_device stay allowed. The workbook start does not use them.

    def build_device(
        self,
        config: DeviceConfig,
        *,
        context: Mapping[str, object] | None = None,
    ) -> DeviceRecordView:
        """Construct one device (panel and logic); opens no connection.

        Raises the registry's error if the device cannot be built; nothing
        is kept then. ``context`` goes to registrations that accept it (the
        declarative bridge: ``device_name`` and ``event_bus``).
        """

        self._require_owner_thread("build_device")
        with self._lock:
            self._require_list_editable_locked("build_device")
            self._require_idle_after_freeze_locked()
            if config.id in self._records:
                raise DeviceManagerError(f"device '{config.id}' already exists")
            if not self._per_device:
                self._per_device = True
                self._load_attempted = True
                self._loaded = True
                self._generation = max(self._generation, 1)
        adapter = self._registry.create(
            config,
            self._runtime_services,
            context=context,
        )
        with self._lock:
            record = _DeviceRecord(
                config=config,
                adapter=adapter,
                ownership_order=self._take_record_order_locked(),
            )
            self._records[config.id] = record
            return self._snapshot_locked().records[
                tuple(self._records).index(config.id)
            ]

    def terminate_device(self, device_id: str, *, undo_build: bool = False) -> LifecycleReport:
        """Force stop, stop, terminate and close one device and forget it.

        Runs on the owner thread, like the synchronous ``teardown_all``. The
        record is dropped even when a step fails; the report names the
        failures, and a widget whose termination failed is not deleted.
        After ``freeze()`` refused, except with ``undo_build``: the device was
        built just now and its channels could not be published.
        """

        self._require_owner_thread("terminate_device")
        with self._lock:
            self._require_list_editable_locked("terminate_device")
            if self._frozen and not undo_build:
                raise DeviceManagerError(
                    "devices can only be added after Enter ZMeter; 'terminate_device' is refused"
                )
            record = self._records.get(device_id)
            if record is None:
                raise DeviceManagerError(f"device '{device_id}' does not exist")
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)
        report = self._teardown_records(
            (record,),
            operation="terminate_device",
            skip_known_disconnected_stop=True,
        )
        with self._lock:
            if self._records.get(device_id) is record:
                del self._records[device_id]
        return report

    def connect_device(self, device_id: str) -> bool | None:
        """Request one device's connection with its startup callback.

        Returns ``True`` when the callback confirmed the connection and
        ``None`` when it was accepted and is still in progress (poll
        ``device_connected``). Raises when it failed at once. Allowed after
        ``freeze()``.
        """

        self._require_owner_thread("connect_device")
        with self._lock:
            self._require_calls_available_locked(device_id)
            record = self._require_record_locked(device_id)
        try:
            result = record.adapter.startup_connect()
        except Exception as exc:
            with self._lock:
                self._lock_after_error_locked(
                    record, "connect", f"{type(exc).__name__}: {exc}"
                )
            raise
        if result is False:
            with self._lock:
                # A locked device stays locked: nothing was connected.
                if record.locked_after is None:
                    record.state = DeviceState.DISCONNECTED
            raise RuntimeError("the connection callback reported an immediate failure")
        if result is not True and result is not None:
            raise TypeError(
                "startup connection callback must return True, False, or None; "
                f"received {result!r}"
            )
        with self._lock:
            record.error = None
            record.locked_after = None
            record.state = (
                DeviceState.CONNECTED if result is True else DeviceState.CONNECTING
            )
        return result

    def disconnect_device(self, device_id: str) -> None:
        """Disconnect one device on the owner thread. Refused while a scan,
        the queue, a router request or a device call is active."""

        self._require_owner_thread("disconnect_device")
        with self._lock:
            self._require_calls_available_locked(device_id)
            record = self._require_record_locked(device_id)
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)
        try:
            record.adapter.disconnect()
        except Exception as exc:
            with self._lock:
                self._lock_after_error_locked(
                    record, "disconnect", f"{type(exc).__name__}: {exc}"
                )
            raise
        with self._lock:
            record.state = DeviceState.DISCONNECTED
            record.error = None
            record.locked_after = None

    def device_connected(self, device_id: str) -> bool:
        """The device's ``is_connected`` probe (False when it has none).

        The session host calls this when it has seen a connect: while it
        polls a connect it started, and when a device was connected from its
        own panel. So a connected answer is recorded: a device held as
        connecting becomes connected, and a device locked after an error
        (``_lock_after_error_locked``) becomes usable again if it was seen
        not connected after the lock (``device_disconnected``). A connect
        that is older than the lock does not end it.
        """

        with self._lock:
            record = self._require_record_locked(device_id)
        if record.adapter.registration.is_connected is None:
            return False
        connected = bool(record.adapter.connected())
        with self._lock:
            if connected and record.state is DeviceState.CONNECTING:
                record.state = DeviceState.CONNECTED
            elif connected and record.disconnect_seen:
                self._unlock_after_error_locked(record, DeviceState.CONNECTED)
        return connected

    def device_disconnected(self, device_id: str, seen_at: float | None = None) -> None:
        """Record that the device was seen not connected at ``seen_at``
        (``time.monotonic()``; now when None).

        The session host's panel watch calls this. For a device locked after
        an error it is the first half of the reconnect that ends the lock,
        and it counts only when it is later than the lock: a report that was
        still on its way when the device was locked changes nothing.
        """

        with self._lock:
            record = self._require_record_locked(device_id)
            if record.locked_after is not None and (
                seen_at is None or seen_at > record.locked_at
            ):
                record.disconnect_seen = True

    def set_panel_watch(self, watching: bool) -> None:
        """Whether something reports panel connects and disconnects to the
        manager (the session host's panel watch). Without it nothing can end
        a lock that needs a reconnect, and the refusal says to restart."""

        with self._lock:
            self._panel_watch = bool(watching)

    def connection_probe(self, device_id: str) -> Callable[[], bool] | None:
        """The device's ``is_connected`` probe as a callable that does not
        use the manager's lock; None when the device has no probe.

        For a caller that polls on the GUI thread (the Session host's panel
        watch): take it once when the device is built and drop it when the
        device is terminated. Unlike ``device_connected`` it does not record
        the connection in the manager."""

        with self._lock:
            adapter = self._require_record_locked(device_id).adapter
        if adapter.registration.is_connected is None:
            return None
        return lambda: bool(adapter.connected())

    def device_instance(self, device_id: str) -> object:
        with self._lock:
            return self._require_record_locked(device_id).adapter.instance

    def set_scan_filters(
        self,
        device_id: str,
        setters: tuple[str, ...] | None,
        getters: tuple[str, ...] | None,
    ) -> None:
        """Change one device's scan channel filters (the "Use in scans"
        ticks) without rebuilding it. The caller replaces the channel catalog
        afterwards."""

        self._require_owner_thread("set_scan_filters")
        with self._lock:
            self._require_list_editable_locked("set_scan_filters")
            self._require_idle_after_freeze_locked()
            record = self._records.get(device_id)
            if record is None:
                raise DeviceManagerError(f"device '{device_id}' does not exist")
            record.config = replace(
                record.config,
                scan_channels=ChannelFilters(setters=setters, getters=getters),
            )

    def freeze(self, order: Iterable[str] = ()) -> None:
        """Enter ZMeter: from now on devices are only added, until the final
        teardown. ``order`` is the device list's order: snapshots, and with
        them the main window's buttons and channel menus, follow it. A device
        that it does not name comes last. The teardown order stays the order
        in which the devices were built."""

        self._require_owner_thread("freeze")
        with self._lock:
            names = [name for name in dict.fromkeys(order) if name in self._records]
            names += [name for name in self._records if name not in names]
            self._records = {name: self._records[name] for name in names}
            self._frozen = True

    def _require_list_editable_locked(self, operation: str) -> None:
        if self._teardown_report is not None or self._teardown_in_progress:
            raise DeviceManagerTerminatedError(
                f"manager cannot run '{operation}' during or after teardown"
            )
        if self._shutdown_intent:
            raise DeviceMutationBusyError(("application shutdown is reserved",))
        if self._load_attempted and not self._per_device:
            raise DeviceManagerLoadError(
                f"'{operation}' is for the Device Manager start, not a profile load"
            )

    def _require_idle_after_freeze_locked(self) -> None:
        if self._frozen:
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)

    def _require_record_locked(self, device_id: str) -> _DeviceRecord:
        record = self._records.get(device_id)
        if record is None:
            raise DeviceManagerError(f"device '{device_id}' does not exist")
        return record

    def operation_blockers(self) -> tuple[str, ...]:
        """Return manager-owned blockers without invoking UI hooks."""

        with self._lock:
            blockers: list[str] = []
            if self._teardown_in_progress:
                blockers.append("device teardown in progress")
            blockers.extend(self._manager_idle_blockers_locked())
            return tuple(blockers)

    def reserve_activity(
        self,
        kind: str,
        description: str | None = None,
    ) -> DeviceActivityReservation:
        kind = str(kind).strip()
        if not kind:
            raise ValueError("activity kind must not be empty")
        description = str(description or kind).strip() or kind
        with self._lock:
            self._require_calls_available_locked(None)
            reservation_id = self._next_activity_id
            self._next_activity_id += 1
            self._activities[reservation_id] = (kind, description)
        return DeviceActivityReservation(self, reservation_id, kind, description)

    def begin_scan_activity(
        self,
        description: str | None = None,
    ) -> DeviceActivityReservation:
        return self.reserve_activity("scan", description or "scan execution")

    def _release_activity(self, reservation_id: int) -> None:
        with self._lock:
            self._activities.pop(reservation_id, None)

    @contextmanager
    def session_call(self, expected_generation: int | None = None):
        """Lease the whole current catalog for one router/session request."""

        with self._lock:
            self._require_calls_available_locked(None)
            if (
                expected_generation is not None
                and int(expected_generation) != self._generation
            ):
                raise StaleDeviceGenerationError(
                    None,
                    int(expected_generation),
                    self._generation,
                )
            self._session_calls += 1
            leased_snapshot = self._snapshot_locked()
        try:
            yield leased_snapshot
        finally:
            with self._lock:
                self._session_calls -= 1

    def bind_call(
        self,
        device_id: str,
        generation: int,
        callback: Callable,
    ) -> Callable:
        if not callable(callback):
            raise TypeError("manager-bound device callback must be callable")

        @wraps(callback)
        def guarded(*args, **kwargs):
            return self.invoke(device_id, generation, callback, *args, **kwargs)

        return guarded

    def invoke(
        self,
        device_id: str,
        generation: int,
        callback: Callable,
        *args,
        **kwargs,
    ):
        with self._lock:
            self._require_calls_available_locked(device_id)
            record = self._records.get(device_id)
            if (
                record is None
                or record.removing
                or record.state in (DeviceState.REMOVING, DeviceState.REMOVED)
                # The error state without a lock is a failed teardown.
                or (record.state is DeviceState.ERROR and record.locked_after is None)
            ):
                raise DeviceUnavailableError(device_id, "removed or being removed")
            if record.state is DeviceState.ERROR:
                raise DeviceUnavailableError(
                    device_id,
                    f"locked after a failed {record.locked_after}",
                    message=_locked_device_message(
                        device_id,
                        record.locked_after,
                        self._panel_watch
                        and record.adapter.registration.is_connected is not None,
                    ),
                )
            # Devices are never removed one by one after load, so every record
            # shares the one catalog generation; a binding made before the
            # teardown is stale.
            if int(generation) != self._generation:
                raise StaleDeviceGenerationError(
                    device_id,
                    int(generation),
                    self._generation,
                )
            record.in_flight += 1
            self._device_calls += 1
        try:
            return callback(*args, **kwargs)
        finally:
            with self._lock:
                record.in_flight -= 1
                self._device_calls -= 1

    def stop_for_scan(
        self,
        device_ids: Iterable[str] | None = None,
    ) -> LifecycleReport:
        return self._run_bulk(
            "stop_for_scan",
            "stop scan activity",
            "stop_scan",
            device_ids=device_ids,
        )

    def start_after_scan(
        self,
        device_ids: Iterable[str] | None = None,
    ) -> LifecycleReport:
        with self._lock:
            if self._shutdown_intent or self._teardown_in_progress:
                return LifecycleReport("start_after_scan")
        return self._run_bulk(
            "start_after_scan",
            "start scan activity",
            "start_scan",
            device_ids=device_ids,
        )

    def force_stop_all(self) -> LifecycleReport:
        return self._run_bulk("force_stop_all", "force stop", "force_stop")

    def force_stop_for_scan(self, device_ids: Iterable[str]) -> LifecycleReport:
        return self._run_bulk(
            "force_stop_for_scan",
            "force stop",
            "force_stop",
            device_ids=device_ids,
        )

    def begin_shutdown(self) -> DeviceShutdownReservation:
        """Atomically close admission before the UI quiesces an active scan."""

        self._require_owner_thread("begin_shutdown")
        with self._lock:
            self._require_loaded_locked("begin_shutdown")
            if self._operation_active or self._teardown_in_progress:
                raise DeviceMutationBusyError(("manager operation in progress",))
            if self._shutdown_intent:
                raise DeviceMutationBusyError(("application shutdown is reserved",))

            blockers = [
                f"{kind} activity: {description}"
                for kind, description in self._activities.values()
                if kind not in {"scan", "queue"}
            ]
            if self._session_calls:
                blockers.append(f"{self._session_calls} in-flight session call(s)")
            if self._device_calls:
                blockers.append(f"{self._device_calls} in-flight device call(s)")
            if blockers:
                raise DeviceMutationBusyError(blockers)

        busy_blockers = self._device_busy_blockers()
        if busy_blockers:
            raise DeviceMutationBusyError(busy_blockers)

        with self._lock:
            self._require_loaded_locked("begin_shutdown")
            if self._operation_active or self._teardown_in_progress:
                raise DeviceMutationBusyError(("manager operation in progress",))
            if self._shutdown_intent:
                raise DeviceMutationBusyError(("application shutdown is reserved",))
            blockers = [
                f"{kind} activity: {description}"
                for kind, description in self._activities.values()
                if kind not in {"scan", "queue"}
            ]
            if self._session_calls:
                blockers.append(f"{self._session_calls} in-flight session call(s)")
            if self._device_calls:
                blockers.append(f"{self._device_calls} in-flight device call(s)")
            if blockers:
                raise DeviceMutationBusyError(blockers)
            nonce = object()
            self._shutdown_intent = True
            self._shutdown_nonce = nonce
        return DeviceShutdownReservation(self, nonce)

    def _release_shutdown_reservation(
        self,
        reservation: DeviceShutdownReservation,
    ) -> None:
        self._require_owner_thread("release shutdown reservation")
        with self._lock:
            if reservation._nonce is not self._shutdown_nonce:
                return
            if self._teardown_in_progress or self._teardown_report is not None:
                return
            self._shutdown_intent = False
            self._shutdown_nonce = None

    def teardown_all_async(
        self,
        guard: DeviceShutdownReservation | None = None,
    ) -> DeviceOperation:
        """Begin ordered final teardown without slow owner-thread callbacks."""

        self._require_owner_thread("teardown_all_async")
        with self._lock:
            if self._teardown_operation is not None:
                return self._teardown_operation
            if self._teardown_report is not None:
                operation = self._new_operation_locked("teardown_all", None)
                self._teardown_operation = operation
                result = DeviceOperationResult(
                    operation="teardown_all",
                    device_id=None,
                    base_generation=self._generation,
                    generation=self._generation,
                    snapshot=self._snapshot_locked(),
                    error=(
                        None
                        if self._teardown_report.succeeded
                        else DeviceLifecycleError(self._teardown_report)
                    ),
                    failures=self._teardown_report.failures,
                    committed=True,
                    acknowledged=True,
                )
                operation._finish(result)
                return operation

        if guard is None:
            self._precheck_teardown()
        else:
            with self._lock:
                if guard.released or guard._nonce is not self._shutdown_nonce:
                    raise DeviceMutationError(
                        "teardown requires the current active shutdown reservation"
                    )
                if not self._shutdown_intent:
                    raise DeviceMutationError("shutdown reservation is no longer active")
                self._require_loaded_locked("teardown_all_async")
                self._require_shutdown_hooks_locked()
                if self._operation_active or self._teardown_in_progress:
                    raise DeviceMutationBusyError(("manager operation in progress",))
        self._check_external_blockers()
        with self._lock:
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)
            self._operation_active = True
            self._load_attempted = True
            operation = self._new_operation_locked("teardown_all", None)
            self._teardown_operation = operation
        if not self._seal_operation(operation):
            return operation

        try:
            self._check_external_blockers()
            with self._lock:
                blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)
            busy_blockers = self._device_busy_blockers()
            if busy_blockers:
                raise DeviceMutationBusyError(busy_blockers)
        except Exception as exc:
            self._finish_uncommitted_operation(operation, exc)
            return operation

        with self._lock:
            self._teardown_in_progress = True
            ordered_records = self._ordered_teardown_records_locked()
            previous_public_state = tuple(
                (record.state, record.error, record.removing)
                for record in ordered_records
            )
            for record in ordered_records:
                record.removing = True
                record.state = DeviceState.REMOVING
            context = _AsyncTeardownContext(
                operation=operation,
                base_generation=self._generation,
                records=ordered_records,
                failures=[],
                previous_public_state=previous_public_state,
            )
            self._active_operation = context
        self.sig_operation_started.emit(operation)
        if not ordered_records:
            self._finalize_async_teardown(context)
            return operation
        self._dispatch_worker(
            operation,
            lambda: self._worker_teardown_preamble(ordered_records),
        )
        return operation

    def teardown_all(self) -> LifecycleReport:
        """Synchronous compatibility fallback; normal UI close uses async."""

        with self._lock:
            if self._teardown_report is not None:
                return self._teardown_report
            self._require_owner_thread("teardown_all")
            if self._operation_active or self._teardown_in_progress:
                raise DeviceMutationBusyError(("manager operation in progress",))
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)
            self._teardown_in_progress = True
            self._load_attempted = True
            records = self._ordered_teardown_records_locked()
            report = self._teardown_records(
                records,
                operation="teardown_all",
                skip_known_disconnected_stop=True,
            )
            self._teardown_report = report
            self._loaded = False
            self._teardown_in_progress = False
            return report

    def _ordered_teardown_records_locked(self) -> tuple[_DeviceRecord, ...]:
        return tuple(
            sorted(self._records.values(), key=lambda record: record.ownership_order)
        )

    def _take_record_order_locked(self) -> int:
        order = self._next_record_order
        self._next_record_order += 1
        return order

    def _require_owner_thread(self, operation: str) -> None:
        if get_ident() != self._owner_thread_id:
            raise DeviceManagerThreadError(
                f"manager '{operation}' must run on the thread that created it"
            )

    def _require_loaded_locked(self, operation: str) -> None:
        if self._teardown_report is not None or self._teardown_in_progress:
            raise DeviceManagerTerminatedError(
                f"manager cannot run '{operation}' during or after teardown"
            )
        if not self._loaded:
            raise DeviceManagerLoadError(
                f"manager cannot run '{operation}' before a profile loads"
            )

    def _require_shutdown_hooks_locked(self) -> None:
        callbacks = (self._blockers_hook, self._seal_hook, self._unseal_hook)
        if any(callback is None for callback in callbacks):
            raise DeviceMutationHooksError(
                "teardown requires the blockers, seal, and unseal UI hooks"
            )

    def _precheck_teardown(self) -> None:
        with self._lock:
            self._require_loaded_locked("teardown_all_async")
            self._require_shutdown_hooks_locked()
            if self._shutdown_intent:
                raise DeviceMutationBusyError(("application shutdown is reserved",))
            if self._operation_active or self._teardown_in_progress:
                raise DeviceMutationBusyError(("manager operation in progress",))
            blockers = self._manager_idle_blockers_locked()
            if blockers:
                raise DeviceMutationBusyError(blockers)

    def _manager_idle_blockers_locked(self) -> tuple[str, ...]:
        blockers: list[str] = []
        if self._session_calls:
            blockers.append(f"{self._session_calls} in-flight session call(s)")
        if self._device_calls:
            blockers.append(f"{self._device_calls} in-flight device call(s)")
        if self._lifecycle_calls:
            blockers.append(
                f"{self._lifecycle_calls} in-flight device lifecycle call(s)"
            )
        blockers.extend(
            f"{kind} activity: {description}"
            for kind, description in self._activities.values()
        )
        return tuple(blockers)

    def _check_external_blockers(self) -> None:
        self._require_owner_thread("teardown preflight")
        with self._lock:
            self._require_shutdown_hooks_locked()
            assert self._blockers_hook is not None
            blockers_hook = self._blockers_hook
        blockers = tuple(blockers_hook())
        if blockers:
            raise DeviceMutationBusyError(blockers)

    def _new_operation_locked(
        self,
        operation: str,
        device_id: str | None,
    ) -> DeviceOperation:
        operation_id = self._next_operation_id
        self._next_operation_id += 1
        return DeviceOperation(operation_id, operation, device_id, self)

    def _seal_operation(self, operation: DeviceOperation) -> bool:
        self._require_owner_thread("seal manager operation")
        with self._lock:
            self._require_shutdown_hooks_locked()
            assert self._seal_hook is not None
            seal_hook = self._seal_hook
        try:
            seal_hook(operation)
        except Exception as exc:
            self._finish_uncommitted_operation(operation, exc)
            return False
        return True

    def _device_busy_blockers(self) -> tuple[str, ...]:
        """Probe reviewed device busy callbacks at the final dispatch boundary."""

        blockers = []
        with self._lock:
            records = tuple(self._records.items())
        for device_id, record in records:
            if record.adapter.terminated:
                continue
            try:
                if record.adapter.busy():
                    blockers.append(f"device '{device_id}' reports active work")
            except Exception as exc:
                blockers.append(
                    f"device '{device_id}' busy probe failed "
                    f"({type(exc).__name__}: {exc})"
                )
        return tuple(blockers)

    def _dispatch_worker(
        self,
        operation: DeviceOperation,
        callback: Callable[[], object],
    ) -> None:
        self._require_owner_thread("dispatch lifecycle worker")
        worker_id = self._next_worker_id
        self._next_worker_id += 1
        thread: QtCore.QThread | None = None
        worker: _LifecycleWorker | None = None
        cleanup_errors: list[Exception] = []
        try:
            thread = QtCore.QThread(self)
            worker = _LifecycleWorker(operation.operation_id, callback)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.finished.connect(
                lambda envelope, worker_id=worker_id: self._capture_worker_result(
                    worker_id,
                    envelope,
                ),
                QtCore.Qt.ConnectionType.DirectConnection,
            )
            worker.finished.connect(
                thread.quit,
                QtCore.Qt.ConnectionType.DirectConnection,
            )
            worker.finished.connect(worker.deleteLater)
            thread.finished.connect(
                lambda worker_id=worker_id: self._sig_worker_thread_stopped.emit(
                    worker_id
                )
            )
            self._worker_threads[worker_id] = (thread, worker)
            thread.start()
        except Exception as exc:
            self._worker_threads.pop(worker_id, None)
            self._worker_results.pop(worker_id, None)
            for candidate in (worker, thread):
                if candidate is None:
                    continue
                try:
                    candidate.deleteLater()
                except Exception as cleanup_error:
                    cleanup_errors.append(cleanup_error)
            envelope = _WorkerEnvelope(operation.operation_id, exc)
            if cleanup_errors:
                envelope = self._append_worker_cleanup_failures(
                    envelope,
                    cleanup_errors,
                )
            # Dispatch setup itself is owner-thread work, so completing this
            # failure synchronously cannot run a slow driver callback on the UI.
            self._on_worker_finished(envelope)

    def _capture_worker_result(self, worker_id: int, envelope: object) -> None:
        if not isinstance(envelope, _WorkerEnvelope):
            return
        with self._lock:
            self._worker_results[worker_id] = envelope

    @QtCore.pyqtSlot(int)
    def _worker_thread_finished(self, worker_id: int) -> None:
        pair = self._worker_threads.pop(worker_id, None)
        with self._lock:
            envelope = self._worker_results.pop(worker_id, None)
        cleanup_errors: list[Exception] = []
        if pair is not None:
            try:
                pair[0].deleteLater()
            except Exception as exc:
                cleanup_errors.append(exc)
        if envelope is not None:
            if cleanup_errors:
                envelope = self._append_worker_cleanup_failures(
                    envelope,
                    cleanup_errors,
                )
            self._on_worker_finished(envelope)

    def _append_worker_cleanup_failures(
        self,
        envelope: _WorkerEnvelope,
        errors: Iterable[Exception],
    ) -> _WorkerEnvelope:
        with self._lock:
            active = self._active_operation
            if (
                isinstance(active, _AsyncTeardownContext)
                and active.preamble_complete
                and active.next_terminate_index < len(active.records)
            ):
                device_id = active.records[
                    active.next_terminate_index
                ].config.id
            else:
                device_id = str(getattr(active, "device_id", None) or "manager")
        cleanup_failures = tuple(
            LifecycleFailure.from_exception(
                device_id,
                "worker thread cleanup",
                error,
            )
            for error in errors
        )
        payload = envelope.payload
        if isinstance(payload, _WorkerOutcome):
            payload = _WorkerOutcome(
                payload.phase,
                (*payload.failures, *cleanup_failures),
                payload.terminate_attempted,
            )
        elif isinstance(payload, Exception):
            payload = _WorkerOutcome(
                "worker boundary",
                (
                    LifecycleFailure.from_exception(
                        device_id,
                        "worker execution",
                        payload,
                    ),
                    *cleanup_failures,
                ),
            )
        else:
            payload = _WorkerOutcome(
                "worker boundary",
                cleanup_failures,
            )
        return _WorkerEnvelope(envelope.operation_id, payload)

    @QtCore.pyqtSlot(object)
    def _on_worker_finished(self, envelope: object) -> None:
        self._require_owner_thread("finish lifecycle worker")
        if not isinstance(envelope, _WorkerEnvelope):
            return
        with self._lock:
            active = self._active_operation
        if (
            isinstance(active, _AsyncTeardownContext)
            and active.operation.operation_id == envelope.operation_id
        ):
            self._finish_async_teardown_phase(active, envelope.payload)

    def _close_record(
        self,
        record: _DeviceRecord,
        failures: list[LifecycleFailure],
        *,
        schedule_delete: bool = True,
    ) -> None:
        self._require_owner_thread("close device widget")
        if record.adapter.closed:
            if record.adapter.close_error is not None:
                failures.append(
                    LifecycleFailure.from_exception(
                        record.config.id,
                        "widget close",
                        record.adapter.close_error,
                    )
                )
        else:
            self._call_adapter(record, "widget close", "close", failures)

        instance = record.adapter.instance
        if (
            schedule_delete
            and
            record.adapter.termination_error is None
            and
            record.adapter.close_error is None
            and not record.delete_scheduled
            and isinstance(instance, QtCore.QObject)
        ):
            try:
                instance.deleteLater()
                record.delete_scheduled = True
                record.delete_error = None
            except Exception as exc:
                record.delete_error = exc
                failures.append(
                    LifecycleFailure.from_exception(
                        record.config.id,
                        "widget delete scheduling",
                        exc,
                    )
                )

    def _finish_uncommitted_operation(
        self,
        operation: DeviceOperation,
        error: Exception,
        *,
        failures: Iterable[LifecycleFailure] = (),
    ) -> None:
        with self._lock:
            snapshot = self._snapshot_locked()
        result = DeviceOperationResult(
            operation=operation.operation,
            device_id=operation.device_id,
            base_generation=snapshot.generation,
            generation=snapshot.generation,
            snapshot=snapshot,
            error=error,
            failures=tuple(failures),
            committed=False,
            acknowledged=False,
        )
        self._complete_operation(operation, result)

    def _complete_operation(
        self,
        operation: DeviceOperation,
        result: DeviceOperationResult,
    ) -> None:
        with self._lock:
            unseal_hook = self._unseal_hook
        if unseal_hook is not None:
            try:
                unseal_hook(result)
            except Exception as exc:
                result = DeviceOperationResult(
                    operation=result.operation,
                    device_id=result.device_id,
                    base_generation=result.base_generation,
                    generation=result.generation,
                    snapshot=result.snapshot,
                    error=DeviceHookCallbackError(
                        result.operation,
                        result.error,
                        "unseal",
                        exc,
                    ),
                    failures=result.failures,
                    committed=result.committed,
                    acknowledged=result.acknowledged,
                )
        with self._lock:
            self._operation_active = False
            self._active_operation = None
            if operation.operation == "teardown_all":
                self._teardown_in_progress = False
                if not result.committed:
                    self._teardown_operation = None
        operation._finish(result)
        self.sig_operation_finished.emit(result)

    def _worker_teardown_preamble(
        self,
        records: tuple[_DeviceRecord, ...],
    ) -> _WorkerOutcome:
        failures: list[LifecycleFailure] = []
        for record in records:
            if not record.adapter.terminated:
                self._call_adapter(record, "force stop", "force_stop", failures)
        for record in records:
            if record.adapter.terminated:
                continue
            if not self._is_known_disconnected(record):
                self._call_adapter(
                    record,
                    "stop scan activity",
                    "stop_scan",
                    failures,
                )
        return _WorkerOutcome("teardown preamble", tuple(failures))

    @staticmethod
    def _worker_terminate_one(record: _DeviceRecord) -> _WorkerOutcome:
        failures: list[LifecycleFailure] = []
        DeviceManager._call_termination(record, failures)
        return _WorkerOutcome(
            "teardown termination",
            tuple(failures),
            terminate_attempted=True,
        )

    def _finish_async_teardown_phase(
        self,
        context: _AsyncTeardownContext,
        payload: object,
    ) -> None:
        if isinstance(payload, Exception):
            failure_device_id = "manager"
            if (
                context.preamble_complete
                and context.next_terminate_index < len(context.records)
            ):
                failure_device_id = context.records[
                    context.next_terminate_index
                ].config.id
            payload = _WorkerOutcome(
                "worker boundary",
                (
                    LifecycleFailure.from_exception(
                        failure_device_id,
                        "worker execution",
                        payload,
                    ),
                ),
            )
        if not isinstance(payload, _WorkerOutcome):
            payload = _WorkerOutcome(
                "worker boundary",
                (
                    LifecycleFailure(
                        "manager",
                        "worker execution",
                        "InvalidWorkerResult",
                        repr(payload),
                    ),
                ),
            )
        context.failures.extend(payload.failures)

        if not context.preamble_complete:
            if payload.phase != "teardown preamble":
                self._abort_async_teardown(context)
                return
            context.preamble_complete = True
            context.next_terminate_index = 0
        else:
            index = context.next_terminate_index
            record = context.records[index]
            if payload.terminate_attempted:
                self._close_record(record, context.failures)
            context.next_terminate_index += 1

        if context.next_terminate_index >= len(context.records):
            self._finalize_async_teardown(context)
            return
        record = context.records[context.next_terminate_index]
        self._dispatch_worker(
            context.operation,
            lambda record=record: self._worker_terminate_one(record),
        )

    def _abort_async_teardown(self, context: _AsyncTeardownContext) -> None:
        """Undo admission state when the global force/stop preamble never ran."""

        for record, previous in zip(
            context.records,
            context.previous_public_state,
            strict=True,
        ):
            record.state, record.error, record.removing = previous
        with self._lock:
            self._teardown_in_progress = False
            snapshot = self._snapshot_locked()
        report = LifecycleReport("teardown_all", tuple(context.failures))
        result = DeviceOperationResult(
            operation="teardown_all",
            device_id=None,
            base_generation=context.base_generation,
            generation=snapshot.generation,
            snapshot=snapshot,
            error=DeviceLifecycleError(report),
            failures=report.failures,
            committed=False,
            acknowledged=False,
        )
        self._complete_operation(context.operation, result)

    def _finalize_async_teardown(self, context: _AsyncTeardownContext) -> None:
        failure_ids = {failure.device_id for failure in context.failures}
        for record in context.records:
            record.removing = False
            record.state = (
                DeviceState.ERROR
                if record.config.id in failure_ids
                else DeviceState.REMOVED
            )
        report = LifecycleReport("teardown_all", tuple(context.failures))
        with self._lock:
            self._generation += 1
            self._teardown_report = report
            self._loaded = False
            snapshot = self._snapshot_locked()
        error = None if report.succeeded else DeviceLifecycleError(report)
        result = DeviceOperationResult(
            operation="teardown_all",
            device_id=None,
            base_generation=context.base_generation,
            generation=snapshot.generation,
            snapshot=snapshot,
            error=error,
            failures=report.failures,
            committed=True,
            acknowledged=True,
        )
        self._complete_operation(context.operation, result)

    def _snapshot_locked(self) -> DeviceSnapshot:
        allow_equipment = not (
            self._teardown_in_progress or self._teardown_report is not None
        )
        return self._snapshot_from_records_locked(
            self._records,
            generation=self._generation,
            allow_equipment=allow_equipment,
        )

    def _snapshot_from_records_locked(
        self,
        records: Mapping[str, _DeviceRecord],
        *,
        generation: int,
        state_overrides: Mapping[str, DeviceState] | None = None,
        allow_equipment: bool,
    ) -> DeviceSnapshot:
        state_overrides = state_overrides or {}
        views = tuple(
            DeviceRecordView(
                device_id=device_id,
                driver_id=record.adapter.driver_id,
                state=state_overrides.get(device_id, record.state),
                instance=record.adapter.instance,
                connect_on_start=record.config.connect_on_start,
                setter_filter=record.config.scan_channels.setters,
                getter_filter=record.config.scan_channels.getters,
                error=record.error,
                generation=generation,
            )
            for device_id, record in records.items()
        )
        callable_views = (
            tuple(
                view
                for view in views
                if view.state not in (DeviceState.REMOVING, DeviceState.REMOVED)
            )
            if allow_equipment
            else ()
        )
        return DeviceSnapshot(
            profile_name=self._profile_name,
            records=views,
            equipment={view.device_id: view.instance for view in callable_views},
            setter_filters={
                view.device_id: view.setter_filter for view in callable_views
            },
            getter_filters={
                view.device_id: view.getter_filter for view in callable_views
            },
            generation=generation,
        )

    def _require_calls_available_locked(self, device_id: str | None) -> None:
        if self._teardown_report is not None or self._teardown_in_progress:
            raise DeviceUnavailableError(device_id, "manager teardown has begun")
        if not self._loaded:
            raise DeviceUnavailableError(device_id, "manager profile is not loaded")
        if self._shutdown_intent:
            raise DeviceUnavailableError(device_id, "application shutdown is reserved")
        if self._operation_active:
            raise DeviceUnavailableError(device_id, "device teardown is starting")

    @staticmethod
    def _first_duplicate_id(profile: ProfileConfig) -> str | None:
        seen: set[str] = set()
        for config in profile.devices:
            if config.id in seen:
                return config.id
            seen.add(config.id)
        return None

    def _run_bulk(
        self,
        operation: str,
        action_name: str,
        adapter_method_name: str,
        *,
        device_ids: Iterable[str] | None = None,
    ) -> LifecycleReport:
        """Call one lifecycle callback of every selected device, in order.

        The callbacks run without ``_lock``. A scan boundary calls this from
        a worker thread, and a panel's ``stop_scan``/``start_scan`` may hand
        one step to the GUI thread and wait for it. If ``_lock`` were held
        meanwhile, any GUI-thread use of the manager (a status check, a
        device call) would wait for the worker while the worker waits for
        the GUI thread, and the application would stop responding.

        ``_lock`` only guards the checks and the records' state. While the
        callbacks run, ``_lifecycle_calls`` refuses teardown and disconnect,
        which the held lock used to keep out. Two bulk calls may now overlap;
        the callbacks of one device still run one at a time (its adapter's
        lifecycle lock).
        """

        selected_ids = None if device_ids is None else frozenset(device_ids)
        with self._lock:
            self._require_loaded_locked(operation)
            if self._operation_active:
                raise DeviceMutationBusyError(("device teardown in progress",))
            records = tuple(
                record
                for record in self._records.values()
                if selected_ids is None or record.config.id in selected_ids
            )
            self._lifecycle_calls += 1
        failures: list[LifecycleFailure] = []
        try:
            for record in records:
                before = len(failures)
                self._call_adapter(
                    record,
                    action_name,
                    adapter_method_name,
                    failures,
                )
                if len(failures) != before:
                    with self._lock:
                        self._lock_after_error_locked(
                            record,
                            adapter_method_name,
                            failures[-1].describe(),
                        )
                elif adapter_method_name == "stop_scan":
                    with self._lock:
                        if record.locked_after == "stop_scan":
                            # The scan preparation that failed last time has
                            # now succeeded: the scan may use the device again.
                            self._unlock_after_error_locked(
                                record, record.state_before_lock
                            )
        finally:
            with self._lock:
                self._lifecycle_calls -= 1
        return LifecycleReport(operation, tuple(failures))

    @staticmethod
    def _lock_after_error_locked(
        record: _DeviceRecord,
        step: str,
        error: str,
    ) -> None:
        """Put a live device in the error state because ``step`` failed.

        ``invoke`` refuses every device call from here on and tells the user
        what to do. The lock ends when the device is connected again: by
        ``connect_device`` or ``disconnect_device``, or from its own panel
        (the session host reports that: ``device_disconnected`` after the
        lock, then ``device_connected``). After
        a failed scan preparation ("stop_scan") the scan never took the
        device, so the next successful preparation ends the lock too. A
        failed scan restore or force stop needs the reconnect; a later
        failed preparation does not downgrade such a lock.
        """

        if record.locked_after is None:
            record.state_before_lock = record.state
        if record.locked_after in (None, "stop_scan"):
            record.locked_after = step
        record.locked_at = time.monotonic()
        record.disconnect_seen = False
        record.state = DeviceState.ERROR
        record.error = error

    def _unlock_after_error_locked(
        self,
        record: _DeviceRecord,
        state: DeviceState,
    ) -> None:
        """End the lock of ``_lock_after_error_locked``. Nothing happens for
        a device that is not locked, is being removed, or after teardown
        began: such a device stays refused."""

        if (
            record.locked_after is None
            or record.removing
            or record.state is not DeviceState.ERROR
            or self._teardown_in_progress
            or self._teardown_report is not None
        ):
            return
        record.locked_after = None
        record.state = state
        record.error = None

    def _teardown_records(
        self,
        records: tuple[_DeviceRecord, ...],
        *,
        operation: str,
        skip_known_disconnected_stop: bool = False,
    ) -> LifecycleReport:
        failures: list[LifecycleFailure] = []
        failure_counts = {id(record): 0 for record in records}

        for record in records:
            record.state = DeviceState.REMOVING

        for record in records:
            if record.adapter.terminated:
                continue
            before = len(failures)
            self._call_adapter(record, "force stop", "force_stop", failures)
            failure_counts[id(record)] += len(failures) - before

        for record in records:
            if record.adapter.terminated:
                continue
            before = len(failures)
            if not (
                skip_known_disconnected_stop
                and self._is_known_disconnected(record)
            ):
                self._call_adapter(
                    record,
                    "stop scan activity",
                    "stop_scan",
                    failures,
                )
            failure_counts[id(record)] += len(failures) - before

        for record in records:
            before = len(failures)
            self._call_termination(record, failures)
            failure_counts[id(record)] += len(failures) - before

            before = len(failures)
            self._close_record(record, failures)
            failure_counts[id(record)] += len(failures) - before

            record.state = (
                DeviceState.ERROR
                if failure_counts[id(record)]
                else DeviceState.REMOVED
            )

        return LifecycleReport(operation, tuple(failures))

    @staticmethod
    def _is_known_disconnected(record: _DeviceRecord) -> bool:
        if record.adapter.registration.is_connected is None:
            return False
        try:
            return not record.adapter.connected()
        except Exception:
            return False

    @staticmethod
    def _call_adapter(
        record: _DeviceRecord,
        action_name: str,
        adapter_method_name: str,
        failures: list[LifecycleFailure],
    ) -> None:
        try:
            getattr(record.adapter, adapter_method_name)()
        except Exception as exc:
            failures.append(
                LifecycleFailure.from_exception(
                    record.config.id,
                    action_name,
                    exc,
                )
            )

    @staticmethod
    def _call_termination(
        record: _DeviceRecord,
        failures: list[LifecycleFailure],
    ) -> None:
        if record.adapter.terminated:
            if record.adapter.termination_error is not None:
                failures.append(
                    LifecycleFailure.from_exception(
                        record.config.id,
                        "termination",
                        record.adapter.termination_error,
                    )
                )
            return
        DeviceManager._call_adapter(
            record,
            "termination",
            "terminate",
            failures,
        )
