"""The system log of the main window and the launcher's use of it."""

from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

import start_zmeter
from core.shared_runtime import RuntimeServices
from tests.device_config_fixture import open_main_window


class SystemLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_system_log_is_bottom_bounded_expandable_and_normalized(self):
        with tempfile.TemporaryDirectory() as directory:
            services = RuntimeServices()
            self.addCleanup(services.shutdown)
            _manager, window = open_main_window(services, directory, [])
            try:
                path_index = next(
                    index
                    for index in range(window.verticalLayout.count())
                    if window.verticalLayout.itemAt(index).layout()
                    is window.gridLayout
                )
                system_index = window.verticalLayout.indexOf(
                    window.system_log_groupBox
                )
                self.assertGreater(system_index, path_index)
                self.assertEqual(
                    window.system_log.document().maximumBlockCount(),
                    500,
                )
                self.assertEqual(
                    window.system_log.sizePolicy().verticalPolicy(),
                    QtWidgets.QSizePolicy.Policy.Expanding,
                )
                self.assertGreater(window.system_log.maximumHeight(), 120)

                self.assertFalse(window.log_system_message("INFO", "  \n  "))
                self.assertTrue(
                    window.log_system_message(
                        "warning",
                        "First line\n   second line",
                    )
                )
                self.app.processEvents()
                self.assertIn(
                    "[WARNING] First line second line",
                    window.system_log.toPlainText(),
                )
                with self.assertRaisesRegex(ValueError, "INFO, WARNING, or ERROR"):
                    window.log_system_message("debug", "not supported")

                for index in range(510):
                    window.log_system_message("INFO", f"bounded entry {index}")
                self.app.processEvents()
                self.assertEqual(window.system_log.document().blockCount(), 500)
                scrollbar = window.system_log.verticalScrollBar()
                self.assertEqual(scrollbar.value(), scrollbar.maximum())
            finally:
                window.shutdown_session()
                window.hide()
                window.deleteLater()

    def test_the_launcher_uses_the_window_and_otherwise_stderr(self):
        window = SimpleNamespace(log_system_message=mock.Mock(return_value=True))
        stderr = StringIO()
        with redirect_stderr(stderr):
            start_zmeter._report_system_or_stderr(
                window,
                "WARNING",
                "runtime warning",
            )
        window.log_system_message.assert_called_once_with(
            "WARNING",
            "runtime warning",
        )
        self.assertEqual(stderr.getvalue(), "")

        with redirect_stderr(stderr):
            start_zmeter._report_system_or_stderr(
                None,
                "ERROR",
                "pre-window failure",
            )
        self.assertIn("pre-window failure", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
