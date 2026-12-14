"""The Device Manager window and its start (phase 2 PR 6, ADR 005).

Offscreen Qt with mock_device, sim_device and fake old-style drivers. Search
runs only fake listings: no VISA library, serial port, Kinesis or NI library
is touched. sim_device's ``WRONG`` and ``NOREPLY`` addresses stand in for a
wrong or silent instrument.
"""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtGui, QtWidgets

import start_zmeter
from core.device_management.device_manager_start import DeviceManagerStart
from core.device_management.models import DriverConfigSpec
from core.device_management.registry import DriverRegistration, build_default_registry
from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from tests.offline_visa import offline_runtime_services
from zcore.device_config import (
    DeviceConfig,
    DeviceEntry,
    FoundAddress,
    KnownAddress,
    SearchResult,
    load_device_config,
)
from zcore.session import DeviceStatus
from zui.device_manager import window as window_module
from zui.device_manager.add_dialog import AddDeviceDialog
from zui.device_manager.window import CANCEL, EMPTY, IMPORT, PREVIOUS, SAVE, YES

REPO_ROOT = Path(__file__).resolve().parents[1]
WAIT_S = 5.0


class FakeSearch:
    """A Search that returns a fixed result and counts its calls."""

    def __init__(self, found=(), lines=(("info", "VISA: fake"),)):
        self.found = tuple(found)
        self.lines = tuple(lines)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return SearchResult(self.found, self.lines, time.time())


class OldStylePanel(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.connected = False


def old_style_registration(driver_id="old_style", probe=True):
    """An old-style driver whose panel can connect by itself."""
    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id=driver_id, connection_fields={}, address_kind="vendor", address_hint="any text"
        ),
        factory=OldStylePanel,
        terminate=lambda panel: None,
        startup_connect=lambda panel, _connection, _timeout: setattr(panel, "connected", True) or True,
        disconnect=lambda panel: setattr(panel, "connected", False),
        is_connected=(lambda panel: panel.connected) if probe else None,
    )


class WindowTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make(self, entries=(), *, search=None, known=None, registry=None):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.working = Path(self.temp.name) / "config" / "device_config.json"
        # Real sr860 panels list VISA when built; never reach the VISA library.
        self.services = offline_runtime_services()
        self.addCleanup(self.services.shutdown)
        self.search = search or FakeSearch()
        self.start = DeviceManagerStart(
            self.services,
            repository_root=REPO_ROOT,
            working_path=self.working,
            registry=registry,
            search=self.search,
        )
        if known is not None:
            self.start.known = known
        self.addCleanup(self._teardown)
        self.start.load(DeviceConfig(devices=tuple(entries)))
        self.window = self.start.create_window()
        self.answers: list[str] = []
        self.questions: list[str] = []
        self.window.ask = self._ask
        self.window.show()
        self.app.processEvents()
        return self.window

    def _ask(self, title, text, choices, default):
        self.questions.append(title)
        keys = [key for key, _label in choices]
        answer = self.answers.pop(0) if self.answers else default
        self.assertIn(answer, keys)
        return answer

    def _teardown(self):
        self.start.stop_watching()
        if not self.window.has_entered:
            self.window._quitting = True
        self.window.close()
        self.window.deleteLater()
        report = self.start.manager.teardown_all()
        self.app.processEvents()
        self.assertTrue(report.succeeded, report)

    @property
    def session(self):
        return self.start.session

    def wait_for(self, predicate, what):
        until = time.monotonic() + WAIT_S
        while time.monotonic() < until:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.002)
        self.fail(f"timed out waiting for {what}")

    def wait_status(self, name, *statuses):
        self.wait_for(lambda: self.session.device(name).status in statuses, f"{name} in {statuses}")
        self.app.processEvents()
        return self.session.device(name)

    def row(self, name):
        # The table follows the Session's events through a queued bridge.
        for _ in range(3):
            self.app.processEvents()
        return self.window._rows[name]

    def cell(self, name, column):
        return self.window.table.item(self.row(name), column).text()

    def address_box(self, name):
        return self.window.table.cellWidget(self.row(name), window_module.ADDRESS_COLUMN)

    def actions(self, name):
        return self.window.table.cellWidget(self.row(name), window_module.ACTIONS_COLUMN)


