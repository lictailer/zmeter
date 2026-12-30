"""A channel service over plain functions, for scan engine tests (phase 2
PR 12, ADR 006).

``FakeChannelService`` is the real ``ChannelService`` with a provider that
calls ``write(value, full_name)`` and ``read(full_name)``, the signatures of
the fake main windows the scan engine tests used before PR 12. Only the
devices are fake: the NaN skip, the device lookup, the safety gate and the
value record are the service's own.
"""

from __future__ import annotations

from zcore.channels import ChannelId, ChannelSpec, WriteResult, WriteSource
from zcore.channels.artificial import artificial_provider
from zcore.channels.service import ChannelService, is_nan
from zcore.channels.shift_compensation.logic import compensation_providers


class FakeArtificialPair:
    """The part of ``ArtificialChannelPair`` the channel service uses, without
    a transform: ``refuse(name, value)`` True refuses a value."""

    artificial_channels = movers = ("n", "E")
    previewable = False
    settings_channels = ()
    waits_for = ()
    original_channels = ()

    def __init__(self, refuse=None):
        self._refuse = refuse
        self.calls = []
        self.values = dict.fromkeys(self.artificial_channels, 0.0)
        self.answer = {}

    def set_channel_value(self, name, value, is_scan_write=False, ctx=None):
        self.calls.append((name, value, is_scan_write))
        if self._refuse is not None and self._refuse(name, value):
            return {"skipped": True, "reason": "original_limit_exceeded"}
        self.values[name] = value
        return {"skipped": False, **self.answer}

    def readback_of(self, original):
        return original

    def read_channel_value(self, name, ctx=None):
        return self.values[name]

    preview = None

    def forget_pending_target(self):
        pass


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

    def spec(self, device, name, full=None):
        return ChannelSpec(ChannelId(device, name))

    def write(self, device, name, value, full, source=WriteSource.SCAN):
        if self._write is None:
            raise AssertionError(f"unexpected write {full}={value!r}")
        self._write(value, full)

    def read(self, device, name, full):
        if self._read is None:
            raise AssertionError(f"unexpected read {full}")
        return self._read(full)


class FakeChannelService(ChannelService):
    """``devices``: the device names channel names start with.
    ``artificial``: the artificial channel pair (real or fake) or its Qt
    adapter, for the ``artificial_channel`` device. ``compensation``: a Shift Compensation
    logic. ``refuse(full, value)``: True refuses a
    write as a scan range would."""

    def __init__(
        self,
        devices,
        write=None,
        read=None,
        *,
        artificial=None,
        compensation=None,
        refuse=None,
        record=None,
    ):
        super().__init__(_FunctionProvider(devices, write, read), record=record)
        if artificial is not None:
            self.add_provider(artificial_provider(lambda: [getattr(artificial, "pair", artificial)]))
        if compensation is not None:
            for provider in compensation_providers(compensation):
                self.add_provider(provider)
        self._refuse = refuse

    def _write(self, channel, value, source, scan_point):
        full = channel if isinstance(channel, str) else channel.full
        if self._refuse is not None and not is_nan(value) and self._refuse(full, value):
            return WriteResult.refusal(full, value, "outside scan limit: test", source)
        return super()._write(channel, value, source, scan_point)
