"""Simulated ANC300 behind a pyserial-like object. Never opens a real port.

Slots: ANM200 scanner modules in 1 and 2, ANM150 stepper modules in 3, 4 and 5.
"""
import time

VERSION = ("attocube ANC300 controller version 1.1.0-1304", "2013-10-17 07:16")


class FakeAnc300:
    def __init__(self, stepper_axes=(3, 4, 5), scanner_axes=(1, 2)):
        self.axes = {axis: {"kind": "ANM200", "mode": "gnd", "dcin": "off"} for axis in scanner_axes}
        self.axes |= {axis: {"kind": "ANM150", "mode": "gnd", "voltage": 30.0, "frequency": 1000,
                             "up": 0, "down": 0, "busy_until": 0.0} for axis in stepper_axes}
        self.version = VERSION
        self.commands, self.open_arguments, self.closed = [], None, False
        self.echo = True
        self.mute = set()  # Command names that run but never answer.
        self.reject = set()  # Whole commands or command names answered with ERROR.
        self.on_command = None
        self.speedup = 1.0
        self._output = []  # (time available, bytes)

    # ---- pyserial interface -----------------------------------------
    def open(self, **arguments):
        self.open_arguments = arguments
        return self

    def close(self): self.closed = True

    def reset_input_buffer(self):
        now = time.monotonic()
        self._output = [item for item in self._output if item[0] > now]

    def readline(self):
        if self._output and self._output[0][0] <= time.monotonic():
            return self._output.pop(0)[1]
        time.sleep(0.001)
        return b""

    def write(self, payload):
        assert payload.endswith(b"\r\n"), payload
        command = payload.decode("ascii").strip()
        self.commands.append(command)
        name = command.split()[0]
        if self.on_command:
            self.on_command(command)
        ready, lines = time.monotonic(), []
        if command in self.reject or name in self.reject:
            status = "ERROR"
        else:
            try:
                lines, ready = self._execute(command.split(), ready)
                status = "OK"
            except (KeyError, ValueError):
                lines, status = ["Wrong axis type"], "ERROR"
        if self.echo:
            lines = [f"> {command}", *lines]
        if command == "echo off":
            self.echo = False
        if name not in self.mute:
            self._output += [(ready, f"{line}\r\n".encode()) for line in (*lines, status)]

    # ---- controller -------------------------------------------------
    def _execute(self, words, now):
        name = words[0]
        if name == "ver":
            return list(self.version), now
        if name == "echo":
            return [], now
        axis = self.axes[int(words[1])]
        if name == "getm":
            return [f"mode = {axis['mode']}"], now
        if name == "setm":
            if words[2] not in {"ANM150": ("gnd", "stp"), "ANM200": ("gnd", "inp")}[axis["kind"]]:
                raise ValueError(words)
            axis["mode"] = words[2]
            return [], now
        if name == "getdci":
            return [f"dcin = {axis['dcin']}"], now
        if name == "setdci":
            if axis["mode"] != "inp":
                raise ValueError(words)
            axis["dcin"] = words[2]
            return [], now
        if name == "getv":
            return [f"voltage = {axis['voltage']:.6f} V"], now
        if name == "setv":
            axis["voltage"] = float(words[2])
            return [], now
        if name == "getf":
            return [f"frequency = {axis['frequency']} Hz", ""], now
        if name == "setf":
            axis["frequency"] = int(words[2])
            return [], now
        if name in ("stepu", "stepd"):
            if axis["mode"] != "stp":
                raise ValueError(words)
            count = int(words[2])
            axis["up" if name == "stepu" else "down"] += count
            axis["busy_until"] = max(now, axis["busy_until"]) + count / axis["frequency"] / self.speedup
            return [], now
        if name == "stepw":
            return [], max(now, axis["busy_until"])
        raise AssertionError(words)

    # ---- test helpers -----------------------------------------------
    def net_steps(self, axis):
        return self.axes[axis]["up"] - self.axes[axis]["down"]

    def sent(self, *names):
        return [command for command in self.commands if command.split()[0] in names]
