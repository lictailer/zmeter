# ZMeter Project Structure

## Purpose and authority

This file is the maintained source for current project structure, module relationships, and runtime paths. Executable code and tests remain authoritative for what actually runs. `AGENTS.md` governs agent behavior and safety; `documents/` contains technical contracts; device-local README files contain verified device-specific setup. Archived material is historical evidence only.

## Active runtime path

```text
start_zmeter.py
  -> PyQt6 QApplication
  -> core.shared_runtime.RuntimeServices
  -> core.device_management.load_profile()
  -> reviewed DriverRegistry -> DeviceManager
  -> core.mainWindow.MainWindow
       -> core.scanlist.ScanList
            -> core.queue_model.LiveQueueModel
            -> core.scan.Scan
                 -> core.scan_logic.ScanLogic
```

The default start opens the Device Manager with `config/device_config.json` (ADR 005); its Session builds each device through the lazy reviewed registry. The checked-in root `device_config.xlsx` workbook is the old start's device list (`--profile <file>.xlsx`, kept for one stable tag) and the first start's import source. `start_zmeter.py` contains no device-specific imports or connection values. `core/scan.py` imports the active `ScanLogic` directly from `core.scan_logic`; the retired `scan_logic_old.py` is kept in `archive/legacy-scan-engine/` and is not on the active path.

## Maintained layout

