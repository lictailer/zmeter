"""Saved relay configurations and connector nicknames for the 4x8 breakout box.

Qt-free and hardware-free. One JSON file holds the 12 connector nicknames and
any number of configurations. A configuration is a full 4x8 relay matrix,
stored as a 32-bit mask: bit 8*(m-1)+(d-1) is relay Mm-Dd, 1 = closed.

Configuration numbers are assigned on creation and never reused, so a number
saved in a scan keeps its meaning after renames, edits and deletions.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

FILE_FORMAT = "zmeter-breakout-4x8-configs"
FILE_VERSION = 1
ROWS, COLUMNS = 4, 8
MEASUREMENT_PINS = tuple(f"M{row}" for row in range(1, ROWS + 1))
DEVICE_CONTACTS = tuple(f"D{column}" for column in range(1, COLUMNS + 1))
CONNECTORS = MEASUREMENT_PINS + DEVICE_CONTACTS
FULL_MASK = (1 << (ROWS * COLUMNS)) - 1
MAX_NAME_LENGTH = 64
MAX_NICKNAME_LENGTH = 32


def relay_bit(row: int, column: int) -> int:
    """Bit for measurement pin ``row`` (1..4) and device contact ``column`` (1..8)."""
    if not (1 <= row <= ROWS and 1 <= column <= COLUMNS):
        raise ValueError(f"No relay M{row}-D{column}")
    return 1 << (COLUMNS * (row - 1) + column - 1)


def check_mask(mask) -> int:
    if isinstance(mask, bool) or not isinstance(mask, int) or not 0 <= mask <= FULL_MASK:
        raise ValueError(f"Relay mask must be an integer from 0 to 0x{FULL_MASK:08X}, got {mask!r}")
    return mask


def mask_to_matrix(mask: int) -> list[list[int]]:
    mask = check_mask(mask)
    return [[(mask >> (COLUMNS * row + column)) & 1 for column in range(COLUMNS)] for row in range(ROWS)]


def matrix_to_mask(matrix) -> int:
    if not isinstance(matrix, list) or len(matrix) != ROWS:
        raise ValueError("Matrix must be a list of 4 rows (M1..M4)")
    mask = 0
    for row, values in enumerate(matrix):
        if not isinstance(values, list) or len(values) != COLUMNS:
            raise ValueError("Each matrix row must list 8 values (D1..D8)")
        for column, value in enumerate(values):
            if isinstance(value, bool) or value not in (0, 1):
                raise ValueError("Matrix values must be 0 (open) or 1 (closed)")
            mask |= value << (COLUMNS * row + column)
    return mask


def _check_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A configuration needs a name")
    name = name.strip()
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"Configuration names are at most {MAX_NAME_LENGTH} characters")
    return name


def _check_nickname(connector, nickname) -> str:
    if connector not in CONNECTORS:
        raise ValueError(f"Unknown connector {connector!r}; use M1..M4 or D1..D8")
    if not isinstance(nickname, str):
        raise ValueError(f"Nickname for {connector} must be text")
    nickname = nickname.strip()
    if len(nickname) > MAX_NICKNAME_LENGTH:
        raise ValueError(f"Nicknames are at most {MAX_NICKNAME_LENGTH} characters")
    return nickname


@dataclass(frozen=True)
class Config:
    number: int
    name: str
    mask: int


@dataclass
class ConfigBook:
    """Nicknames plus numbered configurations, in display order."""

    nicknames: dict = field(default_factory=dict)
    configs: list = field(default_factory=list)
    next_number: int = 1

    # Lookup -------------------------------------------------------------
    def numbers(self) -> list[int]:
        return [config.number for config in self.configs]

    def get(self, number: int) -> Config:
        for config in self.configs:
            if config.number == number:
                return config
        raise KeyError(f"No saved configuration number {number}")

    def number_for_mask(self, mask: int) -> int:
        """First configuration equal to ``mask``, or 0 when none matches."""
        for config in self.configs:
            if config.mask == mask:
                return config.number
        return 0

    def nickname(self, connector: str) -> str:
        return self.nicknames.get(connector, "")

    def label(self, connector: str) -> str:
        nickname = self.nickname(connector)
        return f"{connector} {nickname}" if nickname else connector

    # Editing ------------------------------------------------------------
    def add(self, name: str, mask: int = 0) -> Config:
        config = Config(self.next_number, _check_name(name), check_mask(mask))
        self.configs.append(config)
        self.next_number += 1
        return config

    def duplicate(self, number: int) -> Config:
        source = self.get(number)
        name = (source.name + " copy")[:MAX_NAME_LENGTH]
        return self.add(name, source.mask)

    def _replace(self, number: int, **changes) -> Config:
        for index, config in enumerate(self.configs):
            if config.number == number:
                values = dict(number=number, name=config.name, mask=config.mask)
                values.update(changes)
                self.configs[index] = Config(**values)
                return self.configs[index]
        raise KeyError(f"No saved configuration number {number}")

    def rename(self, number: int, name: str) -> Config:
        return self._replace(number, name=_check_name(name))

    def set_mask(self, number: int, mask: int) -> Config:
        return self._replace(number, mask=check_mask(mask))

    def delete(self, number: int) -> None:
        self.get(number)
        self.configs = [config for config in self.configs if config.number != number]

    def set_nickname(self, connector: str, nickname: str) -> None:
        nickname = _check_nickname(connector, nickname)
        if nickname:
            self.nicknames[connector] = nickname
        else:
            self.nicknames.pop(connector, None)

    def copy(self) -> "ConfigBook":
        return ConfigBook(dict(self.nicknames), list(self.configs), self.next_number)

    # Persistence --------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "format": FILE_FORMAT,
            "version": FILE_VERSION,
            "next_number": self.next_number,
            "nicknames": {key: self.nicknames[key] for key in CONNECTORS if key in self.nicknames},
            "configs": [
                {"number": config.number, "name": config.name, "matrix": mask_to_matrix(config.mask)}
                for config in self.configs
            ],
        }

    @classmethod
    def from_dict(cls, data) -> "ConfigBook":
        if not isinstance(data, dict) or data.get("format") != FILE_FORMAT:
            raise ValueError("Not a breakout 4x8 configuration file")
        if data.get("version") != FILE_VERSION or isinstance(data.get("version"), bool):
            raise ValueError(f"Unsupported configuration file version {data.get('version')!r}")
        unknown = set(data) - {"format", "version", "next_number", "nicknames", "configs"}
        if unknown:
            raise ValueError(f"Unknown keys in configuration file: {sorted(unknown)}")
        nicknames = data.get("nicknames", {})
        if not isinstance(nicknames, dict):
            raise ValueError("nicknames must map connectors to text")
        book = cls()
        for connector, nickname in nicknames.items():
            book.set_nickname(connector, nickname)
        configs = data.get("configs", [])
        if not isinstance(configs, list):
            raise ValueError("configs must be a list")
        seen = set()
        for entry in configs:
            if not isinstance(entry, dict) or set(entry) != {"number", "name", "matrix"}:
                raise ValueError("Each configuration needs exactly number, name and matrix")
            number = entry["number"]
            if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                raise ValueError(f"Configuration numbers must be integers from 1, got {number!r}")
            if number in seen:
                raise ValueError(f"Duplicate configuration number {number}")
            seen.add(number)
            book.configs.append(Config(number, _check_name(entry["name"]), matrix_to_mask(entry["matrix"])))
        highest = max(seen, default=0)
        next_number = data.get("next_number", highest + 1)
        if isinstance(next_number, bool) or not isinstance(next_number, int) or next_number <= highest:
            raise ValueError("next_number must be an integer above every configuration number")
        book.next_number = next_number
        return book

    def save(self, path) -> None:
        """Write atomically and keep the previous file as ``<name>.bak``."""
        path = Path(path)
        payload = json.dumps(self.to_dict(), indent=1, allow_nan=False) + "\n"
        temporary = path.with_name(path.name + ".tmp")
        with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(temporary, path)

    @classmethod
    def load(cls, path) -> "ConfigBook":
        with open(path, encoding="utf-8") as stream:
            return cls.from_dict(json.load(stream))
