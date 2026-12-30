# Validation and Testing

## Hard boundary

Coding agents may run only checks confirmed to be hardware-independent. They must never execute commands that could discover, connect to, configure, home, ramp, move, source, trigger, read/write, disconnect, reset, or otherwise affect a real instrument. “Run the tests” is not authorization for hardware use. Hardware procedures are reviewed and executed by the user.
The only exception is the test-PC bench test in [hardware_safety.md](hardware_safety.md), which needs the user's per-session authorization.

Before every command, inspect its imports, fixtures, discovery, setup, environment variables, and startup path. Do not run a broad suite merely because its name says “test.” Use temporary output and keep all JSON, PPT, autosave, backups, screenshots, and caches away from lab data directories.

## Evidence levels

| Level | Examples | What a pass proves | What it does not prove |
| --- | --- | --- | --- |
| Static | `py_compile`, import inspection, UI XML parsing | Syntax/structure is acceptable to the selected tool/runtime | Runtime behavior, GUI behavior, drivers, or hardware |
| Hardware-independent | Unit tests for scan logic, schemas, helpers | Covered pure/core behavior matches assertions | Full GUI integration or physical instruments |
| Simulation/GUI | `mockDevice`, offscreen Qt widgets | Simulated lifecycle, signals, and integration work in that environment | Vendor stack, addresses, timing, limits, or real devices |
| Agent-executed bench (test PC, no sample) | Committed `tests/bench/bench_*.py` scripts run by an agent on the test PC under per-session user authorization | Only the specifically observed behavior of the allowlisted instruments with open or dummy-load outputs | Behavior under a sample, on the lab PC, or of other models; it never replaces the user-executed bench |
| Hardware bench | User-run connection/read/write/timeout/abort/shutdown | Only the specifically observed bench behavior | Other models, labs, ranges, or failure modes |

Always label evidence precisely. A lower level never implies a higher one.

## Bench tests

Bench tests live in `tests/bench/` and are named `bench_*.py`, so the standard `test_*.py` discovery never runs them. A skip gate also requires `ZMETER_BENCH=1` and an allowlist file outside the repository on the test PC. An agent may run them only under the conditions in [hardware_safety.md](hardware_safety.md) ("Agent bench tests on the test PC") and a per-session authorization from the user. `tests/bench/` and the gate do not exist yet; they are added with the first bench test.

## Environment

Use the maintained Windows Conda environment (`zmeter_Aug2026`, built from `zmeter_Sept2026_environment.yml`). A development or Linux environment for hardware-free tests can be built from `environment-dev.yml`; it does not replace the lab environment.

```powershell
conda activate zmeter_Aug2026
python --version
python -c "import sys; print(sys.executable)"
```

Expected Python is 3.12. Run commands from the repository root because UI paths are relative. Setting `QT_QPA_PLATFORM=offscreen` is appropriate for tests designed for offscreen Qt; do not assume every GUI workflow is valid offscreen.

## Canonical hardware-independent commands

### Changed Python compilation

```powershell
python -B -m py_compile <changed-file-1.py> <changed-file-2.py>
```

- Hardware: none, provided the named files do not execute side effects at import/compile time.
- Typical runtime: seconds.
- Writes: `-B` prevents bytecode; no intentional project output.
- Proves: Python syntax compiles under the active interpreter.

### Core regression tests

```powershell
python -B -m unittest discover -s tests -p "test_*.py" -v
```

- Hardware: none after confirming the suite continues to use core stubs/mocks only.
- Typical runtime: seconds.
- Writes: no intentional lab data; Qt/platform caches may depend on environment.
- Proves: covered artificial-channel range/skip/ramp, scan-abort,
  force-stop, startup/profile, catalog, and manager/runtime-session behavior.

The core suite also includes offscreen catalog transaction tests. They exercise
repeated refresh, synthetic add/remove, reference refusal, consumer rollback,
device-button reconciliation, router publication, range-limit visibility, and
the available/queue/manual/past/template scan consumers without loading a real
driver.

### Layering test

```powershell
python -B -m unittest tests.test_layering -v
```

- Hardware: none; the test parses source files with `ast` and imports nothing.
- Proves (rule numbers as in the docstring of `tests/test_layering.py`): (1) `zcore/` does not import `PyQt6`, `core`, `devices`, or `zui`, including relative imports that leave the package and `import_module("...")` / `__import__("...")` strings; (2) `core/`, `zcore/` and `zui/` import no optional vendor library (`openai`, `cv2`, `pylablib`, `zhinst`, `skimage`, `PyDAQmx`, `nidaqmx`, `clr`, `sshtunnel`) at module top level; (3) `core/device_management/registry.py` does not import or name `devices` (the mock registration lives in `registrations.py` with every other driver); (4) `zui/` never imports `devices`, and only `zui/bridge/` imports `core`; (5) a device package in which any non-test file imports `zcore.devices` (a declarative device) imports nothing from `core`, `zui`, `PyQt6`, or another device package (its `tests/` directory is exempt); (6) `core/scan_logic.py` names no `main_window` or `equips` and does not import `core.mainWindow`: the scan engine reaches devices only through the channel service (phase 2 PR 12). Synthetic sources check that each rule fails when violated.

### All declarative device tests (v2 phase 1)

```powershell
python -B -m unittest discover -s tests -p "test_zcore_*.py" -v
python -B -m unittest discover -s tests -p "test_zui_*.py" -v
python -B -m unittest discover -s devices/sim_device/tests -p "test_*.py" -v
python -B -m unittest discover -s devices/keithley2450/tests -p "test_*.py" -v
python -B -m unittest -v tests.test_layering tests.test_device_log tests.test_sim_device_parity tests.test_example_declarative_device
```

- Hardware: none. The first line is Qt-free and imports no device package; the others use offscreen Qt, fake drivers, and the in-process simulator.
- Runs, in one block, the SDK, Runner and event-bus tests, the AutoPanel and bridge tests, the `sim_device` tests, the layering rules, and the parity tests. What each suite proves is in its own section below ("Mock-device tests" for `sim_device`). Everything except the `sim_device` package tests is also part of the core regression discovery above.

```powershell
python -B -m unittest -v tests.test_zcore_device_declarations tests.test_zcore_device_examples tests.test_zcore_results
```

