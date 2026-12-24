"""Missing scan-limit warning: which written channels have no scan limit.

Fake catalogs only; no device is constructed and nothing is written.
"""

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.scan import Scan
from zcore.channels import ChannelId, ChannelSpec, Origin
from zcore.channels.providers import LegacyProvider
from zcore.channels.service import ChannelService
from zcore.channels.system import SystemDevice
from zcore.channels.virtual import VirtualProvider
from zcore.safety import SafetyGate


def _noop(_value):
    return None


class ChannelsWithoutScanLimitTests(unittest.TestCase):
    def setUp(self):
        self.limits = {("nidaq_0", "AO0"): (-1.0, 1.0)}
        setters = {
            "nidaq_0": {"AO0": _noop, "AO1": _noop},
            "keithley_0": {"voltage": _noop},
        }
        self.service = ChannelService(
            LegacyProvider(lambda: setters, lambda: {"nidaq_0": {"AI0": _noop}}),
            gate=SafetyGate(lambda: self.limits),
        )
        self.service.add_provider(SystemDevice(_noop))

    def _missing(self, channels):
        return self.service.channels_without_scan_limit(channels)

    def _virtual(self, device, **depends_on):
        channels = {
            name: SimpleNamespace(
                spec=ChannelSpec(ChannelId(device, name), origin=Origin.VIRTUAL), depends_on=names
            )
            for name, names in depends_on.items()
        }
        self.service.add_provider(VirtualProvider(device, lambda: channels))

    def test_lists_exactly_the_unlimited_physical_channels_once_in_order(self):
        self.assertEqual(
            self._missing(
                ["keithley_0_voltage", "nidaq_0_AO0", "nidaq_0_AO1", "keithley_0_voltage"]
            ),
            ["keithley_0_voltage", "nidaq_0_AO1"],
        )

    def test_nothing_when_all_written_channels_have_limits(self):
        self.limits[("nidaq_0", "AO1")] = (0.0, 2.0)
        self.limits[("keithley_0", "voltage")] = (-5.0, 5.0)
        self.assertEqual(
            self._missing(["nidaq_0_AO0", "nidaq_0_AO1", "keithley_0_voltage"]), []
        )

    def test_built_in_channels_and_readouts_are_not_listed(self):
        self.assertEqual(
            self._missing(["default_wait", "default_slack_notification", "nidaq_0_AI0"]), []
        )

    def test_virtual_channels_name_the_channels_behind_them(self):
        self._virtual("artificial_channel", n=("nidaq_0_AO0", "nidaq_0_AO1"))
        self._virtual(
            "compensated_target",
            nidaq_0_AO0=("nidaq_0_AO0", "artificial_channel_n", "keithley_0_voltage"),
        )
        self.assertEqual(self._missing(["artificial_channel_n"]), ["nidaq_0_AO1"])
        self.assertEqual(
            self._missing(["compensated_target_nidaq_0_AO0"]),
            ["keithley_0_voltage", "nidaq_0_AO1"],
        )

    def test_channels_missing_from_the_catalog_are_skipped(self):
        self._virtual("artificial_channel", n=("gone_AO0", "nidaq_0_AO7"))
        self.assertEqual(
            self._missing(["sr860_0_amplitude", "nidaq_0_AO7", "artificial_channel_n"]), []
        )


class WriteLabelTests(unittest.TestCase):
    """Which device a full channel name belongs to, and the errors for unknown
    names. The longest matching device name wins (phase 2 PR 17; before, the
    first one in the list)."""

    def setUp(self):
        self.calls = []
        self.logged = []
        setters = {
            "lockin": {"0_x": lambda value: self.calls.append(("lockin", value))},
            "lockin_0": {"x": lambda value: self.calls.append(("lockin_0", value))},
        }
        self.service = ChannelService(
            LegacyProvider(lambda: setters, dict),
            gate=SafetyGate(lambda: {("lockin_0", "x"): (-1.0, 1.0)}),
            log=lambda _level, message: self.logged.append(message),
        )

    def _write(self, value, channel):
        return self.service.write(channel, value).written

    def test_longest_matching_device_receives_the_write(self):
        self.assertTrue(self._write(0.5, "lockin_0_x"))
        self.assertEqual(self.calls, [("lockin_0", 0.5)])

    def test_limit_denies_the_write(self):
        self.assertFalse(self._write(2.0, "lockin_0_x"))
        self.assertEqual(self.calls, [])
        self.assertIn("lockin_0_x = 2.0, outside scan limit", self.logged[0])

    def test_nan_is_skipped(self):
        self.assertFalse(self._write(float("nan"), "lockin_0_x"))
        self.assertEqual(self.calls, [])

    def test_unknown_channel_and_variable_raise(self):
        with self.assertRaisesRegex(KeyError, "No equipment found"):
            self._write(0.1, "keithley_0_voltage")
        with self.assertRaisesRegex(KeyError, "not found in equipment 'lockin'"):
            self._write(0.1, "lockin_1_x")


class ScanWarningTests(unittest.TestCase):
    LEVELS = {
        "level0": {
            "setters": {
                "setter0": {"channel": "nidaq_0_AO0"},
                "setter1": {"channel": "none"},
            },
            "getters": ["nidaq_0_AI0"],
            "manual_set_before": [{"keithley_0_voltage": 0.1}],
            "manual_set_after": [{"default_wait": 1.0}],
        },
        "level1": {
            "setters": {"setter0": {"channel": "nidaq_0_AO1"}},
            "getters": ["none"],
            "manual_set_before": [],
            "manual_set_after": [],
        },
    }

    def _warn(self, check):
        warnings = []
        fake = SimpleNamespace(
            main_window=SimpleNamespace(
                channel_service=SimpleNamespace(channels_without_scan_limit=check)
            ),
            _log_warning=warnings.append,
            channel_references_from_models=Scan.channel_references_from_models,
            _WRITTEN_REFERENCE_KINDS=Scan._WRITTEN_REFERENCE_KINDS,
        )
        Scan._warn_channels_without_scan_limit(fake, self.LEVELS)
        return warnings

    def test_checks_setters_and_manual_sets_but_not_getters(self):
        seen = []

        def check(channels):
            seen.append(list(channels))
            return ["nidaq_0_AO0", "nidaq_0_AO1"]

        warnings = self._warn(check)
        self.assertEqual(
            sorted(seen[0]),
            ["default_wait", "keithley_0_voltage", "nidaq_0_AO0", "nidaq_0_AO1"],
        )
        self.assertEqual(
            warnings,
            [
                "[ScanRange] No scan limit for nidaq_0_AO0, nidaq_0_AO1; "
                "these writes are not range-checked."
            ],
        )

    def test_no_line_when_every_channel_has_a_limit(self):
        self.assertEqual(self._warn(lambda channels: []), [])

    def test_failing_check_is_a_warning_and_never_raises(self):
        def broken(_channels):
            raise RuntimeError("catalog gone")

        warnings = self._warn(broken)
        self.assertEqual(
            warnings,
            ["[ScanRange] Scan-limit check failed: RuntimeError: catalog gone"],
        )

    def test_main_window_without_a_channel_service_logs_nothing(self):
        fake = SimpleNamespace(main_window=SimpleNamespace(), _log_warning=self.fail)
        Scan._warn_channels_without_scan_limit(fake, self.LEVELS)


if __name__ == "__main__":
    unittest.main()
