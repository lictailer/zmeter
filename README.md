# ZMeter

ZMeter is a Windows desktop application for coordinating nested physics measurements across multiple laboratory instruments. It provides a PyQt6 interface for defining scan levels, setting device channels, reading measurements, plotting results live, queuing scans, and preserving results as JSON and PowerPoint logs.

The project is used by a small number of laboratories and maintained by a small team. Stability, recoverable data, understandable configuration, and safe equipment behavior take priority over rapid feature expansion.

## What ZMeter does

- Builds multi-level nested scans in which higher-numbered levels change more slowly than lower-numbered levels.
- Discovers scan-facing device getters and setters through each device's logic layer.
- Records array getters (spectra, camera frames; up to 2 axes) at each point of the innermost level, with the array axes added as locked fixed levels.
- Supports linear and explicit setting sequences, multi-setter patterns, settle delays, one-time start waits, and manual actions before or after a scan level.
- Groups device operations during scan execution while keeping the Qt interface responsive.
- Displays configurable line and image plots during acquisition.
- Queues scans and manual set operations for sequential execution.
- Supports pause, resume, clean stop, force-stop propagation, range checks, progress estimates, and scan logging.
- Saves complete scan configuration and acquired data to JSON.
- Appends scan summaries and plot captures to PowerPoint through Windows COM.
- Creates hourly `autosave.json` snapshots during long scans and can copy output to a configured backup location.
- Includes a deterministic mock instrument with simulated channels, ramps, faults, range rejection, and command logging.

## Platform and prerequisites

ZMeter currently targets 64-bit Windows. The maintained environment file pins Python 3.12 and the main Python dependencies, including PyQt6, NumPy, SciPy, PyVISA, NI-DAQmx Python support, `openpyxl`, `python-pptx`, and `pywin32`.

Required for the base application setup:

