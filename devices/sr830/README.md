# Stanford Research Systems SR830

## Purpose and status

This is the sole official SR830 integration and stable registry driver `sr830`,
at the canonical `devices/sr830` path after removal of the legacy direct-PyVISA
implementation. It uses the shared `VisaRuntime` while retaining its
widget/logic/hardware protocol behavior, identity checking, logging, and monitor
coordination. Shared-session lifecycle and offscreen construction have fake
coverage; bench validation remains pending.

The registration requires connection field `address`. Keep `connect_on_start=false` for first commissioning and use explicit numeric scan filters.

The widget lists nothing by itself: the address dropdown shows the address set for the device, and the VISA list is filled only when the operator clicks **Refresh VISA** (changed 2026-12-23). The listing runs in a worker thread, populates a width-adjusted address dropdown, and never opens an instrument session; a failed or timed-out listing shows one sentence under the button. Disconnect closes only its session lease.

## Current scan discovery

The `.logic` object exposes getter signatures for:

- measurements: `X`, `Y`, `R`, `Theta`, `aux_1`, and `aux_2`;
- configuration/readback: `frequency`, `amplitude`, `phase`, `time_constant`, `sensitivity`, reference/input/filter/reserve settings;
- status: `unlocked`, `input_overload`, `time_constant_overload`, and `output_overload`;
- `get_all`, which refreshes values but does not return a measurement.

It exposes no scan setters because its logic-layer `set_*` methods take no value argument. Filter `get_all` and any string-valued configuration getters from measurement scans.

## Setup and units

- Python: PyQt6, PyVISA, NumPy, and pyqtgraph;
- system: compatible VISA backend/interface driver;
- configuration: explicit VISA resource and reviewed input/reference/sensitivity/time-constant/filter/auxiliary settings.

Connection requires a nonempty `*IDN?` response containing `SR830`. VISA timeout is 1000 ms. Frequency is in hertz, sine amplitude and voltage-mode X/Y/R/aux values are in volts, and phase/`Theta` are in degrees.

## Lifecycle and safety

`stop_scan` records monitor intent once, closes UI-job admission, stops the Qt timer on its owner thread, and waits off the GUI thread for at most 2 seconds. Repeated preparation cannot overwrite the saved state. `start_scan` resumes only a previously active monitor. `force_stop` promptly stops future polling and requests interruption without disconnecting, waiting on the GUI thread, or undoing instrument settings or auxiliary outputs. An in-flight VISA call remains bounded by the configured VISA timeout.

Agents must not enumerate VISA resources, connect, configure, read, write, reset, or disconnect the SR830. Before production use, the user must verify channel filters, timeout/error recovery, aux-output limits, and final instrument state in a **User-executed hardware test**. See [hardware_safety.md](../../documents/hardware_safety.md).

## Validation

Hardware-independent syntax check: `python -B -m py_compile devices/sr830/sr830_hardware.py devices/sr830/sr830_logic.py devices/sr830/sr830_main.py`.

**User-executed hardware test:** use a disconnected/dummy signal path; connect to the explicit VISA address and confirm SR830 identity; record current settings; read X/Y/R/Theta and status; pause/resume monitoring via scan lifecycle calls; set only a user-approved low sine amplitude and 0 V auxiliary output; simulate a VISA timeout; terminate; and confirm monitoring stops and the session closes without altering unrelated settings.
