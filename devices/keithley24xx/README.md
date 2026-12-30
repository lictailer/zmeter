# Keithley 24xx SourceMeter

## Purpose and status

This package controls a Keithley 24xx-family source-measure unit through the shared `VisaRuntime`. It supports voltage or current sourcing, voltage or current sensing, a software voltage ramp, configurable measurement integration (NPLC), and live UI reads. Closing the connection leaves the output as it is. Shared-session lifecycle and offscreen construction have fake coverage; model-by-model hardware validation remains pending.

It is registered under driver ID `keithley24xx` with required connection field
`address`. Connect in the Device Manager schedules the asynchronous panel connection
and reports pending without waiting for completion. The panel remains
authoritative for the final result and manual retry.

The widget lists nothing by itself: the address dropdown shows the address set for the device, and the VISA list is filled only when the operator clicks **Refresh VISA** (changed 2026-12-23). The listing runs in a worker thread, populates a width-adjusted address dropdown, and never opens an instrument session; a failed or timed-out listing shows one sentence under the button. Disconnect closes only this device's session; the manager closes at provider shutdown.

## Scan channels

Current `.logic` discovery exposes:

- setters: `set_direct_source_voltage`, `set_ramp_source_voltage`, `set_source_current`;
- getters: `get_voltage`, `get_current`.

Units are volts and amperes. A setter silently returns without action when the source mode does not match, so the user must establish and verify source mode before a scan. Getter calls change the sensing function before reading.

## Ramp and compliance behavior

The default software voltage ramp is 1 V/s with 100 steps/s. Both are settings of the panel, saved per device name in `config/settings.json`; the rate cannot be 0. `force_stop` is checked between steps and preserves the last commanded voltage. When the present voltage cannot be read, the ramp writes nothing and reports an error; a scan ends there.

**Current compliance** (default `1e-5` A) and **Voltage compliance** (default 200 V) are settings of the panel, saved the same way. They are sent at connect, after a reset and after a change of the source function (each time before ZMeter turns the output on), and at once when they are changed; not at each reading. A compliance changed on the front panel therefore stays until the next of these. The defaults are code defaults, not experiment-approved protection values. The hardware layer does not enforce explicit source limits; configure matching device limits and scan ranges before use.

## Measurement integration (NPLC)

The panel provides one **Integration** value from 0.01 to 10 NPLC and applies it to both voltage and current measurements. The 2400 treats NPLC globally; the 2450 can retain separate values by measurement function, so programming both functions keeps switching behavior consistent. The panel reads the two settings on connection and reads them back after each change. If they differ, both values are displayed.

NPLC is normalized to the power-line period: 1 NPLC is approximately 16.7 ms at 60 Hz or 20 ms at 50 Hz, excluding ranging, source delay, transfer, and other measurement overhead. Higher values generally improve line-frequency noise rejection but make every reading—and therefore scans—slower. This is a session setting and is not persisted in ZMeter configuration or scan files.

The driver uses SCPI commands. A 2450 must be configured for its SCPI command set (including the supported 2400-compatible SCPI mode), not TSP-only operation.

## Setup and lifecycle

- Python: PyQt6, PyVISA, NumPy, pyqtgraph;
- system: a compatible VISA backend and the correct interface driver;
- configuration: exact model, VISA address, source mode, sense mode, compliance, ramp rate, update rate, and safe output range.

Connect to an instrument that is a voltage source with its output on sends the compliance and selects current sense; the output is not switched and keeps its voltage. Any other instrument is switched to voltage source, and its output is turned on. `terminate_dev` requests ramp stop, waits up to two seconds, and closes the hardware; close clears the status and leaves the output on at its value (owner's rule: a disconnect never moves an output), so switch the output off on the instrument or with a ramp to 0 V before you change the wiring. The panel works during a scan, except Close, which is refused while a scan uses the instrument. The panel and the scan take turns: a sense function and its reading are one step, one ramp runs at a time, and a stop ends the ramp in progress and the ones waiting for it.

Agents must not enumerate VISA resources, connect, enable output, source, ramp, read, reset, or disconnect the SMU. See [hardware_safety.md](../../documents/hardware_safety.md). Hardware validation is a **User-executed hardware test** only.

## Validation

Hardware-independent syntax check: `python -B -m py_compile devices/keithley24xx/keithley24xx_hardware.py devices/keithley24xx/keithley24xx_logic.py devices/keithley24xx/keithley24xx_main.py`.

**User-executed hardware test:** isolate the SMU from the experiment and attach a suitable dummy load; set reviewed compliance and source limits on the instrument; connect to the explicit VISA address; verify the displayed NPLC readback; set 0.01, 1, and 10 NPLC and confirm each front-panel value/readback; command 0 V; ramp only to a user-approved low target; request stop during a second ramp and record the last actual value; test one bounded current-source/readback case; ramp to another low target; press Close and Connect, and verify with an independent meter that the output keeps its value the whole time; ramp to 0 V and switch the output off on the instrument. Do not use the scan engine until this sequence passes.
