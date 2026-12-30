"""The polar artificial channel: lines through a center (phase 2 U5 and U8;
ADR 006, section 16).

``along`` is the position on a line through the center, ``across`` the
distance from it, ``angle`` its direction: 0 degrees points to +x and the angle
grows counter-clockwise. The lengths are in the units of the outputs::

    x = center_x + along * cos(angle) - across * sin(angle)
    y = center_y + along * sin(angle) + across * cos(angle)

Writing ``along``, ``across`` or ``angle`` moves at once. The center is set by
hand, by a scan (``center_x``, ``center_y``) or by autoposition. A new center
moves nothing; the next of these writes uses it, with the values the other two
were set to last. In one scan point the center is written first. Qt-free.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np

from .output_pair import ArtificialCenterChanged, ArtificialStateChanged, OutputPairChannel

ROLES = ("along", "across", "angle", "center_x", "center_y")
MOVER_ROLES = ROLES[:3]
STEPS_PER_RANGE = 100  # small steps for outputs that do not ramp together


class PolarChannel(OutputPairChannel):
    """See the module docstring."""

    type = "polar"
    _CONFIGURATION_STATE_ATTRIBUTES = (
        *OutputPairChannel._SHARED_STATE_ATTRIBUTES,
        "angle",
    )

    def __init__(
        self,
        write_channel: Callable[[float, str], None],
        read_channel: Callable[[str], float],
        **callbacks,
    ):
        super().__init__(write_channel, read_channel, **callbacks)
        self.angle = 0.0
        self.apply_config(
            {
                "original_channels": {"x": "nidaq_0_AO0", "y": "nidaq_0_AO1"},
                "original_channel_limits": {"x": [-1.0, 1.0], "y": [-1.0, 1.0]},
            }
        )

    # --- configuration ------------------------------------------------------

    def apply_config(self, config: dict[str, Any], *, emit_signals: bool = False) -> None:
        """Install ``to_config`` data; missing settings get their defaults.
        Nothing is read or written. Raises ``ValueError`` with the reason when
        the settings cannot work."""
        outputs = [str(config["original_channels"][axis]) for axis in "xy"]
        if outputs[0] == outputs[1]:
            raise ValueError("The two output channels must be different.")
        names = {role: role for role in ROLES} | dict(config.get("channels") or {})
        names = tuple(str(names[role]).strip() for role in ROLES)
        if len(set(names)) < len(names) or "" in names:
            raise ValueError("The five channel names must be different and not empty.")
        limits = config["original_channel_limits"]
        readbacks = config.get("readbacks") or {}

        self._install_outputs(
            outputs,
            [tuple(limits[axis]) for axis in "xy"],
            [str(readbacks.get(axis) or "") for axis in "xy"],
        )
        self.artificial_channels = names
        self.angle = _finite(config.get("angle", 0.0), "angle")
        self.center = _center(config.get("center") or {})
        self._forget_commanded_values()
        self.state = self._make_state(None, None)
        if emit_signals:
            self.emit_configuration_state()

    def to_config(self) -> dict[str, Any]:
        """The configuration as JSON data, with the present angle and center."""
        x, y = self.original_channels
        return {
            "type": self.type,
            **self._outputs_config(),
            "channels": dict(zip(ROLES, self.artificial_channels)),
            "angle": self.angle,
            "center": dict(zip("xy", self.center)),
            "formula": {
                "x": f"{x} = center_x + along*cos(angle) - across*sin(angle)",
                "y": f"{y} = center_y + along*sin(angle) + across*cos(angle)",
            },
        }

    def rename_channels(self, names) -> None:
        self.apply_config({**self.to_config(), "channels": dict(zip(ROLES, names))})

    # --- scan channels ----------------------------------------------------------

    @property
    def movers(self) -> tuple[str, ...]:
        return self.artificial_channels[:3]

    @property
    def settings_channels(self) -> tuple[str, ...]:
        return self.artificial_channels[3:]

    def _set_channel(self, channel_name, value, is_scan_write, ctx) -> dict[str, Any]:
        if channel_name not in self.settings_channels:
            return super()._set_channel(channel_name, value, is_scan_write, ctx)
        if not math.isfinite(value):
            return self._refuse("the center must be a finite number")
        axis = self.settings_channels.index(channel_name)
        self.place_center(
            tuple(value if index == axis else old for index, old in enumerate(self.center))
        )
        # The outputs stay; their distance to the center is another one now.
        self.state = {**self.state, **self._state_details()}
        self.events.publish(ArtificialCenterChanged(self.center))
        self.events.publish(ArtificialStateChanged(self.state))
        return {"skipped": False, "state": dict(self.state)}

    def read_channel_value(self, channel_name: str, ctx=None) -> float:
        if channel_name in self.settings_channels:
            return self.center[self.settings_channels.index(channel_name)]
        if channel_name == self.movers[2]:
            return self.angle
        return super().read_channel_value(channel_name, ctx)

    # --- the map ------------------------------------------------------------------

    def _to_outputs(self, values: dict[str, float]) -> tuple[float, float]:
        along, across, angle = (values[name] for name in self.movers)
        cos, sin = _direction(angle)
        return (
            self.center[0] + along * cos - across * sin,
            self.center[1] + along * sin + across * cos,
        )

    def _from_outputs(self, outputs: tuple[float, float] | None) -> dict[str, float | None]:
        if outputs is None:
            return dict(zip(self.movers, (None, None, self.angle)))
        cos, sin = _direction(self.angle)
        length_x = outputs[0] - self.center[0]
        length_y = outputs[1] - self.center[1]
        along = length_x * cos + length_y * sin
        across = length_y * cos - length_x * sin
        return dict(zip(self.movers, (along, across, self.angle)))

    def _preview_outputs(self, values: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        along, across, angle = (values[name] for name in self.movers)
        radians = np.deg2rad(angle)
        cos, sin = np.cos(radians), np.sin(radians)
        return (
            self.center[0] + along * cos - across * sin,
            self.center[1] + along * sin + across * cos,
        )

    def _steps(self, target: dict[str, float], outputs: tuple[float, float]):
        """A straight line of the outputs in steps of 1/100 of their range."""
        start = self._present_outputs
        count = 1
        for name, here, there in zip(self.original_channels, start, outputs):
            low, high = self.original_channel_limits[name]
            if high > low:
                count = max(count, math.ceil(abs(there - here) * STEPS_PER_RANGE / (high - low) - 1e-9))
        steps = []
        for index in range(1, count):
            point = tuple(here + (there - here) * index / count for here, there in zip(start, outputs))
            steps.append((self._from_outputs(point), point))
        steps.append((dict(target), outputs))
        return steps, not self._is_original_coordinate_within_limits(*start)

    def _arrived(self, target: dict[str, float]) -> None:
        self.angle = target[self.movers[2]]
        super()._arrived(target)

    def _state_details(self) -> dict[str, Any]:
        return dict(zip(self.settings_channels, self.center))


def _direction(angle: float) -> tuple[float, float]:
    """``(cos, sin)`` of ``angle`` in degrees, exact at multiples of 90, so a
    line along one output leaves the other one where it is."""
    exact = {0.0: (1.0, 0.0), 90.0: (0.0, 1.0), 180.0: (-1.0, 0.0), 270.0: (0.0, -1.0)}
    found = exact.get(angle % 360.0)
    if found is not None:
        return found
    radians = math.radians(angle)
    return math.cos(radians), math.sin(radians)


def _finite(value, what: str) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"The {what} must be a finite number.")
    return value


def _center(values: dict) -> tuple[float, float]:
    """``(x, y)`` of a JSON object; a missing or null value is 0."""
    return tuple(_finite(values.get(axis) or 0.0, f"center {axis}") for axis in "xy")