- Hardware: none; Qt-free, fake drivers only. No device package is imported; the example drivers copy the method names of the real hardware layers.
- Proves: every declaration and class-creation rule of `zcore.devices` ([ADR 004](decisions/004-declarative-device-sdk.md), decisions 2 and 3) rejects a violating declaration and accepts a valid one; `DeviceSpec` is built once, immutable, and follows Python attribute lookup for inherited, overridden and hidden declarations; SR860-, SR830-, K10CR1-, nidaq-, auto_focus- and attoDRY-like devices declare cleanly and expose the expected readout, control, array and snapshot names; `Result` constructors and statuses.
- Does not prove: anything about the Runner, threads, limits enforcement at write time, panels, or the bridge (see the Runner tests below and later phase 1 PRs).

### Device Runner and event bus tests

```powershell
python -B -m unittest -v tests.test_zcore_runner tests.test_zcore_runner_ramps tests.test_zcore_events tests.test_zcore_identify
```

- Hardware: none; Qt-free, fake drivers only. The fake driver blocks on purpose behind events (never on long sleeps) and fails the test if two driver calls ever overlap.
- Proves ([ADR 004](decisions/004-declarative-device-sdk.md), decision 5, Runner core): priority order stop > scan > panel > poll with a blocked worker and FIFO within a priority; a running call past its deadline returns `timeout`, marks "state unknown" without retrying, and its late result is logged and discarded; only a successful read clears "state unknown"; a queued call past its deadline never reaches the driver; driver exceptions become `failed` with context; out-of-limit, NaN, infinite, wrong-type and not-an-option writes from every source never call the driver; values are converted to the declared type; a ramp target outside the limit writes nothing; calls from the Runner's own thread run inline; connect reads every readable parameter and logs `unlimited` parameters, connect failure and timeout give "error" and a late connect is undone; disconnect drops queued work; during a scan panel settings and actions run in turn with it, connect, disconnect, reset and self-test are refused, and the time a scan call waits behind a panel call does not count against its timeout; `set_many` is all-or-nothing and uses `write_many`; shutdown cancels pending work and is bounded; one value event per read or write and state events only on change; many submitting threads at once; the event bus isolates a failing subscriber and keeps per-publisher order.
- Proves (PR 5, `tests/test_zcore_runner_ramps.py`): ramps write equal steps inside the limits with one `Progress` per step and start from the read value; a start outside the limit is refused at the first step; `int` ramps skip repeated values; slow I/O never makes steps larger; a long ramp is not timed out while it makes progress, but a step that times out ends it and nothing more is written; a driver error names the last written value; a ramp rate read from another parameter must be positive; `cancel()` stops a ramp with the last written value; `force_stop()` calls `stop_hardware()` while a driver call is in progress, answers a slow array read at once, drops every queued operation, reports where a ramp stopped and then applies safe values and reads again; polls run only while connected, never build a backlog, nest pause/resume, pause during scans (with `ScanAdmission` events), and a repeated poll failure is logged once; disconnect and shutdown write no safe value, stop a running ramp and keep the value where it stopped, and only call the driver's disconnect (a shutdown waits for a driver disconnect in progress); a safe state after a force stop is not stopped by `cancel()` and is not repeated by a disconnect that follows it; X, Y, R read in sequence is one hardware read, per source and within the cache age; `wait_stable` succeeds, times out without a device fault, is cancelled, and ends on a failed read.
- Proves (phase 2 PR 3, `tests/test_zcore_identify.py`, ADR 005): a device without `identify` is a declaration error, and a bad `identify` reference or `identity_contains` is refused; the connect runs driver connect, `identify()`, the identity check, then the first reads, so nothing is read before the identity is accepted; `identify()` that raises, returns no text or a wrong identity fails the connect, disconnects the driver and ends in "error" ("wrong instrument" for a wrong identity); Connect anyway (`accept_identity=True`) accepts a wrong identity for one connect and logs it; a hanging `identify()` times the connect out and its late success is undone; the identity is cleared on disconnect.
- Does not prove: anything with Qt, panels, the bridge, or a real driver. Before each Runner PR the threaded tests were run 50 times in a row and again with several copies in parallel on Linux.

### Qt layer tests (event bridge and AutoPanel)

```powershell
python -B -m unittest -v tests.test_zui_auto_panel tests.test_device_log tests.test_panel_changes
```

- Hardware: none; offscreen Qt, a fake Runner that records calls, and the real Runner with a fake driver. No device package is imported.
- Proves ([ADR 004](decisions/004-declarative-device-sdk.md), decision 6): one widget per declaration type with the declared range, unit suffix and combo labels (values are sent); groups, `order`, and `hidden` parameters absent; buttons submit `Source.PANEL` operations and return at once, also when the future never completes or the real driver call is held; events published on worker threads update labels on the GUI thread, in order; editors are filled from the Runner's own reads but not from polls; failed results are logged once; "state unknown" shows in the state line and the log; a scan (`ScanAdmission`, or `runner.in_scan` at build) disables only the connection row, Reset and Self-test and shows "Live readings paused during scan"; a finished change is reported with its shown value, a refused one is not; ramp Stop calls `cancel`, long-action Stop calls `force_stop` off the GUI thread; `add`, `hide`, `widget_for`; the bridge unsubscribes on `close()` and on deletion; connect, set and read through the real Runner queue; the shared device-log helper.
- Also proves (with the PR 5 Runner): ramp Stop ends a real ramp, a setting is changed during a scan, and a long action's Stop force-stops the real Runner.
- `tests.test_panel_changes` proves for the older drivers (sr830, sr860, hp34401a, nidaq, ni6423, tlpm, pem100, sp150, andor) with fake hardware: a setting changed on the panel during a scan reaches the driver and is reported on the GUI thread with its shown value, a reading or a refused setting is not, the + and - buttons of the DAQ panels step from the last value written by the scan, the exchanges of two threads do not mix, a stop also ends a Keithley 24xx ramp waiting for its turn, and a running scan logs each change with its point number.
- Does not prove: the bridge adapter (see below), or the panel on Windows with a real device. Before the PR the tests were run 20 times in a row on Linux.

### Bridge adapter tests (declarative device through the old core)

```powershell
python -B -m unittest -v tests.test_zui_bridge
```

