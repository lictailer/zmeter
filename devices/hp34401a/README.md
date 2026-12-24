# HP 34401A Digital Multimeter

## Purpose and status

This package controls an HP 34401A-compatible digital multimeter through the shared `VisaRuntime` and exposes DC-voltage acquisition to ZMeter. The implementation has fake shared-session lifecycle and offscreen widget-construction coverage, but no recorded hardware validation.

It is registered under driver ID `hp34401a` with required connection field `address`. Keep `connect_on_start=false` for first commissioning. Cleanup after a VISA close failure still requires operator verification.

The widget lists nothing by itself: the address dropdown shows the address set for the device, and the VISA list is filled only when the operator clicks **Refresh VISA** (changed 2026-12-23). The listing runs in a worker thread, populates a width-adjusted address dropdown, and never opens an instrument session; a failed or timed-out listing shows one sentence under the button. Connection owns one exclusive session lease; disconnect does not close other devices or the shared manager.

## Scan channels

Current `.logic` discovery exposes `get_dc_voltage`, `get_idn`, and `get_all`. Only `get_dc_voltage()` is a normal numeric measurement channel in volts. `get_idn()` returns text and `get_all()` returns no measurement value; filter them from a production profile.

NPLC and display controls are UI jobs named `read_NPLC`, `write_NPLC`, and `write_display_on`, so they are not scan-visible under the exact `get_*`/`set_*(value)` contract. The hardware accepts NPLC values `0.02`, `0.2`, `1`, `10`, and `100`.

## Setup

- Python: PyQt6, PyVISA, NumPy, and pyqtgraph;
- system: a compatible VISA backend and the instrument interface driver;
- configuration: an explicit VISA resource string in the lab startup profile.

The widget starts a 50 ms monitor timer but only schedules reads while connected and idle. Verify the intended measurement rate and NPLC together; the communication timeout and integration period must remain coherent.

## Lifecycle and safety

The registered scan lifecycle preserves the prior 50 ms monitor state, closes UI-job admission, and stops/restores the Qt timer on its owner thread. `stop_scan()` waits off the GUI thread for at most 6 seconds, covering the current 5-second VISA timeout; an incomplete `get_all` fails preparation. `force_stop()` requests cancellation without disconnecting or changing NPLC/display state. Termination continues to call the logic disconnect path.

Review identity, error queue handling, NPLC, display state, timeout behavior, and disconnect after partial connection before enabling it. Agents must not enumerate VISA resources, connect, configure, read, or disconnect this instrument. See [hardware_safety.md](../../documents/hardware_safety.md).

## Validation

Hardware-independent syntax check: `python -B -m py_compile devices/hp34401a/hp34401a_hardware.py devices/hp34401a/hp34401a_logic.py devices/hp34401a/hp34401a_main.py`. This does not import the driver or validate an instrument.

**User-executed hardware test:** with the DMM disconnected from sensitive samples, select the reviewed VISA address; connect and confirm the HP 34401A identity; read a known safe DC reference at each intended NPLC; verify timeout/error reporting by removing the reference rather than the interface; stop monitoring; disconnect; and confirm the UI and VISA session are closed. The user reviews and performs every step.
