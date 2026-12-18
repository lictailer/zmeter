"""Reviewed lazy registrations for every device integration, mock included.

This module intentionally imports no device package.  Factories resolve their
widget class only when an enabled profile entry is constructed.  The core
registry (``registry.py``) never imports ``devices``; it only collects the
registrations defined here.
"""

from __future__ import annotations

from importlib import import_module
from typing import Callable, Mapping

from .models import ConnectionFieldSpec, DriverConfigSpec
from .registry import DriverRegistration


def _widget_factory(
    module_name: str,
    class_name: str,
    *,
    runtime_service: str | None = None,
    constructor_keyword: str | None = None,
) -> Callable[..., object]:
    def create(**runtime_services):
        widget_class = getattr(import_module(module_name), class_name)
        if runtime_service is None:
            return widget_class()
        return widget_class(
            **{constructor_keyword: runtime_services[runtime_service]}
        )

    create.__name__ = f"create_{module_name.rsplit('.', 1)[-1]}"
    return create


def _address_spec() -> ConnectionFieldSpec:
    """Return the common, intentionally optional Excel address contract."""

    return ConnectionFieldSpec((str,))


def _connection_address(connection: Mapping[str, object]) -> str:
    """Return the address exactly as configured, including an empty string."""

    return str(connection.get("address", ""))


def _call(instance, method_name: str):
    return getattr(instance, method_name)()


def _call_logic(instance, method_name: str):
    return getattr(instance.logic, method_name)()


def _prefill_text(instance, widget_name: str, connection) -> None:
    getattr(instance, widget_name).setText(_connection_address(connection))


def _prefill_combo(instance, widget_name: str, connection) -> None:
    combo_box = getattr(instance, widget_name)
    value = _connection_address(connection)
    if combo_box.findText(value) < 0:
        combo_box.addItem(value)
    combo_box.setCurrentText(value)


def _terminate_with_true_result(instance, method_name: str):
    result = _call(instance, method_name)
    if result is False:
        raise RuntimeError(f"{type(instance).__name__}.{method_name} did not finish")
    return result


def _terminate_logic_with_true_result(instance, method_name: str):
    result = _call_logic(instance, method_name)
    if result is False:
        raise RuntimeError(
            f"{type(instance.logic).__name__}.{method_name} did not finish"
        )
    return result


def _logic_flag(instance, name: str) -> bool:
    return bool(getattr(instance.logic, name))


def _ni6423_connected(instance) -> bool:
    return _logic_flag(instance, "is_initialized")


def _ni_startup_connect(instance, connection, _timeout_ms: int) -> bool:
    instance.connect(_connection_address(connection))
    return _logic_flag(instance, "is_initialized")


def _mock_connect(instance, connection, _timeout_ms):
    instance.connect(**connection)
    return bool(instance.logic.hardware.connected)


def _mock_disconnect(instance):
    return instance.disconnect()


def _mock_start_scan(instance):
    return instance.start_scan()


def _mock_stop_scan(instance):
    return instance.stop_scan()


def _mock_force_stop(instance):
    return instance.force_stop()


def _mock_terminate(instance):
    return instance.terminate_dev()


def _mock_is_busy(instance) -> bool:
    return bool(instance.logic.is_busy())


def _mock_is_connected(instance) -> bool:
    return bool(instance.logic.hardware.connected)


def mock_device_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="mock_device", address_kind="none", address_hint="Built-in mock panel; address optional",
            aliases=("mockDevice",),
            connection_fields={
                "address": ConnectionFieldSpec((str,)),
            },
        ),
        factory=_widget_factory("devices.mockDevice.mock_device_main", "MockDevice"),
        connect=_mock_connect,
        startup_connect=_mock_connect,
        disconnect=_mock_disconnect,
        start_scan=_mock_start_scan,
        stop_scan=_mock_stop_scan,
        force_stop=_mock_force_stop,
        terminate=_mock_terminate,
        is_busy=_mock_is_busy,
        is_connected=_mock_is_connected,
    )


def ni6423_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="ni6423", address_kind="ni_device", address_hint="NI device name, for example Dev1",
            search_filter="6423",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.ni6423.ni6423_main", "NI6423"),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "dev_name_lineEdit", connection
        ),
        startup_connect=_ni_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "close"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call_logic(instance, "close"),
        is_busy=lambda instance: instance.logic.lifecycle_busy(),
        is_connected=_ni6423_connected,
    )


