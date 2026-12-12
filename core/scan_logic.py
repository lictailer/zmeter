"""
Multi-Level Scanning Logic Module

This module implements a hierarchical scanning system that can execute multi-level parameter sweeps
with real-time data acquisition and progress tracking. The system supports nested scanning loops
where higher levels change slower than lower levels, enabling complex measurement sequences.

Key Features:
- Recursive multi-level scanning with configurable setters and getters
- Real-time progress tracking with time estimates
- PyQt6 signal-based communication with GUI
- Support for both linear and explicit parameter settings
- Artificial channel support for calculated parameters
- Manual pre/post level settings
"""

import numpy as np
from PyQt6 import QtCore, QtWidgets, uic
import datetime
import time
import random
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import re

from .shift_compensation.logic import SOURCE_GROUP, TARGET_GROUP
from .array_getters import validate_array
from .array_levels import FIXED_AXIS_KEY
from zcore import watchdog

# Write phases after the plain writes of one scan point (see multi_thread_write).
COMPENSATED_WRITE_ORDER = (SOURCE_GROUP, TARGET_GROUP)

# Example scan configuration structure showing the expected data format
ScanInfo = {
    "levels": {
        # Level 0: Innermost scanning level (changes fastest)
        "level0": {
            "setters": {
                # Each setter defines a parameter to be swept
                "setter0": {
                    "channel": "lockin_0_f",  # Hardware channel identifier
                    "explicit": False,         # Use linear vs explicit values
                    "linear_setting": {        # Linear sweep parameters
                        "start": 0,
                        "end": 10,
                        "step": 1,
                        "mid": 5,
                        "span": 10,
                        "points": 11,
                        "destinations": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
                    },
                    "explicit_setting": [-1, 1, 0],  # Manual value list
                    "destinations": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]  # Final values to use
                },
                "setter1": {
                    "channel": "lockin_0_A",
                    "explicit": True,  # This setter uses explicit values
                    "linear_setting": {
                        "start": 0,
                        "end": 100,
                        "step": 1,
                        "mid": 50,
                        "span": 100,
                        "points": 101,
                        "destinations": np.linspace(0, 100, 101)
                    },
                    "explicit_setting": [-1, 1, 0],
                    "destinations": [-1, 1, 0]  # Only these 3 values will be used
                }
            },
            "setting_method": "[AB]",  # Method identifier for how to apply settings
            "getters": ['lockin_0_X'],  # Channels to read measurements from
            "settle_time": 0.0,  # Delay after write and before read at this level (seconds)
            "start_wait_time": 0.0,  # One-time extra wait after first successful set in this level loop
            # 2D array: [setter_values][point_index] - NaN values skip that setter
            "setting_array": [[0,1,2,3,4,5,6,7,8,9,10],
                              [-1,1,0,np.nan,np.nan,np.nan,np.nan,np.nan,np.nan,np.nan,np.nan]]
        },
        # Level 1: Outer scanning level (changes slower)
        "level1": {
            "setters": {
                "setter0": {
                    "channel": "lockin_1_p",
                    "explicit": False,
                    "linear_setting": {
                        "start": 0,
                        "end": 2,
                        "step": 1,
                        "mid": 1,
                        "span": 2,
                        "points": 3,
                        "destinations": [0, 1, 2]
                    },
                    "explicit_setting": [-2, 2, 0],
                    "destinations": [0, 1, 2]
                }
            },
            "setting_method": "A+B,CL",
            "getters": ['lockin_0_Y'],
            "settle_time": 0.0,
            "start_wait_time": 0.0,
            "setting_array": [[0,1,2]]
        }
    },
    'data': {
        # This section will be populated with measurement results during scanning
    },
    "plots": {
        "line_plots": {
            # Plot configuration for real-time data visualization
        },
        "image_plots": {
            # 2D plot configuration for multi-dimensional data
        }
    },
}

AVERAGE_GETTER_REGEX = re.compile(r"^level(\d+)_average_(.+)$")


