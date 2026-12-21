"""Copy the SQLite DB and the reports folder (old video folder excluded) to a stamped
folder under default_dir() (config backup_dir overrides it) on Rocket League close and nightly
from a Task Scheduler job; cleanup keeps the 3 newest complete backups. Nothing here raises into its caller.
All of it only while enabled(cfg) (off for a new install; on for one that already has copies).
A backup is written to <stamp>.part, checked and renamed; it is skipped when free
space is below twice the source. Only marked backups or exact legacy layouts qualify for cleanup."""
from __future__ import annotations

import calendar
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from backpost import brand, db

KEEP = 3
KEEP_PRE_SCHEMA = 2
STAMP_FORMAT = "%Y%m%d-%H%M%S"
STAMP_RE = re.compile(r"^\d{8}-\d{6}$")
PART_RE = re.compile(r"^\d{8}-\d{6}\.part$")  # A backup being written, or the leftover of one that died
REMOVABLE_RE = re.compile(r"^\d{8}-\d{6}(\.part)?$")  # The only names _remove deletes
STALE = timedelta(hours=1)  # A .part or an incomplete stamp older than this belongs to no running backup
MB = 1024 * 1024
TASK_NAME = f"{brand.NAME}Backup"
TASK_TIME = "03:00"
BACKUP_FOLDER = f"{brand.NAME}Backup"  # <home>/OneDrive/<this>: the default (2.6)
DB_NAME = brand.DB_NAME  # The database file in the data root and in each stamp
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
        return path.is_dir()
    except OSError as exc:
        _log(f"OneDrive folder check failed ({_err_tag(exc)})")
        return False


def default_dir() -> Path:
    """The folder used when config has no backup_dir (2.6): <home>/OneDrive/BackpostBackup while <home>/OneDrive
    exists, else BackpostBackup in the first existing folder that %OneDriveConsumer% or %OneDrive% names, else
    <home>/OneDrive/BackpostBackup (no owner path in code). Reads only; never raises."""
    home_default = Path.home() / "OneDrive" / BACKUP_FOLDER
    if _is_dir(home_default.parent):
        return home_default
    for folder in _named_onedrive():
        if _is_dir(folder):
            return folder / BACKUP_FOLDER
    return home_default


def _is_onedrive_folder(folder: Path) -> bool:
    """True when `folder` exists and is <something>/OneDrive or a folder a OneDrive variable names."""
    if not _is_dir(folder):
        return False
    if folder.name.lower() == "onedrive":
        return True
    mine = os.path.normcase(os.path.abspath(str(folder)))
    return any(os.path.normcase(os.path.abspath(str(named))) == mine for named in _named_onedrive())


def target_dir(cfg) -> Path:
    """cfg.backup_dir when set, else default_dir()."""
    configured = getattr(cfg, "backup_dir", None)
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip())
    return default_dir()


def enabled(cfg, root=None) -> bool:
    """Is backup on? cfg.backup true or false wins. Missing (None): on only when the backup folder already
    holds a complete stamp (a YYYYMMDD-HHMMSS child with the database: an install that has been backing up keeps
    it), else off (a new user gets no copy and no task until they turn it on). A relative backup_dir is read against
    `root` when given, else the working folder (_abs_target). Reads only; never raises (a fault reads as off)."""
    value = getattr(cfg, "backup", None)
    if isinstance(value, bool):
        return value
    try:
        target = _abs_target(cfg, root)
        if not target.is_dir():
            return False
        return any((stamp / DB_NAME).is_file() for stamp in _stamps(target))
    except Exception as exc:
        _log(f"warning: backup state not read, off: {type(exc).__name__}: {exc}")
        return False


def _abs_target(cfg, root=None) -> Path:
    """target_dir made absolute without following links, so _remove's absolute-path guard never refuses a relative
    backup_dir. A relative backup_dir is read against `root`, the database's folder (the data root), the same
    for enabled, run, catch_up and newest_good; only a caller with no root (the engine, whose working folder is
    the data root) reads it against the working folder."""
    target = target_dir(cfg)
    if root is not None and not target.is_absolute():
        target = Path(root) / target
    return Path(os.path.abspath(target))


def _copy_db(src: Path, dst: Path) -> None:
    """sqlite3 online backup: consistent under WAL, including rows not yet checkpointed."""
    source = sqlite3.connect(str(src), timeout=30.0)
    try:
        dest = sqlite3.connect(str(dst))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


