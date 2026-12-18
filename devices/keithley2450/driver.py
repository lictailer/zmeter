"""Hardware layer of ``keithley2450``: plain SCPI calls, no threads, no Qt.

The driver speaks the 2450's own SCPI command set (not the 2400 emulation).
It never sends ``*RST``, never changes a range, a source limit or the output
on its own, and sends nothing that changes the output on disconnect. The only
configuration it may write without being asked is the measure function, when
it does not match the source function (source voltage measures current and
source current measures voltage); ranges are kept per function by the
instrument, so this does not change them.

The VISA session comes from the shared ``VisaRuntime`` (``visa``), so the
application keeps one ``ResourceManager``.
"""

from __future__ import annotations

import math

# Source function as the instrument answers ``:SOUR:FUNC?`` -> the function
# it measures in this driver.
MEASURE_OF_SOURCE = {"VOLT": "CURR", "CURR": "VOLT"}
SOURCE_FUNCTIONS = tuple(MEASURE_OF_SOURCE)

# One trigger, source value (read back) and measurement in one answer.
READ_COMMAND = ':READ? "defbuffer1", SOUR, READ'

# VISA timeout of one query. Shorter than the connect budget, so a query
# without an answer fails inside the connect instead of after it.
QUERY_TIMEOUT_S = 2.0

COMMAND_SET_HELP = (
    "set the 2450's command set to SCPI on the front panel "
    "(MENU > System > Settings > Command Set > SCPI) and restart it"
)


class Keithley2450Error(RuntimeError):
    """The instrument answered something this driver cannot use."""


def _number(text: str, what: str) -> float:
    try:
        value = float(str(text).strip())
    except ValueError:
        raise Keithley2450Error(f"{what}: expected a number, got {text!r}") from None
    if not math.isfinite(value):
        raise Keithley2450Error(f"{what}: got {text!r}")
    return value


def _value_text(value: float) -> str:
    return f"{float(value):.10g}"


