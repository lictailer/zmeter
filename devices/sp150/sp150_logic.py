"""Scan-facing and asynchronous UI coordination for SP150."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from PyQt6 import QtCore

from .sp150_hardware import SP150EmptyResponseError, SP150Hardware


class SP150MoveTimeout(TimeoutError):
    """Raised when SP150 readback does not reach the requested wavelength."""


class SP150OperationCancelled(RuntimeError):
    """Raised when an SP150 operation is cooperatively cancelled."""


class SP150Logic(QtCore.QThread):

    # Read-only getters recorded by setup capture at scan start and end.
    # Labs can add or remove names in lab_context/snapshot_channels.json.
    SNAPSHOT_GETTERS = (
        "wavelength",
    )

    sig_last_wavelength = QtCore.pyqtSignal(object)
    sig_setting_wavelength = QtCore.pyqtSignal(str)
    sig_connected = QtCore.pyqtSignal(bool)
    sig_status = QtCore.pyqtSignal(str)
    sig_error = QtCore.pyqtSignal(str)
    # A job started from the panel finished: its name and its value.
    sig_panel_job = QtCore.pyqtSignal(str, object)

    def __init__(
        self,
        hardware: SP150Hardware | None = None,
        move_timeout_s: float = 120.0,
        poll_interval_s: float = 0.25,
        completion_tolerance_nm: float = 0.1,
        upward_settle_s: float = 1.0,
        downward_settle_s: float = 10.0,
        empty_response_retries: int = 2,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.hardware = hardware or SP150Hardware()
        self.move_timeout_s = self._positive(move_timeout_s, "move timeout")
        self.poll_interval_s = self._nonnegative(
            poll_interval_s, "poll interval"
        )
        self.completion_tolerance_nm = self._positive(
            completion_tolerance_nm, "completion tolerance"
        )
        self.upward_settle_s = self._nonnegative(
            upward_settle_s, "upward settle time"
        )
        self.downward_settle_s = self._nonnegative(
            downward_settle_s, "downward settle time"
        )
        if isinstance(empty_response_retries, bool) or not isinstance(
            empty_response_retries, int
        ):
            raise TypeError("SP150 empty response retries must be an integer")
        if empty_response_retries < 0:
            raise ValueError("SP150 empty response retries cannot be negative")
        self.empty_response_retries = empty_response_retries
        self._monotonic = monotonic
        self._operation_lock = threading.RLock()
        self._job_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._job: tuple[Callable[..., Any], tuple[Any, ...]] | None = None
        self._scan_mode = False
        self._terminate_requested = False

    @property
    def connected(self) -> bool:
        return self.hardware.connected

    def connect(
        self,
        address: str,
        timeout_ms: int = 10_000,
        query_delay_s: float = 1.0,
    ) -> bool:
        with self._operation_lock:
            result = self.hardware.connect(
                address,
                timeout_ms=timeout_ms,
                query_delay_s=query_delay_s,
            )
        self.sig_connected.emit(True)
        self.sig_status.emit(f"connected to {address}")
        return result

    def disconnect(self) -> None:
        if self.isRunning():
            raise RuntimeError("Cannot disconnect SP150 while an operation is active")
        with self._operation_lock:
            self.hardware.disconnect()
        self.sig_connected.emit(False)
        self.sig_status.emit("disconnected")

    def set_wavelength(self, wavelength_nm):
        target = self.hardware.validate_wavelength(wavelength_nm)
        with self._operation_lock:
            self._require_scan_ready()
            self.sig_setting_wavelength.emit(f"moving to {target:.2f} nm")
            current = self._read_wavelength_with_empty_retries()
            self.hardware.command_wavelength(target)
            deadline = self._monotonic() + self.move_timeout_s
            settle_s = (
                self.downward_settle_s
                if target < current
                else self.upward_settle_s
            )
            self._wait_or_cancel(settle_s)
            last_readback = current
            while True:
                self._raise_if_cancelled()
                try:
                    actual = self.hardware.read_wavelength()
                except SP150EmptyResponseError:
                    if self._monotonic() >= deadline:
                        raise SP150MoveTimeout(
                            "SP150 did not return wavelength data within "
                            f"{self.move_timeout_s:.2f} s after a move; "
                            f"last readback was {last_readback:.2f} nm"
                        )
                    self._wait_or_cancel(self.poll_interval_s)
                    continue
                last_readback = actual
                self.sig_last_wavelength.emit(actual)
                if abs(actual - target) <= self.completion_tolerance_nm:
                    return actual
                if self._monotonic() >= deadline:
                    raise SP150MoveTimeout(
                        "SP150 did not reach "
                        f"{target:.2f} nm within {self.move_timeout_s:.2f} s; "
                        f"last readback was {actual:.2f} nm"
                    )
                self._wait_or_cancel(self.poll_interval_s)

    def get_wavelength(self):
        with self._operation_lock:
            self._require_scan_ready()
            value = self._read_wavelength_with_empty_retries()
        self.sig_last_wavelength.emit(value)
        return value

    def submit_ui_job(self, operation: Callable[..., Any], *args: Any) -> bool:
        with self._job_lock:
            if self._scan_mode and not operation.__name__.startswith("set_"):
                self.sig_error.emit("SP150 readings pause during a scan")
                return False
            if self.isRunning() or self._job is not None:
                self.sig_error.emit("SP150 is busy")
                return False
            if not self._scan_mode:  # a stop of the scan stays in force
                self._cancel_event.clear()
            self._job = (operation, args)
            self.start()
            return True

    def stop_scan(self, wait_ms: int = 2_000) -> bool:
        self._scan_mode = True
        self._cancel_event.set()
        stopped = not self.isRunning() or self.wait(wait_ms)
        if stopped:
            self._cancel_event.clear()
        else:
            self.sig_status.emit("SP150 stop requested; waiting for VISA timeout")
        return stopped

    def start_scan(self) -> bool:
        self._scan_mode = False
        if self.isRunning():
            self.sig_error.emit("SP150 operation is still active")
            return False
        self._cancel_event.clear()
        return True

    def force_stop(self, wait_ms: int = 2_000) -> bool:
        self._cancel_event.set()
        pending = self.isRunning() and not self.wait(wait_ms)
        if pending:
            self.sig_status.emit("SP150 stop requested; waiting for VISA timeout")
        return pending

    def terminate_dev(self, wait_ms: int = 2_000) -> bool:
        self._terminate_requested = True
        pending = self.force_stop(wait_ms)
        if pending:
            return False
        self.disconnect()
        return True

    def run(self) -> None:
        with self._job_lock:
            job = self._job
        if job is None:
            return
        try:
            operation, args = job
            operation(*args)
            self.sig_panel_job.emit(operation.__name__, args)
        except Exception as exc:
            self.sig_error.emit(str(exc))
        finally:
            with self._job_lock:
                self._job = None
            if self._terminate_requested:
                try:
                    with self._operation_lock:
                        self.hardware.disconnect()
                    self.sig_connected.emit(False)
                except Exception as exc:
                    self.sig_error.emit(f"SP150 deferred disconnect failed: {exc}")

    def _require_scan_ready(self) -> None:
        self._raise_if_cancelled()
        if not self.connected:
            raise RuntimeError("SP150 is not connected; call connect(address) first")

    def _raise_if_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise SP150OperationCancelled("SP150 operation cancelled")

    def _read_wavelength_with_empty_retries(self) -> float:
        empty_responses = 0
        while True:
            self._raise_if_cancelled()
            try:
                return self.hardware.read_wavelength()
            except SP150EmptyResponseError:
                if empty_responses >= self.empty_response_retries:
                    raise
                empty_responses += 1
                self._wait_or_cancel(self.poll_interval_s)

    def _wait_or_cancel(self, duration_s: float) -> None:
        if self._cancel_event.wait(duration_s):
            raise SP150OperationCancelled("SP150 move cancelled")

    @staticmethod
    def _positive(value: float, label: str) -> float:
        converted = SP150Hardware._finite_value(value, label)
        if converted <= 0:
            raise ValueError(f"SP150 {label} must be positive")
        return converted

    @staticmethod
    def _nonnegative(value: float, label: str) -> float:
        converted = SP150Hardware._finite_value(value, label)
        if converted < 0:
            raise ValueError(f"SP150 {label} cannot be negative")
        return converted