class ListEditingTests(WindowTestCase):
    def test_add_uses_default_names_and_refuses_a_taken_name(self):
        self.make()
        first = self.window.add("sim_device", address="SIM::A")
        second = self.window.add("sim_device", address="SIM::B")
        self.assertEqual((first.name, second.name), ("sim_device_0", "sim_device_1"))
        self.assertIsNone(self.window.add("mock_device", name="sim_device_0"))
        self.assertEqual(self.session.names, ("sim_device_0", "sim_device_1"))
        self.assertTrue(any("already used" in line for line in self.window.log_lines()))
        self.actions("sim_device_0").remove_button.click()  # no question
        self.assertEqual(self.questions, [])
        self.assertEqual(self.session.names, ("sim_device_1",))
        self.assertEqual(self.window.add("sim_device", address="SIM::C").name, "sim_device_0")
        self.app.processEvents()
        self.assertEqual(self.window.table.rowCount(), 2)

    def test_add_dialog_proposes_the_next_free_name_and_checks_it(self):
        self.make([DeviceEntry(name="sr860_0", driver="sr860", address="GPIB0::6::INSTR")])
        drivers = [self.window.drivers[d] for d in ("mock_device", "sr860")]
        dialog = AddDeviceDialog(drivers, self.session.names, self.window.address_helper)
        dialog.select_driver("sr860")
        self.assertEqual(dialog.name, "sr860_1")
        dialog.name_edit.setText("sr860_0")
        self.assertIn("already used", dialog.problem())
        self.assertFalse(dialog.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled())
        dialog.name_edit.setText("lockin_top")
        self.assertEqual(dialog.problem(), "")
        dialog.deleteLater()

    def test_add_lists_only_available_drivers(self):
        self.make()
        self.assertNotIn("demo_device", self.window.addable_drivers)
        self.assertIn("demo_device", self.window.drivers)

    def test_rename_in_the_table_and_a_refused_rename_is_reverted(self):
        self.make([
            DeviceEntry(name="sim_device_0", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        item = self.window.table.item(self.row("sim_device_0"), window_module.NAME_COLUMN)
        item.setText("lockin")
        self.assertEqual(self.session.names, ("lockin", "mock_device_0"))
        self.assertTrue(any("will not find the device" in line for line in self.window.log_lines()))
        item = self.window.table.item(self.row("lockin"), window_module.NAME_COLUMN)
        item.setText("mock_device_0")
        self.assertEqual(self.session.names, ("lockin", "mock_device_0"))
        self.assertEqual(self.cell("lockin", window_module.NAME_COLUMN), "lockin")

    def test_a_name_that_is_used_or_not_valid_is_marked_while_typed(self):
        self.make([
            DeviceEntry(name="lockin", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        table = self.window.table
        item = table.item(self.row("lockin"), window_module.NAME_COLUMN)
        self.assertTrue(item.flags() & QtCore.Qt.ItemFlag.ItemIsEditable)
        self.assertEqual(item.toolTip(), "Double-click to rename")
        delegate = table.itemDelegateForColumn(window_module.NAME_COLUMN)
        editor = delegate.createEditor(table.viewport(), QtWidgets.QStyleOptionViewItem(), table.indexFromItem(item))
        label = self.window.name_problem_label
        for text, problem in (
            ("mock_device_0", "already used"),
            ("2nd", "must start with a letter"),
            ("lock in", "must start with a letter"),
            ("lockin", ""),
            ("lockin_2", ""),
        ):
            editor.setText(text)
            if problem:
                self.assertIn(problem, label.text(), text)
                self.assertFalse(label.isHidden(), text)
                self.assertIn(window_module.BAD_NAME_BACKGROUND, editor.styleSheet())
            else:
                self.assertTrue(label.isHidden(), text)
                self.assertEqual(editor.styleSheet(), "")
        editor.setText("2nd")
        editor.deleteLater()
        self.app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents)
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.assertTrue(label.isHidden())  # the mark goes with the editor

    def test_a_connected_device_says_how_to_rename_it(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        item = self.window.table.item(self.row("sim"), window_module.NAME_COLUMN)
        self.assertFalse(item.flags() & QtCore.Qt.ItemFlag.ItemIsEditable)
        self.assertEqual(item.toolTip(), "Disconnect the device to rename it")

    def test_name_and_driver_columns_are_wide_and_identity_is_not_stretched(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        header = self.window.table.horizontalHeader()
        for column, width in window_module.COLUMN_WIDTHS.items():
            self.assertEqual(self.window.table.columnWidth(column), width)
            self.assertEqual(header.sectionResizeMode(column), QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.assertEqual(
            header.sectionResizeMode(window_module.ADDRESS_COLUMN), QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.assertGreater(window_module.COLUMN_WIDTHS[window_module.NAME_COLUMN], 150)

    def test_address_change_while_disconnected_and_locked_while_connected(self):
        self.make([DeviceEntry(name="sim_device_0", driver="sim_device", address="SIM::A")])
        self.address_box("sim_device_0").pick("SIM::B")
        self.assertEqual(self.session.device("sim_device_0").address, "SIM::B")
        self.assertTrue(self.session.dirty)
        self.window.toggle_connection("sim_device_0")
        self.wait_status("sim_device_0", DeviceStatus.CONNECTED)
        self.assertFalse(self.address_box("sim_device_0").isEnabled())
        self.assertEqual(self.actions("sim_device_0").connect_button.text(), "Disconnect")
        self.assertIn("SIM", self.cell("sim_device_0", window_module.IDENTITY_COLUMN))

    def test_bad_entries_are_listed_red_and_not_built(self):
        self.make()
        path = Path(self.temp.name) / "list.json"
        path.write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "ok", "driver": "mock_device", "address": ""},
            {"name": "bad", "driver": "no_such_driver", "address": ""},
        ]}), encoding="utf-8")
        self.assertTrue(self.window.load_path(path))
        self.assertEqual(self.session.device("bad").status, DeviceStatus.BUILD_FAILED)
        self.assertEqual(self.cell("bad", window_module.STATUS_COLUMN), "Build failed")
        self.assertFalse(self.actions("bad").connect_button.isEnabled())
        self.assertTrue(any("not registered" in line for line in self.window.log_lines()))


    def test_remove_on_a_bad_entry_that_repeats_a_name_keeps_the_valid_device(self):
        self.make()
        path = Path(self.temp.name) / "list.json"
        path.write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "twin", "driver": "mock_device", "address": "MOCK::A"},
            {"name": "twin", "driver": "mock_device", "address": "MOCK::B"},
        ]}), encoding="utf-8")
        self.assertTrue(self.window.load_path(path))
        self.row("twin")
        table = self.window.table
        self.assertEqual(table.item(0, window_module.STATUS_COLUMN).text(), "Disconnected")
        self.assertEqual(table.item(1, window_module.STATUS_COLUMN).text(), "Build failed")
        self.assertEqual(table.cellWidget(0, window_module.ADDRESS_COLUMN).currentText(), "MOCK::A")
        # The bad row is marked red; the valid one is not.
        red = QtGui.QColor(window_module.BAD_NAME_BACKGROUND)
        self.assertEqual(table.item(1, window_module.NAME_COLUMN).background().color(), red)
        self.assertIn("used by another device", table.item(1, window_module.NAME_COLUMN).toolTip())
        self.assertNotEqual(table.item(0, window_module.NAME_COLUMN).background().color(), red)
        table.cellWidget(1, window_module.ACTIONS_COLUMN).remove_button.click()
        devices = self.session.devices()
        self.assertEqual([(d.name, d.address, d.status) for d in devices],
                         [("twin", "MOCK::A", DeviceStatus.DISCONNECTED)])
        self.assertIsNotNone(self.start.manager.device_instance("twin"))

    def test_the_mouse_wheel_never_changes_an_address(self):
        from PyQt6 import QtGui

        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")],
                  known={"sim_device": (KnownAddress("SIM::B", "bench"),)})
        self.window._refresh_all_choices()
        box = self.address_box("sim")
        self.assertGreater(box.count(), 0)
        event = QtGui.QWheelEvent(
            QtCore.QPointF(5, 5), QtCore.QPointF(5, 5), QtCore.QPoint(0, 0), QtCore.QPoint(0, -120),
            QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier,
            QtCore.Qt.ScrollPhase.NoScrollPhase, False,
        )
        QtWidgets.QApplication.sendEvent(box, event)
        self.app.processEvents()
        self.assertEqual(self.session.device("sim").address, "SIM::A")
        self.assertEqual(box.currentText(), "SIM::A")


