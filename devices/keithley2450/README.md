# keithley2450

## Purpose and status

`keithley2450` is a **declarative** driver (ADR 004) for the Keithley 2450 SourceMeter, written to make gate scans fast: one `READ?` per point gives voltage and current, and a small step is one write. It does not support the 2400; the 2400 keeps `keithley24xx`.

Registry ID `keithley2450`, VISA address (from Search), shared VISA runtime. The panel is the generated `AutoPanel`.

The instrument must use its own SCPI command set: front panel MENU > System > Settings > Command Set > SCPI, then restart it. Connect checks `*LANG?` and refuses any other command set (SCPI2400, TSP) with that hint.

| File | Role |
| --- | --- |
| `driver.py` | `Keithley2450Driver`: plain SCPI calls over a lease from the shared `VisaRuntime`. |
| `keithley2450.py` | `Keithley2450`: the declaration, and the saved ramp settings. |
| `tests/` | A fake 2450 (`fake_2450.py`), Runner tests and an offscreen panel test. |

## What it never does

- Never sends `*RST`, never changes a range, a source limit (current limit, voltage limit) or the output on its own. Set ranges and limits on the front panel.
- Connect starts with a device clear (GPIB SDC: drops a reply left by an interrupted session, changes no setting), then only reads (`*IDN?`, `*LANG?`, `:SOUR:FUNC?`, every panel value). The one exception: if the measure function does not match the source function, it writes `:SENS:FUNC` (source voltage measures current, source current measures voltage). Ranges are kept per function by the instrument.
- Disconnect and shutdown send nothing: the output stays on or off, at its level. There is no safe value.

## Declarations

| Name | Kind | Behavior |
| --- | --- | --- |
| `source_mode` | panel, `voltage` / `current` | `:SOUR:FUNC` and the matching `:SENS:FUNC`. Allowed with the output on; the output is not touched. Not a scan channel |
| `output` | panel, bool | `:OUTP ON/OFF`. Not a scan channel |
| `source_voltage` | scan control and readout, V, -210 to 210 | Ramped. Reads `:SOUR:FUNC?` and `:SOUR:VOLT?` (the programmed level) before the first step, so a front panel change is the start. Refused with an error while sourcing current |
| `source_current` | scan control and readout, A, -1.05 to 1.05 | Same for current. Refused while sourcing voltage |
| `voltage`, `current` | scan readouts (`MultiParameter`) | One `:READ? "defbuffer1", SOUR, READ`: the source value (source readback) and the measurement. One read serves both channels at a scan point |
| `nplc` | panel, 0.01 to 10, snapshot | Written to both measure functions, so a mode change keeps it |
| `voltage_ramp_rate`, `voltage_ramp_threshold` | panel, V/s and V, snapshot | Default 1 V/s and 0.25 V |
| `current_ramp_rate`, `current_ramp_threshold` | panel, A/s and A, snapshot | Default 1 uA/s and 0.25 uA |
| `current_limit`, `voltage_limit` | read only, snapshot | `:SOUR:VOLT:ILIM?`, `:SOUR:CURR:VLIM?` |
| `limit_tripped` | read only | Whether the active limit is reached |
| `error_count` | read only | Entries in the error queue (read them on the front panel) |

## Ramps

The Runner ramps both sources: 10 steps per second, each step at most `rate x 0.1 s`. Before the first step it reads the source function and the programmed level from the instrument. When the target is within the ramp threshold of that level, it is one write and no wait. With the defaults (1 V/s, 0.25 V) a scan step of 0.02 V costs `:SOUR:FUNC?`, `:SOUR:VOLT?` and one `:SOUR:VOLT` write; a 1 V move takes 1 s in 0.1 V steps. A threshold of 0 always ramps. A ramp is stopped by the panel's Stop or a scan Stop; nothing is sent then, so the output stays at the last step.

## Saved settings

The four ramp settings are saved per VISA address in `config/keithley2450.json` (the git-ignored `config/` folder of the ZMeter folder, next to `device_config.json`) every time one is set on the panel, and loaded at connect. A missing or invalid value falls back to the default.

## Tests

```powershell
python -B -m unittest discover -s devices/keithley2450/tests -p "test_*.py" -v
```

Hardware: none (fake instrument behind a fake VISA manager).
