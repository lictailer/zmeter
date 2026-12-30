"""zui.auto_panel and zui.event_bridge (phase 1, PR 6). Offscreen Qt, fake drivers.

Most tests drive the panel with ``FakeRunner``, which records every call and
returns futures that complete only when a test says so; one class uses the
real ``zcore.runner.Runner`` with a fake driver. No device package is imported
and no hardware is touched.
"""

import os
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from zcore.devices import (
    ArrayParameter,
    Choice,
    Device,
    MultiParameter,
    Parameter,
    Ramp,
    Trigger,
    action,
    unlimited,
)
from zcore.events import (
    EventBus,
    LogEntry,
    Progress,
    ScanAdmission,
    StateChanged,
    ValueChanged,
)
from zcore.results import Result
from zcore.runner import DeviceState, Operation, ResultFuture, Runner, Source, StopReport
from zui.auto_panel import AutoPanel, _FloatSpinBox
from zui.event_bridge import QtEventBridge

WAIT_S = 5.0


class DemoDriver:
    """Fake hardware layer; ``set_bias`` can be held to simulate a slow write."""
    def idn(self):
        return 'Fake,DEMO,0,1.0'


    def __init__(self):
        self.calls = []
        self.values = {
            "bias": 0.5,
            "current_range": 10,
            "amplitude": 0.0,
            "time_constant": 9,
            "output_enabled": True,
            "note": "sample A",
            "temperature": 4.2,
        }
        self.hold_set = False
        self.set_entered = threading.Event()
        self.set_release = threading.Event()

    def connect(self, address, timeout_s):
        self.calls.append(("connect", address))

    def disconnect(self):
        self.calls.append(("disconnect",))

    def get_bias(self):
        return self.values["bias"]

    def set_bias(self, value):
        self.calls.append(("set_bias", value))
        if self.hold_set:
            self.set_entered.set()
            self.set_release.wait(WAIT_S)
        self.values["bias"] = value

    def get_current_range(self):
        return self.values["current_range"]

    def set_current_range(self, value):
        self.values["current_range"] = value

    def get_amplitude(self):
        return self.values["amplitude"]

    def set_amplitude(self, value):
        self.values["amplitude"] = value

    def get_time_constant(self):
        return self.values["time_constant"]

    def set_time_constant(self, value):
        self.values["time_constant"] = value

    def get_output_enabled(self):
        return self.values["output_enabled"]

    def set_output_enabled(self, value):
        self.values["output_enabled"] = value

    def set_reference_file(self, value):
        self.calls.append(("set_reference_file", value))

    def get_note(self):
        return self.values["note"]

    def set_note(self, value):
        self.values["note"] = value

    def get_temperature(self):
        return self.values["temperature"]

    def get_secret(self):
        return 1.0

    def set_offset(self, value):
        self.calls.append(("set_offset", value))

    def do_ping(self):
        self.calls.append(("ping",))

    def do_sweep(self):
        self.calls.append(("sweep",))

    def read_outputs(self):
        return (0.001, -0.002, 0.00224)

    def read_spectrum(self):
        return [1.0, 3.0, 2.0, 5.0, 4.0]

    def read_frame(self):
        return [[float(row * 6 + column) for column in range(6)] for row in range(4)]


class DemoDevice(Device):
    """Declares every type the panel maps to a widget."""

    driver_class = DemoDriver
    identify = "idn"

    amplitude = Parameter(
        float, unit="V", limits=(0.0, 2.0), get="get_amplitude", set="set_amplitude",
        ramp=Ramp(0.5), group="Source", order=0,
    )
    bias = Parameter(
        float, unit="V", limits=(-10.0, 10.0), get="get_bias", set="set_bias",
        scan=True, group="Source", order=1, doc="Gate bias",
    )
    current_range = Parameter(
        int, unit="nA", limits=(1, 1000), get="get_current_range", set="set_current_range",
        group="Source", order=2,
    )
    time_constant = Parameter(
        Choice({"10 ms": 8, "30 ms": 9, "100 ms": 10}),
        get="get_time_constant", set="set_time_constant", group="Lock-in",
    )
    output_enabled = Parameter(bool, get="get_output_enabled", set="set_output_enabled", group="Source")
    reference_file = Parameter(Path, set="set_reference_file", group="Files")
    note = Parameter(str, get="get_note", set="set_note", group="Files")
    temperature = Parameter(float, unit="K", get="get_temperature", poll=1.0)
    offset = Parameter(float, limits=unlimited("wiring-dependent"), set="set_offset")
    secret = Parameter(float, unit="V", get="get_secret", hidden=True)
    ping = Trigger("do_ping")
    sweep = Trigger("do_sweep", long=True)
    outputs = MultiParameter(("X", "Y", "R"), get="read_outputs", unit="V")
    spectrum = ArrayParameter(("wavelength",), (5,), unit="counts", get="read_spectrum")
    frame = ArrayParameter(("y", "x"), (4, 6), get="read_frame")

    @action("Auto phase")
    def auto_phase(self):
        self.driver.calls.append(("auto_phase",))

    @action("Home", long=True)
    def home(self):
        self.driver.calls.append(("home",))

    def reset(self):
        self.driver.calls.append(("reset",))

    def self_test(self):
        return "ok"

    def set_display(self, on):
        self.driver.calls.append(("set_display", on))

    def stop_hardware(self):
        self.driver.calls.append(("stop_hardware",))


