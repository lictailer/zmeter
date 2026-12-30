"""JSON device config fixtures for tests (phase 2 PR 8).

The start reads ``config/device_config.json`` in the Device Manager,
so tests that need "a main window over a few devices" build it the same way:
write a JSON device config, load it into a ``DeviceManagerStart`` (the
Session builds every device; nothing connects), freeze the list as Enter
ZMeter does and build the ``MainWindow`` from the same devices.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

MOCK_DEVICE_ENTRIES = (
    {"name": "mock_device_1", "driver": "mock_device", "address": "MOCK::INSTR"},
    {"name": "mock_device_2", "driver": "mock_device", "address": "MOCK::INSTR"},
)

# The same two devices as the declarative sim_device.
SIM_DEVICE_ENTRIES = tuple(
    {**entry, "name": f"sim_device_{index}", "driver": "sim_device", "address": "SIM::INSTR"}
    for index, entry in enumerate(MOCK_DEVICE_ENTRIES, start=1)
)


def write_test_json_config(
    path: str | Path,
    entries: Iterable[Mapping[str, object]] = MOCK_DEVICE_ENTRIES,
) -> Path:
    """Write a minimal hardware-independent JSON device config."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "devices": [dict(entry) for entry in entries]}
    destination.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return destination


class _NoSearch:
    """Tests never search for instruments."""

    def __call__(self):
        raise AssertionError("tests must not run the instrument search")


def create_device_manager_start(runtime_services, config_path: str | Path, *, registry=None):
    """A ``DeviceManagerStart`` with ``config_path`` loaded (every valid
    device built, nothing connected) and the list frozen (Enter ZMeter).
    Returns the start; ``start.manager`` and ``start.session`` are what the
    main window gets."""
    from core.device_management.device_manager_start import DeviceManagerStart

    start = DeviceManagerStart(
        runtime_services,
        repository_root=REPO_ROOT,
        working_path=Path(config_path),
        registry=registry,
        search=_NoSearch(),
    )
    start.load(start.read_working_file())
    start.session.freeze()
    return start


def create_main_window(start, save_path, *, info=None, **options):
    """The main window of a Device Manager start, as ``start_zmeter`` builds
    it after Enter ZMeter."""
    from core.mainWindow import MainWindow
    from core.scan_info import ScanInfo

    return MainWindow(
        info=copy.deepcopy(ScanInfo) if info is None else info,
        save_path=str(save_path),
        backup_main_path=None,
        device_manager=start.manager,
        device_session=start.session,
        device_config_path=start.working_path,
        **options,
    )


def open_main_window(runtime_services, directory, entries, *, registry=None):
    """``(manager, window)``: write ``entries`` as the device config in
    ``directory`` and open the main window over them."""
    path = write_test_json_config(Path(directory) / "device_config.json", entries)
    start = create_device_manager_start(runtime_services, path, registry=registry)
    return start.manager, create_main_window(start, directory)
