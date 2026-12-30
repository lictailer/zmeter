"""The small form of a scan without data (phase 2 U7, ``format_version`` 3).

Scan setting files and the scans of a saved queue are recipes: they hold what
the operator chose and leave out what ZMeter calculates from it. Compared with
the scan dictionary of the program (and with finished data files, which stay
at format 2) a recipe has no

* ``destinations`` of a setter and of its ``linear_setting``, and no ``span``;
* ``explicit_setting`` of a linear sweep;
* ``setting_array`` of a level;
* ``data`` and ``scan_log``.

``pack_recipe`` leaves them out, ``unpack_recipe`` puts them back. Qt-free.
"""

from __future__ import annotations

import math

import numpy as np

from .brakets import Brakets

# A count above this is a typing error; its list would fill the memory.
MAX_POINTS = 10_000_000
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def pack_recipe(payload: dict) -> dict:
    """The recipe of a scan dictionary, which is not changed."""
    recipe = {key: value for key, value in payload.items() if key not in ("data", "scan_log")}
    recipe["levels"] = {name: _pack_level(level) for name, level in payload["levels"].items()}
    return recipe


def _pack_level(level: dict) -> dict:
    packed = {key: value for key, value in level.items() if key != "setting_array"}
    packed["setters"] = {name: _pack_setter(setter) for name, setter in level["setters"].items()}
    return packed


def _pack_setter(setter: dict) -> dict:
    explicit = bool(setter["explicit"])  # a Qt check box stores 2
    left_out = ("destinations",) if explicit else ("destinations", "explicit_setting")
    packed = {key: value for key, value in setter.items() if key not in left_out}
    packed["explicit"] = explicit
    packed["linear_setting"] = {
        key: value
        for key, value in setter["linear_setting"].items()
        if key not in ("destinations", "span")
    }
    return packed


def unpack_recipe(info: dict) -> list[str]:
    """Complete a scan dictionary without data, of any format version, in
    place. Returns a sentence for each linear sweep whose values disagreed:
    start, end and points win.

    Something that is missing or of the wrong kind stays as it is;
    ``scan_messages.scan_file_problem`` reports it.
    """
    notes = []
    info.setdefault("data", {})
    info.setdefault("scan_log", [])
    levels = info.get("levels")
    for level_name, level in levels.items() if isinstance(levels, dict) else ():
        setters = level.get("setters") if isinstance(level, dict) else None
        if not isinstance(setters, dict):
            continue
        for letter, setter in zip(LETTERS, setters.values()):
            wrong = _complete_setter(setter)
            if wrong:
                notes.append(
                    f"{level_name} setter {letter} ({setter.get('channel')}): {' and '.join(wrong)} "
                    "did not fit start, end and points. Start, end and points are used."
                )
        _complete_level(level, setters)
    return notes


def _complete_setter(setter) -> list[str]:
    """Add what a recipe leaves out; the names of the values that disagreed."""
    linear = setter.get("linear_setting") if isinstance(setter, dict) else None
    if not isinstance(linear, dict):
        return []
    start, end, points = (linear.get(key) for key in ("start", "end", "points"))
    if not (_is_number(start) and _is_number(end) and _is_count(points)):
        return []
    span = end - start
    scale = max(abs(start), abs(end))
    scale = scale if math.isfinite(scale) else 0.0
    wrong = []
    for key, value in (
        ("step", span / (points - 1) if points > 1 else 0),
        ("mid", (start + end) / 2),
        ("span", span),
    ):
        stored = linear.get(key)
        if not _is_number(stored):
            linear[key] = value
        elif not _agree(key, stored, value, scale) and not (key == "step" and points == 1):
            linear[key] = value
            wrong.append(key)
    destinations = np.linspace(start, end, points).tolist()
    if not setter.get("explicit"):
        # Not setter["destinations"]: older files may hold another sweep there.
        stored = linear.get("destinations")
        if isinstance(stored, list) and not _same_points(stored, destinations, scale):
            wrong.append("the list of points")
        setter.setdefault("explicit_setting", [start, end])
        setter["destinations"] = list(destinations)
        linear["destinations"] = destinations
        return wrong
    linear["destinations"] = destinations
    setter["destinations"] = list(setter.get("explicit_setting") or [])
    return []  # the linear values are not in use


def _complete_level(level: dict, setters: dict) -> None:
    method = level.get("setting_method")
    points = [setter.get("destinations") if isinstance(setter, dict) else None for setter in setters.values()]
    if not isinstance(method, str) or None in points:
        return
    try:
        level["setting_array"] = Brakets(
            method, dict(zip(LETTERS, points)), personalized_input=bool(method)
        ).output.tolist()
    except (ValueError, IndexError, TypeError):  # the scan start names the reason
        level.setdefault("setting_array", [[] for _setter in setters])


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_POINTS


def _agree(key, stored, value, scale) -> bool:
    if not math.isfinite(value):
        return True
    if key == "step":  # its sign follows from start and end
        stored, value = abs(stored), abs(value)
    return abs(stored - value) <= 1e-6 * abs(value) + 1e-12 * scale


def _same_points(stored, points, scale) -> bool:
    if len(stored) != len(points):
        return False
    try:
        return bool(np.allclose(stored, points, rtol=1e-6, atol=1e-9 * scale, equal_nan=True))
    except (TypeError, ValueError):
        return False
