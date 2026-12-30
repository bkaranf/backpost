"""Frozen-aware commands and the data root.

Frozen-ness (`sys.frozen`, set by PyInstaller) and `%LOCALAPPDATA%` are read at call time. Not frozen, every
command is exactly what dev mode ran before."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from backpost import brand, fsutil
from backpost.logutil import warn

REPO = Path(__file__).resolve().parent.parent  # dev: the checkout, the default data root
ENGINE_EXE = brand.ENGINE_EXE


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def state_dir() -> Path:
    """%LOCALAPPDATA%\\Backpost: app.lock, app.key, settings.json (never inside the install folder)."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / brand.STATE_FOLDER


def settings_path() -> Path:
    return state_dir() / "settings.json"


def valid_root(folder) -> Path | None:
    """`folder` as a Path when it is an existing folder holding config.yaml, or, with no config.yaml, a
    config.yaml.bak that app_settings.restore_config can put back (the start or the pick restores it), else None.
    Reads only; never raises."""
    try:
        path = Path(folder)
        if not path.is_dir():
            return None
        if (path / "config.yaml").is_file():
            return path
        from backpost import app_settings
        return path if app_settings.restorable(path / "config.yaml") else None
    except (TypeError, ValueError, OSError):  # silent: an unusable folder is no root
        return None


SETTINGS_PROBLEM = "Your data folder setting couldn't be read. Pick your data folder again in Settings."
SETTINGS_RESTORED = "settings: restored settings.json from settings.json.bak"
# settings.json names a data folder that is not there (a drive missing at logon) or that has no config.yaml
# and no config.yaml.bak to restore it from.
# The app holds the engine with this text; it never falls back to the default folder for that start.
ROOT_NOT_FOUND = "Your data folder {path} was not found. Connect the drive or pick the folder in Settings."
ROOT_NO_CONFIG = "Your data folder {path} has no config.yaml. Connect the drive or pick the folder in Settings."


def _settings_file_state(path: Path, *, named: bool = False) -> tuple[str, Path | str | None]:
    """For one file: ("missing", None), ("ok", its valid data root or None) or ("unreadable", None)
    when the file exists and does not parse to a dict. named=True gives the data_root text the file names
    (valid or not) in place of the valid root. Reads only; never raises."""
    try:
        if not fsutil.exists(path):
            return "missing", None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # silent: the answer is the state "unreadable", which settings_problem reports
        return "unreadable", None
    if not isinstance(data, dict):
        return "unreadable", None
    folder = data.get("data_root")
    if not isinstance(folder, str) or not folder.strip():
        return "ok", None
    return "ok", (folder.strip() if named else valid_root(folder.strip()))


def missing_root() -> Path | None:
    """The folder settings.json names when it is not a valid data root (not there, unreachable, or with no
    config.yaml and no backup of it), else None (no settings.json, no data_root in it, an unreadable file or a
    valid root). Reads only; never raises."""
    state, folder = _settings_file_state(settings_path(), named=True)
    if state != "ok" or not folder or valid_root(folder) is not None:
        return None
    try:
        return Path(folder)
    except (TypeError, ValueError) as exc:
        warn("settings", exc, "data_root path", once="settings-root-path")
        return None


def missing_root_text(folder: Path) -> str:
    try:
        exists = fsutil.is_dir(folder)
    except OSError as exc:  # an unreachable drive reads as not found
        warn("settings", exc, "data folder check", once="settings-root-check")
        exists = False
    return (ROOT_NO_CONFIG if exists else ROOT_NOT_FOUND).format(path=folder)


def settings_state() -> tuple[str, Path | None]:
    """The state of settings.json (see _settings_file_state). Changes nothing."""
    return _settings_file_state(settings_path())


def _usable_backup() -> tuple[Path, Path] | None:
    """(settings.json.bak, its valid data root) when that file parses and names a valid root, else None.
    Reads only; never raises."""
    bak = settings_path().with_name(settings_path().name + ".bak")
    bak_state, bak_root = _settings_file_state(bak)
    return (bak, bak_root) if bak_state == "ok" and bak_root is not None else None


def configured_root() -> Path | None:
    """settings.json's data_root when the file parses and the folder is valid; never raises.
    An unreadable settings.json (a power cut) is restored from a settings.json.bak that parses and
    names a valid root, with one printed line; any other .bak restores nothing."""
    state, root = settings_state()
    if state != "unreadable":
        return root
    backup = _usable_backup()
    if backup is None:
        return None
    bak, bak_root = backup
    try:
        fsutil.publish_copy(bak, settings_path())  # flushed temp + replace: settings.json stays as it was on a failure
    except OSError as exc:
        warn("settings", exc, "restore from settings.json.bak")
        return None
    print(SETTINGS_RESTORED, flush=True)
    return bak_root


