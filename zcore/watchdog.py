"""Watchdog: a log of every time ZMeter stops responding, stalls or fails.

The watchdog only writes to its log file. It never stops, kills, restarts or
changes anything: a frozen window, a stalled scan and every thread stay
exactly as they are, so the user decides what to do after reading the log.

It records four kinds of event in ``data/watchdog/zmeter_watchdog.log``:

1. The window does not respond. The window thread calls :meth:`Watchdog.beat`
   from a timer (``zui/watchdog_timer.py``). When no beat arrives for
   ``WINDOW_FREEZE_S`` (the time after which Windows shows "Not Responding"),
   a report with the call stack of every thread is written at once and synced
   to disk, so it can be read while the window is still frozen. While the
   freeze lasts, a snapshot follows every ``SNAPSHOT_EVERY_S``: one line when
   the window thread is still at the same place, the full report when it
   moved. One line records the release and the duration.
2. A scan does not progress. ``core/scan.py`` and ``core/scan_logic.py``
   report every state change and finished point with :func:`scan_progress`.
   ``SCAN_STALL_S`` without progress writes one report; the scan is not
   touched.
3. The process crashes (for example inside a vendor DLL): ``faulthandler``
   writes the Python stacks to the same file.
4. An error nobody handled: in a ``threading`` thread (``threading.excepthook``),
   and whatever the caller reports with :func:`log_error` (Qt's fatal message
   for an unhandled error in a slot, an error that ends the program).

All of ZMeter's windows are served by one window thread, so one heartbeat
covers every window, open or hidden.

One case needs help from outside Python: a call that keeps Python itself
held (a C call that does not release the interpreter lock) also stops the
monitor thread. For that, the monitor re-arms a ``faulthandler`` timer on
every pass; that timer runs in a C thread and writes the stacks (headed
``Timeout``) when the monitor has not run for ``WINDOW_FREEZE_S``.

What cannot be recorded from inside: Windows ending the process, the PC
hanging or losing power. A start line without a later "closed" line is the
only trace of those.

Qt-free and standard library only.
"""

from __future__ import annotations

import atexit
import datetime
import faulthandler
import os
import platform
import sys
import threading
import time
import traceback
from pathlib import Path

WINDOW_FREEZE_S = 5.0
"""Seconds without a window heartbeat before the first report."""

SNAPSHOT_EVERY_S = 10.0
"""Seconds between snapshots while the window stays frozen."""

SCAN_STALL_S = 30 * 60.0
"""Seconds without scan progress before the scan report (every device)."""

CLOSING_S = 60.0
"""Seconds ZMeter may take to close before that is reported."""

POLL_S = 0.5
"""Seconds between two passes of the monitor thread."""

LOG_NAME = "zmeter_watchdog.log"
OLD_LOG_NAME = "zmeter_watchdog.old.log"
MAX_LOG_BYTES = 5 * 1024 * 1024
"""A log larger than this at start is kept as ``OLD_LOG_NAME`` and a new one begun."""

_RULE = "=" * 4
_STACK_NOTE = (
    "Each thread is listed from its start to where it is now; "
    "its last entry is the line it is waiting at.\n"
)