class FakeRunner:
    """Stands in for ``zcore.runner.Runner``: records calls, never blocks.

    Futures complete only when a test calls ``complete``. ``force_stop``
    blocks until ``force_stop_release`` is set, like the real one blocks on
    ``stop_hardware``.
    """

    def __init__(self, device_cls=DemoDevice, *, name="demo_0", in_scan=False,
                 state=DeviceState.DISCONNECTED):
        self.spec = device_cls.spec()
        self.name = name
        self.bus = EventBus()
        self.state = state
        self.in_scan = in_scan
        self.is_connected = False
        self.submitted = []  # (operation, future, thread)
        self.cancels = []  # (reason, thread)
        self.force_stops = []  # thread
        self.force_stop_entered = threading.Event()
        self.force_stop_release = threading.Event()

    def submit(self, operation, priority=None):
        future = ResultFuture()
        self.submitted.append((operation, future, threading.current_thread()))
        return future

    def cancel(self, reason="cancelled"):
        self.cancels.append((reason, threading.current_thread()))

    def force_stop(self, timeout_s=5.0):
        self.force_stops.append(threading.current_thread())
        self.force_stop_entered.set()
        self.force_stop_release.wait(WAIT_S)
        return StopReport(hardware=Result.ok(), stopped={"amplitude": 0.3})

    @property
    def operations(self):
        return [operation for operation, _future, _thread in self.submitted]

    def complete(self, index, result):
        self.submitted[index][1].set_result(result)


def publish_from_thread(bus, *events):
    thread = threading.Thread(target=lambda: [bus.publish(event) for event in events])
    thread.start()
    thread.join(WAIT_S)


class QtTestCase(unittest.TestCase):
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

    def flush(self):
        for _ in range(3):
            self.app.processEvents()

    def delete_now(self, qobject):
        qobject.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)
        self.flush()

    def group_titles(self, panel):
        """Group box titles in on-screen order: the connection box, the
        groups inside the scroll area, then the device log."""

        def widgets_of(layout):
            return [layout.itemAt(i).widget() for i in range(layout.count())]

        boxes = []
        for widget in widgets_of(panel.layout()):
            if isinstance(widget, QtWidgets.QSplitter):
                for part in (widget.widget(i) for i in range(widget.count())):
                    if isinstance(part, QtWidgets.QScrollArea):
                        boxes += widgets_of(part.widget().layout())
                    else:
                        boxes.append(part)
            else:
                boxes.append(widget)
        return [box.title() for box in boxes if isinstance(box, QtWidgets.QGroupBox)]


class PanelTestCase(QtTestCase):
    def make_panel(self, runner=None, panel_cls=AutoPanel):
        self.runner = runner or FakeRunner()
        panel = panel_cls(self.runner)
        panel.resize(900, 1200)
        self.addCleanup(self.dispose, panel)
        return panel

    def dispose(self, panel):
        if isinstance(self.runner, FakeRunner):
            self.runner.force_stop_release.set()
        panel.close()
        self.delete_now(panel)

    def part(self, panel, cls, object_name):
        widget = panel.findChild(cls, object_name)
        self.assertIsNotNone(widget, f"no {cls.__name__} named {object_name!r}")
        return widget

    def button(self, panel, object_name):
        return self.part(panel, QtWidgets.QPushButton, object_name)

    def log_text(self, panel):
        return panel.log_view.toPlainText()


