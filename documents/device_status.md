# Device Registration and Readiness Status

This document is the current repository-wide readiness index. Source and tests
remain authoritative for behavior; connection details, channels, limits, and
device-specific bench procedures belong in each device README. Registration is
not hardware approval.

## Maintained registry

All real registrations are lazy, startup-only, and disabled from runtime
mutation. Startup connection is best-effort: a failure does not prevent the
Main Window or later devices from loading. `Pending` means an existing device
worker accepted the request and the device panel remains authoritative for its
final result.

| Driver ID | Package | Startup connection | Evidence and readiness | Primary future improvement |
| --- | --- | --- | --- | --- |
| `mock_device` | [mockDevice](../devices/mockDevice/README.md) | Confirmed synchronous simulator | Unit, simulation, offscreen GUI; user reports successful manual mock operation | Add an operator device-management UI only if a maintained workflow requires it |
| `ni6423` | [ni6423](../devices/ni6423/README.md) | Best-effort synchronous | Stub/fake registration and scan-lifecycle coverage; hardware pending | Configurable routing, fake NI backend, and bench lifecycle evidence |
| `nidaq` | [nidaq](../devices/nidaq/README.md) | Best-effort synchronous | Legacy fake plus scan-lifecycle coverage; hardware pending | Migrate from PyDAQmx to NI-DAQmx and prove task rollback on hardware |
| `pem100` | [pem100](../devices/pem100/README.md) | Best-effort synchronous | Fake VISA coverage; hardware pending | Fault matrix, explicit state reporting, bounded cleanup, busy probe |
| `sp150` | [sp150](../devices/sp150/README.md) | Best-effort synchronous | Fake VISA coverage; hardware pending | Fault matrix, interruption reporting, bounded cleanup, busy probe |
| `hp34401a` | [hp34401a](../devices/hp34401a/README.md) | Best-effort synchronous | Fake/shared-runtime and scan-lifecycle coverage; hardware pending | Prove failed-close cleanup and lifecycle timeouts on hardware |
| `keithley24xx` | [keithley24xx](../devices/keithley24xx/README.md) | Asynchronous pending | Fake/shared-runtime coverage; hardware pending | Bounded ramp/teardown, complete busy reporting, partial-connect faults |
| `sr860` | [sr860](../devices/sr860/README.md) | Best-effort synchronous | Fake/shared-runtime and scan-lifecycle coverage; hardware pending | Restrict reviewed numeric scan filters and validate lifecycle faults on hardware |
| `mfli` | [mfli](../devices/mfli/README.md) | Asynchronous pending | User reports standalone hardware success; fake scan/lifecycle and offscreen integration coverage; integrated hardware scan pending | Complete user-executed integrated scan, abort, and shutdown acceptance |
| `sr830` | [sr830](../devices/sr830/README.md) | Best-effort synchronous | Maintained former v2 implementation; fake/shared-runtime and scan-lifecycle coverage; hardware pending | Restrict reviewed numeric scan filters and validate lifecycle faults on hardware |
| `keithley2450` | [keithley2450](../devices/keithley2450/README.md) | Pending (declarative device, ADR 004; the panel shows the result) | Fake instrument, offscreen GUI; lab diagnostics 2026-12-18; lab test passed (reported by the user, 2026-12-22) | Keithley 2450 only, native SCPI command set; one READ? per point; connect sets limits and a fixed 1 uA current range and turns the output on; keeps output on disconnect |
| `sim_device` | [sim_device](../devices/sim_device/README.md) | Pending (declarative device, ADR 004; the panel shows the result) | Unit, simulation, offscreen GUI | Replaces `mock_device` at the end of v2 phase 5 |
| `demo_device` | [demoDevice (archived)](../archive/legacy-devices/demoDevice/README.md) | Archived; registered as an unavailable driver | None; code moved to `archive/legacy-devices/` | Remove the workbook row; the registry entry is removed at the end of v2 phase 5 (ADR 003). Use `mock_device` for new integration work |
| `bbd30x` | [BBD30X](../devices/BBD30X/README.md) | Asynchronous pending | Fake Kinesis coverage; hardware pending | Complete motion busy/timeout/partial-connect and interrupted-position evidence |
| `k10cr1` | [k10cr1](../devices/k10cr1/README.md) | Asynchronous pending | Fake Kinesis coverage; hardware pending | Implement a bounded real force-stop path and software motion limits |
| `four9` | [four9](../devices/four9/README.md) | Asynchronous pending | Loopback/fake TCP coverage; environment bench pending | Connection-loss/shutdown races and installation/service manifest |
| `montana2` | [montana2](../devices/montana2/README.md) | Asynchronous pending | Intercepted registration behavior; no production REST fake; bench pending | REST timeouts, explicit signals/limits, proven shutdown, configurable remaining endpoint assumptions |
| `opticool` | [opticool](../devices/opticool/README.md) | Asynchronous pending and retryable | Intercepted vendor boundary; bench pending | Configurable DLL location, hard limits, bounded stability/termination, fake .NET backend |
| `tlpm` | [tlpm](../devices/tlpm/readme.md) | Asynchronous pending and retryable | Intercepted native boundary and scan-lifecycle coverage; bench pending | Explicit resource selection, bounded native calls, reviewed scan channels, production fake backend |
| `attodry` | [attodry](../devices/attodry/README.md) | Asynchronous pending | Injected vendor API and offscreen tests; bench pending | Verify exact controller, magnet limits, stable waits and shutdown with operator |
| `mc2000b` | [mc2000b](../devices/mc2000b/README.md) | Asynchronous pending | Fake serial/offscreen tests; basic operation reported by user | Commission native inner/outer modes, state and scan lifecycle on actual wheel |
| `spectraphysicsx3_laser` | [InSight X3](../devices/spectraphysicsx3_laser/README.md) | Asynchronous pending | Fake serial/offscreen tests; basic operation reported by user | Review open-shutter tuning, stabilization, interlocks and unchanged close state |
| `arduino_steppers` | [arduino_steppers](../devices/arduino_steppers/README.md) | Asynchronous pending | Fake protocol/offscreen and host-compiled sketch tests | Arduino IDE build/upload, pin wiring, travel/calibration and missed-step acceptance |
| `breakout_4x8` | [breakout_4x8](../devices/breakout_4x8/README.md) | Asynchronous pending | Fake protocol/offscreen and host-compiled sketch tests | Protocol-3 sketch upload, relay switching and continuity check |
| `auto_focus` | [auto_focus](../devices/auto_focus/README.md) | Explicit routed Z selection | Synthetic source/actuator, persistence and offscreen tests | Setup-specific focus signal, backlash, native/distance units and limits |
| `andor` | [andor](../devices/andor/README.md) | Bounded synchronous (camera required, spectrograph optional) | Ported from the bench-tested Mfork package; fake-pylablib logic/widget/registration tests; integrated hardware scan pending | Bench-test snap/abort, nm calibration and cooler-preserving connect in this repository |
| `auto_position` | [auto_position](../devices/auto_position/README.md) | Explicit reference/router readiness | Synthetic translations, persistence, nested scans and offscreen tests | Verify axis polarity, unique features and accepted shift/quality bounds on setup |

ZMeter starts in the Device Manager with the machine's `config/device_config.json`
(not tracked; ADR 005). The tracked [device_config.xlsx](../device_config.xlsx)
is the old start's workbook and the first start's import source. For first
commissioning, keep exactly one real device in the Device Manager's list;
nothing connects until Connect is clicked.

## Ongoing, unregistered packages

| Package | Current availability | Blocking work before registration |
| --- | --- | --- |
| [ANC300](../archive/legacy-devices/ANC300/README.md) | Source fragment archived under `archive/legacy-devices/`; not an importable ZMeter device | Build widget/logic/hardware package, explicit transport/axes/units/limits/channels, bounded lifecycle, and simulator |

Selecting an unregistered ID must continue to produce a visible configuration
validation error rather than constructing an uncertain integration.

## Commissioning and promotion

Follow [hardware_safety.md](hardware_safety.md) and the target device README.
Hardware evidence applies only to the exact commit, workbook hash, interpreter,
vendor runtime, model, wiring, limits, operation, and final state observed.
