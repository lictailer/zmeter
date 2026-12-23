from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path

from core.shared_runtime.kinesis import (
    KinesisProcessSelection,
    KinesisRuntime,
    KinesisRuntimeError,
    KinesisRuntimeInUseError,
)


BBD30X_TRANSITIVE_FILES = (
    "Thorlabs.MotionControl.Tools.Logging.dll",
    "Thorlabs.MotionControl.Tools.Common.dll",
    "Thorlabs.MotionControl.Tools.WPF.dll",
    "Thorlabs.MotionControl.PrivateInternal.dll",
)
BBD30X_MANAGED_FILES = BBD30X_TRANSITIVE_FILES + (
    "Thorlabs.MotionControl.DeviceManagerCLI.dll",
    "Thorlabs.MotionControl.GenericMotorCLI.dll",
    "Thorlabs.MotionControl.Benchtop.BrushlessMotorCLI.dll",
)


def make_runtime_dir(root: Path, names: tuple[str, ...] | None = None) -> Path:
    names = names or (
        "Thorlabs.MotionControl.DeviceManager.dll",
        *BBD30X_MANAGED_FILES,
        "Thorlabs.MotionControl.Benchtop.BrushlessMotor.dll",
        "Thorlabs.MotionControl.IntegratedStepperMotors.dll",
        "ftd2xx.dll",
        "BBD_Stages.xml",
        "ThorlabsDefaultSettings.xml",
    )
    files = []
    for index, name in enumerate(names):
        data = f"fake-{index}-{name}".encode()
        (root / name).write_bytes(data)
        files.append({
            "name": name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    (root / "manifest.json").write_text(json.dumps({
        "runtime": "fake Kinesis",
        "release": "test",
        "architecture": "x64",
        "files": files,
    }), encoding="utf-8")
    return root


class KinesisRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime_dir = make_runtime_dir(Path(self.temp.name))

    def make_runtime(self, **kwargs):
        native_calls = []
        managed_calls = []
        directory_calls = []
        runtime = KinesisRuntime(
            runtime_dir=self.runtime_dir,
            native_loader=kwargs.pop("native_loader", lambda path: native_calls.append(path) or object()),
            managed_loader=kwargs.pop("managed_loader", lambda base, paths: managed_calls.append((base, paths)) or (1, 2, 3, 4, 5)),
            dll_directory_loader=kwargs.pop("dll_directory_loader", lambda path: directory_calls.append(path) or object()),
            selection_guard=kwargs.pop("selection_guard", KinesisProcessSelection()),
            **kwargs,
        )
        return runtime, native_calls, managed_calls, directory_calls

    def test_construction_and_acquire_do_not_validate_or_load(self):
        runtime, native, managed, directories = self.make_runtime()
        lease = runtime.acquire("K10CR1:one")
        self.assertFalse(runtime.diagnostics["validated"])
        self.assertEqual((native, managed, directories), ([], [], []))
        lease.close()

    def test_native_and_managed_use_one_directory_and_cache(self):
        runtime, native, managed, directories = self.make_runtime()
        first = runtime.load_native("k10cr1")
        self.assertIs(first, runtime.load_native("k10cr1"))
        second = runtime.load_managed("bbd30x")
        self.assertIs(second, runtime.load_managed("bbd30x"))
        self.assertEqual(len(native), 1)
        self.assertEqual(len(managed), 1)
        self.assertEqual(directories, [str(self.runtime_dir.resolve())])
        managed_base, managed_paths = managed[0]
        self.assertEqual(managed_base, self.runtime_dir.resolve())
        self.assertEqual(
            tuple(path.name for path in managed_paths),
            BBD30X_MANAGED_FILES,
        )

    def test_both_load_orders_work_with_one_time_loading(self):
        for order in (("native", "managed"), ("managed", "native")):
            runtime, native, managed, _ = self.make_runtime()
            for item in order:
                runtime.load_native("k10cr1") if item == "native" else runtime.load_managed("bbd30x")
            self.assertEqual((len(native), len(managed)), (1, 1))

    def test_missing_file_hash_bitness_and_manifest_errors_are_actionable(self):
        missing = self.runtime_dir / "ftd2xx.dll"
        missing.unlink()
        runtime, *_ = self.make_runtime()
        with self.assertRaisesRegex(KinesisRuntimeError, "missing"):
            runtime.load_native("k10cr1")

        make_runtime_dir(self.runtime_dir)
        (self.runtime_dir / "ftd2xx.dll").write_bytes(b"changed")
        runtime, *_ = self.make_runtime()
        with self.assertRaisesRegex(KinesisRuntimeError, "mismatch"):
            runtime.load_native("k10cr1")

        make_runtime_dir(self.runtime_dir)
        runtime, *_ = self.make_runtime(process_bits=32)
        for attempt in (lambda: runtime.load_native("k10cr1"), lambda: runtime.load_managed("bbd30x")):
            with self.assertRaises(KinesisRuntimeError) as caught:
                attempt()
            # No "fix this, no restart" advice: only 64-bit Python helps.
            self.assertEqual(
                str(caught.exception),
                "The Thorlabs Kinesis libraries need 64-bit Python and this ZMeter "
                "runs on 32-bit Python. Start ZMeter with 64-bit Python.",
            )
        self.assertIsNone(runtime.diagnostics["failed"])

    def test_each_managed_dependency_is_required_and_hash_checked(self):
        for filename in BBD30X_TRANSITIVE_FILES:
            for failure, pattern in (("missing", "missing"), ("altered", "mismatch")):
                with self.subTest(filename=filename, failure=failure):
                    with tempfile.TemporaryDirectory() as temp:
                        runtime_dir = make_runtime_dir(Path(temp))
                        target = runtime_dir / filename
                        if failure == "missing":
                            target.unlink()
                        else:
                            target.write_bytes(b"changed")
                        runtime = KinesisRuntime(
                            runtime_dir=runtime_dir,
                            native_loader=lambda _path: object(),
                            managed_loader=lambda _base, _paths: (1, 2, 3, 4, 5),
                            dll_directory_loader=lambda _path: object(),
                            selection_guard=KinesisProcessSelection(),
                        )
                        with self.assertRaisesRegex(KinesisRuntimeError, pattern):
                            runtime.load_managed("bbd30x")

    def test_checked_in_vendor_manifest_validates_without_loading_dlls(self):
        vendor_dir = (
            Path(__file__).resolve().parents[1]
            / "core"
            / "shared_runtime"
            / "vendor"
            / "thorlabs_kinesis"
        )
        managed_calls = []
        runtime = KinesisRuntime(
            runtime_dir=vendor_dir,
            native_loader=lambda _path: self.fail("native loader must not run"),
            managed_loader=lambda base, paths: managed_calls.append((base, paths))
            or (1, 2, 3, 4, 5),
            dll_directory_loader=lambda _path: object(),
            selection_guard=KinesisProcessSelection(),
        )

        self.assertEqual(runtime.load_managed("bbd30x"), (1, 2, 3, 4, 5))
        self.assertEqual(len(managed_calls), 1)
        self.assertEqual(
            tuple(path.name for path in managed_calls[0][1]),
            BBD30X_MANAGED_FILES,
        )
        self.assertTrue(runtime.diagnostics["validated"])

    RESTART = "Close ZMeter and start it again; if it repeats, check the Kinesis installation."

    def test_partial_load_failure_is_terminal(self):
        calls = []

        def bad_loader(path):
            calls.append(path)
            raise OSError("bad dll")

        runtime, _native, managed, _directories = self.make_runtime(native_loader=bad_loader)
        with self.assertRaises(KinesisRuntimeError) as first:
            runtime.load_native("k10cr1")
        self.assertEqual(
            str(first.exception),
            f"The Thorlabs Kinesis libraries failed to load (k10cr1: bad dll). {self.RESTART}",
        )
        later = f"The Thorlabs Kinesis libraries failed to load earlier (k10cr1: bad dll). {self.RESTART}"
        for refused in (
            lambda: runtime.load_managed("bbd30x"),
            lambda: runtime.load_native("k10cr1"),
            lambda: runtime.acquire("K10CR1:one"),
        ):
            with self.assertRaises(KinesisRuntimeError) as caught:
                refused()
            self.assertEqual(str(caught.exception), later)
        # No second attempt reaches a loader in this process.
        self.assertEqual((len(calls), managed), (1, []))
        self.assertEqual(runtime.diagnostics["failed"], "k10cr1: bad dll")

    def test_managed_load_failure_is_terminal_too(self):
        def bad_loader(_base, _paths):
            raise ImportError("no pythonnet")

        runtime, native, *_ = self.make_runtime(managed_loader=bad_loader)
        with self.assertRaisesRegex(KinesisRuntimeError, "failed to load \\(bbd30x: no pythonnet\\)"):
            runtime.load_managed("bbd30x")
        with self.assertRaisesRegex(KinesisRuntimeError, "failed to load earlier"):
            runtime.load_native("k10cr1")
        self.assertEqual(native, [])

    def test_failed_file_check_loads_nothing_and_the_next_attempt_checks_again(self):
        missing = self.runtime_dir / "ftd2xx.dll"
        content = missing.read_bytes()
        missing.unlink()
        guard = KinesisProcessSelection()
        runtime, native, managed, directories = self.make_runtime(selection_guard=guard)
        for attempt in (lambda: runtime.load_native("k10cr1"), lambda: runtime.load_managed("bbd30x")):
            with self.assertRaises(KinesisRuntimeError) as caught:
                attempt()
            self.assertEqual(
                str(caught.exception),
                f"The Thorlabs Kinesis libraries were not loaded: Required Kinesis file is missing: {missing}. "
                "Fix this, then try again; ZMeter does not need a restart.",
            )
        # Nothing was loaded, selected or added to the DLL search path.
        self.assertEqual((native, managed, directories), ([], [], []))
        self.assertIsNone(guard._runtime_dir)
        diagnostics = runtime.diagnostics
        self.assertIsNone(diagnostics["failed"])
        self.assertFalse(diagnostics["validated"])
        runtime.acquire("K10CR1:one").close()  # not refused

        (self.runtime_dir / "ftd2xx.dll").write_bytes(b"changed")  # still wrong: refused again
        with self.assertRaisesRegex(KinesisRuntimeError, "hash mismatch|size mismatch"):
            runtime.load_native("k10cr1")
        self.assertEqual((native, managed, directories), ([], [], []))

        missing.write_bytes(content)  # the files are right again
        library = runtime.load_native("k10cr1")
        self.assertIs(library, runtime.load_native("k10cr1"))
        self.assertEqual(runtime.load_managed("bbd30x"), (1, 2, 3, 4, 5))
        self.assertEqual((len(native), len(managed), len(directories)), (1, 1, 1))
        self.assertTrue(runtime.diagnostics["validated"])

    def test_a_refused_process_selection_is_terminal(self):
        # The files passed the check, so a later attempt would skip the
        # selection check: this failure must not be retried.
        guard = KinesisProcessSelection()
        first, *_ = self.make_runtime(selection_guard=guard)
        first.load_native("k10cr1")
        with tempfile.TemporaryDirectory() as other_temp:
            second = KinesisRuntime(
                runtime_dir=make_runtime_dir(Path(other_temp)),
                native_loader=lambda _path: self.fail("must not load from a second directory"),
                managed_loader=lambda _base, _paths: self.fail("must not load from a second directory"),
                dll_directory_loader=lambda _path: object(),
                selection_guard=guard,
            )
            with self.assertRaisesRegex(KinesisRuntimeError, "already selected"):
                second.load_native("k10cr1")
            with self.assertRaisesRegex(KinesisRuntimeError, "failed to load earlier"):
                second.load_native("k10cr1")

    def test_conflicting_process_directory_is_rejected(self):
        guard = KinesisProcessSelection()
        first, *_ = self.make_runtime(selection_guard=guard)
        first.load_native("k10cr1")
        with tempfile.TemporaryDirectory() as other_temp:
            other_dir = make_runtime_dir(Path(other_temp))
            second = KinesisRuntime(
                runtime_dir=other_dir,
                native_loader=lambda _path: object(),
                managed_loader=lambda _base, _paths: (1, 2, 3, 4, 5),
                dll_directory_loader=lambda _path: object(),
                selection_guard=guard,
            )
            with self.assertRaisesRegex(KinesisRuntimeError, "already selected"):
                second.load_managed("bbd30x")

    def test_active_owner_blocks_shutdown_and_release_is_idempotent(self):
        runtime, *_ = self.make_runtime()
        lease = runtime.acquire("BBD30X:stage")
        with self.assertRaisesRegex(KinesisRuntimeInUseError, "BBD30X:stage"):
            runtime.shutdown()
        lease.close()
        lease.close()
        self.assertTrue(runtime.shutdown()["shutdown"])
        self.assertTrue(runtime.shutdown()["shutdown"])

    def test_device_manager_initialization_is_serialized_and_cached(self):
        runtime, *_ = self.make_runtime()
        active = 0
        maximum = 0
        calls = 0
        results = []
        guard = threading.Lock()
        barrier = threading.Barrier(3)

        def callback():
            nonlocal active, calls, maximum
            with guard:
                active += 1
                calls += 1
                maximum = max(maximum, active)
            with guard:
                active -= 1

        def run():
            barrier.wait()
            results.append(runtime.ensure_device_manager("managed", callback))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(maximum, 1)
        self.assertEqual(calls, 1)
        self.assertEqual(sorted(results), [False, True])

    def test_device_manager_keys_are_independent(self):
        runtime, *_ = self.make_runtime()
        calls = []

        self.assertTrue(
            runtime.ensure_device_manager("managed", lambda: calls.append("managed"))
        )
        self.assertTrue(
            runtime.ensure_device_manager("native", lambda: calls.append("native"))
        )
        self.assertFalse(
            runtime.ensure_device_manager("managed", lambda: calls.append("again"))
        )
        self.assertEqual(calls, ["managed", "native"])

    def test_failed_device_manager_build_is_not_cached(self):
        runtime, *_ = self.make_runtime()

        def fail():
            raise RuntimeError("build failed")

        with self.assertRaisesRegex(RuntimeError, "build failed"):
            runtime.ensure_device_manager("managed", fail)
        self.assertTrue(runtime.ensure_device_manager("managed", lambda: None))

    def test_device_manager_refresh_always_runs(self):
        runtime, *_ = self.make_runtime()
        calls = []
        runtime.ensure_device_manager("managed", lambda: calls.append("ensure"))

        result = runtime.refresh_device_manager(
            "managed", lambda: calls.append("refresh") or 7
        )

        self.assertEqual(result, 7)
        self.assertEqual(calls, ["ensure", "refresh"])
        self.assertFalse(runtime.ensure_device_manager("managed", lambda: None))

    def test_failed_refresh_clears_cached_initialization(self):
        runtime, *_ = self.make_runtime()
        runtime.ensure_device_manager("managed", lambda: None)

        with self.assertRaisesRegex(RuntimeError, "refresh failed"):
            runtime.refresh_device_manager(
                "managed",
                lambda: (_ for _ in ()).throw(RuntimeError("refresh failed")),
            )

        self.assertTrue(runtime.ensure_device_manager("managed", lambda: None))


if __name__ == "__main__":
    unittest.main()
