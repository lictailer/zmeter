"""zui.bridge: a declarative device through the old core (phase 1, PR 7).

The bridge is tested through the real code it must satisfy, not fakes of it:
``MainWindow`` channel discovery, ``DeviceManager`` lifecycle through a
temporary registry, the registry's ``DriverAdapter``, setup capture and
``core.array_getters``. The device is the test-only
``tests/fixtures/declarative_bridge_device.py`` with a fake driver; no device
package is imported and no hardware is touched. Offscreen Qt.
"""

from __future__ import annotations

import inspect
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.device_management.channel_host import DeviceChannelHost
from core.array_getters import ArrayGetter, describe_array_getter, is_array_variable
from core.device_management import (
    ChannelFilters,
    DeviceConfig,
    DeviceManager,
    DriverRegistry,
    ProfileConfig,
    ProfilePaths,
)
from core.device_management.registry import DriverConstructionError
from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from core.setup_capture.runtime import SnapshotRun
from core.shared_runtime import RuntimeServices
from tests.fixtures.declarative_bridge_device import BridgeTestDevice, BridgeTestDriver
from zcore.results import Result, Status
from zcore.runner import DeviceState, Runner
from zui.bridge.facade import DeviceOperationError, facade_class, make_logic_facade
from zui.bridge.registration import declarative_registration
from zui.bridge.widget import BridgeWidget

FIXTURE_MODULE = "tests.fixtures.declarative_bridge_device"
WAIT_S = 5.0

READOUTS = ["X", "Y", "bias", "frame", "gain", "level", "ramped", "spectrum"]
CONTROLS = ["bias", "ping", "ramped"]


def registration(**options):
    return declarative_registration("bridge_test", FIXTURE_MODULE, "BridgeTestDevice", **options)


class QtCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait_until(self, predicate, timeout=WAIT_S, message="condition not reached"):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.002)
        self.app.processEvents()
        self.assertTrue(predicate(), message)

    def make_widget(self):
        self.driver = BridgeTestDriver()
        runner = Runner(BridgeTestDevice(driver=self.driver), name="bridge_test")
        widget = BridgeWidget(runner)
        self.addCleanup(self._dispose, widget)
        return widget

    def _dispose(self, widget):
        for event in self.driver.hold.values():
            event.set()
        widget.runner.shutdown(WAIT_S)
        widget.close()
        widget.deleteLater()
        self.app.processEvents()

    def connected_widget(self):
        widget = self.make_widget()
        self.assertTrue(widget.connect_device("SIM::1", 2.0))
        return widget


class FacadeShapeTests(unittest.TestCase):
    def test_methods_are_real_and_exactly_the_declared_channels(self):
        cls = facade_class(BridgeTestDevice)
        getters = sorted(n[4:] for n in dir(cls) if n.startswith("get_"))
        setters = sorted(n[4:] for n in dir(cls) if n.startswith("set_"))
        self.assertEqual(getters, READOUTS)
        self.assertEqual(setters, CONTROLS)
        for name in dir(cls):
            if name.startswith(("get_", "set_")):
                member = inspect.getattr_static(cls, name)
                self.assertTrue(inspect.isfunction(member), name)
        # Panel-only parameters, triggers' reads and actions are not channels.
        for absent in ("get_note", "set_note", "set_gain", "get_ping", "get_home", "set_home"):
            self.assertFalse(hasattr(cls, absent), absent)

    def test_signatures_match_what_discovery_expects(self):
        cls = facade_class(BridgeTestDevice)
        self.assertEqual(list(inspect.signature(cls.get_bias).parameters), ["self"])
        self.assertEqual(list(inspect.signature(cls.set_bias).parameters), ["self", "value"])

    def test_class_tables(self):
        cls = facade_class(BridgeTestDevice)
        self.assertEqual(cls.SNAPSHOT_GETTERS, ("gain",))
        self.assertEqual(set(cls.ARRAY_GETTERS), {"spectrum", "frame"})
        spectrum = cls.ARRAY_GETTERS["spectrum"]
        self.assertIsInstance(spectrum, ArrayGetter)
        self.assertEqual(spectrum.axes, ("wavelength",))
        self.assertEqual(spectrum.units, "counts")
        self.assertIsNotNone(spectrum.axis_values)
        self.assertIsNone(cls.ARRAY_GETTERS["frame"].axis_values)

    def test_one_class_per_device_class(self):
        self.assertIs(facade_class(BridgeTestDevice), facade_class(BridgeTestDevice))
        with self.assertRaises(TypeError):
            facade_class(object)


