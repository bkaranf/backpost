"""Replay folder resolution."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import uuid
from pathlib import Path

from backpost import fsutil

FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
TAGAME_SUBDIR = Path("My Games") / "Rocket League" / "TAGame"
EPIC_DEMOS = "DemosEpic"  # The Epic version's replay folder under TAGAME_SUBDIR
BACKPOST_REPLAYS_SUBDIR = "replays"  # Backpost-managed folder under data_dir for downloaded replays
ISOLATED_ENV = "BACKPOST_ISOLATED"  # set by tools/isolated.py to its temporary folder, for a tool and its children
_SHELL_FOLDERS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"


def user_shell_folder(name: str, *, warn_module: str = "app", warn_label: str | None = None,
                      once: str | None = None) -> Path | None:
    """The user's real shell folder `name` from HKCU ...\\Explorer\\Shell Folders (stored expanded), which no
    environment variable changes (SHGetKnownFolderPath expands %USERPROFILE% from the process environment, so it
    follows a sandbox). None when unreadable."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SHELL_FOLDERS) as key:
            value = winreg.QueryValueEx(key, name)[0]
    except (ImportError, OSError) as exc:
        from backpost.logutil import warn
        warn(warn_module, exc, warn_label or f"user shell folder {name}", once=once)
        return None
    return Path(value) if isinstance(value, str) and value.strip() and os.path.isabs(value) else None


def _norm_path(path: Path) -> str:
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith(("\\\\?\\", "\\\\.\\")):
        text = text[4:]
    return os.path.normcase(os.path.normpath(text)).rstrip(os.sep)


def paths_overlap(a: Path, b: Path, *, warn_module: str = "app", once: str | None = None) -> bool:
    """True when resolved `a` and `b` are equal, or either lies inside the other (following junctions and symlinks).
    Fails closed (True) on OSError."""
    try:
        ra = _norm_path(Path(os.path.realpath(a)))
        rb = _norm_path(Path(os.path.realpath(b)))
    except OSError as exc:
        from backpost.logutil import warn
        warn(warn_module, exc, "path resolve", once=once)
        return True
    return ra == rb or ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep)


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def sandbox_folder(name: str) -> Path | None:
    """<USERPROFILE>\\<name> in the replica sandbox (BACKPOST_REPLICA=1) and in the developer tools' made-up profile
    (ISOLATED_ENV), else None: an installed app has neither. Windows is not asked there. A known folder that the
    registry holds as a fixed path, such as Documents that OneDrive took over, does not follow USERPROFILE, so the
    answer would be the user's real folder. OSError without an absolute USERPROFILE."""
    if os.environ.get("BACKPOST_REPLICA") == "1":
        switch = "BACKPOST_REPLICA=1"
    elif os.environ.get(ISOLATED_ENV):
        switch = ISOLATED_ENV
    else:
        return None
    profile = Path((os.environ.get("USERPROFILE") or "").strip())
    if not profile.is_absolute():
        raise OSError(f"{switch} requires an absolute USERPROFILE")
    return profile / name


