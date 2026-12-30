"""The watchdog (zcore/watchdog.py, zui/watchdog_timer.py) and its hooks.

Every wait is bounded. The thresholds are shortened to fractions of a second;
the real ones are checked as constants. Scenarios that freeze a real
QApplication, crash the process or hold the interpreter run in a subprocess
(tests/watchdog_scenario.py). Nothing here imports device code.
"""

import faulthandler
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from zcore import watchdog
from zcore.watchdog import Watchdog

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO = REPO_ROOT / "tests" / "watchdog_scenario.py"
WAIT_S = 10.0
FAST = dict(
    window_freeze_s=0.3,
    snapshot_every_s=0.3,
    scan_stall_s=60.0,
    closing_s=0.3,
    poll_s=0.03,
    python_held_s=None,
)

# The log lines the tests wait for. They are named here because a report
# shows the source line of every waiting thread: a text written inside the
# waiting call would be found in the report of its own stack.
FROZEN = "WINDOW NOT RESPONDING ===="
SAME_PLACE = ", window thread at the same place ----"
MOVED = ", window thread moved ----"
RESPONDS = "window responds again after"
NOT_CLOSED = "ZMETER IS CLOSING AND HAS NOT FINISHED ===="
STILL_CLOSING = "still closing, "
STALLED = "SCAN NOT PROGRESSING: "
PROGRESSES = "progresses again after"
ENDED = '" ended '


class _WatchdogCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="zmeter_watchdog_")
        self.addCleanup(directory.cleanup)
        self.log_dir = Path(directory.name)
        self.log_path = self.log_dir / watchdog.LOG_NAME

    def start(self, **overrides):
        dog = Watchdog(self.log_path, **{**FAST, **overrides})
        dog.start()
        self.addCleanup(dog.stop)
        return dog

    def log(self):
        try:
            return self.log_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def wait_for(self, text, *, beat=None):
        """Wait until the log holds ``text``; ``beat`` is called meanwhile."""
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            if text in self.log():
                return
            if beat is not None:
                beat()
            time.sleep(0.02)
        self.fail(f"{text!r} did not appear in the log:\n{self.log()}")

    def block_until(self, text):
        """Stay at one line, as a frozen window thread does, until the log
        holds ``text`` (a helper thread watches the log)."""
        found = threading.Event()

        def watch():
            deadline = time.monotonic() + WAIT_S
            while time.monotonic() < deadline and not found.is_set():
                if text in self.log():
                    found.set()
                time.sleep(0.02)

        watcher = threading.Thread(target=watch, name="log-watcher", daemon=True)
        watcher.start()
        reached = found.wait(WAIT_S)
        found.set()
        watcher.join(WAIT_S)
        self.assertTrue(reached, f"{text!r} did not appear in the log:\n{self.log()}")

    def keep_beating(self, dog, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            dog.beat()
            time.sleep(0.02)


class RealThresholdTests(unittest.TestCase):
    def test_the_thresholds_the_user_chose(self):
        self.assertEqual(watchdog.WINDOW_FREEZE_S, 5.0)
        self.assertEqual(watchdog.SNAPSHOT_EVERY_S, 10.0)
        self.assertEqual(watchdog.SCAN_STALL_S, 30 * 60.0)
        self.assertLess(watchdog.POLL_S, watchdog.WINDOW_FREEZE_S / 4)


class WindowFreezeTests(_WatchdogCase):
    def stuck_here(self):
        # The "window thread" (this test thread) stops beating in this call.
        self.block_until(FROZEN)

    def test_a_frozen_window_is_reported_with_every_thread_and_its_release(self):
        release = threading.Event()

        def parked_here():
            release.wait(WAIT_S)

        parked = threading.Thread(target=parked_here, name="parked", daemon=True)
        parked.start()
        self.addCleanup(parked.join, WAIT_S)
        self.addCleanup(release.set)

        dog = self.start()
        dog.watch_window()
        dog.scan_progress("scan-1", label="gate sweep", state="running")
        self.keep_beating(dog, 0.2)
        self.assertNotIn(FROZEN, self.log())

        self.stuck_here()
        log = self.log()
        self.assertIn("The window thread has not handled events for", log)
        self.assertIn('Scan "gate sweep": running, last progress', log)
        self.assertIn("in stuck_here", log)
        self.assertIn('thread "parked"', log)
        self.assertIn("in parked_here", log)
        self.assertLess(log.index("--- window thread"), log.index('thread "parked"'))
        self.assertNotIn("zmeter-watchdog", log)

        self.wait_for(RESPONDS, beat=dog.beat)

    def test_no_report_while_the_window_keeps_beating(self):
        dog = self.start()
        dog.watch_window()
        self.keep_beating(dog, 1.0)
        self.assertNotIn(FROZEN, self.log())

    def test_nothing_is_watched_before_the_window_is_attached(self):
        self.start()
        time.sleep(0.6)
        self.assertNotIn(FROZEN, self.log())

    def test_snapshots_are_one_line_at_the_same_place_and_full_after_a_move(self):
        dog = self.start()
        dog.watch_window()

        def first_place():
            self.block_until(SAME_PLACE)

        def second_place():
            self.block_until(MOVED)

        first_place()
        log = self.log()
        self.assertEqual(log.count("--- window thread"), 1)
        second_place()
        log = self.log()
        self.assertEqual(log.count("--- window thread"), 2)
        self.assertIn("in second_place", log.split(MOVED)[1])
        self.wait_for(RESPONDS, beat=dog.beat)

    def test_threads_at_the_same_place_are_listed_once(self):
        release = threading.Event()
        threads = [
            threading.Thread(target=release.wait, args=(WAIT_S,), name=f"idle-{n}", daemon=True)
            for n in range(3)
        ]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join, WAIT_S)
        self.addCleanup(release.set)
        dog = self.start()
        dog.watch_window()
        self.wait_for(FROZEN)
        log = self.log()
        self.assertIn("3 threads at the same place", log)
        for n in range(3):
            self.assertIn(f'"idle-{n}"', log)

    def test_a_slow_shutdown_is_reported_and_not_as_a_frozen_window(self):
        dog = self.start()
        dog.watch_window()
        self.keep_beating(dog, 0.1)
        dog.window_closing()
        # A heartbeat during the shutdown does not postpone the report.
        self.wait_for(NOT_CLOSED, beat=dog.beat)
        self.wait_for(STILL_CLOSING, beat=dog.beat)
        self.assertNotIn(FROZEN, self.log())
        self.assertNotIn(RESPONDS, self.log())

    def test_a_normal_shutdown_writes_only_the_closed_line(self):
        dog = self.start(closing_s=30.0)
        dog.watch_window()
        dog.window_closing()
        time.sleep(0.5)
        dog.stop()
        log = self.log()
        self.assertNotIn(FROZEN, log)
        self.assertNotIn(NOT_CLOSED, log)
        self.assertIn("ZMeter closed", log)


