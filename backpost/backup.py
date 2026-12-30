"""Copy the SQLite DB, the reports folder (old video folder excluded) and the settings without their secrets to a
stamped folder in the backup folder that the player chose (target_dir) on Rocket League close and nightly
from a Task Scheduler job; cleanup keeps 3 complete backups (_kept: the newest, one a day old, one a week old, and for
about a day a 4th while the day-old one takes the week-old one's place), and any other one that holds more matches or
more Journal entries than the new copy, or whose rows cannot be counted (_removable). Nothing here raises into its
caller.
All of it only while enabled(cfg): off until the player chooses a folder, except that an install from before 0.2.9
keeps the OneDrive folder that holds its copies.
A backup is written to <stamp>.part, checked and renamed; it is skipped when free
space is below twice the source. Only marked backups or exact legacy layouts qualify for cleanup."""
from __future__ import annotations

import calendar
import hashlib
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

from backpost import brand, db, fsutil, journal, wincom
from backpost.db import readonly_uri

KEEP = 3
DAY, WEEK = timedelta(days=1), timedelta(days=7)  # The ages _kept holds a copy for
KEEP_PRE_SCHEMA = 2
STAMP_FORMAT = "%Y%m%d-%H%M%S"
STAMP_RE = re.compile(r"^\d{8}-\d{6}$")
PART_RE = re.compile(r"^\d{8}-\d{6}\.part$")  # A backup being written, or the leftover of one that died
REMOVABLE_RE = re.compile(r"^\d{8}-\d{6}(\.part)?$")  # The only names _remove deletes
STALE = timedelta(hours=1)  # A .part or an incomplete stamp older than this belongs to no running backup
MB = 1024 * 1024
TASK_NAME = f"{brand.NAME}Backup"
TASK_TAG_LEN = 12
_TASK_NAME_RE = re.compile(rf"^{re.escape(TASK_NAME)}(?:-[0-9a-f]{{{TASK_TAG_LEN}}})?$")
TASK_TIME = "03:00"
BACKUP_FOLDER = f"{brand.NAME}Backup"  # The folder of its own that Backpost makes in the place the player picks
SOURCE_FILE = ".backpost-backup-source"  # Stored in the data root; identifies this PC's copies in a shared folder
SOURCE_MARKER_PREFIX = ".backpost-source-"  # Zero-byte sibling marker in each stamp; metadata-only for cloud files
SOURCE_ID_LEN = 12
UNKNOWN_SOURCE = "unknown"  # _copy_source's answer when nobody can tell. No 12-hex id, so it equals no PC's
_SOURCE_ID_RE = re.compile(rf"^[0-9a-f]{{{SOURCE_ID_LEN}}}$")
_SOURCE_MARKER_RE = re.compile(rf"^{re.escape(SOURCE_MARKER_PREFIX)}([0-9a-f]{{{SOURCE_ID_LEN}}})$")
DB_NAME = brand.DB_NAME  # The database file in the data root and in each stamp
SETTINGS_NAME = "config.yaml"  # The settings file in the data root and, without its secrets, in each stamp
OLD_VIDEO = "clips"  # reports/<this>: video saved before 2026-11-17 stays on disk and out of every backup
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# One backup at a time per data root (the nightly task, the start catch-up and the session-end backup). An OS
# byte lock (backpost.lock) on this file beside the database: the OS frees it when its holder dies, so a lock is
# never stale and the file is never deleted.
RUN_LOCK = "backpost-backup.lock"
CATCH_UP_AGE = timedelta(hours=24)  # At app start a newest good copy older than this (or none) gets one backup
# The task XML is written here (inside frozen.state_dir()) for `/Create /XML` and removed after the call.
TASK_XML_FILE = f"{TASK_NAME}.task.xml"
TASK_TIME_LIMIT = "PT1H"

_sink = None  # set_sink: a second writer for every line (the nightly run's engine log), None in the engine


def set_sink(writer) -> None:
    """Every _log line also goes to `writer(line)` (the full line with its "backup: " prefix); None stops it."""
    global _sink
    _sink = writer


def _log(line: str) -> None:
    text = f"backup: {line}"
    try:
        print(text, flush=True)
    except Exception:  # silent: no stdout (a task without a console); the sink below may still take the line
        pass
    sink = _sink
    if sink is not None:
        try:
            sink(text)
        except Exception:  # silent: the log sink itself failed: nowhere else to report
            pass


ONEDRIVE_VARS = ("OneDriveConsumer", "OneDrive")  # The variables OneDrive sets to its folder, in the order read


def _named_onedrive() -> list[Path]:
    """The folders the OneDrive variables name, in ONEDRIVE_VARS order; an empty, unset or relative variable is
    skipped (a relative one would be read against the working folder here and against the data folder by
    _abs_target)."""
    named = []
    for key in ONEDRIVE_VARS:
        value = (os.environ.get(key) or "").strip()
        if value and os.path.isabs(value):
            named.append(Path(value))
    return named


def _is_dir(path: Path) -> bool:
    try:
        return fsutil.is_dir(path)
    except OSError as exc:
        _log(f"folder check failed ({_err_tag(exc)})")
        return False


def _same_path(one, other) -> bool:
    return os.path.normcase(os.path.abspath(one)) == os.path.normcase(os.path.abspath(other))


def _inside(path, folder) -> bool:
    """True when `path` is `folder` or lies in it, by name: no link is followed and nothing needs to exist."""
    inner, outer = (Path(os.path.normcase(os.path.abspath(p))) for p in (path, folder))
    return inner.is_relative_to(outer)


def _old_places() -> list[Path]:
    """BackpostBackup in every OneDrive folder that a version before 0.2.9 could take without asking: the folders the
    OneDrive variables name, then <home>/OneDrive; each place once. Copies there are only read, unless the place is the
    folder in use."""
    places: list[Path] = []
    for folder in (*_named_onedrive(), Path.home() / "OneDrive"):
        place = folder / BACKUP_FOLDER
        if not any(_same_path(place, seen) for seen in places):
            places.append(place)
    return places


def _personal_place() -> Path | None:
    """BackpostBackup in the player's own OneDrive folder, for an install from before 0.2.9 that has backup on and no
    copy yet. Never a folder of a company: OneDrive names those "OneDrive - <company>", and only %OneDrive% can name
    one."""
    consumer = (os.environ.get("OneDriveConsumer") or "").strip()
    folders = [Path.home() / "OneDrive"]
    if consumer and os.path.isabs(consumer) and not Path(consumer).name.lower().startswith("onedrive - "):
        folders.append(Path(consumer))
    return next((folder / BACKUP_FOLDER for folder in folders if _is_dir(folder)), None)


def own_copies(folder: Path, owner: str | None) -> list[Path]:
    """The copies in `folder` that no mark gives to another PC or data folder than `owner` (source_id), oldest first.
    Metadata only: a cloud file is not downloaded. Empty when the folder cannot be read; never raises."""
    try:
        if not fsutil.is_dir(folder):
            return []
        return [stamp for stamp in _stamps(folder)
                if fsutil.is_file(stamp / DB_NAME) and not _belongs_to_other(stamp, owner)]
    except OSError as exc:
        _log(f"warning: a backup folder was not read ({_err_tag(exc)})")
        return []


def _configured(cfg) -> str:
    value = getattr(cfg, "backup_dir", None)
    return value.strip() if isinstance(value, str) else ""


def target_dir(cfg, root=None) -> Path | None:
    """The backup folder: the saved cfg.backup_dir as it is, else None. Backpost picks no folder by itself, with one
    exception: an install from before 0.2.9 could back up into OneDrive with no folder saved. Its settings file has no
    `backup` key, or `backup: true` with no folder (the first settings file has held `backup: false` since then). It
    keeps the old OneDrive place with the newest copy of this PC; with backup on and no copy yet, the personal OneDrive
    folder when there is one. `root` is the data root, which knows this PC's copies (source_id). Reads only: the app
    saves the folder that was found (found_settings); never raises."""
    configured = _configured(cfg)
    if configured:
        return Path(configured)
    switch = getattr(cfg, "backup", None)
    if switch is False:
        return None
    owner = source_id(root or ".", create=False)
    held = [(copies[-1].name, place) for place in _old_places() if (copies := own_copies(place, owner))]
    if held:
        return max(held, key=lambda item: item[0])[1]
    return _personal_place() if switch is True else None


def found_settings(cfg, root=None) -> dict:
    """What to save once for an install from before 0.2.9 that backs up (target_dir, enabled): the folder that was
    found and the switch, as config.yaml keys. Empty when both are saved, or when backup is off."""
    found = {}
    if enabled(cfg, root):
        if not _configured(cfg):
            found["backup_dir"] = str(_abs_target(cfg, root))
        if getattr(cfg, "backup", None) is not True:
            found["backup"] = True
    return found


def _read_dirs(cfg, root=None) -> list[Path]:
    """Folders to look for copies in: the backup folder first, then the old OneDrive places (read only)."""
    target = _abs_target(cfg, root)
    dirs = [] if target is None else [target]
    dirs += [place for place in _old_places() if target is None or not _same_path(place, target)]
    return dirs


def enabled(cfg, root=None) -> bool:
    """Is backup on? The saved switch decides, and on needs a folder (target_dir). With no saved switch (an install from
    before 0.2.9) it is on only while the folder holds a copy that this PC made: copies of another PC never turn it on.
    A relative backup_dir is read against `root` when given, else the working folder (_abs_target). Reads only; never
    raises (a fault reads as off)."""
    switch = getattr(cfg, "backup", None)
    if switch is False:
        return False
    try:
        target = _abs_target(cfg, root)
        if target is None:
            return False
        return switch is True or bool(own_copies(target, source_id(root or ".", create=False)))
    except Exception as exc:
        _log(f"warning: backup state not read, off: {type(exc).__name__}: {exc}")
        return False


