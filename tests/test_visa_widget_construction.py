from __future__ import annotations

import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtTest, QtWidgets

from core.device_management.registrations import (
    hp34401a_registration,
    keithley24xx_registration,
    sr830_registration,
    sr860_registration,
)
from core.shared_runtime.visa import VisaRuntime
from devices.hp34401a.hp34401a_main import HP34401A
from devices.keithley24xx.keithley24xx_main import Keithley24xx
from devices.sr830.sr830_main import SR830
from devices.sr860.sr860_main import SR860


class VisaWidgetConstructionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_dropdown_widgets_list_only_when_refresh_is_pressed(self):
        factory_calls = []

        class FakeManager:
            def __init__(self):
                self.list_calls = 0
                self.open_calls = 0

            def list_resources(self, _query="?*::INSTR"):
                self.list_calls += 1
                return ("GPIB0::1::INSTR",)

            def open_resource(self, *_args, **_kwargs):
                self.open_calls += 1
                raise AssertionError("a VISA listing must not open resources")

            def close(self):
                pass

        manager = FakeManager()

        def manager_factory():
            factory_calls.append(True)
            return manager

        runtime = VisaRuntime(manager_factory=manager_factory)
        # (widget, name of its address combo, its registration)
        panels = [
            (HP34401A(runtime), "address_comboBox", hp34401a_registration()),
            (Keithley24xx(runtime), "address_cb", keithley24xx_registration()),
            (SR830(runtime), "address_cb", sr830_registration()),
            (SR860(runtime), "address_cb", sr860_registration()),
        ]
        widgets = [widget for widget, _combo_name, _registration in panels]
        self.addCleanup(lambda: [widget.close() for widget in widgets])

        def process_events(until=None, seconds=0.1):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline and not (until and until()):
                QtWidgets.QApplication.processEvents()
                QtTest.QTest.qWait(5)

        # Building the panels lists nothing and does not even create the
        # VISA manager, also after the event loop has run.
        process_events()
        self.assertEqual(factory_calls, [])
        self.assertEqual(manager.list_calls, 0)

        # The address the Device Manager has for the device is shown and
        # selected without a listing (the registry's configure step).
        configured = "GPIB0::22::INSTR"
        for widget, combo_name, registration in panels:
            registration.configure_instance(widget, {"address": configured})
            combo = getattr(widget, combo_name)
            self.assertEqual(combo.currentText(), configured, type(widget).__name__)
            self.assertFalse(widget.visa_refresh.controller.busy)
        process_events()
        self.assertEqual(factory_calls, [])
        self.assertEqual(manager.list_calls, 0)

        # Refresh VISA fills the list and keeps the configured address.
        for widget, combo_name, _registration in panels:
            button = widget.findChild(
                QtWidgets.QPushButton, "refresh_visa_button"
            )
            self.assertIsNotNone(button, type(widget).__name__)
            self.assertEqual(button.text(), "Refresh VISA")
            button.click()
        process_events(
            lambda: manager.list_calls == len(widgets)
            and not any(widget.visa_refresh.controller.busy for widget in widgets),
            seconds=3,
        )

        self.assertEqual(factory_calls, [True])
        self.assertEqual(manager.list_calls, len(widgets))
        self.assertEqual(manager.open_calls, 0)
        for widget, combo_name, _registration in panels:
            combo = getattr(widget, combo_name)
            items = [combo.itemText(index) for index in range(combo.count())]
            self.assertEqual(items, ["GPIB0::1::INSTR", configured], type(widget).__name__)
            self.assertEqual(combo.currentText(), configured)
            self.assertGreaterEqual(combo.minimumWidth(), 320)
            self.assertTrue(widget.visa_refresh.status_label.isHidden())

        runtime.shutdown()


if __name__ == "__main__":
    unittest.main()
