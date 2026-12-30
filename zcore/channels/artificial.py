"""The artificial channel (for example ``n`` and ``E`` over two gate
voltages) as a pair of virtual channels (ADR 006, section 7; phase 2 PR 14).

``ArtificialChannelPair`` is the logic that ``core/artificial_channel_logic.py``
held: the coordinate transform and the ramp are unchanged. Its three Qt
signals are now events on ``events`` (``ArtificialTargetChanged``,
``ArtificialStateChanged`` and ``zcore.events.LogEntry``); the Qt adapter in
``core`` re-emits them for the 2D window.

``artificial_provider`` publishes the channels of every pair of the session
(``artificial_set.py``) to the channel service. The pair writes its two original channels through the context of the
write (``VirtualContext``), so those writes pass the same checks as any other
write. The limits of the two original channels stay the pair's own limit.

Each original channel has a readback: ``HISTORY`` (the last value ZMeter set
on it) or a readout channel. Reading an artificial channel calculates it from
the readback of the two original channels. A write that changes one artificial
channel keeps the last target of the other one, so readback noise does not add
up during a sweep; that target is taken from the readback only when there is
none yet, or when something else moved an original channel since.

Two original channels that both declare a ramp move together at their own rates
(``ChannelService.ramp_together``, phase 2 U3). Any other pair is moved in the
small steps of ``_build_artificial_ramp_waypoints``.

Qt-free.
"""

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable

import numpy as np

from zcore.events import EventBus, LogEntry

from .ids import ChannelId
from .providers import HISTORY, HistoryUnknownError
from .results import REFUSED_BY, WriteResult
from .specs import ChannelSpec, Origin
from .virtual import VirtualContext, VirtualProvider

ARTIFICIAL_DEVICE = "artificial_channel"
# One reading of the two original channels serves both artificial channels of a
# scan point for this long.
SHARED_READING_AGE_S = 1.0


@dataclass(frozen=True)
class ArtificialTargetChanged:
    """A new target was requested: ``{artificial channel: value}``."""

    target: dict


@dataclass(frozen=True)
class ArtificialStateChanged:
    """The pair moved, or its configuration changed. ``state`` holds the
    values of the four channels and the equations."""

    state: dict


