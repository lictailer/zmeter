"""Qt-free tests of the channel service and the legacy provider (phase 2
PR 11, ADR 006). Fake callables only; no device."""

import math
import unittest

from zcore.channels import (
    Access,
    ChannelId,
    Origin,
    WriteSource,
    WriteStatus,
)
from zcore.channels.providers import LegacyProvider
from zcore.channels.service import ChannelService


class _Catalog:
    """Setter and getter maps that a test can replace, as the main window
    replaces its maps when the catalog changes."""

    def __init__(self):
        self.calls = []
        self.values = {"dev_a": 1.5, "dev_b": -2.0}
        self.setters = {
            "dev": {
                "a": lambda value: self._set("dev_a", value),
                "b": lambda value: self._set("dev_b", value),
            },
            "compensated_target": {"dev_b": lambda value: self._compensated(value)},
            "default": {"wait": lambda value: self.calls.append(("default_wait", value))},
        }
        self.getters = {
            "dev": {"a": lambda: self._get("dev_a"), "c": lambda: 7.0},
            "compensated_target": {"dev_b": lambda: self._get("dev_b")},
        }
        self.compensated_result = None

    def _set(self, channel, value):
        self.calls.append((channel, value))
        self.values[channel] = value
        return "ignored"

    def _get(self, channel):
        self.calls.append((channel, "read"))
        return self.values[channel]

    def _compensated(self, value):
        self.calls.append(("compensated_target_dev_b", value))
        return self.compensated_result


