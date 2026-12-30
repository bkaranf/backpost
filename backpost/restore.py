"""Guided backup restore with undo and crash recovery.

A restore first keeps the current database and reports in `<root>/backups/before-restore-<stamp>`, then copies the chosen
copy into a staging folder beside the database and checks it there. Then it writes JOURNAL_FILE and swaps: the reports
first, the database last. The move of the database is the one step that decides: before it everything goes back to its
place (_put_back), after it the restore is done. A stop in the middle ends the same way at the next start
(recover_if_needed). The replays and config.yaml (the settings) are never touched. Undo is the same restore from the
kept copy, so the data that it replaces is kept too."""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

from backpost import backup, brand, db, fsutil, journal, lock, logutil, timeutil, win_format
from backpost.db import readonly_uri

SAFETY_PREFIX = "before-restore-"
SAFETY_RE = re.compile(r"^before-restore-\d{8}-\d{6}(?:-[2-9])?$")
SAFETY_PART_RE = re.compile(r"^before-restore-\d{8}-\d{6}(?:-[2-9])?\.part$")
STAGE_PREFIX = ".restore-stage-"
STAGE_RE = re.compile(r"^\.restore-stage-\d{8}-\d{6}(?:-[2-9])?$")
JOURNAL_FILE = ".restore-in-progress.json"
# In the staging folder, beside the copy's own database and reports: what the swap took out of the data folder
OLD_REPORTS = "old_reports"
OLD_SIDES = {"-wal": "old_wal", "-shm": "old_shm"}
SWAP_WAIT_S = 5.0  # A page can hold the database or a report open while it reads: Windows then refuses the move
NOT_CHANGED = "Couldn't restore that backup copy. Your current data was not changed."
NOT_FINISHED = f"The restore did not finish. {brand.NAME} puts your data back at its next start."


def _log(line: str) -> None:
    """One log line, without a path or an account. The windowed app has no stdout: only logutil reaches its log."""
    logutil.emit(f"restore: {line}")


def db_counts(db_path: Path, *, immutable: bool = False) -> dict | None:
    """The distinct matches (counted as backup.fullest_good ranks the copies) and the saved Journal entries in
    `db_path`: `{"matches": int, "journal": int}`, or None when it is missing, empty or unreadable. Creates nothing."""
    path = Path(db_path)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return None
        con = sqlite3.connect(readonly_uri(path, immutable=immutable), uri=True, timeout=10.0)
        try:
            *_, distinct = backup.count_matches(con)
            return {"matches": distinct, "journal": journal.saved_entries(con)}
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        _log(f"counts not read for {path.name} ({backup._err_tag(exc)})")
        return None


def _copy_size_bytes(folder: Path) -> int:
    """Metadata-only byte size of a copy's database and reports tree (never follows symlinks or junctions)."""
    total = 0
    try:
        db_st = os.lstat(folder / backup.DB_NAME)
        if stat.S_ISREG(db_st.st_mode):
            total += db_st.st_size
    except OSError as exc:
        _log(f"copy size read failed ({backup._err_tag(exc)})")
        return 0
    reports = folder / "reports"
    try:
        rep_st = os.lstat(reports)
        if stat.S_ISDIR(rep_st.st_mode) and not os.path.isjunction(reports):
            total += backup._reports_tree_bytes(reports)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            _log(f"copy reports size skipped ({backup._err_tag(exc)})")
    return total


def _validate_copy_folder(folder: Path) -> tuple[dict | None, str | None]:
    """Validate that `folder` is a real, non-link copy with a healthy database readable by this build.
    Returns `(counts, None)` on success or `(None, player_error)` on refusal."""
    if folder.is_symlink() or os.path.isjunction(folder) or not folder.is_dir():
        return None, "That backup copy couldn't be found."
    db_file = folder / backup.DB_NAME
    try:
        st = os.lstat(db_file)
    except OSError as exc:
        _log(f"copy db stat failed ({backup._err_tag(exc)})")
        return None, "That backup copy has no database file."
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None, "That backup copy's database file is empty."
    if db.quick_check(db_file, immutable=True) is not None:
        return None, "That backup copy did not pass its database check."
    return _usable_counts(db_file)