def nidaq_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="nidaq", address_kind="ni_device", address_hint="NI device name, for example Dev1",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.nidaq.nidaq_main", "NIDAQ"),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "dev_name_lineEdit", connection
        ),
        startup_connect=_ni_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "close"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call_logic(instance, "close"),
        is_busy=lambda instance: instance.logic.isRunning(),
        is_connected=lambda instance: _logic_flag(instance, "is_initialized"),
    )


def _pem100_connect(instance, connection, _timeout_ms: int) -> bool:
    return instance.connect(_connection_address(connection)) is True


def pem100_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="pem100", address_kind="visa", address_hint="Instrument address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.pem100.pem100_main",
            "PEM100",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        connect=_pem100_connect,
        startup_connect=_pem100_connect,
        disconnect=lambda instance: _call(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(
            instance, "terminate_dev"
        ),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def _sp150_connect(instance, connection, _timeout_ms: int) -> bool:
    return instance.connect(_connection_address(connection)) is True


def sp150_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="sp150", address_kind="visa", address_hint="Instrument address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.sp150.sp150_main",
            "SP150",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        connect=_sp150_connect,
        startup_connect=_sp150_connect,
        disconnect=lambda instance: _call(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(
            instance, "terminate_dev"
        ),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def _visa_logic_connect(instance, connection, _timeout_ms: int) -> bool:
    address = _connection_address(connection)
    result = instance.logic.connect_visa(address)
    if result is False:
        return False
    return bool(
        getattr(instance.logic, "connected", getattr(instance.logic, "_connected", False))
    )


def hp34401a_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="hp34401a", address_kind="visa", address_hint="VISA address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.hp34401a.hp34401a_main",
            "HP34401A",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        configure_instance=lambda instance, connection: _prefill_combo(
            instance, "address_comboBox", connection
        ),
        connect=_visa_logic_connect,
        startup_connect=_visa_logic_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call_logic(instance, "disconnect"),
        is_busy=lambda instance: instance.logic.isRunning(),
        is_connected=lambda instance: bool(instance.logic._connected),
    )


def _terminate_keithley24xx(instance):
    logic = instance.logic
    logic.force_stop = True
    if logic.isRunning() and not logic.wait(2_000):
        raise RuntimeError("Keithley24xx operation did not stop within 2000 ms")
    logic.close()
    instance.is_connected = False


def _keithley_startup_connect(instance, connection, _timeout_ms: int) -> None:
    instance.connect_visa(_connection_address(connection))


def keithley24xx_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="keithley24xx", address_kind="visa", address_hint="VISA address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.keithley24xx.keithley24xx_main",
            "Keithley24xx",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        configure_instance=lambda instance, connection: _prefill_combo(
            instance, "address_cb", connection
        ),
        startup_connect=_keithley_startup_connect,
        disconnect=_terminate_keithley24xx,
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=_terminate_keithley24xx,
        is_connected=lambda instance: bool(instance.is_connected),
    )


def sr860_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="sr860", address_kind="visa", address_hint="VISA address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.sr860.sr860_main",
            "SR860",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        configure_instance=lambda instance, connection: _prefill_combo(
            instance, "address_cb", connection
        ),
        connect=_visa_logic_connect,
        startup_connect=_visa_logic_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call_logic(instance, "disconnect"),
        is_busy=lambda instance: instance.logic.isRunning(),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def mfli_registration() -> DriverRegistration:
    """Startup-only Zurich client with worker-owned I/O and scalar scan channels."""
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="mfli", address_kind="vendor", address_hint="DEV30037, 192.168.141.54 or DEV30037; brackets optional", connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.mfli.MFLI_main", "MFLI"),
        configure_instance=lambda instance, connection: instance.configure_address(
            _connection_address(connection)
        ),
        connect=lambda instance, connection, timeout: instance.connect(
            _connection_address(connection), timeout
        ),
        startup_connect=lambda instance, connection, timeout: instance.startup_connect(
            _connection_address(connection), timeout
        ),
        disconnect=lambda instance: instance.disconnect(),
        start_scan=lambda instance: instance.start_scan(),
        stop_scan=lambda instance: instance.stop_scan(),
        force_stop=lambda instance: instance.force_stop(),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        close_widget=lambda instance: instance.close_managed(),
        is_busy=lambda instance: instance.logic.lifecycle_busy(),
        is_connected=lambda instance: instance.logic.connected,
    )


def sr830_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="sr830", address_kind="visa", address_hint="VISA address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.sr830.sr830_main",
            "SR830",
            runtime_service="visa",
            constructor_keyword="visa_runtime",
        ),
        runtime_services=("visa",),
        configure_instance=lambda instance, connection: _prefill_combo(
            instance, "address_cb", connection
        ),
        connect=_visa_logic_connect,
        startup_connect=_visa_logic_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call_logic(instance, "disconnect"),
        is_busy=lambda instance: instance.logic.isRunning(),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


