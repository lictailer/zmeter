"""Save the artificial channels and the Shift Compensation mappings of a
session in the config folder, and load them at the next start (experience
update part 3, item 4.1).

``shift_compensation_set.json`` is a file of the Shift Compensation window's
**Save set**. ``artificial_channels.json`` lists every artificial channel with
its name; each one holds what the window's **Save Config** writes. Nothing is
sent to a device. Qt-free.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..atomic_file import write_text
from .catalog import full_channels
from .providers import HISTORY
from .shift_compensation.logic import now_text
from .shift_compensation.persistence import mappings_from_set_payload, save_set

ARTIFICIAL_FILE = "artificial_channels.json"
ARTIFICIAL_FORMAT = "zmeter.artificial_channels"
ARTIFICIAL_VERSION = 1
COMPENSATION_FILE = "shift_compensation_set.json"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def save_channels(channels, folder: str | os.PathLike) -> str:
    """Write both files; one phrase that says what they hold."""
    folder = Path(folder)
    mappings = channels.compensation.mappings()
    save_set(folder / COMPENSATION_FILE, mappings)
    items = channels.artificial.to_config()
    payload = {
        "format": ARTIFICIAL_FORMAT,
        "version": ARTIFICIAL_VERSION,
        "saved_at": now_text(),
        "artificial_channels": items,
    }
    write_text(folder / ARTIFICIAL_FILE, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return f"{_count(len(items), 'artificial channel')}, {_count(len(mappings), 'Shift Compensation mapping')}"


def load_channels(channels, folder: str | os.PathLike) -> tuple[list[str], list[str]]:
    """Install the saved mappings and artificial channels: what was loaded and
    what went wrong, one phrase or sentence each. A missing file is neither.

    Nothing is left out because a channel is missing: such a mapping loads
    inactive and such an artificial channel is refused when it is used, and
    both work again when the channel is back. So the next save keeps them."""
    folder = Path(folder)
    loaded, problems = [], []
    # An artificial channel may move a compensated channel: mappings first.
    for name, load in ((COMPENSATION_FILE, _load_compensation), (ARTIFICIAL_FILE, _load_artificial)):
        path = folder / name
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            found = load(channels, payload, problems)
            if found:
                loaded.append(f"{found} (saved {str(payload.get('saved_at', '?'))[:10]})")
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 - a file never stops the start
            problems.append(f"{path} was not loaded: {exc}")
    return loaded, problems


def _load_compensation(channels, payload, problems: list[str]) -> str:
    mappings = mappings_from_set_payload(payload)
    problems.extend(channels.change_compensation(lambda: channels.compensation.load_mappings(mappings)))
    if not mappings:
        return ""
    active = sum(mapping.active for mapping in channels.compensation.mappings())
    return f"{_count(len(mappings), 'Shift Compensation mapping')}, {active} active"


def _load_artificial(channels, payload, problems: list[str]) -> str:
    if payload.get("format") != ARTIFICIAL_FORMAT or payload.get("version") != ARTIFICIAL_VERSION:
        raise ValueError(f"not a list of artificial channels (version {payload.get('version')!r})")
    items = payload["artificial_channels"]
    channels.change_artificial(lambda: channels.artificial.load_config(items))
    outputs = full_channels(channels.control_channels())
    readbacks = full_channels(channels.readout_channels()) | {HISTORY, ""}
    for entry in channels.artificial.entries:
        config = entry.channel.to_config()
        missing = {name for name in entry.channel.original_channels if name not in outputs}
        missing |= {name for name in config["readbacks"].values() if name not in readbacks}
        if missing and not channels.artificial.is_default(entry):
            problems.append(
                f"The artificial channel '{entry.name}' cannot be used: {', '.join(sorted(missing))} "
                "is not available."
            )
    return _count(len(items), "artificial channel") if items else ""
