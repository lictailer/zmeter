"""A fake Keithley 2450 behind a fake VISA manager, for tests.

It understands the SCPI commands the driver sends, keeps the instrument
state, and records every command in ``log``. ``front_panel`` changes state
without a command, like a person at the instrument.
"""

from __future__ import annotations

import threading

from core.shared_runtime.visa import VisaRuntime


class Fake2450:
    def __init__(self, *, language="SCPI", idn="KEITHLEY INSTRUMENTS,MODEL 2450,04400000,1.7.3"):
        self.language = language
        self.idn = idn
        self.source_function = "VOLT"
        self.sense_function = "CURR"
        self.levels = {"VOLT": 0.0, "CURR": 0.0}
        self.output = False
        self.nplc = {"CURR": 1.0, "VOLT": 1.0}
        # Already set up as ZMeter's connect wants it, except the output.
        self.ilim = 1e-7
        self.vlim = 21.0
        self.delay_auto = {"VOLT": True, "CURR": True}
        self.readback = {"VOLT": True, "CURR": True}
        self.backlight = "ON50"
        self.current_range = 1e-6
        self.current_range_auto = False
        self.tripped = False
        self.resistance = 1e6  # ohm, for the simulated measurement
        self.errors = []
        self.log = []
        self.ignored = ()  # settings the instrument refuses without an answer
        self.closed = False
        # A reply left unread by an interrupted session: the next query
        # fails until a device clear.
        self.stale_reply = None
        self.timeout = None
        self.read_termination = None
        self.write_termination = None
        self._lock = threading.Lock()

    # VISA resource ---------------------------------------------------------

    def write(self, command):
        with self._lock:
            self.log.append(command)
            self._write(command.strip())

    def query(self, command):
        with self._lock:
            self.log.append(command)
            if self.stale_reply is not None:
                raise OSError("VI_ERROR_IO: Could not perform operation because of I/O error.")
            return self._query(command.strip()) + "\n"

    def close(self):
        self.closed = True

    def clear(self):
        """Device clear: drops a pending reply; settings and output stay."""
        with self._lock:
            self.log.append("<device clear>")
            self.stale_reply = None

    # Behaviour -------------------------------------------------------------

    def _write(self, command):
        head, _, argument = command.partition(" ")
        head = head.upper()
        if head in self.ignored:
            return
        if head == ":SOUR:FUNC":
            self.source_function = argument.strip().upper()[:4]
        elif head == ":SENS:FUNC":
            self.sense_function = argument.strip().strip('"').upper()[:4]
        elif head == ":SOUR:VOLT":
            self.levels["VOLT"] = float(argument)
        elif head == ":SOUR:CURR":
            self.levels["CURR"] = float(argument)
        elif head == ":OUTP":
            self.output = argument.strip().upper() in ("ON", "1")
        elif head in (":SENS:CURR:NPLC", ":SENS:VOLT:NPLC"):
            self.nplc[head.split(":")[2]] = float(argument)
        elif head == ":SOUR:VOLT:ILIM":
            self.ilim = float(argument)
        elif head == ":SOUR:CURR:VLIM":
            self.vlim = float(argument)
        elif head in (":SOUR:VOLT:DEL:AUTO", ":SOUR:CURR:DEL:AUTO"):
            self.delay_auto[head.split(":")[2]] = argument.strip().upper() in ("ON", "1")
        elif head in (":SOUR:VOLT:READ:BACK", ":SOUR:CURR:READ:BACK"):
            self.readback[head.split(":")[2]] = argument.strip().upper() in ("ON", "1")
        elif head == ":SENS:CURR:RANG":
            self.current_range = float(argument)
            self.current_range_auto = False
        elif head == ":SENS:CURR:RANG:AUTO":
            self.current_range_auto = argument.strip().upper() in ("ON", "1")
        elif head == ":DISP:LIGH:STAT":
            self.backlight = argument.strip().upper()
        else:
            self.errors.append(f"-113,Undefined header;{command}")

    def _query(self, command):
        upper = command.upper()
        if upper == "*LANG?":
            if self.language is None:
                raise TimeoutError("VI_ERROR_TMO")
            return self.language
        if upper == "*IDN?":
            return self.idn
        if upper == ":SOUR:FUNC?":
            return self.source_function
        if upper == ":SENS:FUNC?":
            return f'"{self.sense_function}:DC"'
        if upper == ":SOUR:VOLT?":
            return f"{self.levels['VOLT']:.6E}"
        if upper == ":SOUR:CURR?":
            return f"{self.levels['CURR']:.6E}"
        if upper == ":OUTP?":
            return "1" if self.output else "0"
        if upper in (":SENS:CURR:NPLC?", ":SENS:VOLT:NPLC?"):
            return f"{self.nplc[upper.split(':')[2]]:g}"
        if upper == ":SOUR:VOLT:ILIM?":
            return f"{self.ilim:.6E}"
        if upper == ":SOUR:CURR:VLIM?":
            return f"{self.vlim:.6E}"
        if upper in (":SOUR:VOLT:ILIM:TRIP?", ":SOUR:CURR:VLIM:TRIP?"):
            return "1" if self.tripped else "0"
        if upper in (":SOUR:VOLT:DEL:AUTO?", ":SOUR:CURR:DEL:AUTO?"):
            return "1" if self.delay_auto[upper.split(":")[2]] else "0"
        if upper in (":SOUR:VOLT:READ:BACK?", ":SOUR:CURR:READ:BACK?"):
            return "1" if self.readback[upper.split(":")[2]] else "0"
        if upper == ":SENS:CURR:RANG?":
            return f"{self.current_range:.6E}"
        if upper == ":SENS:CURR:RANG:AUTO?":
            return "1" if self.current_range_auto else "0"
        if upper == ":DISP:LIGH:STAT?":
            return self.backlight
        if upper == ":SYST:ERR:COUN?":
            return str(len(self.errors))
        if upper == ':READ? "DEFBUFFER1", SOUR, READ':
            source = self.levels[self.source_function] if self.output else 0.0
            if self.source_function == "VOLT":
                measured = source / self.resistance
            else:
                measured = source * self.resistance
            return f"{source:.6E},{measured:.6E}"
        self.errors.append(f"-113,Undefined header;{command}")
        raise TimeoutError(f"VI_ERROR_TMO ({command})")

    def front_panel(self, **changes):
        with self._lock:
            for name, value in changes.items():
                if name == "voltage":
                    self.levels["VOLT"] = value
                elif name == "current":
                    self.levels["CURR"] = value
                else:
                    setattr(self, name, value)

    def commands(self):
        with self._lock:
            return list(self.log)

    def clear_log(self):
        with self._lock:
            self.log.clear()


class FakeManager:
    def __init__(self, instruments):
        self.instruments = instruments

    def open_resource(self, address, **_kwargs):
        try:
            return self.instruments[address]
        except KeyError:
            raise OSError(f"no instrument at {address}") from None

    def list_resources(self, _query="?*::INSTR"):
        return tuple(self.instruments)

    def close(self):
        pass


def fake_visa(instruments):
    """A real ``VisaRuntime`` whose ResourceManager serves ``instruments``
    (``{address: Fake2450}``)."""
    return VisaRuntime(manager_factory=lambda *_args, **_kwargs: FakeManager(instruments))
