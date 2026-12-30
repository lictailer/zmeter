# 005: Device setup before the main window, with a JSON device config

- Status: Accepted
- Date: 2026-12-09
- Owners: ZMeter maintainers
- Supersedes: none (amends ADR 002's profile source, see "Relation to earlier ADRs")
- Amended 2026-12-24 (phase 2 PR 17): after Enter ZMeter devices can be added and scan settings changed while no scan and no queue runs (decisions 1, 8 and 9)

## Context

Today a ZMeter start reads `device_config.xlsx` (one row per device with
`enabled` and `connect_on_start` flags) and `scan_range_limits.json`, builds
every enabled device in one bulk `DeviceManager.load_profile`, connects the
flagged ones once, and opens the main window. Changing the device list means
editing Excel, which must not be done with `openpyxl` because it drops the
checkbox cells, and restarting. The workbook's Guide sheet duplicates the
registry's driver list.

A runtime add and remove mechanism exists in `DeviceManager` and `MainWindow`
(catalog proposals, quarantine, reconciliation, per-record generations, about
920 manager lines and 390 MainWindow lines). Only `mock_device` may use it and
no operator can reach it.

Connections are not verified: an old-style driver reports "connected" from its
own flag, so a wrong address that happens to open (another instrument at that
GPIB address) is not noticed until the first scan.

The owner reviewed a Device Manager design in December 2026 (plan "zmeter
Device Manager and JSON device config plan" and its "Decided in review"
table). The long-term upgrade plan places it as the first block of phase 2,
before the channel layer, and the phase 2 detailed plan splits it into calls 1
and 2.

## Decision

### 1. The Device Manager is the first window

- `start_zmeter.py` opens a Device Manager window before the main window and
  the queue window exist. It is the only place where the device list changes.
- The window lists one row per device: name, driver, address, identity, range,
  status, and the actions Connect/Disconnect, Open panel and Remove. The
  toolbar has Add device, Search, Connect all, Disconnect all,
  Load..., Save as..., Enter ZMeter and Quit. There is no Save button: the
  list is saved automatically on Enter ZMeter and on Quit (amended after the
  phase 2 call 2 review). Remove takes the row away without a question.
  Names are edited in the table until Enter ZMeter (see "Made precise in
  phase 2 U1"); a name that is not valid or that is already used is marked
  red while it is typed and is refused, and a loaded row whose name is not
  valid or repeats another row's name is marked red.
- Every valid entry is built (panel and logic constructed) when it is loaded or
  added. Building opens no connection. Nothing connects by itself.
- Connect all connects every built, disconnected device in list order without
  waiting for the previous one; one failure does not stop the others. It never
  enters the main window.
- Enter ZMeter connects nothing. Devices that are not connected are listed
  in one warning line in the main window's log. The main window is then built
  from the same device objects, and the Device Manager window closes; the main
  window's Device Manager button opens it again (amended by phase 2 PR 17).
  Enter ZMeter waits for connects that are still running (amended by
  the experience update, part 1, see "Made precise in the experience update").
- **After Enter ZMeter devices are only added, and only while ZMeter is idle**
  (no scan, no queue; amended by phase 2 PR 17, before that the list was
  fixed). There is no remove, rename or new address after that: Disconnect
  stops using a device, and a restart removes it. Scan settings ("Use in
  scans" ticks and scan ranges) also change only while ZMeter is idle.
  Connect and disconnect are always allowed.
- Quit saves the list to the working file and tears every device down through
  the normal shutdown path. It asks only when the save fails (Quit without
  saving / Cancel).
- The Device Manager is the default start since phase 2 PR 8
  (`python start_zmeter.py`, or `--profile <file>.json` for another working
  file). Before PR 8 it was reached with a `--device-manager` launch flag,
  which PR 8 removed. `--profile <file>.xlsx` runs the old workbook start for
  one stable tag (ADR 003 transition interface) and logs that it will be
  removed.

### 2. JSON device config, schema version 1

One file per machine holds the device list and each device's scan ranges. It
replaces both `device_config.xlsx` and `scan_range_limits.json`.

```json
{
  "schema_version": 1,
  "devices": [
    {
      "name": "sr860_0",
      "driver": "sr860",
      "address": "GPIB0::6::INSTR",
      "scan_ranges": {
        "amplitude": [0.0, 1.0],
        "dc_level": [null, 5.0]
      },
      "scan_channels": {
        "control": ["amplitude", "dc_level"],
        "readout": ["X", "Y", "R", "theta"]
      }
    }
  ]
}
```

- `schema_version` is required and is `1`. A file with a higher version is
  refused with a clear message and is never overwritten.
- `devices` is an ordered list. List order is the build order, the order of
  Connect all and the order of rows in the window.
- `name`: the device name, the prefix of every channel id
  (`<name>_<channel>`). Unique, case-sensitive. `default` and
  `artificial_channel` are reserved. Names read from a file keep today's
  workbook rule (letters, digits, `_` and `-`, starting with a letter or a
  digit), so imported names such as `nidaq` or `ni6423` stay exactly as they
  are. Names created or changed in the Device Manager use letters, digits and
  `_`, starting with a letter.
- `driver`: a registered driver id. An alias is saved as the canonical id
  (`mockDevice` becomes `mock_device`).
- `address`: a string; empty means the driver needs none.
- `scan_ranges` (optional): per control channel name, `[low, high]` in the
  channel's unit. `null` means no bound on that side (decision 7 of the phase 2
  plan); the Excel import turns today's `"-inf"` and `"+inf"` into `null`. A
  finite pair needs `low <= high`, as in `scan_range_limits.json` today (equal
  bounds allow one value). A channel without an entry uses its default range
  (the driver's maximum range; decision 9).
- `scan_channels` (optional): `control` and `readout` lists that restrict the
  channels offered to scans (today's `scan set` and `scan get` columns; the
  "Use in scans" ticks of the scan settings popup). Left out, every channel is
  offered. A list may be left out on its own.
- There is no `enabled` and no `connect_on_start` field. A device that is not
  wanted is removed from the list; connecting is a click.
- Unknown keys, at the top level and in each entry, are kept on save, so a
  file written by a newer ZMeter survives an older one.
- A bad entry (unknown driver, duplicate or invalid name, bad address type, bad
  range) is kept in the list, marked with its reason, and not built. The rest
  of the file loads. A file that is not valid JSON, or has no `devices` list,
  stops loading and is not overwritten.
- Saving writes UTF-8 with a 2-space indent to a temporary file in the same
  folder and replaces the target in one rename, so a crash never leaves half a
  file.
- New devices get the default name `<driver>_<n>`, with the smallest `n` from
  0 for which the name is free (also after a removal).

### 3. Where the file lives and the working-file model

- The working file is `config/device_config.json` in the ZMeter folder. The
  folder `config/` is ignored by git, except `config/device_config.example.json`
  (`mock_device_0` and `sim_device_0`), the example for a first start and for
  tests. With `--profile <path>.json` that file is the working file for the
  run.
- Start opens the working file. The automatic saves on Enter ZMeter and on
  Quit write only to it. Save as... writes a named copy and the working file stays
  the working file. Load... replaces the current list with the list in a chosen
  file and only reads that file; it asks Save / Discard / Cancel if there are
  unsaved changes, tears the current devices down and builds the loaded list,
  connecting nothing. Load... also accepts a `device_config.xlsx` and opens the
  import list (decision 5).
- The installer puts every release in a new folder, so a working file inside the
  previous folder does not follow. A first start without a working file offers
  **Load from a previous ZMeter folder** next to the Excel import (phase 2
  decision 3). Both only read the old files.
- Data, PPT and backup paths stay as today (editable in the main window).

### 4. Addresses and the instrument search

Amended on 2026-12-09 by the owner's address decisions (see "Amendment
2026-12-09" below for what changed). The rules:

- Each driver registration declares an `address_kind` (`visa`, `com_port`,
  `ni_device`, `kinesis_serial`, `vendor` (a network address or vendor id),
  `none`), an `address_hint` (the Guide sheet's text), optionally a
  `search_filter` and optionally `identity_contains`. The registry provides
  the driver list; the Guide sheet is no longer needed.
- `search_filter` narrows Search results to the driver's device type where
  Search can tell it: the serial prefix for `kinesis_serial` (`55` for
  K10CR1, `103` for BBD30x) and a part of the NI product type for
  `ni_device` (`6423` for ni6423). VISA resources and COM ports cannot be
  told apart, so every one is listed for every VISA or COM driver.
- **Search** is one toolbar button and an operator action, run only when it is
  clicked. It lists four kinds at once, off the GUI thread: VISA resources
  through the shared VISA runtime (the same call as the Refresh VISA button),
  COM ports through pyserial's port list (opens no port, so no Arduino
  resets), Kinesis serials and NI-DAQmx devices with their product type. A
  kind whose library is not installed is skipped with one log line; the other
  kinds still list.
- **Search lists only.** It opens no instrument session and no COM port, and
  sends no command (no `*IDN?`). Which instrument answers at an address is
  checked at Connect (decision 6). Nothing searches by itself: not when the
  window opens and not when a device is added.
- `devices/known_addresses.json` is committed and edited only by the lab
  manager: per driver a list of `{"address": ..., "label": ...}`. The Device
  Manager reads it and never writes it. It lists only devices whose address
  does not change (cryostats, four9, montana2, Kinesis serials, NI device
  names, and the sp150's factory GPIB address); VISA and COM devices that move
  between experiments rely on Search. An entry may use `*` for a part that
  changes: `GPIB*::11::INSTR` matches address 11 on any GPIB board. A pattern
  is never filled in as it is.
- Addresses are compared without case, and for VISA a trailing `::INSTR` is
  optional (`GPIB0::11` is `GPIB0::11::INSTR`).
- The address field is an editable dropdown with two groups. **Found**: the
  last Search's results of the driver's kind, narrowed by `search_filter`,
  each with its description (for example "COM6 (Arduino Uno, USB
  2341:0043)"). A found address that matches a known entry is shown once,
  here, with the known label. **Known**: the known entries that matched
  nothing; after a Search they are marked "not found". An address used by
  another row is marked "used by <name>" and may still be picked (Connect
  then refuses a second session on one VISA address). Any typed text is
  accepted.
- **The default address** is filled in only for a row whose address is empty,
  when the device is added and after each Search; a loaded or typed address is
  never replaced. A default is a suggestion; Connect checks it.
  1. Kinds that Search lists: a known entry counts only when it matches an
     address in the last Search. When exactly one found address that no other
     row uses matches a known entry of the driver, it is the default. Before a
     Search these rows get no default.
  2. Kinds without Search (`vendor`): exactly one known address that no other
     row uses is the default.
  3. No known entry matched: when the driver has a `search_filter` and Search
     found exactly one unused device of that type, it is the default.
  4. Otherwise there is no default.
  The rule is `zcore.device_config.default_address`; the dropdown is
  `zcore.device_config.address_choices`.
- A saved address that the last Search did not find stays as it is. Connect is
  still allowed, because a TCPIP instrument or a busy port may not be listed.
- Device names are unique in a list. Add picks the next free
  `<driver>_<n>`; Add and Rename refuse a name that is taken.

#### Amendment 2026-12-09

The first version of this decision had the window list VISA resources and
COM ports when it opened, and Search instruments open each GPIB, USB and TCPIP
resource and send `*IDN?`. The owner decided instead that Search lists only and
runs only on a click, because Connect already checks the identity
(`identify()`, decision 6) and the SP-150 does not answer `*IDN?`. Kinesis and
NI devices are now listed too, filtered by type, and known entries may be
patterns. The identity texts for `identity_contains` come from what Connect
shows for each device, not from a search log.

### 5. Import from Excel

- When there is no working file and `device_config.xlsx` exists, the Device
  Manager offers a one-time import. The workbook is read with today's loader;
  every row is listed, rows enabled in the workbook are pre-ticked, and the
  `enabled` and `connect_on_start` columns are dropped. Names stay unchanged.
- `scan_range_limits.json` is merged into each entry's `scan_ranges` by device
  name. Entries that match no device are listed for the operator to fix by hand
  (today `ni6423_0`, while the workbook row is `ni6423`). The import writes the
  JSON file and changes neither source file.
- The workbook start (`--profile <file>.xlsx`, the Excel loader and the
  `scan_range_limits.json` reader) keeps working for one stable tag after the
  default switch (phase 2 decision 5) and is then deleted (phase 2 call 5).

### 6. Verified connections and the connect sequence

The device protocol of [ADR 004](004-declarative-device-sdk.md) gains a
mandatory `identify()` and an optional `identity_contains` (ADR 004 decision 1,
"Amended by ADR 005"). For declarative devices the Runner connects in this
order:

1. `device.connect(address, timeout_s)`;
2. `identify()`, inside the same connection timeout;
3. the identity check against `identity_contains`;
4. the first read of every readable parameter.

If `identify()` raises or times out, the connect fails, the driver is
disconnected and the state is error with the reason. A wrong identity (the
instrument answered, but the answer does not contain `identity_contains`)
fails that connect as "wrong instrument", disconnects the driver and sends
nothing else. **Connect anyway** connects that one device once with the check
skipped and logs the override. **Retry**, next to it, runs the normal checked
connect again at the same address (experience update, part 1). A wrong
identity never blocks Enter ZMeter or any other device. The identity is shown in the Device Manager, the panel and
the device log, and is cleared on disconnect.

The address is given only at connect: changing it is disconnect, then connect
at the new address. Building a device opens nothing.

Old-style drivers get these rules when they are migrated in phase 5. Until
then their status comes from their `is_connected` flag, polled every 0.5 s
until the driver's connect timeout, and shows as **Connected (not
verified)**; an address change is terminate and rebuild before the next
connect; their maximum range shows as "not declared".

### 7. Statuses

A device row and the Session report one of: build failed, disconnected,
connecting, connected, connected (not verified), failed, wrong instrument. A
bad config entry is shown with its reason and is never built.

### 8. The Session owns the devices before any window exists

- `zcore/session.py` holds the `Session`: the ordered device entries, their
  status, the operations add, remove, rename, set address, connect, connect
  all, disconnect, disconnect all, replace the list (Load), save and freeze.
  After freeze only add stays, and connect and disconnect (see PR 17 below).
  List and status changes are published as events on one `EventBus`.
- The Session is Qt-free (`zcore` may not import `core` or Qt). It talks to the
  device lifecycle through a small **host interface** defined in
  `zcore/session.py` and implemented by `core/device_management/session_host.py`
  on top of `DeviceManager`.
- Each declarative device's Runner gets the device name and the Session's
  `EventBus`, so two devices of one driver are told apart in events.
- From phase 2 call 4 the Session also owns the channel service, the safety
  gate and the channel catalog (`Session.channels`, ADR 006 section 10).

Made precise in phase 2 PR 5:

- Rename and set address are refused while the device is connecting or
  connected (disconnect first). Both terminate and rebuild the device, for
  declarative devices too, so the next connect starts on a fresh instance and
  a failed or wrong instrument status is cleared.
- An old-style device that has had a connect attempt is terminated and rebuilt
  before the next connect, because the startup callbacks were written to run
  once per instance. After Enter ZMeter nothing is rebuilt; such a device is
  connected again from its own panel.
- `terminate_device` runs synchronously on the owner thread (as
  `teardown_all` does), and the Session ignores a status report from an
  earlier connect or disconnect of the same device. Host reports from a
  Runner thread are queued to the GUI thread, so a Runner never waits on the
  Session.
- The Runner of a declarative device is named after the device id in the
  workbook start too, not after the driver id.
- Setup capture keeps reading the manager's record states until the main
  window holds the Session (phase 2 call 2). From phase 2 PR 6 a Device
  Manager start passes the Session to the main window, and setup capture
  uses the Session's connected devices.

Made precise in phase 2 PR 6:

- The Session follows connects and disconnects made in a device's own panel
  (`Session.observe`): the host reports Runner `StateChanged` events of
  declarative devices and probes old-style `is_connected` flags every second.
  A device without a probe keeps the Session's status. An old-style device
  connected from its panel counts as attempted, so the next Session connect
  before Enter ZMeter rebuilds it first.
- Load from a file other than the working file, and the Excel import, leave
  the list marked unsaved: the working file still holds the old list.
- A working file that cannot be used (not JSON, newer schema) stops the start
  with a message and is not changed; the operator fixes or moves it.

Made precise in the experience update, part 1 (the owner's review of the
restriction inventory):

- **Enter ZMeter waits for connecting devices.** While any device has the
  status connecting, the Enter ZMeter button is greyed out and its tooltip
  names the devices ("Waiting for keithley24xx_tg and sr860_0 to finish
  connecting."). The button comes back by itself when the last connect ends,
  with success or failure, through the Session's status events. The check is
  in the window's `enter()`, so it holds for every way of entering. A device
  that failed, is a wrong instrument, was never connected or is not built does
  not block. The operator can also click Disconnect in a connecting row.
  Before this, a connect could end after the main window had opened. A
  connect started in a declarative device's own panel counts too: it has no
  Session status, so the window also asks the host whether the device's
  Runner is in its connecting state (`ManagerSessionHost.connect_running`)
  and follows the Runner's `StateChanged` events. Limit: a connect started in
  an old-style device's own panel is not seen and does not block Enter ZMeter,
  because old-style panels have no "connecting" state to read.
- **Retry after "wrong instrument".** A row with a wrong instrument shows
  Retry next to Connect anyway…. Retry is `Session.connect` without the
  override: the same address, the identity checked again, no rebuild and no
  question (for example after fixing a cable). Connect all still leaves such
  a row alone and names it in its log line.
- **Plain messages.** A refused or ignored action writes one plain sentence
  to the window's log pane (what did not happen, why, and what to do where
  that is known), for example "lockin was not renamed: the name 'sr860_0' is
  already used." A failed connect, a failed disconnect and a wrong instrument
  each end with the next step. Every greyed-out control of the window, the
  Add dialog and the scan settings popup gives the reason in its tooltip. No
  popup was added.

Made precise in phase 2 PR 17 (experience update plan, item 4.3):

- **Add after Enter ZMeter.** `Session.add` builds the device, gives its scan
  ranges to the safety gate and replaces the channel catalog, so the device
  appears in the scan menus, the device buttons, the Scan Range window and the
  command router at once. It is not connected by itself. A device that cannot
  be built, or whose channels a window cannot take, is not kept: a broken row
  could not be removed any more.
- **Idle** means what it means for every catalog replacement: no scan running,
  paused or saving, no queue, no queue manual set, no shutdown. The Session
  asks for the reason (`Session.busy()`), and the window names it in its log.
- **Ticks.** A tick cannot be taken away from a channel that a listed scan, the
  artificial channel or a device such as autofocus still uses; the message
  names the place.
- Each such change is saved to the working file at once, because no Enter
  ZMeter or Quit follows that would save it.
- A device added this way shares the catalog generation of the others, so
  calls bound before stay valid.

`DeviceManager` is reduced, not rewritten:

| Manager API | In phase 2 |
| --- | --- |
| `snapshot`, `reserve_activity`, `begin_scan_activity`, `session_call`, `stop_for_scan`, `start_after_scan`, `force_stop_all`, `force_stop_for_scan`, `begin_shutdown`, `teardown_all`, `teardown_all_async` | Kept unchanged |
| `load_profile` (one bulk load), `request_startup_connections` (once per session) | Kept for the workbook start until phase 2 call 5; the Device Manager start uses the per-device calls |
| New: `build_device`, `terminate_device`, `connect_device`, `disconnect_device`, `freeze` | Added in phase 2 PR 5. After Enter ZMeter: connect and disconnect always; `build_device` and `set_scan_filters` only while the manager is idle; `terminate_device` only to undo a build whose channels could not be published (PR 17) |
| `add_device`, `remove_device`, runtime `disconnect_device`, `set_runtime_hooks`, catalog proposals, quarantine, reconciliation, per-record generations | Deleted in phase 2 PR 4. The final teardown keeps the three hooks it used, as `set_shutdown_hooks(blockers, seal, unseal)`, and every record shares the one catalog generation |

The catalog replacement used when the artificial channel names or a Shift
Compensation mapping change is not part of the runtime add and remove and
stays.

### 9. Scan ranges

- `scan_ranges` in the device config are the scan limits of ADR 003 decision 4
  once the Device Manager is the default start. The device limit (maximum
  range) is not stored in the file; it comes from the device declaration.
- A range popup per device lists every control channel with its unit, maximum
  range (read-only, "not declared" for old-style devices) and scan range
  (editable, must lie inside the maximum range). The main window's Scan Range
  window becomes a list of devices with the same popup. A read or save error
  keeps the previous scan ranges active; limits never loosen by accident.

Made precise in phase 2 PR 7 (user decisions of 2026-12-09):

- The popup is a scan settings popup with two tables. Control channels:
  "Use in scans", channel, unit, default range and scan range (low, high).
  Readout channels: "Use in scans", channel, unit. The ticks replace the
  workbook's `scan set` and `scan get` columns and are stored as
  `scan_channels`; a kind with every channel ticked is left out of the file.
- The default range is the driver's maximum range (read-only). There is no
  separate default scan range: an empty scan range, or an empty bound, means
  the default range, and the main window's write check uses it. A driver that
  declares no maximum range (old-style) has no default range.
- `devices/channel_defaults.json` (shipped, read-only for ZMeter) lists the
  channels ticked when a device is added, seeded from the workbook's `scan
  set` and `scan get` columns. A driver that is not listed starts with every
  channel ticked.
- After Enter ZMeter the popup opens from the Device Manager and from the main
  window's Scan Range window. It is read-only while a scan or the queue runs.
  Each change is saved to the working file at once (a failed save in the Scan
  Range window keeps the previous settings). Until phase 2 PR 17 the ticks
  were read-only after Enter ZMeter.
- Changing ticks or ranges in the Device Manager does not rebuild or
  disconnect the device.
- "Set all to default" empties every scan range of the device (each channel
  then uses its default range). Closing the popup (Cancel, Esc or the close
  button) with changes that are not applied asks Apply / Discard / Keep
  editing (amended after the phase 2 call 2 review).

Made precise in phase 2 U1 (channel and window update, block 1):

- **Size.** The window opens maximized. Its normal size is about 1700 x 870,
  smaller on a small screen. Name, Driver, Address and Identity share the
  width that Status and Actions leave, until the operator drags a column.
- **Order.** Move up and Move down move the selected row, also while its
  device is connected; nothing is sent to the device (`Session.move`). The
  order is saved with the list. `freeze()` hands it to the device manager, so
  the main window's device buttons and channel menus follow it. Devices added
  after Enter ZMeter come last, and the two buttons are hidden then.
- **Name box.** The name is a text box that is always visible, on one line.
  Enter or leaving it applies the name, Esc restores it. An empty, invalid or
  used name turns red with the reason and is not applied; the old name
  returns when the box is left. The box is read-only while the device is
  connected and after Enter ZMeter.

## Relation to earlier ADRs

- ADR 002's profile-driven device management stays the mechanism of the
  workbook start until it is deleted. The source of the device list moves from
  the workbook to the JSON device config, and runtime mutation (ADR 002's
  session-only mutation) is removed.
- ADR 003 decision 4 names `config/device_config.json` as the home of scan
  limits after the switch; ADR 003 lists the new transition interfaces.
- ADR 004 decision 1 and decision 5 are amended for `identify()`,
  `identity_contains` and the connect sequence.

## Consequences

- The lab no longer edits Excel. A new driver needs no workbook row (the
  workbook tests are frozen since phase 2 call 0).
- A wrong address is visible at connect time for declarative devices, and for
  every device after its phase 5 migration.
- The session cannot gain or lose devices after Enter ZMeter. Adding an
  instrument mid-measurement means a restart, as today.
- Saved scans, queue files, Shift Compensation mappings, artificial channel
  formulas and setup capture refer to device names. Renaming is allowed only in
  the Device Manager, with a warning; nothing is rewritten automatically.
- `config/device_config.json` is machine-local and not in git. Moving to a new
  release folder needs one "Load from a previous ZMeter folder".
- Old-style drivers show weaker statuses ("Connected (not verified)", "not
  declared") until phase 5.

## Alternatives considered

- **Keep Excel and add a window that edits it.** Rejected: `openpyxl` drops the
  checkbox cells, and the Guide sheet duplicates the registry.
- **TOML or YAML profile.** Rejected: JSON is already used for every other
  ZMeter file and needs no new dependency (a settled decision of the long-term
  plan).
- **Allow adding devices after Enter ZMeter.** Rejected in review: it needs the
  runtime mutation machinery and a second mode of the window, for a case the lab
  does not need.
- **One config location per Windows user shared by all release folders, or an
  environment variable naming the file.** Rejected for now (phase 2 decision 3):
  the release folder stays self-contained, and Load from a previous folder
  covers the move.
- **Error only at connect for a device without `identify()`.** Rejected (phase 2
  decision 6): a declaration error at class creation stops such a device from
  being registered at all.

## Validation implications

- Qt-free tests for the config (load, save, round trip, unknown keys kept, each
  kind of bad entry, default names, atomic save, open bounds), the Excel import,
  the Session (every status change, connect all order, freeze) and `identify()`
  in the Runner (every outcome, no read before the identity is accepted, the
  override logged).
- Offscreen tests that build and terminate each registered driver with the
  existing fakes, and connect, disconnect, wrong identity and override on
  `sim_device`.
- The instrument search is tested only against fake VISA, serial, Kinesis and
  NI listings; the tests check that it opens no resource and no port.
- User-executed checks: convert the lab workbook to JSON and read the result
  (phase 2 PR 2); the lab check of the full start flow, including one Search
  click, before the default switch (phase 2 PR 8).
