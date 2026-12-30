"""Entry of both frozen EXEs, in this order:
1. Velopack's hooks (install, update, uninstall) are handled and exit before any lock, engine or UI.
2. The arguments: none -> the app; --tray alone -> the app in the tray (the Startup shortcut);
   --supervised -> watch mode; --module <name> [args] -> that module as __main__; anything else ->
   backpost.__main__.main(args)."""
import os
import sys


def _velopack() -> None:
    # Updates install either from "Restart to update" (Home, Setup, or Settings) or when the game and window are closed,
    # after the engine has stopped: never automatically at start-up, where a second launch could replace files under a running engine.
    try:
        import velopack
    except ImportError:
        if getattr(sys, "frozen", False):  # A frozen build without velopack has no update/uninstall hook
            raise SystemExit("Backpost: this build is missing velopack (rebuild with pip install -r "
                             "requirements-build.txt)")
        return
    velopack.App().set_auto_apply_on_startup(False).on_before_uninstall_fast_callback(_uninstall).run()


STARTUP_NAMES = ("Backpost.lnk",)


def _remove_startup(*_args) -> None:
    """Uninstall: drop our Start-with-Windows shortcut (it opens a program of the install being removed). The data root and
    the state folder %LOCALAPPDATA%\\Backpost are never touched. Literal names only."""
    from pathlib import Path
    appdata = os.environ.get("APPDATA")
    if not appdata or not appdata.strip() or not Path(appdata).is_absolute():
        return
    folder = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    for name in STARTUP_NAMES:
        try:
            (folder / name).unlink()
        except OSError:
            pass


def _uninstall(*_args) -> None:
    """Velopack's before-uninstall hook: the Startup shortcut, then the nightly backup task
    (backup.uninstall_tasks: this install's task only, COM on normal installs, 10 s limit for the replica hook; no
    database, no backup folder). Never raises."""
    _remove_startup()
    try:
        from backpost import backup  # here, not at the top: the other hooks stay fast
        backup.uninstall_tasks()
    except Exception as exc:  # an uninstall never stops on its own clean-up
        print(f"uninstall: backup task not removed: {type(exc).__name__}: {exc}", flush=True)