class ScanStallTests(_WatchdogCase):
    def start(self, **overrides):
        return super().start(**{"scan_stall_s": 0.3, **overrides})

    def test_a_scan_without_progress_is_reported_once_and_left_alone(self):
        dog = self.start()
        dog.scan_progress("scan-1", label="gate sweep", state="running")
        self.wait_for(STALLED + '"gate sweep"')
        time.sleep(0.5)
        log = self.log()
        self.assertEqual(log.count(STALLED), 1)
        self.assertIn("State running; no finished point or state change for", log)
        self.assertIn("Nothing was stopped or changed.", log)
        self.assertIn("in test_a_scan_without_progress_is_reported_once", log)

        dog.scan_progress("scan-1")
        self.wait_for(PROGRESSES)

    def test_progress_and_a_paused_scan_keep_it_quiet(self):
        dog = self.start()
        dog.scan_progress("scan-1", label="gate sweep", state="running")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            dog.scan_progress("scan-1")
            time.sleep(0.05)
        self.assertNotIn(STALLED, self.log())

    def test_an_ended_scan_is_no_longer_followed(self):
        dog = self.start()
        dog.scan_progress("scan-1", label="gate sweep", state="finalizing")
        dog.scan_ended("scan-1")
        time.sleep(0.6)
        self.assertNotIn(STALLED, self.log())

    def test_a_stalled_scan_that_ends_gets_its_closing_line(self):
        dog = self.start()
        dog.scan_progress("scan-1", label="gate sweep", state="preparing")
        self.wait_for(STALLED)
        dog.scan_ended("scan-1")
        self.wait_for(ENDED)


class ErrorTests(_WatchdogCase):
    def test_an_unhandled_thread_error_is_logged_and_still_reported_as_before(self):
        seen = []
        with mock.patch.object(threading, "excepthook", seen.append):
            dog = self.start()

            def reader():
                raise KeyError("boom in thread")

            thread = threading.Thread(target=reader, name="reader")
            thread.start()
            thread.join(WAIT_S)
            dog.stop()
            self.assertEqual(threading.excepthook, seen.append)
        self.assertEqual(len(seen), 1)
        log = self.log()
        self.assertIn('UNHANDLED ERROR in thread "reader"', log)
        self.assertIn("KeyError: 'boom in thread'", log)
        self.assertIn("in reader", log)

    def test_a_reported_error_is_written_with_its_text(self):
        dog = self.start()
        dog.log_error("UNHANDLED ERROR, ZMeter stopped", "Traceback\nValueError: x\n")
        log = self.log()
        self.assertIn("UNHANDLED ERROR, ZMeter stopped", log)
        self.assertIn("ValueError: x", log)