DEMO_DEVICE_UNAVAILABLE_REASON = (
    "demoDevice was archived; remove this row from the workbook"
)


def _archived_demo_factory(**_kwargs):
    raise RuntimeError("demo_device is archived and cannot be constructed")


def demo_device_registration() -> DriverRegistration:
    """Keep old workbooks loadable after demoDevice moved to archive/.

    An unregistered driver in any workbook row makes the whole profile fail to
    load, so the ID stays registered as an unavailable driver (ADR 003
    transition interface, removed at the end of phase 5). No device code is
    imported; an enabled row reports the reason instead of constructing.
    """
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="demo_device", address_kind="none", address_hint="Retired demo panel; cannot be built",
            connection_fields={"address": _address_spec()},
            available=False,
            unavailable_reason=DEMO_DEVICE_UNAVAILABLE_REASON,
        ),
        factory=_archived_demo_factory,
        terminate=lambda _instance: None,
    )


def bbd30x_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="bbd30x", address_kind="kinesis_serial", address_hint="Kinesis serial",
            search_filter="103",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.BBD30X.BBD30X_main",
            "BBD30X",
            runtime_service="kinesis",
            constructor_keyword="kinesis_runtime",
        ),
        runtime_services=("kinesis",),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "serial_lineEdit", connection
        ),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None
            if instance.connect(_connection_address(connection))
            else False
        ),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_logic_with_true_result(
            instance, "terminate_dev"
        ),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def k10cr1_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="k10cr1", address_kind="kinesis_serial", address_hint="Kinesis serial",
            search_filter="55",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.k10cr1.k10cr1_main",
            "K10CR1",
            runtime_service="kinesis",
            constructor_keyword="kinesis_runtime",
        ),
        runtime_services=("kinesis",),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "lineEdit", connection
        ),
        startup_connect=lambda instance, connection, _timeout_ms: (
            instance.connect(_connection_address(connection))
        ),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def phase1_device_registrations() -> tuple[DriverRegistration, ...]:
    """Return Phase 1 registrations in the roadmap's review order."""

    return (
        ni6423_registration(),
        nidaq_registration(),
        pem100_registration(),
        sp150_registration(),
        hp34401a_registration(),
        keithley24xx_registration(),
        sr860_registration(),
        sr830_registration(),
        demo_device_registration(),
        bbd30x_registration(),
        k10cr1_registration(),
    )


def _configure_four9(instance, connection) -> None:
    address = _connection_address(connection)
    host = address
    port = int(instance.logic.port)
    candidate_host, separator, candidate_port = address.rpartition(":")
    if separator and candidate_host and candidate_port.isdecimal():
        parsed_port = int(candidate_port)
        if 1 <= parsed_port <= 65_535:
            host = candidate_host
            port = parsed_port

    instance.host_lineEdit.setText(host)
    instance.port_spinBox.setValue(port)
    instance.logic.host = host
    instance.logic.port = port
    instance.logic.hardware.host = host
    instance.logic.hardware.port = port


def _four9_startup_connect(instance, _connection, _timeout_ms: int) -> None | bool:
    if not instance._start_logic_job("connect"):
        return False
    return None


