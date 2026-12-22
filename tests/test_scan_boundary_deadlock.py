"""A scan boundary on a worker thread must not stop the GUI thread.

``Scan`` stops and restarts a scan's devices on a worker thread. A real
panel's ``stop_scan``/``start_scan`` hands one step to the GUI thread and
waits for it. So nothing the GUI thread does with the manager may wait for a
lock that is held while a device callback runs: the GUI thread would wait for
the worker and the worker for the GUI thread, and the application would stop
responding for good (seen with the Device Manager start, whose panel watch
uses the manager on the GUI thread once a second).

Every call that could wait is made on a helper thread and joined with a
bound, so a regression fails the test instead of hanging the run. No
instrument is opened.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.device_management.manager import (
    DeviceManager,
    DeviceMutationBusyError,
    DeviceState,
)
from core.device_management.models import ChannelFilters, DeviceConfig, DriverConfigSpec
from core.device_management.registry import DriverRegistration, DriverRegistry

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WAIT_S = 5.0


def make_config(device_id: str) -> DeviceConfig:
    return DeviceConfig(
        id=device_id,
        driver="fake_driver",
        enabled=True,
        connect_on_start=False,
        connection={},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )


class BlockingCallback:
    """A lifecycle callback that waits, as a panel waits for the GUI thread."""

    def __init__(self, result=True):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.result = result

    def __call__(self, _instance):
        self.entered.set()
        if not self.release.wait(WAIT_S * 4):
            raise RuntimeError("the test never released the callback")
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class LifecycleLockTestCase(unittest.TestCase):
    def run_bounded(self, call, what: str):
        """Run ``call`` on a helper thread; fail if it does not return."""
        outcome = {}

        def target():
            try:
                outcome["value"] = call()
            except BaseException as exc:  # reported on the test thread
                outcome["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(WAIT_S)
        self.assertFalse(thread.is_alive(), f"{what} waited for a device lifecycle callback")
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    def start_boundary(self, call, callback: BlockingCallback):
        """Run a bulk lifecycle call on a worker thread, as ``Scan`` does, and
        wait until its device callback is running."""
        reports = []
        worker = threading.Thread(target=lambda: reports.append(call()), daemon=True)
        worker.start()
        self.assertTrue(callback.entered.wait(WAIT_S), "the callback never ran")
        self.addCleanup(callback.release.set)
        return worker, reports

    def finish_boundary(self, worker, callback: BlockingCallback):
        callback.release.set()
        worker.join(WAIT_S)
        self.assertFalse(worker.is_alive(), "the bulk lifecycle call did not return")


class ManagerBulkLifecycleTests(LifecycleLockTestCase):
    def make_manager(self, **callbacks) -> DeviceManager:
        registration = DriverRegistration(
            config_spec=DriverConfigSpec(driver_id="fake_driver", connection_fields={}),
            factory=lambda: SimpleNamespace(connected=True),
            terminate=lambda _instance: None,
            disconnect=lambda _instance: None,
            is_connected=lambda instance: instance.connected,
            **callbacks,
        )
        manager = DeviceManager(DriverRegistry((registration,)), SimpleNamespace())
        manager.build_device(make_config("first"))
        manager.build_device(make_config("second"))
        return manager

    def test_the_manager_stays_usable_while_a_device_stops_for_a_scan(self):
        stop = BlockingCallback()
        manager = self.make_manager(stop_scan=stop)
        worker, reports = self.start_boundary(lambda: manager.stop_for_scan(("first",)), stop)

        # What the GUI thread does during a boundary: status checks, catalog
        # reads, reservations, router and device calls.
        self.run_bounded(manager.snapshot, "snapshot")
        self.run_bounded(lambda: manager.device_instance("first"), "device_instance")
        self.assertTrue(self.run_bounded(lambda: manager.device_connected("first"), "device_connected"))
        self.run_bounded(lambda: manager.reserve_activity("scan", "next").release(), "reserve_activity")

        def session_call():
            with manager.session_call() as snapshot:
                return snapshot

        self.run_bounded(session_call, "session_call")
        generation = manager.snapshot().generation
        self.assertEqual(
            self.run_bounded(lambda: manager.invoke("second", generation, lambda: 7), "invoke"),
            7,
        )

        self.finish_boundary(worker, stop)
        self.assertTrue(reports[0].succeeded, reports)

    def test_the_manager_stays_usable_while_a_device_restarts_after_a_scan(self):
        start = BlockingCallback()
        manager = self.make_manager(start_scan=start)
        worker, reports = self.start_boundary(lambda: manager.start_after_scan(("second",)), start)

        self.run_bounded(manager.snapshot, "snapshot")
        self.run_bounded(lambda: manager.device_instance("second"), "device_instance")
        self.run_bounded(lambda: manager.device_connected("second"), "device_connected")

        self.finish_boundary(worker, start)
        self.assertTrue(reports[0].succeeded, reports)

    def test_teardown_and_disconnect_are_refused_while_a_callback_runs(self):
        stop = BlockingCallback()
        manager = self.make_manager(stop_scan=stop)
        worker, _reports = self.start_boundary(lambda: manager.stop_for_scan(("first",)), stop)

        blockers = self.run_bounded(manager.operation_blockers, "operation_blockers")
        self.assertEqual(blockers, ("1 in-flight device lifecycle call(s)",))
        # The owner thread is this one; a refusal must come back at once.
        with self.assertRaises(DeviceMutationBusyError):
            manager.teardown_all()
        with self.assertRaises(DeviceMutationBusyError):
            manager.disconnect_device("second")
        with self.assertRaises(DeviceMutationBusyError):
            manager.terminate_device("second")

        self.finish_boundary(worker, stop)
        self.assertEqual(manager.operation_blockers(), ())
        self.assertTrue(manager.teardown_all().succeeded)

    def test_a_failed_callback_still_marks_the_device_and_clears_the_count(self):
        stop = BlockingCallback(result=RuntimeError("cannot stop"))
        manager = self.make_manager(stop_scan=stop)
        worker, reports = self.start_boundary(lambda: manager.stop_for_scan(("first",)), stop)
        self.finish_boundary(worker, stop)

        self.assertFalse(reports[0].succeeded)
        self.assertEqual(reports[0].failures[0].device_id, "first")
        records = {record.device_id: record for record in manager.snapshot().records}
        self.assertEqual(records["first"].state, DeviceState.ERROR)
        self.assertIn("cannot stop", records["first"].error)
        self.assertNotEqual(records["second"].state, DeviceState.ERROR)
        self.assertEqual(manager.operation_blockers(), ())


class AdapterStateProbeTests(LifecycleLockTestCase):
    def test_state_probes_do_not_wait_for_a_lifecycle_callback(self):
        stop = BlockingCallback()
        registration = DriverRegistration(
            config_spec=DriverConfigSpec(driver_id="fake_driver", connection_fields={}),
            factory=lambda: SimpleNamespace(connected=True, busy=True),
            terminate=lambda _instance: None,
            stop_scan=stop,
            is_busy=lambda instance: instance.busy,
            is_connected=lambda instance: instance.connected,
        )
        adapter = DriverRegistry((registration,)).create(make_config("device"), SimpleNamespace())
        worker, _reports = self.start_boundary(adapter.stop_scan, stop)

        self.assertTrue(self.run_bounded(adapter.connected, "the is_connected probe"))
        self.assertTrue(self.run_bounded(adapter.busy, "the is_busy probe"))

        self.finish_boundary(worker, stop)
        adapter.terminate()
        self.assertFalse(adapter.connected())
        self.assertFalse(adapter.busy())


class ScanBoundaryScenarioTests(unittest.TestCase):
    def test_scan_boundaries_beside_a_busy_gui_thread_do_not_freeze(self):
        """Real manager, Session host and Session in a Qt event loop, with
        panels that hand a step to the GUI thread. In a subprocess: a
        deadlock of the GUI thread cannot be interrupted from inside."""
        environment = dict(os.environ)
        environment["QT_QPA_PLATFORM"] = "offscreen"
        environment["PYTHONPATH"] = os.pathsep.join(
            path for path in (str(REPOSITORY_ROOT), environment.get("PYTHONPATH", "")) if path
        )
        try:
            result = subprocess.run(
                [sys.executable, "-B", str(REPOSITORY_ROOT / "tests" / "scan_boundary_scenario.py")],
                cwd=REPOSITORY_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self.fail(f"the scan boundary scenario did not finish: {exc.stderr or exc.stdout}")

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("scan boundary scenario ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