def _abs_target(cfg, root=None) -> Path | None:
    """target_dir made absolute without following links, so _remove's absolute-path guard never refuses a relative
    backup_dir. A relative backup_dir is read against `root`, the database's folder (the data root), the same
    for enabled, run, catch_up and fullest_good; only a caller with no root (the engine, whose working folder is
    the data root) reads it against the working folder. None while no folder is chosen."""
    target = target_dir(cfg, root)
    if target is None:
        return None
    if root is not None and not target.is_absolute():
        target = Path(root) / target
    return Path(os.path.abspath(target))


# The line about the backup folder, on Setup's row and in Settings. Cloud and the same drive are facts about the place;
# no line says what a copy is worth there.
FOLDER_ANY = "Choose any folder: this PC, another drive, your network or a cloud folder."
FOLDER_NEEDED = f"Choose a folder. {brand.NAME} makes no copies until then."
FOLDER_GONE = f"This folder is not there now. {brand.NAME} makes no copies until it is back."
FOLDER_CLOUD = "A cloud service can copy this folder online."
FOLDER_SAME_DRIVE = "On the same drive as your matches."
FOLDER_PLAIN = f"{brand.NAME} writes nightly copies here."
FOLDER_REFUSED = f"Windows doesn't let {brand.NAME} save there. Choose another folder."
FOLDER_OWN = f"{brand.NAME} uses that folder itself. Choose another folder."


def folder_there(target: Path) -> bool:
    """A copy can be made in `target`: its drive and parent folder are there (run makes the folder itself)."""
    return _is_dir(target.parent)


def folder_line(target: Path | None, root: Path, switch=None) -> str:
    """What the player reads about the backup folder `target` beside the data folder `root`; with none (`target` None),
    what is missing, which depends on the saved `switch`. Only a folder that OneDrive itself names counts as cloud: no
    other service is looked for."""
    if target is None:
        return FOLDER_NEEDED if switch is True else FOLDER_ANY
    if not folder_there(target):
        return FOLDER_GONE
    if any(_inside(target, named) for named in _named_onedrive()):
        return FOLDER_CLOUD
    if _drive(target) == _drive(root):
        return FOLDER_SAME_DRIVE
    return FOLDER_PLAIN


def _drive(path) -> str:
    return os.path.splitdrive(os.path.abspath(path))[0].lower()


def holds_copies(folder: Path) -> bool:
    """True when `folder` itself holds a copy, of any PC. Metadata only; never raises."""
    try:
        return fsutil.is_dir(folder) and any(fsutil.is_file(stamp / DB_NAME) for stamp in _stamps(folder))
    except OSError as exc:
        _log(f"warning: a picked folder was not read ({_err_tag(exc)})")
        return False


def copies_folder(picked: Path) -> Path:
    """Where the copies go, or are, for the folder the player picked: BackpostBackup in it, so that copies never lie
    loose among other files; the picked folder itself when it has that name or already holds copies."""
    if picked.name.lower() == BACKUP_FOLDER.lower() or holds_copies(picked):
        return picked
    return picked / BACKUP_FOLDER


def _check_write(folder: Path, root: Path, *, make: bool, kind: str) -> tuple[bool, str]:
    """Refuse Backpost's own reports or program folders, optionally create `folder`, and write/delete a test file.
    Returns (was_created, refusal_message). After a refusal nothing that this call made stays."""
    program = Path(sys.executable).parent if getattr(sys, "frozen", False) else None
    if _inside(folder, Path(root) / "reports") or inside_install(folder) or (program and _inside(folder, program)):
        return False, FOLDER_OWN
    made, probe = False, folder / f".backpost-write-test-{secrets.token_hex(4)}"
    try:
        if not fsutil.is_dir(folder):
            if not make:
                return False, FOLDER_REFUSED
            folder.mkdir()
            made = True
        try:
            probe.write_bytes(b"test")
        finally:
            probe.unlink(missing_ok=True)
        return made, ""
    except OSError as exc:
        _log(f"warning: the picked {kind} folder was refused ({_err_tag(exc)})")
        if made:
            drop_empty_folder(folder)
        return False, FOLDER_REFUSED


def test_writable_folder(folder: Path, root: Path, *, kind: str = "folder") -> str:
    """Test that Backpost may save files in an existing `folder` (own-folder guard plus a temporary write test).
    Returns "" when writable, else the player-facing refusal sentence."""
    return _check_write(Path(folder), Path(root), make=False, kind=kind)[1]


def prepare_folder(picked: Path, root: Path) -> tuple[Path | None, bool, str]:
    """Make the backup folder for the player's pick (copies_folder) and test that a file can be written there: (the
    folder, was it made now, "") or (None, False, the refusal). A folder in the reports would be copied into each copy,
    and an update replaces the program folder: both are refused. After a refusal nothing that this call made stays."""
    folder = copies_folder(Path(picked))
    made, refusal = _check_write(folder, root, make=True, kind="backup")
    return (None, False, refusal) if refusal else (folder, made, "")


def drop_empty_folder(folder: Path) -> None:
    """Remove the folder that prepare_folder made for a pick that was not saved. rmdir: it never removes a file."""
    try:
        folder.rmdir()
    except OSError as exc:
        _log(f"warning: an empty backup folder stays ({_err_tag(exc)})")


def _copy_db(src: Path, dst: Path) -> None:
    """sqlite3 online backup: consistent under WAL, including rows not yet checkpointed.
    Opens the source read-only and closes without checkpointing so a damaged database and its -wal file stay untouched."""
    wal = src.with_name(src.name + "-wal")
    if src.is_file() and src.stat().st_size == 0 and wal.is_file() and wal.stat().st_size > 0:
        raise sqlite3.DatabaseError("database file is empty while a non-empty -wal file exists")
    source = sqlite3.connect(readonly_uri(src), uri=True, timeout=30.0)
    try:
        dest = sqlite3.connect(str(dst))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        db.close_unwritten(source)


def _copy_report(src: Path, dst: Path) -> OSError | None:
    """Copy one report file: None when done, else why `src` cannot be opened now (gone, or held by another program). A
    read that fails later and every fault of the backup folder raise: they mean a bad disk or a bad copy, not a
    report that changes."""
    try:
        source = open(src, "rb")
    except (FileNotFoundError, PermissionError) as exc:
        return exc
    with source:  # Open until the end: Windows then lets no one delete or replace the file under the copy
        with open(dst, "wb") as out:
            shutil.copyfileobj(source, out)
        shutil.copystat(src, dst)
    return None


def _copy_reports(src: Path, dst: Path) -> int:
    """Mirror <db parent>/reports into <stamp>/reports without the top-level OLD_VIDEO folder and the writer's temp
    files. The app writes reports while a backup runs: a file or a folder inside `src` that leaves during the copy or
    cannot be read is left out. A file that cannot be opened gets one more try after the others, then is left out with
    one line for all of them. The answer is how many files and folders were left out. Raises when `src` itself cannot be
    listed or `dst` cannot be written."""
    if not fsutil.is_dir(src):
        return 0
    again = []
    folders_out = 0

    def walk(folder: Path, into: Path) -> None:
        nonlocal folders_out
        try:
            with os.scandir(folder) as found:
                entries = list(found)
        except (FileNotFoundError, PermissionError) as exc:  # Windows refuses a folder that is being deleted
            if folder == src:
                raise
            _log(f"warning: a reports folder left or could not be read and is not in this copy ({_err_tag(exc)})")
            folders_out += 1
            return
        into.mkdir()
        for entry in entries:
            path, copy = Path(entry.path), into / entry.name
            if entry.is_dir():
                if folder != src or entry.name != OLD_VIDEO:
                    walk(path, copy)
            elif not fsutil.is_temp(entry.name) and _copy_report(path, copy) is not None:
                again.append((path, copy))

    walk(src, dst)
    left_out = [exc for exc in (_copy_report(path, copy) for path, copy in again) if exc is not None]
    if left_out:
        _log(f"warning: {len(left_out)} report files could not be read and are not in this copy "
             f"({_err_tag(left_out[0])})")
    return folders_out + len(left_out)


