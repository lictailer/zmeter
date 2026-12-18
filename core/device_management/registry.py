from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType
from typing import Callable, Mapping

from zcore.device_config import DriverInfo

from .models import DeviceConfig, DriverConfigSpec


DeviceFactory = Callable[..., object]
ConnectionAction = Callable[[object, Mapping[str, object], int], bool]
StartupConnectionAction = Callable[
    [object, Mapping[str, object], int],
    bool | None,
]
InstanceConfigurationAction = Callable[[object, Mapping[str, object]], object]
LifecycleAction = Callable[[object], object]
StateProbe = Callable[[object], bool]


class DriverRegistryError(RuntimeError):
    pass


class DuplicateDriverError(DriverRegistryError):
    pass


class UnknownDriverError(DriverRegistryError):
    pass


class DisabledDeviceError(DriverRegistryError):
    pass


class DriverUnavailableError(DriverRegistryError):
    pass


class DriverConstructionError(DriverRegistryError):
    pass


class DriverConfigurationError(DriverRegistryError):
    pass


class LifecycleUnsupportedError(DriverRegistryError):
    pass


class DriverTerminatedError(DriverRegistryError):
    pass


def _thaw_json_value(value):
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json_value(item) for item in value]
    return value


def _close_failed_instance(instance: object | None) -> None:
    if instance is None:
        return
    close = getattr(instance, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


@dataclass(frozen=True, slots=True)
class DriverRegistration:
    """Code-reviewed factory and lifecycle contract for one stable driver ID."""

    config_spec: DriverConfigSpec
    factory: DeviceFactory
    terminate: LifecycleAction
    runtime_services: tuple[str, ...] = ()
    configure_instance: InstanceConfigurationAction | None = None
    connect: ConnectionAction | None = None
    startup_connect: StartupConnectionAction | None = None
    connect_timeout_ms: int = 10_000
    disconnect: LifecycleAction | None = None
    start_scan: LifecycleAction | None = None
    stop_scan: LifecycleAction | None = None
    force_stop: LifecycleAction | None = None
    close_widget: LifecycleAction | None = None
    is_busy: StateProbe | None = None
    is_connected: StateProbe | None = None
    # True when the factory accepts the build context (``device_name`` and
    # ``event_bus``) as keyword arguments; the declarative bridge does.
    accepts_context: bool = False

    @property
    def driver_id(self) -> str:
        return self.config_spec.driver_id

    def __post_init__(self) -> None:
        object.__setattr__(self, "runtime_services", tuple(self.runtime_services))
        if not self.driver_id:
            raise ValueError("driver registration requires a stable driver ID")
        if len(set(self.runtime_services)) != len(self.runtime_services):
            raise ValueError(
                f"driver '{self.driver_id}' declares a runtime service more than once"
            )
        for service_name in self.runtime_services:
            if not service_name.isidentifier() or service_name.startswith("_"):
                raise ValueError(
                    f"driver '{self.driver_id}' has invalid runtime service "
                    f"'{service_name}'"
                )
        if type(self.connect_timeout_ms) is not int or self.connect_timeout_ms <= 0:
            raise ValueError("driver connection timeout must be a positive integer")


class DriverAdapter:
    """One constructed instance behind its reviewed lifecycle callbacks."""

    def __init__(
        self,
        registration: DriverRegistration,
        config: DeviceConfig,
        instance: object,
    ) -> None:
        self.registration = registration
        self.config = config
        self.instance = instance
        self._lifecycle_lock = RLock()
        self._terminated = False
        self._closed = False
        self._termination_error: Exception | None = None
        self._close_error: Exception | None = None

    @property
    def driver_id(self) -> str:
        return self.registration.driver_id

    @property
    def device_id(self) -> str:
        return self.config.id

    @property
    def terminated(self) -> bool:
        return self._terminated

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def termination_error(self) -> Exception | None:
        return self._termination_error

    @property
    def close_error(self) -> Exception | None:
        return self._close_error

    def _require_active(self, action_name: str) -> None:
        if self._terminated:
            raise DriverTerminatedError(
                f"device '{self.device_id}' cannot {action_name} after termination"
            )

    def connect(self):
        with self._lifecycle_lock:
            self._require_active("connect")
            action = self.registration.connect
            if action is None:
                raise LifecycleUnsupportedError(
                    f"driver '{self.driver_id}' does not support manager connection"
                )
            connection = _thaw_json_value(self.config.connection)
            return action(
                self.instance,
                connection,
                self.registration.connect_timeout_ms,
            )

    def startup_connect(self) -> bool | None:
        """Issue the reviewed profile-startup connection action.

        ``True`` means the device is already confirmed connected, ``False``
        means an immediate failure, and ``None`` means an asynchronous request
        was accepted and the device panel owns its eventual result.
        """

        with self._lifecycle_lock:
            self._require_active("request startup connection")
            action = self.registration.startup_connect
            if action is None:
                raise LifecycleUnsupportedError(
                    f"driver '{self.driver_id}' does not support startup connection"
                )
            connection = _thaw_json_value(self.config.connection)
            return action(
                self.instance,
                connection,
                self.registration.connect_timeout_ms,
            )

    def disconnect(self):
        with self._lifecycle_lock:
            self._require_active("disconnect")
            action = self.registration.disconnect
            if action is None:
                raise LifecycleUnsupportedError(
                    f"driver '{self.driver_id}' does not support manager disconnection"
                )
            return action(self.instance)

    def start_scan(self):
        with self._lifecycle_lock:
            self._require_active("start scan activity")
            action = self.registration.start_scan
            if action is not None:
                result = action(self.instance)
                if result is False:
                    raise RuntimeError(
                        f"driver '{self.driver_id}' did not finish restoring after scan"
                    )
                return result
            return None

    def stop_scan(self):
        with self._lifecycle_lock:
            self._require_active("stop scan activity")
            action = self.registration.stop_scan
            if action is not None:
                result = action(self.instance)
                if result is False:
                    raise RuntimeError(
                        f"driver '{self.driver_id}' did not finish preparing for scan"
                    )
                return result
            return None

    def force_stop(self):
        with self._lifecycle_lock:
            self._require_active("request force stop")
            action = self.registration.force_stop
            if action is not None:
                return action(self.instance)
            return None

    def terminate(self):
        with self._lifecycle_lock:
            if self._terminated:
                return None
            # Block every later lifecycle call before invoking potentially
            # partial teardown. A failed callback is not retried implicitly;
            # retry safety belongs to the reviewed driver lifecycle contract.
            self._terminated = True
            try:
                return self.registration.terminate(self.instance)
            except Exception as exc:
                self._termination_error = exc
                raise

    def close(self):
        with self._lifecycle_lock:
            if self._closed:
                return None
            # Closing a Qt/native object can partially release resources before
            # raising. Treat it as a one-attempt teardown operation, just like
            # terminate(), so repeated shutdown cannot double-close the object.
            self._closed = True
            action = self.registration.close_widget
            try:
                if action is not None:
                    return action(self.instance)
                close = getattr(self.instance, "close", None)
                return close() if callable(close) else None
            except Exception as exc:
                self._close_error = exc
                raise

    # The two state probes do not take ``_lifecycle_lock``. They are called
    # on the GUI thread (the Session host polls ``connected`` once a second),
    # and a lifecycle callback holds that lock on a worker thread while a
    # panel's ``stop_scan``/``start_scan`` waits for the GUI thread. A probe
    # that waited for the lock would stop the application for good. Probes
    # are fast, side-effect-free state reads (device contract), so reading
    # beside a lifecycle callback is safe.

    def busy(self) -> bool:
        if self._terminated:
            return False
        probe = self.registration.is_busy
        return bool(probe(self.instance)) if probe is not None else False

    def connected(self) -> bool:
        if self._terminated:
            return False
        probe = self.registration.is_connected
        return bool(probe(self.instance)) if probe is not None else False


class DriverRegistry:
    def __init__(self, registrations=()) -> None:
        self._registrations: dict[str, DriverRegistration] = {}
        self._driver_lookup: dict[str, str] = {}
        for registration in registrations:
            self.register(registration)

    def register(self, registration: DriverRegistration) -> None:
        driver_id = registration.driver_id
        names = (driver_id, *registration.config_spec.aliases)
        normalized_names = {
            name.strip().casefold(): name
            for name in names
        }
        for normalized, name in normalized_names.items():
            existing_id = self._driver_lookup.get(normalized)
            if existing_id is not None:
                raise DuplicateDriverError(
                    f"driver name '{name}' conflicts with registered driver "
                    f"'{existing_id}'"
                )

        self._registrations[driver_id] = registration
        for normalized in normalized_names:
            self._driver_lookup[normalized] = driver_id

    @property
    def driver_ids(self) -> tuple[str, ...]:
        return tuple(self._registrations)

    @property
    def config_specs(self) -> Mapping[str, DriverConfigSpec]:
        return MappingProxyType(
            {
                driver_id: registration.config_spec
                for driver_id, registration in self._registrations.items()
            }
        )

    def device_config_drivers(self) -> tuple[DriverInfo, ...]:
        """The drivers as the JSON device config sees them (ADR 005)."""
        drivers = []
        for driver_id, registration in self._registrations.items():
            spec = registration.config_spec
            address = spec.connection_fields.get("address")
            drivers.append(
                DriverInfo(
                    driver_id=driver_id,
                    aliases=spec.aliases,
                    address_types=tuple(address.value_types) if address is not None else (str,),
                    address_kind=spec.address_kind,
                    address_hint=spec.address_hint,
                    search_filter=spec.search_filter,
                )
            )
        return tuple(drivers)

    def registration(self, driver_id: str) -> DriverRegistration:
        normalized = driver_id.strip().casefold() if isinstance(driver_id, str) else ""
        try:
            canonical_id = self._driver_lookup[normalized]
            return self._registrations[canonical_id]
        except KeyError:
            raise UnknownDriverError(
                f"driver '{driver_id}' is not registered"
            ) from None

    def create(
        self,
        config: DeviceConfig,
        runtime_services: object,
        *,
        context: Mapping[str, object] | None = None,
    ) -> DriverAdapter:
        """Construct ``config``'s device. ``context`` (``device_name``,
        ``event_bus``) reaches only factories whose registration sets
        ``accepts_context``."""
        if not config.enabled:
            raise DisabledDeviceError(
                f"device '{config.id}' is disabled and will not be constructed"
            )

        registration = self.registration(config.driver)
        self._validate_config(config, registration.config_spec)
        if not registration.config_spec.available:
            reason = (
                registration.config_spec.unavailable_reason.strip()
                or "driver is unavailable"
            )
            raise DriverUnavailableError(
                f"driver '{config.driver}' is unavailable: {reason}"
            )

        runtime_kwargs = {}
        for service_name in registration.runtime_services:
            try:
                runtime_kwargs[service_name] = getattr(
                    runtime_services,
                    service_name,
                )
            except AttributeError:
                raise DriverConstructionError(
                    f"driver '{config.driver}' requires runtime service "
                    f"'{service_name}'"
                ) from None
        if registration.accepts_context and context:
            runtime_kwargs.update(context)

        instance = None
        try:
            instance = registration.factory(**runtime_kwargs)
            if registration.configure_instance is not None:
                registration.configure_instance(
                    instance,
                    _thaw_json_value(config.connection),
                )
        except (ImportError, ModuleNotFoundError) as exc:
            _close_failed_instance(instance)
            raise DriverUnavailableError(
                f"driver '{config.driver}' could not load an optional dependency: "
                f"{exc}"
            ) from exc
        except Exception as exc:
            _close_failed_instance(instance)
            raise DriverConstructionError(
                f"device '{config.id}' construction/configuration failed for driver "
                f"'{config.driver}': {type(exc).__name__}: {exc}"
            ) from exc

        return DriverAdapter(registration, config, instance)

    @staticmethod
    def _validate_config(
        config: DeviceConfig,
        config_spec: DriverConfigSpec,
    ) -> None:
        connection = _thaw_json_value(config.connection)
        allowed_fields = set(config_spec.connection_fields)
        unexpected = sorted(set(connection) - allowed_fields)
        if unexpected:
            fields = ", ".join(repr(field) for field in unexpected)
            raise DriverConfigurationError(
                f"device '{config.id}' has unsupported connection field(s) "
                f"for driver '{config.driver}': {fields}"
            )

        for field, field_spec in config_spec.connection_fields.items():
            if field not in connection:
                if field_spec.required:
                    raise DriverConfigurationError(
                        f"device '{config.id}' requires connection field '{field}'"
                    )
                continue
            if not field_spec.accepts(connection[field]):
                raise DriverConfigurationError(
                    f"device '{config.id}' connection field '{field}' must be "
                    f"{field_spec.expected_type_names}"
                )


def build_default_registry() -> DriverRegistry:
    """Return reviewed registrations without importing any device package."""

    from .registrations import (
        mfli_registration,
        keithley2450_registration,
        mock_device_registration,
        phase1_device_registrations,
        phase2_device_registrations,
        sim_device_registration,
    )

    return DriverRegistry(
        (
            mock_device_registration(),
            *phase1_device_registrations(),
            *phase2_device_registrations(),
            mfli_registration(),
            sim_device_registration(),
            keithley2450_registration(),
        )
    )
