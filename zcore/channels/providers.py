"""Channel providers (ADR 006, section 6).

A provider is how the channel service reaches the channels of a set of
devices. Phase 2 PR 11 has one: ``LegacyProvider``, which wraps today's
reflected setter and getter callables of the main window's catalog. The
service does the checks that ``MainWindow.write_info`` did (NaN, scan range,
value record); a provider only finds and calls the device.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

from .ids import ChannelId
from .specs import Access, ChannelSpec, Origin

CallableMaps = Mapping[str, Mapping[str, Callable[..., Any]]]


class LegacyProvider:
    """Today's reflected callables: ``{device: {channel: callable}}`` maps for
    the setters and the getters.

    The maps are read through ``setters()`` and ``getters()`` at every call,
    because the main window replaces them whenever its channel catalog
    changes (artificial channel names, Shift Compensation mappings).

    For devices in ``incomplete_on_false`` a setter that returns ``False``
    reports a partial write (the compensated groups of Shift Compensation);
    the return value of any other setter carries no meaning.
    """

    origin = Origin.LEGACY

    def __init__(
        self,
        setters: Callable[[], CallableMaps],
        getters: Callable[[], CallableMaps],
        *,
        incomplete_on_false: Collection[str] = (),
    ):
        self._setters = setters
        self._getters = getters
        self._incomplete_on_false = frozenset(incomplete_on_false)

    # --- device names --------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        """Every device name with a setter or a getter, setters' order first."""
        names = dict.fromkeys(self._setters())
        names.update(dict.fromkeys(self._getters()))
        return tuple(names)

    def write_device(self, full: str) -> str | None:
        """The device a full channel name is written to: the first device of
        the setter map that the name starts with, followed by ``_`` (the
        first-match rule of the old ``write_info``). ``None`` when none."""
        return _first_match(self._setters(), full)

    def read_device(self, full: str) -> str | None:
        """As ``write_device``, for the getter map (old ``read_info``)."""
        return _first_match(self._getters(), full)

    # --- calls -----------------------------------------------------------

    def write(self, device: str, name: str, value, full: str) -> bool:
        """Call the setter. Returns False only for a partial write of a
        device in ``incomplete_on_false``. ``full`` is the name the caller
        used, for the error text."""
        setter = _callable(self._setters(), device, name, full)
        result = setter(value)
        return not (device in self._incomplete_on_false and result is False)

    def read(self, device: str, name: str, full: str):
        return _callable(self._getters(), device, name, full)()

    def specs(self) -> tuple[ChannelSpec, ...]:
        """One legacy spec per channel: access from the maps, no unit, no
        limits."""
        setters, getters = self._setters(), self._getters()
        specs = []
        for device in self.devices():
            writable = setters.get(device, {})
            readable = getters.get(device, {})
            for name in dict.fromkeys([*writable, *readable]):
                if name in writable and name in readable:
                    access = Access.READ_WRITE
                elif name in writable:
                    access = Access.WRITE
                else:
                    access = Access.READ
                specs.append(ChannelSpec(ChannelId(device, name), access=access, origin=Origin.LEGACY))
        return tuple(specs)


def _callable(maps: CallableMaps, device: str, name: str, full: str):
    """The callable of ``device``'s channel ``name``, with the old error text
    when it is missing (``full`` is the name the caller used)."""
    try:
        return maps[device][name]
    except KeyError:
        raise KeyError(
            f"Variable '{name}' not found in equipment '{device}'. "
            f"Check your channel name '{full}'."
        ) from None


def _first_match(maps: Mapping[str, Any], full: str) -> str | None:
    for device in maps:
        if full.startswith(f"{device}_"):
            return device
    return None