class WidgetMappingTests(PanelTestCase):
    def test_numeric_parameters_get_spin_boxes_with_range_and_unit(self):
        panel = self.make_panel()
        bias = self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor")
        self.assertEqual((bias.minimum(), bias.maximum()), (-10.0, 10.0))
        self.assertEqual(bias.suffix(), " V")
        current = self.part(panel, QtWidgets.QSpinBox, "current_range_editor")
        self.assertEqual((current.minimum(), current.maximum()), (1, 1000))
        self.assertEqual(current.suffix(), " nA")
        offset = self.part(panel, QtWidgets.QDoubleSpinBox, "offset_editor")
        self.assertEqual((offset.minimum(), offset.maximum()), (-1e9, 1e9))
        self.assertEqual(offset.suffix(), "")
        for name in ("bias", "current_range", "amplitude"):
            self.button(panel, f"{name}_read")
        self.assertEqual(self.button(panel, "bias_set").text(), "Set")
        self.assertIsNone(panel.findChild(QtWidgets.QPushButton, "offset_read"))

    def test_choice_bool_str_and_path_editors(self):
        panel = self.make_panel()
        combo = self.part(panel, QtWidgets.QComboBox, "time_constant_editor")
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], ["10 ms", "30 ms", "100 ms"])
        self.assertEqual([combo.itemData(i) for i in range(combo.count())], [8, 9, 10])
        self.part(panel, QtWidgets.QCheckBox, "output_enabled_editor")
        self.part(panel, QtWidgets.QLineEdit, "reference_file_editor")
        self.part(panel, QtWidgets.QLineEdit, "note_editor")

    def test_read_only_parameter_is_a_value_label_with_read(self):
        panel = self.make_panel()
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "temperature_value").text(), "—")
        self.button(panel, "temperature_read")
        self.assertIsNone(panel.findChild(QtWidgets.QWidget, "temperature_editor"))
        self.assertIsNone(panel.findChild(QtWidgets.QPushButton, "temperature_set"))

    def test_ramped_parameter_has_ramp_button_progress_and_stop(self):
        panel = self.make_panel()
        self.assertEqual(self.button(panel, "amplitude_set").text(), "Ramp")
        progress = self.part(panel, QtWidgets.QProgressBar, "amplitude_progress")
        self.assertEqual(progress.value(), 0)
        self.button(panel, "amplitude_stop")
        self.assertIsNone(panel.findChild(QtWidgets.QProgressBar, "bias_progress"))

    def test_arrays_multi_parameters_triggers_and_actions(self):
        panel = self.make_panel()
        spectrum = self.part(panel, pg.PlotWidget, "spectrum_plot")
        self.assertEqual(len(spectrum.getPlotItem().listDataItems()), 1)
        frame = self.part(panel, pg.PlotWidget, "frame_plot")
        images = [item for item in frame.getPlotItem().items if isinstance(item, pg.ImageItem)]
        self.assertEqual(len(images), 1)
        self.button(panel, "spectrum_read")
        for component in ("X", "Y", "R"):
            self.part(panel, QtWidgets.QLabel, f"{component}_value")
        self.button(panel, "outputs_read")
        self.assertEqual(self.button(panel, "ping_button").text(), "Trigger")
        self.assertEqual(self.button(panel, "auto_phase_button").text(), "Auto phase")
        self.assertEqual(self.button(panel, "reset_button").text(), "Reset")
        self.assertEqual(self.button(panel, "self_test_button").text(), "Self-test")
        self.button(panel, "set_display_on")
        self.button(panel, "set_display_off")
        # Long trigger and long action: busy indicator (hidden until run) and Stop.
        for name in ("sweep", "home"):
            busy = self.part(panel, QtWidgets.QProgressBar, f"{name}_busy")
            self.assertTrue(busy.isHidden())
            self.button(panel, f"{name}_stop")
        for name in ("ping", "auto_phase", "reset"):
            self.assertIsNone(panel.findChild(QtWidgets.QPushButton, f"{name}_stop"))

    def test_connection_state_line_and_device_log(self):
        panel = self.make_panel()
        self.part(panel, QtWidgets.QLineEdit, "address")
        self.button(panel, "connect")
        self.button(panel, "disconnect")
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "state").text(), "State: disconnected")
        log = self.part(panel, QtWidgets.QPlainTextEdit, "device_log")
        self.assertTrue(log.isReadOnly())
        self.assertEqual(log.maximumBlockCount(), 500)

    def test_integer_address_gets_a_spin_box(self):
        from zcore.devices import Connection

        class IntAddressDevice(DemoDevice):
            connection = Connection(address=int)

        panel = self.make_panel(FakeRunner(IntAddressDevice))
        self.part(panel, QtWidgets.QSpinBox, "address").setValue(7)
        self.button(panel, "connect").click()
        self.assertEqual(self.runner.operations, [Operation.connect(7, source=Source.PANEL)])

    def test_groups_rows_and_hidden_parameters(self):
        panel = self.make_panel()
        self.assertEqual(
            self.group_titles(panel),
            ["Connection", "Source", "Lock-in", "Files", "Parameters", "Arrays", "Actions", "Device log"],
        )
        source = next(b for b in panel.findChildren(QtWidgets.QGroupBox) if b.title() == "Source")
        form = source.layout()
        labels = [
            form.itemAt(row, QtWidgets.QFormLayout.ItemRole.LabelRole).widget().text()
            for row in range(form.rowCount())
        ]
        self.assertEqual(labels, ["amplitude", "bias", "current_range", "output_enabled"])
        with self.assertRaises(KeyError):
            panel.widget_for("secret")
        self.assertIsNone(panel.findChild(QtWidgets.QLabel, "secret_value"))
        # Events for a hidden parameter are ignored.
        self.runner.bus.publish(ValueChanged("demo_0", "secret", 3.0, "poll"))
        self.flush()


class FloatEditorTests(QtTestCase):
    """Float editors show significant digits and accept scientific notation,
    so values far below 1e-6 (currents) can be shown and entered."""

    def spin(self, unit="A", low=-1.05, high=1.05):
        spin = _FloatSpinBox()
        spin.setRange(low, high)
        spin.setSuffix(f" {unit}")
        self.addCleanup(spin.deleteLater)
        return spin

    def test_small_values_are_shown(self):
        spin = self.spin()
        spin.setValue(2.5e-7)
        self.assertEqual(spin.value(), 2.5e-7)
        self.assertEqual(spin.text(), "2.5e-07 A")
        spin.setValue(0.75)
        self.assertEqual(spin.text(), "0.75 A")

    def test_scientific_text_is_accepted(self):
        spin = self.spin()
        acceptable = QtGui.QValidator.State.Acceptable
        self.assertEqual(spin.validate("1e-9 A", 0)[0], acceptable)
        self.assertEqual(spin.valueFromText("1e-9 A"), 1e-9)
        self.assertEqual(spin.validate("1e-", 0)[0], QtGui.QValidator.State.Intermediate)
        self.assertEqual(spin.validate("abc", 0)[0], QtGui.QValidator.State.Invalid)
        self.assertNotEqual(spin.validate("5 A", 0)[0], acceptable)  # above the limit

    def test_an_arrow_step_is_never_a_whole_unit_from_a_small_value(self):
        spin = self.spin()
        spin.setValue(2.5e-7)
        spin.stepBy(1)
        self.assertLess(spin.value(), 1e-6)


