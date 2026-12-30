# Windows Environment

## Canonical environment

ZMeter targets 64-bit Windows. The maintained environment is `zmeter_Sept2026_environment.yml`, which defines `zmeter_Aug2026` with Python 3.12.12. It includes `zhinst-core==26.7.1.4` for the optional MFLI driver; Zurich Toolkit and Utils are not required.

Create and activate from a Conda-enabled PowerShell or prompt:

```powershell
conda env create -f zmeter_Sept2026_environment.yml
conda activate zmeter_Aug2026
python --version
python -c "import sys; print(sys.executable)"
```

Update an existing environment deliberately:

```powershell
conda env update -f zmeter_Sept2026_environment.yml --prune
conda activate zmeter_Aug2026
```

## Readable dependency list

`environment-dev.yml` in the repository root lists only the direct dependencies, with
version ranges, grouped into core, optional vendor libraries, and Windows-only packages
(commented out so the file also builds on Linux for hardware-free tests). It is
documentation and a development starting point, not the deployment file: the release
workflow packages exactly one root `*environment.yml` file and the installer builds the
lab environment from `zmeter_Sept2026_environment.yml`, so lab PCs keep using that
file. Update both files in the same change when a direct dependency changes.

## .NET dependency

The September YAML includes `pythonnet==3.0.5` (pip). Do not install a separate
package named `clr`: Python.NET provides that import. Its `clr-loader` dependency is resolved by pip. The
manifest retains its exported environment name `zmeter_Aug2026`; use an explicit
`--name` when updating a release-named environment.

