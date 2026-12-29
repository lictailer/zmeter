"""How the main window's windows follow the session's channel catalog
(phase 2 PR 17; moved out of ``core/mainWindow.py``).

``CatalogView`` is the ``CatalogConsumer`` of ``SessionChannels``: the scan
list with its scans and menus, the artificial channel window, the device
buttons and the command router. They change together: when one of them fails,
all of them go back to the previous catalog. It also answers where a channel
or device is still used, which the scan list, the artificial channel window
and devices such as autofocus know.
"""

from __future__ import annotations

from zcore.channels.catalog import (
    DeviceCatalogError,
    DeviceCatalogRollbackError,
    DeviceCatalogSnapshot,
)
from zcore.channels.ids import ChannelId, UnknownChannelError

from .router_attachment import RouterAttachment


def _lists(channel_maps) -> dict[str, list[str]]:
    return {device: list(names) for device, names in channel_maps.items()}


class CatalogView:
    """``window`` is the main window, complete with its scan list, router and
    device buttons."""

    def __init__(self, window):
        self.window = window
        self.routers = RouterAttachment(window.command_router)

    # --- before a replacement ---------------------------------------------

    def blockers(self) -> tuple[str, ...]:
        if self.window.shutting_down:
            return ("application shutdown in progress",)
        return tuple(self.window.scanlist.catalog_mutation_blockers())

    def references(self, setters, getters, devices) -> tuple[str, ...]:
        scanlist = self.window.scanlist
        found = list(
            scanlist.find_channel_references(
                removed_setters=setters, removed_getters=getters, blocking_only=True
            )
        )
        found.extend(
            f"{source}: {channel}"
            for source, channel in self._artificial_references()
            if channel in setters or self._device_of(channel) in devices
        )
        pair = self.window.channels.artificial
        found.extend(
            f"artificial-channel readback of {name}: {pair.readback_of(name)}"
            for name in pair.original_channels
            if pair.readback_of(name) in getters
        )
        for device in self.window.equips.values():
            finder = getattr(device, "find_catalog_references", None)
            if callable(finder):
                found.extend(
                    finder(removed_setters=setters, removed_getters=getters, removed_device_labels=devices)
                )
        for name in sorted(devices):
            found.extend(scanlist.find_device_references(name, blocking_only=True))
        if devices:
            found.extend(
                use
                for use in scanlist.reference_uses()
                if use.collection not in {"past", "available-template"}
                and self._device_of(str(use.channel)) in devices
            )
        return tuple(dict.fromkeys(str(reference) for reference in found))

    def _artificial_references(self):
        pair = self.window.channels.artificial
        draft_x, draft_y = self._artificial_choices()
        return (
            ("artificial-channel active x", pair.original_channel_x_name),
            ("artificial-channel active y", pair.original_channel_y_name),
            ("artificial-channel draft x", draft_x),
            ("artificial-channel draft y", draft_y),
        )

    def _artificial_choices(self) -> tuple[str, str]:
        menus = (
            self.window.artificial_channel_2d.ocx_nested_menu,
            self.window.artificial_channel_2d.ocy_nested_menu,
        )
        return tuple(menu.name or menu.unresolved_name for menu in menus)

    def _device_of(self, channel) -> str | None:
        try:
            return ChannelId.parse(channel, self.window.channels.catalog.equipment).device
        except UnknownChannelError:
            return None

    # --- the replacement ----------------------------------------------------

    def prepare(self, staged: DeviceCatalogSnapshot):
        for name, device in staged.equipment.items():
            if not callable(getattr(device, "setWindowTitle", None)):
                raise DeviceCatalogError(
                    f"device '{name}' does not expose the required QWidget title API"
                )
        attached = self.routers.capture(self.window.equips, staged.equipment)
        choices = self._artificial_choices()
        try:
            self.routers.attach_new(attached)
            buttons = self.window.prepare_device_buttons(staged.equipment)
        except Exception as error:
            failures = _attempt(
                ("detach staged router metadata", lambda: self.routers.detach(attached["replacement_objects"])),
                ("restore router metadata attributes", lambda: self.routers.restore_attributes(attached)),
            )
            if failures:
                raise DeviceCatalogRollbackError(error, failures) from error
            raise
        return {"attached": attached, "buttons": buttons, "choices": choices, "done": set()}

    def install(self, plan, staged: DeviceCatalogSnapshot) -> None:
        done = plan["done"]
        done.add("detach")
        self.routers.detach(plan["attached"]["removed_objects"])
        done.add("artificial")
        self.window.artificial_channel_2d.refresh_channel_choices(_lists(staged.setter_channels))
        self.window.artificial_channel_2d.refresh_readback_choices(
            _lists(staged.getter_channels), staged.history_channels
        )
        done.add("scans")
        self._show_in_scans(staged)
        done.add("buttons")
        self.window.commit_device_buttons(plan["buttons"])
        done.add("router")
        self.window.command_router.publish_catalog(self.window.channels.router_catalog())

    def restore(self, plan, previous: DeviceCatalogSnapshot) -> list[tuple[str, Exception]]:
        attached, buttons, done = plan["attached"], plan["buttons"], plan["done"]
        steps = [
            ("buttons", "restore device buttons", lambda: self.window.rollback_device_buttons(buttons)),
            ("scans", "restore scan-list consumers", lambda: self._show_in_scans(previous)),
            ("artificial", "restore artificial-channel choices", lambda: self._restore_choices(previous, plan["choices"])),
            (None, "restore device window titles", lambda: self.window.restore_device_titles(buttons)),
            (None, "detach staged router metadata", lambda: self.routers.detach(attached["replacement_objects"])),
            (None, "restore router metadata attributes", lambda: self.routers.restore_attributes(attached)),
            ("detach", "restore removed router attachments", lambda: self.routers.attach_removed(attached)),
            (
                "router",
                "republish previous router catalog",
                lambda: self.window.command_router.publish_catalog(self.window.channels.router_catalog()),
            ),
        ]
        return _attempt(*((text, call) for step, text, call in steps if step is None or step in done))

    def finish(self, plan) -> None:
        self.window.finalize_device_buttons(plan["buttons"])

    def _show_in_scans(self, catalog: DeviceCatalogSnapshot) -> None:
        self.window.scanlist.refresh_catalog(_lists(catalog.setter_channels), _lists(catalog.getter_channels))

    def _restore_choices(self, catalog: DeviceCatalogSnapshot, choices) -> None:
        window = self.window.artificial_channel_2d
        window.refresh_channel_choices(_lists(catalog.setter_channels))
        window.ocx_nested_menu.set_chosen_one(choices[0])
        window.ocy_nested_menu.set_chosen_one(choices[1])
        window.refresh_readback_choices(_lists(catalog.getter_channels), catalog.history_channels)


def _attempt(*steps) -> list[tuple[str, Exception]]:
    """Run every step; the ones that failed, with their error."""
    failures = []
    for text, call in steps:
        try:
            call()
        except Exception as error:
            failures.append((text, error))
    return failures
