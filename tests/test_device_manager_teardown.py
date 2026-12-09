"""DeviceManager teardown, shutdown reservation and call gating.

The device list is fixed once a profile loads (ADR 005): runtime add,
disconnect and remove are gone, so the final teardown is the manager's only
operation. These tests keep its barrier, ordering and failure handling.
"""

from __future__ import annotations

import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from core.device_management.manager import (
    DeviceHookCallbackError,
    DeviceManager,
    DeviceMutationBusyError,
    DeviceMutationHooksError,
    DeviceState,
    DeviceUnavailableError,
)
from core.device_management.models import (
    ChannelFilters,
    DeviceConfig,
    DriverConfigSpec,
    ProfileConfig,
    ProfilePaths,
)
from core.device_management.registry import DriverRegistration, DriverRegistry


def make_config(
    device_id: str,
    *,
    connect_on_start: bool = False,
) -> DeviceConfig:
    return DeviceConfig(
        id=device_id,
        driver="teardown_fake",
        enabled=True,
        connect_on_start=connect_on_start,
        connection={},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )


def make_profile(*configs: DeviceConfig) -> ProfileConfig:
    root = Path(__file__).resolve().parents[1]
    return ProfileConfig(
        schema_version=1,
        profile="teardown-test",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=tuple(configs),
        source_path=root / "teardown-test-profile.json",
        repository_root=root,
    )


class FakeWidget(QtWidgets.QWidget):
    def __init__(self, label: str, events: list[tuple]) -> None:
        super().__init__()
        self.label = label
        self.events = events
        self.connected = False
        self.busy = False
        self.busy_error: Exception | None = None
        self.fail_force: Exception | None = None
        self.fail_stop: Exception | None = None
        self.fail_terminate: Exception | None = None
        self.fail_delete_count = 0
        self.delete_calls = 0
        self.events.append(("construct", label, threading.get_ident()))

    def deleteLater(self) -> None:  # noqa: N802 - Qt spelling
        self.delete_calls += 1
        self.events.append(("delete", self.label, threading.get_ident()))
        if self.fail_delete_count:
            self.fail_delete_count -= 1
            raise RuntimeError("injected deleteLater failure")
        # Deliberately do not destroy the C++ wrapper; tests inspect affinity.


class FakeDriver:
    def __init__(self, labels: list[str]) -> None:
        self.labels = iter(labels)
        self.events: list[tuple] = []
        self.instances: dict[str, FakeWidget] = {}
        self.connect_entered: threading.Event | None = None
        self.connect_release: threading.Event | None = None
        self.terminate_entered: threading.Event | None = None
        self.terminate_release: threading.Event | None = None

    def factory(self) -> FakeWidget:
        label = next(self.labels)
        widget = FakeWidget(label, self.events)
        self.instances[label] = widget
        return widget

    def record(self, action: str, widget: FakeWidget) -> None:
        self.events.append((action, widget.label, threading.get_ident()))

    def connect(
        self,
        widget: FakeWidget,
        _connection: dict,
        _timeout_ms: int,
    ) -> bool:
        self.record("connect", widget)
        if self.connect_entered is not None:
            self.connect_entered.set()
        if self.connect_release is not None:
            if not self.connect_release.wait(2):
                raise TimeoutError("test did not release connection callback")
        widget.connected = True
        return True

    def disconnect(self, widget: FakeWidget) -> None:
        self.record("disconnect", widget)
        widget.connected = False

    def force_stop(self, widget: FakeWidget) -> None:
        self.record("force", widget)
        if widget.fail_force is not None:
            raise widget.fail_force

    def stop_scan(self, widget: FakeWidget) -> None:
        self.record("stop", widget)
        if widget.fail_stop is not None:
            raise widget.fail_stop

    def terminate(self, widget: FakeWidget) -> None:
        self.record("terminate", widget)
        if self.terminate_entered is not None:
            self.terminate_entered.set()
        if self.terminate_release is not None:
            if not self.terminate_release.wait(2):
                raise TimeoutError("test did not release termination callback")
        if widget.fail_terminate is not None:
            raise widget.fail_terminate

    def close(self, widget: FakeWidget) -> None:
        self.record("close", widget)

    @staticmethod
    def is_connected(widget: FakeWidget) -> bool:
        return widget.connected

    @staticmethod
    def is_busy(widget: FakeWidget) -> bool:
        if widget.busy_error is not None:
            raise widget.busy_error
        return widget.busy

    def registration(self) -> DriverRegistration:
        return DriverRegistration(
            config_spec=DriverConfigSpec(
                driver_id="teardown_fake",
                connection_fields={},
            ),
            factory=self.factory,
            connect=self.connect,
            startup_connect=self.connect,
            disconnect=self.disconnect,
            stop_scan=self.stop_scan,
            force_stop=self.force_stop,
            terminate=self.terminate,
            close_widget=self.close,
            is_busy=self.is_busy,
            is_connected=self.is_connected,
        )


