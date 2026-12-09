"""The JSON device config: one machine's device list and scan ranges (ADR 005).

Qt-free and hardware-free. The file looks like::

    {
      "schema_version": 1,
      "devices": [
        {"name": "sr860_0", "driver": "sr860", "address": "GPIB0::6::INSTR",
         "scan_ranges": {"amplitude": [0.0, 1.0], "dc_level": [null, 5.0]},
         "scan_channels": {"control": ["amplitude"], "readout": ["X", "Y"]}}
      ]
    }

Rules (ADR 005, decision 2):

* ``schema_version`` must be ``1``. A file from a newer ZMeter is refused and
  never overwritten.
* A bad entry is kept in the list with the reason in ``DeviceEntry.problem``
  and its JSON object unchanged; the other entries still load. Only a file
  that is not JSON, or has no ``devices`` list, fails as a whole
  (``DeviceConfigFileError``).
* Unknown keys at the top level and in each entry are kept on save.
* ``null`` is an open scan-range bound. Finite bounds need ``low <= high``.
* Saving is atomic: a temporary file in the same folder, then one rename.

The caller passes the known drivers as ``DriverInfo`` values, because zcore
may not import the core registry.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

SCHEMA_VERSION = 1

# Relative to the ZMeter folder: the working file and the shipped example.
CONFIG_PATH = Path("config") / "device_config.json"
EXAMPLE_CONFIG_PATH = Path("config") / "device_config.example.json"

# Names read from a file keep the workbook's rule, so imported names such as
# ``nidaq`` or ``ni6423`` stay valid. New or renamed devices use the stricter
# rule.
LOADED_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
NEW_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
RESERVED_NAMES = frozenset({"default", "artificial_channel"})

ENTRY_KEYS = ("name", "driver", "address", "scan_ranges", "scan_channels")
SCAN_CHANNEL_KEYS = ("control", "readout")

_EMPTY: Mapping[str, Any] = MappingProxyType({})


class DeviceConfigFileError(ValueError):
    """The file as a whole cannot be used (not JSON, wrong shape, newer schema)."""


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class DriverInfo:
    """What the config needs to know about one registered driver."""

    driver_id: str
    aliases: tuple[str, ...] = ()
    address_types: tuple[type, ...] = (str,)


@dataclass(frozen=True)
class ScanRange:
    """A scan range of one control channel. ``None`` is an open bound."""

    low: float | None
    high: float | None

    def __post_init__(self):
        for side in ("low", "high"):
            value = getattr(self, side)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{side} bound must be a number or null, got {value!r}")
            if not math.isfinite(value):
                raise ValueError(f"{side} bound must be finite or null, got {value!r}")
            object.__setattr__(self, side, float(value))
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(f"low bound {self.low:g} is above high bound {self.high:g}")

    def contains(self, value: float) -> bool:
        return (self.low is None or value >= self.low) and (self.high is None or value <= self.high)

    def to_json(self) -> list:
        return [self.low, self.high]


@dataclass(frozen=True)
class ScanChannels:
    """Channels offered to scans; ``None`` offers every channel of that kind."""

    control: tuple[str, ...] | None = None
    readout: tuple[str, ...] | None = None
    extra: Mapping[str, Any] = field(default=_EMPTY)

    def __post_init__(self):
        for kind in SCAN_CHANNEL_KEYS:
            value = getattr(self, kind)
            if value is None:
                continue
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise ValueError(f"scan_channels.{kind} must be a list of channel names")
            names = []
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"scan_channels.{kind} entries must be non-empty texts")
                names.append(item.strip())
            object.__setattr__(self, kind, tuple(names))
        object.__setattr__(self, "extra", _freeze(dict(self.extra)))

    def to_json(self) -> dict:
        data = {kind: list(getattr(self, kind)) for kind in SCAN_CHANNEL_KEYS if getattr(self, kind) is not None}
        data.update(_thaw(self.extra))
        return data


@dataclass(frozen=True)
class DeviceEntry:
    """One device of the list.

    ``problem`` is empty for a valid entry. A bad entry keeps its JSON object in
    ``source`` and is written back unchanged on save; it is never built.
    """

    name: str
    driver: str
    address: str | int = ""
    scan_ranges: Mapping[str, ScanRange] = field(default=_EMPTY)
    scan_channels: ScanChannels | None = None
    extra: Mapping[str, Any] = field(default=_EMPTY)
    problem: str = ""
    source: Any = None

    def __post_init__(self):
        object.__setattr__(self, "scan_ranges", MappingProxyType(dict(self.scan_ranges)))
        object.__setattr__(self, "extra", _freeze(dict(self.extra)))
        object.__setattr__(self, "source", _freeze(self.source))

    @property
    def is_valid(self) -> bool:
        return not self.problem

    def to_json(self) -> Any:
        if self.problem and self.source is not None:
            return _thaw(self.source)
        data: dict[str, Any] = {"name": self.name, "driver": self.driver, "address": self.address}
        if self.scan_ranges:
            data["scan_ranges"] = {channel: rng.to_json() for channel, rng in self.scan_ranges.items()}
        if self.scan_channels is not None:
            data["scan_channels"] = self.scan_channels.to_json()
        data.update(_thaw(self.extra))
        return data


@dataclass(frozen=True)
class DeviceConfig:
    """The whole file: the ordered device list plus unknown top-level keys."""

    devices: tuple[DeviceEntry, ...] = ()
    schema_version: int = SCHEMA_VERSION
    extra: Mapping[str, Any] = field(default=_EMPTY)

    def __post_init__(self):
        object.__setattr__(self, "devices", tuple(self.devices))
        object.__setattr__(self, "extra", _freeze(dict(self.extra)))

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(entry.name for entry in self.devices)

    @property
    def problems(self) -> tuple[tuple[int, str, str], ...]:
        """``(index, name, reason)`` for every bad entry."""
        return tuple(
            (index, entry.name, entry.problem) for index, entry in enumerate(self.devices) if entry.problem
        )

    def entry(self, name: str) -> DeviceEntry:
        for entry in self.devices:
            if entry.name == name:
                return entry
        raise KeyError(name)

    def default_name(self, driver_id: str) -> str:
        return default_device_name(driver_id, self.names)

    def to_json(self) -> dict:
        data: dict[str, Any] = {"schema_version": self.schema_version}
        data.update(_thaw(self.extra))
        data["devices"] = [entry.to_json() for entry in self.devices]
        return data


# --- names --------------------------------------------------------------


def default_device_name(driver_id: str, taken: Iterable[str]) -> str:
    """``<driver>_<n>`` with the smallest ``n`` from 0 whose name is free."""
    taken = set(taken)
    index = 0
    while f"{driver_id}_{index}" in taken:
        index += 1
    return f"{driver_id}_{index}"


def loaded_name_problem(name: Any) -> str:
    """The reason a name read from a file is invalid, or ``""``."""
    if not isinstance(name, str) or not name.strip():
        return "the name must be a non-empty text"
    if name != name.strip():
        return f"the name {name!r} has leading or trailing spaces"
    if LOADED_NAME_PATTERN.fullmatch(name) is None:
        return f"the name {name!r} may contain only letters, digits, '_' and '-'"
    if name in RESERVED_NAMES:
        return f"the name {name!r} is reserved"
    return ""


def new_name_problem(name: Any, taken: Iterable[str] = ()) -> str:
    """The reason a name for a new or renamed device is invalid, or ``""``."""
    if not isinstance(name, str) or not name:
        return "the name must be a non-empty text"
    if NEW_NAME_PATTERN.fullmatch(name) is None:
        return f"the name {name!r} must start with a letter and contain only letters, digits and '_'"
    if name in RESERVED_NAMES:
        return f"the name {name!r} is reserved"
    if name in set(taken):
        return f"the name {name!r} is already used"
    return ""


# --- parsing ------------------------------------------------------------


class _Drivers:
    def __init__(self, drivers: Iterable[DriverInfo]):
        self.by_key: dict[str, DriverInfo] = {}
        for info in drivers:
            for candidate in (info.driver_id, *info.aliases):
                self.by_key[candidate.strip().casefold()] = info

    def lookup(self, value: str) -> DriverInfo | None:
        return self.by_key.get(value.strip().casefold())


def _parse_scan_ranges(value: Any) -> dict[str, ScanRange]:
    if not isinstance(value, Mapping):
        raise ValueError("scan_ranges must be an object of channel: [low, high]")
    ranges = {}
    for channel, pair in value.items():
        if not channel.strip():
            raise ValueError("scan_ranges has an empty channel name")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"scan range of {channel!r} must be [low, high]")
        try:
            ranges[channel] = ScanRange(pair[0], pair[1])
        except ValueError as exc:
            raise ValueError(f"scan range of {channel!r}: {exc}") from None
    return ranges


def _parse_scan_channels(value: Any) -> ScanChannels:
    if not isinstance(value, Mapping):
        raise ValueError("scan_channels must be an object with 'control' and/or 'readout' lists")
    extra = {key: item for key, item in value.items() if key not in SCAN_CHANNEL_KEYS}
    return ScanChannels(value.get("control"), value.get("readout"), extra)


def _parse_entry(raw: Any, drivers: _Drivers) -> DeviceEntry:
    if not isinstance(raw, Mapping):
        return DeviceEntry(name="", driver="", problem="the entry is not an object", source=raw)
    name = raw.get("name")
    driver = raw.get("driver")
    shown_name = name if isinstance(name, str) else ""
    shown_driver = driver if isinstance(driver, str) else ""

    def bad(reason: str) -> DeviceEntry:
        return DeviceEntry(name=shown_name, driver=shown_driver, problem=reason, source=raw)

    reason = loaded_name_problem(name)
    if reason:
        return bad(reason)
    if not isinstance(driver, str) or not driver.strip():
        return bad("the driver must be a non-empty text")
    info = drivers.lookup(driver)
    if info is None:
        return bad(f"the driver {driver!r} is not registered")
    address = raw.get("address", "")
    # An empty text means "no address" for every driver.
    if not (type(address) in info.address_types or address == ""):
        return bad(f"the address must be {' or '.join(t.__name__ for t in info.address_types)}")
    try:
        scan_ranges = _parse_scan_ranges(raw["scan_ranges"]) if "scan_ranges" in raw else {}
        scan_channels = _parse_scan_channels(raw["scan_channels"]) if "scan_channels" in raw else None
    except ValueError as exc:
        return bad(str(exc))
    extra = {key: value for key, value in raw.items() if key not in ENTRY_KEYS}
    return DeviceEntry(
        name=name,
        driver=info.driver_id,
        address=address,
        scan_ranges=scan_ranges,
        scan_channels=scan_channels,
        extra=extra,
    )


def parse_device_config(payload: Any, drivers: Iterable[DriverInfo]) -> DeviceConfig:
    """Validate a decoded JSON document. Bad entries are kept with a reason."""
    if not isinstance(payload, Mapping):
        raise DeviceConfigFileError("the device config must be a JSON object")
    version = payload.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise DeviceConfigFileError("schema_version is missing or not an integer")
    if version > SCHEMA_VERSION:
        raise DeviceConfigFileError(
            f"schema_version {version} was written by a newer ZMeter; this version reads "
            f"{SCHEMA_VERSION}. The file is left unchanged"
        )
    if version < 1:
        raise DeviceConfigFileError(f"schema_version {version} is not valid")
    devices = payload.get("devices")
    if not isinstance(devices, list):
        raise DeviceConfigFileError("'devices' must be a list")
    known = _Drivers(drivers)
    entries = []
    seen: set[str] = set()
    for raw in devices:
        entry = _parse_entry(raw, known)
        if entry.is_valid:
            if entry.name in seen:
                entry = replace(entry, problem=f"the name {entry.name!r} is used by an earlier entry",
                                source=raw)
            seen.add(entry.name)
        entries.append(entry)
    extra = {key: value for key, value in payload.items() if key not in ("schema_version", "devices")}
    return DeviceConfig(devices=tuple(entries), schema_version=SCHEMA_VERSION, extra=extra)


def load_device_config(path: str | os.PathLike, drivers: Iterable[DriverInfo]) -> DeviceConfig:
    """Read and validate a device config file. Never writes."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise DeviceConfigFileError(f"{path} is not UTF-8 text: {exc}") from None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DeviceConfigFileError(f"{path} is not valid JSON: {exc}") from None
    try:
        return parse_device_config(payload, drivers)
    except DeviceConfigFileError as exc:
        raise DeviceConfigFileError(f"{path}: {exc}") from None


