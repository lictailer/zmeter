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

## Connect, disconnect

- Connect starts with a device clear (GPIB SDC: drops a reply left by an interrupted session, changes no setting), checks `*IDN?` and `*LANG?`, and matches the measure function to the source function (source voltage measures current, source current measures voltage).
- Then it initializes the instrument, like sm's K2450 setup. Each setting is read first and written only when it differs, so a 2450 that is already set up with the output on gets no write: the saved current limit, default 100 nA (`:SOUR:VOLT:ILIM`), voltage limit 21 V (`:SOUR:CURR:VLIM`), source delay auto and source readback on (both functions), display backlight on (`ON50` if it was off), current measure range fixed at the saved range, default 1 uA (`:SENS:CURR:RANG:AUTO OFF`, `:SENS:CURR:RANG`), and last the output on. The output turns on at the programmed level, which connect does not change.
- The 1 uA range is there for speed: a level change takes 18 ms on it and about 0.4 s on the fixed 100 nA range (lab test 2026-12-18), at the cost of a coarser current reading. A range set on the front panel after connect stays until the next connect; on the 100 nA range the 2450 falls behind the 20 Hz ramp steps and finishes a ramp after ZMeter reports it done.
- Never sends `*RST` and changes no other range.
- Disconnect and shutdown send nothing: the output stays on or off, at its level. There is no safe value.

## Declarations

Panel groups, top to bottom: Connection, Source, Measurement, Settings.

| Name | Kind | Behavior |
| --- | --- | --- |
| `source_mode` | panel, `voltage` / `current` | `:SOUR:FUNC` and the matching `:SENS:FUNC`. Allowed with the output on; the output is not touched. Not a scan channel |
| `output` | panel, bool | `:OUTP ON/OFF`. Turned on at connect if off. Not a scan channel |
| `source_voltage` | scan control and readout, V, -210 to 210 | Ramped. Reads `:SOUR:FUNC?` and `:SOUR:VOLT?` (the programmed level) before the first step, so a front panel change is the start. Refused with an error while sourcing current |
| `source_current` | scan control and readout, A, -1.05 to 1.05 | Same for current. Refused while sourcing voltage |
| `voltage`, `current` | scan readouts (`MultiParameter`) | One `:READ? "defbuffer1", SOUR, READ`: the source value (source readback) and the measurement. One read serves both channels at a scan point |
| `nplc` | panel, 0.01 to 10, snapshot | Written to both measure functions, so a mode change keeps it |
| `current_limit` | panel, 1 nA to 1.05 A, snapshot | Default 100 nA. Written at once, read back, saved, and set again at each connect. A value the 2450 does not take is an error and is not saved |
| `current_range` | panel, `10 nA` to `1 A`, snapshot | Default `1 uA`, a fixed range. Same rules; the limit and the range must fit together |
| `voltage_ramp_rate`, `voltage_ramp_threshold` | panel, V/s and V, snapshot | Default 1 V/s and 0.5 V |
| `current_ramp_rate`, `current_ramp_threshold` | panel, A/s and A, snapshot | Default 1 uA/s and 0.25 uA |

## Ramps

The Runner ramps both sources: 20 steps per second, each step at most `rate x 0.05 s` (a level change takes 18 ms inside the 2450 on the 1 uA range). Before the first step it reads the source function and the programmed level from the instrument. When the target is within the ramp threshold of that level, it is one write and no wait. With the defaults (1 V/s, 0.5 V) a scan step of 0.02 V costs `:SOUR:FUNC?`, `:SOUR:VOLT?` and one `:SOUR:VOLT` write; a 2 V move takes 2 s in 0.05 V steps. A threshold of 0 always ramps. A ramp is stopped by the panel's Stop or a scan Stop; nothing is sent then, so the output stays at the last step.

## Saved settings

The four ramp settings are saved per VISA address in `config/keithley2450.json` (the git-ignored `config/` folder of the ZMeter folder, next to `device_config.json`) every time one is set on the panel, and loaded at connect. A missing or invalid value falls back to the default.

## Tests

```powershell
python -B -m unittest discover -s devices/keithley2450/tests -p "test_*.py" -v
```

Hardware: none (fake instrument behind a fake VISA manager).
