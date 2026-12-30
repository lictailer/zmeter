"""The polar artificial channel: lines through a center (phase 2 U5; ADR 006,
section 16).

``along`` is the position on a line through the center, ``across`` the
distance from it, ``angle`` its direction: 0 degrees points to +x and the angle
grows counter-clockwise. With ``s`` the micrometers per volt of each output::

    x = center_x + (along * cos(angle) - across * sin(angle)) / s_x
    y = center_y + (along * sin(angle) + across * cos(angle)) / s_y

Writing ``along``, ``across`` or ``angle`` moves at once. The center is in the
units of the outputs. A new center moves nothing; the next of these writes
uses it, with the values the other two were set to last. In one scan point the
center is written first.

The center is set by hand (``center_x``, ``center_y``), or follows a device
that finds it, plus a fixed offset. Such a device has

* ``center_outputs()``: the full names of the two channels it moves, x first;
* ``center_point()``: the point its last run went to, in the units of those
  channels, or None while there is none.

Every run of it moves the outputs, so while the center follows a device the
values set last stay valid whatever moved an output since. (With a center set
by hand they are read back then, as in every artificial channel.)

Both must drive the same two outputs, also when Shift Compensation corrects
them: the compensated targets on both sides, or the raw channels on both.
Qt-free.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

import numpy as np

from .output_pair import ArtificialStateChanged, OutputPairChannel

ROLES = ("along", "across", "angle", "center_x", "center_y")
MOVER_ROLES = ROLES[:3]
STEPS_PER_RANGE = 100  # small steps for outputs that do not ramp together


class PolarChannel(OutputPairChannel):
    """``center_source(device)`` gives the device object that finds the center
    (see the module docstring) or None. ``compensated_target(output)`` gives
    the compensated channel of a raw output that an active Shift Compensation
    mapping corrects, else None."""

    type = "polar"
    _CONFIGURATION_STATE_ATTRIBUTES = (
        *OutputPairChannel._SHARED_STATE_ATTRIBUTES,
        "angle",
        "center",
        "um_per_volt",
        "follow_device",
        "follow_offset",
    )

    def __init__(
        self,
        write_channel: Callable[[float, str], None],
        read_channel: Callable[[str], float],
        *,
        center_source: Callable[[str], Any] | None = None,
        compensated_target: Callable[[str], str | None] | None = None,
        **callbacks,
    ):
        super().__init__(write_channel, read_channel, **callbacks)
        self._center_source = center_source or (lambda _device: None)
        self._compensated_target = compensated_target or (lambda _output: None)
        self.angle = 0.0
        self.center = (0.0, 0.0)
        self.um_per_volt: tuple[float, float] | None = None
        self.follow_device = ""
        self.follow_offset = (0.0, 0.0)
        self._centers_used: list[dict] = []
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
        scale = _pair(config.get("um_per_volt") or {}, None)
        if (scale[0] is None) != (scale[1] is None):
            raise ValueError("Give the um per volt of both outputs, or leave both blank (lengths in volts).")
        if 0.0 in scale:
            raise ValueError("The um per volt cannot be 0.")
        follow = config.get("follow") or {}
        device = str(follow.get("device") or "")
        self._check_followed(device, tuple(outputs))
        limits = config["original_channel_limits"]
        readbacks = config.get("readbacks") or {}

        self._install_outputs(
            outputs,
            [tuple(limits[axis]) for axis in "xy"],
            [str(readbacks.get(axis) or "") for axis in "xy"],
        )
        if device and not all(map(self.readback_of, outputs)):
            # Every run of the device moves the outputs, so the next move must
            # find out where they are to go there in small steps.
            raise ValueError(f"To follow '{device}', choose a readback for both output channels.")
        self.artificial_channels = names
        self.angle = _finite(config.get("angle", 0.0), "angle")
        self.center = _pair(config.get("center") or {}, 0.0)
        self.um_per_volt = None if scale[0] is None else scale
        self.follow_device = device
        self.follow_offset = _pair(follow.get("offset") or {}, 0.0)
        self._forget_commanded_values()
        self.state = self._make_state(None, None)
        if emit_signals:
            self.emit_configuration_state()

    def to_config(self) -> dict[str, Any]:
        """The configuration as JSON data, with the present angle and center."""
        scale = self.um_per_volt or (None, None)
        x, y = self.original_channels
        return {
            "type": self.type,
            **self._outputs_config(),
            "channels": dict(zip(ROLES, self.artificial_channels)),
            "angle": self.angle,
            "center": dict(zip("xy", self.center)),
            "um_per_volt": dict(zip("xy", scale)),
            "follow": {"device": self.follow_device, "offset": dict(zip("xy", self.follow_offset))},
            "formula": {
                "x": f"{x} = center_x + (along*cos(angle) - across*sin(angle)) / um_per_volt_x",
                "y": f"{y} = center_y + (along*sin(angle) + across*cos(angle)) / um_per_volt_y",
            },
        }

    def rename_channels(self, names) -> None:
        self.apply_config({**self.to_config(), "channels": dict(zip(ROLES, names))})

    def record(self) -> dict[str, Any]:
        """``to_config`` plus ``centers_used``, which this object fills while
        the scan runs: each center a move used, in order. ``center`` is the
        one the next write would use, null when a followed device has none
        yet."""
        self._centers_used = []
        center = dict(zip("xy", self.present_center() or (None, None)))
        return {**self.to_config(), "center": center, "centers_used": self._centers_used}

    # --- the center -----------------------------------------------------------

    def _check_followed(self, device: str, outputs: tuple[str, str]) -> None:
        """Raise when ``device`` cannot give the center for ``outputs``."""
        if not device:
            return
        source = self._center_source(device)
        if source is None:
            raise ValueError(f"The center cannot follow '{device}': there is no such autoposition device.")
        for output in outputs:
            compensated = self._compensated_target(output)
            if compensated:
                raise ValueError(
                    f"Shift Compensation corrects {output}. Use {compensated} as the output here "
                    f"and in '{device}'."
                )
        driven = tuple(source.center_outputs())
        if driven != outputs:
            raise ValueError(
                f"'{device}' moves {driven[0]} (x) and {driven[1]} (y), this channel {outputs[0]} (x) "
                f"and {outputs[1]} (y). To follow it, both must drive the same two outputs."
            )

    def _prepare_move(self) -> str:
        """Take the center the followed device found last."""
        if not self.follow_device:
            return ""
        try:
            self._check_followed(self.follow_device, self.original_channels)
        except ValueError as exc:
            return str(exc).rstrip(".")
        point = self._followed_point()
        if point is None:
            return f"'{self.follow_device}' has found no center yet; run it first"
        self.center = point
        return ""

    def _keeps_targets(self) -> bool:
        return bool(self.follow_device) and not self._commanded_is_reading

    def _followed_point(self) -> tuple[float, float] | None:
        source = self._center_source(self.follow_device)
        point = None if source is None else source.center_point()
        if point is None or not all(math.isfinite(value) for value in point):
            return None
        return tuple(float(value) + offset for value, offset in zip(point, self.follow_offset))

    def present_center(self) -> tuple[float, float] | None:
        """The center the next write uses, None when there is none yet."""
        return self._followed_point() if self.follow_device else self.center

    # --- scan channels ----------------------------------------------------------

    @property
    def movers(self) -> tuple[str, ...]:
        return self.artificial_channels[:3]

    @property
    def settings_channels(self) -> tuple[str, ...]:
        return self.artificial_channels[3:]

    @property
    def waits_for(self) -> tuple[str, ...]:
        # An autoposition run in the same scan point comes first.
        return (f"{self.follow_device}_x",) if self.follow_device else ()

    @property
    def previewable(self) -> bool:
        return not self.follow_device

    def _set_channel(self, channel_name, value, is_scan_write, ctx) -> dict[str, Any]:
        if channel_name not in self.settings_channels:
            return super()._set_channel(channel_name, value, is_scan_write, ctx)
        if self.follow_device:
            return self._refuse(f"the center follows '{self.follow_device}'")
        if not math.isfinite(value):
            return self._refuse("the center must be a finite number")
        axis = self.settings_channels.index(channel_name)
        self.center = tuple(value if index == axis else old for index, old in enumerate(self.center))
        # The outputs stay; their distance to the center is another one now.
        self.state = {**self.state, **self._state_details()}
        self.events.publish(ArtificialStateChanged(self.state))
        return {"skipped": False, "state": dict(self.state)}

    def read_channel_value(self, channel_name: str, ctx=None) -> float:
        if channel_name in self.settings_channels:
            center = self.present_center()
            return math.nan if center is None else center[self.settings_channels.index(channel_name)]
        if channel_name == self.movers[2]:
            return self.angle
        self._refresh_center()
        return super().read_channel_value(channel_name, ctx)

    def read_all_channel_values(self, *, adopt: bool = True) -> dict[str, Any]:
        self._refresh_center()
        return super().read_all_channel_values(adopt=adopt)

    def _refresh_center(self) -> None:
        """Lengths are read relative to the center the next write uses."""
        if self.follow_device and not self.moving:
            self.center = self._followed_point() or self.center

    # --- the map ------------------------------------------------------------------

    def _to_outputs(self, values: dict[str, float]) -> tuple[float, float]:
        along, across, angle = (values[name] for name in self.movers)
        cos, sin = _direction(angle)
        scale_x, scale_y = self.um_per_volt or (1.0, 1.0)
        return (
            self.center[0] + (along * cos - across * sin) / scale_x,
            self.center[1] + (along * sin + across * cos) / scale_y,
        )

    def _from_outputs(self, outputs: tuple[float, float] | None) -> dict[str, float | None]:
        if outputs is None:
            return dict(zip(self.movers, (None, None, self.angle)))
        cos, sin = _direction(self.angle)
        scale_x, scale_y = self.um_per_volt or (1.0, 1.0)
        length_x = (outputs[0] - self.center[0]) * scale_x
        length_y = (outputs[1] - self.center[1]) * scale_y
        along = length_x * cos + length_y * sin
        across = length_y * cos - length_x * sin
        return dict(zip(self.movers, (along, across, self.angle)))

    def _preview_outputs(self, values: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        along, across, angle = (values[name] for name in self.movers)
        radians = np.deg2rad(angle)
        cos, sin = np.cos(radians), np.sin(radians)
        scale_x, scale_y = self.um_per_volt or (1.0, 1.0)
        return (
            self.center[0] + (along * cos - across * sin) / scale_x,
            self.center[1] + (along * sin + across * cos) / scale_y,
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
        used = self._centers_used
        if not used or (used[-1]["x"], used[-1]["y"]) != self.center:
            used.append(
                {
                    "x": self.center[0],
                    "y": self.center[1],
                    "since": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def _state_details(self) -> dict[str, Any]:
        center = self.present_center() or ("Unknown", "Unknown")
        return dict(zip(self.settings_channels, center))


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


def _pair(values: dict, default) -> tuple:
    """``(x, y)`` of a JSON object; a missing or null value is ``default``."""
    return tuple(
        default if values.get(axis) is None else _finite(values[axis], f"{axis} value") for axis in "xy"
    )
