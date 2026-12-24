"""Channel service (ADR 006, section 5).

The one place where channels are read and written. Phase 2 PR 11 moved the
body of ``MainWindow.write_info`` and ``read_info`` here unchanged: the NaN
skip, the device lookup by the first-match rule, the scan-range check, the
scan-range refusal flag and the value record. The main window's methods of
the same names forward to it.

Since phase 2 PR 12 the scan engine reads and writes only through this
service. Its sweep-point writes and reads carry ``scan_point=True``. The scan
engine reads the scan-range refusal flag of ADR 006 section 8 here (consumed
after the writes of each point); the artificial channel's flag was replaced by
the ``WriteResult`` of its writes in PR 14.

Since phase 2 PR 13 the service also chooses the provider by device: the
Runner provider for declarative devices, the system device for ``default``,
the legacy provider for the rest, and since PR 14 the provider of virtual
channels for ``artificial_channel`` and (PR 15) the compensated groups. ``write_many`` and ``read_many`` run one
scan point's grouped calls on one thread pool per session, as the scan engine
did with a new pool per point: devices in parallel, the channels of one device
in order. Virtual channels run after the channels of the same point that they
depend on; PR 15 derives the order of Shift Compensation from that too.

Qt-free; callbacks are plain callables.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait

from zcore.results import DeviceOperationError

from .ids import ChannelId
from .providers import LegacyProvider, RunnerProvider, first_match
from .results import OUTSIDE_DEVICE_LIMIT, OUTSIDE_SCAN_LIMIT, WriteResult, WriteSource, WriteStatus
from .value_record import ChannelValueRecord
from .virtual import VirtualContext, VirtualProvider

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
        self._device_providers: list = []
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False

    def add_provider(self, provider) -> None:
        """Serve the devices in ``provider.devices()`` (read at every call)
        from ``provider`` instead of the legacy provider. The legacy maps
        still find a full name's device first, so the old label rule is
        kept."""
        self._device_providers.append(provider)

    def _provider_for(self, device: str):
        for provider in self._device_providers:
            if device in provider.devices():
                return provider
        return self._provider

    def _virtual_providers(self) -> list[VirtualProvider]:
        return [p for p in self._device_providers if isinstance(p, VirtualProvider)]

    def _split(self, channel: ChannelId | str, legacy_match) -> tuple[str, str]:
        """``(device, name)`` of a channel; a full name goes to the first
        device it starts with."""
        if isinstance(channel, ChannelId):
            return channel.device, channel.name
        full = str(channel)
        device = legacy_match(full)
        if device is None:
            for provider in self._device_providers:
                device = first_match(provider.devices(), full)
                if device is not None:
                    break
        if device is None:
            raise KeyError(f"No equipment found that matches channel '{full}'.")
        return device, full[len(device) + 1 :]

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
        device, name = self._split(channel, self._provider.write_device)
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
        provider = self._provider_for(device)
        if isinstance(provider, VirtualProvider):
            return self._write_virtual(
                provider.channel(name, full), full, value, source, scan_point
            )
        try:
            provider.write(device, name, value, full, source)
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
        self.record.record_write(full, value)
        return WriteResult.ok(full, value, source)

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
        device, name = self._split(channel, self._provider.read_device)
        provider = self._provider_for(device)
        if isinstance(provider, VirtualProvider):
            virtual = provider.channel(name, full)
            ctx = VirtualContext(self, full, virtual.depends_on, scan_point=scan_point)
            value = virtual.read(ctx)
        else:
            value = provider.read(device, name, full)
        self.record.record_read(full, value)
        return value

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
        plain writes to their devices. Returns the results in the order the
        groups ran. When a group fails, the failure of the first group in
        submission order is raised as a ``ChannelIOError`` after every group
        of that phase has finished.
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

    def reset_scan_refusals(self) -> None:
        """At scan start and end: clear the flag, and let the virtual channels
        drop what they keep between the points of a scan (the pending target
        of an artificial pair)."""
        self.reset_scan_limit_refusal()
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