def _copy_reports(src: Path, dst: Path) -> None:
    """Mirror <db parent>/reports into <stamp>/reports without the top-level OLD_VIDEO folder."""
    if not src.is_dir():
        return

    def ignore(folder, names):
        return [OLD_VIDEO] if Path(folder) == src and OLD_VIDEO in names else []

    shutil.copytree(src, dst, ignore=ignore)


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


def _managed(folder: Path) -> bool:
    """After the name and path guards, accept a marked backup or an exact legacy layout. Check metadata
    only: reading a cloud placeholder could download it. Unexpected siblings can mean a repurposed folder."""
    marker = db.backup_marker(folder)
    pre_schema = folder.name.startswith(db.SCHEMA_BACKUP_PREFIX)
    marked = database = reports = False
    try:
        for child in folder.iterdir():
            if child.name == marker.name:
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != 0 or info.st_nlink != 1:
                    return False
                marked = True
            elif child.name == DB_NAME:
                info = child.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return False
                database = info.st_size > 0
            elif child.name == "reports" and not pre_schema:
                if not stat.S_ISDIR(child.lstat().st_mode) or os.path.isjunction(child):
                    return False
                reports = True
            else:
                return False
        # Only a marker identifies an incomplete copy or a .part. Legacy regular copies need both entries.
        if marked:
            return True
        if not database:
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


def _remove_stale_parts(target: Path, now: datetime) -> None:
    """A recent part can belong to a running backup. An unmarked part may not be a backup at all."""
    for part in _children(target, PART_RE):
        if _older_than_stale(part.name, now) and _managed(part):
            _remove(target, part, "remove")


FUTURE = timedelta(days=1)  # A stamp dated more than this after now was written under a wrong clock


def _future(name: str, now: datetime) -> bool:
    """True when the stamp in a folder name is dated more than FUTURE after `now` (a clock that was set
    ahead). Such a copy does not count toward KEEP, is never pruned automatically, is not used for the catch-up age
    and is offered only after every real copy. The stamp format sorts as text, so the name is compared as text."""
    return bool(STAMP_RE.fullmatch(name[:15])) and name[:15] > (now + FUTURE).strftime(STAMP_FORMAT)


def _prune(target: Path, keep: int = KEEP, *, now: datetime | None = None) -> None:
    """Among managed copies only, remove incomplete stamps older than STALE and keep the newest `keep`
    complete stamps. Ignore future stamps. Recheck ownership in _remove before deletion."""
    if not str(target).strip() or not target.is_dir():
        return
    now = now or datetime.now()
    complete, future = [], 0
    for stamp in _stamps(target):
        if not _managed(stamp):
            continue
        if _future(stamp.name, now):
            future += 1
        elif (stamp / DB_NAME).is_file():
            complete.append(stamp)
        elif _older_than_stale(stamp.name, now):
            _remove(target, stamp, "prune")
    if future:
        _log(f"{future} copies dated more than 1 day after now (a clock set ahead) are kept and not counted")
    for old in complete[:max(0, len(complete) - keep)]:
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
    name timestamp is earlier than `stamp`'s. An empty or broken copy folder (no non-empty database file,
    checked via metadata only so cloud placeholders are never read) never counts toward the kept copies and
    is removed when earlier than `stamp`'s. Skips under playback or the replica sandbox, or when `target`
    is a link or junction. Prints nothing when nothing is deleted; one line naming the count when copies
    are removed. Never raises."""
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
        complete, incomplete = [], []
        for child in target.iterdir():
            if child.parent != target or child.is_symlink() or os.path.isjunction(child) or not child.is_dir():
                continue
            parsed = _parse_pre_schema(child.name)
            if parsed is None or not _managed(child):
                continue
            db_file = child / DB_NAME
            try:
                is_complete = not db_file.is_symlink() and db_file.is_file() and db_file.stat().st_size > 0
            except OSError as exc:
                _log(f"pre-schema cleanup: ignoring unreadable copy {child.name}: {exc}")
                continue
            entry = (parsed[0], parsed[1], child.name, child)
            (complete if is_complete else incomplete).append(entry)
        complete.sort(key=lambda item: (item[0], item[1], item[2]))
        incomplete.sort(key=lambda item: (item[0], item[1], item[2]))
        to_remove = incomplete + complete[:max(0, len(complete) - keep)]
        removed = 0
        for when, _suffix, _name, folder in to_remove:
            if when < stamp_time and _remove_pre_schema(target, folder):
                removed += 1
        if removed:
            noun = "copy" if removed == 1 else "copies"
            _log(f"removed {removed} old pre-schema {noun}")
        return removed
    except Exception as exc:
        _log(f"pre-schema cleanup failed: {type(exc).__name__}: {exc}")
        return 0


def readonly_uri(path, *, immutable: bool = False) -> str:
    """The read-only sqlite URI (`uri=True`) for the database at `path`: the absolute path percent-escaped (a
    `#`, `?` or `%` in a folder name stays part of the path), a UNC path as file:////host/share/... (an empty
    authority: sqlite refuses file://host/...). Every `mode=ro` open outside db.py uses this."""
    from urllib.parse import quote
    posix = quote(Path(path).resolve().as_posix(), safe="/:")
    uri = ("file://" if posix.startswith("//") else "file:///") + posix + "?mode=ro"  # UNC: file:// + //host/share
    return uri + ("&immutable=1" if immutable else "")


