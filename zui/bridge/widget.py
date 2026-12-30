"""``BridgeWidget``: the AutoPanel of a declarative device, plus the old-style
``.logic`` and lifecycle methods that the registry and ``DeviceManager`` call
(ADR 004, decision 7; ADR 003 transition interface, removed at the end of
phase 5).

Thread rules (``documents/device_contract.md``, "Lifecycle contract"):
``request_connect`` and ``set_address`` run on the GUI thread (registry
construction and profile start-up). Every other lifecycle method may run on a
``DeviceManager`` worker thread, so it touches no widget: it only calls the
Runner, and the panel follows through the Runner's events.
"""

from __future__ import annotations

from zcore.runner import Operation, Source
from zui.auto_panel import AutoPanel

from .facade import make_logic_facade

DEFAULT_QUIESCE_S = 5.0
DEFAULT_SHUTDOWN_S = 10.0


class BridgeWidget(AutoPanel):
    """A device panel the old core can use. ``runner`` is the device's
    ``zcore.runner.Runner``; ``.logic`` is its generated logic facade."""

    # The router may call ``.logic`` off the GUI thread: every facade call
    # only waits on the Runner, so a routed ramp never freezes the window.
    route_commands_in_background = True

    def __init__(
        self,
        runner,
        parent=None,
        *,
        quiesce_timeout_s: float = DEFAULT_QUIESCE_S,
        shutdown_timeout_s: float = DEFAULT_SHUTDOWN_S,
    ):
        super().__init__(runner, parent)
        self.logic = make_logic_facade(type(runner.device), runner)
        self.quiesce_timeout_s = quiesce_timeout_s
        self.shutdown_timeout_s = shutdown_timeout_s

    # --- GUI thread ---

    def set_address(self, address) -> None:
        """Show the configured address in the address field."""
        if address in (None, ""):
            return
        if self.spec.connection.address is int:
            self.address_edit.setValue(int(address))
        else:
            self.address_edit.setText(str(address))

    def request_connect(self, address) -> None:
        """Submit a connect and return at once; the panel shows the result
        (profile start-up connection)."""
        self.set_address(address)
        self._submit(Operation.connect(address, source=Source.PANEL))

    # --- any thread: Runner calls only, no widget ---

    def connect_device(self, address, timeout_s: float) -> bool:
        """Connect and wait for the result; raise if it is not ok."""
        result = self.runner.connect(address, source=Source.PANEL, timeout=timeout_s)
        if not result.is_ok:
            raise RuntimeError(f"connect failed ({result.status.value}): {result.reason}")
        return True

    def disconnect_device(self) -> bool:
        """Disconnect and leave the outputs exactly where they are (no safe
        value is written); raise if it fails."""
        result = self.runner.disconnect(source=Source.PANEL)
        if not result.is_ok:
            raise RuntimeError(f"disconnect failed ({result.status.value}): {result.reason}")
        return True

    def stop_scan(self) -> bool:
        """Before a scan: pause polling, refuse connect, disconnect, reset and
        self-test, and wait with a bound for a panel call in progress. False
        if it did not end in time (the scan must not start). Idempotent."""
        return self.runner.begin_scan(self.quiesce_timeout_s)

    def start_scan(self) -> bool:
        """After a scan: accept every panel call and resume polling (unless
        paused otherwise). Idempotent."""
        self.runner.end_scan()
        return True

    def force_stop(self) -> bool:
        """The old core's force stop (scan Stop, restart, application
        shutdown): ``Runner.halt()``. It stops ramps and motion, drops queued
        writes and refuses scan writes until the next scan boundary, and keeps
        the outputs where they are (no safe values). Returns at once, so the
        GUI thread that calls it never waits for the device. Raises if
        ``stop_hardware()`` failed, so the manager reports an uncertain stop."""
        hardware = self.runner.halt("force stop requested by zmeter")
        if not hardware.is_ok:
            raise RuntimeError(f"force stop: {hardware.reason}")
        return True

    def terminate_dev(self) -> bool:
        """Final teardown: disconnect (no safe value is written; the outputs
        stay where they are) and Runner threads stopped with a bound. Raises
        if the Runner did not stop in time."""
        stopped = self.runner.shutdown(self.shutdown_timeout_s)
        self.bridge.close()
        if not stopped:
            raise RuntimeError(
                f"{self.runner.name}: the device Runner did not stop within {self.shutdown_timeout_s:g} s"
            )
        return True

    def is_busy(self) -> bool:
        return self.runner.is_busy

    def is_connected(self) -> bool:
        return self.runner.is_connected
