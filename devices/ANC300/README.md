# attocube ANC300

Driver ID: `anc300`, widget `anc300_main.ANC300`. It moves open-loop piezo steppers
by counted steps so that they can replace the scanner in a scan, and switches the
stepper and scanner axes on and off.

## Hardware

| Axis | Module | Use |
| --- | --- | --- |
| 1, 2 | ANM200 | Scanner, driven through the DC input (for example by a nidaq output) |
| 3, 4, 5 | ANM150 | Steppers `x`, `y`, `z`: two ANPx101/LT and one ANPz102/LT |

The mapping is `STEPPER_AXES` and `SCANNER_AXES` in `anc300_hardware.py`. If a module
does not have a setting expected for its slot, the panel log warns and that field stays disabled.

The controller is used through its USB (virtual COM) port at 38400 baud with pyserial.
The address in the device configuration is the port, for example `COM6`.

## Scan channels

| Channel | Set | Get |
| --- | --- | --- |
| `x`, `y`, `z` | Move to this counted position, in steps | Counted position; NaN when unknown |
| `ground_all` | 1 sets all five axes to `gnd`; other values are refused | |
| `enable_all` | 1 sets axes 3 to 5 to `stp`, and axes 1 and 2 to `inp` with the DC input on; other values are refused | |

**Before `ground_all` or `enable_all`, set the voltage that feeds axes 1 and 2 to 0.**
The ANM200 amplifies its DC input, so a nonzero input makes the scanner jump.

A scan that is stopped or fails skips its remaining sets, so a `ground_all` at the end of
a scan is not guaranteed. Use the panel button after a stopped scan.

## Positions

- The ANC300 cannot report a stepper position. ZMeter counts the steps it sends. Connecting
  starts at 0. Steps made on the front panel are not counted; press **Set zero** after them.
- Targets are absolute. Each move sends the whole number of steps that ends closest to the
  target, counted from the steps really sent before, so rounding never adds up along a scan.
- A down step is usually smaller than an up step. **Down/up ratio** is the size of one down
  step relative to one up step. Up steps count +1 and down steps count -ratio. With 0.9, going
  back 90 sends 100 down steps. The ratio is not stored: it is 1 after every start of ZMeter.
- Step size depends on voltage, frequency, temperature and load. Keep them fixed during a map.
- The count cannot detect a mechanical end stop. Set travel limits in the Scan Range window.

## Moves

- A move needs `stp` mode and a step voltage of at most 60 V, the coarse-mode limit of the
  ANPx101/LT and ANPz102/LT. Otherwise it is refused and nothing moves. A move never switches a mode.
- Steps are sent in pieces of at most 0.2 s, and each piece is confirmed with `stepw`. The set
  returns when the last step has finished. The axes stay enabled between points.
- Stop takes effect after the running piece and the count stays valid.
- If an answer is lost during a move, the position is unknown and moves on that axis are refused
  until **Set zero**.
- During a scan, mode, voltage and frequency are read at the first move of each axis only.

## Panel

- **Update** checks all highlighted (edited) settings first and sends nothing if one is out of
  range. Then it sends only the edited settings and reads everything back.
- **Sync from device** reads all settings, for example after a change on the front panel. It
  discards edits that were not sent.
- **Ground all** and **Enable all** act at once.
- Connect only reads. Disconnect and exit leave every mode and output as it is.
- The panel is locked, except **Stop**, while a scan uses the ANC300.

Capacitance is not measured by ZMeter. Measure each axis once on the front panel: the
controller applies its strictest power limit to an axis without a measured value.

## Tests

`python -B -m unittest devices.ANC300.tests.test_anc300 -v` runs against a simulated
controller and never opens a port. No real ANC300 has been operated with this driver yet.

## User-executed hardware test

Only the user runs this. Start with all outputs in a known safe state, the DC inputs of axes 1
and 2 at 0 V, and enough free travel in both directions.

1. Enable the `anc300` row with `connect_on_start` off, start ZMeter and connect. The front
   panel must show no change. The panel must show the same modes, voltages and frequencies as
   the front panel, and no "Axis ..." warning in the log.
2. Change one frequency on the front panel and press **Sync from device**. The new value appears.
3. Set 61 V on axis 3 and press **Update**. It is refused. Set a low voltage and frequency instead.
   Press **Update** and compare with the front panel.
4. Set axis 3 to `stp` with **Update**. Press **Step up** with 1 step and check that the
   x positioner moves. Repeat for axis 4 (y) and axis 5 (z), and note the direction of "up".
5. Move x by a few seconds of steps and press **Stop**. Motion ends within about 0.2 s.
6. Press **Enable all**, then **Ground all**, and compare all five modes with the front panel.
7. Step 100 up and 100 down on a visible feature and set the down/up ratio from the offset.
8. Run a small map (for example 5 x 5) with `anc300_x` read back, then stop a second one halfway.
   Press **Ground all** and disconnect.

## Unused reference

`ANC300_pyLabLib` is a copied pyLabLib source file kept for reference. Nothing imports it.