class ShutdownHooks:
    def __init__(self, manager: DeviceManager) -> None:
        self.manager = manager
        self.active_operation = None
        self.events: list[tuple] = []
        self.blockers: tuple[str, ...] = ()
        self.unseal_error: Exception | None = None

    def install(self) -> None:
        self.manager.set_shutdown_hooks(self.get_blockers, self.seal, self.unseal)

    def get_blockers(self):
        return self.blockers

    def seal(self, operation) -> None:
        if self.active_operation is not None:
            raise RuntimeError("test UI is already sealed")
        self.active_operation = operation
        self.events.append(("seal", operation.operation))

    def unseal(self, result) -> None:
        self.events.append(("unseal", result.operation))
        self.active_operation = None
        if self.unseal_error is not None:
            raise self.unseal_error


class DeviceManagerTeardownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_manager(
        self,
        labels: list[str],
        *configs: DeviceConfig,
        install_hooks: bool = True,
    ) -> tuple[DeviceManager, FakeDriver, ShutdownHooks]:
        driver = FakeDriver(labels)
        manager = DeviceManager(
            DriverRegistry((driver.registration(),)),
            SimpleNamespace(),
        )
        manager.load_profile(make_profile(*configs))
        if any(config.connect_on_start for config in configs):
            manager.request_startup_connections()
        hooks = ShutdownHooks(manager)
        if install_hooks:
            hooks.install()
        return manager, driver, hooks

    def wait_operation(self, operation, timeout_ms: int = 3000):
        if not operation.done:
            loop = QtCore.QEventLoop()
            operation.sig_finished.connect(lambda _result: loop.quit())
            timer = QtCore.QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(timeout_ms)
            loop.exec()
            timer.stop()
        self.assertTrue(operation.done, "device operation did not complete")
        return operation.result

    def test_runtime_add_and_remove_are_gone(self):
        for name in (
            "add_device",
            "remove_device",
            "reconcile_catalog",
            "set_runtime_hooks",
            "validate_active_proposal",
            "quarantined_device_ids",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(DeviceManager, name))
        self.assertFalse(hasattr(DeviceManager, "sig_catalog_changed"))

    def test_teardown_requires_the_shutdown_hooks(self):
        manager, driver, _hooks = self.make_manager(
            ["only"], make_config("only"), install_hooks=False
        )
        with self.assertRaises(DeviceMutationHooksError):
            manager.teardown_all_async()
        self.assertFalse(manager.operation_in_progress)
        self.assertEqual(manager.teardown_report, None)
        self.assertTrue(manager.teardown_all().succeeded)
        self.assertEqual(driver.instances["only"].delete_calls, 1)

    def test_every_record_shares_the_catalog_generation(self):
        manager, _driver, _hooks = self.make_manager(
            ["first", "second"], make_config("first"), make_config("second")
        )
        snapshot = manager.snapshot()
        self.assertEqual(snapshot.generation, 1)
        self.assertEqual(
            [view.generation for view in snapshot.records], [1, 1]
        )
        guarded = manager.bind_call("first", snapshot.generation, lambda: "ok")
        self.assertEqual(guarded(), "ok")

    def test_slow_async_teardown_keeps_event_loop_live(self):
        manager, driver, _hooks = self.make_manager(
            ["slow-teardown"],
            make_config("slow-teardown", connect_on_start=True),
        )
        driver.terminate_entered = threading.Event()
        driver.terminate_release = threading.Event()
        ticks: list[int] = []
        heartbeat = QtCore.QTimer()
        heartbeat.setInterval(1)
        heartbeat.timeout.connect(lambda: ticks.append(len(ticks)))
        heartbeat.start()
        QtCore.QTimer.singleShot(30, driver.terminate_release.set)
        guard = manager.begin_shutdown()

        operation = manager.teardown_all_async(guard)
        result = self.wait_operation(operation)
        heartbeat.stop()

        self.assertTrue(driver.terminate_entered.is_set())
        self.assertTrue(result.succeeded)
        self.assertGreater(len(ticks), 0)
        self.assertEqual(manager._worker_threads, {})

    def test_leases_activity_busy_probe_and_shutdown_reservation_are_serialized(self):
        manager, driver, _hooks = self.make_manager(
            ["only"],
            make_config("only"),
        )
        view = manager.snapshot().records[0]
        callback_entered = threading.Event()
        callback_release = threading.Event()
        call_errors: list[Exception] = []

        guarded = manager.bind_call(
            "only",
            view.generation,
            lambda: (callback_entered.set(), callback_release.wait(2)),
        )
        caller = threading.Thread(
            target=lambda: self._capture_call(guarded, call_errors),
        )
        caller.start()
        self.assertTrue(callback_entered.wait(1))
        with self.assertRaises(DeviceMutationBusyError):
            manager.begin_shutdown()
        callback_release.set()
        caller.join(1)
        self.assertFalse(caller.is_alive())
        self.assertEqual(call_errors, [])

        scan = manager.reserve_activity("scan", "active scan")
        queue = manager.reserve_activity("queue", "queued scan")
        with manager.session_call():
            with self.assertRaises(DeviceMutationBusyError):
                manager.begin_shutdown()
        guard = manager.begin_shutdown()
        with self.assertRaises(DeviceUnavailableError):
            guarded()
        with self.assertRaises(DeviceUnavailableError):
            manager.reserve_activity("scan")
        guard.release()
        scan.release()
        queue.release()

        widget = driver.instances["only"]
        widget.busy = True
        with self.assertRaises(DeviceMutationBusyError):
            manager.begin_shutdown()
        refused_teardown = self.wait_operation(manager.teardown_all_async())
        self.assertFalse(refused_teardown.succeeded)
        self.assertFalse(refused_teardown.committed)
        self.assertFalse(manager.operation_in_progress)
        self.assertFalse(any(event[0] == "terminate" for event in driver.events))
        widget.busy = False
        self.assertTrue(self.wait_operation(manager.teardown_all_async()).succeeded)

    def test_thread_cleanup_failure_is_reported_without_wedging_the_gate(self):
        manager, _driver, hooks = self.make_manager(["only"], make_config("only"))
        with mock.patch.object(
            QtCore.QThread,
            "deleteLater",
            side_effect=RuntimeError("injected thread delete failure"),
        ):
            result = self.wait_operation(manager.teardown_all_async())
        self.assertFalse(result.succeeded)
        self.assertTrue(result.committed)
        self.assertTrue(
            any(f.action == "worker thread cleanup" for f in result.failures)
        )
        self.assertFalse(manager.operation_in_progress)
        self.assertIsNone(hooks.active_operation)
        self.assertEqual(hooks.events, [("seal", "teardown_all"), ("unseal", "teardown_all")])

    def test_unseal_failure_is_reported_on_the_teardown_result(self):
        manager, _driver, hooks = self.make_manager(["only"], make_config("only"))
        hooks.unseal_error = RuntimeError("injected UI restore failure")

        result = self.wait_operation(manager.teardown_all_async())

        self.assertFalse(result.succeeded)
        self.assertTrue(result.committed)
        self.assertIsInstance(result.error, DeviceHookCallbackError)
        self.assertFalse(manager.operation_in_progress)
        self.assertIsNotNone(manager.teardown_report)

    def test_async_teardown_preserves_global_order_and_owner_close_affinity(self):
        manager, driver, _hooks = self.make_manager(
            ["first", "second"],
            make_config("first", connect_on_start=True),
            make_config("second", connect_on_start=True),
        )
        driver.events.clear()
        owner = threading.get_ident()

        result = self.wait_operation(manager.teardown_all_async())

        self.assertTrue(result.succeeded)
        self.assertEqual(
            [(action, label) for action, label, _thread in driver.events],
            [
                ("force", "first"),
                ("force", "second"),
                ("stop", "first"),
                ("stop", "second"),
                ("terminate", "first"),
                ("close", "first"),
                ("delete", "first"),
                ("terminate", "second"),
                ("close", "second"),
                ("delete", "second"),
            ],
        )
        close_threads = [
            thread
            for action, _label, thread in driver.events
            if action in {"close", "delete"}
        ]
        worker_threads = [
            thread
            for action, _label, thread in driver.events
            if action in {"force", "stop", "terminate"}
        ]
        self.assertTrue(all(thread == owner for thread in close_threads))
        self.assertTrue(all(thread != owner for thread in worker_threads))

    def test_async_teardown_dispatch_failures_report_and_never_close_unterminated(self):
        original_start = QtCore.QThread.start

        preamble_manager, preamble_driver, _hooks = self.make_manager(
            ["preamble-target"],
            make_config("preamble-target"),
        )
        preamble_calls = 0

        def fail_preamble_once(thread):
            nonlocal preamble_calls
            preamble_calls += 1
            if preamble_calls == 1:
                raise RuntimeError("injected teardown preamble dispatch failure")
            return original_start(thread)

        shutdown_guard = preamble_manager.begin_shutdown()
        with mock.patch.object(
            QtCore.QThread,
            "start",
            new=fail_preamble_once,
        ):
            preamble_result = self.wait_operation(
                preamble_manager.teardown_all_async(shutdown_guard)
            )
        self.assertFalse(preamble_result.succeeded)
        self.assertTrue(
            any(
                f.device_id == "manager" and f.action == "worker execution"
                for f in preamble_result.failures
            )
        )
        self.assertFalse(
            any(
                action in {"force", "stop", "terminate", "close", "delete"}
                for action, _label, _thread in preamble_driver.events
            )
        )
        self.assertFalse(preamble_result.committed)
        self.assertIsNone(preamble_manager.teardown_report)
        self.assertTrue(preamble_manager.loaded)
        self.assertFalse(preamble_manager.operation_in_progress)
        self.assertFalse(shutdown_guard.released)
        with self.assertRaises(DeviceUnavailableError):
            with preamble_manager.session_call():
                pass
        with self.assertRaises(DeviceUnavailableError):
            preamble_manager.reserve_activity("scan")
        self.assertEqual(
            preamble_manager.snapshot().records[0].state,
            DeviceState.DISCONNECTED,
        )
        retry_result = self.wait_operation(
            preamble_manager.teardown_all_async(shutdown_guard)
        )
        self.assertTrue(retry_result.succeeded)
        self.assertEqual(preamble_driver.instances["preamble-target"].delete_calls, 1)

        terminate_manager, terminate_driver, _hooks = self.make_manager(
            ["terminate-target"],
            make_config("terminate-target"),
        )
        terminate_calls = 0

        def fail_termination_dispatch(thread):
            nonlocal terminate_calls
            terminate_calls += 1
            if terminate_calls == 2:
                raise RuntimeError("injected termination dispatch failure")
            return original_start(thread)

        with mock.patch.object(
            QtCore.QThread,
            "start",
            new=fail_termination_dispatch,
        ):
            terminate_result = self.wait_operation(
                terminate_manager.teardown_all_async()
            )
        self.assertFalse(terminate_result.succeeded)
        self.assertTrue(
            any(
                f.device_id == "terminate-target"
                and f.action == "worker execution"
                for f in terminate_result.failures
            )
        )
        self.assertFalse(
            any(
                action in {"terminate", "close", "delete"}
                for action, _label, _thread in terminate_driver.events
            )
        )
        self.assertEqual(terminate_driver.instances["terminate-target"].delete_calls, 0)

    @staticmethod
    def _capture_call(callback, errors: list[Exception]) -> None:
        try:
            callback()
        except Exception as exc:  # pragma: no cover - assertion reports payload
            errors.append(exc)


if __name__ == "__main__":
    unittest.main()
