"""``SimDevice``: the built-in declarative mock device (v2 phase 1, PR 8).

It declares the scan channels of the legacy ``mockDevice`` over the same
simulated instrument, so a scan with the same seed records the same data:

* control and readout ``channel_A``, ``channel_B``;
* ramped control ``ramp_channel_A``, ``ramp_channel_B`` (10 V/s in 0.1 V
  steps, like the mock's 0.01 V every 1 ms). The Runner ramps them, so a
  ramp is stopped by the panel's Stop or a scan Stop. They read the noise-free setpoint,
  which makes them readout channels too (the mock's are write-only);
* readout ``random_channel``;
* arrays ``spectrum`` (64 pixels with a wavelength axis) and ``frame``
  (8 x 12).

Fault injection (fail-after, random failure) is a group of panel
parameters, and ``reset`` is the standard action. The simulator's range
rejection is not exposed: the declared limits (-10 to 10 V) already refuse an
out-of-range value before the simulator sees it. The extras show the
rest of the SDK: a ``Choice`` (``gain``), a ``MultiParameter`` (``X``, ``Y``),
a polled cryostat ``temperature`` with ``Stable``, a safe value
(``output_enabled`` is turned off only by the Runner's force stop; disconnect
and program close leave it as it is) and an unlimited parameter (``offset``).
The extras never touch the simulator's random numbers.

``identify`` reads the simulated ``*IDN?`` answer; see ``SimDriver.idn`` for
the two address fault switches (``WRONG``, ``NOREPLY``).
"""

from zcore.devices import (
    ArrayParameter,
    Choice,
    Connection,
    Device,
    MultiParameter,
    Parameter,
    Ramp,
    Stable,
    unlimited,
)

from .driver import SimDriver

CHANNEL_LIMITS_V = (-10.0, 10.0)
# Same speed as the mock's simulator ramp (0.01 V per 1 ms), in steps the
# Runner can time: 0.1 V every 10 ms.
CHANNEL_RAMP = Ramp(rate=10.0, interval=0.01)


class SimDevice(Device):
    driver_class = SimDriver
    connection = Connection(address=str, timeout_s=2.0)
    # Verified connection (ADR 005). An address containing WRONG answers like
    # another instrument; one containing NOREPLY does not answer.
    identify = "idn"
    identity_contains = "SimDevice"

    # Channels ------------------------------------------------------------
    channel_A = Parameter(
        float, unit="V", limits=CHANNEL_LIMITS_V, get="read_channel_A", set="set_channel_A",
        scan=True, group="Channels", order=0, doc="Direct write; read adds 1 mV noise.",
    )
    channel_B = Parameter(
        float, unit="V", limits=CHANNEL_LIMITS_V, get="read_channel_B", set="set_channel_B",
        scan=True, group="Channels", order=1, doc="Direct write; read adds 1 mV noise.",
    )
    ramp_channel_A = Parameter(
        float, unit="V", limits=CHANNEL_LIMITS_V, get="setpoint_A", set="set_channel_A",
        ramp=CHANNEL_RAMP, scan=True, group="Channels", order=2,
        doc="Ramped write of channel A; reads the setpoint without noise.",
    )
    ramp_channel_B = Parameter(
        float, unit="V", limits=CHANNEL_LIMITS_V, get="setpoint_B", set="set_channel_B",
        ramp=CHANNEL_RAMP, scan=True, group="Channels", order=3,
        doc="Ramped write of channel B; reads the setpoint without noise.",
    )
    random_channel = Parameter(
        float, get="read_random_channel", scan=True, group="Channels", order=4,
        doc="Pseudo-random value, mean 0, sigma 1 (seeded).",
    )
    spectrum = ArrayParameter(
        ("pixel",), "spectrum_shape", "spectrum_axis", unit="counts", get="read_spectrum",
    )
    frame = ArrayParameter(("row", "column"), "frame_shape", unit="counts", get="read_frame")

    # Fault injection -----------------------------------------------------
    fail_after = Parameter(
        int, limits=(0, 1_000_000), get="get_fail_after", set="set_fail_after", group="Faults",
        doc="The Nth next channel or array operation fails once (0 = off).",
    )
    random_failure = Parameter(
        float, limits=(0.0, 1.0), get="get_random_failure", set="set_random_failure",
        group="Faults", doc="Probability that a channel or array operation fails (0 = off).",
    )

    # Extras: amplifier ---------------------------------------------------
    gain = Parameter(
        Choice({"x1": 1, "x10": 10, "x100": 100}), get="get_gain", set="set_gain",
        snapshot=True, group="Amplifier", doc="Scales the X and Y outputs.",
    )
    output_enabled = Parameter(
        bool, get="get_output_enabled", set="set_output_enabled", safe=False,
        group="Amplifier", doc="X and Y read 0 while off. Disconnect and program close keep it.",
    )
    offset = Parameter(
        float, unit="V", get="get_offset", set="set_offset",
        limits=unlimited("software offset added to X; the simulator has no range for it"),
        group="Amplifier", doc="Added to X.",
    )
    outputs = MultiParameter(("X", "Y"), get="read_xy", unit="V")

    # Extras: cryostat ----------------------------------------------------
    temperature = Parameter(
        float, unit="K", get="read_temperature", scan=True, snapshot=True, poll=1.0,
        stable=Stable(tolerance=0.05, duration_s=0.5, timeout_s=30.0), group="Cryostat",
        doc="Approaches the setpoint with a 1 s time constant.",
    )
    temperature_setpoint = Parameter(
        float, unit="K", limits=(1.5, 400.0), get="get_temperature_setpoint",
        set="set_temperature_setpoint", group="Cryostat",
    )

    # Standard action and lifecycle ---------------------------------------
    def reset(self):
        """Channels to 0, faults off, extras to defaults, command log cleared."""
        self.driver.reset()

    def stop_hardware(self):
        self.driver.stop()
