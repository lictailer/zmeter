import argparse
import sys
import traceback
from pathlib import Path
from typing import Callable

from PyQt6 import QtCore, QtWidgets

from core.scan_info import ScanInfo
from core.mainWindow import MainWindow
from core.scanlist import ScanListShutdownStopError, ScanListShutdownTimeoutError
from core.device_management import (
    DeviceManager,
    DeviceStartupError,
    ProfileValidationError,
    build_default_registry,
    load_profile,
)
from core.shared_runtime import RuntimeServices
from zcore import watchdog
from zui import watchdog_timer

REPOSITORY_ROOT = Path(__file__).resolve().parent
# The watchdog's log (zcore/watchdog.py); ``data/`` is not under version control.
WATCHDOG_LOG_DIR = REPOSITORY_ROOT / "data" / "watchdog"
# The write audit log (zcore/safety.py), next to it.
WRITE_LOG_DIR = REPOSITORY_ROOT / "data" / "write_log"
# The workbook of the old start: offered for import on a first start, and
# still started with ``--profile device_config.xlsx`` until phase 2 call 5.
DEFAULT_PROFILE_PATH = REPOSITORY_ROOT / "device_config.xlsx"
WORKBOOK_START_REMOVAL = (
    "The workbook start (--profile <file>.xlsx) is kept as the rollback for one "
    "stable tag and will be removed (ADR 005). ZMeter starts in the Device "
    "Manager with config/device_config.json when --profile is left out."
)


class StartupWindow(QtWidgets.QWidget):
    """Small stage-only window shown while the configured session is prepared."""

    def __init__(self) -> None:
        flags = (
            QtCore.Qt.WindowType.Dialog
            | QtCore.Qt.WindowType.CustomizeWindowHint
            | QtCore.Qt.WindowType.WindowTitleHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(None, flags)
        self.setWindowTitle("Starting ZMeter")
        self.setFixedSize(380, 110)
        layout = QtWidgets.QVBoxLayout(self)
        self.stage_label = QtWidgets.QLabel("Starting ZMeter…", self)
        self.stage_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.progress_bar = QtWidgets.QProgressBar(self)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.stage_label)
        layout.addWidget(self.progress_bar)

    def set_stage(self, message: str) -> None:
        self.stage_label.setText(str(message))


def _show_startup_stage(app, startup_window, message: str) -> None:
    startup_window.set_stage(message)
    process_events = getattr(app, "processEvents", None)
    if callable(process_events):
        process_events()


def _close_startup_window(app, startup_window) -> None:
    if startup_window is None:
        return
    startup_window.close()
    startup_window.deleteLater()
    process_events = getattr(app, "processEvents", None)
    if callable(process_events):
        process_events()


def _report_system_or_stderr(window, level: str, message: str) -> None:
    """Use the Main Window log while it exists, otherwise retain stderr."""

    log_system_message = getattr(window, "log_system_message", None)
    if callable(log_system_message):
        try:
            if log_system_message(level, message):
                return
        except RuntimeError:
            # The QWidget may already have been deleted after the event loop.
            pass
    print(message, file=sys.stderr)


def _parse_launch_options(argv):
    parser = argparse.ArgumentParser(description="Launch ZMeter")
    parser.add_argument(
        "--profile",
        type=Path,
        default=None,
        help=(
            "left out: the Device Manager with config/device_config.json; "
            "<file>.json: the Device Manager with that file as the working file; "
            "<file>.xlsx: the old workbook start (removed after one stable tag). "
            "Relative paths are resolved from the repository root"
        ),
    )
    return parser.parse_args(argv)


def _is_workbook_start(profile: Path | None) -> bool:
    """True for ``--profile <file>.xlsx`` (or any other non-JSON file), the
    old workbook start; the default and ``--profile <file>.json`` start in
    the Device Manager (ADR 005, phase 2 PR 8)."""
    return profile is not None and Path(profile).suffix.casefold() != ".json"


def _device_manager_paths(profile: Path | None) -> tuple[Path, Path]:
    """``(working file, workbook offered for import)`` of a Device Manager
    start: ``config/device_config.json``, or ``--profile x.json``. The
    workbook ``device_config.xlsx`` is offered when there is no working file
    yet."""
    from zcore.device_config import CONFIG_PATH

    working = REPOSITORY_ROOT / CONFIG_PATH
    if profile is not None:
        working = Path(profile)
        if not working.is_absolute():
            working = REPOSITORY_ROOT / working
    return working, DEFAULT_PROFILE_PATH


