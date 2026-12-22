"""Excel import into the JSON device config and the registration metadata
(ADR 005). Reads temporary workbooks and the checked-in scan_range_limits.json;
constructs no device and touches no instrument."""

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from core.device_management import build_default_registry
from core.device_management.excel_import import import_workbook, main
from core.device_management.models import ADDRESS_KINDS, DriverConfigSpec
from core.device_management.scan_range_limits import parse_scan_range_entries
from tests.excel_config_fixture import write_test_device_config
from tests.registry_expectations import DRIVER_IDS
from zcore.device_config import ScanChannels, ScanRange, load_device_config

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_RANGES = REPO_ROOT / "scan_range_limits.json"


def every_driver_rows():
    """One row per registered driver; every other one enabled. ``attodry``
    uses the name of the checked-in scan ranges, and ``ni6423`` the
    workbook's name (the scan-range file says ``ni6423_0``)."""
    rows = []
    for index, driver in enumerate(DRIVER_IDS):
        name = driver if driver in ("attodry", "ni6423", "nidaq") else f"{driver}_0"
        rows.append({
            "id": name,
            "driver": "mockDevice" if driver == "mock_device" else driver,
            "enabled": index % 2 == 0,
            "connect_on_start": index % 4 == 0,
            "address": "" if driver in ("auto_focus", "auto_position") else f"ADDR{index}",
        })
    rows[1]["scan set"] = "AO0, AO1"
    rows[1]["scan get"] = "AI9,AI12, counter0"
    return rows


class ExcelImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.workbook = write_test_device_config(self.folder / "device_config.xlsx", every_driver_rows())
        shutil.copy(SCAN_RANGES, self.folder / "scan_range_limits.json")

    def test_every_driver_row_becomes_an_entry_with_its_name(self):
        result = import_workbook(self.workbook)
        names = [device.entry.name for device in result.devices]
        self.assertEqual(names, [row["id"] for row in every_driver_rows()])
        drivers = [device.entry.driver for device in result.devices]
        self.assertEqual(drivers, list(DRIVER_IDS))  # mockDevice alias saved canonically
        self.assertEqual([d.enabled_in_workbook for d in result.devices],
                         [index % 2 == 0 for index in range(len(DRIVER_IDS))])
        self.assertTrue(all(d.entry.is_valid for d in result.devices))
        # The two flag columns do not exist in the JSON entries.
        entry_json = result.devices[0].entry.to_json()
        self.assertNotIn("enabled", entry_json)
        self.assertNotIn("connect_on_start", entry_json)

    def test_default_selection_is_the_enabled_rows_in_workbook_order(self):
        result = import_workbook(self.workbook)
        config = result.config()
        self.assertEqual(config.names, tuple(d.entry.name for d in result.devices if d.enabled_in_workbook))
        everything = result.config({d.entry.name for d in result.devices})
        self.assertEqual(len(everything.devices), len(DRIVER_IDS))
        with self.assertRaises(KeyError):
            result.config({"not_a_row"})

    def test_scan_ranges_merge_by_name_and_unmatched_entries_are_listed(self):
        result = import_workbook(self.workbook)
        attodry = next(d.entry for d in result.devices if d.entry.name == "attodry")
        self.assertEqual(dict(attodry.scan_ranges), {
            "T": ScanRange(1.8, 300.0), "T_stable": ScanRange(1.8, 300.0),
            "B": ScanRange(-9.0, 9.0), "B_stable": ScanRange(-9.0, 9.0),
        })
        unmatched = {(item.device_name, item.channel) for item in result.unmatched_scan_ranges}
        self.assertEqual(unmatched, {("ni6423_0", "AO0"), ("ni6423_0", "AO1")})
        self.assertEqual(result.warnings, ())

    def test_infinite_bounds_become_null(self):
        (self.folder / "scan_range_limits.json").write_text(json.dumps({"limits": [
            {"device_name": "ni6423", "channel": "AO1", "low_limit": "-inf", "high_limit": "+inf"},
            {"device_name": "ni6423", "channel": "AO0", "low_limit": -1, "high_limit": None},
        ]}), encoding="utf-8")
        entry = next(d.entry for d in import_workbook(self.workbook).devices if d.entry.name == "ni6423")
        self.assertEqual(entry.scan_ranges["AO1"], ScanRange(None, None))
        self.assertEqual(entry.scan_ranges["AO0"], ScanRange(-1.0, None))
        self.assertEqual(entry.to_json()["scan_ranges"]["AO1"], [None, None])

    def test_channel_filters_become_scan_channels(self):
        entry = import_workbook(self.workbook).devices[1].entry
        self.assertEqual(entry.scan_channels, ScanChannels(control=("AO0", "AO1"),
                                                           readout=("AI9", "AI12", "counter0")))
        self.assertIsNone(import_workbook(self.workbook).devices[0].entry.scan_channels)

    def test_missing_or_bad_scan_range_file_is_a_warning(self):
        (self.folder / "scan_range_limits.json").unlink()
        result = import_workbook(self.workbook)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("not found", result.warnings[0])
        self.assertTrue(all(not d.entry.scan_ranges for d in result.devices))
        (self.folder / "scan_range_limits.json").write_text("{", encoding="utf-8")
        self.assertIn("could not be read", import_workbook(self.workbook).warnings[0])

    def test_sources_are_not_changed_and_cli_writes_a_loadable_file(self):
        before = (self.workbook.read_bytes(), (self.folder / "scan_range_limits.json").read_bytes())
        output = self.folder / "out" / "device_config.json"
        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(main([str(self.workbook), str(output), "--all"]), 0)
        self.assertIn("ni6423_0", log.getvalue())
        self.assertEqual(before, (self.workbook.read_bytes(), (self.folder / "scan_range_limits.json").read_bytes()))
        config = load_device_config(output, build_default_registry().device_config_drivers())
        self.assertEqual(config.problems, ())
        self.assertEqual(len(config.devices), len(DRIVER_IDS))
        # An existing output is not overwritten without --force.
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(self.workbook), str(output)]), 1)
            self.assertEqual(len(load_device_config(output, build_default_registry().device_config_drivers()).devices),
                             len(DRIVER_IDS))
            self.assertEqual(main([str(self.workbook), str(output), "--force"]), 0)
        self.assertLess(len(json.loads(output.read_text(encoding="utf-8"))["devices"]), len(DRIVER_IDS))

    def test_cli_without_output_prints_json(self):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main([str(self.workbook)]), 0)
        self.assertEqual(json.loads(out.getvalue())["schema_version"], 1)