def _service(catalog, limits=None, log=None):
    return ChannelService(
        LegacyProvider(
            lambda: catalog.setters,
            lambda: catalog.getters,
            incomplete_on_false=("compensated_source", "compensated_target"),
        ),
        scan_limits=lambda: {} if limits is None else limits,
        on_scan_limit_refusal=None if log is None else log.append,
    )


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.catalog = _Catalog()
        self.log = []
        self.limits = {("dev", "a"): (-1.0, 1.0)}
        self.service = _service(self.catalog, self.limits, self.log)

    def test_written_value_is_recorded_with_its_source(self):
        result = self.service.write("dev_a", 0.5, WriteSource.ROUTER)
        self.assertIs(result.status, WriteStatus.WRITTEN)
        self.assertIs(result.source, WriteSource.ROUTER)
        self.assertEqual(self.catalog.calls, [("dev_a", 0.5)])
        self.assertEqual(self.service.record.latest_write("dev_a").value, 0.5)

    def test_nan_is_skipped_not_refused_and_not_recorded(self):
        result = self.service.write("dev_a", float("nan"))
        self.assertIs(result.status, WriteStatus.SKIPPED)
        self.assertFalse(result.refused)
        self.assertEqual(self.catalog.calls, [])
        self.assertIsNone(self.service.record.latest("dev_a"))
        self.assertFalse(self.service.consume_scan_limit_refusal())

    def test_scan_limit_refusal_has_a_reason_a_log_line_and_sets_the_flag_once(self):
        result = self.service.write("dev_a", 2.0)
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertTrue(result.reason.startswith("outside scan limit"))
        self.assertEqual(
            self.log, ["[ScanRange] Denied write 'dev_a'=2.0 outside [-1.0, 1.0]."]
        )
        self.assertEqual(self.catalog.calls, [])
        self.assertIsNone(self.service.record.latest("dev_a"))
        self.assertTrue(self.service.consume_scan_limit_refusal())
        self.assertFalse(self.service.consume_scan_limit_refusal())

    def test_refusal_from_any_source_sets_the_flag_and_reset_clears_it(self):
        self.service.write("dev_a", -3.0, WriteSource.QUEUE)
        self.service.reset_scan_limit_refusal()
        self.assertFalse(self.service.consume_scan_limit_refusal())

    def test_limit_bounds_are_inclusive_and_other_channels_unlimited(self):
        self.assertTrue(self.service.write("dev_a", 1.0).written)
        self.assertTrue(self.service.write("dev_a", -1.0).written)
        self.assertTrue(self.service.write("dev_b", 100.0).written)

    def test_unknown_channel_and_variable_keep_the_old_error_text(self):
        with self.assertRaises(KeyError) as caught:
            self.service.write("other_x", 0.1)
        self.assertEqual(caught.exception.args[0], "No equipment found that matches channel 'other_x'.")
        with self.assertRaises(KeyError) as caught:
            self.service.write("dev_z", 0.1)
        self.assertEqual(
            caught.exception.args[0],
            "Variable 'z' not found in equipment 'dev'. Check your channel name 'dev_z'.",
        )

    def test_partial_compensated_write_is_incomplete_and_not_recorded(self):
        self.catalog.compensated_result = False
        result = self.service.write("compensated_target_dev_b", 0.1)
        self.assertIs(result.status, WriteStatus.INCOMPLETE)
        self.assertFalse(result.written)
        self.assertIsNone(self.service.record.latest("compensated_target_dev_b"))
        self.assertFalse(self.service.consume_scan_limit_refusal())
        self.catalog.compensated_result = None
        self.assertTrue(self.service.write("compensated_target_dev_b", 0.1).written)

    def test_a_device_setter_returning_false_is_still_written(self):
        self.catalog.setters["dev"]["a"] = lambda value: False
        self.assertTrue(self.service.write("dev_a", 0.1).written)

    def test_device_error_propagates_and_records_nothing(self):
        def broken(_value):
            raise RuntimeError("instrument offline")

        self.catalog.setters["dev"]["a"] = broken
        with self.assertRaisesRegex(RuntimeError, "instrument offline"):
            self.service.write("dev_a", 0.1)
        self.assertIsNone(self.service.record.latest("dev_a"))

    def test_channel_id_skips_the_label_search(self):
        self.catalog.setters["dev_a"] = {"x": lambda value: self.catalog.calls.append(("dev_a_x", value))}
        # The string rule takes the first matching label ("dev"); the id names
        # its device.
        self.assertTrue(self.service.write(ChannelId("dev_a", "x"), 0.2).written)
        self.assertEqual(self.catalog.calls, [("dev_a_x", 0.2)])

    def test_replaced_maps_are_seen_at_the_next_call(self):
        self.catalog.setters = {"new": {"y": lambda value: self.catalog.calls.append(("new_y", value))}}
        self.assertTrue(self.service.write("new_y", 3.0).written)
        with self.assertRaises(KeyError):
            self.service.write("dev_a", 0.1)

    def test_write_many_keeps_order_and_returns_each_result(self):
        results = self.service.write_many(
            {"dev": {"dev_b": 0.1, "dev_a": 5.0}, "default": {"default_wait": 0.0}}
        )
        self.assertEqual(
            [(result.channel, result.status) for result in results],
            [
                ("dev_b", WriteStatus.WRITTEN),
                ("dev_a", WriteStatus.REFUSED),
                ("default_wait", WriteStatus.WRITTEN),
            ],
        )
        self.assertEqual(
            sorted(self.catalog.calls), [("default_wait", 0.0), ("dev_b", 0.1)]
        )


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.catalog = _Catalog()
        self.service = _service(self.catalog)

    def test_read_returns_and_records_the_value(self):
        self.assertEqual(self.service.read("dev_a"), 1.5)
        self.assertEqual(self.service.record.latest_reading("dev_a").value, 1.5)

    def test_none_reads_nan_without_a_device(self):
        self.assertTrue(math.isnan(self.service.read("none")))
        self.assertEqual(self.catalog.calls, [])

    def test_unknown_channel_and_variable_keep_the_old_error_text(self):
        with self.assertRaisesRegex(KeyError, "No equipment found that matches channel 'x_y'"):
            self.service.read("x_y")
        with self.assertRaisesRegex(KeyError, "Variable 'b' not found in equipment 'dev'"):
            self.service.read("dev_b")

    def test_read_many_in_order(self):
        self.assertEqual(
            self.service.read_many({"dev": ["dev_c", "dev_a"]}), {"dev_c": 7.0, "dev_a": 1.5}
        )


class LegacyProviderTests(unittest.TestCase):
    def test_devices_and_specs(self):
        catalog = _Catalog()
        provider = LegacyProvider(lambda: catalog.setters, lambda: catalog.getters)
        self.assertEqual(provider.devices(), ("dev", "compensated_target", "default"))
        specs = {spec.id.full: spec for spec in provider.specs()}
        self.assertIs(specs["dev_a"].access, Access.READ_WRITE)
        self.assertIs(specs["dev_b"].access, Access.WRITE)
        self.assertIs(specs["dev_c"].access, Access.READ)
        self.assertTrue(all(spec.origin is Origin.LEGACY and spec.unit is None for spec in specs.values()))


if __name__ == "__main__":
    unittest.main()