class AsynchronousCallTests(PanelTestCase):
    def test_buttons_submit_panel_operations_and_return_at_once(self):
        panel = self.make_panel()
        self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor").setValue(1.5)
        self.part(panel, QtWidgets.QComboBox, "time_constant_editor").setCurrentIndex(2)
        self.part(panel, QtWidgets.QCheckBox, "output_enabled_editor").setChecked(True)
        self.part(panel, QtWidgets.QLineEdit, "reference_file_editor").setText("C:/maps/ref.csv")
        self.part(panel, QtWidgets.QLineEdit, "address").setText("GPIB0::8::INSTR")
        started = time.monotonic()
        for name in (
            "bias_set", "time_constant_set", "output_enabled_set", "reference_file_set",
            "temperature_read", "outputs_read", "spectrum_read", "ping_button",
            "auto_phase_button", "reset_button", "set_display_off", "connect", "disconnect",
        ):
            self.button(panel, name).click()
        self.assertLess(time.monotonic() - started, 1.0)
        panel_source = Source.PANEL
        self.assertEqual(
            self.runner.operations,
            [
                Operation.set("bias", 1.5, source=panel_source),
                Operation.set("time_constant", 10, source=panel_source),
                Operation.set("output_enabled", True, source=panel_source),
                Operation.set("reference_file", "C:/maps/ref.csv", source=panel_source),
                Operation.get("temperature", source=panel_source),
                Operation.get("outputs", source=panel_source),
                Operation.get("spectrum", source=panel_source),
                Operation.set("ping", 1, source=panel_source),
                Operation.call("auto_phase", source=panel_source),
                Operation.call("reset", source=panel_source),
                Operation.call("set_display", False, source=panel_source),
                Operation.connect("GPIB0::8::INSTR", source=panel_source),
                Operation.disconnect(source=panel_source),
            ],
        )
        main = threading.main_thread()
        self.assertTrue(all(thread is main for _op, _f, thread in self.runner.submitted))
        # None of the futures completed, and the GUI keeps running.
        self.assertFalse(any(future.done() for _op, future, _t in self.runner.submitted))
        timer_fired = []
        QtCore.QTimer.singleShot(0, lambda: timer_fired.append(True))
        self.wait_until(lambda: timer_fired)

    def test_empty_address_is_not_submitted(self):
        panel = self.make_panel()
        self.button(panel, "connect").click()
        self.assertEqual(self.runner.operations, [])
        self.assertIn("Enter an address", self.log_text(panel))

    def test_failed_result_is_logged_once(self):
        panel = self.make_panel()
        self.button(panel, "bias_set").click()
        self.button(panel, "note_set").click()
        # Completed on a worker thread; logged on the GUI thread.
        threading.Thread(
            target=self.runner.complete, args=(0, Result.failed("device is not connected"))
        ).start()
        self.wait_until(lambda: "device is not connected" in self.log_text(panel))
        self.assertIn("set bias=0.0: failed: device is not connected", self.log_text(panel))
        # The Runner logged this reason itself, so the future adds nothing.
        reason = "outside device limit: 'x'"
        self.runner.bus.publish(LogEntry("demo_0", "warning", f"set note='' from panel rejected: {reason}"))
        self.runner.complete(1, Result.failed(reason))
        self.flush()
        self.assertEqual(self.log_text(panel).count(reason), 1)

    def test_ok_result_is_not_logged(self):
        panel = self.make_panel()
        self.button(panel, "bias_read").click()
        self.runner.complete(0, Result.ok(1.0))
        self.flush()
        self.assertEqual(self.log_text(panel), "")


