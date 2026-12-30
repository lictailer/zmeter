"""Qt-free tests of the JSON device config (zcore/device_config.py, ADR 005)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from zcore.device_config import (
    CONFIG_PATH,
    EXAMPLE_CONFIG_PATH,
    KNOWN_ADDRESSES_PATH,
    SCHEMA_VERSION,
    DeviceConfig,
    DeviceConfigFileError,
    DeviceEntry,
    DriverInfo,
    ScanChannels,
    ScanRange,
    default_device_name,
    dumps_device_config,
    load_device_config,
    load_known_addresses,
    loaded_name_problem,
    new_name_problem,
    parse_device_config,
    parse_known_addresses,
    save_device_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

DRIVERS = (
    DriverInfo("sr860"),
    DriverInfo("mock_device", aliases=("mockDevice",)),
    DriverInfo("sim_device"),
    DriverInfo("int_device", address_types=(int,)),
)


def document(*devices, **top):
    return {"schema_version": 1, "devices": list(devices), **top}


SR860 = {
    "name": "sr860_0",
    "driver": "sr860",
    "address": "GPIB0::6::INSTR",
    "scan_ranges": {"amplitude": [0.0, 1.0], "dc_level": [None, 5.0]},
    "scan_channels": {"control": ["amplitude", "dc_level"], "readout": ["X", "Y"]},
}


class DeviceConfigParseTests(unittest.TestCase):
    def test_valid_entry_is_parsed(self):
        config = parse_device_config(document(SR860), DRIVERS)
        self.assertEqual(config.problems, ())
        entry = config.entry("sr860_0")
        self.assertTrue(entry.is_valid)
        self.assertEqual(entry.driver, "sr860")
        self.assertEqual(entry.address, "GPIB0::6::INSTR")
        self.assertEqual(entry.scan_ranges["amplitude"], ScanRange(0.0, 1.0))
        self.assertEqual(entry.scan_ranges["dc_level"], ScanRange(None, 5.0))
        self.assertEqual(entry.scan_channels.control, ("amplitude", "dc_level"))
        self.assertEqual(entry.scan_channels.readout, ("X", "Y"))

    def test_optional_fields_default(self):
        config = parse_device_config(document({"name": "mock_device_0", "driver": "mock_device"}), DRIVERS)
        entry = config.devices[0]
        self.assertTrue(entry.is_valid)
        self.assertEqual(entry.address, "")
        self.assertEqual(dict(entry.scan_ranges), {})
        self.assertIsNone(entry.scan_channels)

    def test_alias_is_saved_as_canonical_driver(self):
        config = parse_device_config(document({"name": "m", "driver": "MockDevice"}), DRIVERS)
        self.assertEqual(config.devices[0].driver, "mock_device")
        self.assertEqual(config.to_json()["devices"][0]["driver"], "mock_device")

    def test_open_bounds_and_equal_bounds(self):
        entry = parse_device_config(document({
            "name": "s", "driver": "sim_device",
            "scan_ranges": {"a": [None, None], "b": [1, 1], "c": [-2.5, None]},
        }), DRIVERS).devices[0]
        self.assertTrue(entry.is_valid, entry.problem)
        self.assertEqual(entry.scan_ranges["a"], ScanRange(None, None))
        self.assertTrue(entry.scan_ranges["a"].contains(1e300))
        self.assertTrue(entry.scan_ranges["b"].contains(1.0))
        self.assertFalse(entry.scan_ranges["b"].contains(1.0001))
        self.assertFalse(entry.scan_ranges["c"].contains(-3))
        self.assertEqual(entry.scan_ranges["c"].to_json(), [-2.5, None])

    def test_each_kind_of_bad_entry_is_reported_while_the_others_load(self):
        bad_entries = {
            "not an object": "sr860_0",
            "missing name": {"driver": "sr860"},
            "name with space": {"name": "bad name", "driver": "sr860"},
            "reserved name": {"name": "default", "driver": "sr860"},
            "reserved artificial": {"name": "artificial_channel", "driver": "sr860"},
            "unknown driver": {"name": "x1", "driver": "nope"},
            "missing driver": {"name": "x2"},
            "address type": {"name": "x3", "driver": "sr860", "address": 5},
            "bool address": {"name": "x4", "driver": "int_device", "address": True},
            "range not a pair": {"name": "x5", "driver": "sr860", "scan_ranges": {"a": [1]}},
            "range reversed": {"name": "x6", "driver": "sr860", "scan_ranges": {"a": [2, 1]}},
            "range string inf": {"name": "x7", "driver": "sr860", "scan_ranges": {"a": ["-inf", 1]}},
            "range nan": {"name": "x8", "driver": "sr860", "scan_ranges": {"a": [float("nan"), 1]}},
            "range bool": {"name": "x9", "driver": "sr860", "scan_ranges": {"a": [False, 1]}},
            "ranges not object": {"name": "x10", "driver": "sr860", "scan_ranges": [[0, 1]]},
            "channels not list": {"name": "x11", "driver": "sr860", "scan_channels": {"control": "a"}},
            "channels empty name": {"name": "x12", "driver": "sr860", "scan_channels": {"readout": [""]}},
            "duplicate name": {"name": "sr860_0", "driver": "sr860"},
        }
        good = {"name": "mock_device_0", "driver": "mock_device"}
        payload = document(SR860, *bad_entries.values(), good)
        config = parse_device_config(payload, DRIVERS)
        self.assertEqual(len(config.devices), len(bad_entries) + 2)
        self.assertTrue(config.devices[0].is_valid)
        self.assertTrue(config.devices[-1].is_valid)
        for (label, raw), entry in zip(bad_entries.items(), config.devices[1:-1]):
            with self.subTest(label):
                self.assertFalse(entry.is_valid)
                self.assertTrue(entry.problem)
                # A bad entry is written back exactly as it was read.
                self.assertEqual(json.dumps(entry.to_json(), sort_keys=True),
                                 json.dumps(raw, sort_keys=True))
        self.assertIn("earlier entry", config.devices[-2].problem)
        self.assertEqual(len(config.problems), len(bad_entries))

    def test_int_address_driver_accepts_int_and_empty_text(self):
        config = parse_device_config(document(
            {"name": "a", "driver": "int_device", "address": 3},
            {"name": "b", "driver": "int_device", "address": ""},
            {"name": "c", "driver": "int_device", "address": "3"},
        ), DRIVERS)
        self.assertEqual([entry.is_valid for entry in config.devices], [True, True, False])

    def test_loaded_names_may_keep_the_older_name_rule(self):
        for name in ("nidaq", "ni6423", "sr860_0", "0dev", "dev-1"):
            with self.subTest(name=name):
                self.assertEqual(loaded_name_problem(name), "")
        for name in ("", " a", "a b", "a.b", "default", "artificial_channel", 3):
            with self.subTest(name=name):
                self.assertTrue(loaded_name_problem(name))

    def test_new_names_use_the_stricter_rule(self):
        self.assertEqual(new_name_problem("sr860_3", ("sr860_0",)), "")
        for name in ("0dev", "dev-1", "a b", "_a", "default", "sr860_0", ""):
            with self.subTest(name=name):
                self.assertTrue(new_name_problem(name, ("sr860_0",)))

    def test_file_level_errors(self):
        cases = {
            "not an object": [],
            "no version": {"devices": []},
            "version text": {"schema_version": "1", "devices": []},
            "version bool": {"schema_version": True, "devices": []},
            "newer version": {"schema_version": SCHEMA_VERSION + 1, "devices": []},
            "version zero": {"schema_version": 0, "devices": []},
            "no devices": {"schema_version": 1},
            "devices not list": {"schema_version": 1, "devices": {}},
        }
        for label, payload in cases.items():
            with self.subTest(label), self.assertRaises(DeviceConfigFileError):
                parse_device_config(payload, DRIVERS)
        with self.assertRaisesRegex(DeviceConfigFileError, "newer ZMeter"):
            parse_device_config({"schema_version": 2, "devices": []}, DRIVERS)


class DeviceConfigRoundTripTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def test_load_save_load_gives_the_same_object(self):
        payload = document(SR860, {"name": "mock_device_0", "driver": "mock_device", "address": ""})
        path = self.folder / "device_config.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        first = load_device_config(path, DRIVERS)
        save_device_config(first, path)
        second = load_device_config(path, DRIVERS)
        self.assertEqual(first, second)
        self.assertEqual(second.to_json(), first.to_json())

    def test_unknown_keys_are_kept_on_save(self):
        payload = document(
            {**SR860, "future_field": {"x": [1, 2]}, "scan_channels": {"control": ["a"], "other": 1}},
            top_note="kept",
        )
        config = parse_device_config(payload, DRIVERS)
        saved = json.loads(dumps_device_config(config))
        self.assertEqual(saved["top_note"], "kept")
        self.assertEqual(saved["devices"][0]["future_field"], {"x": [1, 2]})
        self.assertEqual(saved["devices"][0]["scan_channels"], {"control": ["a"], "other": 1})
        self.assertEqual(parse_device_config(saved, DRIVERS), config)

    def test_saved_text_is_two_space_json_with_final_newline(self):
        config = DeviceConfig(devices=(DeviceEntry("sim_device_0", "sim_device", "SIM::INSTR",
                                                   scan_ranges={"channel_A": ScanRange(-1, None)}),))
        text = dumps_device_config(config)
        self.assertTrue(text.endswith("}\n"))
        self.assertIn('\n  "devices": [\n    {\n      "name": "sim_device_0"', text)
        self.assertEqual(json.loads(text)["devices"][0]["scan_ranges"], {"channel_A": [-1.0, None]})
        self.assertEqual(json.loads(text)["schema_version"], 1)

    def test_save_creates_the_folder_and_leaves_no_temporary_file(self):
        path = self.folder / "config" / "device_config.json"
        save_device_config(DeviceConfig(), path)
        self.assertEqual([p.name for p in path.parent.iterdir()], ["device_config.json"])
        self.assertEqual(load_device_config(path, DRIVERS), DeviceConfig())

    def test_a_failed_write_leaves_the_old_file_intact(self):
        path = self.folder / "device_config.json"
        old = DeviceConfig(devices=(DeviceEntry("mock_device_0", "mock_device"),))
        save_device_config(old, path)
        before = path.read_bytes()
        new = DeviceConfig(devices=(DeviceEntry("sim_device_0", "sim_device", "SIM::INSTR"),))
        with mock.patch("zcore.device_config.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                save_device_config(new, path)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["device_config.json"])
        with mock.patch("zcore.device_config.os.fsync", side_effect=OSError("io error")):
            with self.assertRaises(OSError):
                save_device_config(new, path)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["device_config.json"])

    def test_unreadable_files_raise_file_errors(self):
        path = self.folder / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(DeviceConfigFileError, "not valid JSON"):
            load_device_config(path, DRIVERS)
        path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(DeviceConfigFileError):
            load_device_config(path, DRIVERS)

    def test_a_newer_file_is_never_overwritten_by_loading(self):
        path = self.folder / "device_config.json"
        path.write_text(json.dumps({"schema_version": 2, "devices": []}), encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(DeviceConfigFileError):
            load_device_config(path, DRIVERS)
        self.assertEqual(path.read_bytes(), before)


class DefaultNameTests(unittest.TestCase):
    def test_smallest_free_index(self):
        self.assertEqual(default_device_name("sr860", ()), "sr860_0")
        self.assertEqual(default_device_name("sr860", ("sr860_0", "sr860_1")), "sr860_2")

    def test_after_a_removal_the_gap_is_reused(self):
        self.assertEqual(default_device_name("sr860", ("sr860_1", "sr860_2")), "sr860_0")
        config = DeviceConfig(devices=(DeviceEntry("sr860_0", "sr860"), DeviceEntry("sr860_2", "sr860")))
        self.assertEqual(config.default_name("sr860"), "sr860_1")
        self.assertEqual(config.default_name("sim_device"), "sim_device_0")


class ShippedFilesTests(unittest.TestCase):
    """The example config and the known addresses, against the real registry."""

    @classmethod
    def setUpClass(cls):
        from core.device_management import build_default_registry

        cls.drivers = build_default_registry().device_config_drivers()

    def test_example_config_loads_without_problems(self):
        config = load_device_config(REPO_ROOT / EXAMPLE_CONFIG_PATH, self.drivers)
        self.assertEqual(config.names, ("mock_device_0", "sim_device_0"))
        self.assertEqual(config.problems, ())

    def test_working_file_path_is_ignored_by_git_and_example_is_not(self):
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/config/*", gitignore)
        self.assertIn(f"!/{EXAMPLE_CONFIG_PATH.as_posix()}", gitignore)
        self.assertEqual(CONFIG_PATH.as_posix(), "config/device_config.json")

    def test_known_addresses_file_is_valid_and_has_no_placeholders(self):
        known, warnings = load_known_addresses(REPO_ROOT / KNOWN_ADDRESSES_PATH, self.drivers)
        self.assertEqual(warnings, ())
        self.assertEqual([a.address for a in known["sp150"]], ["GPIB*::11::INSTR"])
        self.assertEqual([a.address for a in known["bbd30x"]], ["103529564"])
        # VISA and COM devices move between experiments: no fixed entries.
        for driver in ("sr860", "sr830", "keithley24xx", "hp34401a", "pem100", "mc2000b",
                       "spectraphysicsx3_laser", "arduino_steppers", "nema11_stepper", "breakout_4x8"):
            self.assertNotIn(driver, known)
        for driver, addresses in known.items():
            for item in addresses:
                with self.subTest(driver=driver, address=item.address):
                    self.assertTrue(item.address)
                    self.assertNotIn("REPLACE_WITH", item.address)

    def test_bad_known_address_entries_are_skipped_with_warnings(self):
        known, warnings = parse_known_addresses({
            "schema_version": 1,
            "addresses": {
                "sr860": [{"address": "GPIB0::6::INSTR", "label": "top"}, {"address": ""}, "x"],
                "nope": [{"address": "a", "label": ""}],
                "mockDevice": {"address": "a"},
            },
        }, self.drivers)
        self.assertEqual([a.address for a in known["sr860"]], ["GPIB0::6::INSTR"])
        self.assertEqual(len(warnings), 4)
        with self.assertRaises(DeviceConfigFileError):
            parse_known_addresses({"addresses": {}}, self.drivers)


class ValueTypeTests(unittest.TestCase):
    def test_values_are_immutable(self):
        entry = parse_device_config(document(SR860), DRIVERS).devices[0]
        with self.assertRaises(TypeError):
            entry.scan_ranges["new"] = ScanRange(0, 1)
        with self.assertRaises(Exception):
            entry.name = "other"

    def test_scan_channels_validation(self):
        self.assertEqual(ScanChannels(control=["a "]).control, ("a",))
        with self.assertRaises(ValueError):
            ScanChannels(control="a")


if __name__ == "__main__":
    unittest.main()
