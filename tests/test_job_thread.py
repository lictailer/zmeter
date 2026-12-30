"""JobThread: the function runs off the GUI thread, its result stays with the
thread object, and no program file goes back to a worker object that is
deleted in its own thread (that pattern can stop the whole program)."""

from __future__ import annotations

import os
import threading
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtTest, QtWidgets

from core.shared_runtime.job_thread import JobThread

ROOT = Path(__file__).resolve().parents[1]


class JobThreadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _run(self, operation):
        thread = JobThread(operation)
        spy = QtTest.QSignalSpy(thread.finished)
        thread.start()
        self.assertTrue(len(spy) or spy.wait(5000))
        thread.wait()
        return thread

    def test_the_value_of_the_function_is_kept(self):
        thread = self._run(threading.get_ident)
        self.assertTrue(thread.done)
        self.assertIsNone(thread.error)
        self.assertNotEqual(thread.value, threading.get_ident())

    def test_an_error_is_kept_with_its_traceback(self):
        def fail():
            raise ValueError("no answer")

        thread = self._run(fail)
        self.assertTrue(thread.done)
        self.assertIsInstance(thread.error, ValueError)
        self.assertIn("no answer", thread.traceback_text)

    def test_no_worker_object_is_moved_to_a_thread(self):
        found = []
        for folder in ("core", "zcore", "zui", "devices"):
            for path in (ROOT / folder).rglob("*.py"):
                text = path.read_text(encoding="utf-8", errors="replace")
                if ".moveToThread(" in text:
                    found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [], "use core/shared_runtime/job_thread.py")


if __name__ == "__main__":
    unittest.main()
