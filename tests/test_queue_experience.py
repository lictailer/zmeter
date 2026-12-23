"""Queue behaviour of the experience update, against the real pieces.

The queue mechanics (stop on failure, refused manual sets, window hiding) are
in ``test_scanlist_live_queue`` with deterministic fake items. These tests use
the real scan-list window (its ``.ui`` file), a real scan window and the real
channel service. Offscreen Qt; no device is contacted.
"""

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from core.queue_model import LiveQueueModel, QueueItemState
from core.scan_info import ScanInfo
from core.scanlist import (
    ManualSetCommand,
    ManualSetItem,
    ManualSetLogic,
    QueueItemRefusedError,
    ScanItem,
    ScanList,
    queue_error_text,
)
from core.slack_notify.messages import queue_text
from tests.test_scan_persistence import _PersistenceMainWindow
from zcore.channels.providers import ArtificialScanProvider, LegacyProvider
from zcore.channels.service import ChannelService

SETTERS = {"nidaq_0": ["AO0", "AO1"]}
GETTERS = {"nidaq_0": ["AI0", "AI1"]}


def _scan_info():
    info = copy.deepcopy(ScanInfo)
    info["comments"] = ""
    info["scan_log"] = []
    info["plots"] = {"line_plots": {}, "image_plots": {}}
    return info


class _ArtificialLogic:
    """The part of the artificial channel logic the channel layer calls."""

    artificial_channels = ("n", "E")

    def __init__(self):
        self.calls = []
        self.answer = {"skipped": False}

    def set_channel_value(self, name, value, is_scan_write=False):
        self.calls.append((name, value, is_scan_write))
        return dict(self.answer)


class _ServiceMainWindow:
    def __init__(self, service):
        self.channel_service = service
        self.scanlist = None


class ManualSetThroughTheRealChannelServiceTests(unittest.TestCase):
    """A queue manual set asks the channel service and fails on a refusal."""

    def setUp(self):
        self.written = []
        self.artificial = _ArtificialLogic()
        setters = {
            "gate": {"V": lambda value: self.written.append(("gate_V", value))},
            "artificial_channel": {
                "n": lambda value: self.fail("the catalog callable is not used"),
            },
        }
        self.service = ChannelService(
            LegacyProvider(lambda: setters, dict),
            scan_limits=lambda: {("gate", "V"): (0.0, 5.0)},
        )
        self.service.set_artificial_provider(ArtificialScanProvider(self.artificial))
        self.addCleanup(self.service.close)
        self.logic = ManualSetLogic(_ServiceMainWindow(self.service))

    def _run(self, channel, value):
        self.logic.configure(ManualSetCommand(channel, value))
        self.logic.run()  # on this thread: the worker body, without the thread
        return self.logic.result

    def test_value_inside_the_scan_range_is_written(self):
        result = self._run("gate_V", 2.5)
        self.assertTrue(result.succeeded)
        self.assertEqual(self.written, [("gate_V", 2.5)])

    def test_value_outside_the_scan_range_is_refused_and_nothing_is_written(self):
        result = self._run("gate_V", 12.0)
        self.assertFalse(result.succeeded)
        self.assertIsInstance(result.error, QueueItemRefusedError)
        self.assertEqual(
            queue_error_text(result.error),
            "value 12.0 is outside its scan range [0.0, 5.0]",
        )
        self.assertEqual(self.written, [])

    def test_value_the_artificial_channel_refuses_fails_the_manual_set(self):
        self.artificial.answer = {
            "skipped": True,
            "reason": "original_limit_exceeded",
        }
        result = self._run("artificial_channel_n", 9.0)
        self.assertFalse(result.succeeded)
        self.assertEqual(
            queue_error_text(result.error),
            "value 9.0 would move a channel behind the artificial channel "
            "outside its limit",
        )
        # The same call as before: not a sweep-point write.
        self.assertEqual(self.artificial.calls, [("n", 9.0, False)])

    def test_value_the_artificial_channel_accepts_is_written(self):
        result = self._run("artificial_channel_n", 1.0)
        self.assertTrue(result.succeeded)
        self.assertEqual(self.artificial.calls, [("n", 1.0, False)])

    def test_unknown_channel_keeps_its_error(self):
        result = self._run("nothing_here", 1.0)
        self.assertFalse(result.succeeded)
        self.assertIsInstance(result.error, KeyError)
        self.assertTrue(queue_error_text(result.error).startswith("KeyError: "))


