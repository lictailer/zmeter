"""Scan settings: "Use in scans" ticks, scan ranges, channel defaults (phase 2 PR 7).

Qt-free parts: ``zcore.scan_settings``, the Session's scan settings, the
shipped ``devices/channel_defaults.json`` and channel discovery on logic
objects. No hardware is touched: channel names are checked by reading driver
source text (and importing the NI 6423 logic class, which builds its channel
methods at import without opening a task).
"""

from __future__ import annotations

import json
import math
import re
import tempfile
import unittest
from pathlib import Path

from core.device_management.channel_info import (
    device_channels,
    discover_logic_channels,
    is_valid_getter,
    is_valid_setter,
)
from core.device_management.registry import build_default_registry
from tests.test_zcore_session import DRIVERS, FakeHost
from zcore.device_config import (
    DeviceConfig,
    DeviceConfigFileError,
    DeviceEntry,
    DriverInfo,
    ScanChannels,
    ScanRange,
    load_device_config,
)
from zcore.events import EventBus
from zcore.scan_settings import (
    CHANNEL_DEFAULTS_PATH,
    NOT_DECLARED,
    ControlChannel,
    DeviceChannels,
    ReadoutChannel,
    effective_scan_range,
    load_channel_defaults,
    parse_channel_defaults,
    scan_channels_from_ticks,
    scan_limits,
    scan_range_from_text,
    ticked,
)
from zcore.session import ScanSettingsChanged, Session, SessionError

REPO_ROOT = Path(__file__).resolve().parents[1]

CHANNELS = DeviceChannels(
    controls=(
        ControlChannel("A", "V", (-10.0, 10.0), ""),
        ControlChannel("B", "V", (-10.0, 10.0), ""),
        ControlChannel("C"),
    ),
    readouts=(ReadoutChannel("X", "V"), ReadoutChannel("Y", "V")),
)


class TicksTests(unittest.TestCase):
    def test_none_means_every_offered_channel(self):
        self.assertEqual(ticked(None, "control", ("A", "B")), ("A", "B"))
        self.assertEqual(ticked(ScanChannels(readout=("X",)), "control", ("A", "B")), ("A", "B"))
        self.assertEqual(ticked(ScanChannels(control=("B", "Z")), "control", ("A", "B")), ("B",))
        self.assertEqual(ticked(ScanChannels(control=()), "control", ("A", "B")), ())
        # The main window's filter accepts set_/get_ prefixes (workbook columns).
        self.assertEqual(ticked(ScanChannels(control=("set_B",), readout=("get_X",)), "control", ("A", "B")), ("B",))
        self.assertEqual(ticked(ScanChannels(readout=("get_X",)), "readout", ("X", "Y")), ("X",))

    def test_all_ticked_is_left_out_and_nothing_ticked_is_kept(self):
        self.assertIsNone(scan_channels_from_ticks(CHANNELS, ("A", "B", "C"), ("X", "Y")))
        value = scan_channels_from_ticks(CHANNELS, ("A",), ("X", "Y"))
        self.assertEqual(value, ScanChannels(control=("A",), readout=None))
        self.assertEqual(value.to_json(), {"control": ["A"]})
        none = scan_channels_from_ticks(CHANNELS, (), ())
        self.assertEqual(none.to_json(), {"control": [], "readout": []})

    def test_unknown_keys_of_the_previous_value_are_kept(self):
        previous = ScanChannels(control=("A",), extra={"note": "lab"})
        value = scan_channels_from_ticks(CHANNELS, ("A", "B", "C"), ("X", "Y"), previous=previous)
        self.assertEqual(value.to_json(), {"note": "lab"})


