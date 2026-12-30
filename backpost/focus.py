"""Session layer: session grouping (one session = one
Rocket League run, rl_sessions, on every surface). The focus, progress, session
digest and Keep / Change parts are gone. The module keeps its name and the run layer;
the legacy `focus` table stays in older databases, while `session_digests` is no longer created and step 15 drops it."""
from __future__ import annotations

import os
import sqlite3
import threading
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backpost import db, timeutil
from backpost.timeutil import try_local
from backpost.logutil import warn



# ---------- One Rocket League run (rl_sessions) ----------

def stored_local(text) -> datetime | None:
    """A stored time as an aware local datetime, or None: timeutil.parse_stored (ISO with its offset,
    the new UTC '+00:00' rows, legacy 'YYYY-MM-DD HH:MM:SS' without offset = local) converted to local."""
    when = timeutil.parse_stored(text)
    return when.astimezone() if when is not None else None


def shown(text):
    """A stored time for the owner's screens as local ISO with its offset (never a raw '+00:00'
    stamp); the text as stored when it cannot be read (None stays None)."""
    when = stored_local(text)
    return when.isoformat(timespec="seconds") if when is not None else text


# A run's games reach 60 s past its end (a replay's played_at is up to +14 s after the ledger ended_at)
RUN_END_PAD = timedelta(seconds=60)
_SQL_MARGIN = timedelta(days=1)  # The SQL prefilter keeps a day each side; Python decides exactly


def _sql_window(start: datetime, end: datetime | None, utc: bool) -> tuple[str, str | None]:
    """(lower bound, exclusive upper bound or None) as 'YYYY-MM-DD' date prefixes in the column's own clock (UTC for
    games.played_at, local for matches.ended_at and fetched_replays.fetched_at), widened by _SQL_MARGIN each side.
    Every stored form of those columns starts with its date, so a plain text range on the (indexed) column keeps
    every row the exact Python check can accept."""
    def day(when: datetime) -> str:
        return (when.astimezone(timezone.utc) if utc else when.astimezone()).strftime("%Y-%m-%d")
    return day(start - _SQL_MARGIN), None if end is None else day(end + 2 * _SQL_MARGIN)


def _range_sql(column: str, hi) -> str:
    return f"{column} >= ?" + ("" if hi is None else f" AND {column} < ?")


def run_games(con: sqlite3.Connection, started_at, ended_at) -> list[dict]:
    """The run's games (played_at inside [started_at, ended_at + RUN_END_PAD]; an open run has no end), oldest
    first, as full games rows."""
    start, end = stored_local(started_at), stored_local(ended_at)
    if start is None:
        return []
    if end is not None:
        end = end + RUN_END_PAD
    lo, hi = _sql_window(start, end, utc=True)  # played_at: replay header form, UTC
    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    out = []
    for row in cur.execute(f"SELECT * FROM games WHERE {_range_sql('played_at', hi)} ORDER BY played_at, id",
                           (lo,) if hi is None else (lo, hi)).fetchall():
        when = try_local(row["played_at"])
        if when is not None and start <= when and (end is None or when <= end):
            out.append((when, dict(row)))
    out.sort(key=lambda item: (item[0], item[1]["id"]))
    return [row for _, row in out]


def one_per_match(con: sqlite3.Connection, games: list[dict]) -> list[dict]:
    """`games` (rows with id and match_guid) in their order, each match once. A replay read under two of the owner's
    accounts has a games row for each (backfill.game_key): the one its live match is joined to counts, else the newest,
    which a live match stored later joins (db.insert_match)."""
    rows: dict[str, list[dict]] = {}
    for game in games:
        if guid := db._norm_guid(game["match_guid"]):
            rows.setdefault(guid, []).append(game)
    twice = {game["id"]: found for found in rows.values() if len(found) > 1 for game in found}
    if not twice:
        return games
    joined = {game_id for (game_id,) in con.execute(
        f"SELECT game_id FROM matches WHERE game_id IN ({','.join('?' * len(twice))})", list(twice))}
    return [game for game in games if game["id"] not in twice or
            game is max(twice[game["id"]], key=lambda each: (each["id"] in joined, each["id"]))]


