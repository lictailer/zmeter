import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

import numpy as np

from core.artificial_channel_logic import ArtificialChannelLogic
from core.scan_logic import ScanLogic
from tests.fake_channel_service import FakeChannelService
from tests.simulated_devices import DRIVERS, connected_logic


class FakeArtificialChannelLogic:
    artificial_channels = ("n", "E")

    def __init__(self, rejected_values=()):
        self.rejected_values = set(rejected_values)
        self.skip_read = False

    def has_artificial_channel(self, channel):
        return channel == "E"

    def set_channel_value(self, _channel, value, is_scan_write=False):
        self.skip_read = is_scan_write and value in self.rejected_values
        return {"skipped": self.skip_read}

    def consume_skip_read_for_scan(self):
        return self.skip_read


class FakeMainWindow:
    """Counts writes and reads; no device is involved, so these scans need
    no simulated device."""

    def __init__(self, rejected_values=()):
        self.equips = {"mock": object()}
        self.artificial_channel_logic = FakeArtificialChannelLogic(rejected_values)
        self.writes = []
        self.reads = []

    @property
    def channel_service(self):
        return FakeChannelService(
            self.equips, self.write_info, self.read_info, artificial=self.artificial_channel_logic
        )

    def write_info(self, value, channel):
        self.writes.append((channel, value))

    def read_info(self, channel):
        self.reads.append(channel)
        return float(len(self.reads))


class CoupledArtificialMainWindow:
    """Artificial channels n and E over channel_A of one simulated device and
    channel_B of another (``tests/simulated_devices.py``)."""

    def __init__(self, test, driver):
        logic_1, _simulator = connected_logic(test, driver)
        logic_2, _simulator = connected_logic(test, driver)
        self.equips = {
            "device_1": SimpleNamespace(logic=logic_1),
            "device_2": SimpleNamespace(logic=logic_2),
        }
        self.channels = {
            "device_1_channel_A": (logic_1, "channel_A"),
            "device_2_channel_B": (logic_2, "channel_B"),
        }
        self.artificial_channel_logic = ArtificialChannelLogic(
            write_channel=self.write_info,
            read_channel=self.read_info,
            original_channel_x_name="device_1_channel_A",
            original_channel_y_name="device_2_channel_B",
            artificial_channel_x_name="n",
            artificial_channel_y_name="E",
            original_channel_x_limits=(-1.0, 1.0),
            original_channel_y_limits=(-1.0, 1.0),
            resolve_device_label=lambda _channel: "shared_device",
        )
        self.artificial_channel_logic.RAMP_INTER_STEP_DELAY_S = 0.0

    @property
    def channel_service(self):
        return FakeChannelService(
            self.equips, self.write_info, self.read_info, artificial=self.artificial_channel_logic
        )

    def write_info(self, value, channel):
        logic, name = self.channels[channel]
        getattr(logic, f"set_{name}")(value)

    def read_info(self, channel):
        logic, name = self.channels[channel]
        return getattr(logic, f"get_{name}")()


def make_scan_config(outer_channel):
    return {
        "levels": {
            "level0": {
                "setters": {"setter0": {"channel": "mock_inner"}},
                "getters": ["mock_read"],
                "setting_array": np.array([[10.0, 20.0]]),
                "settle_time": 0.0,
                "start_wait_time": 0.0,
                "manual_set_before": [],
                "manual_set_after": [],
            },
            "level1": {
                "setters": {"setter0": {"channel": outer_channel}},
                "getters": ["none"],
                "setting_array": np.array([[0.0, 1.0]]),
                "settle_time": 0.0,
                "start_wait_time": 0.0,
                "manual_set_before": [],
                "manual_set_after": [],
            },
        }
    }


def make_coupled_scan_config():
    targets = np.linspace(-3.0, 3.0, 31)
    return {
        "levels": {
            "level0": {
                "setters": {"setter0": {"channel": "artificial_channel_n"}},
                "getters": [
                    "device_1_channel_A",
                    "device_2_channel_B",
                    "artificial_channel_n",
                ],
                "setting_array": np.array([targets]),
                "settle_time": 0.0,
                "start_wait_time": 0.0,
                "manual_set_before": [],
                "manual_set_after": [],
            },
            "level1": {
                "setters": {"setter0": {"channel": "artificial_channel_E"}},
                "getters": ["none"],
                "setting_array": np.array([targets]),
                "settle_time": 0.0,
                "start_wait_time": 0.0,
                "manual_set_before": [],
                "manual_set_after": [],
            },
        }
    }


