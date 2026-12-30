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
        return self.closed() or tuple(self.window.scanlist.catalog_mutation_blockers())

    def closed(self) -> tuple[str, ...]:
        if self.window.shutting_down or self.window.scanlist.ui_sealed:
            return ("ZMeter is closing",)
        return ()

    def running(self):
        return self.window.scanlist.running_work()

    def listed(self, setters, getters, devices) -> tuple[str, ...]:
        scanlist = self.window.scanlist
        uses = [
            *scanlist.find_channel_references(
                removed_setters=setters, removed_getters=getters, blocking_only=True
            ),
            *(use for name in sorted(devices) for use in scanlist.find_device_references(name, blocking_only=True)),
        ]
        return tuple(dict.fromkeys(use.owner_text() for use in uses))

    def queued(self, channels) -> tuple[str, ...]:
        uses = self.window.scanlist.find_channel_references(removed_setters=channels, removed_getters=channels)
        return tuple(dict.fromkeys(use.owner_text() for use in uses if use.collection == "queue"))

    def references(self, setters, getters, devices) -> tuple[str, ...]:
        found = []
        found.extend(
            f"{source}: {channel}"
            for source, channel in self._artificial_references()
            if channel in setters or self._device_of(channel) in devices
        )
        found.extend(
            f"{source}: {channel}" for source, channel in self._artificial_readbacks() if channel in getters
        )
        for device in self.window.equips.values():
            finder = getattr(device, "find_catalog_references", None)
            if callable(finder):
                found.extend(
                    finder(removed_setters=setters, removed_getters=getters, removed_device_labels=devices)
                )
        return tuple(dict.fromkeys(str(reference) for reference in found))

    def _artificial_references(self):
        drafts = self.window.artificial_channels_window.drafts()
        for entry in self.window.channels.artificial.entries:
            where = f"artificial channel '{entry.name}'"
            for name in entry.channel.original_channels:
                yield f"{where} output", name
            for name in drafts.get(entry.entry_id, ()):
                yield f"{where} output chosen in the window", name

    def _artificial_readbacks(self):
        for entry in self.window.channels.artificial.entries:
            for name in entry.channel.original_channels:
                yield f"artificial channel '{entry.name}' readback of {name}", entry.channel.readback_of(name)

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
        drafts = self.window.artificial_channels_window.drafts()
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
        return {"attached": attached, "buttons": buttons, "drafts": drafts, "done": set()}

    def install(self, plan, staged: DeviceCatalogSnapshot) -> None:
        done = plan["done"]
        done.add("detach")
        self.routers.detach(plan["attached"]["removed_objects"])
        done.add("artificial")
        self._show_in_artificial(staged)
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
            ("artificial", "restore artificial-channel choices", lambda: self._show_in_artificial(previous, plan["drafts"])),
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

    def _show_in_artificial(self, catalog: DeviceCatalogSnapshot, drafts=None) -> None:
        window = self.window.artificial_channels_window
        window.refresh_channels(
            _lists(catalog.setter_channels), _lists(catalog.getter_channels), catalog.history_channels
        )
        window.restore_drafts(drafts or {})


def _attempt(*steps) -> list[tuple[str, Exception]]:
    """Run every step; the ones that failed, with their error."""
    failures = []
    for text, call in steps:
        try:
            call()
        except Exception as error:
            failures.append((text, error))
    return failures
