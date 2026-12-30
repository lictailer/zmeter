"""Only fake serial ports, temporary files and offscreen widgets; never a COM port."""
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6 import QtCore, QtWidgets
from devices.breakout_4x8.breakout_configs import (
    FILE_FORMAT, ConfigBook, mask_to_matrix, matrix_to_mask, relay_bit,
)
from devices.breakout_4x8.breakout_hardware import (
    LOCKED_MESSAGE, BreakoutError, BreakoutHardware, BreakoutStopped, canonical_destination, mask_state,
    row_destination,
)
from devices.breakout_4x8.breakout_logic import BreakoutLogic
from devices.breakout_4x8.breakout_main import Breakout4x8, change_summary

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeBox:
    """Emulates protocol-3 firmware replies (protocol 2 when ``identity`` is
    ``EBB4X8 2``: no R or W); relay rows start unknown, as after a reset."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.commands, self.response, self.closed = [], b"", False
        self.identity, self.adc = "EBB4X8 3", 509
        self.rows, self.known = [0, 0, 0, 0], [False] * 4
        self.fail_next = None   # "E4", "E5", "timeout" or a raw reply
        self.on_command = None

    def reset_input_buffer(self): self.response = b""
    def flush(self): pass
    def close(self): self.closed = True

    def readline(self):
        data, self.response = self.response, b""
        return data

    def summary(self):
        text = "S"
        for row, known in zip(self.rows, self.known):
            if not known:
                text += "?"
            elif row == 0:
                text += "0"
            elif row & (row - 1):
                text += "*"
            else:
                text += str(row.bit_length())
        return text

    def mask_reply(self):
        return "B" + "".join("??" if not self.known[r] else f"{self.rows[r]:02X}" for r in (3, 2, 1, 0))

    def write(self, payload):
        command = payload.decode()
        assert command.endswith("\n") and "\n" not in command[:-1], command
        command = command[:-1]
        self.commands.append(command)
        if self.on_command:
            self.on_command(command)
        if self.fail_next is not None:
            failure, self.fail_next = self.fail_next, None
            if failure == "timeout":
                return
            if failure in ("E4", "E5"):
                self.known = [False] * 4
            self.response = (failure + "\n").encode()
            return
        if command == "I":
            reply = self.identity
        elif command == "P":
            reply = f"P{self.adc}"
        elif command == "G":
            reply = self.summary()
        elif command[0] in "RW" and self.identity == "EBB4X8 2":
            reply = "E1"
        elif command == "R":
            reply = self.mask_reply()
        elif command == "F":
            self.rows, self.known = [0] * 4, [True] * 4
            reply = "S0000"
        elif command[0] == "M":
            row, contact = int(command[1]) - 1, int(command[2])
            self.rows[row] = 0 if contact == 0 else 1 << (contact - 1)
            self.known[row] = True
            reply = self.summary()
        elif command[0] == "A":
            for row in range(4):
                contact = int(command[row + 1])
                self.rows[row] = 0 if contact == 0 else 1 << (contact - 1)
            self.known = [True] * 4
            reply = self.summary()
        elif command[0] == "W":
            mask = int(command[1:], 16)
            self.rows = [(mask >> (8 * row)) & 0xFF for row in range(4)]
            self.known = [True] * 4
            reply = self.mask_reply()
        else:
            raise AssertionError(command)
        self.response = (reply + "\n").encode()


def hardware(identity="EBB4X8 3"):
    box = FakeBox()
    box.identity = identity

    def factory(**kwargs):
        box.kwargs = kwargs
        return box

    controller = BreakoutHardware(serial_factory=factory, startup_delay_s=0, reply_timeout_s=0.2)
    return controller, box


def book_with_configs():
    book = ConfigBook()
    book.add("start", 0x10022001)            # [S D A B] = [1 6 2 5]
    book.add("two on M1", 0x10022081)        # M1 on D1 and D8
    return book


def wait_for(predicate, timeout_ms=3000):
    timer = QtCore.QElapsedTimer()
    timer.start()
    while not predicate():
        if timer.elapsed() > timeout_ms:
            raise AssertionError("Timed out waiting for the worker")
        APP.processEvents()
        QtCore.QThread.msleep(5)


class ValueRuleTests(unittest.TestCase):
    def test_sm_destination_rule(self):
        cases = {0: 0, 1: 1, 8: 8, 9: 1, 16: 8, -1: 7, -8: 8, 13: 5, 2.9999999999: 3, 6.0: 6}
        for value, expected in cases.items():
            self.assertEqual(canonical_destination(value), expected, value)
        for invalid in (2.5, math.nan, math.inf, True, False):
            with self.assertRaises(ValueError):
                canonical_destination(invalid)

    def test_row_destination_and_masks(self):
        self.assertEqual(row_destination(0), 0)
        self.assertEqual(row_destination(1 << 6), 7)
        self.assertTrue(math.isnan(row_destination(None)))
        self.assertTrue(math.isnan(row_destination(0x81)))
        self.assertEqual(mask_state(0x10022001), (0x01, 0x20, 0x02, 0x10))
        self.assertEqual(relay_bit(4, 8), 1 << 31)
        self.assertEqual(matrix_to_mask(mask_to_matrix(0xA5C3_0F81)), 0xA5C30F81)


class HardwareTests(unittest.TestCase):
    def test_connect_reads_identity_and_state_only(self):
        controller, box = hardware()
        self.assertEqual(box.commands, [])
        controller.connect("FAKE", threading.Event())
        self.assertEqual(box.commands, ["I", "R"])
        self.assertEqual(box.kwargs["baudrate"], 500000)
        self.assertEqual(controller.state, (None,) * 4)
        controller.disconnect()
        self.assertTrue(box.closed)
        self.assertEqual(box.commands, ["I", "R"])

    def test_wrong_protocol_closes_port_after_identity(self):
        for identity in ("EBB4X8 1", "EBB4X8 4", "junk"):
            controller, box = hardware()
            box.identity = identity
            with self.assertRaisesRegex(BreakoutError, "upload a newer sketch"):
                controller.connect("FAKE", threading.Event())
            self.assertEqual(box.commands, ["I"])
            self.assertTrue(box.closed)
            self.assertFalse(controller.connected)

    def test_protocol_2_reads_with_g_and_switches_with_a(self):
        controller, box = hardware("EBB4X8 2")
        controller.connect("FAKE")
        self.assertEqual(box.commands, ["I", "G"])
        self.assertEqual(controller.protocol, 2)
        self.assertTrue(controller.one_contact_per_row)
        self.assertEqual(controller.state, (None,) * 4)
        self.assertEqual(controller.write_mask(0x10022001), 0x10022001)
        self.assertEqual(box.commands[-1], "A1625")
        self.assertEqual(controller.state, (1, 1 << 5, 1 << 1, 1 << 4))
        controller.write_mask(relay_bit(3, 8))     # Other rows float.
        self.assertEqual(box.commands[-1], "A0080")
        self.assertEqual(controller.read_state(), (0, 0, 1 << 7, 0))
        self.assertEqual(box.commands[-1], "G")
        before = len(box.commands)
        with self.assertRaisesRegex(ValueError, "M1 would have several contacts.*protocol 2"):
            controller.write_mask(0x10022081)
        self.assertEqual(len(box.commands), before)
        self.assertEqual(controller.set_row(1, 9), 1)
        self.assertEqual(box.commands[-1], "M11")
        controller.disconnect()
        self.assertIsNone(controller.protocol)
        self.assertFalse(controller.one_contact_per_row)

    def test_protocol_2_rejects_multi_contact_summary(self):
        controller, box = hardware("EBB4X8 2")
        box.rows, box.known = [0x81, 0, 0, 0], [True] * 4
        with self.assertRaises(BreakoutError):
            controller.connect("FAKE")
        self.assertFalse(controller.connected)

    def test_rows_masks_and_grouped_set(self):
        controller, box = hardware()
        controller.connect("FAKE")
        self.assertEqual(controller.set_row(1, -1), 7)
        self.assertEqual(box.commands[-1], "M17")
        self.assertEqual(controller.state, (1 << 6, None, None, None))
        self.assertEqual(controller.set_destinations([1, 6, 2, 13]), (1, 6, 2, 5))
        self.assertEqual(box.commands[-1], "A1625")
        self.assertEqual(controller.write_mask(0x10022081), 0x10022081)
        self.assertEqual(box.commands[-1], "W10022081")
        self.assertEqual(controller.read_state(), (0x81, 0x20, 0x02, 0x10))
        self.assertEqual(controller.set_row(1, 0), 0)
        self.assertEqual(controller.state[0], 0)
        self.assertEqual(controller.float_all(), (0, 0, 0, 0))
        before = len(box.commands)
        for invalid in (2.5, math.nan, True):
            with self.assertRaises(ValueError):
                controller.set_row(2, invalid)
        with self.assertRaises(ValueError):
            controller.write_mask(1 << 32)
        self.assertEqual(len(box.commands), before)

    def test_firmware_errors_and_uncertain_state(self):
        controller, box = hardware()
        controller.connect("FAKE")
        controller.write_mask(0x01)
        box.fail_next = "E4"
        with self.assertRaisesRegex(BreakoutError, "E4"):
            controller.write_mask(0x02)
        self.assertEqual(controller.state, (None,) * 4)
        controller.read_state()  # E4 leaves the transport usable.
        box.fail_next = "E5"
        with self.assertRaisesRegex(BreakoutError, "E5"):
            controller.write_mask(0x02)
        with self.assertRaisesRegex(BreakoutError, "Locked after a failed command"):
            controller.read_state()
        controller.disconnect()
        controller.connect("FAKE")
        box.fail_next = "timeout"
        with self.assertRaises(TimeoutError):
            controller.set_row(1, 1)
        with self.assertRaisesRegex(BreakoutError, "Locked after a failed command"):
            controller.read_state()
        controller.disconnect()
        controller.connect("FAKE")
        box.fail_next = "B00000000"  # Different from the requested mask.
        with self.assertRaises(BreakoutError):
            controller.write_mask(0x01)
        with self.assertRaisesRegex(BreakoutError, "Locked after a failed command"):
            controller.read_state()

    def test_lock_text_is_plain_and_reconnect_clears_it(self):
        controller, box = hardware()
        controller.connect("FAKE")
        controller.write_mask(0x01)
        self.assertFalse(controller.locked)
        box.fail_next = "timeout"
        with self.assertRaises(TimeoutError):
            controller.set_row(1, 2)
        self.assertTrue(controller.locked)
        before = list(box.commands)
        for refused in (controller.read_state, controller.read_power, controller.float_all,
                        lambda: controller.set_row(1, 1), lambda: controller.write_mask(0x02)):
            with self.assertRaises(BreakoutError) as caught:
                refused()
            self.assertEqual(str(caught.exception), LOCKED_MESSAGE)
        self.assertEqual(box.commands, before)
        self.assertIn("Reconnect from the breakout box panel", LOCKED_MESSAGE)
        controller.disconnect()
        self.assertFalse(controller.locked)
        self.assertEqual(box.commands, before)  # Disconnect sends nothing.
        controller.connect("FAKE")
        self.assertFalse(controller.locked)
        self.assertEqual(box.commands[len(before):], ["I", "R"])  # The usual connect: no relay command.
        self.assertEqual(controller.set_row(1, 3), 3)
        self.assertEqual(controller.read_state()[0], 0b100)

    def test_stop_refuses_next_command(self):
        controller, box = hardware()
        stop = threading.Event()
        controller.connect("FAKE", stop)
        stop.set()
        before = len(box.commands)
        with self.assertRaises(BreakoutStopped):
            controller.write_mask(0x01, stop)
        with self.assertRaises(BreakoutStopped):
            controller.set_row(1, 1, stop)
        self.assertEqual(len(box.commands), before)


class ConfigFileTests(unittest.TestCase):
    def test_numbers_are_kept_and_never_reused(self):
        book = book_with_configs()
        self.assertEqual(book.numbers(), [1, 2])
        book.rename(1, "renamed")
        book.set_mask(1, 0xFF)
        self.assertEqual(book.get(1).name, "renamed")
        book.delete(2)
        self.assertEqual(book.add("new").number, 3)
        self.assertEqual(book.duplicate(1).number, 4)
        self.assertEqual(book.number_for_mask(0xFF), 1)
        self.assertEqual(book.number_for_mask(0x1234), 0)

    def test_round_trip_backup_and_reload_keeps_next_number(self):
        book = book_with_configs()
        book.set_nickname("M1", "S")
        book.set_nickname("D3", "gate")
        book.delete(2)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "configs.json"
            book.save(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["format"], FILE_FORMAT)
            self.assertEqual(data["configs"][0]["matrix"][1], [0, 0, 0, 0, 0, 1, 0, 0])
            loaded = ConfigBook.load(path)
            self.assertEqual(loaded, book)
            self.assertEqual(loaded.add("next").number, 3)
            loaded.save(path)
            self.assertTrue((Path(directory) / "configs.json.bak").is_file())
            self.assertFalse((Path(directory) / "configs.json.tmp").exists())

    def test_rejects_bad_files(self):
        good = book_with_configs().to_dict()
        broken = []
        for change in (
            lambda d: d.update(format="other"),
            lambda d: d.update(version=2),
            lambda d: d.update(extra=1),
            lambda d: d["configs"].append(dict(d["configs"][0])),
            lambda d: d["configs"][0].update(matrix=[[0] * 8] * 3),
            lambda d: d["configs"][0].update(matrix=[[2] + [0] * 7] + [[0] * 8] * 3),
            lambda d: d["configs"][0].update(number=0),
            lambda d: d["configs"][0].update(name=" "),
            lambda d: d.update(next_number=2),
            lambda d: d["nicknames"].update(X9="no"),
        ):
            data = json.loads(json.dumps(good))
            change(data)
            broken.append(data)
        for data in broken:
            with self.assertRaises(ValueError, msg=data):
                ConfigBook.from_dict(data)


class LogicTests(unittest.TestCase):
    def logic(self):
        controller, box = hardware()
        logic = BreakoutLogic(controller)
        logic.connect("FAKE")
        logic.publish_book(book_with_configs(), "configs.json")
        return logic, box

    def test_scan_channels(self):
        logic, box = self.logic()
        channels = sorted(n for n in dir(logic) if n.startswith(("set_", "get_")))
        self.assertEqual(channels, ["get_M1", "get_M2", "get_M3", "get_M4", "get_config", "get_mask",
                                    "set_M1", "set_M2", "set_M3", "set_M4", "set_config"])
        self.assertTrue(math.isnan(logic.get_M1()))
        self.assertTrue(math.isnan(logic.get_config()))
        self.assertTrue(math.isnan(logic.get_mask()))
        self.assertEqual(logic.set_M1(9), 1)
        self.assertEqual(logic.get_M1(), 1)
        self.assertEqual(logic.set_config(2.0), 2)
        self.assertEqual(box.commands[-1], "W10022081")
        self.assertTrue(math.isnan(logic.get_M1()))   # Two contacts on M1.
        self.assertEqual(logic.get_M2(), 6)
        self.assertEqual(logic.get_config(), 2)
        self.assertEqual(logic.get_mask(), 0x10022081)
        logic.set_M1(3)
        self.assertEqual(logic.get_config(), 0)
        before = len(box.commands)
        for invalid in (99, 1.5, math.nan, True, 0):
            with self.assertRaises(ValueError):
                logic.set_config(invalid)
        self.assertEqual(len(box.commands), before)
        self.assertTrue(logic.terminate_dev())

    def test_protocol_2_config_channel(self):
        controller, box = hardware("EBB4X8 2")
        logic = BreakoutLogic(controller)
        logic.connect("FAKE")
        logic.publish_book(book_with_configs(), "configs.json")
        self.assertTrue(math.isnan(logic.get_mask()))
        self.assertEqual(logic.set_config(1), 1)
        self.assertEqual(box.commands[-1], "A1625")
        self.assertEqual(logic.get_config(), 1)
        self.assertEqual(logic.get_mask(), 0x10022001)
        self.assertEqual(logic.get_M2(), 6)
        before = len(box.commands)
        with self.assertRaisesRegex(ValueError, "protocol 2"):
            logic.set_config(2)                    # Two contacts on M1.
        self.assertEqual(len(box.commands), before)
        self.assertEqual(logic.get_config(), 1)
        self.assertTrue(logic.terminate_dev())

    def test_config_channel_uses_published_table_only(self):
        logic, box = self.logic()
        book = logic.book
        book.set_mask(1, 0xFF)          # An unsaved edit on a copy.
        logic.set_config(1)
        self.assertEqual(box.commands[-1], "W10022001")
        self.assertTrue(logic.terminate_dev())

    def test_scan_boundary(self):
        logic, box = self.logic()
        logic.stop_scan()
        self.assertTrue(logic.scan_active)
        with self.assertRaises(BreakoutError):
            logic.publish_book(ConfigBook(), "")
        self.assertEqual(logic.set_config(1), 1)    # The scan itself still switches.
        logic.force_stop()
        before = len(box.commands)
        with self.assertRaises(BreakoutStopped):
            logic.set_M1(1)
        self.assertEqual(len(box.commands), before)
        logic.start_scan()
        self.assertFalse(logic.scan_active)
        self.assertEqual(logic.set_M1(1), 1)
        self.assertNotIn("F", box.commands)
        self.assertTrue(logic.terminate_dev())

    def test_lifecycle_never_switches_relays(self):
        logic, box = self.logic()
        logic.stop_scan()
        logic.force_stop()
        logic.start_scan()
        logic.disconnect()
        logic.connect("FAKE")
        self.assertTrue(logic.terminate_dev())
        self.assertTrue(logic.terminate_dev())
        self.assertEqual(set(box.commands), {"I", "R", "P"})


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.settings = QtCore.QSettings(str(Path(self.directory.name) / "settings.ini"),
                                         QtCore.QSettings.Format.IniFormat)
        self.controller, self.box = hardware()

    def tearDown(self):
        self.directory.cleanup()

    def panel(self):
        panel = Breakout4x8(self.controller, settings=self.settings)
        panel.confirm = lambda *_: True
        names = iter(["first", "second", "third", "fourth"])
        panel.ask_name = lambda *_args, **_kw: next(names)
        return panel

    def connect(self, panel):
        self.assertTrue(panel.request_connect("FAKE"))
        wait_for(lambda: panel.logic.connected and not panel.logic.isRunning())
        APP.processEvents()

    def test_stage_apply_and_revert(self):
        panel = self.panel()
        self.connect(panel)
        self.assertEqual(panel.live_matrix.kinds[1, 1], "unknown")
        panel.live_matrix.cells[1, 1].click()
        panel.live_matrix.cells[1, 8].click()
        panel.live_matrix.cells[3, 8].click()
        self.assertEqual(panel.staged, relay_bit(1, 1) | relay_bit(1, 8) | relay_bit(3, 8))
        self.assertEqual(panel.live_matrix.kinds[1, 8], "to_close")
        self.assertIn("Unknown rows M1, M2, M3, M4", panel.summary_label.text())
        commands = len(self.box.commands)
        panel.revert_button.click()
        self.assertIsNone(panel.staged)
        self.assertEqual(len(self.box.commands), commands)
        panel.live_matrix.cells[1, 1].click()
        panel.live_matrix.cells[2, 3].click()
        panel.apply_button.click()
        wait_for(lambda: not panel.logic.isRunning())
        APP.processEvents()
        self.assertEqual(self.box.commands[-1], "W00000401")
        self.assertIsNone(panel.staged)
        self.assertEqual(panel.live_matrix.kinds[2, 3], "closed")
        panel.live_matrix.cells[2, 3].click()
        self.assertEqual(panel.live_matrix.kinds[2, 3], "to_open")
        self.assertIn("Then open: M2-D3", panel.summary_label.text())
        self.assertTrue(panel.terminate_dev())

    def test_panel_shows_lock_and_reconnect_from_panel_clears_it(self):
        panel = self.panel()
        self.assertTrue(panel.lock_label.isHidden())
        self.connect(panel)
        self.assertTrue(panel.lock_label.isHidden())
        # A scan write fails without any panel click: the panel still shows the lock.
        self.box.fail_next = "timeout"
        with self.assertRaises(TimeoutError):
            panel.logic.set_M1(1)
        APP.processEvents()
        self.assertFalse(panel.lock_label.isHidden())
        self.assertEqual(panel.lock_label.text(), LOCKED_MESSAGE)
        # A refused panel command says the same in the status line and sends nothing.
        before = list(self.box.commands)
        panel.read_state_button.click()
        wait_for(lambda: not panel.logic.isRunning())
        APP.processEvents()
        self.assertEqual(panel.status_label.text(), "Breakout box error: " + LOCKED_MESSAGE)
        self.assertEqual(self.box.commands, before)
        self.assertFalse(panel.lock_label.isHidden())
        # Disconnect, then Connect on the panel: usable again in the same program run.
        self.assertTrue(panel.disconnect_button.isEnabled())
        panel.disconnect_button.click()
        wait_for(lambda: not panel.logic.connected and not panel.logic.isRunning())
        APP.processEvents()
        self.assertTrue(panel.lock_label.isHidden())
        self.assertEqual(self.box.commands, before)
        panel.connect_button.click()
        wait_for(lambda: panel.logic.connected and not panel.logic.isRunning())
        APP.processEvents()
        self.assertTrue(panel.lock_label.isHidden())
        self.assertEqual(self.box.commands[len(before):], ["I", "R", "P"])
        panel.live_matrix.cells[1, 1].click()
        panel.apply_button.click()
        wait_for(lambda: not panel.logic.isRunning())
        APP.processEvents()
        self.assertEqual(self.box.commands[-1], "W00000001")
        self.assertEqual(panel.live_matrix.kinds[1, 1], "closed")
        self.assertEqual(panel.logic.get_M1(), 1)
        self.assertTrue(panel.terminate_dev())

    def test_protocol_2_panel_keeps_one_contact_per_row(self):
        self.controller, self.box = hardware("EBB4X8 2")
        panel = self.panel()
        self.connect(panel)
        panel.live_matrix.cells[1, 1].click()
        panel.live_matrix.cells[1, 8].click()     # Replaces D1 on M1.
        panel.live_matrix.cells[3, 2].click()
        self.assertEqual(panel.staged, relay_bit(1, 8) | relay_bit(3, 2))
        panel.apply_button.click()
        wait_for(lambda: not panel.logic.isRunning())
        APP.processEvents()
        self.assertEqual(self.box.commands[-1], "A8020")
        self.assertEqual(panel.live_matrix.kinds[1, 8], "closed")
        panel.live_matrix.cells[1, 8].click()     # Clicking the closed contact opens it.
        self.assertEqual(panel.staged, relay_bit(3, 2))
        panel.new_config()
        panel.editor_matrix.cells[2, 1].click()
        panel.editor_matrix.cells[2, 4].click()
        self.assertEqual(panel.working.get(panel.selected_number()).mask, relay_bit(2, 4))
        self.assertTrue(panel.terminate_dev())

    def test_configs_save_reload_and_switch(self):
        path = str(Path(self.directory.name) / "configs.json")
        panel = self.panel()
        self.connect(panel)
        panel.new_config()
        panel.editor_matrix.cells[1, 1].click()
        panel.editor_matrix.cells[1, 2].click()
        panel.nickname_edits["D2"].setText("gate")
        panel.nickname_edits["D2"].editingFinished.emit()
        self.assertTrue(panel.dirty)
        self.assertFalse(panel.switch_to_selected())  # Unsaved: switching would not match the saved table.
        panel.ask_save_path = lambda: path
        self.assertTrue(panel.save_file())
        self.assertFalse(panel.dirty)
        self.assertEqual(panel.logic.book.get(1).mask, 0x03)
        self.assertEqual(panel.live_matrix.column_labels[1].text(), "D2 gate")
        self.assertTrue(panel.switch_to_selected())
        wait_for(lambda: not panel.logic.isRunning())
        self.assertEqual(self.box.commands[-1], "W00000003")
        self.assertTrue(panel.terminate_dev())

        reopened = Breakout4x8(BreakoutHardware(serial_factory=lambda **kw: FakeBox(), startup_delay_s=0),
                               settings=self.settings)
        self.assertEqual(reopened.working_path, path)
        self.assertEqual([c.name for c in reopened.logic.book.configs], ["first"])
        self.assertEqual(reopened.nickname_edits["D2"].text(), "gate")
        self.assertTrue(reopened.terminate_dev())

    def test_bad_file_keeps_loaded_table(self):
        panel = self.panel()
        panel.logic.publish_book(book_with_configs(), "")
        panel.working = panel.logic.book
        bad = Path(self.directory.name) / "bad.json"
        bad.write_text('{"format": "other"}', encoding="utf-8")
        self.assertFalse(panel.load_file(str(bad)))
        self.assertEqual(panel.logic.book.numbers(), [1, 2])
        self.assertTrue(panel.terminate_dev())

    def test_relays_can_be_changed_during_a_scan(self):
        panel = self.panel()
        self.connect(panel)
        changes = []
        panel.panel_changed.connect(changes.append)
        panel.live_matrix.cells[1, 1].click()
        panel.stop_scan()
        APP.processEvents()
        self.assertFalse(panel.disconnect_button.isEnabled())
        # The saved table gives the scan's config channel its meaning.
        self.assertFalse(panel.save_button.isEnabled())
        self.assertFalse(panel.save_file(str(Path(self.directory.name) / "x.json")))
        panel._set_busy(True)  # a relay call of the scan does not grey the panel
        self.assertTrue(panel.apply_button.isEnabled())
        self.assertTrue(panel.apply_staged())
        wait_for(lambda: not panel.logic.isRunning())
        self.assertTrue(panel.float_all())  # after its question, see confirm()
        wait_for(lambda: not panel.logic.isRunning())
        self.assertEqual(self.box.commands[-1], "F")
        APP.processEvents()
        self.assertEqual(changes[-1], "float all")
        self.assertTrue(changes[0].startswith("relays changed to mask 0x"), changes)
        # A stop of the scan stays in force for a panel click.
        panel.force_stop()
        before = len(self.box.commands)
        panel.logic.submit(panel.logic.write_row, 1, 1)
        wait_for(lambda: not panel.logic.isRunning())
        self.assertEqual(len(self.box.commands), before)
        panel.start_scan()
        APP.processEvents()
        self.assertTrue(panel.disconnect_button.isEnabled())
        self.assertTrue(panel.terminate_dev())

    def test_change_summary_orders_close_before_open(self):
        summary = change_summary((0x01, 0, 0, 0), 0x02)
        self.assertEqual(summary.splitlines(), ["Close first: M1-D2", "Then open: M1-D1"])


if __name__ == "__main__":
    unittest.main()
