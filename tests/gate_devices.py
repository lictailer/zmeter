"""A fake two-gate lab of declarative devices behind ``SessionChannels``:
each gate is a voltage source with its own declared ramp (no hardware, no Qt).
"""

from __future__ import annotations

import threading
import time

from tests.fake_channel_host import FakeChannelHost, RunnerDevice
from zcore.channels.session_channels import SessionChannels
from zcore.devices import Device, Parameter, Ramp


class GateDriver:
    """Records every level written with its time. ``noise`` is added to each
    reading in turn; ``fail`` raises at the next write."""

    def __init__(self):
        self.level = 0.0
        self.offset = 0.0
        self.rate = 10.0
        self.threshold = 0.0
        self.noise: list[float] = []
        self.fail: Exception | None = None
        self.reads = 0
        self.writes: list[tuple[float, float]] = []
        self.on_write = None
        self.lock = threading.Lock()

    def connect(self, address, timeout_s):
        pass

    def disconnect(self):
        pass

    def idn(self):
        return "Fake,GATE,0,1.0"

    def get_level(self):
        with self.lock:
            self.reads += 1
            return self.level + (self.noise.pop(0) if self.noise else 0.0)

    def set_level(self, value):
        if self.fail is not None:
            raise self.fail
        with self.lock:
            self.level = value
            self.writes.append((time.monotonic(), value))
        if self.on_write is not None:
            self.on_write(value)

    def set_offset(self, value):
        self.offset = value

    def get_rate(self):
        return self.rate

    def set_rate(self, value):
        self.rate = value

    def get_threshold(self):
        return self.threshold

    def set_threshold(self, value):
        self.threshold = value

    @property
    def levels(self):
        return [value for _time, value in self.writes]


class Gate(Device):
    """``V`` ramps; ``plain`` is the same output without a ramp; ``offset``
    cannot be read."""

    driver_class = GateDriver
    identify = "idn"

    V = Parameter(
        float, unit="V", limits=(-20.0, 20.0), get="get_level", set="set_level", scan=True,
        ramp=Ramp(rate="rate", interval=0.01, threshold="threshold"),
    )
    plain = Parameter(
        float, unit="V", limits=(-20.0, 20.0), get="get_level", set="set_level", scan=True
    )
    offset = Parameter(float, unit="V", limits=(-1.0, 1.0), set="set_offset", scan=True)
    rate = Parameter(float, unit="V/s", limits=(1e-3, 1e4), get="get_rate", set="set_rate")
    threshold = Parameter(float, unit="V", limits=(0.0, 20.0), get="get_threshold", set="set_threshold")

    def stop_hardware(self):
        """The Runner stops stepping; the output stays."""


class GateLab:
    """Gates ``g1`` and ``g2`` with ``n = V1 + V2`` and ``E = V1 - V2`` over
    ``channel`` of each. ``old`` adds plain devices by name."""

    def __init__(self, test, *, channel="V", limits=(-20.0, 20.0), old=None, gates=("g1", "g2")):
        self.drivers = {}
        devices = {}
        for name in gates:
            device = Gate(GateDriver())
            self.drivers[name] = device.driver
            devices[name] = RunnerDevice(device, name)
            test.addCleanup(devices[name].runner.shutdown)
        self.runners = {name: device.runner for name, device in devices.items()}
        devices.update(old or {})
        self.host = FakeChannelHost(devices)
        self.channels = SessionChannels(self.host)
        test.addCleanup(self.channels.close)
        self.service = self.channels.service
        self.pair = self.channels.artificial.entries[0].channel
        self.configure(f"g1_{channel}", f"g2_{channel}", limits=limits)

    def configure(self, x, y, *, limits=(-20.0, 20.0), **readbacks):
        self.pair.apply_configuration(
            x, y, "n", "E", self.pair.default_coordinate_pairs, limits, limits, **readbacks
        )

    def write(self, name, value, **options):
        return self.service.write(f"artificial_channel_{name}", value, **options)

    def read(self, name):
        return self.service.read(f"artificial_channel_{name}")

    def levels(self):
        return tuple(driver.level for driver in self.drivers.values())

    def clear(self):
        for driver in self.drivers.values():
            driver.writes.clear()
            driver.reads = 0
