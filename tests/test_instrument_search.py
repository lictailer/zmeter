"""Search lists only (core/shared_runtime/instrument_search.py, ADR 005
decision 4). Every listing here is fed fakes: no VISA library, serial port,
Kinesis or NI-DAQmx library is used. The fakes fail the test if anything is
opened or written."""

from __future__ import annotations

import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from core.shared_runtime import instrument_search as search_module
from core.shared_runtime.instrument_search import (
    InstrumentSearch,
    Listing,
    ListingUnavailable,
    kinesis_serials,
    list_com_ports,
    list_kinesis,
    list_ni_devices,
    list_visa,
)
from zcore.device_config import FoundAddress


class NoOpenVisa:
    """A shared VISA runtime that only lists."""

    def __init__(self, resources):
        self.resources = tuple(resources)
        self.queries = []

    def list_resources(self, query="?*::INSTR"):
        self.queries.append(query)
        return self.resources

    def open_resource(self, *_args, **_kwargs):
        raise AssertionError("Search must not open a VISA resource")


class FakePort:
    def __init__(self, device, description="", vid=None, pid=None, serial_number=None):
        self.device = device
        self.description = description
        self.vid = vid
        self.pid = pid
        self.serial_number = serial_number

    def open(self):
        raise AssertionError("Search must not open a COM port")


class VisaListingTests(unittest.TestCase):
    def test_lists_through_the_shared_runtime_without_opening(self):
        runtime = NoOpenVisa(["GPIB0::6::INSTR", "USB0::0x0B21::0x0039::91JC::INSTR", "ASRL3::INSTR"])
        found = list_visa(types.SimpleNamespace(visa=runtime))
        self.assertEqual(runtime.queries, ["?*::INSTR"])
        self.assertEqual([f.address for f in found], list(runtime.resources))
        self.assertEqual(found[1].description, "USB 0x0B21:0x0039")
        self.assertTrue(all(f.kind == "visa" for f in found))

    def test_no_runtime_is_unavailable(self):
        with self.assertRaises(ListingUnavailable):
            list_visa(types.SimpleNamespace())


class ComPortListingTests(unittest.TestCase):
    def test_lists_ports_with_descriptions_and_opens_none(self):
        ports = [
            FakePort("COM10", "USB Serial Device", 0x2341, 0x0043, "75833353"),
            FakePort("COM3", "Communications Port"),
            FakePort("COM4", "COM4"),
        ]
        with mock.patch("serial.Serial", side_effect=AssertionError("no port may be opened")):
            found = list_com_ports(lambda: ports)
        self.assertEqual([f.address for f in found], ["COM3", "COM4", "COM10"])
        self.assertEqual(found[2].description, "USB Serial Device, USB 2341:0043, serial 75833353")
        self.assertEqual(found[1].description, "")

    def test_the_default_uses_pyserial_list_ports_only(self):
        from serial.tools import list_ports

        with mock.patch.object(list_ports, "comports", return_value=[FakePort("COM7")]) as comports, \
                mock.patch("serial.Serial", side_effect=AssertionError("no port may be opened")):
            found = list_com_ports()
        comports.assert_called_once_with()
        self.assertEqual([f.address for f in found], ["COM7"])


class KinesisListingTests(unittest.TestCase):
    def test_serials_text_and_types(self):
        found = kinesis_serials("55123456,103529564,,55123456,83000001")
        self.assertEqual([f.address for f in found], ["55123456", "103529564", "83000001"])
        self.assertEqual([f.description for f in found], ["K10CR1", "BBD30x", "Thorlabs device"])

    def test_only_on_windows_and_not_when_the_library_is_missing(self):
        with self.assertRaises(ListingUnavailable):
            list_kinesis(types.SimpleNamespace(kinesis=object()), platform="linux")
        kinesis = mock.Mock(diagnostics={"failed": None}, NATIVE_COMPONENTS={"k10cr1": "missing.dll"},
                            runtime_dir=Path("/nonexistent"))
        with self.assertRaises(ListingUnavailable):
            list_kinesis(types.SimpleNamespace(kinesis=kinesis), platform="win32")
        kinesis.load_native.assert_not_called()  # a failed load would poison the shared runtime
        failed = mock.Mock(diagnostics={"failed": "earlier"})
        with self.assertRaises(ListingUnavailable):
            list_kinesis(types.SimpleNamespace(kinesis=failed), platform="win32")


class NiListingTests(unittest.TestCase):
    def test_lists_names_with_product_type(self):
        system = types.SimpleNamespace(devices=[
            types.SimpleNamespace(name="Dev1", product_type="USB-6211"),
            types.SimpleNamespace(name="Dev2", product_type="USB-6423"),
        ])
        found = list_ni_devices(lambda: system)
        self.assertEqual([(f.address, f.product) for f in found], [("Dev1", "USB-6211"), ("Dev2", "USB-6423")])

    def test_driver_not_found_is_unavailable(self):
        class DaqNotFoundError(Exception):
            pass

        def system():
            raise DaqNotFoundError("NI-DAQmx not installed")

        with self.assertRaises(ListingUnavailable):
            list_ni_devices(system)


class SearchRunTests(unittest.TestCase):
    def test_a_missing_library_skips_only_its_kind(self):
        def missing():
            raise ListingUnavailable("nidaqmx is not installed")

        def broken():
            raise RuntimeError("bus error")

        search = InstrumentSearch(listings=(
            Listing("visa", "VISA", lambda: (FoundAddress("visa", "GPIB0::6::INSTR"),)),
            Listing("ni_device", "NI-DAQmx", missing),
            Listing("com_port", "COM ports", broken),
            Listing("kinesis_serial", "Kinesis", lambda: (FoundAddress("kinesis_serial", "55000001"),)),
        ))
        result = search()
        self.assertEqual([f.address for f in result.found], ["GPIB0::6::INSTR", "55000001"])
        self.assertEqual(
            [level for level, _ in result.lines], ["info", "info", "warning", "info"]
        )
        self.assertIn("skipped, nidaqmx is not installed", result.lines[1][1])
        self.assertIn("bus error", result.lines[2][1])
        self.assertGreater(result.finished_at, 0)

    def test_a_stuck_listing_is_reported_and_left_behind(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck():
            release.wait(5)
            return ()

        search = InstrumentSearch(timeout_s=0.2, listings=(
            Listing("visa", "VISA", stuck),
            Listing("com_port", "COM ports", lambda: (FoundAddress("com_port", "COM3"),)),
        ))
        result = search()
        self.assertEqual([f.address for f in result.found], ["COM3"])
        self.assertIn("did not finish", result.lines[0][1])

    def test_the_default_listings_cover_the_four_kinds(self):
        search = InstrumentSearch(types.SimpleNamespace(visa=NoOpenVisa(()), kinesis=None))
        self.assertEqual([l.kind for l in search.listings], ["visa", "com_port", "kinesis_serial", "ni_device"])

    def test_module_imports_no_vendor_library_at_import_time(self):
        source = Path(search_module.__file__).read_text(encoding="utf-8")
        top_level = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
        for name in ("serial", "pyvisa", "nidaqmx", "ctypes"):
            self.assertFalse(any(name in line for line in top_level), name)


if __name__ == "__main__":
    unittest.main()