class LifecycleTests(_WatchdogCase):
    def test_start_and_stop_lines_and_everything_is_put_back(self):
        fault_before = faulthandler.is_enabled()
        hook_before = threading.excepthook
        dog = Watchdog(self.log_dir / "sub" / watchdog.LOG_NAME, details="branch x", **FAST)
        dog.start()
        self.assertTrue(faulthandler.is_enabled())
        dog.stop()
        dog.stop()
        self.assertEqual(faulthandler.is_enabled(), fault_before)
        self.assertEqual(threading.excepthook, hook_before)
        log = (self.log_dir / "sub" / watchdog.LOG_NAME).read_text(encoding="utf-8")
        self.assertIn("ZMeter started (process", log)
        self.assertIn("branch x", log)
        self.assertIn("ZMeter closed", log)

    def test_a_second_session_is_added_to_the_same_log(self):
        for _ in range(2):
            dog = Watchdog(self.log_path, **FAST)
            dog.start()
            dog.stop()
        self.assertEqual(self.log().count("ZMeter started"), 2)

    def test_a_large_log_is_kept_as_the_old_log(self):
        self.log_path.write_bytes(b"x" * (watchdog.MAX_LOG_BYTES + 1))
        dog = Watchdog(self.log_path, **FAST)
        dog.start()
        dog.stop()
        self.assertLess(self.log_path.stat().st_size, 10_000)
        self.assertEqual(
            (self.log_dir / watchdog.OLD_LOG_NAME).stat().st_size,
            watchdog.MAX_LOG_BYTES + 1,
        )

    def test_the_process_wide_functions_do_nothing_without_a_watchdog(self):
        self.assertIsNone(watchdog.active())
        watchdog.scan_progress("scan-1", label="x", state="running")
        watchdog.scan_ended("scan-1")
        watchdog.log_error("title", "text")
        watchdog.stop()

    def test_the_process_wide_watchdog_starts_once_and_stops(self):
        self.addCleanup(watchdog.stop)
        fast = {**FAST, "scan_stall_s": 0.3}
        dog = watchdog.start(self.log_dir, **fast)
        self.assertIs(watchdog.active(), dog)
        self.assertIs(watchdog.start(self.log_dir / "other", **fast), dog)
        watchdog.scan_progress("scan-1", label="gate sweep", state="running")
        self.wait_for(STALLED + '"gate sweep"')
        watchdog.stop()
        self.assertIsNone(watchdog.active())

    def test_a_log_that_cannot_be_opened_does_not_stop_the_program(self):
        blocker = self.log_dir / "not_a_folder"
        blocker.write_text("x")
        with mock.patch.object(sys, "stderr") as stderr:
            self.assertIsNone(watchdog.start(blocker, **FAST))
        self.assertIsNone(watchdog.active())
        self.assertIn("watchdog not started", stderr.write.call_args_list[0].args[0])


