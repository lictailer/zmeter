"""What the session's channels need from the devices
(``zcore.channels.session_channels.ChannelHost``).

With a ``DeviceManager`` the devices are the manager's and every call to a
device runs under its call guard. Without one (standalone scripts and tests
that give the main window plain dictionaries) the devices are a fixed
``DeviceSnapshot``.
"""

from __future__ import annotations

from collections.abc import Callable

from zcore.runner import Runner

from ..array_getters import array_getter_specs
from .channel_info import discover_logic_channels
from .manager import DeviceManager, DeviceSnapshot


class DeviceChannelHost:
    def __init__(self, manager: DeviceManager | None = None, *, devices: DeviceSnapshot | None = None):
        if (manager is None) == (devices is None):
            raise ValueError("give either a device manager or a fixed device snapshot")
        self.manager = manager
        self._devices = devices

    def snapshot(self) -> DeviceSnapshot:
        return self._devices if self.manager is None else self.manager.snapshot()

    def discover(self, device: object) -> tuple[dict, dict]:
        return discover_logic_channels(getattr(device, "logic", None))

    def runner(self, device: object) -> Runner | None:
        # A declarative device's logic is the bridge facade over its Runner.
        runner = getattr(getattr(device, "logic", None), "runner", None)
        return runner if isinstance(runner, Runner) else None

    def array_names(self, device: object) -> frozenset[str]:
        try:
            return frozenset(array_getter_specs(getattr(device, "logic", None)))
        except (TypeError, ValueError):  # a broken declaration: scan-only names stay listed
            return frozenset()

    def bind(self, name: str, generation: int | None, call: Callable) -> Callable:
        if self.manager is None or generation is None:
            return call
        return self.manager.bind_call(name, generation, call)

    def blockers(self) -> tuple[str, ...]:
        if self.manager is not None and self.manager.operation_in_progress:
            return ("device teardown in progress",)
        return ()
