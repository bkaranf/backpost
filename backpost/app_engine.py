"""The app's supervised watcher engine.

`Supervisor` runs the unchanged watch mode (`python -m backpost --supervised`) as a child inside a
kill-on-close Job Object, drains its output into a dated log and a ring buffer, derives the status from
those lines and restarts it on crashes with backoff. `install_stdin_stop` is the engine side: a stdin line
`stop` or EOF leaves watch mode through the existing KeyboardInterrupt path.

The app also says on the engine's stdin whether its window shows: one ASCII line `shown` or `hidden`, at each
show and hide and at once to every engine it starts. The engine keeps the last word (`window_hidden`); its
database compaction waits while the window shows (watcher._loop). The line `overlay` turns an overlay that stopped after
faults on again (`on_overlay_restart`, set by watch mode).
"""
from __future__ import annotations

import _thread
import collections
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from backpost import brand
from backpost import timeutil, winjob
from backpost.logutil import warn

BACKOFF = (2, 4, 8, 16, 32, 60)  # seconds before restart number 1, 2, ... (capped at the last)
WINDOW = 600.0  # crash window and the uptime that resets the backoff (10 min)
MAX_CRASHES = 6  # the 6th crash within WINDOW stops restarting
RING_LINES = 200
TREE_WAIT = 5.0  # seconds to wait for the job's processes to be gone after a kill
JOB_FAIL_EXIT_WAIT_S = 0.25  # Windows rejects job assignment while a process is already exiting, before poll() sees it
LOG_KEEP_DAYS = 30  # engine-*.txt older than this go at each engine start
LOG_CAP_BYTES = 20 * 1024 * 1024  # A day file at this size takes one cap line, then no more lines that day
LOG_CAP_LINE = "app: log cap reached (20 MB); lines dropped until tomorrow"

EXIT_CONFIG = 2
EXIT_LOCKED = 3
EXIT_DATABASE = 4  # backpost.db failed a quick_check, at the start or later in watch mode; terminal, never restarted
EXIT_SCHEMA_NEWER = 5  # backpost.db was written by a newer Backpost (db.SchemaNewer); terminal, never restarted
EXIT_SCHEMA_BACKUP = 6  # The copy before a schema upgrade failed (db.SchemaBackupFailed); terminal
EXIT_DATABASE_OPEN = 7  # backpost.db could not be opened (disk full, no access, or still locked after the
# engine's own retries at start, __main__.connect_start); terminal, never restarted: the user clicks Try again
SCHEMA_EXITS = {EXIT_SCHEMA_NEWER: "schema_newer", EXIT_SCHEMA_BACKUP: "schema_backup_failed",
                EXIT_DATABASE_OPEN: "database_unavailable"}
# Exits that mean Windows is ending the session, never restarted: 0x40010004 (the shutdown kill,
# DBG_TERMINATE_PROCESS), 0xC000013A (STATUS_CONTROL_C_EXIT) and 0xC000026B (STATUS_DLL_INIT_FAILED_LOGOFF).
SESSION_END_EXITS = frozenset({0x40010004, 0xC000013A, 0xC000026B})

_CLOCK_PREFIX = re.compile(r"^\d\d:\d\d:\d\d ")
# The engine's lines (watcher.FOLDER_MISSING_LINE / FOLDER_FOUND_LINE). A missing replay
# folder is no fault and changes no status label: the tray, the chip and the status label all say "On"; Setup's
# Replays row says "No replays yet" (app_settings.check_replays). Status.replay_folder_missing goes to Api.status().
FOLDER_MISSING_PREFIX = "replay folder not found: "
FOLDER_FOUND_PREFIX = "replay folder found: "
# The overlay's lines (overlay._debrief_fallback, _restart_overlay): off after faults, and on again
OVERLAY_OFF_END = "; overlay off until restart"
OVERLAY_ON_LINE = "debrief: overlay on again"
# A user pause ends when Rocket League starts (Supervisor.auto_resume, called by the tray loop)
AUTO_RESUME_SOURCE = "Rocket League started"
AUTO_RESUME_POLL_S = 1.5  # the shortest step between two checks; the tray loop calls every 2 or 5 s
# No pause control is left (tray and Home). A "paused" state that no held stop (the update)
# keeps ends after STRAY_PAUSE_S by itself, whatever Rocket League does: nobody can resume it by hand any more.
STRAY_PAUSE_S = 10.0
STRAY_RESUME_SOURCE = "paused with no resume control"
# The user's On/Off switch (the status chip, the tray). Off is the update's held
# stop (stop(hold=True)) ending in the state "off": start() refuses every start (Try again, the restart after a save, the
# update's failure, run()'s first start) until the user's On (turn_on); auto_resume ends only a "paused" state, so a
# Rocket League start leaves Off alone. The choice is stored (app_settings.on_off_path) and read when the Supervisor
# is made, so it holds after an app restart, a PC restart and an update.
SWITCH_SOURCE = "user"
# Status pill words and grace window when Rocket League runs without a Stats API connection
NO_LIVE_STATS_LABEL = "No live stats"
NO_LIVE_STATS_S = 20.0  # After live stats were seen in this run of the game: a drop this long is a fault
# Before the first live stats of a run of the game: it opens its Stats API late in its own start, and the time runs
# from the process start. A slow PC needs more than the 20 s for that
NO_LIVE_START_S = 120.0
PILL_WHY_ON = "Rocket League is running. Backpost reads live stats."
PILL_WHY_RL_CLOSED = "Rocket League is closed."  # The switch stays On; the UI hover is "On. " + this
PILL_WHY_USER_OFF = "You turned Backpost off."
PILL_WHY_NO_LIVE_STATS = "Rocket League is running, but live stats are not coming in."


def rl_state() -> bool | None:
    """The shared Rocket League check (opener) as True (runs), False (a good snapshot without it) or None
    (unknown: the snapshot failed or the check raised). Never raises; no snapshot of its own."""
    from backpost import opener
    try:
        up = opener.rl_running()
    except Exception as exc:
        warn("app", exc, "Rocket League check (auto resume)", once="app-auto-resume-check")
        return None
    if not up and opener.rl_last_unknown():
        return None
    return bool(up)


