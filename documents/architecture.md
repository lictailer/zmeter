# ZMeter Architecture

## Scope and authority

This document defines stable system relationships and ownership. See `project_structure.md` for the maintained directory/module inventory. Code and tests remain authoritative for exact runtime behavior.

## Boot and ownership flow

The checked-in startup path is:

```text
start_zmeter.py
  -> QApplication
  -> RuntimeServices (lazy VisaRuntime + KinesisRuntime)
  -> Session (device list, statuses, channels) + Device Manager window
       -> DeviceManager (device instances, lifecycle) through ManagerSessionHost
       -> SessionChannels, after Enter ZMeter
            -> ChannelService -> SafetyGate -> providers (Runner, legacy, system, virtual)
            -> channel catalog (one immutable snapshot)
  -> MainWindow (shows the catalog, opens windows, log)
       -> CatalogView, DeviceCommandRouter
       -> ScanList
            -> LiveQueueModel
            -> Scan
                 -> ScanLogic -> ChannelService
```

- `start_zmeter.py` is a thin entry point. By default it opens the Device Manager with the JSON device config `config/device_config.json` ([ADR 005](decisions/005-device-setup-and-json-config.md)): the Session builds each device through the reviewed registry on one manager, nothing connects by itself, and Enter ZMeter builds `MainWindow` from the same devices. After that devices are only added, while ZMeter is idle. For `--profile <file>.xlsx` it runs the old workbook start (kept for one stable tag): it selects an Excel workbook, validates it against the reviewed registry, creates one manager, and supplies the fixed initial output paths plus the manager snapshot to `MainWindow`. It contains no device imports, addresses, serials, or channel lists. The checked-in `device_config.xlsx` is the old start's workbook and the first start's import source.
- `DeviceManager` is the single owner of enabled device instances and ordered lifecycle records. Profile loading, runtime transaction acknowledgement, and final QWidget close/delete run on its UI-owner thread; slow runtime connect/disconnect/stop/terminate work runs on dedicated lifecycle workers. Startup load is transactional, and final shutdown aggregates failures without releasing shared runtimes under a device that failed to terminate.
- The startup/profile boundary owns one `RuntimeServices` provider. Enabled
  VISA devices receive `provider.visa`; K10CR1 and BBD30X receive
  `provider.kinesis`. Devices terminate before provider shutdown.
- Runtime construction is side-effect free. Dropdown-based VISA widgets
  list nothing by themselves (changed 2026-12-23): worker-thread discovery
  starts only when the operator presses Refresh VISA; it may create the
  shared manager but does not open a device session. Discovery has a
  10-second soft watchdog: timed-out results are ignored, while the worker and
  runtime remain retained until the vendor call actually returns. A failed or
  timed-out listing shows one sentence under the button. Kinesis
  validation, `clr`, DLL loading, and device connections remain explicit.