def _settings_text(path: Path) -> str | None:
    """The settings of the config.yaml at `path` for a copy: only the keys of config.COPIED, each with a value that
    passes its check, so no comment, unknown key or nested value carries a secret out; an empty mapping when no key
    passes. None when there is no file, or one that cannot be read or holds no mapping. No line quotes a value or the
    parser's message, which quotes the file."""
    import yaml

    from backpost import config
    try:
        if not fsutil.is_file(path):
            return None
        data = config._yaml_at(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _log(f"warning: {SETTINGS_NAME} not read ({type(exc).__name__}), this copy has no settings")
        return None
    if not isinstance(data, dict):
        _log(f"warning: {SETTINGS_NAME} holds no settings, this copy has none")
        return None
    kept = {}
    for key, value in data.items():
        if key in config.COPIED:
            try:
                config.COPIED[key](value)
            except config.ConfigError as exc:
                _log(f"warning: {SETTINGS_NAME}: {key} has no valid value and is not in this copy "
                     f"({type(exc).__name__})")
                continue
            kept[key] = value
    return (f"# {brand.NAME} settings from a backup. The sign-in and keys are not in this copy.\n"
            + yaml.safe_dump(kept, sort_keys=False, allow_unicode=True))


def _copy_settings(src: Path, dst: Path) -> None:
    """Write the settings at `src` without their secrets to `dst`. Settings that cannot be read never fail a backup."""
    text = _settings_text(src)
    if text is not None:
        dst.write_bytes(text.encode("utf-8"))


def _children(target: Path, pattern: re.Pattern) -> list[Path]:
    """Direct child folders of target whose whole name matches pattern (no links or junctions), oldest first."""
    found = []
    for child in target.iterdir():
        if not pattern.fullmatch(child.name) or child.parent != target:
            continue
        if child.is_symlink() or os.path.isjunction(child) or not child.is_dir():
            continue
        found.append(child)
    return sorted(found, key=lambda p: p.name)


def _stamps(target: Path) -> list[Path]:
    """Direct child folders of target named YYYYMMDD-HHMMSS (no links or junctions), oldest first."""
    return _children(target, STAMP_RE)


def _rm_readonly(function, path, excinfo) -> None:
    """Rmtree onexc handler. Only a PermissionError from os.unlink or os.rmdir (OneDrive marks synced
    items read-only) clears the read-only bit and retries once; anything else, or a second failure, raises."""
    if isinstance(excinfo, PermissionError) and function in (os.unlink, os.rmdir):
        os.chmod(path, stat.S_IWRITE)
        function(path)
        return
    raise excinfo


def source_id(root: Path, *, create: bool = True) -> str | None:
    """Stable 12-hex identifier for the data root `root`, used to tag this PC's copies in a shared backup folder so two
    PCs never delete each other's copies. Stored in `<root>/SOURCE_FILE`. Returns None if missing and `create` is False
    or if reading/writing fails; never raises."""
    path = Path(root) / SOURCE_FILE
    try:
        if fsutil.is_file(path) and not path.is_symlink():
            text = path.read_text(encoding="utf-8").strip().lower()
            if _SOURCE_ID_RE.fullmatch(text):
                return text
        if not create or not fsutil.is_dir(root):
            return None
        token = secrets.token_hex(SOURCE_ID_LEN // 2)
        fsutil.publish_text(path, token + "\n")
        return token
    except OSError as exc:
        _log(f"warning: backup source id not read ({_err_tag(exc)})")
        return None


def source_marker(folder: Path, owner: str) -> Path:
    """Zero-byte marker file tying `folder` to `owner` (metadata-only so cloud files stay cloud-only)."""
    return folder / f"{SOURCE_MARKER_PREFIX}{owner}"


def _copy_source(folder: Path) -> str | None:
    """The 12-hex source id from `folder`'s zero-byte source marker, None for a legacy copy (no marker), or
    UNKNOWN_SOURCE: the folder cannot be read, or its markers are broken or more than one. Metadata-only (iterdir +
    lstat); never opens a file. Never raises."""
    found = None
    try:
        for child in folder.iterdir():
            match = _SOURCE_MARKER_RE.fullmatch(child.name)
            if not match:
                continue
            info = child.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != 0 or info.st_nlink != 1 or found is not None:
                return UNKNOWN_SOURCE
            found = match.group(1)
    except OSError as exc:
        _log(f"source tag not read ({_err_tag(exc)})")
        return UNKNOWN_SOURCE
    return found


def _belongs_to_other(folder: Path, owner: str | None) -> bool:
    """True when `folder` is tagged and not by `owner` (any tagged copy while this PC has no id), and when its owner is
    unknown, so that cleanup leaves it."""
    copy_owner = _copy_source(folder)
    if copy_owner is None:
        return False
    return copy_owner == UNKNOWN_SOURCE or not owner or copy_owner != owner


def _managed(folder: Path) -> bool:
    """After the name and path guards, accept a marked backup or an exact legacy layout. Check metadata
    only: reading a cloud placeholder could download it. Unexpected siblings can mean a repurposed folder."""
    marker = db.backup_marker(folder)
    pre_schema = folder.name.startswith(db.SCHEMA_BACKUP_PREFIX)
    marked = database = reports = settings = source = False
    try:
        for child in folder.iterdir():
            if child.name == marker.name:
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != 0 or info.st_nlink != 1:
                    return False
                marked = True
            elif _SOURCE_MARKER_RE.fullmatch(child.name):
                info = child.lstat()
                if source or not stat.S_ISREG(info.st_mode) or info.st_size != 0 or info.st_nlink != 1:
                    return False
                source = True
            elif child.name == DB_NAME:
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return False
                database = info.st_size > 0
            elif child.name == "reports" and not pre_schema:
                if not stat.S_ISDIR(child.lstat().st_mode) or os.path.isjunction(child):
                    return False
                reports = True
            elif child.name == SETTINGS_NAME and not pre_schema:
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return False
                settings = True
            else:
                return False
        # Only a marker identifies an incomplete copy or a .part. Legacy regular copies need both entries.
        if marked:
            return True
        if not database or settings or source:  # No version wrote settings or source into an unmarked copy
            return False
        return pre_schema or (reports and _parse_stamp(folder.name) is not None)
    except OSError as exc:
        _log(f"cleanup: ignoring unreadable folder {folder.name} ({_err_tag(exc)})")
        return False


def _remove(target: Path, folder: Path, verb: str) -> bool:
    """Delete a regular backup or part only if its path and ownership still match after the scan.
    Log `<verb> <path>` before deletion. Never raise. Return True when the folder is gone."""
    try:
        target, folder = Path(target), Path(folder)
        reason = None
        if not str(target).strip() or not target.is_absolute():
            reason = "the backup folder is not an absolute path"  # an empty or relative target
        elif not target.is_dir():
            reason = "the backup folder does not exist"
        elif folder == target:
            reason = "it is the backup folder itself"
        elif folder.parent != target or folder != target / folder.name:
            reason = "it is not directly inside the backup folder"
        elif not REMOVABLE_RE.fullmatch(folder.name):
            reason = "its name is not a stamp or a stamp.part"  # a name that only starts like a stamp
        elif folder.is_symlink() or os.path.isjunction(folder):
            reason = "it is a link or a junction"
        elif not folder.is_dir():
            reason = "it is not a folder"
        elif not _managed(folder):
            reason = "not a managed backup"
        if reason is not None:
            _log(f"{verb} refused {folder}: {reason}")
            return False
        _log(f"{verb} {folder}")
        shutil.rmtree(folder, onexc=_rm_readonly)
        return True
    except Exception as exc:
        _log(f"{verb} failed {folder}: {type(exc).__name__}: {exc}")
        return False


def _older_than_stale(name: str, now: datetime) -> bool:
    """True when the stamp in a folder name (`<stamp>` or `<stamp>.part`) is more than STALE older than `now`.
    The age comes from the name, never from file times. A name that is no date is never stale."""
    try:
        when = datetime.strptime(name[:15], STAMP_FORMAT)
    except ValueError as exc:
        _log(f"left alone {name}: {exc}")
        return False
    return now - when > STALE


def _remove_stale_parts(target: Path, now: datetime, *, owner: str | None = None) -> None:
    """A recent part can belong to a running backup. An unmarked part or one from another PC stays."""
    for part in _children(target, PART_RE):
        if _older_than_stale(part.name, now) and _managed(part) and not _belongs_to_other(part, owner):
            _remove(target, part, "remove")


FUTURE = timedelta(days=1)  # A stamp dated more than this after now was written under a wrong clock


def _future(name: str, now: datetime) -> bool:
    """True when the stamp in a folder name is dated more than FUTURE after `now` (a clock that was set
    ahead). Such a copy does not count toward KEEP, is never pruned automatically, is not used for the catch-up age
    and is offered after a real copy that holds as much. The stamp format sorts as text, so the name is compared as
    text."""
    return bool(STAMP_RE.fullmatch(name[:15])) and name[:15] > (now + FUTURE).strftime(STAMP_FORMAT)


# What a copy is compared by, in the order of _history. Nothing deletes a row of `matches` or `games`, so an older copy
# of one database holds no more of them than a newer copy. Distinct matches can drop at any start that reads the GUID of
# a legacy game (backfill.backfill_game_keys) and so joins it to a match counted beside it: the older copies then stay
# until the count reaches theirs. A new database reads its matches back from the replays, but no Journal: without the
# entries here, the matches alone would let the last copy with the Journal go. A count of entries drops only when the
# player clears one: the older copies then stay until as many are saved again. `replays` is left out: its rows are
# deleted in normal use, so a count of them would keep old copies for good.
HISTORY = ("matches", "games", "distinct matches", "Journal entries")


def count_matches(con: sqlite3.Connection) -> tuple[int, int, int]:
    """The first three counts of HISTORY on `con` (0 for a table an old schema lacks). Rows with one GUID are one
    distinct match: a live match, its replay game and a second game row of that replay. A game that a match names by
    game_id is that match too, and any other row with no GUID is its own match."""
    columns = {table: {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
               for table in ("matches", "games")}

    def count(rows: str) -> int:
        return int(con.execute(f"SELECT COUNT(*) FROM {rows}").fetchone()[0])

    matches, games = (count(table) if columns[table] else 0 for table in ("matches", "games"))
    keys = []
    for table in (name for name, names in columns.items() if names):
        guid = "NULLIF(REPLACE(UPPER(match_guid), '-', ''), '')" if "match_guid" in columns[table] else "NULL"
        keys.append(f"SELECT COALESCE({guid}, '{table} ' || rowid) FROM {table}")
    if games and "game_id" in columns["matches"]:
        keys[-1] += " WHERE rowid NOT IN (SELECT game_id FROM matches WHERE game_id IS NOT NULL)"
    return matches, games, count(f"({' UNION '.join(keys)})") if keys else 0


def _history(stamp: Path) -> tuple[int, int, int, int] | None:
    """The counts of HISTORY in the finished copy in `stamp`. None when the database is missing, empty (sqlite reads 0
    bytes as a good database with no tables) or a count fails (damage in a page the count reads, a cloud file while
    offline); damage elsewhere in the file shows only in db.quick_check. Reading a cloud-only file downloads it. Creates
    nothing."""
    try:
        if (stamp / DB_NAME).stat().st_size == 0:
            _log(f"warning: the database of {stamp.name} is empty")
            return None
        con = sqlite3.connect(readonly_uri(stamp / DB_NAME, immutable=True), uri=True, timeout=30.0)
        try:
            return *count_matches(con), journal.saved_entries(con)
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        _log(f"warning: rows of {stamp.name} not read: {type(exc).__name__}: {exc}")
        return None


def _removable(due: list[Path], saved: Path) -> list[Path]:
    """The copies among `due` (those that _kept does not hold) that cleanup may delete once `saved` is written. A copy
    with more than `saved` in any count of HISTORY can be the only copy of another database (a new install, a second PC
    on the same folder), and one whose rows cannot be counted can be too: both stay, one line each. Opens only `saved`
    and `due`, so the copies that stay for their age remain cloud-only files."""
    if not due:
        return []
    new = _history(saved)
    if new is None:
        _log(f"kept {len(due)} older copies: {saved.name} cannot be compared with them")
        return []
    removable = []
    for stamp in due:
        old = _history(stamp)
        if old is None:
            _log(f"kept {stamp.name}: it cannot be read")
        elif any(held > got for held, got in zip(old, new)):
            _log(f"kept {stamp.name}: it holds more than {saved.name} "
                 f"({', '.join(f'{name} {held} and {got}' for name, held, got in zip(HISTORY, old, new))})")
        else:
            removable.append(stamp)
    return removable


def _kept(complete: list[Path], now: datetime, keep: int = KEEP) -> list[Path]:
    """The copies of `complete` (oldest first) that cleanup holds, so that one evening of closes never leaves copies of
    that evening only: the newest, one at least a DAY old and one at least a WEEK old, as soon as there are such
    copies. While none is a week old, the oldest stays to become it. When the day-old copy becomes a week old, the
    next day-old one is still younger than a day: until it is that old, it stays beside both, as copy `keep` + 1.
    The newest others fill free places. The age comes from the name, which sorts as text."""
    if not complete:
        return []
    week, day = ([stamp for stamp in complete if stamp.name <= (now - age).strftime(STAMP_FORMAT)]
                 for age in (WEEK, DAY))
    newer = [stamp for stamp in complete if stamp not in week] if week else complete[1:]
    day_old = [stamp for stamp in newer if stamp in day]
    if not week:
        older = [complete[0], *(day_old[-1:] or newer[:1])]
    elif day_old:
        older = [week[-1], day_old[0]]  # The oldest of them: it is the first to become a week old
    else:
        older = [*week[-2:], *newer[:1]]
    held = list(dict.fromkeys([complete[-1], *older]))
    others = [stamp for stamp in reversed(complete) if stamp not in held]
    return held + others[:max(0, keep - len(held))]


def _prune(target: Path, saved: Path, keep: int = KEEP, *, now: datetime | None = None) -> None:
    """Among managed copies of this PC (and legacy untagged copies) only, remove incomplete stamps (no database, or an
    empty one) older than STALE and keep the complete stamps that _kept picks and every other one that _removable holds
    back from `saved`, the copy just written. Copies tagged by another PC are never counted or removed. `saved` itself
    always stays: after the clock went back, copies dated less than FUTURE ahead can push it past `keep`. Ignore future
    stamps. Recheck ownership in _remove before deletion."""
    if not str(target).strip() or not fsutil.is_dir(target):
        return
    now = now or datetime.now()
    owner = _copy_source(saved)
    complete, future = [], 0
    for stamp in _stamps(target):
        if not _managed(stamp):
            continue
        if _belongs_to_other(stamp, owner):
            continue
        if _future(stamp.name, now):
            future += 1
        elif fsutil.is_file(stamp / DB_NAME) and (stamp / DB_NAME).stat().st_size > 0:
            complete.append(stamp)
        elif _older_than_stale(stamp.name, now):
            _remove(target, stamp, "prune")
    if future:
        _log(f"{future} copies dated more than 1 day after now (a clock set ahead) are kept and not counted")
    held = {saved, *_kept(complete, now, keep)}
    due = [stamp for stamp in complete if stamp not in held]
    for old in _removable(due, saved):
        _remove(target, old, "prune")


def _parse_stamp(text: str) -> datetime | None:
    """Parse YYYYMMDD-HHMMSS into a datetime; None when the format or calendar date/time is invalid."""
    if not text.isascii() or not STAMP_RE.fullmatch(text):
        return None
    y, mo, d = int(text[0:4]), int(text[4:6]), int(text[6:8])
    h, mi, s = int(text[9:11]), int(text[11:13]), int(text[13:15])
    if not (1 <= y <= 9999 and 1 <= mo <= 12
            and 1 <= d <= calendar.monthrange(y, mo)[1]
            and 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59):
        return None
    return datetime(y, mo, d, h, mi, s)


def _parse_pre_schema(name: str) -> tuple[datetime, int] | None:
    """Parse a pre-schema copy folder name (db.SCHEMA_BACKUP_RE) into (timestamp, suffix).
    No suffix is 1; -2..-9 are 2..9. None when the name does not match or the timestamp does not parse."""
    match = db.SCHEMA_BACKUP_RE.fullmatch(name)
    if match is None:
        return None
    when = _parse_stamp(match.group(1))
    if when is None:
        return None
    suffix = int(match.group(2)) if match.group(2) is not None else 1
    return when, suffix


def _remove_pre_schema(target: Path, folder: Path) -> bool:
    """The one place that deletes an old pre-schema copy folder. Same guards as _remove, against
    db.SCHEMA_BACKUP_RE (and a parsable timestamp) instead of REMOVABLE_RE, and also refuses when
    the backup folder itself is a link or junction or either path contains `..`. Never opens or reads
    any file inside the folder; never raises. True when the folder is gone."""
    try:
        target, folder = Path(target), Path(folder)
        reason = None
        if not str(target).strip() or not target.is_absolute():
            reason = "the backup folder is not an absolute path"
        elif ".." in target.parts or ".." in folder.parts:
            reason = "the path contains .."
        elif target.is_symlink() or os.path.isjunction(target):
            reason = "the backup folder is a link or a junction"
        elif not target.is_dir():
            reason = "the backup folder does not exist"
        elif folder == target:
            reason = "it is the backup folder itself"
        elif folder.parent != target or folder != target / folder.name:
            reason = "it is not directly inside the backup folder"
        elif _parse_pre_schema(folder.name) is None:
            reason = "its name is not a pre-schema copy"
        elif folder.is_symlink() or os.path.isjunction(folder):
            reason = "it is a link or a junction"
        elif not folder.is_dir():
            reason = "it is not a folder"
        elif not _managed(folder):
            reason = "not a managed backup"
        if reason is not None:
            _log(f"pre-schema remove refused {folder}: {reason}")
            return False
        shutil.rmtree(folder, onexc=_rm_readonly)
        return True
    except Exception as exc:
        _log(f"pre-schema remove failed {folder}: {type(exc).__name__}: {exc}")
        return False


def _prune_pre_schema(target: Path, stamp: Path, keep: int = KEEP_PRE_SCHEMA) -> int:
    """After the nightly backup saved and checked `stamp`, consider only managed pre-schema copies in `target`.
    Keep the `keep` newest complete copies (ordered by parsed timestamp, then suffix) and remove each older one whose
    name timestamp is earlier than `stamp`'s and that _removable does not hold back. Only those older ones are opened:
    whether a copy is complete comes from metadata, so the kept ones stay cloud-only files. An empty or broken copy
    folder (no non-empty database file) never counts toward the kept copies and is removed when earlier than
    `stamp`'s. Skips under playback or the replica sandbox, or when `target` is a link or junction. One line naming
    the count when copies are removed. Never raises."""
    try:
        from backpost import playback
        if playback.active() or os.environ.get("BACKPOST_REPLICA") == "1":
            return 0
        target, stamp = Path(target), Path(stamp)
        if (not str(target).strip() or not target.is_absolute() or ".." in target.parts
                or target.is_symlink() or os.path.isjunction(target) or not target.is_dir()):
            return 0
        if stamp.parent != target:
            return 0
        stamp_time = _parse_stamp(stamp.name)
        if stamp_time is None:
            return 0
        owner = _copy_source(stamp)
        complete, incomplete = [], []
        for child in target.iterdir():
            if child.parent != target or child.is_symlink() or os.path.isjunction(child) or not child.is_dir():
                continue
            parsed = _parse_pre_schema(child.name)
            if parsed is None or not _managed(child) or _belongs_to_other(child, owner):
                continue
            db_file = child / DB_NAME
            try:
                is_complete = not db_file.is_symlink() and fsutil.is_file(db_file) and db_file.stat().st_size > 0
            except OSError as exc:
                _log(f"pre-schema cleanup: ignoring unreadable copy {child.name}: {exc}")
                continue
            entry = (parsed[0], parsed[1], child.name, child)
            (complete if is_complete else incomplete).append(entry)
        complete.sort(key=lambda item: (item[0], item[1], item[2]))
        incomplete.sort(key=lambda item: (item[0], item[1], item[2]))
        broken = [folder for when, _suffix, _name, folder in incomplete if when < stamp_time]
        due = [folder for when, _suffix, _name, folder in complete[:max(0, len(complete) - keep)] if when < stamp_time]
        removed = 0
        for folder in broken + _removable(due, stamp):
            if _remove_pre_schema(target, folder):
                removed += 1
        if removed:
            noun = "copy" if removed == 1 else "copies"
            _log(f"removed {removed} old pre-schema {noun}")
        return removed
    except Exception as exc:
        _log(f"pre-schema cleanup failed: {type(exc).__name__}: {exc}")
        return 0


def _size_now(path: Path) -> int:
    """The size of a file that can leave or be locked at any moment (a -wal file, a report being replaced): 0 when it
    cannot be read. The copy itself then says what is left out."""
    try:
        return path.stat().st_size
    except (FileNotFoundError, PermissionError) as exc:
        _log(f"a file was not counted for the space ({_err_tag(exc)})")
        return 0


def _source_bytes(src_db: Path) -> int:
    """Design 6: bytes one backup copies: the database file, its -wal file and the reports tree without the
    top-level OLD_VIDEO folder and the writer's temp files. The settings file is too small to count."""
    total = src_db.stat().st_size
    wal = Path(str(src_db) + "-wal")
    if wal.is_file():
        total += _size_now(wal)
    reports = src_db.parent / "reports"
    if reports.is_dir():
        for folder, folders, files in os.walk(reports):
            if Path(folder) == reports and OLD_VIDEO in folders:
                folders.remove(OLD_VIDEO)
            total += sum(_size_now(Path(folder) / name) for name in files if not fsutil.is_temp(name))
    return total


def fullest_good(cfg, *, root=None, now: datetime | None = None) -> Path | None:
    """The stamp folder to restore from: of the copies whose database passes db.quick_check (immutable: a finished copy
    has no writer, and the check leaves no -wal or -shm in it), the one with the most distinct matches (_history), then
    the one with the most Journal entries: the replays can give a match row back, nothing gives an entry back. Then the
    one with the most rows for its matches: a live match that also has its replay game holds more. Among equals a stamp
    dated in the future (_future) comes last, then the newest wins. Looks in the backup folder, and for this PC's
    copies in the old OneDrive places (_old_places). None without a good stamp. A relative backup_dir is read against
    `root` (_abs_target). Reads every copy; creates and deletes nothing; never raises."""
    try:
        now = now or datetime.now()
        ranked = []
        target, owner = _abs_target(cfg, root), source_id(root or ".", create=False)
        for scan_dir in _read_dirs(cfg, root):
            if scan_dir == target:
                stamps = _stamps(scan_dir) if scan_dir.is_dir() else []
            else:
                stamps = own_copies(scan_dir, owner)
            for stamp in stamps:
                held = _history(stamp)
                if held is not None:
                    matches, games, distinct, entries = held
                    ranked.append((distinct, entries, matches + games, not _future(stamp.name, now), stamp.name, stamp))
        for *_, stamp in sorted(ranked, key=lambda item: item[:-1], reverse=True):
            if db.quick_check(stamp / DB_NAME, immutable=True) is None:
                return stamp
    except Exception as exc:
        _log(f"warning: backup search failed {type(exc).__name__}: {exc}")
    return None


def run(cfg, db_path, *, now: datetime | None = None, prune_pre_schema: bool = False) -> Path | None:
    """One backup (atomic): copy the database, reports/ (no OLD_VIDEO) and the settings into <target>/<stamp>.part,
    check the copied database, rename to <target>/<YYYYMMDD-HHMMSS>, then clean up the older stamps (_prune). With
    `prune_pre_schema=True` (the nightly command only), cleans up older pre-schema copies too (_prune_pre_schema)
    once a stamp is saved, under the same RUN_LOCK. Returns the stamp folder, or None (one warning line) when
    the target's parent is missing, space is short, another backup of the same database runs (RUN_LOCK) or a
    step fails; a failed run only removes its own marked .part folder."""
    handle = None
    try:
        from backpost import lock
        src_db = Path(db_path).resolve()
        if fsutil.is_dir(src_db.parent):
            handle = lock.acquire(src_db.parent / RUN_LOCK)
            if handle is None:
                _log("warning: skipped, another backup is running")
                return None
    except Exception as exc:
        _log(f"warning: failed {type(exc).__name__}: {exc}")
        return None
    try:
        stamp = _run(cfg, db_path, now)
        if prune_pre_schema and stamp is not None:
            _prune_pre_schema(stamp.parent, stamp)
        return stamp
    finally:
        if handle is not None:
            try:
                lock.release(handle)
            except Exception as exc:  # the OS frees the lock at exit; the line names the fault
                _log(f"warning: lock release failed {type(exc).__name__}: {exc}")


def _run(cfg, db_path, now: datetime | None) -> Path | None:
    """run's body, under RUN_LOCK."""
    target, part = None, None  # part is set only once this run has created the folder itself
    try:
        src_db = Path(db_path).resolve()
        target = _abs_target(cfg, src_db.parent)  # A relative backup_dir is read against the data root
        if target is None:
            _log("warning: skipped, no backup folder is chosen")
            return None
        if not fsutil.is_dir(target.parent):
            _log("warning: skipped, the backup folder does not exist")
            return None
        if not fsutil.is_file(src_db):
            _log(f"warning: skipped, database {src_db} not found")
            return None
        from backpost import frozen
        missing = frozen.missing_root()
        if missing is not None:  # Never a copy of the default folder while the chosen one is away
            _log(f"warning: skipped, the data folder {missing} in settings.json was not found")
            return None
        target.mkdir(exist_ok=True)
        when = now or datetime.now()
        owner = source_id(src_db.parent, create=True)
        _remove_stale_parts(target, when, owner=owner)
        need = 2 * _source_bytes(src_db)
        free = shutil.disk_usage(target).free
        if free < need:
            _log(f"warning: skipped, {free / MB:.1f} MB free, {need / MB:.1f} MB needed")
            return None
        # Two PCs that share the folder both start at TASK_TIME. A second that the other PC took, with a finished copy
        # or with the .part it still writes, is left to it: this PC takes the next one.
        for _ in range(10):
            stamp = target / when.strftime(STAMP_FORMAT)
            work = target / (stamp.name + ".part")
            if os.path.lexists(stamp):
                if not _belongs_to_other(stamp, owner):
                    _log(f"warning: skipped, {stamp} exists")
                    return None
            else:
                try:
                    work.mkdir()
                    break
                except FileExistsError as exc:
                    _log(f"{work.name} is taken, the next second is tried ({_err_tag(exc)})")
            when += timedelta(seconds=1)
        else:
            _log(f"warning: skipped, no free name up to {stamp}")
            return None
        db.backup_marker(work).touch(exist_ok=False)
        if owner:
            source_marker(work, owner).touch(exist_ok=False)
        part = work
        _copy_db(src_db, part / DB_NAME)
        _copy_reports(src_db.parent / "reports", part / "reports")
        _copy_settings(src_db.parent / SETTINGS_NAME, part / SETTINGS_NAME)
        damage = db.quick_check(part / DB_NAME, immutable=True)
        if damage is not None:
            _remove(target, part, "remove")
            _log(f"warning: failed, the copied database did not pass its check: {damage}")
            return None
        part.rename(stamp)
        part = None
        _log(f"saved {stamp}")
    except Exception as exc:
        if part is not None:
            _remove(target, part, "remove")
        _log(f"warning: failed {type(exc).__name__}: {exc}")
        return None
    try:
        _prune(target, stamp, now=when)
    except Exception as exc:
        _log(f"prune failed: {type(exc).__name__}: {exc}")
    return stamp


def catch_up(cfg, db_path, *, now: datetime | None = None) -> Path | None:
    """At app start in the background: one backup (run) when the backup folder's parent exists and the newest
    stamp copy is more than CATCH_UP_AGE old or there is none. The copy's age comes from its stamp name first, so a
    fresh backup does not trigger a full db.quick_check. Returns run's stamp, or None (nothing run, or run failed).
    Never raises."""
    try:
        when = now or datetime.now()
        root = Path(db_path).resolve().parent
        target = _abs_target(cfg, root)
        if target is None:
            _log("catch-up off: no backup folder is chosen")
            return None
        if not fsutil.is_dir(target.parent):
            _log("catch-up off: the backup folder does not exist")
            return None
        newest, newest_at = None, None
        owner = source_id(root, create=False)
        if fsutil.is_dir(target):
            for stamp in reversed(_stamps(target)):
                if _belongs_to_other(stamp, owner):
                    continue
                try:
                    stamp_at = datetime.strptime(stamp.name, STAMP_FORMAT)
                except ValueError as exc:
                    _log(f"catch-up: ignoring unreadable stamp {stamp.name}: {exc}")
                    continue
                if _future(stamp.name, when):
                    _log(f"catch-up: ignoring future stamp {stamp.name}")
                    continue
                copy = stamp / DB_NAME
                try:
                    ready = fsutil.is_file(copy) and copy.stat().st_size > 0
                except OSError as exc:
                    _log(f"catch-up: ignoring unreadable copy {stamp.name}: {exc}")
                    continue
                if ready:
                    newest, newest_at = stamp, stamp_at
                    break
        if newest is None:
            _log("catch-up, no good copy yet")
        else:
            age = when - newest_at
            if age <= CATCH_UP_AGE:
                return None
            _log(f"catch-up, newest copy is {age.total_seconds() / 3600:.0f} h old")
        return run(cfg, db_path, now=when)
    except Exception as exc:
        _log(f"catch-up failed: {type(exc).__name__}: {exc}")
        return None


# The replica's fake Task Scheduler. Read only under BACKPOST_REPLICA=1 (tools/replica.py launch.cmd sets both):
# the absolute path of a program that answers like schtasks (tools/replica_schtasks.py behind a .cmd in the
# sandbox). A normal install never reads it, so no environment variable can aim an install at another program.
SCHTASKS_HOOK = "BACKPOST_SCHTASKS"


def _is_replica() -> bool:
    return os.environ.get("BACKPOST_REPLICA") == "1"


def schtasks_program() -> str | None:
    """The replica Task Scheduler hook: under BACKPOST_REPLICA=1 the SCHTASKS_HOOK value when it is an absolute path
    to an existing file, else None. Outside the replica returns None because normal installs use in-process COM
    (backpost/wincom.py) and never run schtasks.exe."""
    if not _is_replica():
        return None
    hook = (os.environ.get(SCHTASKS_HOOK) or "").strip()
    return hook if hook and os.path.isabs(hook) and os.path.isfile(hook) else None


def task_exe(engine_exe) -> Path:
    """The program the nightly task runs: brand.APP_EXE beside `engine_exe` (the windowed exe, so no console window
    opens at 03:00 or at a missed run's late start), or `engine_exe` itself when no such file is there (a copy
    without it). Never a path that does not exist."""
    engine_exe = Path(engine_exe)
    app_exe = engine_exe.with_name(brand.APP_EXE)
    return app_exe if os.path.isfile(app_exe) else engine_exe


def task_xml(exe) -> str:
    """The nightly task as Task Scheduler XML: daily at TASK_TIME; a missed run starts when the PC is next on
    (StartWhenAvailable); runs on battery; never wakes the PC; one instance; at most 1 hour; the
    current user's interactive token, least privilege. The command is `"<exe>"`, XML-escaped; argument backup."""
    import html
    command = html.escape(f'"{exe}"', quote=False)
    return ('<?xml version="1.0" encoding="UTF-16"?>\n'
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
            '  <RegistrationInfo>\n'
            f'    <Description>{brand.NAME} nightly backup</Description>\n'
            '  </RegistrationInfo>\n'
            '  <Triggers>\n'
            '    <CalendarTrigger>\n'
            f'      <StartBoundary>2026-01-01T{TASK_TIME}:00</StartBoundary>\n'
            '      <Enabled>true</Enabled>\n'
            '      <ScheduleByDay>\n'
            '        <DaysInterval>1</DaysInterval>\n'
            '      </ScheduleByDay>\n'
            '    </CalendarTrigger>\n'
            '  </Triggers>\n'
            '  <Principals>\n'
            '    <Principal id="Author">\n'
            '      <LogonType>InteractiveToken</LogonType>\n'
            '      <RunLevel>LeastPrivilege</RunLevel>\n'
            '    </Principal>\n'
            '  </Principals>\n'
            '  <Settings>\n'
            '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
            '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
            '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
            '    <AllowHardTerminate>true</AllowHardTerminate>\n'
            '    <StartWhenAvailable>true</StartWhenAvailable>\n'
            '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n'
            '    <IdleSettings>\n'
            '      <StopOnIdleEnd>false</StopOnIdleEnd>\n'
            '      <RestartOnIdle>false</RestartOnIdle>\n'
            '    </IdleSettings>\n'
            '    <AllowStartOnDemand>true</AllowStartOnDemand>\n'
            '    <Enabled>true</Enabled>\n'
            '    <Hidden>false</Hidden>\n'
            '    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n'
            '    <WakeToRun>false</WakeToRun>\n'
            f'    <ExecutionTimeLimit>{TASK_TIME_LIMIT}</ExecutionTimeLimit>\n'
            '    <Priority>7</Priority>\n'
            '  </Settings>\n'
            '  <Actions Context="Author">\n'
            '    <Exec>\n'
            f'      <Command>{command}</Command>\n'
            '      <Arguments>backup</Arguments>\n'
            '    </Exec>\n'
            '  </Actions>\n'
            '</Task>\n')


def _account_tag(account: str | None = None) -> str:
    """Short deterministic hex tag for the Windows account SID (12 chars), or '' when unavailable. Never exposes a raw
    SID in task names, XML filenames, or logs."""
    sid = (_account_id() if account is None else account).strip()
    if not sid:
        return ""
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:TASK_TAG_LEN]


def task_name(account: str | None = None) -> str:
    """The Task Scheduler name for this Windows user: `<TASK_NAME>-<12hex>` when the Windows account SID is known, else
    the legacy `TASK_NAME`. Two Windows users on one PC each get their own task name."""
    tag = _account_tag(account)
    return f"{TASK_NAME}-{tag}" if tag else TASK_NAME


def _task_xml_path(folder, name: str = TASK_NAME) -> Path | None:
    """<folder>/<name>.task.xml when `folder` is a non-empty absolute path and `name` passes _named, else None."""
    folder = Path(folder) if folder is not None and str(folder).strip() else None
    if folder is None or not folder.is_absolute():
        _log(f"task XML not written: the state folder {folder} is not an absolute path")
        return None
    if not _named(name):
        _log(f"task XML not written: {name!r} is not a valid task name")
        return None
    return folder / f"{name}.task.xml"


def _remove_task_xml(folder, path, name: str = TASK_NAME) -> None:
    """The one delete of the task code. Removes `path` only when `folder` is absolute, `path` is exactly
    <folder>/<name>.task.xml (with `_named(name)`) and a plain file (no link). Never raises."""
    try:
        folder, path = Path(folder), Path(path)
        xml_name = f"{name}.task.xml"
        if (not folder.is_absolute() or not _named(name) or path != folder / xml_name or path.parent != folder
                or path.name != xml_name or path.is_symlink() or not path.is_file()):
            if os.path.lexists(path):
                _log(f"task XML left alone: {path} is not {folder / xml_name} as a plain file")
            return
        os.remove(path)
    except Exception as exc:
        _log(f"task XML not removed {path}: {type(exc).__name__}: {exc}")


def _create(argv: list[str]):
    """One schtasks /Create: None on success, else the reason. Never raises."""
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=30, creationflags=NO_WINDOW)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return f"schtasks exit {proc.returncode}: {_decode(proc.stderr or proc.stdout or b'').strip()}"
    return None


def register_task(exe: Path, *, state_dir=None, name: str | None = None) -> bool:
    """Create or replace the daily 03:00 task that runs `<exe> backup` (task_exe) under `name` (default: per-user
    task_name()). On normal installs uses in-process Task Scheduler COM (wincom.register_task_xml: no temp XML file,
    no schtasks.exe). Under BACKPOST_REPLICA=1 routes only through SCHTASKS_HOOK so replicas never touch real Task
    Scheduler. False on failure; never raises."""
    tn = task_name() if name is None else name
    if not _named(tn):
        _log(f"task not registered: {tn!r} is not a valid task name")
        return False
    if not _is_replica():
        try:
            wincom.register_task_xml(tn, task_xml(exe))
        except Exception as exc:
            _log(f"task not registered: {type(exc).__name__}: {exc}")
            return False
        return True
    program = schtasks_program()
    if program is None:
        _log(f"task not registered: replica sandbox without {SCHTASKS_HOOK}")
        return False
    why = "no task XML"
    try:
        if state_dir is None:
            from backpost import frozen
            state_dir = frozen.state_dir()
        path = _task_xml_path(state_dir, tn)
        if path is not None:
            try:
                Path(state_dir).mkdir(parents=True, exist_ok=True)
                path.write_bytes(task_xml(exe).encode("utf-16"))  # BOM first
                why = _create([program, "/Create", "/F", "/TN", tn, "/XML", str(path)])
            finally:
                _remove_task_xml(state_dir, path, tn)
    except Exception as exc:
        why = f"{type(exc).__name__}: {exc}"
    if why is None:
        return True
    _log(f"task XML refused ({why}); registering without catch-up settings")
    why = _create([program, "/Create", "/F", "/SC", "DAILY", "/ST", TASK_TIME, "/TN", tn,
                   "/TR", f'"{exe}" backup'])
    if why is not None:
        _log(f"task not registered: {why}")
        return False
    return True


def _schtasks(*args: str, timeout: float = 30):
    """One `schtasks <args>` run, output as bytes: (exit code, stdout bytes), or (None, b"") when it cannot run.
    Never raises."""
    program = schtasks_program()
    if program is None:
        _log(f"schtasks {args[0]} not run: replica sandbox without {SCHTASKS_HOOK}")
        return None, b""
    try:
        proc = subprocess.run([program, *args], capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
    except Exception as exc:
        _log(f"schtasks {args[0]} failed: {type(exc).__name__}: {exc}")
        return None, b""
    return proc.returncode, proc.stdout or b""


def _decode(raw: bytes) -> str:
    """schtasks output, XML or a message: UTF-16 (with or without BOM) or the OEM code page, which a console program
    writes into a pipe (not the ANSI page that text=True reads)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or (len(raw) > 1 and raw[1:2] == b"\x00"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("oem" if os.name == "nt" else "latin-1", errors="replace")


def install_root() -> Path:
    """%LOCALAPPDATA%\\BackpostApp (the Velopack install folder; LOCALAPPDATA read at call time)."""
    from backpost import frozen
    return frozen.state_dir().parent / brand.INSTALL_FOLDER


def _program_path(path) -> str | None:
    """`path` for a compare: quotes and environment variables resolved, normalised, lower case. None when it is
    empty or relative."""
    text = os.path.expandvars(str(path or "").strip().strip('"').strip())
    return os.path.normcase(os.path.normpath(text)) if text and os.path.isabs(text) else None


def inside_install(path) -> bool:
    """True when `path` (_program_path) lies inside install_root(). An empty or relative path is never inside."""
    full = _program_path(path)
    return full is not None and full.startswith(os.path.normcase(os.path.normpath(str(install_root()))) + os.sep)


def installed_copy() -> bool:
    """True when the running program lies inside install_root(): the app that Setup installed. A Portable copy (frozen
    too) and a dev run are not. Both paths are resolved first: %LOCALAPPDATA% can hold an 8.3 name or a junction."""
    exe, root = (os.path.normcase(os.path.realpath(p)) for p in (sys.executable, install_root()))
    return exe.startswith(root + os.sep)


def own_program(command) -> bool:
    """True when `command` is a program of the copy that runs: anywhere inside the install folder for the installed
    app; for a Portable copy one of the two that task_exe can register, not a program that only lies in the same
    folder. Both copies use one task name, so each removes only its own."""
    if installed_copy():
        return inside_install(command)
    engine = Path(sys.executable)
    full = _program_path(command)
    return full is not None and full in (_program_path(engine), _program_path(engine.with_name(brand.APP_EXE)))


def _task_command(xml: str) -> str | None:
    """The <Command> of a task's XML (first action), unescaped; None when there is none."""
    import html
    found = re.search(r"<Command>(.*?)</Command>", xml, re.S)
    return html.unescape(found.group(1)).strip() if found else None


# Task Scheduler's own XML of a task leaves out each part that has the default. These are the defaults of the parts that
# task_xml writes.
TASK_DEFAULTS = {
    "Triggers/CalendarTrigger/Enabled": "true", "Principals/Principal/RunLevel": "LeastPrivilege",
    "Settings/MultipleInstancesPolicy": "IgnoreNew", "Settings/DisallowStartIfOnBatteries": "true",
    "Settings/StopIfGoingOnBatteries": "true", "Settings/AllowHardTerminate": "true",
    "Settings/StartWhenAvailable": "false", "Settings/RunOnlyIfNetworkAvailable": "false",
    "Settings/IdleSettings/StopOnIdleEnd": "true", "Settings/IdleSettings/RestartOnIdle": "false",
    "Settings/AllowStartOnDemand": "true", "Settings/Enabled": "true", "Settings/Hidden": "false",
    "Settings/RunOnlyIfIdle": "false", "Settings/WakeToRun": "false", "Settings/ExecutionTimeLimit": "PT72H",
    "Settings/Priority": "7",
}
# Parts that Task Scheduler can add to our task and that change nothing about when or how it runs: who registered it,
# and the idle times, which count only with RunOnlyIfIdle.
TASK_ADDED = {"RegistrationInfo", "Settings/IdleSettings/Duration", "Settings/IdleSettings/WaitTimeout"}
TASK_ACCOUNT = "Principals/Principal/UserId"


def _account_id() -> str:
    """The Windows id (SID) of the account this process runs under, as Task Scheduler gives it in TASK_ACCOUNT; ""
    when Windows does not tell it, with one line. No line holds an id."""
    import ctypes
    from ctypes import wintypes
    advapi32, kernel32 = (ctypes.WinDLL(name, use_last_error=True) for name in ("advapi32", "kernel32"))
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi32.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD))
    advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    token, text, size = wintypes.HANDLE(), ctypes.c_void_p(), wintypes.DWORD()
    user = (ctypes.c_void_p * 16)()  # TOKEN_USER: a pointer to the SID, its flags, then the SID (68 bytes at most)
    try:
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x8, ctypes.byref(token)):  # TOKEN_QUERY
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi32.GetTokenInformation(token, 1, user, ctypes.sizeof(user), ctypes.byref(size)):  # TokenUser
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi32.ConvertSidToStringSidW(user[0], ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.wstring_at(text.value)
    except OSError as exc:
        _log(f"the Windows account was not read ({_err_tag(exc)})")
        return ""
    finally:
        if text:
            kernel32.LocalFree(text)
        if token:
            kernel32.CloseHandle(token)


def _task_facts(xml: str, account: str) -> list[tuple[str, str]] | None:
    """Every (path, text) of the task XML `xml` with TASK_DEFAULTS filled in, sorted, without TASK_ADDED and without
    `account` as the account it runs under (task_xml names none: Task Scheduler fills in the one that registers). So
    another account and a part that task_xml does not write (an end date, a repetition, a second trigger, a network
    condition) are differences. None for text that is no XML."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        _log(f"task {TASK_NAME} not read: {exc}")
        return None
    facts = []

    def walk(node, above: str) -> None:
        for child in node:
            path = above + child.tag.replace("{http://schemas.microsoft.com/windows/2004/02/mit/task}", "")
            text = (child.text or "").strip()
            if path == "Actions/Exec/Command":  # the same program in another case or without quotes is no difference
                text = os.path.normcase(os.path.normpath(text.strip('"')))
            if path in TASK_ADDED or (path == TASK_ACCOUNT and text and text == account):
                continue
            if len(child):
                walk(child, path + "/")
            else:
                facts.append((path, text))

    walk(root, "")
    named = {path for path, _ in facts}
    return sorted(facts + [(path, value) for path, value in TASK_DEFAULTS.items() if path not in named])


def _task_belongs_to_account(xml: str, account: str) -> bool:
    """True when `xml` has no explicit <UserId> (minimal/replica XML, where own_program checks the per-user install
    path) or its <UserId> matches `account`. False for another account's task or unreadable XML."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        _log(f"task XML account check failed ({_err_tag(exc)})")
        return False
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    for elem in root.iter():
        if elem.tag in (f"{ns}UserId", "UserId"):
            uid = (elem.text or "").strip()
            if uid:
                return bool(account) and uid.lower() == account.lower()
    return True


def _migrate_legacy_task(tn: str, account: str) -> None:
    """Once the per-user task `tn` is in place, remove the legacy shared `TASK_NAME` if it exists and belongs to this
    copy and Windows account. Leaves another user's or another copy's task alone."""
    if tn == TASK_NAME:
        return
    command = _own_command(TASK_NAME, account=account)
    if command is not None:
        _delete_task(TASK_NAME, f"migrated to {tn}")


def ensure_task(exe: Path) -> bool:
    """At every supervised frozen start: ensure this user's nightly task (`task_name()`) matches `task_xml(exe)`,
    and remove the legacy shared `TASK_NAME` once if it belongs to this copy and account. On normal installs reads via
    COM first and leaves a task with the same _task_facts, since security tools watch a program that writes a task at
    each logon; under BACKPOST_REPLICA=1 uses SCHTASKS_HOOK. One log line for each outcome. Never raises."""
    try:
        account = _account_id()
        tn = task_name(account)
        if not _is_replica():
            try:
                existing = wincom.get_task_xml(tn)
            except Exception as exc:
                _log(f"task {tn} read failed: {type(exc).__name__}: {exc}")
                existing = None
            if existing:
                if _task_facts(existing, account) == _task_facts(task_xml(exe), account):
                    _log(f"task {tn} already up to date")
                    return True
            if not register_task(exe, name=tn):
                _log(f"task {tn} not registered")
                return False
            verified = wincom.get_task_xml(tn)
            if not verified:
                _log(f"task {tn} does not query")
                return False
            _log(f"task {tn} registered")
            _migrate_legacy_task(tn, account)
            return True
        if not register_task(exe, name=tn):
            _log(f"task {tn} not registered")
            return False
        code, _ = _schtasks("/Query", "/TN", tn)
        if code != 0:
            _log(f"task {tn} does not query (exit {code})")
            return False
        _log(f"task {tn} registered")
        _migrate_legacy_task(tn, account)
        return True
    except Exception as exc:  # never into the engine
        _log(f"task registration failed: {type(exc).__name__}: {exc}")
        return False


def _named(name: str) -> bool:
    """A task name a register or delete may carry: legacy TASK_NAME or per-user `<TASK_NAME>-<12hex>`."""
    return bool(isinstance(name, str) and _TASK_NAME_RE.fullmatch(name))


def _delete_task(name: str, why: str, *, timeout: float = 30) -> bool:
    """Delete the task name via COM (normal install) or SCHTASKS_HOOK (replica), one line before and one
    after. True when it is gone. Never raises."""
    if not _named(name):
        _log(f"task delete refused: {name!r} is not {TASK_NAME}")
        return False
    _log(f"removing task {name} ({why})")
    if not _is_replica():
        try:
            wincom.delete_task(name)
        except Exception as exc:
            _log(f"task {name} not removed: {type(exc).__name__}: {exc}")
            return False
        _log(f"removed task {name}")
        return True
    code, _ = _schtasks("/Delete", "/F", "/TN", name, timeout=timeout)
    if code != 0:
        _log(f"task {name} not removed: schtasks exit {code}")
        return False
    _log(f"removed task {name}")
    return True


def _own_command(name: str, *, timeout: float = 30, account: str | None = None) -> str | None:
    """The command of task `name` when it exists, is a program of this copy (own_program), and (when `xml` carries a
    <UserId>) belongs to `account`, else None (one line when it exists and belongs to another copy). Never raises."""
    if not _is_replica():
        try:
            xml = wincom.get_task_xml(name)
        except Exception as exc:
            _log(f"task {name} read failed: {type(exc).__name__}: {exc}")
            return None
        if not xml:
            return None
        command = _task_command(xml)
    else:
        code, raw = _schtasks("/Query", "/TN", name, "/XML", timeout=timeout)
        if code != 0:
            return None
        xml = _decode(raw)
        command = _task_command(xml)
    if not command or not own_program(command):
        _log(f"task {name} kept: its command is not a program of this copy")
        return None
    acct = _account_id() if account is None else account
    if not _task_belongs_to_account(xml, acct):
        _log(f"task {name} kept: it belongs to another Windows user")
        return None
    return command


def _task_names_to_check(account: str) -> list[str]:
    """Current user's per-user task name, plus legacy TASK_NAME if distinct."""
    tn = task_name(account)
    return [tn, TASK_NAME] if tn != TASK_NAME else [TASK_NAME]


def unregister_task() -> str:
    """At a supervised frozen start with `backup: false` in config.yaml (an explicit off only; a missing key
    never removes a task): delete this user's backup task (and any owned legacy TASK_NAME) only when its command is a
    program of this copy (own_program). Returns "removed", "none" (no task, or one of another copy: left as is) or
    "kept" (a delete failed). Never raises."""
    try:
        account = _account_id()
        removed = kept = False
        for name in _task_names_to_check(account):
            command = _own_command(name, account=account)
            if command is None:
                continue
            if _delete_task(name, f"backup is off; command {command}"):
                removed = True
            else:
                kept = True
        if kept:
            return "kept"
        if removed:
            return "removed"
        _log(f"backup off: nothing to remove (no task {task_name(account)} of this copy)")
        return "none"
    except Exception as exc:  # never into the engine
        _log(f"task removal failed: {type(exc).__name__}: {exc}")
        return "kept"


UNINSTALL_TIMEOUT = 10  # s per replica SCHTASKS_HOOK run in Velopack's before-uninstall hook (normal installs use COM)


def uninstall_tasks() -> None:
    """Velopack's before-uninstall hook: delete this user's backup task (and any owned legacy TASK_NAME) via in-process
    COM on normal installs, or via the replica SCHTASKS_HOOK (10 s limit) under BACKPOST_REPLICA=1. Only a task whose
    command is a program of the install being removed: a Portable copy's or another user's task stays. No database, no
    backup folder is touched. Never raises."""
    try:
        account = _account_id()
        for name in _task_names_to_check(account):
            command = _own_command(name, timeout=UNINSTALL_TIMEOUT, account=account)
            if command is not None:
                _delete_task(name, f"uninstall; command {command}", timeout=UNINSTALL_TIMEOUT)
    except Exception as exc:
        _log(f"uninstall: task removal failed: {type(exc).__name__}: {exc}")


def _format_size(num_bytes: int) -> str:
    """Human-readable byte count for a backup copy (e.g. '14.2 MB')."""
    gb = 1024 * MB
    if num_bytes >= gb:
        return f"{num_bytes / gb:.1f} GB"
    if num_bytes >= MB:
        return f"{num_bytes / MB:.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes} B"


def _copy_time_text(when: datetime, now: datetime, fmt) -> str:
    """Format a copy's timestamp in the page's day and clock format ('Today, 3:00 AM', 'Dec 6, 10:48 PM')."""
    from backpost import timeutil
    clock = timeutil.clock_text(when, fmt)
    if when.date() == now.date():
        return f"Today, {clock}"
    if when.date() == (now - timedelta(days=1)).date():
        return f"Yesterday, {clock}"
    return f"{timeutil.short_day_text(when, now, fmt)}, {clock}"


def _err_tag(exc: BaseException) -> str:
    """Short error label with no file path (safe for copies_info log lines)."""
    parts = [type(exc).__name__]
    winerr = getattr(exc, "winerror", None)
    errno = getattr(exc, "errno", None)
    if winerr is not None:
        parts.append(f"winerror={winerr}")
    elif errno is not None:
        parts.append(f"errno={errno}")
    return " ".join(parts)


def _reports_tree_bytes(reports: Path) -> int:
    """Stat-only byte count of a stamp's reports tree via scandir (never opens files or follows links/junctions)."""
    total = 0
    stack = [str(reports)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not os.path.isjunction(entry.path):
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError as exc:
                        _log(f"copies_info: report entry skipped ({_err_tag(exc)})")
        except OSError as exc:
            _log(f"copies_info: reports folder skipped ({_err_tag(exc)})")
    return total


def _scan_stamps_newest(target: Path) -> list[Path]:
    """Direct stamp child folders of target newest first; per-entry OSError never aborts the scan or logs a path."""
    found: list[Path] = []
    with os.scandir(target) as it:
        for entry in it:
            if not STAMP_RE.fullmatch(entry.name):
                continue
            try:
                if entry.is_symlink() or os.path.isjunction(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    found.append(Path(entry.path))
            except OSError as exc:
                _log(f"copies_info: skipping unreadable stamp {entry.name} ({_err_tag(exc)})")
    found.sort(key=lambda p: p.name, reverse=True)
    return found


def _complete_copies(folder: Path, now: datetime) -> list[tuple[Path, datetime, int]]:
    """(stamp folder, its time, database bytes) of every complete copy in `folder`, newest first; one dated in the
    future (_future) is left out. Stat only; an unreadable copy is one log line without a path."""
    if not folder.is_dir():
        return []
    found = []
    for stamp in _scan_stamps_newest(folder):
        made = _parse_stamp(stamp.name)
        if made is None or _future(stamp.name, now):
            continue
        try:
            info = os.lstat(stamp / DB_NAME)
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                _log(f"copies_info: skipping unreadable copy {stamp.name} ({_err_tag(exc)})")
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > 0:
            found.append((stamp, made, info.st_size))
    return found


def _copy_entry(stamp: Path, made: datetime, size_bytes: int, now: datetime, fmt, *, whole: bool) -> dict:
    """One row of copies_info. `whole` adds the reports tree to the size (a scandir walk that follows no link)."""
    parts = [DB_NAME]
    try:
        reports = stamp / "reports"
        if stat.S_ISDIR(os.lstat(reports).st_mode) and not os.path.isjunction(reports):
            parts.append("reports")
            if whole:
                size_bytes += _reports_tree_bytes(reports)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            _log(f"copies_info: skipping reports check for {stamp.name} ({_err_tag(exc)})")
    try:
        if stat.S_ISREG(os.lstat(stamp / SETTINGS_NAME).st_mode):
            parts.append(SETTINGS_NAME)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            _log(f"copies_info: skipping settings check for {stamp.name} ({_err_tag(exc)})")
    return {"name": stamp.name, "time": _copy_time_text(made, now, fmt), "size_bytes": size_bytes,
            "size": _format_size(size_bytes), "parts": parts}


def copies_info(cfg, *, root=None, now: datetime | None = None, form=None) -> dict:
    """Read-only summary of the backup settings. `folder` is the backup folder ("" while none is chosen), `line` what
    the player reads about it (folder_line) and `warn` whether no copy can be made there now. `copies`: this PC's
    complete copies in that folder (newest first, at most KEEP). `total_copies`, `other_copies` (of another PC or data
    folder) and `newest_day_time` count what the Restore page lists, so the old OneDrive places too (_read_dirs);
    `other_copies_here` counts the other ones in the folder itself.
    Never creates, moves, or deletes anything and never opens any copy's database. Only the newest copy walks its
    reports tree (via scandir with follow_symlinks=False); older copies use single lstat calls. Never logs a user
    path and never raises."""
    from backpost import timeutil, win_format
    fmt = form if form is not None else win_format.current()
    when = now or datetime.now()
    th, tm = (int(part) for part in TASK_TIME.split(":", 1))
    task_dt = datetime(2000, 1, 1, th, tm)
    folder, line, warn = "", FOLDER_ANY, False
    copies: list[dict] = []
    own: dict[str, datetime] = {}
    others: set[str] = set()
    others_here = 0
    try:
        target = _abs_target(cfg, root)
        folder = str(target or "")
        line = folder_line(target, root or ".", getattr(cfg, "backup", None))
        warn = line in (FOLDER_NEEDED, FOLDER_GONE)
        owner = source_id(root or ".", create=False)
        for scan_dir in _read_dirs(cfg, root):
            for stamp, made, size_bytes in _complete_copies(scan_dir, when):
                if stamp.name in own or stamp.name in others:
                    continue
                if _belongs_to_other(stamp, owner):
                    others.add(stamp.name)
                    others_here += scan_dir == target
                    continue
                own[stamp.name] = made
                if scan_dir == target and len(copies) < KEEP:
                    copies.append(_copy_entry(stamp, made, size_bytes, when, fmt, whole=not copies))
    except Exception as exc:
        _log(f"copies_info failed ({_err_tag(exc)})")
    return {
        "folder": folder,
        "line": line,
        "warn": warn,
        "task_time": timeutil.clock_text(task_dt, fmt),
        "task_hour_short": f"{(th % 12) or 12}:{tm:02d}" if fmt.hour12 else f"{th:02d}:{tm:02d}",
        "catch_up_hours": int(CATCH_UP_AGE.total_seconds() // 3600),
        "copies": copies,
        "total_copies": len(own),
        "other_copies": len(others),
        "other_copies_here": others_here,
        "newest_day_time": timeutil.day_clock_text(own[max(own)], when, fmt) if own else "",
    }