class ScenarioTests(_WatchdogCase):
    def run_scenario(self, mode):
        completed = subprocess.run(
            [sys.executable, "-B", str(SCENARIO), mode, str(self.log_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
        )
        return completed, self.log()

    def test_a_blocked_slot_freezes_the_real_window_thread(self):
        completed, log = self.run_scenario("freeze")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(FROZEN, log)
        self.assertIn("in blocking_slot", log)
        self.assertIn("window responds again after", log)
        self.assertEqual(log.count(FROZEN), 1)
        self.assertIn("ZMeter closed", log)
        # Qt's own messages still reach the console.
        self.assertIn("a plain Qt warning", completed.stderr)

    def test_an_unhandled_slot_error_is_logged_and_still_ends_the_program(self):
        completed, log = self.run_scenario("slot_error")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("UNHANDLED ERROR, ZMeter is closing (Qt fatal message)", log)
        self.assertIn("ValueError: boom in slot", log)
        self.assertIn("in failing_slot", log)
        self.assertIn("ValueError: boom in slot", completed.stderr)
        self.assertNotIn("ZMeter closed", log)

    def test_a_crash_leaves_the_python_stacks_in_the_log(self):
        completed, log = self.run_scenario("crash")
        self.assertNotEqual(completed.returncode, 0)
        self.assertRegex(log, r"Segmentation fault|access violation")
        self.assertIn("watchdog_scenario.py", log)
        self.assertNotIn("ZMeter closed", log)

    def test_a_call_that_holds_python_is_reported_from_outside_python(self):
        completed, log = self.run_scenario("held")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Timeout (", log)
        self.assertIn("in held_call", log)
        self.assertIn("the whole program was held for", log)


def _scan_logic():
    """A ScanLogic over the scan regression test's fake devices. The scan
    engine takes a channel service from phase 2 PR 12 on and the main window
    before it; this pull request may be merged before or after that one."""
    from core.scan_logic import ScanLogic
    from tests.test_scan_regression import _ScalarMainWindow

    main_window = _ScalarMainWindow()
    channels = getattr(main_window, "channel_service", None)
    if channels is not None:
        return ScanLogic(channels=channels)
    return ScanLogic(main_window=main_window)


class ScanHookTests(unittest.TestCase):
    def setUp(self):
        self.dog = mock.Mock()
        patcher = mock.patch.object(watchdog, "_active", self.dog)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scan_state_changes_are_reported_until_the_scan_is_idle(self):
        from core.scan import Scan

        logic = object()
        scan = SimpleNamespace(
            logic=logic,
            info={"name": "gate sweep"},
            _follow_panel_changes=mock.Mock(),
            _show_waiting_catalog=mock.Mock(),
        )
        for state in ("preparing", "running", "finalizing"):
            Scan._set_scan_state(scan, state)
        Scan._set_scan_state(scan, "idle")
        self.assertEqual(
            self.dog.scan_progress.call_args_list,
            [
                mock.call(id(logic), "gate sweep", "preparing"),
                mock.call(id(logic), "gate sweep", "running"),
                mock.call(id(logic), "gate sweep", "finalizing"),
            ],
        )
        self.dog.scan_ended.assert_called_once_with(id(logic))
        scan._show_waiting_catalog.assert_called_once_with()

    def test_every_finished_point_is_reported_under_the_same_key(self):
        from PyQt6 import QtWidgets

        from tests.test_scan_regression import _scalar_scan_config

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertIsNotNone(app)
        logic = _scan_logic()
        logic.initialize_scan_data(_scalar_scan_config())
        logic.looping(logic.max_level)
        self.assertEqual(logic.completed_points, 6)
        self.assertEqual(
            self.dog.scan_progress.call_args_list,
            [mock.call(id(logic), None, None)] * 6,
        )

    def test_a_paused_scan_keeps_reporting(self):
        from PyQt6 import QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertIsNotNone(app)
        logic = _scan_logic()
        logic.received_pause = True
        timer = threading.Timer(0.5, logic.request_resume)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertFalse(logic._pause_gate())
        self.assertGreaterEqual(self.dog.scan_progress.call_count, 2)
        self.dog.scan_progress.assert_called_with(id(logic), None, None)


class StartScriptTests(_WatchdogCase):
    def test_run_starts_the_watchdog_in_the_data_folder_and_logs_a_fatal_error(self):
        import start_zmeter

        self.assertEqual(
            start_zmeter.WATCHDOG_LOG_DIR,
            start_zmeter.REPOSITORY_ROOT / "data" / "watchdog",
        )
        self.addCleanup(watchdog.stop)
        seen = []

        def failing_main(argv):
            seen.append(watchdog.active())
            raise RuntimeError("start failed")

        with (
            mock.patch.object(start_zmeter, "WATCHDOG_LOG_DIR", self.log_dir),
            mock.patch.object(start_zmeter, "main", failing_main),
        ):
            with self.assertRaises(RuntimeError):
                start_zmeter.run([])
        self.assertIsNotNone(seen[0])
        self.assertEqual(seen[0].window_freeze_s, 5.0)
        watchdog.stop()
        log = self.log()
        self.assertIn("ZMeter started", log)
        self.assertIn("UNHANDLED ERROR, ZMeter stopped", log)
        self.assertIn("RuntimeError: start failed", log)

    def test_the_shutdown_tells_the_watchdog_that_the_window_is_closing(self):
        import start_zmeter

        dog = mock.Mock()
        with mock.patch.object(watchdog, "_active", dog):
            start_zmeter._shut_down_session(None, None, None, False)
        dog.window_closing.assert_called_once_with()

    def test_main_alone_attaches_nothing(self):
        from zui import watchdog_timer

        self.assertIsNone(watchdog.active())
        self.assertIsNone(watchdog_timer.attach(object()))


if __name__ == "__main__":
    unittest.main()