class EventTests(PanelTestCase):
    def test_event_from_worker_thread_updates_label_on_gui_thread(self):
        panel = self.make_panel()
        slot_threads = []
        panel.bridge.value_changed.connect(
            lambda event: slot_threads.append(QtCore.QThread.currentThread() is self.app.thread())
        )
        label = self.part(panel, QtWidgets.QLabel, "temperature_value")
        publish_from_thread(
            self.runner.bus,
            ValueChanged("demo_0", "temperature", 1.25, "poll"),
            ValueChanged("other_device", "temperature", 99.0, "poll"),
        )
        self.wait_until(lambda: label.text() == "1.25 K")
        self.flush()
        self.assertEqual(label.text(), "1.25 K")
        self.assertEqual(slot_threads, [True, True])

    def test_values_fill_labels_components_choices_and_arrays(self):
        panel = self.make_panel()
        name = "demo_0"
        publish_from_thread(
            self.runner.bus,
            ValueChanged(name, "time_constant", 9, "poll"),
            ValueChanged(name, "X", 0.001, "poll"),
            ValueChanged(name, "Y", -0.002, "poll"),
            ValueChanged(name, "spectrum", [1.0, 3.0, 2.0], "panel"),
            ValueChanged(name, "frame", [[1.0, 2.0], [3.0, 4.0]], "panel"),
        )
        self.wait_until(lambda: self.part(panel, QtWidgets.QLabel, "Y_value").text() == "-0.002 V")
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "time_constant_value").text(), "30 ms")
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "X_value").text(), "0.001 V")
        curve = self.part(panel, pg.PlotWidget, "spectrum_plot").getPlotItem().listDataItems()[0]
        self.assertEqual(list(curve.getData()[1]), [1.0, 3.0, 2.0])
        frame = self.part(panel, pg.PlotWidget, "frame_plot")
        image = next(item for item in frame.getPlotItem().items if isinstance(item, pg.ImageItem))
        self.assertEqual(image.image.shape, (2, 2))

    def test_runner_reads_fill_editors_but_polls_do_not(self):
        panel = self.make_panel()
        editor = self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor")
        combo = self.part(panel, QtWidgets.QComboBox, "time_constant_editor")
        self.runner.bus.publish(ValueChanged("demo_0", "bias", 2.5, "runner"))
        self.runner.bus.publish(ValueChanged("demo_0", "time_constant", 10, "runner"))
        self.flush()
        self.assertEqual(editor.value(), 2.5)
        self.assertEqual(combo.currentText(), "100 ms")
        editor.setValue(1.0)
        self.runner.bus.publish(ValueChanged("demo_0", "bias", 3.0, "poll"))
        self.flush()
        self.assertEqual(editor.value(), 1.0)
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "bias_value").text(), "3 V")

    def test_state_unknown_and_errors_show_in_state_line_and_log(self):
        panel = self.make_panel()
        state = self.part(panel, QtWidgets.QLabel, "state")
        publish_from_thread(
            self.runner.bus,
            StateChanged("demo_0", "idle"),
            LogEntry("demo_0", "error", "get bias failed: OSError: no reply"),
            StateChanged("demo_0", "unknown", "get bias failed: OSError: no reply"),
        )
        self.wait_until(lambda: "state unknown" in state.text())
        self.assertEqual(state.text(), "State: state unknown (get bias failed: OSError: no reply)")
        log = self.log_text(panel)
        self.assertIn("[ERROR] get bias failed: OSError: no reply", log)
        self.assertIn("[WARNING] State state unknown: get bias failed", log)

    def test_panel_starts_from_the_runner_state(self):
        panel = self.make_panel(FakeRunner(state=DeviceState.UNKNOWN))
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "state").text(), "State: state unknown")

    def test_state_line_shows_the_identity_of_a_connected_device(self):
        runner = FakeRunner(state=DeviceState.IDLE)
        runner.identity = "Fake,DEMO,0,1.0"
        panel = self.make_panel(runner)
        state = self.part(panel, QtWidgets.QLabel, "state")
        self.assertEqual(state.text(), "State: idle | Identity: Fake,DEMO,0,1.0")
        runner.identity = ""
        runner.bus.publish(StateChanged("demo_0", "disconnected"))
        self.wait_until(lambda: "disconnected" in state.text())
        self.assertNotIn("Identity", state.text())

    def test_ramp_progress_and_stop_cancels_without_blocking(self):
        panel = self.make_panel()
        progress = self.part(panel, QtWidgets.QProgressBar, "amplitude_progress")
        self.part(panel, QtWidgets.QDoubleSpinBox, "amplitude_editor").setValue(1.0)
        self.button(panel, "amplitude_set").click()
        self.assertEqual(self.runner.operations, [Operation.set("amplitude", 1.0, source=Source.PANEL)])
        publish_from_thread(self.runner.bus, Progress("demo_0", "amplitude", 0.25, 0.25))
        self.wait_until(lambda: progress.value() == 250)
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "amplitude_value").text(), "0.25 V")
        self.button(panel, "amplitude_stop").click()
        self.assertEqual(self.runner.cancels, [("stopped from the panel", threading.main_thread())])
        self.assertEqual(self.runner.force_stops, [])

    def test_long_action_shows_busy_and_stop_force_stops_off_the_gui_thread(self):
        panel = self.make_panel()
        home = self.button(panel, "home_button")
        busy = self.part(panel, QtWidgets.QProgressBar, "home_busy")
        home.click()
        self.assertFalse(busy.isHidden())
        self.assertFalse(home.isEnabled())
        started = time.monotonic()
        self.button(panel, "home_stop").click()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(self.runner.force_stop_entered.wait(WAIT_S))
        self.assertEqual(len(self.runner.force_stops), 1)
        self.assertIsNot(self.runner.force_stops[0], threading.main_thread())
        # A second click while the first force stop runs does not start another.
        self.button(panel, "home_stop").click()
        self.flush()
        self.runner.force_stop_release.set()
        self.wait_until(lambda: "Force stop done: stop_hardware: ok; ramps stopped at amplitude=0.3" in self.log_text(panel))
        self.assertEqual(len(self.runner.force_stops), 1)
        # The action ends (cancelled by the stop): busy off, button back.
        self.runner.complete(0, Result.cancelled(reason="force stop"))
        self.wait_until(lambda: busy.isHidden())
        self.assertTrue(home.isEnabled())


