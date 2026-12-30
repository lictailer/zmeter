"""What the pages of the Artificial Channel window share (phase 2 U5): the
menus of the two outputs and their readbacks, Set Config, Read, Set with Stop,
and the config files. ``artificial_channel_2d_main.py`` is the linear page,
``artificial_polar_page.py`` the polar one.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from copy import deepcopy

from PyQt6 import QtCore, QtWidgets

from zcore.channels.providers import HISTORY
from zui.device_log import append_device_log, configure_device_log

from .artificial_channel_logic import ArtificialChannelLogic
from .nested_menu import NestedMenu


class ArtificialPage(QtWidgets.QWidget):
    """The page of one artificial channel. ``center_devices()`` names the
    devices a polar channel can follow. A page builds its widgets in
    ``_build_widgets`` and has ``ocx_nested_menu``, ``ocy_nested_menu``,
    ``ocx_readback_menu``, ``ocy_readback_menu``, ``setconfig_pushButton``,
    ``setvalue_pushButton``, ``readvalue_pushButton``, ``saveconfig_pushButton``,
    ``loadconfig_pushButton`` and ``log_plainTextEdit``.

    ``change(mutate)`` runs ``mutate()``, which installs a new configuration,
    and undoes it when it is refused (``SessionChannels.change_artificial``).
    """

    sig_configured = QtCore.pyqtSignal()  # Set Config was applied
    # The move of Set Value ended; the text says what failed ("" when nothing).
    sig_move_ended = QtCore.pyqtSignal(str)

    def __init__(
        self,
        logic: ArtificialChannelLogic,
        setter_equipment_info: dict,
        parent: QtWidgets.QWidget | None = None,
        *,
        getter_equipment_info: dict | None = None,
        history_channels=(),
        is_busy: Callable[[], bool] | None = None,
        change: Callable[[Callable[[], None]], object] | None = None,
        center_devices: Callable[[], tuple[str, ...]] | None = None,
    ):
        super().__init__(parent)
        self.logic = logic
        self._change = change or (lambda mutate: mutate())
        self._is_busy = is_busy or (lambda: False)
        self._center_devices = center_devices or (lambda: ())
        self._move_thread: threading.Thread | None = None
        channel_choices, available = self._build_channel_choices(setter_equipment_info)
        self._channel_choices = deepcopy(channel_choices)
        self._available_original_channels = available
        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info or {})
        self._history_channels = frozenset(history_channels)

        self._build_widgets()
        configure_device_log(self.log_plainTextEdit)
        for menu in (self.ocx_nested_menu, self.ocy_nested_menu):
            menu.set_choices(deepcopy(channel_choices))
        self._refresh_readback_choices()
        self._connect_signals()
        self._load_from_logic_config()
        self._update_target_labels(self.logic.state)
        self._update_state_labels(self.logic.state)
        self._append_log(
            "INFO",
            f"Artificial channel ready: {'/'.join(self.logic.artificial_channels)} "
            f"mapped to {'/'.join(self.logic.original_channels)}.",
        )

    # --- what a page defines ----------------------------------------------------

    def _build_widgets(self) -> None:
        raise NotImplementedError

    def _load_from_logic_config(self) -> None:
        """Show the configuration of the logic in the config box."""
        raise NotImplementedError

    def _show_config(self, config: dict) -> None:
        """Show ``to_config`` data in the config box; ``_apply_config``
        installs it."""
        raise NotImplementedError

    def _apply_config(self) -> None:
        """Install the config box in the logic. Raises when it is refused."""
        raise NotImplementedError

    def _update_config_labels(self) -> None:
        raise NotImplementedError

    def _update_state_labels(self, state: dict) -> None:
        raise NotImplementedError

    def _update_target_labels(self, target: dict) -> None:
        raise NotImplementedError

    def _chosen_target(self) -> dict[str, float]:
        """The target of the lower Set, ``{mover: value}``."""
        raise NotImplementedError

    def refresh_center_devices(self) -> None:
        """The devices that can give a center changed."""

    # --- signals --------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.setconfig_pushButton.clicked.connect(self._on_set_config_clicked)
        self.setvalue_pushButton.clicked.connect(self._on_set_value_clicked)
        self.sig_move_ended.connect(self._on_move_ended)
        self.readvalue_pushButton.clicked.connect(self._on_read_clicked)
        for output, readback in self._output_menus():
            output.menu_chosen.connect(
                lambda _name, o=output, r=readback: self._on_output_changed(o, r)
            )
        self.saveconfig_pushButton.clicked.connect(self._on_save_config_clicked)
        self.loadconfig_pushButton.clicked.connect(self._on_load_config_clicked)
        self.logic.sig_target_changed.connect(self._update_target_labels)
        self.logic.sig_state_changed.connect(self._update_state_labels)
        self.logic.sig_log.connect(self._append_log)

    def _append_log(self, level, message):
        append_device_log(self.log_plainTextEdit, level, message)

    def _log_event(self, level, message):
        print(message)
        self._append_log(level, message)

    @staticmethod
    def _build_channel_choices(setter_equipment_info: dict):
        channel_choices = []
        available_channels = set()
        for equipment_name, channel_names in setter_equipment_info.items():
            if equipment_name in ("artificial_channel", "default"):
                continue
            channel_names = list(channel_names)
            channel_choices.append({equipment_name: channel_names})
            for channel_name in channel_names:
                available_channels.add(
                    f"{equipment_name}_{channel_name}"
                )
        if not channel_choices:
            channel_choices = [{"none": ["none"]}]
        return channel_choices, available_channels

    def _output_menus(self):
        return (
            (self.ocx_nested_menu, self.ocx_readback_menu),
            (self.ocy_nested_menu, self.ocy_readback_menu),
        )

    def _refresh_readback_choices(self) -> None:
        """The readback menu of each output: the readout channels, and
        History first when ZMeter keeps the last value set on the output."""
        for output, readback in self._output_menus():
            history = [HISTORY] if output.name in self._history_channels else []
            readback.set_choices([*history, *deepcopy(self._readback_choices)])

    def _show_readback(self, menu: NestedMenu, readback: str) -> None:
        if readback:
            menu.set_chosen_one(readback)
        else:
            menu.name = menu.unresolved_name = ""
            menu.button.setText("choose")

    def _on_output_changed(self, output: NestedMenu, readback: NestedMenu) -> None:
        """Another output: offer its own readbacks and take its default."""
        self._refresh_readback_choices()
        self._show_readback(readback, self.logic.default_readback(output.name))

    def refresh_readback_choices(self, getter_equipment_info: dict, history_channels) -> None:
        """The readout channels changed. A chosen readback that is gone is
        shown as unresolved; an output that had none gets its default."""
        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info)
        self._history_channels = frozenset(history_channels)
        self._refresh_readback_choices()
        for output, readback in self._output_menus():
            if not (readback.name or readback.unresolved_name):
                self._show_readback(readback, self.logic.default_readback(output.name))

    def refresh_channel_choices(self, setter_equipment_info: dict) -> None:
        """Refresh both existing menus without replacing their widgets.

        ``NestedMenu.set_choices`` owns selection reconciliation: a still-valid
        choice is retained and a removed choice is made visibly unresolved.
        This wrapper rolls both menus back if either refresh raises so callers
        can keep a catalog application transactional.
        """

        channel_choices, available_channels = self._build_channel_choices(
            setter_equipment_info
        )
        old_choices = deepcopy(self._channel_choices)
        old_available = set(self._available_original_channels)
        old_x = self.ocx_nested_menu.name
        old_y = self.ocy_nested_menu.name

        try:
            self.ocx_nested_menu.set_choices(channel_choices)
            self.ocy_nested_menu.set_choices(channel_choices)
        except Exception:
            self.ocx_nested_menu.set_choices(old_choices)
            self.ocy_nested_menu.set_choices(old_choices)
            self.ocx_nested_menu.set_chosen_one(old_x)
            self.ocy_nested_menu.set_chosen_one(old_y)
            self._available_original_channels = old_available
            raise

        self._channel_choices = deepcopy(channel_choices)
        self._available_original_channels = available_channels

    def chosen_outputs(self) -> tuple[str, str]:
        menus = (self.ocx_nested_menu, self.ocy_nested_menu)
        return tuple(menu.name or menu.unresolved_name for menu in menus)

    def choose_outputs(self, outputs: tuple[str, str]) -> None:
        self.ocx_nested_menu.set_chosen_one(outputs[0])
        self.ocy_nested_menu.set_chosen_one(outputs[1])
        self._refresh_readback_choices()

    def _show_outputs(self, config: dict) -> None:
        """Choose the outputs and readbacks of ``config``. Files saved before
        the readback choice have none: the default ones."""
        self.choose_outputs(tuple(str(config["original_channels"][axis]) for axis in "xy"))
        readbacks = config.get("readbacks") or {}
        for axis, (output, readback) in zip("xy", self._output_menus()):
            chosen = str(readbacks.get(axis) or "")
            self._show_readback(readback, chosen or self.logic.default_readback(output.name))

    def _chosen_output_names(self) -> tuple[str, str]:
        """The outputs of the config box; an unresolved one stays as it is."""
        return tuple(
            menu.name.strip() or name
            for menu, name in zip((self.ocx_nested_menu, self.ocy_nested_menu), self.logic.original_channels)
        )

    # --- Set Config --------------------------------------------------------------

    def _on_set_config_clicked(self) -> bool:
        previous = self.logic.capture_configuration_state()
        try:
            self._change(self._apply_config)
        except Exception as exc:
            self.logic.restore_configuration_state(previous, emit_signals=False)
            self._load_from_logic_config()
            self._log_event("ERROR", f"[ArtificialChannel] Set config failed: {exc}")
            QtWidgets.QMessageBox.warning(self, "Set Config Failed", str(exc))
            return False

        self._update_config_labels()
        self.logic.emit_configuration_state(
            target_values=dict.fromkeys(self.logic.movers, "Unknown")
        )
        self._log_event(
            "INFO",
            f"[ArtificialChannel] Configuration applied: {'/'.join(self.logic.artificial_channels)} "
            f"mapped to {'/'.join(self.logic.original_channels)}.",
        )
        # Nothing was written; show where the two outputs are now.
        self._show_present_values()
        self.sig_configured.emit()
        return True

    def _show_present_values(self) -> bool:
        try:
            state = self.logic.read_all_channel_values(adopt=not self._is_busy())
        except Exception as exc:
            self._log_event("WARNING", f"[ArtificialChannel] {exc}")
            return False
        unknown = [
            name for name in self.logic.original_channels if isinstance(state[name], str)
        ]
        if unknown:
            self._log_event(
                "WARNING",
                f"[ArtificialChannel] The present value of {' and '.join(unknown)} is unknown. "
                "Choose a readback channel, then press Set in config.",
            )
        return not unknown

    def _on_read_clicked(self):
        if self._show_present_values():
            state = self.logic.state
            self._log_event(
                "INFO",
                "[ArtificialChannel] Read "
                + ", ".join(
                    f"{name}={self._format_value(state[name])}"
                    for name in (*self.logic.original_channels, *self.logic.artificial_channels)
                    if name in state
                )
                + ".",
            )

    def _on_set_value_clicked(self):
        """Move to the target. A ramp takes as long as the devices need, so
        it runs on its own thread, and the button is Stop meanwhile."""
        if self._move_thread is not None:
            self.logic.stop()
            return
        if self.logic.moving:
            self._log_event(
                "WARNING", "[ArtificialChannel] Not set: a scan or queue write is moving these channels."
            )
            return
        target = self._chosen_target()
        self._log_event(
            "INFO",
            "[ArtificialChannel] Requested artificial target "
            + ", ".join(f"{name}={value:.6f}" for name, value in target.items())
            + ".",
        )
        self._set_value_text = self.setvalue_pushButton.text()
        self.setvalue_pushButton.setText("Stop")
        self.readvalue_pushButton.setEnabled(False)
        self._move_thread = threading.Thread(
            target=self._move, args=(target,), name="artificial-set-value", daemon=True
        )
        self._move_thread.start()

    def _move(self, target: dict[str, float]) -> None:
        failure = ""
        try:
            self.logic.move(target)
        except Exception as exc:
            failure = str(exc) or type(exc).__name__
        try:
            self.sig_move_ended.emit(failure)
        except RuntimeError:  # the window is gone (application shutdown)
            pass

    def _on_move_ended(self, failure: str) -> None:
        self._move_thread.join()
        self._move_thread = None
        self.setvalue_pushButton.setText(self._set_value_text)
        self.readvalue_pushButton.setEnabled(True)
        if failure:
            self._log_event("ERROR", f"[ArtificialChannel] Set value failed: {failure}")
            QtWidgets.QMessageBox.warning(self, "Set Value Failed", failure)

    def _on_save_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save Artificial Channel Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return
        if not file_path.lower().endswith(".json"):
            file_path = f"{file_path}.json"

        try:
            config = self.logic.to_config()
            with open(file_path, "w", encoding="utf-8") as handle:
                json.dump(config, handle, indent=2)
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel] Save config failed: {exc}")
            return

        self._log_event("INFO", f"[ArtificialChannel] Config saved to '{file_path}'.")

    def _on_load_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Load Artificial Channel Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return

        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                config = json.load(handle)

            # Files saved before phase 2 U4 have no type: they are linear.
            kind = config.get("type", "linear")
            if kind != self.logic.type:
                raise ValueError(f"this is a {kind} artificial channel, not a {self.logic.type} one.")
            outputs = [str(config["original_channels"][axis]) for axis in "xy"]
            missing = [name for name in outputs if name not in self._available_original_channels]
            if missing:
                raise ValueError(f"original channel(s) not available: {missing}")
            self._show_config(config)
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel] Load config failed: {exc}")
            self._load_from_logic_config()
            return

        if not self._on_set_config_clicked():
            self._log_event(
                "ERROR",
                "[ArtificialChannel] Load config failed: imported values could not be applied.",
            )
            return
        self._log_event("INFO", f"[ArtificialChannel] Config loaded from '{file_path}'.")

    @staticmethod
    def _format_value(value):
        if isinstance(value, str):
            return value
        try:
            return f"{float(value):.6f}"
        except Exception:
            return "Unknown"