def _live_started_local(started, ended: datetime) -> datetime | None:
    """The one rule of a live-only match's start: its started_at (stored text or a datetime, read by stored_local)
    as aware local datetime when readable and strictly before ended, else None (missing)."""
    began = stored_local(started)
    return began if began is not None and began < ended else None


def _select_live(con: sqlite3.Connection, head: str, tail: str, args=()) -> list[tuple]:
    """`SELECT <head>, started_at <tail>` on matches. A database below this build's schema (db.schema_ready)
    returns [] cleanly with no error and no warning. A locked or unreadable database still raises."""
    if not db.schema_ready(con):
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return []
    return con.execute(f"SELECT {head}, started_at {tail}", args).fetchall()


# A ledger row whose replay is no stored game: not joined to one, and no game has its MatchGUID either (a game whose
# join failed is stored on its own, pipeline._link_match)
NO_GAME_SQL = ("game_id IS NULL AND COALESCE(REPLACE(UPPER(match_guid), '-', ''), '') NOT IN "
               "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid != '')")


def run_live_only(con: sqlite3.Connection, started_at, ended_at) -> list[dict]:
    """The run's live-ledger matches (ended_at inside [started_at, ended_at + RUN_END_PAD]) whose replay never became
    a game, oldest first, with the ledger's `mode` ('3v3'; the Session row's mode of a playlist with no fixed size,
    e.g. a tournament) and `player_id` (the owner's account in the match, None on a row that names none)."""
    start, end = stored_local(started_at), stored_local(ended_at)
    if start is None:
        return []
    if end is not None:
        end = end + RUN_END_PAD
    lo, hi = _sql_window(start, end, utc=False)  # ended_at: naive = legacy local, new rows +00:00
    args = (lo,) if hi is None else (lo, hi)
    rows = _select_live(
        con, "match_guid, ended_at, playlist, own_score, opp_score, won, outcome, mode, player_id",
        f"FROM matches WHERE {NO_GAME_SQL} AND outcome != 'abandoned' AND {_range_sql('ended_at', hi)} "
        "ORDER BY ended_at, id", args)
    rows.sort(key=lambda r: timeutil.instant_key(r[1]))  # By instant; the SQL order is the stable pre-order
    out = []
    for guid, ended, playlist, own, opp, won, outcome, mode, player_id, began in rows:
        when = stored_local(ended)
        if when is not None and start <= when and (end is None or when <= end):
            out.append({"match_guid": guid, "ended_at": when, "started_at": _live_started_local(began, when),
                        "playlist_id": playlist, "own_score": own, "opp_score": opp, "won": won, "mode": mode,
                        "player_id": player_id})
    return out


class _RunWindows(list):
    """Sorted list of run window dicts with precomputed `starts` and `prefix_max_end` for O(log S) run_holding."""

    def __init__(self, runs: list[dict]):
        super().__init__(runs)
        self.starts = [r["start"] for r in runs]
        prefix: list[datetime | None] = []
        hi: datetime | None = None
        seen_open = False
        for r in runs:
            if seen_open or r["end"] is None:
                seen_open = True
                prefix.append(None)
            else:
                if hi is None or r["end"] > hi:
                    hi = r["end"]
                prefix.append(hi)
        self.prefix_max_end = prefix


def run_windows(con: sqlite3.Connection) -> list[dict]:
    """Every Rocket League run (rl_sessions) oldest first as {id, started_at, ended_at,
    state, start, end}: its window is [start, end] with end = ended_at + RUN_END_PAD (an open run: None, up to now).
    A run whose start cannot be read is left out."""
    out = []
    for sid, started_at, ended_at, state in con.execute(
            "SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id").fetchall():
        start = stored_local(started_at)
        if start is None:
            continue
        end = stored_local(ended_at)
        out.append({"id": sid, "started_at": started_at, "ended_at": ended_at, "state": state, "start": start,
                    "end": end + RUN_END_PAD if end is not None else None})
    out.sort(key=lambda run: (run["start"], run["id"]))
    return _RunWindows(out)


