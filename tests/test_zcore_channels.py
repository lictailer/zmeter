"""Qt-free tests of the channel types (phase 2 PR 10, ADR 006)."""

import unittest

from zcore.channels import (
    Access,
    ChannelId,
    ChannelKind,
    ChannelSpec,
    Origin,
    UnknownChannelError,
    WriteResult,
    WriteSource,
    WriteStatus,
)


class ChannelIdTests(unittest.TestCase):
    def test_full_round_trip_with_underscores_in_both_parts(self):
        devices = ("nidaq_0", "mock_device_1", "sr860")
        for device, name in (
            ("nidaq_0", "AO0"),
            ("mock_device_1", "ramp_channel_A"),
            ("sr860", "dc_level"),
        ):
            channel = ChannelId(device, name)
            self.assertEqual(channel.full, f"{device}_{name}")
            self.assertEqual(ChannelId.parse(channel.full, devices), channel)

    def test_longest_device_name_wins_when_one_name_starts_another(self):
        devices = ("lockin", "lockin_0")
        self.assertEqual(ChannelId.parse("lockin_0_x", devices), ChannelId("lockin_0", "x"))
        # The order of the device list does not matter.
        self.assertEqual(
            ChannelId.parse("lockin_0_x", tuple(reversed(devices))),
            ChannelId("lockin_0", "x"),
        )
        self.assertEqual(ChannelId.parse("lockin_1_x", devices), ChannelId("lockin", "1_x"))

    def test_device_name_needs_an_underscore_and_a_rest(self):
        with self.assertRaises(UnknownChannelError):
            ChannelId.parse("lockin0_x", ("lockin",))
        with self.assertRaises(UnknownChannelError):
            ChannelId.parse("lockin_", ("lockin",))
        with self.assertRaises(UnknownChannelError):
            ChannelId.parse("lockin", ("lockin",))

    def test_unknown_channel_is_a_key_error_with_a_readable_message(self):
        with self.assertRaises(KeyError) as caught:
            ChannelId.parse("keithley_0_voltage", ("nidaq_0",))
        self.assertEqual(
            str(caught.exception), "No device found that matches channel 'keithley_0_voltage'."
        )

    def test_ids_are_frozen_hashable_and_need_both_parts(self):
        channel = ChannelId("default", "wait")
        self.assertEqual({channel: 1}[ChannelId("default", "wait")], 1)
        with self.assertRaises(Exception):
            channel.device = "other"
        with self.assertRaises(ValueError):
            ChannelId("", "wait")
        with self.assertRaises(ValueError):
            ChannelId("default", "")


class ChannelSpecTests(unittest.TestCase):
    def test_defaults_describe_a_legacy_scalar(self):
        spec = ChannelSpec(ChannelId("nidaq_0", "AO0"))
        self.assertIs(spec.kind, ChannelKind.SCALAR)
        self.assertIs(spec.access, Access.READ_WRITE)
        self.assertIs(spec.origin, Origin.LEGACY)
        self.assertIsNone(spec.unit)
        self.assertIsNone(spec.limits)

    def test_values_are_normalized_and_checked(self):
        spec = ChannelSpec(
            ChannelId("sim_device_1", "channel_A"),
            kind="array",
            access="r",
            unit="V",
            limits=(None, 5),
            shape=[8, 12],
            origin="physical",
        )
        self.assertIs(spec.kind, ChannelKind.ARRAY)
        self.assertTrue(spec.access.readable)
        self.assertFalse(spec.access.writable)
        self.assertEqual(spec.limits, (None, 5.0))
        self.assertEqual(spec.shape, (8, 12))
        with self.assertRaises(ValueError):
            ChannelSpec(ChannelId("a", "b"), limits=(2.0, 1.0))
        with self.assertRaises(ValueError):
            ChannelSpec(ChannelId("a", "b"), limits=(1.0,))
        with self.assertRaises(TypeError):
            ChannelSpec("a_b")


class WriteResultTests(unittest.TestCase):
    def test_skipped_nan_is_not_a_refusal(self):
        result = WriteResult.skipped("nidaq_0_AO0", float("nan"))
        self.assertIs(result.status, WriteStatus.SKIPPED)
        self.assertFalse(result.written)
        self.assertFalse(result.refused)

    def test_refusal_needs_a_reason_and_keeps_the_source(self):
        result = WriteResult.refusal(
            "nidaq_0_AO0", 2.0, "outside scan limit: 2.0 not in [-1, 1]", WriteSource.QUEUE
        )
        self.assertTrue(result.refused)
        self.assertFalse(result.written)
        self.assertIs(result.source, WriteSource.QUEUE)
        with self.assertRaises(ValueError):
            WriteResult("c", 1.0, WriteStatus.REFUSED)

    def test_only_written_counts_as_written(self):
        self.assertTrue(WriteResult.ok("c", 1.0).written)
        for result in (
            WriteResult.incomplete("c", 1.0, "correction failed"),
            WriteResult.aborted("c", 1.0, "force stop"),
        ):
            self.assertFalse(result.written)
            self.assertFalse(result.refused)

    def test_status_and_source_accept_their_strings(self):
        result = WriteResult("c", 1.0, "written", source="router")
        self.assertIs(result.status, WriteStatus.WRITTEN)
        self.assertIs(result.source, WriteSource.ROUTER)


if __name__ == "__main__":
    unittest.main()
