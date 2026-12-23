"""Qt-free tests of a write to the artificial channel that is not a sweep
point (a queue manual set, the router), through the channel service.

The service keeps the artificial channel's answer: a refused value is a
``refused`` result and a ramp stopped by a force stop is ``aborted``; neither
is recorded. Sweep points are covered by ``test_scan_artificial_skip``.
"""

import unittest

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


if __name__ == "__main__":
    unittest.main()