def four9_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="four9", address_kind="vendor", address_hint="host:port",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.four9.four9_main", "Four9"),
        configure_instance=_configure_four9,
        startup_connect=_four9_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _call(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def _configure_montana2(instance, connection) -> None:
    address = _connection_address(connection)
    if address != "136.167.55.165":
        instance.quickConnect_comboBox.setCurrentText("Other")
    instance.ipaddress_lineEdit.setText(address)
    instance.logic.ipaddress = address


def _montana2_startup_connect(instance, _connection, _timeout_ms: int):
    if instance.logic.isRunning():
        return False
    instance._on_connect_clicked()
    return None


def montana2_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="montana2", address_kind="vendor", address_hint="Instrument address",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.montana2.montana2_main", "Montana2"),
        configure_instance=_configure_montana2,
        startup_connect=_montana2_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        force_stop=lambda instance: setattr(
            instance.logic, "stable_wait_stop", True
        ),
        terminate=lambda instance: _call(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def _pending_widget_connect(instance, _connection, _timeout_ms: int):
    if not instance._start_logic_job("connect"):
        return False
    return None


def opticool_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="opticool", address_kind="none", address_hint="Address may be blank",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.opticool.opticool_main", "OptiCool"),
        startup_connect=_pending_widget_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        force_stop=lambda instance: _call(instance, "abort_stable_wait"),
        terminate=lambda instance: _call(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def attodry_registration() -> DriverRegistration:
    """Startup-only attoDRY2100; the optional vendor API stays lazy."""
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="attodry", address_kind="vendor", address_hint="Controller host/IP; optional vendor API",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.attodry.attodry_main", "AttoDry"),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "address_lineEdit", connection
        ),
        connect=lambda instance, connection, _timeout_ms: instance.connect(
            _connection_address(connection)
        ) is True,
        startup_connect=_pending_widget_connect,
        disconnect=lambda instance: _call(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def _tlpm_startup_connect(instance, _connection, _timeout_ms: int):
    if not instance.connect():
        return False
    return None


def tlpm_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="tlpm", address_kind="none", address_hint="Address may be blank",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.tlpm.tlpm_main", "TLPM"),
        startup_connect=_tlpm_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(
            instance, "terminate_dev"
        ),
        is_busy=lambda instance: instance.logic.lifecycle_busy(),
        is_connected=lambda instance: bool(instance.logic.is_connected),
    )


def _mc2000b_startup_connect(instance, connection, _timeout_ms: int):
    if not instance.request_connect(_connection_address(connection)):
        return False
    return None


def mc2000b_registration() -> DriverRegistration:
    """Explicit-port serial integration for the Thorlabs MC2000B."""

    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="mc2000b", address_kind="com_port", address_hint="Explicit COM port",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.mc2000b.mc2000b_main", "MC2000B"),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "address_lineEdit", connection
        ),
        connect=lambda instance, connection, _timeout_ms: instance.connect(
            _connection_address(connection)
        ),
        startup_connect=_mc2000b_startup_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(
            instance, "terminate_dev"
        ),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def spectraphysicsx3_laser_registration() -> DriverRegistration:
    """Explicit-port InSight X3 wavelength integration."""

    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="spectraphysicsx3_laser", address_kind="com_port", address_hint="Explicit COM port; wavelength and shutter",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory(
            "devices.spectraphysicsx3_laser.spectraphysicsx3_laser_main",
            "SpectraPhysicsX3Laser",
        ),
        configure_instance=lambda instance, connection: _prefill_text(
            instance, "address_lineEdit", connection
        ),
        connect=lambda instance, connection, _timeout_ms: instance.connect(
            _connection_address(connection)
        ),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None
            if instance.request_connect(_connection_address(connection))
            else False
        ),
        disconnect=lambda instance: _call(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(
            instance, "terminate_dev"
        ),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def auto_focus_registration() -> DriverRegistration:
    """Configurable autofocus coordinator, with explicit Z connection."""
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="auto_focus", address_kind="none", address_hint="Routed Z and focus measurement; address blank",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.auto_focus.autofocus_main", "AutofocusMain"),
        configure_instance=lambda instance, connection: instance.configure_profile(connection),
        connect=lambda instance, connection, _timeout_ms: instance.logic.connect_z(),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None if instance.request_connect() else False
        ),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.connected),
        is_busy=lambda instance: bool(instance.logic.is_busy()),
    )


def auto_position_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(driver_id="auto_position", address_kind="none", address_hint="Routed reference-map alignment; address blank", connection_fields={"address": _address_spec()}),
        factory=_widget_factory("devices.auto_position.position_main", "AutoPositionMain"),
        configure_instance=lambda instance, connection: instance.configure_profile(connection),
        connect=lambda instance, connection, _timeout_ms: instance.logic.check_ready(),
        startup_connect=lambda instance, connection, _timeout_ms: None if instance.request_connect() else False,
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.connected),
        is_busy=lambda instance: bool(instance.logic.is_busy()),
    )


def arduino_steppers_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(driver_id="arduino_steppers", address_kind="com_port", address_hint="Explicit COM port; three stepper motors", connection_fields={"address": _address_spec()}),
        factory=_widget_factory("devices.arduino_steppers.stepper_main", "ArduinoSteppers"),
        configure_instance=lambda instance, connection: _prefill_text(instance, "address_lineEdit", connection),
        connect=lambda instance, connection, _timeout_ms: instance.logic.connect(_connection_address(connection)),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None if instance.request_connect(_connection_address(connection)) else False),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.connected),
        is_busy=lambda instance: bool(instance.logic.is_busy()),
    )


