"""A channel service over plain functions, for scan engine tests (phase 2
PR 12, ADR 006).

``FakeChannelService`` is the real ``ChannelService`` with a provider that
calls ``write(value, full_name)`` and ``read(full_name)``, the signatures of
the fake main windows the scan engine tests used before PR 12. Only the
devices are fake: the NaN skip, the device lookup, the skip flags and the
value record are the service's own.
"""

from __future__ import annotations

from zcore.channels import WriteResult, WriteSource
from zcore.channels.providers import ArtificialScanProvider
from zcore.channels.service import ChannelService, is_nan

COMPENSATED_GROUPS = ("compensated_source", "compensated_target")


class _FunctionProvider:
    def __init__(self, devices, write, read):
        self._devices = tuple(devices)
        self._write = write
        self._read = read

    def devices(self):
        return self._devices

    def _first_match(self, full):
        for device in self._devices:
            if full.startswith(f"{device}_"):
                return device
        return None

    write_device = read_device = _first_match

    def write(self, device, name, value, full, source=WriteSource.SCAN):
        if self._write is None:
            raise AssertionError(f"unexpected write {full}={value!r}")
        return self._write(value, full) is not False

    def read(self, device, name, full):
        if self._read is None:
            raise AssertionError(f"unexpected read {full}")
        return self._read(full)


class FakeChannelService(ChannelService):
    """``devices``: the device names channel names start with.
    ``artificial``: an artificial channel logic (real or fake) for the
    ``artificial_channel`` device. ``refuse(full, value)``: True refuses a
    write as a scan range would (the refusal flag is set)."""

    def __init__(
        self,
        devices,
        write=None,
        read=None,
        *,
        artificial=None,
        refuse=None,
        record=None,
    ):
        super().__init__(_FunctionProvider(devices, write, read), record=record)
        if artificial is not None:
            self.set_artificial_provider(ArtificialScanProvider(artificial))
        self._refuse = refuse

    def write(self, channel, value, source=WriteSource.SCAN, *, scan_point=False):
        full = channel if isinstance(channel, str) else channel.full
        if self._refuse is not None and not is_nan(value) and self._refuse(full, value):
            self.mark_scan_limit_refusal()
            return WriteResult.refusal(full, value, "outside scan limit: test", source)
        return super().write(channel, value, source, scan_point=scan_point)
