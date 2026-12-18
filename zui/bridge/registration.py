"""``declarative_registration``: a complete ``DriverRegistration`` for a
declarative device (ADR 004, decision 7; ADR 003 transition interface,
removed at the end of phase 5).

The device module is imported lazily by the factory, like
``core.device_management.registrations._widget_factory`` does, so building the
registry still imports no device package; the panel module (``zui.auto_panel``)
is imported only when a device is built. ``core`` imports this module
only inside a registration function (never at module load).

What each registry callback does:

* factory: imports the device class, builds the device, its ``Runner`` (named
  after the driver ID) and the panel (``BridgeWidget`` or a subclass);
* ``configure_instance``: shows the configured address in the panel;
* ``connect``: waits on the Runner's connect, bounded by the reviewed timeout,
  and returns literal ``True`` or raises;
* ``startup_connect``: runs on the GUI thread, submits the connect and returns
  ``None`` (the panel shows the result);
* ``disconnect``, ``stop_scan``, ``start_scan``, ``force_stop``,
  ``terminate``, ``is_busy``, ``is_connected``: the ``BridgeWidget`` methods
  of the same meaning, which only call the Runner.
"""

from __future__ import annotations

from importlib import import_module

from core.device_management.models import ConnectionFieldSpec, DriverConfigSpec
from core.device_management.registry import DriverRegistration
from zcore.devices import Device
from zcore.runner import Runner


def _import(dotted_path: str):
    module_name, _, attribute = dotted_path.rpartition(".")
    if not module_name:
        raise ValueError(f"expected 'package.module.Name', got {dotted_path!r}")
    return getattr(import_module(module_name), attribute)


def _address(connection):
    return connection.get("address", "")


def declarative_registration(
    driver_id: str,
    module: str,
    class_name: str,
    *,
    panel: str | None = None,
    address_type: type = str,
    connect_timeout_ms: int = 10_000,
    aliases: tuple[str, ...] = (),
    address_kind: str = "",
    address_hint: str = "",
    identity_contains: str = "",
    runtime_services: tuple[str, ...] = (),
) -> DriverRegistration:
    """Registration of the declarative device ``module.class_name``.

    ``panel`` is an optional dotted path to a ``BridgeWidget`` subclass (a
    custom display). ``address_type`` (``str`` or ``int``) must match the
    device's ``Connection.address``; it is repeated here because the registry
    must not import the device to build its configuration contract, and the
    factory checks that both agree. ``address_kind``, ``address_hint`` and
    ``identity_contains`` describe the address for the Device Manager
    (ADR 005); see ``DriverConfigSpec``. ``runtime_services`` (such as
    ``("visa",)``) repeats the device's ``runtime_services`` for the same
    reason; the factory hands those shared services to the device and checks
    that both agree.
    """
    if address_type not in (str, int):
        raise ValueError(f"address_type must be str or int, got {address_type!r}")

    runtime_services = tuple(runtime_services)

    def create(device_name=None, event_bus=None, **services):
        """Build the device. ``device_name`` (the configured name, such as
        ``sim_device_0``) labels the Runner's events; ``event_bus`` is the
        Session's bus, shared by every device (ADR 005, decision 8). Without
        them the Runner is named after the driver and has its own bus."""
        from .widget import BridgeWidget  # the panel only when a device is built

        device_cls = getattr(import_module(module), class_name)
        if not (isinstance(device_cls, type) and issubclass(device_cls, Device)):
            raise TypeError(f"{module}.{class_name} is not a declarative Device class")
        declared = device_cls.spec().connection.address
        if declared is not address_type:
            raise TypeError(
                f"{driver_id}: the registration says the address is {address_type.__name__}, "
                f"but {class_name} declares {declared.__name__}"
            )
        if tuple(device_cls.runtime_services) != runtime_services:
            raise TypeError(
                f"{driver_id}: the registration lists runtime services {runtime_services!r}, "
                f"but {class_name} declares {tuple(device_cls.runtime_services)!r}"
            )
        runtime = {name: services[name] for name in runtime_services}
        panel_cls = BridgeWidget if panel is None else _import(panel)
        if not (isinstance(panel_cls, type) and issubclass(panel_cls, BridgeWidget)):
            raise TypeError(f"{panel!r} is not a BridgeWidget subclass")
        runner = Runner(device_cls(runtime=runtime), name=device_name or driver_id, bus=event_bus)
        try:
            return panel_cls(runner)
        except BaseException:
            runner.shutdown()
            raise

    create.__name__ = f"create_{driver_id}"

    def connect(instance, connection, timeout_ms):
        return instance.connect_device(_address(connection), timeout_ms / 1000.0)

    def startup_connect(instance, connection, _timeout_ms):
        instance.request_connect(_address(connection))
        return None

    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id=driver_id,
            aliases=tuple(aliases),
            connection_fields={"address": ConnectionFieldSpec((address_type,))},
            address_kind=address_kind,
            address_hint=address_hint,
            identity_contains=identity_contains,
        ),
        factory=create,
        configure_instance=lambda instance, connection: instance.set_address(_address(connection)),
        connect=connect,
        startup_connect=startup_connect,
        connect_timeout_ms=connect_timeout_ms,
        disconnect=lambda instance: instance.disconnect_device(),
        start_scan=lambda instance: instance.start_scan(),
        stop_scan=lambda instance: instance.stop_scan(),
        force_stop=lambda instance: instance.force_stop(),
        terminate=lambda instance: instance.terminate_dev(),
        is_busy=lambda instance: instance.is_busy(),
        is_connected=lambda instance: instance.is_connected(),
        runtime_services=runtime_services,
        accepts_context=True,
    )
