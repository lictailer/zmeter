"""What the session's channels need from the devices
(``zcore.channels.session_channels.ChannelHost``).

The devices are the ``DeviceManager``'s and every call to a device runs under
its call guard.
"""

from __future__ import annotations

from collections.abc import Callable

from zcore.runner import Runner

from ..array_getters import array_getter_specs
from .channel_info import discover_logic_channels
from .manager import DeviceManager, DeviceSnapshot


class DeviceChannelHost:
    def __init__(self, manager: DeviceManager):
        self.manager = manager

    def snapshot(self) -> DeviceSnapshot:
        return self.manager.snapshot()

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
        if generation is None:
            return call
        return self.manager.bind_call(name, generation, call)

    def blockers(self) -> tuple[str, ...]:
        if self.manager.operation_in_progress:
            return ("device teardown in progress",)
        return ()
