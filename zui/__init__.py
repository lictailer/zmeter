"""zui: Qt user interface of the v2 architecture (v2 transition).

``zui`` may import ``zcore``, ``PyQt6`` and ``pyqtgraph``. ``zcore`` must never
import ``zui`` (enforced by ``tests/test_layering.py``). Nothing here is on the
active runtime path until a phase switches its default, except
``zui.device_log``, the device-log helper the current panels share. See
``documents/decisions/003-v2-architecture.md`` and, for the event bridge and
``AutoPanel``, ``documents/decisions/004-declarative-device-sdk.md``.
"""