class ScanListWindowTests(unittest.TestCase):
    """The real scan-list window, built from ``core/ui/scanlist.ui``."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_queue_ux_")
        self.addCleanup(self.temp_directory.cleanup)
        self.main_window = _PersistenceMainWindow(Path(self.temp_directory.name))
        self.scan_list = ScanList(
            info=_scan_info(),
            setter_equipment_info=SETTERS,
            getter_equipment_info=GETTERS,
            main_window=self.main_window,
        )
        self.addCleanup(self._cleanup_widgets)

    def _cleanup_widgets(self):
        self.scan_list.shutdown(timeout_ms=500)
        self.scan_list.close()
        self.scan_list.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def _log_text(self):
        return self.scan_list.logStatus_textEdit.toPlainText()

    def test_stop_on_failure_box_is_next_to_start_and_ticked_at_every_start(self):
        box = self.scan_list.stop_on_failure_checkBox
        self.assertEqual(box.text(), "Stop on failure")
        self.assertTrue(box.isChecked())
        self.assertTrue(box.toolTip())
        self.assertTrue(self.scan_list.queue_model.stop_on_failure)
        # Directly under the queue's start button, above its stop buttons.
        cell = self.scan_list.start_layout
        self.assertIs(cell.itemAt(0).layout(), self.scan_list.horizontalLayout_4)
        self.assertGreaterEqual(
            self.scan_list.horizontalLayout_4.indexOf(self.scan_list.start_pushButton),
            0,
        )
        self.assertEqual(cell.indexOf(box), 1)
        grid = self.scan_list.gridLayout
        start_row = grid.getItemPosition(grid.indexOf(cell))[0]
        stop_row = grid.getItemPosition(grid.indexOf(self.scan_list.stop_layout))[0]
        self.assertEqual(stop_row, start_row + 1)

        # A second window (the next program start) is ticked again, whatever
        # the first one was left at: nothing is saved.
        box.setChecked(False)
        other = ScanList(
            info=_scan_info(),
            setter_equipment_info=SETTERS,
            getter_equipment_info=GETTERS,
            main_window=self.main_window,
        )
        try:
            self.assertTrue(other.stop_on_failure_checkBox.isChecked())
            self.assertTrue(other.queue_model.stop_on_failure)
        finally:
            other.shutdown(timeout_ms=500)
            other.close()
            other.deleteLater()

    def test_tick_box_sets_the_value_the_queue_reads(self):
        box = self.scan_list.stop_on_failure_checkBox
        box.setChecked(False)
        self.assertFalse(self.scan_list.queue_model.stop_on_failure)
        box.setChecked(True)
        self.assertTrue(self.scan_list.queue_model.stop_on_failure)
        # It stays usable while the queue runs: nothing disables it.
        self.assertTrue(box.isEnabled())

    def test_log_pane_is_part_of_the_scan_list_window(self):
        # The plain lines count because the log pane sits beside the lists.
        self.scan_list.show()
        self.app.processEvents()
        self.assertIs(self.scan_list.logStatus_textEdit.window(), self.scan_list)
        self.assertTrue(self.scan_list.logStatus_textEdit.isVisible())

    def _drop(self, target, source):
        event = mock.Mock()
        event.source.return_value = source
        event.position.return_value = QtCore.QPointF(5.0, 5.0)
        target.dropEvent(event)

    def test_drop_that_a_list_does_not_take_says_why(self):
        scan_item = self.scan_list.list_available.get_widgets()[0]
        past_count = self.scan_list.list_past.layout.count()

        self._drop(self.scan_list.list_past, scan_item)
        self.assertEqual(self.scan_list.list_past.layout.count(), past_count)
        self.assertIn(
            "Nothing can be dropped into Past Scans: it only lists the items "
            "the queue has finished.",
            self._log_text(),
        )

        self._drop(self.scan_list.list_manual, scan_item)
        self.assertEqual(self.scan_list.list_manual.layout.count(), 0)
        self.assertIn(
            "The manual-set list takes manual sets only. Drop a scan into "
            "Availables or the Queue.",
            self._log_text(),
        )

    def test_reordering_past_scans_says_why_nothing_moves(self):
        manual = ManualSetItem("default_wait", 0.0, main_window=self.main_window)
        self.scan_list.list_past.layout.addWidget(manual)
        self._drop(self.scan_list.list_past, manual)
        self.assertIn(
            "Past Scans keeps its order; items cannot be moved in it.",
            self._log_text(),
        )

    def test_add_without_a_channel_and_empty_queue_actions_say_what_to_do(self):
        self.scan_list.add_manual_set_item_from_ui()
        self.assertIn("Manual set not added: choose its channel first", self._log_text())
        self.assertIsNone(self.scan_list.save_queue(self.temp_directory.name + "/q"))
        self.assertIn("Queue not saved: the queue is empty.", self._log_text())
        self.assertEqual(self.scan_list.when_clear_queue_clicked(), 0)
        self.assertIn("Nothing to clear: no item is waiting", self._log_text())
        self.assertNotIn("ignored", self._log_text())

    def test_saving_into_an_existing_folder_says_to_choose_a_new_name(self):
        manual = ManualSetItem("nidaq_0_AO0", 0.5, main_window=self.main_window)
        self.assertTrue(self.scan_list.list_queue.add_item(manual))
        self.assertIsNone(self.scan_list.save_queue(self.temp_directory.name))
        text = self._log_text()
        self.assertIn("Queue not saved:", text)
        self.assertIn("already exists. Choose a new folder name", text)
        self.assertNotIn("FileExistsError", text)

    def test_adding_while_zmeter_closes_says_so(self):
        self.scan_list._ui_sealed = True
        try:
            available = self.scan_list.list_available.layout.count()
            self.scan_list.add_empty_scan_item()
            self.scan_list.add_manual_set_item_from_ui()
            self.scan_list.add_slack_notification_item()
            self.assertEqual(self.scan_list.list_available.layout.count(), available)
            self.assertEqual(self.scan_list.list_manual.layout.count(), 0)
        finally:
            self.scan_list._ui_sealed = False
        text = self._log_text()
        self.assertEqual(text.count("ZMeter is closing"), 3)
        self.assertNotIn("mutation", text)


class RealQueueRunHidesTheScanWindowTests(unittest.TestCase):
    """The real queue thread and scan-list window run a real scan window whose
    run is simulated: started, then "files saved"."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        sleep_patch = mock.patch.object(QtCore.QThread, "sleep", return_value=None)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_queue_ux_")
        self.addCleanup(self.temp_directory.cleanup)
        self.main_window = _PersistenceMainWindow(Path(self.temp_directory.name))
        self.scan_list = ScanList(
            info=_scan_info(),
            setter_equipment_info=SETTERS,
            getter_equipment_info=GETTERS,
            main_window=self.main_window,
        )
        self.main_window.scanlist = self.scan_list
        self.addCleanup(self._cleanup_widgets)

    def _cleanup_widgets(self):
        for item in self.scan_list.iter_scan_items():
            item.scan._outputs_finalized = True
        self.scan_list.shutdown(timeout_ms=3_000)
        self.scan_list.close()
        self.scan_list.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def _wait_until(self, predicate, message, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
            if predicate():
                return
            time.sleep(0.005)
        self.fail(message)

    def _queued_scan(self, name):
        template = self.scan_list.list_available.get_widgets()[0]
        item = self.scan_list.list_queue.clone_scan_item(template)
        item.scan.lineEdit.setText(name)
        self.assertTrue(self.scan_list.list_queue.add_item(item))

        def start_run():
            # What a started scan looks like to the queue: files not saved yet.
            item.scan._outputs_finalized = False
            return True

        item.scan.when_scan_clicked = start_run
        return item

    def test_window_is_open_during_the_run_and_hidden_after_the_files_are_saved(self):
        first = self._queued_scan("first")
        second = self._queued_scan("second")
        self.assertFalse(first.scan.isVisible())

        self.scan_list.start_queue()
        self._wait_until(
            lambda: first._queue_state is QueueItemState.CURRENT
            and not first.scan._outputs_finalized,
            "the queue did not start the first scan",
        )
        self.assertTrue(first.scan.isVisible())

        # Still saving: the window must stay, and the queue must wait.
        for _ in range(20):
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(first.scan.isVisible())
        self.assertIs(second._queue_state, QueueItemState.PENDING)

        first.scan._outputs_finalized = True
        self._wait_until(
            lambda: second._queue_state is QueueItemState.CURRENT
            and not second.scan._outputs_finalized,
            "the queue did not go on to the second scan",
        )
        self.assertFalse(first.scan.isVisible())
        self.assertTrue(second.scan.isVisible())
        self.assertGreaterEqual(self.scan_list.list_past.layout.indexOf(first), 0)

        # The second scan ends with an error: its window stays open and the
        # queue reports the failure.
        second.scan._run_error_message = "Scan I/O error: read nidaq_0_AI0"
        second.scan._outputs_finalized = True
        self._wait_until(
            lambda: not self.scan_list.logic.isRunning()
            and self.scan_list._queue_completion_delivered,
            "the queue did not end",
        )
        self.assertTrue(second.scan.isVisible())
        self.assertIs(
            self.scan_list.queue_model.entry_for_item(second).state,
            QueueItemState.FAILED,
        )

        # A double-click in Past Scans brings the hidden window back.
        first.mouseDoubleClickEvent(None)
        self.app.processEvents()
        self.assertTrue(first.scan.isVisible())
        self.assertEqual(first.scan.lineEdit.text(), "first")


class QueueScanWindowTests(unittest.TestCase):
    """Hiding the real scan window of a scan the queue ran."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_queue_ux_")
        self.addCleanup(self.temp_directory.cleanup)
        self.main_window = _PersistenceMainWindow(Path(self.temp_directory.name))
        self.item = ScanItem(
            name="map1",
            info=_scan_info(),
            setter_equipment_info=SETTERS,
            main_window=self.main_window,
            getter_equipment_info=GETTERS,
        )
        self.addCleanup(self._cleanup_widgets)
        self.item.scan.show()
        self.app.processEvents()

    def _cleanup_widgets(self):
        self.item.scan.close()
        self.item.scan.deleteLater()
        self.item.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def test_normal_end_hides_the_window_and_a_double_click_shows_it_again(self):
        scan = self.item.scan
        plots = list(scan.graphing_plots)
        closed = []
        scan.destroyed.connect(lambda *_: closed.append("destroyed"))
        self.item._started_by_queue = True

        with mock.patch.object(type(scan), "close") as close:
            self.assertTrue(self.item.hide_window_after_queue_run())
        close.assert_not_called()  # hidden, not closed
        self.app.processEvents()

        self.assertFalse(scan.isVisible())
        self.assertEqual(closed, [])
        self.assertEqual(scan.scan_state, "idle")
        self.assertTrue(scan.outputs_finalized)
        self.assertEqual(list(scan.graphing_plots), plots)
        self.assertTrue(all(plot.parent() is not None for plot in plots))

        self.item.mouseDoubleClickEvent(None)
        self.app.processEvents()
        self.assertTrue(scan.isVisible())
        self.assertEqual(list(scan.graphing_plots), plots)

        # The mark is used up: a later run by hand is never hidden.
        self.assertFalse(self.item.hide_window_after_queue_run())
        self.assertTrue(scan.isVisible())

    def test_window_stays_when_the_scan_was_not_started_by_the_queue(self):
        self.assertFalse(self.item.hide_window_after_queue_run())
        self.assertTrue(self.item.scan.isVisible())

    def test_window_stays_after_an_error_or_a_stop(self):
        scan = self.item.scan
        for attribute, value in (
            ("_run_error_message", "Scan I/O error"),
            ("_run_stop_reason", "user_stop"),
        ):
            with self.subTest(attribute):
                self.item._started_by_queue = True
                setattr(scan, attribute, value)
                try:
                    self.assertFalse(self.item.hide_window_after_queue_run())
                finally:
                    setattr(scan, attribute, None)
                self.assertTrue(scan.isVisible())

    def test_window_stays_while_outputs_are_not_saved_or_a_new_run_began(self):
        scan = self.item.scan
        self.item._started_by_queue = True
        scan._outputs_finalized = False
        try:
            self.assertFalse(self.item.hide_window_after_queue_run())
        finally:
            scan._outputs_finalized = True
        self.assertTrue(scan.isVisible())

        self.item._started_by_queue = True
        scan._scan_state = "preparing"
        try:
            self.assertFalse(self.item.hide_window_after_queue_run())
        finally:
            scan._scan_state = "idle"
        self.assertTrue(scan.isVisible())

    def test_hidden_scan_in_past_scans_keeps_its_queue_state(self):
        model = LiveQueueModel()
        entry = model.add_pending(self.item)
        self.item.bind_queue_entry(model, entry.entry_id)
        self.assertTrue(model.begin_run())
        self.assertIs(model.claim_next(), entry)
        model.finish_current(entry.entry_id)
        self.item.set_queue_state(QueueItemState.COMPLETED)
        self.item._started_by_queue = True
        self.assertTrue(self.item.hide_window_after_queue_run())
        # Still copyable back into the queue, and showable.
        self.assertTrue(self.item.queue_cloneable())
        self.item._show_and_focus_scan_window()
        self.assertTrue(self.item.scan.isVisible())


class SlackQueueMessageTests(unittest.TestCase):
    def test_stop_on_failure_reason_reads_as_plain_words_in_slack(self):
        text = queue_text(
            reason=LiveQueueModel.STOP_ON_FAILURE_REASON,
            done=1,
            total=3,
            failed=["manual set gate_V = 12.0"],
            elapsed_seconds=5,
            pc_name="pc",
        )
        self.assertIn("Queue stopped (item failed)", text)
        self.assertIn("1 of 3 items done, 1 failed", text)
        self.assertIn("Failed: manual set gate_V = 12.0", text)


if __name__ == "__main__":
    unittest.main()
