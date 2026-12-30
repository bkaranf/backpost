"""The journal. Before play the user records the play session's mood, substances and hours of sleep; the
stats show win rate, +/- MMR per game, MMR gained in 2v2, 3v3 and 1v1, and total MMR gain with its running series, in
one table over all ranked playlists. Data stays in the Backpost database (schema steps 12 and 13).

The entry is keyed to the play session (one Rocket League run in rl_sessions, 's:<id>'), not the calendar day. While a
session is open (its rl_sessions row has no ended_at) the current entry is that session's. With no session open the
current entry is a blank entry for the next session, stored under NEXT_KEY: when the next session starts in the
same app run it becomes that session's entry (move_next). The app clears NEXT_KEY at a tray quit and at each start
that is not an update restart (clear_next), so the entry lives for one app run. A restore of a backup copy leaves no
entry for the next session, and Undo brings back the one from before the restore. A save never
touches a session that has ended. Older calendar-day rows (session_key IS NULL) stay in the database; they no longer
count as a session's current entry or for the reminders, and the stats still read them for the sessions of their day.

Complete = all three fields (mood, substances, sleep). An incomplete session's games stay out of the Journal stats
until all three are recorded. With `journal_reminders` off: no notice, no incomplete state shown, and no tab dot.

The engine side (`Tracker`) runs on the overlay thread: two notices only (menu at game start, and the last one after
the first ranked game), once per play session; no Windows notification. With `journal_enabled` off nothing fires and
nothing is marked; the stored entries stay. Each prompt is spent once per play session (stored), so an engine
restart does not ask again.
"""
from __future__ import annotations

import queue
import sqlite3
import time
import zlib
from bisect import bisect_left
from datetime import datetime, timedelta
from pathlib import Path

from backpost import db
from backpost.logutil import warn

MOODS = ("Very low", "Low", "OK", "Good", "Very good")  # levels 1..5, low to high
NONE = "none"  # the fixed, exclusive "None" pick: recorded, no substance
NONE_LABEL = "None"
NAME_MAX = 40
NAMES_MAX = 12
SLEEP_MAX = 16.0
FIELDS = ("mood", "substances", "sleep")
SLEEP_GROUPS = (("Under 6 h", 0, 11), ("6 or 6.5 h", 12, 13), ("7 or 7.5 h", 14, 15), ("8 h or more", 16, 32))  # half h
SESSION_PREFIX = "s:"
NEXT_KEY = "next"  # blank entry saved while Rocket League is closed (session_key IS NULL); lives for one app run

# Marks of a session (journal_marks.mark)
MARK_RL = "rl"  # Rocket League ran in this session (the tab dot's condition)
MARK_START = "start"  # the start prompt is spent
MARK_POPUP = "popup"  # the first-game popup is spent

# The tiers of a row and a cell (too few games to show: <5 games or <2 sessions; full colour from 15 games on 3)
FLOOR_GAMES, FLOOR_SESSIONS = 5, 2
FULL_GAMES, FULL_SESSIONS = 15, 3
RANKED_PLAYLISTS = (11, 13, 10)  # 2v2, 3v3, 1v1
PLAYLIST_COLUMNS = ((11, "mmr_2v2"), (13, "mmr_3v3"), (10, "mmr_1v1"))
TOTAL_COLUMNS = ("mmr_2v2", "mmr_3v3", "mmr_1v1", "mmr_total")
COLUMNS = ("win", "mmr", "mmr_2v2", "mmr_3v3", "mmr_1v1", "mmr_total")
MMR_MATCH_GAP_S = 1200.0  # a listed match (psynet_matches) goes to the nearest counted game within 20 minutes

INCOMPLETE_NOTE = "Journal entry not complete. This session's matches stay out of the Journal stats until it is."
SAVE_FAULT = "Couldn't save the journal."
READ_FAULT = "The Journal didn't load."
NAME_TAKEN = "That name is in the list."
NAME_LENGTH = f"Use 1 to {NAME_MAX} characters."
NAMES_FULL = f"The list holds {NAMES_MAX} names at most."

DUE_START_LINE = "journal: start prompt due"
DUE_POPUP_LINE = "journal: first-game popup due"
MATCH_PHASES = ("countdown", "live", "replay")
TRACKER_LOCK_WAIT_S = 0.25  # the overlay thread's longest wait on a locked database
READ_TIMEOUT_S = 2.0  # shared read-only SQLite busy timeout (seconds) for UI reads
# Two overlay notices only, once per play session; no Windows notification
NOTICE_SHOW_S = {"start": 10.0, "popup": 5.0}  # on-screen seconds until the prompt is spent
NOTICE_PHASES = {"start": ("menu",), "popup": ("ended", "menu")}
NOTICE_TITLE = "Journal: session entry not complete"
NOTICE_START_LINE = "Mood, substances, sleep"
NOTICE_POPUP_TITLE = "Journal: last reminder"
NOTICE_POPUP_LINE = "Fill it in now, or this session has no journal entry."
NOTICE_HINT = "Open Backpost, Journal"


class JournalError(ValueError):
    """A refused change: `code` ("name_taken", "name_length", "names_full", "unknown_name", "bad_value") and the
    user's words in `text`."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code, self.text = code, text


class Unavailable(RuntimeError):
    """The database is not at this build's schema (the engine migrates it, never the app) or has no journal tables."""


# ---------------------------------------------------------------- the session and the connection
def local_now() -> datetime:
    return datetime.now().astimezone()


def day_of(now: datetime | None = None, tz=None) -> str:
    """The local calendar date 'YYYY-MM-DD' of `now` (default: now), with the zone rule of that instant. Kept for
    legacy day-entry lookup and callers before session keys exist."""
    when = now if now is not None else local_now()
    if when.tzinfo is not None:
        when = when.astimezone(tz)
    return when.date().isoformat()


def session_key(session_id: int) -> str:
    """Canonical journal key for one Rocket League run (rl_sessions.id): 's:<id>'."""
    return f"{SESSION_PREFIX}{int(session_id)}"


def is_session_key(key: str | None) -> bool:
    return isinstance(key, str) and key.startswith(SESSION_PREFIX)


def _session_id(key: str) -> int | None:
    if not is_session_key(key):
        return None
    tail = key[len(SESSION_PREFIX):]
    return int(tail) if tail.isdigit() else None


def current_session(con) -> str | None:
    """The open play session's key ('s:<id>' of the newest rl_sessions row with ended_at NULL), or None when no
    session is open."""
    row = con.execute("SELECT id, ended_at FROM rl_sessions ORDER BY id DESC LIMIT 1").fetchone()
    return session_key(row[0]) if row is not None and row[1] is None else None


def session_of(con, now: datetime | None = None, tz=None) -> str:
    """The current journal key: the open Rocket League play session ('s:<id>'), or NEXT_KEY when no session is open."""
    return current_session(con) or NEXT_KEY


def live_session_of(con, now: datetime | None = None, tz=None) -> str | None:
    """The key the engine marks while Rocket League is up: the open play session ('s:<id>'), or None while no open
    rl_sessions row exists (nothing is marked or spent on an ended run or NEXT_KEY)."""
    return current_session(con)


def open_write(path, timeout: float = 2.0) -> sqlite3.Connection:
    """A plain read-write connection for a journal write. Never migrates and never creates a file: a missing file or
    one at another schema version raises Unavailable (db.connect would migrate and back up). A commit copies nothing
    from the -wal file into the database (the engine does that): the app writes here before any check read the file."""
    file = Path(path)
    if not file.is_file():
        raise Unavailable(f"no database at {file}")
    con = sqlite3.connect(str(file), timeout=timeout)
    try:
        con.execute("PRAGMA wal_autocheckpoint = 0")
        version = db.schema_version(con)
        if version != db.SCHEMA_VERSION:
            raise Unavailable(f"database at v{version}, this build writes the journal at v{db.SCHEMA_VERSION}")
    except BaseException:
        db.close_unwritten(con)
        raise
    return con