class ArtificialChannelPair:
    """Two artificial channels computed from two original channels.

    ``write_channel(value, name)`` and ``read_channel(name)`` reach the
    original channels for calls that carry no context (the buttons of the 2D
    window). ``readback(output, source)``, ``output_mark(output)`` and
    ``default_readback(output)`` are those of ``ChannelService`` and
    ``SessionChannels``; without them an original channel is its own readback.
    ``ramp_together(targets, should_stop=, on_step=)`` is that of
    ``ChannelService``; without it every move is made in small steps.

    One move runs at a time; another write waits for it. ``moving`` tells that
    one runs, ``stop()`` ends it.
    """

    type = "linear"

    RAMP_DIVISOR = 100
    RAMP_INTER_STEP_DELAY_S = 0.02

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
        "original_channel_x_name",
        "original_channel_y_name",
        "artificial_channel_x_name",
        "artificial_channel_y_name",
        "original_channels",
        "artificial_channels",
        "original_channel_limits",
        "artificial_channel_limits",
        "coordinate_pairs",
        "_original_to_artificial_matrix",
        "_original_to_artificial_offset",
        "_artificial_to_original_matrix",
        "equations",
        "inverse_equations",
        "_commanded_artificial_values",
        "_scan_target_artificial_values",
        "_commanded_is_reading",
        "_settled_marks",
        "original_channel_readbacks",
        "state",
    )

    def __init__(
        self,
        write_channel: Callable[[float, str], None],
        read_channel: Callable[[str], float],
        original_channel_x_name: str = DEFAULT_ORIGINAL_CHANNEL_X_NAME,
        original_channel_y_name: str = DEFAULT_ORIGINAL_CHANNEL_Y_NAME,
        artificial_channel_x_name: str = DEFAULT_ARTIFICIAL_CHANNEL_X_NAME,
        artificial_channel_y_name: str = DEFAULT_ARTIFICIAL_CHANNEL_Y_NAME,
        coordinate_pairs: tuple[
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
        ] | None = None,
        original_channel_x_limits: tuple[float, float] = (-10.0, 10.0),
        original_channel_y_limits: tuple[float, float] = (-10.0, 10.0),
        should_abort_ramp: Callable[[], bool] | None = None,
        resolve_device_label: Callable[[str], str] | None = None,
        readback: Callable[[str, str], float] | None = None,
        output_mark: Callable[[str], object] | None = None,
        default_readback: Callable[[str], str] | None = None,
        ramp_together: Callable[..., list | None] | None = None,
    ):
        self.events = EventBus()
        self._write_channel = write_channel
        self._read_channel = read_channel
        self._readback_cb = readback or (lambda _output, source, fresh=False: read_channel(source))
        self._output_mark_cb = output_mark or (lambda _output: None)
        self._default_readback_cb = default_readback or (lambda output: output)
        self._ramp_together_cb = ramp_together
        self._move_lock = threading.RLock()
        self._moving = False
        self._stop_move = threading.Event()
        self._reading_lock = threading.Lock()
        self._shared_reading = None  # (time, artificial values, names still to serve)
        self._should_abort_ramp_cb = should_abort_ramp
        self._resolve_device_label_cb = resolve_device_label

        self.original_channel_x_name = original_channel_x_name
        self.original_channel_y_name = original_channel_y_name
        self.artificial_channel_x_name = artificial_channel_x_name
        self.artificial_channel_y_name = artificial_channel_y_name

        self.original_channels = (
            self.original_channel_x_name,
            self.original_channel_y_name,
        )
        self.artificial_channels = (
            self.artificial_channel_x_name,
            self.artificial_channel_y_name,
        )

        self.original_channel_limits = {
            self.original_channel_x_name: self._normalize_limit(
                original_channel_x_limits, self.original_channel_x_name
            ),
            self.original_channel_y_name: self._normalize_limit(
                original_channel_y_limits, self.original_channel_y_name
            ),
        }

        self.original_channel_readbacks = {}
        self._forget_commanded_values()

        if coordinate_pairs is None:
            coordinate_pairs = self.default_coordinate_pairs

        self.construct_coordinate_relation(coordinate_pairs)
        self.state = self._make_state("Unknown", "Unknown", "Unknown", "Unknown")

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
        emit_signals: bool = True,
    ) -> dict[str, Any]:
        """Install a configuration; nothing is read or written. A readback ""
        is the default one of its channel."""
        self.original_channel_x_name = original_channel_x_name
        self.original_channel_y_name = original_channel_y_name
        self.artificial_channel_x_name = artificial_channel_x_name
        self.artificial_channel_y_name = artificial_channel_y_name

        self.original_channels = (
            self.original_channel_x_name,
            self.original_channel_y_name,
        )
        self.artificial_channels = (
            self.artificial_channel_x_name,
            self.artificial_channel_y_name,
        )

        self.original_channel_limits = {
            self.original_channel_x_name: self._normalize_limit(
                original_channel_x_limits, self.original_channel_x_name
            ),
            self.original_channel_y_name: self._normalize_limit(
                original_channel_y_limits, self.original_channel_y_name
            ),
        }
        self.original_channel_readbacks = {
            name: str(readback)
            for name, readback in (
                (original_channel_x_name, original_channel_x_readback),
                (original_channel_y_name, original_channel_y_readback),
            )
            if readback
        }
        self._forget_commanded_values()

        self.construct_coordinate_relation(coordinate_pairs)
        self.state = self._make_state("Unknown", "Unknown", "Unknown", "Unknown")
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
            "original_channels": dict(zip("xy", self.original_channels)),
            "readbacks": {
                axis: self.readback_of(name) for axis, name in zip("xy", self.original_channels)
            },
            "artificial_channels": dict(zip("xy", self.artificial_channels)),
            "coordinate_pairs": [
                [pair(original), pair(artificial)] for original, artificial in self.coordinate_pairs
            ],
            "original_channel_limits": {
                axis: pair(self.original_channel_limits[name])
                for axis, name in zip("xy", self.original_channels)
            },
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
        readbacks (the default ones are used), before U4 no type."""
        original, artificial = config["original_channels"], config["artificial_channels"]
        limits = config["original_channel_limits"]
        readbacks = config.get("readbacks") or {}
        pairs = config["coordinate_pairs"]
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
            emit_signals=emit_signals,
        )

    def _emit_log(self, level: str, message: str) -> None:
        print(message)
        self.events.publish(LogEntry(ARTIFICIAL_DEVICE, str(level).lower(), str(message)))

    def capture_configuration_state(self) -> dict[str, Any]:
        """Return a detached checkpoint for an atomic UI configuration edit."""

        return {
            attribute: deepcopy(getattr(self, attribute))
            for attribute in self._CONFIGURATION_STATE_ATTRIBUTES
        }

    def restore_configuration_state(
        self,
        checkpoint: dict[str, Any],
        *,
        emit_signals: bool = True,
    ) -> None:
        """Restore a checkpoint without issuing any device read or write."""

        for attribute in self._CONFIGURATION_STATE_ATTRIBUTES:
            setattr(self, attribute, deepcopy(checkpoint[attribute]))
        if emit_signals:
            self.emit_configuration_state()

    def emit_configuration_state(self, *, target_values=None) -> None:
        """Publish the current target and state after a committed config edit."""

        if target_values is None:
            target_values = self._scan_target_artificial_values
        self.events.publish(ArtificialTargetChanged(dict(target_values)))
        self.events.publish(ArtificialStateChanged(dict(self.state)))

    def has_artificial_channel(self, channel_name: str) -> bool:
        return channel_name in self.artificial_channels

    def has_original_channel(self, channel_name: str) -> bool:
        return channel_name in self.original_channels

    def is_supported_channel(self, channel_name: str) -> bool:
        return self.has_artificial_channel(channel_name) or self.has_original_channel(
            channel_name
        )

    def construct_coordinate_relation(
        self,
        coordinate_pairs: tuple[
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
            tuple[tuple[float, float], tuple[float, float]],
        ],
    ) -> dict[str, str]:
        """
        Build an affine original->artificial relation from three one-to-one pairs.

        coordinate_pairs format:
            (
                ((original_x1, original_y1), (artificial_x1, artificial_y1)),
                ((original_x2, original_y2), (artificial_x2, artificial_y2)),
                ((original_x3, original_y3), (artificial_x3, artificial_y3)),
            )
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
        self._original_to_artificial_offset = np.array(
            [artificial_x_coeff[2], artificial_y_coeff[2]], dtype=float
        )

        det = float(np.linalg.det(self._original_to_artificial_matrix))
        if np.isclose(det, 0.0):
            raise ValueError(
                "Constructed original->artificial transform is singular; cannot invert."
            )

        self._artificial_to_original_matrix = np.linalg.inv(
            self._original_to_artificial_matrix
        )

        self.equations = {
            self.artificial_channel_x_name: self._format_linear_equation(
                lhs_name=self.artificial_channel_x_name,
                rhs_x_name=self.original_channel_x_name,
                rhs_y_name=self.original_channel_y_name,
                rhs_x_coeff=self._original_to_artificial_matrix[0, 0],
                rhs_y_coeff=self._original_to_artificial_matrix[0, 1],
                bias=self._original_to_artificial_offset[0],
            ),
            self.artificial_channel_y_name: self._format_linear_equation(
                lhs_name=self.artificial_channel_y_name,
                rhs_x_name=self.original_channel_x_name,
                rhs_y_name=self.original_channel_y_name,
                rhs_x_coeff=self._original_to_artificial_matrix[1, 0],
                rhs_y_coeff=self._original_to_artificial_matrix[1, 1],
                bias=self._original_to_artificial_offset[1],
            ),
        }

        inverse_offset = -self._artificial_to_original_matrix @ self._original_to_artificial_offset
        self.inverse_equations = {
            self.original_channel_x_name: self._format_linear_equation(
                lhs_name=self.original_channel_x_name,
                rhs_x_name=self.artificial_channel_x_name,
                rhs_y_name=self.artificial_channel_y_name,
                rhs_x_coeff=self._artificial_to_original_matrix[0, 0],
                rhs_y_coeff=self._artificial_to_original_matrix[0, 1],
                bias=float(inverse_offset[0]),
            ),
            self.original_channel_y_name: self._format_linear_equation(
                lhs_name=self.original_channel_y_name,
                rhs_x_name=self.artificial_channel_x_name,
                rhs_y_name=self.artificial_channel_y_name,
                rhs_x_coeff=self._artificial_to_original_matrix[1, 0],
                rhs_y_coeff=self._artificial_to_original_matrix[1, 1],
                bias=float(inverse_offset[1]),
            ),
        }

        self._update_artificial_limits()
        return dict(self.equations)

    @property
    def moving(self) -> bool:
        return self._moving

    def stop(self) -> None:
        """End the move in progress at its next step; the outputs stay there."""
        self._stop_move.set()

    @contextmanager
    def _one_move(self):
        """One move at a time. A move inside a move (``set_channel_value``) is
        part of it."""
        with self._move_lock:
            if self._moving:
                yield
                return
            self._stop_move.clear()
            self._moving = True
            try:
                yield
            finally:
                self._moving = False

    def set_artificial_channel_values(
        self,
        artificial_channel_x_value: float,
        artificial_channel_y_value: float,
        is_scan_write: bool = False,
        ctx: VirtualContext | None = None,
    ) -> dict[str, Any]:
        with self._one_move():
            return self._move_to(
                artificial_channel_x_value, artificial_channel_y_value, is_scan_write, ctx
            )

    def _move_to(self, artificial_channel_x_value, artificial_channel_y_value, is_scan_write, ctx):
        target_x = float(artificial_channel_x_value)
        target_y = float(artificial_channel_y_value)
        self.events.publish(ArtificialTargetChanged(
            {
                self.artificial_channel_x_name: target_x,
                self.artificial_channel_y_name: target_y,
            }
        ))
        if is_scan_write:
            self._scan_target_artificial_values = {
                self.artificial_channel_x_name: target_x,
                self.artificial_channel_y_name: target_y,
            }

        target_original_x, target_original_y = self._artificial_to_original_coordinate(
            target_x,
            target_y,
        )
        if not self._is_original_coordinate_within_limits(
            target_original_x,
            target_original_y,
        ):
            message = (
                "[ArtificialChannelLogic] Skip set: mapped original channels out of limit. "
                f"{self.original_channel_x_name}={target_original_x:.6f}, "
                f"{self.original_channel_y_name}={target_original_y:.6f}."
            )
            self._emit_log("WARNING", message)
            if not is_scan_write:
                self._sync_scan_target_to_commanded()
            return {
                "skipped": True,
                "reason": "original_limit_exceeded",
                "state": dict(self.state),
            }

        together = self._ramp_original_channels(
            (target_x, target_y), (target_original_x, target_original_y), is_scan_write, ctx
        )
        if together is not None:
            if together.get("applied") and not is_scan_write:
                self._log_applied(target_x, target_y, target_original_x, target_original_y)
            return together

        self._find_present_values(ctx)
        start_x = self._commanded_artificial_values[self.artificial_channel_x_name]
        start_y = self._commanded_artificial_values[self.artificial_channel_y_name]
        # Steps from outside the limits only bring an original channel back.
        found_outside = False
        if start_x is None or start_y is None:
            self._emit_log(
                "WARNING",
                f"[ArtificialChannelLogic] The present values of {self.original_channel_x_name} and "
                f"{self.original_channel_y_name} are unknown: the target is written without steps.",
            )
            waypoints = [(target_x, target_y)]
        else:
            step_x, step_y = self._compute_artificial_step_sizes()
            waypoints = self._build_artificial_ramp_waypoints(
                start_x,
                start_y,
                target_x,
                target_y,
                step_x,
                step_y,
            )
            if self._commanded_is_reading:
                # A reading is not written back, it may carry noise.
                waypoints = waypoints[1:] or [(target_x, target_y)]
                found_outside = not self._is_original_coordinate_within_limits(
                    *self._artificial_to_original_coordinate(start_x, start_y)
                )

        self._drop_shared_reading()
        last_state = dict(self.state)
        for waypoint_index, (ax_value, ay_value) in enumerate(waypoints):
            if self._should_abort_ramp():
                self._emit_log(
                    "WARNING",
                    "[ArtificialChannelLogic] Ramp aborted by force-stop request.",
                )
                self._sync_scan_target_to_commanded()
                return {
                    "skipped": False,
                    "aborted": True,
                    "state": last_state,
                }

            original_channel_x_value, original_channel_y_value = (
                self._artificial_to_original_coordinate(ax_value, ay_value)
            )

            if not found_outside and not self._is_original_coordinate_within_limits(
                original_channel_x_value, original_channel_y_value
            ):
                message = (
                    "[ArtificialChannelLogic] Skip set: mapped original channels out of limit. "
                    f"{self.original_channel_x_name}={original_channel_x_value:.6f}, "
                    f"{self.original_channel_y_name}={original_channel_y_value:.6f}."
                )
                self._emit_log("WARNING", message)
                if not is_scan_write:
                    self._sync_scan_target_to_commanded()
                return {
                    "skipped": True,
                    "reason": "original_limit_exceeded",
                    "state": dict(self.state),
                }

            try:
                self._write_original_channel_pair(
                    original_channel_x_value,
                    original_channel_y_value,
                    ctx,
                )
            except Exception as exc:
                error = RuntimeError(
                    f"Failed to write original channels '{self.original_channel_x_name}'/'{self.original_channel_y_name}': {exc}"
                )
                self._emit_log("ERROR", f"[ArtificialChannelLogic] {error}")
                raise error from exc

            self._commanded_artificial_values[self.artificial_channel_x_name] = ax_value
            self._commanded_artificial_values[self.artificial_channel_y_name] = ay_value
            self._commanded_is_reading = False
            self._settled_marks = self._output_marks(ctx)
            self.state = self._make_state(
                ax_value,
                ay_value,
                original_channel_x_value,
                original_channel_y_value,
            )
            last_state = dict(self.state)
            self.events.publish(ArtificialStateChanged(self.state))

            if waypoint_index < len(waypoints) - 1:
                time.sleep(self.RAMP_INTER_STEP_DELAY_S)

        self._sync_scan_target_to_commanded()
        if not is_scan_write:
            self._log_applied(target_x, target_y, target_original_x, target_original_y)
        return {
            "skipped": False,
            "state": dict(self.state),
        }

    def _log_applied(self, target_x, target_y, original_x, original_y) -> None:
        self._emit_log(
            "INFO",
            "[ArtificialChannelLogic] Applied artificial target "
            f"{self.artificial_channel_x_name}={target_x:.6f}, "
            f"{self.artificial_channel_y_name}={target_y:.6f}; mapped to "
            f"{self.original_channel_x_name}={original_x:.6f}, "
            f"{self.original_channel_y_name}={original_y:.6f}.",
        )

    def _ramp_original_channels(self, targets, originals, is_scan_write, ctx) -> dict[str, Any] | None:
        """Move the two original channels together at the ramps of their
        devices; None when they cannot (the caller steps instead). The devices
        read where they are, so no present value is needed here."""
        ramp = self._ramp_together_cb if ctx is None else ctx.ramp_together
        if ramp is None:
            return None
        self._drop_shared_reading()
        try:
            results = ramp(
                dict(zip(self.original_channels, originals)),
                should_stop=self._should_abort_ramp,
                on_step=self._show_step,
            )
        except Exception as exc:
            self._forget_commanded_values()
            error = RuntimeError(
                f"Failed to write original channels '{self.original_channel_x_name}'/"
                f"'{self.original_channel_y_name}': {exc}"
            )
            self._emit_log("ERROR", f"[ArtificialChannelLogic] {error}")
            raise error from exc
        if results is None:
            return None
        refused = [result for result in results if result.refused]
        if refused:
            # Nothing moved. The channel service reports the refusal of a
            # write that has a context.
            if not is_scan_write:
                self._sync_scan_target_to_commanded()
            if ctx is None:
                self._emit_log(
                    "WARNING",
                    f"[ArtificialChannelLogic] Skip set: {refused[0].channel}="
                    f"{refused[0].value:.6f}, {refused[0].reason}.",
                )
            return {"skipped": False, "refused": refused[0].reason, "state": dict(self.state)}
        if not all(result.written for result in results):
            self._forget_commanded_values()  # the next write reads where they are
            self._emit_log("WARNING", "[ArtificialChannelLogic] Ramp stopped on request.")
            return {"skipped": False, "aborted": True, "state": dict(self.state)}
        self._commanded_artificial_values = dict(zip(self.artificial_channels, targets))
        self._commanded_is_reading = False
        self._settled_marks = self._output_marks(ctx)
        self._sync_scan_target_to_commanded()
        self.state = self._make_state(*targets, *originals)
        self.events.publish(ArtificialStateChanged(self.state))
        return {"skipped": False, "applied": True, "state": dict(self.state)}

    def _show_step(self, originals: dict[str, float]) -> None:
        """One step of ``ramp_together`` is done. An output that could not be
        read has no value."""
        values = tuple(originals.get(name, "Unknown") for name in self.original_channels)
        artificial = ("Unknown", "Unknown")
        if "Unknown" not in values:
            artificial = self._original_to_artificial_coordinate(*values)
        self.state = self._make_state(*artificial, *values)
        self.events.publish(ArtificialStateChanged(self.state))

    def set_channel_value(
        self,
        channel_name: str,
        value: float,
        is_scan_write: bool = False,
        ctx: VirtualContext | None = None,
    ) -> dict[str, Any]:
        with self._one_move():
            return self._set_channel(channel_name, float(value), is_scan_write, ctx)

    def _set_channel(self, channel_name, value, is_scan_write, ctx) -> dict[str, Any]:
        if self.has_artificial_channel(channel_name):
            self._find_present_values(ctx)
            if is_scan_write:
                target_values = dict(self._scan_target_artificial_values)
            else:
                target_values = dict(self._commanded_artificial_values)
            target_values[channel_name] = value
            missing = [name for name, target in target_values.items() if target is None]
            if missing:
                # The pair moves once a scan has set both; a single set is
                # refused, since the other channel would move to a guess.
                if is_scan_write:
                    self._scan_target_artificial_values = target_values
                reason = (
                    f"the present value of {missing[0]} is unknown; choose a readback "
                    f"channel, or set {missing[0]} too"
                )
                self._emit_log("WARNING", f"[ArtificialChannelLogic] Skip set: {reason}.")
                return {"skipped": True, "reason": reason, "state": dict(self.state)}
            return self.set_artificial_channel_values(
                target_values[self.artificial_channel_x_name],
                target_values[self.artificial_channel_y_name],
                is_scan_write=is_scan_write,
                ctx=ctx,
            )

        if self.has_original_channel(channel_name):
            low, high = self.original_channel_limits[channel_name]
            if value < low or value > high:
                self._emit_log(
                    "WARNING",
                    f"[ArtificialChannelLogic] Skip set: {channel_name}={value:.6f} "
                    f"out of limit [{low:.6f}, {high:.6f}].",
                )
                return {
                    "skipped": True,
                    "reason": "original_limit_exceeded",
                    "state": dict(self.state),
                }

            try:
                self._write_channel(value, channel_name)
            except Exception as exc:
                error = RuntimeError(
                    f"Failed to write original channel '{channel_name}': {exc}"
                )
                self._emit_log("ERROR", f"[ArtificialChannelLogic] {error}")
                raise error from exc
            updated = self.read_all_channel_values()
            return {
                "skipped": False,
                "state": updated,
            }

        raise KeyError(
            f"Unknown channel '{channel_name}'. Supported artificial channels: {self.artificial_channels}; "
            f"supported original channels: {self.original_channels}."
        )

    def read_channel_value(self, channel_name: str, ctx: VirtualContext | None = None) -> float:
        """The value of an artificial channel calculated from the readback of
        the two original channels, NaN when one is unknown. Without a
        readback: the last target."""
        if not self.is_supported_channel(channel_name):
            raise KeyError(
                f"Unknown channel '{channel_name}'. Supported artificial channels: {self.artificial_channels}; "
                f"supported original channels: {self.original_channels}."
            )
        if self.has_artificial_channel(channel_name):
            present = self._shared_artificial_reading(channel_name, ctx)
            if present is None and all(map(self.readback_of, self.original_channels)):
                return math.nan  # a target is not a reading
            value = (present or self._commanded_artificial_values)[channel_name]
            return math.nan if value is None else float(value)
        state = self.read_all_channel_values()
        return float(state[channel_name])

    def default_readback(self, original_channel: str) -> str:
        return self._default_readback_cb(original_channel)

    def readback_of(self, original_channel: str) -> str:
        """The readback in use for an original channel; "" when none was
        chosen and it has no default."""
        return self.original_channel_readbacks.get(original_channel) or self.default_readback(
            original_channel
        )

    # --- where the original channels are ----------------------------------

    def _read_original_channels(
        self, ctx: VirtualContext | None = None, *, fresh: bool = False
    ) -> tuple[float, float] | None:
        """The present values of the two original channels from their
        readbacks, or None when one of them is unknown. ``fresh`` (without a
        ``ctx``): a History readback asks the instrument too."""
        read = self._readback_cb if ctx is None else ctx.readback
        options = {"fresh": True} if fresh else {}
        values = []
        for name in self.original_channels:
            source = self.readback_of(name)
            if not source:
                return None
            try:
                value = float(read(name, source, **options))
            except HistoryUnknownError:
                return None
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to read original channel '{name}' (readback '{source}'): {exc}"
                ) from exc
            if not math.isfinite(value):
                return None
            values.append(value)
        return values[0], values[1]

    def _shared_artificial_reading(self, channel_name: str, ctx) -> dict[str, float] | None:
        """``{artificial channel: value}`` from the readbacks. One reading of
        the original channels serves each artificial channel once."""
        with self._reading_lock:
            shared, self._shared_reading = self._shared_reading, None
        if shared is not None:
            taken, values, waiting = shared
            if channel_name in waiting and time.monotonic() - taken <= SHARED_READING_AGE_S:
                return values
        taken = time.monotonic()
        originals = self._read_original_channels(ctx)
        if originals is None:
            return None
        values = dict(
            zip(self.artificial_channels, self._original_to_artificial_coordinate(*originals))
        )
        with self._reading_lock:
            self._shared_reading = (taken, values, set(values) - {channel_name})
        return values

    def _drop_shared_reading(self) -> None:
        with self._reading_lock:
            self._shared_reading = None

    def _output_marks(self, ctx: VirtualContext | None = None) -> tuple:
        mark = self._output_mark_cb if ctx is None else ctx.output_mark
        return tuple(mark(name) for name in self.original_channels)

    def _forget_commanded_values(self) -> None:
        self._commanded_artificial_values = {
            self.artificial_channel_x_name: None,
            self.artificial_channel_y_name: None,
        }
        self._scan_target_artificial_values = dict(self._commanded_artificial_values)
        self._commanded_is_reading = False
        self._settled_marks = None
        self._drop_shared_reading()

    def _find_present_values(self, ctx: VirtualContext | None) -> None:
        """Take the commanded values from the readbacks when there are none,
        or when something else moved an original channel since the last write.
        They stay None when a readback is unknown."""
        known = None not in self._commanded_artificial_values.values()
        if known and self._output_marks(ctx) == self._settled_marks:
            return
        if known:
            self._emit_log(
                "INFO",
                f"[ArtificialChannelLogic] {self.original_channel_x_name} or "
                f"{self.original_channel_y_name} was set outside this artificial channel; "
                "its present value is used.",
            )
        originals = self._read_original_channels(ctx)
        self._take_as_commanded(originals, self._output_marks(ctx))

    def _take_as_commanded(self, originals: tuple[float, float] | None, marks: tuple) -> None:
        """Use a reading of the original channels as the commanded values. A
        target that a scan set and that is still to be reached stays."""
        before = self._commanded_artificial_values
        pending = {
            name: value
            for name, value in self._scan_target_artificial_values.items()
            if value is not None and value != before[name]
        }
        if originals is None:
            values = (None, None)
        else:
            values = self._original_to_artificial_coordinate(*originals)
        self._commanded_artificial_values = dict(zip(self.artificial_channels, values))
        self._scan_target_artificial_values = {**self._commanded_artificial_values, **pending}
        self._commanded_is_reading = originals is not None
        self._settled_marks = marks

    def read_all_channel_values(self, *, adopt: bool = True) -> dict[str, Any]:
        """The Read button: ask the two instruments, also for a History
        readback, so a change on a front panel is found. With ``adopt`` the
        result becomes the present values and targets of the pair (not while a
        scan runs, whose targets stay, nor during a move)."""
        self._drop_shared_reading()
        originals = self._read_original_channels(fresh=True)
        if adopt and not self._moving:
            self._sync_scan_target_to_commanded()
            self._take_as_commanded(originals, self._output_marks())
        if originals is None:
            self.state = self._make_state("Unknown", "Unknown", "Unknown", "Unknown")
        else:
            self.state = self._make_state(
                *self._original_to_artificial_coordinate(*originals), *originals
            )
        self.events.publish(ArtificialStateChanged(self.state))
        return dict(self.state)

    def forget_pending_target(self) -> None:
        """Drop the target of a pair that a scan left half written (scan start
        and end)."""
        self._sync_scan_target_to_commanded()

    def _sync_scan_target_to_commanded(self) -> None:
        self._scan_target_artificial_values = dict(
            self._commanded_artificial_values
        )

    def _make_state(
        self,
        artificial_channel_x_value: float | str,
        artificial_channel_y_value: float | str,
        original_channel_x_value: float | str,
        original_channel_y_value: float | str,
    ) -> dict[str, Any]:
        return {
            "equations": dict(self.equations),
            "inverse_equations": dict(self.inverse_equations),
            self.artificial_channel_x_name: artificial_channel_x_value,
            self.artificial_channel_y_name: artificial_channel_y_value,
            self.original_channel_x_name: original_channel_x_value,
            self.original_channel_y_name: original_channel_y_value,
        }

    def _artificial_to_original_coordinate(
        self, artificial_channel_x_value: float, artificial_channel_y_value: float
    ) -> tuple[float, float]:
        artificial_vec = np.array(
            [artificial_channel_x_value, artificial_channel_y_value], dtype=float
        )
        original_vec = self._artificial_to_original_matrix @ (
            artificial_vec - self._original_to_artificial_offset
        )
        return float(original_vec[0]), float(original_vec[1])

    def preview(self, targets: dict[str, np.ndarray]):
        """What a scan of ``targets`` (``{artificial channel: values}``, arrays
        that broadcast together) would do, without writing anything: ``(refused,
        {original channel: values})``. A channel that is missing or NaN counts
        with its present value."""
        commanded = self._commanded_artificial_values
        if None in commanded.values():
            try:
                self._find_present_values(None)
            except Exception as exc:  # the scan reports it when it writes
                self._emit_log("WARNING", f"[ArtificialChannelLogic] {exc}")
            commanded = self._commanded_artificial_values
        values = []
        for name in self.artificial_channels:
            # Unknown: NaN, which counts as inside the limits.
            present = math.nan if commanded[name] is None else commanded[name]
            wanted = np.asarray(targets.get(name, present), dtype=float)
            values.append(np.where(np.isnan(wanted), present, wanted))
        values = np.broadcast_arrays(*values)
        shifted = [v - offset for v, offset in zip(values, self._original_to_artificial_offset)]
        originals = {}
        refused = np.zeros(values[0].shape, dtype=bool)
        close = np.zeros(values[0].shape, dtype=bool)
        for name, (from_x, from_y) in zip(self.original_channels, self._artificial_to_original_matrix):
            original = from_x * shifted[0] + from_y * shifted[1]
            low, high = self.original_channel_limits[name]
            refused |= (original < low) | (original > high)
            margin = 1e-9 * max(1.0, abs(low), abs(high))
            close |= (abs(original - low) < margin) | (abs(original - high) < margin)
            originals[name] = original
        # A target on a limit: the last digit decides, so use the very
        # calculation of the write.
        for index in zip(*np.nonzero(close)):
            exact = self._artificial_to_original_coordinate(*(float(v[index]) for v in values))
            refused[index] = not self._is_original_coordinate_within_limits(*exact)
            for name, value in zip(self.original_channels, exact):
                originals[name][index] = value
        return refused, originals

    def _original_to_artificial_coordinate(
        self, original_channel_x_value: float, original_channel_y_value: float
    ) -> tuple[float, float]:
        original_vec = np.array(
            [original_channel_x_value, original_channel_y_value], dtype=float
        )
        artificial_vec = (
            self._original_to_artificial_matrix @ original_vec
            + self._original_to_artificial_offset
        )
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
        step_x = self._ceil_to_one_significant_digit(
            max(0.0, ax_high - ax_low) / float(self.RAMP_DIVISOR)
        )
        step_y = self._ceil_to_one_significant_digit(
            max(0.0, ay_high - ay_low) / float(self.RAMP_DIVISOR)
        )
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

    def _should_abort_ramp(self) -> bool:
        if self._stop_move.is_set():
            return True
        if self._should_abort_ramp_cb is None:
            return False
        try:
            return bool(self._should_abort_ramp_cb())
        except Exception:
            return False

    def _resolve_device_label_for_channel(self, channel_name: str) -> str:
        if self._resolve_device_label_cb is not None:
            try:
                label = str(self._resolve_device_label_cb(channel_name))
                if label != "":
                    return label
            except Exception:
                pass
        if "_" in channel_name:
            return channel_name.rsplit("_", 1)[0]
        return channel_name

    def _write_original_channel_pair(
        self,
        original_channel_x_value: float,
        original_channel_y_value: float,
        ctx: VirtualContext | None = None,
    ) -> None:
        write = self._write_channel
        if ctx is not None:
            write = lambda value, channel: ctx.write(channel, value)  # noqa: E731
        x_device = self._resolve_device_label_for_channel(self.original_channel_x_name)
        y_device = self._resolve_device_label_for_channel(self.original_channel_y_name)

        if x_device == y_device:
            write(original_channel_x_value, self.original_channel_x_name)
            write(original_channel_y_value, self.original_channel_y_name)
            return

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(write, original_channel_x_value, self.original_channel_x_name),
                executor.submit(write, original_channel_y_value, self.original_channel_y_name),
            ]
            for future in futures:
                future.result()

    @staticmethod
    def _normalize_limit(
        channel_limit: tuple[float, float], channel_name: str
    ) -> tuple[float, float]:
        if len(channel_limit) != 2:
            raise ValueError(f"Limit for '{channel_name}' must be (low, high).")
        low = float(channel_limit[0])
        high = float(channel_limit[1])
        if low > high:
            raise ValueError(
                f"Invalid limits for '{channel_name}': low {low} > high {high}."
            )
        return low, high

    def _is_original_coordinate_within_limits(
        self, original_channel_x_value: float, original_channel_y_value: float
    ) -> bool:
        x_low, x_high = self.original_channel_limits[self.original_channel_x_name]
        y_low, y_high = self.original_channel_limits[self.original_channel_y_name]

        return (
            x_low <= original_channel_x_value <= x_high
            and y_low <= original_channel_y_value <= y_high
        )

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

        ax_low, ax_high = self.artificial_channel_limits[self.artificial_channel_x_name]
        ay_low, ay_high = self.artificial_channel_limits[self.artificial_channel_y_name]

        self._emit_log(
            "INFO",
            "[ArtificialChannelLogic] Artificial channel limits computed: "
            f"{self.artificial_channel_x_name} in [{ax_low:.6f}, {ax_high:.6f}], "
            f"{self.artificial_channel_y_name} in [{ay_low:.6f}, {ay_high:.6f}]"
        )


