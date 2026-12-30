"""The artificial channels of a session (phase 2 U4; ADR 006, section 15).

``ArtificialChannels`` is a list of entries. Each entry has a name, which the
window and the scan files show, and one channel object with its own type,
output channels, formula, limits and readbacks. The scan channels of all
entries form the one device ``artificial_channel``, so their names must be
unique.

``SessionChannels.change_artificial`` makes every change of the list or of a
configuration and undoes it when the channel catalog refuses it. Qt-free.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import count
from typing import Any

from .output_pair import OutputPairChannel, artificial_provider


class ArtificialNameError(ValueError):
    """A name that another artificial channel uses already."""


@dataclass
class ArtificialEntry:
    entry_id: int
    name: str
    channel: OutputPairChannel

    @property
    def type(self) -> str:
        return self.channel.type


class ArtificialChannels:
    """``factories`` is ``{type: () -> channel object}``. The list starts with
    one entry of the first type."""

    def __init__(self, factories: Mapping[str, Callable[[], Any]]):
        self._factories = dict(factories)
        self._ids = count(1)
        self._entries: tuple[ArtificialEntry, ...] = ()
        first = next(iter(self._factories))
        self._add(first, self._factories[first]())
        self.provider = artificial_provider(lambda: [entry.channel for entry in self._entries])

    @property
    def types(self) -> tuple[str, ...]:
        return tuple(self._factories)

    @property
    def entries(self) -> tuple[ArtificialEntry, ...]:
        return self._entries

    def entry(self, entry_id: int) -> ArtificialEntry:
        for entry in self._entries:
            if entry.entry_id == entry_id:
                return entry
        raise KeyError(f"no artificial channel with id {entry_id}")

    def channel_names(self) -> tuple[str, ...]:
        """The scan channels of every entry, in the order of the list."""
        return tuple(name for entry in self._entries for name in entry.channel.artificial_channels)

    # --- changes (through ``SessionChannels.change_artificial``) -----------

    def _add(self, kind: str, channel, name: str = "") -> ArtificialEntry:
        entry = ArtificialEntry(next(self._ids), name or self._free_entry_name(kind.capitalize()), channel)
        self._entries = (*self._entries, entry)
        return entry

    def create(self, kind: str) -> ArtificialEntry:
        """A new entry with the default settings and channel names that are
        not used yet."""
        channel = self._factories[kind]()
        self._free_channel_names(channel)
        return self._add(kind, channel)

    def copy(self, entry_id: int) -> ArtificialEntry:
        """A second entry with the settings of ``entry_id`` and channel names
        of its own."""
        source = self.entry(entry_id)
        channel = self._factories[source.type]()
        channel.apply_config(source.channel.to_config())
        self._free_channel_names(channel)
        return self._add(source.type, channel, self._free_entry_name(f"{source.name} copy"))

    def rename(self, entry_id: int, name: str) -> None:
        name = str(name).strip()
        entry = self.entry(entry_id)
        if not name:
            raise ArtificialNameError("The name of an artificial channel cannot be empty.")
        if any(other.name == name for other in self._entries if other is not entry):
            raise ArtificialNameError(f"There is already an artificial channel named '{name}'.")
        entry.name = name

    def remove(self, entry_id: int) -> None:
        gone = self.entry(entry_id)
        self._entries = tuple(entry for entry in self._entries if entry is not gone)

    def to_config(self) -> list[dict]:
        """Every entry with its name, for the config folder."""
        return [{"name": entry.name, **entry.channel.to_config()} for entry in self._entries]

    def load_config(self, items: list[dict]) -> None:
        """Replace the list with ``to_config`` data."""
        self._entries = ()
        for item in items:
            channel = self._factories[item["type"]]()
            channel.apply_config(item)
            name = str(item.get("name") or "").strip()
            if any(entry.name == name for entry in self._entries):
                raise ArtificialNameError(f"There are two artificial channels named '{name}'.")
            self._add(item["type"], channel, name)

    def is_default(self, entry: ArtificialEntry) -> bool:
        """True when nothing of ``entry`` was ever set."""
        return entry.channel.to_config() == self._factories[entry.type]().to_config()

    def check_channel_names(self) -> None:
        """Raise when two entries publish the same scan channel."""
        owners: dict[str, str] = {}
        for entry in self._entries:
            for name in entry.channel.artificial_channels:
                if name in owners:
                    raise ArtificialNameError(
                        f"The channel name '{name}' of '{entry.name}' is already used by '{owners[name]}'."
                        if owners[name] != entry.name
                        else f"The channel names of '{entry.name}' must be different, both are '{name}'."
                    )
                owners[name] = entry.name

    def _free_entry_name(self, base: str) -> str:
        used = {entry.name for entry in self._entries}
        names = (base if number == 1 else f"{base} {number}" for number in count(1))
        return next(name for name in names if name not in used)

    def _free_channel_names(self, channel) -> None:
        """Rename the scan channels of ``channel`` with one common number when
        any of them is taken."""
        used = set(self.channel_names())
        base = channel.artificial_channels
        for number in count(1):
            names = base if number == 1 else tuple(f"{name}{number}" for name in base)
            if not used & set(names):
                break
        if names != base:
            channel.rename_channels(names)

    def capture_state(self, moving=()) -> list:
        """What ``restore_state`` puts back. The entries with an id in
        ``moving`` are in use: nobody changes their settings, and their
        positions change meanwhile, so these are left alone."""
        return [
            (
                entry,
                entry.name,
                entry.channel,
                None if entry.entry_id in moving else entry.channel.capture_configuration_state(),
            )
            for entry in self._entries
        ]

    def restore_state(self, state: list) -> None:
        for entry, name, channel, configuration in state:
            entry.name, entry.channel = name, channel
            if configuration is not None:
                channel.restore_configuration_state(configuration, emit_signals=False)
        self._entries = tuple(entry for entry, *_rest in state)

    # --- moves --------------------------------------------------------------

    @property
    def moving(self) -> bool:
        return any(entry.channel.moving for entry in self._entries)

    def stop(self) -> None:
        for entry in self._entries:
            entry.channel.stop()

    # --- scans ----------------------------------------------------------------

    def used_by(self, scan_channels) -> list[ArtificialEntry]:
        """The entries with a scan channel among the full names ``scan_channels``."""
        used = set(scan_channels)
        device = self.provider.device
        return [
            entry
            for entry in self._entries
            if any(f"{device}_{name}" in used for name in entry.channel.artificial_channels)
        ]

    def record(self, scan_channels) -> list[dict]:
        """What a scan file keeps of each artificial channel the scan uses."""
        return [
            {"name": entry.name, **entry.channel.record()} for entry in self.used_by(scan_channels)
        ]

    def shared_outputs(self, scan_channels, device_channel=str) -> list[str]:
        """One sentence for each output that several of the artificial channels
        set by a scan (``scan_channels``) move. ``device_channel(output)``
        gives the raw output behind a compensated one."""
        owners: dict[str, list[str]] = {}
        for entry in self.used_by(scan_channels):
            for output in map(device_channel, entry.channel.original_channels):
                owners.setdefault(output, []).append(entry.name)
        return [
            f"{output} is moved by {' and '.join(names)}"
            for output, names in owners.items()
            if len(names) > 1
        ]
