from __future__ import annotations

import os
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtTest, QtWidgets

from core.shared_runtime.visa import VisaRuntime
from core.shared_runtime.visa_qt import (
    ADDRESS_HORIZONTAL_PADDING,
    ADDRESS_MINIMUM_WIDTH,
    BUSY_TOOLTIP,
    VisaDiscoveryController,
    VisaResourceRefresh,
)


class FakeManager:
    def __init__(self):
        self.list_calls = 0
        self.close_calls = 0

    def list_resources(self, _query="?*::INSTR"):
        self.list_calls += 1
        return ("GPIB0::1::INSTR",)

    def close(self):
        self.close_calls += 1


class VisaDiscoveryWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_discovery_occurs_only_after_refresh_and_emits_signals(self):
        manager = FakeManager()
        runtime = VisaRuntime(manager_factory=lambda: manager)
        controller = VisaDiscoveryController(runtime)
        resources = []
        errors = []
        controller.resources.connect(resources.append)
        controller.error.connect(errors.append)
        self.assertEqual(manager.list_calls, 0)
        controller.refresh()
        deadline = time.monotonic() + 5
        while controller.busy and time.monotonic() < deadline:
            QtTest.QTest.qWait(5)
        self.assertEqual(resources, [("GPIB0::1::INSTR",)])
        self.assertEqual(errors, [])
        self.assertEqual(manager.list_calls, 1)


class FakeDiscoveryRuntime:
    def __init__(self, resources=(), error: Exception | None = None):
        self.resources = tuple(resources)
        self.error = error
        self.list_calls = 0
        self.open_calls = 0

    def list_resources(self, _query="?*::INSTR"):
        self.list_calls += 1
        if self.error is not None:
            raise self.error
        return self.resources

    def open_resource(self, *_args, **_kwargs):
        self.open_calls += 1
        raise AssertionError("VISA refresh must not open a resource")


class VisaResourceRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _make_refresh(self, runtime, *, timeout_ms=10_000):
        parent = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(parent)
        combo = QtWidgets.QComboBox(parent)
        layout.addWidget(combo)
        refresh = VisaResourceRefresh(
            runtime,
            combo,
            parent,
            timeout_ms=timeout_ms,
        )
        self.addCleanup(parent.close)
        return combo, refresh

    def _wait_until(self, predicate, timeout_ms=2000):
        deadline = time.monotonic() + timeout_ms / 1000
        while not predicate() and time.monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            QtTest.QTest.qWait(5)
        self.assertTrue(predicate(), "timed out waiting for Qt worker")

    def _settle(self, ms=60):
        """Let anything that was scheduled for a later event-loop turn run."""
        deadline = time.monotonic() + ms / 1000
        while time.monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            QtTest.QTest.qWait(5)

    def test_nothing_is_listed_until_refresh_is_pressed(self):
        address = "USB0::0x1234::0x5678::SERIAL-NUMBER-WITH-LONG-SUFFIX::INSTR"
        runtime = FakeDiscoveryRuntime((address,))
        combo, refresh = self._make_refresh(runtime)

        self._settle()
        self.assertEqual(runtime.list_calls, 0)  # building the panel lists nothing
        self.assertFalse(refresh.controller.busy)
        self.assertEqual(combo.count(), 0)
        self.assertTrue(refresh.button.isEnabled())
        self.assertTrue(refresh.status_label.isHidden())

        refresh.button.click()
        self._wait_until(
            lambda: runtime.list_calls == 1 and not refresh.controller.busy
        )

        expected_width = (
            combo.fontMetrics().horizontalAdvance(address)
            + ADDRESS_HORIZONTAL_PADDING
        )
        self.assertEqual(combo.currentText(), address)
        self.assertGreaterEqual(combo.minimumWidth(), ADDRESS_MINIMUM_WIDTH)
        self.assertGreaterEqual(combo.minimumWidth(), expected_width)
        self.assertGreaterEqual(combo.view().minimumWidth(), expected_width)
        self.assertEqual(runtime.open_calls, 0)
        self.assertTrue(refresh.status_label.isHidden())
        self.assertEqual(refresh.button.toolTip(), "Found 1 VISA address(es).")

        refresh.button.click()
        self._wait_until(
            lambda: runtime.list_calls == 2 and not refresh.controller.busy
        )
        self.assertEqual(runtime.open_calls, 0)

    def test_an_address_set_from_outside_is_shown_and_kept_without_a_listing(self):
        # The Device Manager puts the configured address into the combo the
        # way core.device_management.registrations._prefill_combo does.
        configured = "USB0::0x05E6::0x2450::CONFIGURED-ADDRESS-WITH-LONG-SERIAL::INSTR"
        runtime = FakeDiscoveryRuntime(("GPIB0::1::INSTR", "GPIB0::2::INSTR"))
        combo, refresh = self._make_refresh(runtime)
        combo.addItem(configured)
        combo.setCurrentText(configured)

        self._settle()
        self.assertEqual(runtime.list_calls, 0)
        self.assertEqual(combo.currentText(), configured)  # usable without a listing
        expected_width = (
            combo.fontMetrics().horizontalAdvance(configured)
            + ADDRESS_HORIZONTAL_PADDING
        )
        self.assertGreaterEqual(combo.minimumWidth(), expected_width)  # readable in full
        self.assertGreaterEqual(combo.view().minimumWidth(), expected_width)

        refresh.button.click()
        self._wait_until(
            lambda: runtime.list_calls == 1 and not refresh.controller.busy
        )
        items = [combo.itemText(index) for index in range(combo.count())]
        self.assertEqual(items, ["GPIB0::1::INSTR", "GPIB0::2::INSTR", configured])
        self.assertEqual(combo.currentText(), configured)  # the listing keeps it selected

    def test_a_failed_listing_shows_one_sentence_without_hovering(self):
        runtime = FakeDiscoveryRuntime(error=RuntimeError("backend unavailable"))
        _combo, refresh = self._make_refresh(runtime)
        self._settle()
        self.assertEqual(runtime.list_calls, 0)

        refresh.button.click()
        self._wait_until(
            lambda: runtime.list_calls == 1 and not refresh.controller.busy
        )

        expected = (
            "The VISA address list could not be read (backend unavailable); "
            "check the VISA installation and press Refresh VISA again."
        )
        self.assertFalse(refresh.status_label.isHidden())
        self.assertEqual(refresh.status_label.text(), expected)
        self.assertEqual(refresh.button.toolTip(), expected)
        self.assertTrue(refresh.button.isEnabled())
        self.assertEqual(runtime.open_calls, 0)

        # The next listing that works takes the message away again.
        runtime.error = None
        runtime.resources = ("GPIB0::1::INSTR",)
        refresh.button.click()
        self._wait_until(
            lambda: runtime.list_calls == 2 and not refresh.controller.busy
        )
        self.assertTrue(refresh.status_label.isHidden())
        self.assertEqual(refresh.button.toolTip(), "Found 1 VISA address(es).")

    def test_timeout_ignores_late_result_and_retains_worker_until_finished(self):
        class BlockingRuntime(FakeDiscoveryRuntime):
            def __init__(self):
                super().__init__(("GPIB0::LATE::INSTR",))
                self.entered = threading.Event()
                self.release = threading.Event()

            def list_resources(self, _query="?*::INSTR"):
                self.list_calls += 1
                self.entered.set()
                if not self.release.wait(2):
                    raise TimeoutError("test did not release VISA discovery")
                return self.resources

        runtime = BlockingRuntime()
        combo, refresh = self._make_refresh(runtime, timeout_ms=20)
        controller = refresh.controller
        self._settle()
        self.assertFalse(runtime.entered.is_set())  # nothing starts by itself

        refresh.button.click()
        self.assertFalse(refresh.button.isEnabled())
        self.assertEqual(refresh.button.toolTip(), BUSY_TOOLTIP)  # says why it is grey
        self._wait_until(runtime.entered.is_set)
        self._wait_until(lambda: not refresh.status_label.isHidden())
        expected = (
            "The VISA address list was not updated because VISA did not answer "
            "within 0.02 s; wait until Refresh VISA is available again, or "
            "restart ZMeter if it stays grey."
        )
        self.assertEqual(refresh.status_label.text(), expected)
        self.assertEqual(refresh.button.toolTip(), expected)
        self.assertTrue(controller.busy)
        self.assertTrue(controller.timed_out)
        self.assertFalse(refresh.button.isEnabled())
        self.assertFalse(controller.refresh())

        refresh._owner.close()
        QtWidgets.QApplication.processEvents()
        self.assertTrue(controller.busy)

        runtime.release.set()
        self._wait_until(lambda: not controller.busy)
        self.assertEqual(combo.count(), 0)
        self.assertTrue(refresh.button.isEnabled())
        self.assertEqual(refresh.status_label.text(), expected)  # the late result is ignored


if __name__ == "__main__":
    unittest.main()
