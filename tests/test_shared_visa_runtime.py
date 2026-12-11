from __future__ import annotations

import unittest

from core.shared_runtime.visa import (
    VisaAddressInUseError,
    VisaRuntime,
    VisaRuntimeError,
)


class FakeResource:
    def __init__(self, address: str) -> None:
        self.address = address
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class FakeManager:
    def __init__(self) -> None:
        self.open_calls = []
        self.resources = []
        self.close_calls = 0
        self.open_error = None
        self.list_calls = []

    def open_resource(self, address, **kwargs):
        self.open_calls.append((address, kwargs))
        if self.open_error is not None:
            raise self.open_error
        resource = FakeResource(address)
        self.resources.append(resource)
        return resource

    def list_resources(self, query="?*::INSTR"):
        self.list_calls.append(query)
        return ("GPIB0::1::INSTR", "USB0::2::INSTR")

    def close(self) -> None:
        self.close_calls += 1


class VisaRuntimeTests(unittest.TestCase):
    def test_manager_is_lazy_and_created_once(self):
        manager = FakeManager()
        calls = []
        runtime = VisaRuntime(manager_factory=lambda: calls.append(1) or manager)
        self.assertFalse(runtime.diagnostics["manager_created"])
        first = runtime.open_resource("one", "GPIB0::1::INSTR")
        second = runtime.open_resource("two", "GPIB0::2::INSTR")
        self.assertEqual(calls, [1])
        self.assertIsNot(first.resource, second.resource)
        first.close()
        self.assertEqual(first.resource.close_calls, 1)
        self.assertEqual(second.resource.close_calls, 0)
        self.assertEqual(manager.close_calls, 0)

    def test_duplicate_normalized_address_is_rejected(self):
        runtime = VisaRuntime(manager_factory=FakeManager)
        lease = runtime.open_resource("owner-a", " gpib0::1::instr ")
        with self.assertRaisesRegex(VisaAddressInUseError, "owner-a"):
            runtime.open_resource("owner-b", "GPIB0::1::INSTR")
        lease.close()
        replacement = runtime.open_resource("owner-b", "GPIB0::1::INSTR")
        replacement.close()

    def test_failed_open_releases_reservation(self):
        manager = FakeManager()
        manager.open_error = RuntimeError("open failed")
        runtime = VisaRuntime(manager_factory=lambda: manager)
        with self.assertRaisesRegex(RuntimeError, "open failed"):
            runtime.open_resource("one", "GPIB0::1::INSTR")
        self.assertEqual(runtime.diagnostics["owners"], {})
        manager.open_error = None
        runtime.open_resource("two", "GPIB0::1::INSTR").close()

    def test_discovery_is_explicit_and_uses_shared_manager(self):
        manager = FakeManager()
        runtime = VisaRuntime(manager_factory=lambda: manager)
        self.assertEqual(manager.list_calls, [])
        self.assertEqual(runtime.list_resources(), ("GPIB0::1::INSTR", "USB0::2::INSTR"))
        self.assertEqual(manager.list_calls, ["?*::INSTR"])

    def test_a_slow_listing_does_not_block_open_or_shutdown(self):
        import threading

        manager = FakeManager()
        listing = threading.Event()
        release = threading.Event()

        def slow_list(query="?*::INSTR"):
            listing.set()
            release.wait(5)
            return ("GPIB0::1::INSTR",)

        manager.list_resources = slow_list
        runtime = VisaRuntime(manager_factory=lambda: manager)
        worker = threading.Thread(target=runtime.list_resources)
        worker.start()
        try:
            self.assertTrue(listing.wait(5))
            opened = []
            opener = threading.Thread(target=lambda: opened.append(runtime.open_resource("dev", "GPIB0::2::INSTR")))
            opener.start()
            opener.join(2)
            self.assertFalse(opener.is_alive(), "open_resource waited for the listing")
            self.assertEqual(len(opened), 1)
        finally:
            release.set()
            worker.join(5)
        runtime.shutdown()

    def test_shutdown_during_a_listing_closes_the_manager_after_it(self):
        import threading

        manager = FakeManager()
        listing = threading.Event()
        release = threading.Event()
        closed_while_listing = []

        def slow_list(query="?*::INSTR"):
            listing.set()
            release.wait(5)
            closed_while_listing.append(manager.close_calls)
            return ("GPIB0::1::INSTR",)

        manager.list_resources = slow_list
        runtime = VisaRuntime(manager_factory=lambda: manager)
        results = []
        worker = threading.Thread(target=lambda: results.append(runtime.list_resources()))
        worker.start()
        try:
            self.assertTrue(listing.wait(5))
            done = threading.Event()
            threading.Thread(target=lambda: (runtime.shutdown(), done.set())).start()
            self.assertTrue(done.wait(2), "shutdown waited for the listing")
            self.assertEqual(manager.close_calls, 0)  # not closed under the listing
            self.assertTrue(runtime.diagnostics["shutdown"])
            self.assertEqual(runtime.diagnostics["listings_running"], 1)
            with self.assertRaises(VisaRuntimeError):
                runtime.list_resources()  # no new listing after shutdown
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(closed_while_listing, [0])
        self.assertEqual(results, [("GPIB0::1::INSTR",)])
        self.assertEqual(manager.close_calls, 1)  # closed once, by the listing
        runtime.shutdown()
        self.assertEqual(manager.close_calls, 1)

    def test_a_failed_listing_still_closes_a_manager_shut_down_meanwhile(self):
        import threading

        manager = FakeManager()
        listing = threading.Event()
        release = threading.Event()

        def failing_list(query="?*::INSTR"):
            listing.set()
            release.wait(5)
            raise OSError("VISA library error")

        manager.list_resources = failing_list
        runtime = VisaRuntime(manager_factory=lambda: manager)
        errors = []

        def run():
            try:
                runtime.list_resources()
            except OSError as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(listing.wait(5))
        runtime.shutdown()
        self.assertEqual(manager.close_calls, 0)
        release.set()
        worker.join(5)
        self.assertEqual(len(errors), 1)
        self.assertEqual(manager.close_calls, 1)

    def test_a_stuck_manager_creation_does_not_block_shutdown(self):
        """The Windows hang of 2026-12-11: pyvisa.ResourceManager() never
        returned on a listing thread while shutdown() waited for the lock."""
        import threading

        manager = FakeManager()
        creating = threading.Event()
        release = threading.Event()

        def stuck_factory():
            creating.set()
            release.wait(5)
            return manager

        runtime = VisaRuntime(manager_factory=stuck_factory)
        errors = []

        def list_and_record():
            try:
                runtime.list_resources()
            except VisaRuntimeError as exc:
                errors.append(exc)

        worker = threading.Thread(target=list_and_record)
        worker.start()
        try:
            self.assertTrue(creating.wait(5))
            stopper = threading.Thread(target=runtime.shutdown)
            stopper.start()
            stopper.join(2)
            self.assertFalse(stopper.is_alive(), "shutdown waited for the manager creation")
            with self.assertRaises(VisaRuntimeError):
                runtime.open_resource("dev", "GPIB0::2::INSTR")
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)  # the late manager is not used ...
        self.assertEqual(manager.close_calls, 1)  # ... and is closed at once
        self.assertFalse(runtime.diagnostics["manager_created"])

    def test_concurrent_callers_share_one_manager_creation(self):
        import threading

        manager = FakeManager()
        calls = []
        creating = threading.Event()
        release = threading.Event()

        def slow_factory():
            calls.append(1)
            creating.set()
            release.wait(5)
            return manager

        runtime = VisaRuntime(manager_factory=slow_factory)
        results = []
        workers = [threading.Thread(target=lambda: results.append(runtime.list_resources())) for _ in range(3)]
        for worker in workers:
            worker.start()
        self.assertTrue(creating.wait(5))
        release.set()
        for worker in workers:
            worker.join(5)
        self.assertEqual(calls, [1])
        self.assertEqual(len(results), 3)
        runtime.shutdown()
        self.assertEqual(manager.close_calls, 1)

    def test_a_failed_manager_creation_is_tried_again(self):
        manager = FakeManager()
        attempts = []

        def flaky_factory():
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("VISA library not found")
            return manager

        runtime = VisaRuntime(manager_factory=flaky_factory)
        with self.assertRaises(OSError):
            runtime.list_resources()
        self.assertEqual(runtime.list_resources(), ("GPIB0::1::INSTR", "USB0::2::INSTR"))
        self.assertEqual(len(attempts), 2)
        runtime.shutdown()

    def test_shutdown_closes_sessions_then_manager_and_is_idempotent(self):
        manager = FakeManager()
        runtime = VisaRuntime(manager_factory=lambda: manager)
        first = runtime.open_resource("one", "GPIB0::1::INSTR")
        second = runtime.open_resource("two", "GPIB0::2::INSTR")
        runtime.shutdown()
        runtime.shutdown()
        self.assertEqual(first.resource.close_calls, 1)
        self.assertEqual(second.resource.close_calls, 1)
        self.assertEqual(manager.close_calls, 1)
        with self.assertRaises(VisaRuntimeError):
            runtime.list_resources()

    def test_backend_is_forwarded_only_to_factory(self):
        seen = []
        runtime = VisaRuntime("@py", manager_factory=lambda backend: seen.append(backend) or FakeManager())
        runtime.list_resources()
        self.assertEqual(seen, ["@py"])


if __name__ == "__main__":
    unittest.main()