def _usable_counts(db_file: Path) -> tuple[dict | None, str | None]:
    """The counts of a finished copy that passed its check, or why this build cannot restore it."""
    try:
        con = sqlite3.connect(readonly_uri(db_file, immutable=True), uri=True, timeout=10.0)
        try:
            ver = db.schema_version(con)
        finally:
            con.close()
    except sqlite3.Error as exc:
        _log(f"copy schema check failed ({backup._err_tag(exc)})")
        return None, "That backup copy couldn't be opened."
    if ver > db.SCHEMA_VERSION:
        return None, "That backup copy was written by a newer Backpost and cannot be restored here."
    counts = db_counts(db_file, immutable=True)
    if counts is None:
        return None, "That backup copy couldn't be read."
    return counts, None


LOOKED_IN = "folder"  # The kind of a copy in the folder that the player only looks in (Look in a folder)


def _real_dir(folder: Path) -> bool:
    return folder.is_dir() and not folder.is_symlink() and not os.path.isjunction(folder)


def resolve_copy(cfg, root: Path, copy_id: str, *, kind: str = "backup",
                 look_in: Path | None = None) -> tuple[Path | None, str | None]:
    """Resolve `copy_id` strictly to a direct child folder: of the first folder of backup._read_dirs that holds it
    (`kind` "backup"), of `look_in` (LOOKED_IN) or of `<root>/backups` (`kind` "safety"). Refuses any path traversal,
    link, or unknown name."""
    if not isinstance(copy_id, str) or not copy_id.strip():
        return None, "No backup copy was chosen."
    name = copy_id.strip()
    root = Path(root).resolve()
    if kind in ("backup", LOOKED_IN):
        if not backup.STAMP_RE.fullmatch(name):
            return None, "That backup copy name is not valid."
        places = backup._read_dirs(cfg, root) if kind == "backup" else [look_in] if look_in is not None else []
        real = [folder for folder in places if _real_dir(folder)]
        parent = next((folder for folder in real if (folder / name).exists()), real[0] if real else None)
    elif kind == "safety":
        if not SAFETY_RE.fullmatch(name):
            return None, "That saved copy name is not valid."
        parent = root / "backups"
    else:
        return None, "Unknown copy kind."
    if parent is None or not _real_dir(parent):
        return None, "The backup folder couldn't be found."
    folder = parent / name
    if folder.parent != parent:
        return None, "That backup copy is outside the backup folder."
    return folder, None


def validate_copy(cfg, root: Path, copy_id: str, *, kind: str = "backup",
                  look_in: Path | None = None) -> tuple[Path | None, dict | None, str | None]:
    """Resolve and check a copy before stopping the engine. Returns `(folder, counts, error)`."""
    folder, err = resolve_copy(cfg, root, copy_id, kind=kind, look_in=look_in)
    if err or folder is None:
        return None, None, err or "That backup copy couldn't be found."
    counts, err = _validate_copy_folder(folder)
    if err or counts is None:
        return None, None, err or "That backup copy couldn't be read."
    return folder, counts, None


def _parse_safety_stamp(name: str) -> datetime | None:
    if not SAFETY_RE.fullmatch(name):
        return None
    return backup._parse_stamp(name[len(SAFETY_PREFIX):len(SAFETY_PREFIX) + 15])