def _stdio() -> None:
    """The frozen interpreter ignores PYTHONIOENCODING/PYTHONUNBUFFERED: make piped output UTF-8 and
    unbuffered, as the supervisor's environment asks of the dev engine."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True,
                                   write_through=True)
            except (AttributeError, ValueError, OSError):
                pass


CRASH_ROLL_BYTES = 1024 * 1024  # a crash file over this at start becomes crash-<stem>.old.txt
_crash_file = None  # the open run file: faulthandler writes to it until the process ends

# On Windows faulthandler also writes "Windows fatal exception" for an exception that a caller handles (for
# example an RPC error 0x800706BA that COM catches, or an access violation that a library catches; Python 3.15
# ignores only the MSC and .NET codes and has no switch for the rest). So the traces of one process go to its own run
# file crash-<stem>-<pid>.run.txt. A normal exit empties that file (the process lived on: every trace in it was of a
# handled exception) and writes one line with the size dropped. A run file of a process that is gone holds a real
# fatal trace: the next start of the same exe appends it to crash-<stem>.txt and then removes the run file.
_RUN_SUFFIX = ".run.txt"
_STILL_ACTIVE = 259


def _pid_alive(pid: int) -> bool:
    """True while process `pid` runs, or when that cannot be told (the run file is then kept)."""
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):  # no kernel32 (not Windows): keep the file
        return True


def _merge_runs(folder, stem: str, crash) -> None:
    """Append the run file of every gone process of this exe to `crash` (one line names the pid), then remove that
    run file. Only names crash-<stem>-<digits>.run.txt directly in `folder`, plain files; a file of a running
    process stays. A failed append keeps the run file."""
    import re
    pattern = re.compile(rf"^crash-{re.escape(stem)}-(\d+){re.escape(_RUN_SUFFIX)}$")
    for run in sorted(folder.iterdir()):
        found = pattern.fullmatch(run.name)
        if not found or run.parent != folder or run.is_symlink() or not run.is_file():
            continue
        pid = int(found.group(1))
        if pid != os.getpid() and _pid_alive(pid):  # our own pid: an earlier process's file (not opened yet)
            continue
        data = run.read_bytes()
        if data.strip():
            with open(crash, "ab") as out:
                out.write(f"trace of pid {pid} (from {run.name}):\n".encode("utf-8"))
                out.write(data if data.endswith(b"\n") else data + b"\n")
        os.remove(run)


def _end_run(fh, crash, pid: int) -> None:
    """At a normal exit: empty this process's run file (faulthandler stays on into the interpreter's own shutdown)
    and write one line to `crash` when traces of handled exceptions were dropped."""
    try:
        fh.flush()
        dropped = os.fstat(fh.fileno()).st_size
        if dropped:
            fh.truncate(0)
            with open(crash, "a", encoding="utf-8") as out:
                out.write(f"pid {pid} ended normally; {dropped} bytes of traces of handled exceptions dropped\n")
    except (OSError, ValueError):  # a closed or lost file: the next start merges what is left
        return


def _crash_log() -> None:
    """A native crash (access violation, fatal error) of this exe leaves its trace on the PC, in
    %LOCALAPPDATA%\\Backpost\\logs\\crash-<exe stem>.txt (appended; one header line per start). Nothing is sent.
    The trace reaches that file through the run file of the process (see _RUN_SUFFIX) at the next start.
    Light: os, sys, faulthandler, json, time and backpost.brand only. Any error: no crash log, no raise."""
    global _crash_file
    try:
        import atexit
        import faulthandler
        import json
        import time
        from pathlib import Path
        from backpost import brand
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        folder = Path(base) / brand.STATE_FOLDER / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        stem = Path(sys.executable).stem
        path = folder / f"crash-{stem}.txt"
        try:
            if path.stat().st_size > CRASH_ROLL_BYTES:
                os.replace(path, folder / f"crash-{stem}.old.txt")
        except OSError:
            pass  # missing, or held by another start of the same exe: keep appending
        try:
            _merge_runs(folder, stem, path)
        except OSError as exc:  # a run file left for the next start
            print(f"crash log: run files not merged: {type(exc).__name__}: {exc}", file=sys.stderr)
        version = "unknown"
        try:
            meipass = getattr(sys, "_MEIPASS", None)
            root = Path(meipass) if meipass else Path(__file__).resolve().parent.parent
            info = json.loads((root / "backpost" / "build_info.json").read_text(encoding="utf-8"))
            version = f"{info.get('version', '?')}+{info.get('sha', '?')}"
        except (OSError, ValueError, AttributeError):
            pass  # no build_info.json (dev): "unknown"
        pid = os.getpid()
        with open(path, "a", encoding="utf-8") as head:
            head.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} start exe {Path(sys.executable).name} version {version} "
                       f"pid {pid}\n")
        fh = open(folder / f"crash-{stem}-{pid}{_RUN_SUFFIX}", "a", encoding="utf-8")
        faulthandler.enable(fh, all_threads=True)
        _crash_file = fh
        atexit.register(_end_run, fh, path, pid)
    except Exception:
        _crash_file = None


def main(argv: list[str]) -> int:
    if not argv:
        from backpost import webview_check
        if not webview_check.ensure_webview2(argv=argv):
            return 1
        from backpost import app
        return app.run()
    if argv == ["--tray"]:  # The Start-with-Windows shortcut; any other list stays the CLI's
        from backpost import webview_check
        if not webview_check.ensure_webview2(argv=argv):
            return 1
        from backpost import app
        return app.run(tray_silent=True)
    if argv[0] == "--module":
        if len(argv) < 2:
            print("usage: --module <name> [args]", file=sys.stderr)
            return 2
        import runpy
        name = argv[1]
        sys.argv = [name, *argv[2:]]
        runpy.run_module(name, run_name="__main__", alter_sys=True)
        return 0
    from backpost.__main__ import main as cli
    return cli(argv)


if __name__ == "__main__":
    _velopack()
    import multiprocessing
    multiprocessing.freeze_support()
    _stdio()
    _crash_log()
    sys.exit(main(sys.argv[1:]))
