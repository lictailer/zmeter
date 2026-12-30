"""The device Runner: one worker thread and one priority queue per device
(ADR 004, decision 5).

Every call to a declarative device goes through its Runner, which

* serializes driver calls on one thread, so a driver never sees two calls at
  once;
* orders queued work by priority (stop, scan, panel, poll) and FIFO within a
  priority;
* checks every write against the declared device limit before the driver is
  called, for every source, the panel included;
* bounds every call: each operation has a deadline counted from submission.
  An operation that has not started by its deadline never runs. One that is
  still running gets ``Result.timeout`` and the device becomes "state
  unknown" until the next successful read. The stuck driver call is not
  killed; its late result is logged and discarded. There are no retries;
* owns the lifecycle (connect, disconnect, reset, scan admission, shutdown).
  A connect is verified (ADR 005): driver connect, ``identify()``, the
  identity check against ``identity_contains`` (skipped once with
  ``accept_identity=True``), then the first reads. A failed or wrong identity
  disconnects the driver and sends nothing else;
* publishes ``ValueChanged``, ``StateChanged`` and ``LogEntry`` events on an
  ``EventBus``, in the order they happen, from one of its own threads and
  before the caller's future completes. Subscribers must return quickly and
  must not wait on the Runner (the Qt layer re-emits through queued signals).

Callers get a ``Future`` of ``Result`` from ``submit``; ``get``, ``set``,
``call``, ``set_many``, ``connect`` and ``disconnect`` wait for it. A call made
from the Runner's own thread (an action that reads a parameter) runs inline
instead of deadlocking on its own queue.

Behaviors that make the Runner safe for real instruments (phase 1, PR 5):

* a write to a parameter that declares a ``Ramp`` is stepped on the worker in
  equal steps of at most ``rate * interval``; every step passes the limit
  check, checks for cancellation and publishes ``Progress``. The declared rate
  is an upper bound: slow I/O makes the ramp slower, never the steps larger.
  No readback is compared per step. A move within the ramp's ``threshold``
  of the read start value is one write. A ramp that is stopped returns
  ``Result.cancelled`` with the last written value;
* ``Operation.ramp_together`` ramps outputs in step with other Runners
  (``zcore/ramp_group.py``): the same start, limit and history rules, but the
  steps come from the group's plan;
* ``cancel()`` stops a ramp or a stable wait in progress at its next step;
  ``force_stop()`` also calls ``stop_hardware()`` on the caller's thread
  without queueing, drops every queued operation, and then applies the
  declared safe values (the only moment at which they are written);
* parameters that declare ``poll`` are read at the lowest priority, at most
  one pending poll per parameter, paused (nested) by ``pause_polling()`` and
  while a scan holds the device;
* safe values are written, through the same limit and ramp path, only
  after a force stop. Disconnect and shutdown write none: the outputs stay
  exactly where they are (owner's rule of 2026-12-11; some setups have no
  real safe value);
* one hardware read of a ``MultiParameter`` serves each component once per
  source, within ``multi_cache_age_s``;
* ``wait_stable()`` honours ``Stable`` and is cancellable;
* ``history()`` answers the last value written to a parameter since the
  connect, whoever wrote it (scan, queue, panel, the last step of a stopped
  ramp). A parameter not written since the connect is read once.

Qt-free and hardware-free, like the rest of ``zcore``.
"""

import heapq
import itertools
import math
import numbers
import os
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from .devices import ArrayParameter, Choice, Device, MultiParameter, Parameter, Trigger, Unlimited
from .devices.device import STANDARD_ACTIONS
from .events import (
    ERROR,
    INFO,
    WARNING,
    EventBus,
    LogEntry,
    Progress,
    ScanAdmission,
    StateChanged,
    ValueChanged,
)
from .ramp_group import Leg, RampGroup
from .results import Result

DEFAULT_TIMEOUT_S = 10.0
# Extra time the Runner gives a connect beyond the declared connect timeout, so
# a driver that honours its own timeout fails cleanly before the Runner gives up.
CONNECT_GRACE_S = 2.0

# The reason of a connect refused by the identity check starts with this text.
WRONG_INSTRUMENT = "wrong instrument"
ACCEPT_IDENTITY = "accept_identity"
# How long begin_scan() and shutdown() wait by default.
DEFAULT_QUIESCE_S = 5.0
# How long one hardware read of a MultiParameter may serve its components.
DEFAULT_MULTI_CACHE_AGE_S = 1.0
# Bounds of the sampling interval of wait_stable().
STABLE_SAMPLE_MIN_S = 0.05
STABLE_SAMPLE_MAX_S = 0.5

LIMIT_REJECTION = "outside device limit"


class Priority(IntEnum):
    """Queue priority; lower runs first."""

    STOP = 0
    SCAN = 1
    PANEL = 2
    POLL = 3


class Source(str, Enum):
    """Who asked for an operation. Recorded on every write and read event."""

    SCAN = "scan"
    PANEL = "panel"
    POLL = "poll"
    TEST = "test"
    RUNNER = "runner"  # reads the Runner makes itself (after connect and reset)
    QUEUE = "queue"  # a queue manual set (through the channel service)
    ROUTER = "router"  # the device command router (coordinators such as autofocus)


DEFAULT_PRIORITY = {
    Source.SCAN: Priority.SCAN,
    Source.PANEL: Priority.PANEL,
    Source.POLL: Priority.POLL,
    Source.TEST: Priority.PANEL,
    Source.RUNNER: Priority.PANEL,
    Source.QUEUE: Priority.SCAN,
    Source.ROUTER: Priority.SCAN,
}
# Sources whose writes and actions a halt (scan Stop, force stop) refuses.
HALT_REFUSED_SOURCES = frozenset({Source.SCAN, Source.QUEUE, Source.ROUTER})