class _StubRunner:
    """Answers every operation with one fixed Result."""

    name = "stub_0"
    halted = False

    def __init__(self, result):
        self.result = result
        self.operations = []

    def submit(self, operation, priority=None):
        self.operations.append((operation, priority))
        future = Future()
        future.set_result(self.result)
        return future


class FailureStatusTests(unittest.TestCase):
    def test_every_status_other_than_ok_raises_with_its_name(self):
        results = [
            Result.timeout("took too long"),
            Result.cancelled(reason="force stop"),
            Result.failed("outside device limit: 9 is not within [-5.0, 5.0] V"),
            Result.unknown("lost"),
        ]
        for result in results:
            with self.subTest(status=result.status):
                logic = make_logic_facade(BridgeTestDevice, _StubRunner(result))
                with self.assertRaises(DeviceOperationError) as caught:
                    logic.get_bias()
                self.assertIs(caught.exception.status, result.status)
                self.assertIn(result.status.value, str(caught.exception))
                self.assertIn(result.reason, str(caught.exception))
                with self.assertRaises(DeviceOperationError):
                    logic.set_bias(1.0)

    def test_calls_use_scan_priority_and_source(self):
        runner = _StubRunner(Result.ok(1.0))
        logic = make_logic_facade(BridgeTestDevice, runner)
        self.assertEqual(logic.get_bias(), 1.0)
        self.assertIsNone(logic.set_bias(1.0))
        for operation, priority in runner.operations:
            self.assertEqual(operation.source.value, "scan")
            self.assertEqual(int(priority), 1)


class FacadeRunnerTests(QtCase):
    def test_reads_and_writes_through_the_runner(self):
        widget = self.connected_widget()
        logic = widget.logic
        self.assertEqual(logic.get_level(), 1.5)
        logic.set_bias(2.0)
        self.assertEqual(self.driver.values["bias"], 2.0)
        self.assertEqual((logic.get_X(), logic.get_Y()), (0.25, -0.5))
        self.assertEqual(logic.get_gain(), 2)
        logic.set_ping(1)
        self.assertIn(("ping",), self.driver.calls)

    def test_limit_rejection_raises_and_never_reaches_the_driver(self):
        widget = self.connected_widget()
        with self.assertRaises(DeviceOperationError) as caught:
            widget.logic.set_bias(9.0)
        self.assertIs(caught.exception.status, Status.FAILED)
        self.assertIn("outside device limit", str(caught.exception))
        self.assertNotIn(("set_bias", 9.0), self.driver.calls)

    def test_not_connected_raises(self):
        widget = self.make_widget()
        with self.assertRaises(DeviceOperationError) as caught:
            widget.logic.get_level()
        self.assertIn("not connected", str(caught.exception))

    def test_timeout_raises_timeout(self):
        widget = self.connected_widget()
        widget.runner.default_timeout_s = 0.2
        self.driver.hold["get_level"] = threading.Event()
        with self.assertRaises(DeviceOperationError) as caught:
            widget.logic.get_level()
        self.assertIs(caught.exception.status, Status.TIMEOUT)
        self.driver.hold["get_level"].set()

    def test_describe_array_getter_works_on_the_facade(self):
        widget = self.connected_widget()
        logic = widget.logic
        self.assertTrue(is_array_variable(logic, "spectrum"))
        self.assertFalse(is_array_variable(logic, "bias"))
        info = describe_array_getter(logic, "spectrum", "bridge_test_spectrum")
        self.assertEqual(info.shape, (4,))
        self.assertEqual(info.axis_values, ((500.0, 501.0, 502.0, 503.0),))
        self.assertEqual(info.units, "counts")
        self.driver.frame_shape = (3, 5)
        frame = describe_array_getter(logic, "frame")
        self.assertEqual(frame.shape, (3, 5))
        self.assertEqual(frame.axis_values, (tuple(map(float, range(3))), tuple(map(float, range(5)))))
        self.assertEqual(len(logic.get_frame()), 3)
        self.assertEqual(logic.get_spectrum(), [1.0, 4.0, 9.0, 16.0])