@dataclass
class Status:
    """What Home and the tray show. state: starting, watching, restarting, stopping, paused, off (the user's
    Off), locked, config_error, database_error, schema_newer, schema_backup_failed, database_unavailable, crashed
    or stopped (after Quit). No label says "watch" (the state names stay)."""
    state: str = "starting"
    rl_connected: bool = False
    last_line: str = ""
    restart_in: float | None = None  # seconds until the pending restart (state "restarting")
    replay_folder_missing: bool = False  # The engine watches, but Rocket League's replay folder is missing
    off: bool = False  # The user's Off stands (Supervisor.status reads it with the state, under one lock)
    overlay_stopped: bool = False  # The engine watches, but its overlay stopped after faults

    @property
    def label(self) -> str:
        if self.state == "restarting":
            return f"Restarting in {max(0, round(self.restart_in or 0))} s"
        return {
            "starting": "Starting", "watching": "On", "off": "Off", "stopping": "Stopping", "paused": "Paused",
            "locked": f"{brand.NAME} is already open", "config_error": "Settings problem",
            "database_error": "Database damaged",
            "schema_newer": f"Database is from a newer {brand.NAME}",
            "schema_backup_failed": "Database upgrade stopped: no backup",
            "database_unavailable": "Database not opened",
            "crashed": "Stopped after repeated crashes", "stopped": "Stopped",
        }.get(self.state, self.state)


def _apply_line(status: Status, line: str, update_state: bool = True) -> None:
    status.last_line = line
    if not update_state:
        return
    text = _CLOCK_PREFIX.sub("", line.strip(), count=1)
    if text.startswith(FOLDER_MISSING_PREFIX):
        status.replay_folder_missing = True
    elif text.startswith(FOLDER_FOUND_PREFIX):
        status.replay_folder_missing = False
    elif text.startswith("debrief: ") and text.endswith(OVERLAY_OFF_END):
        status.overlay_stopped = True
    elif text == OVERLAY_ON_LINE:
        status.overlay_stopped = False
    elif text.startswith("watching "):
        status.state = "watching"
    elif text.startswith("live: connected"):
        status.rl_connected = True
    elif text.startswith("live: disconnected"):
        status.rl_connected = False


# The app window as the app last said it on the engine's stdin: "shown" or "hidden". None until a first word: no
# window to wait for (watch mode run by hand, the tests, a --supervised engine that no app runs: the playback tool
# sends only `stop`). The app says its word before its first engine start (app.run) and Supervisor._run writes it to
# every engine at launch, so the word is in the pipe before the engine's loop starts and its compaction is due.
_WINDOW_WORDS = {b"shown": "shown", b"hidden": "hidden"}
window_state: str | None = None
on_overlay_restart = None  # callable() of the running overlay (Overlay.restart), None with no overlay


def window_hidden() -> bool:
    """True when no open page can wait on the database: the app said `hidden`, or no app said anything."""
    return window_state in (None, "hidden")


def stdin_line(line: bytes) -> bool:
    """One line from the app, as bytes: True for `stop`. `shown` and `hidden` set window_state; `overlay` calls
    on_overlay_restart. Any other line (unknown, empty, not ASCII) changes nothing."""
    global window_state
    word = line.strip()
    if word == b"stop":
        return True
    if word in _WINDOW_WORDS:
        window_state = _WINDOW_WORDS[word]
    elif word == b"overlay" and on_overlay_restart is not None:
        on_overlay_restart()
    return False


def read_app_lines(read) -> None:
    """Read the app's lines until `stop` or the pipe's end. `read()` gives the next bytes, b"" at the end (EOF, a
    broken pipe or a read error); each whole line goes to stdin_line."""
    pending = b""
    while True:
        chunk = read()
        if not chunk:
            return
        pending += chunk
        lines = pending.split(b"\n")
        pending = lines.pop()
        if any(stdin_line(line) for line in lines):
            return


def install_stdin_stop() -> threading.Thread | None:
    """Engine side of --supervised: a daemon thread reads stdin; the line `stop` or EOF interrupts the
    main thread, so watch mode leaves through KeyboardInterrupt. The lines `shown` and `hidden` set window_state
    (read_app_lines).

    On Windows a synchronous read on the stdin pipe handle blocks DLL loads (SciPy's OpenBLAS
    DllMain) in other threads. So the thread reads a private, non-inheritable duplicate of the pipe and
    fd 0 / STD_INPUT_HANDLE point at NUL."""
    if sys.stdin is None:
        return None
    return _install_stdin_stop_win32()  # Windows only (the product's one platform)


def _install_stdin_stop_win32() -> threading.Thread | None:
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                    ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD]
    k32.DuplicateHandle.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    k32.ReadFile.restype = wintypes.BOOL
    k32.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    k32.SetStdHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    try:
        src = msvcrt.get_osfhandle(0)
    except OSError as exc:
        warn("app", exc, "stdin handle")
        return None
    me = k32.GetCurrentProcess()
    dup = wintypes.HANDLE()
    DUPLICATE_SAME_ACCESS = 0x2
    if not k32.DuplicateHandle(me, src, me, ctypes.byref(dup), 0, False, DUPLICATE_SAME_ACCESS):
        return None
    # fd 0 and the process stdin now read NUL; the pipe is only held by the duplicate (not inherited).
    nul = os.open("NUL", os.O_RDONLY)
    try:
        os.dup2(nul, 0, inheritable=False)
    finally:
        os.close(nul)
    STD_INPUT_HANDLE = wintypes.DWORD(-10 & 0xFFFFFFFF)
    k32.SetStdHandle(STD_INPUT_HANDLE, msvcrt.get_osfhandle(0))

    buf = ctypes.create_string_buffer(4096)
    got = wintypes.DWORD()

    def read() -> bytes:
        if not k32.ReadFile(dup, buf, len(buf), ctypes.byref(got), None) or got.value == 0:
            return b""  # EOF, ERROR_BROKEN_PIPE or any read error: the app is gone, stop
        return buf.raw[:got.value]

    thread = threading.Thread(target=_watch_app, args=(read, lambda: k32.CloseHandle(dup)),
                              name="backpost-stdin-stop", daemon=True)
    thread.start()
    return thread