[Python.NET 3.0.5](https://pypi.org/project/pythonnet/3.0.5/) declares Python 3.12
support. Python.NET does not supply the instrument vendor DLLs or
Windows .NET runtime; those remain device-specific prerequisites.

For a user whose existing environment lacks it, activate that
ZMeter environment and apply the updated YAML to its actual name. Confirm the
interpreter before checking the installed package:

```powershell
python -c "import sys; from importlib.metadata import version; print(sys.executable); print('pythonnet', version('pythonnet'))"
```

## One-click release environments

Download the standalone installer repository linked from the root README and [release_deployment.md](release_deployment.md), double-click `deploy_zmeter.py`, and choose **Set up Python environment** to create or update the environment belonging to a published release. The tool locates Conda even when it is not on `PATH`, verifies the release ZIP, manifest, tagged commit, and YAML hash, and derives an isolated name such as `zmeter-v1.0` or `zmeter-v1.0-beta.3`.

After the exact `Y` confirmation, new environments use `conda env create --name <name> --file <yaml>`. Existing environments use `conda env update --name <name> --file <yaml> --prune`. Conda output and prompts remain visible in the popup terminal. The exported YAML's `name:` or `prefix:` does not select the destination because `--name` is always explicit.

The installer does not activate the environment, install Windows drivers or vendor runtimes, launch ZMeter, or validate hardware. If Conda fails or is interrupted, review its visible output and the named environment; the tool does not claim rollback or automatically delete it.

Run ZMeter and validation from the repository root because several Qt Designer files use repository-relative paths.

## Python packages versus system software

The MS device integration adds `opencv-python-headless==4.13.0.92` for the
autofocus camera source. The existing NumPy 2.4.1 pin and this package have
compatible Windows CPython 3.12 wheels in a pip resolution preview. No camera
was opened, and this is not a full Conda/Windows install result. Use one OpenCV
variant per environment. The headless build is appropriate because PyQt6,
not OpenCV's HighGUI, owns the application UI; see the
[OpenCV package guidance](https://pypi.org/project/opencv-python-headless/4.13.0.92/).

The Andor camera/spectrograph integration adds `pylablib==1.4.3` (pip). It is
imported only when the Andor device connects, so it does not affect machines
without the camera. It also needs the Andor SDK2 and Shamrock DLLs, installed
with Andor Solis or the Andor SDK (system software, not in the YAML); see
[the device README](../devices/andor/README.md).

attoDRY additionally needs the vendor-provided `atto_device` 1.12.0 wheel.
The companion installer branch `MS/optional-attodry-installation` offers this
only for releases containing the driver and only after explicit opt-in. It
accepts an adjacent/USB-tree wheel or asks for its path, verifies its fixed
SHA-256, stages the canonical filename and installs it into the release-named
environment. Skipping it does not block other devices. The API wheel is not
redistributed; see [the device README](../devices/attodry/README.md). This does
not install vendor OS drivers or validate the cryostat/magnet.

The YAML supplies core Python dependencies such as PyQt6, NumPy, SciPy, PyVISA, NI-DAQmx Python bindings, PyDAQmx, PyQtGraph, `python-pptx`, Pillow, `pywin32`, serial, SSH, and scientific utilities. A Python package does not install or validate the corresponding instrument driver.

System-installed components are lab/device specific:

| Component | Needed for | Notes |
| --- | --- | --- |
| NI-VISA and adapter driver | VISA/GPIB/USB/serial/LAN instruments | Match Windows, adapter, architecture, and vendor requirements |
| NI-DAQmx runtime/driver | NI DAQ integrations | Python binding alone is insufficient |
| Vendor SDK/runtime/DLL | Thorlabs, cryostat, motion, and other vendor modules | Confirm supported model, bitness, DLL search path, and redistribution terms |
| Desktop Microsoft PowerPoint | PPT export | ZMeter uses Windows COM through `win32com`; web-only PowerPoint is insufficient |

Install only the components required by the devices you use. Device-local README files must record their exact optional dependencies.

## Launch configuration

Run:

```powershell
python start_zmeter.py
```

ZMeter opens the Device Manager with `config/device_config.json`. Nothing connects until you click Connect or Connect all. A first start without that file offers to load from a previous ZMeter folder or to start with an empty list.

## Configuration and paths

The default startup configuration is `config/device_config.json` in the ZMeter folder (gitignored, one per machine; [ADR 005](decisions/005-device-setup-and-json-config.md)). `python start_zmeter.py --profile name.json` uses another JSON file as the working file. A JSON file that cannot be read, or that a newer ZMeter wrote, stops the start and is never changed. Scan ranges live in that file.

Relative filenames resolve from the repository root. `--profile name.xlsx` only prints how to convert the workbook with the last version that imports it (`release/beta` at commit `42c31a6`).

A code-reviewed registry entry controls construction, runtime injection, and lifecycle adaptation of a device. Initial data and PPT paths are `<repository>/data` and `<repository>/data/log.pptx`, with backup initially blank; the Main Window fields remain editable for the current session.

Core UI files retain their repository/current-working-directory lookup, while device-package UI files resolve relative to their Python modules under `devices/`. The environment YAML contains a machine-specific exported `prefix`; Conda normally creates the named environment from `name`, and maintainers should review/remove hardcoded export prefixes when regenerating the file.

Shared Kinesis does not use an environment variable, global `PATH` mutation,
Program Files fallback, or device-local DLL search. The tracked
`core/shared_runtime/vendor/thorlabs_kinesis/` directory and manifest must come
from one matching reviewed 64-bit release and remain synchronized. Other
vendor families remain device-specific until a separate typed adapter is
approved. Do not copy a DLL until origin, architecture, loading rule, and
licensing are understood.

## PowerPoint/COM

PPT export uses Qt screen captures and Windows COM. Confirm:

- desktop PowerPoint is installed and can open the target presentation;
- `pywin32` imports in the active environment;
- the target path is writable and no modal PowerPoint dialog is blocking automation;
- UI execution is available—offscreen/headless validation does not prove COM or screen capture behavior.

Current PowerPoint/COM validation status is recorded in
[known_issues.md](known_issues.md).

JSON saving is separate. If PPT export fails, preserve and verify the JSON result rather than assuming both failed or succeeded.

## Common diagnostics

### Python module missing

```powershell
conda activate zmeter_Aug2026
python -c "import sys; print(sys.executable)"
python --version
```

Update from the YAML before installing ad hoc packages. A plain system Python may be 3.12 yet still lack PyQt6 and all project dependencies.

### UI file missing

Run from the repository root. Verify the referenced `.ui` path exists; do not work around it with a machine-specific absolute path.

### Driver/vendor import failure

Separate these questions: Is the Python package installed? Is the system driver/SDK installed? Are both the same architecture? Is the DLL/resource path correct? Is the enabled device actually needed for this profile? Keep optional imports guarded so unrelated mock-only operation remains possible.

### VISA/NI resource missing

The user should verify the resource with vendor/NI tooling, driver compatibility, and exact configured address. Agents must not run resource enumeration, discovery, connection, or probing commands.

### PowerPoint export failure

Verify desktop PowerPoint, `pywin32`, write permission, existing file locks, and modal dialogs. Use temporary copies for diagnostics; never overwrite measurement logs casually.

## Environment-change policy

Dependency and driver changes can destabilize multiple labs. Make the smallest justified change, explain why each new dependency is needed, verify mock-only startup and hardware-independent tests, and update the root README, this file, affected device README, and environment manifest together. Real-driver validation remains a user-executed hardware test.