class DeviceState(str, Enum):
    """What the device is doing, as shown in the panel. ``UNKNOWN`` is shown
    as "state unknown": a call timed out or failed, and the device has not
    been read successfully since."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    IDLE = "idle"
    BUSY = "busy"
    ERROR = "error"
    UNKNOWN = "unknown"


class Kind(str, Enum):
    GET = "get"
    SET = "set"
    SET_MANY = "set_many"
    CALL = "call"
    CONNECT = "connect"
    DISCONNECT = "disconnect"
    SAFE = "safe"  # write the declared safe values, then read everything again
    ARRAY_INFO = "array_info"  # current shape and axis values of an ArrayParameter
    RAMP_TOGETHER = "ramp_together"  # ramp parameters in step with other Runners


# Kinds that move or change the instrument: a halt drops the queued ones.
WRITE_KINDS = frozenset({Kind.SET, Kind.SET_MANY, Kind.CALL, Kind.RAMP_TOGETHER})


def _check_timeout(timeout):
    if timeout is None:
        return
    if not (
        isinstance(timeout, numbers.Real)
        and not isinstance(timeout, bool)
        and math.isfinite(timeout)
        and timeout > 0
    ):
        raise ValueError(f"timeout must be a finite number of seconds > 0, got {timeout!r}")


def _check_name(name):
    if not (isinstance(name, str) and name):
        raise ValueError(f"operation name must be a non-empty string, got {name!r}")


@dataclass(frozen=True)
class Operation:
    """One request to a device. Build it with the constructors
    (``Operation.get("bias", source="scan")``) and pass it to
    ``Runner.submit``. ``timeout`` overrides the declared or default timeout,
    in seconds, counted from submission."""

    kind: Kind
    name: str | None = None
    value: Any = None
    args: tuple = ()
    source: Source = Source.TEST
    timeout: float | None = None

    def __post_init__(self):
        object.__setattr__(self, "kind", Kind(self.kind))
        object.__setattr__(self, "source", Source(self.source))
        object.__setattr__(self, "args", tuple(self.args))
        _check_timeout(self.timeout)

    @classmethod
    def get(cls, name, *, source, timeout=None):
        _check_name(name)
        return cls(Kind.GET, name, source=source, timeout=timeout)

    @classmethod
    def set(cls, name, value, *, source, timeout=None):
        _check_name(name)
        return cls(Kind.SET, name, value, source=source, timeout=timeout)

    @classmethod
    def set_many(cls, values, *, source, timeout=None):
        pairs = tuple(dict(values).items())
        if not pairs:
            raise ValueError("set_many needs at least one value")
        for name, _value in pairs:
            _check_name(name)
        return cls(Kind.SET_MANY, None, pairs, source=source, timeout=timeout)

    @classmethod
    def ramp_together(cls, values, group: RampGroup, index: int, *, source, timeout=None):
        """Ramp the parameters ``{name: target}`` as member ``index`` of
        ``group``. Each of them must declare a ramp."""
        pairs = tuple(dict(values).items())
        if not pairs:
            raise ValueError("ramp_together needs at least one value")
        for name, _value in pairs:
            _check_name(name)
        return cls(Kind.RAMP_TOGETHER, None, pairs, args=(group, index), source=source, timeout=timeout)

    @classmethod
    def call(cls, name, *args, source, timeout=None):
        _check_name(name)
        return cls(Kind.CALL, name, args=args, source=source, timeout=timeout)

    @classmethod
    def connect(cls, address, *, source, timeout=None, accept_identity=False):
        """``timeout`` is the connect timeout passed to the device; by default
        the device's ``Connection.timeout_s``. ``accept_identity=True`` is the
        operator's "Connect anyway": a wrong identity is accepted for this
        connect and logged (ADR 005)."""
        args = (ACCEPT_IDENTITY,) if accept_identity else ()
        return cls(Kind.CONNECT, None, address, args=args, source=source, timeout=timeout)

    @classmethod
    def disconnect(cls, *, source, timeout=None):
        return cls(Kind.DISCONNECT, source=source, timeout=timeout)

    @classmethod
    def array_info(cls, name, *, source, timeout=None):
        """Read the current shape and axis values of the array ``name``:
        ``{"shape": (n, ...), "axis_values": <reference result or None>}``.
        A fixed shape is returned without a driver call."""
        _check_name(name)
        return cls(Kind.ARRAY_INFO, name, source=source, timeout=timeout)

    @classmethod
    def safe_state(cls, *, source, timeout=None):
        """Write every declared safe value, then read every parameter again.
        ``force_stop()`` queues this after stopping the hardware."""
        return cls(Kind.SAFE, source=source, timeout=timeout)

    def describe(self) -> str:
        if self.kind is Kind.GET:
            return f"get {self.name}"
        if self.kind is Kind.SET:
            return f"set {self.name}={self.value!r}"
        if self.kind is Kind.SET_MANY:
            return "set " + ", ".join(f"{name}={value!r}" for name, value in self.value)
        if self.kind is Kind.RAMP_TOGETHER:
            return "ramp together " + ", ".join(f"{name}={value!r}" for name, value in self.value)
        if self.kind is Kind.CALL:
            return f"{self.name}({', '.join(repr(arg) for arg in self.args)})"
        if self.kind is Kind.CONNECT:
            if ACCEPT_IDENTITY in self.args:
                return f"connect to {self.value!r} (identity check skipped)"
            return f"connect to {self.value!r}"
        if self.kind is Kind.SAFE:
            return "apply safe values"
        if self.kind is Kind.ARRAY_INFO:
            return f"array info {self.name}"
        return "disconnect"


class ResultFuture(Future):
    """A ``concurrent.futures.Future`` that always ends with a ``Result``.

    It cannot be cancelled from outside: a queued operation ends as
    ``Result.cancelled`` only when the Runner cancels it (disconnect, scan
    start, shutdown), so ``result()`` never raises ``CancelledError``.
    """

    def cancel(self):
        return False


@dataclass(frozen=True)
class StopReport:
    """What ``Runner.force_stop()`` did.

    * ``hardware``: the result of ``stop_hardware()`` (ok when the device has
      none to call);
    * ``stopped``: ``{parameter: value}`` for each ramp that was interrupted,
      with the last value written (the start value if no step was written);
    * ``quiesced``: False if the operation running at the stop did not end
      within the bound (a driver call is stuck);
    * ``safe``: the future of the queued safe-state operation (safe values,
      then a read of every parameter), or None when the device is not
      connected.
    """

    hardware: Result
    stopped: dict = field(default_factory=dict)
    quiesced: bool = True
    safe: "ResultFuture | None" = None


def _is_number(value) -> bool:
    return isinstance(value, numbers.Real) and not isinstance(value, bool)


def check_write(parameter: Parameter, value) -> tuple[bool, Any]:
    """Check a value for a write to ``parameter`` before any driver call.

    Returns ``(True, value)`` with the value converted to the declared type
    (``3.0`` becomes ``3`` for an ``int``, ``8.0`` the option ``8`` of a numeric
    ``Choice``), or ``(False, reason)``. Out-of-range, non-finite and
    not-an-option values give a reason that starts with "outside device
    limit"; a value of the wrong type gives "invalid value".
    """
    dtype = parameter.dtype
    original = value
    if isinstance(dtype, Choice):
        if dtype.is_numeric:
            if not _is_number(value):
                return False, f"invalid value: {value!r} is not a number"
            if not math.isfinite(value):
                return False, f"{LIMIT_REJECTION}: {value!r} is not finite"
        elif not isinstance(value, str):
            return False, f"invalid value: {value!r} is not a string"
        for option in dtype.values:
            if option == value:
                return True, option
        return False, f"{LIMIT_REJECTION}: {value!r} is not one of {list(dtype.values)!r}"
    if dtype in (float, int):
        if not _is_number(value):
            return False, f"invalid value: {value!r} is not a number"
        if not math.isfinite(value):
            return False, f"{LIMIT_REJECTION}: {value!r} is not finite"
        if dtype is int:
            if not float(value).is_integer():
                return False, f"invalid value: {value!r} is not an integer"
            value = int(value)
        else:
            value = float(value)
        limits = parameter.limits
        if not isinstance(limits, Unlimited):
            low, high = limits
            if not low <= value <= high:
                unit = f" {parameter.unit}" if parameter.unit else ""
                return False, f"{LIMIT_REJECTION}: {original!r} is not within [{low!r}, {high!r}]{unit}"
        return True, value
    if dtype is bool:
        if not isinstance(value, bool):
            return False, f"invalid value: {value!r} is not True or False"
        return True, value
    if dtype is str:
        if not isinstance(value, str):
            return False, f"invalid value: {value!r} is not a string"
        return True, value
    if dtype is Path:
        if not isinstance(value, (str, os.PathLike)):
            return False, f"invalid value: {value!r} is not a path"
        return True, Path(value)
    return False, f"invalid value: unsupported type {dtype!r}"


def _toward_limits(parameter, start, point) -> bool:
    """True when ``start`` lies outside the parameter's limits and ``point``
    lies between ``start`` and the nearer limit (a ramp step that only moves
    the device back toward its allowed range)."""
    limits = parameter.limits
    if not isinstance(limits, tuple) or not (_is_number(point) and math.isfinite(point)):
        return False
    low, high = limits
    if start > high:
        return high < point < start
    if start < low:
        return start < point < low
    return False


# Job states.
_QUEUED = "queued"
_RUNNING = "running"
_DONE = "done"

# Connection states kept by the Runner; "connected" shows as idle, busy or
# state unknown.
_CONNECTED = "connected"


class _Job:
    __slots__ = (
        "operation",
        "priority",
        "seq",
        "timeout_s",
        "deadline",
        "future",
        "state",
        "inline",
        "cancel_gen",
        "hard_gen",
    )

    def __init__(self, operation, priority, seq, timeout_s, deadline, inline=False):
        self.operation = operation
        self.priority = priority
        self.seq = seq
        self.timeout_s = timeout_s
        self.deadline = deadline
        self.future = ResultFuture()
        self.state = _QUEUED
        self.inline = inline
        # The Runner's cancel generations when the job was queued (or, inline,
        # started): cancel() and halt() change the first, force_stop() both.
        self.cancel_gen = None
        self.hard_gen = None


class _MultiCache:
    """One hardware read of a MultiParameter, for one source."""

    __slots__ = ("time", "values", "consumed")

    def __init__(self, values, consumed):
        self.time = time.monotonic()
        self.values = values
        self.consumed = set(consumed)


@dataclass
class _Outcome:
    """What one executed operation produced. The Runner applies the effects
    only if the operation had not timed out meanwhile."""

    result: Result
    events: list
    unknown: bool | None = None  # True: state unknown; False: cleared by a read
    unknown_reason: str = ""
    link: str | None = None  # new connection state
    link_reason: str = ""
    # Parameters whose safe value could not be written: the state stays
    # unknown until each of them has been read again.
    unconfirmed: tuple = ()
    identity: str = ""  # with link == connected: what identify() answered


class Runner:
    """Serializes every call to one device instance on one worker thread.

    ``Runner(device, name="sim_device_0", bus=bus)`` starts the worker at
    once. ``name`` labels the events (by default the device class name).
    ``default_timeout_s`` bounds an operation whose parameter declares no
    timeout. ``multi_cache_age_s`` bounds how long one MultiParameter read
    serves its components. Call ``shutdown()`` when done.
    """

    def __init__(
        self,
        device,
        *,
        name=None,
        bus=None,
        default_timeout_s=DEFAULT_TIMEOUT_S,
        multi_cache_age_s=DEFAULT_MULTI_CACHE_AGE_S,
    ):
        if not isinstance(device, Device):
            raise TypeError(f"Runner needs a Device instance, got {device!r}")
        _check_timeout(default_timeout_s)
        if default_timeout_s is None:
            raise ValueError("default_timeout_s is required")
        _check_timeout(multi_cache_age_s)
        self.multi_cache_age_s = float(multi_cache_age_s or DEFAULT_MULTI_CACHE_AGE_S)
        self._device = device
        self._spec = type(device).spec()
        self.name = name or self._spec.name
        self.bus = bus if bus is not None else EventBus()
        self.default_timeout_s = float(default_timeout_s)
        self._build_tables()

        self._lock = threading.Lock()
        self._work = threading.Condition(self._lock)  # worker: new job or stop
        self._watch = threading.Condition(self._lock)  # watchdog: new deadline or stop
        self._finished = threading.Condition(self._lock)  # a running job finished
        self._queue = []  # heap of (priority, seq, job)
        self._deadlines = []  # heap of (deadline, seq, job)
        self._seq = itertools.count()
        self._pending = 0  # jobs in state _QUEUED
        self._running = None  # job whose driver call is in progress on the worker
        self._watch_wake_at = None
        self._link = DeviceState.DISCONNECTED.value
        self._link_reason = ""
        self._identity = ""
        self._unknown = False
        self._unknown_reason = ""
        self._in_scan = False
        self._closed = False  # no new operations accepted
        self._shutdown_job = None
        self._stopping = False  # worker exits when the queue is empty
        self._watch_stop = False
        self._published = (DeviceState.DISCONNECTED, "")
        self._outbox = deque()
        self._flusher = None
        # Cancellation: a running ramp or stable wait stops when the generation
        # changes (cancel, force stop, disconnect) or its job has timed out.
        self._cancel_gen = 0
        self._hard_gen = 0  # force_stop() only: also stops safe-value ramps
        self._cancel_reason = ""
        # After halt() or force_stop(): scan writes and actions are refused
        # until the scan engine calls begin_scan() or end_scan().
        self._halted = False
        self._unconfirmed = set()
        self._cancel_cv = threading.Condition(self._lock)
        self._stopped_ramps = {}  # ramps interrupted since the last force stop
        # Polling (scheduled by the watchdog thread).
        self._poll_pause = 0
        self._poll_jobs = {}  # name -> last queued poll job
        self._poll_errors = {}  # name -> last poll failure reported in the log
        start = time.monotonic()
        self._polls = [
            (start + parameter.poll, name)
            for name, parameter in self._spec.parameters.items()
            if parameter.poll is not None
        ]
        heapq.heapify(self._polls)
        self._multi_cache = {}  # worker thread only: MultiParameter reads
        # Last written value of each parameter since the connect, and the one
        # read history() made for a parameter not written yet.
        self._written = {}
        self._first_read = {}

        self._thread = threading.Thread(
            target=self._work_loop, name=f"zmeter-runner-{self.name}", daemon=True
        )
        self._watchdog = threading.Thread(
            target=self._watch_loop, name=f"zmeter-runner-{self.name}-watchdog", daemon=True
        )
        self._thread.start()
        self._watchdog.start()

    def __repr__(self):
        return f"<Runner {self.name!r} {self.state.value}>"

    def _build_tables(self):
        spec = self._spec
        readable = {}
        for name, parameter in spec.parameters.items():
            if parameter.is_readable:
                readable[name] = ("parameter", parameter, None)
        for name, multi in spec.multis.items():
            readable[name] = ("multi", multi, None)
            for component in multi.components:
                readable[component] = ("component", multi, component)
        for name, array in spec.arrays.items():
            readable[name] = ("array", array, None)
        self._readable = readable
        settable = {name: p for name, p in spec.parameters.items() if p.is_settable}
        settable.update(spec.triggers)
        self._settable = settable
        actions = {name: 0 for name in spec.actions}
        actions.update({name: STANDARD_ACTIONS[name] for name in spec.standard_actions})
        self._actions = actions

    # --- public state ---

    @property
    def device(self) -> Device:
        return self._device

    @property
    def spec(self):
        return self._spec

    @property
    def state(self) -> DeviceState:
        with self._lock:
            return self._state_locked()[0]

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._link == _CONNECTED

    @property
    def identity(self) -> str:
        """What ``identify()`` answered at the last successful connect; empty
        while disconnected (ADR 005)."""
        with self._lock:
            return self._identity if self._link == _CONNECTED else ""

    @property
    def is_busy(self) -> bool:
        """An operation is running or waiting."""
        with self._lock:
            return self._running is not None or self._pending > 0

    @property
    def in_scan(self) -> bool:
        with self._lock:
            return self._in_scan

    @property
    def halted(self) -> bool:
        """``halt()`` or ``force_stop()`` refuses scan writes and actions
        until the next ``begin_scan()`` or ``end_scan()``."""
        with self._lock:
            return self._halted

    @property
    def polling_paused(self) -> bool:
        with self._lock:
            return self._poll_pause > 0

    # --- submitting work ---

    def submit(self, operation: Operation, priority: Priority | None = None) -> ResultFuture:
        """Queue ``operation`` and return a future of its ``Result``.

        ``priority`` defaults to the operation's source (scan, panel, poll).
        The future always completes: with the result, with
        ``Result.timeout`` at the deadline, or with ``Result.cancelled`` if
        the Runner drops the operation.
        """
        if not isinstance(operation, Operation):
            raise TypeError(f"submit needs an Operation, got {operation!r}")
        priority = DEFAULT_PRIORITY[operation.source] if priority is None else Priority(priority)
        timeout_s = self._timeout_for(operation)
        if threading.get_ident() == self._thread.ident:
            return self._run_inline(operation, priority, timeout_s)
        resolved = []
        with self._lock:
            refusal = self._refusal_locked(operation)
            if self._closed:
                refusal = "the device Runner is shut down"
            if refusal is not None:
                job = _Job(operation, priority, None, timeout_s, None)
                job.state = _DONE
                resolved.append((job, Result.failed(refusal)))
            else:
                job, cancelled = self._enqueue_locked(operation, priority, timeout_s)
                resolved.extend(cancelled)
        self._resolve(resolved)
        return job.future

    def get(self, name, *, source, timeout=None, priority=None) -> Result:
        return self.submit(Operation.get(name, source=source, timeout=timeout), priority).result()

    def set(self, name, value, *, source, timeout=None, priority=None) -> Result:
        operation = Operation.set(name, value, source=source, timeout=timeout)
        return self.submit(operation, priority).result()

    def set_many(self, values, *, source, timeout=None, priority=None) -> Result:
        operation = Operation.set_many(values, source=source, timeout=timeout)
        return self.submit(operation, priority).result()

    def call(self, name, *args, source, timeout=None, priority=None) -> Result:
        operation = Operation.call(name, *args, source=source, timeout=timeout)
        return self.submit(operation, priority).result()

    def connect(self, address, *, source, timeout=None, accept_identity=False) -> Result:
        operation = Operation.connect(address, source=source, timeout=timeout,
                                      accept_identity=accept_identity)
        return self.submit(operation).result()

    def disconnect(self, *, source, timeout=None) -> Result:
        return self.submit(Operation.disconnect(source=source, timeout=timeout)).result()

    def wait_stable(self, name, *, source, target=None, timeout=None) -> Result:
        """Wait until the readout of ``name`` stays inside its ``Stable``
        tolerance for ``Stable.duration_s``.

        With a ``target`` (by default the last value written to ``name``
        through this Runner) every reading must lie within the tolerance of
        the target; without one, the readings must stay within the tolerance
        of each other. The wait gives up after ``timeout`` (default
        ``Stable.timeout_s``) with ``Result.timeout``, and ``cancel()`` or
        ``force_stop()`` end it with ``Result.cancelled``; both carry no
        device fault. A failed read ends it with that read's result.

        Runs on the caller's thread and reads through the queue, so it never
        holds the device between readings. Blocks: never call it from the GUI
        thread.
        """
        parameter = self._spec.parameters.get(name)
        if parameter is None or parameter.stable is None:
            return Result.failed(f"{name!r} declares no Stable on {self.name}")
        _check_timeout(timeout)
        stable = parameter.stable
        with self._lock:
            gen = self._cancel_gen
            if target is None:
                target = self._written.get(name)
        start = time.monotonic()
        give_up = start + (timeout or stable.timeout_s)
        interval = min(STABLE_SAMPLE_MAX_S, max(STABLE_SAMPLE_MIN_S, stable.duration_s / 10))
        window_start = None
        low = high = None
        last = None
        while True:
            with self._lock:
                if self._cancel_gen != gen:
                    return Result.cancelled(
                        value=last, reason=f"stable wait for {name} cancelled: {self._cancel_reason}"
                    )
            reading = self.get(name, source=source)
            if not reading.is_ok:
                return reading
            last = reading.value
            now = time.monotonic()
            if target is not None:
                inside = abs(last - target) <= stable.tolerance
                if not inside:
                    window_start = None
                elif window_start is None:
                    window_start = now
            else:
                if window_start is not None and max(high, last) - min(low, last) <= stable.tolerance:
                    low, high = min(low, last), max(high, last)
                else:
                    window_start, low, high = now, last, last
            if window_start is not None and now - window_start >= stable.duration_s:
                return Result.ok(last)
            if now >= give_up:
                around = f"of {target!r}" if target is not None else "of each other"
                return Result.timeout(
                    f"{name} not stable within {stable.tolerance:g} {around} for "
                    f"{stable.duration_s:g} s after {now - start:.3g} s (last reading {last!r})"
                )
            with self._lock:
                self._cancel_cv.wait_for(
                    lambda: self._cancel_gen != gen, min(interval, max(0.0, give_up - now))
                )

    # --- history ---

    def history(self, name, *, source, timeout=None, fresh=False) -> Result:
        """The last value written to ``name`` since the connect, whoever
        wrote it, without asking the instrument. When nothing was written yet
        the parameter is read once and that value is kept. Fails when it is
        unknown: not connected, or not written and without ``get``. A change
        made on the instrument's front panel is not seen, unless ``fresh``
        asks to read the parameter now; that value is kept then."""
        if not self.has_history(name):
            return Result.failed(f"{name!r} is not a settable parameter of {self.name}")
        with self._lock:
            if self._link != _CONNECTED:
                return Result.failed("device is not connected")
            before = self._written.get(name, self._first_read.get(name))
            if before is not None and not (fresh and self._spec.parameters[name].is_readable):
                return Result.ok(before)
        if not self._spec.parameters[name].is_readable:
            return Result.failed(f"{name} was not set since the connect and cannot be read")
        result = self.get(name, source=source, timeout=timeout)
        if result.is_ok:
            with self._lock:
                known = self._written.get(name)
                if known is not None and known != before:  # written while it was being read
                    return Result.ok(known)
                (self._first_read if known is None else self._written)[name] = result.value
        return result

    def known_history(self, name):
        """What ``history()`` answers without reading, or None."""
        with self._lock:
            return self._written.get(name, self._first_read.get(name))

    def has_history(self, name) -> bool:
        parameter = self._spec.parameters.get(name)
        return parameter is not None and parameter.is_settable

    def ramps(self, name) -> bool:
        """True when ``name`` is a parameter that declares a ramp."""
        parameter = self._spec.parameters.get(name)
        return parameter is not None and parameter.is_settable and parameter.ramp is not None

    def _note_written(self, name, value):
        with self._lock:
            self._written[name] = value

    def _forget_locked(self, names):
        """The value of ``names`` is not certain any more (a failed or timed
        out write): history() reads it again."""
        for name in names:
            self._written.pop(name, None)
            self._first_read.pop(name, None)

    def _forget(self, *names):
        with self._lock:
            self._forget_locked(names)

    def _forget_all(self):
        with self._lock:
            self._written.clear()
            self._first_read.clear()

    # --- scan admission and shutdown ---

    def begin_scan(self, timeout_s: float = DEFAULT_QUIESCE_S) -> bool:
        """A scan takes the device: polling pauses, connect, disconnect,
        ``reset()`` and ``self_test()`` are refused, and a panel call already
        in progress gets up to ``timeout_s`` to finish. Returns False if it
        did not (the scan must not start). Other panel calls keep working
        during the scan and take turns with it. Calling it again is
        harmless."""
        _check_timeout(timeout_s)
        until = time.monotonic() + timeout_s
        with self._lock:
            self._halted = False
            if not self._in_scan:
                self._in_scan = True
                self._poll_pause += 1
                self._outbox.append(ScanAdmission(self.name, True))
            resolved = self._cancel_queued_locked(
                lambda op: self._refusal_locked(op) is not None or op.source is Source.POLL,
                "cancelled: a scan started",
            )
            quiesced = True
            while self._running is not None and self._running.operation.source is Source.PANEL:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    quiesced = False
                    break
                self._finished.wait(remaining)
        self._resolve(resolved)
        return quiesced

    def end_scan(self) -> None:
        """The scan has released the device; every panel call is accepted
        again and polling resumes (unless paused otherwise). Calling it again
        is harmless."""
        with self._lock:
            self._halted = False
            if self._in_scan:
                self._in_scan = False
                self._poll_pause -= 1
                self._outbox.append(ScanAdmission(self.name, False))
                self._watch.notify_all()
        self._flush()

    # --- polling ---

    def pause_polling(self) -> None:
        """Stop polling until the matching ``resume_polling()``. Calls nest;
        a scan holds one pause of its own. Queued polls are dropped."""
        with self._lock:
            self._poll_pause += 1
            resolved = self._cancel_queued_locked(
                lambda op: op.source is Source.POLL, "cancelled: polling paused"
            )
        self._resolve(resolved)

    def resume_polling(self) -> None:
        """Undo one ``pause_polling()``. An unmatched call is ignored."""
        with self._lock:
            floor = 1 if self._in_scan else 0
            if self._poll_pause > floor:
                self._poll_pause -= 1
                self._watch.notify_all()

    # --- stopping ---

    def cancel(self, reason: str = "cancelled") -> None:
        """Stop a ramp or a stable wait in progress at its next step; a ramp
        still waiting in the queue stops before its first step. Does not call
        ``stop_hardware()``, drops nothing else from the queue, writes no
        safe values and does not stop the safe values being written after a
        force stop. Never blocks; safe to call from the GUI thread."""
        with self._lock:
            self._cancel_locked(reason)

    def _cancel_locked(self, reason, *, hard=False):
        self._cancel_gen += 1
        if hard:
            self._hard_gen += 1
        self._cancel_reason = reason
        self._cancel_cv.notify_all()

    def halt(self, reason: str = "scan stopped") -> Result:
        """Stop motion now and keep the outputs where they are (a scan Stop).

        1. Refuse further scan writes and actions until the scan engine calls
           ``begin_scan()`` or ``end_scan()`` (reads stay allowed), so a scan
           thread that has not seen its stop flag yet cannot move the device
           again.
        2. Stop a ramp or stable wait in progress at its next step and drop
           every queued write, ramp and action (reads, connect and disconnect
           stay queued).
        3. Call ``device.stop_hardware()`` on this thread when the device has
           one, while another driver call may still be in progress.

        Writes no safe values and does not wait for the call in progress, so
        it returns at once (plus ``stop_hardware()`` itself, which the device
        contract requires to be quick). Returns the result of
        ``stop_hardware()``, ok when there is none to call.
        """
        if threading.get_ident() == self._thread.ident:
            raise RuntimeError("Runner.halt() cannot be called from the Runner's own thread")
        with self._lock:
            self._halted = True
            self._cancel_locked(reason)
            resolved = self._cancel_queued_locked(
                lambda op: op.kind in WRITE_KINDS, f"cancelled: {reason}"
            )
            running = self._running
            moving = running is not None and running.operation.kind in WRITE_KINDS
            attached = self._link in (_CONNECTED, DeviceState.CONNECTING.value)
            self._outbox.append(self._log(WARNING, f"Halt ({reason}): outputs kept, scan writes refused"))
        self._resolve(resolved)
        hardware = Result.ok()
        if self._spec.has_stop_hardware and attached:
            try:
                self._device.stop_hardware()
            except Exception as exc:
                message = f"stop_hardware() failed: {type(exc).__name__}: {exc}"
                hardware = Result.failed(message)
                with self._lock:
                    self._outbox.append(self._log(ERROR, message))
            if moving:
                with self._lock:
                    if self._link == _CONNECTED:
                        self._unknown = True
                        self._unknown_reason = "halt: state not confirmed by a read yet"
                    self._note_state_locked()
        self._flush()
        return hardware

    def force_stop(self, timeout_s: float = DEFAULT_QUIESCE_S) -> StopReport:
        """Stop the device now, bypassing the queue.

        1. Cancel a ramp or stable wait in progress (safe-value ramps
           included) and drop every queued operation (from every source). A
           read in progress is answered ``Result.cancelled`` at once; its late
           result is discarded. Scan writes and actions are refused until the
           next ``begin_scan()`` or ``end_scan()``, as after ``halt()``.
        2. Call ``device.stop_hardware()`` on this thread, while another driver
           call may still be in progress (ADR 004: drivers must allow this).
        3. Wait up to ``timeout_s`` for the operation in progress to end.
        4. If connected, queue the safe state at stop priority: the declared
           safe values (through the limit and ramp path), then a read of every
           parameter. Until that read succeeds the device is "state unknown".

        Blocks for at most ``timeout_s`` (plus ``stop_hardware()`` itself), so
        call it from a worker thread, never from the GUI thread.
        """
        _check_timeout(timeout_s)
        if threading.get_ident() == self._thread.ident:
            raise RuntimeError("Runner.force_stop() cannot be called from the Runner's own thread")
        until = time.monotonic() + timeout_s
        with self._lock:
            self._stopped_ramps = {}
            self._halted = True
            self._cancel_locked("force stop", hard=True)
            resolved = self._cancel_queued_locked(lambda op: True, "cancelled: force stop")
            running = self._running
            if running is not None and running.operation.kind is Kind.GET and running.state == _RUNNING:
                running.state = _DONE
                resolved.append((running, Result.cancelled(reason="cancelled: force stop")))
            self._outbox.append(self._log(WARNING, "Force stop"))
        self._resolve(resolved)

        hardware = Result.ok()
        with self._lock:
            attached = self._link in (_CONNECTED, DeviceState.CONNECTING.value)
        if self._spec.has_stop_hardware and attached:
            try:
                self._device.stop_hardware()
            except Exception as exc:
                reason = f"stop_hardware() failed: {type(exc).__name__}: {exc}"
                hardware = Result.failed(reason)
                with self._lock:
                    self._outbox.append(self._log(ERROR, reason))
        with self._lock:
            quiesced = True
            while self._running is not None and self._running is running:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    quiesced = False
                    break
                self._finished.wait(remaining)
            stopped = dict(self._stopped_ramps)
            safe = None
            if self._link == _CONNECTED and not self._closed:
                if self._spec.has_stop_hardware and attached:
                    self._unknown = True
                    self._unknown_reason = "force stop: state not confirmed by a read yet"
                operation = Operation.safe_state(source=Source.RUNNER)
                job, _cancelled = self._enqueue_locked(
                    operation, Priority.STOP, self._timeout_for(operation)
                )
                safe = job.future
            self._note_state_locked()
        self._flush()
        return StopReport(hardware=hardware, stopped=stopped, quiesced=quiesced, safe=safe)

    def shutdown(self, timeout_s: float = DEFAULT_QUIESCE_S) -> bool:
        """Stop the Runner: refuse new operations, cancel queued ones,
        disconnect the device if needed, and join the worker for at most
        ``timeout_s``. Writes no safe values: the outputs stay where they
        are. Returns False if the worker did not stop in time (a driver call
        is stuck; the thread is a daemon and is left behind). A driver
        disconnect that is in progress at ``timeout_s`` is waited for until
        it ends or its own deadline passes.
        Calling it again only waits again."""
        _check_timeout(timeout_s)
        if threading.get_ident() == self._thread.ident:
            raise RuntimeError("Runner.shutdown() cannot be called from the Runner's own thread")
        until = time.monotonic() + timeout_s
        resolved = []
        with self._lock:
            if not self._closed:
                self._closed = True
                resolved = self._cancel_queued_locked(lambda op: True, "cancelled: Runner shut down")
                operation = Operation.disconnect(source=Source.RUNNER)
                self._shutdown_job, _ = self._enqueue_locked(
                    operation, Priority.STOP, self._timeout_for(operation)
                )
                # (the queue is already empty, so the disconnect cancels nothing)
                self._stopping = True
                self._work.notify_all()
            disconnect = self._shutdown_job
        self._resolve(resolved)
        self._thread.join(max(0.0, until - time.monotonic()))
        # A driver disconnect that is still in progress keeps the Runner
        # alive past ``timeout_s`` until it ends; the watchdog ends the wait
        # at the disconnect's own deadline if the driver call is stuck.
        while self._thread.is_alive() and disconnect.state == _RUNNING:
            self._thread.join(0.05)
        stopped = not self._thread.is_alive()
        with self._lock:
            self._watch_stop = True
            self._watch.notify_all()
        self._watchdog.join(max(0.0, until - time.monotonic()))
        return stopped

    # --- queue management (call with the lock held) ---

    def _timeout_for(self, operation):
        if operation.kind is Kind.CONNECT:
            return operation.timeout or self._spec.connection.timeout_s
        if operation.timeout is not None:
            return operation.timeout
        declared = None
        if operation.kind is Kind.GET:
            entry = self._readable.get(operation.name)
            if entry is not None and entry[0] in ("parameter", "array"):
                declared = entry[1].timeout
        elif operation.kind is Kind.SET:
            target = self._settable.get(operation.name)
            if isinstance(target, Parameter):
                declared = target.timeout
        return declared or self.default_timeout_s

    def _enqueue_locked(self, operation, priority, timeout_s):
        """Queue one job. Returns ``(job, cancelled)``; ``cancelled`` lists the
        jobs a disconnect dropped, to be resolved once the lock is released."""
        cancelled = []
        seq = next(self._seq)
        bound = timeout_s + (CONNECT_GRACE_S if operation.kind is Kind.CONNECT else 0.0)
        deadline = time.monotonic() + bound
        job = _Job(operation, priority, seq, timeout_s, deadline)
        if operation.kind is Kind.DISCONNECT:
            # A disconnect stops a running ramp, drops everything still
            # waiting and runs next. Safe values being written after a force
            # stop keep going.
            self._cancel_locked("device disconnecting")
            cancelled = self._cancel_queued_locked(lambda op: True, "cancelled: device disconnecting")
            job.priority = priority = Priority.STOP
        job.cancel_gen, job.hard_gen = self._cancel_gen, self._hard_gen
        heapq.heappush(self._queue, (priority, seq, job))
        heapq.heappush(self._deadlines, (deadline, seq, job))
        self._pending += 1
        if self._watch_wake_at is None or deadline < self._watch_wake_at:
            self._watch.notify_all()
        self._work.notify_all()
        self._note_state_locked()
        return job, cancelled

    def _cancel_queued_locked(self, predicate, reason):
        resolved = []
        for _priority, _seq, job in self._queue:
            if job.state == _QUEUED and predicate(job.operation):
                job.state = _DONE
                self._pending -= 1
                resolved.append((job, Result.cancelled(reason=reason)))
        if resolved:
            self._note_state_locked()
        return resolved

    def _refusal_locked(self, operation):
        """Why an operation is refused (a scan holds the device, or a scan,
        queue or router write after a halt), or None. Queue and router writes
        are refused after a halt like scan writes: before phase 2 PR 13 they
        reached the Runner as scan writes through the bridge facade."""
        if (
            self._halted
            and operation.source in HALT_REFUSED_SOURCES
            and operation.kind not in (Kind.GET, Kind.ARRAY_INFO)
        ):
            return "refused: the scan was stopped (halt or force stop)"
        if not self._in_scan:
            return None
        if operation.kind is Kind.CALL and operation.name in ("reset", "self_test"):
            return f"refused: {operation.name}() is not allowed during a scan"
        if operation.source is Source.PANEL and operation.kind in (Kind.CONNECT, Kind.DISCONNECT):
            return "refused: a scan is using the device"
        return None

    # --- state and events ---

    def _state_locked(self):
        if self._link != _CONNECTED:
            return DeviceState(self._link), self._link_reason
        if self._unknown:
            return DeviceState.UNKNOWN, self._unknown_reason
        if self._unconfirmed:
            names = ", ".join(sorted(self._unconfirmed))
            return DeviceState.UNKNOWN, f"safe value not confirmed for {names}"
        if self._running is not None or self._pending:
            return DeviceState.BUSY, ""
        return DeviceState.IDLE, ""

    def _note_state_locked(self):
        current = self._state_locked()
        if current != self._published:
            self._published = current
            self._outbox.append(StateChanged(self.name, current[0].value, current[1]))

    def _log(self, level, message):
        return LogEntry(self.name, level, message)

    def _flush(self):
        """Deliver queued events in order. Only one thread delivers at a time;
        a thread that finds another one delivering leaves its events to it.
        The worker therefore never waits for another thread's subscribers,
        and a nested call from a subscriber does not deadlock on delivery."""
        me = threading.get_ident()
        with self._lock:
            if self._flusher is not None:
                return
            self._flusher = me
        try:
            while True:
                with self._lock:
                    if not self._outbox:
                        self._flusher = None
                        return
                    event = self._outbox.popleft()
                self.bus.publish(event)
        except BaseException:
            with self._lock:
                self._flusher = None
            raise

    def _resolve(self, resolved):
        """Deliver events, then complete futures (so a caller that gets its
        result has normally seen its events already)."""
        self._flush()
        for job, result in resolved:
            try:
                job.future.set_result(result)
            except Exception:
                pass  # already resolved: cannot happen, but never crash a Runner thread

    # --- worker thread ---

    def _work_loop(self):
        while True:
            resolved = []
            with self._lock:
                job = None
                while job is None:
                    while self._queue and self._queue[0][2].state != _QUEUED:
                        heapq.heappop(self._queue)
                    if self._queue:
                        _priority, _seq, job = heapq.heappop(self._queue)
                        self._pending -= 1
                        if job.deadline <= time.monotonic():
                            # Never start an operation whose caller already gave up.
                            job.state = _DONE
                            resolved.append((job, self._not_started(job)))
                            self._note_state_locked()
                            job = None
                            break
                    elif self._stopping:
                        break
                    else:
                        self._work.wait()
                if job is not None:
                    job.state = _RUNNING
                    self._running = job
                    if job.operation.kind is Kind.CONNECT and self._link != _CONNECTED:
                        self._link, self._link_reason = DeviceState.CONNECTING.value, ""
                    self._note_state_locked()
                stop = job is None and not resolved and self._stopping
            if resolved:
                self._resolve(resolved)
                continue
            if stop:
                return
            if job is None:
                continue
            self._flush()
            outcome = self._execute(job)
            self._finish(job, outcome)

    def _run_inline(self, operation, priority, timeout_s):
        job = _Job(operation, priority, None, timeout_s, None, inline=True)
        resolved = []
        with self._lock:
            refusal = self._refusal_locked(operation)
            if refusal is not None:
                job.state = _DONE
                resolved.append((job, Result.failed(refusal)))
            else:
                job.state = _RUNNING
                job.cancel_gen, job.hard_gen = self._cancel_gen, self._hard_gen
        if resolved:
            self._resolve(resolved)
            return job.future
        outcome = self._execute(job)
        self._finish(job, outcome)
        return job.future

    def _finish(self, job, outcome):
        late_connect = False
        with self._lock:
            if not job.inline and self._running is job:
                self._running = None
                if self._in_scan and job.operation.source is Source.PANEL:
                    now = time.monotonic()
                    for _priority, _seq, waiting in self._queue:
                        if waiting.state == _QUEUED:
                            self._postpone_locked(waiting, now)
            late = job.state == _DONE
            if late:
                # The watchdog already answered the caller with a timeout.
                result = outcome.result
                detail = repr(result.value) if result.is_ok else result.reason
                self._outbox.append(
                    self._log(
                        WARNING,
                        f"Late result of {job.operation.describe()} discarded "
                        f"({result.status.value}: {detail})",
                    )
                )
                kind = job.operation.kind
                if kind is Kind.DISCONNECT and outcome.link is not None:
                    # The hardware did disconnect; keep the state truthful.
                    self._link, self._link_reason = outcome.link, outcome.link_reason
                    self._identity = ""
                    self._unknown = False
                late_connect = kind is Kind.CONNECT and result.is_ok
                resolved = []
            else:
                job.state = _DONE
                self._outbox.extend(outcome.events)
                if outcome.link is not None:
                    self._link, self._link_reason = outcome.link, outcome.link_reason
                    self._identity = outcome.identity if outcome.link == _CONNECTED else ""
                    if outcome.link != _CONNECTED:
                        self._unconfirmed.clear()
                if outcome.unconfirmed:
                    self._unconfirmed.update(outcome.unconfirmed)
                if outcome.unknown is not None:
                    self._unknown = outcome.unknown
                    self._unknown_reason = outcome.unknown_reason if outcome.unknown else ""
                resolved = [(job, outcome.result)]
            self._note_state_locked()
            self._finished.notify_all()
        if late_connect:
            # The connect the caller gave up on succeeded after all. Leave the
            # device disconnected, as the "error" state says.
            try:
                self._device.disconnect()
                message = "Late connect undone: device disconnected again"
                level = INFO
            except Exception as exc:
                message = f"Late connect could not be undone: {type(exc).__name__}: {exc}"
                level = ERROR
            with self._lock:
                self._outbox.append(self._log(level, message))
        self._resolve(resolved)

    # --- watchdog thread ---

    def _watch_loop(self):
        while True:
            with self._lock:
                if self._watch_stop:
                    return
                now = time.monotonic()
                resolved = self._expire_locked(now)
                queued = self._schedule_polls_locked(now)
                if not resolved and not queued:
                    while self._deadlines and (
                        self._deadlines[0][2].state == _DONE
                        or self._deadlines[0][0] != self._deadlines[0][2].deadline
                    ):
                        heapq.heappop(self._deadlines)
                    wake = [entry[0] for entry in self._deadlines[:1] + self._polls[:1]]
                    self._watch_wake_at = min(wake) if wake else None
                    wait = None if self._watch_wake_at is None else max(0.0, self._watch_wake_at - now)
                    self._watch.wait(wait)
                    continue
            self._resolve(resolved)

    def _schedule_polls_locked(self, now):
        """Queue the polls that are due: only while connected and not paused,
        and never a second one for a parameter whose poll is still waiting or
        running. Returns True if a poll was queued (its events need a flush)."""
        queued = False
        while self._polls and self._polls[0][0] <= now:
            due, name = heapq.heappop(self._polls)
            interval = self._spec.parameters[name].poll
            if self._link == _CONNECTED and not self._poll_pause and not self._closed:
                previous = self._poll_jobs.get(name)
                if previous is None or previous.state == _DONE:
                    operation = Operation.get(name, source=Source.POLL)
                    job, _cancelled = self._enqueue_locked(
                        operation, Priority.POLL, self._timeout_for(operation)
                    )
                    self._poll_jobs[name] = job
                    queued = True
            following = due + interval
            heapq.heappush(self._polls, (following if following > now else now + interval, name))
        return queued

    def _not_started(self, job):
        message = (
            f"{job.operation.describe()} did not start within {job.timeout_s:g} s; "
            f"the device was busy with an earlier call"
        )
        if job.operation.source is not Source.POLL:  # a skipped poll is not news
            self._outbox.append(self._log(WARNING, message))
        return Result.timeout(message)

    def _touch(self, job):
        """A long operation (ramp, safe state) made progress: its deadline
        moves to one timeout from now. A job that already timed out stays
        timed out."""
        if job.inline:
            return
        with self._lock:
            if job.state != _RUNNING:
                return
            job.deadline = time.monotonic() + job.timeout_s
            heapq.heappush(self._deadlines, (job.deadline, job.seq, job))

    def _postpone_locked(self, job, now):
        """A queued operation gets its full timeout again."""
        job.deadline = now + job.timeout_s
        heapq.heappush(self._deadlines, (job.deadline, job.seq, job))

    def _expire_locked(self, now):
        resolved = []
        running = self._running
        # The time a scan's call spends behind a panel call (a ramp may take
        # minutes) does not count: the panel call has a deadline of its own.
        behind_panel = (
            self._in_scan and running is not None and running.operation.source is Source.PANEL
        )
        while self._deadlines and self._deadlines[0][0] <= now:
            deadline, _seq, job = heapq.heappop(self._deadlines)
            if deadline != job.deadline:
                continue  # superseded by _touch()
            if job.state == _QUEUED and behind_panel:
                self._postpone_locked(job, now)
                continue
            if job.state == _QUEUED:
                job.state = _DONE
                self._pending -= 1
                resolved.append((job, self._not_started(job)))
            elif job.state == _RUNNING:
                job.state = _DONE
                message = (
                    f"{job.operation.describe()} timed out after {job.timeout_s:g} s; "
                    f"no retry"
                )
                if job.operation.kind is Kind.CONNECT:
                    self._link, self._link_reason = DeviceState.ERROR.value, message
                else:
                    self._unknown, self._unknown_reason = True, message
                if job.operation.kind is Kind.SET:
                    self._forget_locked([job.operation.name])
                elif job.operation.kind in (Kind.SET_MANY, Kind.RAMP_TOGETHER):
                    self._forget_locked([name for name, _value in job.operation.value])
                self._outbox.append(self._log(WARNING, message))
                resolved.append((job, Result.timeout(message)))
                self._cancel_cv.notify_all()  # a ramp waiting between steps stops now
        if resolved:
            self._note_state_locked()
        return resolved

    # --- execution (worker thread, lock not held) ---

    def _invoke(self, ref, *args):
        if isinstance(ref, str):
            return getattr(self._device.driver, ref)(*args)
        return ref(self._device, *args)

    def _failure(self, operation, exc, events=None):
        reason = f"{operation.describe()} failed: {type(exc).__name__}: {exc}"
        events = list(events or ())
        events.append(self._log(ERROR, reason))
        return _Outcome(Result.failed(reason), events, unknown=True, unknown_reason=reason)

    def _rejection(self, operation, reason):
        message = f"{operation.describe()} from {operation.source.value} rejected: {reason}"
        return _Outcome(Result.failed(reason), [self._log(WARNING, message)])

    def _execute(self, job) -> _Outcome:
        operation = job.operation
        handler = {
            Kind.GET: self._do_get,
            Kind.SET: self._do_set,
            Kind.SET_MANY: self._do_set_many,
            Kind.CALL: self._do_call,
            Kind.CONNECT: self._do_connect,
            Kind.DISCONNECT: self._do_disconnect,
            Kind.SAFE: self._do_safe,
            Kind.ARRAY_INFO: self._do_array_info,
            Kind.RAMP_TOGETHER: self._do_ramp_together,
        }[operation.kind]
        if operation.kind not in (Kind.GET, Kind.ARRAY_INFO):
            # A write, an action or a lifecycle step can change what the
            # instrument reads: a cached MultiParameter read is stale now.
            self._multi_cache.clear()
        try:
            return handler(job)
        except Exception as exc:  # a bug in the Runner itself; still answer the caller
            return self._failure(operation, exc)

    def _not_connected(self, operation):
        with self._lock:
            connected = self._link == _CONNECTED
        if connected:
            return None
        return _Outcome(Result.failed("device is not connected"), [])

    def _read(self, name, source):
        """Read one readable name. Returns ``(value, events)``; raises on a
        driver error or a value the scan could not store."""
        kind, declaration, component = self._readable[name]
        if kind == "parameter":
            value = self._invoke(declaration.get)
            if declaration.is_numeric and not _is_number(value):
                raise ValueError(f"driver returned {value!r}, not a number")
            with self._lock:
                self._unconfirmed.discard(name)
            return value, [ValueChanged(self.name, name, value, source.value)]
        if kind == "array":
            value = self._invoke(declaration.get)
            return value, [ValueChanged(self.name, name, value, source.value)]
        key = (declaration, source)
        if kind == "component":
            cached = self._multi_cache.get(key)
            if (
                cached is not None
                and component not in cached.consumed
                and time.monotonic() - cached.time <= self.multi_cache_age_s
            ):
                # The hardware read that filled the cache already published
                # this value.
                cached.consumed.add(component)
                return cached.values[component], []
        raw = self._invoke(declaration.get)
        values = tuple(raw)
        if len(values) != len(declaration.components):
            raise ValueError(
                f"driver returned {len(values)} values for {len(declaration.components)} "
                f"components {declaration.components!r}"
            )
        for value in values:
            if not _is_number(value):
                raise ValueError(f"driver returned {value!r}, not a number")
        by_name = dict(zip(declaration.components, values))
        events = [ValueChanged(self.name, c, v, source.value) for c, v in by_name.items()]
        # Each component is served once per source from this read; reading a
        # served component again reads the hardware again. Sources do not
        # share reads, so a scan never gets a value read before its own step.
        consumed = (component,) if kind == "component" else declaration.components
        self._multi_cache[key] = _MultiCache(by_name, consumed)
        return (by_name[component] if kind == "component" else by_name), events

    def _do_get(self, job):
        operation = job.operation
        refusal = self._not_connected(operation)
        if refusal:
            return refusal
        if operation.name not in self._readable:
            return _Outcome(Result.failed(f"{operation.name!r} is not a readable name of {self.name}"), [])
        try:
            value, events = self._read(operation.name, operation.source)
        except Exception as exc:
            outcome = self._failure(operation, exc)
            if operation.source is Source.POLL:
                # A poll that keeps failing is reported once, not every interval.
                if self._poll_errors.get(operation.name) == outcome.result.reason:
                    outcome.events = []
                self._poll_errors[operation.name] = outcome.result.reason
            return outcome
        if operation.source is Source.POLL:
            self._poll_errors.pop(operation.name, None)
        # Only a hardware read clears "state unknown"; a MultiParameter
        # component served from the cache (no events) read nothing new.
        return _Outcome(Result.ok(value), events, unknown=False if events else None)

    def _do_array_info(self, job):
        operation = job.operation
        refusal = self._not_connected(operation)
        if refusal:
            return refusal
        array = self._spec.arrays.get(operation.name)
        if array is None:
            return _Outcome(Result.failed(f"{operation.name!r} is not an array of {self.name}"), [])
        try:
            shape = array.shape if isinstance(array.shape, tuple) else tuple(self._invoke(array.shape))
            axis_values = None if array.axis_values is None else self._invoke(array.axis_values)
        except Exception as exc:
            return self._failure(operation, exc)
        return _Outcome(Result.ok({"shape": shape, "axis_values": axis_values}), [])

    def _refresh(self, source):
        """Read every readable parameter and multi-parameter once (not arrays).
        Returns ``(events, unknown, unknown_reason)`` after the reads."""
        events, unknown, reason = [], False, ""
        names = [n for n, (kind, _d, _c) in self._readable.items() if kind in ("parameter", "multi")]
        for name in names:
            try:
                _value, read_events = self._read(name, source)
            except Exception as exc:
                reason = f"get {name} failed: {type(exc).__name__}: {exc}"
                events.append(self._log(ERROR, reason))
                unknown = True
            else:
                events.extend(read_events)
                unknown, reason = False, ""
        return events, unknown, reason

    def _admission(self, operation):
        with self._lock:
            refusal = self._refusal_locked(operation)
        if refusal is None:
            return None
        return _Outcome(Result.failed(refusal), [])

    def _do_set(self, job):
        operation = job.operation
        refusal = self._not_connected(operation) or self._admission(operation)
        if refusal:
            return refusal
        name, value = operation.name, operation.value
        target = self._settable.get(name)
        if target is None:
            return _Outcome(Result.failed(f"{name!r} is not a settable name of {self.name}"), [])
        if isinstance(target, Trigger):
            if not _is_number(value):
                return self._rejection(operation, f"invalid value: {value!r} is not a number")
            if not math.isfinite(value):
                return self._rejection(operation, f"{LIMIT_REJECTION}: {value!r} is not finite")
            try:
                self._invoke(target.call)
            except Exception as exc:
                return self._failure(operation, exc)
            return _Outcome(Result.ok(value), [ValueChanged(self.name, name, value, operation.source.value)])
        ok, checked = check_write(target, value)
        if not ok:
            return self._rejection(operation, checked)
        if target.ramp is not None:
            return self._ramp(job, name, target, checked, operation.source)
        try:
            self._invoke(target.set, checked)
            if isinstance(target.dtype, Choice) and target.dtype.settle_s:
                time.sleep(target.dtype.settle_s)
        except Exception as exc:
            self._forget(name)
            return self._failure(operation, exc)
        if self._spec.has_stop_hardware and self._stop_reason(job) is not None:
            self._forget(name)  # stop_hardware() may have ended the move early
        else:
            self._note_written(name, checked)
        return _Outcome(Result.ok(checked), [ValueChanged(self.name, name, checked, operation.source.value)])

    # --- ramps (worker thread) ---

    def _cancelled_locked(self, job):
        """True when ``job`` was cancelled after it was queued: the safe
        state after a force stop only by another ``force_stop()``, the others
        by ``cancel()``, ``halt()``, a disconnect or ``force_stop()``."""
        if job.operation.kind is Kind.SAFE:
            return job.hard_gen is not None and self._hard_gen != job.hard_gen
        return job.cancel_gen is not None and self._cancel_gen != job.cancel_gen

    def _stop_reason(self, job):
        """Why a ramp or a wait inside ``job`` must stop now, or None."""
        with self._lock:
            if job.state == _DONE:
                return "it timed out"
            if self._cancelled_locked(job):
                return self._cancel_reason or "cancelled"
        return None

    def _ramp_start(self, parameter):
        start = self._invoke(parameter.get)
        if not (_is_number(start) and math.isfinite(start)):
            raise ValueError(f"driver returned {start!r} as the start value, not a finite number")
        return start

    def _ramp_rate(self, parameter):
        rate = parameter.ramp.rate
        if isinstance(rate, str):
            rate = self._invoke(self._spec.parameters[rate].get)
            if not (_is_number(rate) and math.isfinite(rate) and rate > 0):
                raise ValueError(f"ramp rate {parameter.ramp.rate!r} read {rate!r}, not a positive number")
        return float(rate)

    def _ramp_threshold(self, parameter):
        """The ramp's one-write distance: 0 when none is declared."""
        threshold = parameter.ramp.threshold
        if threshold is None:
            return 0.0
        if isinstance(threshold, str):
            threshold = self._invoke(self._spec.parameters[threshold].get)
            if not (_is_number(threshold) and math.isfinite(threshold) and threshold >= 0):
                raise ValueError(
                    f"ramp threshold {parameter.ramp.threshold!r} read {threshold!r}, "
                    f"not a number >= 0"
                )
        return float(threshold)

    @staticmethod
    def _ramp_points(parameter, start, target, rate, threshold=0.0):
        """The values a ramp writes: equal steps of at most ``rate *
        interval`` from ``start`` (excluded) to ``target`` (included), or
        ``target`` alone when it lies within ``threshold`` of ``start``."""
        span = target - start
        if abs(span) <= threshold:
            return [target]
        largest = rate * parameter.ramp.interval
        count = max(1, math.ceil(abs(span) / largest - 1e-9))
        points = []
        for index in range(1, count + 1):
            value = target if index == count else start + span * index / count
            if parameter.dtype is int:
                value = int(round(value))
                if points and points[-1] == value:
                    continue
                if not points and value == start and index < count:
                    continue
            points.append(value)
        return points

    def _ramp(self, job, name, parameter, target, source):
        """Step ``name`` from its read value to ``target``. Returns an
        ``_Outcome``: ok with the target, cancelled with the last written
        value, or failed (a refused step or a driver error, naming the last
        written value)."""
        operation = job.operation
        try:
            start = self._ramp_start(parameter)
            rate = self._ramp_rate(parameter)
            threshold = self._ramp_threshold(parameter)
        except Exception as exc:
            return self._failure(operation, exc)
        points = self._ramp_points(parameter, start, target, rate, threshold)
        interval = parameter.ramp.interval
        last = None
        for index, point in enumerate(points, 1):
            stop = self._stop_reason(job)
            if stop is not None:
                where = start if last is None else last
                with self._lock:
                    self._stopped_ramps[name] = where
                message = f"Ramp of {name} stopped at {where!r} ({stop}); target was {target!r}"
                events = [self._log(WARNING, message)]
                if last is not None:
                    events.insert(0, ValueChanged(self.name, name, last, source.value))
                return _Outcome(Result.cancelled(value=last, reason=message), events)
            ok, checked = check_write(parameter, point)
            if not ok and _toward_limits(parameter, start, point):
                # The device was found outside its limits: the steps that lie
                # between the start and the limit only move it back in.
                ok, checked = True, parameter.dtype(point)
                if index == 1:
                    with self._lock:
                        self._outbox.append(
                            self._log(
                                WARNING,
                                f"{name} read {start!r}, outside its device limits; "
                                f"ramping back in toward {target!r}",
                            )
                        )
            if not ok:
                written = "nothing written" if last is None else f"last written {last!r}"
                return self._rejection(operation, f"ramp step {index}: {checked} ({written})")
            began = time.monotonic()
            try:
                self._invoke(parameter.set, checked)
            except Exception as exc:
                self._forget(name)
                outcome = self._failure(operation, exc)
                written = "nothing written" if last is None else f"last written {last!r}"
                outcome.result = Result.failed(f"{outcome.result.reason} at ramp step {index} ({written})")
                return outcome
            last = checked
            self._note_written(name, checked)
            self._touch(job)
            with self._lock:
                self._outbox.append(Progress(self.name, name, checked, index / len(points)))
            self._flush()
            if index < len(points):
                with self._lock:
                    self._cancel_cv.wait_for(
                        lambda: job.state == _DONE or self._cancelled_locked(job),
                        max(0.0, began + interval - time.monotonic()),
                    )
        return _Outcome(Result.ok(last), [ValueChanged(self.name, name, last, source.value)])

    def _do_ramp_together(self, job):
        """This device's part of a ``RampGroup`` move. Whatever ends it early
        also stops the other members, before their next step
        (``RampGroup.attach``)."""
        operation = job.operation
        group, index = operation.args
        refusal = self._not_connected(operation)
        if refusal:
            group.cannot_read(index)
            return refusal
        refusal = self._admission(operation)
        if refusal:
            return refusal
        targets = {}
        for name, value in operation.value:
            parameter = self._settable.get(name)
            if not isinstance(parameter, Parameter) or parameter.ramp is None:
                return self._rejection(operation, f"{name!r} declares no ramp")
            ok, checked = check_write(parameter, value)
            if not ok:
                return self._rejection(operation, f"{name}: {checked}")
            targets[name] = checked
        try:
            legs = {}
            for name, target in targets.items():
                parameter = self._settable[name]
                group.reading.add(index)
                try:
                    start = self._ramp_start(parameter)
                except Exception:
                    group.cannot_read(index)
                    raise
                legs[name] = Leg(
                    start,
                    target,
                    self._ramp_rate(parameter),
                    parameter.ramp.interval,
                    self._ramp_threshold(parameter),
                )
        except Exception as exc:
            return self._failure(operation, exc)
        group.join(index, {(index, name): leg for name, leg in legs.items()})
        last = {name: leg.start for name, leg in legs.items()}
        source = operation.source.value
        step = 0
        while step == 0 or step < group.steps:
            step += 1
            stop = group.wait_turn(
                step, lambda: self._stop_reason(job), lambda: self._touch(job)
            )
            if stop is not None:
                with self._lock:
                    self._stopped_ramps.update(last)
                message = f"Ramp of {', '.join(last)} stopped at {last!r} ({stop})"
                events = [ValueChanged(self.name, name, value, source) for name, value in last.items()]
                return _Outcome(
                    Result.cancelled(value=last, reason=message), [*events, self._log(WARNING, message)]
                )
            began = time.monotonic()
            for name, leg in legs.items():
                parameter = self._settable[name]
                value = group.value(leg, step)
                value = round(value) if parameter.dtype is int else float(value)
                if value == last[name] and step < group.steps:
                    continue
                ok, checked = check_write(parameter, value)
                if not ok and not _toward_limits(parameter, leg.start, value):
                    return self._rejection(operation, f"ramp step {step}: {name}: {checked}")
                try:
                    self._invoke(parameter.set, value)
                except Exception as exc:
                    self._forget(name)
                    outcome = self._failure(operation, exc)
                    outcome.result = Result.failed(
                        f"{outcome.result.reason} at ramp step {step} (last written {last[name]!r})"
                    )
                    return outcome
                last[name] = value
                self._note_written(name, value)
                with self._lock:
                    self._outbox.append(Progress(self.name, name, value, step / group.steps))
            self._touch(job)
            self._flush()
            group.wrote(
                index, step, began, {(index, name): value for name, value in last.items()}
            )
        return _Outcome(
            Result.ok(last), [ValueChanged(self.name, name, value, source) for name, value in last.items()]
        )

    # --- safe values (worker thread) ---

    def _apply_safe(self, job, source):
        """Write every declared safe value, through the limit and ramp path.
        Returns ``(events, problems, failed)``: ``failed`` names the
        parameters whose safe value was not written. A problem is logged and
        does not stop the other safe values."""
        events, problems, failed = [], [], []
        for name, parameter in self._spec.parameters.items():
            if parameter.safe is None:
                continue
            ok, checked = check_write(parameter, parameter.safe)
            if not ok:  # cannot happen for a validated declaration
                problems.append(f"{name}: {checked}")
                failed.append(name)
                continue
            if parameter.ramp is not None:
                outcome = self._ramp(job, name, parameter, checked, source)
                events.extend(outcome.events)
                if not outcome.result.is_ok:
                    problems.append(f"{name}: {outcome.result.reason}")
                    failed.append(name)
                continue
            try:
                self._invoke(parameter.set, checked)
            except Exception as exc:
                self._forget(name)
                problems.append(f"{name}: {type(exc).__name__}: {exc}")
                failed.append(name)
                continue
            self._note_written(name, checked)
            events.append(ValueChanged(self.name, name, checked, source.value))
            self._touch(job)
        for problem in problems:
            events.append(self._log(ERROR, f"Safe value not applied: {problem}"))
        if any(p.safe is not None for p in self._spec.parameters.values()) and not problems:
            events.append(self._log(INFO, "Safe values applied"))
        return events, problems, tuple(failed)

    def _do_safe(self, job):
        operation = job.operation
        refusal = self._not_connected(operation)
        if refusal:
            return refusal
        events, problems, failed = self._apply_safe(job, Source.RUNNER)
        read_events, unknown, reason = self._refresh(Source.RUNNER)
        events.extend(read_events)
        if problems:
            # The state stays unknown until each failed parameter is read
            # again, not merely until any read succeeds.
            reason = "safe values not applied: " + "; ".join(problems)
            return _Outcome(
                Result.failed(reason), events, unknown=True, unknown_reason=reason, unconfirmed=failed
            )
        return _Outcome(Result.ok(), events, unknown=unknown, unknown_reason=reason)

    def _do_set_many(self, job):
        operation = job.operation
        refusal = self._not_connected(operation) or self._admission(operation)
        if refusal:
            return refusal
        checked, problems = {}, []
        for name, value in operation.value:
            target = self._settable.get(name)
            if not isinstance(target, Parameter):
                problems.append(f"{name!r} is not a settable parameter of {self.name}")
                continue
            if target.ramp is not None:
                problems.append(f"{name}: set_many does not ramp; write a ramped parameter with set")
                continue
            ok, result = check_write(target, value)
            if ok:
                checked[name] = result
            else:
                problems.append(f"{name}: {result}")
        if problems:
            # All or nothing: no value is written when one is refused.
            return self._rejection(operation, "; ".join(problems))
        source = operation.source.value
        settle = max(
            (
                self._settable[name].dtype.settle_s
                for name in checked
                if isinstance(self._settable[name].dtype, Choice)
            ),
            default=0.0,
        )
        if self._spec.has_write_many:
            try:
                self._device.write_many(dict(checked))
                if settle:
                    time.sleep(settle)
            except Exception as exc:
                self._forget(*checked)
                return self._failure(operation, exc)
            for name, value in checked.items():
                self._note_written(name, value)
            events = [ValueChanged(self.name, n, v, source) for n, v in checked.items()]
            return _Outcome(Result.ok(dict(checked)), events)
        events, written = [], {}
        for name, value in checked.items():
            target = self._settable[name]
            try:
                self._invoke(target.set, value)
                if isinstance(target.dtype, Choice) and target.dtype.settle_s:
                    time.sleep(target.dtype.settle_s)
            except Exception as exc:
                self._forget(name)
                outcome = self._failure(operation, exc, events)
                done = ", ".join(written) or "nothing"
                reason = f"{outcome.result.reason} (already written: {done})"
                outcome.result = Result.failed(reason)
                return outcome
            written[name] = value
            self._note_written(name, value)
            events.append(ValueChanged(self.name, name, value, source))
        return _Outcome(Result.ok(written), events)

    def _do_call(self, job):
        operation = job.operation
        refusal = self._not_connected(operation) or self._admission(operation)
        if refusal:
            return refusal
        name, args = operation.name, operation.args
        if name not in self._actions:
            return _Outcome(Result.failed(f"{name!r} is not an action of {self.name}"), [])
        expected = self._actions[name]
        if len(args) != expected:
            return _Outcome(Result.failed(f"{name}() takes {expected} argument(s), got {len(args)}"), [])
        if name == "set_display" and not isinstance(args[0], bool):
            return _Outcome(Result.failed(f"set_display() needs True or False, got {args[0]!r}"), [])
        try:
            value = getattr(self._device, name)(*args)
        except Exception as exc:
            return self._failure(operation, exc)
        events = [self._log(INFO, f"{operation.describe()} done ({operation.source.value})")]
        if name == "reset":
            self._forget_all()
            read_events, unknown, reason = self._refresh(Source.RUNNER)
            events.extend(read_events)
            return _Outcome(Result.ok(value), events, unknown=unknown, unknown_reason=reason)
        return _Outcome(Result.ok(value), events)

    def _do_connect(self, job):
        """Connect, then ``identify()`` inside the connection timeout, then the
        identity check, then the first reads (ADR 005, decision 6). Nothing
        is read before the identity is accepted; a failed or wrong identity
        disconnects the driver again."""
        operation = job.operation
        with self._lock:
            already = self._link == _CONNECTED
        if already:
            return _Outcome(Result.ok(), [], identity=self.identity)
        address = operation.value
        self._forget_all()  # what was set before this connect says nothing now
        try:
            self._device.connect(address, job.timeout_s)
        except Exception as exc:
            reason = f"{operation.describe()} failed: {type(exc).__name__}: {exc}"
            return _Outcome(
                Result.failed(reason),
                [self._log(ERROR, reason)],
                link=DeviceState.ERROR.value,
                link_reason=reason,
            )
        events = []
        # identify() runs inside the connect's deadline (connection timeout
        # plus CONNECT_GRACE_S): a hanging identify() times the connect out,
        # and a late success is undone like any late connect.
        try:
            identity = self._device.read_identity()
        except Exception as exc:
            return self._refuse_connect(
                events, f"{operation.describe()} failed: identify() {type(exc).__name__}: {exc}"
            )
        expected = self._spec.identity_contains
        if expected and expected not in identity:
            message = (
                f"{WRONG_INSTRUMENT}? {address!r} answered {identity!r}, which does not "
                f"contain {expected!r}"
            )
            if ACCEPT_IDENTITY not in operation.args:
                return self._refuse_connect(events, message)
            events.append(self._log(WARNING, f"Connect anyway: {message}; accepted by the operator"))
        events.append(self._log(INFO, f"Connected to {address!r}: {identity}"))
        read_events, unknown, reason = self._refresh(Source.RUNNER)
        events.extend(read_events)
        for name, parameter in self._spec.parameters.items():
            if isinstance(parameter.limits, Unlimited):
                events.append(
                    self._log(WARNING, f"[Limits] {name} has no device limit: {parameter.limits.reason}")
                )
        return _Outcome(
            Result.ok(), events, unknown=unknown, unknown_reason=reason, link=_CONNECTED,
            identity=identity,
        )

    def _refuse_connect(self, events, reason):
        """The identity was not accepted: disconnect the driver, send nothing
        else, and end in the error state with ``reason``."""
        events.append(self._log(ERROR, reason))
        try:
            self._device.disconnect()
        except Exception as exc:
            events.append(
                self._log(ERROR, f"disconnect after the refused connect failed: {type(exc).__name__}: {exc}")
            )
        return _Outcome(
            Result.failed(reason),
            events,
            link=DeviceState.ERROR.value,
            link_reason=reason,
        )

    def _do_disconnect(self, job):
        """Disconnect the driver and nothing else. No safe value is written
        (also not at shutdown, which disconnects through here): the outputs
        stay exactly where they are."""
        operation = job.operation
        with self._lock:
            link = self._link
        if link == DeviceState.DISCONNECTED.value:
            return _Outcome(Result.ok(), [])
        events = []
        try:
            self._device.disconnect()
        except Exception as exc:
            reason = f"{operation.describe()} failed: {type(exc).__name__}: {exc}"
            events.append(self._log(ERROR, reason))
            return _Outcome(
                Result.failed(reason),
                events,
                link=DeviceState.ERROR.value,
                link_reason=reason,
            )
        events.append(self._log(INFO, "Disconnected"))
        return _Outcome(
            Result.ok(),
            events,
            unknown=False,
            link=DeviceState.DISCONNECTED.value,
        )
