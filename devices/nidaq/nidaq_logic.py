import numpy as np
from PyQt6 import QtCore, QtWidgets, uic

try:
    from .nidaq_hardware import NIDAQHardWare
except ImportError:
    from nidaq_hardware import NIDAQHardWare
import sys

class NIDAQLogic(QtCore.QThread):
    sig_new_write = QtCore.pyqtSignal(object)
    sig_new_read = QtCore.pyqtSignal(object)
    sig_name = QtCore.pyqtSignal(object)
    # A job started from the panel finished: its name and its value.
    sig_panel_job = QtCore.pyqtSignal(str, object)
    AO_CHANNELS = ("AO0", "AO1")
    AI_CHANNELS = ("AI0", "AI1", "AI2", "AI3", "AI4", "AI5", "AI6", "AI7")
    # AO readback: each output is wired back to one analog input.
    AO_READBACK_MAP = {"AO0": "AI6", "AO1": "AI7"}
    # Read-only getters recorded by setup capture at scan start and end.
    SNAPSHOT_GETTERS = ("AO0", "AO1")

    def __init__(self):
        QtCore.QThread.__init__(self)
        self.daq = NIDAQHardWare()
        self.dev_name = ""
        self.readback_AO = {}
        self.reset_flags()
        self.accumuate_time = 0.1
        self.is_initialized = False
        self.scan_admission_closed = False
        self.AI_sample_rate = 35000
        self.set_accumulate_count_num()

    def reset_flags(self):
        self.receieved_stop = False

    def prepare_scan(self, timeout_ms: int) -> bool:
        self.scan_admission_closed = True
        self.receieved_stop = True
        return not self.isRunning() or self.wait(timeout_ms)

    def resume_scan(self) -> bool:
        self.scan_admission_closed = False
        self.reset_flags()
        return True

    def force_stop(self) -> bool:
        self.receieved_stop = True
        self.job = ""
        self.requestInterruption()
        return True

    def initialize(self, dev_name):
        if self.is_initialized:
            self.close()
        self.dev_name = dev_name

        self.AO_channels = list(self.AO_CHANNELS)
        for ch in self.AO_channels:
            ch = "/" + self.dev_name + "/" + ch
            self.daq.setup_single_AO_task(ch)
        self.next_channel = "AO0"
        # The value last written and the one last read back of each output.
        # None or missing: not since this connect.
        self.target_AO = dict.fromkeys(self.AO_channels)
        self.readback_AO = {}
        self.hold_AO = {
            channel: 0.0 for channel in self.AO_channels
        }  # used for coupled channels like rotator

        self.AI_channels = list(self.AI_CHANNELS)
        for ch in self.AI_channels:
            ch = "/" + self.dev_name + "/" + ch
            self.daq.setup_single_AI_task(ch)
        self.read_channel = "AI0"

        self.setup_sample_counter()

        self.reset_flags()
        self.is_initialized = True
        self.sig_name.emit(dev_name)

    def close(self):
        if not self.is_initialized:
            print(f"device {self.dev_name} is already disconnected")
            return
        for ch in self.AO_channels:
            ch = "/" + self.dev_name + "/" + ch
            self.daq.close_single_AO_task(ch)

        for ch in self.AI_channels:
            ch = "/" + self.dev_name + "/" + ch
            self.daq.close_single_AI_task(ch)
        self.daq.close_sample_counter()

        self.is_initialized = False
        self.sig_name.emit("None")

    #############      start of AO    ###############
    def setup_AO(self, ch, val):
        self.daq.write_single_AO_task("/" + self.dev_name + "/" + ch, val)
        # The + and - buttons of the panel step from the last value written,
        # also when a scan wrote it.
        self.target_AO[ch] = val
        self.sig_new_write.emit([self.AO_channels.index(ch), val])

    def set_AO0(self, val):
        self.setup_AO("AO0", val)

    def set_AO1(self, val):
        self.setup_AO("AO1", val)

    def present_AO(self, channel):
        """The value last written since the connect, else the last reading,
        else None."""
        written = self.target_AO[channel]
        return self.readback_AO.get(channel) if written is None else written

    def assign_AO_target(self, channel, val):
        self.target_AO[channel] = val

    def setup_channel(self, channel):
        self.next_channel = channel

    #############        end of AO      ###############

    ############# start of sample edge counter ###############
    def setup_sample_counter(self):
        name = self.dev_name
        self.daq.setup_sample_counter(chan=f"/{name}/Ctr0")

    def close_sample_counter(self):
        self.daq.close_sample_counter()

    def get_sample_count(self):
        cnt = self.daq.get_sample_count(wait_time=self.accumuate_time)
        self.sig_new_read.emit(["count", cnt])
        return cnt

    ############# end of sample edge counter ###############

    #############       start of AI     ###############
    
    def set_accumulate_count_num(self):
        count_num = round(self.AI_sample_rate * self.accumuate_time)
        if 1 < count_num < 2047:
            self.accumulate_count_num = count_num
        elif count_num < 1:
            self.accumulate_count_num = 1
        elif count_num > 2047:
            self.accumulate_count_num = 2047

    def read_AI(self, ch):
        read = self.daq.read_mult_AI_task("/" + self.dev_name + "/" + ch, self.accumulate_count_num)
        self.sig_new_read.emit([ch,read])
        return read

    def get_AI0(self):
        return self.read_AI("AI0")

    def get_AI1(self):
        return self.read_AI("AI1")

    def get_AI2(self):
        return self.read_AI("AI2")

    def get_AI3(self):
        return self.read_AI("AI3")

    def get_AI4(self):
        return self.read_AI("AI4")

    def get_AI5(self):
        return self.read_AI("AI5")

    def get_AI6(self):
        return self.read_AI("AI6")

    def get_AI7(self):
        return self.read_AI("AI7")

    def read_AO(self, ch):
        """Read output ``ch`` back through its wired AI (see AO_READBACK_MAP)."""
        ai = self.AO_READBACK_MAP[ch]
        read = self.daq.read_mult_AI_task("/" + self.dev_name + "/" + ai, self.accumulate_count_num)
        self.readback_AO[ch] = float(read)
        self.sig_new_read.emit([ch, read])
        return read

    def get_AO0(self):
        return self.read_AO("AO0")

    def get_AO1(self):
        return self.read_AO("AO1")

    def assign_next_AI_channel(self, channel):
        self.next_AI_channel = channel

    #####################################################
    def run(self):
        # During a scan the panel only writes outputs; its readings pause.
        if self.scan_admission_closed and self.job != "write_AO":
            self.job = ""
            return
        if self.job == "read_AI":
            self.read_AI(self.next_AI_channel)

        elif self.job == "read_single_sample_count":
            self.get_sample_count()

        elif self.job == "write_AO":
            channel, value = self.next_channel, self.target_AO[self.next_channel]
            self.setup_AO(channel, value)
            self.sig_panel_job.emit(f"set_{channel}", f"{value:.6g} V")
            self.read_AO(channel)

        elif self.job == "read_AO":
            self.read_AO(self.next_channel)

        elif self.job == "read_all_AO":
            for ch in self.AO_channels:
                self.read_AO(ch)

        self.reset_flags()
        self.job = ""


if __name__ == "__main__":

    l = NIDAQLogic()
    l.initialize("Dev1")
