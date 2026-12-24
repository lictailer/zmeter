# Known Issues and Future Work

This file lists confirmed incomplete or deliberately partial behavior. It is
not a bug dump or speculative roadmap. Code, tests, and device-local READMEs
remain authoritative; close an item only with the validation named here.

## Devices are not removed or renamed after Enter ZMeter

- **Current behavior:** After Enter ZMeter a device can be added, and the
  "Use in scans" ticks and scan ranges can change, while no scan and no queue
  runs. A device cannot be removed, renamed or given a new address (ADR 005,
  by design). Device panels still provide their own connect and disconnect
  controls.
- **Impact:** Removing or renaming a device needs a restart. Editing
  `config/device_config.json` during a session has no effect.
- **Safe workaround:** Disconnect a device that is not needed any more. To
  remove it, close ZMeter, start it again and edit the list in the Device
  Manager.
- **Future fix:** None planned; it is a settled decision.
- **Validation:** The Device Manager tests and the lab check named in the
  phase 2 plan.

## Real-device support is registered but not commissioned

- **Current behavior:** Phase 1 and admitted Phase 2 real drivers are lazy and
  startup-only. The lab's device list and addresses are in its
  `config/device_config.json` (imported from the root workbook on a first start).
- **Impact:** Automated evidence proves configuration, laziness, adapters, and
  simulated behavior, not compatibility with a particular installation.
- **Safe workaround:** Commission one device at a time (one device in the
  Device Manager, connected by hand) using [hardware_safety.md](hardware_safety.md).
- **Future fix:** Record exact installation-specific bench results and address
  the driver-family backlog in [device_status.md](device_status.md).
- **Validation:** Exact commit/device config/environment/runtime/model/limits, safe
  operation, cleanup, application close, and independently verified final state.

## Ongoing device packages are not production integrations

- **Current behavior:** ANC300 is an unregistered source fragment, archived under
  `archive/legacy-devices/`. Legacy autofocus XZ is archived, not a selectable device. Maintained `auto_focus` and
  `auto_position` now have startup-only registrations, with separate bench gates.
- **Impact:** They cannot be selected by a validated workbook and are not claimed
  safe for normal ZMeter startup or shutdown.
- **Safe workaround:** Do not add ad hoc registry entries or import them from
  core/startup code.
- **Future fix:** Complete the ownership, explicit-resource, threading, limits,
  stop, cleanup, dependency, and simulator work listed in
  [device_status.md](device_status.md).
- **Validation:** Package-specific unit/fake/offscreen tests followed by a
  reviewed user-executed bench procedure.

## Driver hardening remains family-specific

- **Current behavior:** NI, VISA, Thorlabs, Four9, Montana2, OptiCool, and TLPM
  preserve established normal-condition behavior with documented limitations.
- **Impact:** Timeout, partial-connect, connection-loss, interruption, and final
  cleanup behavior is not uniformly proven across every driver.
- **Safe workaround:** Commission each driver individually,
  use established device limits, and inspect final physical/session state after
  any error.
- **Future fix:** Implement the per-driver actions in
  [device_status.md](device_status.md), without broad compatibility shims.
- **Validation:** Fault matrices with fakes plus installation-specific hardware
  evidence; simulated success does not certify hardware.

## Shutdown deadline is cooperative for an executing GUI callback

- **Current behavior:** Shutdown seals new work and waits for scan/queue workers
  and deferred output finalization, but cannot preempt a synchronous GUI
  callback already executing.
- **Impact:** A slow save/export/dialog callback can exceed the nominal shutdown
  deadline. ZMeter detects the delay before device/runtime teardown rather than
  closing resources underneath active work.
- **Safe workaround:** Allow the callback to finish; do not force-kill the
  process while hardware or output state is uncertain.
- **Future fix:** Split long GUI finalization into bounded stages or an approved
  worker design while preserving Qt ownership and persistence ordering.
- **Validation:** Deterministic slow-finalizer shutdown/retry tests and isolated
  persistence round trips.

