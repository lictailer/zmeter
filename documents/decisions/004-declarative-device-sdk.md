# 004: Declarative device SDK

- Status: Accepted
- Date: 2026-11-04
- Amended by: [ADR 005](005-device-setup-and-json-config.md) (2026-12-09): `identify()`, `identity_contains`, address only at connect, connect sequence
- Amended 2026-12-18: `Ramp.threshold` and `Device.runtime_services` (section 12)
- Amended 2026-12-23: disconnect, terminate and program close write no safe value; only `Runner.force_stop()` does (decision 5, "Safe state")
- Owners: ZMeter maintainers
- Supersedes: none

## Context

[ADR 003](003-v2-architecture.md) sets the v2 strategy and the package layout.
This ADR records the device-layer decisions that phase 1 implements, so that
agents and reviewers have one reference while the packages are built.

Verified facts about the current code that shape the decisions:

- A device is a widget plus a logic class plus a hardware class plus a
  registration. Adding one parameter touches the hardware method, the logic
  setter, a dedicated signal, a job string in `run()`, the widget wiring, and
  the `.ui` file. The facts about one parameter (name, unit, limits, scannable,
  snapshot, array) are spread over method prefixes, `ARRAY_GETTERS`,
  `SNAPSHOT_GETTERS`, `scan_range_limits.json`, and READMEs.
- Whether a parameter can be scanned depends on how the widget passes the
  value. Several SR860 setters take no argument and therefore cannot be scanned.
- `MainWindow._discover_variables_dictionary` finds channels with
  `inspect.getattr_static` and exact signatures (`get_x(self)`,
  `set_x(self, value)`). Setup capture reads `type(logic).SNAPSHOT_GETTERS`. A
  proxy that answers `__getattr__` is therefore not discovered.
- Every snapshot getter is also exposed as a scan readout, because discovery
  exposes every `get_` method.
- Scan I/O failures must raise: `scan_logic.py` wraps getter and setter
  exceptions and stops the scan. Returning `None` or `False` would be treated
  as data.
- The device manager runs `request_startup_connections` on the UI thread and
  the other lifecycle callbacks on worker threads that must not touch widgets.
- Device limits are checked only on the scan path today; panels write straight
  to the logic (ADR 003, decision 4).

## Decision

### 1. A device is a declaration plus a driver

A declarative device is a Python class derived from `Device` in
`zcore.devices`. It contains no Qt, no threads, no signals, and no job
strings. The author writes the hardware calls (the existing `*_hardware.py`
layer is reused as `driver_class`) and a table of declarations. Everything
else is derived from the declaration: scan channels, snapshot list, limit
checks, units for data files, the control panel, and the registry entry.

`Device` defines:

- `driver_class`: the hardware class. A driver instance can be injected in
  tests.
- `connection = Connection(address=str, timeout_s=10.0)`: generates the
  registry `DriverConfigSpec`, the panel's address field, and the connect
  timeout.
- `connect(address, timeout_s)` and `disconnect()`. The default builds
  `driver_class` and calls its connect and disconnect.
- `identify()` (amended by [ADR 005](005-device-setup-and-json-config.md)):
  **mandatory**. One real read that returns a short identity text: the
  `*IDN?` answer for VISA, model and serial for Kinesis, the product type for
  NI, the device's own version or id command for serial devices. A device
  class without `identify()` is a declaration error when the class is
  created (phase 2 decision 6), so it cannot be registered. It may be a
  `driver_class` method name given as `identify = "idn"` or a method of the
  device.
- `identity_contains` (amended by ADR 005): optional text. When set, the
  identity must contain it (case-sensitive), otherwise the connect fails as
  "wrong instrument". Recommended for VISA devices; the texts come from the
  identity each device shows at its first real connect, not from memory
  (Search lists only and sends no `*IDN?`, ADR 005 decision 4).
- The address is given only at connect (amended by ADR 005): building a
  device opens nothing, and changing the address is disconnect, then connect
  at the new address.
- `stop_hardware()`: stops motion or ramping at the hardware. Required for any
  device that declares a ramp or a long action.
- Optional `write_many(values)` for grouped writes (nidaq AOs).
- Optional standard actions `reset()`, `self_test()`, `set_display(on)`, with
  fixed signatures.
- `Device.spec()` returns an immutable `DeviceSpec`, built once when the class
  is created.

### 2. Declaration types

All of these are Qt-free values in `zcore.devices`.

