"""Attaching the command router to device objects (moved out of
``core/mainWindow.py`` in phase 2 PR 17).

A device that sends requests to other devices (autofocus, autoposition) gets
the router through its ``configure_command_router`` hook, or as the attributes
``command_router``, ``device_label`` and ``source_device`` on its panel, logic
and hardware. When the device list changes, new devices get it and removed
ones lose it; a failed change puts everything back (``core/catalog_view.py``).
"""

from __future__ import annotations

import inspect

from zcore.channels.catalog import DeviceCatalogError


def _signature(method):
    try:
        return inspect.signature(method)
    except (TypeError, ValueError):
        return None


class RouterAttachment:
    def __init__(self, router):
        self.router = router

    def attach_all(self, equipment) -> None:
        """Attach the router to every device of ``{name: device}``."""
        visited_objects = set()
        for device_label, device in equipment.items():
            self.attach(device, device_label=device_label, visited_objects=visited_objects)

    def attach(
        self,
        obj,
        *,
        device_label,
        visited_objects,
    ):
        if obj is None:
            return

        object_id = id(obj)
        if object_id in visited_objects:
            return
        visited_objects.add(object_id)

        configure_router = getattr(obj, "configure_command_router", None)
        configured_root = False
        if callable(configure_router):
            signature = _signature(configure_router)
            accepts_source_device = signature is not None and (
                "source_device" in signature.parameters
                or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in signature.parameters.values()
                )
            )
            if accepts_source_device:
                configure_router(self.router, source_device=device_label)
            else:
                configure_router(self.router)
            configured_root = True

        try:
            obj.device_label = device_label
        except Exception:
            pass

        try:
            obj.command_router = self.router
        except Exception:
            pass

        if configured_root:
            return

        children_getter = getattr(obj, "command_router_children", None)
        if callable(children_getter):
            children = tuple(children_getter())
        else:
            children = (
                getattr(obj, "logic", None),
                getattr(obj, "hardware", None),
            )
        for child in children:
            if child is not None:
                self.attach(
                    child,
                    device_label=device_label,
                    visited_objects=visited_objects,
                )

    @staticmethod
    def _objects(equipment):
        objects = []
        seen = set()

        def append_object(obj):
            if obj is None or id(obj) in seen:
                return
            seen.add(id(obj))
            objects.append(obj)
            children_getter = getattr(obj, "command_router_children", None)
            if callable(children_getter):
                children = tuple(children_getter())
            else:
                children = (
                    getattr(obj, "logic", None),
                    getattr(obj, "hardware", None),
                )
            for child in children:
                append_object(child)

        for equipment_window in equipment:
            append_object(equipment_window)
        return tuple(objects)

    def capture(self, old_equipment, equipment):
        """Check that the router can be attached to the devices that are new
        in ``equipment`` and detached from those that are gone, and remember
        what they hold now. Changes nothing."""
        new_labels_by_identity = {}
        for device_label, equipment_window in equipment.items():
            new_labels_by_identity.setdefault(id(equipment_window), []).append(device_label)
        for old_label, equipment_window in old_equipment.items():
            new_labels = new_labels_by_identity.get(id(equipment_window), ())
            if new_labels and old_label not in new_labels:
                raise DeviceCatalogError(
                    "device labels are stable; applying one existing instance under "
                    f"a new label is unsupported ({old_label!r} -> {new_labels[0]!r})"
                )
        if any(len(labels) > 1 for labels in new_labels_by_identity.values()):
            raise DeviceCatalogError(
                "one device instance cannot be published under multiple labels"
            )

        replacements = {
            device_label: equipment_window
            for device_label, equipment_window in equipment.items()
            if old_equipment.get(device_label) is not equipment_window
        }
        removed = {
            device_label: equipment_window
            for device_label, equipment_window in old_equipment.items()
            if equipment.get(device_label) is not equipment_window
        }
        replacement_objects = self._objects(replacements.values())
        retained_object_ids = {
            id(obj) for obj in self._objects(equipment.values())
        }
        removed_objects = tuple(
            obj
            for obj in self._objects(removed.values())
            if id(obj) not in retained_object_ids
        )
        affected_objects = (*replacement_objects, *removed_objects)
        for obj in affected_objects:
            configure_router = getattr(obj, "configure_command_router", None)
            detach_router = getattr(obj, "detach_command_router", None)
            if callable(configure_router) and not callable(detach_router):
                raise DeviceCatalogError(
                    "runtime catalog replacement requires objects with "
                    "configure_command_router() to also implement an idempotent "
                    "detach_command_router() rollback hook"
                )
        missing = object()
        captured = []
        for obj in affected_objects:
            captured.append(
                (
                    obj,
                    {
                        attribute: getattr(obj, attribute, missing)
                        for attribute in (
                            "command_router",
                            "device_label",
                            "source_device",
                        )
                    },
                )
            )
        return {
            "replacements": replacements,
            "removed": removed,
            "replacement_objects": replacement_objects,
            "removed_objects": removed_objects,
            "missing": missing,
            "captured": tuple(captured),
        }

    @staticmethod
    def restore_attributes(capture) -> None:
        missing = capture["missing"]
        for obj, attributes in reversed(capture["captured"]):
            for attribute, value in attributes.items():
                try:
                    if value is missing:
                        delattr(obj, attribute)
                    else:
                        setattr(obj, attribute, value)
                except (AttributeError, RuntimeError):
                    pass

    def attach_new(self, capture):
        visited_objects = set()
        for device_label, equipment_window in capture["replacements"].items():
            self.attach(
                equipment_window,
                device_label=device_label,
                visited_objects=visited_objects,
            )

    def detach(self, objects):
        for obj in reversed(tuple(objects)):
            detach_router = getattr(obj, "detach_command_router", None)
            if callable(detach_router):
                detach_router()
            for attribute in ("command_router", "device_label", "source_device"):
                try:
                    delattr(obj, attribute)
                except (AttributeError, RuntimeError):
                    pass

    def attach_removed(self, capture):
        visited_objects = set()
        for device_label, equipment_window in capture["removed"].items():
            self.attach(
                equipment_window,
                device_label=device_label,
                visited_objects=visited_objects,
            )
