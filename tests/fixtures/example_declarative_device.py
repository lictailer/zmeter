"""The smallest complete declarative device: copy it to start a new one.

``ExampleDriver`` stands in for the instrument's hardware layer (plain
methods, no threads, no Qt). Test-only: no hardware is touched.
"""

from zcore.devices import Device, Parameter, action


class ExampleDriver:
    def __init__(self):
        self.voltage, self.averages = 0.0, 1

    def connect(self, address, timeout_s): self.address = address
    def disconnect(self): pass
    def idn(self): return "Example Instruments,EX-1,0001,1.0"  # the *IDN? answer
    def get_voltage(self): return self.voltage
    def set_voltage(self, volts): self.voltage = volts
    def read_current(self): return self.voltage / 1000.0  # a 1 kOhm load
    def get_averages(self): return self.averages
    def set_averages(self, count): self.averages = count


class ExampleDevice(Device):
    driver_class = ExampleDriver
    identify = "idn"  # mandatory: one real read at connect (ADR 005)
    identity_contains = "EX-1"

    voltage = Parameter(float, unit="V", limits=(-10.0, 10.0), get="get_voltage", set="set_voltage", scan=True)
    current = Parameter(float, unit="A", get="read_current", scan=True)
    averages = Parameter(int, limits=(1, 100), get="get_averages", set="set_averages")  # panel only

    @action("Zero output")
    def zero(self):
        self.driver.set_voltage(0.0)
