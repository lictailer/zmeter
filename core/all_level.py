import copy
import sys

from PyQt6 import QtCore, QtWidgets, uic

from .brakets import Brakets
from .scan_info import ScanInfo
from .widget_helpers import clearLayout
from .individual_setter import IndividualSetter
from .nested_menu import NestedMenu
from .array_getters import EMPTY_CATALOG
from .getter_popup import GetterChoice, GetterGroup, GetterPopup
from .array_levels import (
    FIXED_AXIS_KEY,
    fixed_level_count,
    is_fixed_level,
    sync_fixed_levels,
)
import re


AVERAGE_GETTER_REGEX = re.compile(r"^level(\d+)_average_(.+)$")


def parse_average_getter_token(token):
    if not isinstance(token, str):
        return None
    match = AVERAGE_GETTER_REGEX.match(token)
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def is_average_getter_token(token):
    return parse_average_getter_token(token) is not None


UNRESOLVED_SUFFIX = " (unresolved)"


def mark_unresolved(channel, choice_names):
    """Display text for a channel; marks names missing from the current catalog."""
    if channel in choice_names:
        return channel
    return f"{channel}{UNRESOLVED_SUFFIX}"


class IndividualLevel(QtWidgets.QWidget):
    sig_info_changed = QtCore.pyqtSignal(object)
    # One plain sentence when a click or a typed value was not taken over.
    sig_message = QtCore.pyqtSignal(str)
    sig_choose_getters = QtCore.pyqtSignal(object)  # this level

    def __init__(self, individual_level_info=None,setter_equipment_info=None):
        super(IndividualLevel, self).__init__()
        uic.loadUi("core/ui/individual_level.ui", self)
        self.setter_equipment_info = setter_equipment_info
        self.getter_names = frozenset()  # what this level can record now
        self.set_manual_set_channel_menu()
        if hasattr(self, "label_3"):
            self.label_3.hide()
        self.manual_set_channel_layout.insertWidget(0, self.manual_set_menu)
        self.set_setter_equipment_info(self.setter_equipment_info)

        self.record = []
        self._tooltips_before_fixed_lock = {}
        if individual_level_info == None:
            self.set_info(copy.deepcopy(ScanInfo['levels']['level1']))
        else:
            self.set_info(individual_level_info)

        self.master_add_one_pb.clicked.connect(self.when_add_clicked)
        self.master_delete_one_pb.clicked.connect(self.delete_master)
        self.getters_pb.clicked.connect(lambda: self.sig_choose_getters.emit(self))
        self.manual_set_before_add_pb.clicked.connect(self.when_add_manual_set_before_clicked)
        self.manual_set_after_add_pb.clicked.connect(self.when_add_manual_set_after_clicked)
        self.manual_set_before_remove_last_pb.clicked.connect(self.when_remove_last_manual_set_before_clicked)
        self.manual_set_after_remove_last_pb.clicked.connect(self.when_remove_last_manual_set_after_clicked)
        self.manual_set_clear_all_pb.clicked.connect(self.when_clear_all_manual_set_clicked)
        self.settle_time_spinbox.valueChanged.connect(self.when_settle_time_changed)
        self.startWaitTime_spinbox.valueChanged.connect(self.when_start_wait_time_changed)
        self.setting_method_le.textChanged.connect(self.store_setting_method)
        self.enable_setting_method_checkBox.toggled.connect(self.store_setting_method)

    # On a fixed (array axis) level the Getters button stays usable, to
    # remove an array getter.
    _FIXED_LOCKED_WIDGETS = (
        "master_add_one_pb",
        "master_delete_one_pb",
        "setting_method_le",
        "enable_setting_method_checkBox",
        "settle_time_spinbox",
        "startWaitTime_spinbox",
        "manual_set_before_add_pb",
        "manual_set_after_add_pb",
        "manual_set_before_remove_last_pb",
        "manual_set_after_remove_last_pb",
        "manual_set_clear_all_pb",
        "manual_set_value_spinbox",
        "manual_set_menu",
    )

    @property
    def is_fixed(self):
        return is_fixed_level(getattr(self, "individual_level_info", None))

    def apply_fixed_lock(self):
        """Lock everything but getter removal on a fixed array-axis level."""
        fixed = self.is_fixed
        widgets = [getattr(self, name, None) for name in self._FIXED_LOCKED_WIDGETS]
        for i in range(self.verticalLayout.count()):
            item = self.verticalLayout.itemAt(i).widget()
            if isinstance(item, IndividualSetter):
                widgets.append(item)
        for widget in widgets:
            if widget is not None:
                widget.setEnabled(not fixed)
                self._show_fixed_lock_tooltip(widget, fixed)

    def _show_fixed_lock_tooltip(self, widget, fixed):
        """A greyed control says why; its own tooltip returns with the unlock."""
        previous = self._tooltips_before_fixed_lock
        if fixed:
            previous.setdefault(widget, widget.toolTip())
            channel = self.individual_level_info.get(FIXED_AXIS_KEY, {}).get('channel', 'an array getter')
            widget.setToolTip(
                f"Locked: this level is an axis of the array getter {channel}. "
                "To edit it, untick that getter with the Getters button of the first unlocked level."
            )
        elif widget in previous:
            widget.setToolTip(previous.pop(widget))

    def fixed_title(self, level_index):
        marker = self.individual_level_info.get(FIXED_AXIS_KEY, {})
        points = len(self.individual_level_info.get("setters", {}).get("setter0", {}).get("destinations", []))
        return (
            f"level: {level_index} (fixed: {marker.get('name', 'axis')} axis of "
            f"{marker.get('channel', '?')}, {points} points)"
        )

    def set_manual_set_channel_menu(self):
        self.manual_set_menu = NestedMenu()
        self.manual_set_menu.set_choices(self.setter_equipment_info or {})

    def set_info(self, info,):
        if 'settle_time' not in info:
            info['settle_time'] = 0.0
        if 'start_wait_time' not in info:
            info['start_wait_time'] = 0.0
        if 'manual_set_before' not in info:
            info['manual_set_before'] = []
        if 'manual_set_after' not in info:
            info['manual_set_after'] = []
        self.individual_level_info = info
        self.update_ui()

    def set_setter_equipment_info(self, setter_equipment_info):
        self.setter_equipment_info = setter_equipment_info
        self.manual_set_menu.set_choices(self.setter_equipment_info or {})
        if hasattr(self, "individual_level_info"):
            self.update_manual_set_labels()
        
        for i in range(self.verticalLayout.count()):
            item = self.verticalLayout.itemAt(i).widget()
            if type(item) == IndividualSetter:
                item.set_setter_equipment_info(setter_equipment_info)

    def set_getter_names(self, names):
        """The getters this level can record; the Record line marks others."""
        self.getter_names = frozenset(names)
        if hasattr(self, "individual_level_info"):
            self._show_record_label()
    
    def update_ui(self):
        clearLayout(self.verticalLayout)
        for setter in self.individual_level_info['setters']:
            self.add_master(info=self.individual_level_info['setters'][setter])
        self._refresh_record_label()
        # self.individual_level_info['setting_array']=self.get_setting_array(personalized_method=False)

        self.setting_method_le.blockSignals(True)
        self.setting_method_le.setText(self.individual_level_info.get('setting_method', ''))
        self.setting_method_le.blockSignals(False)

        if self.individual_level_info['setting_method'] == '':
            self.enable_setting_method_checkBox.setChecked(False)
        else:
            self.enable_setting_method_checkBox.setChecked(True)

        self.settle_time_spinbox.blockSignals(True)
        self.settle_time_spinbox.setValue(float(self.individual_level_info['settle_time']))
        self.settle_time_spinbox.blockSignals(False)
        self.startWaitTime_spinbox.blockSignals(True)
        self.startWaitTime_spinbox.setValue(float(self.individual_level_info.get('start_wait_time', 0.0)))
        self.startWaitTime_spinbox.blockSignals(False)
        self.update_manual_set_labels()
            
        self.sig_info_changed.emit([self, self.individual_level_info])

    def _refresh_record_label(self):
        getters = [g for g in self.individual_level_info['getters'] if g != 'none']
        if len(getters) == 0:
            self.individual_level_info['getters'] = ['none']
            self.record_label.setText('Record: (none)')
            return
        self.individual_level_info['getters'] = getters
        self._show_record_label()

    def _show_record_label(self):
        """Render the Record line without changing the stored getters."""
        getters = [g for g in self.individual_level_info['getters'] if g != 'none']
        if len(getters) == 0:
            self.record_label.setText('Record: (none)')
            return
        choices = self.getter_names
        self.record_label.setText(
            'Record: ' + ', '.join(mark_unresolved(g, choices) for g in getters)
        )

    def when_add_clicked(self):
        self.add_master()

    def add_master(self, info=None):
        w = IndividualSetter(info,setter_equipment_info=self.setter_equipment_info,order=self.verticalLayout.count()+1)
        self.verticalLayout.addWidget(w)
        w.sig_self_changed.connect(self.setter_changed)
        w.sig_message.connect(self.sig_message)
        self.setter_changed(w)

    def _format_manual_set_list(self, dict_list):
        if not dict_list:
            return "(empty)"
        text_list = []
        choices = self.manual_set_menu.choice_names
        for i, mapping in enumerate(dict_list, start=1):
            for key, value in mapping.items():
                text_list.append(f"{i}. {mark_unresolved(key, choices)}->{value}")
        return " | ".join(text_list)

    def update_manual_set_labels(self):
        self.manual_set_before_label.setText(
            self._format_manual_set_list(self.individual_level_info['manual_set_before'])
        )
        self.manual_set_after_label.setText(
            self._format_manual_set_list(self.individual_level_info['manual_set_after'])
        )

    def _add_manual_set(self, key):
        channel = self.manual_set_menu.name
        if channel in ["", "void", "none"]:
            self.sig_message.emit(
                "Choose a channel for the manual set first, then add it."
            )
            return
        value = float(self.manual_set_value_spinbox.value())
        self.individual_level_info[key].append({channel: value})
        self.update_manual_set_labels()
        self.sig_info_changed.emit([self, self.individual_level_info])

    def when_add_manual_set_before_clicked(self):
        self._add_manual_set('manual_set_before')

    def when_add_manual_set_after_clicked(self):
        self._add_manual_set('manual_set_after')

    def _remove_last_manual_set(self, key):
        if len(self.individual_level_info[key]) == 0:
            place = "before" if key == "manual_set_before" else "after"
            self.sig_message.emit(
                f"The 'manual set {place}' list is already empty; nothing was removed."
            )
            return
        self.individual_level_info[key].pop()
        self.update_manual_set_labels()
        self.sig_info_changed.emit([self, self.individual_level_info])

    def when_remove_last_manual_set_before_clicked(self):
        self._remove_last_manual_set('manual_set_before')

    def when_remove_last_manual_set_after_clicked(self):
        self._remove_last_manual_set('manual_set_after')

    def when_clear_all_manual_set_clicked(self):
        self.individual_level_info['manual_set_before'] = []
        self.individual_level_info['manual_set_after'] = []
        self.update_manual_set_labels()
        self.sig_info_changed.emit([self, self.individual_level_info])

    def setter_changed(self, setter):
        info = setter.info
        for i in range(self.verticalLayout.count()):
            w = self.verticalLayout.itemAt(i).widget()
            if w == setter:
                break
        self.individual_level_info['setters'][f'setter{i}'] = info
        # self.setting_method_changed()

    def get_setting_array(self, personalized_method=False):
        cmd = self.individual_level_info['setting_method']
        destinations = {}
        letters = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M',
                   'N', 'O', 'P', 'Q', 'R', 'S', 'T', 'U', 'V', 'W', 'X', 'Y', 'Z']
        for i, s in enumerate(self.individual_level_info['setters']):
            s = self.individual_level_info['setters'][s]
            if s['explicit']:
                destinations[f'{letters[i]}'] = s['destinations']
            else:
                destinations[f'{letters[i]}'] = s['linear_setting']['destinations']

        return Brakets(cmd, destinations, personalized_input=personalized_method).output

    def store_setting_method(self, *_):
        """Keep the typed setting method in the level info.

        The setting array is only rebuilt by update_setting_array (scan start
        and save).  Without this, a scan copied to another list before that
        (Availables to Queue, Past to Queue) lost the typed method and went
        back to the one it was created or loaded with.
        """
        if self.enable_setting_method_checkBox.isChecked():
            self.individual_level_info['setting_method'] = self.setting_method_le.text()
        else:
            self.individual_level_info['setting_method'] = ''

    def update_setting_array(self):
        if self.enable_setting_method_checkBox.isChecked():
            self.individual_level_info['setting_method'] = self.setting_method_le.text()
            self.individual_level_info['setting_array'] = self.get_setting_array(personalized_method=True)
            # print(self.info['setting_array'])
            self.sig_info_changed.emit([self, self.individual_level_info])
        elif not self.enable_setting_method_checkBox.isChecked():
            self.individual_level_info['setting_method'] = ''
            self.individual_level_info['setting_array'] = self.get_setting_array(personalized_method=False)
            self.sig_info_changed.emit([self, self.individual_level_info])  

    def delete_master(self):
        n = self.verticalLayout.count()
        if n <= 1:
            self.sig_message.emit(
                "A level keeps at least one master. For a level that only "
                "repeats or waits, choose default_count or default_wait as its channel."
            )
            return
        w = self.verticalLayout.itemAt(n-1).widget()
        self.verticalLayout.removeWidget(w)
        w.deleteLater()
        self.individual_level_info['setters'].pop(f'setter{n-1}')
        # self.setting_method_changed()

    def when_settle_time_changed(self, value):
        self.individual_level_info['settle_time'] = float(value)
        self.sig_info_changed.emit([self, self.individual_level_info])

    def when_start_wait_time_changed(self, value):
        self.individual_level_info['start_wait_time'] = float(value)
        self.sig_info_changed.emit([self, self.individual_level_info])