class ScanRangeReaderTests(unittest.TestCase):
    """The reader moved out of MainWindow unchanged."""

    def test_checked_in_file(self):
        limits, warnings = parse_scan_range_entries(json.loads(SCAN_RANGES.read_text(encoding="utf-8")))
        self.assertEqual(warnings, [])
        self.assertEqual(limits[("ni6423_0", "AO1")], (float("-inf"), float("inf")))
        self.assertEqual(limits[("attodry", "B")], (-9.0, 9.0))

    def test_bad_entries_are_warnings(self):
        limits, warnings = parse_scan_range_entries([
            "x", {"device_name": "a"}, {"device_name": "a", "channel": "b", "low_limit": "q"},
            {"device_name": "a", "channel": "b", "low_limit": 2, "high_limit": 1},
            {"device_name": "a", "channel": "c", "low_limit": "", "high_limit": "inf"},
        ])
        self.assertEqual(len(warnings), 4)
        self.assertEqual(limits, {("a", "c"): (float("-inf"), float("inf"))})
        with self.assertRaises(ValueError):
            parse_scan_range_entries("text")


class RegistrationMetadataTests(unittest.TestCase):
    def test_every_registration_has_an_address_kind_and_hint(self):
        registry = build_default_registry()
        for driver_id, spec in registry.config_specs.items():
            with self.subTest(driver=driver_id):
                self.assertIn(spec.address_kind, ADDRESS_KINDS)
                self.assertTrue(spec.address_hint.strip())
                self.assertIsInstance(spec.identity_contains, str)

    def test_address_kinds_of_the_device_manager_plan(self):
        specs = build_default_registry().config_specs
        expected = {
            "visa": {"sr860", "sr830", "keithley24xx", "keithley2450", "pem100", "sp150", "hp34401a"},
            "com_port": {"mc2000b", "spectraphysicsx3_laser", "arduino_steppers", "nema11_stepper", "breakout_4x8"},
            "ni_device": {"nidaq", "ni6423"},
            "kinesis_serial": {"k10cr1", "bbd30x"},
            "vendor": {"mfli", "four9", "attodry", "montana2", "andor"},
            "none": {"auto_focus", "auto_position", "opticool", "tlpm", "mock_device", "sim_device", "demo_device"},
        }
        for kind, drivers in expected.items():
            self.assertEqual({d for d, spec in specs.items() if spec.address_kind == kind}, drivers, kind)

    def test_identity_texts_wait_for_the_lab_search_log(self):
        # keithley2450 is new: its identity ("MODEL 2450") comes from the
        # 2450 manual, and its Runner refuses any other instrument.
        known = {"keithley2450": "2450"}
        for driver_id, spec in build_default_registry().config_specs.items():
            self.assertEqual(spec.identity_contains, known.get(driver_id, ""), driver_id)

    def test_search_filters_narrow_kinesis_and_ni_results(self):
        specs = build_default_registry().config_specs
        filters = {d: spec.search_filter for d, spec in specs.items() if spec.search_filter}
        self.assertEqual(filters, {"k10cr1": "55", "bbd30x": "103", "ni6423": "6423"})
        drivers = {info.driver_id: info for info in build_default_registry().device_config_drivers()}
        self.assertEqual((drivers["k10cr1"].address_kind, drivers["k10cr1"].search_filter), ("kinesis_serial", "55"))
        self.assertEqual(drivers["sr860"].address_hint, "VISA address")

    def test_search_filter_only_where_search_tells_the_type(self):
        with self.assertRaises(ValueError):
            DriverConfigSpec(driver_id="x", connection_fields={}, address_kind="visa", search_filter="SR860")
        DriverConfigSpec(driver_id="x", connection_fields={}, address_kind="ni_device", search_filter="6423")

    def test_unknown_address_kind_is_refused(self):
        with self.assertRaises(ValueError):
            DriverConfigSpec(driver_id="x", connection_fields={}, address_kind="gpib")

    def test_device_config_drivers_follow_the_registry(self):
        registry = build_default_registry()
        drivers = {info.driver_id: info for info in registry.device_config_drivers()}
        self.assertEqual(tuple(drivers), registry.driver_ids)
        self.assertEqual(drivers["mock_device"].aliases, ("mockDevice",))
        self.assertEqual(drivers["sr860"].address_types, (str,))


if __name__ == "__main__":
    unittest.main()
