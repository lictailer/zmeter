from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _immutable_mapping(values: Mapping[str, Any]) -> Mapping[str, Any]:
    return _freeze_value(values)


@dataclass(frozen=True, slots=True)
class ConnectionFieldSpec:
    """Pure validation metadata for one driver connection field."""

    value_types: tuple[type, ...]
    required: bool = False
    allow_none: bool = False

    def accepts(self, value: object) -> bool:
        if value is None:
            return self.allow_none
        return type(value) in self.value_types

    @property
    def expected_type_names(self) -> str:
        names = [value_type.__name__ for value_type in self.value_types]
        if self.allow_none:
            names.append("null")
        return " or ".join(names)


# Where the Device Manager's address suggestions come from (ADR 005, decision 4).
# Search lists the first four kinds; it never sends a command to an instrument.
ADDRESS_KINDS = (
    "visa",  # VISA resource; Search lists the shared VISA manager's resources
    "com_port",  # serial port; Search lists ports without opening any
    "ni_device",  # NI-DAQ device name; Search lists devices with product type
    "kinesis_serial",  # Thorlabs Kinesis serial; Search lists serials (type prefix)
    "vendor",  # network address or vendor id; known addresses only
    "none",  # no address needed
)
# Kinds whose Search results can be narrowed to one device type with a
# registration's ``search_filter``.
FILTERABLE_ADDRESS_KINDS = ("ni_device", "kinesis_serial")


@dataclass(frozen=True, slots=True)
class DriverConfigSpec:
    """Side-effect-free configuration contract published by a registry entry.

    ``address_kind`` (one of ``ADDRESS_KINDS``), ``address_hint`` (the text
    shown next to the address field), the optional ``search_filter`` and the
    optional ``identity_contains`` (expected part of the instrument's identity
    answer, checked at connect) describe the address for the Device Manager
    (ADR 005). ``search_filter`` narrows Search results to this device type:
    the serial prefix for ``kinesis_serial`` (``"55"`` is a K10CR1) and a part
    of the product type for ``ni_device`` (``"6423"``).
    """

    driver_id: str
    connection_fields: Mapping[str, ConnectionFieldSpec]
    available: bool = True
    unavailable_reason: str = ""
    supports_startup_connection: bool = True
    aliases: tuple[str, ...] = ()
    address_kind: str = ""
    address_hint: str = ""
    identity_contains: str = ""
    search_filter: str = ""

    def __post_init__(self) -> None:
        if self.address_kind and self.address_kind not in ADDRESS_KINDS:
            raise ValueError(
                f"driver '{self.driver_id}' has unknown address kind '{self.address_kind}'"
            )
        for name in ("address_hint", "identity_contains", "search_filter"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"driver '{self.driver_id}' {name} must be text")
        if self.search_filter and self.address_kind not in FILTERABLE_ADDRESS_KINDS:
            raise ValueError(
                f"driver '{self.driver_id}' has a search filter, but Search cannot tell "
                f"the device type of address kind '{self.address_kind}'"
            )
        aliases = self.aliases
        if isinstance(aliases, (str, bytes)):
            raise TypeError("driver aliases must be an iterable of names")

        normalized_aliases = []
        for alias in aliases:
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError("driver aliases must be non-empty strings")
            normalized_aliases.append(alias.strip())

        object.__setattr__(
            self,
            "connection_fields",
            _immutable_mapping(self.connection_fields),
        )
        object.__setattr__(self, "aliases", tuple(normalized_aliases))


@dataclass(frozen=True, slots=True)
class ProfilePaths:
    save: Path
    backup: Path | None


@dataclass(frozen=True, slots=True)
class ChannelFilters:
    setters: tuple[str, ...] | None
    getters: tuple[str, ...] | None

    def __post_init__(self) -> None:
        for field_name in ("setters", "getters"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, (str, bytes)):
                raise TypeError(
                    f"channel filter '{field_name}' must be an iterable of names"
                )
            try:
                items = tuple(value)
            except TypeError as exc:
                raise TypeError(
                    f"channel filter '{field_name}' must be an iterable of names"
                ) from exc
            normalized = []
            for item in items:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        f"channel filter '{field_name}' entries must be "
                        "non-empty strings"
                    )
                normalized.append(item.strip())
            object.__setattr__(self, field_name, tuple(normalized))


@dataclass(frozen=True, slots=True)
class DeviceConfig:
    id: str
    driver: str
    enabled: bool
    connect_on_start: bool
    connection: Mapping[str, object]
    scan_channels: ChannelFilters

    def __post_init__(self) -> None:
        if not isinstance(self.connection, Mapping):
            raise TypeError("device connection must be a mapping")
        if not isinstance(self.scan_channels, ChannelFilters):
            raise TypeError("device scan_channels must be ChannelFilters")
        object.__setattr__(self, "connection", _immutable_mapping(self.connection))


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    schema_version: int
    profile: str
    paths: ProfilePaths
    devices: tuple[DeviceConfig, ...]
    source_path: Path
    repository_root: Path