- Hardware: none; offscreen Qt, the test-only declarative device `tests/fixtures/declarative_bridge_device.py` with a fake driver, registered only in temporary registries.
- Proves ([ADR 004](decisions/004-declarative-device-sdk.md), decision 7): the generated facade has real `get_`/`set_` functions for exactly the scan readouts, snapshot parameters, MultiParameter components, arrays and scan controls, with the signatures discovery expects, plus `ARRAY_GETTERS` (as `core.array_getters.ArrayGetter`) and `SNAPSHOT_GETTERS`; the real `MainWindow` discovery and channel catalog list exactly the declared channels; every non-ok status (failed, timeout, cancelled, unknown) raises `DeviceOperationError` naming it, and a limit rejection never reaches the driver; `describe_array_getter` reads fixed and driver-reported shapes and axis values through the Runner; the registration imports no device module, its `connect` returns literal `True` or raises, its address type must match the device; through the real `DeviceManager`: start-up connect is submitted and returns pending, stop/start scan boundaries, force stop, and application shutdown (disconnect; no safe value is written, the set value stays); `stop_scan` fails when a panel call does not end in time; a force stop from a manager worker interrupts a ramp written by the scan; setup capture reads `SNAPSHOT_GETTERS` through the facade.
- Does not prove: a registered declarative device in the default registry (PR 8, `sim_device`), scans through the engine (see the parity tests below), or anything on Windows.

### Parity tests (mockDevice and sim_device)

```powershell
python -B -m unittest -v tests.test_sim_device_parity tests.test_example_declarative_device tests.test_array_getters tests.test_scan_artificial_skip tests.test_mainwindow_catalog_refresh tests.test_shift_compensation_mainwindow
```

- Hardware: none; offscreen Qt, the in-process simulator of both devices, and the test-only `tests/fixtures/example_declarative_device.py` with a fake driver, registered only in a temporary registry.
- Proves (phase 1 acceptance): with the same simulator seed, 1D scans through the real scan engine and `MainWindow` (channel_A swept; channel_A, channel_B, random_channel, spectrum and frame read) record identical data on `mock_device` and `sim_device`; array readouts and their axis metadata are identical; the router catalog of `sim_device` is the mock's plus the PR 8 extras; setup capture reads `sim_device`'s `gain` and `temperature`; the array engine tests, the artificial-channel pair scan, profile-device discovery and the Shift Compensation `MainWindow` tests pass on both devices (`tests/simulated_devices.py` builds either logic); the 30-line example device runs in a 1D scan and shows its parameters and action in its `AutoPanel`.
- Not compared: command logs, because Runner ramps issue a different number of simulator commands than the simulator's own ramp. The Runner reads every parameter on connect, so the tests reseed both simulators before comparing.
- Overhead report (not a test of timing): `ZMETER_MEASURE_OVERHEAD=1 python -B -m unittest -v tests.test_sim_device_parity.ScanOverheadMeasurement` prints the per-point time of a 100-point 1D scan on both devices.

### Channel layer and recorded write order

```powershell
python -B -m unittest -v tests.test_zcore_channels tests.test_zcore_channel_service tests.test_zcore_virtual_channels tests.test_zcore_history tests.test_zcore_ramp_together tests.test_scan_write_order
```

- Hardware: none. `tests/test_zcore_channels.py` is Qt-free. `tests/test_scan_write_order.py` runs offscreen Qt with a real `MainWindow` (Device Manager start) over three simulated `mock_device` instruments; files go to temporary folders.
- Proves ([ADR 006](decisions/006-channel-layer-and-safety-gate.md)): channel ids parse against the device list with the longest device name first; specs and write results check their values; a NaN skip is not a refusal. The channel service (fake callables, Qt-free) skips NaN, refuses a value outside a scan range with its reason and a log line (one per channel and scan for sweep points), keeps the old error texts for an unknown channel or variable, records only successful writes and reads, follows replaced catalog maps, and carries the write source. The recorded cases (`tests/fixtures/write_order/`, made on the code before phase 2 PR 11) give each instrument's ordered commands and the scan data for a 1D and a 2D scan, writes before and after a level, NaN sweep values, a scan-range refusal, a refused write before a level (re-recorded in PR 16: the first point is measured), the artificial pair in one level and split over two levels, a refused outer artificial target completed at the lower level, a refused last artificial point (re-recorded in PR 14: the outer points after it are now measured), Shift Compensation source and target in one level and in two, a channel used in two levels, an averaged readout, an array readout block (the four artificial cases were re-recorded in phase 2 U2: `n` and `E` are read back from the instruments and the first ramp starts at a reading), and an instrument error in a parallel write and in a parallel read. `tests.test_zcore_history` (Qt-free, phase 2 U2, two fake gates in `tests/gate_devices.py`) checks History after every kind of write, after a stopped ramp, a reconnect and a failed write; unknown without a `get`; that Set Config writes nothing; that a long `n` sweep with noisy readbacks leaves `E` where it was; and Shift Compensation with History. `tests.test_artificial_start` (Qt-free) checks where a move in small steps starts: at a value set on the panel of an old-style device, without drift from noisy readings, and at the real position after a refused output write. `tests.test_scan_stop` runs the real `ScanLogic` over the fake gates: a device that refuses after Stop is not a failed scan, a move that something else stopped is one, and the stop of one scan leaves the moves on other devices alone. `tests.test_job_thread` checks `core/shared_runtime/job_thread.py` and that no program file moves a worker object to a thread. `tests.test_zcore_ramp_together` (Qt-free, phase 2 U3, the same fake gates) checks two gates that ramp together: one arrival time for different rates and distances, no step above either rate, the threshold on the whole move, a stop, a halt and an error of one gate stopping both, a start that cannot be read (each gate on its own ramp, none jumps, the other one arrives), a refused target moving neither, two moves taking turns, that many moves never change a ramp rate, a gate with a ramp that moves first at its own rate next to an output without one, and the **Ramp** tick (small steps or one write; refused for a declared ramp). Scan engine tests that used a fake main window build the real `ChannelService` over plain functions with `tests/fake_channel_service.py` (`FakeChannelService`); `tests.test_scan_artificial_skip` also checks that a physical channel named like an artificial channel goes to its own device (the PR 12 routing fix). `tests.test_zcore_channel_providers` (Qt-free, PR 13) checks the Runner provider (write source and scan priority per write, the facade's error text, a write halted by a scan Stop is not an error, names outside the scan catalog refused, specs from the declaration), that a value outside the device limit is refused for every source without reaching the Runner, the system device, and the grouped calls on the session pool: devices in parallel (a barrier), one device in order, the first error in submission order after the phase finished, an aborted write stopping its device, and a closed service. `tests.test_zcore_virtual_channels` (Qt-free, PR 14) checks virtual channels: a context that reaches only declared dependencies through the service, a refused dependency write refusing the virtual write, the order of a batch by dependency, and the artificial channel over two fake physical channels (transform both ways, ramp waypoints, an aborted ramp, targets outside the limits, a pair in one level, a pair split over two levels and completed at the lower one, readback, events). `tests.test_sim_device_parity.DeviceLimitTests` runs a scan through a sim_device sweep point outside its device limit (NaN, the scan goes on). `ZMETER_MEASURE_OVERHEAD=1` prints the time per point of `ScanOverheadMeasurement`.
- Re-record only on purpose, when a PR changes scan behavior deliberately: `ZMETER_RECORD_WRITE_ORDER=1 python -B -m unittest tests.test_scan_write_order`, and say in the PR which cases changed and why.
- Does not prove: timing, or anything on real instruments.

