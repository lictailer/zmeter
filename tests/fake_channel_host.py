"""Plain devices behind a ``SessionChannels`` (phase 2 PR 17), for tests
without Qt and without a device manager."""

from __future__ import annotations

from types import SimpleNamespace

from zcore.channels.in_use import RunningWork
from zcore.runner import Runner, Source


class FakeDevice:
    """Control channels keep the value written; a readout reads the control
    channel of the same name, or 0."""

    def __init__(self, controls=("A", "B"), readouts=("A", "X")):
        self.controls = tuple(controls)
        self.readouts = tuple(readouts)
        self.values: dict[str, float] = {}
        self.logic = self

    def discover(self):
        setters = {name: (lambda value, n=name: self.values.__setitem__(n, value)) for name in self.controls}
        getters = {name: (lambda n=name: self.values.get(n, 0.0)) for name in self.readouts}
        return setters, getters


class RunnerDevice:
    """A declarative ``device`` instance behind its Runner, connected."""

    def __init__(self, device, name, bus=None):
        self.runner = Runner(device, name=name, bus=bus)
        self.runner.connect("FAKE::1", source=Source.TEST)

    def discover(self):
        spec = self.runner.spec
        return dict.fromkeys(spec.controls), dict.fromkeys(spec.readouts)


class FakeChannelHost:
    """``zcore.channels.session_channels.ChannelHost`` over ``FakeDevice``
    objects. Change ``devices`` or the filters, then refresh the catalog."""

    def __init__(self, devices=None):
        self.devices: dict[str, FakeDevice] = dict(devices or {})
        self.setter_filters: dict[str, tuple[str, ...] | None] = {}
        self.getter_filters: dict[str, tuple[str, ...] | None] = {}
        self.arrays: frozenset[str] = frozenset()
        self.busy: tuple[str, ...] = ()
        self.bound: list[tuple[str, int]] = []

    def snapshot(self):
        return SimpleNamespace(
            generation=1,
            equipment=dict(self.devices),
            setter_filters={name: self.setter_filters.get(name) for name in self.devices},
            getter_filters={name: self.getter_filters.get(name) for name in self.devices},
            records=tuple(SimpleNamespace(device_id=name, generation=1) for name in self.devices),
        )

    def discover(self, device):
        return device.discover()

    def runner(self, device):
        return getattr(device, "runner", None)

    def array_names(self, device):
        return self.arrays

    def bind(self, name, generation, call):
        self.bound.append((name, generation))
        return call

    def blockers(self):
        return self.busy


class FakeConsumer:
    """``CatalogConsumer``: records its calls. ``fail`` names a step that
    raises; ``used`` maps a full channel name to the window or device that uses
    it, ``scans`` to the scan of the list; ``works`` is the running work."""

    def __init__(self):
        self.calls: list[str] = []
        self.busy: tuple[str, ...] = ()
        self.closing: tuple[str, ...] = ()
        self.works: tuple[RunningWork, ...] = ()
        self.used: dict[str, str] = {}
        self.scans: dict[str, str] = {}
        self.fail = ""
        self.restore_failures: list[tuple[str, Exception]] = []
        self.restored = None

    def _step(self, name):
        self.calls.append(name)
        if self.fail == name:
            raise RuntimeError(f"{name} failed")

    def blockers(self):
        return (*self.closing, *self.busy)

    def closed(self):
        return self.closing

    def running(self):
        return self.works

    def listed(self, setters, getters, devices):
        return tuple(place for name, place in self.scans.items() if name in setters | getters | devices)

    def queued(self, channels):
        return tuple(place for name, place in self.scans.items() if name in channels and "queue" in place)

    def references(self, setters, getters, devices):
        return tuple(place for name, place in self.used.items() if name in setters | getters | devices)

    def prepare(self, staged):
        self._step("prepare")
        return "plan"

    def install(self, plan, staged):
        self._step("install")

    def restore(self, plan, previous):
        self._step("restore")
        self.restored = previous
        return list(self.restore_failures)

    def finish(self, plan):
        self._step("finish")