## VISA construction test has an intermittent timing race

- **Current behavior:** Since 2026-12-23 legacy VISA widgets list only when
  Refresh VISA is pressed; the offscreen construction test presses it and
  waits for the worker. Before that change (automatic listing on the next
  event-loop turn) the test intermittently stalled or missed a UI-ready
  transition, then passed in isolation and full reruns. Whether the race is
  gone with the explicit listing has not been established.
- **Impact:** This is a test-stability limitation; no confirmed runtime hardware
  defect is attributed to it.
- **Safe workaround:** Run the exact test in isolation after a timeout and
  report both results; never weaken the no-automatic-listing contract to hide it.
- **Future fix:** Replace timing-sensitive readiness observation with an
  explicit deterministic worker/UI acknowledgement.
- **Validation:** Repeated bounded offscreen runs with a fake VISA manager and
  zero resource opens during construction.

## PowerPoint/COM output lacks current integration evidence

- **Current behavior:** Automated persistence tests intercept presentation and
  COM boundaries and prove they are not reached accidentally.
- **Impact:** They do not prove Office installation, presentation mutation, or
  COM cleanup on a target workstation.
- **Safe workaround:** Treat JSON as the primary recovery artifact until output
  is confirmed; use a disposable presentation for validation.
- **Future fix:** Add a user-executed Windows smoke procedure and record Office
  version, file, result, and cleanup.
- **Validation:** Disposable non-lab presentation, expected slide update,
  process/handle cleanup, and unchanged JSON output.

## Backup availability still includes a `Z:\` gate

- **Current behavior:** Backup configuration and a retained `Z:\` availability
  check jointly control copy behavior.
- **Impact:** A valid non-`Z:` backup destination may not behave as a fully
  general backup policy, and a local JSON save does not prove backup success.
- **Safe workaround:** Verify the configured destination and copied file; retain
  local JSON as the primary recovery artifact.
- **Future fix:** Replace the legacy drive gate with destination-specific
  validation and explicit copy status after a compatibility decision.
- **Validation:** Temporary local destinations, unavailable destination,
  collision/failure recovery, and user confirmation on the lab mapping.

## Two compatibility behaviors are intentionally deferred

- **Current behavior:** Syntactically valid unknown configured channel names
  are silently omitted from exposed allowlists. (The other deferred behavior,
  automatic VISA discovery by enabled VISA widgets, ended on 2026-12-23: the
  widgets list only when Refresh VISA is pressed.)
- **Impact:** A channel typo may produce an absent channel instead of profile
  failure.
- **Safe workaround:** Use disabled entries for dependency-safe configuration,
  inspect device panels/catalogs, and validate local channel names manually.
- **Future fix:** Treat strict/warning channel validation as a separate
  approved migration with operator guidance.
- **Validation:** Device/UI compatibility tests and migration tests for existing
  workbooks.

## Array getters: limits of the first version

- **Current behavior:** Array getters (spectra, frames) are supported through
  fixed levels (see [scan_engine.md](scan_engine.md#array-getters)), with at
  most 2 axes, only on the innermost user level, and one shared shape per scan.
- **Impact:** A 3-D getter (for example kinetic series of frames) is refused
  at declaration. A spectrum and an image cannot be recorded in one scan.
  Files grow with points x pixels; a 201 x 201 map of 1024-pixel spectra is
  about 41 million values (several hundred MB of JSON). The check refuses more
  than 100 million values per getter.
- **Safe workaround:** Split large maps into several scans; use a level average
  of the array for a scalar summary; record spectra and images in separate scans.
- **Future fix:** Raise `MAX_ARRAY_DIMS` together with a plot for higher
  dimensions; consider a binary sidecar if JSON size becomes a problem.
- **Validation:** `tests/test_array_getters.py` (spec, sync, engine, plots, Scan
  UI round trip) and `tests/test_andor_device.py`; hardware checks in
  `devices/andor/README.md`.