class ScanRangeTests(unittest.TestCase):
    def test_empty_bounds_are_the_default_range(self):
        a = CHANNELS.control("A")
        self.assertIsNone(scan_range_from_text("", " ", a))
        self.assertEqual(scan_range_from_text("-1", "", a), ScanRange(-1.0, None))
        self.assertEqual(scan_range_from_text("0", "2.5", a), ScanRange(0.0, 2.5))

    def test_operator_mistakes_are_refused_with_a_message(self):
        a = CHANNELS.control("A")
        cases = {
            ("abc", ""): "low bound 'abc' is not a number",
            ("", "1e"): "high bound '1e' is not a number",
            ("2", "1"): "above high bound",
            ("-11", ""): "outside the maximum range -10 to 10",
            ("", "inf"): "not a number",
        }
        for (low, high), text in cases.items():
            with self.subTest(low=low, high=high):
                with self.assertRaises(ValueError) as caught:
                    scan_range_from_text(low, high, a)
                self.assertIn(text, str(caught.exception))
        # Without a declared maximum range any finite range is allowed.
        self.assertEqual(scan_range_from_text("-1e6", "1e6", CHANNELS.control("C")), ScanRange(-1e6, 1e6))

    def test_effective_range_fills_empty_sides_from_the_maximum_range(self):
        a, c = CHANNELS.control("A"), CHANNELS.control("C")
        self.assertEqual(effective_scan_range(None, a), (-10.0, 10.0))
        self.assertEqual(effective_scan_range(ScanRange(None, 5.0), a), (-10.0, 5.0))
        self.assertIsNone(effective_scan_range(None, c))
        self.assertEqual(effective_scan_range(ScanRange(1.0, None), c), (1.0, math.inf))

    def test_scan_limits_for_the_main_window(self):
        entry = DeviceEntry(
            name="dev",
            driver="x",
            scan_ranges={"A": ScanRange(0.0, 1.0), "C": ScanRange(None, 2.0), "gone": ScanRange(0.0, 1.0)},
        )
        self.assertEqual(
            scan_limits(entry, CHANNELS),
            {("dev", "A"): (0.0, 1.0), ("dev", "B"): (-10.0, 10.0), ("dev", "C"): (-math.inf, 2.0)},
        )


class ChannelDefaultsFileTests(unittest.TestCase):
    def test_bad_entries_are_skipped_with_warnings(self):
        drivers = (DriverInfo("ni6423", aliases=("ni_6423",)), DriverInfo("mfli"))
        defaults, warnings = parse_channel_defaults(
            {
                "schema_version": 1,
                "drivers": {
                    "ni_6423": {"control": ["AO0"]},
                    "nope": {"control": []},
                    "mfli": {"control": "AO0"},
                },
            },
            drivers,
        )
        self.assertEqual(defaults, {"ni6423": ScanChannels(control=("AO0",))})
        self.assertEqual(len(warnings), 2)
        self.assertIn("'nope' is not registered", warnings[0])
        with self.assertRaises(DeviceConfigFileError):
            parse_channel_defaults({"schema_version": 2, "drivers": {}}, drivers)

    def test_the_shipped_file_loads_without_warnings(self):
        drivers = build_default_registry().device_config_drivers()
        defaults, warnings = load_channel_defaults(REPO_ROOT / CHANNEL_DEFAULTS_PATH, drivers)
        self.assertEqual(warnings, ())
        self.assertEqual(
            sorted(defaults),
            sorted([
                "andor", "arduino_steppers", "attodry", "auto_focus", "auto_position",
                "mc2000b", "nema11_stepper", "ni6423", "spectraphysicsx3_laser",
            ]),
        )
        self.assertEqual(defaults["ni6423"], ScanChannels(control=("AO0", "AO1"), readout=("AI9", "AI12", "counter0")))

    def test_every_default_channel_exists_on_its_driver(self):
        payload = json.loads((REPO_ROOT / CHANNEL_DEFAULTS_PATH).read_text(encoding="utf-8"))
        for driver, kinds in payload["drivers"].items():
            if driver == "ni6423":
                from devices.ni6423.ni6423_logic import NI6423Logic

                for name in kinds["control"]:
                    self.assertTrue(callable(getattr(NI6423Logic, f"set_{name}", None)), name)
                for name in kinds["readout"]:
                    self.assertTrue(callable(getattr(NI6423Logic, f"get_{name}", None)), name)
                continue
            source = "\n".join(
                path.read_text(encoding="utf-8", errors="ignore")
                for path in (REPO_ROOT / "devices" / driver).rglob("*.py")
            )
            for kind, prefix in (("control", "set_"), ("readout", "get_")):
                for name in kinds[kind]:
                    with self.subTest(driver=driver, channel=f"{prefix}{name}"):
                        self.assertRegex(source, rf"def {prefix}{re.escape(name)}\b")


class _Logic:
    def get_x(self):
        return 1.0

    def set_x(self, value):
        pass

    def get_needs_arg(self, channel):  # not a readout
        return channel

    def set_two(self, a, b):  # not a control
        pass

    @property
    def get_property(self):  # never evaluated
        raise AssertionError("property evaluated")

    def get_varargs(self, *values):
        return values


class _Panel:
    def __init__(self):
        self.logic = _Logic()


