"""Channel service (ADR 006, section 5).

The one place where channels are read and written: the scan engine, queue
manual sets, the device command router and the panels of declarative devices
all go through it. It skips NaN values, asks the safety gate
(``zcore/safety.py``) before every write, chooses the provider by device (the
Runner provider for declarative devices, the system device for ``default``,
the virtual channels of the artificial channel and of Shift Compensation, the
legacy provider for the rest), and keeps the value record.

A refused write is a ``WriteResult``, never an exception. The scan engine
records NaN for a point when one of its writes was refused.

``write_many`` and ``read_many`` run one scan point's grouped calls on one
thread pool per session: devices in parallel, the channels of one device in
order. Virtual channels run after the channels of the same point that they
depend on.

Qt-free; callbacks are plain callables.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass

from zcore.ramp_group import RampGroup
from zcore.results import DeviceOperationError, Result, Status
from zcore.runner import ResultFuture
from zcore.safety import AuditLog, SafetyGate

from .ids import ChannelId, UnknownChannelError
from .providers import HISTORY, HistoryUnknownError, LegacyProvider, RunnerProvider
from .results import (
    NON_FINITE,
    OUTSIDE_DEVICE_LIMIT,
    WriteResult,
    WriteSource,
    WriteStatus,
)
from .specs import ChannelSpec, Origin
from .value_record import ChannelValueRecord
from .virtual import VirtualContext, VirtualProvider

# One session pool for the grouped calls of scan points. More devices than
# workers in one phase only queue; nothing in a batch submits to the pool.
POOL_WORKERS = 32


class ChannelIOError(Exception):
    """A grouped read or write failed. ``channel`` is the full name, ``value``
    the value being written (None for a read), ``cause`` the original
    exception, ``results`` the write results of the call so far (devices that
    finished). The scan engine turns it into its scan I/O error."""

    def __init__(self, operation: str, channel: str, value, cause: BaseException, results=()):
        self.operation = operation
        self.channel = channel
        self.value = value
        self.cause = cause
        self.results = list(results)
        super().__init__(f"{operation} {channel}: {type(cause).__name__}: {cause}")


# Which result explains why a move of several outputs ended early.
_RAMP_CAUSE_ORDER = {Status.FAILED: 0, Status.TIMEOUT: 1}


def is_nan(value) -> bool:
    """True for a NaN number (a NaN sweep value means "leave this channel");
    False for anything that is not a number."""
    try:
        return math.isnan(value)
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class _RampOutput:
    """An output that can ramp together with others: the channel ``name`` of
    ``device`` behind it, and the compensated target in front of it, if any."""

    full: str
    device: str
    name: str
    virtual: object | None = None

    @property
    def device_channel(self) -> str:
        return f"{self.device}_{self.name}"


class ChannelService:
    """Reads and writes channels through a provider.

    ``gate`` decides whether a value may be written. ``audit`` records every
    refused write and every write that is not part of a scan.
    ``log(level, message)`` receives the lines for the operator: a refused
    write (for the sweep points of a scan one line per channel, the scan's own
    log counts them) and, once per channel, a queue, router or window write to
    a channel without a scan range.
    """

    def __init__(
        self,
        provider: LegacyProvider,
        *,
        gate: SafetyGate | None = None,
        record: ChannelValueRecord | None = None,
        audit: AuditLog | None = None,
        log: Callable[[str, str], None] | None = None,
    ):
        self._provider = provider
        self.gate = SafetyGate() if gate is None else gate
        self.record = ChannelValueRecord() if record is None else record
        self.audit = audit
        self._log = log
        self._lock = threading.Lock()
        self._logged_refusals: set[str] = set()
        self._limits_checked: set[str] = set()
        self._device_providers: list = []
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False
        self._ramp_locks: dict[str, threading.Lock] = {}

    def add_provider(self, provider) -> None:
        """Serve the devices in ``provider.devices()`` (read at every call)
        from ``provider`` instead of the legacy provider."""
        self._device_providers.append(provider)

    def _provider_for(self, device: str):
        for provider in self._device_providers:
            if device in provider.devices():
                return provider
        return self._provider

    def _virtual_providers(self) -> list[VirtualProvider]:
        return [p for p in self._device_providers if isinstance(p, VirtualProvider)]

    def _split(self, channel: ChannelId | str) -> tuple[str, str]:
        """``(device, name)`` of a channel."""
        if not isinstance(channel, ChannelId):
            try:
                channel = self.channel_id(channel)
            except UnknownChannelError:
                raise KeyError(f"No equipment found that matches channel '{channel}'.") from None
        return channel.device, channel.name

    # --- single channel ------------------------------------------------

    def write(
        self,
        channel: ChannelId | str,
        value,
        source: WriteSource = WriteSource.SCAN,
        *,
        scan_point: bool = False,
    ) -> WriteResult:
        """Write ``value``. Returns the ``WriteResult``; raises ``KeyError``
        for an unknown channel and whatever the device raises.
        ``scan_point`` marks a write of a sweep point of a scan."""
        source = WriteSource(source)
        try:
            result = self._write(channel, value, source, scan_point)
        except Exception as exc:
            if source is not WriteSource.SCAN:
                self._audit_write(source, _full(channel), value, "error", f"{type(exc).__name__}: {exc}")
            raise
        self._report(result, scan_point)
        return result

    def write_dependency(self, channel: str, value, source: WriteSource) -> WriteResult:
        """The write of a virtual channel to a channel it depends on
        (``VirtualContext``): the same checks, but reported as part of the
        virtual write."""
        return self._write(channel, value, source, False)

    def _write(self, channel, value, source, scan_point) -> WriteResult:
        full = _full(channel)
        if is_nan(value):
            return WriteResult.skipped(full, value, source)
        device, name = self._split(channel)
        provider = self._provider_for(device)
        refusal = self.gate.check(provider.spec(device, name, full), value, source)
        if refusal is not None:
            return refusal
        if isinstance(provider, VirtualProvider):
            return self._write_virtual(
                provider.channel(name, full), full, value, source, scan_point
            )
        try:
            provider.write(device, name, value, full, source)
        except DeviceOperationError as exc:
            # The Runner's own limit check, behind the gate: an option the
            # device does not have, or a limit the gate could not compare.
            reason = exc.result.reason
            if isinstance(provider, RunnerProvider) and reason.startswith(OUTSIDE_DEVICE_LIMIT):
                return WriteResult.refusal(full, value, reason, source)
            raise
        self.record.record_write(full, value)
        return WriteResult.ok(full, value, source)

    def refusal(self, channel: ChannelId | str, value, source: WriteSource) -> str | None:
        """Why a write of ``value`` would be refused, or ``None``; nothing is
        written. For a virtual channel only its own limits are checked."""
        device, name = self._split(channel)
        spec = self._provider_for(device).spec(device, name, _full(channel))
        result = self.gate.check(spec, value, source)
        return None if result is None else result.reason

    def panel_write(self, device: str, operation) -> ResultFuture:
        """Submit a write from the panel of declarative device ``device`` (a
        ``zcore.runner.Operation`` that sets a parameter) and return its
        future at once. The device limit is checked before the Runner."""
        provider = self._provider_for(device)
        full = f"{device}_{operation.name}"
        value = operation.value
        refusal = self.gate.check(
            provider.spec(device, operation.name, full), value, WriteSource.PANEL
        )
        if refusal is not None:
            self._report(refusal, False)
            answered = ResultFuture()
            answered.set_result(Result.failed(refusal.reason))
            return answered
        future = provider.submit_panel_write(device, operation)

        def finished(done):
            result = done.result()
            if result.is_ok:
                self.record.record_write(full, value)
                self._report(WriteResult.ok(full, value, WriteSource.PANEL), False)
            elif result.reason.startswith(OUTSIDE_DEVICE_LIMIT):
                self._report(
                    WriteResult.refusal(full, value, result.reason, WriteSource.PANEL), False
                )
            else:
                self._audit_write(
                    WriteSource.PANEL, full, value, result.status.value, result.reason
                )

        future.add_done_callback(finished)
        return future

    # --- what the operator and the audit log see -------------------------

    def _report(self, result: WriteResult, scan_point: bool) -> None:
        scan = result.source is WriteSource.SCAN
        if result.status is not WriteStatus.SKIPPED and (result.refused or not scan):
            self._audit_write(
                result.source, result.channel, result.value, result.status.value, result.reason
            )
        if self._log is None:
            return
        if result.refused:
            first = True
            if scan_point:
                with self._lock:
                    first = result.channel not in self._logged_refusals
                    self._logged_refusals.add(result.channel)
            if first:
                more = " Further refused points of this channel are counted in the scan log." if scan_point else ""
                self._log(
                    "WARNING",
                    f"Write refused ({result.source.value}): {result.channel} = {result.value!r}, "
                    f"{result.reason}.{more}",
                )
        elif not scan and result.source is not WriteSource.PANEL:
            self._warn_without_scan_limit(result)

    def _warn_without_scan_limit(self, result: WriteResult) -> None:
        with self._lock:
            if result.channel in self._limits_checked:
                return
            self._limits_checked.add(result.channel)
        missing = self.channels_without_scan_limit([result.channel])
        if missing:
            self._log(
                "WARNING",
                f"[ScanRange] No scan range is set for {', '.join(missing)}; "
                f"{result.source.value} writes there are not range-checked.",
            )

    def _audit_write(self, source, channel, value, outcome, reason) -> None:
        if self.audit is not None:
            self.audit.record(source.value, channel, value, outcome, reason)

    def _write_virtual(self, channel, full, value, source, scan_point) -> WriteResult:
        ctx = VirtualContext(
            self,
            full,
            channel.depends_on,
            value=value,
            source=source,
            scan_point=scan_point,
        )
        result = ctx.settle(channel.write(value, ctx))
        if result.written:
            self.record.record_write(full, value)
        return result

    def read(self, channel: ChannelId | str, *, scan_point: bool = False):
        """Read one channel. The name ``none`` reads NaN (an empty readout).
        ``scan_point`` marks a readout of a sweep point of a scan."""
        full = _full(channel)
        if full == "none":
            return math.nan
        device, name = self._split(channel)
        provider = self._provider_for(device)
        if isinstance(provider, VirtualProvider):
            virtual = provider.channel(name, full)
            ctx = VirtualContext(self, full, virtual.depends_on, scan_point=scan_point)
            value = virtual.read(ctx)
        else:
            value = provider.read(device, name, full)
        self.record.record_read(full, value)
        return value

    # --- readback of a control channel -------------------------------------

    def has_history(self, channel: ChannelId | str) -> bool:
        """True when ZMeter keeps the last value set on ``channel``: the scan
        controls of declarative devices, and a compensated channel of one."""
        full = self.device_channel(channel)
        if full is None:
            return False
        try:
            device, name = self._split(full)
        except KeyError:
            return False
        provider = self._provider_for(device)
        return isinstance(provider, RunnerProvider) and provider.has_history(device, name)

    def device_channel(self, channel: ChannelId | str) -> str | None:
        """The device channel that a write to ``channel`` sets: itself, the channel a
        compensated channel writes, None for a channel without one."""
        full = _full(channel)
        try:
            device, name = self._split(channel)
        except KeyError:
            return None
        provider = self._provider_for(device)
        if not isinstance(provider, VirtualProvider):
            return full
        try:
            return getattr(provider.channel(name, full), "writes_to", None)
        except KeyError:
            return None

    def history(self, channel: ChannelId | str, *, fresh: bool = False):
        """The last value set on ``channel`` since its device connected, from
        a scan, the queue, a panel or a stopped ramp; with ``fresh`` the
        instrument is asked, if it can answer. Raises
        ``HistoryUnknownError`` when there is none."""
        full = _full(channel)
        if not self.has_history(channel):
            raise HistoryUnknownError(f"{full} has no History")
        device, name = self._split(self.device_channel(channel))
        return self._provider_for(device).history(device, name, fresh=fresh)

    def readback(self, output: ChannelId | str, source: str, *, fresh: bool = False):
        """The present value of control channel ``output`` from its readback
        ``source``: ``HISTORY`` or a readout channel. For a compensated target
        the correction is taken off, so it is the value a write would need.
        ``fresh``: also ``HISTORY`` asks the instrument."""
        value = self.history(output, fresh=fresh) if source == HISTORY else self.read(source)
        full = _full(output)
        device, name = self._split(output)
        provider = self._provider_for(device)
        if isinstance(provider, VirtualProvider):
            virtual = provider.channel(name, full)
            requested = getattr(virtual, "requested_value", None)
            if requested is not None:
                value = requested(value, VirtualContext(self, full, virtual.depends_on))
        return value

    def output_mark(self, channel: ChannelId | str):
        """Changes whenever ``channel`` is set through ZMeter or its device is
        connected again. A caller that keeps the mark of its own last write
        sees that something else moved the channel since."""
        full = _full(channel)
        known = None
        if self.has_history(channel):
            device, name = self._split(self.device_channel(channel))
            known = self._provider_for(device).known_history(device, name)
        write = self.record.latest_write(full)
        return known, None if write is None else write.seq

    # --- outputs that ramp together ----------------------------------------

    def ramps_together(self, outputs) -> bool:
        """True when every one of ``outputs`` is a scan control with a
        declared ramp, or a compensated target of one."""
        return self._ramp_outputs(outputs) is not None

    def _ramp_outputs(self, outputs) -> list[_RampOutput] | None:
        found = []
        for output in outputs:
            full = _full(output)
            try:
                device, name = self._split(output)
                provider = self._provider_for(device)
                virtual = None
                if isinstance(provider, VirtualProvider):
                    virtual = provider.channel(name, full)
                    if getattr(virtual, "device_value", None) is None:
                        return None
                    device, name = self._split(virtual.writes_to)
                    provider = self._provider_for(device)
            except KeyError:
                return None
            if not isinstance(provider, RunnerProvider) or not provider.ramps(device, name):
                return None
            found.append(_RampOutput(full, device, name, virtual))
        channels = [output.device_channel for output in found]
        if len(set(channels)) < len(channels):
            return None
        for output in found:
            # The correction must not depend on an output that moves with it.
            others = {channel for channel in channels if channel != output.device_channel}
            if output.virtual is not None and others & set(output.virtual.depends_on):
                return None
        return found

    def ramp_together(
        self,
        targets: Mapping[ChannelId | str, float],
        source: WriteSource = WriteSource.SCAN,
        *,
        should_stop: Callable[[], bool] | None = None,
        on_step: Callable[[dict[str, float]], None] | None = None,
        dependency: bool = False,
    ) -> list[WriteResult] | None:
        """Move several outputs so that they start and arrive together
        (``zcore/ramp_group.py``), or return None when they cannot
        (``ramps_together``).

        Every target is checked first: when one is refused, nothing moves and
        its refusal is the result. ``on_step({output: value})`` follows the
        move; while an output moves on its own, one without a known value is
        left out. A stop gives ``aborted`` results; a device error is raised, and
        the other outputs have stopped too. When a start value cannot be read,
        each output moves on its own (``_ramp_separately``). ``dependency``:
        part of a virtual write, which reports the outcome itself."""
        source = WriteSource(source)
        outputs = self._ramp_outputs(targets)
        if outputs is None:
            return None
        values = {_full(output): float(value) for output, value in targets.items()}
        moved: list[WriteResult] = []  # the outputs that arrived although another one failed
        with ExitStack() as held:
            for output in sorted(outputs, key=lambda output: output.device_channel):
                if output.virtual is not None:
                    held.enter_context(output.virtual.write_lock)
            devices = sorted({output.device for output in outputs})
            with self._lock:
                locks = [self._ramp_locks.setdefault(device, threading.Lock()) for device in devices]
            for lock in locks:  # two moves that share devices take turns
                held.enter_context(lock)
            try:
                results = self._ramp_outputs_together(outputs, values, source, should_stop, on_step, moved)
            except Exception as exc:
                for result in moved:  # also of a virtual write, whose own row says "error"
                    self._report(result, False)
                if not dependency and source is not WriteSource.SCAN:
                    arrived = {result.channel for result in moved}
                    for full, value in values.items():
                        if full not in arrived:
                            self._audit_write(source, full, value, "error", f"{type(exc).__name__}: {exc}")
                raise
        if not dependency:
            for result in results:
                self._report(result, False)
        return results

    def _ramp_outputs_together(self, outputs, values, source, should_stop, on_step, moved):
        device_values, refusals = {}, []
        for output in outputs:
            requested = values[output.full]
            value = requested
            if output.virtual is not None:
                ctx = VirtualContext(self, output.full, output.virtual.depends_on, source=source)
                value = float(output.virtual.device_value(requested, ctx))
            device_values[output] = value
            for channel, wanted in ((output.full, requested), (output.device_channel, value)):
                refusal = self._refused(channel, wanted, source)
                if refusal is not None:
                    refusals.append(refusal)
                    break
        if refusals:
            return refusals
        by_device: dict[str, dict[str, float]] = {}
        names = {}
        for output, value in device_values.items():
            by_device.setdefault(output.device, {})[output.name] = value
            index = list(by_device).index(output.device)
            names[index, output.name] = (output.full, value - values[output.full])
        provider = self._provider_for(outputs[0].device)

        def step(written):
            on_step({names[key][0]: value - names[key][1] for key, value in written.items()})

        group = RampGroup(
            len(by_device), on_step=None if on_step is None else step, should_stop=should_stop
        )
        with ThreadPoolExecutor(max_workers=len(by_device)) as pool:
            futures = {
                device: pool.submit(provider.ramp_together, device, wanted, group, index, source)
                for index, (device, wanted) in enumerate(by_device.items())
            }
        errors = [future.exception() for future in futures.values()]
        stopped = group.stop_requested or any(provider.halted(device) for device in by_device)
        if (
            group.unread
            and len(outputs) > 1
            and not (stopped or (should_stop is not None and should_stop()))
            and all(
                index in group.unread
                or (future.exception() is None and future.result().status is Status.CANCELLED)
                for index, future in enumerate(futures.values())
            )
        ):
            unread = {device for index, device in enumerate(by_device) if index in group.unread}
            self._warn_unread_start([o.full for o in outputs if o.device in unread], outputs)
            return self._ramp_separately(device_values, values, source, should_stop, on_step, moved)
        for error in errors:
            if error is not None:
                raise error
        results = {device: future.result() for device, future in futures.items()}
        if all(result.is_ok for result in results.values()):
            for output, value in device_values.items():
                self._record_output(output, value, values)
            return [WriteResult.ok(output.full, values[output.full], source) for output in outputs]
        if stopped:
            return [
                WriteResult.aborted(output.full, values[output.full], group.abort_reason, source)
                for output in outputs
            ]
        # The member that ended the move says why; the others only followed.
        first = min(results, key=lambda device: _RAMP_CAUSE_ORDER.get(results[device].status, 2))
        raise DeviceOperationError(
            first, "ramp together " + ", ".join(f"{n}={v!r}" for n, v in by_device[first].items()), results[first]
        )

    def _record_output(self, output, device_value, values) -> None:
        self.record.record_write(output.device_channel, device_value)
        if output.virtual is not None:
            self.record.record_write(output.full, values[output.full])

    def _warn_unread_start(self, unread, outputs) -> None:
        if self._log is not None:
            self._log(
                "WARNING",
                f"The present value of {', '.join(unread)} cannot be read. "
                f"{', '.join(output.full for output in outputs)} now go to their targets each on "
                "its own ramp and do not arrive together. An output that still cannot be read "
                "does not move.",
            )

    def _ramp_separately(self, device_values, values, source, should_stop, on_step, moved):
        """Move each output at its own declared ramp, the devices at the same
        time. The start is read again: a ramp needs it, so an output that
        still cannot be read stays where it is and its error is raised once
        the others have arrived. A stop, or an error of an output that could
        be read, ends all of them. ``moved`` receives the outputs that
        arrived."""
        provider = self._provider_for(next(iter(device_values)).device)
        first_failed: list[_RampOutput] = []  # the output whose error stops the others
        stop_requested = threading.Event()
        lock = threading.Lock()
        present: dict[str, float] = {}
        ended: dict = {}  # output: Result, or the exception of a refused call
        by_device: dict[str, list] = {}
        for output in device_values:
            by_device.setdefault(output.device, []).append(output)

        def stop() -> bool:
            if (should_stop is not None and should_stop()) or any(map(provider.halted, by_device)):
                stop_requested.set()
            return stop_requested.is_set() or bool(first_failed)

        def move(output):
            correction = device_values[output] - values[output.full]

            def step(written):
                with lock:
                    present.update({output.full: value - correction for value in written.values()})
                    on_step(dict(present))

            group = RampGroup(1, on_step=None if on_step is None else step, should_stop=stop)
            try:
                result = provider.ramp_together(
                    output.device, {output.name: device_values[output]}, group, 0, source
                )
            except Exception as exc:
                result = exc
            ended[output] = result
            if not group.unread and (isinstance(result, Exception) or not result.is_ok):
                with lock:
                    if not first_failed:
                        first_failed.append(output)

        def move_device(outputs):
            for output in outputs:  # one Runner: one after the other
                move(output)

        with ThreadPoolExecutor(max_workers=len(by_device)) as pool:
            for future in [pool.submit(move_device, outputs) for outputs in by_device.values()]:
                future.result()
        stopped = stop_requested.is_set() or any(map(provider.halted, by_device))
        results, errors = [], {}
        for output, value in device_values.items():
            result, wanted = ended[output], values[output.full]
            if not isinstance(result, Exception) and result.is_ok:
                self._record_output(output, value, values)
                results.append(WriteResult.ok(output.full, wanted, source))
                moved.append(results[-1])
            elif stopped:
                reason = str(result) if isinstance(result, Exception) else result.reason
                results.append(WriteResult.aborted(output.full, wanted, reason, source))
            elif isinstance(result, Exception):
                errors[output] = result
            else:
                errors[output] = DeviceOperationError(output.device, f"ramp {output.name} to {value!r}", result)
        if errors:
            raise errors[first_failed[0] if first_failed else next(iter(errors))]
        return results

    def _refused(self, channel, value, source) -> WriteResult | None:
        """Why the gate refuses ``value``; a NaN is refused here too."""
        if is_nan(value):
            return WriteResult.refusal(channel, value, NON_FINITE, source)
        device, name = self._split(channel)
        return self.gate.check(self._provider_for(device).spec(device, name, channel), value, source)

    # --- several channels ------------------------------------------------

    def write_many(
        self,
        batches: Mapping[str, Mapping[ChannelId | str, object]],
        source: WriteSource = WriteSource.SCAN,
        *,
        scan_point: bool = False,
    ) -> list[WriteResult]:
        """Write one scan point: ``batches`` is ``{group: {channel: value}}``.

        Groups (devices) run in parallel, the channels of one group in order;
        a group stops at an ``aborted`` result. A group with virtual channels
        runs after the groups it depends on (``_group_dependencies``): a
        compensated target after its compensated source, and both after the
        plain writes to their devices. In a group, a setting of an artificial
        channel that moves nothing (the center of a polar one) goes before the
        channels that move. Returns the results in the order the groups ran. When a group fails, the failure of the first group in
        submission order is raised as a ``ChannelIOError`` after every group
        of that phase has finished.
        """

        settings = {
            channel.full for _names, _preview, found in self.coupled_previews() for channel in found
        }

        def run(items):
            results = []
            for channel, value in sorted(items.items(), key=lambda item: _full(item[0]) not in settings):
                try:
                    result = self.write(channel, value, source, scan_point=scan_point)
                except Exception as exc:
                    raise ChannelIOError("write", _full(channel), value, exc, results) from exc
                results.append(result)
                if result.status is WriteStatus.ABORTED:
                    break
            return results

        return self._settle_coupled(self._run_phases(self._phases(batches), run, list.extend, []))

    def _settle_coupled(self, results: list[WriteResult]) -> list[WriteResult]:
        """The channels of a coupled group are one target: when a point writes
        several of them, the last write decides. An earlier value the group
        refused on its own (n with the old E) was reached together with the
        last one, so it counts as written."""
        for group in self.coupled_groups():
            names = {channel.full for channel in group}
            indexes = [i for i, result in enumerate(results) if result.channel in names]
            if len(indexes) < 2 or not results[indexes[-1]].written:
                continue
            for index in indexes[:-1]:
                earlier = results[index]
                if earlier.refused_by_virtual:
                    results[index] = WriteResult.ok(earlier.channel, earlier.value, earlier.source)
        return results

    def read_many(
        self,
        batches: Mapping[str, Sequence[ChannelId | str]],
        *,
        scan_point: bool = False,
    ) -> dict[str, object]:
        """Read one scan point: ``batches`` is ``{group: [channel, ...]}``,
        run as in ``write_many``. Returns ``{full name: value}``."""

        def run(channels):
            values = {}
            for channel in channels:
                try:
                    values[_full(channel)] = self.read(channel, scan_point=scan_point)
                except Exception as exc:
                    raise ChannelIOError("read", _full(channel), None, exc) from exc
            return values

        return self._run_phases(self._phases(batches), run, dict.update, {})

    def _run_phases(self, phases, run, merge, combined):
        for phase in phases:
            if not phase:
                continue
            pool = self._executor()
            futures = [pool.submit(run, items) for items in phase.values()]
            wait(futures)
            first_error = None
            for future in futures:
                if future.cancelled():
                    error = RuntimeError("the channel service closed during the call")
                else:
                    error = future.exception()
                if error is None:
                    merge(combined, future.result())
                elif first_error is None:
                    first_error = error
            if first_error is not None:
                if isinstance(first_error, ChannelIOError) and isinstance(combined, list):
                    first_error.results = combined + first_error.results
                raise first_error
        return combined

    def _executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise RuntimeError("the channel service is closed")
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=POOL_WORKERS, thread_name_prefix="zmeter-channels"
                )
            return self._pool

    def close(self) -> None:
        """Stop the session pool (application shutdown). Does not wait for a
        call that is still running on a device."""
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def scan_boundary(self) -> None:
        """At scan start and end: the virtual channels drop what they keep
        between the points of a scan (the pending target of an artificial
        pair), and the first refusal of each channel is logged again."""
        with self._lock:
            self._logged_refusals.clear()
        for provider in self._virtual_providers():
            provider.reset()

    # --- catalog ---------------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        """Every device name a full channel name may start with."""
        names = dict.fromkeys(self._provider.devices())
        for provider in self._device_providers:
            names.update(dict.fromkeys(provider.devices()))
        return tuple(names)

    def channel_id(self, full: str) -> ChannelId:
        """Parse a full name against ``devices()``, longest device name
        first. Raises ``UnknownChannelError`` (a ``KeyError``)."""
        return ChannelId.parse(full, self.devices())

    def coupled_groups(self) -> tuple[frozenset[ChannelId], ...]:
        """Channels that form one point together (the artificial pair)."""
        return tuple(
            group for provider in self._virtual_providers() for group in provider.coupled_groups()
        )

    def coupled_previews(self):
        """``(channels, preview, settings)`` of each coupled group; ``preview``
        is None when it cannot tell before a scan which targets it would
        refuse."""
        return tuple(
            found for provider in self._virtual_providers() for found in provider.coupled_previews()
        )

    def spec(self, channel: ChannelId | str) -> ChannelSpec:
        """What a channel is; raises ``KeyError`` for an unknown one."""
        if not isinstance(channel, ChannelId):
            channel = self.channel_id(channel)
        return self._provider_for(channel.device).spec(channel.device, channel.name)

    def depends_on(self, channel: ChannelId | str) -> tuple[str, ...]:
        """Full names of the channels a virtual channel depends on; empty for
        any other channel and for an unknown name."""
        try:
            parsed = channel if isinstance(channel, ChannelId) else self.channel_id(channel)
        except KeyError:
            return ()
        provider = self._provider_for(parsed.device)
        if not isinstance(provider, VirtualProvider):
            return ()
        try:
            return tuple(provider.channel(parsed.name).depends_on)
        except KeyError:
            return ()

    def physical_channels(self, channel: ChannelId | str) -> tuple[ChannelSpec, ...]:
        """The specs of the device channels a write to ``channel`` can reach:
        the channel itself, or what a virtual channel depends on. Built-in
        channels and unknown names give nothing."""
        found: dict[ChannelId, ChannelSpec] = {}
        waiting, seen = [channel], set()
        while waiting:
            try:
                current = waiting.pop(0)
                if not isinstance(current, ChannelId):
                    current = self.channel_id(current)
                if current in seen:
                    continue
                seen.add(current)
                spec = self.spec(current)
            except KeyError:
                continue
            if spec.origin is not Origin.VIRTUAL:
                found[current] = spec
            waiting.extend(self.depends_on(current))
        return tuple(found.values())

    def channels_without_scan_limit(self, channels) -> list[str]:
        """Full names of the writable device channels behind ``channels`` that
        have no scan limit, each once. Artificial and compensated channels are
        followed to the channels they write."""
        missing = dict.fromkeys(
            spec.id.full
            for channel in channels
            for spec in self.physical_channels(channel)
            if spec.access.writable and self.gate.scan_limit(spec) is None
        )
        return list(missing)

    def _phases(self, batches):
        """``batches`` split into phases that run one after another."""
        return dependency_phases(batches, self._group_dependencies(batches))

    def _devices_behind(self, channels) -> set[str]:
        """The devices, virtual ones included, that the virtual channels among
        ``channels`` use, directly or through another virtual channel."""
        devices, waiting, seen = set(), list(channels), set()
        while waiting:
            for name in self.depends_on(waiting.pop()):
                if name in seen:
                    continue
                seen.add(name)
                waiting.append(name)
                try:
                    devices.add(self.channel_id(name).device)
                except KeyError:  # reported when the channel is used
                    continue
        return devices

    def _group_dependencies(self, batches) -> dict[str, set[str]]:
        """``{group: groups of the batch it waits for}``. A virtual group
        waits for every group whose device it uses. Two virtual groups that
        use one device run in the order of their providers (the artificial
        channel, then Shift Compensation). So two groups that run at the same
        time never use the same device."""
        behind = {group: self._devices_behind(channels) for group, channels in batches.items()}
        dependencies = {group: used & set(batches) - {group} for group, used in behind.items()}
        order = [device for provider in self._virtual_providers() for device in provider.devices()]
        groups = [device for device in order if behind.get(device)]
        for index, group in enumerate(groups):
            for earlier in groups[:index]:
                if behind[group] & behind[earlier] and group not in dependencies[earlier]:
                    dependencies[group].add(earlier)
        return dependencies


def dependency_phases(batches, dependencies):
    """Split ``batches`` so that a group runs in a later phase than every
    group it depends on; a group without dependencies runs in the first. A
    circular dependency is cut where it closes. The batch order is kept."""
    ranks: dict[str, int] = {}

    def rank(group, path):
        if group not in ranks:
            below = [rank(other, path | {group}) for other in dependencies[group] if other not in path]
            ranks[group] = 1 + max(below, default=-1)
        return ranks[group]

    for group in batches:
        rank(group, frozenset({group}))
    return [
        {group: items for group, items in batches.items() if ranks[group] == level}
        for level in range(max(ranks.values(), default=-1) + 1)
    ]


def _full(channel: ChannelId | str) -> str:
    return channel.full if isinstance(channel, ChannelId) else str(channel)