def run_holding(windows: list[dict], when) -> dict | None:
    """The run of `windows` (run_windows) whose window holds the time `when`: the one grouping rule of the report
    session line, the sheet, Session, Matches and the digest. Two windows holding it (a run reopened
    within its predecessor's end pad): the later run. None when no run holds it (no session)."""
    if when is None or not windows:
        return None
    if isinstance(windows, _RunWindows):
        idx = bisect_right(windows.starts, when)
        prefix = windows.prefix_max_end
        for j in range(idx - 1, -1, -1):
            pmax = prefix[j]
            if pmax is not None and when > pmax:
                return None
            run = windows[j]
            if run["end"] is None or when <= run["end"]:
                return run
        return None
    idx = bisect_right(windows, when, key=lambda r: r["start"])
    for j in range(idx - 1, -1, -1):
        run = windows[j]
        if run["end"] is None or when <= run["end"]:
            return run
    return None


def session_windows(con: sqlite3.Connection) -> list[dict]:
    """Rocket League sessions, oldest first, as _RunWindows of {id, started_at, ended_at, state, start, end,
    member_ids}. Each Rocket League run (rl_sessions row) is its own session (member_ids holds only its own id);
    its window is [start, end + RUN_END_PAD] (an open run makes end None). A run whose start cannot be read is
    left out."""
    groups = [{**run, "member_ids": [run["id"]]} for run in run_windows(con)]
    return _RunWindows(groups)


def run_rows(con: sqlite3.Connection, game_id: int) -> list[dict]:
    """The games of the Rocket League session holding the game, oldest first, as full games rows; [] when
    no session holds it."""
    windows = session_windows(con)
    row = con.execute("SELECT played_at FROM games WHERE id = ?", (game_id,)).fetchone()
    run = run_holding(windows, try_local(row[0]) if row else None) if row else None
    if run is None:
        return []
    return [g for g in run_games(con, run["started_at"], run["ended_at"])
            if run_holding(windows, try_local(g["played_at"])) is run]


def live_only_matches(con: sqlite3.Connection) -> list[dict]:
    """Every live-ledger match whose replay is not (yet) an analysed game (no game_id and no games row with its
    MatchGuid), abandoned ones left out, oldest first, in run_live_only's form; [] without a ledger.
    Raises on a busy or unreadable database."""
    from backpost import stat_list
    tail = (
        "FROM matches WHERE game_id IS NULL AND outcome != 'abandoned' AND REPLACE(UPPER(match_guid), '-', '') NOT IN "
        "(SELECT REPLACE(UPPER(match_guid), '-', '') FROM games WHERE match_guid IS NOT NULL) ORDER BY ended_at, id"
    )
    try:
        found = _select_live(
            con, "match_guid, ended_at, playlist, own_score, opp_score, won, mode, player_id", tail)
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            warn("focus", exc, "live-only matches read", once="focus-live-only")
            return []
        raise
    out = []
    for guid, ended, playlist, own, opp, won, mode, player_id, began in found:
        when = stored_local(ended)
        if when is not None:
            out.append({"match_guid": guid, "ended_at": when, "started_at": _live_started_local(began, when),
                        "playlist_id": playlist, "own_score": own, "opp_score": opp, "won": won, "mode": mode,
                        "player_id": player_id})
    out.sort(key=lambda m: m["ended_at"])
    return out


