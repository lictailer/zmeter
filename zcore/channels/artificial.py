"""The linear artificial channel, for example ``n`` and ``E`` over two gate
voltages (ADR 006, section 7; phase 2 PR 14).

The two artificial channels are an affine map of the two original channels,
given by three coordinate pairs. Another center (the original values where both
are 0) moves the three pairs along, so they always describe the map in use.
Everything around the map (limits, readbacks,
moves, the channel service) is in ``output_pair.py``. Qt-free.
"""

import math
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import numpy as np

from .output_pair import (  # the names other modules import from here
    ARTIFICIAL_DEVICE,
    ArtificialCenterChanged,
    ArtificialChannel,
    ArtificialStateChanged,
    ArtificialTargetChanged,
    OutputPairChannel,
    artificial_provider,
)

__all__ = [
    "ARTIFICIAL_DEVICE",
    "ArtificialCenterChanged",
    "ArtificialChannel",
    "ArtificialChannelPair",
    "ArtificialStateChanged",
    "ArtificialTargetChanged",
    "artificial_provider",
]


class ArtificialChannelPair(OutputPairChannel):
    """Two artificial channels computed from two original channels."""

    type = "linear"

    DEFAULT_ORIGINAL_CHANNEL_X_NAME = "nidaq_0_AO0"
    DEFAULT_ORIGINAL_CHANNEL_Y_NAME = "nidaq_0_AO1"
    DEFAULT_ARTIFICIAL_CHANNEL_X_NAME = "n"
    DEFAULT_ARTIFICIAL_CHANNEL_Y_NAME = "E"

    # Three one-to-one coordinate pairs: ((original_x, original_y), (artificial_x, artificial_y))
    default_coordinate_pairs = (
        ((0.0, 0.0), (0.0, 0.0)),
        ((1.0, 0.0), (1.0, 1.0)),
        ((0.0, 1.0), (1.0, -1.0)),
    )
    _CONFIGURATION_STATE_ATTRIBUTES = (
        *OutputPairChannel._SHARED_STATE_ATTRIBUTES,
        "original_channel_x_name",
        "original_channel_y_name",
        "artificial_channel_x_name",
        "artificial_channel_y_name",
        "artificial_channel_limits",
        "coordinate_pairs",
        "_original_to_artificial_matrix",
        "_artificial_to_original_matrix",
        "equations",
        "inverse_equations",
    )

    def __init__(
        self,
        write_channel: Callable[[float, str], None],
        read_channel: Callable[[str], float],
        original_channel_x_name: str = DEFAULT_ORIGINAL_CHANNEL_X_NAME,
        original_channel_y_name: str = DEFAULT_ORIGINAL_CHANNEL_Y_NAME,
        artificial_channel_x_name: str = DEFAULT_ARTIFICIAL_CHANNEL_X_NAME,
        artificial_channel_y_name: str = DEFAULT_ARTIFICIAL_CHANNEL_Y_NAME,
        coordinate_pairs: tuple | None = None,
        original_channel_x_limits: tuple[float, float] = (-10.0, 10.0),
        original_channel_y_limits: tuple[float, float] = (-10.0, 10.0),
        **callbacks,
    ):
        super().__init__(write_channel, read_channel, **callbacks)
        self.apply_configuration(
            original_channel_x_name,
            original_channel_y_name,
            artificial_channel_x_name,
            artificial_channel_y_name,
            self.default_coordinate_pairs if coordinate_pairs is None else coordinate_pairs,
            original_channel_x_limits,
            original_channel_y_limits,
            emit_signals=False,
        )

    def apply_configuration(
        self,
        original_channel_x_name: str,
        original_channel_y_name: str,
        artificial_channel_x_name: str,
        artificial_channel_y_name: str,
        coordinate_pairs: tuple[
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
        ],
        original_channel_x_limits: tuple[float, float],
        original_channel_y_limits: tuple[float, float],
        *,
        original_channel_x_readback: str = "",
        original_channel_y_readback: str = "",
        ramp: dict[str, bool] | None = None,
        ramp_steps: dict[str, float] | None = None,
        center: tuple[float, float] | None = None,
        emit_signals: bool = True,
    ) -> dict[str, Any]:
        """Install a configuration; nothing is read or written. A readback ""
        is the default one of its channel. ``ramp``, ``ramp_steps``: see
        ``_install_outputs``. ``center``: see
        ``construct_coordinate_relation``."""
        self.original_channel_x_name = original_channel_x_name
        self.original_channel_y_name = original_channel_y_name
        self.artificial_channel_x_name = artificial_channel_x_name
        self.artificial_channel_y_name = artificial_channel_y_name
        self.artificial_channels = (artificial_channel_x_name, artificial_channel_y_name)
        self._install_outputs(
            (original_channel_x_name, original_channel_y_name),
            (original_channel_x_limits, original_channel_y_limits),
            (original_channel_x_readback, original_channel_y_readback),
            ramp,
            ramp_steps,
        )
        self.construct_coordinate_relation(coordinate_pairs, center)
        self._forget_commanded_values()
        self.state = self._make_state(None, None)
        if emit_signals:
            self.emit_configuration_state(
                target_values={
                    self.artificial_channel_x_name: "Unknown",
                    self.artificial_channel_y_name: "Unknown",
                }
            )
        return dict(self.state)

    def rename_channels(self, names) -> None:
        """Other names for the artificial channels; the rest stays."""
        config = self.to_config()
        config["artificial_channels"] = dict(zip("xy", names))
        self.apply_config(config)

    def to_config(self) -> dict[str, Any]:
        """The configuration as JSON data: the config file of the window, and
        the record of a scan file."""

        def pair(values):
            return [float(values[0]), float(values[1])]

        return {
            "type": self.type,
            **self._outputs_config(),
            "artificial_channels": dict(zip("xy", self.artificial_channels)),
            "coordinate_pairs": [
                [pair(original), pair(artificial)] for original, artificial in self.coordinate_pairs
            ],
            "center": dict(zip("xy", self.center)),
            "artificial_channel_limits": {
                axis: pair(self.artificial_channel_limits[name])
                for axis, name in zip("xy", self.artificial_channels)
            },
            "equations": {
                "forward_x": self.equations[self.artificial_channel_x_name],
                "forward_y": self.equations[self.artificial_channel_y_name],
                "inverse_x": self.inverse_equations[self.original_channel_x_name],
                "inverse_y": self.inverse_equations[self.original_channel_y_name],
            },
        }

    def apply_config(self, config: dict[str, Any], *, emit_signals: bool = False) -> None:
        """Install ``to_config`` data. Files saved before phase 2 U2 have no
        readbacks (the default ones are used), before U4 no type, before U8
        no center (it follows from the pairs)."""
        original, artificial = config["original_channels"], config["artificial_channels"]
        limits = config["original_channel_limits"]
        readbacks = config.get("readbacks") or {}
        pairs, center = config["coordinate_pairs"], config.get("center")
        if len(pairs) != 3:
            raise ValueError("coordinate_pairs must contain exactly 3 pairs.")
        self.apply_configuration(
            str(original["x"]),
            str(original["y"]),
            str(artificial["x"]),
            str(artificial["y"]),
            tuple(tuple((float(x), float(y)) for x, y in pair) for pair in pairs),
            tuple(limits["x"]),
            tuple(limits["y"]),
            original_channel_x_readback=str(readbacks.get("x") or ""),
            original_channel_y_readback=str(readbacks.get("y") or ""),
            ramp=config.get("ramp"),
            ramp_steps=config.get("ramp_steps"),
            center=None if center is None else (float(center["x"]), float(center["y"])),
            emit_signals=emit_signals,
        )

    def construct_coordinate_relation(
        self,
        coordinate_pairs: tuple[
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
        ],
        center: tuple[float, float] | None = None,
    ) -> dict[str, str]:
        """
        Build an affine original->artificial relation from three one-to-one pairs.

        coordinate_pairs format:
            (
                ((original_x1, original_y1), (artificial_x1, artificial_y1)),
                ((original_x2, original_y2), (artificial_x2, artificial_y2)),
                ((original_x3, original_y3), (artificial_x3, artificial_y3)),
            )

        The pairs give the center. A saved ``center`` is that of the pairs
        without the rounding of this calculation, so it is used when it agrees.
        """
        if len(coordinate_pairs) != 3:
            raise ValueError(
                "construct_coordinate_relation expects exactly 3 coordinate pairs."
            )
        self.coordinate_pairs = tuple(coordinate_pairs)

        original_points = np.asarray([pair[0] for pair in coordinate_pairs], dtype=float)
        artificial_points = np.asarray([pair[1] for pair in coordinate_pairs], dtype=float)

        if original_points.shape != (3, 2) or artificial_points.shape != (3, 2):
            raise ValueError(
                "Each coordinate pair must be ((original_x, original_y), (artificial_x, artificial_y))."
            )

        design = np.column_stack((original_points, np.ones(3, dtype=float)))
        try:
            artificial_x_coeff = np.linalg.solve(design, artificial_points[:, 0])
            artificial_y_coeff = np.linalg.solve(design, artificial_points[:, 1])
        except np.linalg.LinAlgError as exc:
            raise ValueError(
                "Cannot construct relation: original reference points must be non-collinear."
            ) from exc

        self._original_to_artificial_matrix = np.array(
            [
                [artificial_x_coeff[0], artificial_x_coeff[1]],
                [artificial_y_coeff[0], artificial_y_coeff[1]],
            ],
            dtype=float,
        )
        det = float(np.linalg.det(self._original_to_artificial_matrix))
        if np.isclose(det, 0.0):
            raise ValueError(
                "Constructed original->artificial transform is singular; cannot invert."
            )

        self._artificial_to_original_matrix = np.linalg.inv(
            self._original_to_artificial_matrix
        )
        found = -self._artificial_to_original_matrix @ [artificial_x_coeff[2], artificial_y_coeff[2]]
        if center is None or not np.allclose(found, center, rtol=0.0, atol=1e-9):
            center = tuple(float(value) + 0.0 for value in found)  # no -0.0
        self.center = center
        self._update_equations()
        self._update_artificial_limits()
        return dict(self.equations)

    def place_center(self, center: tuple[float, float]) -> None:
        shift = [new - old for new, old in zip(center, self.center)]
        self.coordinate_pairs = tuple(
            (tuple(value + step for value, step in zip(original, shift)), artificial)
            for original, artificial in self.coordinate_pairs
        )
        self.center = center
        self._update_equations()
        self._update_artificial_limits()

    def _update_equations(self) -> None:
        offset = -self._original_to_artificial_matrix @ self.center + 0.0
        self.equations = {
            self.artificial_channel_x_name: self._format_linear_equation(
                lhs_name=self.artificial_channel_x_name,
                rhs_x_name=self.original_channel_x_name,
                rhs_y_name=self.original_channel_y_name,
                rhs_x_coeff=self._original_to_artificial_matrix[0, 0],
                rhs_y_coeff=self._original_to_artificial_matrix[0, 1],
                bias=offset[0],
            ),
            self.artificial_channel_y_name: self._format_linear_equation(
                lhs_name=self.artificial_channel_y_name,
                rhs_x_name=self.original_channel_x_name,
                rhs_y_name=self.original_channel_y_name,
                rhs_x_coeff=self._original_to_artificial_matrix[1, 0],
                rhs_y_coeff=self._original_to_artificial_matrix[1, 1],
                bias=offset[1],
            ),
        }

        self.inverse_equations = {
            self.original_channel_x_name: self._format_linear_equation(
                lhs_name=self.original_channel_x_name,
                rhs_x_name=self.artificial_channel_x_name,
                rhs_y_name=self.artificial_channel_y_name,
                rhs_x_coeff=self._artificial_to_original_matrix[0, 0],
                rhs_y_coeff=self._artificial_to_original_matrix[0, 1],
                bias=self.center[0],
            ),
            self.original_channel_y_name: self._format_linear_equation(
                lhs_name=self.original_channel_y_name,
                rhs_x_name=self.artificial_channel_x_name,
                rhs_y_name=self.artificial_channel_y_name,
                rhs_x_coeff=self._artificial_to_original_matrix[1, 0],
                rhs_y_coeff=self._artificial_to_original_matrix[1, 1],
                bias=self.center[1],
            ),
        }

    def set_artificial_channel_values(self, x: float, y: float) -> dict[str, Any]:
        """Move both artificial channels (the Set button of the window)."""
        return self.move(dict(zip(self.artificial_channels, (x, y))))

    # --- the map, for ``OutputPairChannel`` -----------------------------------

    def _to_outputs(self, values: dict[str, float]) -> tuple[float, float]:
        return self._artificial_to_original_coordinate(*(values[name] for name in self.artificial_channels))

    def _from_outputs(self, outputs: tuple[float, float] | None) -> dict[str, float | None]:
        values = (None, None) if outputs is None else self._original_to_artificial_coordinate(*outputs)
        return dict(zip(self.artificial_channels, values))

    def _preview_outputs(self, values: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        x, y = (values[name] for name in self.artificial_channels)
        return tuple(
            center + from_x * x + from_y * y
            for center, (from_x, from_y) in zip(self.center, self._artificial_to_original_matrix)
        )

    def _steps(self, target: dict[str, float], outputs: tuple[float, float]):
        names = self.artificial_channels
        present = self._present_outputs
        start = tuple(self._commanded_artificial_values[name] for name in names)
        found = self._commanded_is_reading
        if not np.allclose(self._artificial_to_original_coordinate(*start), present, rtol=0.0, atol=1e-9):
            # An autoposition run moved the outputs and the center.
            start, found = self._original_to_artificial_coordinate(*present), True
        goal = tuple(target[name] for name in names)
        waypoints = self._build_artificial_ramp_waypoints(*start, *goal, *self._compute_artificial_step_sizes())
        if found:
            # A reading is not written back, it may carry noise.
            waypoints = waypoints[1:] or [goal]
        found_outside = found and not self._is_original_coordinate_within_limits(*present)
        steps = [
            (dict(zip(names, point)), self._artificial_to_original_coordinate(*point)) for point in waypoints
        ]
        return steps, found_outside

    def _state_details(self) -> dict[str, Any]:
        return {"equations": dict(self.equations), "inverse_equations": dict(self.inverse_equations)}

    def _artificial_to_original_coordinate(
        self, artificial_channel_x_value: float, artificial_channel_y_value: float
    ) -> tuple[float, float]:
        artificial_vec = np.array(
            [artificial_channel_x_value, artificial_channel_y_value], dtype=float
        )
        original_vec = self._artificial_to_original_matrix @ artificial_vec + self.center
        return float(original_vec[0]), float(original_vec[1])

    def _original_to_artificial_coordinate(
        self, original_channel_x_value: float, original_channel_y_value: float
    ) -> tuple[float, float]:
        original_vec = np.array(
            [original_channel_x_value, original_channel_y_value], dtype=float
        )
        artificial_vec = self._original_to_artificial_matrix @ (original_vec - self.center)
        return float(artificial_vec[0]), float(artificial_vec[1])

    def _format_linear_equation(
        self,
        lhs_name: str,
        rhs_x_name: str,
        rhs_y_name: str,
        rhs_x_coeff: float,
        rhs_y_coeff: float,
        bias: float,
    ) -> str:
        return (
            f"{lhs_name}="
            f"{rhs_x_coeff:.9g}*{rhs_x_name}"
            f"+{rhs_y_coeff:.9g}*{rhs_y_name}"
            f"+{bias:.9g}"
        )

    def _compute_artificial_step_sizes(self) -> tuple[float, float]:
        ax_low, ax_high = self.artificial_channel_limits[self.artificial_channel_x_name]
        ay_low, ay_high = self.artificial_channel_limits[self.artificial_channel_y_name]
        steps = 100.0 / self.ramp_step_percent
        step_x = self._ceil_to_one_significant_digit(max(0.0, ax_high - ax_low) / steps)
        step_y = self._ceil_to_one_significant_digit(max(0.0, ay_high - ay_low) / steps)
        return step_x, step_y

    def _build_artificial_ramp_waypoints(
        self,
        start_x: float,
        start_y: float,
        target_x: float,
        target_y: float,
        step_x: float,
        step_y: float,
    ) -> list[tuple[float, float]]:
        delta_x = target_x - start_x
        delta_y = target_y - start_y

        intervals_x = self._calculate_interval_count(delta_x, step_x)
        intervals_y = self._calculate_interval_count(delta_y, step_y)
        master_intervals = max(intervals_x, intervals_y)
        if master_intervals == 0:
            return [(start_x, start_y)]

        x_is_master = intervals_x >= intervals_y
        decimals_x = self._count_decimal_places(step_x)
        decimals_y = self._count_decimal_places(step_y)

        waypoints = [(start_x, start_y)]
        for step_index in range(1, master_intervals):
            if x_is_master:
                ax_value = self._axis_value_from_step(
                    start=start_x,
                    target=target_x,
                    step_size=step_x,
                    step_index=step_index,
                    total_steps=master_intervals,
                )
                progress = 0.0
                if not np.isclose(delta_x, 0.0):
                    progress = (ax_value - start_x) / delta_x
                ay_value = start_y + delta_y * progress
            else:
                ay_value = self._axis_value_from_step(
                    start=start_y,
                    target=target_y,
                    step_size=step_y,
                    step_index=step_index,
                    total_steps=master_intervals,
                )
                progress = 0.0
                if not np.isclose(delta_y, 0.0):
                    progress = (ay_value - start_y) / delta_y
                ax_value = start_x + delta_x * progress

            ax_value = self._round_to_decimal_places(ax_value, decimals_x)
            ay_value = self._round_to_decimal_places(ay_value, decimals_y)
            waypoints.append((ax_value, ay_value))

        waypoints.append((target_x, target_y))
        return waypoints

    def _axis_value_from_step(
        self,
        start: float,
        target: float,
        step_size: float,
        step_index: int,
        total_steps: int,
    ) -> float:
        delta = target - start
        if np.isclose(delta, 0.0):
            return start

        if step_size <= 0:
            return start + delta * (step_index / float(total_steps))

        direction = 1.0 if delta > 0 else -1.0
        return start + direction * step_size * float(step_index)

    def _calculate_interval_count(self, delta: float, step_size: float) -> int:
        distance = abs(float(delta))
        if np.isclose(distance, 0.0):
            return 0
        if step_size <= 0:
            return 1
        return max(1, int(math.floor((distance / step_size) + 1e-12)))

    @staticmethod
    def _count_decimal_places(value: float) -> int:
        if value <= 0:
            return 6
        text = f"{float(value):.12f}".rstrip("0").rstrip(".")
        if "." not in text:
            return 0
        return len(text.split(".")[1])

    @staticmethod
    def _round_to_decimal_places(value: float, decimal_places: int) -> float:
        quantum = Decimal(1).scaleb(-decimal_places)
        return float(Decimal(str(float(value))).quantize(quantum, rounding=ROUND_HALF_UP))

    @staticmethod
    def _ceil_to_one_significant_digit(value: float) -> float:
        value = abs(float(value))
        if np.isclose(value, 0.0):
            return 0.0
        exponent = math.floor(math.log10(value))
        base = 10 ** exponent
        return math.ceil(value / base) * base

    def _update_artificial_limits(self) -> None:
        x_low, x_high = self.original_channel_limits[self.original_channel_x_name]
        y_low, y_high = self.original_channel_limits[self.original_channel_y_name]

        corner_originals = (
            (x_low, y_low),
            (x_low, y_high),
            (x_high, y_low),
            (x_high, y_high),
        )

        mapped_artificial = [
            self._original_to_artificial_coordinate(x, y) for x, y in corner_originals
        ]

        artificial_x_values = [xy[0] for xy in mapped_artificial]
        artificial_y_values = [xy[1] for xy in mapped_artificial]

        self.artificial_channel_limits = {
            self.artificial_channel_x_name: (
                float(min(artificial_x_values)),
                float(max(artificial_x_values)),
            ),
            self.artificial_channel_y_name: (
                float(min(artificial_y_values)),
                float(max(artificial_y_values)),
            ),
        }
