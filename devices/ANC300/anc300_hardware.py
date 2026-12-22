"""Serial transport for the attocube ANC300 console protocol.

Construction never opens a port and connecting never changes an output. Every
command is answered with optional data lines followed by ``OK`` or ``ERROR``.
"""
import math
import re
import threading
import time

BAUDRATE = 38400
COMMAND_TIMEOUT_S = 2.0
IDENTITY = "anc300"  # Part of the answer to ``ver``.

# Lab wiring: scan channel -> ANM150 stepper axis, and the ANM200 scanner axes.
STEPPER_AXES = {"x": 3, "y": 4, "z": 5}
SCANNER_AXES = (1, 2)

# Coarse (stepping) mode limit in the ANPx101/LT and ANPz102/LT specifications.
# The ANM150 module itself can output 150 V.
MAX_STEP_VOLTAGE = 60.0
FREQUENCY_RANGE_HZ = (1, 10000)


class CommandRejected(RuntimeError):
    """The controller answered ERROR; the command had no effect."""


class LinkError(RuntimeError):
    """No complete answer; whether the command ran is unknown."""


def number(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def check_voltage(volts):
    volts = number(volts, "Step voltage")
    if not 0 <= volts <= MAX_STEP_VOLTAGE:
        raise ValueError(f"Step voltage {volts:g} V is outside 0 to {MAX_STEP_VOLTAGE:g} V")
    return volts


def check_frequency(hertz):
    hertz = number(hertz, "Step frequency")
    low, high = FREQUENCY_RANGE_HZ
    if not low <= hertz <= high or hertz != int(hertz):
        raise ValueError(f"Step frequency {hertz:g} Hz is not a whole number from {low} to {high} Hz")
    return int(hertz)


class Anc300Hardware:
    def __init__(self, *, serial_factory=None):
        self.serial_factory = serial_factory
        self.serial = None
        self.address = ""
        self.version = ""
        self._out_of_step = False  # A late answer may still arrive.
        self._lock = threading.RLock()

    @property
    def connected(self):
        return self.serial is not None

    # ---- connection -------------------------------------------------
    def connect(self, address):
        """Open the port and confirm that an ANC300 answers. Sends no output command."""
        with self._lock:
            address = str(address).strip()
            if self.connected:
                if address != self.address:
                    raise RuntimeError("Disconnect before changing the COM port")
                return
            if not address:
                raise ValueError("Enter the ANC300 COM port")
            factory = self.serial_factory
            if factory is None:
                import serial
                factory = serial.Serial
            self.serial = factory(port=address, baudrate=BAUDRATE, timeout=0.05, write_timeout=2)
            try:
                self._out_of_step = False
                self.query("echo off")
                self.version = " ".join(self.query("ver"))
                if IDENTITY not in self.version.lower():
                    raise RuntimeError(f"The device on {address} is not an ANC300: {self.version!r}")
                self.address = address
            except Exception:
                self.disconnect()
                raise

    def disconnect(self):
        """Close the port only. Modes and outputs stay as they are."""
        with self._lock:
            port, self.serial = self.serial, None
            if port is not None:
                port.close()

    # ---- protocol ---------------------------------------------------
    def query(self, command, timeout_s=COMMAND_TIMEOUT_S):
        """Send one command and return its data lines."""
        with self._lock:
            if not self.connected:
                raise RuntimeError("Connect the ANC300 first")
            if self._out_of_step:
                self._resynchronize()
            self._write(command)
            return self._read_answer(command, timeout_s)

    def _write(self, command):
        try:
            self.serial.reset_input_buffer()
            self.serial.write((command + "\r\n").encode("ascii"))
        except Exception as exc:
            self._out_of_step = True
            raise LinkError(f"Could not send {command!r}: {exc}") from exc

    def _read_answer(self, command, timeout_s):
        lines, pending = [], b""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                pending += self.serial.readline()
            except Exception as exc:
                self._out_of_step = True
                raise LinkError(f"Lost the connection during {command!r}: {exc}") from exc
            if not pending.endswith(b"\n"):
                continue  # Nothing yet, or a line that is still arriving.
            line, pending = pending.decode("ascii", "replace").strip(), b""
            line = line.removeprefix(">").strip()
            if line == "OK":
                return lines
            if line == "ERROR":
                raise CommandRejected(f"ANC300 rejected {command!r}: {' '.join(lines) or 'no reason given'}")
            if line and line != command:  # Skip blank lines and the command echo.
                lines.append(line)
        self._out_of_step = True
        raise LinkError(f"No answer to {command!r} within {timeout_s:g} s")

    def _resynchronize(self):
        """Discard late answers until the answer to a new ``ver`` arrives."""
        self._write("ver")
        deadline = time.monotonic() + COMMAND_TIMEOUT_S
        while True:
            try:
                answer = self._read_answer("ver", max(0.0, deadline - time.monotonic()))
            except CommandRejected:
                continue
            if IDENTITY in " ".join(answer).lower():
                self._out_of_step = False
                return

    def _value(self, command, name):
        lines = self.query(command)
        for line in lines:
            match = re.match(rf"{name}\s*=\s*(\S+)", line, re.IGNORECASE)
            if match:
                return match[1]
        raise LinkError(f"Unexpected answer to {command!r}: {lines!r}")

    def _number(self, command, name):
        text = self._value(command, name)
        try:
            return number(text, name)
        except ValueError as exc:
            raise LinkError(f"Unexpected answer to {command!r}: {text!r}") from exc

    # ---- settings ---------------------------------------------------
    def read_mode(self, axis):
        return self._value(f"getm {axis}", "mode").lower()

    def read_voltage(self, axis):
        return self._number(f"getv {axis}", "voltage")

    def read_frequency(self, axis):
        return self._number(f"getf {axis}", "frequency")

    def read_dc_input(self, axis):
        return self._value(f"getdci {axis}", "dcin").lower() == "on"

    def write_mode(self, axis, mode):
        """Switch the mode if needed and confirm it."""
        if self.read_mode(axis) == mode:
            return
        self.query(f"setm {axis} {mode}")
        actual = self.read_mode(axis)
        if actual != mode:
            raise RuntimeError(f"Axis {axis} stayed in mode {actual!r} instead of {mode!r}")

    def write_dc_input(self, axis, enabled):
        """Switch the DC input if needed and confirm it."""
        if self.read_dc_input(axis) is bool(enabled):
            return
        self.query(f"setdci {axis} {'on' if enabled else 'off'}")
        if self.read_dc_input(axis) is not bool(enabled):
            raise RuntimeError(f"Axis {axis} DC input did not switch {'on' if enabled else 'off'}")

    def write_voltage(self, axis, volts):
        self.query(f"setv {axis} {check_voltage(volts):.3f}")

    def write_frequency(self, axis, hertz):
        self.query(f"setf {axis} {check_frequency(hertz)}")

    # ---- motion -----------------------------------------------------
    def step(self, axis, steps, frequency_hz):
        """Send signed ``steps`` and wait until the controller has finished them.

        ``CommandRejected`` means nothing moved. ``LinkError`` means the number
        of completed steps is unknown.
        """
        with self._lock:
            self.query(f"{'stepu' if steps > 0 else 'stepd'} {axis} {abs(steps)}")
            try:
                self.query(f"stepw {axis}", abs(steps) / frequency_hz + COMMAND_TIMEOUT_S)
            except CommandRejected as exc:
                raise LinkError(f"The end of the move was not confirmed: {exc}") from exc
