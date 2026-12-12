"""Write the files of the lab PC scan test (for maintainers).

    python tests/lab_test/make_files.py            rewrite the files in tests/lab_test/
    python tests/lab_test/make_files.py --check    report differences, write nothing

Every file that ZMeter loads during the lab test is written from the
definitions in this module, so the device names, ranges and point counts are
in one place. Change them here, run this script and commit the result;
``tests/test_lab_test_files.py`` fails when the folder and this module differ.

The scan and queue files are built by the scan planner
(``skills/zmeter-scan-planner/scripts/build_plan.py``), whose output is tested
against ZMeter's own loaders. Standard library only. Nothing here imports a
driver or touches an instrument.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

LAB_TEST = Path(__file__).resolve().parent
REPOSITORY_ROOT = LAB_TEST.parent.parent
PLANNER = REPOSITORY_ROOT / "skills" / "zmeter-scan-planner" / "scripts" / "build_plan.py"

# Folders this script owns: a file in them that it did not write is removed.
GENERATED_FOLDERS = ("scans", "queue", "queue_shift_compensation")

# --- devices -----------------------------------------------------------------

TOP_GATE = "keithley24xx_tg"
BACK_GATE = "keithley24xx_bg"
LOCKIN_A = "sr860_0"
LOCKIN_B = "sr830_1"
LOCKIN_C = "sr830_2"
WAVEPLATE = "k10cr1_0"
DAQ = "nidaq_0"

GATE_LIMIT = (-0.1, 0.1)  # V, both Keithleys
WAVEPLATE_LIMIT = (0.0, 2.0)  # deg
AO_LIMIT = (-1.0, 1.0)  # V

LOCKIN_READOUTS = ["X", "Y", "R", "Theta"]


def _keithley(name):
    return {
        "name": name,
        "driver": "keithley24xx",
        "address": "",
        "scan_ranges": {
            "direct_source_voltage": list(GATE_LIMIT),
            "ramp_source_voltage": list(GATE_LIMIT),
        },
        "scan_channels": {
            "control": ["direct_source_voltage", "ramp_source_voltage"],
            "readout": ["voltage", "current"],
        },
    }


def _lockin(name, driver):
    # Read only: no control channel is offered to scans.
    return {
        "name": name,
        "driver": driver,
        "address": "",
        "scan_channels": {"control": [], "readout": list(LOCKIN_READOUTS)},
    }


def device_config():
    return {
        "schema_version": 1,
        "about": (
            "Device list of the lab PC scan test (tests/lab_test/README.md). The addresses are "
            "empty: pick them in the Device Manager and use Save as to keep your own copy."
        ),
        "devices": [
            _keithley(TOP_GATE),
            _keithley(BACK_GATE),
            _lockin(LOCKIN_A, "sr860"),
            _lockin(LOCKIN_B, "sr830"),
            _lockin(LOCKIN_C, "sr830"),
            {
                "name": WAVEPLATE,
                "driver": "k10cr1",
                "address": "",
                "scan_ranges": {"angle": list(WAVEPLATE_LIMIT)},
                "scan_channels": {"control": ["angle"], "readout": ["angle"]},
            },
            {
                "name": DAQ,
                "driver": "nidaq",
                "address": "",
                "scan_ranges": {"AO0": list(AO_LIMIT), "AO1": list(AO_LIMIT)},
                "scan_channels": {
                    "control": ["AO0", "AO1"],
                    "readout": ["sample_count", "AI0", "AO0", "AO1"],
                },
            },
        ],
    }


# --- channel names -------------------------------------------------------------

TG_RAMP = f"{TOP_GATE}_ramp_source_voltage"
BG_RAMP = f"{BACK_GATE}_ramp_source_voltage"
TG_DIRECT = f"{TOP_GATE}_direct_source_voltage"
BG_DIRECT = f"{BACK_GATE}_direct_source_voltage"
TG_V, TG_I = f"{TOP_GATE}_voltage", f"{TOP_GATE}_current"
BG_V, BG_I = f"{BACK_GATE}_voltage", f"{BACK_GATE}_current"
ANGLE = f"{WAVEPLATE}_angle"
AO0, AO1 = f"{DAQ}_AO0", f"{DAQ}_AO1"
AI0 = f"{DAQ}_AI0"
COUNTER = f"{DAQ}_sample_count"
N = "artificial_channel_n"
E = "artificial_channel_E"
TARGET_AO0 = f"compensated_target_{AO0}"
TARGET_AO1 = f"compensated_target_{AO1}"

DEFAULT_SETTERS = ["default_wait", "default_count", "default_slack_notification"]


def _lockin_channels(name, readouts=LOCKIN_READOUTS):
    return [f"{name}_{readout}" for readout in readouts]


# --- artificial channel preset -------------------------------------------------


def artificial_preset():
    """tg = n + E and bg = n - E, both gates limited to the test range.

    The preset writes the gates through ``direct_source_voltage``: the
    artificial channel ramps by itself in steps of 1/100 of its range, so a
    second ramp inside every step would only add time.
    """
    return {
        "about": "Lab PC scan test preset: tg = n + E, bg = n - E (tests/lab_test/README.md).",
        "original_channels": {"x": TG_DIRECT, "y": BG_DIRECT},
        "artificial_channels": {"x": "n", "y": "E"},
        # [[tg, bg], [n, E]]
        "coordinate_pairs": [
            [[0.0, 0.0], [0.0, 0.0]],
            [[1.0, 1.0], [1.0, 0.0]],
            [[1.0, -1.0], [0.0, 1.0]],
        ],
        "original_channel_limits": {"x": list(GATE_LIMIT), "y": list(GATE_LIMIT)},
    }


# --- Shift Compensation set (optional check) -----------------------------------

SHIFT_SOURCE_VALUES = [0.0, 1.0, 2.0, 3.0, 4.0]  # deg
SHIFT_PER_DEGREE = {AO0: 0.05, AO1: -0.05}  # V added to the target per degree


def shift_compensation_set():
    """Two straight-line mappings from the waveplate angle to AO0 and AO1.

    Real mappings are cosines over a full turn. A straight line is used here
    so that the tiny waveplate move of the test (2 deg) gives a shift that is
    easy to see: 0.1 V on each output.
    """
    mappings = []
    for index, (target, slope) in enumerate(SHIFT_PER_DEGREE.items(), start=1):
        mappings.append(
            {
                "id": f"labtest{index}",
                "name": f"lab test: {ANGLE} to {target}",
                "csv_name": "",
                "points": {
                    "source": list(SHIFT_SOURCE_VALUES),
                    "shift": [slope * value for value in SHIFT_SOURCE_VALUES],
                },
                "channels": {
                    "source_set": ANGLE,
                    "source_read": ANGLE,
                    "target_set": target,
                    "target_read": target,
                },
                "model": "polynomial",
                "options": {"period": 360.0, "free_period": False, "order": 1},
                "fit": {
                    "model": "polynomial",
                    "options": {"order": 1},
                    "params": {"coefficients": [0.0, slope]},
                    "rms": 0.0,
                    "r2": 1.0,
                    "n_points": len(SHIFT_SOURCE_VALUES),
                },
                "x_ref": 0.0,
                "active": True,
            }
        )
    return {
        "format": "zmeter.shift_compensation_set",
        "version": 1,
        "saved_at": "2026-12-12T00:00:00",
        "mappings": mappings,
    }


# --- scans ---------------------------------------------------------------------


def _set(channel, value):
    return {"channel": channel, "value": value}


def _manual_set(channel, value):
    return {"type": "manual_set", "channel": channel, "value": value}


def _line(level, x, y):
    return {"type": "line", "level": level, "x": x, "y": y}


def _image(level, z):
    return {"type": "image", "level": level, "z": z}


def transport_dual_gate_map():
    getters = [
        f"{LOCKIN_A}_X", f"{LOCKIN_A}_Y", f"{LOCKIN_B}_R", f"{LOCKIN_B}_Theta",
        f"{LOCKIN_C}_X", f"{LOCKIN_C}_Theta", TG_V, TG_I, BG_V, BG_I,
    ]
    return {
        "type": "scan",
        "name": "labtest_transport_dual_gate_map",
        "comments": (
            "Lab PC scan test, single scan 1. Dual gate map: back gate fast, top gate slow, "
            "10 getters on 5 devices. Press Pause once while it runs, then Resume. "
            "Expected: the two Keithley voltage images are clean gradients, one along each "
            "gate; the lock-in images are noise."
        ),
        "levels": [
            {
                "setters": [{"channel": BG_RAMP, "start": -0.05, "end": 0.05, "points": 11}],
                "getters": getters,
                "settle_time": 0.05,
                "start_wait_time": 0.5,
            },
            {
                "setters": [{"channel": TG_RAMP, "start": -0.05, "end": 0.05, "points": 6}],
                "getters": [],
                "manual_set_after": [_set(BG_RAMP, 0.0), _set(TG_RAMP, 0.0)],
            },
        ],
        "plots": [
            _image(0, BG_V),
            _image(0, TG_V),
            _image(0, f"{LOCKIN_A}_X"),
            _image(0, f"{LOCKIN_B}_R"),
            _line(0, BG_RAMP, BG_I),
        ],
    }


def shg_polar_parallel_series():
    return {
        "type": "scan",
        "name": "labtest_shg_polar_parallel_series",
        "comments": (
            "Lab PC scan test, single scan 2. One level with the method A+B,C: the waveplate "
            "and AO0 move together for 5 points, then AO1 moves alone for 5 points. Press "
            "Stop halfway, then Scan again and let it finish. Expected: the angle and AO0 "
            "rise together, then only AO1 rises."
        ),
        "levels": [
            {
                "setters": [
                    {"channel": ANGLE, "start": 0.0, "end": 2.0, "points": 5},
                    {"channel": AO0, "start": 0.0, "end": 0.4, "points": 5},
                    {"channel": AO1, "start": 0.0, "end": 0.4, "points": 5},
                ],
                "setting_method": "A+B,C",
                "getters": [COUNTER, AO0, AO1, ANGLE],
                "manual_set_after": [_set(AO0, 0.0), _set(AO1, 0.0), _set(ANGLE, 0.0)],
            }
        ],
        "plots": [
            _line(0, "level", ANGLE),
            _line(0, "level", AO0),
            _line(0, "level", AO1),
            _line(0, "level", COUNTER),
        ],
    }


def galvo_map_vs_waveplate():
    average = f"level0_average_{LOCKIN_A}_X"
    return {
        "type": "scan",
        "name": "labtest_galvo_map_vs_waveplate",
        "comments": (
            "Lab PC scan test, queue scan 1. Three levels: AO0 fast, AO1 slow, waveplate "
            "outside; level 1 reads the average of level 0. Expected: two 21 by 11 maps, "
            "one after the other."
        ),
        "levels": [
            {
                "setters": [{"channel": AO0, "start": -0.5, "end": 0.5, "points": 21}],
                "getters": [f"{LOCKIN_A}_X", f"{LOCKIN_A}_Y", f"{LOCKIN_B}_R", AI0],
                "settle_time": 0.005,
            },
            {
                "setters": [{"channel": AO1, "start": -0.5, "end": 0.5, "points": 11}],
                "getters": [average],
            },
            {
                "setters": [{"channel": ANGLE, "values": [0.0, 1.0]}],
                "getters": [],
                "manual_set_after": [_set(AO0, 0.0), _set(AO1, 0.0)],
            },
        ],
        "plots": [
            _image(0, f"{LOCKIN_A}_X"),
            _image(0, f"{LOCKIN_B}_R"),
            _image(0, AI0),
            _line(1, AO1, average),
        ],
    }


def linecut_vs_nE():
    return {
        "type": "scan",
        "name": "labtest_linecut_vs_nE",
        "comments": (
            "Lab PC scan test, queue scan 2. AO0 linecut inside, n and E moved together "
            "(A+B) outside; E is set to 0 before the scan. Expected: the top gate voltage "
            "follows n + E (-0.02 to 0.02 V), the back gate voltage n - E (-0.06 to 0.06 V)."
        ),
        "levels": [
            {
                "setters": [{"channel": AO0, "start": -0.5, "end": 0.5, "points": 11}],
                "getters": [f"{LOCKIN_A}_X", f"{LOCKIN_B}_R"],
                "settle_time": 0.005,
            },
            {
                "setters": [
                    {"channel": N, "start": -0.04, "end": 0.04, "points": 5},
                    {"channel": E, "start": 0.02, "end": -0.02, "points": 5},
                ],
                "setting_method": "A+B",
                "getters": [TG_V, TG_I, BG_V, BG_I],
                "manual_set_before": [_set(E, 0.0)],
                "manual_set_after": [_set(N, 0.0), _set(E, 0.0), _set(AO0, 0.0)],
            },
        ],
        "plots": [
            _image(0, f"{LOCKIN_A}_X"),
            _line(1, N, TG_V),
            _line(1, N, BG_V),
        ],
    }


def nlh_n_sweep():
    getters = (
        _lockin_channels(LOCKIN_A)
        + _lockin_channels(LOCKIN_B)
        + _lockin_channels(LOCKIN_C)
        + [TG_V, TG_I, BG_V, BG_I]
    )
    return {
        "type": "scan",
        "name": "labtest_nlh_n_sweep",
        "comments": (
            "Lab PC scan test, queue scan 3. One artificial channel as the fast axis with "
            "16 getters and a 2 s wait at the start. Expected: both gate voltages rise "
            "together from -0.05 to 0.05 V."
        ),
        "levels": [
            {
                "setters": [{"channel": N, "start": -0.05, "end": 0.05, "points": 21}],
                "getters": getters,
                "settle_time": 0.05,
                "start_wait_time": 2.0,
                "manual_set_before": [_set(E, 0.0)],
                "manual_set_after": [_set(N, 0.0)],
            }
        ],
        "plots": [
            _line(0, N, TG_V),
            _line(0, N, BG_V),
            _line(0, N, f"{LOCKIN_A}_X"),
            _line(0, N, f"{LOCKIN_A}_Y"),
            _line(0, N, f"{LOCKIN_B}_X"),
            _line(0, N, f"{LOCKIN_B}_Y"),
            _line(0, N, f"{LOCKIN_C}_R"),
            _line(0, N, f"{LOCKIN_C}_Theta"),
        ],
    }


def nE_map_limit_corners():
    return {
        "type": "scan",
        "name": "labtest_nE_map_limit_corners",
        "comments": (
            "Lab PC scan test, queue scan 4. n and E map that reaches past the gate limit "
            "of 0.1 V. Expected: a diamond of 13 measured points; the other 12 points are "
            "refused and stay blank. The limit messages in the Artificial Channel log are "
            "expected and are not an error."
        ),
        "levels": [
            {
                "setters": [{"channel": N, "start": -0.08, "end": 0.08, "points": 5}],
                "getters": [TG_V, BG_V],
            },
            {
                "setters": [{"channel": E, "start": -0.08, "end": 0.08, "points": 5}],
                "getters": [],
                "manual_set_after": [_set(N, 0.0), _set(E, 0.0)],
            },
        ],
        "plots": [_image(0, TG_V), _image(0, BG_V)],
    }


def quick_start(number):
    return {
        "type": "scan",
        "name": f"labtest_quick_start_{number:02d}",
        "comments": (
            "Lab PC scan test, quick start scans. Three points that read one value from "
            "each of the seven devices; ten of these run in a row to repeat the scan start "
            "and the scan end."
        ),
        "levels": [
            {
                "setters": [{"channel": "default_count", "start": 1, "end": 3, "points": 3}],
                "getters": [
                    f"{LOCKIN_A}_X", f"{LOCKIN_B}_X", f"{LOCKIN_C}_X", TG_V, BG_V, ANGLE, AI0,
                ],
            }
        ],
        "plots": [_line(0, "level", f"{LOCKIN_A}_X")],
    }


def shift_compensated_galvo_map():
    return {
        "type": "scan",
        "name": "labtest_shift_compensated_galvo_map",
        "comments": (
            "Lab PC scan test, optional Shift Compensation check. Galvo map through the "
            "compensated target channels at waveplate 0 and 2 deg. Expected: at 2 deg the "
            "AO0 readback is 0.1 V higher and the AO1 readback 0.1 V lower than at 0 deg."
        ),
        "levels": [
            {
                "setters": [{"channel": TARGET_AO0, "start": -0.3, "end": 0.3, "points": 11}],
                "getters": [AO0, AO1, f"{LOCKIN_A}_X"],
                "settle_time": 0.005,
            },
            {
                "setters": [{"channel": TARGET_AO1, "start": -0.3, "end": 0.3, "points": 11}],
                "getters": [],
            },
            {
                "setters": [{"channel": ANGLE, "values": [0.0, 2.0]}],
                "getters": [],
                "manual_set_after": [_set(ANGLE, 0.0), _set(AO0, 0.0), _set(AO1, 0.0)],
            },
        ],
        "plots": [_image(0, AO0), _image(0, AO1), _image(0, f"{LOCKIN_A}_X")],
    }


SINGLE_SCANS = {
    "1_transport_dual_gate_map.json": transport_dual_gate_map,
    "2_shg_polar_parallel_series.json": shg_polar_parallel_series,
}


def queue_items():
    """The main queue: 14 scans and 7 manual sets."""
    return [
        _manual_set(ANGLE, 0.0),
        galvo_map_vs_waveplate(),
        _manual_set("default_wait", 2.0),
        linecut_vs_nE(),
        nlh_n_sweep(),
        nE_map_limit_corners(),
        *[quick_start(number) for number in range(1, 11)],
        _manual_set(TG_RAMP, 0.0),
        _manual_set(BG_RAMP, 0.0),
        _manual_set(AO0, 0.0),
        _manual_set(AO1, 0.0),
        _manual_set(ANGLE, 0.0),
    ]


def shift_queue_items():
    return [shift_compensated_galvo_map(), _manual_set(ANGLE, 0.0)]


QUEUES = {"queue": queue_items, "queue_shift_compensation": shift_queue_items}


# --- building --------------------------------------------------------------------


def _load_planner():
    spec = importlib.util.spec_from_file_location("zmeter_build_plan", PLANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def planner_system():
    """What the planner checks the scans against: the channels the test device
    list offers to scans, the virtual channels of the presets, and the limits."""
    setters, getters, limits = {}, {}, []
    for device in device_config()["devices"]:
        name = device["name"]
        setters[name] = [f"{name}_{channel}" for channel in device["scan_channels"]["control"]]
        getters[name] = [f"{name}_{channel}" for channel in device["scan_channels"]["readout"]]
        for channel, (low, high) in device.get("scan_ranges", {}).items():
            limits.append({"channel": f"{name}_{channel}", "low": low, "high": high})
    setters["default"] = list(DEFAULT_SETTERS)
    setters["artificial_channel"] = [N, E]
    getters["artificial_channel"] = [N, E]
    setters["compensated_target"] = [TARGET_AO0, TARGET_AO1]
    getters["compensated_target"] = [TARGET_AO0, TARGET_AO1]
    return {"format": "zmeter_system", "setter_channels": setters, "getter_channels": getters, "limits": limits}


def _pretty(payload):
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _compact(payload):
    return json.dumps(payload, separators=(",", ":"))


def build_files():
    """``{path relative to lab_test: file text}`` of every generated file."""
    planner = _load_planner()
    system = planner_system()
    files = {
        "device_config.json": _pretty(device_config()),
        "artificial_nE.json": _pretty(artificial_preset()),
        "shift_compensation_set.json": _pretty(shift_compensation_set()),
    }

    def checked(items, label):
        problems = planner.check_plan({"items": items}, system)
        if problems:
            raise ValueError(f"{label}: " + "; ".join(problems))
        return items

    for file_name, build in SINGLE_SCANS.items():
        (scan,) = checked([build()], file_name)
        files[f"scans/{file_name}"] = _compact(planner.scan_setting(scan))

    for folder, build in QUEUES.items():
        items = checked(build(), folder)
        width = max(2, len(str(len(items))))
        entries = []
        for position, item in enumerate(items, start=1):
            if item["type"] == "scan":
                file_name = f"{position:0{width}d}_{item['name']}.json"
                files[f"{folder}/{file_name}"] = _compact(planner.scan_setting(item))
                entries.append({"scan": file_name})
            else:
                entries.append(
                    {"manual_set": {"channel": item["channel"], "value": float(item["value"])}}
                )
        files[f"{folder}/queue.json"] = _compact(
            {"format": planner.QUEUE_FORMAT, "version": planner.QUEUE_VERSION, "items": entries}
        )
    return files


def differences(folder=LAB_TEST):
    """Paths that differ from ``build_files()``: changed, missing or left over."""
    folder = Path(folder)
    files = build_files()
    changed = []
    for relative, text in files.items():
        path = folder / relative
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            changed.append(relative)
    for generated in GENERATED_FOLDERS:
        for path in sorted((folder / generated).glob("*")):
            relative = path.relative_to(folder).as_posix()
            if relative not in files:
                changed.append(relative)
    return changed


def write_files(folder=LAB_TEST):
    folder = Path(folder)
    files = build_files()
    for generated in GENERATED_FOLDERS:
        for path in sorted((folder / generated).glob("*")):
            if path.is_file() and path.relative_to(folder).as_posix() not in files:
                path.unlink()
    for relative, text in files.items():
        path = folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return sorted(files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="report differences; write nothing")
    options = parser.parse_args(argv)
    if options.check:
        changed = differences()
        for relative in changed:
            print(f"differs: {relative}")
        print("tests/lab_test is up to date." if not changed else f"{len(changed)} file(s) differ.")
        return 1 if changed else 0
    written = write_files()
    print(f"Wrote {len(written)} files to {LAB_TEST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
