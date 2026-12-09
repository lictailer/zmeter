"""identify() in the device SDK and the Runner (ADR 005, decision 6; phase 2 PR 3).

Qt-free, fake drivers, no hardware. The connect sequence is: driver connect,
identify(), identity check, first reads. Nothing is read before the identity
is accepted, and a failed or wrong identity disconnects the driver again.
"""

import threading
import unittest
from unittest import mock

from zcore import runner as runner_module
from zcore.devices import DeclarationError, Device, Parameter
from zcore.events import ERROR, WARNING, EventBus, LogEntry, StateChanged
from zcore.results import Status
from zcore.runner import WRONG_INSTRUMENT, DeviceState, Operation, Runner, Source

WAIT_S = 5.0


class IdnDriver:
    """Records calls; ``answer`` is what ``idn()`` returns (or raises)."""

    def __init__(self, answer="Fake Instruments,MODEL-7,0001,1.0"):
        self.answer = answer
        self.calls = []
        self.block = None  # threading.Event: idn() waits on it
        self.idn_entered = threading.Event()

    def connect(self, address, timeout_s):
        self.calls.append("connect")

    def disconnect(self):
        self.calls.append("disconnect")

    def idn(self):
        self.calls.append("idn")
        self.idn_entered.set()
        if self.block is not None:
            self.block.wait(WAIT_S)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def get_bias(self):
        self.calls.append("get_bias")
        return 0.0

    def set_bias(self, value):
        self.calls.append("set_bias")


class IdnDevice(Device):
    driver_class = IdnDriver
    identify = "idn"
    identity_contains = "MODEL-7"
    bias = Parameter(float, unit="V", limits=(-1.0, 1.0), get="get_bias", set="set_bias", scan=True)


class MethodIdnDevice(Device):
    """``identify`` as a device method; no expected identity."""

    driver_class = IdnDriver
    bias = Parameter(float, unit="V", limits=(-1.0, 1.0), get="get_bias", set="set_bias")

    def identify(self):
        return "  " + self.driver.idn() + "  "


class Recorder:
    def __init__(self, bus):
        self.events = []
        self._cond = threading.Condition()
        bus.subscribe(self)

    def __call__(self, event):
        with self._cond:
            self.events.append(event)
            self._cond.notify_all()

    def logs(self, level=None):
        with self._cond:
            return [e.message for e in self.events
                    if isinstance(e, LogEntry) and (level is None or e.level == level)]

    def wait_for(self, predicate):
        with self._cond:
            if not self._cond.wait_for(lambda: any(predicate(e) for e in self.events), WAIT_S):
                raise AssertionError("expected event did not arrive")


class DeclarationTests(unittest.TestCase):
    def test_a_device_without_identify_is_a_declaration_error(self):
        with self.assertRaisesRegex(DeclarationError, "declare identify"):
            class NoIdentity(Device):  # noqa: F841
                driver_class = IdnDriver

    def test_identify_reference_is_checked(self):
        with self.assertRaisesRegex(DeclarationError, "not a method of IdnDriver"):
            type("Bad", (Device,), {"driver_class": IdnDriver, "identify": "missing"})
        with self.assertRaisesRegex(DeclarationError, "identify must name a driver method"):
            type("Bad", (Device,), {"driver_class": IdnDriver, "identify": ""})
        with self.assertRaisesRegex(DeclarationError, "no arguments besides self"):
            type("Bad", (Device,), {"driver_class": IdnDriver, "identify": lambda self, x: x})
        with self.assertRaisesRegex(DeclarationError, "no arguments besides self"):
            type("Bad", (Device,), {"driver_class": IdnDriver, "identify": 5})
        with self.assertRaisesRegex(DeclarationError, "identity_contains must be text"):
            type("Bad", (Device,), {"driver_class": IdnDriver, "identify": "idn", "identity_contains": None})

    def test_spec_records_identify_and_expected_identity(self):
        spec = IdnDevice.spec()
        self.assertEqual((spec.identify, spec.identity_contains), ("idn", "MODEL-7"))
        spec = MethodIdnDevice.spec()
        self.assertEqual((spec.identify, spec.identity_contains), (None, ""))

    def test_subclass_inherits_identify(self):
        class Child(IdnDevice):
            identity_contains = "OTHER"

        self.assertEqual((Child.spec().identify, Child.spec().identity_contains), ("idn", "OTHER"))


