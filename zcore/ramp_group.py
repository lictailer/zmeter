"""Several outputs that ramp together (phase 2 U3; ADR 006, section 14).

One ``RampGroup`` is one move of two or more outputs, usually on different
devices. Each device's Runner takes part with one operation
(``Operation.ramp_together``) and runs its own driver calls. The group makes
the shared plan and holds the Runners in step:

* each member reads its start values, rates and thresholds, then ``join``;
* ``time = distance / rate`` of each output; the longest one is the time of
  all. The slowest output keeps its declared rate, the others go slower, so
  all of them start and arrive together on a straight line;
* the move is one write per output when every distance is within the output's
  threshold;
* step ``k`` starts when every member has written step ``k - 1`` and one step
  time after it, so a slow instrument makes the whole move slower and no step
  larger;
* ``should_stop()`` ends the move after a step that every member has written,
  so the outputs stay on the line. A member that ends early (its device was
  stopped, refused, failed or timed out) stops the others before their next
  write;
* ``unread`` holds the members whose start value could not be read. No output
  has moved then, and the caller can move each output on its own.

Qt-free; no driver call is made here.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

# How often a waiting member looks at its own Runner's cancellation.
CHECK_INTERVAL_S = 0.05


@dataclass(frozen=True)
class Leg:
    """One output's part of the move. ``rate`` is per second, ``interval`` the
    declared time between two steps."""

    start: float
    target: float
    rate: float
    interval: float
    threshold: float = 0.0

    @property
    def distance(self) -> float:
        return abs(self.target - self.start)


def plan_steps(legs) -> tuple[int, float]:
    """``(number of steps, time between two steps)`` for ``legs`` together."""
    legs = list(legs)
    if all(leg.distance <= leg.threshold for leg in legs):
        return 1, 0.0
    duration = max(leg.distance / leg.rate for leg in legs)
    steps = max(1, *(math.ceil(duration / leg.interval - 1e-9) for leg in legs))
    return steps, duration / steps


class RampGroup:
    """``on_step(values)`` receives ``{key: value}`` of all outputs after each
    completed step, on the thread of the member that completed it, and
    ``should_stop()`` is asked by every member before each step; both must
    return quickly."""

    def __init__(
        self,
        members: int,
        *,
        on_step: Callable[[dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ):
        self._cv = threading.Condition()
        self._on_step = on_step
        self._should_stop = should_stop
        self._legs: list = [None] * members
        self._written = [-1] * members  # last completed step; 0 = joined
        self._granted = 0  # the latest step a member may write
        self._began = 0.0  # start of the latest write of the step in progress
        self._values: dict = {}
        self.steps = 0
        self._period = 0.0
        self.abort_reason = ""
        self.stop_requested = False  # ``should_stop()`` ended the move
        self.reading: set[int] = set()  # members that began to read their start values
        self.unread: set[int] = set()  # members whose start values cannot be read

    # --- the caller -------------------------------------------------------

    def attach(self, index: int, future) -> None:
        """``future`` is the operation of member ``index``."""
        future.add_done_callback(lambda done: self._ended(index, done.result()))

    # --- the members (Runner threads) -------------------------------------

    def cannot_read(self, index: int) -> None:
        """The start values of member ``index`` cannot be read; ignored once
        it has them."""
        with self._cv:
            if self._written[index] < 0:
                self.unread.add(index)

    def join(self, index: int, legs: dict) -> None:
        """Member ``index`` is ready to move its outputs, ``{key: Leg}`` with
        the keys ``(index, parameter name)``."""
        with self._cv:
            self._legs[index] = dict(legs)
            self._written[index] = 0
            self._values.update({key: leg.start for key, leg in legs.items()})
            if all(joined is not None for joined in self._legs):
                self.steps, self._period = plan_steps(
                    leg for member in self._legs for leg in member.values()
                )
            self._cv.notify_all()

    def wait_turn(self, step: int, stop_reason: Callable[[], str | None], waiting: Callable[[], None]) -> str | None:
        """Wait until ``step`` may be written. Returns None, or the reason to
        stop. ``stop_reason()`` is the member's own reason to stop, and
        ``waiting()`` is called now and then while the others are behind."""
        while True:
            own = stop_reason()
            if own is not None:
                self.abort(own)
            wanted = self._should_stop is not None and self._should_stop()
            with self._cv:
                if wanted and not self.abort_reason and step > self._granted:
                    self.abort_reason = "stop requested"
                    self.stop_requested = True
                    self._cv.notify_all()
                if own is not None:
                    return own
                if self.abort_reason and not (self.stop_requested and step <= self._granted):
                    return self.abort_reason
                remaining = CHECK_INTERVAL_S
                if self.steps and min(self._written) >= step - 1:
                    due = self._began + self._period if step > 1 else 0.0
                    remaining = due - time.monotonic()
                    if remaining <= 0:
                        self._granted = max(self._granted, step)
                        return None
                self._cv.wait(min(remaining, CHECK_INTERVAL_S))
            waiting()

    def value(self, leg: Leg, step: int) -> float:
        """Where ``leg`` is after ``step``."""
        if step >= self.steps:
            return leg.target
        return leg.start + (leg.target - leg.start) * step / self.steps

    def wrote(self, index: int, step: int, began: float, values: dict) -> None:
        """Member ``index`` completed ``step``; its write began at ``began``."""
        with self._cv:
            self._written[index] = step
            self._began = max(self._began, began)
            self._values.update(values)
            complete = dict(self._values) if min(self._written) == step else None
            self._cv.notify_all()
        if complete is not None and self._on_step is not None:
            self._on_step(complete)

    def abort(self, reason: str) -> None:
        """No member starts another step. The first reason stays."""
        with self._cv:
            if not self.abort_reason:
                self.abort_reason = reason or "stopped"
            self._cv.notify_all()

    def _ended(self, index: int, result) -> None:
        with self._cv:
            finished = self.steps and self._written[index] >= self.steps
        if not finished:
            self.abort(result.reason or "another output of the move ended early")