### Safety gate

```powershell
python -B -m unittest -v tests.test_zcore_safety tests.test_safety_gate_window
```

- Hardware: none. `tests/test_zcore_safety.py` is Qt-free; `tests/test_safety_gate_window.py` runs offscreen Qt with a real `MainWindow` over `mock_device` and `sim_device`.
- Proves ([ADR 006](decisions/006-channel-layer-and-safety-gate.md) section 9): the table of source, device limit, scan limit and value; that the gate and the scan-range check it replaced give the same answer for 5,000 random scan writes; the audit log (what is written, whole lines from several threads, an unwritable folder reported once and never raised); the warning for a missing scan range once per channel; the router's error response, and that `RouterIO.validate` agrees with it; panel writes; the count of skipped points before a scan, compared with what the writes of the same sweep refuse, for physical channels and for the artificial pair in one level and split over two; the question at a scan start and once per queue; the end report.
- Does not prove: anything on real instruments. The bench check after phase 2 call 4 does.

### Session channels and the channel catalog

```powershell
python -B -m unittest -v tests.test_zcore_session_channels tests.test_mainwindow_catalog_refresh tests.test_device_manager_window.AddAfterEnterTests
```

- Hardware: none. `tests/test_zcore_session_channels.py` is Qt-free over `tests/fake_channel_host.py` (plain devices and a recording stand-in for the windows); the other two run offscreen Qt with a real `MainWindow`.
- Proves ([ADR 006](decisions/006-channel-layer-and-safety-gate.md) section 10, phase 2 PR 17): the catalog lists devices, ticked channels, the artificial channel and the compensated channels of active mappings; a replacement is refused during a shutdown, from another thread, inside another replacement, and when the running scan, a window or a device still uses a channel; a failing window puts the previous catalog back; the longest device name wins; scan ranges of a device that comes back apply again. After Enter ZMeter a device can be added: it appears in the menus, buttons, Scan Range window and router, is scanned, and is saved; its channels are never in the catalog without their scan range; a device that cannot be built or published is not kept; ticks follow at once, and a tick in use stays; no device is added while a scan or the queue runs.
- `tests.test_running_work` proves (experience update part 3, items 3.3 and 3.4): the running work reaches the outputs of an artificial channel, the source and target of a compensated one and the channels a device such as autofocus moves itself; an artificial channel, a mapping and a scan range that the running scan uses cannot change and all others can; a refused change does not touch a channel that the scan moves; a channel that only listed scans use can go, with one line that names them, and such a scan does not start; the menus of a running scan follow when it ends.
- Does not prove: adding a real instrument on Windows (bench check after phase 2 call 4).

### The config folder

```powershell
python -B -m unittest -v tests.test_saved_config
```

- Hardware: none. Temporary folders only; no test reads or writes `config/` of the repository.
- Proves (experience update part 3, item 4.1): Save All Config and the next start give the same artificial channels, mappings and scan channels, and nothing is written to a device; missing channels are named and stay in the files; a broken file is one line and leaves the defaults; a setting is saved at each change, a default is left out, and an unreadable settings file is kept beside the new one.

### Saved panel settings

```powershell
python -B -m unittest -v tests.test_panel_settings
```

- Hardware: none. Fake instruments only.
- Proves (experience update part 3, item 4.2): ramps, waits and protection values of the panels are used at once, saved per device name, loaded before the connect, and refused outside their range; a Keithley 24xx gets its compliance before the output turns on and not at each reading; the wait between queue items may be 0; the steps of an artificial move follow the settings.
- User-executed hardware test: with a dummy load on a Keithley 24xx, change **Current compliance**, connect, and read the value on the front panel.

### Registry expectations

```powershell
python -B -m unittest -v tests.test_device_registry tests.test_device_manager tests.test_phase1_device_registrations tests.test_phase2_device_registrations
```

- Hardware: none; the registry is built without importing any device.
- `tests/registry_expectations.py` is the one place that lists every registered driver ID in registration order. Adding a driver means adding its ID to that file; no other test repeats the list. The registry tests still compare against it explicitly, so an unreviewed or missing registration fails.

### JSON device config

```powershell
python -B -m unittest -v tests.test_zcore_device_config tests.test_zcore_addresses tests.test_device_config_import
```

- Hardware: none. Reads and writes only temporary files, the shipped example config and `devices/known_addresses.json`; builds no device.
- Proves: the JSON device config loads, saves and loads again to the same object; unknown keys are kept; each kind of bad entry is reported with its reason while the other entries load, and is written back unchanged; file-level errors (not JSON, newer schema, no `devices`) refuse the file and never overwrite it; a failed write leaves the old file intact; default names `<driver>_<n>` reuse a freed index; open scan-range bounds are `null`. Every registration has an address kind and hint, and only Kinesis and NI drivers have a search filter. `tests/test_zcore_addresses.py` pins the address rules of ADR 005 decision 4: `*` patterns (`GPIB*::11::INSTR` on any board), case-insensitive matching with an optional `::INSTR`, the dropdown groups (Found with the known label, Known with "not found" after a Search, "used by" marks, unmatched patterns not selectable) and every branch of the default rule (no default before a Search, one match, two matches, used by another row, one device of a type, kinds without Search).
- Does not prove: the Device Manager window (phase 2 call 2) or that the JSON config starts ZMeter (it is not on the start path yet).

### Test fixtures: JSON device config

`tests/device_config_fixture.py` writes a JSON device config and builds the main window the way the start does (Device Manager start loaded and frozen, then `MainWindow` with the Session). The main-window tests (`tests.test_mainwindow_shutdown`, `tests.test_mainwindow_catalog_refresh`, `tests.test_shift_compensation_mainwindow`, `tests.test_device_manager_integration`) use it since phase 2 PR 8. Tests below the main window build devices on a `DeviceManager` with `tests/manager_fixture.py`.

