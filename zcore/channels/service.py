"""Channel service (ADR 006, section 5).

The one place where channels are read and written. Phase 2 PR 11 moved the
body of ``MainWindow.write_info`` and ``read_info`` here unchanged: the NaN
skip, the device lookup by the first-match rule, the scan-range check, the
scan-range refusal flag and the value record. The main window's methods of
the same names forward to it.

Since phase 2 PR 12 the scan engine reads and writes only through this
service. Its sweep-point writes and reads carry ``scan_point=True``: those of
the artificial channel go to the artificial channel provider. The scan engine
reads both skip flags of ADR 006 section 8 here: the scan-range refusal flag
(consumed after the writes of each point) and the artificial channel's flag.

Since phase 2 PR 13 the service also chooses the provider by device: the
Runner provider for declarative devices, the system device for ``default``,
the legacy provider for the rest. ``write_many`` and ``read_many`` run one
scan point's grouped calls on one thread pool per session, as the scan engine
did with a new pool per point: devices in parallel, the channels of one device
in order, later phases after the first.

Qt-free; callbacks are plain callables.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait

from zcore.results import DeviceOperationError

from .ids import ChannelId
from .providers import ArtificialScanProvider, LegacyProvider, RunnerProvider
from .results import OUTSIDE_DEVICE_LIMIT, OUTSIDE_SCAN_LIMIT, WriteResult, WriteSource, WriteStatus
from .value_record import ChannelValueRecord

ScanLimits = Mapping[tuple[str, str], tuple[float, float]]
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


def is_nan(value) -> bool:
    """True for a NaN number (a NaN sweep value means "leave this channel");
    False for anything that is not a number."""
    try:
        return math.isnan(value)
    except (TypeError, ValueError):
        return False


class ChannelService:
    """Reads and writes channels through a provider.

    ``scan_limits()`` returns the active scan ranges as
    ``{(device, channel): (low, high)}``; it is read at every write.
    ``on_scan_limit_refusal(message)`` is called with the log line of every
    write that a scan range refuses.
    """

    def __init__(
        self,
        provider: LegacyProvider,
        *,
        scan_limits: Callable[[], ScanLimits] = dict,
        record: ChannelValueRecord | None = None,
        on_scan_limit_refusal: Callable[[str], None] | None = None,
    ):
        self._provider = provider
        self._scan_limits = scan_limits
        self.record = ChannelValueRecord() if record is None else record
        self._on_scan_limit_refusal = on_scan_limit_refusal
        self._lock = threading.Lock()
        self._scan_limit_refused = False
        self._artificial: ArtificialScanProvider | None = None
        self._device_providers: list = []
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False

    def add_provider(self, provider) -> None:
        """Serve the devices in ``provider.devices()`` (read at every call)
        from ``provider`` instead of the legacy provider. The legacy maps
        still find a full name's device, so the old label rule is kept."""
        self._device_providers.append(provider)

    def _provider_for(self, device: str):
        for provider in self._device_providers:
            if device in provider.devices():
                return provider
        return self._provider

    def set_artificial_provider(self, provider: ArtificialScanProvider | None) -> None:
        """Route sweep-point writes and reads of the artificial channel to
        ``provider`` (phase 2 PR 12; replaced by the virtual channel of PR 14)."""
        self._artificial = provider

    def _point_provider(self, channel, scan_point):
        provider = self._artificial
        if (
            scan_point
            and provider is not None
            and isinstance(channel, ChannelId)
            and channel.device == provider.device
        ):
            return provider
        return None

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
        full = _full(channel)
        if is_nan(value):
            return WriteResult.skipped(full, value, source)
        point_provider = self._point_provider(channel, scan_point)
        if point_provider is not None:
            return point_provider.write_point(channel.name, value, source)
        if isinstance(channel, ChannelId):
            device, name = channel.device, channel.name
        else:
            device = self._provider.write_device(full)
            if device is None:
                raise KeyError(f"No equipment found that matches channel '{full}'.")
            name = full[len(device) + 1 :]
        limits = self._scan_limits().get((device, name))
        if limits is not None:
            low, high = limits
            number = float(value)
            if number < low or number > high:
                message = f"[ScanRange] Denied write '{full}'={number} outside [{low}, {high}]."
                if self._on_scan_limit_refusal is not None:
                    self._on_scan_limit_refusal(message)
                self.mark_scan_limit_refusal()
                return WriteResult.refusal(
                    full, value, f"{OUTSIDE_SCAN_LIMIT}: {number} not in [{low}, {high}]", source
                )
        artificial = self._artificial
        if artificial is not None and device == artificial.device:
            # Not a sweep point (a queue manual set, the router): the same
            # call as the catalog callable, but a value the artificial
            # channel refuses comes back as refused instead of as written.
            result = artificial.write(name, value, source)
            if result.written:
                self.record.record_write(full, value)
            return result
        provider = self._provider_for(device)
        try:
            complete = provider.write(device, name, value, full, source)
        except DeviceOperationError as exc:
            reason = exc.result.reason
            # Only the device's own rejection: a rejection of a write that a
            # compound channel (Shift Compensation) makes inside stays an error.
            if scan_point and isinstance(provider, RunnerProvider) and reason.startswith(OUTSIDE_DEVICE_LIMIT):
                # A device-limit rejection of a sweep point: that point is NaN,
                # as for a scan-range refusal (ADR 006 section 6).
                self.mark_scan_limit_refusal()
                return WriteResult.refusal(full, value, reason, source)
            raise
        if not complete:
            return WriteResult.incomplete(full, value, "the write ran only partly", source)
        self.record.record_write(full, value)
        return WriteResult.ok(full, value, source)

    def read(self, channel: ChannelId | str, *, scan_point: bool = False):
        """Read one channel. The name ``none`` reads NaN (an empty readout).
        ``scan_point`` marks a readout of a sweep point of a scan."""
        full = _full(channel)
        if full == "none":
            return math.nan
        point_provider = self._point_provider(channel, scan_point)
        if point_provider is not None:
            return point_provider.read_point(channel.name)
        if isinstance(channel, ChannelId):
            device, name = channel.device, channel.name
        else:
            device = self._provider.read_device(full)
            if device is None:
                raise KeyError(f"No equipment found that matches channel '{full}'.")
            name = full[len(device) + 1 :]
        value = self._provider_for(device).read(device, name, full)
        self.record.record_read(full, value)
        return value

    # --- several channels ------------------------------------------------

    def write_many(
        self,
        batches: Mapping[str, Mapping[ChannelId | str, object]],
        source: WriteSource = WriteSource.SCAN,
        *,
        scan_point: bool = False,
        later_phases: Sequence[Sequence[str]] = (),
    ) -> list[WriteResult]:
        """Write one scan point: ``batches`` is ``{group: {channel: value}}``.

        Groups (devices) run in parallel, the channels of one group in order;
        a group stops at an ``aborted`` result. Groups named in
        ``later_phases`` run afterwards, one phase after another (the scan
        engine passes the compensated source group, then the target group).
        Returns the results in submission order. When a group fails, the
        failure of the first group in submission order is raised as a
        ``ChannelIOError`` after every group of that phase has finished.
        """

        def run(items):
            results = []
            for channel, value in items.items():
                try:
                    result = self.write(channel, value, source, scan_point=scan_point)
                except Exception as exc:
                    raise ChannelIOError("write", _full(channel), value, exc, results) from exc
                results.append(result)
                if result.status is WriteStatus.ABORTED:
                    break
            return results

        return self._run_phases(batches, later_phases, run, list.extend, [])

    def read_many(
        self,
        batches: Mapping[str, Sequence[ChannelId | str]],
        *,
        scan_point: bool = False,
        later_phases: Sequence[Sequence[str]] = (),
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

        return self._run_phases(batches, later_phases, run, dict.update, {})

    def _run_phases(self, batches, later_phases, run, merge, combined):
        phases = _phases(batches, later_phases)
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

    # --- the scan-range refusal flag (ADR 006 section 8) ----------------

    def mark_scan_limit_refusal(self) -> None:
        with self._lock:
            self._scan_limit_refused = True

    def consume_scan_limit_refusal(self) -> bool:
        """True when a write was refused by a scan range since the last
        call (or the last reset); clears the flag."""
        with self._lock:
            refused, self._scan_limit_refused = self._scan_limit_refused, False
            return refused

    def reset_scan_limit_refusal(self) -> None:
        with self._lock:
            self._scan_limit_refused = False

    def virtual_refusal_pending(self) -> bool:
        """The artificial channel's skip flag (not consumed by reading it)."""
        provider = self._artificial
        return provider is not None and provider.refusal_pending()

    def reset_scan_refusals(self) -> None:
        """Clear both skip flags, at scan start and end."""
        self.reset_scan_limit_refusal()
        if self._artificial is not None:
            self._artificial.reset()

    # --- catalog ---------------------------------------------------------

    def devices(self) -> tuple[str, ...]:
        """Every device name a full channel name may start with."""
        names = dict.fromkeys(self._provider.devices())
        if self._artificial is not None:
            names[self._artificial.device] = None
        return tuple(names)

    def channel_id(self, full: str) -> ChannelId:
        """Parse a full name against ``devices()``, longest device name
        first. Raises ``UnknownChannelError`` (a ``KeyError``)."""
        return ChannelId.parse(full, self.devices())

    def coupled_groups(self) -> tuple[frozenset[ChannelId], ...]:
        """Channels that form one point together (the artificial pair)."""
        if self._artificial is None:
            return ()
        return self._artificial.coupled_groups()


def _phases(batches, later_phases):
    """``batches`` split into the first phase (every group not named later)
    and one phase per entry of ``later_phases``, keeping the batch order."""
    later = [tuple(phase) for phase in later_phases]
    named = {group for phase in later for group in phase}
    phases = [{group: items for group, items in batches.items() if group not in named}]
    for phase in later:
        phases.append({group: items for group, items in batches.items() if group in phase})
    return phases


def _full(channel: ChannelId | str) -> str:
    return channel.full if isinstance(channel, ChannelId) else str(channel)
