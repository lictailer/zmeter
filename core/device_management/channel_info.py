"""Scan channels a built device offers, for the scan settings popup.

The main window finds a device's scan channels on its logic object: every
``set_<name>(value)`` method is a control channel and every ``get_<name>()``
method a readout channel (``discover_logic_channels``; the main window uses the
same function, so the popup lists exactly what scans can use).

A declarative device (``zui.bridge``) also declares each control's unit and
maximum range on its ``Parameter``; ``device_channels`` adds them. Old-style
drivers declare no maximum range.

Reading the channels inspects methods only; it calls none of them and never
touches hardware.
"""

from __future__ import annotations

import inspect

from zcore.devices.declarations import Unlimited
from zcore.scan_settings import NOT_DECLARED, ControlChannel, DeviceChannels, ReadoutChannel


def _signature(method):
    try:
        return inspect.signature(method)
    except (TypeError, ValueError):
        return None


def _positional_count(method) -> int | None:
    """Number of positional parameters, or None when the method takes
    ``*args`` or has no signature."""
    signature = _signature(method)
    if signature is None:
        return None
    parameters = signature.parameters.values()
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in parameters):
        return None
    return sum(
        1
        for p in parameters
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )


def is_valid_getter(method) -> bool:
    """A readout method takes no positional argument."""
    return _positional_count(method) == 0


def is_valid_setter(method) -> bool:
    """A control method takes exactly one positional argument (the value)."""
    return _positional_count(method) == 1


def discover_logic_channels(logic) -> tuple[dict, dict]:
    """``(setters, getters)``: ``{channel name: bound method}`` of a device
    logic object, in ``dir()`` order. Properties and other descriptors are
    not evaluated."""
    setters, getters = {}, {}
    if logic is None:
        return setters, getters
    for method_name in dir(logic):
        if not method_name.startswith(("get_", "set_")):
            continue
        try:
            static_member = inspect.getattr_static(logic, method_name)
        except AttributeError:
            continue
        if isinstance(static_member, (staticmethod, classmethod)):
            static_member = static_member.__func__
        if not callable(static_member):
            # Avoid evaluating properties and arbitrary descriptors merely
            # because their names resemble scan channels.
            continue
        method = getattr(logic, method_name)
        if not callable(method):
            continue
        if method_name.startswith("get_") and is_valid_getter(method):
            getters[method_name[4:]] = method
        elif method_name.startswith("set_") and is_valid_setter(method):
            setters[method_name[4:]] = method
    return setters, getters


def _runner_spec(instance):
    runner = getattr(instance, "runner", None)
    return getattr(runner, "spec", None)


def _ordered(names, preferred):
    """``names`` with the ones in ``preferred`` first, in that order."""
    names = list(names)
    first = [name for name in preferred if name in names]
    return first + [name for name in names if name not in first]


def _control(name, spec) -> ControlChannel:
    if spec is None:
        return ControlChannel(name)
    parameter = spec.parameters.get(name)
    if parameter is None:  # a Trigger: no value range
        return ControlChannel(name, note="no range (trigger)" if name in spec.triggers else NOT_DECLARED)
    unit = parameter.unit or ""
    limits = parameter.limits
    if isinstance(limits, tuple):
        return ControlChannel(name, unit, (float(limits[0]), float(limits[1])), "")
    if isinstance(limits, Unlimited):
        return ControlChannel(name, unit, None, f"unlimited: {limits.reason}")
    return ControlChannel(name, unit, None, "no range")  # Choice, bool, text


def _readout_unit(name, spec) -> str:
    if spec is None:
        return ""
    parameter = spec.parameters.get(name)
    if parameter is not None:
        return parameter.unit or ""
    for multi in spec.multis.values():
        if name in multi.components:
            return multi.unit_of(name) or ""
    array = spec.arrays.get(name)
    if array is not None:
        return array.unit or ""
    return ""


def device_channels(instance) -> DeviceChannels:
    """The channels of one built device (its panel widget)."""
    logic = getattr(instance, "logic", None)
    if logic is None:
        return DeviceChannels(problem="this device offers no scan channels")
    try:
        setters, getters = discover_logic_channels(logic)
    except Exception as exc:  # a broken driver must not break the window
        return DeviceChannels(problem=f"could not read the channels: {exc}")
    spec = _runner_spec(instance)
    control_order = spec.controls if spec is not None else ()
    readout_order = tuple(spec.readouts) + tuple(spec.arrays) if spec is not None else ()
    controls = tuple(_control(name, spec) for name in _ordered(setters, control_order))
    readouts = tuple(
        ReadoutChannel(name, _readout_unit(name, spec)) for name in _ordered(getters, readout_order)
    )
    return DeviceChannels(controls=controls, readouts=readouts)
