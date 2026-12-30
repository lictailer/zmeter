"""The pieces of a Device Manager start (ADR 005), wired for start_zmeter.py.

``DeviceManagerStart`` owns, for one run: the registry, the ``DeviceManager``
(the device host underneath), the Session's ``EventBus``, the
``ManagerSessionHost`` and the ``Session``. ``create_window`` builds the
Device Manager window with what it may not import itself (zui imports only
zcore): the instrument search and a device's panel.

This is the default start (phase 2 PR 8): ``python start_zmeter.py``, or
``--profile <file>.json`` for another working file.
"""

from __future__ import annotations

from pathlib import Path

from zcore.device_config import (
    CONFIG_PATH,
    KNOWN_ADDRESSES_PATH,
    DeviceConfig,
    DeviceConfigFileError,
    load_device_config,
    load_known_addresses,
)
from zcore.events import EventBus
from zcore.saved_settings import SavedSettings
from zcore.scan_settings import CHANNEL_DEFAULTS_PATH, load_channel_defaults
from zcore.session import Session

from .manager import DeviceManager
from .registry import DriverRegistry, build_default_registry
from .session_host import ManagerSessionHost


class DeviceManagerStart:
    """See the module docstring. Create it on the GUI thread after the
    ``QApplication``; nothing is built until ``load``."""

    def __init__(
        self,
        runtime_services,
        *,
        repository_root: str | Path,
        working_path: str | Path | None = None,
        registry: DriverRegistry | None = None,
        search=None,
        saved_settings: SavedSettings | None = None,
    ):
        self.repository_root = Path(repository_root)
        self.working_path = Path(working_path) if working_path else self.repository_root / CONFIG_PATH
        if not self.working_path.is_absolute():
            self.working_path = self.repository_root / self.working_path
        self.runtime_services = runtime_services
        self.registry = registry or build_default_registry()
        self.drivers = self.registry.device_config_drivers()
        self.manager = DeviceManager(self.registry, runtime_services, saved_settings)
        self.bus = EventBus()
        self.host = ManagerSessionHost(self.manager, bus=self.bus)
        self.channel_defaults, self.channel_default_warnings = self._load_channel_defaults()
        self.session = Session(
            self.host,
            bus=self.bus,
            drivers=self.registry.driver_ids,
            channel_defaults=self.channel_defaults,
        )
        self.known, self.known_warnings = self._load_known()
        if search is None:
            from core.shared_runtime.instrument_search import InstrumentSearch

            search = InstrumentSearch(runtime_services)
        self.search = search
        self.window = None

    def _load_known(self):
        path = self.repository_root / KNOWN_ADDRESSES_PATH
        try:
            return load_known_addresses(path, self.drivers)
        except FileNotFoundError:
            return {}, (f"{path} not found; no known addresses",)
        except (OSError, DeviceConfigFileError) as exc:
            return {}, (f"known addresses not loaded: {exc}",)

    def _load_channel_defaults(self):
        path = self.repository_root / CHANNEL_DEFAULTS_PATH
        try:
            return load_channel_defaults(path, self.drivers)
        except FileNotFoundError:
            return {}, (f"{path} not found; new devices use every channel in scans",)
        except (OSError, DeviceConfigFileError) as exc:
            return {}, (f"channel defaults not loaded ({exc}); new devices use every channel in scans",)

    @property
    def has_working_file(self) -> bool:
        return self.working_path.is_file()

    def read_working_file(self) -> DeviceConfig:
        """Raises ``DeviceConfigFileError`` for a file that cannot be used;
        such a file is never overwritten (the start stops)."""
        return load_device_config(self.working_path, self.drivers)

    def load(self, config: DeviceConfig, progress=None) -> None:
        """Build ``config``'s devices (nothing connects)."""
        self.session.replace(config, progress=progress)

    def open_panel(self, name: str) -> None:
        widget = self.manager.device_instance(name)
        if not hasattr(widget, "show"):
            raise RuntimeError(f"{name} has no panel")
        widget.show()
        widget.raise_()
        widget.activateWindow()

    def create_window(self):
        from zui.device_manager import DeviceManagerWindow

        window = DeviceManagerWindow(
            self.session,
            drivers=self.drivers,
            working_path=self.working_path,
            known=self.known,
            search=self.search,
            open_panel=self.open_panel,
            channel_info=self.host.channel_info,
            connect_running=self.host.connect_running,
        )
        for warning in (*self.known_warnings, *self.channel_default_warnings):
            window.log_message("WARNING", warning)
        self.window = window
        self.host.watch(self.session.observe)
        return window

    def stop_watching(self) -> None:
        self.host.stop_watching()

    def close_window(self) -> None:
        """The end of the program: the window follows no events any more."""
        if self.window is not None:
            self.window.end_session()