class LifecycleMethodTests(QtCase):
    def test_stop_and_start_scan_from_a_worker_thread(self):
        widget = self.connected_widget()
        set_button = widget.findChild(QtWidgets.QPushButton, "bias_set")
        box = {}
        worker = threading.Thread(target=lambda: box.setdefault("stop", widget.stop_scan()))
        worker.start()
        worker.join(WAIT_S)
        self.assertTrue(box["stop"])
        self.assertTrue(widget.runner.in_scan)
        self.assertTrue(widget.runner.polling_paused)
        self.assertTrue(widget.stop_scan())  # idempotent
        # The panel follows through the Runner's event on the GUI thread.
        self.wait_until(lambda: not set_button.isEnabled())
        worker = threading.Thread(target=lambda: box.setdefault("start", widget.start_scan()))
        worker.start()
        worker.join(WAIT_S)
        self.assertTrue(box["start"])
        self.assertTrue(widget.start_scan())
        self.assertFalse(widget.runner.in_scan)
        self.wait_until(lambda: set_button.isEnabled())

    def test_stop_scan_fails_when_a_panel_call_does_not_end(self):
        widget = self.connected_widget()
        widget.quiesce_timeout_s = 0.1
        self.driver.entered["home"] = threading.Event()
        self.driver.hold["home"] = threading.Event()
        from zcore.runner import Operation, Source

        widget.runner.submit(Operation.call("home", source=Source.PANEL))
        self.assertTrue(self.driver.entered["home"].wait(WAIT_S))
        self.assertFalse(widget.stop_scan())
        self.driver.hold["home"].set()

    def test_force_stop_halts_a_ramp_started_by_the_scan(self):
        # The old core's force stop (scan Stop) halts: the ramp ends where it
        # is, the scan write returns like an old device's aborted ramp, later
        # scan writes are refused until the next scan boundary, and no safe
        # value is written.
        widget = self.connected_widget()
        widget.logic.set_bias(2.0)
        box = {}

        def scan_write():
            try:
                box["returned"] = widget.logic.set_ramped(1.0)
            except DeviceOperationError as exc:
                box["error"] = exc

        writer = threading.Thread(target=scan_write)
        writer.start()
        self.wait_until(lambda: len([c for c in self.driver.calls if c[0] == "set_ramped"]) >= 3)
        started = time.monotonic()
        self.assertTrue(widget.force_stop())  # on this (GUI) thread: returns at once
        self.assertLess(time.monotonic() - started, 0.5)
        writer.join(WAIT_S)
        self.assertNotIn("error", box)
        self.assertIsNone(box["returned"])
        self.assertIn(("stop",), self.driver.calls)
        stopped_at = self.driver.values["ramped"]
        self.assertLess(stopped_at, 1.0)
        with self.assertRaises(DeviceOperationError) as caught:
            widget.logic.set_bias(1.0)
        self.assertIn("scan was stopped", str(caught.exception))
        self.assertEqual(self.driver.values["bias"], 2.0)  # outputs kept: no safe value
        self.assertTrue(widget.start_scan())  # the scan boundary clears the halt
        widget.logic.set_bias(1.0)
        self.assertEqual(self.driver.values["bias"], 1.0)

    def test_routed_commands_run_off_the_gui_thread(self):
        self.assertTrue(BridgeWidget.route_commands_in_background)

    def test_force_stop_raises_when_stop_hardware_fails(self):
        widget = self.connected_widget()

        def broken():
            raise RuntimeError("controller silent")

        widget.runner.device.stop_hardware = broken
        with self.assertRaises(RuntimeError) as caught:
            widget.force_stop()
        self.assertIn("controller silent", str(caught.exception))

    def test_terminate_writes_no_safe_value_and_stops_the_runner(self):
        widget = self.connected_widget()
        widget.logic.set_bias(3.0)
        self.assertTrue(widget.terminate_dev())
        self.assertEqual(self.driver.values["bias"], 3.0)  # declares safe=0.0: left as set
        self.assertEqual([c for c in self.driver.calls if c[0] == "set_bias"], [("set_bias", 3.0)])
        self.assertIn(("disconnect",), self.driver.calls)
        self.assertTrue(widget.bridge.closed)

    def test_disconnect_and_probes(self):
        widget = self.connected_widget()
        self.assertTrue(widget.is_connected())
        widget.logic.set_bias(3.0)
        self.assertTrue(widget.disconnect_device())
        self.assertFalse(widget.is_connected())
        self.assertFalse(widget.is_busy())
        self.assertEqual(self.driver.values["bias"], 3.0)  # declares safe=0.0: left as set
        self.assertEqual([c for c in self.driver.calls if c[0] == "set_bias"], [("set_bias", 3.0)])