def _replay_rows(path: Path, *, immutable: bool) -> int | None:
    """The number of rows in `replays` of the database at `path`; 0 when the table does not exist yet (a new
    database); None when the file cannot be read (the guard then does not decide on it). Creates nothing."""
    try:
        con = sqlite3.connect(readonly_uri(path, immutable=immutable), uri=True, timeout=30.0)
        try:
            known = con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'replays'").fetchone()
            return int(con.execute("SELECT COUNT(*) FROM replays").fetchone()[0]) if known else 0
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        _log(f"warning: replay count of {path} not read: {type(exc).__name__}: {exc}")
        return None


def _empty_over_full(target: Path, src_db: Path) -> Path | None:
    """A complete stamp in `target` whose database has replay rows, when the source database has none; else
    None. Such a copy would push a real copy out at the next prune (a default folder used after a missing drive)."""
    if _replay_rows(src_db, immutable=False) != 0:
        return None
    for stamp in reversed(_stamps(target)):
        copy = stamp / DB_NAME
        if copy.is_file() and (_replay_rows(copy, immutable=True) or 0) > 0:
            return stamp
    return None


def _source_bytes(src_db: Path) -> int:
    """Design 6: bytes one backup copies: the database file, its -wal file and the reports tree without the
    top-level OLD_VIDEO folder."""
    total = src_db.stat().st_size
    wal = Path(str(src_db) + "-wal")
    if wal.is_file():
        total += wal.stat().st_size
    reports = src_db.parent / "reports"
    if reports.is_dir():
        for folder, folders, files in os.walk(reports):
            if Path(folder) == reports and OLD_VIDEO in folders:
                folders.remove(OLD_VIDEO)
            total += sum((Path(folder) / name).stat().st_size for name in files)
    return total


def newest_good(cfg, *, root=None, now: datetime | None = None, future: bool = True) -> Path | None:
    """The newest stamp folder whose database file exists and passes db.quick_check (immutable: a
    finished copy has no writer, and the check leaves no -wal or -shm in it). None without a target or a good
    stamp. A stamp dated in the future (_future) comes only after every real one, and not at all with
    future=False; a relative backup_dir is read against `root` (_abs_target). Creates and deletes nothing; never
    raises."""
    try:
        target = _abs_target(cfg, root)
        if not target.is_dir():
            return None
        now = now or datetime.now()
        newest_first = list(reversed(_stamps(target)))
        real = [stamp for stamp in newest_first if not _future(stamp.name, now)]
        ahead = [stamp for stamp in newest_first if _future(stamp.name, now)] if future else []
        for stamp in real + ahead:
            copy = stamp / DB_NAME
            if copy.is_file() and db.quick_check(copy, immutable=True) is None:
                return stamp
    except Exception as exc:
        _log(f"warning: backup search failed {type(exc).__name__}: {exc}")
    return None


