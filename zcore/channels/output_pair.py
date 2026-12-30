"""What every artificial channel shares (phase 2 U5; ADR 006, sections 7 and
13 to 16): two output channels with their limits and readbacks, one move at a
time, and what a scan needs around it.

A type of artificial channel (``artificial.py``: linear, ``polar.py``) says
how its scan channels map to the two outputs and back:

* ``artificial_channels``: the names of its scan channels;
* ``movers``: those that form one target together. Writing one of them moves
  the outputs, and the others keep their last target;
* ``_to_outputs(values)`` and ``_from_outputs(outputs)`` for one target,
  ``_preview_outputs(values)`` for arrays;
* ``_steps(target, outputs)``: the small steps for outputs that do not ramp
  together, if not on a straight line of the outputs.

Every type has a ``center``: the values of the two outputs where its lengths
are 0. An autoposition run can set it (``take_center``; ADR 006, section 17).
A new center moves nothing, the next write uses it. The values set last stay
valid then, so a scan can set one channel outside the run and sweep another
one inside.

``artificial_provider`` publishes the scan channels to the channel service. The
outputs are written through the context of the write (``VirtualContext``), so
those writes pass the same checks as any other write.

Each output has a readback: ``HISTORY`` (the last value ZMeter set on it) or a
readout channel. Reading an artificial channel calculates it from the readbacks
of the two outputs. A write that changes one mover keeps the last target of the
others, so readback noise does not add up during a sweep; that target is taken
from the readbacks only when there is none yet, or when something else moved an
output since.

Two outputs that both declare a ramp move together at their own rates
(``ChannelService.ramp_together``, phase 2 U3). When only one declares a ramp,
it moves first, at its own rate, and then the other one. Outputs without a
declared ramp move in the small steps of ``_steps``. An output without a declared ramp can be set to go
to its target in one write instead (``ramp`` in the config, phase 2 U9). No
move changes a ramp rate: each one asks the devices for their rates again.

Qt-free.
"""

import math
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from zcore.events import EventBus, LogEntry

from .ids import ChannelId
from .providers import HISTORY, HistoryUnknownError
from .results import REFUSED_BY, WriteResult
from .specs import ChannelSpec, Origin
from .virtual import CoupledGroup, VirtualContext, VirtualProvider

ARTIFICIAL_DEVICE = "artificial_channel"
# One reading of the two original channels serves the artificial channels of a
# scan point for this long.
SHARED_READING_AGE_S = 1.0
# The small steps of outputs that do not ramp together: (lowest, default,
# highest) of the settings ``ramp_steps`` of a channel. A wait may be 0; the
# step has a highest value, so a move cannot become one jump by it.
STEP_PERCENT = (0.01, 1.0, 10.0)
STEP_WAIT_MS = (0.0, 20.0, 10000.0)


@dataclass(frozen=True)
class ArtificialTargetChanged:
    """A new target was requested: ``{artificial channel: value}``."""

    target: dict


@dataclass(frozen=True)
class ArtificialStateChanged:
    """The channel moved, or its configuration changed. ``state`` holds the
    values of its scan channels and of the two outputs."""

    state: dict


@dataclass(frozen=True)
class ArtificialCenterChanged:
    """A write or an autoposition run set another center, in the units of the
    outputs. (Set Config announces a new configuration instead.)"""

    center: tuple[float, float]


def _in_range(value, bounds, what: str, unit: str) -> float:
    """``value`` as a number between the first and the last of ``bounds``;
    None is the middle one."""
    low, default, high = bounds
    value = default if value is None else float(value)
    if not low <= value <= high:
        raise ValueError(f"The {what} must be {low:g} to {high:g} {unit}.")
    return value