class ScanLogic(QtCore.QThread):
    """
    Multi-level scanning logic thread that executes hierarchical parameter sweeps.
    
    This class implements a recursive scanning algorithm where multiple levels of parameters
    can be swept simultaneously. Higher-numbered levels change slower than lower-numbered
    levels, creating nested scanning loops. The thread communicates with the main GUI
    through Qt signals for real-time updates.
    
    Signals:
        sig_new_data: Emitted when new measurement data is acquired
        sig_new_pos: Emitted when scan position changes
        sig_set_image_source: Emitted to update image plot data source
        sig_scan_finished: Emitted when entire scan sequence completes
        sig_update_remaining_time: Emitted with time estimate string
        sig_update_remaining_points: Emitted with progress information
    """
    
    # Qt signals for communication with GUI
    sig_new_data = QtCore.pyqtSignal(object)                # New measurement data available
    sig_new_pos = QtCore.pyqtSignal(object)                 # Position update for tracking
    sig_set_image_source = QtCore.pyqtSignal(object)        # Set data source for image plots
    sig_scan_finished = QtCore.pyqtSignal()                 # Scan completion notification
    sig_scan_error = QtCore.pyqtSignal(str)                 # Scan runtime error summary
    sig_scan_terminal = QtCore.pyqtSignal(object)           # Immutable terminal result
    sig_update_remaining_time = QtCore.pyqtSignal(str)      # Time estimate updates
    sig_update_remaining_points = QtCore.pyqtSignal(str)    # Progress tracking updates
    sig_auto_backup = QtCore.pyqtSignal(bool)                   # Auto-backup trigger every hour
    sig_setup_snapshot = QtCore.pyqtSignal(str, object)     # Setup-capture snapshot ("start"/"end", dict)

    # Hardware channel definitions for NI-DAQ analog I/O
    AI = ['AI0', 'AI1', 'AI2', 'AI3', 'AI4', 'AI5', 'AI6', 'AI7']  # Analog input channels
    AO = ['AO0', 'AO1', 'AO2', 'AO3']                              # Analog output channels

    def __init__(self, main_window=None):
        QtCore.QThread.__init__(self)
        self.main_window = main_window
        self.participating_device_ids = ()
        self.setup_capture = None  # optional setup_capture.runtime.SnapshotRun

        # --- NEW: pause primitives ---
        self._pause_mutex = QtCore.QMutex()
        self._pause_cond = QtCore.QWaitCondition()
        self.received_pause = False  # NEW

        self.reset_flags()

        # Progress tracking variables
        self.scan_start_time = None
        self.elapsed_time = None
        self.total_points = 0
        self.completed_points = 0
        self.last_auto_hour_triggered = 0
        self.fixed_level_count = 0
        self.array_block_shape = ()

    @staticmethod
    def count_fixed_levels(scan_config):
        """Number of fixed array-axis levels; they must be level0..levelF-1."""
        levels = scan_config['levels']
        flags = [
            isinstance(levels[f'level{i}'].get(FIXED_AXIS_KEY), dict)
            for i in range(len(levels))
        ]
        count = 0
        while count < len(flags) and flags[count]:
            count += 1
        if any(flags[count:]):
            raise ValueError(
                "Fixed array levels must be the lowest levels (level0, level1, ...)."
            )
        if count and count == len(flags):
            raise ValueError("A scan with an array getter needs at least one user level.")
        return count

    def initialize_scan_data(self, scan_config):
        """
        Initialize all data structures and parameters for a new scan.
        
        This method prepares the scanning system by:
        1. Calculating total scan points for progress tracking
        2. Extracting setter/getter configurations for each level
        3. Initializing data arrays with appropriate dimensions
        4. Setting up position tracking arrays
        
        Args:
            scan_config: Dictionary containing complete scan configuration
        """
        # Initialize timing variables for progress tracking
        self.scan_start_time = None
        self.elapsed_time = None
        self.completed_points = 0
        self.last_auto_hour_triggered = 0
        
        # Fixed array-axis levels (level0..levelF-1) are filled by one array
        # read per outer point, so they are not loops and not progress steps.
        self.fixed_level_count = self.count_fixed_levels(scan_config)

        # Total progress steps: completed_points counts every point of every
        # user level, so level k adds the product of the point counts of
        # levels >= k (an 11 x 11 scan has 11*11 + 11 = 11*12 steps).
        self.total_points = 0
        level_runs = 1
        for level_index in reversed(range(self.fixed_level_count, len(scan_config['levels']))):
            level_runs *= scan_config['levels'][f'level{level_index}']['setting_array'].shape[1]
            self.total_points += level_runs
        
        # Initialize data structure arrays for each scanning level
        self.level_target_arrays = []      # Parameter values to set at each level
        self.level_setters = []            # Hardware channels to write to
        self.level_getters = []            # Hardware channels to read from
        self.level_getter_specs = []       # Parsed getter metadata for each level
        self.level_data_arrays = []        # Storage for measurement results
        self.level_target_counts = []      # Number of points per level (including NaN)
        self.level_getter_counts = []      # Number of measurement channels per level
        self.level_manual_settings = []    # Manual settings before/after each level
        self.level_settle_times = []       # Delay between write and read for each level
        self.level_start_wait_times = []   # One-time extra wait on first successful set per level loop
        self.stop_scan = False             # Flag for graceful scan termination
        
        # Extract configuration data for each scanning level
        level_number = len(scan_config['levels'])
        self.max_level = level_number - 1  # Highest level index (outermost loop)

        for level_index in range(level_number):
            # Extract setter parameter arrays (what values to set)
            self.level_target_arrays.append(scan_config['levels'][f'level{level_index}']['setting_array'])

            # Extract setter channel names (where to set values)
            setters = []
            for setter in scan_config['levels'][f'level{level_index}']['setters'].values():
                setters.append(setter['channel'])
            self.level_setters.append(setters)
            
            # Extract getter channel names (where to read measurements)
            if len(scan_config['levels'][f'level{level_index}']['getters']) == 0:
                scan_config['levels'][f'level{level_index}']['getters'].append('none')
            level_getters = scan_config['levels'][f'level{level_index}']['getters']
            self.level_getters.append(level_getters)
            self.level_getter_specs.append(
                [
                    self.build_getter_spec(level_index, getter_name)
                    for getter_name in level_getters
                ]
            )

            # Store the number of measurement points for this level
            self.level_target_counts.append(self.level_target_arrays[level_index].shape[1])

            # Extract manual settings that run before/after this level
            temp_manual_set = [scan_config['levels'][f'level{level_index}']['manual_set_before'], 
                              scan_config['levels'][f'level{level_index}']['manual_set_after']]
            self.level_manual_settings.append(temp_manual_set)
            self.level_settle_times.append(float(scan_config['levels'][f'level{level_index}'].get('settle_time', 0.0)))
            self.level_start_wait_times.append(float(scan_config['levels'][f'level{level_index}'].get('start_wait_time', 0.0)))

        # Count getter channels for each level
        for getters in self.level_getters:
            self.level_getter_counts.append(len(getters))
        
        # Initialize multi-dimensional data arrays for storing measurement results
        # Array dimensions: [getter_channels, level_N_points, level_N-1_points, ..., current_level_points]
        for level_index in range(level_number):
            data_shape = []
            data_shape.append(self.level_getter_counts[level_index])  # Number of measurement channels
            
            # Add dimensions for all levels from outermost to current level
            for i in range(level_number - 1, level_index - 1, -1):
                data_shape.append(self.level_target_counts[i])
            
            # Initialize with NaN values (indicates no measurement taken yet)
            self.level_data_arrays.append(np.full(shape=data_shape, fill_value=np.nan))
        
        # Initialize position tracking arrays for each level
        self.current_target_indices = []
        for level_index in range(self.max_level + 1):
            self.current_target_indices.append(0)

        # Shape every array getter must return, in array axis order: fixed
        # level F-1 is the first array axis, fixed level0 the last.
        self.array_block_shape = tuple(
            self.level_target_counts[k]
            for k in range(self.fixed_level_count - 1, -1, -1)
        )
        if self.fixed_level_count:
            array_specs = [
                spec for spec in self.level_getter_specs[0] if spec["kind"] != "none"
            ]
            if not array_specs or any(spec["kind"] != "direct" for spec in array_specs):
                raise ValueError(
                    "Fixed level0 must hold the array getters and nothing else."
                )
            for level_index in range(1, self.fixed_level_count):
                if any(spec["kind"] != "none" for spec in self.level_getter_specs[level_index]):
                    raise ValueError(
                        f"Fixed level{level_index} cannot record getters."
                    )

    def _find_direct_getter_index(self, level_index, getter_channel):
        if level_index >= len(self.level_getter_specs):
            return None
        for getter_index, getter_spec in enumerate(self.level_getter_specs[level_index]):
            if getter_spec["kind"] != "direct":
                continue
            if getter_spec["channel"] == getter_channel:
                return getter_index
        return None

    def build_getter_spec(self, current_level, getter_name):
        if getter_name == "none":
            return {"kind": "none", "name": getter_name}

        if not isinstance(getter_name, str):
            return {"kind": "direct", "name": getter_name, "channel": getter_name}

        match = AVERAGE_GETTER_REGEX.match(getter_name)
        if match is None:
            return {"kind": "direct", "name": getter_name, "channel": getter_name}

        source_level = int(match.group(1))
        source_channel = match.group(2)
        source_getter_index = None

        if source_level < current_level and source_level >= 0:
            source_getter_index = self._find_direct_getter_index(source_level, source_channel)

        resolved = source_getter_index is not None
        return {
            "kind": "average",
            "name": getter_name,
            "source_level": source_level,
            "source_channel": source_channel,
            "source_getter_index": source_getter_index,
            "resolved": resolved,
        }

    def reset_flags(self):
        """Reset all control flags to their default states."""
        self.go_scan = False
        self.go_save = False
        self.received_stop = False

        self.received_pause = False
        self._pause_cond.wakeAll()

    @QtCore.pyqtSlot()
    def request_pause(self):
        """Pause the scan (thread will block at safe points)."""
        with QtCore.QMutexLocker(self._pause_mutex):
            self.received_pause = True

    @QtCore.pyqtSlot()
    def request_resume(self):
        """Resume the scan if paused."""
        with QtCore.QMutexLocker(self._pause_mutex):
            self.received_pause = False
            self._pause_cond.wakeAll()

    @QtCore.pyqtSlot()
    def request_stop(self):
        """Stop the scan; also releases any pause wait."""
        with QtCore.QMutexLocker(self._pause_mutex):
            self.received_stop = True
            self.received_pause = False
            self._pause_cond.wakeAll()

    def _pause_gate(self) -> bool:
        """
        Block here while paused.
        Returns True if a stop was requested (caller should exit).
        """
        self._pause_mutex.lock()
        try:
            while self.received_pause and not self.received_stop:
                # A paused scan is waiting on purpose, not stalled.
                watchdog.scan_progress(id(self))
                # Wait with a timeout so the thread can still react quickly
                # even if a wake is missed (rare but safe).
                self._pause_cond.wait(self._pause_mutex, 200)  # ms
            return self.received_stop
        finally:
            self._pause_mutex.unlock()

    def _current_index_snapshot(self):
        if not hasattr(self, "current_target_indices"):
            return []
        return list(self.current_target_indices)

    def _raise_scan_io_error(
        self,
        *,
        operation,
        channel,
        value=None,
        level_index=None,
        target_index=None,
        exc,
    ):
        detail_parts = [f"operation={operation}"]
        if level_index is not None:
            detail_parts.append(f"level={level_index}")
        if target_index is not None:
            detail_parts.append(f"target_index={target_index}")
        detail_parts.append(f"indices={self._current_index_snapshot()}")
        if channel is not None:
            detail_parts.append(f"channel={channel}")
        if value is not None:
            detail_parts.append(f"value={value!r}")
        detail_parts.append(f"cause={type(exc).__name__}: {exc}")
        raise RuntimeError("; ".join(detail_parts)) from exc

    def read_array_block(self):
        """Fill the fixed levels with one read of every array getter.

        Runs in place of looping over the fixed levels: the arrays are read
        once for the current outer (user-level) point, checked against the
        fixed-level shape and stored as one slice of level 0's data.
        """
        fixed = self.fixed_level_count
        reading_device_channels = self.group_reading_device_channels(0)
        if len(reading_device_channels) == 0:
            return
        if self._pause_gate() or self.received_stop:
            return
        measurements = self.multi_thread_read(reading_device_channels, 0, 0)
        if self._pause_gate() or self.received_stop:
            return

        outer_indices = tuple(
            self.current_target_indices[level_index]
            for level_index in range(self.max_level, fixed - 1, -1)
        )
        changed_getter_indices = []
        for getter_index, getter_spec in enumerate(self.level_getter_specs[0]):
            if getter_spec["kind"] != "direct":
                continue
            channel = getter_spec["channel"]
            try:
                array = validate_array(
                    measurements.get(channel), self.array_block_shape, channel
                )
            except Exception as exc:
                self._raise_scan_io_error(
                    operation="array_read",
                    channel=channel,
                    level_index=0,
                    exc=exc,
                )
            self.level_data_arrays[0][(getter_index, *outer_indices)] = array
            changed_getter_indices.append(getter_index)

        self.sig_new_data.emit(
            [
                self.level_data_arrays,
                deepcopy(self.current_target_indices),
                {
                    "source_level": 0,
                    "changed_getter_indices": changed_getter_indices,
                    "phase": "block",
                    "fixed_levels": fixed,
                },
            ]
        )

    def looping(self, current_level):
        # Base case
        if current_level == -1:
            return

        if self._pause_gate() or self.received_stop:
            return

        if self.fixed_level_count and current_level == self.fixed_level_count - 1:
            self.read_array_block()
            return

        if current_level == self.max_level and self.scan_start_time is None:
            self.scan_start_time = time.time()

        # Manual set BEFORE
        for setting_dict in self.level_manual_settings[current_level][0]:
            for key, value in setting_dict.items():
                if self._pause_gate() or self.received_stop:
                    return
                try:
                    self.main_window.write_info(value, key)
                except Exception as exc:
                    self._raise_scan_io_error(
                        operation="manual_before",
                        channel=key,
                        value=value,
                        level_index=current_level,
                        exc=exc,
                    )

        reading_device_channels = self.group_reading_device_channels(current_level)
        first_success_wait_done = False
        start_wait_time = self.level_start_wait_times[current_level]

        for target_index in range(self.level_target_counts[current_level]):
            if self._pause_gate() or self.received_stop:
                return

            # write
            self.multi_thread_write(current_level, target_index)

            if self._pause_gate() or self.received_stop:
                return

            skip_by_artificial = self.main_window.artificial_channel_logic.consume_skip_read_for_scan()
            skip_by_global_limit = False
            if hasattr(self.main_window, "consume_skip_read_for_scan_from_global_limit"):
                skip_by_global_limit = (
                    self.main_window.consume_skip_read_for_scan_from_global_limit()
                )
            skip_current_point = bool(skip_by_artificial or skip_by_global_limit)

            if (not skip_current_point) and (not first_success_wait_done) and start_wait_time > 0:
                time.sleep(start_wait_time)
                first_success_wait_done = True
            elif not skip_current_point:
                first_success_wait_done = True

            if self._pause_gate() or self.received_stop:
                return

            settle_time = self.level_settle_times[current_level]
            if settle_time > 0 and len(reading_device_channels) > 0:
                time.sleep(settle_time)

            if self._pause_gate() or self.received_stop:
                return

            # read
            if skip_current_point:
                measurements = self.build_nan_measurements(reading_device_channels)
            else:
                measurements = self.multi_thread_read(
                    reading_device_channels,
                    current_level,
                    target_index,
                )

            if self._pause_gate() or self.received_stop:
                return

            # store direct getter measurements first (pre-recursion behavior preserved)
            direct_changed_getter_indices = []
            for getter_index, getter_spec in enumerate(self.level_getter_specs[current_level]):
                if getter_spec["kind"] != "direct":
                    continue
                getter_channel = getter_spec["channel"]
                self.store_getter_value(
                    current_level,
                    getter_index,
                    measurements.get(getter_channel, np.nan),
                )
                direct_changed_getter_indices.append(getter_index)

            current_target_indices_copy = deepcopy(self.current_target_indices)
            self.sig_new_data.emit(
                [
                    self.level_data_arrays,
                    current_target_indices_copy,
                    {
                        "source_level": current_level,
                        "changed_getter_indices": direct_changed_getter_indices,
                        "phase": "direct",
                    },
                ]
            )

            continue_lower_scan = (
                not skip_by_artificial
                or self._lower_level_completes_artificial_pair(current_level)
            )
            if continue_lower_scan:
                self.looping(current_level - 1)

            average_changed_getter_indices = []
            for getter_index, getter_spec in enumerate(self.level_getter_specs[current_level]):
                if getter_spec["kind"] != "average":
                    continue
                average_value = self.compute_average_getter_value(current_level, getter_spec)
                self.store_getter_value(current_level, getter_index, average_value)
                average_changed_getter_indices.append(getter_index)

            if len(average_changed_getter_indices) > 0:
                current_target_indices_copy = deepcopy(self.current_target_indices)
                self.sig_new_data.emit(
                    [
                        self.level_data_arrays,
                        current_target_indices_copy,
                        {
                            "source_level": current_level,
                            "changed_getter_indices": average_changed_getter_indices,
                            "phase": "average",
                        },
                    ]
                )

            # progress updates
            self.current_target_indices[current_level] += 1
            point_end_time = time.time()
            self.elapsed_time = point_end_time - self.scan_start_time
            self.completed_points += 1
            # One finished point: the watchdog logs a scan that reports none
            # for 30 minutes (zcore/watchdog.py). It only writes its log.
            watchdog.scan_progress(id(self))
            self.update_remaining_time_estimate()
            self.check_auto_backup_trigger()

        # Manual set AFTER
        for setting_dict in self.level_manual_settings[current_level][1]:
            for key, value in setting_dict.items():
                if self._pause_gate() or self.received_stop:
                    return
                try:
                    self.main_window.write_info(value, key)
                except Exception as exc:
                    self._raise_scan_io_error(
                        operation="manual_after",
                        channel=key,
                        value=value,
                        level_index=current_level,
                        exc=exc,
                    )

        self.current_target_indices[current_level] = 0

    def _lower_level_completes_artificial_pair(self, current_level):
        if current_level <= 0:
            return False

        artificial_channels = tuple(
            self.main_window.artificial_channel_logic.artificial_channels
        )
        if len(artificial_channels) != 2:
            return False

        first_channel = f"artificial_channel_{artificial_channels[0]}"
        second_channel = f"artificial_channel_{artificial_channels[1]}"
        current_setters = set(self.level_setters[current_level])
        lower_setters = set(self.level_setters[current_level - 1])

        return (
            first_channel in current_setters and second_channel in lower_setters
        ) or (
            second_channel in current_setters and first_channel in lower_setters
        )

    def store_getter_value(self, level_index, getter_index, value):
        indices_slice = slice(self.max_level, level_index, -1)
        indices = self.current_target_indices[indices_slice]
        full_index_tuple = (getter_index, *indices, self.current_target_indices[level_index])
        self.level_data_arrays[level_index][full_index_tuple] = value

    def compute_average_getter_value(self, current_level, getter_spec):
        if getter_spec.get("resolved", False) is False:
            return np.nan

        source_level = getter_spec["source_level"]
        source_getter_index = getter_spec["source_getter_index"]
        if source_level is None or source_getter_index is None:
            return np.nan

        source_data = self.level_data_arrays[source_level][source_getter_index]

        outer_indices = []
        for level_index in range(self.max_level, current_level - 1, -1):
            outer_indices.append(self.current_target_indices[level_index])

        if len(outer_indices) > 0:
            source_slice = source_data[tuple(outer_indices)]
        else:
            source_slice = source_data

        source_slice = np.asarray(source_slice)
        if source_slice.size == 0:
            return np.nan
        if np.isnan(source_slice).all():
            return np.nan
        return float(np.nanmean(source_slice))

    def extract_device_from_channel(self, channel_name):
        """
        Extract device name from channel identifier by comparing against known devices.
        
        This method checks the channel name against the list of devices stored in 
        main_window.equips to find the matching device name. This approach handles
        devices with any number of underscores in their names correctly.
        
        Args:
            channel_name: Full channel identifier string (e.g., "lockin_0_frequency")
            
        Returns:
            tuple: (device_name, variable) where device_name matches a known device
                   and variable is everything after the device name and underscore.
                   If no match found, returns (channel_name, "")
        """
        if self.main_window and hasattr(self.main_window, 'equips'):
            # Check if channel name starts with any known device name
            for device_name in self.main_window.equips.keys():
                if channel_name.startswith(f"{device_name}_"):
                    # Extract the remaining part after device_name_
                    variable = channel_name[len(device_name) + 1:]
                    return device_name, variable
            if channel_name.startswith("artificial_channel_"):
                return "artificial_channel", channel_name[len("artificial_channel_"):]
            for group in COMPENSATED_WRITE_ORDER:
                if channel_name.startswith(f"{group}_"):
                    return group, channel_name[len(group) + 1:]
            if channel_name.startswith("default_"):
                return "default", channel_name[len("default_"):]
        
        # If no pattern matches, return the whole string as device name with empty remaining part
        return channel_name, ""

    def extract_variable_from_channel(self, channel_name):
        """
        Extract variable name from standardized channel naming convention.
        
        Expected format: "device_instance_variable" (e.g., "lockin_0_frequency")
        Returns the variable portion after the second underscore.
        
        Args:
            channel_name: Full channel identifier string
            
        Returns:
            str: Variable name portion of the channel identifier
        """
        underscore_count = 0
        for index, character in enumerate(channel_name):
            if character == '_':
                if underscore_count == 1:  # Found second underscore
                    return channel_name[index + 1:]
                else:
                    underscore_count += 1
    
    def group_reading_device_channels(self, level_index):
        device_channels = {}
        
        # Read only direct getter channels at this level.
        for getter_spec in self.level_getter_specs[level_index]:
            if getter_spec["kind"] != "direct":
                continue
            getter_channel = getter_spec["channel"]
            
            # Extract device name and variable name
            device_name, variable = self.extract_device_from_channel(getter_channel)
            
            # Group channels by device
            if device_name == None or device_name == "none" or device_name == "":
                continue
            elif device_name not in device_channels:
                device_channels[device_name] = []
            device_channels[device_name].append(variable)
            
        return device_channels
        
    def multi_thread_read(self, device_channels, level_index, target_index):
        if len(device_channels) == 0:
            return {}
        # Compensated getters read the same devices as the plain getters, so
        # they run afterwards instead of in parallel with them.
        phases = [
            {
                device: channels
                for device, channels in device_channels.items()
                if device not in COMPENSATED_WRITE_ORDER
            },
            {
                device: channels
                for device, channels in device_channels.items()
                if device in COMPENSATED_WRITE_ORDER
            },
        ]
        combined_results = {}
        for phase in phases:
            if not phase:
                continue
            with ThreadPoolExecutor(max_workers=len(phase)) as executor:
                futures = [
                    executor.submit(
                        self.read_single_device_all_channels,
                        device,
                        channel_list,
                        level_index,
                        target_index,
                    )
                    for device, channel_list in phase.items()
                ]
                # Combine all dictionary results into a single dictionary
                for future in futures:
                    result_dict = future.result()
                    combined_results.update(result_dict)
        return combined_results

    def build_nan_measurements(self, device_channels):
        skipped_measurements = {}
        for device, channel_list in device_channels.items():
            for channel in channel_list:
                skipped_measurements[f"{device}_{channel}"] = np.nan
        return skipped_measurements

    def read_single_device_all_channels(self, device, channel_list, level_index, target_index):
        result = {}
        for channel in channel_list:
            full_channel = f"{device}_{channel}"
            try:
                if self.main_window.artificial_channel_logic.has_artificial_channel(channel):
                    result[full_channel] = self.main_window.artificial_channel_logic.read_channel_value(channel)
                else:
                    result[full_channel] = self.main_window.read_info(full_channel)
            except Exception as exc:
                self._raise_scan_io_error(
                    operation="read",
                    channel=full_channel,
                    level_index=level_index,
                    target_index=target_index,
                    exc=exc,
                )
        return result

    def write_single_device_all_channels(self, device, channel_value_list, level_index, target_index):
        for channel, value in channel_value_list.items():
            full_channel = f"{device}_{channel}"
            try:
                if self.main_window.artificial_channel_logic.has_artificial_channel(channel):
                    result = self.main_window.artificial_channel_logic.set_channel_value(
                        channel,
                        value,
                        is_scan_write=True,
                    )
                    if result.get("aborted", False):
                        self.received_stop = True
                        return
                else:
                    self.main_window.write_info(value, full_channel)
            except Exception as exc:
                self._raise_scan_io_error(
                    operation="write",
                    channel=full_channel,
                    value=value,
                    level_index=level_index,
                    target_index=target_index,
                    exc=exc,
                )

    def _build_write_payload(self, level_index, target_index):
        """
        Build one write payload for a scan point.

        Duplicate setter channels are resolved by setter order:
        first active setter wins for the same channel at this point.
        """
        set_value = self.level_target_arrays[level_index][:, target_index]
        device_channels = {}

        for setter_index, setter_channel in enumerate(self.level_setters[level_index]):
            value = set_value[setter_index]
            if np.isnan(value):
                continue

            device_name, variable = self.extract_device_from_channel(setter_channel)
            if device_name in (None, "", "none"):
                continue

            if device_name not in device_channels:
                device_channels[device_name] = {}

            # First active setter wins if same channel appears more than once.
            if variable in device_channels[device_name]:
                continue
            device_channels[device_name][variable] = value

        return device_channels

    def multi_thread_write(self, level_index, target_index):
        writing_device_channels = self._build_write_payload(level_index, target_index)
        if len(writing_device_channels) == 0:
            return

        # Shift-compensation groups run after the plain writes of the point:
        # compensated sources next, compensated targets last, so a target
        # correction always sees the source value written at this point.
        phases = [
            {
                device: channels
                for device, channels in writing_device_channels.items()
                if device not in COMPENSATED_WRITE_ORDER
            }
        ]
        for group in COMPENSATED_WRITE_ORDER:
            if group in writing_device_channels:
                phases.append({group: writing_device_channels[group]})

        for phase in phases:
            if not phase:
                continue
            with ThreadPoolExecutor(max_workers=len(phase)) as executor:
                futures = [
                    executor.submit(
                        self.write_single_device_all_channels,
                        device,
                        channel_value_list,
                        level_index,
                        target_index,
                    )
                    for device, channel_value_list in phase.items()
                ]
                for future in futures:
                    future.result()

    def generate_file_for_save(self):
        """
        Generate a dictionary containing all scan data formatted for file saving.
        
        Returns:
            dict: Complete scan data including setters, targets, getters, and results
        """
        save_data = {}
        num_levels = len(self.level_setters)
        
        # Package data for each scanning level
        for level_index in range(num_levels):
            # Save setter channel names
            save_data[f"level{level_index}_setter"] = self.level_setters[level_index]

            # Save target parameter arrays for each setter
            for setter_index in range(len(self.level_setters[level_index])):
                save_data[f"level{level_index}_index{setter_index}_targets"] = np.array(
                    self.level_target_arrays[level_index][setter_index])

            # Save getter information and measurement results
            if self.level_getters[level_index]:
                save_data[f"level{level_index}_getter"] = self.level_getters[level_index]
                save_data[f"level{level_index}_result"] = self.results[level_index]
                
        save_data["comments"] = self.comments
        return save_data

    def scan(self):
        """
        Execute the complete scanning sequence.
        
        This method starts the recursive scanning process and handles cleanup
        when the scan completes or is interrupted.
        """
        terminal_error = None
        try:
            # Start recursive scanning from the outermost level
            self.main_window.artificial_channel_logic.reset_skip_next_scan_read()
            if hasattr(self.main_window, "reset_skip_next_scan_read_from_global_limit"):
                self.main_window.reset_skip_next_scan_read_from_global_limit()
            ScanLogic.take_setup_snapshot(self, "start")
            self.looping(self.max_level)
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"
            terminal_error = error_message
            self.sig_scan_error.emit(error_message)
        finally:
            # Ensure proper cleanup regardless of how scan ends
            self.reset_flags()
            self.main_window.artificial_channel_logic.reset_skip_next_scan_read()
            if hasattr(self.main_window, "reset_skip_next_scan_read_from_global_limit"):
                self.main_window.reset_skip_next_scan_read_from_global_limit()
            
            # Read the end snapshot while participating devices are still paused;
            # the Scan terminal-result handler restores them afterwards.
            ScanLogic.take_setup_snapshot(self, "end")

            terminal_signal = getattr(self, "sig_scan_terminal", None)
            if terminal_signal is not None:
                terminal_signal.emit(
                    {
                        "error": terminal_error,
                        "participating_device_ids": tuple(
                            self.participating_device_ids
                        ),
                        "completed_points": int(self.completed_points),
                        "total_points": int(self.total_points),
                    }
                )
            # Retained for non-UI observers. Device restore and persistence
            # are owned by the Scan terminal-result handler.
            self.sig_scan_finished.emit()

    def take_setup_snapshot(self, kind):
        """Record instrument settings for setup capture; never raises."""
        run = getattr(self, "setup_capture", None)
        if run is None:
            return
        try:
            snapshot = run.take()
        except Exception as exc:
            snapshot = {"devices": {}, "error": f"{type(exc).__name__}: {exc}"}
        record = getattr(getattr(self, "main_window", None), "channel_value_record", None)
        if record is not None:
            try:
                record.record_snapshot(snapshot)
            except Exception:  # noqa: BLE001 - the record is advisory
                pass
        self.sig_setup_snapshot.emit(kind, snapshot)

    def run(self):
        """
        Main thread execution method (QThread override).
        
        This method is called when the thread starts. It checks the go_scan flag
        and initiates scanning if requested.
        """
        if self.go_scan:
            self.scan()

        # Reset flags when thread execution completes
        self.reset_flags()

    def check_auto_backup_trigger(self):
        """
        Trigger auto-backup once when crossing each elapsed whole-hour mark.
        """
        if self.scan_start_time is None:
            return

        elapsed_hours = int((time.time() - self.scan_start_time) // 3600)
        if elapsed_hours >= 1 and elapsed_hours > self.last_auto_hour_triggered:
            self.last_auto_hour_triggered = elapsed_hours
            self.sig_auto_backup.emit(True)

    def update_remaining_time_estimate(self):
        """
        Calculate and emit time/progress estimates for user feedback.
        
        This method computes:
        - Average time per measurement point
        - Estimated remaining time
        - Percentage completion
        - Total estimated scan time
        
        Results are emitted via Qt signals for GUI display.
        """
        if self.completed_points == 0:
            return
            
        # Calculate timing statistics
        avg_time_per_point = self.elapsed_time / self.completed_points
        remaining_points = max(0, self.total_points - self.completed_points)  # Ensure non-negative
        completed_percentage = round(min(100, self.completed_points / self.total_points * 100))  # Cap at 100%
        remaining_seconds = max(0, remaining_points * avg_time_per_point)  # Ensure non-negative
        total_time = self.total_points * avg_time_per_point
        
        # Format time strings as HH:MM:SS
        remaining_time_str = f"{datetime.timedelta(seconds=int(remaining_seconds))} / {datetime.timedelta(seconds=int(total_time))}"
        remaining_points_str = f"{self.completed_points} / {self.total_points} ({completed_percentage}%)"
        
        # Emit signals for GUI updates
        self.sig_update_remaining_time.emit(remaining_time_str)
        self.sig_update_remaining_points.emit(remaining_points_str)

# Test/demo code for standalone execution
if __name__ == "__main__":
    # Create and test scan logic with sample configuration
    scan_logic = ScanLogic()
    scan_logic.initialize_scan_data(ScanInfo)
    scan_logic.scan()
    
