"""The Device Manager window (ADR 005): the first window of a start, where
the device list is edited, addresses are picked and devices are connected
before Enter ZMeter.

Imports only ``zcore`` and Qt (tests/test_layering.py). Everything that needs
``core`` (the instrument search, a device's panel, the Excel import) is
injected by the start code.
"""

from .window import DeviceManagerWindow

__all__ = ["DeviceManagerWindow"]
