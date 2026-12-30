"""python -m backpost [--backfill | --mmr PLAYLIST VALUE]: the command line; watch mode; `app` and --supervised."""
from __future__ import annotations

import argparse
import errno
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

from backpost import brand
from backpost.logutil import warn

_LAZY_MODS = {
    "backfill": ("backpost", "backfill"),
    "bm": ("backpost", "benchmarks"),
    "config": ("backpost", "config"),
    "db": ("backpost", "db"),
    "lock": ("backpost", "lock"),
    "restore": ("backpost", "restore"),
    "watcher": ("backpost", "watcher"),
    "demos_dir": ("backpost.paths", "demos_dir"),
}


def _lazy(name: str):
    if name in globals():
        return globals()[name]
    if name in _LAZY_MODS:
        mod_name, attr = _LAZY_MODS[name]
        mod = __import__(mod_name, fromlist=[attr])
        return getattr(mod, attr)
    if name in ("MMR_PLAYLISTS", "MMR_MAX"):
        return getattr(_lazy("db"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __getattr__(name: str):
    val = _lazy(name)
    globals()[name] = val
    return val


def main(argv: list[str] | None = None) -> int:
    """The command line. A database this build may not open (db.SchemaNewer) or may not upgrade (the copy
    before the upgrade failed: db.SchemaBackupFailed) ends any command with one "database:" line and exit 5 or 6
    (app_engine.EXIT_SCHEMA_*); the supervisor shows the reason and does not restart."""
    try:
        return _main(argv)
    except Exception as exc:
        db_mod = globals().get("db") or sys.modules.get("backpost.db")
        if db_mod is not None and isinstance(exc, db_mod.SchemaError):
            return schema_exit(exc)
        raise


def schema_exit(exc: BaseException) -> int:
    """One line naming why the database was not opened, and the exit code the supervisor reads."""
    from backpost.app_engine import EXIT_SCHEMA_BACKUP, EXIT_SCHEMA_NEWER
    db_mod = _lazy("db")
    if isinstance(exc, db_mod.SchemaNewer):
        print(f"database: not opened, it was written by a newer {brand.NAME}; install the newest {brand.NAME} ({exc})",
              flush=True)
        return EXIT_SCHEMA_NEWER
    print(f"database: upgrade stopped, the copy before it failed; nothing was changed ({exc})", flush=True)
    return EXIT_SCHEMA_BACKUP


def _main(argv: list[str] | None = None) -> int:
    # No command here calls the stat site. The developer pull for rank medians is tools/medians_pull.py
    # (until 2026-11-26 the verb --rank-refresh).
    parser = argparse.ArgumentParser(prog="python -m backpost", description=f"{brand.NAME} replay stats")
    subcommands = parser.add_subparsers(dest="command")
    app_parser = subcommands.add_parser("app", help=f"the {brand.NAME} window and tray, supervising watch mode")
    app_parser.add_argument("--tray", action="store_true",
                            help="start in the tray with the window hidden (Start with Windows)")
    subcommands.add_parser("backup", help=f"copy {brand.DB_NAME}, reports and settings to the backup folder, keep 3")
    from backpost import playback
    playback.add_arguments(subcommands.add_parser(
        "playback", help="replay a recorded ranked match into a sandboxed engine (fake Stats API, RL closed)"))
    parser.add_argument("--supervised", action="store_true",
                        help="watch mode run by the app: stdin 'stop' or EOF stops it cleanly")
    parser.add_argument("--backfill", action="store_true", help=f"parse the newest 30 replays into {brand.DB_NAME}")
    parser.add_argument("--mmr", nargs=2, metavar=("PLAYLIST", "VALUE"),
                        help="record your MMR: playlist 1v1/10, 2v2/11 or 3v3/13, value 0-3000 (e.g. --mmr 3v3 1234)")
    parser.add_argument("--runtime-version", action="store_true",
                        help="print the loaded Python and SQLite versions as JSON and exit")
    args = parser.parse_args(argv)
    if args.runtime_version:
        import json
        from backpost import live
        print(json.dumps(live.runtime_info()), flush=True)
        return 0
    if args.command == "playback":
        return playback.cli(args)
    try:
        playback.guard()  # Under BACKPOST_PLAYBACK=1 never on the owner's data root or Rocket League's port
    except playback.PlaybackRefused as exc:
        print(exc, flush=True)
        return 2
    if args.command == "backup":
        return run_backup()
    if args.command == "app":
        from backpost import app  # pywebview and pystray load only inside app.run()
        return app.run(tray_silent=True) if args.tray else app.run()
    if args.mmr:
        return record_mmr(parser, *args.mmr)

    backup_stop = None
    lock_mod = None
    handle = None
    try:
        if args.supervised:
            from backpost.app_engine import install_stdin_stop
            install_stdin_stop()
            _install_session_end_handler()
            backup_stop = _register_backup_task()
        lock_mod = _lazy("lock")
        handle = lock_mod.acquire(lock_mod.LOCK_FILE)  # next to the database; one instance only
        if handle is None:
            print(f"{brand.NAME} is already running ({lock_mod.LOCK_FILE} is locked)", flush=True)
            return 3
        if not args.backfill:
            from backpost import secrets as token_store
            token_store.migrate(Path("config.yaml"))  # A plaintext yaml token moves to the DPAPI store once
        return _run(args)
    except KeyboardInterrupt:
        if not args.supervised:
            raise
        print("stopped", flush=True)  # a supervised stop before watch mode was running
        return 0
    finally:
        if backup_stop is not None:
            backup_stop.set()
        if handle is not None:
            lock_mod.release(handle)


def run_backup() -> int:
    """`python -m backpost backup` / `Backpost.exe backup` (the nightly task, backup.task_exe): one backup.run of the
    data root's database, reports and settings; 0 when a copy was saved, else 1. The task's cwd is not the data root.
    The windowed exe has no stdout or stderr, so every backup line also goes to the engine log of the day
    (app_engine.Supervisor._log: <data_dir>\\logs\\engine-<yyyymmdd>.txt, appended). Any other failure is one
    line and exit 1, never a traceback: the windowed exe would show an unhandled one in a dialog."""
    from backpost import app_settings, backup, frozen
    try:
        root = frozen.data_root()
    except Exception as exc:
        backup._log(f"warning: failed, no data folder: {type(exc).__name__}: {exc}")
        return 1
    writer = None
    try:
        from backpost.app_log import _logs_dir
        from backpost.app_engine import Supervisor
        # starts nothing: only the log writer is used. A store that answers On and saves nothing, so the task
        # reads no On/Off choice (on-off.json is the app's); it runs while Off too (it records no match)
        from types import SimpleNamespace
        switch = SimpleNamespace(off_stored=lambda: False, save_on_off=lambda on: None)
        writer = Supervisor([], root, _logs_dir(root), on_off=switch)._log
    except Exception as exc:
        print(f"backup: no engine log: {type(exc).__name__}: {exc}", flush=True)
    backup.set_sink(writer)
    try:
        backup._log("nightly run")
        config_mod = _lazy("config")
        try:
            root = frozen.data_root(frozen.REPO, True)  # Until here `root` only places the log
            cfg = app_settings.load_saved(root / "config.yaml", backup._log)
        except (config_mod.ConfigError, FileNotFoundError) as exc:
            backup._log(f"warning: skipped, {exc}")
            return 1
        if not backup.enabled(cfg, root):  # A task left over after the user turned backup off
            backup._log("off, nothing copied")
            return 0
        return 0 if backup.run(cfg, root / brand.DB_NAME, prune_pre_schema=True) is not None else 1
    except Exception as exc:
        backup._log(f"warning: failed {type(exc).__name__}: {exc}")
        return 1
    finally:
        backup.set_sink(None)


# Wait after start before checking or registering the nightly backup task so Task Scheduler COM does not run at second 0,
# and wait until CATCH_UP_DELAY_S before running backup.catch_up so it does not compete with first page load,
# StartCheck (5 s), live_events retention (15 s), or the startup replay fetch (30 s).
TASK_REGISTER_DELAY_S = 10.0
CATCH_UP_DELAY_S = 45.0


def _register_backup_task(stop: threading.Event | None = None) -> threading.Event | None:
    """The supervised engine (once per app start) registers the nightly backup task in the background after
    TASK_REGISTER_DELAY_S and checks that it queries (backup.ensure_task). Frozen only (the task runs the windowed
    Backpost.exe beside the engine, so no console window opens; backpost-engine.exe when that file is missing:
    backup.task_exe); never under playback. On normal installs backup.ensure_task reads the existing task via
    in-process COM first and skips registration when it already matches. In the replica sandbox it runs only against
    its fake schtasks (backup.SCHTASKS_HOOK), never the real Task Scheduler; without the hook it stays off. Then, in
    the same thread after the remaining wait up to
    CATCH_UP_DELAY_S (cancelled early when `stop` is set on engine exit), backup.catch_up (one backup when the
    newest good copy is more than 24 h old or there is none); off in the replica sandbox (its data is not the
    owner's, as the session-end backup).
    All of it only while backup.enabled. `backup: false` (the user turned it off): backup.unregister_task (this
    copy's task only) after TASK_REGISTER_DELAY_S, no catch-up. No folder, or no key and no earlier copy found: one
    line, nothing registered, nothing deleted, no catch-up (a folder that cannot be read at this start never removes a
    working task). A config.yaml that does not load, or is not restored from its .bak yet, leaves the task as it is."""
    from backpost import frozen, playback
    if not frozen.is_frozen() or playback.active():
        return None
    replica = os.environ.get("BACKPOST_REPLICA") == "1"
    if replica:
        from backpost import backup
        if backup.schtasks_program() is None:
            print(f"backup: task registration off: replica sandbox without {backup.SCHTASKS_HOOK}", flush=True)
            return None
    engine_exe = Path(sys.executable)
    cancel = stop if stop is not None else threading.Event()
    # Clamp task_delay to CATCH_UP_DELAY_S so tests that zero CATCH_UP_DELAY_S skip both waits.
    task_delay = max(0.0, min(TASK_REGISTER_DELAY_S, CATCH_UP_DELAY_S))
    catch_up_delay = max(0.0, CATCH_UP_DELAY_S - task_delay)

    def work() -> None:
        if task_delay > 0 and cancel.wait(task_delay):
            return
        from backpost import app_settings, backup
        try:
            root = frozen.data_root(frozen.REPO, True)
            cfg = app_settings.load_saved(root / "config.yaml", backup._log)
        except Exception as exc:
            backup._log(f"task left as is, catch-up off: {type(exc).__name__}: {exc}")
            return
        if getattr(cfg, "backup", None) is False:
            backup.unregister_task()
            return
        if not backup.enabled(cfg, root):
            backup._log("off: no backup folder found; task left as is, catch-up off")
            return
        backup.ensure_task(backup.task_exe(engine_exe))
        if replica:
            backup._log("catch-up off: replica sandbox")
            return
        if catch_up_delay > 0 and cancel.wait(catch_up_delay):
            return
        backup.catch_up(cfg, root / brand.DB_NAME)

    threading.Thread(target=work, name="backpost-backup-task", daemon=True).start()
    return cancel


_console_handler = None  # the ctypes callback must outlive the process's registration
_end_window = None  # The hidden window that hears the session end (SessionEndWindow)

# Windows ending the session. The console control events (SetConsoleCtrlHandler) and the window messages
CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT = 5, 6
SESSION_END_EVENTS = (CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT)
SESSION_END_HOLD_S = 4.0  # the console handler holds the process this long (Windows ends it when the handler returns)
WM_DESTROY, WM_CLOSE, WM_QUERYENDSESSION, WM_ENDSESSION = 0x0002, 0x0010, 0x0011, 0x0016
ENDSESSION_CLOSEAPP, ENDSESSION_LOGOFF = 0x00000001, 0x80000000


def _install_session_end_handler() -> None:
    """The supervised engine hears Windows end the session (sign-out, shutdown, restart) on two routes, both into
    _session_end: the console handler (CTRL_LOGOFF_EVENT / CTRL_SHUTDOWN_EVENT, _console_event) and a hidden window
    (WM_ENDSESSION, SessionEndWindow). Microsoft documents that a console process that loaded user32.dll gets
    neither console event in its handler, and the engine loads it (backpost.overlay at import); such a process hears
    the session end only through a top-level window. Windows only; a failure is one warning line."""
    global _console_handler, _end_window
    if sys.platform != "win32":
        return
    if _end_window is None:
        _end_window = SessionEndWindow().start()
    if _console_handler is not None:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        routine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        kernel32.SetConsoleCtrlHandler.argtypes = [routine, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        callback = routine(_console_event)
        if kernel32.SetConsoleCtrlHandler(callback, True):
            _console_handler = callback
    except Exception as exc:
        warn("backpost", exc, "console handler")


def _hold(seconds: float) -> None:
    """The console handler's hold before it returns (a seam for the tests, as _pause)."""
    time.sleep(seconds)


def _session_end(event) -> bool:
    """Windows is ending the session. On CTRL_LOGOFF_EVENT or CTRL_SHUTDOWN_EVENT the open Rocket League run
    closes through the replay fetcher's normal close (replay_fetch.session_end: ended_at = now, 'fetching', its close
    fetch owed to the next start), then the main thread is interrupted so watch mode leaves through its stop path:
    True. Any other event changes nothing: False (Ctrl+C and Ctrl+Break stay Python's)."""
    if event not in SESSION_END_EVENTS:
        return False
    fetch = sys.modules.get("backpost.replay_fetch")  # the watch's fetcher imported it; no fetcher ran without it
    if fetch is not None:
        fetch.session_end()
    _interrupt_main()
    return True


def _console_event(event) -> bool:
    """The console control handler: _session_end, then on a session end it holds the process SESSION_END_HOLD_S
    for the stop path and returns True (Windows ends the process); else False (the next handler: Python's)."""
    if not _session_end(event):
        return False
    _hold(SESSION_END_HOLD_S)
    return True


def _window_message(msg, wparam, lparam):
    """The hidden window's answer to a message, or None (DefWindowProc). WM_QUERYENDSESSION: 1, never a veto.
    WM_ENDSESSION with wParam TRUE (the session ends): _session_end with CTRL_LOGOFF_EVENT for a sign-out
    (ENDSESSION_LOGOFF), else CTRL_SHUTDOWN_EVENT; 0. A Restart Manager close of the app (ENDSESSION_CLOSEAPP) is no
    session end: the run stays open and the next engine adopts it while Rocket League runs."""
    if msg == WM_QUERYENDSESSION:
        return 1
    if msg != WM_ENDSESSION:
        return None
    flags = int(lparam or 0)
    if wparam and not flags & ENDSESSION_CLOSEAPP:
        _session_end(CTRL_LOGOFF_EVENT if flags & ENDSESSION_LOGOFF else CTRL_SHUTDOWN_EVENT)
    return 0


class SessionEndWindow:
    """A hidden top-level window (never shown, so never in front) on a thread of its own with a message loop;
    Windows sends it WM_QUERYENDSESSION and WM_ENDSESSION, which _window_message answers. `hwnd` is set and `ready`
    set once the window exists (`ready` also when it failed: one warning line). close() ends it (tests)."""
    CLASS = "BackpostSessionEnd"

    def __init__(self) -> None:
        self.hwnd = None
        self.ready = threading.Event()
        self.thread: threading.Thread | None = None
        self._proc = None  # the window procedure's ctypes callback lives as long as the window

    def start(self) -> "SessionEndWindow":
        self.thread = threading.Thread(target=self._work, name="backpost-session-end", daemon=True)
        self.thread.start()
        return self

    def _work(self) -> None:
        import ctypes
        from ctypes import wintypes
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            lresult = ctypes.c_ssize_t
            wndproc = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", wndproc), ("cbClsExtra", ctypes.c_int),
                            ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                            ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = lresult
            user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
            user32.UnregisterClassW.restype = wintypes.BOOL
            user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                               ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                               wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.restype = lresult
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE

            def proc(hwnd, msg, wparam, lparam):
                if msg == WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                try:
                    answer = _window_message(msg, wparam, lparam)
                except Exception as exc:
                    warn("backpost", exc, "session-end message")
                    answer = None
                return answer if answer is not None else user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._proc = wndproc(proc)
            module = kernel32.GetModuleHandleW(None)
            if not user32.RegisterClassW(ctypes.byref(WNDCLASSW(lpfnWndProc=self._proc, hInstance=module,
                                                                lpszClassName=self.CLASS))):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                hwnd = user32.CreateWindowExW(0, self.CLASS, f"{brand.NAME} session end", 0, 0, 0, 0, 0, None, None,
                                              module, None)
                if not hwnd:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.hwnd = hwnd
                self.ready.set()
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                user32.UnregisterClassW(self.CLASS, module)
        except Exception as exc:
            warn("backpost", exc, "session-end window")
        finally:
            self.hwnd = None
            self.ready.set()

    def close(self) -> None:
        """Destroy the window; its thread ends (tests: the engine's window lives as long as the process)."""
        hwnd = self.hwnd
        if hwnd:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)


def record_mmr(parser, playlist: str, value: str, db_path=brand.DB_NAME) -> int:
    """--mmr: store one manual MMR snapshot (no lock: works while watch mode runs) and print the playlist's
    baseline/coached counters; invalid input prints usage and returns 2."""
    db_mod = _lazy("db")
    entry = db_mod.mmr_input(playlist, value)
    if entry is None:
        parser.print_usage()
        print("--mmr takes a playlist (1v1, 10, 2v2, 11, 3v3 or 13) and an MMR from 0 to 3000, e.g. --mmr 3v3 1234")
        return 2
    pl, mmr = entry
    con = db_mod.connect(db_path)
    try:
        db_mod.insert_mmr(con, pl, mmr)
        con.commit()
        baseline, coached, _ = db_mod.ledger_counts(con, pl)
    finally:
        con.close()
    mode = {10: "1v1", 11: "2v2", 13: "3v3"}[pl]
    print(f"{mode} MMR {mmr} recorded (baseline {baseline} of {db_mod.BASELINE_GAMES} games, "
          f"coached {coached} of {db_mod.COACHED_GAMES})", flush=True)
    return 0


def _resolve_demos_dir(demos_fn, cfg) -> Path:
    """Resolve the replay folder, falling back to ~/Documents/.../DemosEpic if Windows shell lookup fails."""
    try:
        return demos_fn(cfg)
    except OSError as exc:
        warn("engine", exc, "demos folder")
        return Path.home() / "Documents" / "My Games" / "Rocket League" / "TAGame" / "DemosEpic"


def _run(args) -> int:
    db_mod = _lazy("db")
    if not args.backfill:
        from backpost.timeutil import TimestampedStdout
        from backpost import live
        if not getattr(args, "supervised", False):  # A supervised engine's lines are stamped by the app
            sys.stdout = TimestampedStdout(sys.stdout)
        print(f"{brand.NAME.lower()} version {live.coach_version()}", flush=True)  # Provenance before any config error
        print(f"runtime {live.runtime_version()}", flush=True)
    from backpost import app_settings
    restored = app_settings.restore_config("config.yaml")  # Cut damage only, from a loadable .bak
    if restored:
        print(restored, flush=True)
    config_mod = _lazy("config")
    try:
        cfg = config_mod.load("config.yaml")
    except config_mod.ConfigError as exc:
        print(exc)
        return 2
    if app_settings.restore_pending("config.yaml"):  # The defaults stand in: no copy by a choice nobody could read
        cfg.backup = False
    demos_fn = _lazy("demos_dir")
    folder = _resolve_demos_dir(demos_fn, cfg)
    if args.backfill and not folder.is_dir():  # Watch mode waits for the folder; backfill needs it now
        print(f"replay folder not found: {folder} (set demos_dir in config.yaml)")
        return 2
    try:
        _lazy("restore").recover_if_needed(Path.cwd())
    except Exception as exc:  # The database may lack its -wal file now: a write to it would lose that file's rows
        return database_not_opened(exc)
    # Once per start. Before any connect only when connect would upgrade the schema (no upgrade on damage) and
    # for --backfill; else after watch mode started, on its own read-only connection (StartCheck)
    blocking = args.backfill or db_mod.start_check_blocks(brand.DB_NAME)
    if blocking:
        damage = db_mod.quick_check(brand.DB_NAME)
        if damage is not None:
            return database_damaged(cfg, damage)
    try:
        con = connect_start(brand.DB_NAME, primary_account=cfg.player_id)  # An older DB's mmr rows are the owner's
    except sqlite3.OperationalError as exc:  # Disk full, not openable or still locked after the retries:
        return database_not_opened(exc)  # a stop state, not a crash loop
    except sqlite3.DatabaseError as exc:  # The version is readable but the table list is not: no check ran before
        damage = damage_behind(exc)
        if damage is None:
            raise
        return database_damaged(cfg, damage)
    # Bound here, before its thread runs: a check that fails at once interrupts start() itself, and the lines below
    # then need its answer
    check = None if blocking else StartCheck(brand.DB_NAME)
    damage = None
    try:
        if args.backfill:
            _lazy("backfill").run(cfg, con, limit=30, folder=folder)
        else:
            try:
                if check is not None:
                    check.start()
                _lazy("watcher").run(cfg, con, _lazy("bm").load(cfg, con=con), folder=folder,
                                     resolve=lambda: _resolve_demos_dir(demos_fn, cfg))  # A missing folder is looked up again until it appears
            finally:
                if check is not None:
                    check.leave()
    except KeyboardInterrupt:
        if check is None or check.damage is None:
            print("stopped", flush=True)
    except sqlite3.DatabaseError as exc:
        damage = damage_behind(exc)  # Watch mode can read damaged pages before StartCheck's delay ends
        if damage is None:
            raise
    finally:
        if check is not None and check.damage is not None:
            damage = check.damage
        if damage is None:
            db_mod.checkpoint_truncate(con, "stop")  # The -wal file shrinks to 0 bytes at a clean stop (busy: left)
            con.close()
        else:
            db_mod.close_unwritten(con)
    return 0 if damage is None else database_damaged(cfg, damage)


def damage_behind(exc: sqlite3.DatabaseError) -> str | None:
    """quick_check's answer after `exc` ended the start's connect or watch mode. None, and the error stays a crash, for
    an OperationalError (a lock, a full disk) and for a file the check finds sound (one statement broke a row rule):
    the damaged state tells the user to put an older copy back."""
    return None if isinstance(exc, sqlite3.OperationalError) else _lazy("db").quick_check(brand.DB_NAME)


def database_damaged(cfg, damage: str) -> int:
    """A failed check's two last lines and exit 4 (app_engine.EXIT_DATABASE: the app shows "Database
    damaged" and does not restart)."""
    from backpost import backup
    good = backup.fullest_good(cfg)  # never raises; resolved first so the two lines below are the last ones
    print(f"database: check failed: {damage}", flush=True)
    if good is not None:
        print(f"database: fullest good backup: {good}", flush=True)
    else:
        folder = backup.target_dir(cfg)
        print(f"database: no good backup in {folder}" if folder else "database: no good backup found", flush=True)
    return 4


def database_not_opened(exc: Exception) -> int:
    """The start's connect failed (another program held a lock through every try of connect_start, the disk is
    full, the file cannot be opened), or a restore that stopped in the middle cannot be ended yet
    (restore.recover_if_needed). One "database: not opened: <kind>" line (kind locked, full or open, read by the
    app's words) and exit 7 (app_engine.EXIT_DATABASE_OPEN: the app shows the state with Try again and does not
    restart by itself)."""
    from backpost.app_engine import EXIT_DATABASE_OPEN
    why = exc.strerror if isinstance(exc, OSError) else exc  # str() of an OSError holds the path
    print(f"database: not opened: {db_open_kind(exc)} ({type(exc).__name__}: {why})", flush=True)
    return EXIT_DATABASE_OPEN


def db_open_kind(exc: Exception) -> str:
    """The kind of a failed connect: "locked" (another connection holds sqlite's lock, or another program a file of an
    unfinished restore), "full" or "open"."""
    if isinstance(exc, (PermissionError, BlockingIOError)):
        return "locked"
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "full"
    text = str(exc).lower()
    return "locked" if "locked" in text or "busy" in text else "full" if "full" in text else "open"


# A locked database at the start's connect is tried again before exit 7 (exit 7 is terminal: the watcher stays
# stopped until the user clicks Try again). Each try waits up to DB_OPEN_WAIT_S on sqlite's own lock (db.connect's
# busy timeout, its default) for each statement; the pauses between the tries grow. 4 tries take about
# 4 x 5 + 1 + 3 + 6 = 30 s when the lock holds through all of them, the lock wait that the engine's other write
# connections take in one go (db.connect(..., timeout=30.0): watcher.py, pipeline.py, match_store.py).
DB_OPEN_WAIT_S = 5.0
DB_OPEN_PAUSES_S = (1.0, 3.0, 6.0)


def _pause(seconds: float) -> None:
    """The pause between two start connects (a seam for the tests, as _interrupt_main)."""
    time.sleep(seconds)


def connect_start(path, primary_account: str | None = None) -> sqlite3.Connection:
    """The engine start's db.connect. A database that another connection holds locked past one try's wait
    (DB_OPEN_WAIT_S) is tried again after each pause of DB_OPEN_PAUSES_S, with one line before each retry:
    `database: locked at start, try <n> of <m> in <s> s (<error>)`. The last try's error goes to the caller (exit 7);
    every other OperationalError (disk full, not openable) goes to the caller at once: a wait does not fix it.
    A stop during a pause (KeyboardInterrupt) leaves through the caller's stop path."""
    db_mod = _lazy("db")
    tries = len(DB_OPEN_PAUSES_S) + 1
    for n, pause in enumerate(DB_OPEN_PAUSES_S, start=1):
        try:
            return db_mod.connect(path, timeout=DB_OPEN_WAIT_S, primary_account=primary_account)
        except sqlite3.OperationalError as exc:
            if db_open_kind(exc) != "locked":
                raise
            print(f"database: locked at start, try {n + 1} of {tries} in {pause:g} s ({type(exc).__name__}: {exc})",
                  flush=True)
        _pause(pause)
    return db_mod.connect(path, timeout=DB_OPEN_WAIT_S, primary_account=primary_account)


START_CHECK_DELAY_S = 5.0  # The background check waits this long, so watch mode's own start reads come first


def _interrupt_main() -> None:
    import _thread
    _thread.interrupt_main()


class StartCheck:
    """The start's db.quick_check after watch mode started, in a daemon thread on quick_check's own read-only
    connection, START_CHECK_DELAY_S after start(). On damage it keeps the answer in `damage` and stops watch mode
    through KeyboardInterrupt (the stop path); _run then prints the same lines and returns the same 4 as the check
    before the connect. That interrupt can arrive inside start(), so the caller keeps the object first. leave()
    (watch mode ended) cancels a check that has not begun and any later stop; a check already running finishes in the
    background. `done` is set when the thread ends."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.delay = START_CHECK_DELAY_S
        self.damage: str | None = None
        self.done = threading.Event()
        self._left = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._work, name="backpost-start-check", daemon=True).start()

    def _work(self) -> None:
        try:
            if self._left.wait(self.delay):
                return
            damage = _lazy("db").quick_check(self.path)  # never raises
            if damage is None:
                return
            with self._lock:
                self.damage = damage
                if not self._left.is_set():
                    _interrupt_main()
        finally:
            self.done.set()

    def leave(self) -> None:
        with self._lock:
            self._left.set()


if __name__ == "__main__":
    sys.exit(main())