class ScanLockTests(PanelTestCase):
    LOCKED = ("reset_button", "self_test_button", "connect", "disconnect")
    STAY = (
        "bias_set", "amplitude_set", "time_constant_set", "note_set", "ping_button",
        "sweep_button", "auto_phase_button", "home_button", "set_display_on",
        "bias_read", "temperature_read", "outputs_read", "spectrum_read", "amplitude_stop", "home_stop",
    )

    def assert_in_scan(self, panel, in_scan):
        for name in self.LOCKED:
            self.assertEqual(self.button(panel, name).isEnabled(), not in_scan, name)
        self.assertEqual(panel.findChild(QtWidgets.QWidget, "address").isEnabled(), not in_scan)
        for name in self.STAY:
            self.assertTrue(self.button(panel, name).isEnabled(), name)
        label = panel.findChild(QtWidgets.QLabel, "scan_paused")
        self.assertEqual(label.isHidden(), not in_scan)
        self.assertEqual(label.text(), "Live readings paused during scan")

    def test_settings_stay_usable_during_a_scan(self):
        panel = self.make_panel()
        self.assert_in_scan(panel, False)
        publish_from_thread(self.runner.bus, ScanAdmission("demo_0", True))
        self.wait_until(lambda: not self.button(panel, "connect").isEnabled())
        self.assert_in_scan(panel, True)
        publish_from_thread(self.runner.bus, ScanAdmission("other_device", False))
        self.flush()
        self.assert_in_scan(panel, True)
        publish_from_thread(self.runner.bus, ScanAdmission("demo_0", False))
        self.wait_until(lambda: self.button(panel, "connect").isEnabled())
        self.assert_in_scan(panel, False)

    def test_panel_built_during_a_scan(self):
        self.assert_in_scan(self.make_panel(FakeRunner(in_scan=True)), True)

    def test_finished_changes_are_reported_with_the_shown_value(self):
        panel = self.make_panel()
        changes = []
        panel.panel_changed.connect(changes.append)
        for operation, expected in (
            (Operation.set("bias", 0.5, source=Source.PANEL), "bias changed to 0.5 V"),
            (Operation.set("ping", 1, source=Source.PANEL), "ping"),
            (Operation.call("home", source=Source.PANEL), "home"),
            (Operation.get("bias", source=Source.PANEL), None),
        ):
            changes.clear()
            count = len(self.runner.submitted)
            panel._submit(operation)
            self.runner.complete(count, Result.ok(None))
            self.flush()
            self.assertEqual(changes, [expected] if expected else [])
        panel._submit(Operation.set("bias", 0.5, source=Source.PANEL))
        self.runner.complete(len(self.runner.submitted) - 1, Result.failed("outside device limit"))
        self.flush()
        self.assertEqual(changes, [])

    def test_busy_long_action_stays_disabled_after_the_scan(self):
        panel = self.make_panel()
        self.button(panel, "home_button").click()
        self.runner.bus.publish(ScanAdmission("demo_0", True))
        self.runner.bus.publish(ScanAdmission("demo_0", False))
        self.flush()
        self.assertFalse(self.button(panel, "home_button").isEnabled())
        self.assertTrue(self.button(panel, "auto_phase_button").isEnabled())


class CustomPanel(AutoPanel):
    def build(self):
        super().build()
        self.custom_label = self.add(QtWidgets.QLabel("custom view"), "Custom")
        self.hide("note")


class CustomizationTests(PanelTestCase):
    def test_add_hide_and_widget_for(self):
        panel = self.make_panel(panel_cls=CustomPanel)
        boxes = {box.title(): box for box in panel.findChildren(QtWidgets.QGroupBox)}
        self.assertIn("Custom", boxes)
        self.assertIs(panel.custom_label.parent(), boxes["Custom"])
        self.assertEqual(self.group_titles(panel)[-2:], ["Custom", "Device log"])
        with self.assertRaises(KeyError):
            panel.widget_for("note")
        self.assertIsNone(panel.findChild(QtWidgets.QLineEdit, "note_editor"))
        self.runner.bus.publish(ValueChanged("demo_0", "note", "ignored", "poll"))
        self.flush()
        row = panel.widget_for("bias")
        self.assertIsNotNone(row.findChild(QtWidgets.QDoubleSpinBox, "bias_editor"))
        self.assertIsNotNone(panel.widget_for("outputs").findChild(QtWidgets.QLabel, "R_value"))
        self.assertIsNotNone(panel.widget_for("home").findChild(QtWidgets.QPushButton, "home_stop"))

    def test_hiding_every_row_of_a_group_hides_the_group(self):
        panel = self.make_panel()
        panel.hide("reference_file")
        panel.hide("note")
        files = next(b for b in panel.findChildren(QtWidgets.QGroupBox) if b.title() == "Files")
        self.assertTrue(files.isHidden())
        with self.assertRaises(KeyError):
            panel.hide("note")

    def test_hide_without_a_name_hides_the_panel(self):
        panel = self.make_panel()
        panel.show()
        panel.hide()
        self.assertTrue(panel.isHidden())


