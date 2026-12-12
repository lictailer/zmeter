# Lab PC scan test

One run of about 10 minutes on the real instruments, with the **sample
disconnected**, before a new ZMeter version is used for measurements. It loads
a device list, an artificial channel preset, two scans and one queue, the same
way a measurement day starts. The test passes when everything finishes without
an error.

Everything here is run by the operator. An AI agent never runs this test
(see `documents/hardware_safety.md`).

## What is needed

Seven devices. Nothing that the ranges below could damage may be connected to
the Keithley outputs or the DAQ outputs.

| Name in the test | Driver | Used as | Range written |
| --- | --- | --- | --- |
| `keithley24xx_tg` | keithley24xx | top gate; voltage and current read | -0.1 to 0.1 V |
| `keithley24xx_bg` | keithley24xx | back gate; voltage and current read | -0.1 to 0.1 V |
| `sr860_0` | sr860 | read only (X, Y, R, Theta) | none |
| `sr830_1` | sr830 | read only | none |
| `sr830_2` | sr830 | read only | none |
| `k10cr1_0` | k10cr1 | waveplate | 0 to 2 deg |
| `nidaq_0` | nidaq | AO0 and AO1; AI0, the counter and the AO readbacks read | -1 to 1 V |

The ranges are scan ranges in the test device list, so ZMeter refuses a value
outside them. The gates and the waveplate move only a little: a command that
works for a small step works for a large one, and small steps keep the test
short. A Keithley output is switched on when the Keithley connects, as always,
with the driver's current limit of 10 uA. The AO readbacks need the usual
wiring (AO0 to AI6, AO1 to AI7). The first move of the waveplate to 0 deg can
take a while if it starts far away.

## Once per PC

Copy the test device list into the `config` folder, which Git does not track:

```
copy tests\lab_test\device_config.json config\lab_test.json
```

The copy keeps your addresses. Your normal device list is not touched.

## The run

| Step | What to do | Time |
| --- | --- | --- |
| 1 | Start with `python start_zmeter.py --profile config\lab_test.json`. The first time, choose each address in the Device Manager (Search helps). Connect all, check that all seven devices are connected, Enter ZMeter. | 2 min |
| 2 | Open **Artificial Channel 2D**, press **Load** and choose `tests\lab_test\artificial_nE.json`. The window then shows n and E on the two Keithleys. | 30 s |
| 3 | In the **Scan list**, make a scan with **+**, open it, **Load** `tests\lab_test\scans\1_transport_dual_gate_map.json`, press **Scan**. Press **Pause** once while it runs, then **Resume**. | 1 min |
| 4 | Make a second scan, **Load** `tests\lab_test\scans\2_shg_polar_parallel_series.json`, press **Scan**. Press **Stop** halfway, then **Scan** again and let it finish. | 1 min |
| 5 | In the Scan list press **load queue**, choose the folder `tests\lab_test\queue`, press **start**. Watch the plots. | 4 min |
| 6 | When the queue has stopped, read the Scan list log, look at the plots, close ZMeter and open `data\watchdog\zmeter_watchdog.log`. | 1 min |

If a window asks to replace missing channels when a file is loaded, a device
name differs from the table or the artificial preset is not loaded. Cancel,
correct that, and load the file again.

Instead of the command in step 1 you can start ZMeter normally and use
**Load…** in the Device Manager. Enter ZMeter then saves the test list as the
current list of that PC, so keep your normal list first with **Save as…**.

## Pass

All four must hold:

1. Both single scans finished, and the Scan list log ends with
   `Queue completed.` after 21 `Queue item finished` lines (14 scans and 7
   manual sets). A `Queue item failed` line is a fail: the queue goes on to
   the next item after a failed one, so read the log and not only Past Scans.
2. No error window appeared and no scan log shows an error. The limit messages
   of `labtest_nE_map_limit_corners` in the Artificial Channel log are expected.
3. The plots look as in the table below.
4. The watchdog log shows a started line and a closed line for this session
   with no `WINDOW NOT RESPONDING` and no `SCAN NOT PROGRESSING` between them.

Anything else is a fail. Keep the watchdog log and the scan log of the scan
that stopped; together they show where it stopped.

## What each scan should show

The Keithley voltages, the AO readbacks and the angle are the values that
prove a write arrived, because they do not depend on a sample. The lock-ins,
AI0 and the counter show noise. Every scan file sets its plots per page so
that all its plots are on the first plot page.

| Scan | What it tests | What you should see |
| --- | --- | --- |
| `labtest_transport_dual_gate_map` (single 1) | Two levels, 10 getters on 5 devices, image and line plots, Pause and Resume | Back gate image: a gradient along the fast axis. Top gate image: a gradient along the slow axis. Both from -0.05 to 0.05 V |
| `labtest_shg_polar_parallel_series` (single 2) | Setters together and one after another (`A+B,C`), Stop and start again | The angle (0 to 2 deg) and AO0 (0 to 0.4 V) rise together for 5 points, then only AO1 rises |
| `labtest_galvo_map_vs_waveplate` (queue) | Three levels, averaged getter, image plots that refill | Two maps of 21 by 11 points, one for each waveplate angle |
| `labtest_linecut_vs_nE` (queue) | n and E moved together as the outer level, value set before the scan | Top gate voltage from -0.02 to 0.02 V (n + E), back gate voltage from -0.06 to 0.06 V (n - E) |
| `labtest_nlh_n_sweep` (queue) | One artificial channel as the fast axis, 16 getters, wait at the start | Both gate voltages rise together from -0.05 to 0.05 V |
| `labtest_nE_map_limit_corners` (queue) | Points past the gate limit are refused and left empty | A diamond of 13 measured points in a 5 by 5 map; the other 12 stay blank |
| `labtest_quick_start_01` to `_10` (queue) | Ten scan starts and ends in a row with all seven devices | Ten short scans go to Past Scans one after the other |

The queue ends by setting both gates, AO0, AO1 and the waveplate to 0. Every
scan also sets what it moved back to 0 when it ends.

## Optional checks

| Check | How |
| --- | --- |
| Shift Compensation | Open **Shift compensation**, **Load set…** `tests\lab_test\shift_compensation_set.json`, then **load queue** `tests\lab_test\queue_shift_compensation` and **start**. In the map at 2 deg the AO0 readback is 0.1 V higher and the AO1 readback 0.1 V lower than at 0 deg. |
| Save plots | Press **Save plots** once after single scan 1 and open the PowerPoint log. |
| Data files | The data folder holds one JSON file per scan that ran; the test scans all start with `labtest_`. |

## Changing the test

The files are written by `tests\lab_test\make_files.py`: device names, ranges and
point counts are at the top of that file. Change them there, run
`python tests\lab_test\make_files.py` and commit the result. Do not edit the JSON
files by hand; `tests\test_lab_test_files.py` compares them with the script,
loads every file with ZMeter's own code and runs every scan on a simulated
bench.