def _watch_app(read, close) -> None:
    """The stdin reader thread: the app's lines (read_app_lines) until `stop` or the pipe's end, then `close()` the
    pipe and interrupt the main thread. A read that raises closes the pipe and ends the thread with its error; the
    main thread is not interrupted."""
    try:
        read_app_lines(read)
    finally:
        close()
    _thread.interrupt_main()


# ---------------------------------------------------------------- Job Object (kill on close)
CREATE_NO_WINDOW = 0x08000000


def _new_job(proc, errors: list[OSError] | None = None) -> int | None:
    """A kill-on-close Job Object holding `proc`.
    When the app itself runs in a job this one nests (Windows 10+). BREAKAWAY_OK lets a process started with
    CREATE_BREAKAWAY_FROM_JOB outlive the engine; every other descendant stays inside.
    When `errors` is given (called under Supervisor._lock), the OSError is appended for the caller to log
    after releasing the lock instead of calling `warn` here."""
    job = None
    try:
        job = winjob.create(breakaway=True)
        winjob.assign(job, int(proc._handle))
    except OSError as exc:
        if errors is None:
            warn("app", exc, "job object")
        else:
            errors.append(exc)
        winjob.close(job)
        return None
    return job


def _job_active(job) -> int:
    return winjob.active(job)


def _terminate_job(job) -> None:
    try:
        winjob.terminate(job)
    except OSError:  # silent: cleanup: the job may already be gone
        pass


