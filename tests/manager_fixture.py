"""A ``DeviceManager`` with devices, for tests that need no Session and no
main window. ``tests/device_config_fixture.py`` builds those with one."""

from __future__ import annotations

from core.device_management.manager import DeviceSnapshot
from core.device_management.models import ChannelFilters, DeviceConfig


def device_config(device_id: str, driver: str, *, setters=None, getters=None, **connection) -> DeviceConfig:
    """``device_config("a", "sr860", address="GPIB0::1")``."""
    return DeviceConfig(
        id=device_id,
        driver=driver,
        connection=connection,
        scan_channels=ChannelFilters(setters=setters, getters=getters),
    )


def build_devices(manager, *configs: DeviceConfig) -> DeviceSnapshot:
    """Build the devices, connect nothing and fix the list (Enter ZMeter)."""
    for config in configs:
        manager.build_device(config, context={"device_name": config.id})
    manager.freeze()
    return manager.snapshot()
