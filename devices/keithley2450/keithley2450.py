"""``Keithley2450``: declarative Keithley 2450 SourceMeter (ADR 004).

Two modes, chosen on the panel (``source_mode``):

* source voltage, measure current: ``source_voltage`` is the scan control
  channel; ``voltage`` (source readback) and ``current`` are read with one
  trigger;
* source current, measure voltage: ``source_current`` is the control
  channel; the same ``voltage`` and ``current`` readouts.

A scan write to the source of the other mode is refused with an error. Both
sources always ramp (10 steps per second). A ramp first reads the programmed
level and the source function from the instrument, so a change made on the
front panel is the start point. A move within the ramp threshold of that
start is one write. Ramp rates and thresholds are panel settings, kept per
VISA address in ``config/keithley2450.json``.

The device never changes a range or a source limit, never resets the
instrument, and leaves the output and its level unchanged on disconnect and
shutdown (there is no safe value). The output is switched only by the panel.
"""

from __future__ import annotations

import json
import math
import os
import threading
from pathlib import Path

from zcore.devices import Choice, Connection, Device, MultiParameter, Parameter, Ramp

from .driver import Keithley2450Driver

# Instrument maxima (2450 data sheet: 210 V, 1.05 A). Hardware limits are set
# on the front panel; these only refuse values the instrument cannot source.
VOLTAGE_LIMITS = (-210.0, 210.0)
CURRENT_LIMITS = (-1.05, 1.05)
RAMP_INTERVAL_S = 0.1  # 10 steps per second

SETTINGS_PATH = Path("config") / "keithley2450.json"
DEFAULT_SETTINGS = {
    "voltage_ramp_rate": 1.0,  # V/s
    "voltage_ramp_threshold": 0.25,  # V
    "current_ramp_rate": 1e-6,  # A/s
    "current_ramp_threshold": 0.25e-6,  # A
}
SETTING_LIMITS = {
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
    """The saved ramp settings of ``address``; defaults for anything missing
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
        updated = dict(device.settings, **{name: float(value)})
        save_settings(device.settings_path, device.driver.address, updated)
        device.settings = updated

    return get, set_


_vrate_get, _vrate_set = _setting("voltage_ramp_rate")
_vthr_get, _vthr_set = _setting("voltage_ramp_threshold")
_irate_get, _irate_set = _setting("current_ramp_rate")
_ithr_get, _ithr_set = _setting("current_ramp_threshold")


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
        doc="Output on/off. Never changed on connect, disconnect or shutdown.",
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
    )
    nplc = Parameter(
        float, limits=(0.01, 10.0), get="get_nplc", set="set_nplc", snapshot=True,
        group="Measurement", order=0,
        doc="Integration time in power line cycles (both measure functions).",
    )

    # Ramp settings (saved in config/keithley2450.json) ----------------------
    voltage_ramp_rate = Parameter(
        float, unit="V/s", limits=SETTING_LIMITS["voltage_ramp_rate"], get=_vrate_get,
        set=_vrate_set, snapshot=True, group="Ramp", order=0,
    )
    voltage_ramp_threshold = Parameter(
        float, unit="V", limits=SETTING_LIMITS["voltage_ramp_threshold"], get=_vthr_get,
        set=_vthr_set, snapshot=True, group="Ramp", order=1,
        doc="A move up to this size is one write. 0 always ramps.",
    )
    current_ramp_rate = Parameter(
        float, unit="A/s", limits=SETTING_LIMITS["current_ramp_rate"], get=_irate_get,
        set=_irate_set, snapshot=True, group="Ramp", order=2,
    )
    current_ramp_threshold = Parameter(
        float, unit="A", limits=SETTING_LIMITS["current_ramp_threshold"], get=_ithr_get,
        set=_ithr_set, snapshot=True, group="Ramp", order=3,
        doc="A move up to this size is one write. 0 always ramps.",
    )

    # Front panel settings, read only ---------------------------------------
    current_limit = Parameter(
        float, unit="A", get="get_current_limit", snapshot=True, group="Limits (front panel)",
        order=0, doc="Current limit while sourcing voltage.",
    )
    voltage_limit = Parameter(
        float, unit="V", get="get_voltage_limit", snapshot=True, group="Limits (front panel)",
        order=1, doc="Voltage limit while sourcing current.",
    )
    limit_tripped = Parameter(
        bool, get="get_limit_tripped", group="Limits (front panel)", order=2,
        doc="True while the active limit is reached.",
    )
    error_count = Parameter(
        int, get="get_error_count", group="Limits (front panel)", order=3,
        doc="Entries in the instrument's error queue (see the front panel).",
    )

    settings_path = SETTINGS_PATH

    def __init__(self, driver=None, *, runtime=None):
        super().__init__(driver, runtime=runtime)
        self.settings = dict(DEFAULT_SETTINGS)

    def connect(self, address, timeout_s: float) -> None:
        super().connect(address, timeout_s)
        self.settings = load_settings(self.settings_path, address)

    def stop_hardware(self) -> None:
        """The ramp runs in software and the Runner stops stepping; nothing is
        sent, so the output stays where the last step left it."""