def _listed_in(con: sqlite3.Connection, start: datetime, last: datetime, since: datetime) -> set[str]:
    """The normalised MatchGUIDs of the replays fetched at or after `since` whose match PsyNet lists
    (psynet_matches) as started inside [start, last]: a match played while no engine ran has no ledger row. The
    replays come from the indexed fetched_at range and their matches by key (psynet_matches has no index on
    started_at, and the watch loop asks on each poll). An empty set when a table cannot be read (one line)."""
    lo, _ = _sql_window(since, None, utc=False)  # fetched_at: legacy local or UTC '+00:00'
    out: set[str] = set()
    try:
        keys = set()
        for guid, fetched_at in con.execute(
                f"SELECT guid, fetched_at FROM fetched_replays WHERE {_range_sql('fetched_at', None)}", (lo,)).fetchall():
            when = stored_local(fetched_at)
            if guid and when is not None and when >= since:
                keys.add(str(guid).upper().replace("-", ""))
        ordered = sorted(keys)
        for i in range(0, len(ordered), 500):  # well under SQLite's bound on query parameters
            chunk = ordered[i:i + 500]
            for key, began in con.execute(f"SELECT match_key, started_at FROM psynet_matches WHERE match_key IN "
                                          f"({','.join('?' * len(chunk))})", chunk).fetchall():
                when = stored_local(began)
                if when is not None and start <= when <= last:
                    out.add(str(key).upper().replace("-", ""))
    except sqlite3.Error as exc:
        warn("focus", exc, "listed matches read", once="focus-listed-matches")
        return set()
    return out


_DONE_ALL_LOCK = threading.Lock()
_DONE_ALL_CACHE: list[tuple[sqlite3.Connection, tuple, set[str]]] = []