def open_read(path, timeout: float = READ_TIMEOUT_S) -> sqlite3.Connection:
    """A `mode=ro` connection (db.connect_readonly); Unavailable when the file has no journal tables."""
    con = db.connect_readonly(path, timeout=timeout)
    if not has_tables(con):
        con.close()
        raise Unavailable("no journal tables (schema step 12 not applied)")
    return con


def has_tables(con) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'journal_days'").fetchone() \
        is not None


def _has_session_col(con) -> bool:
    return "session_key" in {r[1] for r in con.execute("PRAGMA table_info(journal_days)")}


# ---------------------------------------------------------------- the names
def names(con, *, removed: bool = False) -> list[dict]:
    """The user's list in its order: [{"id", "name"}]; with `removed` the removed ones too (each with "removed")."""
    sql = "SELECT id, name, removed FROM journal_names" + ("" if removed else " WHERE removed = 0") + \
          " ORDER BY position, id"
    out = []
    for nid, name, gone in con.execute(sql):
        row = {"id": int(nid), "name": name}
        if removed:
            row["removed"] = bool(gone)
        out.append(row)
    return out


def _clean_name(name) -> str:
    text = " ".join(str(name or "").split())
    if not 1 <= len(text) <= NAME_MAX:
        raise JournalError("name_length", NAME_LENGTH)
    return text


def _check_free(con, text: str, skip_id: int | None = None) -> None:
    """Refuse "None" and a name the list holds. With `skip_id` (a rename) a removed name's label is refused too, so
    two groups never share one label in the stats."""
    if text.casefold() == NONE_LABEL.casefold():
        raise JournalError("name_taken", NAME_TAKEN)
    for row in names(con, removed=skip_id is not None):
        if row["id"] != skip_id and row["name"].casefold() == text.casefold():
            raise JournalError("name_taken", NAME_TAKEN)


def _removed_named(con, text: str) -> int | None:
    for row in names(con, removed=True):
        if row["removed"] and row["name"].casefold() == text.casefold():
            return row["id"]
    return None


def add_name(con, name) -> dict:
    """Add a name at the end of the list. Refused: an empty, too long or double name ("None" too), a 13th name.
    A name equal to a removed one brings that one back (the same id, so its sessions join): no second
    group with the same label. No commit: the caller owns the transaction."""
    text = _clean_name(name)
    _check_free(con, text)
    if len(names(con)) >= NAMES_MAX:
        raise JournalError("names_full", NAMES_FULL)
    last = con.execute("SELECT COALESCE(MAX(position), -1) FROM journal_names").fetchone()[0]
    back = _removed_named(con, text)
    if back is not None:
        con.execute("UPDATE journal_names SET name = ?, position = ?, removed = 0 WHERE id = ?",
                    (text, int(last) + 1, back))
        return {"id": back, "name": text}
    cur = con.execute("INSERT INTO journal_names (name, position) VALUES (?, ?)", (text, int(last) + 1))
    return {"id": int(cur.lastrowid), "name": text}


def _active(con, name_id) -> int:
    try:
        nid = int(name_id)
    except (TypeError, ValueError):
        raise JournalError("unknown_name", "That name is not in the list.") from None
    if con.execute("SELECT 1 FROM journal_names WHERE id = ? AND removed = 0", (nid,)).fetchone() is None:
        raise JournalError("unknown_name", "That name is not in the list.")
    return nid


def rename_name(con, name_id, name) -> dict:
    """A new name for the same group (the id stays, so its recorded sessions stay with it). No commit."""
    nid = _active(con, name_id)
    text = _clean_name(name)
    _check_free(con, text, skip_id=nid)
    con.execute("UPDATE journal_names SET name = ? WHERE id = ?", (text, nid))
    return {"id": nid, "name": text}


def remove_name(con, name_id) -> None:
    """The name leaves the list; its row stays (removed), so its recorded sessions stay in the stats under its last
    name. No commit."""
    nid = _active(con, name_id)
    con.execute("UPDATE journal_names SET removed = 1 WHERE id = ?", (nid,))


