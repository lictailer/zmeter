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
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtCore, QtGui, QtTest, QtWidgets

import start_zmeter
from core.device_management.device_manager_start import DeviceManagerStart
from core.device_management.models import DriverConfigSpec
from core.device_management.registry import DriverRegistration, build_default_registry
from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic
from tests.offline_visa import offline_runtime_services
from tests.test_sim_device_parity import one_dimensional_scan
from zcore.device_config import (
    AddressChoice,
    DeviceConfig,
    DeviceEntry,
    FoundAddress,
    KnownAddress,
    SearchResult,
    load_device_config,
)
from zcore.session import DeviceStatus, SessionError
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


def slow_registration(driver_id="slow_old"):
    """Like keithley24xx: the connect call returns at once and the connection
    is confirmed later by the is_connected probe. Until the test sets the
    panel's ``connected`` (the connect succeeds) or ``broken`` (the connect
    fails), the row stays "connecting"."""

    def is_connected(panel):
        if getattr(panel, "broken", False):
            raise RuntimeError("the instrument does not answer")
        return panel.connected

    return DriverRegistration(
        config_spec=DriverConfigSpec(
            driver_id=driver_id, connection_fields={}, address_kind="vendor", address_hint="any text"
        ),
        factory=OldStylePanel,
        terminate=lambda panel: None,
        startup_connect=lambda panel, _connection, _timeout: None,
        disconnect=lambda panel: setattr(panel, "connected", False),
        is_connected=is_connected,
    )


