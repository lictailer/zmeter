"""Channel ids (ADR 006, section 1).

A channel is named by its device and its own name. The compatible string
``"<device>_<name>"`` (``ChannelId.full``) is what saved scans, queue files and
analysis scripts use. Device names and channel names may both contain
underscores, so a full name is parsed only against the list of known device
names, never by splitting on underscores: the longest device name that the
full name starts with, followed by ``_``, wins.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


class UnknownChannelError(KeyError):
    """A full channel name matches no known device."""

    def __str__(self):  # KeyError would show the message in quotes
        return str(self.args[0]) if self.args else ""


@dataclass(frozen=True, order=True)
class ChannelId:
    """One channel of one device."""

    device: str
    name: str

    def __post_init__(self):
        for field, value in (("device", self.device), ("name", self.name)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"ChannelId {field} must be a non-empty string, got {value!r}")

    @property
    def full(self) -> str:
        """The compatible ``"<device>_<name>"`` string."""
        return f"{self.device}_{self.name}"

    def __str__(self) -> str:
        return self.full

    @classmethod
    def parse(cls, full: str, devices: Iterable[str]) -> "ChannelId":
        """The channel id of ``full`` among ``devices``.

        The longest device name ``d`` for which ``full`` starts with
        ``d + "_"`` and has a non-empty rest wins. Raises
        ``UnknownChannelError`` when no device matches.
        """
        if not isinstance(full, str):
            raise UnknownChannelError(f"Channel name must be a string, got {full!r}.")
        best = None
        for device in devices:
            prefix = f"{device}_"
            if full.startswith(prefix) and len(full) > len(prefix):
                if best is None or len(device) > len(best):
                    best = device
        if best is None:
            raise UnknownChannelError(f"No device found that matches channel '{full}'.")
        return cls(best, full[len(best) + 1 :])