class ScanArtificialSkipTests(unittest.TestCase):
    def test_rejected_outer_artificial_write_skips_only_its_inner_slice(self):
        main_window = FakeMainWindow(rejected_values={0.0})
        logic = ScanLogic(channels=main_window.channel_service)
        logic.initialize_scan_data(make_scan_config("artificial_channel_E"))

        logic.looping(logic.max_level)

        inner_data = logic.level_data_arrays[0][0]
        self.assertTrue(np.isnan(inner_data[0]).all())
        self.assertTrue(np.isfinite(inner_data[1]).all())
        self.assertEqual(
            main_window.writes,
            [("mock_inner", 10.0), ("mock_inner", 20.0)],
        )
        self.assertEqual(main_window.reads, ["mock_read", "mock_read"])

    def test_non_artificial_outer_write_still_runs_every_inner_slice(self):
        main_window = FakeMainWindow()
        logic = ScanLogic(channels=main_window.channel_service)
        logic.initialize_scan_data(make_scan_config("mock_outer"))

        logic.looping(logic.max_level)

        inner_data = logic.level_data_arrays[0][0]
        self.assertTrue(np.isfinite(inner_data).all())
        self.assertEqual(len(main_window.reads), 4)

    def test_nested_artificial_pair_measures_both_halves_without_mislabeling(self):
        # The original channels are real simulated devices, run on the legacy
        # mock and on sim_device (phase 1 parity).
        for driver in DRIVERS:
            with self.subTest(driver=driver):
                self._check_nested_artificial_pair(CoupledArtificialMainWindow(self, driver))

    def _check_nested_artificial_pair(self, main_window):
        logic = ScanLogic(channels=main_window.channel_service)
        config = make_coupled_scan_config()
        logic.initialize_scan_data(config)

        with redirect_stdout(io.StringIO()):
            logic.looping(logic.max_level)

        channel_a = logic.level_data_arrays[0][0]
        channel_b = logic.level_data_arrays[0][1]
        artificial_n = logic.level_data_arrays[0][2]
        finite_mask = (
            np.isfinite(channel_a)
            & np.isfinite(channel_b)
            & np.isfinite(artificial_n)
        )
        targets = config["levels"]["level0"]["setting_array"][0]
        expected_mask = np.zeros_like(finite_mask)

        for e_index, e_value in enumerate(targets):
            for n_index, n_value in enumerate(targets):
                physical = main_window.artificial_channel_logic._artificial_to_original_coordinate(
                    n_value,
                    e_value,
                )
                expected_mask[e_index, n_index] = (
                    main_window.artificial_channel_logic._is_original_coordinate_within_limits(
                        *physical
                    )
                )

                if not finite_mask[e_index, n_index]:
                    continue
                # The simulated readings add about 1 mV of noise.
                self.assertAlmostEqual(
                    channel_a[e_index, n_index] + channel_b[e_index, n_index],
                    n_value,
                    delta=0.01,
                )
                self.assertAlmostEqual(
                    channel_a[e_index, n_index] - channel_b[e_index, n_index],
                    e_value,
                    delta=0.01,
                )
                self.assertAlmostEqual(
                    artificial_n[e_index, n_index],
                    n_value,
                )

        self.assertTrue(np.array_equal(finite_mask, expected_mask))
        self.assertTrue(finite_mask[targets < 0].any())
        self.assertTrue(finite_mask[targets > 0].any())


if __name__ == "__main__":
    unittest.main()


class ArtificialRoutingTests(unittest.TestCase):
    """Phase 2 PR 12 routes a scan point to the artificial channel by its
    device (``artificial_channel``). Before, the bare channel name decided,
    so a physical channel named like an artificial one (``lockin_E``) went to
    the artificial channel logic."""

    def make_logic(self):
        artificial = FakeArtificialChannelLogic()
        artificial_calls = []
        original_set = artificial.set_channel_value

        def set_channel_value(channel, value, is_scan_write=False):
            artificial_calls.append(("write", channel, value))
            return original_set(channel, value, is_scan_write)

        artificial.set_channel_value = set_channel_value
        artificial.read_channel_value = lambda channel: (
            artificial_calls.append(("read", channel)) or 7.0
        )
        device_calls = []
        channels = FakeChannelService(
            ("lockin",),
            write=lambda value, full: device_calls.append(("write", full, value)),
            read=lambda full: device_calls.append(("read", full)) or 3.0,
            artificial=artificial,
        )
        return ScanLogic(channels=channels), device_calls, artificial_calls

    def test_physical_channel_named_like_an_artificial_one_goes_to_its_device(self):
        logic, device_calls, artificial_calls = self.make_logic()
        logic._build_write_payload = lambda *_indices: {"lockin": {"E": 0.5}}
        logic.multi_thread_write(0, 0)
        reads = logic.multi_thread_read({"lockin": ["E"]}, 0, 0)
        self.assertEqual(device_calls, [("write", "lockin_E", 0.5), ("read", "lockin_E")])
        self.assertEqual(artificial_calls, [])
        self.assertEqual(reads, {"lockin_E": 3.0})

    def test_artificial_device_channels_go_to_the_artificial_logic(self):
        logic, device_calls, artificial_calls = self.make_logic()
        logic._build_write_payload = lambda *_indices: {"artificial_channel": {"E": 0.5}}
        logic.multi_thread_write(0, 0)
        reads = logic.multi_thread_read({"artificial_channel": ["E"]}, 0, 0)
        self.assertEqual(artificial_calls, [("write", "E", 0.5), ("read", "E")])
        self.assertEqual(device_calls, [])
        self.assertEqual(reads, {"artificial_channel_E": 7.0})


class UnmatchedChannelNameTests(unittest.TestCase):
    """Names the service's device list does not parse keep the device the
    scan engine named before PR 12, so errors name the channel as written."""

    def test_built_in_groups_and_empty_channel_names(self):
        logic = ScanLogic(channels=FakeChannelService(("daq",), write=lambda *_: None))
        self.assertEqual(
            logic.extract_device_from_channel("compensated_target_daq_AO0"),
            ("compensated_target", "daq_AO0"),
        )
        self.assertEqual(logic.extract_device_from_channel("daq_"), ("daq", ""))
        self.assertEqual(logic.extract_device_from_channel("nothing"), ("nothing", ""))
        logic._build_write_payload = lambda *_indices: {"compensated_target": {"daq_AO0": 1.0}}
        with self.assertRaisesRegex(
            RuntimeError,
            "channel=compensated_target_daq_AO0; value=1.0; cause=KeyError: "
            "\"No equipment found that matches channel 'compensated_target_daq_AO0'.\"",
        ):
            logic.multi_thread_write(0, 0)