def _profile(directory, *, connect_on_start=False, address="SIM::1"):
    root = Path(directory)
    config = DeviceConfig(
        id="bridge_0",
        driver="bridge_test",
        enabled=True,
        connect_on_start=connect_on_start,
        connection={"address": address},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )
    return ProfileConfig(
        schema_version=1,
        profile="bridge",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(config,),
        source_path=root / "bridge.xlsx",
        repository_root=Path(__file__).resolve().parents[1],
    )


class RegistrationTests(QtCase):
    def test_registration_does_not_import_the_device(self):
        sys.modules.pop(FIXTURE_MODULE, None)
        try:
            reg = registration()
            self.assertNotIn(FIXTURE_MODULE, sys.modules)
            self.assertEqual(reg.driver_id, "bridge_test")
            self.assertEqual(set(reg.config_spec.connection_fields), {"address"})
        finally:
            import tests.fixtures.declarative_bridge_device  # noqa: F401  restore for other tests

    def test_adapter_connect_returns_literal_true(self):
        registry = DriverRegistry((registration(),))
        config = _profile(tempfile.gettempdir()).devices[0]
        adapter = registry.create(config, RuntimeServices())
        widget = adapter.instance
        self.addCleanup(lambda: (widget.runner.shutdown(WAIT_S), widget.deleteLater()))
        self.assertIsInstance(widget, BridgeWidget)
        self.assertEqual(widget.address_edit.text(), "SIM::1")  # configure_instance
        self.assertIs(adapter.connect(), True)
        self.assertTrue(adapter.connected())
        self.assertIs(widget.runner.state, DeviceState.IDLE)

    def test_adapter_connect_failure_raises(self):
        registry = DriverRegistry((registration(),))
        adapter = registry.create(_profile(tempfile.gettempdir()).devices[0], RuntimeServices())
        widget = adapter.instance
        self.addCleanup(lambda: (widget.runner.shutdown(WAIT_S), widget.deleteLater()))
        widget.runner.device.driver = BridgeTestDriver()
        widget.runner.device.driver.fail["connect"] = OSError("no such address")
        with self.assertRaises(RuntimeError) as caught:
            adapter.connect()
        self.assertIn("no such address", str(caught.exception))
        self.assertFalse(adapter.connected())

    def test_address_type_must_match_the_device(self):
        reg = declarative_registration("bridge_int", FIXTURE_MODULE, "IntAddressDevice")
        registry = DriverRegistry((reg,))
        config = DeviceConfig(
            id="int_0",
            driver="bridge_int",
            enabled=True,
            connect_on_start=False,
            connection={},
            scan_channels=ChannelFilters(setters=None, getters=None),
        )
        with self.assertRaises(DriverConstructionError) as caught:
            registry.create(config, RuntimeServices())
        self.assertIn("declares int", str(caught.exception))


class RuntimeServiceTests(QtCase):
    """A declarative device that needs a shared runtime service gets it."""

    def _config(self, driver):
        return DeviceConfig(
            id="visa_0",
            driver=driver,
            enabled=True,
            connect_on_start=False,
            connection={"address": "SIM::1"},
            scan_channels=ChannelFilters(setters=None, getters=None),
        )

    def test_the_driver_is_built_with_the_shared_runtime(self):
        reg = declarative_registration(
            "bridge_visa", FIXTURE_MODULE, "VisaBridgeTestDevice", runtime_services=("visa",)
        )
        self.assertEqual(reg.runtime_services, ("visa",))
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        adapter = DriverRegistry((reg,)).create(self._config("bridge_visa"), services)
        widget = adapter.instance
        self.addCleanup(lambda: (widget.runner.shutdown(WAIT_S), widget.deleteLater()))
        self.assertEqual(widget.runner.device.runtime, {"visa": services.visa})
        self.assertIs(adapter.connect(), True)
        self.assertIs(widget.runner.device.driver.visa, services.visa)

    def test_runtime_services_must_match_the_device(self):
        for device, listed in (("VisaBridgeTestDevice", ()), ("BridgeTestDevice", ("visa",))):
            with self.subTest(device=device):
                reg = declarative_registration(
                    "bridge_visa", FIXTURE_MODULE, device, runtime_services=listed
                )
                services = RuntimeServices()
                self.addCleanup(services.shutdown)
                with self.assertRaises(DriverConstructionError) as caught:
                    DriverRegistry((reg,)).create(self._config("bridge_visa"), services)
                self.assertIn("runtime services", str(caught.exception))