def _copies_in(folder: Path, seen: set[str], owner: str | None, now: datetime, fmt) -> list[dict]:
    """The rows of the Restore page for every complete copy in `folder` whose name is not in `seen` yet."""
    rows: list[dict] = []
    if not folder.is_dir():
        return rows
    for stamp in backup._scan_stamps_newest(folder):
        made = backup._parse_stamp(stamp.name)
        if made is None or stamp.name in seen:
            continue
        db_file = stamp / backup.DB_NAME
        try:
            db_st = os.lstat(db_file)
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                _log(f"copy list entry skipped ({backup._err_tag(exc)})")
            continue
        if not stat.S_ISREG(db_st.st_mode) or db_st.st_size <= 0:
            continue
        seen.add(stamp.name)
        size_bytes = _copy_size_bytes(stamp)
        counts = db_counts(db_file, immutable=True)
        rows.append({
            "id": stamp.name,
            "kind": "backup",
            "time": timeutil.day_clock_text(made, now, fmt),
            "matches": counts["matches"] if counts is not None else None,
            "journal": counts["journal"] if counts is not None else None,
            "size_bytes": size_bytes,
            "size": backup._format_size(size_bytes),
            "readable": counts is not None,
            "other": backup._belongs_to_other(stamp, owner),
            "folder": str(folder),
        })
    return rows


def list_copies(cfg, root: Path, *, look_in: Path | None = None, now: datetime | None = None, form=None) -> dict:
    """List every complete backup copy in the backup folder and in the old OneDrive places (backup._read_dirs), newest
    first, with date, match count, Journal count and size, alongside the current database's counts. A copy with the same
    date in two folders shows once, from the backup folder. `folder` of a copy: where it is, "" in the backup folder
    itself. `look_in`: a folder that the player only looks in; its copies are of the kind LOOKED_IN, and `looked_in`
    says how many it holds. `other`: another PC or another data folder made the copy. `damaged`: the current database
    fails its check, also while its counts can still be read (an Undo could not bring it back). Reads every copy: only
    the Restore page asks."""
    fmt = form if form is not None else win_format.current()
    when = now or datetime.now()
    root = Path(root).resolve()
    current_db = root / backup.DB_NAME
    current_counts = db_counts(current_db, immutable=False)
    current = {
        "matches": current_counts["matches"] if current_counts is not None else None,
        "journal": current_counts["journal"] if current_counts is not None else None,
        "readable": current_counts is not None,
        "damaged": current_db.is_file() and (current_counts is None or db.quick_check(current_db) is not None),
    }
    copies: list[dict] = []
    seen: set[str] = set()
    owner = backup.source_id(root, create=False)
    target = backup._abs_target(cfg, root)
    for folder in backup._read_dirs(cfg, root):
        rows = _copies_in(folder, seen, owner, when, fmt)
        if folder == target:
            rows = [{**row, "folder": ""} for row in rows]
        copies += rows
    looked_in = None
    if look_in is not None:
        rows = _copies_in(look_in, set(), owner, when, fmt)
        looked_in = {"folder": str(look_in), "copies": len(rows)}
        listed = {(row["id"], row["other"]) for row in copies}  # Two PCs can make a copy in the same second
        copies += [{**row, "kind": LOOKED_IN} for row in rows if (row["id"], row["other"]) not in listed]
    copies.sort(key=lambda item: item["id"], reverse=True)
    return {"ok": True, "folder": str(target or ""), "current": current, "copies": copies, "looked_in": looked_in}


def _unique_folder(parent: Path, base: str) -> Path:
    """Pick `<parent>/<base>` or `<parent>/<base>-2..-9` that does not exist yet (neither final nor `.part`)."""
    for n in range(1, 10):
        name = base if n == 1 else f"{base}-{n}"
        cand = parent / name
        part = parent / (name + ".part")
        if not os.path.lexists(cand) and not os.path.lexists(part):
            return cand
    raise FileExistsError(f"{base} and its suffixes -2 to -9 already exist in {parent}")


def _move(src: Path, dest: Path) -> None:
    """Rename inside the data folder's drive. A refused move leaves both sides as they are."""
    fsutil.move_with_retry(src, dest, wait=SWAP_WAIT_S)


def _side(db_file: Path, suffix: str) -> Path:
    return db_file.with_name(db_file.name + suffix)


def _copy_reports(src: Path, dst: Path) -> None:
    """The copy that backup makes, but whole: a report that is left out would be lost with the swap."""
    left_out = backup._copy_reports(src, dst)
    if left_out:
        raise PermissionError(errno.EACCES, f"{left_out} report files or folders could not be read")