class Keithley2450Driver:
    """SCPI driver for one Keithley 2450 SourceMeter."""

    def __init__(self, visa=None):
        self.visa = visa
        self._lease = None
        self.instrument = None
        self.address = ""
        # Source function the driver last read or wrote: "VOLT" or "CURR".
        self.source_function = ""

    # Lifecycle -----------------------------------------------------------

    def connect(self, address: str, timeout_s: float) -> None:
        """Open the session and check the command set. Reads only, except the
        measure function when it does not match the source function."""
        if self.visa is None:
            raise Keithley2450Error("no shared VISA runtime was given to the driver")
        lease = self.visa.open_resource(f"keithley2450:{id(self):x}", address)
        try:
            instrument = lease.resource
            query_s = min(QUERY_TIMEOUT_S, max(0.1, float(timeout_s) / 2))
            instrument.timeout = int(round(query_s * 1000))
            instrument.read_termination = "\n"
            instrument.write_termination = "\n"
            self._lease, self.instrument, self.address = lease, instrument, str(address)
            self._device_clear()
            self._check_command_set()
            self.read_source_function()
            self._match_measure_function()
        except BaseException:
            self.disconnect()
            raise

    def disconnect(self) -> None:
        """Close the session. Sends nothing: the output, its level and every
        setting stay as they are."""
        lease, self._lease, self.instrument = self._lease, None, None
        self.source_function = ""
        if lease is not None:
            lease.close()

    def _device_clear(self) -> None:
        """Device clear (GPIB SDC): drops a reply or a command left half done
        by an earlier session, for example a query cut off by a disconnect.
        It changes no setting and not the output. Interfaces without it are
        skipped."""
        clear = getattr(self.instrument, "clear", None)
        if clear is None:
            return
        try:
            clear()
        except Exception:
            pass

    def _check_command_set(self) -> None:
        """``*IDN?`` first (every command set answers it), then ``*LANG?``."""
        try:
            identity = self.query("*IDN?")
        except Exception as exc:
            raise Keithley2450Error(
                f"*IDN? got no answer ({type(exc).__name__}: {exc}); check the address, "
                "the cable, and that no other program holds this instrument"
            ) from exc
        if "2450" not in identity:
            hint = ""
            if "2400" in identity:
                hint = f"; if this is a 2450 in 2400 emulation, {COMMAND_SET_HELP}"
            raise Keithley2450Error(f"*IDN? answered {identity!r}, not a 2450{hint}")
        try:
            language = self.query("*LANG?").strip().strip('"').upper()
        except Exception as exc:
            raise Keithley2450Error(
                f"{identity} gave no usable answer to *LANG? ({type(exc).__name__}: {exc}); "
                f"{COMMAND_SET_HELP}"
            ) from exc
        if language != "SCPI":
            raise Keithley2450Error(f"the command set is {language!r}; {COMMAND_SET_HELP}")

    # Plain I/O -------------------------------------------------------------

    def _require(self):
        if self.instrument is None:
            raise Keithley2450Error("not connected")
        return self.instrument

    def write(self, command: str) -> None:
        self._require().write(command)

    def query(self, command: str) -> str:
        return str(self._require().query(command)).strip()

    def idn(self) -> str:
        return self.query("*IDN?")

    # Source function -------------------------------------------------------

    def read_source_function(self) -> str:
        answer = self.query(":SOUR:FUNC?").strip('"').upper()
        function = next((f for f in SOURCE_FUNCTIONS if answer.startswith(f)), "")
        if not function:
            raise Keithley2450Error(f":SOUR:FUNC? answered {answer!r}")
        self.source_function = function
        return function

    def set_source_function(self, function: str) -> None:
        """Change what is sourced; the output state is not touched here."""
        function = str(function).upper()
        if function not in SOURCE_FUNCTIONS:
            raise Keithley2450Error(f"unknown source function {function!r}")
        self.write(f":SOUR:FUNC {function}")
        self.source_function = function
        self._match_measure_function()

    def _match_measure_function(self) -> None:
        wanted = MEASURE_OF_SOURCE[self.source_function]
        answer = self.query(":SENS:FUNC?").strip().strip('"').upper()
        if not answer.startswith(wanted):
            self.write(f':SENS:FUNC "{wanted}"')

    # Source levels ----------------------------------------------------------

    def get_source_voltage(self) -> float:
        """The programmed voltage level. Reads the source function too, so a
        change made on the front panel is seen before a ramp starts."""
        self.read_source_function()
        return _number(self.query(":SOUR:VOLT?"), ":SOUR:VOLT?")

    def get_source_current(self) -> float:
        self.read_source_function()
        return _number(self.query(":SOUR:CURR?"), ":SOUR:CURR?")

    def set_source_voltage(self, value: float) -> None:
        self._refuse_unless("VOLT", "source_voltage")
        self.write(f":SOUR:VOLT {_value_text(value)}")

    def set_source_current(self, value: float) -> None:
        self._refuse_unless("CURR", "source_current")
        self.write(f":SOUR:CURR {_value_text(value)}")

    def _refuse_unless(self, function: str, name: str) -> None:
        if self.source_function != function:
            sourcing = {"VOLT": "voltage", "CURR": "current"}.get(self.source_function, "?")
            raise Keithley2450Error(
                f"{name} refused: the 2450 is sourcing {sourcing}; change source_mode on the panel"
            )

    # Output -----------------------------------------------------------------

    def get_output(self) -> bool:
        return self.query(":OUTP?").strip() in ("1", "ON")

    def set_output(self, on: bool) -> None:
        self.write(":OUTP ON" if on else ":OUTP OFF")

    # Measurement -------------------------------------------------------------

    def read_voltage_current(self) -> tuple[float, float]:
        """One trigger: ``(voltage, current)``. The source value comes from the
        reading (source readback), the other from the measurement."""
        answer = self.query(READ_COMMAND)
        parts = [part for part in answer.split(",") if part.strip()]
        if len(parts) != 2:
            raise Keithley2450Error(f"READ? answered {answer!r}, expected source,measurement")
        source = _number(parts[0], "READ? source")
        measured = _number(parts[1], "READ? measurement")
        if self.source_function == "CURR":
            return measured, source
        return source, measured

    def get_nplc(self) -> float:
        measure = MEASURE_OF_SOURCE.get(self.source_function, "CURR")
        return _number(self.query(f":SENS:{measure}:NPLC?"), "NPLC")

    def set_nplc(self, value: float) -> None:
        """Same integration time for both measure functions, so a mode change
        keeps it."""
        text = _value_text(value)
        self.write(f":SENS:CURR:NPLC {text}")
        self.write(f":SENS:VOLT:NPLC {text}")

    # Limits (read only: set them on the front panel) -------------------------

    def get_current_limit(self) -> float:
        return _number(self.query(":SOUR:VOLT:ILIM?"), "current limit")

    def get_voltage_limit(self) -> float:
        return _number(self.query(":SOUR:CURR:VLIM?"), "voltage limit")

    def get_limit_tripped(self) -> bool:
        if self.source_function == "CURR":
            answer = self.query(":SOUR:CURR:VLIM:TRIP?")
        else:
            answer = self.query(":SOUR:VOLT:ILIM:TRIP?")
        return answer.strip() in ("1", "ON")

    def get_error_count(self) -> int:
        return int(_number(self.query(":SYST:ERR:COUN?"), "error count"))
