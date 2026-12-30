import math
import threading
import unittest

import numpy as np

from tests.shift_compensation_fixture import FakeLab, g_x, g_y
from zcore.channels import WriteSource, WriteStatus
from zcore.channels.shift_compensation.fitting import MappingFitError
from zcore.channels.shift_compensation.logic import (
    Mapping,
    MappingsChanged,
    ShiftCompensationError,
    ShiftCompensationLogic,
    evaluate_points,
)


class CompensatedSourceTests(unittest.TestCase):
    def test_source_setter_keeps_the_spot_still(self):
        lab = FakeLab()
        lab.add_xy_mappings()
        lab.values.update(rot_angle=10.0, daq_AO0=0.1, daq_AO1=-0.05)
        spot = (lab.read_info("spot_x"), lab.read_info("spot_y"))
        for angle in (25.0, 90.0, 170.0, 300.0):
            self.assertTrue(lab.write_info(angle, "compensated_source_rot_angle"))
            self.assertEqual(lab.values["rot_angle"], angle)
            self.assertAlmostEqual(lab.read_info("spot_x"), spot[0], places=9)
            self.assertAlmostEqual(lab.read_info("spot_y"), spot[1], places=9)

    def test_order_is_read_source_read_targets_set_source_set_targets(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.reads.clear()
        lab.writes.clear()
        lab.write_info(30.0, "compensated_source_rot_angle")
        self.assertEqual(lab.reads, ["rot_angle", "daq_AI0"])
        self.assertEqual([c for c, _v in lab.writes], ["rot_angle", "daq_AO0"])

    def test_corrections_onto_one_target_add_up(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_y)
        lab.values.update(rot_angle=0.0, daq_AO0=0.2)
        lab.write_info(60.0, "compensated_source_rot_angle")
        expected = 0.2 + (g_x(60) - g_x(0)) + (g_y(60) - g_y(0))
        self.assertAlmostEqual(lab.values["daq_AO0"], float(expected), places=6)

    def test_denied_source_write_leaves_targets_alone(self):
        lab = FakeLab()
        lab.add_xy_mappings()
        lab.values.update(daq_AO0=0.1, daq_AO1=0.2)
        lab.denied["rot_angle"] = (0.0, 180.0)
        self.assertFalse(lab.write_info(200.0, "compensated_source_rot_angle"))
        self.assertEqual(lab.values["daq_AO0"], 0.1)
        self.assertEqual(lab.values["daq_AO1"], 0.2)
        self.assertEqual(lab.values["rot_angle"], 0.0)

    def test_denied_target_write_is_reported(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.denied["daq_AO0"] = (-0.001, 0.001)
        self.assertFalse(lab.write_info(45.0, "compensated_source_rot_angle"))
        self.assertEqual(lab.values["rot_angle"], 45.0)

    def test_a_refused_correction_refuses_the_write_with_its_reason(self):
        """The source moved, one target correction did not: the write is
        refused, so the point of a scan is NaN, and the other target is
        still corrected."""
        lab = FakeLab()
        lab.add_xy_mappings()
        lab.denied["daq_AO0"] = (-0.001, 0.001)
        result = lab.channel_service.write(
            "compensated_source_rot_angle", 45.0, WriteSource.QUEUE
        )
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertIs(result.source, WriteSource.QUEUE)
        self.assertIn("channel 'daq_AO0'", result.reason)
        self.assertFalse(result.refused_by_virtual)
        self.assertEqual([name for name, _value in lab.writes], ["rot_angle", "daq_AO1"])
        self.assertIsNone(lab.channel_value_record.latest("compensated_source_rot_angle"))

    def test_nan_is_not_written(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        for channel in ("compensated_source_rot_angle", "compensated_target_daq_AO0"):
            result = lab.channel_service.write(channel, math.nan)
            self.assertIs(result.status, WriteStatus.SKIPPED)
            result = lab.channel_service.write(channel, math.inf)
            self.assertEqual((result.refused, result.reason), (True, "non-finite value"))
        self.assertEqual(lab.writes, [])

    def test_unpublished_source_raises(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x, activate=False)
        with self.assertRaises(ShiftCompensationError):
            lab.logic.write_source("rot_angle", 1.0, ctx=None)
        with self.assertRaises(ShiftCompensationError):
            lab.logic.read_target("daq_AO0", ctx=None)
        with self.assertRaisesRegex(KeyError, "compensated_target_daq_AO0"):
            lab.write_info(1.0, "compensated_target_daq_AO0")


class CompensatedTargetTests(unittest.TestCase):
    def test_target_setter_adds_correction_from_reference(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.values["rot_angle"] = 80.0
        lab.write_info(0.1, "compensated_target_daq_AO0")
        expected = 0.1 + g_x(80.0) - g_x(mapping.source_values[0])
        self.assertAlmostEqual(lab.values["daq_AO0"], float(expected), places=6)
        # The getter returns the physical value, not the requested one.
        self.assertAlmostEqual(
            lab.read_info("compensated_target_daq_AO0"), float(expected), places=6
        )

    def test_reference_value_only_shifts_by_a_constant(self):
        spots = []
        for x_ref in (None, 45.0):
            lab = FakeLab()
            lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x, x_ref=x_ref)
            row = []
            for angle in (0.0, 30.0, 120.0):
                lab.write_info(angle, "rot_angle")
                lab.write_info(0.1, "compensated_target_daq_AO0")
                row.append(lab.read_info("spot_x"))
            spots.append(np.array(row))
        np.testing.assert_allclose(np.ptp(spots[0]), 0.0, atol=1e-6)
        np.testing.assert_allclose(np.ptp(spots[1]), 0.0, atol=1e-6)
        np.testing.assert_allclose(spots[1] - spots[0], (g_x(0) - g_x(45))[()] * np.ones(3), atol=1e-6)

    def test_target_setter_does_not_read_the_target(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.reads.clear()
        lab.write_info(0.1, "compensated_target_daq_AO0")
        self.assertNotIn("daq_AI0", lab.reads)

    def test_source_is_read_once_until_it_is_written(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.write_info(20.0, "rot_angle")
        lab.reads.clear()
        for value in np.linspace(-0.1, 0.1, 10):
            lab.write_info(value, "compensated_target_daq_AO0")
        self.assertEqual(lab.reads_of("rot_angle"), 1)
        lab.write_info(40.0, "rot_angle")
        lab.write_info(0.0, "compensated_target_daq_AO0")
        lab.write_info(0.0, "compensated_target_daq_AO0")
        self.assertEqual(lab.reads_of("rot_angle"), 2)
        lab.logic.mark_sources_stale()
        lab.write_info(0.0, "compensated_target_daq_AO0")
        self.assertEqual(lab.reads_of("rot_angle"), 3)

    def test_compensated_source_write_also_refreshes_the_reading(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.write_info(50.0, "compensated_source_rot_angle")
        lab.reads.clear()
        lab.write_info(0.0, "compensated_target_daq_AO0")
        # The compensated write recorded a write to rot_angle after its read.
        self.assertEqual(lab.reads_of("rot_angle"), 1)

    def test_parallel_target_writes_use_one_lock_per_target(self):
        lab = FakeLab()
        lab.add_xy_mappings()
        errors = []

        def worker(channel):
            try:
                for value in np.linspace(0, 0.1, 50):
                    lab.write_info(value, channel)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(name,))
            for name in ("compensated_target_daq_AO0", "compensated_target_daq_AO1")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])


class WriteOrderTests(unittest.TestCase):
    """The service derives the order of a point from ``depends_on``."""

    def test_a_target_names_its_sources(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.add_fitted_mapping(
            "daq_AO0", "daq_AI0", g_y, source_set="daq_AO1", source_read="daq_AI1"
        )
        self.assertEqual(
            set(lab.channel_service.depends_on("compensated_target_daq_AO0")),
            {
                "rot_angle", "daq_AO0", "daq_AI0", "daq_AO1", "daq_AI1",
                "compensated_source_rot_angle", "compensated_source_daq_AO1",
            },
        )
        self.assertEqual(
            set(lab.channel_service.depends_on("compensated_source_daq_AO1")),
            {"daq_AO1", "daq_AI1", "daq_AO0", "daq_AI0"},
        )

    def test_a_target_is_written_after_its_sources_whatever_the_batch_order(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        lab.add_fitted_mapping(
            "daq_AO0", "daq_AI0", g_y, source_set="daq_AO1", source_read="daq_AI1"
        )
        lab.writes.clear()
        lab.channel_service.write_many(
            {
                "compensated_target": {"compensated_target_daq_AO0": 0.1},
                "compensated_source": {"compensated_source_daq_AO1": 0.2},
                "rot": {"rot_angle": 30.0},
            }
        )
        # The source with its correction and the angle (another device, in
        # parallel), then the target.
        names = [name for name, _value in lab.writes]
        self.assertEqual(names[-1], "daq_AO0")
        self.assertEqual(
            [name for name in names if name != "rot_angle"], ["daq_AO1", "daq_AO0", "daq_AO0"]
        )
        x_ref, y_ref = (m.reference_value() for m in lab.logic.mappings())
        fits = [m.fit for m in lab.logic.mappings()]
        expected = 0.1 + sum(
            float(fit.evaluate(now) - fit.evaluate(ref))
            for fit, now, ref in zip(fits, (30.0, 0.2), (x_ref, y_ref))
        )
        self.assertAlmostEqual(lab.values["daq_AO0"], expected, places=9)

    def test_changes_and_log_lines_are_events(self):
        lab = FakeLab()
        events = []
        lab.logic.events.subscribe(events.append)
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        self.assertTrue(all(isinstance(event, MappingsChanged) for event in events))
        events.clear()
        lab.denied["rot_angle"] = (0.0, 1.0)
        lab.write_info(45.0, "compensated_source_rot_angle")
        self.assertEqual([event.level for event in events], ["warning"])
        self.assertIn("targets left unchanged", events[0].message)


class ActivationTests(unittest.TestCase):
    def test_activation_problems(self):
        lab = FakeLab()
        mapping = lab.logic.add_mapping()
        with self.assertRaises(ShiftCompensationError) as caught:
            lab.logic.activate(mapping.mapping_id)
        text = str(caught.exception)
        self.assertIn("no fit yet", text)
        self.assertIn("source set channel not chosen", text)

    def test_unavailable_and_same_channels_are_refused(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x, activate=False)
        lab.logic.update_mapping(mapping.mapping_id, target_set="rot_angle")
        problems = lab.logic.activation_problems(
            lab.logic.get(mapping.mapping_id), FakeLab.SETTERS, FakeLab.GETTERS
        )
        self.assertIn("source and target set channels are the same", problems)
        lab.logic.update_mapping(mapping.mapping_id, target_set="daq_AO9")
        problems = lab.logic.activation_problems(
            lab.logic.get(mapping.mapping_id), FakeLab.SETTERS, FakeLab.GETTERS
        )
        self.assertTrue(any("not available" in p for p in problems))
        lab.logic.update_mapping(
            mapping.mapping_id, target_set="compensated_target_daq_AO0"
        )
        problems = lab.logic.activation_problems(
            lab.logic.get(mapping.mapping_id), ["compensated_target_daq_AO0", "rot_angle"], FakeLab.GETTERS
        )
        self.assertTrue(any("compensated channel" in p for p in problems))

    def test_chaining_is_refused_both_ways(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        chained = lab.add_fitted_mapping(
            "daq_AO1", "daq_AI1", g_y, activate=False,
            source_set="daq_AO0", source_read="daq_AI0",
        )
        with self.assertRaisesRegex(ShiftCompensationError, "chaining"):
            lab.logic.activate(chained.mapping_id)
        reverse = lab.add_fitted_mapping(
            "rot_angle", "rot_angle", g_y, activate=False,
            source_set="daq_AO1", source_read="daq_AI1",
        )
        with self.assertRaisesRegex(ShiftCompensationError, "chaining"):
            lab.logic.activate(reverse.mapping_id)

    def test_shared_source_must_use_one_read_channel(self):
        lab = FakeLab()
        lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        other = lab.add_fitted_mapping(
            "daq_AO1", "daq_AI1", g_y, activate=False, source_read="spot_x"
        )
        with self.assertRaisesRegex(ShiftCompensationError, "read through"):
            lab.logic.activate(other.mapping_id)

    def test_an_active_mapping_keeps_its_channels(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        with self.assertRaisesRegex(ShiftCompensationError, "active"):
            lab.logic.update_mapping(mapping.mapping_id, source_set="daq_AO1")
        lab.logic.update_mapping(mapping.mapping_id, name="renamed")
        self.assertEqual(lab.logic.get(mapping.mapping_id).display_name, "renamed")
        self.assertTrue(lab.logic.get(mapping.mapping_id).active)

    def test_a_new_table_replaces_the_active_fit_in_one_step(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        before = mapping.correction(0.0, 40.0)
        lab.logic.set_points(
            mapping.mapping_id, [0, 1, 2], [0, 2, 4], model="polynomial", options={"order": 1}
        )
        new = lab.logic.get(mapping.mapping_id)
        self.assertTrue(new.active)
        self.assertEqual(new.mapping_id, mapping.mapping_id)
        self.assertAlmostEqual(new.correction(0.0, 1.0), 2.0)
        self.assertNotAlmostEqual(before, 80.0)
        # A table that cannot be fitted leaves the table and the fit in use.
        with self.assertRaises(MappingFitError):
            lab.logic.set_points(
                mapping.mapping_id, [0, 1], [5, 5], model="polynomial", options={"order": 5}
            )
        kept = lab.logic.get(mapping.mapping_id)
        self.assertEqual(kept.source_values, new.source_values)
        self.assertAlmostEqual(kept.correction(0.0, 1.0), 2.0)

    def test_lost_channels_deactivate_with_a_note(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        messages = lab.logic.set_available_channels(["rot_angle"], FakeLab.GETTERS)
        self.assertEqual(len(messages), 1)
        self.assertFalse(lab.logic.get(mapping.mapping_id).active)
        self.assertIn("not available", lab.logic.get(mapping.mapping_id).note)
        self.assertEqual(lab.logic.published_channels(), ((), ()))

    def test_published_and_physical_channels(self):
        lab = FakeLab()
        lab.add_xy_mappings()
        self.assertEqual(
            lab.logic.published_channels(),
            (("rot_angle",), ("daq_AO0", "daq_AO1")),
        )
        self.assertEqual(
            lab.logic.published_channels(["rot_angle", "daq_AO0"], FakeLab.GETTERS),
            (("rot_angle",), ("daq_AO0",)),
        )
        self.assertEqual(
            set(lab.logic.physical_channels("compensated_source_rot_angle")),
            {"rot_angle", "daq_AO0", "daq_AI0", "daq_AO1", "daq_AI1"},
        )
        self.assertEqual(
            set(lab.logic.physical_channels("compensated_target_daq_AO1")),
            {"rot_angle", "daq_AO1", "daq_AI1"},
        )
        self.assertEqual(lab.logic.physical_channels("rot_angle"), ())

    def test_load_mappings_reactivates_only_valid_ones(self):
        lab = FakeLab()
        good, other = lab.add_xy_mappings()
        lab.logic.deactivate(other.mapping_id)
        lab.logic.update_mapping(other.mapping_id, target_set="daq_AO9")
        saved = [m for m in lab.logic.capture_state()]
        saved[1].active = True
        notes = lab.logic.load_mappings(saved)
        self.assertEqual(len(notes), 1)
        loaded = {m.mapping_id: m for m in lab.logic.mappings()}
        self.assertTrue(loaded[good.mapping_id].active)
        self.assertFalse(loaded[other.mapping_id].active)
        self.assertIn("daq_AO9", loaded[other.mapping_id].note)

    def test_capture_and_restore_state(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x)
        state = lab.logic.capture_state()
        lab.logic.deactivate(mapping.mapping_id)
        lab.logic.remove_mapping(mapping.mapping_id)
        lab.logic.restore_state(state)
        self.assertTrue(lab.logic.get(mapping.mapping_id).active)


class RecordTests(unittest.TestCase):
    def test_begin_scan_record_and_summary(self):
        lab = FakeLab()
        lab.add_xy_mappings()
        lab.read_info("rot_angle")
        record = lab.logic.begin_scan(scan_name="qwp_map", serial="0071")
        self.assertEqual(record["scan"], {"name": "qwp_map", "serial": "0071"})
        self.assertEqual(record["channels"]["source"], ["compensated_source_rot_angle"])
        self.assertEqual(
            record["channels"]["target"],
            ["compensated_target_daq_AO0", "compensated_target_daq_AO1"],
        )
        self.assertEqual(len(record["active"]), 2)
        self.assertIn("recorded_at", record)
        self.assertIsNone(lab.channel_value_record.fresh_reading("rot_angle", "rot_angle"))
        lines = lab.logic.summary_lines()
        self.assertEqual(len(lines), 2)
        self.assertIn("rot_angle -> daq_AO0", lines[0])

    def test_mapping_round_trip(self):
        lab = FakeLab()
        mapping = lab.add_fitted_mapping("daq_AO0", "daq_AI0", g_x, x_ref=12.5, name="QWP→X")
        again = Mapping.from_dict(mapping.to_dict())
        self.assertEqual(again.to_dict(), mapping.to_dict())
        self.assertAlmostEqual(again.correction(0, 50), mapping.correction(0, 50))
        x, y = evaluate_points(again, 50)
        self.assertEqual(len(x), 50)
        np.testing.assert_allclose(y, g_x(x), atol=1e-9)

    def test_fit_without_points(self):
        logic = ShiftCompensationLogic()
        mapping = logic.add_mapping()
        with self.assertRaises(MappingFitError):
            logic.fit(mapping.mapping_id)


if __name__ == "__main__":
    unittest.main()