def _make_safety_copy(root: Path, when: datetime) -> tuple[Path, bool]:
    """Keep the current database and reports in `<root>/backups/before-restore-<stamp>` (`.part`, then renamed). The
    answer is the folder, and whether Undo can restore it. A damaged database is kept as it is, file by file with its
    side files, and cannot be restored; a good database whose copy fails the check stops the restore."""
    safety_root = root / "backups"
    safety_root.mkdir(parents=True, exist_ok=True)
    final = _unique_folder(safety_root, f"{SAFETY_PREFIX}{when.strftime(backup.STAMP_FORMAT)}")
    part = safety_root / (final.name + ".part")
    part.mkdir()
    can_undo = False
    try:
        db.backup_marker(part).touch(exist_ok=False)
        src_db, dst_db = root / backup.DB_NAME, part / backup.DB_NAME
        if fsutil.is_file(src_db):
            try:
                backup._copy_db(src_db, dst_db)
                problem = db.quick_check(dst_db, immutable=True)
            except sqlite3.Error as exc:
                problem = backup._err_tag(exc)
            if problem is None:
                can_undo = _usable_counts(dst_db)[0] is not None
            elif db.quick_check(src_db) is None:
                raise RuntimeError("the current database is good, but its copy did not pass the check")
            else:
                _log("the current database is damaged: its files are kept as they are")
                for suffix in ("", "-wal", "-shm", "-journal"):
                    _side(dst_db, suffix).unlink(missing_ok=True)
                for suffix in ("", "-wal", "-shm"):
                    if fsutil.is_file(_side(src_db, suffix)):
                        shutil.copyfile(_side(src_db, suffix), _side(dst_db, suffix))
        _copy_reports(root / "reports", part / "reports")
        part.rename(final)
    except BaseException:
        shutil.rmtree(part, onexc=backup._rm_readonly)
        raise
    return final, can_undo


def _flush(path: Path) -> None:
    with open(path, "r+b") as fh:
        os.fsync(fh.fileno())


def _drop_next_entry(db_file: Path) -> None:
    """The entry for the next session (journal.NEXT_KEY) lives for one app run, and a backup copy can hold the one of its
    own day: left in, it would become the entry of the session that starts after this restore. It goes here, before the
    swap, because app.clear_next_entry leaves a database of an older schema alone."""
    con = sqlite3.connect(str(db_file), timeout=10.0)
    try:
        if con.execute("PRAGMA table_info(journal_days)").fetchone() is not None:
            journal.clear_next(con)
            con.commit()
    finally:
        con.close()


def _stage_incoming(root: Path, copy_dir: Path, when: datetime, expected_counts: dict, kind: str) -> Path:
    """Copy `copy_dir`'s database and reports into a staging folder beside the database and check them there. An Undo
    (`kind` "safety") keeps the entry for the next session: its copy is of this app run."""
    stage = _unique_folder(root, f"{STAGE_PREFIX}{when.strftime(backup.STAMP_FORMAT)}")
    stage.mkdir()
    try:
        dst_db = stage / backup.DB_NAME
        # Not copy2: OneDrive marks files read-only, and the engine writes to this one
        shutil.copyfile(copy_dir / backup.DB_NAME, dst_db)
        if kind != "safety":
            _drop_next_entry(dst_db)
        damage = db.quick_check(dst_db, immutable=True)
        if damage is not None:
            raise RuntimeError(f"staged database failed check: {damage}")
        if db_counts(dst_db, immutable=True) != expected_counts:
            raise RuntimeError("staged database row counts did not match the chosen backup copy")
        _flush(dst_db)  # The journal goes soon after the swap: from then on nothing repairs a half-written file
        reports = stage / "reports"
        _copy_reports(copy_dir / "reports", reports)
        reports.mkdir(exist_ok=True)
        for folder, _folders, files in os.walk(reports):
            for name in files:
                os.chmod(Path(folder) / name, stat.S_IREAD | stat.S_IWRITE)
    except BaseException:
        shutil.rmtree(stage, onexc=backup._rm_readonly)
        raise
    return stage


