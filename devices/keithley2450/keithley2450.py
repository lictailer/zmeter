"""``Keithley2450``: declarative Keithley 2450 SourceMeter (ADR 004).

Two modes, chosen on the panel (``source_mode``):

* source voltage, measure current: ``source_voltage`` is the scan control
  channel; ``voltage`` (source readback) and ``current`` are read with one
  trigger;
* source current, measure voltage: ``source_current`` is the control
  channel; the same ``voltage`` and ``current`` readouts.

A scan write to the source of the other mode is refused with an error. Both
sources always ramp (20 steps per second). A ramp first reads the programmed
level and the source function from the instrument, so a change made on the
front panel is the start point. A move within the ramp threshold of that
start is one write. Ramp rates and thresholds are panel settings, kept per
VISA address in ``config/keithley2450.json``.

Connect initializes the instrument when it differs (current limit and fixed
current range, both panel settings with the defaults 100 nA and 1 uA, voltage
limit 21 V, source delay auto, readback on, backlight on, output on; see ``Keithley2450Driver.initialize``). The device
changes no other range and never resets the instrument; disconnect and shutdown
leave the output and its level unchanged (there is no safe value).

Panel: Connection, Source, Measurement (the voltage and current readings),
Settings (NPLC, current limit and range, ramp settings).
"""

from __future__ import annotations

import json
import math
import os
import threading
from pathlib import Path

from zcore.devices import Choice, Connection, Device, MultiParameter, Parameter, Ramp

from .driver import CURRENT_LIMIT_A, CURRENT_RANGE_A, Keithley2450Driver

# Instrument maxima (2450 data sheet: 210 V, 1.05 A). Hardware limits are set
# on the front panel; these only refuse values the instrument cannot source.
VOLTAGE_LIMITS = (-210.0, 210.0)
CURRENT_LIMITS = (-1.05, 1.05)
RAMP_INTERVAL_S = 0.05  # 20 steps per second (a level change takes 18 ms on the 1 uA range)

SETTINGS_PATH = Path("config") / "keithley2450.json"
CURRENT_RANGES = {
    "10 nA": 1e-8, "100 nA": 1e-7, "1 uA": 1e-6, "10 uA": 1e-5, "100 uA": 1e-4,
    "1 mA": 1e-3, "10 mA": 1e-2, "100 mA": 0.1, "1 A": 1.0,
}
DEFAULT_SETTINGS = {
    "current_limit": CURRENT_LIMIT_A,
    "current_range": CURRENT_RANGE_A,
    "voltage_ramp_rate": 1.0,  # V/s
    "voltage_ramp_threshold": 0.5,  # V
    "current_ramp_rate": 1e-6,  # A/s
    "current_ramp_threshold": 0.25e-6,  # A
}
SETTING_LIMITS = {
    "current_limit": (1e-9, 1.05),
    "current_range": (1e-8, 1.0),
    "voltage_ramp_rate": (1e-3, 100.0),
    "voltage_ramp_threshold": (0.0, 210.0),
    "current_ramp_rate": (1e-12, 1.0),
    "current_ramp_threshold": (0.0, 1.05),
}

_settings_lock = threading.Lock()


def _valid_setting(name, value) -> bool:
    low, high = SETTING_LIMITS[name]
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and low <= value <= high
    )


def _read_settings_file(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_settings(path: Path, address: str) -> dict:
    """The saved settings of ``address``; defaults for anything missing
    or invalid."""
    with _settings_lock:
        saved = _read_settings_file(path).get(str(address), {})
    settings = dict(DEFAULT_SETTINGS)
    if isinstance(saved, dict):
        for name, value in saved.items():
            if name in settings and _valid_setting(name, value):
                settings[name] = float(value)
    return settings


def save_settings(path: Path, address: str, settings: dict) -> None:
    """Store ``settings`` for ``address``; other addresses are kept."""
    with _settings_lock:
        data = _read_settings_file(path)
        data[str(address)] = {name: float(settings[name]) for name in DEFAULT_SETTINGS}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)


def _setting(name):
    def get(device):
        return device.settings[name]

    def set_(device, value):
        send = getattr(device.driver, f"set_{name}", None)
        if send is not None:  # the instrument has it too
            send(float(value))
        updated = dict(device.settings, **{name: float(value)})
        save_settings(device.settings_path, device.driver.address, updated)
        device.settings = updated

    return get, set_


_vrate_get, _vrate_set = _setting("voltage_ramp_rate")
_vthr_get, _vthr_set = _setting("voltage_ramp_threshold")
_irate_get, _irate_set = _setting("current_ramp_rate")
_ithr_get, _ithr_set = _setting("current_ramp_threshold")

