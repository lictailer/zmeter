"""A small declarative device and fake driver for the bridge tests (phase 1,
PR 7). Test-only: it is registered only in temporary registries and touches
no hardware.

It declares one of each kind the bridge maps: scan control and readout
parameters, a ramped control with a safe value, a snapshot-only setting, a
panel-only setting, a MultiParameter, two arrays (fixed shape and shape from
the driver, one with axis values), a scan trigger and an action.
"""

import threading

from zcore.devices import (
    ArrayParameter,
    Choice,
    Connection,
    Device,
    MultiParameter,
    Parameter,
    Ramp,
    Trigger,
    action,
)

HOLD_S = 5.0


class BridgeTestDriver:
    def idn(self):
        return 'Fake,BRIDGE-TEST,0,1.0'

    def __init__(self):
        self.values = {"bias": 0.0, "level": 1.5, "ramped": 0.0, "gain": 2, "note": ""}
        self.calls = []
        self.frame_shape = (2, 3)
        self.hold = {}  # method name -> Event the call waits on
        self.entered = {}  # method name -> Event set when the call starts
        self.fail = {}  # method name -> exception
        self._lock = threading.Lock()

    def _call(self, name, *args):
        with self._lock:
            self.calls.append((name, *args))
        if name in self.entered:
            self.entered[name].set()
        if name in self.hold:
            self.hold[name].wait(HOLD_S)
        if name in self.fail:
            raise self.fail[name]

    def connect(self, address, timeout_s):
        self._call("connect", address)

    def disconnect(self):
        self._call("disconnect")

    def get_bias(self):
        self._call("get_bias")
        return self.values["bias"]

    def set_bias(self, value):
        self._call("set_bias", value)
        self.values["bias"] = value

    def get_level(self):
        self._call("get_level")
        return self.values["level"]

    def get_ramped(self):
        self._call("get_ramped")
        return self.values["ramped"]

    def set_ramped(self, value):
        self._call("set_ramped", value)
        self.values["ramped"] = value

    def get_gain(self):
        self._call("get_gain")
        return self.values["gain"]

    def set_gain(self, value):
        self._call("set_gain", value)
        self.values["gain"] = value

    def set_note(self, value):
        self._call("set_note", value)

    def read_xy(self):
        self._call("read_xy")
        return (0.25, -0.5)

    def read_spectrum(self):
        self._call("read_spectrum")
        return [1.0, 4.0, 9.0, 16.0]

    def wavelengths(self):
        self._call("wavelengths")
        return [500.0, 501.0, 502.0, 503.0]

    def read_frame(self):
        self._call("read_frame")
        rows, cols = self.frame_shape
        return [[float(r * cols + c) for c in range(cols)] for r in range(rows)]

    def get_frame_shape(self):
        self._call("get_frame_shape")
        return self.frame_shape

    def ping(self):
        self._call("ping")

    def home(self):
        self._call("home")

    def stop(self):
        # Allowed while another driver call is in progress (ADR 004).
        with self._lock:
            self.calls.append(("stop",))
        for event in self.hold.values():
            event.set()


class BridgeTestDevice(Device):
    driver_class = BridgeTestDriver
    identify = "idn"
    connection = Connection(address=str, timeout_s=2.0)

    bias = Parameter(float, unit="V", limits=(-5.0, 5.0), get="get_bias", set="set_bias", scan=True, safe=0.0)
    level = Parameter(float, unit="V", get="get_level", scan=True)
    ramped = Parameter(
        float,
        unit="V",
        limits=(0.0, 1.0),
        get="get_ramped",
        set="set_ramped",
        ramp=Ramp(rate=1.0, interval=0.01),  # 0.01 V per step: about 1 s for 0 -> 1
        scan=True,
    )
    gain = Parameter(Choice({"x1": 1, "x2": 2, "x5": 5}), get="get_gain", set="set_gain", snapshot=True)
    note = Parameter(str, set="set_note")
    outputs = MultiParameter(("X", "Y"), get="read_xy", unit="V")
    spectrum = ArrayParameter(("wavelength",), (4,), "wavelengths", unit="counts", get="read_spectrum")
    frame = ArrayParameter(("y", "x"), "get_frame_shape", get="read_frame")
    ping = Trigger("ping")

    @action("Home")
    def home(self):
        self.driver.home()

    def stop_hardware(self):
        self.driver.stop()


class IntAddressDevice(BridgeTestDevice):
    connection = Connection(address=int)


class VisaBridgeTestDriver(BridgeTestDriver):
    """Records the shared runtime it was built with (``None`` in tests that
    build it without one)."""

    def __init__(self, visa=None):
        super().__init__()
        self.visa = visa


class VisaBridgeTestDevice(BridgeTestDevice):
    driver_class = VisaBridgeTestDriver
    runtime_services = ("visa",)