def _swap(root: Path, stage: Path, phase) -> None:
    """Put the staged reports and database in the place of the current ones; the video in reports/OLD_VIDEO is in no
    copy and stays. The database's side files go out before it: SQLite would play the old -wal into the new file. They
    are kept until the end, since after a killed engine the -wal can hold the newest rows."""
    active, old = root / "reports", stage / OLD_REPORTS
    if fsutil.exists(active):
        _move(active, old)
    else:
        old.mkdir()  # _put_back reads a missing one as "the reports did not move"
    _move(stage / "reports", active)
    if fsutil.exists(old / backup.OLD_VIDEO):
        _move(old / backup.OLD_VIDEO, active / backup.OLD_VIDEO)
    phase("after_reports_swap")
    active_db = root / backup.DB_NAME
    for suffix, name in OLD_SIDES.items():
        try:
            _move(_side(active_db, suffix), stage / name)
        except FileNotFoundError:  # None there, or SQLite folded it in and removed it when the last writer closed
            if fsutil.exists(_side(active_db, suffix)):
                raise
    phase("after_side_files")
    _move(stage / backup.DB_NAME, active_db)
    phase("after_db_swap")


def _put_back(root: Path, stage: Path) -> None:
    """Undo _swap from any point before the database's move. Runs again after a stop in its own middle."""
    for suffix, name in OLD_SIDES.items():
        if fsutil.exists(stage / name):
            _move(stage / name, _side(root / backup.DB_NAME, suffix))
    active, old = root / "reports", stage / OLD_REPORTS
    if not fsutil.exists(old):
        return
    if fsutil.exists(active):  # The copy's reports, with the video when _swap came that far
        if fsutil.exists(active / backup.OLD_VIDEO):
            _move(active / backup.OLD_VIDEO, old / backup.OLD_VIDEO)
        _move(active, _unique_folder(stage, "new_reports"))
    _move(old, active)


def _sound(db_file: Path) -> bool:
    """A database that is there and passes its check; quick_check alone also passes a missing and an empty file."""
    return fsutil.is_file(db_file) and db_file.stat().st_size > 0 and db.quick_check(db_file, immutable=True) is None


def _back_to_safety(root: Path, stage: Path, safety: Path) -> None:
    """The restored database is damaged after its move: the kept database takes its place again."""
    active_db = root / backup.DB_NAME
    again = stage / "safety.db"
    shutil.copyfile(safety / backup.DB_NAME, again)
    _flush(again)
    for name in OLD_SIDES.values():
        (stage / name).unlink(missing_ok=True)  # Its rows are in the kept database
    _put_back(root, stage)
    for suffix in OLD_SIDES:
        _side(active_db, suffix).unlink(missing_ok=True)
    _move(again, active_db)  # Last: after a stop before it, the damaged database starts this again


def _drop_stage(stage: Path) -> bool:
    """Remove a staging folder; True when it is gone. One that still holds the player's old video stays."""
    if not fsutil.is_dir(stage) or stage.is_symlink() or os.path.isjunction(stage):
        return True
    if fsutil.exists(stage / OLD_REPORTS / backup.OLD_VIDEO):
        _log(f"{stage.name} stays: it holds video files")
        return False
    try:
        shutil.rmtree(stage, onexc=backup._rm_readonly)
    except OSError as exc:
        _log(f"{stage.name} not removed yet ({backup._err_tag(exc)})")
        return False
    return True


def _finish(root: Path, state: dict) -> None:
    """End a restore whose data is all in its place. The mark `done` comes first: from then on a stop or a locked file
    leaves only waste for the next start, and no missing file in the staging folder is read as a finished swap."""
    path = root / JOURNAL_FILE
    if not state.get("done"):
        fsutil.publish_text(path, json.dumps({**state, "done": True}))
    if _drop_stage(root / state["stage"]):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _log(f"journal not removed yet ({backup._err_tag(exc)})")


