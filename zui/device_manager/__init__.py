"""The Device Manager window (ADR 005): the first window of a start, where
the device list is edited, addresses are picked and devices are connected
before Enter ZMeter. Also the scan settings popup and the main window's Scan
Range window of a Device Manager start.

Imports only ``zcore`` and Qt (tests/test_layering.py). Everything that needs
``core`` (the instrument search, a device's panel, the Excel import) is
injected by the start code.
"""

from .scan_range_list import ScanRangeListWindow
from .scan_settings_popup import ScanSettingsDialog
from .window import DeviceManagerWindow

__all__ = ["DeviceManagerWindow", "ScanRangeListWindow", "ScanSettingsDialog"]