class LayoutTests(PanelTestCase):
    def test_a_long_panel_scrolls_and_the_window_can_shrink(self):
        panel = self.make_panel()
        for index in range(60):
            panel.add(QtWidgets.QLabel(f"extra row {index}"), "Extras")
        scroll = self.part(panel, QtWidgets.QScrollArea, "parameters_scroll")
        content_height = scroll.widget().minimumSizeHint().height()
        self.assertGreater(content_height, 600)
        self.assertLess(panel.minimumSizeHint().height(), 400)
        panel.show()
        panel.resize(panel.width(), 400)
        self.app.processEvents()
        self.assertEqual(panel.height(), 400)
        self.assertTrue(scroll.verticalScrollBar().maximum() > 0)

    def test_rows_and_added_groups_live_in_the_scroll_area(self):
        panel = self.make_panel()
        scroll = self.part(panel, QtWidgets.QScrollArea, "parameters_scroll")
        extra = panel.add(QtWidgets.QLabel("extra"), "Extras")
        self.assertTrue(scroll.widget().isAncestorOf(panel.widget_for("bias")))
        self.assertTrue(scroll.widget().isAncestorOf(extra))
        self.assertFalse(scroll.widget().isAncestorOf(panel.log_view))
        self.assertFalse(scroll.widget().isAncestorOf(panel.address_edit))


class EventBridgeTests(QtTestCase):
    def make_bridge(self, bus):
        bridge = QtEventBridge(bus)
        received = []
        bridge.event.connect(
            lambda item: received.append((item, QtCore.QThread.currentThread() is self.app.thread()))
        )
        return bridge, received

    def test_events_from_many_threads_arrive_on_the_gui_thread(self):
        bus = EventBus()
        bridge, received = self.make_bridge(bus)
        typed = []
        bridge.log_entry.connect(typed.append)
        threads = [
            threading.Thread(
                target=lambda n=n: [bus.publish(LogEntry("d", "info", f"{n}-{i}")) for i in range(50)]
            )
            for n in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT_S)
        self.wait_until(lambda: len(received) == 200)
        self.assertTrue(all(on_gui for _item, on_gui in received))
        self.assertEqual(len(typed), 200)
        for n in range(4):  # each publisher's events stay in order
            mine = [item.message for item, _ in received if item.message.startswith(f"{n}-")]
            self.assertEqual(mine, [f"{n}-{i}" for i in range(50)])
        bridge.close()

    def test_events_published_on_the_gui_thread_are_queued_in_order(self):
        bus = EventBus()
        bridge, received = self.make_bridge(bus)
        publish_from_thread(bus, ValueChanged("d", "a", 1, "poll"))
        bus.publish(ValueChanged("d", "a", 2, "poll"))  # GUI thread: queued, not delivered at once
        self.assertEqual(received, [])
        bridge.post("after")
        self.wait_until(lambda: len(received) == 3)
        self.assertEqual([getattr(item, "value", item) for item, _ in received], [1, 2, "after"])
        bridge.close()

    def test_close_unsubscribes_and_drops_queued_items(self):
        bus = EventBus()
        bridge, received = self.make_bridge(bus)
        bus.publish(ValueChanged("d", "a", 1, "poll"))
        bridge.close()
        bridge.close()
        bus.publish(ValueChanged("d", "a", 2, "poll"))
        self.flush()
        self.assertEqual(received, [])
        self.assertTrue(bridge.closed)
        self.assertEqual(bus._handlers, {})

    def test_deleting_the_bridge_unsubscribes(self):
        bus = EventBus()
        parent = QtCore.QObject()
        bridge = QtEventBridge(bus, parent=parent)
        (handler,) = bus._handlers
        self.delete_now(parent)
        self.assertEqual(bus._handlers, {})
        # A Runner thread that took the handler just before the deletion
        # posts into a deleted Qt object: dropped without an exception.
        errors = []
        thread = threading.Thread(target=lambda: self._call(handler, errors))
        thread.start()
        thread.join(WAIT_S)
        self.assertEqual(errors, [])
        self.assertTrue(bridge.closed)

    @staticmethod
    def _call(handler, errors):
        try:
            handler(ValueChanged("d", "a", 1, "poll"))
        except Exception as exc:  # pragma: no cover - reported by the assertion
            errors.append(exc)