- 64-bit Windows;
- [Git for Windows](https://git-scm.com/install/windows);
- Conda through [Miniconda, Anaconda, or Miniforge](https://docs.conda.io/projects/conda/en/stable/user-guide/install/windows.html).

Optional components depend on the selected laboratory equipment:

- [NI-VISA](https://www.ni.com/en/support/downloads/drivers/download.ni-visa.html) for VISA resources such as GPIB, serial, USB, or Ethernet instruments;
- [NI-DAQmx](https://www.ni.com/en/support/downloads/drivers/download.ni-daq-mx.html/) for supported NI data-acquisition devices;
- the correct driver for the laboratory's GPIB/USB adapter;
- vendor runtimes for device-specific modules such as Thorlabs or cryostat controllers;
- desktop Microsoft PowerPoint for PPT export; the implementation controls PowerPoint through `win32com`.

Do not install every vendor package by default. Add only the drivers required by the intended laboratory configuration after checking device, driver, Windows, and Python compatibility.

Maintained VISA devices share one lazy `VisaRuntime` manager while retaining
exclusive instrument sessions. K10CR1 and BBD30X share one lazy,
manifest-validated `KinesisRuntime`. The shared Kinesis vendor binaries live in
the tracked `core/shared_runtime/vendor/thorlabs_kinesis/` folder; see its README
before enabling either motion device.

## Installation

Open **Anaconda Prompt**, **Miniconda Prompt**, or a PowerShell session where `conda` is available.

### 1. Clone the repository

```powershell
git clone https://github.com/lictailer/zmeter.git
cd zmeter
```

All launch and validation commands should be run from the repository root because several UI paths are repository-relative.

### 2. Create the maintained environment

```powershell
conda env create -f zmeter_Sept2026_environment.yml
conda activate zmeter_Aug2026
```

The current September environment includes the optional MFLI dependency `zhinst-core==26.7.1.4`. Existing release-named environments can continue to be used when their dependencies match.

For an existing environment after the YAML changes:

```powershell
conda env update -f zmeter_Sept2026_environment.yml --prune
conda activate zmeter_Aug2026
```

Confirm that the intended interpreter is active without importing device modules:

```powershell
python --version
python -c "import sys; print(sys.executable)"
```

The expected Python series is 3.12; the current environment file pins Python 3.12.12.

#### Which environment file to use

| File | What it is | Use it for |
| --- | --- | --- |
| `zmeter_Sept2026_environment.yml` | Full Conda export of the lab environment: every package pinned to an exact build, Windows only. The release workflow packages it and the installer builds the lab environment from it. | Lab PCs and anything that must match a release. Do not edit it by hand. |
| `environment-dev.yml` | Hand-written list of the direct dependencies with version ranges, grouped into core, optional vendor libraries, and Windows-only packages. | Understanding what ZMeter needs, and building a development or hardware-free test environment (including on Linux, leaving out the Windows group). |

`environment-dev.yml` never replaces the deployment file. When a direct dependency
is added or changed, update both files in the same pull request. The file name does not
end in `environment.yml` on purpose: the release workflow requires exactly one root file
matching `*environment.yml`.

## Launching ZMeter

ZMeter starts in the **Device Manager** ([ADR 005](documents/decisions/005-device-setup-and-json-config.md)) with the JSON device config `config/device_config.json` (not committed; one per machine). Nothing connects by itself: add or remove devices, pick addresses (Search lists what is plugged in and sends nothing), set scan settings, connect, then click **Enter ZMeter**. Click a row and use **Move up** / **Move down** to order the devices; the main window lists its device buttons and channel menus in the same order. The list is saved automatically on Enter and on Quit. After Enter the main window's **Device Manager** button opens it again: while no scan and no queue runs, devices can still be added (removing or renaming one needs a restart). Enter ZMeter is greyed out while a device is still connecting (its tooltip names the devices) and comes back by itself when the connect ends. After a "wrong instrument" result the row offers **Retry** (the normal checked connect again, for example after fixing a cable) next to **Connect anyway…**. A refused action is explained in one sentence in the log pane at the bottom of the window, and a greyed-out control says why in its tooltip.

1. Activate `zmeter_Aug2026`.
2. From the repository root, launch:

```powershell
python start_zmeter.py
```

The Setup capture window (experiment description, remembered questionnaire answers, AI provider and model) saves to `config/setup_capture.json` in the same folder, so each ZMeter folder keeps its own and a freshly deployed folder starts empty. API keys stay in Windows Credential Manager, one per PC.

A first start without `config/device_config.json` offers to import `device_config.xlsx`, to load the list from a previous ZMeter folder, or to start with an empty list. `--profile <file>.json` uses another JSON file as the working file:

```powershell
python start_zmeter.py --profile config/device_config.example.json
```

The old workbook start is kept as the rollback for one stable tag and is then removed. It runs only when a workbook is named, and logs that it will be removed:

```powershell
python start_zmeter.py --profile device_config.xlsx
```

In the Device Manager each device's **Scan settings…** button chooses the channels used in scans ("Use in scans" ticks, first set from `devices/channel_defaults.json`) and the scan ranges; an empty scan range means the driver's maximum range. After Enter ZMeter the same popup opens from the Device Manager and from the main window's Scan Range window; it is read-only while a scan or the queue runs, and each change is saved at once.

A JSON device config that cannot be read, or that a newer ZMeter wrote, stops the start with a message and is never changed or replaced. A bad device entry does not stop the start; it is listed red. A missing, unreadable, or structurally invalid workbook (`--profile <file>.xlsx`) fails visibly and is never replaced silently with the default. A blank or incorrect address and a connection failure are nonfatal; the corresponding panel remains available for manual correction unless the driver itself cannot be recognized.

## Configuring a laboratory setup

The device list is edited in the Device Manager and stored in `config/device_config.json` (see [ADR 005](documents/decisions/005-device-setup-and-json-config.md) for the file). The rest of this section describes the `device_config.xlsx` workbook of the old start (`--profile <file>.xlsx`), which the first start can import. Each device row includes:

- a stable `id` and reviewed `driver` ID;
- `enabled` and `connect_on_start` flags;
- one generic text-formatted `address` value; and
- optional comma-separated `scan set` and `scan get` channel filters.

Driver IDs and their explicitly reviewed aliases are matched without regard to letter case. The mock package name `mockDevice` is accepted as a workbook alias and normalized to the stable registry ID `mock_device`; similar spellings are not accepted automatically. The `address` column must remain Excel Text so serials such as `00000000` are preserved. The displayed `config check` column is a review aid; runtime validation reads the source columns directly.

`start_zmeter.py` contains no device imports, addresses, serials, or channel lists. A driver must have a reviewed code-side registry entry before the workbook can select it. Disabled entries never construct or connect a device. The registry recognizes the startup-only Phase 1 IDs `ni6423`, `nidaq`, `pem100`, `sp150`, `hp34401a`, `keithley24xx`, `sr860`, `sr830`, `bbd30x`, and `k10cr1`, plus the Phase 2 IDs `four9`, `montana2`, `opticool`, and `tlpm`. `demo_device` stays registered as an unavailable driver because `demoDevice` is archived: an old workbook that names it still loads, and an enabled row is skipped at startup. The current [device readiness matrix](documents/device_status.md) records registration, validation, accepted limitations, and future work.

The initial data directory is fixed in code as `data/`, the initial PPT file is `data/log.pptx`, and backup is initially blank. Operators can continue changing the data, PPT, and backup fields in the Main Window for the current session.

Startup is best effort after workbook validation. ZMeter shows broad loading
stages, skips an enabled device that cannot be constructed, and continues after
a requested connection fails. The Main Window opens with every successfully
constructed device and includes a read-only, timestamped System Log. Disabled
devices appear only in its startup totals; enabled-device results remain
sanitized. Asynchronous
Keithley24xx, BBD30X, K10CR1, Four9, Montana2, OptiCool, and TLPM requests may still be completing when it opens;
use the corresponding device panel for the final result and manual retry.

The device list stays fixed while ZMeter runs: to add or remove a device,
close ZMeter, edit the workbook and start again. Device panels keep their own
connect and disconnect controls.

Before enabling hardware:

1. Edit the workbook only while ZMeter is closed and review every enabled and startup-connect flag.
2. Confirm the exact instrument model, interface, address, units, limits, and required vendor runtime.
3. Verify that each enabled device implements coherent connect, scan start/stop, force-stop, disconnect, termination, and close behavior.
4. Review `scan_range_limits.json` and ensure its device labels match the configured equipment labels.
5. Keep addresses and serial numbers in the workbook rather than shared core modules.
6. Have the user review and execute a controlled bench procedure before relying on the configuration for measurements.

Real-hardware operation and validation must be performed directly by the user. Coding agents may prepare code and an exact proposed procedure, but must never execute commands that discover, connect to, configure, move, source, trigger, write to, reset, disconnect, or otherwise affect laboratory instruments.

## Instrument integrations in the repository

The flat `devices/` package contains integrations or experimental work for several equipment families:

| Area | Modules present |
| --- | --- |
| Simulation | `mockDevice`, `sim_device` (declarative, v2) |
| NI data acquisition | `nidaq`, `ni6423` |
| Source meters and multimeters | `keithley24xx`, `keithley2450` (declarative, v2), `hp34401a` |
| Lock-in amplifiers | `sr830` (official maintained implementation), `sr860` |
| Cryostats/environment control | `opticool`, `montana2`, `four9`, `attodry` |
| Optical power, modulation, spectroscopy, and motion | `tlpm`, `pem100`, `sp150`, `k10cr1`, `BBD30X`, `mc2000b`, `spectraphysicsx3_laser` |
| Cameras and spectrographs | `andor` (Andor CCD + Shamrock, array getters) |
| Positioning/autofocus | `arduino_steppers`, `auto_focus`, `auto_position` |

The [MS integration notes](documents/ms_lab_integration.md) list changes from
beta.4, optional dependencies, disabled example rows, compatibility and testing.
Retired autofocus prototypes are under `archive/legacy-autofocus/`, not parallel
active devices. This development branch is not itself a published release.

Treat this as a source inventory, not a compatibility or validation matrix. Check the current module, its dependencies, and its lifecycle behavior before selecting it in the workbook.

See [reconstruction status](documents/reconstruction_status.md) for the completed
structural update and remaining release/commissioning gates, and
[known issues](documents/known_issues.md) for confirmed partial behavior and
future fixes.

## Measurement workflow

A typical operator workflow is:

1. Start ZMeter with the intended equipment profile.
2. Confirm device connection state and safe initial values.
3. Open or create a scan in the Scan List window.
4. Add scan levels. `level0` is the innermost/fastest level; higher-numbered levels form slower outer loops.
5. Assign setters, destinations, getters, timing, and optional manual before/after actions. Picking an array getter (for example a spectrum) on the innermost level adds greyed-out fixed levels below it, one per array axis; removing the getter removes them.
6. Configure line or image plots.
7. Review point count, ranges, units, output paths, stop behavior, and backup state.
8. Start the scan and monitor progress and the scan log.
9. Stop safely if device state, data, or limits are unexpected.
10. Confirm that JSON and any requested PPT/backup output were written successfully before changing the setup.

Do not assume a software test proves hardware behavior. Every real setup needs a user-executed bench validation appropriate to the instruments and experiment.

## Data and output behavior

The default local save directory is `data/`.

- JSON filenames begin with a four-digit serial and scan name, for example `0007_gate_sweep.json`.
- Existing names receive a numeric suffix rather than being overwritten.
- JSON stores the scan configuration, setting arrays, acquired data, plot settings, comments, and scan log.
- JSON is written compact (no indentation) because array getters make files large. NumPy arrays are serialized as lists. Current files may contain Python JSON's unquoted `NaN` literal; the loader also accepts the exact string `"NaN"`. See `documents/data_format.md` before changing this compatibility-sensitive representation.
- **Getters...** on each level of the scan window opens the list of what the level records: the devices on the left with the number of chosen channels, the channels of the selected device on the right. A tick applies at once, and getters are recorded in the order they were ticked. Averages of the lower levels are entries on the left. A recorded channel that no longer exists is red; an array getter that the level cannot record is grey with the reason. **Clear all** removes every getter of the level.
- **Save setting** in the scan window writes the scan configuration without data as `scan_setting_<scan-name>.json` (no serial). A linear sweep is stored as start, end and points, not as a list of values; older setting files still load, and an older ZMeter cannot open a new one. **Load** opens setting files and data files alike; channels whose device is missing are kept and marked unresolved. See `documents/data_format.md`.
- **save queue** under the queue list writes the queue to a new folder: one scan setting file per scan, named by queue position (`01_<scan-name>.json`), plus `queue.json` with the order and any manual sets. **load queue** adds a saved queue folder to the end of the queue in that order. **clear queue** removes every pending item from the queue after a confirmation; a running item stays.
- **Stop on failure** under the queue's start button is ticked at every program start. Ticked: when a queue item fails (a scan error, or a manual set whose value a scan range, a device limit or the artificial channel refuses), the queue stops after it, the items after it stay in the queue, and the log pane of the scan list says what failed; fix it and press start again. Unticked: the queue goes on with the next item. The window of a scan that the queue started is hidden when the scan has ended normally and its files are saved; double-click the item (also in Past Scans) to show it again. A failed or stopped scan keeps its window open.
- **AI scan planning**: the `skills/zmeter-scan-planner/` folder is a skill for Claude or Codex, installed outside this repository (Claude Code: copy it to `~/.claude/skills/`; Codex: `~/.agents/skills/`; Claude apps: upload it as a zip). In ZMeter, **Export system info** in the Setup capture window writes `zmeter_system.md` (devices, channel names, range limits, data folder, experiment description, remembered questionnaire answers and `lab_context.md`; no device is read). Give that file to the agent; it asks about anything unconfirmed and writes a scan setting file or a queue folder to open with **Load** or **load queue**. Review every planned scan before starting it.
- **Artificial channels**: the **Artificial Channel** window has a list of artificial channels on the left (**New**, **Copy**, **Rename**, **Delete**) and the page of the selected one on the right. Each one has its own two output channels, formula, limits, readbacks and channel names; the names must differ between them. An edited setting shows in the plot at once; **Set Config** checks and installs the settings and writes nothing. **Save Config** and **Load Config** work on the selected entry, and older config files still load. The plot shows the two outputs, the area the limits allow, the lines of the artificial coordinates, the center, and where the outputs are now, were sent last and would go with the new values. Move the mouse over it to read the two outputs and the two artificial values below the cursor; a click fills the new values and moves nothing. Drag moves the view, the wheel zooms, **Show all** fits it. **Set** moves to the new values and reads **Stop** until the move ends; **Read** reads the two outputs. Two outputs of new-style drivers with a declared ramp start and arrive together. An output without one goes in small steps, 1/100 of its range every 20 ms; take away its **Ramp** tick to write the target at once. When only one of the two has a declared ramp, it moves first at its own rate, and then the other one. A scan warns when two of its artificial channels move the same output. **New** offers two types. **Linear** is the n and E map from three point pairs. **Polar** makes linecuts through a center: sweep `along`, and optionally `across`, `angle`, `center_x` or `center_y` (0 degrees points to +x and the angle grows counter-clockwise; lengths are in the units of the outputs). Three lines of 61 points are `across` with 3 points on the outer level and `along` with 61 points on the inner one.
- **Center from autoposition**: for both types the center is the point (0, 0). Type it in, or let autoposition set it: tick **Set the center of the artificial channel** in the **Auto Position** tab of its panel and choose the artificial channel. Both must move the same two outputs. After every run the point it moved to is the new center. Put the autoposition trigger on a level above `along` (or `n`) to find the center again before each line.
- **Offline scan editor**: open `skills/zmeter-scan-editor/zmeter_scan_editor.html` in a browser on any computer. Load the `zmeter_system.md` export, open a scan or a saved queue folder, edit it, and export files for **Load** or **Load queue**. No ZMeter, installation or internet is needed. See its [README](skills/zmeter-scan-editor/README.md).
- **Slack notifications**: the **Slack** row in the main window sends you a Slack direct message. Save the bot token once with **Bot token...** (kept in the Windows credential store), type your Slack email (never saved, so retype it after each start), press **Test**, then tick **Active**. A scan you start yourself sends its status and a screenshot of its plots when it ends (completed, stopped or error). While a queue runs its scans stay quiet, and the queue sends one message with the last scan's screenshot when it ends. Writing any value to the built-in setter `default_slack_notification` sends a short "ZMeter notification" (at most one per 15 s; extra writes are counted into the next one); **+ Notify** in the scan list adds it as a manual set to drag into a queue as a checkpoint. Sending runs on a background thread: a slow or failed send only logs a warning. One-time Slack app setup: at api.slack.com/apps create an app in the lab workspace, add the bot token scopes `chat:write`, `files:write`, `im:write`, `users:read` and `users:read.email`, install it, and copy the Bot User OAuth Token (`xoxb-...`).
- Long scans overwrite `autosave.json` in the current save directory at each hourly autosave trigger.
- The default PPT path is `data/log.pptx`. PPT output requires desktop PowerPoint and may open it visibly.
- External backup is disabled in the checked-in startup. Current backup handling expects the configured lab backup location and checks for `Z:\` before copying; verify the mapped drive and destination before a measurement.

Measurement JSON, PPT files, autosaves, logs, and temporary captures should not be committed to source control.

## Hardware-independent validation

Run validation only after confirming that the selected command, imports, fixtures, and setup cannot access instruments.

```powershell
python -B -m unittest discover -s tests -p "test_*.py" -v
python -B -m unittest discover -s devices/mockDevice/tests -p "test_*.py" -v
python -B -m unittest discover -s devices/sim_device/tests -p "test_*.py" -v
python -B -m unittest discover -s devices/keithley2450/tests -p "test_*.py" -v
```

For changed Python files:

```powershell
python -B -m py_compile <changed-file-1.py> <changed-file-2.py>
```

These checks provide static, unit, mock/simulation, or offscreen-GUI evidence only. They do not validate physical instruments.

## Release installer

Installer repository: [lictailer/zmeter-deploy](https://github.com/lictailer/zmeter-deploy).
The maintained ZMeter-side release boundary is documented in
[release_deployment.md](documents/release_deployment.md).

Download the standalone installer repository, then double-click `deploy_zmeter.py` to install a verified published ZMeter release or create/update its release-specific Conda environment. The first time, if Windows asks how to open the file, choose **Python**, enable **Always**, and ensure it uses `python.exe`, not `pythonw.exe`.

The tool retrieves only published releases from `lictailer/zmeter`, requires an exact `Y` before making changes, shows download/extraction progress, and leaves Conda output attached to the terminal. It does not activate the environment, launch ZMeter, install drivers, or access hardware. The window stays open until Enter is pressed.

From the standalone installer repository, maintainers can run `python deploy_zmeter.py --preview` to use live release and Conda state without downloading or changing anything. `--catalog <path>` is an offline fixture preview and can never perform an installation. A public release needs no token; `GITHUB_TOKEN` may contain an optional read-only token for rate-limited access and is never printed or stored.

## Project layout

```text
start_zmeter.py                 Thin entry point: the Device Manager start, or the old workbook start for --profile <file>.xlsx
device_config.xlsx              Workbook of the old start; offered for import on a first start
core/                           Scan UI, queue, execution, plotting, routing, and persistence
core/device_management/         Workbook loading, reviewed registry, manager ownership
core/shared_runtime/            Shared VISA/Kinesis ownership and local vendor manifests
devices/                        Flat package namespace for device integrations
devices/mockDevice/             Legacy simulated reference device and its tests
devices/sim_device/             Declarative simulated device (v2) and the shared simulator
devices/keithley2450/           Declarative Keithley 2450 SourceMeter (v2)
devices/<device>/               Device-specific widget, logic, hardware, and UI files
tests/                          Hardware-independent core regression tests
skills/zmeter-scan-planner/     AI scan-planning skill for Claude or Codex (installed separately)
skills/zmeter-scan-editor/      Offline scan and queue editor (one HTML file for a browser)
data/                           Default local measurement output
scan_range_limits.json          Configured scan-output limits
zmeter_Sept2026_environment.yml  Deployment Conda environment (exact export; release workflow and installer use it)
environment-dev.yml             Readable direct dependencies for development and hardware-free tests
project_structure.md            Authoritative maintained structure documentation
AGENTS.md                       Coding-agent policy and safety instructions
archive/                        Historical documentation and retired material
```

See `project_structure.md` for the maintained structural reference. Executable code and tests remain authoritative for what actually runs.

## Troubleshooting

### `ModuleNotFoundError` for PyQt6, NumPy, PyVISA, or another dependency

Confirm that `zmeter_Aug2026` is active and that `python -c "import sys; print(sys.executable)"` points into that environment. Update the environment from the YAML rather than installing isolated packages until the dependency difference is understood.

### A `.ui` file cannot be found

Launch `python start_zmeter.py` from the repository root. Several UI files are loaded with repository-relative paths.

### PowerPoint export fails

Confirm that desktop Microsoft PowerPoint and `pywin32` are available, that the target presentation is writable, and that no modal PowerPoint dialog is blocking COM automation. JSON saving is separate; confirm the JSON result even if PPT export fails.

### VISA or GPIB equipment is missing

The user should confirm the correct NI-VISA and adapter drivers, inspect the resource in NI Measurement & Automation Explorer, and verify the configured address. Do not repeatedly probe an unknown resource from ZMeter.

### NI-DAQ equipment is missing

The user should verify the installed NI-DAQmx version, device support, Windows recognition, and the configured NI device name before launching a hardware profile.

### Data saves locally but not to backup

Check the backup field, mapped drive availability, permissions, and the current `Z:\` requirement. Treat local JSON as the primary recovery artifact until the backup copy is confirmed.

### The GUI freezes or shutdown hangs

Record the active device, operation, and whether a scan or monitor was running. Avoid forcing new commands into an uncertain device state. Use the intended stop/force-stop path, then have the user verify instrument state directly.

## Contributing and maintenance

Before changing the project:

1. Read `AGENTS.md` for engineering, safety, validation, and reporting policy.
2. Read `project_structure.md` and trace the current executable path in code.
3. Preserve pre-existing working-tree changes.
4. Keep hardware I/O in hardware layers, scan coordination in logic, and UI behavior in widgets.
5. Prefer focused, understandable changes and hardware-independent regression coverage.
6. Update maintained documentation when setup, structure, channels, data formats, workflows, limits, or lifecycle behavior changes.
7. Report what was tested, what was not tested, and the user-executed hardware-validation status.

Current technical documents are indexed in `documents/README.md`. Historical
plans and evidence are indexed in `archive/README.md`; they may contain stale or
lab-specific information and are not current authority.

## License

No license file is currently present in the repository. Do not assume permission for external redistribution, especially for vendor binaries or proprietary SDK components, until the maintainers add an explicit license and confirm third-party terms.
