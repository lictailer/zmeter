# Watchdog

The watchdog writes a log entry whenever ZMeter stops responding, a scan stops progressing, the program crashes, or an error is left unhandled. Its purpose is that such an event can be analysed afterwards, or while it is still happening, without having to reproduce it.

**The watchdog only writes its log.** It never stops, kills, restarts or changes anything. A frozen window, a stalled scan and every thread stay exactly as they are, and every output keeps its value. What to do next is the user's decision.

Code: `zcore/watchdog.py` (Qt-free), `zui/watchdog_timer.py` (the window heartbeat), started by `start_zmeter.py`.

## The log file

```text
<zmeter folder>\data\watchdog\zmeter_watchdog.log
```

- `data/` is not under version control, so the log never reaches GitHub.
- One text file; every session adds to its end. A log larger than 5 MB when ZMeter starts is kept as `zmeter_watchdog.old.log` and a new one is begun.
- Every entry is written and synced to disk at once. The file can be opened in a text editor while ZMeter is still frozen.
- Each session begins with a `ZMeter started` line (process number, Python, Windows version, branch and commit or release) and ends with `ZMeter closed`. A start line without a closed line means the session did not end normally (crash, Task Manager, power loss).

## What is recorded

| Event | Trigger | Entry |
| --- | --- | --- |
| The window does not respond | The window thread has handled no event for 5 s (`WINDOW_FREEZE_S`), the time after which Windows shows "Not Responding" | `WINDOW NOT RESPONDING`, the state of every scan, and the call stack of every thread |
| It still does not respond | Every 10 s while the freeze lasts (`SNAPSHOT_EVERY_S`) | One line `still not responding, <time>, window thread at the same place`; the full report again when the window thread has moved |
| The window responds again | The first handled event after a report | `window responds again after <time>` |
| A scan does not progress | No finished point and no state change for 30 minutes (`SCAN_STALL_S`), the same for every device | `SCAN NOT PROGRESSING: "<scan>"`, once per stall, with every call stack; later `progresses again after <time>` or `ended ...` |
| The process crashes | A fatal error, for example inside a vendor DLL | `Fatal Python error` or `Windows fatal exception`, with the Python stack of every thread (written by Python's `faulthandler`) |
| An error nobody handled | In a slot (a button, a timer, a signal), in a thread, or one that ends the program | `UNHANDLED ERROR ...` with the traceback |
| Python itself is held | One call keeps the interpreter for 5 s, so not even the watchdog thread can run | `Timeout (0:00:05)!` with the stacks, then `the whole program was held for <time>` |
| Closing takes long | ZMeter has not finished closing 60 s after its event loop ended (`CLOSING_S`) | `ZMETER IS CLOSING AND HAS NOT FINISHED`, then snapshots as for a freeze |

All ZMeter windows (the main window, every scan window and device panel, open or hidden) are served by one window thread. One heartbeat therefore covers all of them.

## Reading a report

An example of the layout (the file names and line numbers are only illustrative):

```text
==== 2026-12-12 14:03:07  WINDOW NOT RESPONDING ====
The window thread has not handled events for 5.2 s (since 2026-12-12 14:03:02).
Scan "gate_sweep": preparing, last progress 5.4 s ago.
Each thread is listed from its start to where it is now; its last entry is the line it is waiting at.
--- window thread (id 9120) ---
  File "start_zmeter.py", line 236, in run_device_manager_start
    code = app.exec()
  ...
  File "core\device_management\manager.py", line 512, in device_instance
    with self._lock:
--- thread "Dummy-7" (id 4412) ---
  ...
  File "devices\sr860\sr860_main.py", line 240, in stop_scan
    QtCore.QMetaObject.invokeMethod(...)
---- 2026-12-12 14:03:17  still not responding, 15.2 s, window thread at the same place ----
==== 2026-12-12 14:04:40  window responds again after 98.0 s ====
```

- The last entry of the window thread is the line where the window is stuck. The last entries of the other threads show what each of them was doing at that moment; in a deadlock, one of them is waiting for the window.
- Threads that wait at the same place (a pool of idle workers) are listed once.
- The report shows where each thread is, not the values it works with, and nothing inside a vendor DLL: the last Python line is the call into it.
- When every snapshot shows a different place, the program is slow, not locked.

## What does not trigger it

- Leaving ZMeter untouched. The heartbeat is a timer and needs no mouse or keyboard.
- A slow step inside a scan (a long wait, a ramp, a move, a temperature step). Scans and device calls run on their own threads; the window stays live. Only the 30 minute scan check looks at them.
- An open dialog or file chooser; the window thread still handles events.
- A paused scan; it reports as waiting on purpose.

Work that keeps the window thread busy for 5 s or more is reported, also when it ends by itself (for example a slow connect at start). That is intended: each such entry names a place where the window really was frozen.

## Notes

- Without the watchdog, PyQt6 already ends the program when a slot raises an error nobody handles. That behavior is unchanged; the traceback is now also in the log.
- A `Windows fatal exception` entry followed by more entries of the same session means the DLL handled the error itself and ZMeter went on.
- The watchdog cannot record what stops the process from outside: Task Manager, Windows shutting down, a hung or unpowered PC.
- A thread of a device that stops by itself while no scan runs and the window responds is not seen by either check.
- When the log cannot be opened, ZMeter starts without the watchdog and says so on the console.
- Only `start_zmeter.py` run as a program starts the watchdog. Tests and scripts that import ZMeter's modules run without one; the calls in `core/scan.py` and `core/scan_logic.py` then do nothing.

## For maintainers

- `Watchdog.beat()` is called every 500 ms by a timer on the window thread and stores a timestamp. The monitor thread (`zmeter-watchdog`, a daemon) wakes every 0.5 s, compares the time, and writes the reports with `sys._current_frames()`.
- `core/scan.py` reports every scan state change (`Scan._set_scan_state`) and `core/scan_logic.py` every finished point and every pass of the pause wait, keyed by the scan's `ScanLogic` object. A scan is followed from `preparing` until it is `idle` again.
- The monitor re-arms `faulthandler.dump_traceback_later` once a second. That timer runs in a C thread and needs no interpreter lock, which covers a call that holds Python.
- `start_zmeter.py` calls `watchdog.window_closing()` at the start of its shutdown (`_shut_down_session`); from then on heartbeats no longer count and only the 60 s closing check runs.
- `zui/watchdog_timer.py` installs a Qt message handler that copies Qt's fatal message into the log and passes every message on unchanged.
- Any new check must keep the rule above: write the log, change nothing.