class ConnectionTests(WindowTestCase):
    def test_connect_all_with_one_failing_device(self):
        self.make([
            DeviceEntry(name="sim_a", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="sim_silent", driver="sim_device", address="SIM::NOREPLY"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        self.window.connect_all()
        self.wait_status("sim_a", DeviceStatus.CONNECTED)
        failed = self.wait_status("sim_silent", DeviceStatus.FAILED)
        self.assertTrue(failed.reason)
        self.wait_status("mock_device_0", DeviceStatus.CONNECTED_NOT_VERIFIED, DeviceStatus.FAILED)
        self.assertFalse(self.window.has_entered)
        self.assertTrue(any("sim_silent failed" in line for line in self.window.log_lines()))
        self.window.disconnect_all()
        self.wait_status("sim_a", DeviceStatus.DISCONNECTED)

    def test_wrong_instrument_and_connect_anyway(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::WRONG")])
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT)
        self.assertEqual(self.actions("sim").connect_button.text(), "Connect anyway…")
        self.answers = [CANCEL]
        self.window.toggle_connection("sim")
        self.assertEqual(self.session.device("sim").status, DeviceStatus.WRONG_INSTRUMENT)
        self.answers = [YES]
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertTrue(any("Connect anyway" in line for line in self.window.log_lines()))

    def test_panel_connect_and_disconnect_are_followed(self):
        registry = build_default_registry()
        registry.register(old_style_registration())
        self.make([
            DeviceEntry(name="old", driver="old_style"),
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
        ], registry=registry)
        panel = self.start.manager.device_instance("old")
        panel.connected = True  # the operator connected in the panel
        self.start.host.probe_old_style()
        self.wait_status("old", DeviceStatus.CONNECTED_NOT_VERIFIED)
        panel.connected = False
        self.start.host.probe_old_style()
        self.wait_status("old", DeviceStatus.DISCONNECTED)
        # A declarative panel connect goes through its Runner.
        from core.device_management.session_host import runner_of
        from zcore.runner import Operation, Source

        runner = runner_of(self.start.manager.device_instance("sim"))
        runner.submit(Operation.connect("SIM::A", source=Source.PANEL)).result(WAIT_S)
        device = self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertIn("SIM", device.identity)
        runner.submit(Operation.disconnect(source=Source.PANEL)).result(WAIT_S)
        self.wait_status("sim", DeviceStatus.DISCONNECTED)

    def test_device_without_a_probe_keeps_the_session_status(self):
        registry = build_default_registry()
        registry.register(old_style_registration(probe=False))
        self.make([DeviceEntry(name="old", driver="old_style")], registry=registry)
        self.window.toggle_connection("old")
        self.wait_status("old", DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.start.host.probe_old_style()
        self.app.processEvents()
        self.assertEqual(self.session.device("old").status, DeviceStatus.CONNECTED_NOT_VERIFIED)

    def test_a_flag_that_lags_behind_a_session_connect_is_not_read_as_disconnected(self):
        registry = build_default_registry()
        # A driver whose startup callback succeeds while its flag stays False.
        registration = dataclasses.replace(
            old_style_registration(), startup_connect=lambda _panel, _connection, _timeout: True
        )
        registry.register(registration)
        self.make([DeviceEntry(name="old", driver="old_style")], registry=registry)
        self.window.toggle_connection("old")
        self.wait_status("old", DeviceStatus.CONNECTED_NOT_VERIFIED)
        for _ in range(3):
            self.start.host.probe_old_style()
            self.app.processEvents()
        self.assertEqual(self.session.device("old").status, DeviceStatus.CONNECTED_NOT_VERIFIED)

    def test_an_event_of_a_torn_down_instance_is_not_applied_to_the_next(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        host = self.start.host
        old_build = host._builds["sim"]
        self.window.set_address("sim", "SIM::B")  # rebuilds the device
        self.assertNotEqual(host._builds["sim"], old_build)
        host._sig_observed.emit("sim", True, "ZMeter,SimDevice,SIM::A,1.0", old_build)
        for _ in range(3):
            self.app.processEvents()
        self.assertEqual(self.session.device("sim").status, DeviceStatus.DISCONNECTED)

    def test_open_panel_shows_the_device_window(self):
        self.make([DeviceEntry(name="mock_device_0", driver="mock_device")])
        self.window.open_panel("mock_device_0")
        self.assertTrue(self.start.manager.device_instance("mock_device_0").isVisible())
        self.start.manager.device_instance("mock_device_0").hide()


class SearchAndDefaultTests(WindowTestCase):
    def test_search_lists_and_fills_defaults_only_into_empty_addresses(self):
        found = (
            FoundAddress("visa", "GPIB0::6::INSTR"),
            FoundAddress("visa", "GPIB2::11::INSTR"),
            FoundAddress("kinesis_serial", "55000001", "K10CR1"),
            FoundAddress("kinesis_serial", "103529564", "BBD30x"),
        )
        known = {
            "sp150": (KnownAddress("GPIB*::11::INSTR", "SP-150"),),
            "bbd30x": (KnownAddress("103529564", "stage"),),
        }
        self.make([
            DeviceEntry(name="sp150", driver="sp150"),
            DeviceEntry(name="sr860_0", driver="sr860"),
            DeviceEntry(name="sr860_1", driver="sr860", address="GPIB0::7::INSTR"),
            DeviceEntry(name="k10cr1_0", driver="k10cr1"),
        ], search=FakeSearch(found), known=known)
        self.assertIsNone(self.window.found)
        self.assertTrue(self.window.start_search())
        self.assertFalse(self.window.start_search())  # one search at a time
        self.wait_for(lambda: not self.window.searching, "the search")
        self.assertEqual(self.window.found, found)
        self.assertEqual(self.session.device("sp150").address, "GPIB2::11::INSTR")
        self.assertEqual(self.session.device("sr860_0").address, "")  # VISA: never guessed
        self.assertEqual(self.session.device("sr860_1").address, "GPIB0::7::INSTR")  # never replaced
        self.assertEqual(self.session.device("k10cr1_0").address, "55000001")  # one of its type
        self.assertIn("Last search", self.window.search_label.text())
        texts = [c.text for c in self.address_box("sr860_0").choices]
        self.assertTrue(any(t.startswith("GPIB0::6::INSTR") for t in texts))
        self.assertTrue(any("[used by sp150]" in t for t in texts))
        k10 = [c.address for c in self.address_box("k10cr1_0").choices]
        self.assertNotIn("103529564", k10)  # filtered by type

    def test_add_after_a_search_gets_the_default(self):
        found = (FoundAddress("kinesis_serial", "103529564"),)
        self.make(search=FakeSearch(found), known={"bbd30x": (KnownAddress("103529564", "stage"),)})
        self.window.start_search()
        self.wait_for(lambda: not self.window.searching, "the search")
        device = self.window.add("bbd30x")
        self.assertEqual(device.address, "103529564")
        # A second one gets no default: the known serial is used by the first.
        self.assertEqual(self.window.add("bbd30x").address, "")

    def test_nothing_searches_by_itself(self):
        search = FakeSearch()
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")], search=search)
        self.window.add("mock_device")
        self.app.processEvents()
        self.assertEqual(search.calls, 0)


class FileTests(WindowTestCase):
    def test_save_load_and_save_as_follow_the_working_file_model(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        self.window.add("mock_device")
        self.assertTrue(self.session.dirty)
        self.assertIn("unsaved", self.window.file_label.text())
        self.assertTrue(self.window.save())
        self.assertFalse(self.session.dirty)
        self.assertEqual(load_device_config(self.working, self.window.drivers.values()).names, ("sim", "mock_device_0"))

        other = Path(self.temp.name) / "other.json"
        other.write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "only", "driver": "mock_device", "address": ""}]}), encoding="utf-8")
        before = other.read_bytes()
        self.window.choose_open_file = lambda *_: str(other)
        self.assertTrue(self.window.load())
        self.assertEqual(self.session.names, ("only",))
        self.assertEqual(other.read_bytes(), before)  # Load only reads
        self.assertTrue(self.session.dirty)  # the working file still holds the old list

        copy = Path(self.temp.name) / "copy"
        self.window.choose_save_file = lambda *_: str(copy)
        self.assertTrue(self.window.save_as())
        self.assertEqual(load_device_config(copy.with_suffix(".json"), self.window.drivers.values()).names, ("only",))
        self.assertTrue(self.session.dirty)  # Save as writes a copy only

    def test_there_is_no_save_button(self):
        self.make()
        self.assertFalse(hasattr(self.window, "save_button"))
        texts = [button.text() for button in self.window.findChildren(QtWidgets.QPushButton)]
        self.assertNotIn("Save", texts)
        self.assertIn("Save as…", texts)
        self.window.add("mock_device")
        self.assertIn("saved on Enter ZMeter or Quit", self.window.file_label.text())

    def test_unsaved_changes_prompt_before_load(self):
        self.make()
        self.window.add("mock_device")
        self.window.choose_open_file = lambda *_: ""
        self.answers = [CANCEL]
        self.assertFalse(self.window.load())
        self.assertEqual(self.questions, ["Unsaved changes"])
        self.answers = [SAVE]
        self.assertFalse(self.window.load())  # saved, then no file was chosen
        self.assertFalse(self.session.dirty)

    def test_quit_saves_without_asking(self):
        self.make()
        self.window.add("mock_device")
        quits = []
        self.window.quit_requested.connect(lambda: quits.append(True))
        self.assertTrue(self.window.request_quit())
        self.assertEqual(self.questions, [])
        self.assertEqual(quits, [True])
        self.assertEqual(load_device_config(self.working, self.window.drivers.values()).names, ("mock_device_0",))

    def test_quit_when_the_save_fails_asks_first(self):
        self.make()
        self.window.add("mock_device")
        self.working.mkdir(parents=True)  # a folder in the way: the save fails
        quits = []
        self.window.quit_requested.connect(lambda: quits.append(True))
        self.answers = [CANCEL]
        self.assertFalse(self.window.request_quit())
        self.assertEqual(self.questions, ["Could not save"])
        self.assertEqual(quits, [])
        self.answers = [YES]
        self.assertTrue(self.window.request_quit())
        self.assertEqual(quits, [True])
        self.assertTrue(self.working.is_dir())

    def test_excel_import_and_first_start_choices(self):
        from tests.excel_config_fixture import write_test_device_config

        self.make()
        workbook = write_test_device_config(Path(self.temp.name) / "device_config.xlsx")
        accepted = []

        def run_dialog(dialog):
            accepted.append(type(dialog).__name__)
            return True

        self.window.run_dialog = run_dialog
        self.answers = [IMPORT]
        self.assertEqual(self.window.offer_first_start(workbook), IMPORT)
        self.assertEqual(accepted, ["ImportDialog"])
        self.assertTrue(self.session.names)
        self.assertTrue(self.session.dirty)
        self.assertFalse(self.working.exists())

    def test_load_from_a_previous_folder_reads_its_config(self):
        self.make()
        previous = Path(self.temp.name) / "ZMeter-old"
        (previous / "config").mkdir(parents=True)
        (previous / "config" / "device_config.json").write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "kept", "driver": "mock_device", "address": ""}]}), encoding="utf-8")
        self.window.choose_folder = lambda *_: str(previous)
        self.answers = [PREVIOUS]
        self.assertEqual(self.window.offer_first_start(None), PREVIOUS)
        self.assertEqual(self.session.names, ("kept",))
        self.answers = [EMPTY]
        self.assertEqual(self.window.offer_first_start(None), EMPTY)