### Device Manager window and Search

```powershell
python -B -m unittest -v tests.test_device_manager_window tests.test_instrument_search tests.test_zcore_session tests.test_session_host
```

- Hardware: none. Offscreen Qt with `mock_device`, `sim_device` (`WRONG` and `NOREPLY` addresses) and fake old-style drivers. Search runs only fake listings; the listing tests fail if a VISA resource or a COM port would be opened, and the Kinesis listing is refused off Windows before any library is loaded. Files go to temporary folders.
- Proves: Add with default names and a refused taken name; Remove without a question; rename in the name box (Enter or leaving it applies, Esc restores, an empty, used or invalid name turns red with the reason and the old name returns, a typed name survives an update of its row, read-only while connected) and a loaded row that repeats a name is marked red; Move up/Move down with repeated clicks, also on a connected device, which keeps its connection, a click on any box of a row selects it, the selection follows the device, and the main window lists buttons and channel menus in the saved order; the columns share the width until one is dragged and the normal window fits a small screen; address change while disconnected and locked while connected; bad entries listed red and not built; Connect all with one failing device; wrong instrument and Connect anyway (logged); panel connects and disconnects followed for old-style and declarative devices, and a device without a probe keeps its status; Search runs in the background, one at a time, never by itself, fills the default only into empty addresses (sp150 pattern, a K10CR1 of the right type, never a VISA guess) and filters by type; no Save button; Load (reads only, list marked unsaved), Save as (a copy); Save/Discard/Cancel before Load; Quit saves without asking and asks only when the save fails; first-start choices (previous folder, empty) and the one line about an Excel device list; Enter saves, freezes and the main window gets the same device instances and one warning line for unconnected devices; Enter ZMeter is refused while a device is connecting (button greyed out with the device names in its tooltip, also for a click, the Enter key and a direct call), comes back by itself when the last connect succeeds or fails, waits the same way for a connect started in a declarative device's own panel, and is also freed by Disconnect or Remove on the connecting row, while failed, wrong instrument, never connected and not built devices do not block it; Retry appears next to Connect anyway… only after a wrong instrument, runs the checked connect again at the same address without a question, and the Actions column makes room for it; Connect all names the wrong instrument rows it leaves alone; a refused rename, add, address change or load is one plain sentence in the log pane without words of the code, a failed action shows its reason without a Python class name, a failed connect and a failed disconnect say what to do, and greyed-out row controls, toolbar buttons and the Add dialog's OK button give the reason in their tooltip; the default start end to end with Quit and with Enter, a refused working file stops the start unchanged, the launch forms (no `--profile` and `--profile x.json` start the Device Manager, `--profile x.xlsx` prints how to convert it and stops; the removed `--device-manager` flag is refused), and a first start offers Load or an empty list.
- Does not prove: the window on Windows with real drivers, or Search against real VISA, serial, Kinesis and NI libraries (lab check).

### Scan settings popup and channel defaults

```powershell
python -B -m unittest -v tests.test_scan_settings tests.test_scan_settings_window
```

- Hardware: none. `tests/test_scan_settings.py` is Qt-free (the NI 6423 logic class is imported to check its generated channel methods; no task is opened); `tests/test_scan_settings_window.py` runs offscreen Qt with `sim_device` and `mock_device`. Files go to temporary folders.
- Proves (phase 2 PR 7): ticks become `scan_channels` (all ticked = left out, none ticked = empty list, unknown keys kept); scan ranges are refused outside the driver's maximum range, with `low > high` or text that is not a number; an empty bound uses the maximum range; the shipped `devices/channel_defaults.json` loads without warnings and every channel it lists exists on its driver; a new device takes its driver's defaults; the popup changes ticks and ranges before Enter without rebuilding or disconnecting the device, the manager's filters follow and Save writes them; after Enter ticks and ranges still change, and a tick that a window uses is refused; the main window's channel lists follow the ticks and its write check uses the scan ranges (a write outside is denied and logged); the Scan Range window saves a change to the working file, keeps the channels that the running scan uses read-only, and a failed save keeps the previous settings; Set all to default empties every scan range; closing the popup with changes asks Apply / Discard / Keep editing (none when nothing changed or the popup is read-only), and Apply with a range that is not valid keeps it open. Greyed-out popup controls (OK, Use all, Use none, Set all to default) and read-only range fields give the reason in their tooltip.
- Does not prove: real drivers' channel lists on Windows, or scans on hardware within the new ranges (lab check).

### Session and its host

```powershell
python -B -m unittest -v tests.test_zcore_session tests.test_session_host
```

- Hardware: none. `tests/test_zcore_session.py` is Qt-free with a fake host; `tests/test_session_host.py` runs offscreen Qt with `mock_device`, `sim_device` (its `WRONG` and `NOREPLY` address switches stand in for a wrong or silent instrument) and fake old-style drivers. Nothing searches for or opens an instrument.
- Proves (phase 2 PR 5, ADR 005 decisions 7 and 8): loading builds every valid entry and lists a bad entry or a failed build as "build failed" without stopping the others; nothing connects by itself; each connect reports connecting, then connected (with the identity), connected (not verified), failed or wrong instrument, in that order even when the host reports at once; Connect all starts the disconnected and failed devices in list order and one failure does not stop the rest, while a wrong instrument waits for an address change, Retry (the checked connect again at the same address, no rebuild, nothing logged as an override) or Connect anyway (logged); a report from an earlier connect or a removed device is ignored; rename and set address are refused while connected and rebuild the device; a move changes only the order, which is saved and handed to the host at freeze; after freeze remove, rename, a new address and Load are refused, and connect and disconnect work; save writes every entry (bad ones too). With the manager: a declarative device's Runner is named after the device and uses the Session's bus; an old-style device is polled until connected or its connect timeout, gets a fresh instance before every connect after the first, and is not rebuilt after freeze; a failing factory of every registered driver leaves a "build failed" row and no manager record; the per-device manager calls are refused after a profile load, terminate after freeze, and build and new ticks after freeze while the manager is busy.
- Does not prove: the Device Manager window or the main window built from the Session (phase 2 call 2).

### Scan boundary beside the GUI thread

```powershell
python -B -m unittest -v tests.test_scan_boundary_deadlock
```

