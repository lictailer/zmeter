# Hardware Safety

## Agent execution boundary

All real-instrument operation and testing is reviewed and performed directly by the user. Coding agents may write hardware-facing code and exact test procedures, but must never execute any command or test that could discover, connect to, configure, home, ramp, move, source, trigger, read/write, disconnect, reset, or otherwise affect laboratory hardware. General requests to test, verify, or run tests do not cross this boundary.

Agents may execute only confirmed hardware-independent compilation, unit tests, mocks, simulations, and offscreen GUI tests. Any real-instrument procedure must be labeled **User-executed hardware test**.

The only exception is the test-PC bench test described in the last subsection of this section; without every one of its conditions the ban applies.

### Instrument search (Device Manager)

**Search** in the Device Manager ([ADR 005](decisions/005-device-setup-and-json-config.md), decision 4) is an operator action: it runs only when the operator clicks the button. It only lists: VISA resources through the shared VISA runtime, COM ports from pyserial's port list, Kinesis serials and NI-DAQmx devices. It opens no instrument session and no COM port (opening a COM port resets an Arduino), sends no command (no `*IDN?`) and writes no instrument setting. Nothing searches by itself. The identity of an instrument is checked at Connect.

Agents test the search, the listing and the identity check only against fake VISA, serial, Kinesis and NI listings and fake drivers. An agent never clicks Search, never runs the search code against a real VISA, serial, Kinesis or NI-DAQmx library, and never connects a device from the Device Manager to a real instrument. The first real search is part of the user's lab check.

### Agent bench tests on the test PC

This is the only exception to the boundary above. The default stays forbidden unless every condition below is met.

**Scope**

- Only the designated test PC; never a lab measurement PC.
- Only Keithley 24xx, SR860, and nidaq.
- No sample is connected. Outputs are open, or connected to a dummy load or loopback that the user wired and stated in the authorization.

**Authorization**

- Per session. The user's message names the devices, addresses, test scripts to run, and the wiring state. "Test this" and "verify this" are not authorization.
- An authorization covers only that session and only those scripts.

**How tests run**

- Only committed scripts that the user has reviewed, in `tests/bench/` with file names `bench_*.py`. The standard `test_*.py` discovery never runs them.
- A skip gate requires the environment variable `ZMETER_BENCH=1` and an allowlist file on the test PC, outside the repository, that lists the allowed instrument addresses and per-channel test limits. Tests never touch instruments on other computers.
- Test limits are stricter than device limits and are kept next to the allowlist. Values are chosen conservatively with the user when a test is prepared; they are not defined in this document.
- Stop at the first error: no retries and no trying other parameters; hand the result to the user.
- At the end, including after an error or interruption, write every output to its safe state, read it back to confirm, then disconnect.
- Every run writes a log (time, script, commit, every written and read-back value) to a fixed folder on the test PC, outside the experiment data folder.

**Forbidden**

- Changing firmware, writing non-volatile memory, changing GPIB or network addresses, calibration, and saving or recalling instrument setups.
- Touching any instrument that is not on the allowlist, or discovering new instruments on the bus.
- Installing or upgrading packages on the test PC.
- Loosening limits or safety checks to make a test pass.

**How results count**

Reports label the evidence "agent-executed bench test (test PC, no sample)". It can replace part of the repeated checking during development. It does not replace the user's acceptance on the lab PC; the user-executed bench check before each phase switches its default stays required.

## Ranges, units, and configuration

Output limits have two tiers ([ADR 003](decisions/003-v2-architecture.md), decision 4). One check, the **safety gate** (`zcore/safety.py`, [ADR 006](decisions/006-channel-layer-and-safety-gate.md) section 9), runs before every write that goes through the channel service: scans, queue manual sets, the command router, Set Value of the Artificial Channel window, the writes of artificial and compensated channels to their physical channels, and the panels of declarative devices. It refuses, in this order, a value that is not finite, a value outside the device limit (every source), and a value outside the scan limit (every source except a panel). With both limits set, the narrower one applies. A refused value never reaches the device.

**Device limit.** The permitted range of one instrument output, changed only through code review.