| Type | Meaning |
| --- | --- |
| `Parameter(dtype, *, unit, limits, get, set, scan, snapshot, poll, ramp, stable, safe, timeout, group, order, hidden, doc)` | One named value. `dtype` is `float`, `int`, `bool`, `str`, `Path`, or a `Choice`. `get` and `set` are driver method names or callables. |
| `Choice(options, settle_s=0.0)` | A fixed set of discrete states with labels (combo box in the panel), used as a `Parameter` dtype: `Parameter(Choice({"10 ms": 8, "30 ms": 9}), ...)`. Values are all numbers or all strings; the options are the limit. |
| `ArrayParameter(axes, shape, axis_values=None, unit=None, get, timeout=None)` | A long array read, at most two axes. Has its own timeout and is cancellable. |
| `MultiParameter(components, get, unit)` | Several values from one hardware read (SR860 X, Y, R, theta). |
| `Ramp(rate, interval=0.05, threshold=None)` | Stepped write. `rate` and `threshold` are numbers or names of other parameters (threshold amended 2026-12-18, section 12). |
| `Stable(tolerance, duration_s, timeout_s)` | Readout must stay inside the tolerance for the duration. |
| `Trigger(call, *, scan=True, long=False)` | A control channel where writing any finite value runs `call` once. The value is ignored and only recorded. This keeps today's behavior of `auto_focus_focus`, `auto_position_position`, `default_count`, and `default_slack_notification`. |
| `@action(label, long=False)` | A panel-only operation (homing, load reference). User actions take no arguments in phase 1. |
| `unlimited(reason)` | Explicit "no device limit" with a reason. |

Rules that hold for every declaration:

- A settable numeric `Parameter` without `limits` is a declaration error.
  `limits=unlimited("reason")` is the only way to state that a limit does not
  exist. It produces a warning in the device log at connect, in the same way
  as ADR 003 decision 4 ("a missing limit produces a warning during
  migration").
- `Parameter(str)` and `Parameter(Path)` are panel settings (a reference-map
  path, a save directory). They are never scannable.
- `snapshot=True` parameters must be numeric while the old setup-capture path
  exists, because they also become scan readouts.
- Units are part of the contract. Changing a unit later is a visible change of
  one declaration and appears in data files.
- `Parameter` stays small. New fields are added only for a concrete device.
- A reference to a hardware call (`get`, `set`, `Trigger.call`, an array
  `shape` or `axis_values`) is the name of a `driver_class` method or a
  callable that receives the device instance: `get(device)`,
  `set(device, value)`. A function defined earlier in the class body is such
  a callable.
- "Numeric" means `float`, `int`, or a `Choice` whose values are numbers.
  `bool` is not numeric; a flag that must be scanned or captured is declared
  as an `int` or a numeric `Choice`.
- Declaration names and `MultiParameter` component names share one name space
  per device. Names that the `Device` base uses (`connect`, `driver`, `spec`,
  the standard actions, ...) and names starting with `_` are reserved.

### 3. Validation at class creation

Declaration errors fail when the class is created, not when a scan runs:
names are unique across parameters, components, and actions; `get` and `set`
exist on `driver_class`; `scan` and `snapshot` parameters are numeric; limits
are finite with `low < high`; `safe` lies inside the limits; `ramp` appears
only on settable numerics; `poll > 0`; array axes are unique and at most two;
`Choice` options are non-empty and unique; a device with a ramp or a long
action implements `stop_hardware`. Also checked (phase 1, PR 3): `limits` only
on settable `float`/`int` parameters and `unit` only on numeric ones; `safe`
needs `set`; a ramped parameter needs `get` (the ramp starts from the read
value), and a ramp rate given by name refers to another readable `float`/`int`
parameter; references accept the call (`get` with no value, `set` with one);
user actions take no arguments besides `self`, and standard actions are
defined by name without `@action`; the default `connect` needs a
`driver_class` that is built without arguments and has
`connect(address, timeout_s)` and `disconnect()`, otherwise the device
overrides them. A subclass inherits declarations in attribute-lookup order; an
attribute set to a non-declaration hides an inherited one.

### 4. Result type

Every call to a device returns `Result(status, value=None, reason="")` with
status `ok`, `timeout`, `cancelled`, `failed`, or `unknown`. There are
constructors for each status. Callers that need data (the scan bridge) turn
every non-ok result into an exception that names the status; they never
return `None` or `False` to the scan.

### 5. The Runner owns threads, ordering, and lifecycle

- One Runner thread and one priority queue per device instance. Priorities, in
  order: stop, scan, panel, polling. FIFO within a priority.
- `submit(op, priority)` returns a future of `Result`. Synchronous `get`,
  `set`, `call`, and `set_many` are built on it. Every write records its
  source (scan, panel, poll, test).
- A call made from the Runner's own thread (an action that reads a parameter)
  runs inline instead of deadlocking.
- **No automatic retries.** A timeout returns `Result.timeout`, and the device
  state becomes "state unknown" until the next successful read. The stuck
  driver call is not killed; its late result is logged and discarded.
- Device states: disconnected, connecting, idle, busy, error, state unknown.
- **Device limits are checked in the Runner** before any driver call, for every
  source including the panel. Values must be finite and inside the declared
  limit; a rejection returns `Result.failed(reason="outside device limit")`
  and never reaches the driver. Until the SafetyGate exists (phase 2) the
  Runner is the place of this check. Scan limits (`scan_range_limits.json`)
  are unchanged.
- Ramps run in the Runner, step by step at `Ramp.interval`. Each step passes
  the same limit check, checks the cancel flag, and emits progress. An
  interrupted ramp returns `Result.cancelled` with the last written value.
- `force_stop()` bypasses the queue: it sets the cancel flag, calls
  `stop_hardware()` directly on the caller's thread, drops every queued
  operation, and reports where each ramping parameter actually stopped.
  **Driver requirement:** `stop_hardware()` must be safe to call while another
  driver call is in progress.
- Polling follows `poll`, runs at the lowest priority, has at most one pending
  poll per parameter, and can be paused and resumed (nested) for scans.
- Safe state: after a force stop (`Runner.force_stop()`), and only then, the
  Runner writes each declared `safe` value through the normal limit and ramp
  path. Only parameters that declare `safe` are touched. A failure is logged
  and leaves the device "state unknown". Amended 2026-12-23 (owner's rule of
  2026-12-11): disconnect, terminate and program close write no safe value
  and leave every output exactly where it is, because some setups have no
  real safe value. The first version of this decision also wrote the safe
  values on disconnect and terminate.
- `MultiParameter`: one hardware read fills every component, with a bounded
  cache age.
- `wait_stable(name)` honours `Stable` and is cancellable.

Made precise by the Runner core (phase 1, PR 4, `zcore/runner.py`):

- Every operation has a deadline counted from submission: the parameter's
  `timeout`, the array's `timeout`, an explicit timeout passed by the caller,
  or the Runner default (10 s). An operation that has not started by its
  deadline never runs and returns `Result.timeout` without changing the
  device state (waiting in the queue is not a device fault). One that is
  still running returns `Result.timeout` and the device becomes "state
  unknown". So a caller that was told "timeout" never sees its write happen
  later, unless the driver call had already started.
- "State unknown" is set by a timeout or a driver exception, and cleared only
  by a successful read; a successful write does not clear it. A limit
  rejection never reaches the driver and does not change the state.
- Before the driver is called, a write is checked and converted to the
  declared type: finite numbers only, inside the limits, an `int` accepts an
  integral float (`3.0`), a `Choice` accepts one of its values, `bool`, `str`
  and `Path` accept only their own type (a `str` for `Path`). Out-of-range,
  non-finite and not-an-option values return a reason starting with "outside
  device limit"; wrong types return "invalid value". A `Trigger` accepts any
  finite number. `set_many` checks every value first and writes nothing if
  one is refused; it uses `write_many` when the device has it.
- A write to a parameter that declares a ramp is never written in one step
  (PR 5 adds the ramp; PR 4 refused such writes).
- Scan admission is `begin_scan()` and `end_scan()`, both idempotent. While a
  scan holds the device, connect and disconnect from the panel are refused,
  and `reset()` and `self_test()` are refused from every source. Every other
  panel call works and takes turns with the scan on the Runner's thread
  (amended 2026-12-30, owner's rule: settings stay usable during a scan, for
  example a lock-in's sensitivity; before, panel writes and actions were
  refused). The time a scan call waits behind a panel call, for example a
  ramp, does not count against its timeout. `begin_scan()` waits with a bound
  for a panel call in progress and returns False if it does not finish in
  time.
- A connect is bounded by `Connection.timeout_s` plus 2 s, so a driver that
  honours its own timeout fails first. A connect that times out leaves the
  device in "error"; if it succeeds late, the Runner disconnects again so the
  state stays truthful. A disconnect drops every queued operation and runs
  next. `shutdown(timeout_s)` cancels queued work, disconnects, and joins the
  worker with a bound.
- Events are delivered in the order they happen, from one of the Runner's
  threads, before the caller's future completes. A subscriber must return
  quickly and must not wait on the Runner; the Qt layer re-emits events
  through queued signals.

Made precise by ramps, stops and polling (phase 1, PR 5, `zcore/runner.py`):

- A ramp reads the start value, checks the target, then writes equal steps of
  at most `rate * interval` (an `int` parameter skips repeated values). Each
  step passes the limit check and publishes `Progress`. The declared rate is
  an upper bound: a step waits for the rest of its interval after the write,
  so slow I/O makes the ramp slower and never the steps larger. No readback
  is compared per step (the v1 SR860 ramp stopped on readback rounding). A
  ramp rate given by name is read at the start and must be a positive
  number. The deadline of a running ramp moves to one timeout after each
  step, so a long ramp is bounded per step, not as a whole; a step that times
  out ends the ramp, and no later step is written.
- `cancel()` stops a ramp or a stable wait at its next step, without calling
  `stop_hardware()` and without safe values (a panel's ramp Stop). A stopped
  ramp returns `Result.cancelled` with the last written value; the device
  state stays known. A disconnect also stops a running ramp before it runs.
- `force_stop()` drops every queued operation, from every source, because a
  write queued before the stop must not undo it. A read in progress is
  answered `Result.cancelled` at once (its late result is discarded);
  `stop_hardware()` is called only while the device is connected or
  connecting. After waiting with a bound for the operation in progress, it
  queues the safe state at stop priority: the safe values, then a read of
  every parameter. Until that read succeeds the device is "state unknown".
  It returns a `StopReport` (hardware result, interrupted ramps with their
  last written value, whether the device quiesced in time, and the future of
  the safe state). It blocks, so it is never called on the GUI thread.
- Polling is scheduled by the watchdog thread, only while connected. A poll
  that cannot start by its deadline is dropped without a log line, and a
  poll that keeps failing with the same reason is logged once. `begin_scan()`
  pauses polling and `end_scan()` resumes it; both publish `ScanAdmission`.
  `pause_polling()` and `resume_polling()` nest, and cannot lift the scan's
  own pause.
- Safe values are written in declaration order through the limit and ramp
  path, after a force stop only. A failed safe value fails the safe state
  and leaves the device "state unknown". Disconnect and shutdown write none
  (amended 2026-12-23), so their result no longer depends on a safe value.
- A `MultiParameter` read is cached per source: each component is served
  once from one hardware read, within `multi_cache_age_s` (default 1 s).
  Reading a served component again, or any write, action or lifecycle step,
  reads the hardware again. Sources never share a read, so a scan never gets
  a value read before its own step.
- `history(name)` answers the last value written to a parameter since the
  connect, whoever wrote it, without a queue entry or a driver call (phase 2
  U2, [ADR 006](006-channel-layer-and-safety-gate.md) section 13). A
  parameter not written yet is read once.
- `Operation.ramp_together(values, group, index)` ramps parameters in step
  with other Runners (phase 2 U3, ADR 006 section 14). It obeys the same
  limit checks, cancellation, deadline and history rules as a single ramp;
  the rate and threshold are the declared ones, the steps come from the
  group.
- `wait_stable(name)` runs on the caller's thread and reads through the
  queue, so the device stays free between readings. Every reading must lie
  within the tolerance of a target (by default the last value written
  through this Runner), or, without one, within the tolerance of each other,
  for `duration_s`. It ends with `Result.timeout` after `timeout_s` (not a
  device fault) or `Result.cancelled` on `cancel()` or `force_stop()`.

Device lifecycle, the same for every device. The author writes only the
hardware calls.

| Step | What the Runner does | What the device author writes |
| --- | --- | --- |
| Connect | state connecting; `device.connect(address, timeout)` on its thread; `identify()` inside the same connection timeout; the identity check against `identity_contains` (skipped once, and logged, when the connect is called with the override); reads every readable parameter once so the panel starts filled; logs missing device limits; state idle. If `identify()` fails or the identity is wrong, the driver is disconnected, nothing else is sent, and the state is error with the reason ("wrong instrument" for a wrong identity). The identity is cleared on disconnect (amended by ADR 005) | `connect()` (default builds `driver_class` and calls its connect), `identify()` |
| Disconnect | drains the queue, cancels ramps, `device.disconnect()`, state disconnected. No safe value is written; the outputs stay where they are (amended 2026-12-23) | `disconnect()` |
| Reset, self-test | standard actions, refused during a scan; after reset every parameter is read again | optional `reset()`, `self_test()` |
| Scan prepare and restore | pauses polling and refuses connect, disconnect, reset and self-test; accepts them and resumes afterwards (amended 2026-12-30) | nothing |
| Force stop | cancel flag, `stop_hardware()` without queueing, safe values (`force_stop()`); scan Stop uses `halt()`: no safe values, scan writes latched | `stop_hardware()` |
| Timeout or error | state unknown until the next successful read, shown in the panel | nothing |
| Terminate | disconnect (no safe values, amended 2026-12-23), thread stopped with a bound | nothing |

### 6. Qt layer

- `zcore/events.py` has a thread-safe `EventBus` with frozen events
  (`ValueChanged`, `StateChanged`, `LogEntry`, `Progress`). A failing
  subscriber is logged and never affects the publisher or other subscribers.
- `zui/event_bridge.py` re-emits events to the GUI thread through queued
  signals.
- `zui/auto_panel.py` builds a control panel from the `DeviceSpec`. Panel
  calls are always asynchronous: a button submits to the Runner and returns,
  and the result arrives as an event. While a scan has the device, polling
  pauses ("Live readings paused during scan") and only the connection row,
  Reset and Self-test are disabled; a finished change is emitted as
  `panel_changed(str)` and the scan writes it to its log with the point
  number (amended 2026-12-30). A device that needs a custom display
  (waveform, camera view) subclasses `AutoPanel` and adds only the special
  part.

| Declaration | Widget |
| --- | --- |
| numeric with limits and unit | spin box with range and unit suffix, Set and Read buttons |
| `Choice` | combo box |
| `bool` | check box |
| `str` / `Path` | line edit |
| read-only `Parameter` | value label, refreshed by polling events |
| with `ramp` | Ramp button with progress and Stop |
| `ArrayParameter` | curve (1 axis) or image (2 axes) preview |
| `MultiParameter` | one value label per component |
| `Trigger` | button |
| `@action` and standard actions | button; long actions show busy and Stop |
| every device | address field, Connect / Disconnect, state line, device log |

The AutoPanel needs the device-log helper, so `core/device_log.py` moves to
`zui/device_log.py` without a re-export (phase 1, PR 6). `core` and the
old-style device panels import it from there.

Made precise by the Qt layer (phase 1, PR 6, `zui/event_bridge.py`,
`zui/auto_panel.py`):

- The bridge hands every event, and every `post(item)`, to the GUI thread
  through one queued connection, also for events published on the GUI thread,
  so the panel sees them in publication order. It unsubscribes on `close()`
  and when it is deleted.
- Every write is an explicit Set button (Ramp for a ramped parameter); editors
  never write on change. A readable row also shows the last reported value in
  a label. Editors are filled only from the Runner's own reads (after connect
  and reset), so polling never overwrites what the user is typing.
- Parameters are grouped by `group` (none: "Parameters", with the
  multi-parameters), rows with an `order` first, then declaration order.
  Arrays go to "Arrays"; triggers, actions and standard actions to "Actions".
  An `unlimited` float gets a spin-box range of ±1e9.
- A call that ends without success is logged from its future (through the
  bridge), unless the Runner already logged the same reason.
- A ramp's Stop calls `runner.cancel(reason)`; a long action's or long
  trigger's Stop calls `runner.force_stop()` on a daemon thread. Stop and Read
  buttons are never disabled; during a scan the address, Connect /
  Disconnect, Reset and Self-test are disabled.
- Customization: `add(widget, group)`, `hide(name)` removes a row as if it were `hidden=True`
  (`hide()` without a name is `QWidget.hide()`), `widget_for(name)` returns
  the row widget; its parts have object names such as `<name>_set`.

### 7. Bridge to the old core

Until the channel layer (phase 2) reads declarations directly, a declarative
device must look to the registry, `DeviceManager`, `MainWindow` discovery, the
router, and setup capture exactly like an old-style device. The bridge lives
in `zui/bridge/` and has three parts:

- **Logic facade.** `make_logic_facade(device_cls, runner)` builds one real
  subclass per device class with `type()` (not a `__getattr__` proxy).
  It provides `get_<name>()` for scan readouts, snapshot parameters, and
  `MultiParameter` components, and `set_<name>(value)` for scan control
  parameters and triggers, plus array getters with shape and axis-value
  methods, and the class tables `ARRAY_GETTERS` and `SNAPSHOT_GETTERS`. Each
  call goes to the Runner at scan priority and waits up to the parameter
  timeout. A non-ok `Result` raises `DeviceOperationError` naming the status.
- **`BridgeWidget(AutoPanel)`** has `.logic` and the lifecycle methods the
  registry calls. `stop_scan()` pauses polling, closes panel admission, and
  waits with a bound for an in-flight panel call; it returns `False` if the
  device cannot be quiesced in time. `start_scan()` reopens admission and
  resumes polling only if it was running. Both are idempotent and touch no
  widget directly.
- **`declarative_registration(...)`** returns a complete `DriverRegistration`.
  The device module is imported lazily by the factory, so the registry still
  imports no device. `connect` waits on the Runner future with the reviewed
  timeout. `startup_connect` runs on the UI thread, submits to the Runner, and
  returns `None`. `is_busy` and `is_connected` read the Runner state;
  `terminate` shuts the Runner down with a bound (it disconnects and writes
  no safe value, amended 2026-12-23).
  (The `runtime_mutation_allowed` flag this paragraph used to mention was
  removed with runtime add and remove in phase 2 PR 4, ADR 005.)

The generated `get_`/`set_` methods, the class tables, and the old-style
lifecycle methods of `BridgeWidget` exist only so that the old core can use
new devices. This is the "zui bridge adapter" transition interface of ADR 003,
removed at the end of phase 5. From phase 2 the channel layer reads the
declarations directly. Channel names stay `<device label>_<parameter name>`.
During migration a parameter keeps the suffix of its old `get_`/`set_` method,
so saved scans and queues keep working.

Made precise by the bridge (phase 1, PR 7, `zui/bridge/`):

- The facade class is built once per device class and named `<Device>Logic`.
  Array metadata methods are `array_shape_<name>()` and
  `array_axis_values_<name>()` (never `get_`, so they are not channels); they
  read through a new Runner operation, `Operation.array_info(name)`, which
  returns the current shape (a fixed shape without a driver call) and axis
  values. Axis values given as one sequence per axis become the
  `{axis: values}` mapping `core.array_getters` accepts.
- Facade setters return `None`, like old-style setters; scan reads and writes
  use `Source.SCAN` at scan priority, also when setup capture reads a snapshot
  parameter.
- `declarative_registration(driver_id, module, class_name, *, panel=None,
  address_type=str, connect_timeout_ms=10_000, aliases=())`. The registry must
  not import the device, so the address type is repeated in the registration
  and the factory refuses a device whose `Connection.address` differs. `panel`
  is a dotted path to a `BridgeWidget` subclass; it cannot live in the device
  package (layering rule 5). The plan's `runtime_service` argument is left out
  until a declarative device needs a shared runtime (phase 5), to avoid an
  unused interface (added 2026-12-18 as `runtime_services`, section 12). The Runner is named after the driver ID.
- `connect` waits on the Runner's connect with the registry timeout and returns
  literal `True` or raises with the result's reason. `startup_connect` shows
  the address, submits the connect and returns `None`; like every asynchronous
  start-up driver, the manager then keeps the device "pending", so setup
  capture does not list it until the manager records a connection.
- `force_stop` (the old core's force stop: scan Stop, restart, application
  shutdown) calls `Runner.halt()` and raises only when `stop_hardware()`
  fails; see the review changes below. `terminate_dev` shuts the Runner down
  (disconnect; no safe values, amended 2026-12-23) and raises if it does not
  stop within 10 s. `is_busy` is the Runner's busy flag (a poll counts).

Changed after the phase 1 review (follow-up PR to #57-#62):

- **Scan Stop halts and keeps the outputs.** The old core calls every
  device's force stop on a scan Stop, on a restart and at application
  shutdown, from the GUI thread, before it sets the scan's stop flag. For a
  declarative device that is `Runner.halt()`: it stops a ramp or stable wait
  at its next step, drops queued writes, ramps and actions (reads stay), calls
  `stop_hardware()`, and returns at once without waiting for the call in
  progress and without writing safe values, as an old device's force stop
  preserves the last confirmed state (`device_contract.md`). Safe values are
  written only by `Runner.force_stop()`, which stays the panel's emergency
  stop (long action or trigger Stop); disconnect and terminate write none
  (amended 2026-12-23).
- **Stop is latched for the scan.** After `halt()` or `force_stop()` the
  Runner refuses writes and actions from the scan source until the scan
  engine's next `begin_scan()` or `end_scan()`; reads stay allowed and the
  operator's panel writes are not affected. A scan thread that has not seen
  its stop flag yet therefore cannot move the device again.
- A scan write that `halt()` cancelled part way (a ramp) returns to the scan
  like an old device's aborted ramp instead of raising, so a user Stop is not
  recorded as a scan error. A write refused by the latch still raises (no
  data point at a value that was never written); the window is the few
  milliseconds between the halt and the stop flag.
- `cancel()` also stops a ramp that is still waiting in the queue: a job keeps
  the cancel generation of the moment it was queued.
- Safe values being written (the safe state after a force stop) ignore
  `cancel()` and `halt()`; only `force_stop()` and their own deadline stop
  them. After a failed safe state the device stays "state unknown" until each
  failed parameter has been read again; an unrelated read, a poll or a cached
  MultiParameter component no longer clears it. (Until 2026-12-23 a
  disconnect and a terminate wrote safe values too, and a disconnect whose
  safe values failed returned `failed`.)
- A device read outside its limits can be ramped back: the steps between the
  read value and the nearer limit are allowed because they only move toward
  the allowed range (logged as a warning); every other step is still checked.
  The safe state uses the same path.
- `shutdown()` keeps waiting past its bound while the driver's disconnect
  is still in progress, until it ends or reaches its own deadline. (Until
  2026-12-23 this covered a disconnect that was still ramping safe values.)
- `BridgeWidget.route_commands_in_background` is True: the router calls a
  declarative device off the GUI thread, because every facade call only waits
  on the Runner.

### 8. Virtual channels reuse the same value types

Virtual channels (artificial, Shift Compensation, `default_wait`) are not
`Device` classes. They have no driver and no Runner. They are introduced in
phase 2, and this ADR fixes only that they describe themselves with the same
value types as physical parameters (unit, limits, `Ramp`, `Stable`,
`Trigger`). A physical channel's description is built from its `Parameter`;
a virtual channel declares the same fields plus `depends_on`. Scans, the
SafetyGate, the UI, and file metadata then see one kind of channel
description. A virtual write passes its own limit, and then each physical
write passes the device limits. Phase 1 builds no virtual channel.

### 9. What is reserved now and what lands later

| Interface | Phase 1 delivers | Later |
| --- | --- | --- |
| Discrete states (707 switch matrix, relays) | `Choice(options, settle_s=...)` with labels; combo box in AutoPanel | Interlocks in the SafetyGate (phase 2); scanning by label with ScanPlan (phase 3) |
| Output enable and safe state | Standard `output_enabled` parameter; `Parameter(safe=...)` applied by the Runner after a force stop only (not on disconnect or terminate, amended 2026-12-23) | Panels of migrated devices (phase 5) |
| Wait until stable | `Stable(tolerance, duration_s, timeout_s)`; `Runner.wait_stable(name)` | "Wait until stable" in the executor (phase 3) |
| Several values per read | `MultiParameter`; one hardware read per point | none |
| Long array reads | `ArrayParameter` with its own timeout and cancellation | Block writes in storage (phase 4) |
| Self-test, reset, display off | Standard actions `self_test()`, `reset()`, `set_display(on)`; AutoPanel buttons; reset and self-test disabled during scans | One-click display off and dark theme (phase 2) |
| Grouped writes (nidaq AOs) | Optional `Device.write_many`; `Runner.set_many` | `ChannelService.write_many` (phase 2) |
| Serial text protocols | Not in phase 1 | A helper shaped by the first serial device migrated (phase 5, batch 3) |
| Virtual channels | Type reuse only (decision 8) | `VirtualChannel` in phase 2 |

### 10. Coverage of today's device patterns

| Pattern in zmeter today | Example | Declaration |
| --- | --- | --- |
| Scalar read (`get_x`) | SR860 X, nidaq AI | `Parameter(float, get=..., scan=True)` (read-only) |
| Scalar write (`set_x`), usually with readback | Keithley voltage, nidaq AO | `Parameter(float, get=..., set=..., limits=..., scan=True)` |
| Write that ramps | SR860 amplitude, mock ramp channels | `ramp=Ramp(...)` |
| Write that waits until stable | attoDRY T_stable, X3 wavelength_stable | `stable=Stable(...)` |
| Trigger (value ignored) | auto_focus focus, Slack ping | `Trigger(...)` |
| Array read | Andor spectrum and image, mock frame | `ArrayParameter` |
| Several values from one read | SR860 X/Y/R/theta | `MultiParameter` |
| Setup-capture readings (`SNAPSHOT_GETTERS`) | SR830 sensitivity | `snapshot=True` |
| Monitor timer in a panel | OptiCool temperature | `poll=...` |
| Fixed set of settings | time constant, range | `Choice(...)` |
| Panel-only operations | homing, load reference | `@action` or a non-scan `Parameter` |
| Custom display | nidaq waveform, Andor camera view | `AutoPanel` subclass |
| Virtual channels (artificial, Shift Compensation, `default_wait`) | none | Not device declarations (decision 8) |
| Coordinators that drive other devices | auto_focus, auto_position | Not migrated; they use `ChannelService` after phase 2 |

### 11. Scope and transition rules

- Phase 1 adds the SDK, the Runner, the Qt layer, the bridge, and one new
  declarative mock (`sim_device`). It changes no existing device, no
  `MainWindow`, no scan engine, and no saved file. It writes no bench script
  and needs no real instrument.
- New devices are written in the declarative style from the moment `sim_device`
  exists. Old devices are migrated in phase 5, one at a time, each with a
  reviewed declaration and a user-executed bench check before merge.
- New declarative devices import only `zcore.devices` and their own vendor
  library (ADR 003, decision 3). `zui` imports no device, and imports `core`
  only from `zui/bridge/`.
- Transition interfaces are listed in ADR 003 with their removal conditions.
  This ADR adds the wording of the `zui` bridge adapter (its three parts, as in
  decision 7). The second phase 1 interface, `mockDevice` importing the
  simulator from `devices/sim_device/`, is added to ADR 003 in the pull request
  that moves the simulator.

### 12. Ramp threshold and runtime services (amended 2026-12-18)

Added for the first real declarative instrument (Keithley 2450):

- `Ramp(threshold=...)`: a number `>= 0`, or the name of another readable
  `float`/`int` parameter, read at the start of every ramp like a named
  rate. When the target is within the threshold of the read start value,
  the ramp is one write of the target; otherwise it steps as before. `None`
  and `0` always step. A named threshold that is not a number `>= 0` fails
  the ramp before any write. The start value is still read first, so a value
  changed on the front panel is never skipped over by more than the
  threshold. This replaces the `rampThreshold` idea of dsyff/sm and lets a
  scan with small steps write each point once.
- `Device.runtime_services`: a tuple of shared runtime service names (today
  only `visa`). The default `connect` builds `driver_class(**runtime)`, where
  `runtime` maps each declared name to the shared service, so a VISA device
  uses the one `ResourceManager` of `core/shared_runtime`.
  `declarative_registration(..., runtime_services=(...))` repeats the tuple
  because the registry must not import the device; the factory refuses a
  device class whose tuple differs. This is the `runtime_service` argument
  that section 7 left out until a device needed it.

## Consequences

- Writing a new device becomes a hardware layer plus a table of declarations.
  The default panel works on the first day; custom panels are optional.
- Device limits finally apply to every write from every source for declarative
  devices, including the panel. Old devices are unaffected until migrated.
- Every scan read of a declarative device becomes a thread hop and a future.
  Phase 1 measures the per-point overhead on `sim_device`. If it matters, a
  direct scan-priority path can be added inside the Runner without changing
  any device.
- Two device styles coexist for months. `device_contract.md` documents both and
  marks the old one as legacy (phase 1, PR 10). Phase 5 deletes the old style
  and the bridge.
- The SDK shape is fixed early and later devices depend on it. The mitigation
  is few `Parameter` fields, reserved interfaces that are declared but not
  over-built, and tests that declare SR860-, SR830-, K10CR1-, and nidaq-like
  devices against fake drivers before anything else uses the SDK.
- A migrated device must keep its parameter names, so channel ids in saved
  scans and queues stay valid.

## Alternatives considered

- **Keep the widget-first structure and add helper functions.** Rejected: the
  per-parameter boilerplate and the scattered facts stay, and limits still
  cannot be enforced for panel writes.
- **A proxy logic object using `__getattr__`.** Rejected: channel discovery
  uses `inspect.getattr_static` and setup capture reads class attributes, so a
  proxy is not discovered. The facade is a real class built with `type()`.
- **Use QCoDeS or PyMeasure directly.** Rejected for now: the lab's scan
  engine, file format, and safety rules are specific, and the declaration
  style here follows the same idea with fewer concepts. This can be revisited
  once the SDK has real users.
- **Automatic retries on timeout.** Rejected: a retried write to an instrument
  in an unknown state can repeat a motion or a source change. The device is
  marked "state unknown" instead and the user decides.
- **Per-device threads written by each author (status quo).** Rejected:
  stop, force stop, ramp cancellation, and polling conflicts are reimplemented
  on every device. One tested Runner replaces them.
- **Build a serial text-protocol helper in phase 1.** Deferred: it would have
  no user. Its API should be shaped by the first serial device migrated.

## Validation implications

- Static and unit: every declaration validation rule has a failing case; the
  Runner tests are Qt-free and threaded tests are repeated many times to flush
  out races; `tests/test_layering.py` enforces the import rules for `zcore`,
  `zui`, and declarative devices.
- Offscreen GUI: AutoPanel widgets per declaration type, GUI-thread updates,
  settings usable and connection controls disabled during scans.
- Integration (simulation): the bridge is tested through the real `MainWindow`
  discovery, `DeviceManager`, and setup capture, not fakes of them. The same
  scans on `mock_device` and `sim_device` produce identical data.
- Hardware: no phase 1 change needs a real instrument. When a real device is
  migrated (phase 5) its declaration (limits, ramp rates, safe values,
  `stop_hardware`) goes through code review, and a user-executed hardware bench
  check is required before merge.