- Hardware: none. Fake drivers; the scenario (`tests/scan_boundary_scenario.py`) runs in a subprocess with offscreen Qt, the real `DeviceManager`, `ManagerSessionHost` and `Session`, and fake old-style panels whose `stop_scan`/`start_scan` hand one step to the GUI thread with a blocking queued call, like the real panels.
- Proves: while a device callback of `stop_for_scan` or `start_after_scan` runs on a worker thread, the manager calls the GUI thread makes (snapshot, device instance, connection check, reservation, router lease, device call) return at once; teardown, disconnect and terminate are refused meanwhile and work again afterwards; a failed callback still marks the device; the `is_connected` and `is_busy` probes do not wait for a lifecycle callback of the same device; 20 scan boundaries finish beside the Session host's panel watch at 1 ms and a GUI timer that uses the manager. Every call that could wait is bounded, so a regression fails instead of hanging the run. `tests.test_session_host` adds that a panel-watch tick uses the manager only when a device's connection flag changed.
- Does not prove: the real panels' boundaries on Windows with instruments (lab check: repeated scan starts with two or more devices after a Device Manager start).

### Scan copied between Scan list blocks

```powershell
python -B -m unittest -v tests.test_scan_copy_keeps_settings
```

- Hardware: none. Offscreen scan windows built by `ScanItem`, copied with `ScanListWidget.clone_scan_item` as a drop on another block does.
- Proves: a setting method typed into the level editor (`A+B,C+D`) and the tick box are kept by a copy, by a copy of the copy and by a rebuild of the level editor, and the copy builds its setting array from it; the plots-per-page layout is kept by a copy and by Save setting and Load; a stored plot count (`4`, `"4"`) is read as a layout and an unknown value leaves the layout unchanged; the scan planner's layouts are the window's.
- Does not prove: a drag with the mouse on Windows.

### Mouse drag of a scan in the Scan list

```powershell
python -B -m unittest -v tests.test_scanlist_drag
```

- Hardware: none. Offscreen `ScanItem` with its real scan window, synthetic mouse events and a fake `QDrag`.
- Proves: a drag starts only after the mouse moved the system drag distance from the press; a click that shakes, a double-click (also with the second press held and moved) and the right button start none.
- Does not prove: the wait inside `QDrag.exec()` on Windows (manual check: double-click a scan and move the mouse while the second press is held; the scan window opens and ZMeter keeps responding).

### Queue model and manual-item tests

```powershell
python -B -m unittest tests.test_queue_model -v
python -B -m unittest -v tests.test_manual_set_item tests.test_scan_queue_configuration_lock tests.test_changes_during_scan tests.test_scanlist_live_queue tests.test_scan_regression tests.test_scanlist_shutdown tests.test_scan_catalog_consumers tests.test_mainwindow_shutdown
python -B -m unittest -v tests.test_queue_experience tests.test_zcore_channel_artificial_write
```

These hardware-independent tests use deterministic barriers, fake setters, and
offscreen Qt. They cover stable IDs and state invariants, live pending
add/remove/reorder, the atomic final-add boundary, current-item locking,
preserved pending work after Stop, per-item manual-set thread affinity and GUI
responsiveness, sequential completion, and the single outer queue activity
lease. They must not import OptiCool or another vendor runtime, invent a device
timeout, or hard-terminate a `QThread`.

`tests.test_changes_during_scan` proves that plots added, changed or removed
during a scan show the points measured so far and the points that follow, that
plots, plots per page and Save setting are not locked, and that each Resume
(not a Stop) reads the device settings once and logs what changed.

They also cover the queue rules of the experience update: "Stop on failure"
(on by default, the value at the moment of the failure counts, later items stay
pending, a stop by hand keeps its own handling), a refused queue manual set
ending as failed with a plain reason, the window of a queue-started scan being
hidden only after a normal end with saved files, and the plain sentences for
refused scan-list actions. `tests.test_queue_experience` checks the same
against the real scan-list window (its `.ui` file), a real scan window and the
real channel service; its `RealScansRunByTheQueueTests` run two short scans
with the real scan engine and the real finalization on a fake channel service
(a failed JSON write keeps the window open, a hand stop followed by a real
error stops the queue, a cancelled start does not).
`tests.test_zcore_channel_artificial_write` (no widgets)
checks that the channel service reports the artificial channel's refusal of a
write that is not a sweep point and does not record it, and that Shift
Compensation with an artificial source then writes no target correction. Not proven: how the tick box and the hidden and
re-shown windows look on a Windows screen, and a queue run with real devices.

Manager teardown and Main Window shutdown coverage is available independently with:

```powershell
python -B -m unittest tests.test_device_manager_teardown -v
python -B -m unittest tests.test_mainwindow_shutdown -v
```

These suites use fakes and the in-process mock only. They cover stale-call
rejection after teardown, whole-router-request and scan/queue activity leases
(including queued manual work under the outer queue lease), busy refusal of
shutdown, slow teardown worker UI responsiveness and thread affinity, injected
worker-dispatch and thread-cleanup failures, the shutdown UI seal and retry, and
asynchronous application teardown. Runtime add, disconnect and remove no longer
exist (phase 2 PR 4, ADR 005); `test_runtime_add_and_remove_are_gone` keeps them
out. They do not load a vendor runtime or validate physical equipment.

### Core import test

```powershell
python -B -m unittest tests.test_core_imports -v
```

- Hardware: none; child interpreters import modules only (offscreen Qt), and no device is constructed.
- Proves: every module under `core/` imports in a fresh interpreter with `tkinter`, `python-pptx`, `PIL`, `pywin32` and the optional vendor libraries hidden, so the check also holds on a PC that has them installed (PowerPoint COM is imported only when a slide is appended); every module under `zcore/` imports with `PyQt6`, `core`, `devices` and `zui` hidden as well, and every module under `zui/` imports with `devices` hidden; `core/scan_info.py` holds only the `ScanInfo` template and loads neither Qt nor pyqtgraph; importing `core.all_plots` or `core.mainWindow` sets pyqtgraph's row-major image order.

### Scan-finished hook tests

```powershell
python -B -m unittest -v tests.test_scan_hooks tests.test_scan_boundaries tests.test_slack_notify
```

- Hardware: none; offscreen Qt, a fake main window and a fake or inactive Slack notifier (no network).
- Proves: hooks run in order and a failing hook is a warning while later hooks, device restore and the queue are unaffected; the plot screenshot is captured only when a hook wants it; nothing is emitted for a scan stopped for restart; the hooks run before the scan is marked finalized; the Slack hook reports status, points, queue run and screenshot as before and skips the notifier while Slack is off.