class EnterTests(WindowTestCase):
    def test_enter_saves_freezes_and_builds_the_main_window_from_the_same_devices(self):
        self.make([
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        instances = {name: self.start.manager.device_instance(name) for name in self.session.names}
        entered = []
        self.window.entered.connect(lambda: entered.append(True))
        self.assertTrue(self.window.enter())
        self.assertEqual(entered, [True])
        self.assertTrue(self.session.frozen)
        self.assertEqual(load_device_config(self.working, self.window.drivers.values()).names, ("sim", "mock_device_0"))
        self.assertFalse(self.window.isVisible())
        with tempfile.TemporaryDirectory() as data:
            main = MainWindow(info=ScanInfo, save_path=data, device_manager=self.start.manager,
                              device_session=self.session)
            try:
                for name, instance in instances.items():
                    self.assertIs(main.equips[name], instance)
                self.app.processEvents()
                log = main.system_log.toPlainText()
                self.assertIn("Not connected at Enter ZMeter: mock_device_0", log)
                self.assertNotIn("sim,", log)
            finally:
                main.shutdown_session()
                main.scanlist.hide()
                main.hide()
                main.deleteLater()
                self.app.processEvents()
        with self.assertRaises(Exception):
            self.session.add("mock_device")

    def test_enter_never_waits_for_a_connecting_device(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        self.window.toggle_connection("sim")
        self.assertTrue(self.window.enter())
        self.wait_status("sim", DeviceStatus.CONNECTED)


class CatalogAfterEnterTests(WindowTestCase):
    """A connection that changes after Enter ZMeter does not lock the
    catalog: the artificial channel's Set config still works."""

    def main_window(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        main = MainWindow(info=ScanInfo, save_path=data.name, device_manager=self.start.manager,
                          device_session=self.session, device_channels=self.start.channel_info,
                          device_config_path=self.working)

        def close():
            main.shutdown_session()
            main.scanlist.hide()
            main.hide()
            main.deleteLater()
            self.app.processEvents()

        self.addCleanup(close)
        return main

    def set_artificial_config(self, main, x, y):
        window = main.artificial_channel_2d
        window.ocx_nested_menu.set_chosen_one(x)
        window.ocy_nested_menu.set_chosen_one(y)
        shown = []
        with mock.patch.object(QtWidgets.QMessageBox, "warning", lambda *args: shown.append(args[1:])):
            applied = window._on_set_config_clicked()
        self.assertEqual(shown, [])
        self.assertTrue(applied)
        self.assertEqual(main.artificial_channel_logic.original_channels, (x, y))

    def states(self):
        return {record.device_id: record.state.value for record in self.start.manager.snapshot().records}

    def test_connect_that_finishes_after_enter(self):
        registry = build_default_registry()
        # Like keithley24xx: the connect call returns at once and the
        # connection is confirmed later by the is_connected probe.
        registry.register(DriverRegistration(
            config_spec=DriverConfigSpec(
                driver_id="slow_old", connection_fields={}, address_kind="vendor", address_hint="any text"
            ),
            factory=OldStylePanel,
            terminate=lambda panel: None,
            startup_connect=lambda panel, _connection, _timeout: None,
            disconnect=lambda panel: setattr(panel, "connected", False),
            is_connected=lambda panel: panel.connected,
        ))
        self.make([
            DeviceEntry(name="mock_device_0", driver="mock_device"),
            DeviceEntry(name="slow", driver="slow_old"),
        ], registry=registry)
        self.window.toggle_connection("slow")
        self.assertTrue(self.window.enter())
        main = self.main_window()
        self.assertEqual(self.states()["slow"], "connecting")
        self.start.manager.device_instance("slow").connected = True
        self.wait_status("slow", DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.assertEqual(self.states()["slow"], "connected")
        self.set_artificial_config(main, "mock_device_0_channel_A", "mock_device_0_channel_B")
        main.refresh_device_catalog()  # Shift Compensation changes use the same path

    def test_session_connect_after_enter(self):
        self.make([
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        self.assertTrue(self.window.enter())
        main = self.main_window()
        self.set_artificial_config(main, "sim_channel_A", "sim_channel_B")
        self.session.connect("mock_device_0")
        self.app.processEvents()
        self.assertEqual(self.states()["mock_device_0"], "connected")
        self.set_artificial_config(main, "mock_device_0_channel_A", "mock_device_0_channel_B")


class StartTests(unittest.TestCase):
    """run_device_manager_start end to end, with the event loop."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def run_start(self, config, action):
        with tempfile.TemporaryDirectory() as directory:
            working = Path(directory) / "device_config.json"
            working.write_text(json.dumps(config), encoding="utf-8")
            options = start_zmeter._parse_launch_options(["--profile", str(working)])
            captured = {}
            original = DeviceManagerStart.create_window

            def create_window(start):
                captured["start"] = start
                window = original(start)
                QtCore.QTimer.singleShot(50, lambda: action(window, start))
                return window

            with mock.patch.object(DeviceManagerStart, "create_window", create_window), \
                    mock.patch.object(start_zmeter.MainWindow, "show", lambda self: None):
                code = start_zmeter.run_device_manager_start(self.app, options, search=FakeSearch())
            return code, captured["start"], json.loads(working.read_text(encoding="utf-8"))

    def test_quit_tears_every_device_down(self):
        config = {"schema_version": 1, "devices": [{"name": "m", "driver": "mock_device", "address": ""},
                                                   {"name": "s", "driver": "sim_device", "address": "SIM::A"}]}
        code, start, saved = self.run_start(config, lambda window, start: window.request_quit())
        self.assertEqual(code, 0)
        self.assertIsNotNone(start.manager.teardown_report)
        self.assertTrue(start.manager.teardown_report.succeeded)
        self.assertEqual([d["name"] for d in saved["devices"]], ["m", "s"])

    def test_enter_then_close_runs_the_normal_shutdown(self):
        config = {"schema_version": 1, "devices": [{"name": "m", "driver": "mock_device", "address": ""}]}
        seen = {}

        def action(window, start):
            window.add("sim_device", address="SIM::A")
            window.enter()
            seen["frozen"] = start.session.frozen
            QtCore.QTimer.singleShot(50, self.app.quit)

        code, start, saved = self.run_start(config, action)
        self.assertEqual(code, 0)
        self.assertTrue(seen["frozen"])
        self.assertEqual([d["name"] for d in saved["devices"]], ["m", "sim_device_0"])  # saved on Enter
        self.assertTrue(start.manager.teardown_report.succeeded)

    def test_a_refused_working_file_stops_the_start_and_is_not_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            working = Path(directory) / "device_config.json"
            working.write_text('{"schema_version": 99, "devices": []}', encoding="utf-8")
            options = start_zmeter._parse_launch_options(["--profile", str(working)])
            with mock.patch.object(QtWidgets.QMessageBox, "critical") as critical:
                code = start_zmeter.run_device_manager_start(self.app, options, search=FakeSearch())
            self.assertEqual(code, 2)
            critical.assert_called_once()
            self.assertEqual(working.read_text(encoding="utf-8"), '{"schema_version": 99, "devices": []}')

    def first_start_choices(self, workbook_exists):
        """Start with no working file; return the choices of the first-start
        question, then Quit."""
        seen = {}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            workbook = folder / "device_config.xlsx"
            if workbook_exists:
                from tests.excel_config_fixture import write_test_device_config

                write_test_device_config(workbook)

            def ask(window, title, text, choices, default):
                seen["title"] = title
                seen["choices"] = [key for key, _label in choices]
                seen["default"] = default
                QtCore.QTimer.singleShot(0, window.request_quit)
                return EMPTY

            options = start_zmeter._parse_launch_options(["--profile", str(folder / "config" / "device_config.json")])
            with mock.patch.object(start_zmeter, "DEFAULT_PROFILE_PATH", workbook), \
                    mock.patch.object(window_module.DeviceManagerWindow, "ask", ask):
                code = start_zmeter.run_device_manager_start(self.app, options, search=FakeSearch())
            self.assertEqual(code, 0)
            self.assertFalse((folder / "config" / "device_config.json").exists())
        return seen

    def test_first_start_with_only_a_workbook_offers_the_import(self):
        seen = self.first_start_choices(workbook_exists=True)
        self.assertEqual(seen["title"], "First start")
        self.assertEqual(seen["choices"], [IMPORT, PREVIOUS, EMPTY])
        self.assertEqual(seen["default"], IMPORT)

    def test_first_start_with_neither_file_offers_load_or_an_empty_list(self):
        seen = self.first_start_choices(workbook_exists=False)
        self.assertEqual(seen["choices"], [PREVIOUS, EMPTY])
        self.assertEqual(seen["default"], PREVIOUS)

    def test_launch_paths(self):
        working, workbook = start_zmeter._device_manager_paths(None)
        self.assertEqual(working, REPO_ROOT / "config" / "device_config.json")
        self.assertEqual(workbook, REPO_ROOT / "device_config.xlsx")
        working, workbook = start_zmeter._device_manager_paths(Path("lab.json"))
        self.assertEqual(working, REPO_ROOT / "lab.json")
        self.assertEqual(workbook, REPO_ROOT / "device_config.xlsx")
        # The three launch forms (phase 2 PR 8).
        for argv, workbook_start in (([], False), (["--profile", "lab.json"], False),
                                     (["--profile", "lab.JSON"], False), (["--profile", "old.xlsx"], True)):
            with self.subTest(argv=argv):
                options = start_zmeter._parse_launch_options(argv)
                self.assertEqual(start_zmeter._is_workbook_start(options.profile), workbook_start)
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            start_zmeter._parse_launch_options(["--device-manager"])  # the flag is gone

    def test_main_starts_in_the_device_manager_by_default(self):
        class FakeApplication:
            def __init__(self, argv):
                self._argv = list(argv)

            def arguments(self):
                return self._argv

        with mock.patch.object(start_zmeter.QtWidgets, "QApplication", FakeApplication), \
                mock.patch.object(start_zmeter, "run_device_manager_start", return_value=0) as run, \
                mock.patch.object(start_zmeter, "create_profile_session") as workbook:
            self.assertEqual(start_zmeter.main([]), 0)
            self.assertEqual(start_zmeter.main(["--profile", "lab.json"]), 0)
        self.assertEqual(run.call_count, 2)
        self.assertIsNone(run.call_args_list[0].args[1].profile)
        self.assertEqual(run.call_args_list[1].args[1].profile, Path("lab.json"))
        workbook.assert_not_called()

if __name__ == "__main__":
    unittest.main()
