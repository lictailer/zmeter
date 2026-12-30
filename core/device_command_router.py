from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext
from threading import Thread
import uuid

from PyQt6 import QtCore

from zcore.channels import ChannelId, WriteSource
from zcore.channels.session_channels import SessionChannels


class DeviceCommandRouter(QtCore.QObject):
    sig_command_requested = QtCore.pyqtSignal(object)
    sig_command_responded = QtCore.pyqtSignal(object)
    sig_catalog_changed = QtCore.pyqtSignal(object)

    SUPPORTED_ACTIONS = {"read", "write", "list_catalog"}
    REQUIRED_REQUEST_KEYS = {
        "request_id",
        "source_device",
        "action",
        "target_device",
        "channel",
        "value",
    }

    def __init__(
        self,
        channels: SessionChannels,
        request_session,
        parent: QtCore.QObject | None = None,
    ):
        """``channels``: the session's channels. ``request_session()``: a
        context manager that leases the current device list for one request
        (the device manager's ``session_call``)."""
        super().__init__(parent)
        self.channels = channels
        self._request_session = request_session
        self.sig_command_requested.connect(
            self._handle_request,
            QtCore.Qt.ConnectionType.QueuedConnection,
        )

    @QtCore.pyqtSlot(object)
    def _handle_request(self, request: object) -> None:
        target = (self.channels.catalog.equipment.get(request.get("target_device"))
                  if isinstance(request, dict) else None)
        if getattr(target, "route_commands_in_background", False):
            request = deepcopy(request)
            # Reserve before dispatch so shutdown cannot destroy the target
            # between this Qt slot and admission on the background thread.
            lease = self._request_session()
            try:
                lease.__enter__()
            except Exception:
                # The usual routing path constructs the structured refusal.
                self.sig_command_responded.emit(self.route_command(request))
                return

            def route():
                try:
                    self.sig_command_responded.emit(self.route_command(request))
                finally:
                    lease.__exit__(None, None, None)

            try:
                Thread(target=route, name="DeviceCommandRouter", daemon=False).start()
            except Exception:
                lease.__exit__(None, None, None)
                raise
            return
        response = self.route_command(request)
        self.sig_command_responded.emit(response)

    def write_refusal(self, device: str, channel: str, value) -> str | None:
        """Why the safety gate would refuse a routed write, or ``None``.
        Nothing is written."""
        return self.channels.service.refusal(
            ChannelId(device, channel), value, WriteSource.ROUTER
        )

    # The center of an artificial channel, for a device that finds a position
    # (devices/auto_position). ``outputs`` are the full names of the two
    # channels it moves. Each raises ``ValueError`` when the center cannot
    # come from there.

    def artificial_names(self) -> tuple[str, ...]:
        """The names in the list of the Artificial Channel window."""
        return tuple(entry.name for entry in self.channels.artificial.entries)

    def check_center(self, name: str, outputs) -> None:
        self.channels.center_channel(name, outputs)

    def prepare_center(self, name: str, outputs) -> None:
        """Before the first move of a run."""
        self.channels.center_channel(name, outputs).prepare_center_run()

    def set_center(self, name: str, point: dict[str, float], device: str) -> None:
        """The run of ``device`` left the outputs at ``point`` (``{output:
        value}``): the new center."""
        self.channels.center_channel(name, tuple(point)).take_center(point, device)

    def route_command(self, request: object) -> dict:
        if not isinstance(request, dict):
            return self._make_error_response(
                request_id=None,
                source_device="unknown",
                action=None,
                target_device=None,
                channel=None,
                error_code="invalid_request",
                error_message="Command request must be a dictionary.",
            )

        missing_keys = sorted(self.REQUIRED_REQUEST_KEYS.difference(request))
        if missing_keys:
            return self._make_error_response(
                request_id=request.get("request_id"),
                source_device=request.get("source_device", "unknown"),
                action=request.get("action"),
                target_device=request.get("target_device"),
                channel=request.get("channel"),
                error_code="invalid_request",
                error_message=f"Missing required request keys: {', '.join(missing_keys)}.",
            )

        request_id = request.get("request_id")
        source_device = request.get("source_device")
        action = request.get("action")
        target_device = request.get("target_device")
        channel = request.get("channel")
        value = request.get("value")

        if not source_device:
            return self._make_error_response(
                request_id=request_id,
                source_device="unknown",
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="invalid_request",
                error_message="source_device is required.",
            )

        if action not in self.SUPPORTED_ACTIONS:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="unsupported_action",
                error_message=f"Unsupported action '{action}'.",
            )

        try:
            # The manager lease starts before catalog lookup and remains held
            # through validation, execution, and response construction.  This
            # makes list/read/write one linearizable request boundary.
            with self._request_session() as device_snapshot:
                return self._route_with_device_session(
                    request_id=request_id,
                    source_device=source_device,
                    action=action,
                    target_device=target_device,
                    channel=channel,
                    value=value,
                    device_snapshot=device_snapshot,
                )
        except Exception as exc:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code=self._execution_error_code(exc),
                error_message=str(exc),
            )

    def _route_with_device_session(
        self,
        *,
        request_id,
        source_device,
        action,
        target_device,
        channel,
        value,
        device_snapshot,
    ):
        session_generation = int(getattr(device_snapshot, "generation", 0))
        applied_generation = int(self.channels.devices.generation)
        if session_generation != applied_generation:
            raise RuntimeError(
                "device catalog is not synchronized with the active manager "
                f"generation ({applied_generation} != {session_generation})"
            )

        catalog = self.channels.router_catalog()

        if action == "list_catalog":
            return self._make_success_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                value=None,
                catalog=catalog,
            )

        if not target_device:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="unknown_device",
                error_message="target_device is required.",
            )

        target_catalog = catalog.get(target_device)
        if target_catalog is None:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="unknown_device",
                error_message=f"Unknown target device '{target_device}'.",
            )

        if not channel:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="unknown_channel",
                error_message="channel is required.",
            )

        allowed_channels = (
            target_catalog["readable"] if action == "read" else target_catalog["writable"]
        )
        if channel not in allowed_channels:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="unknown_channel",
                error_message=(
                    f"Channel '{channel}' is not available for action '{action}' "
                    f"on device '{target_device}'."
                ),
            )

        if action == "write" and value is None:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code="missing_value",
                error_message="Write requests require a non-null value.",
            )

        target_channel = ChannelId(target_device, channel)
        try:
            target = self.channels.catalog.equipment.get(target_device)
            scope = getattr(getattr(target, "logic", None), "routed_request", None)
            with scope() if callable(scope) else nullcontext():
                if action == "read":
                    result_value = self.channels.service.read(target_channel)
                else:
                    result = self.channels.service.write(
                        target_channel, value, WriteSource.ROUTER
                    )
                    if not result.written:
                        return self._make_error_response(
                            request_id=request_id,
                            source_device=source_device,
                            action=action,
                            target_device=target_device,
                            channel=channel,
                            error_code="write_refused",
                            error_message=(
                                f"{target_channel} = {value!r} was not written "
                                f"({result.status.value}): {result.reason}"
                            ),
                        )
                    result_value = value
        except Exception as exc:
            return self._make_error_response(
                request_id=request_id,
                source_device=source_device,
                action=action,
                target_device=target_device,
                channel=channel,
                error_code=self._execution_error_code(exc),
                error_message=str(exc),
            )

        return self._make_success_response(
            request_id=request_id,
            source_device=source_device,
            action=action,
            target_device=target_device,
            channel=channel,
            value=result_value,
            catalog=None,
        )

    @staticmethod
    def _execution_error_code(error):
        if type(error).__name__ in {
            "DeviceCallRejectedError",
            "StaleDeviceGenerationError",
            "DeviceUnavailableError",
            "DeviceManagerBusyError",
            "DeviceActivityRejectedError",
        }:
            return "device_unavailable"
        message = str(error).lower()
        if any(
            marker in message
            for marker in (
                "device teardown",
                "device is removing",
                "device was removed",
                "stale device generation",
            )
        ):
            return "device_unavailable"
        return "execution_error"

    def publish_catalog(self, catalog: dict) -> None:
        self.sig_catalog_changed.emit(deepcopy(catalog))

    def _make_success_response(
        self,
        *,
        request_id,
        source_device,
        action,
        target_device,
        channel,
        value,
        catalog,
    ) -> dict:
        return {
            "request_id": request_id,
            "ok": True,
            "action": action,
            "source_device": source_device,
            "target_device": target_device,
            "channel": channel,
            "value": value,
            "catalog": deepcopy(catalog),
            "error_code": None,
            "error_message": None,
        }

    def _make_error_response(
        self,
        *,
        request_id,
        source_device,
        action,
        target_device,
        channel,
        error_code,
        error_message,
    ) -> dict:
        return {
            "request_id": request_id,
            "ok": False,
            "action": action,
            "source_device": source_device,
            "target_device": target_device,
            "channel": channel,
            "value": None,
            "catalog": None,
            "error_code": error_code,
            "error_message": error_message,
        }