### Watchdog

```powershell
python -B -m unittest -v tests.test_watchdog
```

- Hardware: none. `zcore/watchdog.py` is tested without Qt and with thresholds of a fraction of a second; four scenarios run in a subprocess (`tests/watchdog_scenario.py`): a slot that blocks the window thread of a real offscreen `QApplication`, a slot that raises, a deliberate segmentation fault, and a call that holds the Python interpreter. The log goes to a temporary folder, never to `data/`.
- Proves: a window thread without a heartbeat is reported with the call stack of every thread (window thread first, threads at the same place once), a snapshot is one line at the same place and a full report after a move, and the release is recorded; nothing is reported while the heartbeat runs, before the window is attached, or for a normal shutdown, and a slow shutdown is reported as such; a scan without progress is reported once with its name and state and gets its "progresses again" or "ended" line; `Scan._set_scan_state`, every finished point and the pause wait report progress under the same key; an unhandled error in a thread, in a slot and one that ends `start_zmeter.run()` is in the log, and the console output and PyQt6's ending of the program on a slot error are unchanged; a crash and a held interpreter leave the stacks in the log; stopping puts `faulthandler` and `threading.excepthook` back; a log that cannot be opened does not stop the start; the thresholds are 5 s, 10 s and 30 minutes.
- Does not prove: the entries on Windows with real devices (the first lab runs show which slow steps on the window thread are logged), or the Windows-specific crash output.

### Lab PC scan test files

```powershell
python -B -m unittest -v tests.test_lab_test_files
```

- Hardware: none. The files in `tests/lab_test/` are loaded with ZMeter's own readers; channel names are checked against driver source text, the artificial preset is loaded through the real Artificial Channel 2D window offscreen, and every scan and both queues are run by the scan engine on a simulated bench (a dictionary of values behind the real artificial channel and Shift Compensation logic, with the waits removed).
- Proves: `tests/lab_test/` is exactly what `tests/lab_test/make_files.py` writes; the device list loads without a bad entry and is saved unchanged; every ticked channel exists on its driver and every control has a scan range; every channel a scan or manual set names is offered by the test devices and presets; every written value is inside its range; a scan window loads each file with its plots; on the simulated bench each scan gives the data that `tests/lab_test/README.md` tells the operator to expect (gate gradients, `A+B,C` order, n and E on the gates, the 13 point diamond of the corner map, the 0.1 V shift of the compensated map), nothing is written past a scan range, and every output ends at 0.
- Does not prove: anything about the real instruments, timing, or the lab PC. That is what the lab PC scan test itself is for (below).

### Mock-device tests

```powershell
python -B -m unittest discover -s devices/mockDevice/tests -p "test_*.py" -v
python -B -m unittest discover -s devices/sim_device/tests -p "test_*.py" -v
```

- Hardware: none; `mockDevice` and `sim_device` use the in-process simulator in `devices/sim_device/simulator.py` and set Qt offscreen.
- Typical runtime: seconds.
- Writes: no intentional measurement output.
- Proves: covered simulator, logic, widget, deterministic faults, range rejection, ramp stop, and lifecycle behavior. For `sim_device`: the declaration, the driver (same readings as the shared simulator for the same seed; the extras draw no random numbers), the device behind a real `Runner` (limits, ramps and cancel, the force stop's safe value, disconnect and shutdown leaving the outputs untouched, faults, `wait_stable`, reset) and, offscreen, the default-registry panel, its scan channels (the mock's plus extras) and teardown.

The commands are canonical, but successful execution requires the maintained environment. A plain Python 3.12 interpreter missing PyQt6, NumPy, or other declared dependencies can fail during test import; that is an environment failure, not product evidence.

## Additional focused checks

The scalar scan and persistence contracts have dedicated hardware-independent
characterization suites:

```powershell
python -B -m unittest -v tests.test_scan_regression tests.test_scan_persistence tests.test_scan_file_info
```

`tests.test_scan_file_info` covers `format_version` and `software`: the
release-manifest, git (loose ref, `packed-refs`, detached HEAD, worktree) and
unknown cases from fake files, the stamp order, legacy files without the
fields, and refusal of a newer version. The persistence, boundary, setting-file
and queue-file suites check that each writer stamps its file.

`tests.test_scan_recipe` covers the smaller recipes (`format_version` 3): the
points of every lab test recipe and of three recipes written before the change
(`tests/fixtures/recipes_before_format_3/`) are identical after Load and Save
setting, sweeps whose values disagree are corrected and named, and a finished
data file keeps its keys and lists.

