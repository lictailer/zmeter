# ZMeter scan editor

`zmeter_scan_editor.html` shows and edits ZMeter scans and queues on any
computer with a browser. It is one file: copy it anywhere and double-click it.
It needs no installation, no internet and no ZMeter folder, and it never talks
to an instrument. This is a tool for you, not an agent skill.

## Use

1. **Load system.** On the lab PC, open Setup capture in ZMeter and click
   **Export system info**. Load that `zmeter_system.md` in the editor. It lists
   the real devices, channels, array getters and scan ranges. Export it again
   after devices are added, removed or renamed.
2. **Open scan** (a scan setting or a finished scan) or **Open queue** (a saved
   queue folder), or drop them on the page. Opened items are added to the end of
   the list, as in ZMeter.
3. **Edit.** Problems are listed in red; they never block the export.
4. **Export scan** writes one JSON file for **Load** in a scan window.
   **Export queue** writes a new folder for **Load queue** in the Scan List.

The opened files are never changed. Review every scan in ZMeter before Start.

## Good to know

- Chrome and Edge save a queue as a folder. Other browsers save a zip: unpack it
  before Load queue.
- A finished scan opens with its settings only. The measured data is not used.
- Without a system file you can still view and edit, but channels and ranges are
  not checked and channel names are typed by hand.
- `artificial_channel_*` and `compensated_*` values are not range checked: the
  system file has neither the artificial channel formula nor the Shift
  Compensation mappings. The editor shows a note.
- Array getters (spectra, images) use pixel numbers for their axis. ZMeter
  replaces them with the calibrated axis when the scan starts.
- The estimated time is the wait times plus the read time per point you enter.
  Instrument ramps are not included.
- Moving or deleting a level, setter or getter also renumbers the plots and
  averaged getters that use it.

## Keeping it in step with ZMeter

The first script block of the page (`zmeter-core`) is a JavaScript copy of the
scan rules and file formats in `core/`. `tests/test_scan_editor.py` runs it next
to ZMeter's code and loads its files with ZMeter's loaders:

```powershell
python -B -m unittest tests.test_scan_editor -v
```

When that test fails after a change in `core/`, change the script block too. The
editor refuses scan files with a newer `format_version` than it knows.