| Path | Current responsibility |
| --- | --- |
| `start_zmeter.py` | Thin command-line entry point and application/session orchestration: by default the Device Manager start with the JSON device config (`config/device_config.json`, or `--profile <file>.json`); `--profile <file>.xlsx` runs the old workbook start (rollback for one stable tag; logs its removal). Run as a program it starts the watchdog first (`run()`) |
| `device_config.xlsx` | Workbook of the old start; offered for import on a first start without `config/device_config.json` |
| `core/device_management/` | Immutable configuration models, Excel validation, reviewed lazy registration adapters for every driver including the mock (`registrations.py`, each with its address kind and hint for the Device Manager; the core `registry.py` never imports `devices`), call gates, device ownership (fixed list, no runtime add or remove), truthful scan-lifecycle completion, and lifecycle reports |
| `core/device_management/excel_import.py`, `core/device_management/scan_range_limits.py` | Workbook-start transition interface ([ADR 003](documents/decisions/003-v2-architecture.md), removed in phase 2 call 5): the one-time import of `device_config.xlsx` plus `scan_range_limits.json` into the JSON device config (also a command, `python -m core.device_management.excel_import <workbook> <output.json>`), and the `scan_range_limits.json` reader that the main window and the import share |
| `core/device_catalog.py` | Immutable rebuilt channel/catalog snapshots and typed refusal errors |
| `core/mainWindow.py` | App UI, catalog rebuild, dynamic device controls, routing, logged range checks and the scan-start list of written channels without a scan limit, scan coordination, and shutdown barrier |
| `core/scanlist.py` | Available/queue/manual/past item widgets, queue orchestration, per-item manual-set workers, UI state transitions, and the shutdown UI seal |
| `core/queue_files.py`, `core/channel_check.py` | Saved-queue folders (`queue.json` plus scan setting files); hardware-free lookup and replacement of scan/queue channels missing from the device catalog, and the queue pre-start level checks |
| `core/queue_model.py` | Thread-safe live queue entries with stable IDs, ordered pending mutations, current-item ownership, and atomic run completion |
| `core/scan.py` | Scan editor/window, explicit prepare/run/finalize state, bounded lifecycle/output worker, GUI-owned image capture, plot updates, run logging, primary/recovery JSON, save/load/PPT/autosave UI integration |
| `core/scan_file_info.py` | `format_version` and `software` stamped into every scan JSON ZMeter writes (output, recovery/backup, manual save, autosave, setting and queue scan files), read from `deployment-manifest.json` or `.git` without running git; load-time version check; see `documents/data_format.md#format-version-and-software` |
| `core/scan_hooks.py` | Scan-finished hooks: the frozen `ScanFinished` record (name, status, elapsed time, points, JSON path, error, queue run, optional plot PNG) and `ScanHooks`, owned by the main window as `scan_hooks` (moves to the session in v2 phase 2). `Scan._emit_scan_finished` calls every hook once per finished scan after the files are written and before the scan is marked finalized; a failing hook is a warning in the scan log and never affects saving, device restore or the queue. The plot screenshot is captured only when a hook asks for it. Standard library only |
| `core/scan_logic.py` | Active recursive scan worker, grouped I/O, timing, progress, pause/stop, and terminal-result publication; it does not restore device widgets or persist final outputs |
| `core/setup_capture/` | Setup capture: start/end instrument snapshots (`SNAPSHOT_GETTERS` on device logic classes, optional `lab_context/snapshot_channels.json`), the scan window's Questionnaire tab, the queue questionnaire pop-up, the AI model call through the openai SDK (Claude, DeepSeek or any OpenAI-compatible provider) with suggestion fallback, settings saved in `config/setup_capture.json` of the ZMeter folder (one API key per provider in the OS keyring, per PC), and the "Export system info" Markdown file for AI scan planning (`system_export.py`) |
| `skills/zmeter-scan-planner/` | Self-contained AI scan-planning skill installed into Claude or Codex, outside ZMeter: instructions, plan-format and example references, and a standard-library build script that checks a plan against the system export and writes scan setting files or queue folders. It copies the file formats of `core/scan.py` and `core/queue_files.py`; `tests/test_scan_planner_skill.py` loads its output with ZMeter's code |
| `lab_context/` | Hand-edited lab knowledge read by the questionnaire model (`lab_context.md`), suggested questions (`suggested_questions.md`), and an example snapshot-channel override |
| `core/device_command_router.py` | Cross-device catalog/read/write routing under whole-request manager leases |
| `core/measurement_io.py`, `measurement_widgets.py`, `measurement_records.py` | Checked cross-device coordinator routing, channel selectors and unique atomic data/PNG bundles with numeric local-time run keys; no instrument ownership |
| `core/shared_runtime/` | Lazy typed VISA/Kinesis ownership, leases, VISA discovery watchdog/retention, diagnostics, shutdown, fake injection, and local vendor manifests |
| `core/shared_runtime/vendor/thorlabs_kinesis/` | Tracked, manifest-verified Kinesis 1.14.58.26351 runtime and setup instructions |
| `core/all_level.py`, `core/individual_setter.py`, `core/brakets.py` | Scan-level/setter editing and setting-array construction; locked fixed levels for array getters |
| `core/array_getters.py`, `core/array_levels.py` | Array getters: the `ARRAY_GETTERS` declaration (`ArrayGetter`, at most 2 axes), the `ArrayCatalog` the main window provides, shape validation, and the fixed-level sync with level/average/plot-token renumbering; see `documents/scan_engine.md#array-getters` |
| `core/all_plot_settings.py`, `core/all_plots.py` | Plot configuration and presentation |
| `core/scan_info.py`, `core/widget_helpers.py`, `core/plot_config.py` | Default `ScanInfo` template for new scan windows (imports only NumPy); `clearLayout`/`is_float` Qt helpers; `configure_pyqtgraph()`, the global row-major image setting applied when `core.mainWindow` and `core.all_plots` are imported |
| `core/append_to_ppt.py` | PowerPoint slide export through Windows COM; `pywin32` is imported inside the COM function, so `core.scan` imports on any OS |
| `core/artificial_channel_logic.py` | Transformed two-channel state, range/ramp/skip coordination |
| `core/slack_notify/` | Slack direct messages: the main-window row and bot-token dialog (`widgets.py`; token in the OS keyring, email never saved), message texts (`messages.py`), the Web API calls (`client.py`), the stacked plot screenshot (`capture.py`) and `SlackNotifier` (`notifier.py`): a bounded outbox drained by one daemon thread, so scans never wait on Slack. Scan end (the first scan-finished hook, registered by `scan_hook.py`), queue end (`ScanList.on_queue_stopped`) and the built-in `default_slack_notification` setter feed it. `capture.py` also renders the plot screenshot any scan-finished hook can ask for |
| `core/shift_compensation/` | Shift Compensation: mapping CSV loading and cosine/polynomial fits (`fitting.py`), mappings and the `compensated_source_`/`compensated_target_` scan channels (`logic.py`), set files (`persistence.py`) and the mapping-block window (`window.py`); see `documents/shift_compensation.md` |
| `core/channel_value_record.py` | Main-window last-value record of channels written/read through `write_info`/`read_info` and the scan setup snapshots; Shift Compensation's source-readback cache |
| `devices/` | Flat package namespace for device integrations; it performs no eager device imports |
| `devices/mockDevice/` | Legacy three-layer reference device (including the reference `spectrum`/`frame` array getters) over the simulator in `devices/sim_device/simulator.py`, and tests |
| `devices/sim_device/` | Built-in declarative mock device (ADR 004): `simulator.py` (the simulated instrument shared with `mockDevice`), `driver.py` (`SimDriver`), `sim_device.py` (`SimDevice` declaration), tests. Registered as `sim_device` through `zui.bridge.registration.declarative_registration`; its panel is the generated `AutoPanel` |
| `devices/breakout_4x8/` | 4x8 relay breakout box (Arduino Nano; protocol-2 and protocol-3 boards), saved relay configurations and the `config` scan channel |
| `devices/mfli/` | Maintained lazy `mfli` driver: worker-owned Zurich Core client, 25 scalar scan channels, global amplitude/DC ramping (10 V/s, 100 Hz), scan/monitor coordination, managed panel and standalone `MFLI_main.py`, pure address/interface helpers |
| `devices/andor/` | Lazy `andor` driver (pylablib): Andor SDK2 camera with optional Shamrock spectrograph; `spectrum` and `image` array getters, nm centre wavelength, bounded non-retried snaps, ported from the Mfork |
| `devices/auto_focus/`, `devices/auto_position/` | Routed focus search and fixed-reference map registration; separate worker/panels, settings contracts and optional/required run bundles |
| `devices/arduino_steppers/` | Standalone three-motor serial controller and maintained Arduino sketch; routed Z is selected by autofocus |
| `devices/attodry/`, `devices/mc2000b/`, `devices/spectraphysicsx3_laser/` | Lazy startup-only cryostat, chopper and laser integrations; device-local requirements and commissioning procedures |
| `devices/<device>/` | Device-specific widget/logic/hardware integrations, including driver-owned scan/monitor admission, and optional UI/dependencies |
| `zcore/`, `zcore/data/`, `zui/` | Packages for the v2 transition ([ADR 003](documents/decisions/003-v2-architecture.md)); they run only when a workbook enables a declarative device (`sim_device`), except `zui/device_log.py` and the watchdog (`zcore/watchdog.py`, `zui/watchdog_timer.py`), which are always on the active path. `zcore` holds Qt-free, hardware-free code (file formats in `zcore/data/`); `zui` holds the Qt interface. `zcore` never imports `PyQt6`, `core`, `devices`, or `zui` |
| `zcore/watchdog.py`, `zui/watchdog_timer.py` | The watchdog ([documents/watchdog.md](documents/watchdog.md)), always on when ZMeter is started with `start_zmeter.py`: a daemon monitor thread writes `data/watchdog/zmeter_watchdog.log` when the window thread handles no event for 5 s (every thread's call stack, a snapshot every 10 s, the release), when a scan reports no finished point or state change for 30 minutes (`core/scan.py` and `core/scan_logic.py` call `scan_progress`/`scan_ended`), on a crash (`faulthandler`) and on an unhandled error. `watchdog_timer.attach(app)` is the 500 ms heartbeat on the window thread and the copy of Qt's fatal message; `start_zmeter.py` reports the start of its shutdown. It only writes its log and never stops or changes anything |
| `zui/device_log.py` | Shared in-memory device-log presentation and formatting, on the active path: `core/mainWindow.py`, `core/scan_range_main.py`, `core/artificial_channel_2d_main.py` and the old-style device panels import it (moved from `core/device_log.py` in v2 phase 1) |
| `zui/event_bridge.py`, `zui/auto_panel.py` | Qt layer of declarative devices ([ADR 004](documents/decisions/004-declarative-device-sdk.md), decision 6): `QtEventBridge` re-emits `EventBus` events on the GUI thread through one queued signal; `AutoPanel` builds a control panel from a Runner's `DeviceSpec` (one widget per declaration, connection row, state line, device log), submits every call without waiting, locks write controls during a scan, and runs force stop off the GUI thread. Used by `sim_device` through `BridgeWidget` |
| `zui/bridge/` | Bridge adapter, an ADR 003 transition interface removed at the end of phase 5 ([ADR 004](documents/decisions/004-declarative-device-sdk.md), decision 7): `facade.py` generates a real logic class per declarative device (`get_`/`set_` for scan channels, `ARRAY_GETTERS`, `SNAPSHOT_GETTERS`) whose calls go to the Runner at scan priority and raise `DeviceOperationError` on any non-ok result; `widget.py` `BridgeWidget(AutoPanel)` adds `.logic` and the old-style lifecycle methods; `registration.py` `declarative_registration(...)` builds a `DriverRegistration` that imports the device lazily. The only part of `zui` that imports `core` |
| `zcore/devices/`, `zcore/results.py` | Declarative device SDK ([ADR 004](documents/decisions/004-declarative-device-sdk.md)): declaration types (`Parameter`, `Choice`, `ArrayParameter`, `MultiParameter`, `Ramp`, `Stable`, `Trigger`, `Connection`, `@action`, `unlimited`), the `Device` base class with class-creation validation and its immutable `DeviceSpec`, and the `Result` of a device call. Used by `sim_device` |
| `zcore/runner.py`, `zcore/events.py` | Device Runner core ([ADR 004](documents/decisions/004-declarative-device-sdk.md), decision 5): one worker thread and priority queue per device (stop > scan > panel > poll), device-limit checks before every driver call, deadlines with "state unknown" and no retries, connect/disconnect/reset, scan admission and bounded shutdown; stepped ramps, `cancel()` and `force_stop()`, polling paused during scans, safe values on disconnect, shutdown and force stop, the MultiParameter read cache and `wait_stable()`; the thread-safe `EventBus` with the frozen `ValueChanged`, `StateChanged`, `LogEntry`, `Progress` and `ScanAdmission` events. Used by `sim_device` through the bridge adapter |
| `zcore/session.py`, `core/device_management/session_host.py` | The Session ([ADR 005](documents/decisions/005-device-setup-and-json-config.md), decision 8): the Qt-free ordered device list with one status per device (build failed, disconnected, connecting, connected, connected (not verified), failed, wrong instrument), add/remove/rename/set address/set scan settings/replace/save/freeze, connect, connect all, disconnect, published as events on one `EventBus`; and its host on top of `DeviceManager`'s per-device calls (`build_device`, `terminate_device`, `connect_device`, `disconnect_device`, `freeze`), which connects declarative devices through their Runner and polls old-style ones, and follows connects made in a device's own panel (`watch`: Runner `StateChanged` events, old-style `is_connected` probe every second) through `Session.observe`. Used by the Device Manager start (the default start) |
| `zui/device_manager/` | The Device Manager window ([ADR 005](documents/decisions/005-device-setup-and-json-config.md)), imports only `zcore`: `window.py` (table Name/Driver/Address/Identity/Status/Actions, toolbar Add device, Search, Connect all, Disconnect all, Load, Save, Save as, Enter ZMeter, Quit, log pane; follows the Session's events), `add_dialog.py`, `address_box.py` (editable dropdown with Found and Known groups), `import_dialog.py` (Excel import list), `scan_settings_popup.py` (one device's "Use in scans" ticks for control and readout channels, the driver's maximum range as the read-only default range, and the editable scan range), `scan_range_list.py` (the main window's Scan Range window in a Device Manager start: the device list, each with the popup; ticks read-only, ranges read-only while a scan or the queue runs). Search, a device's panel, its channels and the Excel import are injected |
| `core/device_management/device_manager_start.py` | Wires a Device Manager start: registry, `DeviceManager`, `EventBus`, `ManagerSessionHost`, `Session`, known addresses, channel defaults, and the window with the instrument search, panel opener, channel information and Excel import injected. The main window of this start reads scan ranges from the Session and saves changes to the working file. `start_zmeter.py` uses it for the default start |
| `zcore/scan_settings.py`, `core/device_management/channel_info.py`, `devices/channel_defaults.json` | Scan settings (phase 2 PR 7): ticks to `scan_channels` (every channel ticked = key left out), scan range validation inside the driver's maximum range, the limits the main window's write check uses (an empty bound = the maximum range), and the reader of `devices/channel_defaults.json` (the ticks of a newly added device, seeded from the workbook's scan set/get columns; drivers not listed start with every channel). `channel_info.py` finds a device's control (`set_<name>(value)`) and readout (`get_<name>()`) channels on its logic, the same discovery the main window uses, and adds units and maximum ranges from a declarative device's declarations |
| `core/shared_runtime/instrument_search.py` | Search for the Device Manager: lists VISA resources (shared runtime), COM ports (pyserial port list), Kinesis serials and NI-DAQmx devices with product type, each in its own thread with a time limit. Lists only: opens no session or port and sends no command |
| `zcore/channels/` | Channel layer ([ADR 006](documents/decisions/006-channel-layer-and-safety-gate.md)), Qt-free: `ChannelId` (parsed against the device list, longest device name first), `ChannelSpec`, `WriteResult` and `WriteSource`. Not on the active path yet; the channel service follows in phase 2 PR 11 |
| `zcore/device_config.py` | JSON device config ([ADR 005](documents/decisions/005-device-setup-and-json-config.md)): schema version 1, per-entry validation (a bad entry keeps its reason and is written back unchanged), unknown keys kept, atomic save with a 2-space indent, default names `<driver>_<n>`, the reader of `devices/known_addresses.json`, address matching with `*` patterns, the dropdown choices and the default-address rule. Used by the Device Manager start (the default start) |
| `tests/` | Hardware-independent core regression tests, including `tests/test_layering.py` (import rules for `core/`, `zcore/`, `zui/`, declarative device packages and the core device registry; left out of release ZIPs by `.gitattributes`) and `tests/registry_expectations.py` (the one canonical list of registered driver IDs) |
| `tests/lab_test/` | The lab PC scan test, run by the operator on the real instruments with the sample disconnected before a new version is used (`tests/lab_test/README.md`): a test device list, an artificial channel preset, two scan setting files, a queue folder and an optional Shift Compensation set with its queue. All of it is written by `tests/lab_test/make_files.py` (through the scan planner's build script) and checked by `tests/test_lab_test_files.py`. The only part of `tests/` shipped in release ZIPs (`.gitattributes`); ZMeter itself never reads the folder |
| `skills/` | Claude Code / Codex agent skills for zmeter work outside the app (`skills/README.md` lists them and how to install); `zmeter-shift-mapping` and `zmeter-scan-planner` |
| `documents/` | Canonical contracts, current status/readiness, guides, and decisions |
| `data/` | Default local measurement output; ignored by Git |
| `scan_range_limits.json` | Default global scan-output limit configuration |
| `config/device_config.example.json` | Example JSON device config (`mock_device_0`, `sim_device_0`); the rest of `config/` (the machine's `device_config.json`) is ignored by git |
| `devices/known_addresses.json` | Known instrument addresses per driver with labels (entries may use `*`, such as `GPIB*::11::INSTR`), read by the Device Manager and edited only by the lab manager; only devices with a fixed address |
| `zmeter_Sept2026_environment.yml` | Deployment Windows Conda environment (exact export), including openpyxl, Python.NET, and the pinned optional MFLI Core dependency; the release workflow requires exactly one root file matching `*environment.yml` |
| `environment-dev.yml` | Hand-written list of direct dependencies with version ranges (core, optional vendor libraries, Windows-only); not matched by the release filter and not used by the installer |
| `archive/` | Retired documentation/code evidence; not current authority (left out of release ZIPs by `.gitattributes`) |

The standalone deployment installer is maintained in
`https://github.com/lictailer/zmeter-deploy`. ZMeter retains its release-
packaging workflow and the maintained contract in
`documents/release_deployment.md`.

## Device integration inventory

Source subpackages under `devices/` currently include `mockDevice`, `sim_device`, `andor`, `nidaq`, `ni6423`, `keithley24xx`, `hp34401a`, `sr830`, `sr860`, `mfli`, `opticool`, `montana2`, `four9`, `tlpm`, `pem100`, `sp150`, `k10cr1`, `BBD30X`, `attodry`, `mc2000b`, `spectraphysicsx3_laser`, `arduino_steppers`, `breakout_4x8`, `auto_focus`, and `auto_position`. Presence does not establish hardware readiness; see `documents/device_status.md` and device-local READMEs. Legacy autofocus XZ and superseded prototypes live only under `archive/legacy-autofocus/`; the retired `demoDevice` simulator and the unregistered `ANC300` fragment live under `archive/legacy-devices/` (see `archive/README.md`). The `demo_device` driver ID stays registered as an unavailable driver (no device code is imported) so older workbooks that still contain the row keep loading; ADR 003 lists its removal at the end of phase 5. `BBD30X` retains its documented optional Kinesis lifecycle limitations.

The Phase 2 startup-only registry entries are `four9`, `montana2`, `opticool`,
`attodry`, `tlpm`, `mc2000b`, `spectraphysicsx3_laser`, `auto_focus`,
`auto_position` and `arduino_steppers`. They are lazy and selected only through the workbook; their device-local
READMEs and `documents/device_status.md` record environment-specific accepted
limitations.

Maintained VISA packages (`pem100`, `sp150`, `hp34401a`, `keithley24xx`,
`sr830`, and `sr860`) use `VisaRuntime`. K10CR1 and BBD30X use one injected `KinesisRuntime` and the same local
manifest-validated DLL directory. The hardware-free VISA runtime tests use the fake manager in `tests/fixtures/dummy_visa.py`, injected into `VisaRuntime` without patching PyVISA globally.

## Maintenance rule

Update this file when verified module ownership, import paths, entry points, or runtime relationships change. Keep behavioral details in the relevant canonical document and do not restore archived claims without code/test verification.

MFLI uses its own single Core API worker rather than VISA. Its maintained package
keeps address validation and connection helpers in `MFLI_hardware.py`, alongside
`MFLI_logic.py` and `MFLI_main.py`. Development demos and dedicated MFLI tests
remain on `MFLI_dev2.0` and are excluded from the release branch. The router
runs requests for this opt-in device in the background while holding a manager
session lease; the MFLI logic treats routed requests as manual panel work so the
scan gate applies. Integrated scan storage uses the existing channel schema.