def run(cfg, db_path, *, now: datetime | None = None, prune_pre_schema: bool = False) -> Path | None:
    """One backup (atomic): copy the database and reports/ (no OLD_VIDEO) into <target>/<stamp>.part, check the
    copied database, rename to <target>/<YYYYMMDD-HHMMSS>, then prune to KEEP complete stamps. With
    `prune_pre_schema=True` (the nightly command only), cleans up older pre-schema copies beyond KEEP_PRE_SCHEMA
    once a stamp is saved, under the same RUN_LOCK. Returns the stamp folder, or None (one warning line) when
    the target's parent is missing, space is short, another backup of the same database runs (RUN_LOCK) or a
    step fails; a failed run only removes its own marked .part folder."""
    handle = None
    try:
        from backpost import lock
        src_db = Path(db_path).resolve()
        if src_db.parent.is_dir():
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
        if not target.parent.is_dir():
            _log(f"warning: skipped, {target.parent} does not exist")
            return None
        if not src_db.is_file():
            _log(f"warning: skipped, database {src_db} not found")
            return None
        from backpost import frozen
        missing = frozen.missing_root()
        if missing is not None:  # Never a copy of the default folder while the chosen one is away
            _log(f"warning: skipped, the data folder {missing} in settings.json was not found")
            return None
        if target.is_dir():
            full = _empty_over_full(target, src_db)
            if full is not None:
                _log(f"warning: skipped, {src_db} has no replays and {full.name} has; every copy is kept")
                return None
        target.mkdir(exist_ok=True)
        when = now or datetime.now()
        _remove_stale_parts(target, when)
        need = 2 * _source_bytes(src_db)
        free = shutil.disk_usage(target).free
        if free < need:
            _log(f"warning: skipped, {free / MB:.1f} MB free, {need / MB:.1f} MB needed")
            return None
        stamp = target / when.strftime(STAMP_FORMAT)
        if os.path.lexists(stamp):
            _log(f"warning: skipped, {stamp} exists")
            return None
        work = target / (stamp.name + ".part")
        work.mkdir()  # raises when another run owns this .part: that folder is not ours to remove
        db.backup_marker(work).touch(exist_ok=False)
        part = work
        _copy_db(src_db, part / DB_NAME)
        _copy_reports(src_db.parent / "reports", part / "reports")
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
        _prune(target, now=when)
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
        if not target.parent.is_dir():
            _log(f"catch-up off: {target.parent} does not exist")
            return None
        newest, newest_at = None, None
        if target.is_dir():
            for stamp in reversed(_stamps(target)):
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
                    ready = copy.is_file() and copy.stat().st_size > 0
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


def schtasks_program() -> str | None:
    """The program run as schtasks: "schtasks" outside the replica sandbox (the hook is ignored there). Under
    BACKPOST_REPLICA=1 the SCHTASKS_HOOK value when it is an absolute path to an existing file, else None: the
    replica never reaches the real Task Scheduler (TASK_NAME is per machine, so a sandbox /Create would overwrite
    the owner's task)."""
    if os.environ.get("BACKPOST_REPLICA") != "1":
        return "schtasks"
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


def _task_xml_path(folder) -> Path | None:
    """<folder>/TASK_XML_FILE when `folder` is a non-empty absolute path, else None (one line)."""
    folder = Path(folder) if folder is not None and str(folder).strip() else None
    if folder is None or not folder.is_absolute():
        _log(f"task XML not written: the state folder {folder} is not an absolute path")
        return None
    return folder / TASK_XML_FILE


def _remove_task_xml(folder, path) -> None:
    """The one delete of the task code. Removes `path` only when `folder` is absolute, `path` is exactly
    <folder>/TASK_XML_FILE and a plain file (no link). Never raises."""
    try:
        folder, path = Path(folder), Path(path)
        if (not folder.is_absolute() or path != folder / TASK_XML_FILE or path.parent != folder
                or path.name != TASK_XML_FILE or path.is_symlink() or not path.is_file()):
            if os.path.lexists(path):
                _log(f"task XML left alone: {path} is not {folder / TASK_XML_FILE} as a plain file")
            return
        os.remove(path)
    except Exception as exc:
        _log(f"task XML not removed {path}: {type(exc).__name__}: {exc}")