# ---------------------------------------------------------------- the entry
def _session_day(con, key: str) -> str | None:
    """Local calendar date of the rl_sessions row named by `key` ('s:<id>'), or None."""
    sid = _session_id(key)
    if sid is None:
        return None
    row = con.execute("SELECT started_at FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
    if row is None or not row[0]:
        return None
    from backpost.focus import stored_local
    when = stored_local(row[0])
    return day_of(when) if when is not None else None


def _open_session_started(con, key: str) -> str | None:
    """`started_at` of open rl_sessions row `key` ('s:<id>' with ended_at NULL), or None."""
    sid = _session_id(key)
    if sid is None:
        return None
    row = con.execute("SELECT started_at FROM rl_sessions WHERE id = ? AND ended_at IS NULL", (sid,)).fetchone()
    return row[0] if row is not None and row[0] else None


def _next_fresh(con, key: str):
    """Read-only resolution: when `key` is an open session and a NEXT_KEY entry exists, return that NEXT_KEY row
    (without writing)."""
    if _open_session_started(con, key) is None:
        return None
    if _has_session_col(con):
        row = con.execute(
            "SELECT day, mood, sleep_half, substances, session_key, updated_at FROM journal_days "
            "WHERE day = ? LIMIT 1", (NEXT_KEY,),
        ).fetchone()
    else:
        row = con.execute(
            "SELECT day, mood, sleep_half, substances, NULL, updated_at FROM journal_days "
            "WHERE day = ? LIMIT 1", (NEXT_KEY,),
        ).fetchone()
    return None if row is None else row[:5]


def _next_stored(con) -> bool:
    """True when any NEXT_KEY row exists in journal_days, journal_day_names or journal_marks."""
    return con.execute(
        "SELECT 1 FROM journal_days WHERE day = ? UNION ALL SELECT 1 FROM journal_day_names WHERE day = ? "
        "UNION ALL SELECT 1 FROM journal_marks WHERE day = ? LIMIT 1", (NEXT_KEY, NEXT_KEY, NEXT_KEY)).fetchone() \
        is not None


def move_next(con, key: str) -> bool:
    """Move or drop the NEXT_KEY entry when open session `key` has started. Idempotent; no commit: the caller commits.
    Writes nothing and takes no lock when nothing is stored under NEXT_KEY; else it runs in the caller's open
    transaction, or opens one with BEGIN IMMEDIATE before it reads (the caller's commit or rollback closes it).
    NEXT_KEY's row, its names and its marks become `key`'s (names or marks with no row are dropped), whenever it was
    saved: the app clears NEXT_KEY between app runs (clear_next). When `key` already has its own row (a save beat the
    move), that row wins whole (its names stay as they are) and NEXT_KEY is dropped; the marks still move. Inserts are INSERT OR
    IGNORE (the overlay thread, the watch loop and the app's save may race). Deletes only rows whose day is NEXT_KEY.
    True when it changed something."""
    started = _open_session_started(con, key)
    if started is None:
        return False
    if not con.in_transaction:
        if not _next_stored(con):
            return False  # the common case: nothing to move, no write lock taken
        # One writer transaction from the read on: the overlay thread, the watch loop and a save may race; without it
        # the reads below would run outside the transaction their writes open
        con.execute("BEGIN IMMEDIATE")
        started = _open_session_started(con, key)
        if started is None:
            return False
    row = con.execute("SELECT mood, sleep_half, substances, updated_at FROM journal_days WHERE day = ? LIMIT 1",
                      (NEXT_KEY,)).fetchone()
    has_links = con.execute(
        "SELECT 1 FROM journal_day_names WHERE day = ? UNION ALL SELECT 1 FROM journal_marks WHERE day = ? LIMIT 1",
        (NEXT_KEY, NEXT_KEY)).fetchone() is not None
    if row is None and not has_links:
        return False
    if row is not None:
        mood, half, subs, updated_at = row
        if _has_session_col(con):
            own = con.execute("SELECT 1 FROM journal_days WHERE session_key = ? OR day = ? LIMIT 1",
                              (key, key)).fetchone()
            if own is None:
                con.execute("INSERT OR IGNORE INTO journal_days (day, mood, sleep_half, substances, updated_at, "
                            "session_key) VALUES (?, ?, ?, ?, ?, ?)", (key, mood, half, subs, updated_at, key))
        else:
            own = con.execute("SELECT 1 FROM journal_days WHERE day = ? LIMIT 1", (key,)).fetchone()
            if own is None:
                con.execute("INSERT OR IGNORE INTO journal_days (day, mood, sleep_half, substances, updated_at) "
                            "VALUES (?, ?, ?, ?, ?)", (key, mood, half, subs, updated_at))
        if own is None:
            con.execute("INSERT OR IGNORE INTO journal_day_names (day, name_id) "
                        "SELECT ?, name_id FROM journal_day_names WHERE day = ?", (key, NEXT_KEY))
        con.execute("INSERT OR IGNORE INTO journal_marks (day, mark, at) "
                    "SELECT ?, mark, at FROM journal_marks WHERE day = ?", (key, NEXT_KEY))
    con.execute("DELETE FROM journal_day_names WHERE day = ?", (NEXT_KEY,))
    con.execute("DELETE FROM journal_marks WHERE day = ?", (NEXT_KEY,))
    con.execute("DELETE FROM journal_days WHERE day = ?", (NEXT_KEY,))
    return True


def saved_entries(con) -> int:
    """How many entries the player saved, without the one that waits under NEXT_KEY. 0 in a schema with no Journal."""
    if con.execute("PRAGMA table_info(journal_days)").fetchone() is None:
        return 0
    return int(con.execute("SELECT COUNT(*) FROM journal_days WHERE day != ?", (NEXT_KEY,)).fetchone()[0])


def clear_next(con) -> int:
    """Delete the NEXT_KEY entry (its row, its names and its marks) in one writer transaction; only rows whose
    day is NEXT_KEY, never a session's row or an old calendar-day row. No commit: the caller commits (opens BEGIN
    IMMEDIATE when the caller has no transaction open). The number of rows deleted."""
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    gone = 0
    for table in ("journal_day_names", "journal_marks", "journal_days"):
        gone += con.execute(f"DELETE FROM {table} WHERE day = ?", (NEXT_KEY,)).rowcount
    return gone


def _has_old_day_row(con, key: str) -> bool:
    """True when the start day of session `key` has an old calendar-day row (session_key IS NULL): the stats read it
    for that session's games while the session has no row of its own."""
    start_day = _session_day(con, key)
    if start_day is None:
        return False
    sql = "SELECT 1 FROM journal_days WHERE day = ?" + (" AND session_key IS NULL" if _has_session_col(con) else "")
    return con.execute(sql + " LIMIT 1", (start_day,)).fetchone() is not None


def _find_entry_row(con, key: str):
    """Find the journal_days row for `key` (session key 's:<id>', NEXT_KEY, or legacy 'YYYY-MM-DD'). For an open
    session key without its own row, resolve the NEXT_KEY entry without writing. Old
    calendar-day rows never count as a session's current entry."""
    has_col = _has_session_col(con)
    if has_col:
        row = con.execute(
            "SELECT day, mood, sleep_half, substances, session_key FROM journal_days "
            "WHERE session_key = ? OR day = ? ORDER BY CASE WHEN session_key = ? THEN 0 ELSE 1 END LIMIT 1",
            (key, key, key),
        ).fetchone()
    else:
        row = con.execute(
            "SELECT day, mood, sleep_half, substances, NULL FROM journal_days WHERE day = ? LIMIT 1",
            (key,),
        ).fetchone()
    if row is not None or not is_session_key(key):
        return row
    return _next_fresh(con, key)


def _build_entry(day: str, skey: str | None, mood, picked, sleep, reminders: bool) -> dict:
    count = sum(v is not None for v in (mood, picked, sleep))
    complete = count == 3
    incomplete = (not complete) and bool(reminders)
    state = "recorded" if complete else ("empty" if count == 0 else "partial")
    words = "Recorded" if complete else (f"{count} of 3 recorded" if reminders else "")
    note = INCOMPLETE_NOTE if incomplete else None
    return {
        "day": day,
        "session_key": skey if skey is not None else (day if is_session_key(day) else None),
        "mood": mood,
        "substances": picked,
        "sleep": sleep,
        "recorded": count,
        "complete": complete,
        "incomplete": incomplete,
        "state": state,
        "words": words,
        "note": note,
    }


def empty_entry(*, reminders: bool = True) -> dict:
    """Blank NEXT_KEY entry before backpost.db exists on a first start."""
    return _build_entry(NEXT_KEY, None, None, None, None, reminders)


def entry(con, day: str, *, reminders: bool = True) -> dict:
    """The entry of `day` (a session key 's:<id>' or legacy 'YYYY-MM-DD'): {"day", "session_key", "mood",
    "substances", "sleep", "recorded" (0-3), "complete", "incomplete", "state", "words", "note"}.
    `substances`: None, ["none"] or the name ids in the list's order. Complete = all 3 fields. When `reminders` is
    False, no incomplete state or note is shown."""
    row = _find_entry_row(con, day)
    row_key, mood, half, subs, skey = row if row else (day, None, None, None, None)
    picked = None
    if subs is not None:
        ids = [int(r[0]) for r in con.execute(
            "SELECT d.name_id FROM journal_day_names d JOIN journal_names n ON n.id = d.name_id WHERE d.day = ? "
            "ORDER BY n.position, n.id", (row_key,))]
        picked = ids if ids else [NONE]
    sleep = None if half is None else half / 2
    return _build_entry(day, skey, mood, picked, sleep, reminders)


def is_complete(con, day: str) -> bool:
    """True only when all three fields (mood, substances, sleep) are recorded."""
    return entry(con, day)["complete"]


def _mood(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not 1 <= value <= 5:
        raise JournalError("bad_value", "Mood is 1 to 5.")
    return int(value)


def _sleep_half(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= SLEEP_MAX \
            or value * 2 != int(value * 2):
        raise JournalError("bad_value", "Sleep is 0 to 16 hours in steps of 0.5.")
    return int(value * 2)


def _substances(con, value):
    """None for not recorded (None or []), [] for "none", else the checked ids."""
    if value is None or value == []:
        return None
    if not isinstance(value, (list, tuple)):
        raise JournalError("bad_value", "Substances are a list.")
    if NONE in value:
        if len(value) > 1:
            raise JournalError("bad_value", "None stands alone.")
        return []
    return sorted({_known(con, v) for v in value})


def _known(con, name_id) -> int:
    """A name id of the list, removed ones too: a form opened before a removal still saves its
    pick, and the removed name stays on that entry and in the stats under its last name. An unknown id is refused."""
    try:
        nid = int(name_id)
    except (TypeError, ValueError):
        raise JournalError("unknown_name", "That name is not in the list.") from None
    if con.execute("SELECT 1 FROM journal_names WHERE id = ?", (nid,)).fetchone() is None:
        raise JournalError("unknown_name", "That name is not in the list.")
    return nid


def _removed_on(con, day: str) -> set[int]:
    """The removed names on `day`'s entry."""
    return {int(r[0]) for r in con.execute(
        "SELECT d.name_id FROM journal_day_names d JOIN journal_names n ON n.id = d.name_id "
        "WHERE d.day = ? AND n.removed = 1", (day,))}


def save(con, day: str, field: str, value, now: datetime | None = None, *, reminders: bool = True) -> dict:
    """Set one field of `day`'s entry (each pick is saved at once); a None value removes the pick. An entry left with
    no field is removed. For an open session key, moves/drops any NEXT_KEY entry first in the same transaction.
    Returns the entry. No commit: the caller owns the transaction."""
    if field not in FIELDS:
        raise JournalError("bad_value", f"Unknown field {field!r}.")
    if is_session_key(day):
        move_next(con, day)
    current = entry(con, day, reminders=reminders)
    found = _find_entry_row(con, day)
    source = found[0] if found is not None else day
    mood = _mood(value) if field == "mood" else current["mood"]
    half = _sleep_half(value) if field == "sleep" else (None if current["sleep"] is None
                                                        else int(current["sleep"] * 2))
    if field == "substances":
        subs = _substances(con, value)
        if subs != []:  # a pick of names (or none left): the removed names already on the entry stay:
            # the picker cannot show them, so a save of the shown chips never drops them. "None" is
            # the user's own act and clears every name.
            kept = _removed_on(con, source)
            if kept:
                subs = sorted(set(subs or []) | kept)
    else:
        old = current["substances"]
        subs = None if old is None else [] if old == [NONE] else list(old)
    if mood is None and half is None and subs is None:
        con.execute("DELETE FROM journal_day_names WHERE day = ?", (day,))
        if not (is_session_key(day) and _has_old_day_row(con, day)):
            con.execute("DELETE FROM journal_days WHERE day = ?", (day,))
            return entry(con, day, reminders=reminders)
        # else: an empty row of the session keeps the stats off its start day's old entry (written below, all NULL)
    stamp = (now or local_now()).astimezone().isoformat(timespec="seconds")
    skey = day if is_session_key(day) else None
    if _has_session_col(con):
        con.execute(
            "INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at, session_key) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET mood = excluded.mood, sleep_half = excluded.sleep_half, "
            "substances = excluded.substances, updated_at = excluded.updated_at, "
            "session_key = COALESCE(excluded.session_key, journal_days.session_key)",
            (day, mood, half, None if subs is None else (1 if subs else 0), stamp, skey),
        )
    else:
        con.execute(
            "INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET mood = excluded.mood, sleep_half = excluded.sleep_half, "
            "substances = excluded.substances, updated_at = excluded.updated_at",
            (day, mood, half, None if subs is None else (1 if subs else 0), stamp),
        )
    if field == "substances" or (subs and not con.execute(
            "SELECT 1 FROM journal_day_names WHERE day = ? LIMIT 1", (day,)).fetchone()):
        con.execute("DELETE FROM journal_day_names WHERE day = ?", (day,))
        con.executemany("INSERT INTO journal_day_names (day, name_id) VALUES (?, ?)", [(day, i) for i in subs or []])
    return entry(con, day, reminders=reminders)


# ---------------------------------------------------------------- the session marks
def mark(con, day: str, kind: str, now: datetime | None = None) -> bool:
    """Set a mark of `day` (session key or legacy day) once; True when it is new. No commit."""
    stamp = (now or local_now()).astimezone().isoformat(timespec="seconds")
    cur = con.execute("INSERT OR IGNORE INTO journal_marks (day, mark, at) VALUES (?, ?, ?)", (day, kind, stamp))
    return cur.rowcount > 0


def has_mark(con, day: str, kind: str) -> bool:
    return con.execute("SELECT 1 FROM journal_marks WHERE day = ? AND mark = ?", (day, kind)).fetchone() is not None


def setup_dot(con, day: str, *, reminders: bool = True, enabled: bool = True) -> bool:
    """The tab dot for the journal: lit when Rocket League started in this session and the entry is not complete
    (all three fields). Off when `enabled` or `reminders` is False, or with no open session (NEXT_KEY)."""
    if not enabled or not reminders or day == NEXT_KEY:
        return False
    return has_mark(con, day, MARK_RL) and not is_complete(con, day)


def start_due(con, day: str, *, reminders: bool = True, enabled: bool = True) -> bool:
    return (bool(enabled) and bool(reminders) and not is_complete(con, day)
            and not has_mark(con, day, MARK_START) and not has_mark(con, day, MARK_POPUP))


def popup_due(con, day: str, *, reminders: bool = True, enabled: bool = True) -> bool:
    return bool(enabled) and bool(reminders) and not is_complete(con, day) and not has_mark(con, day, MARK_POPUP)


# ---------------------------------------------------------------- the engine side
class Tracker:
    """The overlay thread's journal state. `due` is the prompt to show now ("start", "popup" or None); the overlay
    surfaces read it. Two notices only (menu at game start, after the first ranked game), once per play session; no
    Windows notification. Each call opens its own short connection to `db_path` (the overlay thread has none), never
    migrates, and never raises: a database fault gives one warning line and no prompt."""

    def __init__(self, db_path, clock=local_now, log=print, opener=None, reminders: bool = True,
                 enabled: bool = True):
        # A short lock wait: the overlay thread must not stall on a busy database (a failed step retries next check)
        opener = opener or (lambda path: open_write(path, timeout=TRACKER_LOCK_WAIT_S))
        self.db_path = db_path
        self.clock, self.log, self._open = clock, log, opener
        self.reminders = reminders  # bool or () -> bool
        self.enabled = enabled  # bool or () -> bool
        self.due: str | None = None
        self._rl_key: str | None = None  # the session whose start prompt check has run with reminders on
        self._due_key: str | None = None  # the session `due` belongs to: a prompt never crosses into a new session
        self._marked: str | None = None  # the session mark_day (the watch loop) handled
        self._marked_on = False  # the Journal was on when mark_day handled it (so MARK_RL is stored)
        self._rl_marked: str | None = None  # the session rl_check stored MARK_RL on (one write per session)
        self._was_up = False  # watch loop saw Rocket League up on the last turn
        self._ended: queue.SimpleQueue = queue.SimpleQueue()  # counted ranked match ends from the live thread
        self._shown: str | None = None  # the notice kind on screen (notice_step)
        self._shown_at: float | None = None  # the monotonic time its on-screen count last moved
        self._shown_for = 0.0  # its seconds on screen
        self._notice_spent = False  # its on-screen time was stored as spent
        self._count_kind: str | None = None  # the prompt the count belongs to

    def is_enabled(self) -> bool:
        return bool(self.enabled()) if callable(self.enabled) else bool(self.enabled)

    def _reminders_on(self) -> bool:
        if not self.is_enabled():
            return False
        return bool(self.reminders()) if callable(self.reminders) else bool(self.reminders)

    def _set_due(self, kind: str, key: str, line: str) -> None:
        self.due, self._due_key = kind, key
        self.log(line)

    def _mark_key(self, con) -> str | None:
        """The session a spend is stored on: the due prompt's own session while one is due, else the open session
        (None while the new run's row is not in yet)."""
        if self.due is not None and self._due_key is not None:
            return self._due_key
        return live_session_of(con, self.clock())

    def _drop_stale(self, key: str) -> None:
        """A prompt of an earlier play session is dropped when a new session starts."""
        if self.due is not None and self._due_key != key:
            self.due = None

    def mark_day(self, up: bool) -> None:
        """Watch loop (watcher._loop, each turn): the Rocket League process ran in this session, so the session gets
        MARK_RL (the tab dot), also with the overlay off or Live stats off. No prompt here. Off when Journal is
        disabled. One write per Rocket League run; a failed write is tried again at the next turn. Never raises."""
        if not up:
            self._was_up = False
            return
        enabled = self.is_enabled()
        if self._was_up and self._marked is not None and (self._marked_on or not enabled):
            return

        def step(con):
            key = live_session_of(con, self.clock())
            if key is not None:  # None: the new run's row is not in yet; the next turn tries again
                move_next(con, key)  # also with the overlay off: the entry saved before play joins its session
                if enabled:
                    mark(con, key, MARK_RL, self.clock())
            return key
        key = self._with("rl session", step)
        if key is not None:
            self._marked, self._marked_on = key, enabled
            self._was_up = True

    def _with(self, what: str, fn):
        try:
            con = self._open(self.db_path)
        except Exception as exc:
            warn("journal", exc, what, once=f"journal-{what}")
            return None
        try:
            out = fn(con)
            con.commit()
            return out
        except Exception as exc:
            warn("journal", exc, what, once=f"journal-{what}")
            return None
        finally:
            con.close()

    def _db_stamp(self) -> tuple:
        """Lightweight (mtime_ns, size) of the database and its -wal file so rl_check skips opening SQLite when
        settled and nothing has written to the database."""
        p = Path(self.db_path)
        out = []
        for path in (p, p.with_name(p.name + "-wal")):
            if not path.is_file():
                out.append(None)
                continue
            try:
                st = path.stat()
                out.append((st.st_mtime_ns, st.st_size))
            except OSError as exc:
                warn("journal", exc, "db stamp", once="journal-db-stamp")
                out.append(None)
        return tuple(out)

    def rl_check(self, up: bool, phase: str = "unknown") -> None:
        """Each Rocket League check (overlay._check_rl_closed). Only a check that saw the game (`up`) counts. Always
        moves/drops NEXT_KEY for the new session first (even with reminders or Journal off). When enabled, stores
        MARK_RL and makes the start prompt due when reminders are on, the entry is not complete, and no prompt is
        spent. In a match (Backpost started mid-match) the start prompt is spent instead."""
        if not up:
            self._rl_settled = None
            return
        enabled = self.is_enabled()
        on = self._reminders_on()
        if not on:
            self.due = None
        settled = getattr(self, "_rl_settled", None)
        if self.due is None and settled is not None and settled[:2] == (enabled, on):
            if phase in MATCH_PHASES:
                return
            stamp = self._db_stamp()
            if settled[2] == stamp:
                return
        else:
            stamp = self._db_stamp()

        def step(con):
            key = live_session_of(con, self.clock())
            if key is None:  # the new run's row is not in yet: no mark, no prompt; the next check tries again
                return (None, "wait")
            move_next(con, key)  # before the completeness test, also with reminders or the Journal off
            if not enabled:
                return (key, "off")
            if key != self._rl_marked:
                mark(con, key, MARK_RL, self.clock())
            if not on:
                return (key, "quiet")
            if key == self._rl_key:
                if self.due is not None and is_complete(con, key):
                    return (key, "clear")
                return (key, "same")
            if phase in MATCH_PHASES:
                mark(con, key, MARK_START, self.clock())
                return (key, False)
            return (key, start_due(con, key, reminders=True))

        res = self._with("rl mark", step)
        if res is None:
            return
        key, outcome = res
        if outcome == "wait":  # a prompt still due belongs to the ended run: it never crosses into the new one
            self.due = None
            return
        self._drop_stale(key)
        if outcome != "off":
            self._rl_marked = key
        if outcome in ("off", "quiet"):
            self.due = None
            self._rl_settled = (enabled, on, stamp)
            return
        if outcome == "clear":
            self.due = None
            self._rl_settled = (enabled, on, stamp)
            return
        if outcome == "same":
            if self.due is None:
                self._rl_settled = (enabled, on, stamp)
            return
        self._rl_key = key
        if outcome and self.due is None:
            self._set_due("start", key, DUE_START_LINE)
        elif self.due is None:
            self._rl_settled = (enabled, on, stamp)

    def match_ended(self, state) -> None:
        """Live thread: a counted ranked match ended (the caller applied watcher.counted_match). Only queued here;
        `step` on the overlay thread decides. A match outside RANKED_PLAYLISTS (casual, or no playlist known) is
        ignored."""
        if getattr(state, "playlist_id", None) not in RANKED_PLAYLISTS:
            return
        self._ended.put(getattr(state, "match_guid", None))

    def step(self, phase: str) -> None:
        """Overlay thread, each tick. A match start spends a due start prompt and hides a due popup (a popup not yet
        spent comes back after the next ranked game); a queued ranked match end makes the popup due when Journal and
        reminders are on, the session entry is not complete, and the popup is not spent."""
        ended = False
        while not self._ended.empty():  # only this thread takes from the queue
            self._ended.get_nowait()
            ended = True
        if not self._reminders_on():
            self.due = None
            return
        if phase in MATCH_PHASES:
            if self.due == "start":
                self.spend(MARK_START)
            elif self.due == "popup":
                self.due = None
        if ended:
            def check(con):
                key = live_session_of(con, self.clock())
                if key is not None:
                    move_next(con, key)
                return (key, key is not None and popup_due(con, key, reminders=True))
            res = self._with("popup check", check)
            if res is not None and res[0] is not None:
                key, due = res
                self._drop_stale(key)
                if due:
                    if self.due == "start":  # the start prompt is gone with the first ranked game
                        self.spend(MARK_START)
                    self._set_due("popup", key, DUE_POPUP_LINE)

    def spend(self, kind: str) -> None:
        """A prompt is spent for this play session (its time on screen or a match start): stored when Journal is
        enabled, and no longer due."""
        if self.is_enabled():
            def _mark(con):
                key = self._mark_key(con)
                if key is not None:
                    mark(con, key, kind, self.clock())
            self._with("spend", _mark)
        if self.due == {MARK_START: "start", MARK_POPUP: "popup"}.get(kind):
            self.due = None

    # ----- the overlay notice: the start prompt and the first-ranked-game popup over the game (no Windows notification)
    def notice_view(self, kind: str) -> dict:
        """The notice's data for the overlay surface (JournalNotice.tsx): its kind, its three lines and, for the start
        prompt, the seconds of its ring."""
        title = NOTICE_POPUP_TITLE if kind == "popup" else NOTICE_TITLE
        second = NOTICE_POPUP_LINE if kind == "popup" else NOTICE_START_LINE
        return {"kind": kind, "title": title, "line": second, "hint": NOTICE_HINT,
                "seconds": NOTICE_SHOW_S["start"] if kind == "start" else None}

    def notice_step(self, phase: str, send, lobby_active: bool = False, now: float | None = None,
                    front: bool = True) -> str | None:
        """Overlay thread, each tick, after `step`: show, keep or hide the notice of `due` through `send(op)` (the
        overlay host's lobby window: {"op": "lobby", "open": ..., "data": {"journal": notice_view}}; None or a False
        answer: no host, nothing shows). `lobby_active`: the lobby card or the red notice has that window. Two notices
        only (start in "menu", popup in "ended"/"menu"), once per play session, off when Journal or `reminders` is False.
        Returns the kind on screen. Never raises."""
        at = time.monotonic() if now is None else now
        if not self._reminders_on():
            self.due = None
        kind = self.due
        if kind != self._count_kind:  # a new prompt (or none) starts its own count
            self._count_kind, self._shown_for, self._notice_spent = kind, 0.0, False
        if self._shown is not None and self._shown_at is not None:
            self._shown_for += max(0.0, at - self._shown_at)
            self._shown_at = at
        if self._shown is not None and self._shown == kind and not self._notice_spent \
                and self._shown_for >= NOTICE_SHOW_S[kind]:
            self._notice_spent = True
            if kind == "start":
                self.spend(MARK_START)  # due drops: it leaves below
                kind = self.due
            else:
                def _mark_popup(con):
                    key = self._mark_key(con)
                    if key is not None:
                        mark(con, key, MARK_POPUP, self.clock())
                self._with("spend", _mark_popup)  # the popup stays on screen until a match starts
        allowed = NOTICE_PHASES.get(kind or "", ())
        want = kind if kind and phase in allowed and front and not lobby_active and send is not None else None
        if want != self._shown:
            if want is not None:
                ok = self._notice_send(send, {"op": "lobby", "open": True, "data": {"journal": self.notice_view(want)}})
                self._shown, self._shown_at = (want, at) if ok else (None, None)
            else:
                if self._shown is not None and not lobby_active:  # the lobby card took the window: it owns the close
                    self._notice_send(send, {"op": "lobby", "open": False})
                self._shown, self._shown_at = None, None
        return self._shown

    def waits(self, phase: str) -> bool:
        """A prompt is due in this phase and did not have its time on screen yet: the red notice steps aside for it."""
        return (self.due is not None and phase in NOTICE_PHASES[self.due]
                and not (self._count_kind == self.due and self._notice_spent))

    def _notice_send(self, send, op) -> bool:
        if send is None:
            return False
        try:
            return send(op) is not False
        except Exception as exc:
            warn("journal", exc, "notice", once="journal-notice")
            return False


# ---------------------------------------------------------------- the stats
def _entries(con) -> tuple[dict[str, dict], dict[str, dict]]:
    """(by_session, by_day) of every journal_days row except NEXT_KEY: each value is {"mood", "half", "subs": None |
    set of ids}. Session-keyed rows go in `by_session`; legacy calendar-day rows (session_key IS NULL) go in
    `by_day`. NEXT_KEY belongs to no session yet and is never counted in stats."""
    links: dict[str, set] = {}
    for day, nid in con.execute("SELECT day, name_id FROM journal_day_names WHERE day != ?", (NEXT_KEY,)):
        links.setdefault(day, set()).add(int(nid))
    by_session: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    if _has_session_col(con):
        rows = con.execute(
            "SELECT day, mood, sleep_half, substances, session_key FROM journal_days WHERE day != ?", (NEXT_KEY,),
        )
    else:
        rows = ((d, m, h, s, None) for d, m, h, s in con.execute(
            "SELECT day, mood, sleep_half, substances FROM journal_days WHERE day != ?", (NEXT_KEY,)))
    for day, mood, half, subs, skey in rows:
        item = {"mood": mood, "half": half, "subs": None if subs is None else links.get(day, set())}
        if skey is not None or is_session_key(day):
            by_session[skey or day] = item
        else:
            by_day[day] = item
    return by_session, by_day


def _entry_complete(item: dict | None) -> bool:
    return item is not None and item["mood"] is not None and item["half"] is not None and item["subs"] is not None


def _norm_key(value) -> str | None:
    text = str(value or "").replace("-", "").strip().upper()
    return text or None


def mmr_steps(rows: list[dict], history: list[dict]) -> dict[int, float]:
    """{row index: MMR after - MMR before} for each counted game with a listed match (psynet_matches) that holds both
    values. Pairs by normalized match key first; falls back to the nearest free game within MMR_MATCH_GAP_S only when
    either side lacks a match key."""
    out: dict[int, float] = {}
    if not rows or not history:
        return out
    used = [False] * len(rows)
    row_keys = [_norm_key(r.get("match_key") or r.get("match_guid")) for r in rows]
    by_key: dict[str, list[int]] = {}
    for i, key in enumerate(row_keys):
        if key:
            by_key.setdefault(key, []).append(i)
    unmatched: list[dict] = []
    for h in history:
        if h.get("mmr") is None or h.get("prev_mmr") is None:
            continue
        # The rule of progress._rows: an abandoned, no-contest or result-less listed match counts nowhere
        if h.get("abandoned") or h.get("no_contest") or h.get("won") is None:
            continue
        h_key = _norm_key(h.get("key"))
        if h_key and h_key in by_key:
            hit = next((idx for idx in by_key[h_key] if not used[idx]), None)
            if hit is not None:
                used[hit] = True
                out[hit] = float(h["mmr"]) - float(h["prev_mmr"])
                continue
        unmatched.append(h)
    if not unmatched:
        return out
    pad = timedelta(seconds=MMR_MATCH_GAP_S)
    order = sorted(range(len(rows)), key=lambda i: (rows[i]["when"], i))
    times = [rows[i]["when"] for i in order]
    ptr = 0
    prev_lo = None
    n = len(times)
    for h in unmatched:
        h_key = _norm_key(h.get("key"))
        h_start, h_end = h["start"], h["end"]
        lo_t = (h_start if h_start <= h_end else h_end) - pad
        hi_t = (h_end if h_end >= h_start else h_start) + pad
        if prev_lo is None or lo_t < prev_lo:
            ptr = bisect_left(times, lo_t)
        else:
            while ptr < n and times[ptr] < lo_t:
                ptr += 1
        prev_lo = lo_t
        best, gap = None, MMR_MATCH_GAP_S
        j = ptr
        while j < n and times[j] <= hi_t:
            i = order[j]
            if not used[i] and (not h_key or not row_keys[i]):
                when = times[j]
                g = min(abs((when - h_start).total_seconds()), abs((when - h_end).total_seconds()))
                if g < gap or (g == gap and best is not None and i < best):
                    best, gap = i, g
            j += 1
        if best is not None:
            used[best] = True
            out[best] = float(h["mmr"]) - float(h["prev_mmr"])
    return out


def _games_and_days(con, range_: str, now: datetime, *, player_ids=None) -> tuple[list[dict], dict[str, str]]:
    """(counted ranked games in `range_`, {session_key: local start day}) from one run_windows read; the range is cut
    before mmr_steps runs (keeping a boundary pad of MMR_MATCH_GAP_S so boundary matches stay identical). The games are
    those of progress.owner_id(con, player_ids=player_ids)."""
    from backpost import focus, progress as pg
    owner = pg.owner_id(con, player_ids=player_ids)
    every: list[dict] = []
    parts_by_pid: dict[int, list[dict]] = {}
    hist_by_pid: dict[int, list[dict]] = {}
    for pid in RANKED_PLAYLISTS:
        history = pg._history(con, pid, owner)
        part = pg._rows(con, pid, owner, history=history)
        for r in part:
            r["playlist"] = pid
            r["day"] = r["when"].date().isoformat()
            r["mmr"] = None
            every.append(r)
        parts_by_pid[pid] = part
        hist_by_pid[pid] = history
    every.sort(key=lambda r: (r["when"], r.get("game_id") or 0))
    rows, _start = pg._window(every, range_, now)
    if rows:
        pad = timedelta(seconds=MMR_MATCH_GAP_S)
        in_window_by_pid: dict[int, set[int]] = {}
        bounds_by_pid: dict[int, list[datetime]] = {}
        for r in rows:
            pid = r["playlist"]
            in_window_by_pid.setdefault(pid, set()).add(id(r))
            w = r["when"]
            b = bounds_by_pid.get(pid)
            if b is None:
                bounds_by_pid[pid] = [w, w]
            else:
                if w < b[0]:
                    b[0] = w
                if w > b[1]:
                    b[1] = w
        for pid, ids in in_window_by_pid.items():
            part = parts_by_pid[pid]
            hist = hist_by_pid[pid]
            lo_t, hi_t = bounds_by_pid[pid][0], bounds_by_pid[pid][1]
            # Expand [lo_t, hi_t] across any chain of games/history within MMR_MATCH_GAP_S so no boundary history
            # entry loses its outside match and steals a game inside the range.
            valid_hist = [
                (h, h["start"] if h["start"] <= h["end"] else h["end"],
                 h["end"] if h["end"] >= h["start"] else h["start"])
                for h in hist
                if h.get("mmr") is not None and h.get("prev_mmr") is not None
                and not h.get("abandoned") and not h.get("no_contest") and h.get("won") is not None
            ]
            changed = True
            while changed:
                changed = False
                for _h, hs, he in valid_hist:
                    if he >= lo_t - pad and hs <= hi_t + pad:
                        if hs - pad < lo_t:
                            lo_t = hs - pad
                            changed = True
                        if he + pad > hi_t:
                            hi_t = he + pad
                            changed = True
            sub_part = [r for r in part if lo_t <= r["when"] <= hi_t]
            sub_hist = [h for h, hs, he in valid_hist if he >= lo_t - pad and hs <= hi_t + pad]
            steps = mmr_steps(sub_part, sub_hist)
            for idx, r in enumerate(sub_part):
                if id(r) in ids:
                    r["mmr"] = steps.get(idx)
    windows = focus.run_windows(con)
    start_days = {session_key(w["id"]): day_of(t)
                  for w in windows if (t := focus.stored_local(w["started_at"])) is not None}
    for r in rows:
        run = focus.run_holding(windows, r["when"])
        r["session_key"] = session_key(run["id"]) if run is not None else None
    return rows, start_days


def _tier(games: int, sessions: int) -> str:
    if games < FLOOR_GAMES or sessions < FLOOR_SESSIONS:
        return "count"
    if games < FULL_GAMES or sessions < FULL_SESSIONS:
        return "few"
    return "full"


def _text(column: str, val):
    if val is None:
        return None
    from backpost import report_fmt
    if column == "win":
        return f"{report_fmt.whole(val)}%"
    if column == "mmr":
        q = report_fmt._away(val, 1)
        if q == 0:
            return "0.0"
        sign = "+" if q > 0 else "−"
        return f"{sign}{abs(q):.1f}"
    if column in TOTAL_COLUMNS:
        rounded = report_fmt.whole(val)
        return "0" if rounded == 0 else f"{rounded:+d}".replace("-", "−")
    return None


def _running_series(vals: list[float]) -> list[float]:
    acc = 0.0
    out: list[float] = []
    for v in vals:
        acc += v
        out.append(round(acc, 1))
    return out


def _row(label: str, picks: list[dict], key=None) -> dict:
    sessions = len({p["session"] for p in picks})
    tier = _tier(len(picks), sessions)
    win_vals = [100.0 if p["won"] else 0.0 for p in picks]
    win_mean = sum(win_vals) / len(win_vals) if win_vals else None
    mmr_vals = [p["mmr"] for p in picks if p["mmr"] is not None]
    mmr_mean = sum(mmr_vals) / len(mmr_vals) if mmr_vals else None
    mmr_total = sum(mmr_vals) if mmr_vals else None
    cells: dict[str, dict] = {
        "win": {"games": len(win_vals), "mean": win_mean, "text": _text("win", win_mean)},
        "mmr": {"games": len(mmr_vals), "mean": mmr_mean, "text": _text("mmr", mmr_mean)},
    }
    for pid, col in PLAYLIST_COLUMNS:
        played = [p for p in picks if p["playlist"] == pid]
        pvals = [p["mmr"] for p in played if p["mmr"] is not None]
        ptotal = sum(pvals) if pvals else None
        # `games` holds the matches with an MMR reading (the look goes by it), `played` every match of the playlist
        cells[col] = {"games": len(pvals), "played": len(played), "total": ptotal, "mean": ptotal,
                      "text": _text(col, ptotal)}
    cells["mmr_total"] = {
        "games": len(mmr_vals),
        "total": mmr_total,
        "mean": mmr_total,
        "text": _text("mmr_total", mmr_total),
        "series": _running_series(mmr_vals),
    }
    return {"label": label, "key": key, "games": len(picks), "sessions": sessions, "days": sessions, "tier": tier,
            "cells": cells}


def _paint(row: dict, base: dict, sides: dict) -> None:
    """Each cell's look: "hidden" (a count-only row), "count" (fewer than FLOOR_GAMES games), "muted" (a few-games
    row or cell), "plain", or "above"/"below" with colour "pr"/"dg". Win rate and +/- MMR per game compare against
    the average row; MMR gained totals (2v2, 3v3, 1v1, total) colour by sign (gain green, loss red)."""
    for column, cell in row["cells"].items():
        cell["arrow"] = cell["colour"] = None
        if row["tier"] == "count":
            cell["look"] = "hidden"
        elif cell["games"] < FLOOR_GAMES:
            cell["look"] = "count"
        elif row is base:
            cell["look"] = "plain"
        elif row["tier"] == "few" or cell["games"] < FULL_GAMES:
            cell["look"] = "muted"
        elif column in TOTAL_COLUMNS:
            val = cell["total"]
            if val is None or round(val) == 0:
                cell["look"] = "plain"
            elif val > 0:
                cell["look"] = "above"
                cell["colour"] = "pr"
            else:
                cell["look"] = "below"
                cell["colour"] = "dg"
        else:
            side, against = sides.get(column), base["cells"][column]
            if side is None or against["mean"] is None or cell["text"] == against["text"]:
                cell["look"] = "plain"
            else:
                up = cell["mean"] > against["mean"]
                cell["look"] = "above" if up else "below"
                cell["arrow"] = "up" if up else "down"
                cell["colour"] = "pr" if up == (side == "higher") else "dg"


def empty_stats(playlist_id: int | None = None, range_: str = "90d", sides: dict | None = None) -> dict:
    """Zero-games journal stats before backpost.db exists on a first start."""
    if sides is None:
        sides = {"win": "higher", "mmr": "higher"}
    base = _row("All entries", [], key="all")
    mood = [_row(MOODS[i - 1], [], key=i) for i in range(1, 6)]
    sleep = [_row(label, [], key=label) for label, _lo, _hi in SLEEP_GROUPS]
    groups = {"mood": mood, "substances": [], "sleep": sleep}
    for row in [base] + [r for g in groups.values() for r in g]:
        _paint(row, base, sides)
    return {
        "playlist": playlist_id,
        "playlists": list(RANKED_PLAYLISTS),
        "columns": list(COLUMNS),
        "range": range_,
        "games_in_range": 0,
        "games": 0,
        "games_no_entry": 0,
        "journal_sessions": 0,
        "base": base,
        "groups": groups,
        "sides": sides,
    }


# Every stored field that decides which games the table counts, when they were and their MMR steps (progress._rows,
# progress._history). A column added to those reads belongs here too; last_seen stays out: each history fetch moves it.
_COUNTED_FROM = (
    ("games", "id, player_id, playlist_id, played_at, won, match_guid"),
    ("matches", "match_guid, player_id, playlist, ended_at, won, outcome, game_id"),
    ("psynet_matches", "match_key, account_id, playlist, started_at, seconds, won, abandoned, no_contest, mmr, "
                       "prev_mmr"),
)


def games_mark(con) -> str:
    """A short text that changes when a game the table can count comes or is corrected: a checksum of the stored fields
    that decide it (_COUNTED_FROM). A history fetch that stores the same matches again leaves it as it is."""
    from backpost import progress as pg
    crc = 0
    for table, cols in _COUNTED_FROM:
        for part in pg._key_row(con, f"SELECT json_group_array(json_array({cols})) FROM {table}", (), table):
            crc = zlib.crc32(part.encode("utf-8"), crc)
    return f"{crc:08x}"


def stats(con, playlist_id: int | None = None, range_: str = "90d", now: datetime | None = None,
          sides: dict | None = None, *, player_ids=None) -> dict:
    """The journal stats: one table over all ranked playlists (2v2, 3v3, 1v1) in `range_`. Only games from sessions
    with a complete entry (all three fields; session-keyed entry first, else legacy day entry) are included. Grouped
    by mood (all five levels), by substance ("None" first, then listed names, then removed names with games) and by
    sleep group (all four). Columns: win rate, +/- MMR per game, 2v2, 3v3, 1v1 MMR gained, total MMR gained with its
    running series. Read-only."""
    when = now or local_now()
    rows, start_days = _games_and_days(con, range_, when, player_ids=player_ids)
    by_session, by_day = _entries(con)
    on = []
    for r in rows:
        skey = r["session_key"]
        if skey is None:  # a game outside every play session: its own day's old entry
            item = by_day.get(r["day"])
        elif skey in by_session:
            item = by_session[skey]
        else:  # the one day rule of entry(): the old entry of the session's start day
            sday = start_days.get(skey)
            item = by_day.get(sday) if sday is not None else None
        if _entry_complete(item):
            on.append(dict(r, entry=item, session=skey or r["day"]))
    if sides is None:
        sides = {"win": "higher", "mmr": "higher"}
    base = _row("All entries", on, key="all")
    mood = [_row(MOODS[i - 1], [p for p in on if p["entry"]["mood"] == i], key=i) for i in range(1, 6)]
    subs = [_row(NONE_LABEL, [p for p in on if p["entry"]["subs"] == set()], key=NONE)]
    every_name = names(con, removed=True)
    listed = [n for n in every_name if not n["removed"]] + [n for n in every_name if n["removed"]]
    for n in listed:
        subs.append(_row(n["name"], [p for p in on if p["entry"]["subs"] and n["id"] in p["entry"]["subs"]],
                         key=n["id"]))
    subs = [r for r in subs if r["games"]]
    sleep = [_row(label, [p for p in on if p["entry"]["half"] is not None and lo <= p["entry"]["half"] <= hi],
                  key=label) for label, lo, hi in SLEEP_GROUPS]
    groups = {"mood": mood, "substances": subs, "sleep": sleep}
    for row in [base] + [r for g in groups.values() for r in g]:
        _paint(row, base, sides)
    return {
        "playlist": playlist_id,
        "playlists": list(RANKED_PLAYLISTS),
        "columns": list(COLUMNS),
        "range": range_,
        "games_in_range": len(rows),
        "games": len(on),
        "games_no_entry": len(rows) - len(on),
        "journal_sessions": base["sessions"],
        "base": base,
        "groups": groups,
        "sides": sides,
    }


# ---------------------------------------------------------------- the past entries
PAST_ROWS = 3  # the sessions of one page


def empty_past() -> dict:
    """A page of no past entries: no database yet, no saved entry, or the Journal off."""
    return {"rows": [], "newer": False, "older": False}


def _strangers(con, windows, owner: str | None) -> set[int]:
    """The ids of the sessions that hold stored matches of another account and none of the owner's: the entry of such a
    session is not the owner's to see. With no owner known, every account is another one. A match goes to the session
    it ended in, as the counted games do (progress._rows)."""
    from backpost import focus, stat_list, timeutil
    mine: set[int] = set()
    others: set[int] = set()
    # A replay's played_at has a form of its own (progress._rows reads it with try_local too)
    for sql, local in (("SELECT player_id, played_at, 0 FROM games WHERE player_id IS NOT NULL", timeutil.try_local),
                       ("SELECT player_id, ended_at, 0 FROM matches WHERE player_id IS NOT NULL", focus.stored_local),
                       ("SELECT account_id, started_at, seconds FROM psynet_matches WHERE account_id IS NOT NULL",
                        focus.stored_local)):
        try:
            found = con.execute(sql).fetchall()
        except sqlite3.OperationalError as exc:
            if not stat_list.is_missing_table(exc):
                raise
            warn("journal", exc, "past entries: a match table is missing", once="journal-past-tables")
            continue
        for account, stamp, seconds in found:
            when = local(stamp)
            run = focus.run_holding(windows, when and when + timedelta(seconds=float(seconds or 0)))
            if run is not None:
                (mine if str(account).lower() == str(owner or "").lower() else others).add(run["id"])
    return others - mine


def past(con, session=None, way: str = "at", now: datetime | None = None, *, player_ids=None) -> dict:
    """One page of the saved entries of closed play sessions, newest first: {"rows", "newer", "older"}. Read-only.

    A page hangs on a session, not on a number, so a session that closes between two reads moves no row: `way` "at"
    is the page that starts at `session`, "older" the page after it (`session` again when it is the last) and "newer"
    the page before it, which ends above `session`: fewer than PAST_ROWS rows when fewer are left there, so no row comes
    twice. No session, or one that is no longer listed: the newest page.

    A session is listed when it has ended, did not start after `now`, holds at least one saved field and is not another
    account's (`player_ids`: the accounts picked in Setup, following progress.owner_id). Its entry is found as in
    `stats`: its own, else the old entry of its start day. A cleared entry keeps an empty row of its own, so its session
    is not listed and does not fall back to the day. A day entry that no session started on is not listed: there is no
    session to open."""
    from backpost import focus, progress as pg
    when = now or local_now()
    windows = focus.run_windows(con)
    by_session, by_day = _entries(con)
    found = []
    for run in windows:
        if run["ended_at"] is None or run["start"] > when:
            continue
        item = by_session.get(session_key(run["id"]), by_day.get(day_of(run["start"])))
        if item is not None and any(item[f] is not None for f in ("mood", "half", "subs")):
            found.append((run, item))
    if found:
        hidden = _strangers(con, windows, pg.owner_id(con, player_ids=player_ids))
        found = [f for f in found if f[0]["id"] not in hidden]
    found.reverse()  # run_windows is oldest first, by start and id
    at = next((i for i, (run, _item) in enumerate(found) if run["id"] == session), None)
    first = at or 0
    if at is not None and way == "older" and at + 1 < len(found):
        first = at + 1
    end = first + PAST_ROWS
    if at and way == "newer":
        first, end = max(0, at - PAST_ROWS), at
    page = found[first:end]
    if not page:
        return empty_past()
    # Every ranked game, as the table's All time: an MMR step is matched over the whole history, so the games of three
    # sessions alone could match other steps than the table shows
    games: dict[str, list[dict]] = {}
    for g in _games_and_days(con, "all", when, player_ids=player_ids)[0]:
        if g["session_key"] is not None:
            games.setdefault(g["session_key"], []).append(g)
    labels = names(con, removed=True)
    rows = []
    for run, item in page:
        played = games.get(session_key(run["id"]), [])
        known = [g["mmr"] for g in played if g["mmr"] is not None]
        wins = sum(1 for g in played if g["won"])
        rows.append({
            "session": run["id"],
            "started_at": run["start"].isoformat(timespec="seconds"),
            "mood": item["mood"],
            "sleep": None if item["half"] is None else item["half"] / 2,
            "substances": None if item["subs"] is None else [n["name"] for n in labels if n["id"] in item["subs"]],
            "complete": _entry_complete(item),
            "games": len(played),
            "wins": wins,
            "losses": len(played) - wins,
            "mmr_games": len(known),
            "mmr_text": _text("mmr_total", sum(known)) if known else None,
        })
    return {"rows": rows, "newer": first > 0, "older": end < len(found)}
