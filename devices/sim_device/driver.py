"""Hardware layer of ``sim_device``: a plain driver over the shared simulator.

``SimDriver`` is what a real instrument driver would be: plain methods, no
threads, no Qt, no zmeter imports. The channels, arrays and faults come from
``MockDeviceSimulator`` (the same simulated instrument as ``mockDevice``, so
the same seed gives the same readings). The amplifier and cryostat values are
extras kept here; they draw no random numbers and count no simulator
operations, so they never change the measurement sequence.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable

from .simulator import MockDeviceConnectionError, MockDeviceSimulator

DEFAULT_SEED = 12345
ROOM_TEMPERATURE_K = 295.0
# First-order approach of the simulated cryostat to its setpoint.
TEMPERATURE_TAU_S = 1.0


class SimDriver:
    """Simulated instrument for ``SimDevice``.

    ``simulator`` can be injected (tests share one between devices); otherwise
    one is built with ``seed``. ``clock`` is the time source of the cryostat
    model (``time.monotonic`` by default).
    """

    def __init__(
        self,
        simulator: MockDeviceSimulator | None = None,
        *,
        seed: int = DEFAULT_SEED,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.simulator = simulator if simulator is not None else MockDeviceSimulator(seed)
        self._clock = clock
        self._lock = threading.Lock()
        self._address = ""
        self._reset_extras()

    # Lifecycle -----------------------------------------------------------

    def connect(self, address: str, timeout_s: float) -> None:
        self.simulator.connect(address)
        self._address = address

    def disconnect(self) -> None:
        self.simulator.disconnect()

    def idn(self) -> str:
        """The identity answer, like ``*IDN?``. Fault switches in the address
        (for tests and for trying the Device Manager without hardware): an
        address containing ``WRONG`` answers like another instrument, and one
        containing ``NOREPLY`` raises a timeout."""
        self._require_connected()
        if "NOREPLY" in self._address:
            raise TimeoutError("simulated instrument did not answer the identity query")
        if "WRONG" in self._address:
            return "KEITHLEY INSTRUMENTS,MODEL 2400,SIM0001,C33 (simulated wrong instrument)"
        return f"ZMeter,SimDevice,{self._address},1.0"

    @property
    def connected(self) -> bool:
        return self.simulator.connected

    @property
    def command_log(self) -> tuple[str, ...]:
        return self.simulator.command_log

    def reset(self) -> None:
        """Reset the simulator (channels 0, faults off, log cleared) and the
        extras (gain x1, output off, offset 0, cryostat at room temperature)."""
        self.simulator.reset()
        self._reset_extras()

    def stop(self) -> None:
        """Stop an in-progress simulator ramp. Safe from any thread."""
        self.simulator.force_stop()

    # Channels, arrays (shared simulator) ---------------------------------

    def set_channel_A(self, value: float) -> None:
        self.simulator.set_channel("A", value)

    def set_channel_B(self, value: float) -> None:
        self.simulator.set_channel("B", value)

    def read_channel_A(self) -> float:
        return self.simulator.read_channel("A")

    def read_channel_B(self) -> float:
        return self.simulator.read_channel("B")

    def setpoint_A(self) -> float:
        return self.simulator.channel_setpoint("A")

    def setpoint_B(self) -> float:
        return self.simulator.channel_setpoint("B")

    def read_random_channel(self) -> float:
        return self.simulator.read_random_channel()

    def read_spectrum(self) -> list[float]:
        return self.simulator.read_spectrum()

    def spectrum_shape(self) -> tuple[int]:
        return (self.simulator.SPECTRUM_PIXELS,)

    def spectrum_axis(self) -> tuple[list[float]]:
        return (self.simulator.spectrum_axis(),)

    def read_frame(self) -> list[list[float]]:
        return self.simulator.read_frame()

    def frame_shape(self) -> tuple[int, int]:
        return tuple(self.simulator.FRAME_SHAPE)

    # Faults (shared simulator) -------------------------------------------

    def get_fail_after(self) -> int:
        remaining = self.simulator.fault_state["fail_after_remaining"]
        return 0 if remaining is None else int(remaining)

    def set_fail_after(self, count: int) -> None:
        if count:
            self.simulator.activate_fail_after(count)
        else:
            self.simulator.stop_fail_after()

    def get_random_failure(self) -> float:
        return float(self.simulator.fault_state["random_failure_probability"])

    def set_random_failure(self, probability: float) -> None:
        if probability:
            self.simulator.activate_random_failure(probability)
        else:
            self.simulator.stop_random_failure()

    # Extras: amplifier ---------------------------------------------------

    def get_gain(self) -> int:
        with self._lock:
            return self._gain

    def set_gain(self, gain: int) -> None:
        self._require_connected()
        with self._lock:
            self._gain = int(gain)

    def get_output_enabled(self) -> bool:
        with self._lock:
            return self._output_enabled

    def set_output_enabled(self, enabled: bool) -> None:
        self._require_connected()
        with self._lock:
            self._output_enabled = bool(enabled)

    def get_offset(self) -> float:
        with self._lock:
            return self._offset

    def set_offset(self, offset: float) -> None:
        self._require_connected()
        with self._lock:
            self._offset = float(offset)

    def read_xy(self) -> tuple[float, float]:
        """Amplifier outputs: X = gain * A + offset, Y = gain * B, from the
        noise-free channel setpoints; both 0 while the output is off."""
        a = self.simulator.channel_setpoint("A")
        b = self.simulator.channel_setpoint("B")
        with self._lock:
            if not self._output_enabled:
                return 0.0, 0.0
            return self._gain * a + self._offset, self._gain * b

    # Extras: cryostat ----------------------------------------------------

    def read_temperature(self) -> float:
        self._require_connected()
        with self._lock:
            return self._temperature_at(self._clock())

    def get_temperature_setpoint(self) -> float:
        with self._lock:
            return self._temperature_setpoint

    def set_temperature_setpoint(self, kelvin: float) -> None:
        self._require_connected()
        with self._lock:
            now = self._clock()
            self._temperature_start = self._temperature_at(now)
            self._temperature_since = now
            self._temperature_setpoint = float(kelvin)

    # Internals -----------------------------------------------------------

    def _temperature_at(self, now: float) -> float:
        elapsed = max(0.0, now - self._temperature_since)
        weight = math.exp(-elapsed / TEMPERATURE_TAU_S)
        target = self._temperature_setpoint
        return target + (self._temperature_start - target) * weight

    def _require_connected(self) -> None:
        if not self.simulator.connected:
            raise MockDeviceConnectionError("Simulated device is not connected.")

    def _reset_extras(self) -> None:
        with self._lock:
            self._gain = 1
            self._output_enabled = False
            self._offset = 0.0
            self._temperature_setpoint = ROOM_TEMPERATURE_K
            self._temperature_start = ROOM_TEMPERATURE_K
            self._temperature_since = self._clock()