- `SessionChannels` (`zcore/channels/session_channels.py`, held by the Session; [ADR 006](decisions/006-channel-layer-and-safety-gate.md) section 10) owns the `ChannelService`, the `SafetyGate`, the artificial channel pair, Shift Compensation, the scan ranges and the channel catalog, one immutable `DeviceCatalogSnapshot`. The catalog is replaced as a whole when the artificial channel names, a Shift Compensation mapping, the "Use in scans" ticks or the device list change, after a side-effect-free idle and reference check. The scan and manual menus, artificial-channel choices, device buttons and router follow through `CatalogView` (`core/catalog_view.py`) as one UI-thread transaction; when one of them fails, all go back to the preceding snapshot. `MainWindow` holds no channel maps of its own. The old workbook start has no Session, so its main window makes its own `SessionChannels`.
- Catalog replacement is allowed only while scan and queue work, deferred output finalization, and queue UI completion are idle. References from executable available/queued/manual/current work, the live queue model, artificial-channel mappings, and device-owned state block removal. Active Shift Compensation mappings do not block: a mapping whose raw channel leaves the catalog is deactivated with a note, while queued work that uses its `compensated_*` channel still blocks as a normal reference. Completed Past items and the available template remain diagnostic references but do not block; definitions are never silently rewritten.
- After Enter ZMeter a device can be added while ZMeter is idle (`Session.add`: build, scan ranges, catalog; a device that cannot be built or published is not kept). There is no runtime remove or rename (ADR 005). Shutdown admission is serialized with scan, queue, whole-router-request, individual device-call, and reviewed device-busy reservations. One outer queue activity lease covers the complete run, including queued manual setters; those setters do not acquire a nested manual lease. Every record shares the one catalog generation, so callables bound before the final teardown are refused after it. The final teardown runs inside the UI seal that `MainWindow` installs with `DeviceManager.set_shutdown_hooks`.
- `ScanList` owns available, queued, manual, and completed widgets. `LiveQueueModel` is the authoritative stable-ID state for pending/current queue entries; the queue worker consumes it sequentially and exposes stop-now, stop-after-current and stop-on-failure behavior (a failed item closes the run unless "Stop on failure" is unticked; see [scan_engine.md](scan_engine.md#queue)).
- `Scan` owns one scan editor/window, plot widgets, run log, persistence UI, its `ScanLogic` worker, and one bounded scan-boundary worker. Its explicit `preparing`, `running`, and `finalizing` states keep restart, queue advancement, and shutdown serialized through device restore and output persistence.
- `ScanLogic` owns scan traversal, per-level data arrays, grouped scan I/O, timing, pause/stop checkpoints, progress, autosave triggers, and an immutable terminal result. It never calls device-widget lifecycle or final persistence methods directly. Since phase 2 PR 12 it reaches devices only through the channel service it is given (`ScanLogic(channels=...)`, [ADR 006](decisions/006-channel-layer-and-safety-gate.md)); it holds no main window (`tests/test_layering.py`, rule 6).

## Application system log

The bottom of the Main Window contains a session-only System Log for concise
application-level startup, profile, catalog, added devices,
scan-range-configuration, lifecycle, and shutdown events. Entries use local
timestamps plus `INFO`, `WARNING`, or `ERROR`, auto-scroll, and retain at most
500 in-memory lines. Enabled-device startup results are shown in workbook order;
disabled devices appear only in the startup totals, and connection mappings or
raw startup exceptions are not exposed.

Device connection/operation details remain in device logs. Scan, queue,
manual-set, save/export, and ordinary artificial-channel activity remain in
their owning windows and are not duplicated into the System Log. Critical
dialogs remain for invalid configurations, refused device mutations, and unsafe
shutdown. Before a Main Window exists, or after it is unavailable, fatal
application diagnostics continue to use stderr as the fallback.

## Layer responsibilities

Device integrations are flat subpackages of `devices/`, imported as
`devices.<package>`. Old-style devices, which are every device except
`sim_device`, use three layers; declarative devices are described under
[v2 (transition)](#v2-transition) below:

- **Widget/main:** operator controls and display; translates UI events into logic calls and receives logic signals.
- **Logic:** scan-facing `get_*`/`set_*` API, operation coordination, signal emission, and worker-thread behavior where needed.
- **Hardware:** vendor/transport API calls, device-specific command translation, timeouts, and low-level cleanup.

Hardware I/O must stay out of core scan and UI code. Scan coordination belongs in logic. UI objects must not become a hidden device-to-device control bus.

Process-wide vendor ownership is the narrow exception: typed adapters live in
`core/shared_runtime/`, while device protocols and motion behavior remain in
device hardware layers. VISA and Kinesis do not import or share state with each
other.

## Thread boundaries

The Qt GUI thread owns widgets, screen capture, plot presentation, dialogs, device construction, catalog commit acknowledgement, and final device-widget close/delete. Scan device preparation/restoration and immutable PPT/JSON/backup persistence run on one bounded per-scan boundary worker; completion is delivered back to the GUI thread. QPixmap objects are encoded to immutable PNG bytes before crossing that boundary, and timer-owning device widgets marshal lifecycle changes back to their owner thread. Runtime connection and termination callbacks execute on lifecycle workers and report back only after those workers stop. `ScanLogic` is a `QThread`; it performs scan traversal and delegates per-device reads/writes to the channel service's session thread pool (`zmeter-channels` threads, one pool per session, closed at application shutdown). The queue has its own worker, and each queued manual setter executes on a dedicated per-item `QThread` while the queue waits for its result. Old-style devices may provide their own worker threads for long operations. Application shutdown first closes call admission, then waits for direct/queued/manual workers plus scan finalizers, and finally performs asynchronous ordered device teardown before shared runtimes are released; its deadline is cooperative for work already executing.

Each declarative device has one `zcore.runner.Runner` with two daemon threads. The worker thread (`zmeter-runner-<name>`; a registered device's Runner is named after its driver ID) makes every driver call of that device, one at a time, from a priority queue (stop, scan, panel, poll; FIFO within a priority). The watchdog thread (`zmeter-runner-<name>-watchdog`) answers calls that pass their deadline and queues due polls. Callers never touch the driver: calls through the logic facade wait for the Runner's result on the caller's thread (a scan I/O worker, a setup-capture thread, or, for a routed request, a router thread, because `BridgeWidget` sets `route_commands_in_background`), panel calls submit and return at once, and Runner events reach the panel through `QtEventBridge`, which re-emits them on the GUI thread through one queued signal. The old core's force stop (scan Stop, restart, shutdown), which `DeviceManager` runs on the GUI thread, calls `Runner.halt()`: it calls `stop_hardware()` on the caller's thread without queueing and returns at once, without waiting for the call in progress. `Runner.force_stop()` (the panel's emergency Stop) also waits with a bound for the call in progress and queues the safe values, so the panel runs it on a daemon thread, never on the GUI thread. A driver call that never returns is not killed: the caller gets a timeout, the device shows "state unknown", and the worker stays in that call. `terminate_dev()` stops both threads with a bound and raises if the worker does not stop in time; the daemon thread is then left behind.

The watchdog ([watchdog.md](watchdog.md)) adds one daemon thread (`zmeter-watchdog`) and a 500 ms timer on the GUI thread that only stores a timestamp. The thread reads that timestamp and the scans' progress reports and writes `data/watchdog/zmeter_watchdog.log`; it calls nothing in ZMeter, takes none of its locks and never stops or changes a thread, a scan or a device.

Do not block the GUI thread with device I/O, polling loops, ramps, or long waits. Cross-thread UI updates must use signals/slots. Device code must document thread ownership and serialize access if the transport is not safe for concurrent calls.

## Queue and manual-item flow

`LiveQueueModel` owns ordered `QueueEntry` records, stable IDs, and `QueueItemState` transitions. Pending add, remove, reorder, and manual-value commit operations update that model during an active run and therefore change the remaining execution order. The current entry is removed from pending order and is locked against editing, reordering, and deletion; terminal manual items are read-only but remain valid immutable clone sources for replay. The Qt lists render model state rather than acting as a second execution snapshot. If a pending scan was already started manually when claimed, the queue adopts that run, clears restart intent, and waits for its GUI output finalization before advancing.

Taking the next entry or atomically closing an empty active run occurs under the same model lock. An addition committed before that close joins the active run; an addition committed afterward remains pending for the next Start. Stop is cooperative: it remains responsive during a manual setter, prevents another item from starting, and preserves pending order, but waits for the current setter to return or for an existing device Abort action. Core never hard-terminates the manual `QThread` and adds no device timeout. This redesign changes neither device/OptiCool behavior nor scan persistence.

## Device discovery and command routing

`discover_logic_channels()` (`core/device_management/channel_info.py`) finds the callable methods on each device's `.logic` object:

- `get_<channel>()`: no positional arguments;
- `set_<channel>(value)`: exactly one positional argument;
- variadic signatures are rejected.

The "Use in scans" ticks (or the workbook channel filters) may reduce the exposed channels. Full scan channel names are `<device_label>_<channel>`; a name is matched against the device list and the longest device name wins, so labels may contain underscores.

Catalog snapshots are detached read-only views. Repeated publication must not retain a removed device's bound callables, duplicate buttons/actions/signals, or mutate an older snapshot. Unknown names in a workbook allowlist continue to be silently skipped, but an already stored unknown channel still counts as a reference to its exact device label when removal is considered.

For cross-device operations, use the injected `DeviceCommandRouter`/`DeviceCommandClient`. The router publishes readable/writable catalogs and routes validated `read`, `write`, and `list_catalog` requests to the channel service. One manager session lease spans catalog lookup, validation, device execution, and response construction, so the final teardown cannot start in the middle of a request. Device modules must not import or reach into one another directly.

## Scan and data flow

The scan editor constructs ordered level dictionaries and setting arrays. At start, `Scan` reserves runtime activity, seals editable settings, performs GUI-owned monitor changes, and prepares device lifecycle callbacks plus NumPy result-array initialization on its boundary worker. Only successful preparation returns to the GUI thread for plot setup and `ScanLogic` start; any partial failure restores the exact captured participating devices before releasing the reservation. The worker begins at the highest level, recurses toward `level0`, emits data updates to `Scan`, and triggers progress and hourly autosave signals.

Array getters (spectra, frames) are declared by devices in `ARRAY_GETTERS`; `MainWindow.array_catalog` answers which channels are arrays and their live shape, and `core/array_levels.py` keeps the scan's locked fixed levels (one per array axis) in step with the getters. The worker reads an array block once per innermost user point. See [scan_engine.md](scan_engine.md#array-getters).

`Scan` stores emitted arrays in the active scan dictionary and updates only affected plots when emission metadata is present. On finish or error, `ScanLogic` emits a terminal result. `Scan` enters `finalizing`, captures required widget pixels on the GUI thread, then restores the captured devices and performs PPT, JSON, recovery, and backup I/O from an immutable snapshot on the boundary worker. Back on the GUI thread, `Scan` increments the serial and calls the main window's scan-finished hooks (`core/scan_hooks.py`; Slack is the first) before it marks the scan finalized, so a waiting queue sees the result handed over first; a scan stopped for restart calls none, and a failing hook only logs a warning. The activity reservation is released and queue/restart admission reopens only after that worker completes. A failed/canceled primary JSON save still attempts a platform-local recovery JSON; persisted schema and serial rules are unchanged. See [scan_engine.md](scan_engine.md) and [data_format.md](data_format.md).

## v2 (transition)

New code of the v2 transition lives in `zcore/` (no Qt, no hardware dependencies; file formats in `zcore/data/`) and `zui/`, with import rules enforced by `tests/test_layering.py`. Phase 2 made them part of every start: the Session and the Device Manager window ([ADR 005](decisions/005-device-setup-and-json-config.md)), and the channel layer with the safety gate ([ADR 006](decisions/006-channel-layer-and-safety-gate.md)). See [ADR 003](decisions/003-v2-architecture.md) and [naming.md](naming.md); the sections above describe the current architecture.

### Device layer

Phase 1 added the declarative device layer ([ADR 004](decisions/004-declarative-device-sdk.md)). Its devices are `sim_device` and `keithley2450`; the device contract is in [device_contract.md](device_contract.md#declarative-devices-v2).

```text
devices/<device>/        Device subclass (declarations) + driver_class (hardware calls)
  -> zcore.runner.Runner         one per device instance: worker and watchdog threads,
                                 limit checks, ramps, polling, safe values, lifecycle
       -> zcore.events.EventBus  ValueChanged, StateChanged, LogEntry, Progress, ScanAdmission
            -> zui.event_bridge.QtEventBridge -> zui.auto_panel.AutoPanel (GUI thread)
  -> zui/bridge/ (transition)    logic facade, BridgeWidget, declarative_registration
       -> DriverRegistry, DeviceManager, MainWindow discovery, router, setup capture, ScanLogic
```

- `zcore/devices/` is the SDK: declaration types and the `Device` base class. A declaration is checked when its class is created and described by an immutable `DeviceSpec`. A device class holds declarations and hardware calls only.
- `zcore/runner.py` owns everything that touches the driver: ordering, deadlines, device-limit and type checks for every source, ramps, cancel and force stop, polling, safe values, scan admission, and the device state ("state unknown" after a timeout or failure until a successful read). Every call returns a `zcore.results.Result` (ok, timeout, cancelled, failed, or unknown); nothing is retried automatically.
- `zcore/events.py` publishes Runner events to subscribers; a failing subscriber never affects the Runner.
- `zui/auto_panel.py` builds the device panel from the `DeviceSpec` and submits calls without waiting.
- `zui/bridge/` lets the old core use a declarative device unchanged: a generated logic class with `get_`/`set_` methods, `ARRAY_GETTERS`, and `SNAPSHOT_GETTERS`; `BridgeWidget`, an `AutoPanel` with the old-style lifecycle methods; and `declarative_registration`, which builds the registry entry and imports the device lazily. It is an ADR 003 transition interface, removed at the end of phase 5. It is the only part of `zui` that imports `core`.
- `devices/sim_device/` is registered as `sim_device` and shares its simulator with `mockDevice` (also an ADR 003 transition interface).

Device limits of declarative devices are checked by the safety gate and again in the Runner; scan limits are checked by the gate. See [hardware_safety.md](hardware_safety.md#ranges-units-and-configuration).

### Channel layer

Phase 2 put one channel service between everything that writes or reads a scan channel and the devices ([ADR 006](decisions/006-channel-layer-and-safety-gate.md)):

```text
ScanLogic, queue manual set, command router, artificial channel window, panels
  -> zcore.channels.service.ChannelService     value record, grouped I/O, audit log
       -> zcore.safety.SafetyGate              finite value, device limit, scan range
       -> providers: RunnerProvider (declarative devices), LegacyProvider (old-style devices),
          SystemDevice ("default"), VirtualProvider (artificial_channel, compensated_*)
```

- Every write returns a `WriteResult` (written, skipped, refused with a reason, incomplete, aborted) and names its source (scan, queue, router, window, panel).
- A virtual channel writes its physical channels through the service again, so their limits apply.
- Panels of old-style devices still write to their device logic directly.

## Extension and coupling rules

- Add instruments as device packages behind the device contract; do not add vendor calls to `core/`.
- Keep addresses, serials, and the device list in the device config; keep output paths and lab-specific limits at their existing UI/configuration boundaries.
- Keep scan runtime independent of individual device imports; it addresses channels through the channel service.
- Use the shared router for cross-device reads/writes.
- Preserve lifecycle coherence across widget, logic, hardware, scan start/stop, force stop, and shutdown.
- Preserve scan ordering, signal payloads, persistence, and plotting consumers together when changing their contracts.
- Do not create a second scan engine or duplicate persistence path without an explicit decision and migration plan. [ADR 003](decisions/003-v2-architecture.md) is the explicit decision for the v2 transition: a v2 engine and storage may exist next to the legacy ones only under its transition rules and removal conditions.

## Where to edit

| Change | Primary area | Required review |
| --- | --- | --- |
| Startup devices, labels, addresses, or filters | `config/device_config.json` edited in the Device Manager (or the old start's workbook), plus a reviewed registry entry when needed | README, environment, safety |
| Launcher behavior (Device Manager start, old workbook start) | `start_zmeter.py`, `core/device_management/device_manager_start.py` | configuration validation and shutdown tests |
| Channels, catalog, limits, virtual channels | `zcore/channels/`, `zcore/safety.py`, `core/catalog_view.py`, `core/device_management/channel_host.py` | ADR 006, safety, recorded write order tests |
| App windows, routing, shutdown | `core/mainWindow.py`, `core/device_command_router.py` | device contract, safety |
| Queue behavior | `core/scanlist.py`, `core/queue_model.py` | scan lifecycle and shutdown |
| Scan UI, plots, save/load | `core/scan.py`, plot/level widgets | scan engine, data format |
| Traversal, timing, grouped I/O | `core/scan_logic.py` | scan tests and safety |
| Array getters, fixed levels | `core/array_getters.py`, `core/array_levels.py`, `core/scan_logic.py` (`read_array_block`) | scan engine, data format, device contract |
| Device behavior (old-style device) | target device widget/logic/hardware | device README and contract |
| Declarative device: declaration, driver, registration | `devices/<device>/` (declaration and `driver_class`), its registration in `core/device_management/registrations.py`, `tests/registry_expectations.py` | device README, device contract (declarative section), safety, ADR 004 |
| Declarative device SDK, Runner, panel, bridge | `zcore/devices/`, `zcore/runner.py`, `zcore/events.py`, `zui/auto_panel.py`, `zui/event_bridge.py`, `zui/bridge/` | ADR 004, safety, layering and zcore/zui tests |
| Current module map/runtime path | `project_structure.md` | verify against code/tests |