def _now_text(offset_s: float = 0.0) -> str:
    moment = datetime.datetime.now() - datetime.timedelta(seconds=offset_s)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _duration_text(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 120:
        return f"{seconds:.1f} s"
    minutes = seconds / 60.0
    if minutes < 120:
        return f"{minutes:.1f} min"
    return f"{minutes / 60.0:.1f} h"


class Watchdog:
    """One watchdog writing one log file. Use :func:`start` for the
    process-wide one; the class itself is for tests."""

    def __init__(
        self,
        log_path: str | os.PathLike,
        *,
        window_freeze_s: float = WINDOW_FREEZE_S,
        snapshot_every_s: float = SNAPSHOT_EVERY_S,
        scan_stall_s: float = SCAN_STALL_S,
        closing_s: float = CLOSING_S,
        poll_s: float = POLL_S,
        python_held_s: float | None = None,
        details: str = "",
    ) -> None:
        self.log_path = Path(log_path)
        self.window_freeze_s = float(window_freeze_s)
        self.snapshot_every_s = float(snapshot_every_s)
        self.scan_stall_s = float(scan_stall_s)
        self.closing_s = float(closing_s)
        self.poll_s = float(poll_s)
        # The C timer for a held interpreter; None switches it off (tests).
        self.python_held_s = (
            self.window_freeze_s if python_held_s is None else float(python_held_s)
        )
        self._details = str(details)

        self._file = None
        self._io_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

        # Window heartbeat; guarded by _lock.
        self._phase: str | None = None  # None, "watching" or "closing"
        self._last_beat = 0.0
        self._closing_at = 0.0
        self._window_ident: int | None = None
        # The freeze being followed; used by the monitor thread only.
        self._freeze: dict | None = None

        # key -> {"label", "state", "last", "stalled_at"}; guarded by _lock.
        self._scans: dict[object, dict] = {}

        self._fault_was_enabled = False
        self._previous_thread_hook = None
        self._armed_at = float("-inf")

    # ------------------------------------------------------------------
    # Start and stop
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Open the log, switch on crash and thread-error logging and start
        the monitor thread. Raises ``OSError`` when the log cannot be opened."""
        if self._started:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_path.stat().st_size > MAX_LOG_BYTES:
                os.replace(self.log_path, self.log_path.with_name(OLD_LOG_NAME))
        except OSError:
            pass
        self._file = open(
            self.log_path, "a", encoding="utf-8", errors="backslashreplace"
        )
        self._started = True
        details = f", {self._details}" if self._details else ""
        self._write(
            f"\n{_RULE} {_now_text()}  ZMeter started (process {os.getpid()}, "
            f"Python {platform.python_version()}, {platform.platform()}{details}) {_RULE}\n"
        )

        self._fault_was_enabled = faulthandler.is_enabled()
        faulthandler.enable(file=self._file, all_threads=True)
        self._previous_thread_hook = threading.excepthook
        threading.excepthook = self._thread_hook

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="zmeter-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Write the closing line and undo everything :meth:`start` did."""
        if not self._started:
            return
        self._started = False
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._thread = None
        if self._armed_at != float("-inf"):
            faulthandler.cancel_dump_traceback_later()
        if threading.excepthook == self._thread_hook:
            threading.excepthook = self._previous_thread_hook
        faulthandler.disable()
        if self._fault_was_enabled:
            try:
                faulthandler.enable()
            except Exception:  # noqa: BLE001 - no usable stderr
                pass
        self._write(f"{_RULE} {_now_text()}  ZMeter closed {_RULE}\n")
        with self._io_lock:
            file, self._file = self._file, None
        if file is not None:
            try:
                file.close()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Window heartbeat (called on the window thread)
    # ------------------------------------------------------------------
    def watch_window(self) -> None:
        """Begin the window check; the calling thread is the window thread."""
        with self._lock:
            self._window_ident = threading.get_ident()
            self._last_beat = time.monotonic()
            self._phase = "watching"

    def beat(self) -> None:
        """The window thread is alive: called from its timer."""
        # A single attribute store: no lock, so a beat can never wait.
        self._last_beat = time.monotonic()

    def window_closing(self) -> None:
        """The event loop has ended and ZMeter is shutting down: from now on
        only a shutdown longer than ``closing_s`` is reported (heartbeats no
        longer count)."""
        with self._lock:
            if self._phase != "watching":
                return
            self._closing_at = time.monotonic()
            self._phase = "closing"

    # ------------------------------------------------------------------
    # Scan progress (called on any thread)
    # ------------------------------------------------------------------
    def scan_progress(self, key, label: str | None = None, state: str | None = None) -> None:
        """The scan ``key`` made progress (a state change or a finished point)."""
        now = time.monotonic()
        recovered = None
        with self._lock:
            entry = self._scans.get(key)
            if entry is None:
                entry = {"label": "scan", "state": "running", "last": now, "stalled_at": None}
                self._scans[key] = entry
            if label is not None:
                entry["label"] = str(label)
            if state is not None:
                entry["state"] = str(state)
            if entry["stalled_at"] is not None:
                recovered = (entry["label"], now - entry["last"])
                entry["stalled_at"] = None
            entry["last"] = now
        if recovered is not None:
            self._write(
                f'{_RULE} {_now_text()}  scan "{recovered[0]}" progresses again '
                f"after {_duration_text(recovered[1])} {_RULE}\n"
            )

    def scan_ended(self, key) -> None:
        """The scan ``key`` is idle again; it is no longer followed."""
        now = time.monotonic()
        with self._lock:
            entry = self._scans.pop(key, None)
        if entry is not None and entry["stalled_at"] is not None:
            self._write(
                f'{_RULE} {_now_text()}  scan "{entry["label"]}" ended '
                f"{_duration_text(now - entry['last'])} after its last progress {_RULE}\n"
            )

    # ------------------------------------------------------------------
    # Errors
    # ------------------------------------------------------------------
    def log_error(self, title: str, text: str) -> None:
        """Record an error nobody handled, with its traceback text."""
        body = str(text).rstrip("\n")
        self._write(f"\n{_RULE} {_now_text()}  {title} {_RULE}\n{body}\n")

    def _thread_hook(self, args) -> None:
        try:
            if args.exc_type is not SystemExit:
                name = getattr(args.thread, "name", "?")
                self.log_error(
                    f'UNHANDLED ERROR in thread "{name}"',
                    "".join(
                        traceback.format_exception(
                            args.exc_type, args.exc_value, args.exc_traceback
                        )
                    ),
                )
        except Exception:  # noqa: BLE001 - logging must never add a failure
            pass
        previous = self._previous_thread_hook
        if previous is not None:
            previous(args)

    # ------------------------------------------------------------------
    # Monitor thread
    # ------------------------------------------------------------------
    def _run(self) -> None:
        last_pass = time.monotonic()
        while not self._stop.wait(self.poll_s):
            try:
                now = time.monotonic()
                self._arm_python_held_timer()
                gap = now - last_pass
                last_pass = now
                if gap >= max(self.window_freeze_s, 4 * self.poll_s):
                    # Nothing in Python ran: one call kept the interpreter,
                    # or the PC slept. The C timer wrote the stacks, if any.
                    self._write(
                        f"{_RULE} {_now_text()}  the whole program was held for "
                        f"{_duration_text(gap)} (one call kept Python busy, or the PC "
                        f"was asleep); a 'Timeout' report just above shows where {_RULE}\n"
                    )
                    with self._lock:
                        if self._phase == "watching" and self._freeze is None:
                            self._last_beat = max(self._last_beat, now)
                self._check_window(now)
                self._check_scans(now)
            except Exception:  # noqa: BLE001 - the watchdog must not die
                try:
                    self._write(
                        f"{_RULE} {_now_text()}  watchdog error {_RULE}\n"
                        f"{traceback.format_exc()}"
                    )
                except Exception:  # noqa: BLE001
                    pass

    def _arm_python_held_timer(self) -> None:
        if self.python_held_s is None or self.python_held_s <= 0:
            return
        file = self._file
        if file is None:
            return
        # Re-arming starts a new C thread, so not on every pass.
        now = time.monotonic()
        if now - self._armed_at < min(1.0, self.python_held_s / 4):
            return
        self._armed_at = now
        faulthandler.dump_traceback_later(self.python_held_s, repeat=False, file=file)

    def _check_window(self, now: float) -> None:
        with self._lock:
            phase = self._phase
            last_beat = self._last_beat
            closing_at = self._closing_at
        if phase is None:
            return
        freeze = self._freeze
        if freeze is not None:
            released = phase == "watching" and last_beat > freeze["since"]
            if released or phase != freeze["phase"]:
                self._freeze = None
                if freeze["phase"] == "watching":
                    self._write(
                        f"{_RULE} {_now_text(now - last_beat)}  window responds again "
                        f"after {_duration_text(last_beat - freeze['since'])} {_RULE}\n"
                    )
                return
            if now - freeze["last_snapshot"] >= self.snapshot_every_s:
                freeze["last_snapshot"] = now
                self._write_snapshot(freeze, now)
            return
        if phase == "watching":
            limit, since = self.window_freeze_s, last_beat
        else:
            limit, since = self.closing_s, closing_at
        silent = now - since
        if silent < limit:
            return
        stacks, window_signature = self._stacks()
        self._freeze = {
            "since": since,
            "phase": phase,
            "last_snapshot": now,
            "signature": window_signature,
        }
        if phase == "watching":
            head = (
                f"\n{_RULE} {_now_text()}  WINDOW NOT RESPONDING {_RULE}\n"
                f"The window thread has not handled events for {_duration_text(silent)} "
                f"(since {_now_text(silent)}).\n"
            )
        else:
            head = (
                f"\n{_RULE} {_now_text()}  ZMETER IS CLOSING AND HAS NOT FINISHED {_RULE}\n"
                f"Closing began {_duration_text(silent)} ago ({_now_text(silent)}).\n"
            )
        self._write(head + self._scan_lines(now) + _STACK_NOTE + stacks)

    def _write_snapshot(self, freeze: dict, now: float) -> None:
        stacks, window_signature = self._stacks()
        lasted = _duration_text(now - freeze["since"])
        what = "still not responding" if freeze["phase"] == "watching" else "still closing"
        if window_signature == freeze["signature"]:
            self._write(
                f"---- {_now_text()}  {what}, {lasted}, window thread at the same place ----\n"
            )
            return
        freeze["signature"] = window_signature
        self._write(
            f"---- {_now_text()}  {what}, {lasted}, window thread moved ----\n"
            + self._scan_lines(now)
            + stacks
        )

    def _check_scans(self, now: float) -> None:
        stalled = []
        with self._lock:
            for entry in self._scans.values():
                if entry["stalled_at"] is None and now - entry["last"] >= self.scan_stall_s:
                    entry["stalled_at"] = now
                    stalled.append((entry["label"], entry["state"], now - entry["last"]))
        for label, state, silent in stalled:
            stacks, _signature = self._stacks()
            self._write(
                f'\n{_RULE} {_now_text()}  SCAN NOT PROGRESSING: "{label}" {_RULE}\n'
                f"State {state}; no finished point or state change for "
                f"{_duration_text(silent)} (since {_now_text(silent)}). "
                "Nothing was stopped or changed.\n" + _STACK_NOTE + stacks
            )

    # ------------------------------------------------------------------
    # Report text
    # ------------------------------------------------------------------
    def _scan_lines(self, now: float) -> str:
        with self._lock:
            scans = [
                (entry["label"], entry["state"], now - entry["last"])
                for entry in self._scans.values()
            ]
        if not scans:
            return "Scans: none active.\n"
        return "".join(
            f'Scan "{label}": {state}, last progress {_duration_text(silent)} ago.\n'
            for label, state, silent in scans
        )

    def _stacks(self) -> tuple[str, tuple]:
        """The call stack of every thread except the monitor, the window
        thread first and threads at the same place shown once; and the
        window thread's place, for comparing two snapshots."""
        me = threading.get_ident()
        window_ident = self._window_ident
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        groups: dict[tuple, dict] = {}
        window_signature: tuple = ()
        for ident, frame in sys._current_frames().items():
            if ident == me:
                continue
            summary = traceback.extract_stack(frame)
            signature = tuple((item.filename, item.lineno, item.name) for item in summary)
            if ident == window_ident:
                window_signature = signature
                key = ("window", signature)
            else:
                key = ("other", signature)
            group = groups.setdefault(key, {"idents": [], "summary": summary})
            group["idents"].append(ident)

        def title(key, idents) -> str:
            if key[0] == "window":
                return f"window thread (id {idents[0]})"
            labels = ", ".join(f'"{names.get(i, "thread")}" (id {i})' for i in idents)
            if len(idents) == 1:
                return f"thread {labels}"
            return f"{len(idents)} threads at the same place: {labels}"

        parts = []
        ordered = sorted(groups.items(), key=lambda item: (item[0][0] != "window", item[1]["idents"][0]))
        for key, group in ordered:
            parts.append(f"--- {title(key, group['idents'])} ---\n")
            parts.extend(traceback.format_list(group["summary"]))
        if window_ident is not None and not window_signature:
            parts.insert(0, "--- window thread: no Python call stack ---\n")
        return "".join(parts), window_signature

    def _write(self, text: str) -> None:
        with self._io_lock:
            file = self._file
            if file is None:
                return
            try:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            except (OSError, ValueError):
                pass


# ----------------------------------------------------------------------
# The process-wide watchdog
# ----------------------------------------------------------------------
_active: Watchdog | None = None


def start(log_dir: str | os.PathLike, **options) -> Watchdog | None:
    """Start the process-wide watchdog with its log in ``log_dir``. Never
    raises: when the log cannot be opened, ZMeter runs without a watchdog
    and the reason goes to stderr."""
    global _active
    if _active is not None:
        return _active
    watchdog = Watchdog(Path(log_dir) / LOG_NAME, **options)
    try:
        watchdog.start()
    except Exception as exc:  # noqa: BLE001 - never block the program start
        print(
            f"ZMeter watchdog not started ({type(exc).__name__}: {exc}); "
            "ZMeter runs without it.",
            file=sys.stderr,
        )
        return None
    _active = watchdog
    atexit.register(stop)
    return watchdog


def stop() -> None:
    """Stop the process-wide watchdog (also registered with ``atexit``)."""
    global _active
    watchdog, _active = _active, None
    if watchdog is not None:
        watchdog.stop()


def active() -> Watchdog | None:
    """The process-wide watchdog, or ``None`` when none was started (tests,
    scripts and every start that is not ``start_zmeter.py``)."""
    return _active


def window_closing() -> None:
    """ZMeter is shutting down (process-wide watchdog; nothing without one)."""
    watchdog = _active
    if watchdog is not None:
        watchdog.window_closing()


def scan_progress(key, label: str | None = None, state: str | None = None) -> None:
    """Report scan progress to the process-wide watchdog; nothing without one."""
    watchdog = _active
    if watchdog is not None:
        watchdog.scan_progress(key, label, state)


def scan_ended(key) -> None:
    """Report an idle scan to the process-wide watchdog; nothing without one."""
    watchdog = _active
    if watchdog is not None:
        watchdog.scan_ended(key)


def log_error(title: str, text: str) -> None:
    """Record an unhandled error in the process-wide log; nothing without one."""
    watchdog = _active
    if watchdog is not None:
        watchdog.log_error(title, text)