def known_folder(folder_id: str, label: str = "folder", *, required: bool = True) -> Path | None:
    """Resolve one Windows known folder GUID via SHGetKnownFolderPath."""
    guid = _GUID.from_buffer_copy(uuid.UUID(folder_id).bytes_le)
    out = ctypes.c_wchar_p()
    hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    try:
        if hr != 0 or not out.value:
            if required:
                raise OSError(f"SHGetKnownFolderPath({label}) failed: HRESULT {hr & 0xFFFFFFFF:#010x}")
            return None
        return Path(out.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def documents_dir() -> Path:
    """Windows Documents known folder (follows OneDrive redirection); ~/Documents elsewhere. In a sandbox,
    sandbox_folder."""
    sandbox = sandbox_folder("Documents")
    if sandbox is not None:
        return sandbox
    if sys.platform != "win32":
        return Path.home() / "Documents"
    return known_folder(FOLDERID_DOCUMENTS, "Documents")


def demos_dir(cfg) -> Path:
    """cfg.demos_dir if set, else Documents/My Games/Rocket League/TAGame/DemosEpic. The Epic version's folder
    only; another folder of that tree (an old install's) is never taken."""
    if getattr(cfg, "demos_dir", None):
        return Path(cfg.demos_dir)
    return documents_dir() / TAGAME_SUBDIR / EPIC_DEMOS


DIR_ANSWER_S = 3.0  # A network share that is away can hold a read for a minute; no poll or page may wait for it
_DIR_PROBE_LOCK = threading.Lock()


class _DirProbe:
    __slots__ = ("done", "deadline", "result")

    def __init__(self, deadline: float) -> None:
        self.done = threading.Event()
        self.deadline = deadline
        self.result: bool = False


_dir_probes: dict[str, _DirProbe] = {}  # Normalized paths whose probe thread is still waiting on Windows


def _probe_dir(path: Path, warn_module: str, warn_label: str, once: str | None) -> bool:
    try:
        return fsutil.is_dir(path)
    except OSError as exc:
        from backpost.logutil import warn
        warn(warn_module, exc, warn_label, once=once)
        return False


def dir_exists(path, *, warn_module: str = "paths", warn_label: str = "folder check",
               once: str | None = None, timeout: float | None = None) -> bool:
    """True when `path` is an existing directory and answers within `timeout` (default DIR_ANSWER_S); False when
    missing, Windows answers with an OSError (such as access denied or a dropped network share), or a probe of this
    path has passed its limit without answering. Concurrent callers share the running probe and its answer."""
    target = Path(path)
    key = os.path.normcase(os.path.abspath(target))
    limit = max(0.0, DIR_ANSWER_S if timeout is None else timeout)
    now = time.monotonic()
    with _DIR_PROBE_LOCK:
        probe = _dir_probes.get(key)
        if probe is None:
            probe = _DirProbe(now + limit)
            _dir_probes[key] = probe
            owner = True
        else:
            owner = False
    if owner:
        def run() -> None:
            try:
                probe.result = _probe_dir(target, warn_module, warn_label, once)
            finally:
                probe.done.set()
                with _DIR_PROBE_LOCK:
                    if _dir_probes.get(key) is probe:
                        del _dir_probes[key]

        threading.Thread(target=run, name="backpost-dir-check", daemon=True).start()
        wait = limit
    else:
        wait = min(limit, probe.deadline - now)
        if wait <= 0.0:
            return probe.result if probe.done.is_set() else False

    if probe.done.wait(wait):
        return probe.result
    if owner:
        from backpost.logutil import warn
        warn(warn_module, TimeoutError(f"no answer after {limit:g} s"), warn_label,
             once=once or f"{warn_module}-dir-timeout")
    return False


def backpost_replays_dir(cfg) -> Path | None:
    """Backpost's own folder for downloaded replays, <data_dir>/replays; None without a data_dir."""
    data_dir = getattr(cfg, "data_dir", None)
    return Path(data_dir) / BACKPOST_REPLAYS_SUBDIR if data_dir else None


def replay_download_dir(cfg) -> Path | None:
    """Another folder chosen for downloaded replays (cfg.replay_download_dir); None when unset.
    A relative path is resolved against cfg.data_dir when set, else the working folder."""
    raw = getattr(cfg, "replay_download_dir", None)
    if not raw or not str(raw).strip():
        return None
    target = Path(str(raw).strip())
    if not target.is_absolute():
        base = getattr(cfg, "data_dir", None)
        if base:
            target = Path(base) / target
    return Path(os.path.abspath(target))


def replay_download_target(cfg, documents=None, *, game=None) -> Path:
    """The configured folder for downloaded replays: replay_download_dir when set, else Backpost's own
    folder when replay_download_folder is 'backpost', else the game's folder."""
    custom = replay_download_dir(cfg)
    if custom is not None:
        return custom
    if getattr(cfg, "replay_download_folder", "game") == "backpost":
        own = backpost_replays_dir(cfg)
        if own is not None:
            return own
    if game is not None:
        return Path(game)
    return (demos_dir(cfg) if documents is None or getattr(cfg, "demos_dir", None)
            else Path(documents) / TAGAME_SUBDIR / EPIC_DEMOS)


def replay_watch_dirs(cfg, documents=None, *, game=None) -> list[Path]:
    """The folders that Backpost reads replays from: the game's folder first, then Backpost's own folder while
    downloads go there, while a custom download folder is set (it takes downloads when the chosen folder is gone),
    or while it still holds earlier downloads, then replay_download_dir when chosen.
    `game`: the game's folder when the caller already resolved it; `documents`: the Documents folder to use."""
    if game is None:
        game = (demos_dir(cfg) if documents is None or getattr(cfg, "demos_dir", None)
                else Path(documents) / TAGAME_SUBDIR / EPIC_DEMOS)
    game = Path(game)
    dirs = [game]
    seen = {os.path.normcase(os.path.abspath(game))}
    custom = replay_download_dir(cfg)
    own = backpost_replays_dir(cfg)
    if own is not None and (
        getattr(cfg, "replay_download_folder", "game") == "backpost"
        or custom is not None
        or dir_exists(own, warn_module="paths", warn_label="backpost replays folder check",
                      once="paths-backpost-replays-check")
    ):
        key = os.path.normcase(os.path.abspath(own))
        if key not in seen:
            seen.add(key)
            dirs.append(own)
    if custom is not None:
        key = os.path.normcase(os.path.abspath(custom))
        if key not in seen:
            seen.add(key)
            dirs.append(custom)
    return dirs
