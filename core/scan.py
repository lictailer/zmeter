import datetime as _dt
import copy
from dataclasses import dataclass
from functools import partial
import json
import re
import time
import traceback
import sys

import numpy as np
from PyQt6 import QtCore, QtWidgets, uic
from PyQt6.QtWidgets import QFileDialog
from .scan_logic import ScanLogic
from .all_level import AllLevelSetting
from .all_plot_settings import AllPlotSetting
from .all_plots import AllPlots, ImagePlot, LinePlot
from .array_getters import EMPTY_CATALOG
from .array_levels import array_channels, remap_plots
from .channel_check import catalog_names, count_text, find_unresolved
from .construct_scan_coordinates import Construct
from .scan_file_info import scan_format_version, stamp_recipe, stamp_scan_payload
from .scan_recipe import unpack_recipe
import os, shutil
from .append_to_ppt import add_slide_with_png_bytes, add_slide_with_qpixmap
from .setup_capture import runtime as setup_runtime
from zcore import watchdog
from zcore.channels.skip_count import count_skipped_points
from .scan_hooks import ScanFinished
from .scan_messages import (
    MessageLine,
    ask_run_anyway,
    devices_not_restored_notice,
    finish_notice,
    load_failure_notice,
    refused_write_lines,
    scan_error_notice,
    scan_file_problem,
    start_failure_notice,
)
from .slack_notify.capture import plots_png
from .setup_capture import questionnaire as setup_questionnaire
from .setup_capture.snapshot import changed_fields as setup_changed_fields
from .setup_capture.widgets import (
    TAB_TITLE as QUESTIONNAIRE_TAB_TITLE,
    QuestionnaireTab,
    questionnaire_data_from_info,
    sync_questionnaire_to_info,
)

# Live plots and progress labels are redrawn at most this often during a
# scan, however fast points arrive (about 20 redraws per second).
LIVE_REDRAW_INTERVAL_MS = 50
SCAN_SETTING_PREFIX = "scan_setting_"


_AVERAGE_GETTER_REFERENCE = re.compile(r"^level(\d+)_average_(.+)$")
_PLOT_CHANNEL_REFERENCE = re.compile(r"^L\d+([SG])\d+_(.+)$")


@dataclass(frozen=True)
class ScanChannelReference:
    """One channel occurrence retained by a live scan definition."""

    kind: str
    access: str
    level: str | None
    channel: str
    path: str


@dataclass(frozen=True)
class _CapturedImage:
    png: bytes
    width: int
    height: int


@dataclass(frozen=True)
class _OutputSlide:
    title: str
    text: str
    images: tuple[_CapturedImage, ...]
    positions: tuple[tuple[int, int, int, int], ...] | None = None
    comments: str = ""


@dataclass(frozen=True)
class _ScanOutputSnapshot:
    ppt_path: str | None
    slides: tuple[_OutputSlide, ...]
    json_path: str | None
    json_payload: dict
    json_name: str
    backup_dir: str
    recovery_dir: str


@dataclass(frozen=True)
class _BoundaryOutcome:
    value: object = None
    error: Exception | None = None
    traceback_text: str = ""


@dataclass(frozen=True)
class _OutputJobResult:
    messages: tuple[tuple[str, str], ...]
    timings: tuple[tuple[str, float], ...]
    restore_error: Exception | None = None
    json_path: str | None = None


@dataclass(frozen=True)
class _PrepareJobResult:
    device_elapsed: float
    data_elapsed: float = 0.0
    error: Exception | None = None
    restore_error: Exception | None = None


class _ScanJSONEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, float) and np.isnan(obj):
            return "NaN"
        return super().default(obj)


class _BoundaryWorker(QtCore.QObject):
    done = QtCore.pyqtSignal()

    def __init__(self, operation):
        super().__init__()
        self._operation = operation
        self.outcome = None

    @QtCore.pyqtSlot()
    def run(self):
        try:
            self.outcome = _BoundaryOutcome(value=self._operation())
        except Exception as exc:
            self.outcome = _BoundaryOutcome(
                error=exc,
                traceback_text=traceback.format_exc(),
            )
        finally:
            self.done.emit()


def _write_json_payload(path, payload):
    with open(path, "w", encoding="utf-8") as json_file:
        # Compact: array getters make the data large, and indentation
        # nearly triples the file size.
        json.dump(payload, json_file, cls=_ScanJSONEncoder, separators=(",", ":"))


def scan_setting_payload(info):
    """Scan JSON with no measurement: same schema, empty data and log.

    The previous run's setup snapshots and questionnaire answers describe that
    run only, so they are left out; the questionnaire on/off choice is kept.
    """
    payload = copy.deepcopy(info)
    payload["data"] = {}
    payload["scan_log"] = []
    for run_only in ("setup", "shift_compensation", "artificial_channels"):
        payload.pop(run_only, None)
    questionnaire = payload.pop("questionnaire", None)
    if isinstance(questionnaire, dict) and questionnaire.get("enabled"):
        payload["questionnaire"] = {"enabled": True, "record": None}
    return payload


def _restore_nan(value):
    if isinstance(value, list):
        return [_restore_nan(item) for item in value]
    if isinstance(value, dict):
        return {key: _restore_nan(item) for key, item in value.items()}
    if value == "NaN":
        return np.nan
    return value


def read_scan_file(path, notes=None):
    """Read a scan data or setting JSON; the string "NaN" becomes np.nan.

    A file without data gets back what a recipe leaves out
    (``core/scan_recipe.py``). ``notes`` is a list that receives a sentence
    for each linear sweep whose values disagreed.

    A file without ``format_version`` is read as version 1. A file with a
    newer version than this ZMeter supports raises ``ValueError``.
    """
    with open(path, "r") as file:
        info = _restore_nan(json.loads(file.read()))
    if not isinstance(info, dict):
        raise ValueError("Loaded file did not contain a scan dictionary.")
    scan_format_version(info)
    if not info.get("data"):
        found = unpack_recipe(info)
        if notes is not None:
            notes.extend(found)
    return info


def plots_per_page_choice(value, choices):
    """The plots-per-page layout in ``choices`` for a stored value, or None.

    ZMeter stores the layout text ("2x2").  The scan template and scan files
    written by other tools may hold a plot count instead (4 or "4"); that is
    read as the smallest layout showing at least that many plots.
    """
    text = str(value).strip()
    if text in choices:
        return text
    try:
        count = int(text)
    except ValueError:
        return None
    if count < 1:
        return None
    sizes = []
    for choice in choices:
        rows, _, columns = choice.partition("x")
        try:
            sizes.append((int(rows) * int(columns), choice))
        except ValueError:
            continue
    sizes.sort()
    for size, choice in sizes:
        if size >= count:
            return choice
    return sizes[-1][1] if sizes else None


def data_folder(main_window):
    """The folder in the main window's save path box, used to start file dialogs."""
    text = main_window.save_info_path.toPlainText().strip()
    if text:
        return os.path.normpath(text.strip('"'))
    if hasattr(main_window, "save_path"):
        return os.path.normpath(str(main_window.save_path))
    return os.getcwd()


def _write_recovery_payload(snapshot, messages):
    temporary_path = None
    try:
        os.makedirs(snapshot.recovery_dir, exist_ok=True)
        safe_name = re.sub(
            r"[^A-Za-z0-9._-]+", "_", str(snapshot.json_name or "scan.json")
        ).strip("._") or "scan.json"
        if not safe_name.lower().endswith(".json"):
            safe_name = f"{safe_name}.json"
        timestamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        stem = f"recovery_{timestamp}_{safe_name}"
        recovery_path = os.path.join(snapshot.recovery_dir, stem)
        count = 1
        while os.path.exists(recovery_path):
            name_part, extension = os.path.splitext(stem)
            recovery_path = os.path.join(
                snapshot.recovery_dir, f"{name_part}_{count}{extension}"
            )
            count += 1

        temporary_path = f"{recovery_path}.{os.getpid()}.tmp"
        _write_json_payload(temporary_path, snapshot.json_payload)
        os.replace(temporary_path, recovery_path)
        messages.append(("WARNING", f"Recovery JSON saved: {recovery_path}"))
    except Exception as exc:
        if temporary_path and os.path.exists(temporary_path):
            try:
                os.remove(temporary_path)
            except OSError:
                pass
        messages.append(
            (
                "ERROR",
                f"Recovery JSON save failed: {type(exc).__name__}: {exc}",
            )
        )


def _persist_scan_outputs(snapshot):
    """Persist one immutable completion snapshot without touching Qt widgets."""
    messages = []
    timings = []
    json_path = snapshot.json_path
    resolved_json_name = snapshot.json_name
    if json_path is not None:
        try:
            folder, selected_name = os.path.split(json_path)
            resolved_json_name = selected_name or snapshot.json_name
            candidate = json_path
            count = 1
            while os.path.exists(candidate):
                name_part, extension = os.path.splitext(resolved_json_name)
                candidate = os.path.join(
                    folder, f"{name_part}_{count}{extension}"
                )
                count += 1
            json_path = candidate
            resolved_json_name = os.path.basename(candidate)
        except Exception as exc:
            json_path = None
            messages.append(
                (
                    "ERROR",
                    "Primary JSON path preparation failed; writing recovery JSON: "
                    f"{type(exc).__name__}: {exc}",
                )
            )

    if snapshot.ppt_path:
        ppt_written = False
        started = time.perf_counter()
        try:
            ppt_folder = os.path.dirname(snapshot.ppt_path)
            if ppt_folder:
                os.makedirs(ppt_folder, exist_ok=True)
            for slide in snapshot.slides:
                slide_title = slide.title
                if resolved_json_name != snapshot.json_name:
                    slide_title = slide_title.replace(
                        snapshot.json_name, resolved_json_name, 1
                    )
                add_slide_with_png_bytes(
                    ppt_path=snapshot.ppt_path,
                    slide_title=slide_title,
                    slide_text=slide.text,
                    png_images=tuple(image.png for image in slide.images),
                    image_sizes=tuple(
                        (image.width, image.height) for image in slide.images
                    ),
                    image_positions=slide.positions,
                    comments_text=slide.comments,
                )
            messages.append(
                (
                    "INFO",
                    f"PPT save succeeded: {snapshot.ppt_path} "
                    f"({len(snapshot.slides)} slide(s))",
                )
            )
            ppt_written = True
        except Exception as exc:
            messages.append(
                ("ERROR", f"PPT save failed: {type(exc).__name__}: {exc}")
            )
        timings.append(("PPT write", time.perf_counter() - started))

        started = time.perf_counter()
        if not ppt_written:
            pass
        elif os.path.exists("Z:\\"):
            if snapshot.backup_dir:
                try:
                    os.makedirs(snapshot.backup_dir, exist_ok=True)
                    backup_target = os.path.join(
                        snapshot.backup_dir, os.path.basename(snapshot.ppt_path)
                    )
                    shutil.copy2(snapshot.ppt_path, backup_target)
                    messages.append(("INFO", f"PPT backup succeeded: {backup_target}"))
                except Exception as exc:
                    messages.append(
                        (
                            "WARNING",
                            f"PPT backup failed: {type(exc).__name__}: {exc}",
                        )
                    )
            else:
                messages.append(("WARNING", "PPT backup skipped: backup path is empty."))
        else:
            messages.append(("WARNING", "PPT backup skipped: drive Z: not found."))
        timings.append(("PPT backup copy", time.perf_counter() - started))

    started = time.perf_counter()
    json_written = False
    if json_path is None:
        messages.append(
            ("WARNING", "Manual save canceled by user; writing recovery JSON.")
        )
        _write_recovery_payload(snapshot, messages)
    else:
        try:
            json_folder = os.path.dirname(json_path)
            if json_folder:
                os.makedirs(json_folder, exist_ok=True)
            _write_json_payload(json_path, snapshot.json_payload)
            messages.append(("INFO", f"Manual save succeeded: {json_path}"))
            json_written = True
        except Exception as exc:
            messages.append(
                ("ERROR", f"Manual save failed: {type(exc).__name__}: {exc}")
            )
            _write_recovery_payload(snapshot, messages)
    timings.append(("JSON write", time.perf_counter() - started))

    if json_path is not None and json_written:
        started = time.perf_counter()
        if os.path.exists("Z:\\"):
            if snapshot.backup_dir:
                try:
                    os.makedirs(snapshot.backup_dir, exist_ok=True)
                    backup_target = os.path.join(
                        snapshot.backup_dir, os.path.basename(json_path)
                    )
                    shutil.copy2(json_path, backup_target)
                    messages.append(("INFO", f"JSON backup succeeded: {backup_target}"))
                except Exception as exc:
                    messages.append(
                        (
                            "WARNING",
                            f"JSON backup failed: {type(exc).__name__}: {exc}",
                        )
                    )
            else:
                messages.append(("WARNING", "JSON backup skipped: backup path is empty."))
        else:
            messages.append(("WARNING", "JSON backup skipped: drive Z: not found."))
        timings.append(("JSON backup copy", time.perf_counter() - started))

    return _OutputJobResult(
        tuple(messages),
        tuple(timings),
        json_path=json_path if json_written else None,
    )


def _channel_service(main_window):
    """The channel service the scan engine reads and writes through: the main
    window's (ADR 006). Scan windows built without a main window (tests,
    previews) get none and cannot run a scan."""
    return getattr(main_window, "channel_service", None)