# --- saving -------------------------------------------------------------


def dumps_device_config(config: DeviceConfig) -> str:
    """The file text: UTF-8 JSON, 2-space indent, final newline."""
    return json.dumps(config.to_json(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def save_device_config(config: DeviceConfig, path: str | os.PathLike) -> None:
    """Write ``config`` atomically: a temporary file in the same folder, then
    one rename. On any error the previous file is left as it was."""
    path = Path(path)
    text = dumps_device_config(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# --- known addresses ----------------------------------------------------

KNOWN_ADDRESSES_PATH = Path("devices") / "known_addresses.json"


@dataclass(frozen=True)
class KnownAddress:
    """One address the lab manager listed for a driver, with its label."""

    address: str
    label: str = ""


def parse_known_addresses(payload: Any, drivers: Iterable[DriverInfo]) -> tuple[dict[str, tuple[KnownAddress, ...]], tuple[str, ...]]:
    """``(addresses by canonical driver id, warnings)``.

    The file is read-only for ZMeter (ADR 005, decision 4). An entry that is
    not usable is skipped with a warning; it never stops a start.
    """
    if not isinstance(payload, Mapping) or payload.get("schema_version") != 1:
        raise DeviceConfigFileError("known addresses must be an object with schema_version 1")
    lists = payload.get("addresses")
    if not isinstance(lists, Mapping):
        raise DeviceConfigFileError("known addresses need an 'addresses' object")
    known = _Drivers(drivers)
    result: dict[str, list[KnownAddress]] = {}
    warnings: list[str] = []
    for driver, entries in lists.items():
        info = known.lookup(driver)
        if info is None:
            warnings.append(f"known addresses: driver {driver!r} is not registered; skipped")
            continue
        if not isinstance(entries, list):
            warnings.append(f"known addresses: {driver!r} must be a list; skipped")
            continue
        for index, item in enumerate(entries):
            address = item.get("address") if isinstance(item, Mapping) else None
            label = item.get("label", "") if isinstance(item, Mapping) else None
            if not isinstance(address, str) or not address.strip() or not isinstance(label, str):
                warnings.append(f"known addresses: {driver!r} entry {index} needs a text address and label; skipped")
                continue
            result.setdefault(info.driver_id, []).append(KnownAddress(address.strip(), label.strip()))
    return {driver: tuple(items) for driver, items in result.items()}, tuple(warnings)


def load_known_addresses(path: str | os.PathLike, drivers: Iterable[DriverInfo]) -> tuple[dict[str, tuple[KnownAddress, ...]], tuple[str, ...]]:
    """Read ``devices/known_addresses.json`` (or another file). Never writes."""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeviceConfigFileError(f"{path} is not valid JSON: {exc}") from None
    try:
        return parse_known_addresses(payload, drivers)
    except DeviceConfigFileError as exc:
        raise DeviceConfigFileError(f"{path}: {exc}") from None
