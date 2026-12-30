# Device Integration Contract

## Purpose

A device package adapts one instrument or simulator to ZMeter without leaking vendor-specific behavior into core scan code. Two device styles coexist during the v2 transition ([ADR 003](decisions/003-v2-architecture.md)):

- **Declarative devices (v2):** a declaration plus a hardware driver. The device Runner, the generated panel, and the bridge adapter supply threads, limit checks, lifecycle, and scan channels. New devices are written in this style ([ADR 004](decisions/004-declarative-device-sdk.md), decision 11). Use `devices/sim_device/` as the executable reference. Exception for now: `declarative_registration` has no shared-runtime argument yet, so a device that must share the application's VISA or Kinesis runtime with other devices stays old-style until the bridge gains that argument (planned when the first such device migrates).
- **Old-style devices (legacy):** a widget, a logic class, and a hardware class per device. Every existing device except `sim_device` uses this style and keeps it until phase 5 migrates it, one device at a time with a reviewed declaration and a user-executed bench check. Use `devices/mockDevice/` as the executable reference. The retired `demoDevice` template is archived under `archive/legacy-devices/` and is historical evidence only.

The sections under "Old-style devices (legacy)" apply to the old style only and are deleted after phase 5, together with the bridge adapter. "Channel filters and catalog changes", "Device logs", "Dependencies and configuration", and "Minimum validation" apply to both styles.

## Declarative devices (v2)

A declarative device is a class derived from `Device` in `zcore.devices`: a
table of declarations plus a `driver_class` that holds the hardware calls. It
contains no Qt, no threads, no signals, and no job strings. The decisions and
their exact behavior are in [ADR 004](decisions/004-declarative-device-sdk.md);
this section is the working contract for writing and reviewing one.

### Reference devices

- [`devices/sim_device/`](../devices/sim_device/README.md) is the built-in
  declarative mock and uses every declaration type. Its README lists each
  declaration and how it differs from `mockDevice`.
- `tests/fixtures/example_declarative_device.py` is the smallest complete
  device (about 30 lines, test-only). Copy it to start a new device.

### Package layout

```text
devices/<device>/
  __init__.py
  <device>.py            # the declaration: a Device subclass
  <device>_hardware.py   # driver_class: plain hardware calls
  README.md              # device-specific setup, declarations, limits, bench procedure
  tests/                 # Qt-free tests with a fake driver behind a real Runner
```

`sim_device` names the two modules `sim_device.py` and `driver.py`; equivalent
names are acceptable. An existing `*_hardware.py` layer is reused as
`driver_class` when a device migrates.

A declarative device package imports only `zcore.devices` and its own vendor
library. It imports nothing from `core`, `zui`, `PyQt6`, or another device
package; `tests/test_layering.py` (rule 5) enforces this, and the package's
`tests/` directory is exempt.

### The declaration

From `devices/sim_device/sim_device.py`:

```python
class SimDevice(Device):
    driver_class = SimDriver
    connection = Connection(address=str, timeout_s=2.0)
    identify = "idn"
    identity_contains = "SimDevice"

    channel_A = Parameter(
        float, unit="V", limits=(-10.0, 10.0), get="read_channel_A", set="set_channel_A",
        scan=True, group="Channels", order=0, doc="Direct write; read adds 1 mV noise.",
    )
    ...
    def stop_hardware(self):
        self.driver.stop()
```

`get`, `set`, and the other references to hardware calls are the name of a
`driver_class` method or a callable that receives the device instance.