- Declarative devices declare it in code: the `limits` of each settable `float` or `int` `Parameter`, and the options of a `Choice` ([device_contract.md](device_contract.md#declarative-devices-v2)). The gate checks it, and the device's Runner checks every write again before any driver call, for every source: scan, queue, router, panel, every ramp step, and the safe values. A value that is not finite, lies outside the limit, is not an option, or has the wrong type never reaches the driver. A value outside the limit is a refused write (in a scan the point is `NaN`); a value of the wrong type is an error, so a scan stops. A parameter declared `limits=unlimited("reason")` has no device limit, and the Runner logs the reason as a warning in the device log at every connect.
- Old-style devices: the device logic/hardware must validate finite values, units, device limits, and experiment/profile limits before an operation. Device-specific physical limits remain in device code, configuration, and README. Panel writes reach the device logic directly and are checked only by that code, until the device is migrated (phase 5).

**Scan limit.** The scan range the operator sets for one channel of this setup: `scan_ranges` in the device config (Device Manager start), with an empty side taken from the device limit, or `scan_range_limits.json` (workbook start). It never weakens the device limit, because both are checked. A scan range that reaches beyond the declared device limit is named in the log when the ranges are loaded. A missing scan range refuses nothing and is a warning permanently (decision of 2026-12-23, [ADR 003](decisions/003-v2-architecture.md) decision 4): a scan names the channels without one at its start, those behind artificial and compensated channels included, and a queue, router or window write to such a channel is named once per channel and session.

A device added after Enter ZMeter gets its scan ranges before its channels can be used. Scan ranges and the "Use in scans" ticks change only while no scan and no queue runs.

Units and configuration:

- Units are part of a declarative device's declaration (`unit=`); changing one is a reviewed code change.
- A missing, mismatched, or uncertain label/channel/unit is a configuration error; fail safely rather than guessing.
- Keep addresses, serials, enabled devices, calibration, and lab-specific limits outside shared core logic.

What a refused write does:

- **Scan:** the setter is not called and the readouts of that point are stored as `NaN`. The scan log names each channel with the number of its refused points at the end.
- **Queue manual set:** the item fails with the reason, and the queue stops while "Stop on failure" is ticked.
- **Router:** an error response with the reason, so a coordinator such as autofocus stops. A coordinator asks the gate before it moves (`RouterIO.validate`).
- **Panel of a declarative device:** the panel's log shows the reason.

Every refusal is also one line in the main window's log (for the points of a scan, one line per channel). The **audit log** `data/write_log/zmeter_writes.log` has one line per refused write and per write that is not part of a scan: time, source, channel, value, outcome, reason. Above 5 MB it is kept once as `zmeter_writes.old.log`. Writes of a scan that ran are not logged. Preserve the skip behavior and keep every refusal visible to the operator.

## Safe ramps and writes

A ramp implementation must define target units, allowed range, maximum step/rate, settle requirements, timeout, stop polling frequency, and the state reported after interruption. Validate the complete planned path, not only the endpoint. Never bypass ramping or limits to make a test pass.

On stop or failure, preserve the last confirmed completed waypoint. Do not report the requested target as actual state unless the device confirms it. A partial write/ramp must leave enough status and logging for the user to determine the instrument state before continuing.

## Pause, stop, force stop, and abort

- **Pause** blocks scan progression at defined checkpoints; it does not reverse completed writes or necessarily halt an in-progress device command.
- **Resume** continues only after the state remains coherent.
- **Stop** requests scan-worker exit, releases a paused wait, and propagates `force_stop()` to equipment.
- **Force stop** must promptly interrupt bounded device operations where supported and remain asserted until the lifecycle deliberately clears it. Current `MainWindow` clears its global force-stop flag in `start_equipments()` after scan cleanup. For a declarative device the force stop is `Runner.halt()`: it stops ramps and motion, keeps the outputs, and refuses scan writes until the scan engine's next `begin_scan()`/`end_scan()` (the same `start_equipments()` cleanup); safe values are written only by the panel's emergency stop (`Runner.force_stop()`), never on disconnect, terminate or program close, which leave the outputs where they are ([ADR 004](decisions/004-declarative-device-sdk.md), amended 2026-12-23).
- **Abort/error** must stop further unsafe writes, retain confirmed state, report contextual failure, reset transient control flags, and run cleanup.

An array getter read (a camera exposure) is one bounded acquisition: its timeout comes from the device's own timing, it is never retried silently (a retry exposes the detector again), and force stop aborts the exposure without disconnecting or changing the cooler. Cooled cameras must not be switched off by a reconnect; see [devices/andor/README.md](../devices/andor/README.md).

Stop handling must be idempotent and safe when disconnected, partially initialized, already stopped, or invoked during shutdown. Do not confuse a software flag with verified physical safe state.

A queued manual setter runs outside the GUI thread, so Queue Stop remains
responsive and preserves every unstarted entry. Stop is cooperative: it blocks
the next queue item but does not preempt an in-flight setter. The queue waits
for that setter to return or for the operator to use an existing device Abort
action. Never use `QThread.terminate()` or introduce an unreviewed generic or
device timeout to force completion; shutdown must retain its activity barrier
rather than tear down hardware beneath the worker. This core behavior does not
change OptiCool or any other device's limits, timeout, or abort contract.

## Range rejection and skipped measurements

A write that a limit refuses and a target the artificial channel refuses are not performed, and the point's readouts are stored as `NaN`. Only the writes of the point itself count, with the writes a virtual channel makes for it: a refused manual set before a level changes no readout and is named in the scan log. Artificial channels may coordinate two underlying channels and ramp through waypoints; a target the artificial channel refuses at a higher level normally suppresses lower recursion, except when the immediately lower level completes the paired target. Before a scan starts, and once before a queue starts, ZMeter counts the points that a limit will refuse and asks **Run anyway** or **Cancel**.

Changes require tests for no forbidden write, correct `NaN` location, paired-level behavior, retained commanded/target state, and recovery on the next point.

## Partial failure

On connection loss, timeout, malformed response, vendor exception, or uncertain state:

1. stop issuing dependent commands;
2. request bounded cancellation/force stop where safe;
3. report operation, channel, value, scan indices, and original error;
4. preserve acquired data and local recovery output;
5. clean up threads/resources without hiding the primary error;
6. require the user to inspect/restore physical state before another hardware operation.

Do not auto-reconnect, retry a non-idempotent write, reset, home, or continue a scan unless that behavior is explicitly designed, bounded, and safe for the device.

## Shutdown and disconnection

Application exit asks for confirmation, shuts down the scan queue, propagates force stop and scan stop, then calls each equipment's `terminate_dev()` and `close()`. Device window close may merely hide the widget; final application teardown must release workers, connections, vendor handles, and locks.

Keep shutdown ordered and bounded. A GUI close is not evidence that an instrument disconnected or reached a safe state; the user verifies real equipment directly.

## Validation sequence

1. Static review and compilation.
2. Unit tests for limits, state transitions, exceptions, and stop flags.
3. Deterministic mock/simulation tests for ramps, timeouts, partial failure, abort, and shutdown.
4. Offscreen/manual GUI checks with simulated devices.
5. **User-executed hardware test** only after the above evidence and user review.

## Minimum user bench checklist

Provide an instrument-specific procedure containing:

- model/firmware, interface/address, driver version, calibration/configuration, and starting physical state;
- isolated/non-sensitive setup and independently verified permitted range/units;
- connection and one read-only status check;
- smallest safe write or ramp with explicit step/rate/timeout;
- pause/stop/force-stop observation at a controlled point;
- injected or naturally bounded timeout/error response when safe;
- scan cleanup, disconnect, and independently verified final safe state;
- expected logs/data and pass/fail criteria.

The user reviews and executes this checklist. The agent records the result only from user-provided evidence and must not imply broader hardware validation than was observed.

## Post-restructure user bench plan

The registry recognizes the startup-only real drivers listed in
[device_status.md](device_status.md), but their presence in the Device
Manager's Add list or in `device_config.xlsx` is not hardware approval. The user
adapts and executes the instrument-specific checklist above with exactly one
real device in the Device Manager's list for first commissioning. Nothing
connects until the operator clicks Connect (the old workbook start: one
enabled row with `connect_on_start=FALSE`).

Record the exact deployed Git commit, the device config (or selected workbook) and its hash, maintained Python environment/interpreter, vendor SDK/runtime version, device model/firmware/interface, approved limits, and initial physical state.

After the established read-only, smallest-safe-operation, stop, and force-stop checks, close the entire application and independently verify the final physical/device state. Preserve the observed logs and results, pass/fail decision, limitations, and follow-up against that exact model, configuration, and operation. Hardware evidence supplied later by the user belongs in the restructure progress log's user-hardware-result template.