def _norm_path(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _exact_done(con: sqlite3.Connection, candidates: list[str], done: set[str]) -> None:
    for i in range(0, len(candidates), 400):
        chunk = candidates[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for (p,) in con.execute(f"SELECT path FROM replays WHERE path IN ({marks}) "
                                f"UNION SELECT path FROM games WHERE path IN ({marks})", chunk + chunk).fetchall():
            if p:
                done.add(_norm_path(p))


def _con_open(con: sqlite3.Connection) -> bool:
    """True while `con` is still open (sqlite3.Connection does not support weakref)."""
    try:
        con.isolation_level
    except sqlite3.ProgrammingError as exc:
        if "closed" in str(exc).lower():
            return False
        raise
    return True


def _done_all_paths(con: sqlite3.Connection) -> set[str]:
    db_file = ""
    for _, name, fname in con.execute("PRAGMA database_list").fetchall():
        if name == "main":
            db_file = fname or ""
            break
    dv = con.execute("PRAGMA data_version").fetchone()[0]
    counts = con.execute(
        "SELECT (SELECT COUNT(*) FROM replays), (SELECT COALESCE(MAX(rowid), 0) FROM replays), "
        "(SELECT COUNT(*) FROM games), (SELECT COALESCE(MAX(id), 0) FROM games)"
    ).fetchone()
    state = (db_file, dv, con.total_changes, counts)
    with _DONE_ALL_LOCK:
        alive = []
        hit = None
        for entry in _DONE_ALL_CACHE:
            entry_con, entry_state, cached = entry
            if entry_con is con:
                alive.append(entry)
                if entry_state == state:
                    hit = cached
            elif _con_open(entry_con):
                alive.append(entry)
        _DONE_ALL_CACHE[:] = alive
        if hit is not None:
            return hit
    done_all = {_norm_path(p) for (p,) in con.execute("SELECT path FROM replays UNION SELECT path FROM games").fetchall()
                if p}
    with _DONE_ALL_LOCK:
        _DONE_ALL_CACHE[:] = [e for e in _DONE_ALL_CACHE if e[0] is not con and _con_open(e[0])]
        if len(_DONE_ALL_CACHE) >= 16:
            del _DONE_ALL_CACHE[0]
        _DONE_ALL_CACHE.append((con, state, done_all))
    return done_all


def run_fetched(con: sqlite3.Connection, ended_at, until=None, *, started_at=None) -> list[tuple[str, str]]:
    """(guid, path) of the replays the run's close fetch wrote: fetched at or after ended_at, before `until`. With
    started_at given, a replay of the run's own match counts even when fetched after `until` (an owed close fetch):
    its ledger match ended inside [started_at, ended_at + RUN_END_PAD], or PsyNet lists the match (psynet_matches) as
    started inside that window, as the matches a run left open took while no engine ran (replay_fetch._cover_gap)."""
    end, stop = stored_local(ended_at), stored_local(until)
    if end is None:
        return []

    lo, hi = _sql_window(end, stop, utc=False)  # fetched_at: legacy local or UTC '+00:00'
    found = []
    for guid, fetched_at, path in con.execute(
            f"SELECT guid, fetched_at, path FROM fetched_replays WHERE {_range_sql('fetched_at', hi)}",
            (lo,) if hi is None else (lo, hi)).fetchall():
        when = stored_local(fetched_at)
        if when is None or when < end or (stop is not None and when >= stop):
            continue
        found.append((guid, path))
    start = stored_local(started_at)
    if start is not None and stop is not None:  # Owed close fetch landed after `until`; open `stop` already covered all
        last = end + RUN_END_PAD
        mlo, mhi = _sql_window(start, last, utc=False)  # ended_at: naive = legacy local, new rows +00:00
        own = set()
        for guid, ended in con.execute(
                "SELECT match_guid, ended_at FROM matches "
                f"WHERE match_guid IS NOT NULL AND {_range_sql('ended_at', mhi)}",
                (mlo, mhi)).fetchall():
            when = stored_local(ended)
            if when is not None and start <= when <= last:
                own.add(str(guid).upper().replace("-", ""))
        own |= _listed_in(con, start, last, end)
        if own:
            flo, _ = _sql_window(end, None, utc=False)  # fetched_replays_fetched_at index seek
            for guid, fetched_at, path in con.execute(
                    f"SELECT guid, fetched_at, path FROM fetched_replays WHERE {_range_sql('fetched_at', None)}",
                    (flo,)).fetchall():
                if guid and str(guid).upper().replace("-", "") in own:
                    when = stored_local(fetched_at)
                    if when is not None and when >= end:
                        found.append((guid, path))
    return [(guid, path) for guid, path in found if path]


def run_pending(con: sqlite3.Connection, ended_at, until=None, *, started_at=None) -> list[str]:
    """The replays the run's close fetch wrote (run_fetched) that are still on disk and not yet processed."""
    return unprocessed(con, [path for _guid, path in run_fetched(con, ended_at, until, started_at=started_at)])


def unprocessed(con: sqlite3.Connection, paths) -> list[str]:
    """The files of `paths` that are on disk and have no replays and no games row, each once."""
    unique, seen = [], set()
    for path in paths:
        np = _norm_path(path)
        if np not in seen:
            seen.add(np)
            unique.append((path, np))
    if not unique:
        return []
    done_exact: set[str] = set()
    raw_set = {p for p, _ in unique} | {os.path.abspath(str(p)) for p, _ in unique}
    _exact_done(con, list(raw_set), done_exact)
    from backpost import paths as bp_paths
    parent_ok: dict[str, bool] = {}

    def _on_disk(path) -> bool:
        p = Path(path)
        parent = p.parent
        key = _norm_path(parent)
        if key not in parent_ok:
            parent_ok[key] = bp_paths.dir_exists(
                parent, warn_module="focus", warn_label="unread replay folder check",
                once="focus-unprocessed-dir",
            )
        if not parent_ok[key]:
            return False
        try:
            return p.is_file()
        except OSError as exc:
            warn("focus", exc, "unread replay file check", once="focus-unprocessed-stat")
            return False

    unresolved = [(path, np) for path, np in unique if np not in done_exact and _on_disk(path)]
    if not unresolved:
        return []
    norm_extra = list({np for _, np in unresolved} - raw_set)
    if norm_extra:
        _exact_done(con, norm_extra, done_exact)
        unresolved = [(path, np) for path, np in unresolved if np not in done_exact]
    if not unresolved:
        return []
    done_all = _done_all_paths(con)
    return [str(path) for path, np in unresolved if np not in done_all]
