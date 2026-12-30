"""Dev tools only: the one guard of a tool or a check script that runs the engine outside pytest.

    from tools import isolated  # before the first backpost import
    isolated.enter()

enter() points LOCALAPPDATA, APPDATA, USERPROFILE and HOME at a new temporary folder, removed when the process ends,
and then runs check(). check() stops the process with exit 2 when one of the four lies outside that folder. It also
stops when settings.json there names no data folder inside it: with no settings.json the engine takes the checkout as
its data folder, with the config.yaml, the database and the reports that lie there. A set DATA_ROOT_VARS stops it too.

Documents and Downloads: the registry can hold them as a fixed path, such as Documents that OneDrive took over, and
Windows then answers that real folder whatever USERPROFILE says. So the engine does not ask Windows while MARK_ENV is
set: it takes the two from USERPROFILE (backpost/paths.py sandbox_folder), in the tool and in each child process. A
script that asks Windows itself still gets the real folder.

A child process gets the parent's folder (MARK_ENV) and checks it again. A tool that its test imports does not call
enter(): pytest has its own redirect (tests/conftest.py)."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

VARS = ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME")
# backup.target_dir() looks for the copies of an earlier install in the folders these name, so a real one would lead it
# to the real OneDrive
ONEDRIVE_VARS = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
# With playback on, the engine takes this data folder before the one settings.json names (frozen.data_root)
DATA_ROOT_VARS = ("BACKPOST_PLAYBACK", "BACKPOST_DATA_ROOT")
# The temporary folder, for this process and its children. The engine reads it too (paths.ISOLATED_ENV)
MARK_ENV = "BACKPOST_ISOLATED"
STARTED_WITH = "started-with.json"  # <folder>\: the folders the first process had (started_with)
STATE_FOLDER = "Backpost"  # brand.STATE_FOLDER: the engine is not imported before the guard has passed
MADE_UP_ID = "Epic:" + "0" * 32  # tools/replica.py refuses a config.yaml with no Epic id


class NotIsolated(Exception):
    """The engine must not start here; the message says why."""


def enter() -> Path:
    """Isolate this process, or stop it with exit 2 and one line on stderr. Returns the temporary folder."""
    try:
        if "backpost" in sys.modules:
            raise NotIsolated("backpost is imported already: call isolated.enter() before the first backpost import")
        if MARK_ENV not in os.environ:
            folder = Path(tempfile.mkdtemp(prefix="backpost-isolated-"))
            atexit.register(_remove, folder)
            os.environ.update(profile(folder))
            for name in DATA_ROOT_VARS:
                os.environ.pop(name, None)
        return check()
    except (NotIsolated, OSError) as exc:
        print(f"isolated: stopped before the engine started: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(2) from exc


def check(environ=None) -> Path:
    """The temporary folder when the four folders and the data folder all lie inside it, else NotIsolated."""
    environ = os.environ if environ is None else environ
    folder = Path(environ.get(MARK_ENV) or "")
    if not folder.is_absolute() or not (folder / STARTED_WITH).is_file():
        raise NotIsolated(f"{MARK_ENV} names no folder that isolated.enter() made")
    real = {**_windows_folders(), **_started(folder)}
    for name, path in real.items():
        if _inside(path, folder, strict=False):
            raise NotIsolated(f"the temporary folder {folder} holds the real {name} folder {path}")
    for name in VARS:
        value = environ.get(name) or ""
        if not os.path.isabs(value) or not _inside(value, folder):
            at_real = os.path.isabs(value) and any(_inside(value, path, strict=False) for path in real.values())
            where = "lies in the real profile" if at_real else "lies outside the temporary folder"
            raise NotIsolated(f"{name} {where}: {value}" if value else f"{name} is not set")
    for name in DATA_ROOT_VARS:
        if environ.get(name):
            raise NotIsolated(f"{name} is set: under playback the engine leaves the data folder of settings.json")
    settings = settings_path(environ["LOCALAPPDATA"])
    try:
        root = json.loads(settings.read_text(encoding="utf-8"))["data_root"]
        # The engine takes the checkout for an empty data_root, and follows a relative one from its current folder
        usable = (Path(root).is_absolute() and _inside(settings, folder) and _inside(root, folder)
                  and (Path(root) / "config.yaml").is_file())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise NotIsolated(f"{settings} names no data folder ({type(exc).__name__}): the engine would take the "
                          "checkout's config.yaml, database and reports") from exc
    if not usable:
        raise NotIsolated(f"{settings} names a data folder that is relative, lies outside the temporary folder or has "
                          f"no config.yaml: {root!r}")
    return folder


def profile(folder: Path) -> dict[str, str]:
    """A made-up profile in `folder` and the environment variables that select it."""
    folder = Path(folder)
    started = started_with() or {name: os.environ.get(name) or "" for name in VARS}
    user = folder / "User"
    local, roaming = user / "AppData" / "Local", user / "AppData" / "Roaming"
    # Windows expands %USERPROFILE% in a known folder's registry path from the child's environment and fails on a folder
    # that is missing: Edge does not start
    for path in (local, roaming, user / "Documents", user / "Downloads"):
        path.mkdir(parents=True, exist_ok=True)
    name_data_folder(local, made_up_data(folder / "data"))
    (folder / STARTED_WITH).write_text(json.dumps({k: str(v) for k, v in started.items()}), encoding="utf-8")
    values = {"LOCALAPPDATA": str(local), "APPDATA": str(roaming), "USERPROFILE": str(user), "HOME": str(user),
              MARK_ENV: str(folder), **{name: str(user / "OneDrive") for name in ONEDRIVE_VARS}}
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH") and started["LOCALAPPDATA"]:
        # Playwright looks for its browsers under LOCALAPPDATA: without this a page tool finds none
        values["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(started["LOCALAPPDATA"]) / "ms-playwright")
    return values


def made_up_data(folder: Path) -> Path:
    """A data folder with a made-up config.yaml whose folders all lie inside it."""
    def quoted(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text(
        f"player_ids: ['{MADE_UP_ID}']\ndata_dir: {quoted(folder)}\ndemos_dir: {quoted(folder / 'demos')}\n"
        f"backup: false\nbackup_dir: {quoted(folder / 'backups')}\n", encoding="utf-8")
    return folder


def name_data_folder(local: Path, data: Path) -> None:
    """settings.json under the LOCALAPPDATA folder `local` names `data` as the engine's data folder."""
    settings = settings_path(local)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"data_root": str(data)}), encoding="utf-8")