They cover nested scalar shape/dtype/order, grouped reads and writes, averaged
getters, signal metadata, pause/resume/stop, queue order, the hourly autosave
trigger, empty and populated JSON round trips, `NaN` encoding, fields and level
ordering, comments/logs, collision naming, serial discovery, canonical
`autosave.json` replacement, disabled backup behavior, and intercepted
PowerPoint/COM/`Z:\` paths. All files are confined to an OS temporary directory.

The missing scan-limit warning has its own suite (fake catalogs, no device):

```powershell
python -B -m unittest -v tests.test_scan_limit_warning
```

It covers which written channels are listed (device channels only, once each, in
order), that artificial and compensated channels name the channels behind them,
the skipped unknown channels, that getters are not checked, the log line, and that a failing check
never blocks a scan start. `tests.test_scan_boundaries` checks that the line is
in the scan log before device preparation runs.

Array getters and the Andor port have their own offscreen suites:

```powershell
python -B -m unittest -v tests.test_array_getters tests.test_andor_device tests.test_scan_planner_skill
```

`test_array_getters` covers the `ARRAY_GETTERS` declaration, shape checks,
fixed-level sync (add, keep, rebuild, remove, offline device, renumbering of
averages and plot tokens), engine block reads with the mock `spectrum` and
`frame` getters (including a level average of a frame), the time-estimate point
count, the size limit, and the Scan window (pick, remove, plots, compact JSON
round trip). `test_andor_device` runs the Andor logic and widget against a fake
pylablib. `test_scan_planner_skill` checks the planner's fixed-level output by
loading it in a Scan window. The Andor bench checklist is in
`devices/andor/README.md`.

Several artificial channels (phase 2 U4):

```powershell
python -B -m unittest -v tests.test_artificial_channel_set
```

It checks the list (new, copy, rename, delete, unique names, a refused change
undone), an old preset as one linear entry, two entries in one scan with their
own limits and refusals, the scan file record, the warning for a shared output,
and the window offscreen. Not proven: the look of the window on Windows.

The polar artificial channel (phase 2 U5):

```powershell
python -B -m unittest -v tests.test_polar_channel
```

It checks positions at 0, 90 and tilted angles, the refused settings, points
outside the limits as NaN, the scan file record, and the page offscreen. Not
proven: any real motion.

The center of an artificial channel, and its window (phase 2 U8):

```powershell
python -B -m unittest -v tests.test_artificial_center devices.auto_position.tests.test_position
```

It checks for both types that another center keeps the map, that a run sets the
center of the chosen channel only and what happens to the values set before it,
the refused choices, three lines with a run before each one through the real
scan engine, a run in the same scan point, and the count of refused points. One
case runs the real autoposition code over the real router on a calculated spot.
The coordinate lines of the plot are compared with the channel; the page is
checked offscreen (edits, a new center during edits, cursor values, a click).
The device tests check that a good and a fallback run both set the center.
Not proven: the look of the window on Windows, and any real motion.

The getter popup of the scan window (phase 2 U6):

```powershell
python -B -m unittest -v tests.test_getter_popup
```

It clicks the real popup offscreen: tick order, Clear all, averages, missing
channels, array getters (blocked with the reason, added, removed), the popup of
a fixed level, and that the other plots keep their channels when a getter is
removed. Not proven: the look and the place of the popup on Windows.

The offline scan editor is checked against ZMeter's own code:

```powershell
python -B -m unittest -v tests.test_scan_editor
```

It runs the `zmeter-core` script block of
`skills/zmeter-scan-editor/zmeter_scan_editor.html` in Qt's JavaScript engine
(`PyQt6.QtQml`) and compares linear edits, value lists, setting arrays, fixed
levels, plot choices, channel and level checks, point totals and file names with
the `core/` code they copy. Every scan and queue in `tests/lab_test` is exported
by the editor and loaded back with ZMeter's loaders and the Scan window. The
page's buttons and dialogs need a browser and are not covered.

- Parse changed `.ui` files with a hardware-independent XML parser or load only the affected widget offscreen with simulated dependencies.
- For persistence changes, save to a temporary directory, reload, compare schema/data including `NaN`, verify duplicate naming, and test partial-write/failure reporting.
- For threading changes, use deterministic barriers/events and bounded waits; never rely on long sleeps or real transport timing.
- For optional-device imports, test in a process where the vendor dependency is absent and ensure unrelated mock-only startup remains usable.
- Prefer deterministic seeds for simulated noise/fault behavior.
- Shared-runtime tests must inject fake manager/load functions. They must not
  instantiate a real PyVISA manager, import `clr`, call `AddReference`, load a
  vendor DLL, or enumerate hardware. Run the shared-runtime, migrated VISA,
  K10CR1, BBD30X, and Four9 fake suites before broader core/mock regressions.

Phase 1 registry coverage is in `tests.test_phase1_device_registrations` and
`tests.test_ni6423_registration`. It verifies exact IDs and schemas, fresh-
process lazy imports, shared-runtime constructor mapping, official SR830 path,
startup-only policy, exact best-effort startup argument mapping, generic-address
translation for NI device names, forbidden NI task creation, and exact NI6423 dynamic
channels. `tests.test_best_effort_startup` covers ordered construction skipping,
all-failed empty sessions, startup-result states, one-shot/owner-thread rules,
pending-request teardown, launcher stage order, and the sanitized read-only
Main Window System Log. Its focused coverage verifies timestamp/severity
formatting, enabled-device order, disabled-device totals, identifier
sanitization, bottom-of-window placement, read-only/auto-scroll/500-line
presentation, message normalization, scan-range summary routing, and stderr
fallback before a Main Window exists. `tests.test_mainwindow_shutdown` also
proves that a denied scan write remains local to the Scan Range log. Run these before the family
fake suites.

Phase 2 registry coverage is in `tests.test_phase2_device_registrations`. It
verifies the four registered schemas/configuration defaults, fresh-process laziness,
Montana2 address mapping, asynchronous panel-worker connection paths,
lifecycle hooks, startup-only policy, and visible rejection of the remaining
deferred IDs. `tests.test_phase2_driver_behavior` intercepts every vendor/native
boundary while checking OptiCool lazy-load retry and TLPM first-resource,
failure, stop, join, and disconnect behavior. `tests.test_opticool_stable_waits`
checks the OptiCool field and temperature waits against a simulated cryostat
with a delayed status. Run these with the existing Four9
fake suite; none of these selectors opens a laboratory connection or DLL.

## Documentation-only validation

For documentation consolidation or path changes:

- check every non-archive relative Markdown link and the active archive indexes;
- search active documents for retired filenames, stale package paths, superseded
  UI terms, and outdated readiness claims;
- compare `documents/device_status.md` with lazy registry metadata
  without constructing a device or importing a vendor package;
- run the focused configuration/registry suites when registration or startup
  claims are edited; and
- run `git diff --check`, inspect the complete changed-file list, and confirm no
  unexpected generated artifacts, code, schema, or lab data entered the
  documentation change.

Archived implementation evidence is not required to retain working relative
links to its former location. Its archive index and all current replacement
links must remain valid.

## User-executed hardware tests

When hardware evidence is required, provide:

1. exact instrument model, interface, address, firmware/driver assumptions, and safe initial state;
2. exact command or GUI procedure;
3. permitted units, range, ramp rate, timeout, and abort action;
4. expected observations and pass/fail criteria;
5. cleanup/disconnect and final safe-state checks;
6. output/logs the user should return for review.

Label it **User-executed hardware test**. The agent must not run it, even after a general request to test or verify.

### Lab PC scan test

`tests/lab_test/README.md` is the standing user-executed hardware test for a new version: about 10 minutes on the lab PC with the sample disconnected, two Keithley 24xx, one SR860, one SR830, one K10CR1 and one NI DAQ. The operator loads the test device list, the artificial channel preset, two scans and one queue from `tests/lab_test/`; it passes when everything finishes without an error, the plots look as its table says and the watchdog log is clean. The gates stay within 0.1 V, the DAQ outputs within 1 V and the waveplate within 2 degrees, enforced as scan ranges of the test device list. An agent never runs it.

## Reporting

Record the exact command, interpreter/environment, result, evidence level, and any files created. For checks not run, give the concrete reason. Never report a skipped, blocked, or unrun check as passing.