def run_device_manager_start(app, options, *, search=None, registry=None) -> int:
    """The Device Manager start (ADR 005): load the JSON device config, build
    its devices, show the Device Manager; Enter ZMeter builds the main window
    from the same devices. ``search`` and ``registry`` are for tests."""
    from zcore.device_config import DeviceConfigFileError
    from core.device_management.device_manager_start import DeviceManagerStart

    working_path, workbook_path = _device_manager_paths(options.profile)
    runtime_services = None
    start = None
    window = None
    startup_window = None
    entered: dict[str, object] = {}
    try:
        startup_window = StartupWindow()
        startup_window.show()
        _show_startup_stage(app, startup_window, "Loading the device list…")
        runtime_services = RuntimeServices()
        start = DeviceManagerStart(
            runtime_services,
            repository_root=REPOSITORY_ROOT,
            working_path=working_path,
            registry=registry,
            search=search,
        )
        if start.has_working_file:
            try:
                config = start.read_working_file()
            except (OSError, DeviceConfigFileError) as exc:
                message = (
                    f"{exc}\n\nThe file was not changed. Fix or move it, then start again."
                )
                print(message, file=sys.stderr)
                _close_startup_window(app, startup_window)
                startup_window = None
                QtWidgets.QMessageBox.critical(None, "Invalid device config", message)
                return 2

            def progress(index, count, name):
                _show_startup_stage(app, startup_window, f"Building devices… {index + 1} of {count}: {name}")

            start.load(config, progress=progress)
        manager_window = start.create_window()
        _close_startup_window(app, startup_window)
        startup_window = None

        def enter():
            try:
                main_window = MainWindow(
                    info=ScanInfo,
                    save_path=str(REPOSITORY_ROOT / "data"),
                    backup_main_path=None,
                    device_manager=start.manager,
                    device_session=start.session,
                    device_config_path=start.working_path,
                    device_manager_window=manager_window,
                    write_log_dir=WRITE_LOG_DIR,
                )
                main_window.setWindowTitle("Main Window")
                main_window.show()
                entered["window"] = main_window
            except BaseException as exc:  # re-raised after the event loop
                entered["error"] = exc
                app.quit()

        manager_window.entered.connect(enter)
        manager_window.quit_requested.connect(app.quit)
        manager_window.showMaximized()
        if not start.has_working_file:
            manager_window.offer_first_start(workbook_path)
        if manager_window.isVisible():
            code = app.exec()
        else:
            code = 0
        window = entered.get("window")
        error = entered.get("error")
        if error is not None:
            raise error
        return code
    finally:
        if startup_window is not None:
            _close_startup_window(app, startup_window)
        if start is not None:
            start.stop_watching()
            start.close_window()
        _shut_down_session(
            window,
            None if start is None else start.manager,
            runtime_services,
            None,
            sys.exc_info()[0] is not None,
        )


def create_profile_session(
    runtime_services: RuntimeServices,
    profile_path: str | Path = DEFAULT_PROFILE_PATH,
    *,
    before_device_load: Callable[[], None] | None = None,
):
    """Validate a selected workbook, then construct its enabled devices."""
    registry = build_default_registry()
    profile = load_profile(
        profile_path,
        driver_specs=registry.config_specs,
        repository_root=REPOSITORY_ROOT,
    )
    if before_device_load is not None:
        before_device_load()
    manager = DeviceManager(registry, runtime_services)
    manager.load_profile(profile)
    return profile, manager


def main(argv=None):
    """Launch ZMeter: the Device Manager start by default, the old workbook
    start for ``--profile <file>.xlsx``."""
    launch_arguments = list(sys.argv[1:] if argv is None else argv)
    # QApplication must exist before any enabled QWidget-based device is built.
    # Qt consumes its own options (for example ``-platform`` and ``-style``)
    # first. Strict parsing of what remains prevents a misspelled ``--profile``
    # from silently launching the default configuration.
    app = QtWidgets.QApplication([sys.argv[0], *launch_arguments])
    # The window heartbeat of the watchdog; nothing unless run() started one.
    watchdog_timer.attach(app)
    options = _parse_launch_options(app.arguments()[1:])
    runtime_services = None
    profile = None
    device_manager = None
    window = None
    startup_window = None
    startup_error = None
    safe_to_release_runtimes = True
    if not _is_workbook_start(options.profile):
        return run_device_manager_start(app, options)
    try:
        startup_window = StartupWindow()
        startup_window.show()
        _show_startup_stage(app, startup_window, "Loading configuration…")
        runtime_services = RuntimeServices()
        try:
            profile, device_manager = create_profile_session(
                runtime_services,
                options.profile,
                before_device_load=lambda: _show_startup_stage(
                    app,
                    startup_window,
                    "Loading devices…",
                ),
            )
        except ProfileValidationError as exc:
            message = str(exc)
            print(message, file=sys.stderr)
            _close_startup_window(app, startup_window)
            startup_window = None
            QtWidgets.QMessageBox.critical(
                None,
                "Invalid ZMeter Configuration",
                message,
            )
            return 2
        except DeviceStartupError as exc:
            startup_error = exc
            raise
        assert profile is not None
        assert device_manager is not None
        _show_startup_stage(app, startup_window, "Connecting configured devices…")
        startup_report = device_manager.request_startup_connections()
        window = MainWindow(
            info=ScanInfo,
            save_path=str(profile.paths.save),
            backup_main_path=(
                None
                if profile.paths.backup is None
                else str(profile.paths.backup)
            ),
            device_manager=device_manager,
            startup_report=startup_report,
            write_log_dir=WRITE_LOG_DIR,
        )
        window.setWindowTitle("Main Window")
        _report_system_or_stderr(window, "WARNING", WORKBOOK_START_REMOVAL)
        _show_startup_stage(app, startup_window, "Loading main window…")
        _close_startup_window(app, startup_window)
        startup_window = None
        window.show()
        return app.exec()
    finally:
        if startup_window is not None:
            _close_startup_window(app, startup_window)
        _shut_down_session(
            window,
            device_manager,
            runtime_services,
            startup_error,
            sys.exc_info()[0] is not None,
            safe_to_release_runtimes,
        )