# Words of the code that no message for the operator may use (rule 6).
PROGRAMMER_WORDS = ("catalog", "mutation", "quiesce", "thread", "snapshot", "finalizer", "runtime", "session", "sealed")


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
        self.window.end_session()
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

    def name_box(self, name):
        return self.window.table.cellWidget(self.row(name), window_module.NAME_COLUMN)

    def type_name(self, name, text, key=QtCore.Qt.Key.Key_Return):
        """Type ``text`` into the name box of ``name`` and press ``key``
        (None: only type)."""
        box = self.name_box(name)
        box.setFocus()
        box.selectAll()
        if text:
            QtTest.QTest.keyClicks(box, text)
        else:
            QtTest.QTest.keyClick(box, QtCore.Qt.Key.Key_Delete)
        if key is not None:
            QtTest.QTest.keyClick(box, key)
        return box

    def names_shown(self):
        self.row(self.session.names[0])
        table = self.window.table
        return [table.cellWidget(row, window_module.NAME_COLUMN).text() for row in range(table.rowCount())]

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

    def test_enter_in_the_name_box_renames(self):
        self.make([
            DeviceEntry(name="sim_device_0", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        self.type_name("sim_device_0", "lockin")
        self.assertEqual(self.session.names, ("lockin", "mock_device_0"))
        self.assertEqual(self.names_shown(), ["lockin", "mock_device_0"])
        lines = self.window.log_lines()
        self.assertEqual(sum("will not find the device" in line for line in lines), 1)

    def test_leaving_the_name_box_renames_and_esc_restores(self):
        self.make([DeviceEntry(name="sim_device_0", driver="sim_device", address="SIM::A")])
        box = self.type_name("sim_device_0", "other", QtCore.Qt.Key.Key_Escape)
        self.assertEqual(box.text(), "sim_device_0")
        self.address_box("sim_device_0").setFocus()
        self.assertEqual(self.session.names, ("sim_device_0",))
        self.assertFalse(self.session.dirty)
        self.type_name("sim_device_0", "lockin", None)
        self.assertEqual(self.session.names, ("sim_device_0",))
        self.address_box("sim_device_0").setFocus()
        self.assertEqual(self.session.names, ("lockin",))

    def test_a_bad_name_is_red_with_the_reason_and_the_old_name_returns(self):
        self.make([
            DeviceEntry(name="lockin", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        label = self.window.name_problem_label
        for text, problem in (
            ("mock_device_0", "already used"),
            ("2nd", "must start with a letter"),
            ("lock in", "must start with a letter"),
            ("", "name"),
            ("lockin", ""),
            ("lockin_2", ""),
        ):
            box = self.type_name("lockin", text, None)
            if problem:
                self.assertIn(problem, label.text(), text)
                self.assertIn(problem, box.toolTip(), text)
                self.assertFalse(label.isHidden(), text)
                self.assertIn("background", box.styleSheet())
                # Enter does not apply it; it stays to be corrected.
                QtTest.QTest.keyClick(box, QtCore.Qt.Key.Key_Return)
                self.assertEqual(box.text(), text)
                self.assertEqual(self.session.names, ("lockin", "mock_device_0"))
            else:
                self.assertTrue(label.isHidden(), text)
                self.assertEqual(box.styleSheet(), "")
        box = self.type_name("lockin", "2nd", None)
        self.address_box("lockin").setFocus()
        self.assertEqual(box.text(), "lockin")
        self.assertEqual(box.styleSheet(), "")
        self.assertTrue(label.isHidden())
        self.assertEqual(self.session.names, ("lockin", "mock_device_0"))

    def test_a_name_being_typed_survives_an_update_of_its_row(self):
        self.make([DeviceEntry(name="lockin", driver="sim_device", address="SIM::A")])
        box = self.type_name("lockin", "lockin_to", None)
        self.window._refresh_all_choices()  # a Search ended
        self.assertEqual(box.text(), "lockin_to")
        QtTest.QTest.keyClicks(box, "p")
        QtTest.QTest.keyClick(box, QtCore.Qt.Key.Key_Return)
        self.assertEqual(self.session.names, ("lockin_top",))

    def test_a_connected_device_says_how_to_rename_it(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        self.assertFalse(self.name_box("sim").isReadOnly())
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        box = self.type_name("sim", "other")
        self.assertTrue(box.isReadOnly())
        self.assertEqual(box.toolTip(), "Disconnect the device to rename it")
        self.assertEqual(self.session.names, ("sim",))

    def test_the_columns_share_the_width_until_one_is_dragged(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        table = self.window.table
        header = table.horizontalHeader()

        def widths():
            return {column: table.columnWidth(column) for column in window_module.COLUMN_SHARES}

        for size in (1700, 2300):
            self.window.resize(size, 870)
            self.app.processEvents()
            found = widths()
            share = sum(found.values()) / sum(window_module.COLUMN_SHARES.values())
            for column, part in window_module.COLUMN_SHARES.items():
                self.assertAlmostEqual(found[column], part * share, delta=3)
            self.assertEqual(sum(table.columnWidth(c) for c in range(table.columnCount())), table.viewport().width())
        header.resizeSection(window_module.NAME_COLUMN, 300)  # the operator drags
        self.window.resize(1800, 870)
        self.app.processEvents()
        self.window.add("mock_device")
        self.app.processEvents()
        self.assertEqual(table.columnWidth(window_module.NAME_COLUMN), 300)

    def test_the_normal_window_fits_a_small_screen(self):
        rect = window_module.default_window_rect
        self.assertEqual(rect(QtCore.QRect(0, 0, 2560, 1392)).size(), QtCore.QSize(1700, 870))
        small = QtCore.QRect(100, 0, 1280, 680)
        self.assertEqual(rect(small).size(), QtCore.QSize(1240, 600))
        self.assertTrue(small.contains(rect(small)))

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
        good, bad = (table.cellWidget(row, window_module.NAME_COLUMN) for row in (0, 1))
        self.assertIn("background", bad.styleSheet())
        self.assertIn("used by another device", bad.toolTip())
        self.assertEqual((good.text(), good.styleSheet()), ("twin", ""))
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


class OrderTests(WindowTestCase):
    def make_three(self):
        self.make([
            DeviceEntry(name="a", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="b", driver="mock_device"),
            DeviceEntry(name="c", driver="mock_device"),
        ])
        return self.window.move_up_button, self.window.move_down_button

    def click_row(self, name, column=window_module.DRIVER_COLUMN):
        """Press the mouse where the operator does, whatever widget is there."""
        table = self.window.table
        rect = table.visualRect(table.model().index(self.row(name), column))
        spot = table.viewport().mapTo(self.window, rect.center())
        QtTest.QTest.mouseClick(self.window.windowHandle(), QtCore.Qt.MouseButton.LeftButton, pos=spot)

    def selected(self):
        self.row(self.session.names[0])
        return [index.row() for index in self.window.table.selectionModel().selectedRows()]

    def test_a_connected_device_moves_with_repeated_clicks(self):
        up, down = self.make_three()
        self.assertFalse(up.isEnabled() or down.isEnabled())
        self.assertEqual(up.toolTip(), window_module.MOVE_NO_SELECTION)
        self.window.toggle_connection("a")
        self.wait_status("a", DeviceStatus.CONNECTED)
        device = self.start.manager.device_instance("a")
        self.click_row("a")
        self.assertFalse(up.isEnabled())
        self.assertIn("first", up.toolTip())
        down.click()
        down.click()
        self.assertEqual(self.session.names, ("b", "c", "a"))
        self.assertEqual(self.names_shown(), ["b", "c", "a"])
        self.assertEqual(self.selected(), [2])
        self.assertFalse(down.isEnabled())
        self.assertTrue(up.isEnabled())
        self.assertIs(self.start.manager.device_instance("a"), device)
        self.assertEqual(self.session.device("a").status, DeviceStatus.CONNECTED)
        self.assertTrue(self.session.dirty)

    def test_clicks_on_the_boxes_of_a_row_select_it(self):
        up, _down = self.make_three()
        self.window.toggle_connection("a")
        self.wait_status("a", DeviceStatus.CONNECTED)
        for name, row in (("c", 2), ("a", 0), ("b", 1)):  # a: read-only name, greyed-out address
            for column in (window_module.NAME_COLUMN, window_module.ADDRESS_COLUMN, window_module.ACTIONS_COLUMN):
                self.window.table.clearSelection()
                self.click_row(name, column)
                self.assertEqual(self.selected(), [row], (name, column))
        self.assertTrue(up.isEnabled())

    def test_the_address_menu_opens_and_the_box_keeps_the_focus(self):
        # Before, this crashed ZMeter: the name box and the address box took
        # the focus from each other without end.
        self.make_three()
        self.window.activateWindow()
        for row, name in enumerate(("a", "b", "c")):
            box = self.address_box(name)
            box.set_state(box.address, (AddressChoice("ONE", "ONE", "found"),))
            option = QtWidgets.QStyleOptionComboBox()
            box.initStyleOption(option)
            arrow = box.style().subControlRect(
                QtWidgets.QStyle.ComplexControl.CC_ComboBox, option,
                QtWidgets.QStyle.SubControl.SC_ComboBoxArrow, box,
            )
            QtTest.QTest.mouseClick(box, QtCore.Qt.MouseButton.LeftButton, pos=arrow.center())
            self.assertTrue(box.view().isVisible(), name)
            box.hidePopup()
            self.assertEqual(self.selected(), [row])
            self.assertIn(self.window.focusWidget(), (box, box.lineEdit()))

    def test_the_selection_follows_the_device(self):
        up, down = self.make_three()
        self.click_row("c")
        self.window.remove_device("a")
        self.assertEqual(self.selected(), [1])
        self.window.remove_device("c")
        self.assertEqual(self.selected(), [])
        self.assertFalse(up.isEnabled() or down.isEnabled())

    def test_the_main_window_uses_the_order_and_the_buttons_go(self):
        up, down = self.make_three()
        self.window.rename("a", "gate")  # rebuilt, so the manager has it last
        self.app.processEvents()
        self.click_row("b")
        down.click()
        self.assertEqual(self.session.names, ("gate", "c", "b"))
        self.assertTrue(self.window.enter())
        saved = load_device_config(self.working, self.start.drivers)
        self.assertEqual([d.name for d in saved.devices], ["gate", "c", "b"])
        self.app.processEvents()
        self.assertTrue(up.isHidden() and down.isHidden())
        with tempfile.TemporaryDirectory() as data:
            main = MainWindow(info=ScanInfo, save_path=data, device_manager=self.start.manager,
                              device_session=self.session, device_config_path=self.working,
                              device_manager_window=self.window)
            try:
                self.assertEqual([b.text() for b in main.open_equipment_buttons], ["gate", "c", "b"])
                self.assertEqual(list(main.setter_equipment_info)[:3], ["gate", "c", "b"])
                self.assertEqual(list(main.getter_equipment_info)[:3], ["gate", "c", "b"])
            finally:
                main.shutdown_session()
                main.scanlist.hide()
                main.hide()
                main.deleteLater()
                self.app.processEvents()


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
        self.assertTrue(any("sim_silent did not connect" in line for line in self.window.log_lines()))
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

    def test_retry_after_wrong_instrument_is_the_checked_connect(self):
        from devices.sim_device.driver import SimDriver

        self.make([
            DeviceEntry(name="sim", driver="sim_device", address="SIM::WRONG"),
            DeviceEntry(name="other", driver="sim_device", address="SIM::A"),
        ])
        retry = self.actions("sim").retry_button
        self.assertTrue(retry.isHidden())  # only after a wrong instrument
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT)
        actions = self.actions("sim")
        self.assertFalse(actions.retry_button.isHidden())
        self.assertTrue(actions.retry_button.isEnabled())
        self.assertEqual(actions.retry_button.text(), "Retry")
        self.assertEqual(actions.connect_button.text(), "Connect anyway…")  # still offered, next to it
        layout = actions.layout()
        self.assertEqual(layout.indexOf(actions.connect_button) - layout.indexOf(actions.retry_button), 1)
        self.assertTrue(self.actions("other").retry_button.isHidden())
        self.assertTrue(any("click Retry" in line for line in self.window.log_lines()))

        # Nothing was fixed: the checked connect runs again and ends the same
        # way, at the same address and without a question.
        actions.retry_button.click()
        self.assertEqual(self.session.device("sim").status, DeviceStatus.CONNECTING)
        device = self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT)
        self.assertEqual(device.address, "SIM::WRONG")
        self.assertFalse(self.actions("sim").retry_button.isHidden())

        # The "cable is fixed": the instrument now answers as expected.
        with mock.patch.object(SimDriver, "idn", lambda driver: "ZMeter,SimDevice,fixed,1.0"):
            self.actions("sim").retry_button.click()
            device = self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertIn("SimDevice", device.identity)
        self.assertEqual(self.questions, [])  # Retry never asks
        self.assertFalse(any("Connect anyway:" in line for line in self.window.log_lines()))  # the check was not skipped
        self.assertTrue(self.actions("sim").retry_button.isHidden())
        self.assertEqual(self.actions("sim").connect_button.text(), "Disconnect")

    def test_the_actions_column_makes_room_for_retry(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::WRONG")])
        table = self.window.table
        before = table.columnWidth(window_module.ACTIONS_COLUMN)
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT)
        actions = self.actions("sim")
        self.assertGreater(table.columnWidth(window_module.ACTIONS_COLUMN), before)
        self.assertGreaterEqual(table.columnWidth(window_module.ACTIONS_COLUMN), actions.sizeHint().width())

    def test_connect_all_leaves_a_wrong_instrument_alone_and_says_so(self):
        self.make([
            DeviceEntry(name="sim_wrong", driver="sim_device", address="SIM::WRONG"),
            DeviceEntry(name="sim_a", driver="sim_device", address="SIM::A"),
        ])
        self.window.toggle_connection("sim_wrong")
        self.wait_status("sim_wrong", DeviceStatus.WRONG_INSTRUMENT)
        self.window.connect_all()
        self.assertEqual(self.session.device("sim_wrong").status, DeviceStatus.WRONG_INSTRUMENT)
        self.wait_status("sim_a", DeviceStatus.CONNECTED)
        line = next(line for line in reversed(self.window.log_lines()) if "Connect all" in line)
        self.assertIn("Connect all: connecting sim_a.", line)
        self.assertIn("Left alone (wrong instrument; use Retry or Connect anyway in the row): sim_wrong.", line)
        self.window.connect_all()
        self.assertIn("Connect all: no device is waiting to be connected.", self.window.log_lines()[-1])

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


class MessageTests(WindowTestCase):
    """Rule 6: a refused action is one plain sentence in the log pane, and a
    greyed-out control says why in its tooltip."""

    def last_line(self):
        self.app.processEvents()
        return self.window.log_lines()[-1]

    def test_a_failed_action_shows_its_reason_without_a_class_name(self):
        self.make([DeviceEntry(name="mock_device_0", driver="mock_device")])
        with mock.patch.object(self.window, "_open_panel", side_effect=RuntimeError("mock_device_0 has no panel")):
            self.window.open_panel("mock_device_0")
        self.assertTrue(self.last_line().endswith(
            "[ERROR] The panel of mock_device_0 was not opened: mock_device_0 has no panel."))
        with mock.patch.object(self.window, "_open_panel", side_effect=RuntimeError()):
            self.window.open_panel("mock_device_0")
        self.assertTrue(self.last_line().endswith("[ERROR] The panel of mock_device_0 was not opened."))

    def test_refused_actions_are_one_plain_sentence_in_the_log(self):
        self.make([
            DeviceEntry(name="lockin", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        window = self.window
        self.assertFalse(window.log.isHidden())  # the message area is always in view
        self.assertFalse(window.rename("lockin", "mock_device_0"))
        self.assertTrue(self.last_line().endswith(
            "[WARNING] lockin was not renamed: the name 'mock_device_0' is already used."))
        self.assertIsNone(window.add("mock_device", name="lockin"))
        self.assertTrue(self.last_line().endswith("[WARNING] lockin was not added: the name 'lockin' is already used."))

        window.toggle_connection("lockin")
        self.wait_status("lockin", DeviceStatus.CONNECTED)
        window.set_address("lockin", "SIM::B")
        self.assertTrue(self.last_line().endswith(
            "[WARNING] The address of lockin was not changed: disconnect lockin before changing its address."))
        self.assertFalse(window.rename("lockin", "other"))
        self.assertTrue(self.last_line().endswith(
            "[WARNING] lockin was not renamed: disconnect lockin before renaming it."))

        folder = Path(self.temp.name)
        newer = folder / "newer.json"
        newer.write_text('{"schema_version": 99, "devices": []}', encoding="utf-8")
        self.assertFalse(window.load_path(newer))
        self.assertIn("Nothing was loaded and the current list is kept: ", self.last_line())
        self.assertIn("was written by a newer ZMeter", self.last_line())
        self.assertFalse(window.load_path(folder / "missing.json"))
        line = self.last_line()
        self.assertIn(f"Nothing was loaded and the current list is kept: {folder / 'missing.json'}: ", line)
        self.assertNotIn("Errno", line)
        window.choose_folder = lambda *_: str(folder)
        self.assertFalse(window.load_previous_folder())
        self.assertIn(f"Nothing was loaded: {folder} has neither", self.last_line())
        self.assertEqual(self.session.names, ("lockin", "mock_device_0"))  # the list stayed

        # Every refusal ends as a sentence and uses no word of the code.
        refusals = [line for line in window.log_lines() if "was not " in line or "Nothing was " in line]
        self.assertEqual(len(refusals), 7)
        for line in refusals:
            self.assertTrue(line.endswith("."), line)
            for word in PROGRAMMER_WORDS:
                self.assertNotIn(word, line.casefold(), line)
        self.assertEqual(self.questions, [])  # no new popup

    def test_a_failed_connect_says_what_to_do(self):
        self.make([DeviceEntry(name="sim_silent", driver="sim_device", address="SIM::NOREPLY")])
        self.window.toggle_connection("sim_silent")
        self.wait_status("sim_silent", DeviceStatus.FAILED)
        line = next(line for line in reversed(self.window.log_lines()) if "did not connect" in line)
        self.assertIn("[ERROR] sim_silent did not connect: ", line)
        self.assertTrue(line.endswith("Check the address and that the instrument is on, then click Connect again."))

    def test_a_failed_disconnect_is_not_called_a_failed_connect(self):
        self.make([DeviceEntry(name="mock_device_0", driver="mock_device")])
        self.window.toggle_connection("mock_device_0")
        self.wait_status("mock_device_0", DeviceStatus.CONNECTED_NOT_VERIFIED)
        with mock.patch.object(self.start.host, "disconnect", side_effect=RuntimeError("the device is busy")):
            self.window.toggle_connection("mock_device_0")
        self.wait_status("mock_device_0", DeviceStatus.FAILED)
        line = self.last_line()
        self.assertIn("[ERROR] mock_device_0 was not disconnected: the device is busy.", line)
        self.assertIn("It may still be connected", line)
        self.assertNotIn("did not connect", line)

    def test_greyed_out_row_controls_say_why(self):
        self.make()
        path = Path(self.temp.name) / "list.json"
        path.write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "sim", "driver": "sim_device", "address": "SIM::A"},
            {"name": "bad", "driver": "no_such_driver", "address": ""},
        ]}), encoding="utf-8")
        self.assertTrue(self.window.load_path(path))

        # A row that cannot be used: every greyed-out control gives the reason.
        actions = self.actions("bad")
        reason = "This row cannot be used: the driver 'no_such_driver' is not registered."
        for control in (actions.connect_button, actions.panel_button, actions.scan_button, self.address_box("bad")):
            self.assertFalse(control.isEnabled())
            self.assertTrue(control.toolTip().startswith(reason), control.toolTip())
            self.assertIn("Remove it, or fix the file and load it again.", control.toolTip())
        self.assertTrue(self.name_box("bad").isReadOnly())
        self.assertTrue(self.name_box("bad").toolTip().startswith(reason))
        self.assertTrue(actions.remove_button.isEnabled())
        self.assertEqual(actions.remove_button.toolTip(), "")

        # A working row: no reason while enabled, a reason while connected.
        actions = self.actions("sim")
        self.assertEqual(actions.connect_button.toolTip(), "")
        self.assertEqual(self.address_box("sim").toolTip(), "")
        self.assertEqual(actions.scan_button.toolTip(), window_module.SCAN_SETTINGS_TOOLTIP)
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertFalse(self.address_box("sim").isEnabled())
        self.assertEqual(self.address_box("sim").toolTip(), "Disconnect the device to change its address")
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.DISCONNECTED)
        self.assertTrue(self.address_box("sim").isEnabled())
        self.assertEqual(self.address_box("sim").toolTip(), "")

    def test_a_valid_device_that_fails_to_build_says_why(self):
        registry = build_default_registry()

        def no_library():
            raise ImportError("No module named 'vendor_library'")

        registry.register(dataclasses.replace(old_style_registration("needs_library"), factory=no_library))
        self.make([DeviceEntry(name="camera", driver="needs_library")], registry=registry)
        self.assertEqual(self.session.device("camera").status, DeviceStatus.BUILD_FAILED)
        actions = self.actions("camera")
        for button in (actions.connect_button, actions.panel_button, actions.scan_button):
            self.assertFalse(button.isEnabled())
            self.assertTrue(button.toolTip().startswith("Not available: camera could not be built ("), button.toolTip())
            self.assertIn("vendor_library", button.toolTip())
        # Its address can still be changed (that tries the build again).
        self.assertTrue(self.address_box("camera").isEnabled())

    def test_greyed_out_toolbar_buttons_say_why(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        window = self.window
        self.assertEqual(window.search_button.toolTip(), window_module.SEARCH_TOOLTIP)
        self.assertTrue(window.start_search())
        self.assertFalse(window.search_button.isEnabled())
        self.assertEqual(window.search_button.toolTip(), "A search is running. Wait until it ends.")
        self.wait_for(lambda: not window.searching, "the search")
        self.assertTrue(window.search_button.isEnabled())
        self.assertEqual(window.search_button.toolTip(), window_module.SEARCH_TOOLTIP)
        for button in (window.add_button, window.load_button):
            self.assertEqual(button.toolTip(), "")
        self.assertTrue(window.enter())
        self.app.processEvents()
        window._refresh_controls()
        self.assertFalse(window.load_button.isEnabled())
        self.assertEqual(window.load_button.toolTip(), window_module.LIST_FIXED)
        # Devices can still be added.
        self.assertTrue(window.add_button.isEnabled())
        self.assertTrue(window.search_button.isEnabled())

    def test_the_add_dialog_ok_button_says_why_it_is_greyed_out(self):
        self.make([DeviceEntry(name="sr860_0", driver="sr860", address="GPIB0::6::INSTR")])
        dialog = AddDeviceDialog([self.window.drivers["sr860"]], self.session.names, self.window.address_helper)
        self.addCleanup(dialog.deleteLater)
        ok = dialog.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.assertTrue(ok.isEnabled())
        self.assertEqual(ok.toolTip(), "")
        dialog.name_edit.setText("sr860_0")
        self.assertFalse(ok.isEnabled())
        self.assertIn("already used", ok.toolTip())
        self.assertEqual(ok.toolTip(), dialog.error_label.text())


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

    def slow_devices(self):
        registry = build_default_registry()
        registry.register(slow_registration())
        return self.make([
            DeviceEntry(name="slow_a", driver="slow_old"),
            DeviceEntry(name="slow_b", driver="slow_old"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ], registry=registry)

    def test_enter_waits_for_connecting_devices(self):
        """Enter ZMeter is refused while a device is connecting, names the
        devices, and comes back by itself when the last connect ends."""
        self.slow_devices()
        button = self.window.enter_button
        entered = []
        self.window.entered.connect(lambda: entered.append(True))
        self.assertTrue(button.isEnabled())
        self.assertEqual(button.toolTip(), "")
        self.window.toggle_connection("slow_a")
        self.window.toggle_connection("slow_b")
        self.assertEqual(self.window.connecting_names(), ("slow_a", "slow_b"))
        self.app.processEvents()
        self.assertFalse(button.isEnabled())
        self.assertEqual(button.toolTip(), "Waiting for slow_a and slow_b to finish connecting.")

        # Every way of entering: the method, a click, the Enter key (the
        # button is the window's default button).
        self.assertFalse(self.window.enter())
        button.click()
        for target in (self.window, button):
            for key in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter, QtCore.Qt.Key.Key_Space):
                QtTest.QTest.keyClick(target, key)
        self.app.processEvents()
        self.assertEqual(entered, [])
        self.assertFalse(self.session.frozen)
        self.assertFalse(self.window.has_entered)
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.working.exists())  # a refused Enter saves nothing
        line = self.window.log_lines()[-1]
        self.assertIn("Enter ZMeter is not possible yet: waiting for slow_a and slow_b to finish connecting.", line)

        # One connect succeeds: the other one still blocks.
        self.start.manager.device_instance("slow_a").connected = True
        self.wait_status("slow_a", DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.assertFalse(button.isEnabled())
        self.assertEqual(button.toolTip(), "Waiting for slow_b to finish connecting.")
        # The last one fails: enabled again through the status events, no click.
        self.start.manager.device_instance("slow_b").broken = True
        self.wait_status("slow_b", DeviceStatus.FAILED)
        self.assertTrue(button.isEnabled())
        self.assertEqual(button.toolTip(), "")
        button.click()
        self.assertEqual(entered, [True])
        self.assertTrue(self.session.frozen)

    def test_disconnecting_a_connecting_device_frees_enter(self):
        self.slow_devices()
        self.window.toggle_connection("slow_a")
        self.app.processEvents()
        self.assertFalse(self.window.enter_button.isEnabled())
        self.assertEqual(self.actions("slow_a").connect_button.text(), "Disconnect")
        self.actions("slow_a").connect_button.click()
        self.wait_status("slow_a", DeviceStatus.DISCONNECTED)
        self.assertTrue(self.window.enter_button.isEnabled())

    def test_removing_a_connecting_device_frees_enter(self):
        self.slow_devices()
        self.window.toggle_connection("slow_a")
        self.app.processEvents()
        self.assertFalse(self.window.enter_button.isEnabled())
        self.actions("slow_a").remove_button.click()
        self.app.processEvents()
        self.assertTrue(self.window.enter_button.isEnabled())
        self.assertEqual(self.window.enter_button.toolTip(), "")

    def panel_connect(self, name, *, fail=False):
        """Start a connect the way the device's own panel does (through its
        Runner, not the Session). It keeps running until the returned gate
        is set."""
        from core.device_management.session_host import runner_of
        from zcore.runner import Operation, Source

        runner = runner_of(self.start.manager.device_instance(name))
        gate, running = threading.Event(), threading.Event()
        self.addCleanup(gate.set)  # before the teardown, whatever the test did
        real_connect = runner.device.connect

        def slow_connect(address, timeout_s):
            running.set()
            gate.wait(WAIT_S)
            if fail:
                raise RuntimeError("the instrument does not answer")
            return real_connect(address, timeout_s)

        runner.device.connect = slow_connect
        future = runner.submit(Operation.connect("SIM::A", source=Source.PANEL))
        self.assertTrue(running.wait(WAIT_S))
        return gate, future

    def test_enter_waits_for_a_connect_started_in_the_device_panel(self):
        """A connect started in a declarative device's own panel has no
        Session status "connecting"; Enter ZMeter waits for it all the same."""
        self.make([
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        button = self.window.enter_button
        self.assertFalse(self.start.host.connect_running("sim"))
        self.assertFalse(self.start.host.connect_running("no_such_device"))
        gate, future = self.panel_connect("sim")
        self.wait_for(lambda: not button.isEnabled(), "Enter ZMeter to be greyed out")
        self.assertEqual(self.session.device("sim").status, DeviceStatus.DISCONNECTED)
        self.assertTrue(self.start.host.connect_running("sim"))
        self.assertFalse(self.start.host.connect_running("mock_device_0"))
        self.assertEqual(self.window.connecting_names(), ("sim",))
        self.assertEqual(button.toolTip(), "Waiting for sim to finish connecting.")
        self.assertFalse(self.window.enter())
        button.click()
        QtTest.QTest.keyClick(self.window, QtCore.Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertFalse(self.session.frozen)
        self.assertFalse(self.window.has_entered)
        self.assertIn(
            "Enter ZMeter is not possible yet: waiting for sim to finish connecting.", self.window.log_lines()[-1]
        )

        gate.set()
        future.result(WAIT_S)
        # Enabled again without a click, through the device's state events.
        self.wait_for(button.isEnabled, "Enter ZMeter to come back")
        self.assertEqual(button.toolTip(), "")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertTrue(self.window.enter())
        self.assertTrue(self.session.frozen)

    def test_a_panel_connect_that_fails_frees_enter(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        button = self.window.enter_button
        gate, future = self.panel_connect("sim", fail=True)
        self.wait_for(lambda: not button.isEnabled(), "Enter ZMeter to be greyed out")
        gate.set()
        try:
            future.result(WAIT_S)
        except Exception:
            pass  # the failed connect; only its end matters here
        self.wait_for(button.isEnabled, "Enter ZMeter to come back")
        self.assertEqual(button.toolTip(), "")
        self.assertEqual(self.window.connecting_names(), ())
        self.assertNotIn(self.session.device("sim").status, (DeviceStatus.CONNECTED, DeviceStatus.CONNECTING))
        self.assertTrue(self.window.enter())

    def test_failed_wrong_unbuilt_and_untouched_devices_do_not_block_enter(self):
        self.make()
        path = Path(self.temp.name) / "list.json"
        path.write_text(json.dumps({"schema_version": 1, "devices": [
            {"name": "sim_ok", "driver": "sim_device", "address": "SIM::A"},
            {"name": "sim_silent", "driver": "sim_device", "address": "SIM::NOREPLY"},
            {"name": "sim_wrong", "driver": "sim_device", "address": "SIM::WRONG"},
            {"name": "never", "driver": "mock_device", "address": ""},
            {"name": "bad", "driver": "no_such_driver", "address": ""},
        ]}), encoding="utf-8")
        self.assertTrue(self.window.load_path(path))
        for name in ("sim_ok", "sim_silent", "sim_wrong"):
            self.window.toggle_connection(name)
        self.wait_status("sim_ok", DeviceStatus.CONNECTED)
        self.wait_status("sim_silent", DeviceStatus.FAILED)
        self.wait_status("sim_wrong", DeviceStatus.WRONG_INSTRUMENT)
        self.assertEqual(self.session.device("never").status, DeviceStatus.DISCONNECTED)
        self.assertEqual(self.session.device("bad").status, DeviceStatus.BUILD_FAILED)
        self.assertTrue(self.window.enter_button.isEnabled())
        self.assertEqual(self.window.enter_button.toolTip(), "")
        self.assertTrue(self.window.enter())


class AfterEnterTestCase(WindowTestCase):
    def main_window(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        main = MainWindow(info=ScanInfo, save_path=data.name, device_manager=self.start.manager,
                          device_session=self.session, device_config_path=self.working,
                          device_manager_window=self.window)

        def close():
            main.shutdown_session()
            main.scanlist.hide()
            main.hide()
            main.deleteLater()
            self.app.processEvents()

        self.addCleanup(close)
        return main


class CatalogAfterEnterTests(AfterEnterTestCase):
    """A connection that changes after Enter ZMeter does not lock the
    catalog: the artificial channel's Set config still works."""

    def set_artificial_config(self, main, x, y):
        window = main.artificial_channels_window.current_page
        window.ocx_nested_menu.set_chosen_one(x)
        window.ocy_nested_menu.set_chosen_one(y)
        shown = []
        with mock.patch.object(QtWidgets.QMessageBox, "warning", lambda *args: shown.append(args[1:])):
            applied = window._on_set_config_clicked()
        self.assertEqual(shown, [])
        self.assertTrue(applied)
        self.assertEqual(main.artificial_channels_window.current_page.logic.original_channels, (x, y))

    def states(self):
        return {record.device_id: record.state.value for record in self.start.manager.snapshot().records}

    def test_connect_that_finishes_after_enter(self):
        registry = build_default_registry()
        registry.register(slow_registration())
        self.make([
            DeviceEntry(name="mock_device_0", driver="mock_device"),
            DeviceEntry(name="slow", driver="slow_old"),
        ], registry=registry)
        # Enter ZMeter waits for a connect started in the Device Manager, so
        # this connect starts after Enter (the Session still allows it).
        self.assertTrue(self.window.enter())
        self.session.connect("slow")
        main = self.main_window()
        self.assertEqual(self.states()["slow"], "connecting")
        self.start.manager.device_instance("slow").connected = True
        self.wait_status("slow", DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.assertEqual(self.states()["slow"], "connected")
        self.set_artificial_config(main, "mock_device_0_channel_A", "mock_device_0_channel_B")
        main.channels.refresh()  # Shift Compensation changes use the same path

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


class AddAfterEnterTests(AfterEnterTestCase):
    """The Device Manager after Enter ZMeter (phase 2 PR 17): opened again
    from the main window, it adds devices while no scan and no queue runs."""

    def entered(self):
        self.make([DeviceEntry(name="mock_device_0", driver="mock_device")])
        self.assertTrue(self.window.enter())
        return self.main_window()

    def saved_names(self):
        return [d["name"] for d in json.loads(self.working.read_text(encoding="utf-8"))["devices"]]

    def test_the_main_window_opens_it_again(self):
        main = self.entered()
        self.assertFalse(self.window.isVisible())
        main.device_manager_button.click()
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.window.enter_button.isVisible())
        self.assertFalse(self.window.quit_button.isVisible())
        self.assertFalse(self.actions("mock_device_0").remove_button.isEnabled())
        self.window.close()  # only hides it
        self.assertFalse(self.session.device("mock_device_0").entry.problem)
        main.device_manager_button.click()
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.questions, [])

    def test_an_added_device_is_used_in_a_scan(self):
        main = self.entered()
        buttons = len(main.open_equipment_buttons)
        device = self.window.add("sim_device", name="sim", address="SIM::A")
        self.assertIsNotNone(device)
        self.assertEqual(self.saved_names(), ["mock_device_0", "sim"])
        self.app.processEvents()
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)

        self.assertIn("channel_A", main.setter_equipment_info["sim"])
        self.assertIn("channel_A", main.scanlist.setter_equipment_info["sim"])
        self.assertEqual(len(main.open_equipment_buttons), buttons + 1)
        self.assertEqual(main.scan_range_window.table.rowCount(), 2)
        response = main.command_router.route_command({
            "request_id": "1", "source_device": "test", "action": "write",
            "target_device": "sim", "channel": "channel_A", "value": 0.5,
        })
        self.assertTrue(response["ok"], response)
        # The scan range (here the declared one) is checked.
        self.assertTrue(main.channel_service.write("sim_channel_A", 50.0).refused)

        logic = ScanLogic(channels=main.channel_service)
        logic.initialize_scan_data(
            {"levels": one_dimensional_scan("sim_channel_A", (0.0, 1.0, 2.0), ["sim_channel_A"])}
        )
        main.stop_equipments_for_scanning(["sim"])
        try:
            logic.scan()
        finally:
            main.start_equipments(["sim"])
        np.testing.assert_allclose(logic.level_data_arrays[0][0], [0.0, 1.0, 2.0], atol=0.05)

    def test_a_failed_save_is_reported_and_the_next_change_saves(self):
        self.entered()
        with mock.patch.object(self.session, "save", side_effect=OSError("disk full")):
            self.assertIsNotNone(self.window.add("sim_device", name="sim", address="SIM::A"))
        lines = "\n".join(str(line) for line in self.window.log_lines())
        self.assertIn("disk full", lines)
        self.assertIn("missing at the next start", lines)
        self.assertEqual(self.saved_names(), ["mock_device_0"])
        self.assertTrue(self.session.dirty)
        self.assertIsNotNone(self.window.add("sim_device", name="sim2", address="SIM::B"))
        self.assertEqual(self.saved_names(), ["mock_device_0", "sim", "sim2"])

    def test_scan_settings_stay_when_neither_saving_nor_undoing_works(self):
        main = self.entered()
        with (
            mock.patch.object(self.session, "save", side_effect=OSError("disk full")),
            mock.patch.object(
                self.session, "set_scan_settings", side_effect=[None, SessionError("a window failed")]
            ),
        ):
            error = main.apply_session_scan_settings("mock_device_0", {}, None)
        self.assertIn("disk full", error)
        self.app.processEvents()
        self.assertIn("could not be put back", main.scan_range_window.log_plainTextEdit.toPlainText())

    def test_nothing_is_added_while_a_scan_runs(self):
        main = self.entered()
        with mock.patch.object(main.scanlist, "catalog_mutation_blockers", return_value=("scan running",)):
            self.assertIsNone(self.window.add("sim_device", name="sim", address="SIM::A"))
            self.window.add_device()  # no dialog
            self.assertFalse(self.window.start_search())
        self.assertEqual(self.session.names, ("mock_device_0",))
        self.assertTrue(any("ZMeter is busy (scan running)" in line for line in self.window.log_lines()))
        self.assertNotIn("sim", main.setter_equipment_info)

    def test_a_device_that_cannot_be_built_is_not_kept(self):
        main = self.entered()
        with mock.patch.object(self.start.manager, "build_device", side_effect=RuntimeError("no such port")):
            self.assertIsNone(self.window.add("sim_device", name="sim", address="SIM::A"))
        self.assertTrue(any("no such port" in line for line in self.window.log_lines()))
        self.assertEqual(self.session.names, ("mock_device_0",))
        self.assertEqual(self.saved_names(), ["mock_device_0"])
        self.assertIsNotNone(self.window.add("sim_device", name="sim", address="SIM::A"))
        self.assertIn("sim", main.setter_equipment_info)

    def test_a_failing_window_takes_the_device_out_again(self):
        main = self.entered()
        before = main.channels.catalog
        with mock.patch.object(main.command_router, "publish_catalog", side_effect=[RuntimeError("boom"), None]):
            self.assertIsNone(self.window.add("sim_device", name="sim", address="SIM::A"))
        self.assertEqual(self.session.names, ("mock_device_0",))
        self.assertNotIn("sim", main.equips)
        self.assertEqual(main.channels.catalog.setter_channels, before.setter_channels)
        self.assertNotIn("sim", self.start.manager.snapshot().equipment)
        self.assertIsNotNone(self.window.add("sim_device", name="sim", address="SIM::A"))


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
            seen["maximized"] = window.isMaximized()
            window.add("sim_device", address="SIM::A")
            window.enter()
            seen["frozen"] = start.session.frozen
            QtCore.QTimer.singleShot(50, self.app.quit)

        code, start, saved = self.run_start(config, action)
        self.assertEqual(code, 0)
        self.assertTrue(seen["frozen"])
        self.assertTrue(seen["maximized"])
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