class RealRunnerTests(PanelTestCase):
    """The panel against ``zcore.runner.Runner`` and a fake driver."""

    def make_real_panel(self):
        self.driver = DemoDriver()
        runner = Runner(DemoDevice(driver=self.driver), name="demo_0")
        self.addCleanup(runner.shutdown, 2.0)
        return self.make_panel(runner)

    def test_connect_set_and_read_through_the_queue(self):
        panel = self.make_real_panel()
        self.part(panel, QtWidgets.QLineEdit, "address").setText("SIM::1")
        self.button(panel, "connect").click()
        state = self.part(panel, QtWidgets.QLabel, "state")
        self.wait_until(lambda: state.text().startswith("State: idle"), message=state.text())
        self.assertIn(("connect", "SIM::1"), self.driver.calls)
        self.assertEqual(state.text(), "State: idle | Identity: Fake,DEMO,0,1.0")
        # Connect reads every parameter once; labels and editors start filled.
        self.wait_until(lambda: self.part(panel, QtWidgets.QLabel, "bias_value").text() == "0.5 V")
        self.assertEqual(self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor").value(), 0.5)
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "time_constant_value").text(), "30 ms")
        self.assertEqual(self.part(panel, QtWidgets.QLabel, "R_value").text(), "0.00224 V")
        self.assertIn("Connected to 'SIM::1'", self.log_text(panel))
        self.assertIn("[Limits] offset has no device limit", self.log_text(panel))

        self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor").setValue(-2.0)
        self.button(panel, "bias_set").click()
        self.wait_until(lambda: ("set_bias", -2.0) in self.driver.calls)
        self.driver.values["temperature"] = 3.5
        self.button(panel, "temperature_read").click()
        self.wait_until(lambda: self.part(panel, QtWidgets.QLabel, "temperature_value").text() == "3.5 K")
        self.button(panel, "spectrum_read").click()
        curve = self.part(panel, pg.PlotWidget, "spectrum_plot").getPlotItem().listDataItems()[0]
        self.wait_until(lambda: curve.getData()[1] is not None and len(curve.getData()[1]) == 5)

    def test_set_does_not_block_while_the_driver_is_stuck(self):
        panel = self.make_real_panel()
        self.part(panel, QtWidgets.QLineEdit, "address").setText("SIM::1")
        self.button(panel, "connect").click()
        state = self.part(panel, QtWidgets.QLabel, "state")
        self.wait_until(lambda: state.text().startswith("State: idle"), message=state.text())
        self.driver.hold_set = True
        self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor").setValue(1.0)
        started = time.monotonic()
        self.button(panel, "bias_set").click()
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(self.driver.set_entered.wait(WAIT_S))
        # The GUI thread keeps running while the driver call is held.
        timer_fired = []
        QtCore.QTimer.singleShot(0, lambda: timer_fired.append(True))
        self.wait_until(lambda: timer_fired and state.text().startswith("State: busy"), message=state.text())
        self.driver.set_release.set()
        self.wait_until(lambda: self.part(panel, QtWidgets.QLabel, "bias_value").text() == "1 V")
        self.wait_until(lambda: state.text().startswith("State: idle"), message=state.text())

    def test_path_setting_and_reset_action(self):
        panel = self.make_real_panel()
        self.part(panel, QtWidgets.QLineEdit, "address").setText("SIM::1")
        self.button(panel, "connect").click()
        self.wait_until(lambda: self.part(panel, QtWidgets.QLabel, "state").text().startswith("State: idle"))
        self.part(panel, QtWidgets.QLineEdit, "reference_file_editor").setText("maps/ref.csv")
        self.button(panel, "reference_file_set").click()
        self.button(panel, "reset_button").click()
        self.wait_until(lambda: "reset() done (panel)" in self.log_text(panel))
        self.assertIn(("set_reference_file", Path("maps/ref.csv")), self.driver.calls)
        self.assertIn(("reset",), self.driver.calls)

    def connect_real(self, panel):
        self.part(panel, QtWidgets.QLineEdit, "address").setText("SIM::1")
        self.button(panel, "connect").click()
        state = self.part(panel, QtWidgets.QLabel, "state")
        self.wait_until(lambda: state.text().startswith("State: idle"), message=state.text())

    def test_ramp_progress_and_stop_with_the_real_runner(self):
        panel = self.make_real_panel()
        self.connect_real(panel)
        progress = self.part(panel, QtWidgets.QProgressBar, "amplitude_progress")
        self.part(panel, QtWidgets.QDoubleSpinBox, "amplitude_editor").setValue(1.0)
        self.button(panel, "amplitude_set").click()  # 0.5 V/s: about 2 s
        self.wait_until(lambda: progress.value() > 0, message="no ramp progress")
        self.button(panel, "amplitude_stop").click()
        self.wait_until(lambda: "Ramp of amplitude stopped at" in self.log_text(panel), message=self.log_text(panel))
        self.assertLess(progress.value(), 1000)

    def test_a_setting_changed_during_a_scan_of_the_real_runner(self):
        panel = self.make_real_panel()
        self.connect_real(panel)
        disconnect = self.button(panel, "disconnect")
        changes = []
        panel.panel_changed.connect(changes.append)
        self.assertTrue(self.runner.begin_scan())
        self.wait_until(lambda: not disconnect.isEnabled())
        self.part(panel, QtWidgets.QDoubleSpinBox, "bias_editor").setValue(0.25)
        self.button(panel, "bias_set").click()
        self.wait_until(lambda: changes == ["bias changed to 0.25 V"], message=self.log_text(panel))
        self.runner.end_scan()
        self.wait_until(lambda: disconnect.isEnabled())

    def test_long_action_stop_force_stops_the_real_runner(self):
        panel = self.make_real_panel()
        self.connect_real(panel)
        self.button(panel, "home_stop").click()
        self.wait_until(lambda: "Force stop done" in self.log_text(panel), message=self.log_text(panel))
        self.assertIn(("stop_hardware",), self.driver.calls)

    def test_not_connected_is_logged_from_the_result(self):
        panel = self.make_real_panel()
        self.button(panel, "bias_read").click()
        self.wait_until(lambda: "get bias: failed: device is not connected" in self.log_text(panel))


if __name__ == "__main__":
    unittest.main()