class ArtificialChannel:
    """One of the pair's two channels as a virtual channel."""

    def __init__(self, pair: ArtificialChannelPair, name: str):
        self._pair = pair
        self.name = name

    @property
    def spec(self) -> ChannelSpec:
        # The pair's limit is on the original channels: which values of one
        # artificial channel are allowed depends on the other one, so the spec
        # declares no limit of its own.
        return ChannelSpec(ChannelId(ARTIFICIAL_DEVICE, self.name), origin=Origin.VIRTUAL)

    @property
    def depends_on(self) -> tuple[str, ...]:
        originals = self._pair.original_channels
        readbacks = (self._pair.readback_of(name) for name in originals)
        return tuple(dict.fromkeys((*originals, *(r for r in readbacks if r and r != HISTORY))))

    def read(self, ctx: VirtualContext) -> float:
        return self._pair.read_channel_value(self.name, ctx)

    def write(self, value, ctx: VirtualContext) -> WriteResult:
        answer = self._pair.set_channel_value(
            self.name, value, is_scan_write=ctx.scan_point, ctx=ctx
        )
        if answer.get("aborted", False):
            return ctx.aborted("ramp stopped on request")
        if answer.get("skipped", False):
            reason = answer.get("reason") or "refused"
            return ctx.refusal(f"{REFUSED_BY} the artificial channel: {reason}")
        return ctx.ok()


def artificial_provider(channels: Callable[[], list]) -> VirtualProvider:
    """The scan channels of ``channels()`` (``ArtificialChannelPair`` objects)
    as the channel service's ``artificial_channel`` device. Read at every call,
    because Set Config can rename them and the list can change."""

    def reset():
        for channel in channels():
            channel.forget_pending_target()

    return VirtualProvider(
        ARTIFICIAL_DEVICE,
        lambda: {
            name: ArtificialChannel(channel, name)
            for channel in channels()
            for name in channel.artificial_channels
        },
        groups=lambda: [(tuple(channel.artificial_channels), channel.preview) for channel in channels()],
        reset=reset,
    )
