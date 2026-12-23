"""Tests of a write to the artificial channel that is not a sweep point (a
queue manual set, the router, a scan's manual set, an inner write of Shift
Compensation), through the channel service. No widget and no Qt application
is needed (the Shift Compensation logic is a plain ``QObject``).

The service keeps the artificial channel's answer: a refused value is a
``refused`` result and a ramp stopped by a force stop is ``aborted``; neither
is recorded. Sweep points are covered by ``test_scan_artificial_skip``.
"""

import unittest

import numpy as np

from core.shift_compensation.logic import ShiftCompensationLogic
from zcore.channels import WriteSource, WriteStatus
from zcore.channels.providers import ArtificialScanProvider, LegacyProvider
from zcore.channels.service import ChannelService


class _ArtificialLogic:
    """The part of the artificial channel logic the channel layer calls."""

    artificial_channels = ("n", "E")

    def __init__(self):
        self.calls = []
        self.answer = {"skipped": False}

    def set_channel_value(self, name, value, is_scan_write=False):
        self.calls.append((name, value, is_scan_write))
        return dict(self.answer)


class ArtificialChannelWriteOutsideAScanTests(unittest.TestCase):
    """The channel service reports what the artificial channel answered for a
    write that is not a sweep point (queue manual set, router)."""

    def setUp(self):
        self.artificial = _ArtificialLogic()
        setters = {"artificial_channel": {"n": lambda value: None}}
        self.service = ChannelService(LegacyProvider(lambda: setters, dict))
        self.service.set_artificial_provider(ArtificialScanProvider(self.artificial))
        self.addCleanup(self.service.close)

    def test_written_value_is_recorded_as_before(self):
        result = self.service.write("artificial_channel_n", 1.5, WriteSource.QUEUE)
        self.assertTrue(result.written)
        self.assertIs(result.source, WriteSource.QUEUE)
        self.assertEqual(
            self.service.record.latest_write("artificial_channel_n").value, 1.5
        )
        self.assertEqual(self.artificial.calls, [("n", 1.5, False)])

    def test_refused_value_is_refused_and_not_recorded(self):
        self.artificial.answer = {"skipped": True, "reason": "original_limit_exceeded"}
        result = self.service.write("artificial_channel_n", 9.0, WriteSource.ROUTER)
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertEqual(
            result.reason, "refused by the artificial channel: original_limit_exceeded"
        )
        self.assertIsNone(self.service.record.latest("artificial_channel_n"))
        # The scan's skip flag belongs to sweep points only.
        self.assertFalse(self.service.consume_scan_limit_refusal())

    def test_ramp_stopped_by_a_force_stop_is_aborted_and_not_recorded(self):
        self.artificial.answer = {"skipped": False, "aborted": True}
        result = self.service.write("artificial_channel_n", 2.0, WriteSource.QUEUE)
        self.assertIs(result.status, WriteStatus.ABORTED)
        self.assertIsNone(self.service.record.latest("artificial_channel_n"))

    def test_unknown_artificial_name_keeps_the_old_error(self):
        with self.assertRaisesRegex(
            KeyError, "Variable 'x' not found in equipment 'artificial_channel'"
        ):
            self.service.write("artificial_channel_x", 1.0, WriteSource.QUEUE)
        self.assertEqual(self.artificial.calls, [])


class _LimitedArtificialLogic:
    """An artificial channel that refuses a value above its limit."""

    artificial_channels = ("n", "E")

    def __init__(self, limit):
        self.limit = limit
        self.value = 0.0

    def set_channel_value(self, name, value, is_scan_write=False):
        if value > self.limit:
            return {"skipped": True, "reason": "original_limit_exceeded"}
        self.value = value
        return {"skipped": False}


class ShiftCompensationWithAnArtificialSourceTests(unittest.TestCase):
    """Shift Compensation with the artificial channel as a mapping source
    writes through the channel service: when the artificial channel refuses
    the source value, the source did not move, so the target correction is
    not written and the compensated write reports False."""

    def setUp(self):
        self.artificial = _LimitedArtificialLogic(limit=5.0)
        self.target = 0.1
        self.target_writes = []

        def write_target(value):
            self.target = value
            self.target_writes.append(round(value, 6))

        setters = {
            "artificial_channel": {
                "n": lambda value: self.fail("the catalog callable is not used"),
            },
            "daq": {"AO0": write_target},
        }
        getters = {
            "artificial_channel": {"n": lambda: self.artificial.value},
            "daq": {"AI0": lambda: self.target},
        }
        self.service = ChannelService(
            LegacyProvider(lambda: setters, lambda: getters)
        )
        self.service.set_artificial_provider(ArtificialScanProvider(self.artificial))
        self.addCleanup(self.service.close)

        self.logic = ShiftCompensationLogic(
            write_channel=lambda value, channel: self.service.write(
                channel, value
            ).written,
            read_channel=self.service.read,
            value_record=self.service.record,
        )
        self.logic.set_available_channels(
            ("artificial_channel_n", "daq_AO0"), ("artificial_channel_n", "daq_AI0")
        )
        mapping = self.logic.add_mapping()
        source = np.arange(0.0, 20.0, 1.0)
        self.logic.set_points(mapping.mapping_id, source, 0.01 * source, csv_name="t.csv")
        self.logic.update_mapping(
            mapping.mapping_id,
            source_set="artificial_channel_n",
            source_read="artificial_channel_n",
            target_set="daq_AO0",
            target_read="daq_AI0",
        )
        self.logic.fit(mapping.mapping_id, model="polynomial", options={"degree": 1})
        self.logic.activate(mapping.mapping_id)

    def test_accepted_source_value_moves_the_source_and_corrects_the_target(self):
        self.assertTrue(self.logic.write_source("artificial_channel_n", 2.0))
        self.assertEqual(self.artificial.value, 2.0)
        self.assertEqual(self.target_writes, [0.12])

    def test_refused_source_value_leaves_the_target_alone_and_reports_false(self):
        self.assertTrue(self.logic.write_source("artificial_channel_n", 2.0))
        self.target_writes.clear()

        self.assertFalse(self.logic.write_source("artificial_channel_n", 9.0))

        self.assertEqual(self.artificial.value, 2.0)  # the source did not move
        self.assertEqual(self.target_writes, [])  # no correction was written
        self.assertEqual(
            self.service.record.latest_write("artificial_channel_n").value, 2.0
        )


if __name__ == "__main__":
    unittest.main()