def nema11_stepper_registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(driver_id="nema11_stepper", address_kind="com_port", address_hint="Explicit COM port; closed-loop NEMA 11 Z stepper with encoder", connection_fields={"address": _address_spec()}),
        factory=_widget_factory("devices.nema11_stepper.nema11_main", "Nema11Stepper"),
        configure_instance=lambda instance, connection: _prefill_text(instance, "address_lineEdit", connection),
        connect=lambda instance, connection, _timeout_ms: instance.logic.connect(_connection_address(connection)),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None if instance.request_connect(_connection_address(connection)) else False),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.connected),
        is_busy=lambda instance: bool(instance.logic.is_busy()),
    )


def breakout_4x8_registration() -> DriverRegistration:
    """4x8 relay breakout box (protocol-3 firmware); connecting sends no relay command."""
    return DriverRegistration(
        config_spec=DriverConfigSpec(driver_id="breakout_4x8", address_kind="com_port", address_hint="Explicit COM port; 4x8 relay breakout box", connection_fields={"address": _address_spec()}),
        factory=_widget_factory("devices.breakout_4x8.breakout_main", "Breakout4x8"),
        configure_instance=lambda instance, connection: _prefill_text(instance, "address_lineEdit", connection),
        connect=lambda instance, connection, _timeout_ms: instance.logic.connect(_connection_address(connection)),
        startup_connect=lambda instance, connection, _timeout_ms: (
            None if instance.request_connect(_connection_address(connection)) else False),
        disconnect=lambda instance: _call_logic(instance, "disconnect"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_connected=lambda instance: bool(instance.logic.connected),
        is_busy=lambda instance: bool(instance.logic.is_busy()),
    )


def _andor_connect(instance, connection, timeout_ms: int) -> bool:
    """Bounded connect: camera (required) and spectrograph (optional)."""
    return instance.connect(_connection_address(connection), timeout_ms) is True


def andor_registration() -> DriverRegistration:
    """Andor SDK2 camera + Shamrock spectrograph; pylablib is imported lazily.

    Address: ``"<camera index>[,<spectrograph index>|none]"`` (blank = ``0,0``).
    """
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id="andor", address_kind="vendor", address_hint="Camera index[,spectrograph index or none]; blank = 0,0",
            connection_fields={"address": _address_spec()},
        ),
        factory=_widget_factory("devices.andor.andor_main", "Andor"),
        connect=_andor_connect,
        startup_connect=_andor_connect,
        disconnect=lambda instance: _call_logic(instance, "disconnect_all"),
        start_scan=lambda instance: _call(instance, "start_scan"),
        stop_scan=lambda instance: _call(instance, "stop_scan"),
        force_stop=lambda instance: _call(instance, "force_stop"),
        terminate=lambda instance: _terminate_with_true_result(instance, "terminate_dev"),
        is_busy=lambda instance: instance.logic.lifecycle_busy(),
        is_connected=lambda instance: bool(instance.logic.connected),
    )


def phase2_device_registrations() -> tuple[DriverRegistration, ...]:
    """Return the reviewed Phase 2 startup-only registrations."""

    return (
        four9_registration(),
        montana2_registration(),
        opticool_registration(),
        attodry_registration(),
        tlpm_registration(),
        mc2000b_registration(),
        spectraphysicsx3_laser_registration(),
        auto_focus_registration(),
        auto_position_registration(),
        arduino_steppers_registration(),
        nema11_stepper_registration(),
        andor_registration(),
        breakout_4x8_registration(),
    )


def sim_device_registration() -> DriverRegistration:
    """The built-in declarative mock device (v2 phase 1).

    ``zui.bridge.registration`` is imported here, not at module load, so this
    module keeps importing no Qt panel code; the device package itself is
    imported only when an enabled profile entry is built.
    """
    from zui.bridge.registration import declarative_registration

    return declarative_registration(
        "sim_device",
        "devices.sim_device.sim_device",
        "SimDevice",
        address_type=str,
        connect_timeout_ms=2_000,
        address_kind="none",
        address_hint="Any non-empty text, for example SIM::INSTR",
    )


def keithley2450_registration() -> DriverRegistration:
    """Keithley 2450 SourceMeter, declarative (source V read I, or source I
    read V; ramped sources). The old ``keithley24xx`` driver stays for the
    2400."""
    from zui.bridge.registration import declarative_registration

    return declarative_registration(
        "keithley2450",
        "devices.keithley2450.keithley2450",
        "Keithley2450",
        address_type=str,
        connect_timeout_ms=10_000,
        address_kind="visa",
        address_hint="VISA address, for example GPIB0::18::INSTR",
        identity_contains="2450",
        runtime_services=("visa",),
    )
