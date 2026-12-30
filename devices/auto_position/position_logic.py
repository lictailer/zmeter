"""Worker, scan trigger and explicit persistence for reference-map positioning."""
from dataclasses import asdict, replace
from datetime import datetime
import json
from pathlib import Path
import threading

import numpy as np
from PyQt6 import QtCore

from core.measurement_io import RouterIO, finite
from core.measurement_records import RunRecord, new_run_key
from .position_engine import (ROW_ORDER_SERPENTINE, PositionSettings, PositionStopped, ReferenceMap,
                              RegistrationRejected, checkpoint, register_maps)
from .position_hardware import MapReader


class AutoPositionLogic(QtCore.QThread):
    sig_status = QtCore.pyqtSignal(str)
    sig_error = QtCore.pyqtSignal(str)
    sig_busy = QtCore.pyqtSignal(bool)
    sig_map = QtCore.pyqtSignal(object)
    sig_reference = QtCore.pyqtSignal(object)
    sig_result = QtCore.pyqtSignal(object)
    sig_settings = QtCore.pyqtSignal(object)
    sig_center_renamed = QtCore.pyqtSignal()
    sig_last_run = QtCore.pyqtSignal(object)  # dict describing the last positioning run

    def __init__(self, reader_factory=MapReader):
        super().__init__()
        self.settings = PositionSettings()
        self.reader_factory = reader_factory
        self.router, self.device_label = None, "auto_position"
        self.reference, self.result, self.reader = None, None, None
        self.applied = False
        self.last_outcome, self.last_error, self.last_output_directory = "idle", None, None
        self.last_run_key = None
        # Hot patch: fallback target and a plain summary of the last positioning run.
        self.last_good_point = None   # Last successfully corrected point for the current reference.
        self.commanded_point = None   # Point commanded by the last positioning run (corrected or fallback).
        self.fallback = None          # Details when the last positioning run fell back.
        self.last_run = None
        self._panel_thread = None
        self.stop_event = threading.Event()
        self._operation_lock, self._job_lock = threading.Lock(), threading.Lock()
        self._job = None

    @property
    def connected(self):
        return self.reference is not None and self.router is not None

    def is_busy(self):
        return self.isRunning() or self._operation_lock.locked()

    def apply_settings(self, settings):
        settings.validate()
        if self.is_busy():
            raise RuntimeError("Wait for the active auto-position operation")
        self.settings = settings

    def set_center_target(self, update, channel):
        """The tick and the menu of the panel. They apply at once, so a scan
        that starts next uses them."""
        if self.is_busy():
            raise RuntimeError("Wait for the active auto-position operation")
        self.settings = replace(self.settings, update_center=update and bool(channel), center_channel=channel)

    def artificial_renamed(self, old, new):
        """The chosen artificial channel has another name now."""
        if self.settings.center_channel == old:
            self.set_center_target(self.settings.update_center, new)
            self.sig_center_renamed.emit()

    def center_target(self):
        """The artificial channel whose center every run sets, "" for none.
        The session asks this too (``zcore/channels/session_channels.py``), so
        in one scan point the run comes before the writes of that channel."""
        return self.settings.center_channel if self.settings.update_center else ""

    def output_names(self):
        """Full names of the X and Y channels of the map."""
        return tuple(f"{ref.device}_{ref.channel}" for ref in (self.settings.map.x, self.settings.map.y))

    def configure_command_router(self, router, source_device=None):
        if self.is_busy():
            raise RuntimeError("Cannot change routing during auto-position")
        self.router = router
        if source_device:
            self.device_label = source_device

    def detach_command_router(self):
        self.configure_command_router(None)

    def check_ready(self):
        if self.reference is None:
            raise RuntimeError("Acquire or load a reference map first")
        if self.router is None:
            raise RuntimeError("Auto-position needs ZMeter's command router")
        self.settings.validate()
        if self.settings.map != self.reference.geometry or tuple(self.settings.point) != tuple(self.reference.point):
            raise ValueError("Map geometry/channels or reference point changed: acquire a new reference, or explicitly save the edited point")
        return True

    def _persist(self, record, kind, status, error=None):
        image = self.reader.image if self.reader is not None else None
        data = {
            "schema_version": 1, "kind": kind, "status": status, "error": error,
            "settings": self.settings.to_dict(),
            "reference_id": self.reference.reference_id if self.reference else None,
            "reference_point": list(self.reference.point) if self.reference else None,
            "registration": asdict(self.result) if self.result else None,
            "fallback": self.fallback,
            "commanded_point": list(self.commanded_point) if self.commanded_point is not None else None,
            "point_commands_completed": self.applied,
            "last_completed_output_commands": self.reader.last_commands if self.reader else {},
            "completed_pixels": self.reader.completed_points if self.reader else 0,
            "image": [[float(v) if np.isfinite(v) else None for v in row] for row in image] if image is not None else None,
        }
        record.json("run.json", data)
        if image is not None:
            point = (self.commanded_point if self.commanded_point is not None
                     else self.result.point if self.result else self.settings.point)
            g = self.settings.map
            record.map("map.png", image, g.xs, g.ys, point,
                       title=f"{kind}: {status}; point {'commanded' if self.applied else 'not applied'}",
                       units=(f"X ({g.x_unit})", f"Y ({g.y_unit})"))

    def _run_map(self, kind):
        if not self._operation_lock.acquire(blocking=False):
            raise RuntimeError("An auto-position operation is already active")
        record = None
        self.sig_busy.emit(True)
        try:
            self.settings.validate()
            center_target = self.center_target() if kind == "position" else ""
            if kind == "position":
                self.check_ready()
            if center_target:
                self.router.prepare_center(center_target, self.output_names())
            checkpoint(self.stop_event)
            self.result, self.reader, self.applied = None, None, False
            # A new reference moves the outputs too, so the old point is gone.
            self.commanded_point = None
            if kind == "position":
                self.fallback = None
            self.last_outcome, self.last_error = "running", None
            self.last_output_directory = None
            if kind == "position":
                self.last_run_key = new_run_key()
            # Reserve/write before acquisition: invalid or unwritable paths must
            # fail before any scan output is changed.
            record = RunRecord(self.settings.directory, "reference" if kind == "reference" else "auto-position",
                               run_key=self.last_run_key if kind == "position" else None)
            self.last_output_directory = str(record.path)
            self.reader = self.reader_factory(self.settings.map, RouterIO(self.router, self.device_label))
            self.reader.prepare(self.stop_event)
            self._persist(record, kind, "scanning")
            image = self.reader.acquire(self.stop_event, lambda data, row: self.sig_map.emit((data, row)))
            checkpoint(self.stop_event)
            if kind == "reference":
                reference = ReferenceMap(self.settings.map, tuple(self.settings.point), image.copy())
                reference.validate()
                reference.image.setflags(write=False)
                record.json("reference.json", reference.to_dict())
                # The button explicitly promises to return to the selected POI.
                self.reader.move(reference.point, self.stop_event)
                self.applied = True
                self.reference = reference
                self.last_good_point = None  # New reference: fall back to its own point.
                self.sig_reference.emit(reference)
            else:
                rejection = None
                try:
                    self.result = register_maps(self.reference, image, self.settings.registration, self.stop_event)
                except PositionStopped:
                    raise
                except Exception as exc:  # Any failed match: use the last good point instead.
                    rejection = exc
                if rejection is None:
                    target, target_title = self.result.point, "New map + corrected point"
                    self._persist(record, kind, "ready_to_move")
                else:
                    source = "last_good_point" if self.last_good_point is not None else "reference_point"
                    target = self.last_good_point if self.last_good_point is not None else self.reference.point
                    target_title = "New map + fallback point (" + source.replace("_", " ") + ")"
                    self.fallback = {"reason": str(rejection), "target": list(target), "target_source": source,
                                     "measured": getattr(rejection, "measured", None) if isinstance(rejection, RegistrationRejected) else None}
                    self._persist(record, kind, "fallback_ready_to_move", str(rejection))
                checkpoint(self.stop_event)
                self.reader.move(target, self.stop_event)
                self.applied = True
                self.commanded_point = tuple(target)
                if center_target:
                    self.router.set_center(
                        center_target, dict(zip(self.output_names(), self.commanded_point)), self.device_label)
                if rejection is None:
                    self.last_good_point = tuple(target)
                    self.sig_result.emit(self.result)
                def comparison(figure):
                    for ax, values, point, title in zip(figure.subplots(1, 2),
                            (self.reference.image, image), (self.reference.point, target),
                            ("Reference + original point", target_title)):
                        g = self.settings.map
                        ax.pcolormesh(g.xs, g.ys, values, shading="nearest")
                        ax.plot(*point, "r+", markersize=10)
                        ax.set(title=title, xlabel=f"X ({g.x_unit})", ylabel=f"Y ({g.y_unit})")
                record.figure("comparison.png", comparison)
            fell_back = kind == "position" and self.fallback is not None
            self.last_outcome = "fallback" if fell_back else "complete"
            if fell_back:
                self.last_error = self.fallback["reason"]
            self._persist(record, kind, self.last_outcome, self.last_error)
            if kind == "position":
                self._report_position_run(self.last_outcome, self.last_error)
            else:
                self.sig_status.emit(f"Reference acquired; saved: {record.path}")
            return 0.0 if fell_back else 1.0
        except Exception as exc:
            self.last_outcome = "stopped" if isinstance(exc, PositionStopped) else "error"
            self.last_error = str(exc)
            if record is not None:
                try:
                    self._persist(record, kind, self.last_outcome, self.last_error)
                except Exception as save_error:
                    self.last_error += f"; saving also failed: {save_error}"
                    self.sig_error.emit(self.last_error)
            if kind == "position":
                self._report_position_run(self.last_outcome, self.last_error)
                exc._auto_position_reported = True
            raise
        finally:
            self._operation_lock.release()
            self.sig_busy.emit(False)

    def _report_position_run(self, outcome, message):
        """Publish a plain summary of this positioning run (scan or panel triggered)."""
        result = self.result if outcome == "complete" else None
        measured = (self.fallback or {}).get("measured") or {}
        summary = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": "panel" if threading.current_thread() is self._panel_thread else "scan",
            "outcome": outcome,
            "message": message,
            "run_key": self.last_run_key,
            "shift_x": result.shift_x if result else measured.get("shift_x"),
            "shift_y": result.shift_y if result else measured.get("shift_y"),
            "correlation": result.correlation if result else measured.get("correlation"),
            "point": self.commanded_point if outcome in ("complete", "fallback") else None,
            "last_commands": dict(self.reader.last_commands) if self.reader is not None else {},
            "fallback_source": (self.fallback or {}).get("target_source"),
            "center_of": self.center_target() if outcome in ("complete", "fallback") else "",
            "units": (self.settings.map.x_unit, self.settings.map.y_unit),
            "folder": self.last_output_directory,
        }
        self.last_run = summary
        self.sig_last_run.emit(summary)
        if outcome == "complete":
            self.sig_status.emit(f"Auto-position OK; moved to corrected point; saved: {self.last_output_directory}")
        elif outcome == "fallback":
            self.sig_status.emit(f"Auto-position FALLBACK ({message}); moved to the "
                                 f"{summary['fallback_source'].replace('_', ' ')}; saved: {self.last_output_directory}")
        elif outcome == "stopped":
            self.sig_status.emit(f"Auto-position STOPPED: {message}")
        else:
            self.sig_error.emit(f"{message} (the scan stops)")

    def acquire_reference(self):
        return self._run_map("reference")

    def set_position(self, trigger):
        """One finite numeric trigger scans the map and moves the spot.

        Match accepted: move to the corrected point, return 1.
        Match rejected: move to the last good point (or the reference point if
        no run has succeeded yet for this reference), return 0. The scan goes on.
        Stop or a device/saving error: raise, so the scan stops.
        """
        finite(trigger, "Auto-position trigger")
        return self._run_map("position")

    def _nan(self, value):
        return float("nan") if value is None else value

    def _complete_result(self):
        return self.result if self.result is not None and self.last_outcome == "complete" else None

    # Getters never raise, so using them in a scan cannot stop the scan.
    # x/y: point commanded by the last positioning run (corrected or fallback),
    # NaN again after a new reference.
    def get_x(self): return self._nan(self.commanded_point[0] if self.commanded_point is not None else None)
    def get_y(self): return self._nan(self.commanded_point[1] if self.commanded_point is not None else None)
    # shift/correlation: only for an accepted match; NaN after a fallback/error.
    def get_shift_x(self): return self._nan(getattr(self._complete_result(), "shift_x", None))
    def get_shift_y(self): return self._nan(getattr(self._complete_result(), "shift_y", None))
    def get_correlation(self): return self._nan(getattr(self._complete_result(), "correlation", None))

    def get_status(self):
        """1 = OK, 0 = fallback to last good point, -1 = error/stopped, NaN = no run yet."""
        if self.last_run is None:
            return float("nan")
        return {"complete": 1.0, "fallback": 0.0}.get(self.last_run["outcome"], -1.0)

    def get_run_key(self):
        """Latest positioning attempt's key, not the reference acquisition's key."""
        return self.last_run_key if self.last_run_key is not None else float("nan")

    def load_reference(self, path):
        with self._operation_lock:
            path = Path(path)
            if path.stat().st_size > 30_000_000:
                raise ValueError("Reference file exceeds 30 MB")
            with path.open(encoding="utf-8") as stream:
                reference = ReferenceMap.from_dict(json.load(stream))
            self.settings = replace(self.settings, map=reference.geometry, point=reference.point,
                                    directory=self.settings.directory.strip() or str(path.parent))
            self.reference, self.result, self.applied = reference, None, False
            self.last_good_point = None
        self.sig_settings.emit(self.settings)
        self.sig_reference.emit(reference)
        self.sig_status.emit("Reference loaded without motion; review channels, units, registration bounds and results directory")
        if reference.row_order == ROW_ORDER_SERPENTINE:
            self.sig_status.emit(
                "This reference was scanned with alternating row directions (older ZMeter); new maps run every row "
                "first to last point, so a lagging input (lock-in) can offset the match. Acquire a new reference."
            )

    def load_setup(self, path):
        with self._operation_lock:
            if Path(path).stat().st_size > 1_000_000:
                raise ValueError("Setup file exceeds 1 MB")
            with open(path, encoding="utf-8") as stream:
                settings = PositionSettings.from_dict(json.load(stream))
            self.settings = settings
        self.sig_settings.emit(settings)
        self.sig_status.emit("Setup loaded without motion; the existing reference is not replaced")

    def save_edited_point(self):
        with self._operation_lock:
            if self.reference is None or self.reference.geometry != self.settings.map:
                raise ValueError("Acquire/load a matching reference map first")
            reference = ReferenceMap(self.settings.map, self.settings.map.point(self.settings.point), self.reference.image,
                                     row_order=self.reference.row_order)
            record = RunRecord(self.settings.directory, "reference")
            self.last_output_directory = str(record.path)
            record.json("reference.json", reference.to_dict())
            g = reference.geometry
            record.map("map.png", reference.image, g.xs, g.ys, reference.point, "Reference with edited point",
                       (f"X ({g.x_unit})", f"Y ({g.y_unit})"))
            record.json("run.json", {"status": "reference_point_edited", "motion": False, "settings": self.settings.to_dict()})
            self.reference = reference
            self.result, self.applied = None, False
            self.last_good_point = None
        self.sig_reference.emit(reference)
        self.sig_status.emit(f"Reference point saved without motion: {record.path}")

    def disconnect(self):
        if not self._operation_lock.acquire(blocking=False):
            raise RuntimeError("Wait for the active operation before releasing the reference")
        try:
            self.reference, self.result, self.applied = None, None, False
            self.last_good_point = None
        finally:
            self._operation_lock.release()
        self.sig_reference.emit(None)

    def submit(self, operation, *args):
        with self._job_lock:
            if self.is_busy() or self._job is not None:
                self.sig_error.emit("Auto-position is busy")
                return False
            self.stop_event.clear()
            self._job = (operation, args)
            self.sig_busy.emit(True)
            self.start()
            return True

    def run(self):
        self._panel_thread = threading.current_thread()
        try:
            operation, args = self._job
            operation(*args)
        except Exception as exc:
            if getattr(exc, "_auto_position_reported", False):
                pass  # Already shown in the Last run box and log.
            elif isinstance(exc, PositionStopped):
                self.sig_status.emit(str(exc))
            else:
                self.sig_error.emit(str(exc))
        finally:
            self._panel_thread = None
            with self._job_lock:
                self._job = None
            self.sig_busy.emit(False)

    def force_stop(self):
        self.stop_event.set()
        self.sig_status.emit("Stop requested; current device command may still need to finish")
        return True

    def stop_scan(self):
        if self.is_busy():
            raise RuntimeError("Auto-position is genuinely active; let it finish or stop it")
        self.stop_event.clear()

    def start_scan(self):
        self.stop_event.clear()

    def terminate_dev(self, wait_ms=3000):
        self.stop_event.set()
        if self.isRunning() and not self.wait(wait_ms):
            return False
        if not self._operation_lock.acquire(timeout=wait_ms / 1000):
            return False
        try:
            self.router = None  # Owns no actuator/input connection; no cleanup move.
        finally:
            self._operation_lock.release()
        return True

    def find_catalog_references(self, *, removed_setters=(), removed_getters=(), removed_device_labels=()):
        geometries = [self.settings.map] + ([self.reference.geometry] if self.reference else [])
        refs = set()
        for g in geometries:
            for ref, removed in ((g.x, removed_setters), (g.y, removed_setters), (g.signal, removed_getters)):
                if ref.device in removed_device_labels or f"{ref.device}_{ref.channel}" in removed:
                    refs.add(f"auto-position uses {ref.device}/{ref.channel}")
        return tuple(sorted(refs))