| Declaration | Use it for | `sim_device` example |
| --- | --- | --- |
| `Parameter(dtype, ...)` | One named value; `dtype` is `float`, `int`, `bool`, `str`, `Path`, or a `Choice`. `scan=True` makes it a scan channel; `snapshot=True` adds it to setup capture; `poll=` refreshes it in the panel | `channel_A`, `temperature` |
| `Choice(options)` | A fixed set of labelled states, used as a `Parameter` dtype; the options are its limit | `gain` |
| `Ramp(rate, interval)` | A write that the Runner steps at no more than `rate` per second | `ramp_channel_A` |
| `Stable(tolerance, duration_s, timeout_s)` | A readout that must stay within a tolerance before it counts as settled (`Runner.wait_stable`) | `temperature` |
| `safe=` (a `Parameter` field) | The value written by the panel's emergency stop (`Runner.force_stop()`, the Stop of a long action or trigger) and at no other moment. Disconnect, terminate, program close and a scan Stop write nothing and keep the outputs (owner's rule of 2026-12-11: some setups have no real safe value) | `output_enabled` |
| `Trigger(call)` | A control channel where writing any finite value runs one call; the value is only recorded | none |
| `ArrayParameter(axes, shape, ...)` | A whole array per read (spectrum, image), at most two axes, with its own timeout | `spectrum`, `frame` |
| `MultiParameter(components, get=...)` | Several readouts from one hardware read | `outputs` (`X`, `Y`) |
| `@action(label)` | A panel-only operation; it takes no arguments | none |
| `reset()`, `self_test()`, `set_display(on)` | Optional standard actions with fixed signatures, written as plain methods | `reset()` |
| `Connection(address, timeout_s)` | The address type (`str` or `int`) and the connect timeout | `Connection(address=str, timeout_s=2.0)` |

Rules a reviewer checks:

- Every settable `float` or `int` parameter has `limits=(low, high)`, or
  `limits=unlimited("reason")` when the instrument truly has no limit. The
  Runner logs the reason as a warning in the device log at every connect.
  Limits, units, ramp rates, and safe values are reviewed values; see
  [hardware_safety.md](hardware_safety.md#ranges-units-and-configuration).
- `unit=` is part of the contract and is shown in the panel. Changing it later
  is a visible change of one declaration.
- `str` and `Path` parameters are panel settings and never scan channels.
  `scan=True` and `snapshot=True` need a numeric parameter (`float`, `int`, or
  a `Choice` of numbers); a flag that must be scanned is an `int` or a numeric
  `Choice`, not a `bool`.
- A device that declares a ramp, a long action, or a long trigger implements
  `stop_hardware()`. It must stop motion or ramping at the hardware and be safe
  to call while another driver call is in progress.
- The default `connect(address, timeout_s)` builds `driver_class()` without
  arguments and calls its `connect(address, timeout_s)`; the default
  `disconnect()` calls the driver's `disconnect()`. Override them when the
  driver needs something else. `write_many(values)` is optional, for grouped
  writes.
- Declaration mistakes raise `DeclarationError` when the class is created, that
  is, when the module is imported, never during a scan. ADR 004, decision 3,
  lists every check.

### What the Runner does for the device

Every call to a declarative device goes through its own `zcore.runner.Runner`:
the scan through the bridge adapter, the panel, and polling. The author writes
none of the following:

- one worker thread makes every driver call, so the driver never sees two calls
  at once; queued work runs in priority order (stop, scan, panel, poll);
- every write is checked against the device limit and the declared type before
  the driver is called, for every source, the panel included;
- ramps are stepped by the Runner; a panel's ramp Stop cancels the ramp. A
  scan Stop halts: it stops ramps and motion (`stop_hardware()`), keeps the
  outputs, and refuses further scan writes until the next scan starts or
  ends. The panel's emergency stop (`Runner.force_stop()`) also writes the
  safe values. Disconnect, terminate and program close write none: the
  outputs stay exactly where they are;
- every call has a deadline (the parameter's `timeout`, otherwise the Runner
  default of 10 s). A call that
  overruns returns a timeout and the device shows "state unknown" until the
  next successful read. Nothing is retried automatically;
- parameters with `poll` are read at the lowest priority and polling pauses
  while a scan holds the device;
- during a scan, settings and actions of the panel keep working and take
  turns with the scan; connect and disconnect from the panel are refused, and
  `reset()` and `self_test()` are refused from every source.

The safety consequences are in [hardware_safety.md](hardware_safety.md), the
threads in [architecture.md](architecture.md#thread-boundaries), and the exact
behavior in ADR 004, decision 5.

### Panel

The panel is generated from the declaration (`zui/auto_panel.py`): one row per
declaration (parameters declared `hidden=True` are left out), the address
field, Connect and Disconnect, a state line, and the device log. It needs no
`.ui` file and no hand-written widget. A value is written only by an explicit Set or Ramp
button, never on edit. While a scan holds the device, the panel says "Live
readings paused during scan" and only the connection row, Reset and Self-test
are disabled.

A device that needs a custom display (a waveform or a camera view) subclasses
`zui.bridge.widget.BridgeWidget` (an `AutoPanel`) and adds only that part. The
subclass cannot live in the device package (layering rule 5); the registration
names it with `panel="<module>.<Class>"`.

### Registration and scan channels

The channel service calls a declarative device's Runner directly. The rest of
the old core (registry, `DeviceManager`, channel discovery, setup capture)
reaches it through the bridge adapter in `zui/bridge/`. The adapter is an ADR 003 transition interface and is removed at the end of
phase 5.

- `declarative_registration(driver_id, "devices.<device>.<module>", "<Class>",
  address_type=..., connect_timeout_ms=...)` in `zui/bridge/registration.py`
  returns the complete registry entry. Add a function that calls it to
  `core/device_management/registrations.py` (see `sim_device_registration`)
  and list it in `build_default_registry()`. The device module is imported only
  when the device is built. `address_type` must match the
  device's `Connection.address`. Pass `address_kind` and `address_hint` too
  (see "Address kind and hint" below). The entry is built with the device
  name and an `EventBus` (`accepts_context=True`): the Runner is named after
  the device id, and in the Device Manager start it publishes on the
  Session's bus (ADR 005, decision 8).
- The generated logic facade has `get_<name>()` for scan readouts (scan
  parameters with `get` and `MultiParameter` components), snapshot parameters,
  and arrays, and `set_<name>(value)` for scan controls (scan parameters with
  `set` and scan triggers). Panel-only parameters and actions are not scan
  channels. Full channel names stay `<device label>_<name>`; a migrated device
  keeps the suffix of its old `get_`/`set_` method so saved scans and queues
  keep working.
- A call through the facade that does not succeed (failed, timeout, cancelled,
  or unknown) raises `DeviceOperationError` (`zcore.results`) naming the
  status, so the scan stops with an error instead of recording a value.
- Since phase 2 PR 13 the channel service reaches declarative devices through
  `RunnerProvider` (`zcore/channels/providers.py`), not through the facade: the
  same scan-priority calls and errors, under the same device manager call guard
  (admission, catalog generation, in-flight count), with the real write source
  (`scan`, `queue`, `router`) in the Runner's events. After a halt (scan Stop,
  force stop) the Runner refuses queue and router writes as it refuses scan
  writes. A value outside the device limit is refused by the safety gate before
  the Runner (ADR 006 section 9): in a scan that point's readouts are NaN and
  the scan goes on, a queue manual set fails, the router answers with an error.
  The facade stays for the catalog, setup capture and array metadata.
- Since phase 2 PR 16 the parameter writes of the device's panel go through the
  channel service too (`AutoPanel.submit_write`, source `panel`): the device
  limit applies, the scan range does not, and the write is in the audit log.
- The registration has no shared vendor runtime argument yet (ADR 004,
  decision 7), so a declarative device cannot receive `VisaRuntime` or
  `KinesisRuntime` from `RuntimeServices`.

### Declarative device checklist

1. Write or reuse the hardware layer as `driver_class`: plain methods, each
   bounded by the instrument's own timeout, and a stop that is safe to call
   during another call.
2. Declare every parameter with its unit, limits (or `unlimited("reason")`),
   ramp, safe value, and timeout where they apply. Keep old channel names when
   migrating.
3. Implement `stop_hardware()` when the device ramps or runs long operations,
   and only the standard actions the instrument supports.
4. Declare `identify` (mandatory, [ADR 005](decisions/005-device-setup-and-json-config.md)):
   one real read that returns a short identity text, for example
   `identify = "idn"` for a driver method that sends `*IDN?`, or a device
   method. The Runner calls it inside the connect, before any parameter is
   read. Set `identity_contains` only from a real answer (the lab's Search
   instruments log); a connect whose identity lacks it fails as "wrong
   instrument" unless the operator chooses Connect anyway.
5. Add Qt-free tests in `devices/<device>/tests/` with a fake driver behind a
   real `Runner`, following `devices/sim_device/tests/`.
6. Register the device as above and add its driver ID to
   `tests/registry_expectations.py`; see
   [testing.md](testing.md#registry-expectations).
7. Review the scan ranges of the device's channels: each
   scan range lies inside the declared device limit.
8. Write the device README: dependencies, address, declarations with units and
   limits, safe values, stop behavior, and a **User-executed hardware test**
   procedure.
9. Update [device_status.md](device_status.md) and `project_structure.md`.

## Old-style devices (legacy)

An old-style device is a widget with a `.logic` object; its scan channels are found by reflection and `DeviceManager` calls its lifecycle methods. `BridgeWidget` gives a declarative device the same `.logic` and lifecycle methods.

### Package layout and ownership

The conventional layout is:

```text
devices/<device>/
  __init__.py
  <device>_main.py       # QWidget/operator interface
  <device>_logic.py      # scan-facing API and coordination
  <device>_hardware.py   # transport/vendor I/O
  <device>.ui            # optional Qt Designer UI
  README.md              # device-specific setup, channels, limits, bench procedure
```

Equivalent names are acceptable when the separation is clear. Keep responsibilities strict:

- widget/main: UI state, input validation, buttons, and signal-to-widget updates;
- logic: public scan channels, lifecycle coordination, safe worker jobs, and status/error signals;
- hardware: connection, commands, units, limits, timeouts, low-level stop, and cleanup.

### Scan channel discovery

`discover_logic_channels()` (`core/device_management/channel_info.py`) inspects the device instance's `.logic` object. A scan-visible method must be callable and match exactly:

```python
def get_channel_name(): ...       # bound method: zero positional arguments
def set_channel_name(value): ...  # bound method: one positional argument
```

Variadic positional signatures are not exposed. The part after `get_` or `set_` is the channel name. Full runtime names are `<registered_device_label>_<channel>`; the registered label may contain underscores.

Do not expose helper/control methods with these prefixes unless they are valid scan channels. A getter returns a numeric scalar suitable for NumPy storage unless it is declared as an array getter (below). Setters must validate units, finite values, and permitted range before hardware action.

### Array getters

A getter that returns a whole array per read (a spectrum, a camera frame) must be declared on the logic class:

```python
from core.array_getters import ArrayGetter

class MyLogic:
    ARRAY_GETTERS = {
        "spectrum": ArrayGetter(axes=("pixel",), shape="spectrum_shape",
                                axis_values="spectrum_axis", units="counts"),
        "image": ArrayGetter(axes=("row", "column"), shape="image_shape", units="counts"),
    }

    def get_spectrum(self): ...    # returns an array of shape spectrum_shape()
    def spectrum_shape(self): ...  # tuple of ints, e.g. (1024,)
    def spectrum_axis(self): ...   # optional: one value per point (e.g. nm), or None
```

- The key is the channel name (`get_<key>` must exist). `axes` names each axis; at most `core.array_getters.MAX_ARRAY_DIMS` (2) axes.
- `shape` names a zero-argument logic method returning the current shape. It is called on the UI thread when a getter is picked and when a scan starts, so it must be fast (no exposure, bounded lock wait) and must raise when the device is offline.
- `axis_values` (optional) names a method returning the coordinate of each point of the last axis (for a 1-D getter), or a tuple of sequences, one per axis, or `None` for the index. Cache it; it is read at scan start.
- The getter must return exactly `shape` (anything array-like). A different shape stops the scan with an `ArrayShapeError` naming the channel; do not pad or truncate silently.
- One call is one acquisition. It must be bounded (timeout from the device's own timing, never retried silently) and abortable by `force_stop`.
- Array getters are excluded from the router's readable channels and from the scalar channel-value records (recorded as NaN). Keep scalar status values (temperature, exposure) as ordinary getters.
- Scans place array getters only on the innermost user level and add locked fixed levels for the axes; see [scan_engine.md](scan_engine.md#array-getters).

The mock device's `spectrum` and `frame` getters are the reference implementation.

### Signals and threads

- Widget mutation occurs on the Qt UI thread through signals/slots.
- Device I/O, ramps, polling, waits, and reconnect attempts must not block the UI thread.
- Serialize access to transports that cannot safely accept concurrent UI, monitor, scan, or router operations.
- Settings on the panel work while a scan uses the device; live readings pause, and connect and disconnect are refused. So one exchange with the instrument (a command and its answer) must be one step under a lock of the driver, because the scan and the panel call it from different threads. A driver may refuse a setting that the running scan cannot survive, such as the read mode of a camera, which sets the size of the recorded arrays.
- The panel has a `panel_changed = pyqtSignal(str)` signal, emitted on the GUI thread after a setting was changed from it. A running scan writes the text to its log with the point number. Old-style panels use `zui/panel_changes.py`: the logic emits `sig_panel_job(name, value)` when a panel job finished without an error, and the panel calls `forward_panel_jobs(self)` once. `add_paused_label(self)` adds the line "Live readings paused during scan".
- A ramp rate, a wait or a protection value that ZMeter applies by itself is a visible setting of the panel with the reviewed value as its default (`zui/panel_settings.py`). A panel with `use_saved_settings(group)` gets its place in `config/settings.json` from the `DeviceManager` right after it is built, before any connect. A wait may be 0; a ramp has limits that keep it on.
- A long operation must have a bounded stop path and publish the actual completed state, especially after a partial ramp.
- Exceptions must preserve context and reach the UI/scan controller; do not silently convert an uncertain hardware state into success.
- A registered `is_busy(instance)` probe must be fast, side-effect-free and
  reviewed, and cover every device-owned worker, ramp, discovery, monitor, and
  other operation that would make the final teardown unsafe. Shutdown is
  refused while it reports work, and a failed probe fails closed.
- The `is_busy(instance)` and `is_connected(instance)` probes are called on the
  UI thread without the device's lifecycle lock, also while a lifecycle
  callback of the same device runs on a worker thread (the Device Manager
  start reads `is_connected` once a second). They must only read state: no
  device I/O, no lock that a lifecycle callback holds, no wait.

### Lifecycle contract

An active device widget should provide the following where applicable:

| Method | Required behavior |
| --- | --- |
| `connect(..., timeout_ms)` | Complete within the positive reviewed timeout and return literal `True` only after one connection succeeds |
| `disconnect()` | Stop device activity as needed and release the connection idempotently |
| `stop_scan()` | Before a scan, idempotently close UI-job admission, save monitor intent, and boundedly quiesce conflicting activity without disconnecting |
| `start_scan()` | After scan/error/cancel, idempotently reopen admission and restore only monitor state that was active before preparation |
| `force_stop()` | Promptly request interruption of active ramp/write/operation and preserve the last confirmed state |
| `terminate_dev()` | Final teardown: stop workers, release resources, and disconnect |
| `close()` | Widget close may hide the window; application shutdown must still call final teardown |

`MainWindow` delegates these actions through `DeviceManager`. Scan preparation
and cleanup retain their existing calling threads. Scan-specific stop, force-stop,
and restart calls are filtered to the immutable physical-device set used by that
scan; `None` retains the all-device compatibility behavior, and application
shutdown continues to force-stop and tear down every device. Missing optional
scan hooks are successful no-ops. The final teardown's force-stop,
stop-scan, and termination callbacks run on manager lifecycle
workers and must not mutate a `QWidget` directly; publish UI changes through
signals or use a bounded owner-thread slot for Qt timer/widget state. Device I/O
and worker waits remain off the UI thread. A scan-boundary callback
(`stop_scan`, `start_scan`) runs on the scan-boundary worker and may wait for
the UI thread in such a slot. `DeviceManager` therefore holds its lock only
around its own bookkeeping, never while a device callback runs, so UI-thread
use of the manager (status checks, routed calls, reservations) does not wait
for a boundary; teardown, disconnect and terminate are refused with a busy
error while a bulk lifecycle call is in flight. New code must keep this rule:
no lock that the UI thread can need is held while a lifecycle callback runs. A
registered `stop_scan`/`start_scan`
pair is the sole owner of scan-time monitor preparation and restoration; core
does not call `stop_monitor()` separately. An explicit `False` from either scan
lifecycle callback is failure and prevents or fails the boundary transition;
`force_stop(False)` may still mean that no interruptible work was active. Final
widget `close()` and `deleteLater()` remain on the manager's Qt
UI-owner thread. Methods should be safe when disconnected, partially
initialized, already stopped, or called more than once. The manager preserves
one-attempt termination/close errors and will not release shared runtimes after
uncertain cleanup.

A device whose `stop_scan`, `start_scan` or `force_stop` callback failed (or
whose manager connect or disconnect raised) is locked: the manager refuses
every later scan, queue, router or manual call of it with one sentence that
names the device and says what to do. It ends when the device is connected
again, from the Device Manager or from its own panel: Disconnect, then Connect.
The session host's panel watch reports both to the manager, and only a connect
that follows a moment without connection after the lock counts (old-style
panels are probed once a second, so the sentence says to wait a moment). A
driver without `is_connected` cannot be watched: there the sentence says to close ZMeter and start it again.
After a failed `stop_scan` the scan never took the device, so the next
successful `stop_scan` of that device (the next scan start) ends the lock too;
a failed `start_scan` or `force_stop` needs the reconnect. A device that is
removed or being torn down stays refused.

The reviewed registry supplies a 10,000 ms connection timeout by default. A
connection result other than literal `True` is failure. When an `is_connected`
probe is registered, it must also report true before the manager publishes the
device as connected. An asynchronous widget method must therefore be wrapped by
a bounded adapter that waits for its completion result; merely scheduling work
is not successful connection. The manager does not force-kill vendor threads.

After Enter ZMeter a device can be added while no scan and no queue runs, and
there is no runtime remove ([ADR 005](decisions/005-device-setup-and-json-config.md)).
So a device may be built, given its router and connected after the scan window
exists; its factory must not assume that it runs during startup.
Current driver readiness is indexed in [device_status.md](device_status.md).

### Cross-device commands

Direct imports or references between device modules are forbidden. Accept router injection through `configure_command_router(router, source_device=...)` when custom setup is needed, or use the injected `command_router`/`device_label` metadata. Prefer `DeviceCommandClient` for asynchronous catalog/read/write requests and correlate responses by request ID.

If `configure_command_router(...)` creates clients, signal connections, or other
state, the device must also provide an idempotent `detach_command_router()` that
closes those clients and reverses the attachment. A driver with additional
stored cross-device selections must expose them through its reviewed catalog
reference provider.

A composite device may expose `command_router_children()` so catalog rollback
can checkpoint and detach its full object graph. When an object implements
`configure_command_router(...)`, that hook owns router injection for all of its
descendants; core does not call child configure hooks again. Core still walks
`command_router_children()` while capturing and detaching state, so every
`detach_command_router()` in the graph must be safe when called repeatedly.

A registered device that stores cross-device selections must implement
`find_catalog_references(*, removed_setters, removed_getters,
removed_device_labels)`. It returns stable, human-readable descriptions for
every stored reference intersecting those full-channel or exact-label sets.
The hook must be side-effect free and include unresolved selections associated
with a removed device, not only channels currently exported by the catalog.

Router availability does not bypass device validation. A target write goes through the channel service and its safety gate with the write source `router`. A write that did not happen is an error response (`write_refused`) with the reason; `write_refusal(device, channel, value)` asks the gate without writing.

### Registration checklist

1. Add the package with widget, logic, hardware, optional UI, and device-local README.
2. Verify getter/setter signatures and units; ensure helpers are not accidentally discovered.
3. Define connect/disconnect, scan start/stop, force stop, termination, and partial-failure behavior.
4. Make optional imports safe when the device is not enabled.
5. Register a stable driver ID and constructor with its `address_kind` and `address_hint` (see "Address kind and hint"), then select stable instance labels and exact connection configuration in a local startup profile.
6. Add channel filters only when that profile needs a subset.
7. Review the scan ranges and device-local limits for matching labels, channels, units, and precedence.
8. Use the router for any cross-device operation.
9. Validate with mocks/unit/offscreen GUI before proposing a user-executed bench procedure.
10. Update environment, safety, structure, and device documentation where affected.

### Address kind and hint

Every registration's `DriverConfigSpec` names an `address_kind` from
`ADDRESS_KINDS` in `core/device_management/models.py` (`visa`, `com_port`,
`ni_device`, `kinesis_serial`, `vendor`, `none`) and an `address_hint`, the
short text shown next to the address field. It decides where the Device
Manager's address suggestions come from ([ADR 005](decisions/005-device-setup-and-json-config.md),
decision 4). The optional `search_filter` narrows Search results to the
driver's device type where Search can tell it: the serial prefix for
`kinesis_serial` (`"55"` for K10CR1) or a part of the product type for
`ni_device` (`"6423"`); a filter on any other kind is refused. The optional
`identity_contains` is the part of the identity answer that Connect requires
(declarative devices); leave it empty until a real connect has shown the
answer.
`tests/test_device_config_import.py` checks that every registration has a kind
and a hint.

## Channel filters and catalog changes

The startup profile may supply setter/getter allowlists. `None` exposes all valid methods; unknown requested names are ignored. Support profile filtering rather than removing useful public methods for one lab.

Catalog changes (artificial-channel and Shift Compensation edits) are
definition preserving. A device or channel must not
be removed from the active session while it is referenced by an executable
available/queued/manual/active scan configuration, detached queue worker, an
artificial-channel configuration, or a device-owned reference. Completed Past
items and the available-scan template are retained for diagnostics but do not
block removal. Core code must not rename, clear, or substitute stored channels.

## Device logs

Every active device widget should provide an operator-facing device log. Use
the shared `zui.device_log` presentation helper where practical so logs are
read-only, timestamped with severity, auto-scrolling, limited to 500 in-memory
entries, approximately eight lines high by default, and vertically resizable.
The generated panel of a declarative device already contains this log; it
shows connection results, `unlimited` warnings, failed calls, and "state
unknown".

Log connection and disconnection, errors, warnings, and important device or
lifecycle events. Routine successful set/read results, raw successful vendor
return codes, and repeated polling samples normally belong in dedicated UI
fields or signals rather than the log. Device logs remain in memory unless a
separate persistence requirement is explicitly approved.

The Main Window System Log is a separate application-level surface. Device
widgets must not forward routine connection chatter, commands, readbacks,
polling, ramps, or repeated device status into it. Core may record only events
that affect the application session as a whole, such as enabled-device startup
outcomes, catalog failures, global configuration errors,
and unsafe lifecycle/shutdown results. Device panels remain authoritative for
manual connection results and device-specific diagnosis.

## Dependencies and configuration

- Guard optional vendor imports so mock-only and unrelated-device use can start without every driver installed.
- Separate Python packages from system drivers, SDKs, DLLs, bitness requirements, and environment variables in the device README.
- Keep VISA resources, NI device names, serials, calibration paths, lab limits, and backup paths in startup/profile or device configuration—not shared core code.
- Never commit credentials, private endpoints, or redistributable vendor binaries without an explicit policy decision.
- Fail with a precise dependency/configuration error; do not silently select another real resource.
- When a startup-only driver retains panel-driven connection, its reviewed
  `configure_instance(instance, connection)` hook may copy the validated
  address/device name/serial into existing UI controls on the owner thread. It
  must not import a vendor runtime, enumerate, connect, or perform device I/O.
- A registration that supports profile startup supplies a separate
  `startup_connect(instance, connection, timeout_ms)` callback. `True` means a
  confirmed synchronous connection, `False` means immediate failure, and
  `None` means an existing asynchronous request was accepted. Profile startup
  catches per-device construction and connection failures and continues in
  order. The strict `connect` callback remains transactional and is not
  replaced by this best-effort path.
- For a declarative device, `declarative_registration` supplies both hooks:
  `configure_instance` shows the address in the panel, and `startup_connect`
  submits the connect to the Runner and returns `None`.

## Minimum validation

For a declarative device, the SDK, the Runner, the panel, and the bridge have
their own tests ([testing.md](testing.md)). The device's tests cover its driver,
its declaration, and the device behind a real `Runner` with a fake or simulated
driver, as `devices/sim_device/tests/` does. The levels below apply to both
styles.

- **Static:** compile changed Python; parse/load changed UI XML; verify optional imports fail clearly.
- **Unit/mock:** discovery exposes exactly intended signatures; disconnected calls fail safely; finite/range checks preserve state; connect/disconnect are repeatable; fault/timeout paths propagate; ramps stop at the last completed point.
- **Offscreen GUI:** widget loads, signals update state, long work does not block UI, closing/reopening does not accidentally disconnect if hide-on-close is intended, and `terminate_dev()` releases resources.
- **Integration simulation:** scan start/stop, grouped operations, router catalog/read/write, and shutdown work with simulated transports.
- **Hardware bench:** user only. Include controlled connection, read, bounded write/ramp, timeout, stop/abort, disconnect, and post-test safe-state checks in the device README.

Agents must never execute real-device discovery, connection, configuration, reads/writes, reset, disconnect, or bench tests. Label the exact proposed procedure **User-executed hardware test**.