def _leftovers(root: Path, keep: str | None = None) -> list[Path]:
    """What a stop before the journal leaves: staging folders (not `keep`) and unfinished kept copies, by their strict
    names. A finished before-restore-* folder is never one of them."""
    found = []
    for parent, pattern in ((root, STAGE_RE), (root / "backups", SAFETY_PART_RE)):
        try:
            with os.scandir(parent) as entries:
                found += [Path(entry.path) for entry in entries
                          if pattern.fullmatch(entry.name) and entry.name != keep]
        except FileNotFoundError:  # silent: no such folder yet: nothing was left in it
            continue
        except OSError as exc:
            _log(f"leftovers not read ({backup._err_tag(exc)})")
    return found


def _read_state(path: Path) -> dict | None:
    """The journal's state, or None when there is no journal or one that names no restore."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:  # silent: no restore runs or waits
        return None
    except ValueError as exc:
        _log(f"recovery skipped, unreadable journal ({backup._err_tag(exc)})")
        return None
    if (isinstance(state, dict) and SAFETY_RE.fullmatch(str(state.get("safety")))
            and STAGE_RE.fullmatch(str(state.get("stage")))):
        return state
    _log("recovery skipped, invalid journal entry")
    return None


def unfinished(root: Path) -> bool:
    """A restore of the data folder `root` runs, or stopped in the middle and is not ended yet. Until then the database
    can lack its -wal file, so nothing may write to it."""
    try:
        state = _read_state(Path(root) / JOURNAL_FILE)
    except OSError as exc:
        _log(f"journal not read ({backup._err_tag(exc)})")
        return True
    return state is not None and not state.get("done")


def _recover(root: Path) -> str | None:
    """recover_if_needed, with RUN_LOCK held by the caller, who logs the note."""
    state = _read_state(root / JOURNAL_FILE)
    note = None
    if state is not None:
        stage, safety = root / state["stage"], root / "backups" / state["safety"]
        active_db, kept_db = root / backup.DB_NAME, safety / backup.DB_NAME
        if not state.get("done"):
            if fsutil.is_file(stage / backup.DB_NAME):
                _put_back(root, stage)
                note = "took back an interrupted restore (kept previous data)"
            elif not _sound(active_db) and _sound(kept_db):
                _back_to_safety(root, stage, safety)
                note = "rolled back interrupted restore from safety copy"
            else:
                note = "finished interrupted restore"
        _finish(root, state)
    elif os.path.lexists(root / JOURNAL_FILE):
        return None  # Nobody can tell what its staging folder holds: it stays
    for folder in _leftovers(root, keep=state["stage"] if state is not None else None):
        _drop_stage(folder)
    return note


def _release(handle) -> None:
    try:
        lock.release(handle)
    except OSError as exc:
        _log(f"lock release failed ({backup._err_tag(exc)})")


def recover_if_needed(root: Path) -> str | None:
    """End a restore that stopped in the middle and remove what it left. Every start of the app and of the engine calls
    it before the database opens. The answer is the logged note, or None with nothing to end. Raises when the data
    cannot be put in its place now: a file is open in another program, or a backup or a restore of another process holds
    RUN_LOCK. The next start tries again. Never deletes a finished kept copy."""
    root = Path(root).resolve()
    if not os.path.lexists(root / JOURNAL_FILE) and not _leftovers(root):
        return None
    handle = lock.acquire(root / backup.RUN_LOCK)
    if handle is None:
        if unfinished(root):
            raise BlockingIOError(errno.EAGAIN, "a backup or a restore runs")
        return None
    try:
        note = _recover(root)
    finally:
        _release(handle)
    if note is not None:
        _log(note)
    return note


def _refused(message: str) -> dict:
    _log(f"refused: {message}")
    return {"ok": False, "message": message}


def execute_restore(
    cfg,
    root: Path,
    copy_id: str,
    *,
    kind: str = "backup",
    look_in: Path | None = None,
    now: datetime | None = None,
    form=None,
    on_phase=None,
) -> dict:
    """Restore `copy_id` into `root` and keep the current data as its own copy (_make_safety_copy). The caller stops the
    engine first and lets nothing write to the database meanwhile. Never raises. `ok` False means that the current data
    is as it was, except with `changed`: then the swap could not be taken back now, and the next start does it. One log
    line says how the restore ended."""
    root = Path(root).resolve()
    when = now or datetime.now()
    fmt = form if form is not None else win_format.current()
    phase = on_phase or (lambda _name: None)
    try:
        handle = lock.acquire(root / backup.RUN_LOCK)
    except Exception as exc:
        _log(f"lock failed ({backup._err_tag(exc)})")
        return {"ok": False, "message": "Couldn't start the restore right now. Try again."}
    if handle is None:
        return _refused("A backup is running right now. Try again in a moment.")

    try:
        try:
            earlier = _recover(root)
            if earlier is not None:
                _log(earlier)
        except Exception as exc:
            _log(f"an earlier restore is not finished ({backup._err_tag(exc)})")
            return {"ok": False, "message": NOT_FINISHED}
        try:
            copy_dir, copy_counts, err = validate_copy(cfg, root, copy_id, kind=kind, look_in=look_in)
            if err or copy_dir is None or copy_counts is None:
                return _refused(err or "That backup copy couldn't be restored.")
            before_counts = db_counts(root / backup.DB_NAME, immutable=False)
            current_bytes = backup._source_bytes(root / backup.DB_NAME) if fsutil.is_file(root / backup.DB_NAME) else 0
            copy_bytes = _copy_size_bytes(copy_dir)
            need = current_bytes + copy_bytes + max(copy_bytes, 4 * backup.MB)
            try:
                free = shutil.disk_usage(root).free
            except OSError as exc:
                _log(f"space check failed ({backup._err_tag(exc)})")
                return {"ok": False, "message": "Couldn't check free disk space on your data drive."}
            if free < need:
                return _refused(f"Not enough free space on your data drive ({free / backup.MB:.0f} MB free, "
                                f"{need / backup.MB:.0f} MB needed).")
            safety_dir, can_undo = _make_safety_copy(root, when)
            phase("after_safety")
            stage = _stage_incoming(root, copy_dir, when, copy_counts, kind)
            phase("after_stage")
            state = {"safety": safety_dir.name, "stage": stage.name, "source": copy_id, "kind": kind}
            fsutil.publish_text(root / JOURNAL_FILE, json.dumps(state))
            phase("before_swap")
            _swap(root, stage, phase)
        except Exception as exc:
            try:
                _recover(root)
            except Exception as again:
                _log(f"not finished ({backup._err_tag(exc)}), and not taken back yet ({backup._err_tag(again)}): "
                     "the next start puts the data back")
                return {"ok": False, "changed": True, "message": NOT_FINISHED}
            _log(f"failed ({backup._err_tag(exc)}): the current data was not changed")
            return {"ok": False, "message": NOT_CHANGED}
        try:
            _finish(root, state)
        except OSError as exc:  # The data is in its place: the next start removes the rest
            _log(f"cleanup waits for the next start ({backup._err_tag(exc)})")

        stamp_dt = _parse_safety_stamp(copy_id) if kind == "safety" else backup._parse_stamp(copy_id)
        restored_time = timeutil.day_clock_text(stamp_dt, when, fmt) if stamp_dt else copy_id
        _log(f"restored {copy_id} ({copy_counts['matches']} matches, {copy_counts['journal']} journal); "
             f"previous kept in {safety_dir.name}")
        return {
            "ok": True,
            "kind": kind,
            "restored_id": copy_id,
            "restored_time": restored_time,
            "restored": copy_counts,
            "previous": before_counts,
            "safety_id": safety_dir.name,
            "can_undo": can_undo,
        }
    finally:
        _release(handle)