class _Engine:
    """One engine run: the process, its job and the reader thread draining its merged output."""

    def __init__(self, proc, job):
        self.proc, self.job = proc, job
        self.reader: threading.Thread | None = None
        self._closed = False
        self._lock = threading.Lock()

    def send_stop(self) -> None:
        try:
            self.proc.stdin.write(b"stop\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):  # silent: cleanup: the engine's stdin is already closed
            pass

    def close(self) -> None:
        """Kill whatever is left in the job (engine and descendants), wait for the tree, close the job."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            job, self.job = self.job, None
        if job:
            _terminate_job(job)
            end = time.monotonic() + TREE_WAIT
            while _job_active(job) and time.monotonic() < end:
                time.sleep(0.05)
            winjob.close(job)
        try:
            self.proc.wait(TREE_WAIT)
        except subprocess.TimeoutExpired:  # silent: the tree outlived its wait: killed
            self.proc.kill()
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):  # silent: cleanup: the engine's stdin is already closed
            pass


class Supervisor:
    """Runs `cmd` in `cwd` as the engine: one engine at most, restarts per design section 3."""

    def __init__(self, cmd, cwd, log_dir, clock=time.monotonic, sleep=time.sleep, rl_check=None, on_off=None,
                 popen=None):
        self.cmd, self.cwd, self.log_dir = list(cmd), Path(cwd), Path(log_dir)
        self.clock, self.sleep = clock, sleep
        self.rl_check = rl_check or rl_state  # True, False or None (unknown)
        # The store of the On/Off choice: off_stored() -> bool and save_on_off(on) -> None or the problem
        # (app_settings by default; a test injects one)
        self._on_off = on_off
        self._popen = popen
        self._switch_lock = threading.Lock()  # one On or Off at a time; an On waits for an Off's stop to end
        self._off = self._stored_off()
        self._auto_armed = False  # A user pause is in force; Rocket League's start resumes it
        self._auto_seen_closed = False  # Rocket League was seen closed since that pause
        self._auto_next = 0.0  # clock() reading before which auto_resume does not check again
        self._paused_at: float | None = None  # clock() reading when a stop ended in "paused"; None before any
        self._held = False  # That stop asked to stay paused (the update's stop); auto_resume leaves it
        self.ring: collections.deque[str] = collections.deque(maxlen=RING_LINES)
        # RLock so a logutil.warn while a thread holds _lock can re-enter _log (ring append only) without deadlock
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._stop_lock = threading.Lock()  # one stop at a time; Quit waits for a Pause in progress
        self._status = Status(state="off" if self._off else "paused")
        self._gen = 0  # bumped by start and stop: a runner or pending restart of an older gen is void
        self._active = False  # a runner of the current gen is launching, running or waiting to restart
        self._stopping = False
        self._quit = False
        self._quit_done = threading.Event()
        self._engine: _Engine | None = None
        self._job_warn: OSError | None = None
        self._restart_at: float | None = None
        self._hold = None  # The `still` callable of hold_config_error while the engine is held
        self.database_damaged = False  # The last engine ended with EXIT_DATABASE; Off and Quit change only the state
        self.database_damaged_root: Path | None = None  # Data root of the engine run that set database_damaged
        self.updating = None  # app.run sets it: True while an update installs, and start() then starts nothing
        self.restoring = None  # Api sets it: True while a backup restore runs, and start() then starts nothing
        self._crashes: list[float] = []
        self._step = 0
        self.session_ending = threading.Event()  # Set when Windows ends the session; no restart after
        # The app window's last state ("shown" / "hidden"; None before the app said it) and the lock that keeps one
        # write of it to an engine's stdin at a time (_tell_window); never taken while _lock is held
        self._window: str | None = None
        self._window_lock = threading.Lock()

    # ---------------------------------------------------------------- public
    def start(self, source: str | None = None) -> None:
        """Start the engine (returns at once) unless one runs, a stop is in progress or Quit was called.
        A user start (Resume, Try again, Restart) also resets the crash history. `source` names the resume in
        the line `app: resumed (<source>)`, written only when an engine start begins; any call ends a user pause.
        While the user's Off stands no start runs (one line says so); only turn_on ends it. An Off that lands
        between the first check and the launch is checked again under the lock that launches (and before a held
        settings problem is shown), so no start slips past it. An update that installs refuses a start the same way,
        with one line: its end starts the engine (_App._update_ends), or the new version does. So does a backup restore
        (Api.restore_backup)."""
        with self._lock:
            self._auto_armed = False
            off = self._off
        if off:
            self._log(f"app: engine not started ({source or 'start'}): Off")
            return
        hold = self._hold
        if hold is not None:  # Held by hold_config_error; no start while the problem stands
            text = hold()
            if text:
                with self._lock:
                    if not (self._quit or self._active or self._stopping or self._off):
                        self._status = Status(state="config_error", last_line=text)
                return
            self._hold = None
        with self._lock:
            late_off = self._off and not (self._quit or self._active or self._stopping)
            waits = self._waits()  # Under the lock: the stop of the update or the restore takes it next
            if self._quit or self._active or self._stopping or self._off or waits:
                gen = None
            else:
                self._gen += 1
                self._active = True
                self._crashes, self._step = [], 0
                self._status = Status(state="starting", last_line=self._status.last_line)
                gen = self._gen
        if gen is None:
            if late_off:
                self._log(f"app: engine not started ({source or 'start'}): Off")
            elif waits:
                self._log(f"app: engine not started ({source or 'start'}): {waits}")
            return
        if source:
            self._log(f"app: resumed ({source})")
        threading.Thread(target=self._run, args=(gen,), name="backpost-engine-runner", daemon=True).start()

    def _waits(self) -> str | None:
        """Why no engine may start now, in the words of the log line; None: it may."""
        if self.updating is not None and self.updating():
            return "an update installs"
        if self.restoring is not None and self.restoring():
            return "a backup restore runs"
        return None

    def hold_config_error(self, text: str, still=None) -> None:
        """Show `text` as a config error without starting the engine (state config_error, last line
        `text`). `still` is an optional callable giving the problem text while it stands: every later start()
        (Try again, Restart watching, the tray) asks it and stays held until it answers None. While Off the state
        stays "off" (the chip reads only Off); the user's On asks `still` and shows the error then."""
        with self._lock:
            if self._quit or self._active or self._stopping:
                return
            self._hold = still
            self._auto_armed = False
            if not self._off:
                self._status = Status(state="config_error", last_line=text)
        self._log(f"app: {text}")

    def stop(self, timeout: float = 30.0, source: str | None = None, hold: bool = False) -> None:
        """Cancel any pending restart, send `stop`, wait up to `timeout`, then kill the job -> paused.
        `source` gives the line `app: paused (<source>)`, and the pause ends when Rocket League starts (auto_resume).
        Quit and the update stop pass no source. `hold` (the stop of an update or of a backup restore) keeps the
        paused state until its caller starts the engine again; any other paused state ends after STRAY_PAUSE_S
        (auto_resume). While the user's Off stands the stop ends in "off" (no pause line, nothing armed)."""
        if source and not self.is_off():
            self._log(f"app: paused ({source})")
        with self._stop_lock:
            with self._lock:
                self._gen += 1
                gen = self._gen
                self._auto_armed = False
                self._active = False
                self._stopping = True
                self._restart_at = None
                engine = self._engine
                if engine is not None:
                    self._status.state = "stopping"
            try:
                if engine is not None:
                    engine.send_stop()
                    try:
                        engine.proc.wait(timeout)
                    except subprocess.TimeoutExpired:
                        self._log("app: engine did not stop in time; killing it")
                    engine.close()
            finally:
                with self._lock:
                    if self._engine is engine:
                        self._engine = None
                    self._stopping = False
                    self._status.state = "stopped" if self._quit else "off" if self._off else "paused"
                    self._paused_at, self._held = self.clock(), hold
                    self._status.rl_connected = False
                    self._status.restart_in = None
        if source and not hold:
            up = self._rl_answer()  # Rocket League already running: the pause holds until it closes and starts again
            with self._lock:
                if gen == self._gen and not self._quit and self._status.state == "paused":
                    self._auto_armed, self._auto_seen_closed = True, up is False
                    self._auto_next = self.clock() + AUTO_RESUME_POLL_S

    def is_off(self) -> bool:
        """The user's Off stands."""
        with self._lock:
            return self._off

    def turn_off(self, timeout: float = 30.0, source: str = SWITCH_SOURCE) -> bool:
        """The user's Off. The choice is set and stored first, then the engine stops at once, a live match too
        (the click is the order: from here on no live stats and no overlay; the matches played while
        Off, that one too, come in at the next On). The stop is the
        update's held stop and ends in the state "off": no start of any kind runs until turn_on. Blocks while the
        stop runs (up to `timeout`, then the job is killed). True when this call turned it Off; False when it was Off
        already or Quit was called. A choice that could not be stored still holds until the app closes."""
        with self._switch_lock:
            with self._lock:
                if self._off or self._quit:
                    return False
                self._off = True
            self._save_switch(on=False)
            self._log(f"app: turned off ({source})")
            self.stop(timeout, hold=True)
            return True

    def turn_on(self, source: str = SWITCH_SOURCE, start: bool = True) -> bool:
        """The user's On: stored, then the engine starts as at an app start (start(): a settings problem held by
        hold_config_error shows its error as before). Waits for an Off's stop that still runs. True when this call
        turned it On; False when it was On already or Quit was called. `start` False (an update installs: Api._switch)
        stores the On and starts nothing: the update's end (a failed install) or the new version starts the engine."""
        with self._switch_lock:
            with self._lock:
                if not self._off or self._quit:
                    return False
                self._off = False
                if self._status.state == "off":  # a start that cannot run now (a stop of another caller) leaves
                    self._status.state = "paused"  # a plain pause, which that caller's start or auto_resume ends
            self._save_switch(on=True)
            self._log(f"app: turned on ({source})" + ("" if start else "; the engine starts after the update"))
        if start:
            self.start(source=source)
        return True

    def _switch_store(self):
        if self._on_off is not None:
            return self._on_off
        from backpost import app_settings  # the app process only; never at import
        return app_settings

    def _stored_off(self) -> bool:
        """The stored choice at the Supervisor's start: True for Off. Any failure reads as On (logged)."""
        try:
            return bool(self._switch_store().off_stored())
        except Exception as exc:
            warn("app", exc, "on/off choice read")
            return False

    def _save_switch(self, on: bool) -> None:
        try:
            problem = self._switch_store().save_on_off(on)
        except Exception as exc:
            problem = f"{type(exc).__name__}: {exc}"
        if problem:
            self._log(f"app: warning the {'On' if on else 'Off'} choice was not stored: {problem}")

    def auto_resume(self) -> bool:
        """End a user pause when Rocket League starts. Called by the tray loop; checks at most every
        AUTO_RESUME_POLL_S, through the shared check only while a user pause is in force. A start is a running answer
        after a closed one since the pause; an unknown answer changes nothing. Quit, config, database, schema,
        locked and crashed states are never resumed (only "paused" with the pause armed). True: a start was asked.
        With no pause control left, any "paused" state from a stop (not held, not Quit, no start or stop in
        progress) ends after STRAY_PAUSE_S without a Rocket League check: `app: resumed (paused with no resume
        control)`. The state before the first start (_paused_at None) is left to run()'s own start. While an update or
        a backup restore runs nothing is asked: start() would refuse it at each tick of the loop, with a line each."""
        with self._lock:
            if self._quit or self._status.state != "paused" or self._waits():
                return False
            now = self.clock()
            stray = (not self._held and not self._active and not self._stopping and self._paused_at is not None
                     and now - self._paused_at >= STRAY_PAUSE_S)
        if stray:
            self.start(source=STRAY_RESUME_SOURCE)
            return True
        with self._lock:
            if not self._auto_armed or self._quit or self._status.state != "paused":
                return False
            if now < self._auto_next:
                return False
            self._auto_next = now + AUTO_RESUME_POLL_S
            gen = self._gen
        up = self._rl_answer()
        with self._lock:
            if gen != self._gen or not self._auto_armed or self._quit or self._status.state != "paused":
                return False
            if up is False:
                self._auto_seen_closed = True
            if not (up is True and self._auto_seen_closed):
                return False
        self.start(source=AUTO_RESUME_SOURCE)
        return True

    def _rl_answer(self) -> bool | None:
        try:
            up = self.rl_check()
        except Exception as exc:
            warn("app", exc, "Rocket League check (auto resume)", once="app-auto-resume-check")
            return None
        return None if up is None else bool(up)

    def quit(self, timeout: float = 30.0) -> None:
        """Stop for good: no engine starts afterwards. Blocks until the engine tree is gone; idempotent.
        The first call logs `app: stopped (quit)`, or `(Windows session end)` while the session ends."""
        with self._lock:
            first = not self._quit
            self._quit = True
            self._auto_armed = False
        if not first:
            self._quit_done.wait()
            return
        self._log(f"app: stopped ({'Windows session end' if self.session_ending.is_set() else 'quit'})")
        try:
            self.stop(timeout)
        finally:
            self._quit_done.set()

    def window_shown(self, shown: bool) -> None:
        """The app's window was shown (True) or hidden (False). The state is kept and a short thread writes the line
        `shown` or `hidden` to the running engine's stdin, so the caller (the UI thread at a close) never waits on a
        pipe or a lock; every later engine start gets the kept state at once (_run)."""
        self._window = "shown" if shown else "hidden"
        threading.Thread(target=self._tell_window, name="backpost-engine-window", daemon=True).start()

    def _tell_window(self, engine: _Engine | None = None) -> None:
        """Write the kept window state to `engine`'s stdin (None: the running engine, none while a stop runs: its
        reader has ended). One write at a time, the state read inside it, so the last line an engine gets is the
        last state. A failed write (the engine is gone: a broken pipe) is one warning line, never raised: the next
        engine gets the state at its start."""
        with self._window_lock:
            word = self._window
            if engine is None:
                with self._lock:
                    engine = None if self._stopping else self._engine
            if engine is None or word is None:
                return
            self._write_line(engine, word, "engine window state")

    @staticmethod
    def _write_line(engine: _Engine, word: str, what: str) -> None:
        """One line on the engine's stdin, under _window_lock."""
        try:
            engine.proc.stdin.write(word.encode("ascii") + b"\n")
            engine.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            warn("app", exc, what, once=f"app-{what}")

    def restart_overlay(self) -> bool:
        """Ask the running engine for its overlay again. The engine itself, and a live match with it, goes on. The
        status changes when the engine says the overlay is on. False: no engine runs or its overlay did not stop."""
        with self._lock:
            engine = None if self._stopping else self._engine
            if engine is None or not self._status.overlay_stopped:
                return False

        def tell() -> None:
            with self._window_lock:
                self._write_line(engine, "overlay", "engine overlay restart")
        threading.Thread(target=tell, name="backpost-engine-overlay", daemon=True).start()
        return True

    def status(self) -> Status:
        with self._lock:
            status = replace(self._status, off=self._off)
            if status.state == "restarting" and self._restart_at is not None:
                status.restart_in = max(0.0, self._restart_at - self.clock())
            return status

    def lines(self) -> list[str]:
        with self._lock:
            return list(self.ring)

    # ---------------------------------------------------------------- engine runs
    def _launch(self) -> tuple[_Engine | None, str, bool]:
        """Start the engine and put it in its kill-on-close job (None if it exited before assignment). Called under
        self._lock (no logging). Returns (engine, error, terminal); terminal marks a setup error that no retry fixes."""
        # BACKPOST_APP_PID names this app process, the only one the engine lets take the foreground
        # (app_signal._allow_foreground)
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", BACKPOST_APP_PID=str(os.getpid()))
        spawn = self._popen or subprocess.Popen
        try:
            launch_cwd = Path(self.cwd).resolve()
            proc = spawn(self.cmd, cwd=str(launch_cwd), env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            return None, f"app: engine start failed: {exc}", True
        job_errors: list[OSError] = []
        job = _new_job(proc, job_errors)
        if not job:
            end = time.monotonic() + JOB_FAIL_EXIT_WAIT_S
            while proc.poll() is None and time.monotonic() < end:
                time.sleep(0.01)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
                if job_errors:
                    self._job_warn = job_errors[0]
                return None, "app: engine start failed: no job object", False
        engine = _Engine(proc, job)
        engine.cwd = launch_cwd
        engine.reader = threading.Thread(target=self._drain, args=(engine,), name="backpost-engine-output",
                                         daemon=True)
        engine.reader.start()
        return engine, "", False

    def _drain(self, engine: _Engine) -> None:
        """Read the merged stdout/stderr until EOF, whatever the supervisor state (pipes never block)."""
        stream = engine.proc.stdout
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self._log(line, engine)
        except (OSError, ValueError) as exc:
            warn("app", exc, "engine output read")
        finally:
            try:
                stream.close()
            except OSError:  # silent: cleanup: closing the engine's output pipe
                pass

    def _log(self, line: str, engine: _Engine | None = None) -> None:
        now = timeutil.now_iso()  # One UTC stamp per line; the file is named by the UTC date
        with self._log_lock:
            # A day file at LOG_CAP_BYTES gets LOG_CAP_LINE once (also across app starts: its last line),
            # then no more lines that day; the ring keeps them. No file is deleted or cut.
            path = self.log_dir / f"engine-{now[:10].replace('-', '')}.txt"
            try:
                if getattr(self, "_log_capped", None) != path.name:
                    self.log_dir.mkdir(parents=True, exist_ok=True)
                    text = f"{now} {line}\n"
                    if path.is_file() and path.stat().st_size >= LOG_CAP_BYTES:
                        self._log_capped = path.name
                        with open(path, "rb") as fh:
                            fh.seek(max(0, path.stat().st_size - len(LOG_CAP_LINE) - 2))
                            capped = fh.read().rstrip(b"\r\n").endswith(LOG_CAP_LINE.encode("utf-8"))
                        text = "" if capped else f"{now} {LOG_CAP_LINE}\n"
                    if text:
                        with open(path, "a", encoding="utf-8") as fh:
                            fh.write(text)
            except OSError:  # silent: the log sink itself failed: nowhere else to report
                pass
        with self._lock:
            self.ring.append(line)
            if engine is None:
                return  # the app's own notes go to the log, never over the engine's last line
            current = engine is self._engine and self._status.state in ("starting", "watching")
            _apply_line(self._status, line, update_state=current)

    def _prune_logs(self, days: float = LOG_KEEP_DAYS, now: float | None = None) -> list[str]:
        """Delete engine-*.txt in log_dir last written more than `days` ago (by mtime, never by
        content); the names deleted. Never raises; a log still open stays for the next start."""
        cutoff = (time.time() if now is None else now) - days * 86400
        gone = []
        try:
            files = list(self.log_dir.glob("engine-*.txt"))
        except OSError as exc:
            warn("app", exc, "log prune list")
            return gone
        for f in files:
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    gone.append(f.name)
            except OSError:  # silent: cleanup: a log still open stays for the next prune
                pass
        return gone

    def _run(self, gen: int) -> None:
        self._prune_logs()  # Each engine start keeps LOG_KEEP_DAYS of logs; on this thread, so start() returns at once
        while True:
            with self._lock:
                if gen != self._gen or self._quit:
                    return
                if self.session_ending.is_set():  # the session ended during a restart wait: no relaunch
                    self._status.state, self._active = "stopped", False
                    return
                job_warn = None
                launch_cwd = Path(self.cwd)
                if not launch_cwd.is_dir():  # A missing data root is a setup error, never a crash
                    engine, error, terminal = None, f"{launch_cwd} not found: choose a data folder in Settings", True
                else:
                    self._job_warn = None
                    engine, error, terminal = self._launch()
                    job_warn, self._job_warn = self._job_warn, None
                self._engine = engine
                started = self.clock()
                self._restart_at = None
                self._status.state, self._status.rl_connected, self._status.restart_in = "starting", False, None
                self._status.replay_folder_missing = False  # The new engine says it again
                self.database_damaged = False
                self.database_damaged_root = None
                self._status.overlay_stopped = False
            if job_warn is not None:
                warn("app", job_warn, "job object")
            if engine is not None:  # Each new engine (a crash restart too) hears the window's state at once
                self._tell_window(engine)
            code = None
            if error:
                self._log(error)
                with self._lock:
                    self._status.last_line = error
                    if terminal:
                        if gen == self._gen:
                            self._status.state, self._active = "config_error", False
                        return
            if engine is not None:
                code = engine.proc.wait()
                engine.reader.join(2.0)
                engine.close()  # an exited engine leaves no descendants behind
            with self._lock:
                if self._engine is engine:
                    self._engine = None
                if gen != self._gen:
                    return  # stop() owns the state
                self._status.rl_connected = False
                if code == EXIT_LOCKED:
                    self._status.state, self._active = "locked", False
                    return
                if code == EXIT_CONFIG:
                    self._status.state, self._active = "config_error", False
                    return
                if code == EXIT_DATABASE:  # last_line is the engine's backup line; the player restores in Settings or data folder
                    self._status.state, self._active = "database_error", False
                    self.database_damaged = True
                    self.database_damaged_root = getattr(engine, "cwd", launch_cwd)
                    return
                if code in SCHEMA_EXITS:  # last_line is the engine's reason line; a restart would refuse again
                    self._status.state, self._active = SCHEMA_EXITS[code], False
                    return
                ending =self.session_ending.is_set() or (code is not None
                                                          and (code & 0xFFFFFFFF) in SESSION_END_EXITS)
                if ending:
                    self._status.state, self._active = "stopped", False
                else:
                    now = self.clock()
                    if now - started >= WINDOW:
                        self._step = 0
                    self._crashes = [t for t in self._crashes if t > now - WINDOW] + [now]
                    if len(self._crashes) >= MAX_CRASHES:
                        self._status.state, self._active = "crashed", False
                        return
                    delay = BACKOFF[min(self._step, len(BACKOFF) - 1)]
                    self._step += 1
                    self._restart_at = now + delay
                    self._status.state = "restarting"
            if ending:
                self._log(f"app: engine exited with code {code}; the Windows session is ending, not restarting")
                return
            self._log(f"app: engine exited with code {code}; restarting in {delay} s")
            self.sleep(delay)


# ---------------------------------------------------------------- the journal's app calls
class JournalApi:
    """The journal calls of the app's bridge (the Setup card, the stats section of Progress). A mixin for app.Api: it
    needs `_db_path()` (the data root's backpost.db). `_journal_now` is the clock (a test injects one). Reads go through
    a `mode=ro` connection; a write opens a plain connection only on a database at this build's schema (never
    db.connect: the app never migrates). The API takes no date: the entry is today's (local midnight).
    Every reply has "ok"; a fault gives the user's words, the stored entry stays as it was."""

    _journal_now = None  # () -> aware datetime; None: journal.local_now

    def _journal_clock(self):
        from backpost import journal
        return (self._journal_now or journal.local_now)()

    def _journal_db(self, change):
        """(the database that a page's edit goes to, None), or (None, the reply that refuses the edit)."""
        return self._db_path(), None

    def _journal_read(self, fn, db=None):
        """fn(con) on a read-only connection, or None on a fault. All its queries see one state of the database: a game
        or a replay stored meanwhile can't pair one account's entries with another's games, and shows as new at the next
        poll (games_mark)."""
        from backpost import journal
        timeout = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S)
        try:
            con = journal.open_read(db or self._db_path(), timeout=timeout)
        except Exception as exc:
            warn("app", exc, "journal read", once="app-journal-read")
            return None
        try:
            con.execute("BEGIN")
            return fn(con)
        except Exception as exc:
            warn("app", exc, "journal read")
            return None
        finally:
            con.close()

    def _journal_write(self, fn, db):
        """(result, None) after a commit in `db`, or (None, the error reply) for a refused change or a fault."""
        from backpost import journal
        from backpost.db import close_unwritten
        try:
            con = journal.open_write(db)
        except Exception as exc:
            warn("app", exc, "journal write", once="app-journal-write")
            return None, {"ok": False, "code": "save", "message": journal.SAVE_FAULT}
        try:
            out = fn(con)
            con.commit()
            return out, None
        except journal.JournalError as exc:
            con.rollback()
            return None, {"ok": False, "code": exc.code, "message": exc.text}
        except Exception as exc:
            con.rollback()
            warn("app", exc, "journal write")
            return None, {"ok": False, "code": "save", "message": journal.SAVE_FAULT}
        finally:
            close_unwritten(con)  # The Journal page stays open beside the damage message

    def _journal_enabled(self) -> bool:
        loader = getattr(self, "_cfg_or_none", None)
        cfg = loader() if callable(loader) else None
        return bool(getattr(cfg, "journal_enabled", True)) if cfg is not None else True

    def _journal_reminders(self) -> bool:
        loader = getattr(self, "_cfg_or_none", None)
        cfg = loader() if callable(loader) else None
        return bool(getattr(cfg, "journal_reminders", True)) if cfg is not None else True

    def _configured_player_ids(self) -> list[str] | None:
        """The accounts picked in Setup, or None when none is configured."""
        loader = getattr(self, "_cfg_or_none", None)
        cfg = loader() if callable(loader) else None
        ids = getattr(cfg, "player_ids", None) if cfg is not None else None
        return list(ids) if ids else None

    def journal_today(self):
        """This play session's entry (or NEXT_KEY when no session is open), the list of names, the mood words,
        the enabled flag, and the Setup dot (lit only when Rocket League ran in this session while the entry is
        incomplete, and Journal + reminders are on), and games_mark (journal.games_mark). With no database file yet:
        a blank NEXT_KEY entry and no mark, ok True.
        A fault on an existing database: {"ok": False, "message": "The Journal didn't load."}."""
        from backpost import journal
        now = self._journal_clock()
        enabled = self._journal_enabled()
        reminders = enabled and self._journal_reminders()
        if not Path(self._db_path()).is_file():
            return {"ok": True, "enabled": enabled, "entry": journal.empty_entry(reminders=reminders),
                    "names": [], "moods": list(journal.MOODS), "dot": False, "last_sleep": None}

        def read(con):
            key = journal.session_of(con, now)
            return {"ok": True, "enabled": enabled,
                    "entry": journal.entry(con, key, reminders=reminders), "names": journal.names(con),
                    "moods": list(journal.MOODS),
                    "dot": journal.setup_dot(con, key, reminders=reminders, enabled=enabled),
                    "last_sleep": _last_sleep(con, key), "games_mark": journal.games_mark(con)}
        return self._journal_read(read) or {"ok": False, "code": "read", "message": journal.READ_FAULT}

    def journal_save(self, field, value, change=0):
        """Set one field of this play session's entry (or NEXT_KEY with no session open): "mood" 1-5, "substances"
        None / ["none"] / [ids], "sleep" 0-16 in 0.5; None removes the pick. The reply holds the entry as stored;
        a fault holds the stored entry unchanged. `change`: the page's number of the data folder (_journal_db)."""
        from backpost import journal
        db, moved = self._journal_db(change)
        if moved:
            return moved
        now = self._journal_clock()
        enabled = self._journal_enabled()
        reminders = enabled and self._journal_reminders()
        def write(con):
            # One writer transaction from the session read on: a session that ends meanwhile is never written
            con.execute("BEGIN IMMEDIATE")
            return journal.save(con, journal.session_of(con, now), field, value, now, reminders=reminders)
        out, error = self._journal_write(write, db)
        if error is None:
            return {"ok": True, "enabled": enabled, "entry": out}
        stored = self._journal_read(
            lambda con: journal.entry(con, journal.session_of(con, now), reminders=reminders), db)
        return {**error, "enabled": enabled, "entry": stored}

    def _journal_names_reply(self, fn, change):
        from backpost import journal
        db, moved = self._journal_db(change)
        if moved:
            return moved
        out, error = self._journal_write(fn, db)
        listed = self._journal_read(journal.names, db)
        return {"ok": True, "names": listed} if error is None else {**error, "names": listed}

    def journal_add_name(self, name, change=0):
        from backpost import journal
        return self._journal_names_reply(lambda con: journal.add_name(con, name), change)

    def journal_rename_name(self, name_id, name, change=0):
        from backpost import journal
        return self._journal_names_reply(lambda con: journal.rename_name(con, name_id, name), change)

    def journal_remove_name(self, name_id, change=0):
        from backpost import journal
        return self._journal_names_reply(lambda con: journal.remove_name(con, name_id), change)

    def journal_stats(self, playlist=None, range_="90d"):
        """The journal stats over all ranked playlists for `range_` (journal.stats) and the games_mark they were read
        at; {"ok": False, ...} on a fault.
        `playlist` is optional (None for all ranked playlists, or "1v1"/"2v2"/"3v3"/playlist id)."""
        from backpost import journal, matches
        if playlist is None:
            pid = None
        else:
            by_name = {name: p for p, name in matches.MMR_PLAYLISTS.items()}
            try:
                pid = by_name[playlist] if playlist in by_name else int(playlist)
            except (TypeError, ValueError) as exc:
                warn("app", exc, "journal stats playlist")
                return {"ok": False, "code": "read", "message": "Journal stats didn't load."}
        if not Path(self._db_path()).is_file():
            return {"ok": True, "enabled": self._journal_enabled(), **journal.empty_stats(pid, str(range_))}
        now = self._journal_clock()
        pids = self._configured_player_ids()
        out = self._journal_read(lambda con: {"games_mark": journal.games_mark(con),
                                              **journal.stats(con, pid, str(range_), now, player_ids=pids)})
        if out is None:
            return {"ok": False, "code": "read", "message": "Journal stats didn't load."}
        return {"ok": True, "enabled": self._journal_enabled(), **out}

    def journal_past(self, session=None, way="at"):
        """One page of the past entries (journal.past) and the games_mark it was read at. The page asks only while its
        list is open; nothing is read while the Journal is off. `session` and `way` name the page (journal.past)."""
        from backpost import journal
        if not self._journal_enabled():
            return {"ok": True, "enabled": False, **journal.empty_past()}
        if not Path(self._db_path()).is_file():
            return {"ok": True, "enabled": True, **journal.empty_past()}
        now = self._journal_clock()
        pids = self._configured_player_ids()
        out = self._journal_read(lambda con: {"games_mark": journal.games_mark(con),
                                              **journal.past(con, session, str(way), now, player_ids=pids)})
        if out is None:
            return {"ok": False, "code": "read", "message": journal.READ_FAULT}
        return {"ok": True, "enabled": True, **out}

    def journal_page(self, range_="90d"):
        """The Journal page in one answer: this play session's entry (or NEXT_KEY when no session is open),
        names, moods, dot, last_sleep, enabled and reminders flags, and the journal table over all ranked playlists
        for `range_`."""
        from backpost import journal
        now = self._journal_clock()
        enabled = self._journal_enabled()
        reminders = enabled and self._journal_reminders()
        span = str(range_ or "90d")
        if not Path(self._db_path()).is_file():
            return {
                "ok": True,
                "enabled": enabled,
                "entry": journal.empty_entry(reminders=reminders),
                "names": [],
                "moods": list(journal.MOODS),
                "dot": False,
                "last_sleep": None,
                "reminders": reminders,
                "stats": journal.empty_stats(None, span),
            }

        pids = self._configured_player_ids()

        def read(con):
            key = journal.session_of(con, now)
            return {
                "ok": True,
                "enabled": enabled,
                "entry": journal.entry(con, key, reminders=reminders),
                "names": journal.names(con),
                "moods": list(journal.MOODS),
                "dot": journal.setup_dot(con, key, reminders=reminders, enabled=enabled),
                "last_sleep": _last_sleep(con, key),
                "reminders": reminders,
                "stats": journal.stats(con, None, span, now, player_ids=pids),
            }
        return self._journal_read(read) or {"ok": False, "code": "read", "message": journal.READ_FAULT}


def _last_sleep(con, day: str):
    """The last recorded hours of sleep before `day` (the stepper's first press), or None."""
    from backpost import journal
    if journal.is_session_key(day):
        sid = journal._session_id(day)
        rows = con.execute("SELECT day, sleep_half FROM journal_days WHERE day != ? AND sleep_half IS NOT NULL "
                           "ORDER BY updated_at DESC, rowid DESC", (day,)).fetchall()
        for rday, half in rows:
            if rday == journal.NEXT_KEY:
                continue
            rsid = journal._session_id(rday)
            if rsid is not None and sid is not None and rsid >= sid:
                continue
            return half / 2
        return None
    if day == journal.NEXT_KEY:
        row = con.execute("SELECT sleep_half FROM journal_days WHERE day != ? AND sleep_half IS NOT NULL "
                          "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (journal.NEXT_KEY,)).fetchone()
        return None if row is None else row[0] / 2
    row = con.execute("SELECT sleep_half FROM journal_days WHERE day < ? AND day != ? AND sleep_half IS NOT NULL "
                      "ORDER BY day DESC LIMIT 1", (day, journal.NEXT_KEY)).fetchone()
    return None if row is None else row[0] / 2