class DeviceManagerTests(QtCase):
    """The bridge behind the real DeviceManager and MainWindow."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.services = RuntimeServices()
        self.addCleanup(self.services.shutdown)

    def make_window(self, **profile_options):
        manager = DeviceManager(DriverRegistry((registration(),)), self.services)
        manager.load_profile(_profile(self.directory.name, **profile_options))
        window = MainWindow(
            info=ScanInfo,
            save_path=self.directory.name,
            backup_main_path=None,
            device_manager=manager,
        )
        self.addCleanup(self._close_window, window)
        return manager, window

    def _close_window(self, window):
        if not window._session_shutdown_complete:
            window.shutdown_session()
        window.hide()
        window.deleteLater()
        self.app.processEvents()

    def test_discovery_returns_exactly_the_declared_channels(self):
        _manager, window = self.make_window()
        self.assertEqual(window.setter_equipment_info["bridge_0"], CONTROLS)
        self.assertEqual(window.getter_equipment_info["bridge_0"], READOUTS)
        catalog = window.channels.router_catalog()["bridge_0"]
        # Arrays are scan-only, so the router catalog leaves them out.
        self.assertEqual(catalog["readable"], [n for n in READOUTS if n not in ("frame", "spectrum")])
        self.assertEqual(catalog["writable"], CONTROLS)

    def test_startup_connect_scan_boundaries_force_stop_and_teardown(self):
        manager, window = self.make_window(connect_on_start=True)
        widget = window.equips["bridge_0"]
        report = manager.request_startup_connections()
        self.assertEqual(report.results[0].status.value, "pending")
        self.wait_until(lambda: widget.runner.is_connected, message="startup connect did not finish")
        self.wait_until(lambda: "Connected to 'SIM::1'" in widget.log_view.toPlainText())

        self.assertTrue(manager.stop_for_scan(["bridge_0"]).succeeded)
        self.assertTrue(widget.runner.in_scan)
        self.assertTrue(manager.start_after_scan(["bridge_0"]).succeeded)
        self.assertFalse(widget.runner.in_scan)
        self.assertTrue(manager.force_stop_all().succeeded)
        self.assertIn(("stop",), widget.runner.device.driver.calls)
        self.assertTrue(widget.runner.halted)

        driver = widget.runner.device.driver
        self.assertTrue(manager.start_after_scan(["bridge_0"]).succeeded)  # clears the halt
        widget.logic.set_bias(2.5)
        window.shutdown_session()  # application shutdown: force stop, then terminate
        self.assertTrue(manager.teardown_report.succeeded)
        self.assertEqual(driver.values["bias"], 2.5)  # program close writes no safe value
        self.assertIn(("disconnect",), driver.calls)

    def test_setup_capture_reads_snapshot_getters(self):
        # A pending start-up connection stays "pending" in the manager (as
        # for every asynchronous driver), so the snapshot run is given the
        # connected widget the way MainWindow lists equipment without records.
        widget = BridgeWidget(Runner(BridgeTestDevice(driver=BridgeTestDriver()), name="bridge_test"))
        self.addCleanup(lambda: (widget.runner.shutdown(WAIT_S), widget.deleteLater()))
        self.assertTrue(widget.connect_device("SIM::1", 2.0))
        window = SimpleNamespace(channels=SimpleNamespace(
            catalog=SimpleNamespace(equipment={"bridge_0": widget}), devices=SimpleNamespace(records=()),
            host=DeviceChannelHost(devices=()),
        ))
        run = SnapshotRun(window, ["bridge_0"], None, scan_key=object(), lab_folder=Path(self.directory.name))
        targets = {t.device_id: t for t in run.targets()}
        self.assertEqual(set(targets["bridge_0"].readers), {"gain"})
        self.assertEqual(targets["bridge_0"].readers["gain"](), 2)

if __name__ == "__main__":
    unittest.main()