class OutputPairChannel:
    """See the module docstring.

    ``write_channel(value, name)`` and ``read_channel(name)`` reach the
    original channels for calls that carry no context (the buttons of the
    window). ``readback(output, source)``, ``output_mark(output)`` and
    ``default_readback(output)`` are those of ``ChannelService`` and
    ``SessionChannels``; without them an original channel is its own readback.
    ``ramp_together(targets, should_stop=, on_step=)`` is that of
    ``ChannelService``; without it every move is made in small steps.
    ``declares_ramp(output)``: the device of ``output`` ramps it.
    ``center_devices(channel)`` names the autoposition devices that set the
    center of ``channel``.

    One move runs at a time; another write waits for it. ``moving`` tells that
    one runs, ``stop()`` ends it.
    """

    type = ""
    _LOG = "[ArtificialChannelLogic]"
    # Scan channels that change where the movers lead without moving. The
    # count of refused points before a scan leaves a sweep of them out.
    settings_channels: tuple[str, ...] = ()
    _SHARED_STATE_ATTRIBUTES = (
        "original_channels",
        "artificial_channels",
        "original_channel_limits",
        "original_channel_readbacks",
        "original_channel_ramps",
        "ramp_step_percent",
        "ramp_wait_ms",
        "center",
        "_commanded_artificial_values",
        "_scan_target_artificial_values",
        "_commanded_is_reading",
        "_present_outputs",
        "_settled_marks",
        "state",
    )
    _CONFIGURATION_STATE_ATTRIBUTES: tuple[str, ...] = _SHARED_STATE_ATTRIBUTES

    def __init__(
        self,
        write_channel: Callable[[float, str], None],
        read_channel: Callable[[str], float],
        *,
        should_abort_ramp: Callable[[], bool] | None = None,
        resolve_device_label: Callable[[str], str] | None = None,
        readback: Callable[[str, str], float] | None = None,
        output_mark: Callable[[str], object] | None = None,
        default_readback: Callable[[str], str] | None = None,
        ramp_together: Callable[..., list | None] | None = None,
        declares_ramp: Callable[[str], bool] | None = None,
        center_devices: Callable[["OutputPairChannel"], tuple[str, ...]] | None = None,
    ):
        self.events = EventBus()
        self._write_channel = write_channel
        self._read_channel = read_channel
        self._readback_cb = readback or (lambda _output, source, fresh=False: read_channel(source))
        self._output_mark_cb = output_mark or (lambda _output: None)
        self._default_readback_cb = default_readback or (lambda output: output)
        self._ramp_together_cb = ramp_together
        self.declares_ramp = declares_ramp or (lambda _output: False)
        self._center_devices_cb = center_devices or (lambda _channel: ())
        self._should_abort_ramp_cb = should_abort_ramp
        self._resolve_device_label_cb = resolve_device_label
        self._move_lock = threading.RLock()
        self._moving = False
        self._stop_move = threading.Event()
        self._reading_lock = threading.Lock()
        self._shared_reading = None  # (time, artificial values, names still to serve)
        self._check_start = False  # compare the kept outputs with a reading before the next move
        self.original_channels: tuple[str, str] = ("", "")
        self.artificial_channels: tuple[str, ...] = ()
        self.original_channel_limits: dict[str, tuple[float, float]] = {}
        self.original_channel_readbacks: dict[str, str] = {}
        self.original_channel_ramps: dict[str, bool] = {}
        self.ramp_step_percent = STEP_PERCENT[1]
        self.ramp_wait_ms = STEP_WAIT_MS[1]
        self.center = (0.0, 0.0)
        self._centers_used: list[dict] = []
        self.state: dict[str, Any] = {}

    # --- what a type defines ------------------------------------------------

    @property
    def movers(self) -> tuple[str, ...]:
        return self.artificial_channels

    def _to_outputs(self, values: dict[str, float]) -> tuple[float, float]:
        raise NotImplementedError

    def _from_outputs(self, outputs: tuple[float, float] | None) -> dict[str, float | None]:
        """The value of each mover at ``outputs``; None where unknown."""
        raise NotImplementedError

    def _preview_outputs(self, values: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        raise NotImplementedError

    def _steps(self, target: dict[str, float], outputs: tuple[float, float], jumps=(False, False)):
        """``(steps, found_outside)``: ``[(values, outputs), ...]`` up to and
        with the target. ``found_outside``: the outputs were read outside their
        limits, and the steps only bring them back.

        Here a straight line of the outputs in steps of ``ramp_step_percent``
        of their range.
        An output with ``jumps`` gets its target in the first step."""
        start = self._present_outputs
        share = self.ramp_step_percent / 100.0
        count = 1
        for name, here, there, jump in zip(self.original_channels, start, outputs, jumps):
            low, high = self.original_channel_limits[name]
            if high > low and not jump:
                count = max(count, math.ceil(abs(there - here) / share / (high - low) - 1e-9))
        steps = []
        for index in range(1, count):
            point = tuple(
                there if jump else here + (there - here) * index / count
                for here, there, jump in zip(start, outputs, jumps)
            )
            steps.append((self._from_outputs(point), point))
        steps.append((dict(target), outputs))
        return steps, not self._is_original_coordinate_within_limits(*start)

    def _arrived(self, target: dict[str, float]) -> None:
        """The outputs reached ``target``; called before that state is
        published."""
        used = self._centers_used
        if not used or (used[-1]["x"], used[-1]["y"]) != self.center:
            since = datetime.now().isoformat(timespec="seconds")
            used.append({**dict(zip("xy", self.center)), "since": since})

    def _state_details(self) -> dict[str, Any]:
        """What ``state`` has besides the movers and the outputs."""
        return {}

    def to_config(self) -> dict[str, Any]:
        raise NotImplementedError

    def apply_config(self, config: dict[str, Any], *, emit_signals: bool = False) -> None:
        raise NotImplementedError

    def rename_channels(self, names) -> None:
        raise NotImplementedError

    def record(self) -> dict[str, Any]:
        """What the file of a scan that starts now keeps of this channel:
        ``to_config`` and ``centers_used``, which this object fills while the
        scan runs with each center a move used, in order."""
        self._centers_used = []
        return {**self.to_config(), "centers_used": self._centers_used}

    def draft(self, config: dict[str, Any]) -> "OutputPairChannel":
        """A channel of this type with ``config`` that reaches no output: the
        window shows settings with it that are not applied yet. Raises
        ``ValueError`` when they cannot work."""
        channel = type(self)(lambda _value, _name: None, lambda _name: math.nan)
        channel.apply_config(config)
        return channel

    def outputs_at(self, values: dict[str, float]) -> tuple[float, float]:
        """Where ``values`` (``{mover: value}``) put the two outputs."""
        return self._to_outputs(values)

    def values_at(self, outputs: tuple[float, float]) -> dict[str, float]:
        """``{mover: value}`` with the outputs at ``outputs``."""
        return self._from_outputs(outputs)

    def allows(self, outputs: tuple[float, float]) -> bool:
        """``outputs`` are inside the two limits."""
        return self._is_original_coordinate_within_limits(*outputs)

    # --- the center -----------------------------------------------------------

    @property
    def center_devices(self) -> tuple[str, ...]:
        """The autoposition devices that set this center after each run."""
        return tuple(self._center_devices_cb(self))

    def place_center(self, center: tuple[float, float]) -> None:
        """Another center; everything else of the map stays. Nothing moves."""
        self.center = center

    def prepare_center_run(self) -> None:
        """An autoposition run that will set the center is about to move the
        outputs. The values set last count after it, except when something
        else moved an output already."""
        with self._one_move():
            marks = self._output_marks()
            if marks != self._settled_marks:
                self._take_as_commanded(None, marks)

    def take_center(self, point: Mapping[str, float], device: str) -> None:
        """The run of ``device`` ended with the outputs at ``point``
        (``{output: value}``), which is the center from now on."""
        with self._one_move():
            center = tuple(float(point[name]) for name in self.original_channels)
            self.place_center(center)
            self._drop_shared_reading()
            marks = self._output_marks()
            if self._commanded_is_reading or None in self._commanded_artificial_values.values():
                self._take_as_commanded(center, marks)
            else:
                self._present_outputs, self._settled_marks = center, marks
            self.state = self._make_state(self._from_outputs(center), center)
        self.events.publish(ArtificialCenterChanged(center))
        self.events.publish(ArtificialStateChanged(self.state))
        placed = ", ".join(f"{name}={value:.6g}" for name, value in zip(self.original_channels, center))
        self._emit_log("INFO", f"{self._LOG} {device} set the center to {placed}.")

    # --- configuration ------------------------------------------------------

    def _install_outputs(self, outputs, limits, readbacks, ramp=None, ramp_steps=None) -> None:
        """Set the two outputs with their limits and readbacks ("" is the
        default one). ``ramp`` (``{"x": bool, "y": bool}``, a missing one is
        True): False writes the target at once, which is refused for an output
        whose device declares a ramp. ``ramp_steps`` (``{"step_percent":
        number, "wait_ms": number}``, a missing one is the default): the small
        steps. Nothing is read or written."""
        ramp, ramp_steps = dict(ramp or {}), dict(ramp_steps or {})
        step_percent = _in_range(ramp_steps.get("step_percent"), STEP_PERCENT, "ramp step", "% of the range")
        wait_ms = _in_range(ramp_steps.get("wait_ms"), STEP_WAIT_MS, "wait after a ramp step", "ms")
        for axis, name in zip("xy", outputs):
            if not ramp.get(axis, True) and self.declares_ramp(str(name)):
                raise ValueError(f"The device of {name} ramps it: tick Ramp for it.")
        self.ramp_step_percent, self.ramp_wait_ms = step_percent, wait_ms
        self.original_channels = tuple(str(name) for name in outputs)
        self.original_channel_limits = {
            name: self._normalize_limit(limit, name)
            for name, limit in zip(self.original_channels, limits)
        }
        self.original_channel_readbacks = {
            name: str(readback) for name, readback in zip(self.original_channels, readbacks) if readback
        }
        self.original_channel_ramps = {
            name: bool(ramp.get(axis, True)) for axis, name in zip("xy", self.original_channels)
        }

    def _outputs_config(self) -> dict[str, Any]:
        return {
            "original_channels": dict(zip("xy", self.original_channels)),
            "readbacks": {
                axis: self.readback_of(name) for axis, name in zip("xy", self.original_channels)
            },
            "ramp": {axis: self.original_channel_ramps[name] for axis, name in zip("xy", self.original_channels)},
            "ramp_steps": {"step_percent": self.ramp_step_percent, "wait_ms": self.ramp_wait_ms},
            "original_channel_limits": {
                axis: [float(bound) for bound in self.original_channel_limits[name]]
                for axis, name in zip("xy", self.original_channels)
            },
        }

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

    def _emit_log(self, level: str, message: str) -> None:
        print(message)
        self.events.publish(LogEntry(ARTIFICIAL_DEVICE, str(level).lower(), str(message)))

    def default_readback(self, original_channel: str) -> str:
        return self._default_readback_cb(original_channel)

    def readback_of(self, original_channel: str) -> str:
        """The readback in use for an original channel; "" when none was
        chosen and it has no default."""
        return self.original_channel_readbacks.get(original_channel) or self.default_readback(
            original_channel
        )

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

    def _move_to(self, target: dict[str, float], is_scan_write, ctx) -> dict[str, Any]:
        """Move the outputs to ``target`` (every mover)."""
        self.events.publish(ArtificialTargetChanged(dict(target)))
        if is_scan_write:
            self._scan_target_artificial_values = dict(target)
        outputs = self._to_outputs(target)
        if not self._is_original_coordinate_within_limits(*outputs):
            return self._skip_outside_limits(outputs, is_scan_write)

        names = self.original_channels
        own_ramp = [name for name in names if self.declares_ramp(name)]
        jumps = tuple(not (self.original_channel_ramps[name] or name in own_ramp) for name in names)
        alone = own_ramp[0] if len(own_ramp) == 1 else None
        if alone is not None:
            # It moves first, at that ramp, and the other output follows.
            self._find_present_values(ctx)
            answer = self._ramp_original_channels(outputs, is_scan_write, ctx, [alone])
            if answer:
                return answer
            if answer is None:
                alone = None
            else:
                self._settle(alone, outputs, ctx)
        else:
            together = self._ramp_original_channels(outputs, is_scan_write, ctx)
            if together is not None:
                if together:
                    return together
                return self._arrived_together(target, outputs, is_scan_write, ctx)

        self._find_present_values(ctx)
        # Steps from outside the limits only bring an original channel back.
        if all(jumps):
            steps, found_outside = [(target, outputs)], False
        elif self._present_outputs is None or None in self._commanded_artificial_values.values():
            self._emit_log(
                "WARNING",
                f"{self._LOG} The present values of {self.original_channels[0]} and "
                f"{self.original_channels[1]} are unknown: the target is written without steps.",
            )
            steps, found_outside = [(target, outputs)], False
        elif any(jumps) or alone is not None:
            steps, found_outside = OutputPairChannel._steps(self, target, outputs, jumps)
        else:
            steps, found_outside = self._steps(target, outputs)

        self._drop_shared_reading()
        last_state = dict(self.state)
        refused = set()
        for index, (values, step_outputs) in enumerate(steps):
            if self._should_abort_ramp():
                self._emit_log("WARNING", f"{self._LOG} Ramp stopped on request.")
                self._sync_scan_target_to_commanded()
                return {"skipped": False, "aborted": True, "state": last_state}
            if not found_outside and not self._is_original_coordinate_within_limits(*step_outputs):
                return self._skip_outside_limits(step_outputs, is_scan_write)
            try:
                if alone is None:
                    written = self._write_original_channel_pair(*step_outputs, ctx)
                else:
                    other = names.index(alone) ^ 1
                    written = [True, True]
                    written[other] = self._write_original_channel(names[other], step_outputs[other], ctx)
            except Exception as exc:
                raise self._write_failure(exc) from exc
            refused.update(name for name, done in zip(names, written) if not done)
            if refused:
                # A refused output stayed where it was; the other one goes on.
                before = self._present_outputs
                if before is None:
                    self._sync_scan_target_to_commanded()
                    self._forget_commanded_values()
                    return {"skipped": False, "state": last_state}
                step_outputs = tuple(
                    there if done else here for here, there, done in zip(before, step_outputs, written)
                )
                values = self._from_outputs(step_outputs)
            self._commanded_artificial_values = dict(values)
            self._commanded_is_reading = False
            self._present_outputs = step_outputs
            self._settled_marks = self._output_marks(ctx)
            if index == len(steps) - 1 and not refused:
                self._arrived(target)
            self.state = self._make_state(values, step_outputs)
            last_state = dict(self.state)
            self.events.publish(ArtificialStateChanged(self.state))
            if index < len(steps) - 1:
                time.sleep(self.ramp_wait_ms / 1000.0)

        if not refused:
            self._sync_scan_target_to_commanded()
            if not is_scan_write:
                self._log_applied(target, outputs)
        elif not is_scan_write:
            self._sync_scan_target_to_commanded()
        # Else the target of the scan stays, as in _skip_outside_limits.
        return {"skipped": False, "state": dict(self.state)}

    def _skip_outside_limits(self, outputs, is_scan_write) -> dict[str, Any]:
        self._emit_log(
            "WARNING",
            f"{self._LOG} Skip set: mapped original channels out of limit. "
            + ", ".join(f"{name}={value:.6f}" for name, value in zip(self.original_channels, outputs))
            + ".",
        )
        if not is_scan_write:
            self._sync_scan_target_to_commanded()
        return {"skipped": True, "reason": "original_limit_exceeded", "state": dict(self.state)}

    def _log_applied(self, target, outputs) -> None:
        values = ", ".join(f"{name}={value:.6f}" for name, value in target.items())
        mapped = ", ".join(f"{name}={value:.6f}" for name, value in zip(self.original_channels, outputs))
        self._emit_log("INFO", f"{self._LOG} Applied artificial target {values}; mapped to {mapped}.")

    def _write_failure(self, exc: Exception) -> RuntimeError:
        x, y = self.original_channels
        error = RuntimeError(f"Failed to write original channels '{x}'/'{y}': {exc}")
        self._emit_log("ERROR", f"{self._LOG} {error}")
        return error

    def _ramp_original_channels(self, outputs, is_scan_write, ctx, names=None) -> dict[str, Any] | None:
        """Ramp the original channels ``names`` (default: both, together) to
        their part of ``outputs`` at the rates of their devices. ``{}`` when
        they arrived, None when they cannot (the caller steps instead), else
        the answer of the move, which ended. The devices read where they are,
        so no present value is needed here."""
        ramp = self._ramp_together_cb if ctx is None else ctx.ramp_together
        if ramp is None:
            return None
        ramped = dict(zip(self.original_channels, outputs))
        if names is not None:
            ramped = {name: ramped[name] for name in names}
        waiting = {name: self.state.get(name, "Unknown") for name in self.original_channels if name not in ramped}
        self._drop_shared_reading()
        try:
            results = ramp(
                ramped,
                should_stop=self._should_abort_ramp,
                on_step=lambda originals: self._show_step({**waiting, **originals}),
            )
        except Exception as exc:
            self._forget_commanded_values()
            raise self._write_failure(exc) from exc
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
                    f"{self._LOG} Skip set: {refused[0].channel}="
                    f"{refused[0].value:.6f}, {refused[0].reason}.",
                )
            return {"skipped": False, "refused": refused[0].reason, "state": dict(self.state)}
        if not all(result.written for result in results):
            self._forget_commanded_values()  # the next write reads where they are
            self._emit_log("WARNING", f"{self._LOG} Ramp stopped on request.")
            return {"skipped": False, "aborted": True, "state": dict(self.state)}
        return {}

    def _arrived_together(self, target, outputs, is_scan_write, ctx) -> dict[str, Any]:
        self._commanded_artificial_values = dict(target)
        self._commanded_is_reading = False
        self._present_outputs = outputs
        self._settled_marks = self._output_marks(ctx)
        self._arrived(target)
        self._sync_scan_target_to_commanded()
        self.state = self._make_state(target, outputs)
        self.events.publish(ArtificialStateChanged(self.state))
        if not is_scan_write:
            self._log_applied(target, outputs)
        return {"skipped": False, "applied": True, "state": dict(self.state)}

    def _settle(self, name, outputs, ctx) -> None:
        """``name`` arrived at its part of ``outputs``; the other output did
        not move yet."""
        if self._present_outputs is not None:
            present = tuple(
                there if output == name else here
                for output, here, there in zip(self.original_channels, self._present_outputs, outputs)
            )
            self._commanded_artificial_values = self._from_outputs(present)
            self._commanded_is_reading = False
            self._present_outputs = present
            self._settled_marks = self._output_marks(ctx)

    def _show_step(self, originals: dict[str, float]) -> None:
        """One step of ``ramp_together`` is done. An output that could not be
        read has no value."""
        outputs = tuple(originals.get(name, "Unknown") for name in self.original_channels)
        values = None if "Unknown" in outputs else self._from_outputs(outputs)
        self.state = self._make_state(values, outputs)
        self.events.publish(ArtificialStateChanged(self.state))

    def set_channel_value(
        self,
        channel_name: str,
        value: float,
        is_scan_write: bool = False,
        ctx: VirtualContext | None = None,
    ) -> dict[str, Any]:
        """Write one scan channel."""
        with self._one_move():
            return self._set_channel(channel_name, float(value), is_scan_write, ctx)

    def _set_channel(self, channel_name, value, is_scan_write, ctx) -> dict[str, Any]:
        if channel_name not in self.movers:
            raise KeyError(f"Unknown channel '{channel_name}'. Channels that move: {self.movers}.")
        if not is_scan_write:
            self._check_start = True
        self._find_present_values(ctx)
        known = self._scan_target_artificial_values if is_scan_write else self._commanded_artificial_values
        target = {**known, channel_name: value}
        missing = [name for name, wanted in target.items() if wanted is None]
        if missing:
            # The outputs move once a scan has set every mover; a single set
            # is refused, since the others would move to a guess.
            if is_scan_write:
                self._scan_target_artificial_values = target
            return self._refuse(
                f"the present value of {missing[0]} is unknown; choose a readback "
                f"channel, or set {missing[0]} too"
            )
        return self._move_to(target, is_scan_write, ctx)

    def move(self, target: dict[str, float]) -> dict[str, Any]:
        """Set every mover at once (the Set button of the window)."""
        with self._one_move():
            self._check_start = True
            return self._move_to({name: float(target[name]) for name in self.movers}, False, None)

    def _refuse(self, reason: str) -> dict[str, Any]:
        self._emit_log("WARNING", f"{self._LOG} Skip set: {reason}.")
        return {"skipped": True, "reason": reason, "state": dict(self.state)}

    def read_channel_value(self, channel_name: str, ctx: VirtualContext | None = None) -> float:
        """The value of an artificial channel calculated from the readbacks of
        the two original channels, NaN when one is unknown. Without a
        readback: the last target."""
        if channel_name not in self.artificial_channels:
            raise KeyError(
                f"Unknown channel '{channel_name}'. Artificial channels: {self.artificial_channels}."
            )
        present = self._shared_artificial_reading(channel_name, ctx)
        if present is None and all(map(self.readback_of, self.original_channels)):
            return math.nan  # a target is not a reading
        if present is None and self._present_outputs is not None:
            present = self._from_outputs(self._present_outputs)
        value = (present or self._commanded_artificial_values)[channel_name]
        return math.nan if value is None else float(value)

    def preview(self, targets: dict[str, np.ndarray]):
        """What a scan of ``targets`` (``{mover: values}``, arrays that
        broadcast together) would do, without writing anything: ``(refused,
        {original channel: values})``. A mover that is missing or NaN counts
        with its present value."""
        commanded = self._commanded_artificial_values
        if None in commanded.values():
            try:
                self._find_present_values(None)
            except Exception as exc:  # the scan reports it when it writes
                self._emit_log("WARNING", f"{self._LOG} {exc}")
            commanded = self._commanded_artificial_values
        values = []
        for name in self.movers:
            # Unknown: NaN, which counts as inside the limits.
            present = math.nan if commanded[name] is None else commanded[name]
            wanted = np.asarray(targets.get(name, present), dtype=float)
            values.append(np.where(np.isnan(wanted), present, wanted))
        values = np.broadcast_arrays(*values)
        originals = {
            name: np.array(output, dtype=float)
            for name, output in zip(self.original_channels, self._preview_outputs(dict(zip(self.movers, values))))
        }
        refused = np.zeros(values[0].shape, dtype=bool)
        close = np.zeros(values[0].shape, dtype=bool)
        for name, original in originals.items():
            low, high = self.original_channel_limits[name]
            refused |= (original < low) | (original > high)
            margin = 1e-9 * max(1.0, abs(low), abs(high))
            close |= (abs(original - low) < margin) | (abs(original - high) < margin)
        # A target on a limit: the last digit decides, so use the very
        # calculation of the write.
        for index in zip(*np.nonzero(close)):
            exact = self._to_outputs({n: float(v[index]) for n, v in zip(self.movers, values)})
            refused[index] = not self._is_original_coordinate_within_limits(*exact)
            for name, value in zip(self.original_channels, exact):
                originals[name][index] = value
        return refused, originals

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
        values = self._from_outputs(originals)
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
        self._commanded_artificial_values = self._from_outputs(None)
        self._present_outputs = None
        self._scan_target_artificial_values = dict(self._commanded_artificial_values)
        self._commanded_is_reading = False
        self._settled_marks = None
        self._drop_shared_reading()

    def _find_present_values(self, ctx: VirtualContext | None) -> None:
        """Take the commanded values from the readbacks when there are none,
        or when something else moved an original channel since the last write.
        They stay None when a readback is unknown."""
        known = None not in self._commanded_artificial_values.values()
        check, self._check_start = self._check_start, False
        if known and self._output_marks(ctx) == self._settled_marks:
            if not check or not self._moved_unseen(ctx):
                return
        if known:
            self._emit_log(
                "INFO",
                f"{self._LOG} {self.original_channels[0]} or "
                f"{self.original_channels[1]} was set outside this artificial channel; "
                "its present value is used.",
            )
        originals = self._read_original_channels(ctx)
        self._take_as_commanded(originals, self._output_marks(ctx))

    def _moved_unseen(self, ctx: VirtualContext | None) -> bool:
        """An output without a History is off its last write by more than one
        small step: its own panel moved it, or a new connection. Smaller
        differences count as noise of the reading; taking them would let the
        other artificial value drift from scan to scan."""
        if self._present_outputs is None:
            return False
        if all(self.readback_of(name) == HISTORY for name in self.original_channels):
            return False  # output_mark sees every change
        reading = self._read_original_channels(ctx)
        if reading is None:
            return False
        for name, here, kept in zip(self.original_channels, reading, self._present_outputs):
            low, high = self.original_channel_limits[name]
            if abs(here - kept) > self.ramp_step_percent / 100.0 * (high - low):
                return True
        return False

    def _take_as_commanded(self, originals: tuple[float, float] | None, marks: tuple) -> None:
        """Use a reading of the original channels as the commanded values. A
        target that a scan set and that is still to be reached stays."""
        before = self._commanded_artificial_values
        pending = {
            name: value
            for name, value in self._scan_target_artificial_values.items()
            if value is not None and value != before[name]
        }
        self._commanded_artificial_values = self._from_outputs(originals)
        self._present_outputs = originals
        self._scan_target_artificial_values = {**self._commanded_artificial_values, **pending}
        self._commanded_is_reading = originals is not None
        self._settled_marks = marks

    def read_all_channel_values(self, *, adopt: bool = True) -> dict[str, Any]:
        """The Read button: ask the two instruments, also for a History
        readback, so a change on a front panel is found. With ``adopt`` the
        result becomes the present values and targets (not while a
        scan runs, whose targets stay, nor during a move)."""
        self._drop_shared_reading()
        originals = self._read_original_channels(fresh=True)
        if adopt and not self._moving:
            self._sync_scan_target_to_commanded()
            self._take_as_commanded(originals, self._output_marks())
        self.state = self._make_state(self._from_outputs(originals), originals)
        self.events.publish(ArtificialStateChanged(self.state))
        return dict(self.state)

    def forget_pending_target(self) -> None:
        """Drop the target of a pair that a scan left half written (scan start
        and end), and check at the next move where the outputs are."""
        self._check_start = True
        self._sync_scan_target_to_commanded()

    def _sync_scan_target_to_commanded(self) -> None:
        self._scan_target_artificial_values = dict(
            self._commanded_artificial_values
        )

    def _make_state(self, values: dict | None, outputs: tuple[float, float] | None) -> dict[str, Any]:
        """``state`` for ``values`` and ``outputs``; "Unknown" where None."""
        shown = values or self._from_outputs(None)
        return {
            **self._state_details(),
            **{name: "Unknown" if value is None else value for name, value in shown.items()},
            **dict(zip(self.original_channels, outputs or ("Unknown", "Unknown"))),
        }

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

    def _write_original_channel(self, name: str, value: float, ctx: VirtualContext | None) -> bool:
        """False when the write was refused."""
        if ctx is None:
            return self._write_channel(value, name) is not False
        return ctx.write(name, value).written

    def _write_original_channel_pair(
        self,
        original_channel_x_value: float,
        original_channel_y_value: float,
        ctx: VirtualContext | None = None,
    ) -> list[bool]:
        def write(value, channel):
            return self._write_original_channel(channel, value, ctx)

        x_device = self._resolve_device_label_for_channel(self.original_channels[0])
        y_device = self._resolve_device_label_for_channel(self.original_channels[1])

        if x_device == y_device:
            return [
                write(original_channel_x_value, self.original_channels[0]),
                write(original_channel_y_value, self.original_channels[1]),
            ]

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(write, original_channel_x_value, self.original_channels[0]),
                executor.submit(write, original_channel_y_value, self.original_channels[1]),
            ]
            return [future.result() for future in futures]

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

    def _is_original_coordinate_within_limits(self, x: float, y: float) -> bool:
        limits = (self.original_channel_limits[name] for name in self.original_channels)
        return all(low <= value <= high for value, (low, high) in zip((x, y), limits))