class DeviceCommandClient(QtCore.QObject):
    sig_response = QtCore.pyqtSignal(object)
    sig_catalog_changed = QtCore.pyqtSignal(object)

    def __init__(
        self,
        command_router: DeviceCommandRouter,
        source_device: str,
        parent: QtCore.QObject | None = None,
    ):
        super().__init__(parent)
        self.command_router = command_router
        self.source_device = source_device
        self._pending_request_ids: set[str] = set()
        self._closed = False

        self.command_router.sig_command_responded.connect(self._handle_response)
        self.command_router.sig_catalog_changed.connect(self._forward_catalog_changed)

    def request_catalog(self, request_id: str | None = None) -> str:
        return self.send_request(
            action="list_catalog",
            target_device=None,
            channel=None,
            value=None,
            request_id=request_id,
        )

    def request_read(
        self,
        target_device: str,
        channel: str,
        request_id: str | None = None,
    ) -> str:
        return self.send_request(
            action="read",
            target_device=target_device,
            channel=channel,
            value=None,
            request_id=request_id,
        )

    def request_write(
        self,
        target_device: str,
        channel: str,
        value,
        request_id: str | None = None,
    ) -> str:
        return self.send_request(
            action="write",
            target_device=target_device,
            channel=channel,
            value=value,
            request_id=request_id,
        )

    def send_request(
        self,
        *,
        action: str,
        target_device,
        channel,
        value,
        request_id: str | None = None,
    ) -> str:
        if self._closed:
            raise RuntimeError("device command client is closed")
        request_id = request_id or str(uuid.uuid4())
        self._pending_request_ids.add(request_id)
        self.command_router.sig_command_requested.emit(
            {
                "request_id": request_id,
                "source_device": self.source_device,
                "action": action,
                "target_device": target_device,
                "channel": channel,
                "value": value,
            }
        )
        return request_id

    def close(self) -> None:
        """Idempotently detach this client from router broadcasts."""

        if self._closed:
            return
        self._closed = True
        self._pending_request_ids.clear()
        for signal, slot in (
            (self.command_router.sig_command_responded, self._handle_response),
            (self.command_router.sig_catalog_changed, self._forward_catalog_changed),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    @QtCore.pyqtSlot(object)
    def _handle_response(self, response: object) -> None:
        if self._closed:
            return
        if not isinstance(response, dict):
            return
        request_id = response.get("request_id")
        if request_id not in self._pending_request_ids:
            return
        self._pending_request_ids.discard(request_id)
        self.sig_response.emit(response)

    @QtCore.pyqtSlot(object)
    def _forward_catalog_changed(self, catalog: object) -> None:
        if self._closed:
            return
        self.sig_catalog_changed.emit(catalog)