def _create(argv: list[str]):
    """One schtasks /Create: None on success, else the reason. Never raises."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return f"schtasks exit {proc.returncode}: {(proc.stderr or proc.stdout or '').strip()}"
    return None


def register_task(exe: Path, *, state_dir=None) -> bool:
    """Create or replace (/F) the daily 03:00 task that runs `<exe> backup` (task_exe). From task_xml (written as
    UTF-16 with a BOM to <state_dir>/TASK_XML_FILE, default frozen.state_dir(), removed after the call); when that
    create fails, the plain /SC DAILY /TR create (no catch-up settings), with one line. False on
    failure; never raises."""
    program = schtasks_program()
    if program is None:
        _log(f"task not registered: replica sandbox without {SCHTASKS_HOOK}")
        return False
    why = "no task XML"
    try:
        if state_dir is None:
            from backpost import frozen
            state_dir = frozen.state_dir()
        path = _task_xml_path(state_dir)
        if path is not None:
            try:
                Path(state_dir).mkdir(parents=True, exist_ok=True)
                path.write_bytes(task_xml(exe).encode("utf-16"))  # BOM first
                why = _create([program, "/Create", "/F", "/TN", TASK_NAME, "/XML", str(path)])
            finally:
                _remove_task_xml(state_dir, path)
    except Exception as exc:
        why = f"{type(exc).__name__}: {exc}"
    if why is None:
        return True
    _log(f"task XML refused ({why}); registering without catch-up settings")
    why = _create([program, "/Create", "/F", "/SC", "DAILY", "/ST", TASK_TIME, "/TN", TASK_NAME,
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
    """schtasks /XML output: UTF-16 (with or without BOM) or an 8-bit code page."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or (len(raw) > 1 and raw[1:2] == b"\x00"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("mbcs" if os.name == "nt" else "latin-1", errors="replace")


def install_root() -> Path:
    """%LOCALAPPDATA%\\BackpostApp (the Velopack install folder; LOCALAPPDATA read at call time)."""
    from backpost import frozen
    return frozen.state_dir().parent / brand.INSTALL_FOLDER


def inside_install(path) -> bool:
    """True when `path` (quotes and environment variables resolved, normalised, case-insensitive) lies inside
    install_root(). An empty or relative path is never inside."""
    text = os.path.expandvars(str(path or "").strip().strip('"').strip())
    if not text or not os.path.isabs(text):
        return False
    base = os.path.normcase(os.path.normpath(str(install_root())))
    return os.path.normcase(os.path.normpath(text)).startswith(base + os.sep)


def _task_command(xml: str) -> str | None:
    """The <Command> of a task's XML (first action), unescaped; None when there is none."""
    import html
    found = re.search(r"<Command>(.*?)</Command>", xml, re.S)
    return html.unescape(found.group(1)).strip() if found else None


def ensure_task(exe: Path) -> bool:
    """At every supervised frozen start: register TASK_NAME for `<exe> backup` (task_exe; the /F create replaces a
    task of an earlier start), then check that it queries. One log line for each outcome. True when the task is
    registered and queries. Never raises."""
    try:
        if not register_task(exe):
            _log(f"task {TASK_NAME} not registered")
            return False
        code, _ = _schtasks("/Query", "/TN", TASK_NAME)
        if code != 0:
            _log(f"task {TASK_NAME} does not query (exit {code})")
            return False
        _log(f"task {TASK_NAME} registered for {exe}")
        return True
    except Exception as exc:  # never into the engine
        _log(f"task registration failed: {type(exc).__name__}: {exc}")
        return False


def _named(name: str) -> bool:
    """A task name a delete may carry: the one task name, never empty or cut."""
    return name == TASK_NAME and len(name) > len("Backup") and name.endswith("Backup")


def _delete_task(name: str, why: str, *, timeout: float = 30) -> bool:
    """`schtasks /Delete /F /TN <name>` for the literal task name, one line before and one after. True
    when it is gone. Never raises."""
    if not _named(name):
        _log(f"task delete refused: {name!r} is not {TASK_NAME}")
        return False
    _log(f"removing task {name} ({why})")
    code, _ = _schtasks("/Delete", "/F", "/TN", name, timeout=timeout)
    if code != 0:
        _log(f"task {name} not removed: schtasks exit {code}")
        return False
    _log(f"removed task {name}")
    return True


def _installed_command(name: str, *, timeout: float = 30) -> str | None:
    """The command of task `name` when it exists and lies inside the install folder, else None (one line
    when it exists and lies outside). Never raises."""
    code, raw = _schtasks("/Query", "/TN", name, "/XML", timeout=timeout)
    if code != 0:
        return None
    command = _task_command(_decode(raw))
    if not command or not inside_install(command):
        _log(f"task {name} kept: its command {command!r} is not inside {install_root()}")
        return None
    return command


def unregister_task() -> str:
    """At a supervised frozen start with `backup: false` in config.yaml (an explicit off only; a missing key
    never removes a task): delete TASK_NAME only when it exists and its command lies
    inside the install folder. Returns "removed",
    "none" (no task, or one whose command lies outside the install: left as is) or "kept" (the delete failed).
    Never raises."""
    try:
        command = _installed_command(TASK_NAME)
        if command is None:
            _log(f"backup off: nothing to remove (no task {TASK_NAME} of this install)")
            return "none"
        return "removed" if _delete_task(TASK_NAME, f"backup is off; command {command}") else "kept"
    except Exception as exc:  # never into the engine
        _log(f"task removal failed: {type(exc).__name__}: {exc}")
        return "kept"


