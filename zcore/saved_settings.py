"""The small settings of one ZMeter folder, ``config/settings.json``
(experience update part 3, item 4.1): the data, backup and PPT paths, the
Slack email and the panel settings of each device.

A value is saved as soon as it changes, and only while it differs from its
default. So a ``config`` folder copied into a new ZMeter folder does not carry
the default paths of the old one, and a fresh folder starts with every
default. The file looks like::

    {
      "format": "zmeter.settings",
      "version": 1,
      "main_window": {"data_path": "D:\\\\data"},
      "devices": {"keithley2450_0": {"current_limit": 1e-06}}
    }

Qt-free.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .atomic_file import write_text

SETTINGS_FILE = "settings.json"
SETTINGS_FORMAT = "zmeter.settings"
SETTINGS_VERSION = 1

_LOGGER = logging.getLogger(__name__)


class SavedSettings:
    """``folder`` None keeps the values in memory only (tests). ``report``
    gets one sentence when the file cannot be read or written; what was found
    before anyone listened is in ``problem``."""

    def __init__(self, folder: str | os.PathLike | None = None):
        self.folder = None if folder is None else Path(folder)
        self.report: Callable[[str], None] = _LOGGER.warning
        self.problem = ""
        self._lock = threading.RLock()
        self._data = self._read()

    @property
    def path(self) -> Path | None:
        return None if self.folder is None else self.folder / SETTINGS_FILE

    def _read(self) -> dict[str, Any]:
        if self.path is None:
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("format") != SETTINGS_FORMAT:
                raise ValueError("it is not a ZMeter settings file")
            if data.get("version") != SETTINGS_VERSION:
                raise ValueError(f"its version {data.get('version')!r} is not known")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self.problem = f"{self.path} was not loaded, the defaults are used: {exc}"
            return {}
        return data

    def group(self, *path: str) -> SettingsGroup:
        """The settings below ``path``, for example ``("devices", name)``."""
        return SettingsGroup(self, path)

    def rename(self, path: tuple[str, ...], old: str, new: str) -> None:
        """Move the group ``old`` below ``path`` to the name ``new``."""
        with self._lock:
            values = self._values(path)
            if old in values or new in values:
                values[new] = values.pop(old, {})
                self._write()

    def forget(self, *path: str) -> None:
        """Drop the group at ``path``."""
        with self._lock:
            if self._values(path[:-1]).pop(path[-1], None):
                self._write()

    def _values(self, path: tuple[str, ...], *, create: bool = False) -> dict[str, Any]:
        found: Any = self._data
        for key in path:
            below = found.get(key)
            if not isinstance(below, dict):
                below = {}
                if create:
                    found[key] = below
            found = below
        return found

    def _write(self) -> None:
        if self.path is None:
            return
        data = {"format": SETTINGS_FORMAT, "version": SETTINGS_VERSION, **self._data}
        try:
            if self.problem and self.path.exists():
                # Keep the file that could not be read.
                os.replace(self.path, self.path.with_name(f"{SETTINGS_FILE}.unreadable"))
            write_text(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            self.problem = ""
        except (OSError, TypeError, ValueError) as exc:
            self.report(f"Settings not saved to {self.path}: {exc}")


class SettingsGroup:
    """The settings of one window or device."""

    def __init__(self, settings: SavedSettings, path: tuple[str, ...]):
        self._settings = settings
        self._path = path

    def get(self, key: str, default: Any = None) -> Any:
        with self._settings._lock:
            return self._settings._values(self._path).get(key, default)

    def set(self, key: str, value: Any, default: Any = None) -> None:
        """Save ``value`` now; one equal to ``default`` is left out."""
        with self._settings._lock:
            values = self._settings._values(self._path, create=True)
            if value == default:
                if key not in values:
                    return
                del values[key]
            elif key in values and values[key] == value:
                return
            else:
                values[key] = value
            self._settings._write()