def settings_path(local) -> Path:
    return Path(local) / STATE_FOLDER / "settings.json"


def started_with() -> dict[str, str] | None:
    """The four variables as the first process of this run had them, or None outside the guard. For tools/replica.py
    alone: its fingerprint reads the installed app there, and it refuses a sandbox there."""
    folder = os.environ.get(MARK_ENV)
    return json.loads((Path(folder) / STARTED_WITH).read_text(encoding="utf-8")) if folder else None


def _started(folder: Path) -> dict[str, Path]:
    values = json.loads((folder / STARTED_WITH).read_text(encoding="utf-8"))
    return {f"{name} (at the start)": Path(value) for name, value in values.items() if os.path.isabs(value)}


def _windows_folders() -> dict[str, Path]:
    """The signed-in user's folders from the registry and the user token: no environment variable changes these, but
    USERPROFILE moves Path.home() and most answers of SHGetKnownFolderPath. An OSError stops the run (enter)."""
    if sys.platform != "win32":
        return {}
    import ctypes
    import winreg
    from ctypes import wintypes
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        found = {name: Path(winreg.QueryValueEx(key, value)[0])
                 for name, value in (("LOCALAPPDATA", "Local AppData"), ("APPDATA", "AppData"))}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    userenv.GetUserProfileDirectoryW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    token, token_query = wintypes.HANDLE(), 0x0008
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(0)
        userenv.GetUserProfileDirectoryW(token, None, ctypes.byref(size))  # fails, and gives the length it needs
        text = ctypes.create_unicode_buffer(size.value)
        if not userenv.GetUserProfileDirectoryW(token, text, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(token)
    return {**found, "USERPROFILE": Path(text.value)}


def _inside(path, folder, strict: bool = True) -> bool:
    """`path` lies in `folder` once junctions, links and short names are followed; `strict`: and is not `folder`."""
    path, folder = (os.path.normcase(os.path.realpath(p)) for p in (path, folder))
    return path.startswith(folder.rstrip("\\/") + os.sep) or (not strict and path == folder)


def _remove(folder: Path) -> None:
    left = []
    shutil.rmtree(folder, onexc=lambda _func, path, exc: left.append(f"{path} ({type(exc).__name__})"))
    if left:
        print(f"isolated: {folder} not removed whole, {len(left)} paths left, first {left[0]}", file=sys.stderr)