def _shut_down_session(
    window,
    device_manager,
    runtime_services,
    startup_error,
    primary_exception_active: bool,
    safe_to_release_runtimes: bool = True,
) -> None:
    """The shutdown order of every start: the main window's session
    shutdown (with one force-stop retry), the device teardown, then the
    shared runtimes. Raises the final quiescence failure unless another
    exception is already unwinding."""
    # The event loop has ended: the watchdog now reports a shutdown that
    # takes long instead of a window that does not respond.
    watchdog.window_closing()
    pending_shutdown_error = None
    if window is not None:
        try:
            window.shutdown_session()
        except (ScanListShutdownTimeoutError, ScanListShutdownStopError) as first_exc:
            _report_system_or_stderr(
                window,
                "WARNING",
                "Application shutdown warning: initial scan quiescence "
                f"failed ({type(first_exc).__name__}: {first_exc}); "
                "requesting one final force-stop and retry.",
            )
            try:
                if device_manager is not None:
                    force_report = device_manager.force_stop_all()
                    for failure in force_report.failures:
                        _report_system_or_stderr(
                            window,
                            "ERROR",
                            "Device force-stop warning: "
                            f"{failure.describe()}",
                        )
                window.shutdown_session(timeout_ms=30_000)
            except (
                ScanListShutdownTimeoutError,
                ScanListShutdownStopError,
            ) as retry_exc:
                safe_to_release_runtimes = False
                pending_shutdown_error = retry_exc
                _report_system_or_stderr(
                    window,
                    "ERROR",
                    "Application shutdown warning: scan activity was not "
                    "safely quiesced after retry "
                    f"({type(retry_exc).__name__}: {retry_exc}). "
                    "Device and shared-runtime teardown were skipped.",
                )

    if (
        startup_error is not None
        and startup_error.cleanup_report.failures
    ):
        safe_to_release_runtimes = False
        for failure in startup_error.cleanup_report.failures:
            _report_system_or_stderr(
                window,
                "ERROR",
                f"Startup rollback warning: {failure.describe()}",
            )

    if device_manager is not None and safe_to_release_runtimes:
        report = device_manager.teardown_all()
        for failure in report.failures:
            _report_system_or_stderr(
                window,
                "ERROR",
                f"Device shutdown warning: {failure.describe()}",
            )
        if report.failures:
            safe_to_release_runtimes = False

    if safe_to_release_runtimes and runtime_services is not None:
        diagnostics = runtime_services.shutdown()
        for family in ("visa", "kinesis"):
            error = diagnostics.get(f"{family}_error")
            if error:
                _report_system_or_stderr(
                    window,
                    "WARNING",
                    f"Shared {family} shutdown warning: {error}",
                )

    # A normal event-loop return must not report success when its final
    # quiescence barrier failed. If another exception is already unwinding,
    # preserve that primary failure instead of masking it here.
    if pending_shutdown_error is not None and not primary_exception_active:
        raise pending_shutdown_error


def _software_details() -> str:
    """The running version for the watchdog log's start line."""
    try:
        from core.scan_file_info import software_info

        info = software_info()
    except Exception:  # noqa: BLE001 - the start line is only information
        return ""
    parts = []
    for key, value in info.items():
        if key == "source" or not value:
            continue
        text = str(value)
        parts.append(f"{key} {text[:12] if key == 'commit' else text}")
    return ", ".join(parts)


def run(argv=None) -> int:
    """``main()`` under the watchdog (``zcore/watchdog.py``): window freezes,
    stalled scans, crashes and unhandled errors are written to
    ``data/watchdog/zmeter_watchdog.log``. The watchdog only writes its log."""
    watchdog.start(WATCHDOG_LOG_DIR, details=_software_details())
    try:
        return main(argv)
    except Exception:
        watchdog.log_error(
            "UNHANDLED ERROR, ZMeter stopped", traceback.format_exc()
        )
        raise


if __name__ == "__main__":
    sys.exit(run())