class Scan(QtWidgets.QWidget):
    MAX_UI_LOG_LINES = 1000

    sig_info_changed = QtCore.pyqtSignal(object)
    start = QtCore.pyqtSignal(object)
    stop = QtCore.pyqtSignal()
    def __init__(self,name=None, info=None,setter_equipment_info=None,main_window=None,getter_equipment_info=None):
        super(Scan, self).__init__()
        uic.loadUi("core/ui/scan.ui", self)
        # One line under the tabs, visible on every tab: the latest refusal
        # or notice as a plain sentence (the log box is on the settings tab).
        self.message_line = MessageLine(self)
        self.verticalLayout.addWidget(self.message_line)

        self.logic = ScanLogic(channels=_channel_service(main_window))
        self._pending_progress_text = {}
        self._live_redraw_timer = QtCore.QTimer(self)
        self._live_redraw_timer.setInterval(LIVE_REDRAW_INTERVAL_MS)
        self._live_redraw_timer.timeout.connect(self._on_live_redraw_timer)
        # Several changes of the plot settings in one step rebuild once.
        self._live_rebuild_timer = QtCore.QTimer(self)
        self._live_rebuild_timer.setSingleShot(True)
        self._live_rebuild_timer.timeout.connect(self._rebuild_live_plots)
        self._live_point = None  # the last (data, indices) of the running scan
        self.logic.sig_new_data.connect(self.new_data)
        self.logic.sig_update_remaining_time.connect(self.update_remaining_time_label)
        self.logic.sig_update_remaining_points.connect(self.update_remaining_points_label)
        self.logic.sig_auto_backup.connect(self.auto_backup)
        self.logic.sig_scan_error.connect(self.handle_scan_error)
        self.logic.sig_setup_snapshot.connect(self._on_setup_snapshot)

        
        self.main_window=main_window
        self._followed_panels = []
        self._waiting_catalog = None
        self.finished = False
        self.setter_equipment_info = setter_equipment_info
        self.getter_equipment_info = getter_equipment_info

        self._start_new_scan_after_stop = False
        self._start_cancel_requested = False
        self._artificial_record = None  # of this window's last run; None: no run
        self._shutdown_requested = False
        self._queue_configuration_locked = False
        self._queue_configuration_widget_states = ()
        self._scan_configuration_locked = False
        self._scan_configuration_widget_states = ()
        self._configuration_widget_locks = {}

        self.scan_button.clicked.connect(self._when_scan_button_clicked)
        self.stop_button.clicked.connect(self.when_stop_clicked)
        self.load_button.clicked.connect(self.when_load_clicked)
        self.save_setting_button.clicked.connect(self.when_save_setting_clicked)

        self.scan_button_1.clicked.connect(self._when_scan_button_clicked)
        self.stop_button_1.clicked.connect(self.when_stop_clicked)
        self.pause_button_1.clicked.connect(self.when_pause_clicked)
        self.resume_button_1.clicked.connect(self.when_resume_clicked)
        self.save_plots_button_1.clicked.connect(self.when_save_plots_clicked)
        self.update_plots_button_1.clicked.connect(self.when_update_plots_clicked)

        self.scan_button_2.clicked.connect(self._when_scan_button_clicked)
        self.stop_button_2.clicked.connect(self.when_stop_clicked)
        self.pause_button_2.clicked.connect(self.when_pause_clicked)
        self.resume_button_2.clicked.connect(self.when_resume_clicked)
        self.save_plots_button_2.clicked.connect(self.when_save_plots_clicked)
        self.update_plots_button_2.clicked.connect(self.when_update_plots_clicked)

        self.scan_button_3.clicked.connect(self._when_scan_button_clicked)
        self.stop_button_3.clicked.connect(self.when_stop_clicked)
        self.pause_button_3.clicked.connect(self.when_pause_clicked)
        self.resume_button_3.clicked.connect(self.when_resume_clicked)
        self.save_plots_button_3.clicked.connect(self.when_save_plots_clicked)
        self.update_plots_button_3.clicked.connect(self.when_update_plots_clicked)
        self._levels_lock_checkboxes = (
            self.lock_levels_checkbox_1,
            self.lock_levels_checkbox_2,
            self.lock_levels_checkbox_3,
        )
        for checkbox in self._levels_lock_checkboxes:
            checkbox.toggled.connect(self._apply_levels_lock)

        self.all_level_setting = self._new_level_setting(info)
        # print(equipment_info)
        self.all_plot_setting = AllPlotSetting(level_info=self.all_level_setting.all_level_info)
        self.verticalLayout_2.addWidget(self.all_plot_setting)
        self.graphing_plots = [
            AllPlots(level_info=self.all_level_setting.all_level_info, page_number=i)
            for i in range(3)
        ]
        self.plots1_layout.addWidget(self.graphing_plots[0])
        self.plots2_layout.addWidget(self.graphing_plots[1])
        self.plots3_layout.addWidget(self.graphing_plots[2])
        self._configure_plot_tab_stretch()
        self._apply_levels_lock()

        self.scrollArea.setWidget(self.all_level_setting)
        if info is None:
            self.info = {'name': 'no name',
                         'levels': self.all_level_setting.all_level_info,
                         'data': {},
                         'plots': self.all_plot_setting.info,
                         'comments': '',
                         'scan_log': []}
        else:
            self.info = info
            self.info['name']=name
            self.info.setdefault('comments', '')
            self.info.setdefault('scan_log', [])
            # print(name)

        self._display_log_history = []
        self._current_scan_log = []
        self._run_start_time = None
        self._run_stop_reason = None
        self._run_error_message = None
        # The plain sentence for the message line that goes with it.
        self._run_error_notice = None
        # Output problems logged on the UI thread while a run is finalized.
        self._finish_problems = []
        # Set by the queue while it runs this scan; scan-finished hooks see
        # it as ScanFinished.queue_run (Slack then waits for the queue end).
        self._queue_run = False
        self._finish_context = None
        self._stop_intent_logged = False
        self._finalize_outputs_scheduled = False
        self._outputs_finalized = True
        self._scan_state = "idle"
        self._last_start_error = None
        self._boundary_thread = None
        self._boundary_worker = None
        self._boundary_completion = None
        self._runtime_activity_reservation = None
        self._participating_device_ids = ()
        self.logStatus_textEdit.setReadOnly(True)
        self.logStatus_textEdit.document().setMaximumBlockCount(self.MAX_UI_LOG_LINES)
        self._replace_current_scan_log(self.info.get("scan_log", []))

        self.populate()
        self._connect_array_level_signals()
        self.all_level_setting.sig_info_changed.connect(self.when_all_level_setting_infochanged)
        self.all_plot_setting.sig_info_changed.connect(self.when_all_plot_setting_infochanged)
        self.all_level_setting.sig_info_changed.connect(self.all_plot_setting.set_level_info_slot)
        self.lineEdit.textChanged.connect(self.when_name_changed)
        self.PlotsPerPage.currentTextChanged.connect(self._on_plots_changed)
        self.all_level_setting.sig_info_changed.emit(self.all_level_setting.all_level_info)
        # When Scan is instantiated from an existing info dict (e.g. drag-copy
        # across scan-list areas), rehydrate persisted UI choices.
        self._show_plots_per_page(self.info.get("plots_per_page", None))
        plots_info = self.info.get("plots", None)
        if isinstance(plots_info, dict):
            self.all_plot_setting.update_ui(plots_info)
        terminal_signal = getattr(self.logic, "sig_scan_terminal", None)
        if terminal_signal is not None:
            terminal_signal.connect(self.scan_finished)
        else:
            self.logic.sig_scan_finished.connect(self.scan_finished)
        self._init_questionnaire_tab()

    def _array_catalog(self):
        catalog = getattr(self.main_window, "array_catalog", None)
        return catalog if catalog is not None else EMPTY_CATALOG

    def _new_level_setting(self, info):
        """Build the level editor for ``info`` and keep its plots in step.

        A scan that already holds data keeps its levels exactly as saved (the
        data layout depends on them); the array catalog only applies to later
        edits.  Otherwise fixed array levels are synced on load and the plot
        tokens follow any renumbering.
        """
        has_data = bool(info.get("data"))
        catalog = self._array_catalog()
        level_setting = AllLevelSetting(
            all_level_info=info["levels"],
            setter_equipment_info=self.setter_equipment_info,
            getter_equipment_info=self.getter_equipment_info,
            array_catalog=None if has_data else catalog,
        )
        if has_data:
            level_setting.set_array_catalog(catalog)
        info["levels"] = level_setting.all_level_info
        mapping = level_setting.last_sync_mapping
        if mapping and isinstance(info.get("plots"), dict):
            info["plots"] = remap_plots(info["plots"], mapping, info["levels"])
        return level_setting

    def _connect_array_level_signals(self):
        self.all_level_setting.sig_levels_renumbered.connect(
            self.all_plot_setting.queue_level_remap
        )
        self.all_level_setting.sig_warning.connect(self._on_level_warning)
        self.all_plot_setting.sig_message.connect(self._on_level_warning)

    def _on_level_warning(self, message):
        """A refusal or warning from the level or plot editor."""
        self._notify(message)

    @property
    def last_run_error_notice(self):
        """The plain error sentence of the last run, or None when it had no error."""
        return self._run_error_notice

    @property
    def outputs_finalized(self) -> bool:
        """Return whether restore and output work for the last run is complete."""
        return bool(self._outputs_finalized and not self._finalize_outputs_scheduled)

    @property
    def scan_state(self) -> str:
        """Return the explicit scan-boundary state used by queue/shutdown gates."""
        return self._scan_state

    def _set_scan_state(self, state):
        if state not in {"idle", "preparing", "running", "finalizing"}:
            raise ValueError(f"unknown scan state: {state}")
        self._scan_state = state
        self._follow_panel_changes(state == "running")
        if state == "idle":
            self._show_waiting_catalog()
        # The watchdog follows a scan from "preparing" until it is idle again
        # and logs it when nothing moves for 30 minutes (zcore/watchdog.py).
        key = id(getattr(self, "logic", self))
        if state == "idle":
            watchdog.scan_ended(key)
        else:
            info = getattr(self, "info", None)
            label = info.get("name") if isinstance(info, dict) else None
            watchdog.scan_progress(key, label=label or "scan", state=state)

    def _follow_panel_changes(self, follow):
        """While the scan runs, write every change made on a device panel to
        its log, with the number of points done so far."""
        for signal, slot in self._followed_panels:
            signal.disconnect(slot)
        self._followed_panels = []
        if not follow:
            return
        panels = getattr(self.main_window, "equips", None) or {}
        for name, panel in panels.items():
            signal = getattr(panel, "panel_changed", None)
            if signal is not None:
                slot = partial(self._log_panel_change, name)
                signal.connect(slot)
                self._followed_panels.append((signal, slot))

    def _log_panel_change(self, device, change):
        self._log_info(f"{device} {change} at point {self.logic.completed_points}")

    def _start_boundary_job(self, operation, completion):
        active = self._boundary_thread
        if active is not None and active.isRunning():
            raise RuntimeError("scan boundary worker is already running")

        thread = QtCore.QThread(self)
        worker = _BoundaryWorker(operation)
        worker.moveToThread(thread)
        self._boundary_thread = thread
        self._boundary_worker = worker
        self._boundary_completion = completion
        thread.started.connect(worker.run)
        worker.done.connect(thread.quit)
        worker.done.connect(worker.deleteLater)
        thread.finished.connect(self._boundary_job_finished)
        thread.start()

    @QtCore.pyqtSlot()
    def _boundary_job_finished(self):
        worker = self._boundary_worker
        outcome = None if worker is None else worker.outcome
        completion = self._boundary_completion
        thread = self._boundary_thread
        self._boundary_worker = None
        self._boundary_thread = None
        self._boundary_completion = None
        if thread is not None:
            thread.deleteLater()
        if outcome is None:
            outcome = _BoundaryOutcome(
                error=RuntimeError("scan boundary worker returned no outcome")
            )
        if completion is not None:
            completion(outcome)

    @QtCore.pyqtSlot(bool)
    def set_queue_configuration_locked(self, locked: bool) -> None:
        """Lock configuration controls while this scan is the current queue item."""

        locked = bool(locked)
        if locked == self._queue_configuration_locked:
            return
        widgets = self._configuration_widgets(include_scan_buttons=True)
        self._apply_configuration_widget_lock("queue", widgets, locked)
        self._queue_configuration_locked = locked
        self._queue_configuration_widget_states = (
            tuple((widget, False) for widget in widgets) if locked else ()
        )

    def _configuration_widgets(self, *, include_scan_buttons):
        # The scan name and comments are completion metadata, not executable
        # configuration.  Keep them editable so finalization can capture the
        # operator's latest text, matching the legacy scan workflow.
        # The plots and Save setting do not change the run either.
        widgets = [self.all_level_setting, self.load_button]
        if include_scan_buttons:
            widgets.extend(
                (
                    self.scan_button,
                    self.scan_button_1,
                    self.scan_button_2,
                    self.scan_button_3,
                )
            )
        return tuple(widgets)

    # Tooltip of a control while it is locked; the scan's own lock wins when
    # both apply.  The control's previous tooltip returns with the unlock.
    _LOCK_TOOLTIPS = (
        ("scan", "Locked while the scan runs. Stop it or wait until it ends."),
        (
            "queue",
            "Locked while the queue runs this scan. "
            "Stop the queue or wait until the scan ends.",
        ),
    )

    def _apply_configuration_widget_lock(self, reason, widgets, locked):
        if locked:
            for widget in widgets:
                state = self._configuration_widget_locks.get(widget)
                if state is None:
                    state = [widget.isEnabledTo(self), set(), widget.toolTip()]
                    self._configuration_widget_locks[widget] = state
                state[1].add(reason)
                widget.setEnabled(False)
                self._show_lock_tooltip(widget, state[1])
            return

        for widget, state in tuple(self._configuration_widget_locks.items()):
            reasons = state[1]
            if reason not in reasons:
                continue
            reasons.remove(reason)
            if reasons:
                self._show_lock_tooltip(widget, reasons)
                continue
            widget.setEnabled(state[0])
            widget.setToolTip(state[2])
            del self._configuration_widget_locks[widget]

    def _show_lock_tooltip(self, widget, reasons):
        for reason, tooltip in self._LOCK_TOOLTIPS:
            if reason in reasons:
                widget.setToolTip(tooltip)
                return

    def _set_scan_configuration_locked(self, locked):
        """Seal editable scan inputs across prepare, run, and finalization."""
        locked = bool(locked)
        if locked == self._scan_configuration_locked:
            return
        widgets = self._configuration_widgets(include_scan_buttons=False)
        self._apply_configuration_widget_lock("scan", widgets, locked)
        self._scan_configuration_locked = locked
        self._scan_configuration_widget_states = (
            tuple((widget, False) for widget in widgets) if locked else ()
        )

    def when_save_plots_clicked(self):  # Mohamed Change: April 2025
        self.flush_live_display()
        base = self._next_unique_data_name()
        ppt_text = self.main_window.ppt_path.toPlainText().strip()

        if ppt_text == "":
            file_name, _ = QFileDialog.getSaveFileName(
                self, "Select PPT", f"{base}.pptx", "PPT Files (*.pptx)"
            )
            if not file_name:
                return
        else:
            file_name = os.path.normpath(ppt_text.strip('"'))

        if not file_name.lower().endswith(".pptx"):
            file_name = f"{file_name}.pptx"

        folder = os.path.dirname(file_name)
        if folder and not os.path.exists(folder):
            os.makedirs(folder, exist_ok=True)

        comments_text = self.comments_textEdit.toPlainText().strip()
        save_time = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        non_empty_tabs = []
        try:
            # First slide: always save settings + main window overview.
            overview_title = f"{base}.json - Settings and Main Window"
            overview_text = f"Saved: {save_time}"
            setting_shot = self.settingTab.grab()
            main_window_shot = self.main_window.grab()
            overview_positions = [
                (20, 70, 450, 380),   # settingTab
                (490, 70, 450, 380),  # main_window
            ]

            add_slide_with_qpixmap(
                ppt_path=file_name,
                slide_title=overview_title,
                slide_text=overview_text,
                pixmap_images=[setting_shot, main_window_shot],
                image_positions=overview_positions,
                comments_text=comments_text,
            )

            for tab_index, tab in enumerate([self.Plots1Tab, self.Plots2Tab, self.Plots3Tab], start=1):
                if tab.findChildren((LinePlot, ImagePlot)):
                    non_empty_tabs.append((tab_index, tab))

            for tab_index, tab in non_empty_tabs:
                slide_title = f"{base}.json - Plots Tab {tab_index}"
                slide_text = f"Saved: {save_time}"
                screenshot = tab.grab()

                add_slide_with_qpixmap(
                    ppt_path=file_name,
                    slide_title=slide_title,
                    slide_text=slide_text,
                    pixmap_images=[screenshot],
                    image_positions=[(20, 70, 920, 450)],
                )
        except Exception as exc:
            self._log_error(f"PPT save failed: {type(exc).__name__}: {exc}")
            self._show_message(
                f"The plots were not saved to {os.path.basename(file_name)}: {exc}. "
                "Check the PPT path in the main window.",
                "ERROR",
            )
            return

        self._log_info(
            f"PPT save succeeded: {file_name} "
            f"(1 overview + {len(non_empty_tabs)} plot slide(s))"
        )
        saved_notice = f"Plots saved to {os.path.basename(file_name)}."
        backup_notice = None

        if os.path.exists(r"Z:\\"):
            backup_sub = self._backup_subfolder()
            if backup_sub:
                backup_dir = os.path.join(backup_sub)
                os.makedirs(backup_dir, exist_ok=True)
                backup_target = os.path.join(backup_dir, os.path.basename(file_name))
                try:
                    shutil.copy2(file_name, backup_target)
                    self._log_info(f"PPT backup succeeded: {backup_target}")
                except Exception as exc:
                    self._log_warning(f"PPT backup failed: {type(exc).__name__}: {exc}")
                    backup_notice = "The backup copy could not be written."
            else:
                self._log_warning("PPT backup skipped: backup path is empty.")
                backup_notice = "No backup copy was made: the backup path is empty."
        else:
            self._log_warning("PPT backup skipped: drive Z: not found.")
            backup_notice = "No backup copy was made: drive Z: was not found."
        if backup_notice:
            self._show_message(f"{saved_notice} {backup_notice}", "WARNING")
        else:
            self._show_message(saved_notice)


    def scan_finished(self, _terminal_result=None):
        # Every point is recorded by now; draw them all (hidden pages too)
        # before the plots are captured for the PPT, JSON and Slack.
        self.flush_live_display()
        setup_runtime.release_scan_devices(id(self))
        # The channels keep adding centers to their record: not to this scan.
        self._artificial_record = copy.deepcopy(self._artificial_record)
        status = self._get_finish_status()
        elapsed_seconds = self._get_elapsed_seconds()
        elapsed_str = str(_dt.timedelta(seconds=elapsed_seconds)) if elapsed_seconds is not None else "unknown"
        completed_points = getattr(self.logic, "completed_points", 0)
        total_points = getattr(self.logic, "total_points", 0)
        finish_message = (
            f"Scan finished | status={status} | time_cost={elapsed_str} | "
            f"points={completed_points}/{total_points}"
        )
        if status == "completed":
            self._log_info(finish_message)
        elif status == "error":
            self._log_error(finish_message)
        else:
            self._log_warning(finish_message)
        for line in refused_write_lines(self.logic):
            self._log_warning(line)

        if self._run_error_message:
            self._log_error(f"Error summary: {self._run_error_message}")

        if self._finalize_outputs_scheduled:
            self._log_warning("Scan finalize already scheduled; skipping duplicate finish handling.")
            return

        self._set_scan_state("finalizing")
        self._finalize_outputs_scheduled = True
        QtCore.QTimer.singleShot(0, self._finalize_scan_outputs)

    @staticmethod
    def _capture_png(widget):
        pixmap = widget.grab()
        payload = QtCore.QByteArray()
        buffer = QtCore.QBuffer(payload)
        if not buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
            raise RuntimeError("could not open PNG capture buffer")
        try:
            if not pixmap.save(buffer, "PNG"):
                raise RuntimeError("failed to encode widget capture as PNG")
        finally:
            buffer.close()
        return _CapturedImage(bytes(payload), pixmap.width(), pixmap.height())

    def _build_output_snapshot(self):
        serial = f"{self.main_window.scanlist.serial.value():04d}"
        base = f"{serial}_{self.info.get('name', 'scan')}"
        comments_text = self.comments_textEdit.toPlainText().strip()
        save_time = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        slides = []
        ppt_path = None
        try:
            ppt_text = self.main_window.ppt_path.toPlainText().strip()
            if ppt_text:
                ppt_path = os.path.normpath(ppt_text.strip('"'))
            else:
                ppt_path, _ = QFileDialog.getSaveFileName(
                    self, "Select PPT", f"{base}.pptx", "PPT Files (*.pptx)"
                )
                ppt_path = os.path.normpath(ppt_path) if ppt_path else None
            if ppt_path and not ppt_path.lower().endswith(".pptx"):
                ppt_path = f"{ppt_path}.pptx"

            if ppt_path:
                overview_images = (
                    self._capture_png(self.settingTab),
                    self._capture_png(self.main_window),
                )
                slides.append(
                    _OutputSlide(
                        title=f"{base}.json - Settings and Main Window",
                        text=f"Saved: {save_time}",
                        images=overview_images,
                        positions=((20, 70, 450, 380), (490, 70, 450, 380)),
                        comments=comments_text,
                    )
                )
                for tab_index, tab in enumerate(
                    (self.Plots1Tab, self.Plots2Tab, self.Plots3Tab), start=1
                ):
                    if not tab.findChildren((LinePlot, ImagePlot)):
                        continue
                    slides.append(
                        _OutputSlide(
                            title=f"{base}.json - Plots Tab {tab_index}",
                            text=f"Saved: {save_time}",
                            images=(self._capture_png(tab),),
                            positions=((20, 70, 920, 450),),
                        )
                    )
        except Exception as exc:
            ppt_path = None
            slides = []
            self._log_finish_problem(
                f"PPT capture failed: {type(exc).__name__}: {exc}"
            )

        self.update_alllevel_setting_array()
        self.info["comments"] = self.comments_textEdit.toPlainText()
        self.info["plots_per_page"] = self.PlotsPerPage.currentText()
        self._sync_scan_log_to_info()
        json_payload = stamp_scan_payload(self._with_run_records(copy.deepcopy(self.info)))

        json_name = f"{base}.json"
        json_path = None
        try:
            save_text = self.main_window.save_info_path.toPlainText().strip()
            if save_text:
                json_folder = os.path.normpath(save_text.strip('"'))
                json_path = os.path.join(json_folder, json_name)
            else:
                json_path, _ = QFileDialog.getSaveFileName(
                    self, "Select File to Save", json_name
                )
                json_path = os.path.normpath(json_path) if json_path else None
            if json_path:
                _folder, selected_name = os.path.split(json_path)
                json_name = selected_name or json_name
        except Exception as exc:
            json_path = None
            self._log_finish_problem(
                "Primary JSON path preparation failed; writing recovery JSON: "
                f"{type(exc).__name__}: {exc}"
            )

        data_root = QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.GenericDataLocation
        )
        recovery_dir = (
            os.path.join(data_root, "ZMeter", "recovery") if data_root else ""
        )
        snapshot = _ScanOutputSnapshot(
            ppt_path=ppt_path,
            slides=tuple(slides),
            json_path=json_path,
            json_payload=json_payload,
            json_name=json_name,
            backup_dir=self._backup_subfolder(),
            recovery_dir=recovery_dir,
        )
        return snapshot

    def _restore_and_persist(self, snapshot):
        restore_error = None
        messages = []
        timings = []
        started = time.perf_counter()
        try:
            self.main_window.start_equipments(self._participating_device_ids)
        except Exception as exc:
            restore_error = exc
        timings.append(("device restore", time.perf_counter() - started))

        json_path = None
        if snapshot is not None:
            output_result = _persist_scan_outputs(snapshot)
            messages.extend(output_result.messages)
            timings.extend(output_result.timings)
            json_path = output_result.json_path
        return _OutputJobResult(
            tuple(messages),
            tuple(timings),
            restore_error=restore_error,
            json_path=json_path,
        )

    def _finalize_scan_outputs(self):
        """Capture Qt-owned pixels, then restore devices and persist off-thread."""
        self.flush_live_display()
        self._finish_context = self._capture_finish_context()
        self._finish_problems = []
        snapshot = None
        try:
            snapshot = self._build_output_snapshot()
        except Exception as exc:
            self._log_finish_problem(
                f"Output snapshot failed: {type(exc).__name__}: {exc}"
            )
        self._start_boundary_job(
            lambda: self._restore_and_persist(snapshot),
            lambda outcome: self._complete_scan_finalization(outcome, snapshot),
        )

    def _log_finish_problem(self, message):
        """Log an output problem and keep it for the finish notice."""
        self._log_error(message)
        self._finish_problems.append(("ERROR", message))

    def _show_finish_notice(self, outcome):
        """Show how the run ended and where its data went, as one line."""
        messages = list(self._finish_problems)
        json_path = None
        if isinstance(outcome.value, _OutputJobResult):
            messages.extend(outcome.value.messages)
            json_path = outcome.value.json_path
        status = self._get_finish_status()
        if status == "error":
            level = "ERROR"
        elif any(level != "INFO" for level, _text in messages):
            level = "WARNING"
        else:
            level = "INFO"
        self._show_message(
            finish_notice(status, self._run_error_notice, json_path, messages),
            level,
        )

    def _complete_scan_finalization(self, outcome, snapshot):
        restart_after_finalize = False
        try:
            if outcome.error is not None:
                self._log_finish_problem(
                    "Scan finalization worker failed: "
                    f"{type(outcome.error).__name__}: {outcome.error}"
                )
            elif isinstance(outcome.value, _OutputJobResult):
                result = outcome.value
                for level, message in result.messages:
                    if level == "ERROR":
                        self._log_error(message)
                    elif level == "WARNING":
                        self._log_warning(message)
                    else:
                        self._log_info(message)
                if result.restore_error is not None:
                    self.handle_scan_error(
                        "Equipment restart failed: "
                        f"{type(result.restore_error).__name__}: "
                        f"{result.restore_error}",
                        notice=self._with_run_error(
                            devices_not_restored_notice(result.restore_error)
                        ),
                    )
                if result.json_path:
                    self._on_scan_file_saved(result.json_path)

            json_path = None
            if isinstance(outcome.value, _OutputJobResult):
                json_path = outcome.value.json_path
            if snapshot is not None:
                current_serial = self.main_window.scanlist.serial.value()
                self.main_window.scanlist.serial.setValue(current_serial + 1)
            self._show_finish_notice(outcome)

            # Before outputs_finalized is set, so a queue waiting on it sees
            # this scan's result already handed over.
            self._emit_scan_finished(json_path)

            restart_after_finalize = bool(
                self._start_new_scan_after_stop and not self._shutdown_requested
            )
            self._start_new_scan_after_stop = False
        finally:
            self._finalize_outputs_scheduled = False
            self._outputs_finalized = True
            self._set_scan_state("idle")
            self._set_scan_configuration_locked(False)
            self._release_runtime_activity_reservation()

        if restart_after_finalize:
            try:
                self._start_scan_now()
            except Exception as exc:  # e.g. a channel went away meanwhile
                self._show_message(start_failure_notice(exc), "ERROR")

    def _scan_hooks(self):
        hooks = getattr(self.main_window, "scan_hooks", None)
        if hooks is None or not hooks.has_scan_finished_hooks:
            return None
        return hooks

    def _capture_finish_context(self):
        """Name, numbers and, if a hook wants it, the plot screenshot (UI thread).

        Captured when finalization starts, before the serial is incremented.
        Returns None when no scan-finished hook is registered.  Never raises.
        """
        hooks = self._scan_hooks()
        if hooks is None:
            return None
        try:
            serial = f"{self.main_window.scanlist.serial.value():04d}"
            context = {
                "name": f"{serial}_{self.info.get('name', 'scan')}",
                "elapsed_seconds": self._get_elapsed_seconds(),
                "completed_points": getattr(self.logic, "completed_points", 0),
                "total_points": getattr(self.logic, "total_points", 0),
                "plot_png": None,
            }
        except Exception as exc:
            self._log_warning(
                f"Scan-finished hooks skipped: {type(exc).__name__}: {exc}"
            )
            return None
        if hooks.wants_plot_png(self._log_warning):
            context["plot_png"] = self._capture_plot_png()
        return context

    def _capture_plot_png(self):
        """The plot tabs with plots, side by side as one PNG, or None."""
        try:
            tabs = (self.Plots1Tab, self.Plots2Tab, self.Plots3Tab)
            pages = [
                (tab, area)
                for tab, area in zip(tabs, self.graphing_plots)
                if tab.findChildren((LinePlot, ImagePlot))
            ]
            stack = self.Plots1Tab.parentWidget()
            return plots_png(
                pages,
                (LinePlot, ImagePlot),
                stack.size() if stack is not None else None,
            )
        except Exception as exc:
            self._log_warning(
                f"Plot screenshot for scan-finished hooks failed: "
                f"{type(exc).__name__}: {exc}"
            )
            return None

    def _emit_scan_finished(self, json_path=None):
        """Hand the finished scan to the scan-finished hooks.

        Always clears the finish context and the queue-run mark.  A scan
        "stopped for restart" emits nothing.
        """
        context, self._finish_context = self._finish_context, None
        queue_run, self._queue_run = self._queue_run, False
        hooks = self._scan_hooks()
        if context is None or hooks is None:
            return
        finish = self._get_finish_status()
        if finish == "stopped for restart":
            return
        status = {"completed": "completed", "error": "error"}.get(finish, "stopped")
        event = ScanFinished(
            name=context["name"],
            status=status,
            elapsed_seconds=context["elapsed_seconds"],
            completed_points=context["completed_points"],
            total_points=context["total_points"],
            json_path=json_path,
            error_message=self._run_error_message,
            queue_run=bool(queue_run),
            plot_png=context["plot_png"],
        )
        hooks.emit_scan_finished(event, self._log_warning)

    def _with_run_error(self, notice):
        """``notice`` after the sentence of an earlier error of this run."""
        return " ".join(filter(None, (self._run_error_notice, notice)))

    def handle_scan_error(self, error_message: str, notice=None):
        """Record a run error: log it and show ``notice`` (one plain sentence,
        built from the engine's error text when not given) on the message line."""
        self._run_error_message = error_message
        self._run_error_notice = notice or scan_error_notice(error_message)
        self._log_error(f"Scan error: {error_message}")
        self._show_message(self._run_error_notice, "ERROR")

    def set_setter_equipment_info(self,info):
        self.setter_equipment_info=info
        self.all_level_setting.set_setter_equipment_info(self.setter_equipment_info)

    def set_getter_equipment_info(self, info):
        self.getter_equipment_info = info
        self.all_level_setting.set_getter_equipment_info(self.getter_equipment_info)

    def _show_waiting_catalog(self):
        """The channel list that changed while this scan ran."""
        waiting, self._waiting_catalog = self._waiting_catalog, None
        if waiting is not None:
            self.refresh_catalog(*waiting)

    def refresh_catalog(self, setter_equipment_info, getter_equipment_info):
        """Refresh both scan menus without rewriting the scan definition. The
        menus of a running scan follow when it ends."""
        if self._scan_state != "idle":
            self._waiting_catalog = (setter_equipment_info, getter_equipment_info)
            return
        self.setter_equipment_info = setter_equipment_info
        self.getter_equipment_info = getter_equipment_info
        self.all_level_setting.refresh_catalog_choices(
            setter_equipment_info,
            getter_equipment_info,
        )

    def channel_references(self):
        """Return immutable references from the live level editor model.

        The live ``AllLevelSetting`` model is authoritative while an editor is
        open.  In particular, this avoids reporting the older ``ScanItem.info``
        copy while an edit is still being reflected through Qt signals.
        """
        level_model = getattr(
            getattr(self, "all_level_setting", None),
            "all_level_info",
            self.info.get("levels", {}),
        )
        plot_model = getattr(
            getattr(self, "all_plot_setting", None),
            "info",
            self.info.get("plots", {}),
        )
        return self.channel_references_from_models(level_model, plot_model)

    @classmethod
    def channel_references_from_info(cls, info):
        """Return references retained by a scan template/persisted dictionary."""
        if not isinstance(info, dict):
            return ()
        return cls.channel_references_from_models(
            info.get("levels", {}),
            info.get("plots", {}),
        )

    @classmethod
    def channel_references_from_models(cls, level_model, plot_model):
        references = []

        for level_key, level_info in (level_model or {}).items():
            if not isinstance(level_info, dict):
                continue

            setters = level_info.get("setters", {})
            if isinstance(setters, dict):
                for setter_key, setter_info in setters.items():
                    if not isinstance(setter_info, dict):
                        continue
                    channel = cls._reference_channel(setter_info.get("channel"))
                    if channel is None:
                        continue
                    references.append(
                        ScanChannelReference(
                            kind="setter",
                            access="set",
                            level=str(level_key),
                            channel=channel,
                            path=(
                                f"levels.{level_key}.setters.{setter_key}.channel"
                            ),
                        )
                    )

            getters = level_info.get("getters", ())
            if isinstance(getters, (list, tuple)):
                for getter_index, getter_token in enumerate(getters):
                    channel = cls._reference_channel(getter_token)
                    if channel is None:
                        continue
                    kind = "getter"
                    average_match = _AVERAGE_GETTER_REFERENCE.match(channel)
                    if average_match is not None:
                        kind = "average_getter"
                        channel = average_match.group(2)
                    references.append(
                        ScanChannelReference(
                            kind=kind,
                            access="get",
                            level=str(level_key),
                            channel=channel,
                            path=f"levels.{level_key}.getters[{getter_index}]",
                        )
                    )

            for manual_key in ("manual_set_before", "manual_set_after"):
                manual_sets = level_info.get(manual_key, ())
                if not isinstance(manual_sets, (list, tuple)):
                    continue
                for manual_index, mapping in enumerate(manual_sets):
                    if not isinstance(mapping, dict):
                        continue
                    for channel_name in mapping:
                        channel = cls._reference_channel(channel_name)
                        if channel is None:
                            continue
                        references.append(
                            ScanChannelReference(
                                kind=manual_key,
                                access="set",
                                level=str(level_key),
                                channel=channel,
                                path=(
                                    f"levels.{level_key}.{manual_key}"
                                    f"[{manual_index}]"
                                ),
                            )
                        )

        for plot_kind, plots in (plot_model or {}).items():
            if not isinstance(plots, dict):
                continue
            for plot_key, plot_info in plots.items():
                if not isinstance(plot_info, dict):
                    continue
                for field, token in plot_info.items():
                    token = cls._reference_channel(token)
                    if token is None:
                        continue
                    plot_match = _PLOT_CHANNEL_REFERENCE.match(token)
                    if plot_match is None:
                        continue
                    direction, channel = plot_match.groups()
                    kind = "plot_setter" if direction == "S" else "plot_getter"
                    access = "set" if direction == "S" else "get"
                    average_match = _AVERAGE_GETTER_REFERENCE.match(channel)
                    if average_match is not None:
                        kind = "plot_average_getter"
                        channel = average_match.group(2)
                    references.append(
                        ScanChannelReference(
                            kind=kind,
                            access=access,
                            level=None,
                            channel=channel,
                            path=f"plots.{plot_kind}.{plot_key}.{field}",
                        )
                    )

        return tuple(references)

    @staticmethod
    def _reference_channel(channel):
        if not isinstance(channel, str):
            return None
        channel = channel.strip()
        if channel == "" or channel.lower() in {"none", "void"}:
            return None
        return channel

    def populate(self):
        self.lineEdit.setText(self.info['name'])
        self.comments_textEdit.setPlainText(self.info.get('comments', ''))
        self.setWindowTitle(self.info['name'])

    def _configure_plot_tab_stretch(self):
        """
        Keep the plot region as the vertical stretch owner in each tab.
        This avoids the spacer row consuming extra height when only one plot exists.
        """
        for tab in [self.Plots1Tab, self.Plots2Tab, self.Plots3Tab]:
            layout = tab.layout()
            if layout is None:
                continue
            # Reset first, then assign stretch to the plot container row (index 0).
            for i in range(layout.count()):
                layout.setStretch(i, 0)
            layout.setStretch(0, 1)

    def _focus_plot_tab_1_for_scan_start(self, maximize=False):
        if maximize:
            self.showMaximized()
        if hasattr(self, "ScanTab") and hasattr(self, "Plots1Tab"):
            self.ScanTab.setCurrentWidget(self.Plots1Tab)

    def _timestamp_now(self) -> str:
        return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _sync_scan_log_to_info(self):
        self.info["scan_log"] = list(self._current_scan_log)

    def _replace_current_scan_log(self, lines):
        normalized = []
        for line in lines or []:
            if line is None:
                continue
            text = str(line).rstrip("\r\n")
            if text == "":
                continue
            normalized.append(text)
        self._current_scan_log = normalized
        self._sync_scan_log_to_info()

    def _append_log_entry(
        self,
        message: str,
        *,
        level="INFO",
        include_timestamp=True,
        persist_current_run=True,
    ):
        level_text = str(level).upper()
        if level_text not in {"INFO", "WARNING", "ERROR"}:
            level_text = "INFO"

        if include_timestamp:
            line = f"[{self._timestamp_now()}] [{level_text}] {message}"
        else:
            line = str(message).rstrip("\r\n")
        if line == "":
            return

        self._display_log_history.append(line)
        self.logStatus_textEdit.append(line)

        if persist_current_run:
            self._current_scan_log.append(line)
            self._sync_scan_log_to_info()

    def _log_info(self, message: str, *, persist_current_run=True):
        self._append_log_entry(message, level="INFO", persist_current_run=persist_current_run)

    def _log_warning(self, message: str, *, persist_current_run=True):
        self._append_log_entry(message, level="WARNING", persist_current_run=persist_current_run)

    def _log_error(self, message: str, *, persist_current_run=True):
        self._append_log_entry(message, level="ERROR", persist_current_run=persist_current_run)

    def _show_message(self, message, level="INFO"):
        """Show one plain sentence on the message line (visible on every tab)."""
        self.message_line.show_message(message, level)

    def _notify(self, message, level="WARNING"):
        """A refusal or notice with no log line of its own: show it on the
        message line and keep it in the log box (not in the saved run log)."""
        self._show_message(message, level)
        self._append_log_entry(message, level=level, persist_current_run=False)

    def _start_new_scan_log_session(self):
        self._current_scan_log = []
        self._sync_scan_log_to_info()
        self._run_start_time = _dt.datetime.now()
        self._run_stop_reason = None
        self._run_error_message = None
        self._run_error_notice = None
        self._stop_intent_logged = False

    def _mark_stop_reason(self, reason: str):
        if self._run_stop_reason is None:
            self._run_stop_reason = reason

    def _build_start_summary(self) -> str:
        level_count = len(getattr(self.logic, "level_target_counts", []))
        points_per_level = list(getattr(self.logic, "level_target_counts", []))
        total_points = int(getattr(self.logic, "total_points", 0))
        setter_counts = [len(setters) for setters in getattr(self.logic, "level_setters", [])]

        getter_counts = []
        for getters in getattr(self.logic, "level_getters", []):
            if len(getters) == 1 and getters[0] == "none":
                getter_counts.append(0)
            else:
                getter_counts.append(len(getters))

        summary = (
            f"Start summary | name={self.info.get('name', 'no name')} | levels={level_count} | "
            f"points_per_level={points_per_level} | total_points={total_points} | "
            f"setters_per_level={setter_counts} | getters_per_level={getter_counts}"
        )
        fixed_levels = int(getattr(self.logic, "fixed_level_count", 0) or 0)
        if fixed_levels:
            arrays = array_channels(self.info.get("levels", {}))
            shape = tuple(getattr(self.logic, "array_block_shape", ()) or ())
            summary += (
                f" | fixed_levels={fixed_levels} | array_getters={arrays} | "
                f"array_shape={list(shape)} (one read per point; total_points counts user levels)"
            )
        return summary

    def _get_elapsed_seconds(self):
        if self._run_start_time is not None:
            return max(0, int((_dt.datetime.now() - self._run_start_time).total_seconds()))
        elapsed = getattr(self.logic, "elapsed_time", None)
        if elapsed is None:
            return None
        return max(0, int(elapsed))

    def _get_finish_status(self) -> str:
        if self._run_error_message:
            return "error"
        if self._run_stop_reason == "restart_requested":
            return "stopped for restart"
        if self._run_stop_reason == "user_stop":
            return "stopped by user"
        return "completed"

    def emit(self):
        self.sig_info_changed.emit(self.info)

    def when_name_changed(self):
        self.info['name'] = self.lineEdit.text()
        self.setWindowTitle(self.info['name'])
        self.sig_info_changed.emit(self.info)

    def when_all_level_setting_infochanged(self, info):
        self.info['levels'] = info
        self.all_plot_setting.set_level_info(info)
        for gp in self.graphing_plots:
            gp.set_level_info(info)

    def when_all_plot_setting_infochanged(self, plot_setting_info):
        info = plot_setting_info
        self.info['plots'] = info

        for gp in self.graphing_plots:
            gp.receive_plot_info(plot_setting_info)
        self.sig_info_changed.emit(self.info)
        self._on_plots_changed()

    def _on_plots_changed(self, *_args):
        """The plots or their number per page changed. A running scan shows
        them at once; without a run they follow at the next start or with
        Update Plots."""
        if self._scan_state == "running":
            self._live_rebuild_timer.start(0)
        hidden = self._hidden_plots_notice()
        if hidden:
            self._show_message(hidden, "WARNING")

    def _rebuild_live_plots(self):
        """Build the plots of the running scan again, with the points measured
        so far."""
        for gp in self.graphing_plots:
            gp.update_plots()
            if self._live_point is not None:
                data, indices = self._live_point
                for w in gp.plot_widgets():
                    w.show_recorded(data, indices, self.logic.fixed_level_count)
                    w.needs_redraw = True
        self._schedule_live_redraw()

    def set_main_window(self, mainwindow):
        self.main_window = mainwindow
        self.logic.channels = _channel_service(mainwindow)

    def _resolve_participating_device_ids(self):
        """Resolve the physical devices used by the current executable scan model."""
        service = _channel_service(self.main_window)
        if service is None:
            return ()
        selected = set()
        for reference in self.channel_references():
            if reference.kind.startswith("plot_"):
                continue
            selected.update(spec.id.device for spec in service.physical_channels(reference.channel))
        return tuple(device for device in service.devices() if device in selected)

    def _capture_participating_device_ids(self):
        device_ids = self._resolve_participating_device_ids()
        self._participating_device_ids = device_ids
        self.logic.participating_device_ids = device_ids
        return device_ids

    def _start_scan_now(self):
        """Accept a fresh scan and prepare its devices without blocking Qt."""
        if self._shutdown_requested:
            self._start_new_scan_after_stop = False
            self._notify(self._START_SEALED)
            return False
        if self._scan_state != "idle":
            self._notify(
                "Not started: a scan is already in progress in this window. "
                "Stop it or wait until it ends."
            )
            return False

        self._require_resolved_channels()
        self._acquire_runtime_activity_reservation()
        try:
            self._last_start_error = None
            self._live_point = None
            self._start_cancel_requested = False
            # Re-read array getter shapes and axes (read mode or centre
            # wavelength may have changed since the levels were edited).
            self.all_level_setting.sync_fixed_levels(refresh=True)
            self._set_scan_state("preparing")
            self._outputs_finalized = False
            self._set_scan_configuration_locked(True)
            if hasattr(self, "unique_data_name"):
                del self.unique_data_name

            self._focus_plot_tab_1_for_scan_start(maximize=False)
            self._start_new_scan_log_session()

            device_ids = self._capture_participating_device_ids()
            self.update_alllevel_setting_array()
            scan_config = {"levels": copy.deepcopy(self.info["levels"])}
            unchecked = self._warn_channels_without_scan_limit(scan_config["levels"])
            if unchecked:
                self._show_message(
                    f"No scan range is set for {', '.join(unchecked)}, so the "
                    "values written there are not range-checked. Set one in the "
                    "Scan Range window if a limit is needed.",
                    "WARNING",
                )
            self._start_boundary_job(
                lambda: self._prepare_devices(device_ids, scan_config),
                self._complete_scan_preparation,
            )
            return True
        except Exception:
            self._set_scan_state("idle")
            self._outputs_finalized = True
            self._set_scan_configuration_locked(False)
            self._release_runtime_activity_reservation()
            raise

    def _require_resolved_channels(self):
        """Refuse a start with a channel that does not exist now (switched
        off, renamed or deleted since it was chosen)."""
        if self.logic.channels is None:
            return
        missing = find_unresolved(
            {"levels": self.all_level_setting.all_level_info},
            catalog_names(self.setter_equipment_info),
            catalog_names(self.getter_equipment_info),
        )
        if missing:
            names = "; ".join(f"{use.channel} ({use.place})" for use in missing)
            raise RuntimeError(
                f"not available now: {names}. Choose other channels, or switch these on again"
            )

    # Written channel references: level setters and manual sets (not plots).
    _WRITTEN_REFERENCE_KINDS = ("setter", "manual_set_before", "manual_set_after")

    def _warn_channels_without_scan_limit(self, levels):
        """Log once which written channels have no scan limit, the ones behind
        artificial and compensated channels included.  Never raises.

        Warning only: writes are unchanged and the scan starts as usual.
        The owner decided on 2026-12-23 that this stays a warning for good;
        a missing scan limit never refuses a start.
        Returns the channels without a scan limit.
        """
        service = _channel_service(self.main_window)
        if service is None:
            return []
        try:
            written = [
                reference.channel
                for reference in self.channel_references_from_models(levels, {})
                if reference.kind in self._WRITTEN_REFERENCE_KINDS
            ]
            missing = service.channels_without_scan_limit(written)
        except Exception as exc:
            self._log_warning(
                f"[ScanRange] Scan-limit check failed: {type(exc).__name__}: {exc}"
            )
            return []
        if missing:
            self._log_warning(
                f"[ScanRange] No scan limit for {', '.join(missing)}; "
                "these writes are not range-checked."
            )
        return missing

    def _prepare_devices(self, device_ids, scan_config):
        phase = "device"
        device_elapsed = 0.0
        data_elapsed = 0.0
        started = time.perf_counter()
        try:
            self.main_window.stop_equipments_for_scanning(device_ids)
            device_elapsed = time.perf_counter() - started
            phase = "data"
            started = time.perf_counter()
            self.logic.initialize_scan_data(scan_config)
            data_elapsed = time.perf_counter() - started
            return _PrepareJobResult(
                device_elapsed,
                data_elapsed=data_elapsed,
            )
        except Exception as exc:
            if phase == "device":
                device_elapsed = time.perf_counter() - started
            else:
                data_elapsed = time.perf_counter() - started
            restore_error = None
            try:
                self.main_window.start_equipments(device_ids)
            except Exception as rollback_exc:
                restore_error = rollback_exc
            return _PrepareJobResult(
                device_elapsed,
                data_elapsed=data_elapsed,
                error=exc,
                restore_error=restore_error,
            )

    def _complete_scan_preparation(self, outcome):
        if outcome.error is not None:
            self._fail_preparation(outcome.error)
            return
        result = outcome.value
        if not isinstance(result, _PrepareJobResult):
            self._fail_preparation(
                RuntimeError("device preparation returned an invalid result")
            )
            return
        if result.error is not None:
            if result.restore_error is not None:
                self._log_error(
                    "Preparation rollback failed: "
                    f"{type(result.restore_error).__name__}: {result.restore_error}"
                )
            self._fail_preparation(result.error)
            if result.restore_error is not None:
                self._show_message(
                    self._with_run_error(
                        devices_not_restored_notice(result.restore_error)
                    ),
                    "ERROR",
                )
            return
        if self._shutdown_requested or self._start_cancel_requested:
            self._begin_start_rollback(
                RuntimeError(
                    "scan start canceled before execution"
                    if self._start_cancel_requested
                    else "scan start canceled because shutdown is in progress"
                )
            )
            return

        try:
            self.logic.reset_flags()
            self.logic.go_scan = True
            self._prepare_setup_capture(self._participating_device_ids)
            compensation_lines = self._begin_shift_compensation_record()
            self._begin_artificial_record()
            self.update_all_plots()
            self._set_scan_state("running")
            self.logic.start()
            self._log_info("Scan started.")
            self._log_info(self._build_start_summary())
            for line in compensation_lines:
                self._log_info(line)
        except Exception as exc:
            self._begin_start_rollback(exc)

    def _fail_preparation(self, error):
        self._last_start_error = error
        self.handle_scan_error(
            f"Scan preparation failed: {type(error).__name__}: {error}",
            notice=start_failure_notice(error),
        )
        self._set_scan_state("idle")
        self._outputs_finalized = True
        self._set_scan_configuration_locked(False)
        self._release_runtime_activity_reservation()

    def _begin_start_rollback(self, error):
        self._last_start_error = error
        setup_runtime.release_scan_devices(id(self))
        if self._start_cancel_requested:
            notice = "Scan start cancelled. Nothing was measured or saved."
        elif self._shutdown_requested:
            notice = (
                "Scan start cancelled because ZMeter is closing. "
                "Nothing was measured or saved."
            )
        else:
            notice = start_failure_notice(error)
        self.handle_scan_error(
            f"Scan start failed: {type(error).__name__}: {error}",
            notice=notice,
        )
        self._set_scan_state("finalizing")
        self._start_boundary_job(
            lambda: self._restore_after_start_failure(),
            self._complete_start_rollback,
        )

    def _restore_after_start_failure(self):
        started = time.perf_counter()
        self.main_window.start_equipments(self._participating_device_ids)
        return time.perf_counter() - started

    def _complete_start_rollback(self, outcome):
        try:
            if outcome.error is not None:
                self._log_error(
                    "Scan start rollback failed: "
                    f"{type(outcome.error).__name__}: {outcome.error}"
                )
                self._show_message(
                    self._with_run_error(devices_not_restored_notice(outcome.error)),
                    "ERROR",
                )
        finally:
            self._set_scan_state("idle")
            self._outputs_finalized = True
            self._set_scan_configuration_locked(False)
            self._release_runtime_activity_reservation()

    def _acquire_runtime_activity_reservation(self):
        if self._runtime_activity_reservation is not None:
            raise RuntimeError("scan runtime activity is already reserved")
        reserve = getattr(self.main_window, "reserve_runtime_activity", None)
        if callable(reserve):
            name = str(self.lineEdit.text() or self.info.get("name", "scan"))
            self._runtime_activity_reservation = reserve("scan", name)

    def _release_runtime_activity_reservation(self):
        reservation = self._runtime_activity_reservation
        self._runtime_activity_reservation = None
        if reservation is not None:
            reservation.release()

    def _request_logic_stop(self):
        """Request a clean stop from ScanLogic, including paused state."""
        force_stop_error = None
        try:
            self.main_window.force_stop_equipments(
                self._participating_device_ids
            )
        except Exception as exc:
            # Always tell ScanLogic to stop even when a device's best-effort
            # force-stop callback reports a failure.
            force_stop_error = exc

        if hasattr(self.logic, "request_stop"):
            self.logic.request_stop()
        else:
            self.logic.received_stop = True
            if hasattr(self.logic, "received_pause"):
                self.logic.received_pause = False

        self.logic.stop_scan = True
        if force_stop_error is not None:
            raise force_stop_error

    _START_SEALED = "Not started: ZMeter is closing."
    _RESTART_AFTER_SAVING = (
        "The last run is still being saved; the scan starts again by itself "
        "when that is done. Stop cancels this."
    )

    def when_stop_clicked(self):
        restart_was_waiting = self._start_new_scan_after_stop
        self._start_new_scan_after_stop = False

        if self._scan_state == "preparing":
            self._start_cancel_requested = True
            self._mark_stop_reason("user_stop")
            self._log_warning("Stop requested while scan preparation is running.")
            self._show_message(
                "Cancelling the scan start; nothing will be measured or saved.",
                "WARNING",
            )
            return

        # Do nothing when no scan thread is active; this avoids accidental save flows.
        if not self.logic.isRunning():
            if restart_was_waiting:
                self._notify("The scan will not start again: the waiting restart is cancelled.")
            elif self._scan_state == "idle":
                self._notify("No scan is running in this window, so there is nothing to stop.")
            else:
                self._notify("The scan has already ended and is being saved; there is nothing to stop.")
            return

        self._mark_stop_reason("user_stop")
        if not self._stop_intent_logged:
            self._log_warning("Stop requested by user.")
            self._stop_intent_logged = True
        self._show_message(
            "Stopping after the current step; the data so far will be saved.",
            "WARNING",
        )
        self._request_logic_stop()

    def _when_scan_button_clicked(self):
        """A Scan button was clicked: a start that fails says why on the
        message line instead of failing without a sign."""
        was_idle = self._scan_state == "idle"
        if was_idle and not self._shutdown_requested and not self._confirm_skipped_points():
            self._notify("Not started: the scan was cancelled.")
            return
        try:
            self.when_scan_clicked()
        except Exception as exc:
            if was_idle:
                self._log_error(
                    f"Scan start failed: {type(exc).__name__}: {exc}",
                    persist_current_run=False,
                )
                self._show_message(start_failure_notice(exc), "ERROR")
                return
            # The click came during a run: the run was told to stop, but a
            # device reported a problem with its stop call.
            self._log_error(f"Stop before restart failed: {type(exc).__name__}: {exc}")
            self._show_message(
                "The run is stopping and will be saved, but a device reported a "
                f"problem when it was told to stop: {exc}. The scan will not start "
                "again by itself.",
                "ERROR",
            )

    def skipped_point_lines(self):
        """One line per swept channel with points outside its limits (they
        will be measured as NaN). A failed count is logged and never stops a
        start."""
        service = self.logic.channels
        if service is None:
            return []
        try:
            self.update_alllevel_setting_array()
            levels = self.info["levels"]
            counts = count_skipped_points(
                service,
                [
                    (
                        [setter["channel"] for setter in level["setters"].values()],
                        level["setting_array"],
                    )
                    for level in (levels[f"level{index}"] for index in range(len(levels)))
                ],
            )
        except Exception as exc:
            self._log_warning(
                f"The points outside the limits were not counted: {type(exc).__name__}: {exc}",
                persist_current_run=False,
            )
            return []
        return [count.text() for count in counts]

    def _confirm_skipped_points(self) -> bool:
        lines = self.skipped_point_lines()
        return not lines or ask_run_anyway(self, "Scan points outside limits", lines)

    def when_scan_clicked(self):
        if self._shutdown_requested:
            self._start_new_scan_after_stop = False
            self._notify(self._START_SEALED)
            return False

        if self._scan_state == "preparing":
            self._log_warning("Scan start ignored: device preparation is still running.")
            self._show_message(
                "The scan is already starting; this click was ignored. "
                "Wait, or click Stop to cancel the start.",
                "WARNING",
            )
            return False
        if self._scan_state == "finalizing":
            self._start_new_scan_after_stop = True
            self._log_info("Scan restart queued until finalization completes.")
            self._show_message(self._RESTART_AFTER_SAVING)
            return False
        if self._scan_state == "running" and not self.logic.isRunning():
            self._start_new_scan_after_stop = True
            self._log_info("Scan restart queued while completion is being delivered.")
            self._show_message(self._RESTART_AFTER_SAVING)
            return False

        # If a scan is already running (paused or not), stop it first.
        # scan_finished() will save current data, then we start a fresh scan.
        if self.logic.isRunning():
            self._mark_stop_reason("restart_requested")
            if not self._stop_intent_logged:
                self._log_warning(
                    "Scan button clicked during active run; requesting stop before restart."
                )
                self._stop_intent_logged = True
            self._show_message(
                "Scan clicked during a run: this run stops after the current step "
                "and is saved, then the scan starts again. Click Stop to cancel "
                "the restart.",
                "WARNING",
            )
            self._request_logic_stop()
            self._start_new_scan_after_stop = True
            return False

        self._start_new_scan_after_stop = False
        # A fresh start: the previous notice no longer applies.
        self.message_line.clear_message()
        return self._start_scan_now()

    def when_pause_clicked(self):
        """Pause the running scan thread (no-op if not running)."""
        if not self.logic.isRunning():
            self._notify("No scan is running in this window, so there is nothing to pause.")
            return

        self._log_info("Pause requested.")
        self._show_message(
            "Pausing after the current step. The settings stay locked; "
            "click Resume to go on or Stop to end the scan."
        )

        # Preferred: use ScanLogic pause API if you added it
        if hasattr(self.logic, "request_pause"):
            self.logic.request_pause()
        else:
            # Fallback: direct flag
            self.logic.received_pause = True

    def when_resume_clicked(self):
        """Resume a paused scan (no-op if not running)."""
        if not self.logic.isRunning():
            self._notify("No scan is running in this window, so there is nothing to resume.")
            return

        self._log_info("Resume requested.")
        self._show_message("The scan goes on.")

        if hasattr(self.logic, "request_resume"):
            self.logic.request_resume()
        else:
            self.logic.received_pause = False
            # If you used a QWaitCondition in ScanLogic, you'd also need wakeAll()
            # but without that infrastructure, this fallback only works if your loop polls the flag.

    def start_scan(self):
        """Compatibility entry point for the staged non-blocking start flow."""
        return self._start_scan_now()
    
    def update_alllevel_setting_array(self):
        self.all_level_setting.update_all_setting_array()


    def update_all_plots(self):
        """Call AllPlots.update_plots() for every page."""
        self.update_alllevel_setting_array()
        for gp in self.graphing_plots:
            gp.update_plots()

    def _hidden_plots_notice(self):
        """A sentence when more plots are set than the plot tabs can show."""
        plots = self.info.get("plots") if isinstance(self.info, dict) else None
        if not isinstance(plots, dict):
            return None
        total = sum(len(plots.get(key) or {}) for key in ("line_plots", "image_plots"))
        layout = self.PlotsPerPage.currentText()
        rows, _, columns = layout.partition("x")
        try:
            shown = len(self.graphing_plots) * int(rows) * int(columns)
        except ValueError:
            return None
        if total <= shown:
            return None
        return (
            f"Only the first {shown} of {total} plots are shown "
            f"({len(self.graphing_plots)} tabs of {layout}). "
            "Choose more plots per page to see the others."
        )

    def when_update_plots_clicked(self):
        """Update Plots button: rebuild the plots and say what that hides."""
        if self.logic.isRunning():
            self._rebuild_live_plots()
        else:
            self.update_all_plots()
        hidden = self._hidden_plots_notice()
        if hidden:
            self._show_message(hidden, "WARNING")

    def new_data(self,info):
        """Record a new point in the live plots; the redraw timer draws it."""
        emit_metadata = None
        if isinstance(info, (list, tuple)) and len(info) >= 3:
            new_data, current_target_index, emit_metadata = info[0], info[1], info[2]
        else:
            new_data, current_target_index = info

        self.info['data']=new_data
        self._live_point = (new_data, current_target_index)

        source_level = None
        changed_getter_indices = None
        phase = None
        fixed_levels = 0
        if isinstance(emit_metadata, dict):
            phase = emit_metadata.get("phase")
            fixed_levels = int(emit_metadata.get("fixed_levels", 0) or 0)
            source_level = emit_metadata.get("source_level")
            changed_getter_indices = emit_metadata.get("changed_getter_indices")
            if changed_getter_indices is not None:
                changed_getter_indices = set(changed_getter_indices)

        def should_update_plot(plot_widget):
            if source_level is None or changed_getter_indices is None:
                return True
            getter_level = getattr(plot_widget, "getter_level_number", None)
            getter_index = getattr(plot_widget, "getter_number", None)
            if getter_level is None or getter_index is None:
                return True
            return getter_level == source_level and getter_index in changed_getter_indices

        if phase == "block":
            # One array read filled the fixed levels: record whole rows or
            # frames; the redraw timer draws them.
            for gp in self.graphing_plots:
                for w in gp.plot_widgets():
                    if should_update_plot(w):
                        w.update_block(new_data, current_target_index, fixed_levels)
            self._schedule_live_redraw()
            return

        for gp in self.graphing_plots:
            for w in gp.plot_widgets():
                if not should_update_plot(w):
                    continue
                if isinstance(w, LinePlot):
                    w.data = new_data
                    w.record_point(current_target_index)
                else:
                    w.record_point(new_data, current_target_index)
        self._schedule_live_redraw()

    def _schedule_live_redraw(self):
        if not self._live_redraw_timer.isActive():
            self._live_redraw_timer.start()

    def _on_live_redraw_timer(self):
        if not self.flush_live_display(include_hidden=False):
            self._live_redraw_timer.stop()

    def flush_live_display(self, *, include_hidden=True):
        """Draw every recorded point and the latest progress text now.

        Returns True while plots on hidden pages still wait for a redraw.
        Called with ``include_hidden=True`` before plots are captured or
        saved, so screenshots always show all recorded data.
        """
        for label, text in self._pending_progress_text.items():
            label.setText(text)
        self._pending_progress_text.clear()
        still_pending = False
        for gp in self.graphing_plots:
            if gp.redraw_pending(include_hidden=include_hidden):
                still_pending = True
        return still_pending

    def _apply_levels_lock(self, _checked=None):
        """Each plot tab's "Lock color levels" box controls the images on that tab."""
        for checkbox, gp in zip(self._levels_lock_checkboxes, self.graphing_plots):
            gp.set_levels_locked(checkbox.isChecked())

    def _backup_subfolder(self) -> str:
        """
        Return the text inside the “backup_path” box (trimmed), whatever
        type it is: QPlainTextEdit, QLineEdit, or a plain string attribute.
        """
        widget = getattr(self.main_window, "backup_path", None)
        if widget is None:
            widget = getattr(self.main_window, "backup_Path", None)
        if widget is None:
            return ""                                # not found

        # Qt widgets
        if callable(getattr(widget, "toPlainText", None)):
            return widget.toPlainText().strip()
        if callable(getattr(widget, "text", None)):
            return widget.text().strip()

        # already a string
        return str(widget).strip()

    def _next_unique_data_name(self) -> str:
        """
        Return a base-name (no extension) that is unique in the folder
        chosen in the 'save_info_path' text box. We remember the first
        value we hand out during this session so both Save and Save-Plots
        use the *same* name.
        """
        if hasattr(self, "unique_data_name"):
            return self.unique_data_name           # already decided

        serial = f'{self.main_window.scanlist.serial.value():04d}'
        base   = f"{serial}_{self.info['name']}"

        folder_txt = self.main_window.save_info_path.toPlainText().strip()
        folder     = os.path.normpath(folder_txt) if folder_txt else os.getcwd()
        os.makedirs(folder, exist_ok=True)

        candidate = base
        count = 1
        while os.path.exists(os.path.join(folder, f"{candidate}.json")):
            candidate = f"{base}_{count}"
            count    += 1

        self.unique_data_name = candidate          # remember for later
        return candidate

    def when_save_clicked(self):
        class CustomEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, np.ndarray):
                    return obj.tolist()
                elif isinstance(obj, float) and np.isnan(obj):
                    return "NaN"
                return super().default(obj)

        def write_json_snapshot(path):
            self._sync_scan_log_to_info()
            with open(path, "w", encoding="utf-8") as json_file:
                json.dump(
                    stamp_scan_payload(self._with_run_records(dict(self.info))),
                    json_file,
                    cls=CustomEncoder,
                    separators=(",", ":"),
                )

        def write_recovery_snapshot(original_name):
            temporary_path = None
            try:
                data_root = QtCore.QStandardPaths.writableLocation(
                    QtCore.QStandardPaths.StandardLocation.GenericDataLocation
                )
                if not data_root:
                    raise OSError("platform-local application-data directory is unavailable")
                recovery_dir = os.path.join(data_root, "ZMeter", "recovery")
                os.makedirs(recovery_dir, exist_ok=True)

                safe_name = re.sub(
                    r"[^A-Za-z0-9._-]+",
                    "_",
                    str(original_name or self.info.get("name", "scan")),
                ).strip("._") or "scan.json"
                if not safe_name.lower().endswith(".json"):
                    safe_name = f"{safe_name}.json"
                timestamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                stem = f"recovery_{timestamp}_{safe_name}"
                recovery_path = os.path.join(recovery_dir, stem)
                count = 1
                while os.path.exists(recovery_path):
                    name_part, extension = os.path.splitext(stem)
                    recovery_path = os.path.join(
                        recovery_dir, f"{name_part}_{count}{extension}"
                    )
                    count += 1

                temporary_path = f"{recovery_path}.{os.getpid()}.tmp"
                write_json_snapshot(temporary_path)
                os.replace(temporary_path, recovery_path)
                self._log_warning(f"Recovery JSON saved: {recovery_path}")
                return recovery_path
            except Exception as recovery_error:
                if temporary_path and os.path.exists(temporary_path):
                    try:
                        os.remove(temporary_path)
                    except OSError:
                        pass
                self._log_error(
                    "Recovery JSON save failed: "
                    f"{type(recovery_error).__name__}: {recovery_error}"
                )
                return None

        self.update_alllevel_setting_array()
        self.info["comments"] = self.comments_textEdit.toPlainText()
        self.info["plots_per_page"] = self.PlotsPerPage.currentText()
        self._sync_scan_log_to_info()

        text = self.main_window.save_info_path.toPlainText().strip()
        base_name = f"{self.info.get('name', 'scan')}.json"
        try:
            base_name = self._next_unique_data_name() + ".json"
            self.name = base_name

            if not text:
                fileName, _ = QFileDialog.getSaveFileName(
                    self, "Select File to Save", self.name
                )
                if not fileName:
                    self._log_warning(
                        "Manual save canceled by user; writing recovery JSON."
                    )
                    write_recovery_snapshot(base_name)
                    return
                folder, file = os.path.split(fileName)
                base_name = file
            else:
                folder = os.path.normpath(text.strip('"'))
                os.makedirs(folder, exist_ok=True)
                fileName = os.path.join(folder, base_name)

            count = 1
            while os.path.exists(fileName):
                name_part, ext = os.path.splitext(base_name)
                fileName = os.path.join(folder, f"{name_part}_{count}{ext}")
                count += 1
        except Exception as error:
            self._log_error(
                f"Manual save preparation failed: {type(error).__name__}: {error}"
            )
            write_recovery_snapshot(base_name)
            return

        try:
            write_json_snapshot(fileName)
            self._log_info(f"Manual save succeeded: {fileName}")
            self._on_scan_file_saved(fileName)

            if os.path.exists(r"Z:\\"):
                backup_sub = self._backup_subfolder()
                if backup_sub:
                    backup_dir = os.path.join(backup_sub)
                    os.makedirs(backup_dir, exist_ok=True)
                    backup_target = os.path.join(backup_dir, os.path.basename(fileName))
                    try:
                        shutil.copy2(fileName, backup_target)
                        self._log_info(f"JSON backup succeeded: {backup_target}")
                    except Exception as exc:
                        self._log_warning(
                            f"JSON backup failed: {type(exc).__name__}: {exc}"
                        )
                else:
                    self._log_warning("JSON backup skipped: backup path is empty.")
            else:
                self._log_warning("JSON backup skipped: drive Z: not found.")
        except Exception as e:
            self._log_error(f"Manual save failed: {type(e).__name__}: {e}")
            write_recovery_snapshot(base_name)

    def setting_payload(self):
        """This scan's configuration without data, as Save setting writes it."""
        self.update_alllevel_setting_array()
        self.info["comments"] = self.comments_textEdit.toPlainText()
        self.info["plots_per_page"] = self.PlotsPerPage.currentText()
        self._sync_questionnaire_to_info()
        return scan_setting_payload(self.info)

    def when_save_setting_clicked(self):
        """Save the scan configuration, without data, to a file the operator picks."""
        payload = stamp_recipe(self.setting_payload())

        default_name = f"{SCAN_SETTING_PREFIX}{self.info.get('name') or 'scan'}.json"
        fileName, _ = QFileDialog.getSaveFileName(
            self,
            "Save Scan Setting",
            os.path.join(data_folder(self.main_window), default_name),
            "JSON Files (*.json);;All Files (*)",
        )
        if not fileName:
            self._log_warning("Setting save canceled by user.", persist_current_run=False)
            return None
        if not os.path.splitext(fileName)[1]:
            fileName += ".json"

        temporary_path = f"{fileName}.{os.getpid()}.tmp"
        try:
            _write_json_payload(temporary_path, payload)
            os.replace(temporary_path, fileName)
        except Exception as exc:
            if os.path.exists(temporary_path):
                try:
                    os.remove(temporary_path)
                except OSError:
                    pass
            self._log_error(
                f"Setting save failed: {type(exc).__name__}: {exc}",
                persist_current_run=False,
            )
            self._show_message(
                f"The setting was not saved to {os.path.basename(fileName)}: {exc}. "
                "Choose another folder or file name.",
                "ERROR",
            )
            return None
        self._log_info(f"Scan setting saved: {fileName}", persist_current_run=False)
        self._show_message(f"Scan setting saved as {os.path.basename(fileName)}.")
        return fileName

    def when_load_clicked(self):
        default_dir = self.main_window.save_info_path.toPlainText()
        fileName, _ = QFileDialog.getOpenFileName(
            self,
            "Open File",
            default_dir,
            "JSON Files (*.json);;All Files (*)",
        )
        if not fileName:
            self._log_warning("Load canceled by user.", persist_current_run=False)
            return

        notes = []
        try:
            loaded_info = read_scan_file(fileName, notes)
        except Exception as e:
            self._log_error(
                f"Load failed: {type(e).__name__}: {e}",
                persist_current_run=False,
            )
            self._show_message(load_failure_notice(fileName, e), "ERROR")
            return
        # Refuse a file that is not a scan before anything in the window
        # is replaced.
        problem = scan_file_problem(loaded_info)
        if problem:
            self._notify(
                f"Cannot load '{os.path.basename(fileName)}': {problem}. "
                "Nothing in this window was changed.",
                "ERROR",
            )
            return
        try:
            self.load_info(loaded_info, fileName)
            for note in notes:
                self._log_warning(note, persist_current_run=False)
            if notes:
                self._show_message(" ".join([self.message_line.message(), *notes]), "WARNING")
        except Exception as e:
            self._log_error(
                f"Load failed: {type(e).__name__}: {e}",
                persist_current_run=False,
            )
            self._show_message(
                f"'{os.path.basename(fileName)}' could not be loaded completely: {e}. "
                "This window may be incomplete; load the file or another one again.",
                "ERROR",
            )

    def _show_plots_per_page(self, value):
        """Select the stored plots-per-page layout; keep the current one if unknown."""
        if value is None:
            return
        choices = [
            self.PlotsPerPage.itemText(index)
            for index in range(self.PlotsPerPage.count())
        ]
        choice = plots_per_page_choice(value, choices)
        if choice is not None:
            self.PlotsPerPage.setCurrentIndex(choices.index(choice))

    def load_info(self, loaded_info, fileName):
        """Show a scan read by read_scan_file from fileName in this window."""
        self.info = loaded_info
        # A file with data brings the records of its own run.
        self._shift_compensation_record = self._artificial_record = None
        # A file without measured data is a scan setting: it loads the same
        # way, but is not this scan's saved data file.
        if not self.info.get("data"):
            self.info["data"] = {}
        is_setting = not self.info["data"]
        self.last_saved_json_path = None if is_setting else fileName
        self.info.setdefault("comments", "")
        self.info.setdefault("scan_log", [])
        if not isinstance(self.info.get("scan_log"), list):
            self.info["scan_log"] = []

        self._show_plots_per_page(self.info.get("plots_per_page", None))

        loaded_log_lines = list(self.info.get("scan_log", []))

        widget = self.scrollArea.takeWidget()
        if widget:
            widget.deleteLater()

        for gp in self.graphing_plots:
            gp.setParent(None)
            gp.deleteLater()
        self.graphing_plots.clear()

        self.verticalLayout_2.removeWidget(self.all_plot_setting)
        self.all_plot_setting.setParent(None)
        self.all_plot_setting.deleteLater()

        self.all_level_setting = self._new_level_setting(self.info)
        self.all_plot_setting = AllPlotSetting(level_info=self.info["levels"])
        self.verticalLayout_2.addWidget(self.all_plot_setting)
        self.scrollArea.setWidget(self.all_level_setting)
        self.graphing_plots = [AllPlots(level_info=self.info["levels"], page_number=i) for i in range(3)]
        self.plots1_layout.addWidget(self.graphing_plots[0])
        self.plots2_layout.addWidget(self.graphing_plots[1])
        self.plots3_layout.addWidget(self.graphing_plots[2])
        self._configure_plot_tab_stretch()
        self._apply_levels_lock()

        self.populate()
        self._connect_array_level_signals()
        self.all_level_setting.sig_info_changed.connect(self.when_all_level_setting_infochanged)
        self.all_plot_setting.sig_info_changed.connect(self.when_all_plot_setting_infochanged)
        self.all_level_setting.sig_info_changed.connect(self.all_plot_setting.set_level_info_slot)
        self.all_level_setting.sig_info_changed.emit(self.all_level_setting.all_level_info)

        self.all_plot_setting.update_ui(self.info["plots"])
        for gp in self.graphing_plots:
            gp.receive_plot_info(self.info["plots"])
        self.update_all_plots()

        data = self.info.get("data", {})
        level_number = len(self.info["levels"])
        targets_array_FEL = []
        setters_targets_len_FEL = []

        for l in range(level_number):
            targets_array_FEL.append(self.info["levels"][f"level{l}"]["setting_array"])
            setters_targets_len_FEL.append(len(targets_array_FEL[l]) - 1)

        if data:
            for gp in self.graphing_plots:
                for plot in range(gp.plots_layout.count()):
                    w = gp.plots_layout.itemAt(plot).widget()
                    if isinstance(w, LinePlot):
                        w.load_plot(data, setters_targets_len_FEL)
                    if isinstance(w, ImagePlot):
                        w.load_image(data, setters_targets_len_FEL)

        self._bind_questionnaire_tab()
        self._replace_current_scan_log(loaded_log_lines)
        for line in loaded_log_lines:
            self._append_log_entry(line, include_timestamp=False, persist_current_run=False)

        if is_setting:
            message = f"Loaded scan setting: {fileName}"
        else:
            message = f"Loaded scan JSON: {fileName} (loaded {len(loaded_log_lines)} log lines)."
        self._log_info(message, persist_current_run=False)
        self._show_message(f"Loaded {os.path.basename(fileName)}.")
        self._log_unresolved_channels(os.path.basename(fileName))

    def _log_unresolved_channels(self, source):
        """Warn, in the log only, about channels missing from the device catalog."""
        uses = find_unresolved(
            self.info,
            catalog_names(self.setter_equipment_info),
            catalog_names(self.getter_equipment_info),
        )
        if not uses:
            return
        self._log_warning(
            f"{count_text(len(uses), 'unresolved channel')} in {source}:",
            persist_current_run=False,
        )
        self._show_message(
            f"Loaded {source}, but it uses {count_text(len(uses), 'channel')} "
            "not available on this setup (marked 'unresolved'). "
            "Choose other channels before scanning.",
            "WARNING",
        )
        for use in uses:
            self._append_log_entry(
                f"  {use.place}: {use.channel}",
                include_timestamp=False,
                persist_current_run=False,
            )

    def when_setter_equipment_info_change(self,setter_equipment_info):
        self.setter_equipment_info=setter_equipment_info
        self.all_level_setting.set_setter_equipment_info(self.setter_equipment_info)

    def when_getter_equipment_info_change(self, getter_equipment_info):
        self.getter_equipment_info = getter_equipment_info
        self.all_level_setting.set_getter_equipment_info(self.getter_equipment_info)

    def scan_setters(self):
        destination=self.destinations[self.current_destinations_index]
        value=self.values_to_set[self.current_values_to_set_index]
        output=[]
        if "level" in destination:
            self.current_scanning_level=destination
            self.current_destinations_index+=1
            return(self.scan_setters())
        if isinstance(value, list):
            for i in range(len(value)):
                temp=[]
                destination = self.destinations[self.current_destinations_index]
                temp.append(value[i])
                temp.append(destination)
                output.append(temp)
                self.current_destinations_index += 1
        else:
            destination = self.destinations[self.current_destinations_index]
            output.append(value)
            output.append(destination)                
            self.current_destinations_index += 1
        self.current_values_to_set_index+=1
        return(output)
        
    def update_remaining_time_label(self, time_str):
        text = f"Remaining / Total Time: {time_str}"
        for label in (self.scan_time_info_1, self.scan_time_info_2, self.scan_time_info_3):
            self._pending_progress_text[label] = text
        self._schedule_live_redraw()

    def update_remaining_points_label(self, point_str):
        text = f"Finished / Total Points: {point_str}"
        for label in (self.scan_point_info_1, self.scan_point_info_2, self.scan_point_info_3):
            self._pending_progress_text[label] = text
        self._schedule_live_redraw()
    
    # ------------------------------------------------------ setup capture --
    def _setup_controller(self):
        return getattr(self.main_window, "setup_capture", None)

    def _init_questionnaire_tab(self):
        self.queue_questionnaire_active = False
        self.last_saved_json_path = None
        self._saved_this_run = False
        self.setup_run_count = 0
        self._questionnaire_request = None
        self.questionnaire_tab = QuestionnaireTab(self)
        index = self.ScanTab.indexOf(self.Plots1Tab)
        self.ScanTab.insertTab(index, self.questionnaire_tab, QUESTIONNAIRE_TAB_TITLE)
        self.questionnaire_tab.sig_ask_now.connect(self.when_ask_questions_clicked)
        self.questionnaire_tab.sig_save_answers.connect(self.when_save_answers_clicked)
        self.questionnaire_tab.sig_edited.connect(self._on_questionnaire_edited)
        self.questionnaire_tab.sig_enabled_changed.connect(
            lambda _checked: self._sync_questionnaire_to_info()
        )
        self._bind_questionnaire_tab()

    def _bind_questionnaire_tab(self):
        self._questionnaire_request = None
        self.questionnaire_tab.bind(questionnaire_data_from_info(self.info))
        self._sync_questionnaire_to_info()
        self._update_questionnaire_tab_title()

    def _sync_questionnaire_to_info(self):
        sync_questionnaire_to_info(self.info, self.questionnaire_tab.data)

    def _update_questionnaire_tab_title(self):
        index = self.ScanTab.indexOf(self.questionnaire_tab)
        items = self.questionnaire_tab.items()
        title = QUESTIONNAIRE_TAB_TITLE
        if items:
            title += f" ({len(items)})"
        self.ScanTab.setTabText(index, title)

    def _begin_shift_compensation_record(self):
        """Mark compensation sources stale and keep this run's record.

        The record goes into the saved JSON as ``shift_compensation``
        (``"active": []`` when no mapping is active).  Returns the lines for
        the scan log.
        """
        self._shift_compensation_record = None
        channels = getattr(self.main_window, "channels", None)
        if channels is None:
            return []
        logic = channels.compensation
        scan_name = str(self.info.get("name", "") or "")
        serial = ""
        try:
            serial = f"{self.main_window.scanlist.serial.value():04d}"
        except Exception:  # noqa: BLE001 - test fakes have no scan list
            pass
        self._shift_compensation_record = logic.begin_scan(
            scan_name=scan_name, serial=serial
        )
        return list(logic.summary_lines())

    def _begin_artificial_record(self):
        """Keep the type, formula and parameters of the artificial channels
        this run uses for the saved JSON (``artificial_channels``), and warn
        when two of them move the same output."""
        self._artificial_record = []
        channels = getattr(self.main_window, "channels", None)
        if channels is None:
            return
        references = self.channel_references_from_models(self.info["levels"], {})
        self._artificial_record, shared = channels.artificial_in_scan(
            [reference.channel for reference in references],
            [reference.channel for reference in references if reference.access == "set"],
        )
        for sentence in shared:
            self._log_warning(f"[ArtificialChannel] {sentence}; the last write of a point decides.")
            self._show_message(f"In this scan {sentence}.", "WARNING")

    def _with_run_records(self, json_payload):
        """Add what this window's last run recorded about Shift Compensation
        and its artificial channels. A loaded file that was not run again
        keeps its own records."""
        self._add_shift_compensation_record(json_payload)
        if self._artificial_record is not None:
            json_payload.pop("artificial_channels", None)  # of the loaded file
        if self._artificial_record:
            json_payload["artificial_channels"] = copy.deepcopy(self._artificial_record)
        return json_payload

    def _add_shift_compensation_record(self, json_payload):
        """Put this run's Shift Compensation record into the output JSON only."""
        record = getattr(self, "_shift_compensation_record", None)
        if record is not None:
            json_payload["shift_compensation"] = copy.deepcopy(record)
        return json_payload

    def _prepare_setup_capture(self, device_ids):
        """Build this run's snapshot plan on the UI thread; never blocks a scan."""
        self.logic.setup_capture = None
        self.last_saved_json_path = None
        self._saved_this_run = False
        self.setup_run_count += 1
        controller = self._setup_controller()
        setup = {
            "snapshot_start": None,
            "snapshot_end": None,
            "changed_during_scan": [],
            "description": dict(controller.description) if controller else {},
        }
        self.info["setup"] = setup
        try:
            run = setup_runtime.SnapshotRun(
                self.main_window,
                device_ids,
                self.info.get("levels"),
                scan_key=id(self),
                lab_folder=controller.lab_folder if controller else None,
            )
        except Exception as exc:
            setup["error"] = f"{type(exc).__name__}: {exc}"
            self._log_warning(f"Setup snapshot unavailable: {setup['error']}")
            return
        setup["lab_context_version"] = run.lab_context_version
        if run.config_note:
            setup["config_note"] = run.config_note
            self._log_warning(f"Snapshot channel file ignored: {run.config_note}")
        setup_runtime.register_scan_devices(id(self), device_ids)
        self.logic.setup_capture = run

    @QtCore.pyqtSlot(str, object)
    def _on_setup_snapshot(self, kind, snapshot):
        setup = self.info.setdefault("setup", {})
        if kind == "resume":
            setup.setdefault("snapshots_resume", []).append(snapshot)
        else:
            setup[f"snapshot_{kind}"] = snapshot
        devices = (snapshot or {}).get("devices", {}) or {}
        fields = sum(len(entry.get("fields", {}) or {}) for entry in devices.values())
        skipped = sum(1 for entry in devices.values() if entry.get("skipped"))
        summary = f"Setup snapshot ({kind}): {len(devices)} devices, {fields} values"
        if skipped:
            summary += f", {skipped} listed without values"
        if snapshot and snapshot.get("error"):
            summary += f", error: {snapshot['error']}"
        self._log_info(summary + ".")
        if kind == "resume":
            changed = setup_changed_fields(setup.get("snapshot_start"), snapshot)
            if changed:
                self._log_warning(
                    f"Resumed at point {snapshot.get('point')}. Settings changed since the scan "
                    "started: " + ", ".join(changed[:20])
                )
            return
        if kind == "end":
            changed = setup_changed_fields(setup.get("snapshot_start"), snapshot)
            setup["changed_during_scan"] = changed
            if changed:
                self._log_warning(
                    "Settings changed during the scan: " + ", ".join(changed[:20])
                )
            return
        if self.questionnaire_tab.enabled and not self.queue_questionnaire_active:
            self._generate_questions(snapshot)

    def when_ask_questions_clicked(self):
        setup = self.info.get("setup") or {}
        self._generate_questions(setup.get("snapshot_start"))

    def _generate_questions(self, snapshot):
        controller = self._setup_controller()
        if controller is None:
            self.questionnaire_tab.set_busy("Setup capture is not available in this window.")
            self._show_message(
                "No questions were made: setup capture is not available in this window.",
                "WARNING",
            )
            return
        self.update_alllevel_setting_array()
        plan = copy.deepcopy([setup_questionnaire.summarize_scan(self.info)])
        previous = controller.previous_items_for(self.questionnaire_tab.items())
        token = object()
        self._questionnaire_request = token
        self.questionnaire_tab.set_busy(f"Asking {controller.model} for setup questions...")
        controller.generate_async(
            mode="scan",
            plan=plan,
            snapshot=copy.deepcopy(snapshot),
            previous_items=previous,
            previous_inferences=copy.deepcopy(self.questionnaire_tab.inferences()),
            callback=lambda record, token=token: self._on_questions_ready(record, token),
        )

    def _on_questions_ready(self, record, token):
        if token is not self._questionnaire_request:
            record.pop(setup_questionnaire.DEBUG_KEY, None)
            return
        self._questionnaire_request = None
        self._save_model_output(record)
        try:
            self.questionnaire_tab.set_record(record)
            self._update_questionnaire_tab_title()
        except RuntimeError:
            return  # scan window closed while the model was answering
        source = record.get("source")
        count = len(record.get("items") or [])
        if source == "agent":
            conclusions = len(record.get("inferences") or [])
            self._log_info(
                f"Questionnaire ready: {count} questions, {conclusions} conclusions."
            )
        else:
            self._log_warning(
                f"Questionnaire model unavailable ({record.get('error')}); "
                f"showing {count} suggested questions."
            )
        self._on_questionnaire_edited()

    def _save_model_output(self, record):
        """Write the model's prompt and reply to a .md in the data folder."""
        try:
            name = self.lineEdit.text() or str(self.info.get("name", "scan"))
            path = setup_questionnaire.save_model_output(
                record, setup_runtime.data_folder(self.main_window), name
            )
        except Exception as exc:
            record.pop(setup_questionnaire.DEBUG_KEY, None)
            self._log_warning(f"Could not save questionnaire model output: {exc}")
            return
        if path:
            self._log_info(f"Questionnaire model output saved: {path}")

    def apply_queue_questionnaire(self, record, queue_meta, *, write_sidecar=False):
        """Give this scan its own copy of a submitted queue questionnaire."""
        own = copy.deepcopy(record)
        own["items"] = setup_questionnaire.copy_items_for_scan(record.get("items") or [])
        scan_name = self.lineEdit.text() or str(self.info.get("name", ""))
        own["inferences"] = setup_questionnaire.inferences_for_scan(
            record.get("inferences") or [], scan_name
        )
        self.questionnaire_tab.set_record(own, queue=copy.deepcopy(queue_meta))
        self.questionnaire_tab.enabled_checkBox.setChecked(True)
        self._sync_questionnaire_to_info()
        self._update_questionnaire_tab_title()
        if write_sidecar and self.last_saved_json_path:
            self.when_save_answers_clicked()
        else:
            self._on_questionnaire_edited()

    def _on_questionnaire_edited(self):
        self._sync_questionnaire_to_info()
        if not self.questionnaire_tab.items():
            self.questionnaire_tab.set_save_state("")
        elif self._saved_this_run and self.last_saved_json_path:
            self.questionnaire_tab.set_save_state(
                "The scan file is already saved. Click Save answers to keep these "
                "answers next to it."
            )
        elif self.logic.isRunning():
            self.questionnaire_tab.set_save_state(
                "Answers will be saved in the scan file when the scan finishes."
            )
        else:
            self.questionnaire_tab.set_save_state(
                "Answers are saved with the scan file (Save), or next to it (Save answers)."
            )

    def _on_scan_file_saved(self, path):
        self.last_saved_json_path = path
        self._saved_this_run = True
        items = self.questionnaire_tab.items()
        if items:
            controller = self._setup_controller()
            if controller is not None:
                controller.remember_answers(items)
            self.questionnaire_tab.set_save_state(f"Answers saved in {os.path.basename(path)}.")

    def setup_sidecar_path(self, path=None):
        path = path or self.last_saved_json_path
        if not path:
            return None
        return os.path.splitext(path)[0] + ".setup.json"

    def when_save_answers_clicked(self):
        self._sync_questionnaire_to_info()
        sidecar = self.setup_sidecar_path()
        if sidecar is None:
            self.questionnaire_tab.set_save_state(
                "The scan file is not saved yet. Answers go into it when the scan saves."
            )
            self._show_message(
                "Answers not saved separately: the scan file is not saved yet. "
                "They go into it when the scan saves.",
                "WARNING",
            )
            return False
        payload = {
            "format_version": 1,
            "scan_file": os.path.basename(self.last_saved_json_path),
            "saved_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "questionnaire": self.info.get("questionnaire"),
            "setup": self.info.get("setup"),
        }
        temporary = f"{sidecar}.{os.getpid()}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, default=str)
            os.replace(temporary, sidecar)
        except Exception as exc:
            if os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            self._log_error(f"Answer save failed: {type(exc).__name__}: {exc}")
            self.questionnaire_tab.set_save_state(f"Answer save failed: {exc}")
            self._show_message(f"The answers were not saved: {exc}.", "ERROR")
            return False
        controller = self._setup_controller()
        if controller is not None:
            controller.remember_answers(self.questionnaire_tab.items())
        self._log_info(f"Answers saved: {sidecar}")
        self.questionnaire_tab.set_save_state(f"Answers saved to {os.path.basename(sidecar)}.")
        return True

    def auto_backup(self, trigger: bool):
        """Handle auto-backup signal from ScanLogic."""
        if not trigger:
            return

        self._log_info("Autosave triggered.")
            
        class CustomEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, np.ndarray):
                    return obj.tolist()
                elif isinstance(obj, float) and np.isnan(obj):
                    return "NaN"
                return super().default(obj)

        self.info["comments"] = self.comments_textEdit.toPlainText()

        ppp_box = self.PlotsPerPage
        self.info["plots_per_page"] = ppp_box.currentText()
        self._sync_scan_log_to_info()

        # Same data folder as normal save flow; always overwrite autosave.json.
        text = self.main_window.save_info_path.toPlainText().strip()
        if text:
            folder = os.path.normpath(text.strip('"'))
        elif hasattr(self.main_window, "save_path"):
            folder = os.path.normpath(str(self.main_window.save_path))
        else:
            folder = os.getcwd()

        os.makedirs(folder, exist_ok=True)
        fileName = os.path.join(folder, "autosave.json")

        try:
            with open(fileName, 'w') as json_file:
                json.dump(
                    stamp_scan_payload(self._with_run_records(dict(self.info))),
                    json_file,
                    cls=CustomEncoder,
                    separators=(",", ":"),
                )
            self._log_info(f"Autosave succeeded: {fileName}")
        except Exception as e:
            self._log_error(f"Autosave failed: {type(e).__name__}: {e}")
            self._show_message(
                f"The hourly autosave to {os.path.basename(fileName)} failed: {e}. "
                "The scan goes on.",
                "ERROR",
            )

if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    s = Scan()
    # s.all_level_setting.add_level()
    # s.all_level_setting.add_level()
    # s.all_level_setting.verticalLayout.itemAt(0).widget().add_master()
    # s.all_level_setting.verticalLayout.itemAt(1).widget().add_master()
    # s.all_plot_setting.when_add_image_clicked()
    # s.all_plot_setting.when_add_image_clicked()
    # s.all_plot_setting.when_add_image_clicked()
    # s.all_plot_setting.when_add_line_clicked()
    # s.all_plot_setting.when_add_line_clicked()
    # s.all_plot_setting.when_add_line_clicked()
    s.when_scan_clicked()
    s.show()
    app.exec()