# if __name__ == "__main__":
#     app = QtWidgets.QApplication(sys.argv)
#     window = IndividualLevel()
#     info = copy.deepcopy(ScanInfo['levels']['level0'])
#     window.set_info(info)
#     window.show()
#     app.exec()


class AllLevelSetting(QtWidgets.QWidget):
    sig_info_changed = QtCore.pyqtSignal(object)
    # {old level index: new level index or None} after fixed levels were
    # added or removed; emitted before sig_info_changed.
    sig_levels_renumbered = QtCore.pyqtSignal(object)
    sig_warning = QtCore.pyqtSignal(str)

    def __init__(
        self,
        all_level_info=None,
        setter_equipment_info=None,
        getter_equipment_info=None,
        array_catalog=None,
    ):
        super(AllLevelSetting, self).__init__()
        uic.loadUi("core/ui/scan_setting.ui", self)
        self.add_pb.clicked.connect(self.add_level)
        self.getter_equipment_info = getter_equipment_info or {}
        self.delete_pb.clicked.connect(self.delete_level)
        self.setter_equipment_info = setter_equipment_info or {}
        self.array_catalog = array_catalog or EMPTY_CATALOG
        self.last_sync_mapping = {}
        self.getter_popup = GetterPopup(self)
        self.getter_popup.sig_ticked.connect(self._on_getter_ticked)
        self.getter_popup.sig_clear_all.connect(self._on_clear_getters)
        self._popup_level = None  # the level the popup is open for
        self.all_level_info = {}
        if all_level_info:
            self.set_info(all_level_info)

    def set_array_catalog(self, array_catalog):
        """Use ``array_catalog`` from now on; the levels are not touched here."""
        self.array_catalog = array_catalog or EMPTY_CATALOG
        self._refresh_getter_choices()

    def _apply_fixed_level_sync(self, refresh=False):
        """Run the fixed-level sync on the model; widgets are not rebuilt."""
        result = sync_fixed_levels(self.all_level_info, self.array_catalog, refresh=refresh)
        for message in result.warnings:
            self.sig_warning.emit(message)
        if result.changed:
            self.all_level_info = result.levels
            if result.renumbered:
                self.last_sync_mapping = dict(result.mapping)
                self._popup_level = result.mapping.get(self._popup_level)
                self.sig_levels_renumbered.emit(dict(result.mapping))
        return result

    def sync_fixed_levels(self, refresh=False):
        """Sync fixed levels and rebuild the editor when anything changed."""
        result = self._apply_fixed_level_sync(refresh=refresh)
        if result.changed:
            self._rebuild_widgets()
        return result

    def fixed_level_count(self):
        return fixed_level_count(self.all_level_info)

    def set_info(self, info):
        self.all_level_info = info
        self.update_ui()
    
    def set_setter_equipment_info(self,setter_equipment_info):
        self.setter_equipment_info = setter_equipment_info or {}
        # print(self.equipment_info)
        for i in range(self.verticalLayout.count()):
            item = self.verticalLayout.itemAt(i).widget()
            if type(item) == IndividualLevel:
                item.set_setter_equipment_info(self.setter_equipment_info)

    def set_getter_equipment_info(self, getter_equipment_info):
        self.getter_equipment_info = getter_equipment_info or {}
        self._refresh_getter_choices()
        self._cleanup_stale_average_getters()
        self._refresh_record_labels()
        self.sig_info_changed.emit(self.all_level_info)

    def refresh_catalog_choices(
        self,
        setter_equipment_info,
        getter_equipment_info,
    ):
        """Refresh menus only; never reconcile or emit scan definitions.

        Catalog publication is not an operator edit.  In particular, it must
        not remove an unresolved averaged getter or cause plot combo boxes to
        select a fallback before the owning window's reference preflight.
        """
        self.setter_equipment_info = setter_equipment_info or {}
        self.getter_equipment_info = getter_equipment_info or {}
        for _level_index, level_widget in self._iter_level_widgets():
            level_widget.set_setter_equipment_info(self.setter_equipment_info)
        self._refresh_getter_choices()
        
    def _iter_level_widgets(self):
        for i in range(self.verticalLayout.count()):
            item = self.verticalLayout.itemAt(i).widget()
            if isinstance(item, IndividualLevel):
                yield i, item

    def _get_direct_getters_for_level(self, level_index):
        level_info = self.all_level_info.get(f"level{level_index}", {})
        getters = level_info.get("getters", [])
        output = []
        for getter in getters:
            if getter == "none":
                continue
            if is_average_getter_token(getter):
                continue
            if getter not in output:
                output.append(getter)
        return output

    # --- getters: the popup and what each level can record ---------------

    def open_getter_popup(self, level_widget):
        self._popup_level = next(
            index for index, widget in self._iter_level_widgets() if widget is level_widget
        )
        self._show_getter_popup()
        self.getter_popup.open_below(level_widget.getters_pb)

    def _show_getter_popup(self):
        level = self._popup_level
        if level is None:  # its fixed level is gone
            self.getter_popup.close()
            return
        self.getter_popup.show_groups(f"Getters of level {level}", self.getter_groups(level))

    def _on_getter_ticked(self, token, on):
        self.set_getter(self._popup_level, token, on)

    def _on_clear_getters(self):
        self.clear_getters(self._popup_level)

    def _level_getters(self, level_index):
        getters = self.all_level_info.get(f"level{level_index}", {}).get("getters", [])
        return [getter for getter in getters if getter != "none"]

    def _getter_levels(self, level_index):
        """The levels whose getters the popup of ``level_index`` shows. Array
        getters ticked on the innermost user level are recorded on the fixed
        level below it."""
        fixed = self.fixed_level_count()
        return (level_index, 0) if fixed and level_index == fixed else (level_index,)

    def set_getter(self, level_index, token, on):
        """Record ``token`` on a level after its other getters, or stop
        recording it."""
        for index in self._getter_levels(level_index):
            if token in self._level_getters(index):
                if on:
                    return
                left = [getter for getter in self._level_getters(index) if getter != token]
                self.all_level_info[f"level{index}"]["getters"] = left or ["none"]
        if on:
            level_info = self.all_level_info[f"level{level_index}"]
            level_info["getters"] = [*self._level_getters(level_index), token]
        self._levels_edited()

    def clear_getters(self, level_index):
        for index in self._getter_levels(level_index):
            self.all_level_info[f"level{index}"]["getters"] = ["none"]
        self._levels_edited()

    def _why_no_array(self, level_index, channel, shown):
        """Why the level cannot record the array getter ``channel``, or ""."""
        if level_index != self.fixed_level_count():
            return "an array getter needs the innermost level"
        reference = next((info for info in map(self.array_catalog.info, shown) if info is not None), None)
        info = self.array_catalog.info(channel)
        if reference is None or info is None:
            return ""
        if (info.axes, info.shape) == (reference.axes, reference.shape):
            return ""
        return f"its size differs from {reference.label()}, and all array getters need the same"

    def getter_groups(self, level_index):
        """What the popup of a level shows: the devices, the averages of the
        lower levels, and recorded channels that no longer exist."""
        recorded = [g for index in self._getter_levels(level_index) for g in self._level_getters(index)]
        fixed_level = level_index < self.fixed_level_count()
        arrays = self._level_getters(0) if self.fixed_level_count() else []
        entries = {}  # group name -> choices
        known = set()
        for device, channels in self.getter_equipment_info.items():
            for channel in channels:
                token = f"{device}_{channel}"
                known.add(token)
                on = token in recorded
                if fixed_level and not on:
                    continue
                blocked = ""
                if not on and self.array_catalog.is_array(token):
                    blocked = self._why_no_array(level_index, token, arrays)
                entries.setdefault(device, []).append(GetterChoice(token, channel, on, blocked=blocked))
        for source in () if fixed_level else range(level_index):
            for getter in self._get_direct_getters_for_level(source):
                token = f"level{source}_average_{getter}"
                known.add(token)
                entries.setdefault(f"Average of level {source}", []).append(
                    GetterChoice(token, getter, token in recorded)
                )
        for token in recorded:
            if token in known:
                continue
            devices = [name for name in self.getter_equipment_info if token.startswith(f"{name}_")]
            device = max(devices, key=len, default="Not available")
            text = token.removeprefix(f"{device}_")
            entries.setdefault(device, []).append(GetterChoice(token, text, True, missing=True))
        return [GetterGroup(name, tuple(choices)) for name, choices in entries.items()]

    def _refresh_getter_choices(self):
        """The channels, or the getters of a level, changed."""
        channels = {f"{device}_{name}" for device, names in self.getter_equipment_info.items() for name in names}
        averages = set()
        for level_index, level_widget in self._iter_level_widgets():
            level_widget.set_getter_names(channels | averages)
            averages |= {
                f"level{level_index}_average_{getter}"
                for getter in self._get_direct_getters_for_level(level_index)
            }
        if self.getter_popup.isVisible():
            self._show_getter_popup()

    def _refresh_record_labels(self):
        for level_index, level_widget in self._iter_level_widgets():
            level_key = f"level{level_index}"
            if level_key not in self.all_level_info:
                continue
            level_widget.individual_level_info = self.all_level_info[level_key]
            level_widget._refresh_record_label()

    def _cleanup_stale_average_getters(self):
        direct_getter_map = {}
        level_count = len(self.all_level_info)
        for level_index in range(level_count):
            direct_getter_map[level_index] = set(
                self._get_direct_getters_for_level(level_index)
            )

        changed = False
        for level_index in range(level_count):
            level_key = f"level{level_index}"
            level_info = self.all_level_info.get(level_key, {})
            getters = list(level_info.get("getters", []))

            filtered_getters = []
            for getter in getters:
                if getter == "none":
                    continue

                parsed_average = parse_average_getter_token(getter)
                if parsed_average is None:
                    filtered_getters.append(getter)
                    continue

                source_level, source_channel = parsed_average
                if source_level >= level_index:
                    changed = True
                    continue
                if source_channel not in direct_getter_map.get(source_level, set()):
                    changed = True
                    continue

                filtered_getters.append(getter)

            if len(filtered_getters) == 0:
                filtered_getters = ["none"]

            if filtered_getters != getters:
                level_info["getters"] = filtered_getters
                self.all_level_info[level_key] = level_info
                changed = True

        return changed
        

    def update_ui(self):
        ordered_levels = []
        for level_key, level_info in self.all_level_info.items():
            try:
                level_index = int(str(level_key).replace("level", ""))
            except ValueError:
                level_index = len(ordered_levels)
            ordered_levels.append((level_index, level_info))
        ordered_levels.sort(key=lambda item: item[0])

        rebuilt_level_info = {}
        for i, (_, level_info) in enumerate(ordered_levels):
            rebuilt_level_info[f"level{i}"] = level_info
        self.all_level_info = rebuilt_level_info
        self._apply_fixed_level_sync()
        self._rebuild_widgets()

    def _rebuild_widgets(self):
        clearLayout(self.verticalLayout)
        for i in range(len(self.all_level_info)):
            level_key = f"level{i}"
            w = IndividualLevel(
                individual_level_info=self.all_level_info[level_key],
                setter_equipment_info=self.setter_equipment_info,
            )
            self.verticalLayout.addWidget(w)
            if w.is_fixed:
                w.groupBox.setTitle(w.fixed_title(i))
            else:
                w.groupBox.setTitle(f"level: {i}")
            w.apply_fixed_lock()
            w.sig_info_changed.connect(self.update_info)
            w.sig_message.connect(self.sig_warning)
            w.sig_choose_getters.connect(self.open_getter_popup)

        self._cleanup_stale_average_getters()
        self._refresh_getter_choices()
        self._refresh_record_labels()
        self.sig_info_changed.emit(self.all_level_info)

    def add_level(self):
        w = IndividualLevel(
            setter_equipment_info=self.setter_equipment_info,
        )
        # w.set_setter_equipment_info(self.equipment_info)
        self.verticalLayout.addWidget(w)
        w.groupBox.setTitle(f"level: {self.verticalLayout.count()-1}")
        w.sig_info_changed.connect(self.update_info)
        w.sig_message.connect(self.sig_warning)
        w.sig_choose_getters.connect(self.open_getter_popup)
        self.all_level_info[f"level{self.verticalLayout.count()-1}"] = w.individual_level_info
        self._cleanup_stale_average_getters()
        self._refresh_getter_choices()
        self._refresh_record_labels()
        self.sig_info_changed.emit(self.all_level_info)


    def delete_level(self):
        n = self.verticalLayout.count()
        if n == 0:
            self.sig_warning.emit("There is no level to delete.")
            return
        if self.fixed_level_count() > 0 and n - self.fixed_level_count() <= 1:
            # The fixed levels hang below the innermost user level; remove
            # the array getter first to delete the last user level.
            self.sig_warning.emit(
                "Remove the array getter first: the last user level holds the fixed array levels."
            )
            return
        w = self.verticalLayout.itemAt(n-1).widget()
        self.verticalLayout.removeWidget(w)
        w.deleteLater()
        self.all_level_info.pop(f'level{n-1}')
        if self._popup_level == n - 1:
            self._popup_level = None
        self._cleanup_stale_average_getters()
        self._refresh_getter_choices()
        self._refresh_record_labels()
        self.sig_info_changed.emit(self.all_level_info)

    def update_info(self, level_and_info):
    
        level = level_and_info[0]
        info = level_and_info[1]
        for i in range(self.verticalLayout.count()):
            if level == self.verticalLayout.itemAt(i).widget():
                n = i
                break
        self.all_level_info[f'level{n}'] = info
        self._levels_edited()

    def _levels_edited(self):
        """Bring the editor in step after the levels changed."""
        if self._apply_fixed_level_sync().changed:
            self._rebuild_widgets()
            return
        self._cleanup_stale_average_getters()
        self._refresh_getter_choices()
        self._refresh_record_labels()
        self.sig_info_changed.emit(self.all_level_info)
        # print("all level info emitted")
        # print(info)

    def update_all_setting_array(self):
        for i in range(self.verticalLayout.count()):
            self.verticalLayout.itemAt(i).widget().update_setting_array()

    def settings(self):
        pass
        # print(self.all_level_info)


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    window = AllLevelSetting()
    # info = copy.deepcopy(ScanInfo['levels'])
    # window.set_info(info)
    window.show()
    app.exec()
