"""Logic facade: a declarative device as an old-style device logic (ADR 004,
decision 7; ADR 003 transition interface, removed at the end of phase 5).

The old core finds scan channels by reflection: ``MainWindow`` lists the
``get_<name>(self)`` and ``set_<name>(self, value)`` methods of
``equipment.logic`` with ``inspect.getattr_static``, setup capture reads
``type(logic).SNAPSHOT_GETTERS``, and array readouts are described by
``type(logic).ARRAY_GETTERS``. A ``__getattr__`` proxy is invisible to that, so
``facade_class(device_cls)`` builds one real class per device class with
``type()``:

* ``get_<name>()`` for every scan readout (scan parameters with ``get``,
  ``MultiParameter`` components), every snapshot parameter and every
  ``ArrayParameter``;
* ``set_<name>(value)`` for every scan control (scan parameters with ``set``,
  scan triggers);
* ``array_shape_<name>()`` and, when declared, ``array_axis_values_<name>()``
  for each array, named in ``ARRAY_GETTERS``;
* ``SNAPSHOT_GETTERS``: the snapshot parameter names.

Panel-only parameters and actions get no method, so they never become scan
channels. Every call goes to the device's Runner at scan priority and waits up
to the operation's deadline (the Runner always answers by then). A result
other than ok raises ``DeviceOperationError`` naming its status, because the
scan engine treats any returned value as data.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping

import numpy as np

from core.array_getters import ArrayGetter
from zcore.devices import Device
from zcore.results import Status
from zcore.runner import Operation, Priority, Source

SHAPE_PREFIX = "array_shape_"
AXIS_VALUES_PREFIX = "array_axis_values_"


class DeviceOperationError(RuntimeError):
    """A device call through the bridge did not succeed. ``status`` is the
    ``zcore.results.Status`` and ``result`` the whole ``Result``."""

    def __init__(self, device: str, description: str, result):
        self.status = result.status
        self.result = result
        detail = f": {result.reason}" if result.reason else ""
        super().__init__(f"{device}: {description} {result.status.value}{detail}")


class LogicFacade:
    """Base of every generated facade class. ``runner`` is the device's
    Runner."""

    ARRAY_GETTERS: dict = {}
    SNAPSHOT_GETTERS: tuple = ()

    def __init__(self, runner):
        self.runner = runner

    def __repr__(self):
        return f"<{type(self).__name__} for {self.runner.name!r}>"

    def _run(self, operation):
        result = self.runner.submit(operation, Priority.SCAN).result()
        if not result.is_ok:
            raise DeviceOperationError(self.runner.name, operation.describe(), result)
        return result.value

    def _read(self, name):
        return self._run(Operation.get(name, source=Source.SCAN))

    def _write(self, name, value):
        operation = Operation.set(name, value, source=Source.SCAN)
        result = self.runner.submit(operation, Priority.SCAN).result()
        if result.status is Status.CANCELLED and self.runner.halted:
            # A scan Stop halted this write (a ramp stops where it is), as an
            # old device's force stop ends its ramp early: not a scan error.
            return
        if not result.is_ok:
            raise DeviceOperationError(self.runner.name, operation.describe(), result)

    def _array_info(self, name):
        return self._run(Operation.array_info(name, source=Source.SCAN))


def _getter(class_name, name):
    def getter(self):
        return self._read(name)

    getter.__name__ = f"get_{name}"
    getter.__qualname__ = f"{class_name}.get_{name}"
    getter.__doc__ = f"Read {name} through the device Runner (scan priority)."
    return getter


def _setter(class_name, name):
    def setter(self, value):
        self._write(name, value)

    setter.__name__ = f"set_{name}"
    setter.__qualname__ = f"{class_name}.set_{name}"
    setter.__doc__ = f"Write {name} through the device Runner (scan priority)."
    return setter


def _axis_mapping(axes, raw):
    """Turn what an ``axis_values`` reference returns (one sequence per axis,
    or a mapping) into the ``{axis: values}`` mapping ``core.array_getters``
    accepts."""
    if raw is None or isinstance(raw, Mapping):
        return raw
    if len(axes) == 1:
        values = np.asarray(raw, dtype=float)
        if values.ndim == 2 and values.shape[0] == 1:
            values = values[0]
        return {axes[0]: values}
    return dict(zip(axes, raw))


def _shape_method(class_name, name):
    def shape(self):
        return tuple(self._array_info(name)["shape"])

    shape.__name__ = f"{SHAPE_PREFIX}{name}"
    shape.__qualname__ = f"{class_name}.{shape.__name__}"
    return shape


def _axis_values_method(class_name, name, axes):
    def axis_values(self):
        return _axis_mapping(axes, self._array_info(name)["axis_values"])

    axis_values.__name__ = f"{AXIS_VALUES_PREFIX}{name}"
    axis_values.__qualname__ = f"{class_name}.{axis_values.__name__}"
    return axis_values


_classes: dict[type, type] = {}
_classes_lock = threading.Lock()


def facade_class(device_cls: type) -> type:
    """The facade class of ``device_cls``, built once and then reused."""
    if not (isinstance(device_cls, type) and issubclass(device_cls, Device)):
        raise TypeError(f"facade_class needs a Device subclass, got {device_cls!r}")
    with _classes_lock:
        cls = _classes.get(device_cls)
        if cls is None:
            cls = _classes[device_cls] = _build(device_cls)
        return cls


def _build(device_cls):
    spec = device_cls.spec()
    class_name = f"{spec.name}Logic"
    namespace = {"__module__": __name__, "__doc__": f"Bridge facade of {spec.name}."}
    readable = list(spec.readouts)
    readable += [name for name in spec.snapshot if name not in readable]
    for name in readable:
        namespace[f"get_{name}"] = _getter(class_name, name)
    for name in spec.controls:
        namespace[f"set_{name}"] = _setter(class_name, name)
    array_getters = {}
    for name, array in spec.arrays.items():
        namespace[f"get_{name}"] = _getter(class_name, name)
        namespace[f"{SHAPE_PREFIX}{name}"] = _shape_method(class_name, name)
        axis_values = None
        if array.axis_values is not None:
            axis_values = f"{AXIS_VALUES_PREFIX}{name}"
            namespace[axis_values] = _axis_values_method(class_name, name, array.axes)
        array_getters[name] = ArrayGetter(
            axes=array.axes,
            shape=f"{SHAPE_PREFIX}{name}",
            axis_values=axis_values,
            units=array.unit or "",
        )
    namespace["ARRAY_GETTERS"] = array_getters
    namespace["SNAPSHOT_GETTERS"] = tuple(spec.snapshot)
    return type(class_name, (LogicFacade,), namespace)


def make_logic_facade(device_cls: type, runner) -> LogicFacade:
    """A facade instance for ``runner`` (whose device is a ``device_cls``)."""
    return facade_class(device_cls)(runner)