UNINSTALL_TIMEOUT = 10  # s per schtasks run in Velopack's before-uninstall hook (keep the hook fast)


def uninstall_tasks() -> None:
    """Velopack's before-uninstall hook: delete TASK_NAME (`/Delete /F /TN BackpostBackup`). The schtasks run
    has a 10 s limit. No database, no backup folder is touched. Never raises."""
    try:
        _delete_task(TASK_NAME, "uninstall", timeout=UNINSTALL_TIMEOUT)
    except Exception as exc:
        _log(f"uninstall: task {TASK_NAME} not removed: {type(exc).__name__}: {exc}")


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
    mon = timeutil.MONTHS[when.month - 1]
    yr = when.year != now.year
    if fmt.month_first:
        day = f"{mon} {when.day}" + (f", {when.year}" if yr else "")
    else:
        day = f"{when.day} {mon}" + (f" {when.year}" if yr else "")
    return f"{day}, {clock}"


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


def copies_info(cfg, *, root=None, now: datetime | None = None, form=None) -> dict:
    """Read-only summary of backup settings and existing complete copies (newest first, at most KEEP).
    Never creates, moves, or deletes anything and never opens any copy's database. Only the newest copy walks its
    reports tree (via scandir with follow_symlinks=False); older copies use single lstat calls. Never logs a user
    path and never raises."""
    from backpost import timeutil, win_format
    fmt = form if form is not None else win_format.current()
    when = now or datetime.now()
    th, tm = (int(part) for part in TASK_TIME.split(":", 1))
    task_dt = datetime(2000, 1, 1, th, tm)
    task_time = timeutil.clock_text(task_dt, fmt)
    task_hour_short = f"{(th % 12) or 12}:{tm:02d}" if fmt.hour12 else f"{th:02d}:{tm:02d}"
    default_path = default_dir()
    try:
        default_in_onedrive = _is_onedrive_folder(default_path.parent)
    except Exception as exc:
        _log(f"copies_info: default parent check failed ({_err_tag(exc)})")
        default_in_onedrive = False
    folder_str = str(default_path)
    copies: list[dict] = []
    try:
        target = _abs_target(cfg, root)
        folder_str = str(target)
        if target.is_dir():
            for stamp in _scan_stamps_newest(target):
                if len(copies) >= KEEP:
                    break
                if _future(stamp.name, when):
                    continue
                stamp_dt = _parse_stamp(stamp.name)
                if stamp_dt is None:
                    continue
                db_file = stamp / DB_NAME
                try:
                    db_st = os.lstat(db_file)
                except OSError as exc:
                    if not isinstance(exc, FileNotFoundError):
                        _log(f"copies_info: skipping unreadable copy {stamp.name} ({_err_tag(exc)})")
                    continue
                if not stat.S_ISREG(db_st.st_mode) or db_st.st_size <= 0:
                    continue
                reports = stamp / "reports"
                has_reports = False
                try:
                    rep_st = os.lstat(reports)
                    has_reports = stat.S_ISDIR(rep_st.st_mode) and not os.path.isjunction(reports)
                except OSError as exc:
                    if not isinstance(exc, FileNotFoundError):
                        _log(f"copies_info: skipping reports check for {stamp.name} ({_err_tag(exc)})")
                size_bytes = db_st.st_size
                if not copies and has_reports:
                    size_bytes += _reports_tree_bytes(reports)
                parts = [DB_NAME, "reports"] if has_reports else [DB_NAME]
                copies.append({
                    "name": stamp.name,
                    "time": _copy_time_text(stamp_dt, when, fmt),
                    "size_bytes": size_bytes,
                    "size": _format_size(size_bytes),
                    "parts": parts,
                })
    except Exception as exc:
        _log(f"copies_info failed ({_err_tag(exc)})")
    return {
        "folder": folder_str,
        "default_dir": str(default_path),
        "default_in_onedrive": default_in_onedrive,
        "keep": KEEP,
        "task_time": task_time,
        "task_hour_short": task_hour_short,
        "catch_up_hours": int(CATCH_UP_AGE.total_seconds() // 3600),
        "copies": copies,
    }