class ConnectSequenceTests(unittest.TestCase):
    device_class = IdnDevice

    def setUp(self):
        self.driver = IdnDriver()
        self.bus = EventBus()
        self.recorder = Recorder(self.bus)
        self.runner = Runner(self.device_class(driver=self.driver), name="idn_0", bus=self.bus)
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        if self.driver.block is not None:
            self.driver.block.set()
        self.assertTrue(self.runner.shutdown(timeout_s=WAIT_S))

    def connect(self, **kwargs):
        return self.runner.connect("ADDR::7", source=Source.PANEL, **kwargs)

    def test_accepted_identity_then_first_reads(self):
        result = self.connect()
        self.assertTrue(result.is_ok, result)
        self.assertEqual(self.driver.calls[:3], ["connect", "idn", "get_bias"])
        self.assertEqual(self.runner.identity, "Fake Instruments,MODEL-7,0001,1.0")
        self.assertIn("Connected to 'ADDR::7': Fake Instruments,MODEL-7,0001,1.0", self.recorder.logs())
        self.assertIs(self.runner.state, DeviceState.IDLE)

    def test_identity_is_cleared_on_disconnect(self):
        self.assertTrue(self.connect().is_ok)
        self.assertTrue(self.runner.disconnect(source=Source.PANEL).is_ok)
        self.assertEqual(self.runner.identity, "")

    def assert_refused(self, result, reason_part):
        self.assertIs(result.status, Status.FAILED)
        self.assertIn(reason_part, result.reason)
        # The driver was connected, asked once, and disconnected again; no
        # parameter was read and nothing was written.
        self.assertEqual(self.driver.calls, ["connect", "idn", "disconnect"])
        self.assertIs(self.runner.state, DeviceState.ERROR)
        self.assertFalse(self.runner.is_connected)
        self.assertEqual(self.runner.identity, "")
        self.assertTrue(any(reason_part in message for message in self.recorder.logs(ERROR)))

    def test_identify_that_raises_fails_the_connect(self):
        self.driver.answer = OSError("VI_ERROR_TMO")
        self.assert_refused(self.connect(), "identify() OSError: VI_ERROR_TMO")

    def test_identify_that_returns_no_text_fails_the_connect(self):
        for answer, part in ((b"bytes", "must return text"), ("   ", "empty identity")):
            with self.subTest(answer=answer):
                self.driver.calls.clear()
                self.driver.answer = answer
                self.assert_refused(self.connect(), part)

    def test_wrong_identity_fails_as_wrong_instrument(self):
        self.driver.answer = "KEITHLEY INSTRUMENTS,MODEL 2400,1,C33"
        result = self.connect()
        self.assert_refused(result, "does not contain 'MODEL-7'")
        self.assertTrue(result.reason.startswith(WRONG_INSTRUMENT))
        state = [e for e in self.recorder.events if isinstance(e, StateChanged)][-1]
        self.assertTrue(state.reason.startswith(WRONG_INSTRUMENT))

    def test_connect_anyway_accepts_a_wrong_identity_and_logs_it(self):
        self.driver.answer = "KEITHLEY INSTRUMENTS,MODEL 2400,1,C33"
        result = self.connect(accept_identity=True)
        self.assertTrue(result.is_ok, result)
        self.assertEqual(self.runner.identity, "KEITHLEY INSTRUMENTS,MODEL 2400,1,C33")
        warnings = self.recorder.logs(WARNING)
        self.assertTrue(any(m.startswith("Connect anyway: wrong instrument?") for m in warnings), warnings)
        self.assertIn("get_bias", self.driver.calls)

    def test_the_override_is_for_one_connect_only(self):
        self.driver.answer = "OTHER"
        self.assertTrue(self.connect(accept_identity=True).is_ok)
        self.assertTrue(self.runner.disconnect(source=Source.PANEL).is_ok)
        self.driver.calls.clear()
        self.assert_refused(self.connect(), WRONG_INSTRUMENT)

    def test_a_hanging_identify_times_the_connect_out_and_reads_nothing(self):
        self.driver.block = threading.Event()
        with mock.patch.object(runner_module, "CONNECT_GRACE_S", 0.0):
            future = self.runner.submit(Operation.connect("ADDR::7", source=Source.PANEL, timeout=0.05))
        self.assertTrue(self.driver.idn_entered.wait(WAIT_S))
        result = future.result(WAIT_S + 3)
        self.assertIs(result.status, Status.TIMEOUT)
        self.assertIs(self.runner.state, DeviceState.ERROR)
        self.driver.block.set()
        # The late success is undone: the driver is disconnected again.
        self.recorder.wait_for(lambda e: isinstance(e, LogEntry) and "Late connect undone" in e.message)
        self.assertFalse(self.runner.is_connected)
        self.assertEqual(self.runner.identity, "")


class MethodIdentifyTests(ConnectSequenceTests):
    """The same sequence with ``identify`` as a device method and no expected
    identity: any non-empty answer is accepted (stripped)."""

    device_class = MethodIdnDevice

    def test_accepted_identity_then_first_reads(self):
        self.driver.answer = "ANY INSTRUMENT"
        self.assertTrue(self.connect().is_ok)
        self.assertEqual(self.runner.identity, "ANY INSTRUMENT")
        self.assertEqual(self.driver.calls[:3], ["connect", "idn", "get_bias"])

    def test_wrong_identity_fails_as_wrong_instrument(self):
        self.driver.answer = "KEITHLEY"
        self.assertTrue(self.connect().is_ok)

    test_connect_anyway_accepts_a_wrong_identity_and_logs_it = None
    test_the_override_is_for_one_connect_only = None

    def test_identify_that_returns_no_text_fails_the_connect(self):
        # The device method strips, so only a blank answer is refused.
        self.driver.answer = "   "
        self.assert_refused(self.connect(), "empty identity")


if __name__ == "__main__":
    unittest.main()
