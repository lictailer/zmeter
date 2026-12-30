# Scan Engine Contract

## Active path

`core/scan.py` imports `ScanLogic` directly from `core/scan_logic.py`. The active worker is `core.scan_logic.ScanLogic`; the retired `scan_logic_old.py` now lives in `archive/legacy-scan-engine/` and is not the active engine. Verify this import path before any scan-engine change.

## Scan dictionary

A scan uses these top-level fields:

| Field | Contract |
| --- | --- |
| `name` | Operator-visible scan name; used in output names |
| `levels` | Ordered `level0` through `levelN` mappings |
| `data` | Initially empty; during a run, a list of per-level NumPy arrays indexed by level; JSON lists when saved |
| `plots` | `line_plots` and `image_plots` mappings |
| `comments` | Free-form operator text; defaulted to `""` on load |
| `scan_log` | Timestamped run log list; defaulted to `[]` on load |
| `plots_per_page` | Persisted UI selection when present |

Each level contains:

| Field | Contract |
| --- | --- |
| `setters` | Ordered `setter0`, `setter1`, ... mappings |
| `setting_method` | Optional expression used to combine setter destination arrays |
| `getters` | Ordered direct or averaged getter tokens; `"none"` represents no direct measurement |
| `setting_array` | Two-dimensional array shaped `[setter, point]` |
| `settle_time` | Seconds after write and before read when direct getters exist; default `0.0` |
| `start_wait_time` | One-time seconds before the first non-skipped read in each invocation of that level loop; default `0.0` |
| `manual_set_before` / `manual_set_after` | Ordered lists of `{full_channel: value}` writes; default `[]` |
| `fixed_axis` | Present only on a fixed level (array axis): `{"channel", "axis", "name", "units"}`; see [Array getters](#array-getters) |

Each setter contains `channel`, `explicit`, `linear_setting`, `explicit_setting`, and `destinations`. Linear settings currently retain `start`, `end`, `step`, `mid`, `span`, `points`, and `destinations`. The UI derives the chosen `destinations` and rebuilds `setting_array` before plotting, starting, and saving.

## Level ordering and arrays

- `level0` is the innermost, fastest-changing level.
- The highest numbered level is the outermost, slowest-changing level.
- `ScanLogic.scan()` starts recursion at the highest level and calls the next lower level after the current level's direct read.
- Data arrays are shaped `[getter, outermost_points, ..., current_level_points]` and initialized with `NaN`.
- Progress counts every visited user-level point, including outer levels (fixed array levels are not counted; see [Array getters](#array-getters)), so the displayed total is the sum over levels of the product of the point counts of that level and all levels above it (an 11 x 11 scan shows 11·11 + 11 = 132 points). The time estimate is that total times the measured average time per point. `tests/test_scan_regression.py` checks that the count ends at the total.

`setting_method` is interpreted by `Brakets`. Without a personalized method, setter destination sequences form aligned rows with `NaN` padding. A `NaN` setter value means “do not write this setter at this point”; it does not remove the point from the loop.

If the same full channel appears more than once at a point, the first active setter in setter order wins. Later duplicates and `NaN` entries do not overwrite it.

## Point execution order

For each invocation of a level:

1. Execute `manual_set_before` in list order.
2. For each target index, check pause/stop.
3. Build the point payload, omit `NaN`, group by device, and write devices in parallel. Writes within one device remain in setter order. Virtual channels run after the channels they depend on: `compensated_source_*` after the plain writes to its devices, then `compensated_target_*` (and `artificial_channel` before both when they share a device), so a target correction sees the source value written at this point (see [shift_compensation.md](shift_compensation.md)).
4. Decide from the write results whether the point is skipped: one of its writes was refused, by a limit or by the artificial channel (ADR 006 section 8).
5. Apply `start_wait_time` once, before the first non-skipped read for this invocation.
6. Apply `settle_time` when the level has direct getters.
7. Read direct getters, grouped in parallel across devices and sequentially within a device. Compensated getters are read after the plain ones, because they read the same devices. A skipped point stores `NaN` instead.
8. Store direct values and emit a `phase="direct"` data update.
9. Recurse to the next lower level unless an artificial-channel rejection suppresses it. A split artificial pair across adjacent levels may still recurse so the lower write can complete the pair.
10. Compute and store averaged getters, then emit `phase="average"` when present.
11. Update indices, progress, remaining-time estimate, and hourly autosave trigger.
12. After all points, execute `manual_set_after` in list order and reset the level index.

`ScanLogic` makes every write and read of steps 1 to 12 through the channel service it is given (`ScanLogic(channels=...)`, phase 2 PR 12, [ADR 006](decisions/006-channel-layer-and-safety-gate.md)); it holds no main window. A grouped point channel is named by `ChannelId` (the device list's longest matching name), and a point is sent to the artificial channel logic when its device is `artificial_channel`. Manual before/after writes use the same rule. A refusal in step 4 comes from the `WriteResult`s of the point. When a level refuses one half of a split artificial pair and the level below writes the other half, the points of the lower level stay `NaN` until one of its writes completes the pair. A refused point no longer affects the outer points after it (before PR 14, a refused last inner point skipped every following outer point).

Any write, read, or manual-action exception becomes a runtime error containing operation, level, indices, channel, optional value, and original cause. The scan stops through the worker's `finally` cleanup and reports the error to the UI.

## Getter forms

- A direct getter is a discovered full channel such as `<device_label>_<channel>`.
- `none` yields no read and keeps the placeholder result as `NaN`.
- An averaged getter has the exact token `level<source>_average_<full_channel>`. It is valid only at a higher current level and only when the source level contains that channel as a direct getter.
- Averaging uses `numpy.nanmean` over the completed lower-level slice. An unresolved or entirely `NaN` source produces `NaN`.

The UI removes stale averaged tokens when source getters change. Keep token parsing, the getter popup, data shape, plot selection, save/load, and tests synchronized.

## Array getters

A getter declared in a device's `ARRAY_GETTERS` (see [device_contract.md](device_contract.md#array-getters)) returns a whole array per read, at most 2 axes (`core.array_getters.MAX_ARRAY_DIMS`; raising it needs plotting work only, the storage is generic).

- **Fixed levels.** Picking an array getter on the innermost user level inserts one locked level per array axis below it, and the user's levels move up. The last array axis becomes `level0` (a spectrum adds `level0` = pixel; an image adds `level0` = column and `level1` = row). A fixed level has the setter `none` with the axis values as destinations, a `fixed_axis` marker, the array getters on fixed `level0` only, and `["none"]` on the other fixed levels. In the UI it is greyed out except the Getters button.
- **Sync.** `core.array_levels.sync_fixed_levels` adds, keeps, rebuilds or removes fixed levels so they match the getters, and returns a level mapping used to renumber averaged-getter tokens and plot tokens (`levelN`, `LxSy_`, `LxGy_`). It runs when getters change, when a level is added or deleted, when a setting file is loaded or a queue item is built, and at scan start with `refresh=True` (axis values re-read). It does not run when the device catalog is republished. Removing the last array getter removes every fixed level. Array getters on outer user levels, or with a shape different from the first one, are dropped with a warning. A device that is offline keeps the saved fixed levels. A file that already holds data keeps its levels exactly as saved.
- **Engine.** `ScanLogic` validates that fixed levels are contiguous from `level0`, that fixed `level0` holds only direct getters and the other fixed levels none, and that at least one user level exists. When recursion reaches the lowest user level, `read_array_block()` makes one read per array getter, validates the shape (`ArrayShapeError` names the channel), stores the block into the fixed levels' data slices, and emits `phase="block"` with `fixed_levels`. The fixed levels themselves are not looped: no writes, waits or per-pixel progress. An artificial-channel skip leaves the block `NaN`.
- **Progress and time.** `total_points` counts user levels only, so a 21-point gate sweep recording a 1024-pixel spectrum counts 21 points; the time per point includes the exposure.
- **Averages.** `level0_average_<array>` on a user level averages the whole block (all fixed levels below) for each point of that level.
- **Plots.** A line plot on fixed `level0` (x `L0S0_none` for axis values or `level0` for the index) redraws the latest array; an image with x on a fixed level fills a row per user point, or a whole frame when y is also fixed.
- **Limits.** `channel_check.array_size_problems` refuses a scan whose stored values would exceed 100 million per getter.

## Parallel I/O and channel resolution

A full channel name is split with the device list (the longest matching device name), not at a fixed underscore count. Reads and writes of a point go to the channel service's `write_many` / `read_many`, which run one task per device on one thread pool per session (phase 2 PR 13; before, a new pool per point). This permits different devices to operate concurrently but deliberately keeps commands for one device sequential. A failure is raised for the first failing device in submission order after every device of that phase has finished.

Do not assume a vendor transport is thread-safe. If a device can also be used by monitoring or UI jobs, its registered lifecycle must prevent contention. Before the scan worker starts, `Scan` seals executable settings (levels, sweep, readouts and Load) while leaving the scan name, the comments, the plots, the plots per page and Save setting usable, then captures the physical devices referenced by executable setters, getters, averaged-getter sources, and manual before/after writes. Completion snapshots use the latest name and comments entered by the operator. The bounded scan-boundary worker calls `stop_scan()` for that immutable participating set and initializes NumPy result arrays from a copied level model. Each driver owns its monitor-intent snapshot and marshals only Qt timer/widget changes to the owner thread; core does not perform a second generic `stop_monitor()` pass. An explicit `False` preparation result is failure. Only successful preparation returns to the GUI thread for plot setup and `ScanLogic.start()`; a failure calls idempotent `start_scan()` for the same captured set before releasing the runtime reservation. Plot-only and default channels do not participate; an artificial or compensated channel, written or read, expands to the physical devices of its original channels and readbacks.

## Limits and skipped points

Every write goes through the channel service (`zcore/channels/service.py`, [ADR 006](decisions/006-channel-layer-and-safety-gate.md)), whose safety gate refuses a value outside the device limit or the scan range ([hardware_safety.md](hardware_safety.md#ranges-units-and-configuration)); the artificial channel refuses a target outside its own limits. A refused write is a refused `WriteResult`: the setter is not called, the readouts of that point are `NaN`, and the levels below it are skipped, so their data is `NaN` too (unless a level below completes a split artificial pair). Only the writes of the point itself count: a refused manual set before a level does not touch the level's points. The pending target of a split artificial pair is dropped at scan start and cleanup (`ChannelService.scan_boundary()`).

What the operator sees:

- **Before the start.** The Scan button counts the points outside a limit (`zcore/channels/skip_count.py`; no device is contacted) and asks Run anyway or Cancel. The queue asks once, at its start, for all its pending scans; nothing is asked while it runs. The count covers scan ranges, device limits and the Artificial Channel limits. Points of `compensated_target_*` channels are only counted in the end report, because their correction is known only during the scan. A start by another path (a restart, a queue item) does not ask.
- **At the start.** One warning in the run log, and so in the saved `scan_log`, names every device channel the scan writes that has no scan range, for example `[ScanRange] No scan limit for nidaq_0_AO0, nidaq_0_AO1; these writes are not range-checked.` Artificial and compensated channels are followed to the channels behind them. It stays a warning permanently (owner's decision of 2026-12-23, [ADR 003](decisions/003-v2-architecture.md) decision 4 as amended): a refusal would force a new user to set ranges for every channel before a first scan.
- **At the end.** `[Skipped points] <channel>: <n> point(s) not set, recorded as NaN; first <value>: <reason>` for each channel (the artificial pair is one line, and a point of it counts once, as in the question before the start), and `[Manual set] <channel> = <value> was not set: <reason>` for a refused manual set before or after a level.

Changing rejection or artificial-pair behavior requires focused tests for writes not performed, recursion choice, retained target/current state, `NaN` placement, force-stop propagation, and next-point recovery.

## Plots during a scan

Plots of recorded readouts can be added, changed and removed while the scan runs, and so can the plots per page. The plots are then built again and filled with the points measured so far, as they are with **Update Plots**. The changed plots are saved in the scan file. A plot never changes what is measured.

## Pause, stop, restart, and cleanup

- Pause blocks the scan worker only at explicit safe checkpoints; it does not undo completed hardware operations.
- Resume releases the wait condition. The scan first reads the settings of the devices again (up to 15 s, like at the start), because they may have been changed during the pause. The reading is kept with its point number in `setup.snapshots_resume`, and the scan log names what changed since the start.
- Stop sets the worker stop flag, releases pause, sets the scan stop marker, and then calls `force_stop()` only for the captured participating devices. The flag comes first, so the interrupted point is not read or stored, and an error of a halted device call after it is a warning in the scan log, not a failed scan. Moves of artificial channels end only when they use one of these devices.
- A move that ended early while nobody stopped this scan (the **Stop** of the Artificial Channel window, or of another scan that uses the same device) ends the scan with an error, not as completed.
- Pressing Scan during an active run requests stop, finalizes/saves that run, then starts a fresh run.
- The worker always resets control flags and emits one terminal result, including after error or stop. It does not call device widgets. `Scan` then enters `finalizing` and restores the same captured participating devices on the scan-boundary worker; equipment restart remains an idempotent no-op after application-shutdown intent is reserved.
- Finish status is logged as completed, stopped/restarted, or error. Finalization is deferred one GUI event-loop turn so Qt-owned widget captures can be encoded as PNG bytes. JSON, recovery, backup and PowerPoint I/O, in this order, then consume that immutable snapshot off-thread before the serial advances.
- Application shutdown seals new work, stops or cancels the active scan boundary, waits for preparation/restore/output finalization (including JSON recovery fallback), and only then starts device teardown.

## Queue

The scan list runs queue items (scans and manual sets) one after another on its own worker; `LiveQueueModel` (`core/queue_model.py`) holds the order and each item's state.

- **Failed items.** An item fails when its start or its run reports an error. It is marked failed and moved to Past Scans, with the reason in the queue log and in the item's tooltip (for a scan, the plain sentence of its window when the window has one). A manual set whose write is refused is a failed item too: a value outside the channel's scan range, outside the device limit, refused by the artificial channel, or a compensated write that was done only partly. The queue asks the channel service for the `WriteResult`, so the reason is shown in plain words, for example `value 12.0 is outside its scan range [0.0, 5.0]`. Scans are unchanged: a refused sweep point is still skipped and stored as `NaN`.
- **Stop on failure.** The tick box under the queue's start button is ticked at every program start and is not saved. Ticked: the queue stops after a failed item, the items after it stay pending, and the log says what failed and what to do; fix the cause and press start again. Unticked: the queue goes on with the next item. The box can be changed while the queue runs; its value at the moment an item fails counts. A failed last item ends the run as completed. A stop the operator asked for (stop, stop after the current scan) keeps its own handling. A scan that the operator stopped in its own window is not a failure when it ends without an error; when it then ends with a real error (for example, a device could not be switched back from scan mode) it is a failed item like any other. Only a start that the operator cancelled with Stop before the scan really began is exempt: the item is marked failed and the queue goes on.
- **Scan windows.** The queue opens the window of each scan it starts. When that scan has ended normally and its files are completely saved, the queue hides the window; a double-click on the item, also in Past Scans, shows it again with its plots. The window stays open when the scan failed or was stopped, when the data file of that run was not saved (the write failed, or only a recovery file was written; the scan-list log then says that the data of that scan was not saved normally and that its window was left open), and when the scan's own questionnaire (its Questionnaire tab, not the queue questionnaire) is enabled, because its questions are answered in that window. A scan that was started by hand (including one the queue only adopted while it ran) is never hidden.
- **Refused actions.** Every action the scan list refuses writes one plain sentence in the log pane of the scan list window, which sits beside the lists. The scan list refuses new work only while ZMeter is closing.

## Progress, logging, autosave, and output

The worker emits remaining/total time and finished/total points after completed points. `Scan` records each `sig_new_data` point and each progress string immediately, but draws plots and progress labels from one timer (`LIVE_REDRAW_INTERVAL_MS`, about 20 Hz), so fast scans cannot queue up redraws on the GUI thread. Plots on hidden pages wait until shown; `flush_live_display()` draws everything before plots are saved or captured at scan end. A line plot clears when its own sweep restarts at point 0, an image when the levels above it move on. `Scan` maintains a bounded display history and persists the current `scan_log`. Each elapsed whole-hour boundary triggers `autosave.json`, overwriting the previous autosave in the configured save directory. See [data_format.md](data_format.md) for output details.

## Compatibility and required tests

Internal scan code does not require legacy compatibility by default. Persisted scan dictionaries, output naming, plot tokens, and signal payloads are relied-upon interfaces: before breaking one, identify consumers and make an explicit migration decision.

At minimum, test changes to:

- level ordering, recursion, index/data shapes, and progress;
- setting-array construction, `NaN` writes, and duplicate-channel precedence;
- manual before/after ordering and timing semantics;
- direct/averaged getter resolution and all-`NaN` behavior;
- grouping and per-device ordering without real hardware;
- artificial/global range skips and adjacent artificial pairs;
- pause, resume, stop while paused, force stop, exception cleanup, and restart;
- signal payloads, plot updates, autosave, and JSON save/load round trips.

All agent-executed tests must be hardware-independent. Provide real-instrument procedures to the user; never execute them.
