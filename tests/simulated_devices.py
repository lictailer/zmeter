"""Connected scan logics of the two simulated devices, for tests that run
against both (v2 phase 1 parity). No hardware; no Qt panel.

``connected_logic(test, "mock_device")`` is the legacy ``MockDeviceLogic``;
``connected_logic(test, "sim_device")`` is sim_device's bridge facade over a
real ``Runner`` (shut down by a test cleanup). Each has its own
``MockDeviceSimulator`` seeded alike.
"""

from devices.mockDevice.mock_device_logic import MockDeviceLogic
from devices.sim_device.sim_device import SimDevice
from zcore.runner import Runner, Source
from zui.bridge.facade import make_logic_facade

DRIVERS = ("mock_device", "sim_device")
SHUTDOWN_S = 5.0


def connected_logic(test, driver):
    """``(logic, simulator)`` of a connected ``driver`` device."""
    if driver == "mock_device":
        logic = MockDeviceLogic()
        logic.connect_device("SIM")
        return logic, logic.hardware.simulator
    if driver != "sim_device":
        raise ValueError(f"unknown simulated driver {driver!r}")
    runner = Runner(SimDevice(), name="sim_device")
    test.addCleanup(runner.shutdown, SHUTDOWN_S)
    test.assertTrue(runner.connect("SIM", source=Source.PANEL).ok)
    return make_logic_facade(SimDevice, runner), runner.device.driver.simulator