class DiscoveryTests(unittest.TestCase):
    def test_only_value_methods_are_channels_and_properties_are_not_read(self):
        setters, getters = discover_logic_channels(_Logic())
        self.assertEqual(sorted(setters), ["x"])
        self.assertEqual(sorted(getters), ["x"])
        self.assertTrue(is_valid_getter(_Logic().get_x))
        self.assertTrue(is_valid_setter(_Logic().set_x))
        self.assertFalse(is_valid_setter(_Logic().set_two))
        self.assertEqual(discover_logic_channels(None), ({}, {}))

    def test_old_style_channels_declare_no_maximum_range(self):
        channels = device_channels(_Panel())
        self.assertEqual(channels.controls, (ControlChannel("x", "", None, NOT_DECLARED),))
        self.assertEqual(channels.controls[0].max_range_text(), "not declared")
        self.assertEqual(channels.readout_names, ("x",))
        self.assertIn("no scan channels", device_channels(object()).problem)


class SessionScanSettingsTests(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        self.bus = EventBus()
        self.events = []
        self.bus.subscribe(self.events.append)
        self.session = Session(
            self.host,
            bus=self.bus,
            drivers=[d.driver_id for d in DRIVERS],
            channel_defaults={"sr860": ScanChannels(control=("amplitude",))},
        )

    def test_add_takes_the_channel_defaults(self):
        self.assertEqual(self.session.add("sr860").entry.scan_channels, ScanChannels(control=("amplitude",)))
        self.assertIsNone(self.session.add("mock_device").entry.scan_channels)

    def test_before_enter_ticks_and_ranges_change_without_a_rebuild(self):
        self.session.add("mock_device")
        self.session.save(Path(tempfile.mkdtemp()) / "c.json")
        self.assertFalse(self.session.dirty)
        self.host.calls.clear()
        ticks = ScanChannels(control=("channel_A",))
        device = self.session.set_scan_settings(
            "mock_device_0", scan_ranges={"channel_A": ScanRange(0.0, 1.0)}, scan_channels=ticks
        )
        self.assertEqual(device.entry.scan_channels, ticks)
        self.assertEqual(dict(device.entry.scan_ranges), {"channel_A": ScanRange(0.0, 1.0)})
        self.assertEqual(self.host.calls, [("update_scan_channels", "mock_device_0", ticks)])
        self.assertTrue(self.session.dirty)
        self.assertIn(ScanSettingsChanged("mock_device_0"), self.events)
        # Ranges only: the host is not told (the main window reads them).
        self.host.calls.clear()
        self.session.set_scan_settings("mock_device_0", scan_ranges={}, scan_channels=ticks)
        self.assertEqual(self.host.calls, [])

    def test_after_enter_ticks_are_fixed_and_ranges_still_change(self):
        self.session.add("mock_device")
        self.session.freeze()
        with self.assertRaises(SessionError) as caught:
            self.session.set_scan_settings(
                "mock_device_0", scan_ranges={}, scan_channels=ScanChannels(control=())
            )
        self.assertIn("fixed after Enter ZMeter", str(caught.exception))
        self.assertIsNone(self.session.device("mock_device_0").entry.scan_channels)
        self.session.set_scan_settings(
            "mock_device_0", scan_ranges={"channel_A": ScanRange(None, 2.0)}, scan_channels=None
        )
        self.assertEqual(
            dict(self.session.device("mock_device_0").entry.scan_ranges), {"channel_A": ScanRange(None, 2.0)}
        )

    def test_scan_settings_round_trip_through_the_file(self):
        self.session.add("sr860")
        self.session.set_scan_settings(
            "sr860_0",
            scan_ranges={"amplitude": ScanRange(0.0, 1.0), "dc_level": ScanRange(None, 5.0)},
            scan_channels=ScanChannels(control=("amplitude",), readout=("X", "Y")),
        )
        path = Path(tempfile.mkdtemp()) / "device_config.json"
        self.session.save(path)
        loaded = load_device_config(path, DRIVERS)
        self.assertEqual(loaded.entry("sr860_0"), self.session.device("sr860_0").entry)

    def test_a_bad_entry_gets_no_scan_settings(self):
        self.session.replace(DeviceConfig(devices=(DeviceEntry(name="bad", driver="nope", problem="unknown driver"),)))
        with self.assertRaises(SessionError):
            self.session.set_scan_settings("bad", scan_ranges={}, scan_channels=None)


if __name__ == "__main__":
    unittest.main()
