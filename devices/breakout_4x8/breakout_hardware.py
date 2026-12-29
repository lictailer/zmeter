"""Serialized serial transport for the 4x8 breakout box, firmware protocol 2 or 3.

Protocol 2 (sm's sketch, ``EBB4X8 2``) holds at most one contact per
measurement pin; state is read with ``G`` and whole-box changes use ``A``.
Protocol 3 (``EBB4X8 3``) holds any of the 32 relays; state is read with ``R``
and whole-box changes use ``W``. Both close new contacts before opening old ones.

Construction never opens a port. One request, one LF-terminated reply. The
transport never sends a relay command on its own: connecting only asks for the
identity and the state, and disconnecting only closes the port. The firmware
reports commanded state, not measured contact continuity.

State is a tuple of four row masks (M1..M4). Bit ``d - 1`` of a row mask is
device contact ``d``; ``None`` means the firmware does not know that row
(after a controller reset or a fault).
"""
from __future__ import annotations

import math
import threading
import time

from .breakout_configs import COLUMNS, FULL_MASK, ROWS, check_mask

PROTOCOLS = {"EBB4X8 2": 2, "EBB4X8 3": 3}
BAUD_RATE = 500000
FIRMWARE_ERRORS = {
    "E1": "malformed or unknown command",
    "E2": "command line too long",
    "E3": "invalid row, contact or mask digit",
    "E4": "relay supply outside the allowed range; all rows now unknown",
    "E5": "shift-register readback mismatch or power failure while switching; all rows now unknown",
}
UNKNOWN_STATE = (None,) * ROWS
# Shown on the panel and raised for every command while the box is locked.
LOCKED_MESSAGE = ("Locked after a failed command; the relay state may be wrong. "
                  "Reconnect from the breakout box panel (Disconnect, then Connect) to continue.")


class BreakoutError(RuntimeError):
    pass


class BreakoutStopped(BreakoutError):
    pass


def canonical_destination(value) -> int:
    """sm's rule: literal 0 floats; other integers wrap modulo 8 onto 1..8."""
    if isinstance(value, bool):
        raise ValueError("Destination must be a number, not True/False")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Destination must be finite")
    integer = round(value)
    if abs(value - integer) > 1e-9 or abs(integer) > 2**53:
        raise ValueError(f"Destination must be an integer, got {value!r}")
    if integer == 0:
        return 0
    return (integer - 1) % COLUMNS + 1


def row_destination(row_mask):
    """0 for open, 1..8 for one contact, NaN for unknown or several contacts."""
    if row_mask is None:
        return math.nan
    if row_mask == 0:
        return 0
    if row_mask & (row_mask - 1):
        return math.nan
    return row_mask.bit_length()


def state_mask(state):
    """The 32-bit mask, or None when any row is unknown."""
    if any(row is None for row in state):
        return None
    return sum(row << (COLUMNS * index) for index, row in enumerate(state))


def mask_state(mask):
    mask = check_mask(mask)
    return tuple((mask >> (COLUMNS * row)) & 0xFF for row in range(ROWS))


def _summary_char(row_mask):
    if row_mask is None:
        return "?"
    destination = row_destination(row_mask)
    return "*" if isinstance(destination, float) else str(destination)


def checkpoint(stop):
    if stop is not None and stop.is_set():
        raise BreakoutStopped("Stop requested; no relay command sent")


