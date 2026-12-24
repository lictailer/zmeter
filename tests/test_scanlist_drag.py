"""When the mouse starts a drag of a scan in the scan list.

On Windows ``QDrag.exec()`` holds the window thread until the mouse moves over
the window the drag began in. A drag started by the second press of a
double-click, with the scan window opening on top, therefore froze ZMeter.
Offscreen Qt with a fake ``QDrag``; no device is contacted.
"""

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtGui, QtWidgets

from core.scan_info import ScanInfo
from core.scanlist import ScanItem
from tests.test_scan_persistence import _PersistenceMainWindow

PRESS = QtCore.QEvent.Type.MouseButtonPress
MOVE = QtCore.QEvent.Type.MouseMove
RELEASE = QtCore.QEvent.Type.MouseButtonRelease
DOUBLE_CLICK = QtCore.QEvent.Type.MouseButtonDblClick


class ScanItemDragTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_drag_")
        self.addCleanup(temp_directory.cleanup)
        self.main_window = _PersistenceMainWindow(Path(temp_directory.name))
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        self.item = ScanItem(
            name="map1",
            info=info,
            setter_equipment_info={},
            main_window=self.main_window,
            getter_equipment_info={},
        )
        self.item.resize(200, 60)
        self.addCleanup(self._cleanup_widgets)

        patcher = mock.patch("core.scanlist.QtGui.QDrag")
        self.drag = patcher.start()
        self.addCleanup(patcher.stop)
        self.threshold = QtWidgets.QApplication.startDragDistance()

    def _cleanup_widgets(self):
        self.item.scan.close()
        self.item.scan.deleteLater()
        self.item.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def _mouse(self, event_type, x, button=QtCore.Qt.MouseButton.LeftButton):
        none = QtCore.Qt.MouseButton.NoButton
        position = QtCore.QPointF(x, 10)
        self.app.sendEvent(
            self.item,
            QtGui.QMouseEvent(
                event_type,
                position,
                self.item.mapToGlobal(position),
                none if event_type == MOVE else button,
                none if event_type == RELEASE else button,
                QtCore.Qt.KeyboardModifier.NoModifier,
            ),
        )

    def test_a_click_that_shakes_does_not_start_a_drag(self):
        self._mouse(PRESS, 10)
        self._mouse(MOVE, 10 + self.threshold - 1)
        self._mouse(RELEASE, 10 + self.threshold - 1)
        self.drag.assert_not_called()

    def test_moving_the_drag_distance_starts_one_drag(self):
        self._mouse(PRESS, 10)
        self._mouse(MOVE, 10 + self.threshold)
        self._mouse(MOVE, 10 + 3 * self.threshold)
        self.drag.assert_called_once_with(self.item)
        self.drag.return_value.exec.assert_called_once_with()

        # The next press starts a new drag.
        self._mouse(PRESS, 10)
        self._mouse(MOVE, 10 + self.threshold)
        self.assertEqual(self.drag.call_count, 2)

    def test_a_double_click_opens_the_scan_window_and_never_drags(self):
        self._mouse(PRESS, 10)
        self._mouse(RELEASE, 10)
        self._mouse(DOUBLE_CLICK, 10)
        self.assertTrue(self.item.scan.isVisible())
        # The second press is still held while the hand moves away.
        self._mouse(MOVE, 10 + 5 * self.threshold)
        self.drag.assert_not_called()

    def test_another_button_does_not_start_a_drag(self):
        right = QtCore.Qt.MouseButton.RightButton
        self._mouse(PRESS, 10, right)
        self._mouse(MOVE, 10 + 5 * self.threshold, right)
        self.drag.assert_not_called()


if __name__ == "__main__":
    unittest.main()
