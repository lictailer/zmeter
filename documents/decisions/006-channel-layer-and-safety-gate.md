# 006: Channel layer and safety gate

- Status: Accepted
- Date: 2026-12-11
- Owners: ZMeter maintainers
- Supersedes: none (amends ADR 003's transition interfaces, see "Relation to earlier ADRs")
- Amended 2026-12-23: a missing scan limit stays a warning only, permanently (decision 9, check 4)
- Amended 2026-12-24 (phase 2 PRs 14 and 15): `depends_on` holds full names, the source `window`, and the pair rules of sections 7 and 8
- Amended 2026-12-24 (phase 2 PR 16): what the gate returns and checks, the panel path, and the audit log (section 9)
- Amended 2026-12-24 (phase 2 PR 17): what the Session holds, and that the windows take part in a catalog replacement (section 10); `write_info` and `read_info` are gone (section 1)

## Context

Every channel read and write of a scan, of a queue manual set and of the device
command router goes through two `MainWindow` methods, `write_info` and
`read_info`. They resolve a channel name such as `nidaq_0_AO0` to a reflected
`set_`/`get_` callable, check the scan range, remember the last value, and set
a global "skip the readouts of this point" flag when a scan range refuses a
write. The artificial channel keeps a second skip flag of its own.
`core/scan_logic.py` reaches all of this through the main window: `write_info`,
`read_info`, the artificial channel logic, the two skip flags, `equips` and the
value record (21 lines). The scan engine therefore cannot run without a
`MainWindow`, and a refused write is easy to miss:

- `write_info` returns `False` and logs only in the Scan Range window.
- A queue manual set ignores that result and reports success.
- The command router answers "ok" for a refused write.

Limits live in three places: scan ranges in `write_info`, hard-coded limits of
the two original channels inside the artificial channel, and device limits in
the Runner of declarative devices. Panels of old-style devices call their logic
directly and pass no check at all.

The long-term upgrade plan (phase 2, items 2.1 to 2.5) moves reads and writes
into a Qt-free channel service with virtual channels and one safety gate. The
phase 2 detailed plan splits that into call 3 (PRs 9 to 13, no behavior
change) and call 4 (PRs 14 to 18, where PR 16 is the one deliberate behavior
change). This ADR records the design of both calls before any code.

## Decision

### 1. Channel ids

- `ChannelId(device, name)` is a frozen dataclass in `zcore/channels/ids.py`.
  `.full` gives the compatible `"<device>_<name>"` string, so saved scans,
  queue files and analysis scripts keep their channel names.
- A full name is parsed only against the list of known device names, never by
  splitting on underscores. The **longest** device name that the full name
  starts with (followed by `_`) wins. Before phase 2 the first match in catalog
  order won; the two rules differ only when one device name is the start of
  another (`lockin` and `lockin_0`), where the old rule raised an error or
  depended on the order of the device list.
- Every caller uses this rule since PR 17, which removed
  `MainWindow.write_info` and `read_info`, the last users of the first match.

### 2. Channel spec

`ChannelSpec(id, kind, access, unit, limits, shape, origin)` in
`zcore/channels/specs.py`:

- `kind`: `scalar` or `array`; `shape` is set for arrays when it is known.
- `access`: `r`, `w` or `rw`.
- `unit`: the declared unit, or `None` when unknown (old-style devices).
- `limits`: the device limit (maximum range) as `(low, high)`, either side
  `None` for "no bound", or `None` when not declared.
- `origin`: `physical` (declarative device through its Runner), `virtual`
  (artificial channel, Shift Compensation, the system device) or `legacy`
  (old-style device through its reflected callables).
- `max_step` and `max_rate` reserve a step-size cap and a rate cap (decision 10
  of the phase 2 plan). No device sets them in phase 2 and nothing reads them.

### 3. Write result

Every write returns a `WriteResult(channel, value, status, reason, source)`
(`zcore/channels/results.py`). The status is one of:

| Status | Meaning | Effect in a scan |
| --- | --- | --- |
| `written` | The provider ran the write | none |
| `skipped` | The value is NaN; nothing was written | none (a NaN sweep value means "leave this channel") |
| `refused` | A limit or a virtual channel refused the value; nothing was written | the readouts of this point are recorded as NaN |
| `incomplete` | A compound write ran only partly (a compensated write whose correction failed) | none, as today |
| `aborted` | A force stop interrupted the write (an artificial ramp) | the scan stops, as today |

`reason` is a short text that starts with a fixed phrase for each refusal:
`outside scan limit`, `outside device limit`, `non-finite value`, or
`refused by <virtual channel>`. `written` is true only for `written`; only
`refused` makes the scan record NaN. A NaN skip is therefore never mistaken
for a refusal.

### 4. Write sources

Every write names its source: `scan` (sweep points and writes before or after a
level), `queue` (queue manual set), `router` (device command router, used by
coordinators such as autofocus), `panel` (a device panel), `window` (a one-off
set in a ZMeter window, today "Set Value" of the Artificial Channel window; it
passes the same checks as `queue`) and `bench` (an agent bench session,
reserved; see `documents/hardware_safety.md`). Call 3 records
the source on every write and in the `WriteResult`; the safety gate (PR 16)
uses it. Declarative devices receive the source in their Runner
events.

### 5. Channel service

`ChannelService` (`zcore/channels/service.py`) is Qt-free and has four calls:

- `read(channel)` and `write(channel, value, source)` for one channel;
- `read_many(channels)` and `write_many(values, source)` for one scan point.

`channel` is a `ChannelId`, or a full name that the service parses. The
`*_many` calls reproduce today's scan grouping exactly: devices run in
parallel, the channels of one device run in order, and later phases run after
the plain devices (today the compensated source group and then the compensated
target group for writes, and both compensated groups for reads). One thread
pool per session replaces a new pool per scan point (PR 13). A failure is
reported for the first failing device in submission order, after every other
device of that phase has finished, as today.

Scan point writes carry `scan_point=True`. A virtual channel may treat a sweep
point differently from a one-off write: the artificial channel remembers the
pending target of a pair that is split over two levels only for sweep points.
A one-off write to the artificial channel (a queue manual set, the router, a
scan's manual set before or after a level, an inner write of Shift
Compensation) keeps the artificial channel's answer since the experience
update, part 1: a value it refuses is a `refused` result, a ramp stopped by a
force stop is `aborted`, and neither is recorded (before, both were reported
as written). For Shift Compensation with an artificial channel as a mapping
source this means that a refused source value writes no target correction and
the compensated write reports false (before, the target was corrected although
the source had not moved).

The service owns the record of the last value read or written per channel
(today's `ChannelValueRecord`, moved to `zcore/channels/value_record.py`). It
records exactly what `write_info` and `read_info` record today.

### 6. Providers

The service reaches channels through providers, selected by device name:

- `LegacyProvider` wraps today's reflected setter and getter callables of
  old-style devices (and, until call 4, the artificial channel and Shift
  Compensation callables of the catalog). Its channels have origin `legacy`
  and no unit.
- `RunnerProvider` (PR 13) submits reads and writes of declarative devices to
  their Runner with the real source. Its specs come from the declaration (unit,
  limits, access, scalar or array). A Runner timeout or failure is an error, as
  today; a device-limit rejection is a `refused` `WriteResult`, so in a scan
  that point is NaN, as for a scan-range refusal. The facade's `get_` and
  `set_` methods stay for the old catalog until the end of phase 5.
- The **system device** (PR 13, `zcore/channels/system.py`) holds `wait`,
  `count` and `slack_notification`. Its device name stays `default`, so
  `default_wait` in saved scans and queue files keeps working. The Slack sender
  is injected.
- `VirtualProvider` (PR 14) holds virtual channels.

### 7. Virtual channels

A virtual channel has a `spec`, `depends_on: tuple[str, ...]` (full names,
because the device of a configured name may not be in the device list),
`read(ctx)` and `write(value, ctx) -> WriteResult`. `ctx` reads and writes only
the declared dependencies, and only through the service, so those writes pass
the same checks as any other write. A refusal of a dependency write is the
refusal of the virtual write, with the reason of the dependency.

The service orders a batch by dependency: a group with virtual channels runs
after the groups of the same point that hold a device it uses, directly or
through another virtual channel. Two virtual groups that use the same device
run one after the other: the artificial channel, then the compensated source,
then the compensated target. Other groups run in parallel as before. So two
groups that run at the same time never share a device.
A refused dependency write takes precedence over a partly done compound write:
a compensated write whose correction a limit refused is `refused` with the
reason of that channel (the source has moved), and `incomplete` stays for a
part that was skipped or stopped for another reason.

- The artificial channel is wrapped, not rewritten (PR 14): the coordinate
  transform and the ramp stay line for line, the three Qt signals become
  EventBus events, and `core/artificial_channel_logic.py` shrinks to a Qt
  adapter for the 2D window. The limits of the two original channels stay as
  the virtual channel's own limit. The two artificial channels are one coupled
  target: when one point writes both, the last write decides whether the
  target was reached. Sweep-point writes are recorded in the value record since
  PR 14 (before, only one-off writes were), so Shift Compensation with an
  artificial source reads the source again after a sweep moved it.
- Shift Compensation (PR 15): each `compensated_target_*` channel names its
  source in `depends_on`; the service derives the write order from the
  dependencies, and `COMPENSATED_WRITE_ORDER` is deleted. Plain writes to
  devices that a compensated channel does not use now run in parallel with it
  (before, every plain write ran first).
- Averaged readouts are not virtual channels; they stay in the scan engine.

### 8. When a scan skips the readouts of a point (call 3)

Call 3 keeps today's skip rules exactly. They move out of the main window into
the service and its providers; the scan engine reads them there:

- **Scan-range refusals.** Any write refused by a scan range, from any source,
  sets one flag. The scan engine consumes it after the writes of each point;
  when it was set, the readouts of that point are NaN. The flag is reset at
  scan start and end.
- **Artificial channel refusals.** A sweep-point write that the artificial
  channel refuses sets its own flag. The flag is not consumed: it stays set
  until the next artificial write that succeeds, and it is reset at scan start
  and end. When it is set, the readouts of the point are NaN and the lower
  levels are skipped, unless the lower level completes a pair that is split
  over two levels.

Two consequences of these rules are visible in recorded cases (PR 10) and are
kept unchanged in call 3:

1. A refused write before a level (`manual_set_before`) makes the first point
   of that level NaN, although that point's own writes passed.
2. When the last point of an inner artificial sweep is refused, the artificial
   flag stays set, and every following point of the outer levels is skipped
   with its whole inner sweep, until the scan ends.

Call 4 replaced both flags with per-point `WriteResult`s (PR 14 for the
artificial channel, PR 16 for limits): the readouts of a point are NaN exactly
when a write of that point, or a dependency write of it, was refused. That
ended the two consequences above. It is a behavior change and is listed for the
bench check after call 4.

Rules for the artificial channel since PR 14: when it refuses its target, the
readouts of that point are NaN and the lower levels are skipped, unless the
level below writes the other channel of the pair (since phase 2 U5: any level
below, with levels in between that do not write the pair). In that case the lower level
runs, and its points stay NaN until one of its writes completes the pair. A
scan-range or device-limit refusal of an original channel makes the point NaN
but does not skip the lower levels, as before.

Since the review of phase 2 every refused target skips the lower levels in the
same way, also one that a scan range or a device limit refused. Before, the
lower levels ran at the previous value and their rows and spectra were saved
under the refused one, although the question before the start and the report at
the end say that these points are NaN.

### 9. Safety gate (call 4, PR 16)

`SafetyGate.check(spec, value, source)` in `zcore/safety.py` is the single
check before every provider write. It returns the refused `WriteResult`, or
`None` when the value may be written. The order of checks:

1. A non-finite value is refused (`non-finite value`). A NaN sweep value is
   still a skip, not a refusal: the service handles NaN before the gate.
2. The device limit applies to every source (`outside device limit`).
3. The scan limit applies to every source except `panel`
   (`outside scan limit`). The writes of a virtual channel to its dependencies
   carry the source of the virtual write, so they are checked too.
4. A missing device limit is a warning, not a refusal, until every device is
   migrated (end of phase 5); then a device without device limits refuses to
   connect (ADR 003 decision 4). A missing scan limit is a warning only,
   permanently: a scan that writes a channel without a scan limit starts
   with one warning line and is never refused for it (owner's decision of
   2026-12-23, ADR 003 decision 4 as amended). Reason: a refusal would force
   a new user to set ranges for every channel before a first scan, and the
   ranges the user does set and the Artificial Channel limits protect the
   sample.

The gate may refuse more than the checks before it, never less. The Runner
keeps its own device-limit check behind the gate as a second line; both read
the same declaration. A limit rejection by the Runner (for example an option
the device does not have) is a refused `WriteResult` for every source; before
PR 16 only a sweep point's was, and any other write raised.

Panel writes of declarative devices (source `panel`) go through
`ChannelService.panel_write`, which checks the device limit, submits to the
Runner and returns its future at once. `MainWindow` hands it to each panel
(`AutoPanel.submit_write`); a panel opened before Enter ZMeter submits to the
Runner directly.

What a refused write does:

| Source | Effect |
| --- | --- |
| scan | The readouts of that point are NaN; the refusal is in the audit log and counted in the scan log |
| queue | The manual set ends as failed, with channel, value and reason in the queue log. By default the queue then stops after that item and keeps the items after it pending; it continues with the next item only when "Stop on failure" in the scan list is unticked (experience update part 1, which replaces "the queue continues" of phase 2 decision 8) |
| router | An error response with the reason (phase 2 decision 9; before PR 16 the answer was "ok"), so a coordinator such as autofocus stops as for any failed write |
| panel | The panel shows the reason; declarative devices only until their migration |

The audit log `data/write_log/zmeter_writes.log` records every refused write
and every write whose source is not `scan`, with time, source, channel, value,
outcome and reason. Scan writes that ran are not logged point by point. A write
of a virtual channel is one line; its reason names the channel that was
refused. A refusal is also one line in the main window's log; for the sweep
points of a scan that is one line per channel, and the scan log counts them.

Skipped points (experience update plan, item 2.2): before a scan starts, and
once before a queue starts, `zcore/channels/skip_count.py` counts the sweep
points that a limit will refuse and the operator chooses Run anyway or Cancel.
At the end the scan log lists the refused points of each channel. Points of
compensated targets are only in the end report.

### 10. Session catalog (call 4, PR 17)

`Session.channels` is a `SessionChannels`
(`zcore/channels/session_channels.py`), built after Enter ZMeter. It holds the
`ChannelService`, the `SafetyGate`, the artificial channel pair, Shift
Compensation, the scan ranges and the channel catalog
(`zcore/channels/catalog.py`, one immutable snapshot). What it needs from the devices (their channels, the call guard
of the device manager) comes through the `ChannelHost` interface, implemented
in `core/device_management/channel_host.py`.

The catalog is replaced as a whole when the artificial channel names, a Shift
Compensation mapping, the "Use in scans" ticks or the device list change. It
is built completely before anything changes.

A running scan does not refuse it (experience update part 3, items 3.3 and
3.4; before, it did, and so did a channel that any listed scan named):

- Refused during a shutdown or another replacement, and when the running work,
  an output or readback of an artificial channel, or a device such as
  autofocus uses a channel that would disappear.
- The **running work** is the running scan or queue item, a manual set and a
  Set in the Artificial Channel window. It uses the channels in its settings
  and what they reach (`zcore/channels/in_use.py`): the outputs of an
  artificial channel, the source and target of a compensated one, the channels
  a device moves itself.
- What the running work uses keeps its settings: an artificial channel that it
  uses or whose output it uses, an active mapping behind a compensated channel
  that it uses, and the scan range of a channel it writes
  (`ChannelInUseError`, "The running scan 'X' uses ..."). Everything else can
  be changed meanwhile.
- An active mapping that no running work uses can get a new table or fit
  without switching it off: the correction changes in one step, after the new
  fit succeeded. Its channels stay while it is active.
- Scans and manual sets in the list do not hold a channel. One warning line
  names them, their menus show the channel as unresolved, and they do not
  start until it exists again or another one is chosen. The menus of the
  running scan follow when it ends.
- Adding a device still needs an idle ZMeter, because it builds a driver.

The windows that list channels (scan list, menus, device buttons, command
router; `core/catalog_view.py`) take part in the replacement through the
`CatalogConsumer` interface: when one of them fails, all go back to the
previous catalog, and a Shift Compensation mapping that the new catalog had
switched off is active again. A bus event cannot do this, because a failing subscriber
never reaches the publisher. `CatalogChanged` on the bus tells everyone else
once the replacement is final.

The output path, the serial number and the device steps around a scan stay in
`scan.py` until the phase 3 scan executor.

### 11. Reserved interfaces (phase 2 decision 10)

Phase 2 adds only the optional step-size and rate caps in `ChannelSpec`.
Interlocks, calibration channels, readout health checks, a display-off button
and a dark theme wait for their first device. The gate and the virtual channel
protocol are where they attach, so the core does not change later.

### 12. Layering

`zcore/channels/` imports no Qt, `core`, `devices` or `zui`
(`tests/test_layering.py`). From PR 12, `core/scan_logic.py` contains no
`main_window`, which the layering test checks.

### 13. History and readbacks (phase 2 U2)

Every scan control of a declarative device has a built-in **History**: the
last value ZMeter set on it, whoever set it (scan, queue, router, panel, the
last step of a stopped ramp). The Runner keeps it, so no driver changes.

- It is cleared at every connect and by the `reset` action. A write that
  failed or timed out clears the value of its channel. When nothing is known,
  the channel is read once with its declared `get` and that value is kept.
  Without a `get` it is unknown, never 0 (`HistoryUnknownError`).
- A change on the instrument's front panel is not seen. A readback on a real
  readout channel sees it, and so does the Read button of the artificial
  channel, which asks the instrument also for a History readback
  (`readback(..., fresh=True)`); that reading becomes the History.
- History is not a channel: it is not in the scan's readout list. It is the
  readback choice `HISTORY` of `ChannelService.readback(output, source)`.
- Old-style devices have no History; the user picks a readout channel.

The artificial channel and Shift Compensation have one readback per output
channel: a readout channel or History. The default is History where there is
one, else the readout of the same name. Saved mapping sets keep their readback;
artificial channel files saved before U2 get the default.

Rules of the artificial channel since U2:

- Reading `n` or `E` calculates it from the readbacks of the two original
  channels; before, it returned the last requested value. One reading of the
  two serves both `n` and `E` of a scan point. When a readback is unknown (a
  gate disconnected or failed) the reading is NaN, never the last target.
- Set Config writes nothing and starts from no assumed position. Before, the
  position was taken as n = E = 0 and the first move wrote those voltages.
- A write that changes only `n` keeps the last target of `E`, so readback noise
  does not add up during a sweep. The readbacks give `E` when it has no target
  yet, and when ZMeter set an original channel outside the artificial channel
  or its device reconnected since the last write (`ChannelService.output_mark`).
- `output_mark` does not see a value set on the own panel of an old-style
  device, nor its reconnect. So the first move of a scan, every move from the
  window and every write that is not a sweep point compare the kept outputs
  with a reading when an output has no History. A difference of more than one
  small step means that something else moved it, and the reading is used. A
  smaller one counts as noise, so it does not add up from scan to scan.
- A ramp that starts at a reading does not write the start point back.
- With an unknown present value, a write of `n` alone is refused; a scan point
  that sets both writes the target without steps, with a warning.
- A compensated target as an original channel is read back without the
  correction (`requested_value`), so the calculated `n` and `E` stay right.

### 14. Two outputs that ramp together (phase 2 U3)

Before U3 an artificial channel moved in small steps, one every 20 ms. Each
step was a write of its own, so a device with a ramp threshold took it as a
small move: with 0.2 V steps up to about 9 V/s reached a keithley2450 whose
declared rate was 1 V/s.

When both original channels are scan controls with a declared ramp (or
compensated targets of such controls), `ChannelService.ramp_together` now
moves them:

- Time of each output = distance / its declared rate. The longer time is used
  for both, so the slower output keeps its rate and the other one is slowed.
  Both start and arrive together on a straight line.
- The threshold of each driver is compared with the whole move. Only when
  both distances are within their thresholds is the move one write each.
- Step `k` starts when both outputs have written step `k - 1`. A slow
  instrument makes the whole move slower, never a step larger.
- Stop, a halt, a disconnect or an error of one output stops the other one
  before its next step. The present values are read again at the next write.
- Every target passes the safety gate before anything moves. A refused target
  of one output moves neither (with the small steps, the other one moves; the
  channel then keeps the real position, and the next point starts there).
- The devices read their start themselves (a declared ramp needs a `get`), so
  an unknown History does not matter here.
- When a start cannot be read (a read error or timeout, or a device that is
  not connected; not one that is busy or refuses the call), ZMeter logs a warning and each output goes to its target on its
  own declared ramp; they do not arrive together (owner's decision,
  2026-12-30). The start is read once more for this. A ramp needs a start and
  ZMeter never jumps instead, so an output that still cannot be read stays
  where it is, and its error is raised after the others have arrived. Stop
  still ends every output, and so does an error on the way.

`zcore/ramp_group.py` holds the shared plan; every driver call still runs on
its own Runner. Two moves that share a device take turns. Outputs without a
declared ramp keep the small steps; section 18 has a pair with only one ramp.
A compensated target whose correction depends on the other output also keeps
them.

One move of the artificial channel runs at a time; another write waits for it.
**Set** in the window runs on its own thread and becomes **Stop** until the
move ends. The channel list cannot change during a move.

### 15. Several artificial channels (phase 2 U4)

`SessionChannels.artificial` is a list of entries (`ArtificialChannels`,
`zcore/channels/artificial_set.py`). Each entry has a name and one channel
object with its type, outputs, formula, limits and readbacks. A session starts
with one linear entry, n and E, as before.

- The scan channels of all entries stay on the one device
  `artificial_channel`, so old scans and presets run unchanged. Their names
  must be unique; a change that gives a name twice is refused.
- `SessionChannels.change_artificial(mutate)` makes every change (new, copy,
  delete, Set Config) and undoes it when the catalog refuses it, as
  `change_compensation` does. It replaced the separate preflight check.
- Each entry is one coupled group. A refused outer target of one entry is
  completed only by a write to the same entry on a level below.
- Two entries of one scan that move the same output are allowed. The scan
  start warns; the last write of a point decides. The mark of the other
  entry's write (`output_mark`) makes the first one read its outputs again.
- A scan output file records every entry the scan uses (`artificial_channels`
  in [data_format.md](../data_format.md)).

### 16. The polar artificial channel (phase 2 U5)

`OutputPairChannel` (`zcore/channels/output_pair.py`) holds what every type of
artificial channel shares: the two outputs with limits and readbacks, moves,
Stop, and the count of refused points. A type adds its map between scan
channels and outputs. `ArtificialChannelPair` is the linear type, `PolarChannel`
(`zcore/channels/polar.py`) the polar one, for linecuts:

- Scan channels `along`, `across`, `angle`, `center_x` and `center_y`. 0
  degrees points to +x, the angle grows counter-clockwise. The lengths and the
  center are in the units of the outputs.
- A write of `along`, `across` or `angle` moves at once. A write of the center
  moves nothing; the next of those writes uses it. In one scan point the center
  is written first, whatever the order of the setters. A center swept on a
  level inside the lines has no effect until the next write of a line channel;
  `centers_used` shows what was used.
- An artificial channel can be swept over more than two levels, with levels
  between them that do not write it: `across`, then an autoposition run, then
  `along`.
- The count before a scan leaves out an artificial channel whose center the
  scan moves; the report at the end has its refused points.

### 17. The center of an artificial channel (phase 2 U8)

This replaces the center that follows a device (U5). It holds for both types,
because a linear channel is swept around a found spot too (reflection scans).

- Every artificial channel has a `center`: the output values where its lengths
  are 0. For the linear type it follows from the three point pairs, and another
  center moves the three pairs along. So the pairs always describe the map in
  use, and older config files load unchanged.
- Autoposition pushes the center. Its panel has a tick and a menu of the
  artificial channels. After every run the point the run moved to, corrected or
  fallback, becomes the center; acquiring a reference does not change it. To
  put the center beside the feature, choose another measurement point.
- The router carries it (`artificial_names`, `check_center`, `prepare_center`,
  `set_center`). A run that cannot set the center (the channel is gone, or the
  two do not move the same two outputs, compensated on both sides when Shift
  Compensation corrects one) fails before it moves anything, because data taken
  around an old center would be wrong without a sign of it.
- The device follows a new name of its artificial channel. Such a rename is
  refused while the running scan uses that device, and during a run.
- A polar scan can set `center_x` or `center_y` while autoposition sets the
  center too. In one scan point the run comes first and the scan then replaces
  its own coordinate; the scan warns at its start.
- A new center moves nothing; the next write uses it. The values set last stay
  valid, so `E` set on an outer level holds while each run moves the outputs
  and `n` is swept inside. A value that was only read, or one that something
  else changed before the run, is not kept.
- The logic of the device answers `center_target()` with the name of the
  artificial channel. From this the channel service knows that in one scan
  point the run comes before the writes of that channel.
- The record in the scan file has `centers_used`: each center a move used.

### 18. Direct outputs without a ramp (phase 2 U9)

The small steps are for outputs whose device declares no ramp. For each output
the config has `ramp`; False writes the target at once. The default is True,
also for older files, because a gate must not jump unasked, and choosing
another output sets it back to True.

- A declared ramp is always used; False is refused for such an output.
- When only one output declares a ramp, it moves first, at its own rate, and
  then the other one, in steps or at once. (Before, both followed the small
  steps. A step below the threshold of the device was written at once, so the
  output moved faster than its declared rate.)
- When only one of two direct outputs is written at once, the other one goes
  on in steps of 1/100 of its range.
- The limits, the scan ranges and the write log are the same with and without
  a ramp.

The size of a small step and the wait after it are settings of the channel
(`ramp_steps` in its config; default 1 % of the range and 20 ms; experience
update part 3). The wait may be 0; a step is at most 10 % of the range.

No move changes a ramp rate. In a move of two declared ramps the output with
the shorter way is slower for that move only: the shared plan (`RampGroup`)
divides the way into steps, and every move asks the devices for their rates
again.

## Relation to earlier ADRs

- ADR 003 decision 4 (two-tier limits) is implemented by the gate of PR 16.
  This ADR adds the transition interfaces of the channel layer to ADR 003's
  table.
- ADR 004's Runner sources gain `queue` and `router` (PR 13), so a Runner
  event names who wrote.
- ADR 005 is unchanged: scan ranges stay in `config/device_config.json` and
  are what the scan limit check reads.

## Consequences

- The scan engine runs against a `ChannelService` and can be tested without a
  `MainWindow`; tests use a fake service instead of fake main windows.
- A refused write becomes visible everywhere in call 4, which the lab notices
  in the queue log and as router errors.
- During call 3 both the old string entry points (`write_info`, `read_info`)
  and the new service existed; PR 17 removed the string entry points.
- The value record gains no new entries and loses none in call 3.

## Alternatives considered

- **Replace the skip flags with per-point `WriteResult`s already in call 3
  (PR 12).** Rejected for call 3: it fixes the two consequences listed in
  section 8, which changes what a scan records, and call 3 is reserved for
  changes that leave every recorded scan identical. Call 4 makes the change
  with its bench check.
- **Keep the first-match rule for channel names.** Rejected: it depends on the
  order of the device list.
- **A gate inside each provider.** Rejected: the rules would be repeated, and a
  virtual channel's dependency writes could bypass them.
- **A new thread pool per point (today).** Kept only until PR 13: one pool per
  session avoids creating threads at every point, and the PR measures the time
  per point before and after.

## Validation implications

- Recorded write-order cases (`tests/test_scan_write_order.py`, PR 10) run a
  real `MainWindow` with simulated `mock_device` instruments and record each
  instrument's ordered commands and the scan data. They are made on today's
  code and must stay identical through PRs 11 to 17.
- Qt-free unit tests for the types, the service, the providers, the virtual
  channels and the gate.
- Threaded tests of the service run 50 times in a loop before their PR is
  opened.
- User-executed checks: mock scans on Windows after call 3; the bench check of
  limit rejections and artificial scans after call 4 (phase 2 plan).
