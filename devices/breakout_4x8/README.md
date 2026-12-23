# breakout_4x8: 4 x 8 relay breakout box

ZMeter device for the electronic breakout box from
[dsyff/sm](https://github.com/dsyff/sm) (commit `ba3aaba`, 2026-11-06): four
measurement pins M1..M4, eight device contacts D1..D8, one latching relay per
crosspoint (32 relays).

ZMeter works with two firmware versions and picks the behaviour from the
board's `I` reply:

| Board replies | Firmware | What ZMeter can do |
| --- | --- | --- |
| `EBB4X8 2` | sm's protocol-2 sketch, unchanged | At most **one contact per measurement pin**. Configurations are switched with one `A` command. A configuration with two contacts on one pin is refused before anything is sent. |
| `EBB4X8 3` | the sketch in `arduino/breakout_box_4x8/` (derived from sm's with the author's permission) | Any combination of the 32 relays, switched with one `W` command. |

Any other reply (for example a protocol-1 board) is refused and the port is
closed. The sm MATLAB driver requires `EBB4X8 2`, so keeping protocol 2 lets
both sm and ZMeter use the box.

## Hardware summary

- Classic 5 V ATmega328P Nano over USB serial (FTDI), 500000 baud, 8N1, LF.
- 32 Panasonic TX2SA-LT-5V dual-coil latching relays driven by 8 TPIC6B595
  shift-register sinks. Relay Mm-Dd joins measurement input m to device output d.
  Only centre conductors are switched; shields are not switched or grounded.
- Latching contacts keep their position with coils off and across power loss.
  There is no contact feedback: readback is the firmware's commanded state,
  not measured continuity.
- 12 V input through a 0.5 A PPTC. A0 senses half the coil rail; commands are
  refused unless the ADC reads 450..575 (about 4.4..5.6 V, nominal 512).

Board wiring, the coil bit table and SPI ordering are documented in sm's
`code/instruments/@instrument_breakoutBox4x8/README.md`; this sketch uses the
same pins and tables.

## Scan channels

Full names are `<registered label>_<channel>`, e.g. `breakout_4x8_M1`.

| Channel | Set | Get |
| --- | --- | --- |
| `M1`..`M4` | sm's rule: the value must be an integer (within 1e-9). Literal 0 floats the row; other values wrap modulo 8 onto 1..8 (9 -> 1, 16 -> 8, -1 -> 7, -8 -> 8). The new contact closes, then the row's other contacts open. | 0 (open), 1..8, or NaN when the row is unknown or has several closed contacts |
| `config` | Number of a saved configuration. Switches all 32 relays in one command. Unknown or non-integer numbers are rejected before anything is sent; on protocol 2, so is a configuration with several contacts on one pin. | Number of the saved configuration equal to the current state; 0 when known but matching none; NaN when any row is unknown |
| `mask` | (read only) | All 32 relays as one integer, bit `8*(m-1)+(d-1)` = Mm-Dd closed; NaN when any row is unknown |

A sweep crossing 0 on an `M` channel floats that row, as in sm.

## Switching behaviour

Every change, whether from a channel, Apply, or a config switch:

1. closes every new relay first (SET pulses, at most 4 coils per pulse, 10 ms
   pulse plus 2 ms margin);
2. then opens every relay that must open (RESET pulses, at most 4 coils);
3. replies only after every pulse succeeded. A supply or shift-echo failure
   stops at once, marks every row unknown and reports E4 or E5. There is no
   rollback.

For about 12 ms each changing pin touches both its old and its new contacts.
Keep excitation at zero for wiring checks. A row that is unknown (after a
controller reset) gets a SET for each requested contact and a RESET for every
other contact in that row.

Nothing switches on its own: connecting (which may reset the Nano), disconnecting,
stop, force stop, scan end, errors and application exit send no relay command.
Only an explicit set, Apply, config switch or **Float all...** changes relays.

## Panel

On a protocol-2 board the information line says "one contact per pin", and
clicking an open cell in the live matrix or the config editor moves that
pin to the clicked contact (the pin's other contact opens); clicking the closed
cell opens it.

- **Connection:** COM port, Connect, Disconnect, Read state, Read power.
- **Current connections:** a live 4 x 8 matrix. Filled = closed, empty = open,
  `?` = unknown row. Clicking cells stages changes (outlined); the summary lists
  what closes first and what opens after. **Apply** sends one command;
  **Revert** drops staged changes. **Save as new config** stores the staged
  (or current) matrix as a configuration. **Float all...** opens every relay
  after a confirmation.
- **Connector nicknames:** names for M1..M4 and D1..D8, shown in the matrix
  headers and saved in the configuration file. Channel names do not change.
- **Saved configurations:** New, Duplicate, Rename, Delete, a matrix editor,
  **Switch to this config**, and Load / Save / Save as for the file.
- While a scan runs, Apply, Float all, config switching from the panel, and
  Load / Save are locked. The scan's own channel writes still run.
- Device log: connect, disconnect, Apply, config switches, float-all and errors.
- After a missing or unexpected reply, or firmware error E5, the box is locked:
  a red line above the status line says so and every command is refused with
  the same text. Click Disconnect, then Connect on the panel to continue;
  ZMeter does not need a restart.

## Configuration file

One JSON file holds the nicknames and any number of configurations:

```json
{
 "format": "zmeter-breakout-4x8-configs",
 "version": 1,
 "next_number": 3,
 "nicknames": {"M1": "S", "M2": "D", "D3": "gate"},
 "configs": [
  {"number": 1, "name": "start",
   "matrix": [[1,0,0,0,0,0,0,0], [0,0,0,0,0,1,0,0], [0,1,0,0,0,0,0,0], [0,0,0,0,1,0,0,0]]}
 ]
}
```

- Matrix rows are M1..M4, columns D1..D8, 1 = closed. Any combination is allowed.
- A configuration's number is assigned when it is created and kept through
  renames and edits. Numbers are never reused (`next_number`), so a number in a
  saved scan keeps its meaning.
- Saving writes a temporary file, keeps the previous file as `<name>.bak`, then
  replaces it. Loading rejects a wrong format or version, unknown keys,
  duplicate numbers, a wrong matrix shape and values other than 0 or 1; a bad
  file leaves the loaded table unchanged.
- The `config` channel and **Switch to this config** use the last **saved**
  table, never unsaved edits.
- The last file path is remembered per Windows user (Qt settings
  `zmeter/breakout_4x8`, outside the code folder) and loaded when the panel opens.
- Scan data stores only the configuration number (and `mask` if you read it).
  Keep the configuration file with the data.

## Firmware protocols

Protocol 2 is sm's: `I` -> `EBB4X8 2`, and `P`, `G`, `M<r><c>`, `A<dddd>`, `F`
as in the table below (no `R`, no `W`, no `*` in `G`). On protocol 2 ZMeter
reads the state with `G` and switches configurations with `A`; `mask` is
computed from `G`. Protocol 3 adds the rest:

| Request | Reply | Meaning |
| --- | --- | --- |
| `I` | `EBB4X8 3` | Identity |
| `P` | `P<adc>` | Raw coil-rail ADC; works during a power fault |
| `R` | `B<8 hex>` | Mask, most significant digit first (M4 first, M1 last); an unknown row reads `??` |
| `W<8 hex>` | `B<8 hex>` | Set all 32 relays (additions before removals) |
| `G` | `Sdddd` | Per row: 0 open, 1..8 one contact, `*` several, `?` unknown |
| `M<r><c>` | `Sdddd` | Row r (1..4) to exactly contact c (0 = open) |
| `A<dddd>` | `Sdddd` | All four rows, one contact each |
| `F` | `S0000` | Open all 32 relays (explicit only) |
| errors | `E1`..`E5` | Syntax, line too long, invalid digit/row/contact, supply out of range, shift-echo or power failure while switching |

Boot sends no coil pulse and marks every row unknown. The firmware has no
`String`, heap allocation or EEPROM writes; an overlong or abandoned line
(100 ms without a byte) is discarded without executing any part of it.

### Uploading (user-executed)

Only needed for protocol 3 (any relay combination); a board that answers
`EBB4X8 2` works as it is. Disconnect the sample first. With the Arduino IDE
(board "Arduino Nano", processor "ATmega328P"; use "ATmega328P (Old
Bootloader)" only if upload fails),
open `arduino/breakout_box_4x8/breakout_box_4x8.ino` and upload. Or, from the
zmeter folder:

```powershell
arduino-cli compile --fqbn arduino:avr:nano:cpu=atmega328 devices/breakout_4x8/arduino/breakout_box_4x8
arduino-cli upload --fqbn arduino:avr:nano:cpu=atmega328 -p COM3 devices/breakout_4x8/arduino/breakout_box_4x8
```

Replace COM3 with the board's port. Uploading resets the Nano; the relays keep
their positions and every row reads unknown afterwards. A board still running
sm's protocol 1 floats every row when its port opens; protocol 2 and 3 do not.

## Configuration row

The shipped `device_config.xlsx` is frozen (v2 phase 2) and has no
`breakout_4x8` row or Guide entry. Add a row to your local workbook: driver
`breakout_4x8`, the board's COM port as address (for example `COM3`), scan set
`M1, M2, M3, M4, config`, scan get `M1, M2, M3, M4, config, mask`. Excel's
config check shows `UNKNOWN DRIVER` for it because the Guide is frozen; ZMeter
loads the row anyway, because the loader checks drivers against the registry.
Keep `connect_on_start` off until the bench test passes.

## Tests (hardware-independent)

```powershell
python -B -m unittest devices.breakout_4x8.tests.test_breakout devices.breakout_4x8.tests.test_firmware -v
```

`test_breakout` uses a fake serial port and offscreen widgets. `test_firmware`
compiles the real sketch on the host (g++ or clang++) against fake Arduino, SPI,
shift-register and relay models, and checks boot without pulses, every coil bit,
at most four coils per pulse, never both coils of a relay, additions before
removals, pulse timing, framing and fault handling. It is skipped when no host
compiler is installed; the Arduino build is still required.

## User-executed hardware test

Sample disconnected, excitation off.

1. Note what the board replies to `I`. Upload the protocol-3 sketch (above)
   only if you need several contacts on one pin.
2. Enable the `breakout_4x8` row (connect_on_start off), start ZMeter, Connect.
   Expect `EBB4X8 2` (with "one contact per pin") or `EBB4X8 3`, coil supply
   ADC near 509, matrix all `?`.
3. Manually set `M1` to 1, then 9 and -1: expect D1, D1, D7 on row M1, other rows `?`.
4. In the matrix, close M1-D1, M1-D3 and three more relays (on protocol 2,
   M1-D3 replaces M1-D1), read the summary, Apply; check the matrix and the
   `mask` getter.
5. Save it as config 1 with some nicknames, add a different config 2, Save,
   restart ZMeter and check both reload.
6. Set `config` to 2 then 1; check the matrix and that get `config` matches.
   Set `config` to 99: expect a rejection and no relay click.
7. Disconnect and reconnect: expect all `?` and no relay click.
8. Short scan: inner level `config` over saved numbers (or `M1`..`M4` as in sm),
   outer `default_count` 1..3, reading `mask`. Check each point and that the
   last route stays after the scan.
9. Optional: Float all, confirm, expect every relay open.
10. Check a few relays, including a multi-contact row, with a meter; ZMeter
    cannot verify continuity.