class BreakoutHardware:
    def __init__(self, *, serial_factory=None, startup_delay_s=2.0, reply_timeout_s=1.0):
        self.serial_factory = serial_factory
        self.startup_delay_s = startup_delay_s
        self.reply_timeout_s = reply_timeout_s
        self.serial = None
        self.address = ""
        self.identity = ""
        self.protocol = None
        self.state = UNKNOWN_STATE
        self._uncertain = False
        self._lock = threading.RLock()

    @property
    def connected(self):
        return self.serial is not None

    @property
    def locked(self):
        """True after a failed or unanswered command, until the next connect."""
        return self.connected and self._uncertain

    # Connection ---------------------------------------------------------
    def connect(self, address, stop=None):
        with self._lock:
            address = str(address).strip()
            if self.connected:
                if address != self.address:
                    raise BreakoutError("Disconnect before changing the COM port")
                return True
            if not address:
                raise ValueError("Enter the breakout box COM port")
            factory = self.serial_factory
            if factory is None:
                import serial
                factory = serial.Serial
            try:
                self.serial = factory(port=address, baudrate=BAUD_RATE, timeout=0.05, write_timeout=1)
                self.address = address
                # Opening the port may reset the Nano; protocols 2 and 3 keep every contact.
                if stop is not None and stop.wait(self.startup_delay_s):
                    checkpoint(stop)
                elif stop is None:
                    time.sleep(self.startup_delay_s)
                self.serial.reset_input_buffer()
                self._uncertain = False
                identity = self._exchange("I")
                if identity not in PROTOCOLS:
                    raise BreakoutError(
                        f"Board replied {identity!r}, expected 'EBB4X8 2' or 'EBB4X8 3'. A protocol-1 board "
                        "floats every row when its port opens; upload a newer sketch first (sample disconnected).")
                self.identity = identity
                self.protocol = PROTOCOLS[identity]
                self.read_state()
            except Exception:
                self.disconnect()
                raise
            return True

    def disconnect(self):
        with self._lock:
            port, self.serial = self.serial, None
            self.state = UNKNOWN_STATE
            self.identity = ""
            self.protocol = None
            if port is not None:
                port.close()  # No relay command on disconnect.

    # Transport ----------------------------------------------------------
    def _exchange(self, command):
        """Send one command and return its reply line. Raises on firmware errors."""
        if not self.connected:
            raise BreakoutError("Connect the breakout box first")
        if self._uncertain:
            raise BreakoutError(LOCKED_MESSAGE)
        try:
            self.serial.write((command + "\n").encode("ascii"))
            self.serial.flush()
            deadline = time.monotonic() + self.reply_timeout_s
            buffer = b""
            while time.monotonic() < deadline:
                buffer += self.serial.readline()
                if buffer.endswith(b"\n"):
                    break
            else:
                raise TimeoutError(f"No reply to {command!r}; relay state uncertain")
            reply = buffer.decode("ascii").strip()
        except Exception:
            self._uncertain = True
            raise
        if reply in FIRMWARE_ERRORS:
            if reply in ("E4", "E5"):
                self.state = UNKNOWN_STATE
            if reply == "E5":
                self._uncertain = True
            raise BreakoutError(f"Firmware {reply} after {command!r}: {FIRMWARE_ERRORS[reply]}")
        return reply

    def _protocol_error(self, command, reply):
        self._uncertain = True
        self.state = UNKNOWN_STATE
        raise BreakoutError(f"Unexpected reply {reply!r} to {command!r}; reconnect and read the state")

    def _parse_mask(self, command, reply):
        if len(reply) != 1 + 2 * ROWS or reply[0] != "B":
            self._protocol_error(command, reply)
        rows = []
        for row in range(ROWS):
            position = 1 + 2 * (ROWS - 1 - row)
            text = reply[position:position + 2]
            if text == "??":
                rows.append(None)
                continue
            try:
                rows.append(int(text, 16))
            except ValueError:
                self._protocol_error(command, reply)
        return tuple(rows)

    def _parse_summary(self, command, reply):
        if len(reply) != 1 + ROWS or reply[0] != "S" or any(c not in "012345678*?" for c in reply[1:]):
            self._protocol_error(command, reply)
        return reply[1:]

    def _merge_summary(self, command, reply, changed):
        """Update ``changed`` rows from an S reply; other rows must agree with the cache."""
        summary = self._parse_summary(command, reply)
        rows = list(self.state)
        for row in range(ROWS):
            if row in changed:
                rows[row] = changed[row]
            elif summary[row] == "?":
                rows[row] = None
            if _summary_char(rows[row]) != summary[row]:
                self._protocol_error(command, reply)
        self.state = tuple(rows)

    # Commands -----------------------------------------------------------
    @property
    def one_contact_per_row(self):
        """True for a protocol-2 board: each measurement pin holds at most one contact."""
        return self.protocol == 2

    def read_state(self):
        with self._lock:
            if self.protocol == 2:
                summary = self._parse_summary("G", self._exchange("G"))
                if "*" in summary:
                    self._protocol_error("G", "S" + summary)
                self.state = tuple(None if c == "?" else (0 if c == "0" else 1 << (int(c) - 1)) for c in summary)
            else:
                self.state = self._parse_mask("R", self._exchange("R"))
            return self.state

    def read_power(self):
        with self._lock:
            reply = self._exchange("P")
            if len(reply) < 2 or reply[0] != "P" or not reply[1:].isdigit():
                self._protocol_error("P", reply)
            return int(reply[1:])

    def set_row(self, row, value, stop=None):
        """Set measurement pin ``row`` (1..4) with sm's value rule; returns the contact 0..8."""
        with self._lock:
            if row not in range(1, ROWS + 1):
                raise ValueError("Measurement pin must be 1..4")
            destination = canonical_destination(value)
            checkpoint(stop)
            command = f"M{row}{destination}"
            row_mask = 0 if destination == 0 else 1 << (destination - 1)
            self._merge_summary(command, self._exchange(command), {row - 1: row_mask})
            return destination

    def set_destinations(self, values, stop=None):
        """Set all four rows to one contact each (or float) in one ``A`` command."""
        with self._lock:
            values = list(values)
            if len(values) != ROWS:
                raise ValueError("Give four destinations, M1..M4")
            destinations = [canonical_destination(value) for value in values]
            checkpoint(stop)
            command = "A" + "".join(str(value) for value in destinations)
            changed = {row: 0 if value == 0 else 1 << (value - 1) for row, value in enumerate(destinations)}
            self._merge_summary(command, self._exchange(command), changed)
            return tuple(destinations)

    def write_mask(self, mask, stop=None):
        """Switch all 32 relays to ``mask``: new contacts close before old ones open.

        On a protocol-2 board the mask may hold at most one contact per row and
        is sent as one ``A`` command; anything else is refused before sending.
        """
        with self._lock:
            mask = check_mask(mask)
            if self.protocol == 2:
                rows = mask_state(mask)
                crowded = [f"M{row + 1}" for row, value in enumerate(rows) if value & (value - 1)]
                if crowded:
                    raise ValueError(f"{', '.join(crowded)} would have several contacts; the board runs "
                                     "protocol 2 (one contact per measurement pin). Upload protocol 3 for that.")
                checkpoint(stop)
                command = "A" + "".join(str(value.bit_length()) for value in rows)
                self._merge_summary(command, self._exchange(command), dict(enumerate(rows)))
                return mask
            checkpoint(stop)
            command = f"W{mask:08X}"
            state = self._parse_mask(command, self._exchange(command))
            if state != mask_state(mask):
                self._protocol_error(command, f"B... reported {state}")
            self.state = state
            return mask

    def float_all(self):
        """Explicitly open every relay. Never called automatically."""
        with self._lock:
            reply = self._exchange("F")
            if reply != "S0000":
                self._protocol_error("F", reply)
            self.state = (0,) * ROWS
            return self.state


__all__ = [
    "BAUD_RATE", "BreakoutError", "BreakoutHardware", "BreakoutStopped", "FULL_MASK", "LOCKED_MESSAGE", "PROTOCOLS",
    "UNKNOWN_STATE", "canonical_destination", "mask_state", "row_destination", "state_mask",
]