def configured_root_readonly() -> Path | None:
    """The root configured_root gives, with no restore: settings.json's valid data_root, or, when settings.json is
    unreadable, the valid root of a settings.json.bak that parses. Writes nothing and prints nothing; never raises.
    For tools that inspect the owner's install and must leave its files as they are (the replica checks)."""
    state, root = settings_state()
    if state != "unreadable":
        return root
    backup = _usable_backup()
    return backup[1] if backup is not None else None


def chosen_root() -> tuple[Path | None, str | None]:
    """(the data root that is not the default, or None for the default root, settings_problem's text or None).
    One decision: the folder that was judged is the folder that starts. Asked as two questions (settings_problem, then
    data_root), a config.yaml.bak that loads for the first and not for the second would start the default folder."""
    state, folder = _settings_file_state(settings_path(), named=True)
    root, problem = None, None
    if state == "unreadable":
        root = configured_root()
        problem = SETTINGS_PROBLEM if root is None else None
    elif state == "ok" and folder:
        root = valid_root(folder)
        problem = missing_root_text(Path(folder)) if root is None else None
    return _sandbox_root() or root, problem


def settings_problem() -> str | None:
    """The owner-facing text when settings.json is still unreadable after the .bak restore attempt, or when
    it names a data folder that is not a valid root (ROOT_NOT_FOUND / ROOT_NO_CONFIG), else None (a missing file is
    a new install). The app holds the engine while this is a text: no default config.yaml, no database, no backup
    on the default folder."""
    return chosen_root()[1]


def default_root(repo=REPO) -> Path:
    """The default data root: the checkout `repo` in dev, %LOCALAPPDATA%\\Backpost\\data frozen
    (state_dir, read at call time). Also Config's default data_dir and app.DEFAULT_DATA_DIR."""
    return state_dir() / "data" if is_frozen() else Path(repo)


def data_root(repo=REPO, checked=False) -> Path:
    """The folder holding config.yaml, backpost.db, reports/ and the watcher's backpost.lock: settings.json's
    folder when valid, else the repo root (dev) or %LOCALAPPDATA%\\Backpost\\data (frozen). Under playback only
    (BACKPOST_PLAYBACK=1), a valid BACKPOST_DATA_ROOT (the playback sandbox) comes first.
    `checked` is for a caller that restores, copies or deletes by the folder's settings: FileNotFoundError with
    settings_problem's text, never the default folder in place of the chosen one (one decision, chosen_root)."""
    if checked:
        root, problem = chosen_root()
        if problem is not None:
            raise FileNotFoundError(problem)
        return root or default_root(repo)
    return _sandbox_root() or real_data_root(repo)


def _sandbox_root() -> Path | None:
    """The playback sandbox (BACKPOST_DATA_ROOT) under BACKPOST_PLAYBACK=1 when it is a valid root, else None."""
    if os.environ.get("BACKPOST_PLAYBACK") != "1":
        return None
    return valid_root(os.environ.get("BACKPOST_DATA_ROOT") or "")


def real_data_root(repo=REPO) -> Path:
    """The owner's data root: settings.json's folder when valid, else the default (never BACKPOST_DATA_ROOT)."""
    return configured_root() or default_root(repo)


def real_data_root_readonly(repo=REPO) -> Path:
    """real_data_root without the settings.json restore (configured_root_readonly): writes nothing."""
    return configured_root_readonly() or default_root(repo)


def engine_python() -> str:
    """Dev: python.exe next to pythonw.exe when the app runs windowless; the engine gets CREATE_NO_WINDOW."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        return str(exe.parent / "python.exe")
    return str(exe)


def engine_command() -> list[str]:
    """The supervised engine: the console build next to Backpost.exe when frozen, `python -m backpost` in dev."""
    if is_frozen():
        return [str(Path(sys.executable).parent / ENGINE_EXE), "--supervised"]
    return [engine_python(), "-m", "backpost", "--supervised"]


def module_command(module: str, *args: str) -> list[str]:
    """Run `module` as __main__ in a new process: `<exe> --module m` frozen (packaging/entry.py), else -m."""
    if is_frozen():
        return [sys.executable, "--module", module, *args]
    return [sys.executable, "-m", module, *args]