_ilimit_set = _setting("current_limit")[1]
_irange_set = _setting("current_range")[1]


class Keithley2450(Device):
    driver_class = Keithley2450Driver
    runtime_services = ("visa",)
    connection = Connection(address=str, timeout_s=5.0)
    identify = "idn"
    identity_contains = "2450"

    # Source --------------------------------------------------------------
    source_mode = Parameter(
        Choice({"voltage": "VOLT", "current": "CURR"}),
        get="read_source_function", set="set_source_function", group="Source", order=0,
        doc="Source voltage (measure current) or source current (measure voltage). "
        "Allowed with the output on; the output state is not changed.",
    )
    output = Parameter(
        bool, get="get_output", set="set_output", group="Source", order=1,
        doc="Output on/off. Connect turns it on if it is off; disconnect and shutdown leave it.",
    )
    source_voltage = Parameter(
        float, unit="V", limits=VOLTAGE_LIMITS, get="get_source_voltage",
        set="set_source_voltage", scan=True, group="Source", order=2,
        ramp=Ramp(rate="voltage_ramp_rate", interval=RAMP_INTERVAL_S,
                  threshold="voltage_ramp_threshold"),
        doc="Programmed voltage level. Refused while sourcing current.",
    )
    source_current = Parameter(
        float, unit="A", limits=CURRENT_LIMITS, get="get_source_current",
        set="set_source_current", scan=True, group="Source", order=3,
        ramp=Ramp(rate="current_ramp_rate", interval=RAMP_INTERVAL_S,
                  threshold="current_ramp_threshold"),
        doc="Programmed current level. Refused while sourcing voltage.",
    )

    # Measurement ---------------------------------------------------------
    measurement = MultiParameter(
        ("voltage", "current"), get="read_voltage_current", unit={"voltage": "V", "current": "A"},
        group="Measurement", order=10,
    )

    # Settings (saved in config/keithley2450.json) -----------
    nplc = Parameter(
        float, limits=(0.01, 10.0), get="get_nplc", set="set_nplc", snapshot=True,
        group="Settings", order=20,
        doc="Integration time in power line cycles (both measure functions).",
    )

    current_limit = Parameter(
        float, unit="A", limits=SETTING_LIMITS["current_limit"], get="get_current_limit",
        set=_ilimit_set, snapshot=True, group="Settings", order=30,
        doc="Highest current while sourcing voltage. Saved, and set again at each connect.",
    )
    current_range = Parameter(
        Choice(CURRENT_RANGES), get="get_current_range",
        set=_irange_set, snapshot=True, group="Settings", order=31,
        doc="Fixed range of the current measurement. Saved, and set again at each connect.",
    )
    voltage_ramp_rate = Parameter(
        float, unit="V/s", limits=SETTING_LIMITS["voltage_ramp_rate"], get=_vrate_get,
        set=_vrate_set, snapshot=True, group="Settings", order=21,
    )
    voltage_ramp_threshold = Parameter(
        float, unit="V", limits=SETTING_LIMITS["voltage_ramp_threshold"], get=_vthr_get,
        set=_vthr_set, snapshot=True, group="Settings", order=22,
        doc="A move up to this size is one write. 0 always ramps.",
    )
    current_ramp_rate = Parameter(
        float, unit="A/s", limits=SETTING_LIMITS["current_ramp_rate"], get=_irate_get,
        set=_irate_set, snapshot=True, group="Settings", order=23,
    )
    current_ramp_threshold = Parameter(
        float, unit="A", limits=SETTING_LIMITS["current_ramp_threshold"], get=_ithr_get,
        set=_ithr_set, snapshot=True, group="Settings", order=24,
        doc="A move up to this size is one write. 0 always ramps.",
    )

    settings_path = SETTINGS_PATH

    def __init__(self, driver=None, *, runtime=None):
        super().__init__(driver, runtime=runtime)
        self.settings = dict(DEFAULT_SETTINGS)

    def connect(self, address, timeout_s: float) -> None:
        self.settings = load_settings(self.settings_path, address)
        if self.driver is None:
            self.driver = self.driver_class(**self.runtime)
        self.driver.current_limit_a = self.settings["current_limit"]
        self.driver.current_range_a = self.settings["current_range"]
        super().connect(address, timeout_s)

    def stop_hardware(self) -> None:
        """The ramp runs in software and the Runner stops stepping; nothing is
        sent, so the output stays where the last step left it."""