class ArtificialChannel:
    """One scan channel of an artificial channel as a virtual channel."""

    def __init__(self, pair: OutputPairChannel, name: str):
        self._pair = pair
        self.name = name

    @property
    def spec(self) -> ChannelSpec:
        # The limits are on the original channels: which values of one
        # artificial channel are allowed depends on the others, so the spec
        # declares no limit of its own.
        return ChannelSpec(ChannelId(ARTIFICIAL_DEVICE, self.name), origin=Origin.VIRTUAL)

    @property
    def depends_on(self) -> tuple[str, ...]:
        originals = self._pair.original_channels
        readbacks = (self._pair.readback_of(name) for name in originals)
        # An autoposition run in the same scan point comes first: only the
        # device counts, and a readout of it needs no scan range.
        finders = (f"{device}_x" for device in self._pair.center_devices)
        return tuple(
            dict.fromkeys((*originals, *(r for r in readbacks if r and r != HISTORY), *finders))
        )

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
    """The scan channels of ``channels()`` (``OutputPairChannel`` objects)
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
        groups=lambda: [
            CoupledGroup(
                tuple(channel.movers),
                channel.preview,
                tuple(channel.settings_channels),
                tuple(channel.center_devices),
            )
            for channel in channels()
        ],
        reset=reset,
    )
