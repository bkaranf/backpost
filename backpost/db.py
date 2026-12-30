"""backpost.db: replays, games and meta tables,
plus live_events (with source and a sub-second received_at),
plus the matches outcome ledger and mmr snapshots,
plus rl_sessions: one Rocket League run each.
The schema carries a version (PRAGMA user_version); connect() runs the missing MIGRATIONS steps through migrate().
Step 3 adds stat_values, the long stat table (backpost/stats_store.py).
Step 6 adds the seven Stats API tables live_* (backpost/live_stats.py).
Step 7 adds psynet_matches, every PsyNet match-history entry with the owner's MMR before and after.
Step 8 drops the unused index stat_values_owner_trend (no row changes).
Steps 9 and 10 add games.overtime and games.length_s (the Match list's facts) and fill them from the
published debriefs; each later start fills what step 10's budget left (resume_list_backfill).
Step 15 drops the eleven unused tables (leaks, advice, coach_calls, coach_attempts, situations, session_digests,
coach_audits, moment_reviews, moment_ratings, game_moments, voice_history); a new database no longer creates them."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from backpost.metrics import METRICS
from backpost import brand, fsutil, timeutil
from backpost.logutil import warn

GAME_COLUMNS = ("path", "player_id", "played_at", "playlist_id", "team_size", "duration_s", "won", "own_score",
                "opp_score", "active_seconds", *METRICS, "parsed_at", "match_guid", "game_key")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS replays (
    path TEXT PRIMARY KEY,
    file_name TEXT,
    mtime REAL,
    status TEXT CHECK(status IN ('game','skipped','parsed')),
    reason TEXT,
    game_id INTEGER,
    seen_at TEXT
);
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE,
    player_id TEXT,
    played_at TEXT,
    playlist_id INTEGER,
    team_size INTEGER,
    duration_s REAL,
    won INTEGER,
    own_score INTEGER,
    opp_score INTEGER,
    active_seconds REAL,
    {", ".join(f"{m} REAL" for m in METRICS)},
    parsed_at TEXT,
    match_guid TEXT,
    game_key TEXT
);
CREATE TABLE IF NOT EXISTS game_extras (
    game_id INTEGER PRIMARY KEY REFERENCES games(id),
    touches INTEGER,
    avg_ball_distance_uu REAL,
    distance_seconds REAL,
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS ssl_benchmarks (
    playlist_id INTEGER,
    metric TEXT,
    median REAL,
    n_players INTEGER,
    n_replays INTEGER,
    corpus_hash TEXT,
    metrics_version INTEGER,
    computed_at TEXT,
    PRIMARY KEY (playlist_id, metric)
);
CREATE TABLE IF NOT EXISTS ssl_replay_metrics (
    playlist_id INTEGER,
    replay_id TEXT,
    npz_size INTEGER,
    npz_mtime_ns INTEGER,
    metrics_version INTEGER,
    decision TEXT,
    values_json TEXT,
    PRIMARY KEY (playlist_id, replay_id)
);
CREATE TABLE IF NOT EXISTS rank_benchmarks (
    playlist_id INTEGER,
    rank_band TEXT,
    metric TEXT,
    median REAL,
    n_players INTEGER,
    n_replays INTEGER,
    source TEXT,
    computed_at TEXT,
    PRIMARY KEY (playlist_id, rank_band, metric)
);
CREATE TABLE IF NOT EXISTS rank_replay_stats (
    replay_id TEXT,
    playlist_id INTEGER,
    rank_band TEXT,
    player_key TEXT,
    metric TEXT,
    value REAL,
    PRIMARY KEY (replay_id, player_key, metric)
);
CREATE TABLE IF NOT EXISTS rank_refresh_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    status TEXT
);
CREATE TABLE IF NOT EXISTS rank_refresh_steps (
    run_id INTEGER,
    playlist_id INTEGER,
    rank_band TEXT,
    n_replays INTEGER,
    PRIMARY KEY (run_id, playlist_id, rank_band)
);
CREATE TABLE IF NOT EXISTS rank_benchmarks_next (
    run_id INTEGER,
    playlist_id INTEGER,
    rank_band TEXT,
    metric TEXT,
    median REAL,
    n_players INTEGER,
    n_replays INTEGER,
    source TEXT,
    computed_at TEXT,
    PRIMARY KEY (run_id, playlist_id, rank_band, metric)
);
CREATE TABLE IF NOT EXISTS live_events (
    match_guid TEXT,
    received_at REAL,
    event TEXT,
    data TEXT,
    source TEXT
);
CREATE TABLE IF NOT EXISTS moments (
    match_guid TEXT,
    kind TEXT,
    received_at REAL,
    clock REAL,
    data_json TEXT
);
CREATE INDEX IF NOT EXISTS moments_guid ON moments (match_guid, kind, received_at);
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY,
    match_guid TEXT UNIQUE,
    ended_at TEXT,
    mode TEXT,
    playlist INTEGER,
    own_score INTEGER,
    opp_score INTEGER,
    won INTEGER,
    outcome TEXT CHECK(outcome IN ('win','loss','abandoned')),
    game_id INTEGER,
    focus_key TEXT,
    coach_version TEXT
);
CREATE TABLE IF NOT EXISTS mmr (
    id INTEGER PRIMARY KEY,
    playlist INTEGER NOT NULL,
    value INTEGER NOT NULL,
    entered_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    account_id TEXT
);
CREATE TABLE IF NOT EXISTS fetched_replays (
    guid TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rl_sessions (
    id INTEGER PRIMARY KEY,
    started_at TEXT,
    ended_at TEXT,
    state TEXT CHECK(state IN ('playing','fetching','analysing','ready','empty','error')),
    app_opened_at TEXT
);
-- Rocket League's Launch.log (backpost/launchlog.py). log_key = the log's open time from line 1 (stays when the
-- game renames Launch.log to a backup), so a second read adds no row. party_leader_tier is one value for all
-- playlists, NOT the playlist rank. No line with a secret is stored.
CREATE TABLE IF NOT EXISTS launchlog_queues (
    id INTEGER PRIMARY KEY,
    log_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    playlist INTEGER NOT NULL,
    log_file TEXT NOT NULL,
    log_seconds REAL,
    queued_at TEXT NOT NULL,
    regions TEXT,
    playlists TEXT NOT NULL,
    mmr_raw REAL NOT NULL,
    mmr_shown REAL NOT NULL,
    pre_divide_mmr REAL,
    party_leader_tier INTEGER,
    raw_line TEXT,
    read_at TEXT NOT NULL,
    UNIQUE (log_key, line_no, playlist)
);
CREATE INDEX IF NOT EXISTS launchlog_queues_at ON launchlog_queues (playlist, queued_at);
CREATE TABLE IF NOT EXISTS launchlog_matches (
    match_guid TEXT PRIMARY KEY,
    log_key TEXT NOT NULL,
    log_file TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    log_seconds REAL,
    seen_at TEXT,
    ranked_finished INTEGER NOT NULL DEFAULT 0,
    score INTEGER,
    match_time_s REAL,
    xp REAL,
    read_at TEXT NOT NULL
);
"""

# The first 30 ledger matches of a ranked playlist are the baseline; the next 100 are counted apart
BASELINE_GAMES = 30
COACHED_GAMES = 100


def _now() -> str:
    return timeutil.now_iso()  # UTC ISO seconds '+00:00' (older rows: naive local, read as such)


def _statements(script: str) -> list[str]:
    """The complete SQL statements of a script, in order (sqlite3.complete_statement decides where one ends), so a
    step runs them with con.execute inside its own transaction (executescript would COMMIT first)."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip() and not all(part.strip().startswith("--") or not part.strip() for part in buf.splitlines()):
        raise ValueError(f"incomplete SQL statement at the end of the script: {buf.strip()[:80]}")
    return out


def _allow_parsed(con: sqlite3.Connection) -> None:
    """Older databases have CHECK(status IN ('game','skipped')) on replays; rebuild that table
    once (same columns, rows copied) so status 'parsed' is accepted. No commit (runs inside a step)."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'replays'").fetchone()
    if row is None or "'parsed'" in row[0]:
        return
    create = _SCHEMA[_SCHEMA.index("CREATE TABLE IF NOT EXISTS replays"):_SCHEMA.index(");") + 2]
    con.execute(create.replace("IF NOT EXISTS replays", "replays_rebuild"))
    con.execute("INSERT INTO replays_rebuild SELECT path, file_name, mtime, status, reason, game_id, seen_at "
                "FROM replays")
    con.execute("DROP TABLE replays")
    con.execute("ALTER TABLE replays_rebuild RENAME TO replays")


# Declared-type drift lines already printed in this process (read as a global at call time)
_DRIFT_NOTED: set[str] = set()
_DRIFT_LOCK = threading.Lock()

# Columns added in place to older databases (ALTER TABLE ADD COLUMN; no row is touched)
_ADDED_COLUMNS = {"live_events": (("source", "TEXT"), ("received_at", "REAL")),
                  "games": (("match_guid", "TEXT"), ("game_key", "TEXT")),
                  "rank_replay_stats": (("run_id", "INTEGER"),),  # The refresh run that last listed the replay
                  "matches": (("player_id", "TEXT"),),  # The owner id seen (NULL: rows before it)
                  "mmr": (("tier", "INTEGER"), ("division", "INTEGER")),  # PsyNet rank (NULL: old rows)
                  # Resumes of a 'parsed' game so far. Not in _SCHEMA (so _allow_parsed's 7-column copy holds);
                  # a new database gets it here too. Words after the type are constraints, not the declared type.
                  "replays": (("resume_tries", "INTEGER NOT NULL DEFAULT 0"),)}


def _received_at_real(con: sqlite3.Connection) -> None:
    """A database whose live_events was created with received_at TEXT (an older one) is rebuilt once with
    received_at REAL. Rows keep their rowid (prune reads rowid order); numeric text becomes REAL, legacy ISO text stays
    text (a CAST would turn it into its year; prune and _epoch read both shapes). The live_events_key index is
    created again by _add_columns. No commit: it runs inside step 1's transaction, so a failed step leaves the old
    table in place (the line below then names a rebuild that was rolled back; the step's failure line follows it)."""
    cols = {r[1]: str(r[2] or "").upper() for r in con.execute("PRAGMA table_info(live_events)")}
    if cols.get("received_at") != "TEXT":
        return
    con.execute("DROP TABLE IF EXISTS live_events_rebuild")
    con.execute("CREATE TABLE live_events_rebuild (match_guid TEXT, received_at REAL, event TEXT, data TEXT, "
                "source TEXT)")
    source = "source" if "source" in cols else "NULL"
    con.execute("INSERT INTO live_events_rebuild (rowid, match_guid, received_at, event, data, source) "
                "SELECT rowid, match_guid, CASE WHEN instr(received_at, '-') > 0 THEN received_at "
                f"ELSE CAST(received_at AS REAL) END, event, data, {source} FROM live_events")
    n = con.execute("SELECT COUNT(*) FROM live_events_rebuild").fetchone()[0]
    con.execute("DROP TABLE live_events")
    con.execute("ALTER TABLE live_events_rebuild RENAME TO live_events")
    print(f"db: live_events.received_at migrated to REAL ({n} rows)", flush=True)


def _add_columns(con: sqlite3.Connection, primary_account: str | None = None) -> None:
    _received_at_real(con)
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1]: str(r[2] or "") for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            elif have[name].upper() != kind.split()[0]:  # A declared-type change is never skipped silently
                line = f"{table}.{name} is {have[name].upper() or 'untyped'}, expected {kind.split()[0]}"
                with _DRIFT_LOCK:  # At most once per process
                    if line not in _DRIFT_NOTED:
                        _DRIFT_NOTED.add(line)
                        print(line, flush=True)
    # Whether the app was asked to open a session lives on its row; rows from before it count as opened
    if "app_opened_at" not in {r[1] for r in con.execute("PRAGMA table_info(rl_sessions)")}:
        con.execute("ALTER TABLE rl_sessions ADD COLUMN app_opened_at TEXT")
        con.execute("UPDATE rl_sessions SET app_opened_at = ? WHERE app_opened_at IS NULL", (_now(),))
    # mmr rows carry the account ('Epic:<hex>', the games.player_id form); rows stored before the
    # column are the primary account's when the caller names it (the engine passes cfg.player_id), else NULL
    if "account_id" not in {r[1] for r in con.execute("PRAGMA table_info(mmr)")}:
        con.execute("ALTER TABLE mmr ADD COLUMN account_id TEXT")
        if primary_account:
            con.execute("UPDATE mmr SET account_id = ? WHERE account_id IS NULL", (primary_account,))
    # after the source column exists: the live-write dedupe lookup (match_guid, event, received_at)
    con.execute("CREATE INDEX IF NOT EXISTS live_events_key ON live_events (match_guid, event, received_at)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS games_game_key ON games(game_key) WHERE game_key IS NOT NULL")


def _allow_session_error(con: sqlite3.Connection) -> None:
    """Older databases have no 'error' in rl_sessions.state's CHECK; rebuild that table once (same
    columns, rows copied) so a run whose close keeps failing can end in 'error'. No commit (runs inside a step)."""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rl_sessions'").fetchone()
    if row is None or "'error'" in row[0]:
        return
    start = _SCHEMA.index("CREATE TABLE IF NOT EXISTS rl_sessions")
    create = _SCHEMA[start:_SCHEMA.index(");", start) + 2]
    con.execute(create.replace("IF NOT EXISTS rl_sessions", "rl_sessions_rebuild"))
    con.execute("INSERT INTO rl_sessions_rebuild SELECT id, started_at, ended_at, state, app_opened_at "
                "FROM rl_sessions")
    con.execute("DROP TABLE rl_sessions")
    con.execute("ALTER TABLE rl_sessions_rebuild RENAME TO rl_sessions")


def _date_indexes(con: sqlite3.Connection) -> None:
    """The session-run filters select by these columns (after any table rebuild above)."""
    for name, table, column in (("games_played_at", "games", "played_at"), ("matches_ended_at", "matches", "ended_at"),
                                ("fetched_replays_fetched_at", "fetched_replays", "fetched_at"),
                                ("rl_sessions_state", "rl_sessions", "state")):
        con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})")


def _add_metric_columns(con: sqlite3.Connection) -> None:
    """Add every METRICS column the games table lacks (REAL, rows keep NULL). Idempotent, so a later step that
    adds a metric re-runs it. No commit."""
    have = {r[1] for r in con.execute("PRAGMA table_info(games)")}
    for metric in METRICS:
        if metric not in have:
            con.execute(f"ALTER TABLE games ADD COLUMN {metric} REAL")


# --- schema version ---------------------------------------------------------------------------------------------------
# The schema version is PRAGMA user_version. Version 0 is every database made before schema versions (the released
# 0.1.4967 and older), whatever its exact shape; a fresh empty file is also version 0. MIGRATIONS lists the steps; step
# N brings a database at version N-1 to version N. connect() runs the missing steps through migrate(); a database at
# SCHEMA_VERSION gets no schema work on connect.
#
# Adding a step (later streams): write `_step_<name>(con, ctx)` that runs plain con.execute statements (never
# commit, never executescript: migrate() owns the transaction), make it safe on a database that already has part of
# the change (IF NOT EXISTS, a PRAGMA table_info look), and append `MigrationStep(N + 1, "<name>", _step_<name>)`.
# Never edit or reorder a released step (one owner-ordered exception: step 1 no longer creates the eleven unused
# tables that step 15 removes from older files). _SCHEMA is step 1's baseline: a new table or column goes in a new
# step, not in _SCHEMA. A new name in METRICS needs a step that re-runs _add_metric_columns.


class SchemaError(RuntimeError):
    """The database cannot be brought to this build's schema; nothing was changed by the step that failed."""


class SchemaNewer(SchemaError):
    """The database's user_version is newer than this build's SCHEMA_VERSION (a newer build wrote it): refused,
    never written, never downgraded."""


class SchemaBackupFailed(SchemaError):
    """The backup copy before the first step could not be made; no step ran."""


@dataclass(frozen=True)
class MigrationContext:
    """What a step and migrate() may need besides the connection. `path` is the database path as given to
    connect ('' or ':memory:' for none); `primary_account` tags old mmr rows (step 1); `backup_dir` overrides
    schema_backup_dir() (tests, tools)."""
    path: str
    primary_account: str | None = None
    backup_dir: str | os.PathLike | None = None


@dataclass(frozen=True)
class MigrationStep:
    version: int  # The user_version after the step
    name: str
    apply: Callable[[sqlite3.Connection, MigrationContext], None]  # Plain statements, no commit


def _step_baseline(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 1: the schema as connect() built it before schema versions: every _SCHEMA table and index (IF NOT EXISTS),
    then the old connect-time checks in their old order. A fresh file and a version-0 file from any earlier build arrive
    at the same tables, columns and indexes (a legacy table such as focus stays)."""
    for statement in _statements(_SCHEMA):
        con.execute(statement)
    _allow_parsed(con)
    _add_columns(con, ctx.primary_account)
    _allow_session_error(con)
    _date_indexes(con)


def _step_metric_columns(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 2: games gets every METRICS column it lacks (before schema versions a metric added after the database was
    made was never added: only _SCHEMA's CREATE TABLE IF NOT EXISTS named the metric columns)."""
    _add_metric_columns(con)


# One long stat table. One row = one stat of one player (or team, or the whole match) of one
# match from one source. Raw first: nothing older is dropped or rewritten; backpost/stats_store.py reads and writes it.
# - match_key: the normalised MatchGUID (upper-case hex, no dashes: the key of matches, live_events, moments,
#   launchlog_matches and games.match_guid); for a game whose replay has no MatchGUID, that game's games.game_key.
# - player: the stable player id ('Epic:<hex>', the games.player_id form); 'team:0' / 'team:1' for a team row;
#   'match' for a match row. is_owner = 1 on the owner's rows (the Progress trend reads it).
# - value: REAL only (the CHECK refuses text and NULL; stats_store refuses a non-number before SQL).
# - source / source_version: who wrote the row ('replay', 'live', 'launchlog', ...) and the parser or collector
#   version text. A re-parse replaces the rows of its own source (stats_store.write_stats), never another source's.
_STAT_TABLE = """
CREATE TABLE IF NOT EXISTS stat_values (
    match_key TEXT NOT NULL CHECK(length(match_key) > 0),
    player TEXT NOT NULL CHECK(length(player) > 0),
    player_name TEXT,
    is_owner INTEGER NOT NULL DEFAULT 0 CHECK(is_owner IN (0, 1)),
    team INTEGER,
    stat_key TEXT NOT NULL CHECK(length(stat_key) > 0),
    value REAL NOT NULL CHECK(typeof(value) = 'real'),
    source TEXT NOT NULL CHECK(length(source) > 0),
    source_version TEXT NOT NULL,
    played_at TEXT,
    written_at TEXT NOT NULL,
    PRIMARY KEY (match_key, player, stat_key, source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS stat_values_owner_trend ON stat_values (stat_key, is_owner, played_at);
"""


def _step_stat_table(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 3: the long stat table and its two read indexes (all stats of one match: the primary key;
    one stat of the owner over time: stat_values_owner_trend; the per-source delete of one match uses the primary
    key's match_key prefix). No row is touched."""
    for statement in _statements(_STAT_TABLE):
        con.execute(statement)


def _step_match_end_reason(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 4: matches gets end_reason (why a match was lost: a matches.LOST_WORDS key; NULL for a match with an end
    event) and end_json (its last known clock, roster and the owner's scoreboard line)."""
    have = {r[1] for r in con.execute("PRAGMA table_info(matches)")}
    for name in ("end_reason", "end_json"):
        if name not in have:
            con.execute(f"ALTER TABLE matches ADD COLUMN {name} TEXT")


# Parse once: the frame-derived detail of one game, written when the pipeline processes it
# (backpost/match_store.py). One row per games row (the detail is the owner's view: boost, heat cells); match_key is
# the stat_values key of the game, kept for joins. payload = zlib-compressed JSON (NULL with `error` for a replay the
# parser could not read at that detail_version). A row of an older detail_version is rebuilt lazily.
_DETAIL_TABLE = """
CREATE TABLE IF NOT EXISTS match_detail (
    game_id INTEGER PRIMARY KEY,
    match_key TEXT,
    detail_version INTEGER NOT NULL,
    payload BLOB,
    error TEXT,
    written_at TEXT NOT NULL
);
"""


def _step_match_detail(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 5: the match_detail table. No row is touched; old games read "pending" until rebuilt."""
    for statement in _statements(_DETAIL_TABLE):
        con.execute(statement)


# The Stats API in full, per match (backpost/live_stats.py writes and reads them). match_key
# is the normalised MatchGuid; received_at the live client's epoch seconds (REAL); clock / overtime the game clock
# then. Player columns hold the 'Epic:<hex>' id form (NULL when an event names a player no UpdateState listed).
# Never pruned (prune_live_events touches live_events only).
_LIVE_STATS_TABLES = """
CREATE TABLE IF NOT EXISTS live_scoreboard (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    player TEXT NOT NULL, player_name TEXT, team INTEGER,
    score INTEGER, goals INTEGER, shots INTEGER, assists INTEGER, saves INTEGER, touches INTEGER,
    car_touches INTEGER, demos INTEGER,
    PRIMARY KEY (match_key, player, received_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_ball (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    speed REAL, touch_team INTEGER,
    PRIMARY KEY (match_key, received_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_cars (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    player TEXT NOT NULL, player_name TEXT, team INTEGER, speed REAL, boost INTEGER,
    has_car INTEGER, boosting INTEGER, on_ground INTEGER, on_wall INTEGER, powersliding INTEGER, demolished INTEGER,
    supersonic INTEGER, attacker_name TEXT, attacker_team INTEGER,
    PRIMARY KEY (match_key, player, received_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_hits (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, seq INTEGER NOT NULL, clock REAL,
    overtime INTEGER NOT NULL DEFAULT 0, player TEXT, player_name TEXT, team INTEGER,
    pre_speed REAL, post_speed REAL, x REAL, y REAL, z REAL,
    PRIMARY KEY (match_key, received_at, seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_goals (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    scorer TEXT, scorer_name TEXT, scorer_team INTEGER, assister TEXT, assister_name TEXT,
    last_touch TEXT, last_touch_name TEXT, last_touch_team INTEGER, last_touch_speed REAL,
    goal_speed REAL, goal_time REAL, x REAL, y REAL, z REAL,
    PRIMARY KEY (match_key, received_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_crossbars (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    ball_speed REAL, impact_force REAL, last_touch TEXT, last_touch_name TEXT, last_touch_team INTEGER,
    last_touch_speed REAL, x REAL, y REAL, z REAL,
    PRIMARY KEY (match_key, received_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live_statfeed (
    match_key TEXT NOT NULL, received_at REAL NOT NULL, clock REAL, overtime INTEGER NOT NULL DEFAULT 0,
    event_name TEXT NOT NULL, label TEXT, player TEXT, player_name TEXT, team INTEGER,
    other TEXT, other_name TEXT, other_team INTEGER,
    PRIMARY KEY (match_key, received_at)
) WITHOUT ROWID;
"""


def _step_live_stats(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 6: the seven Stats API tables (_LIVE_STATS_TABLES). No row is touched; matches stored before it
    keep only their live_events rows."""
    for statement in _statements(_LIVE_STATS_TABLES):
        con.execute(statement)


# Every PsyNet match-history entry the app fetches (backpost/psynet.py store_history writes it; Progress reads it).
# One row per match (match_key = the normalised MatchGUID); a later fetch of the same match updates the row in place.
# account_id = the signed-in account ('Epic:<hex>', lower case) whose skills the mu / prev_mu columns hold; mmr and
# prev_mmr = round(Mu * 20 + 100), the shown MMR after and before the match. won: the owner's team won (NULL when the
# owner is not in the entry). entry = the whole Match object as JSON (the signed ReplayUrl is not kept).
_PSYNET_MATCHES_TABLE = """
CREATE TABLE IF NOT EXISTS psynet_matches (
    match_key TEXT PRIMARY KEY CHECK(length(match_key) > 0),
    guid TEXT NOT NULL,
    account_id TEXT,
    playlist INTEGER,
    started_at TEXT,
    seconds REAL,
    team INTEGER,
    won INTEGER,
    no_contest INTEGER NOT NULL DEFAULT 0,
    forfeit INTEGER NOT NULL DEFAULT 0,
    abandoned INTEGER NOT NULL DEFAULT 0,
    mu REAL, prev_mu REAL, sigma REAL, prev_sigma REAL,
    tier INTEGER, prev_tier INTEGER, division INTEGER, prev_division INTEGER,
    skills_valid INTEGER,
    mmr INTEGER, prev_mmr INTEGER,
    entry TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS psynet_matches_playlist ON psynet_matches (playlist, started_at);
"""


def _step_psynet_matches(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 7: the psynet_matches table. No row is touched; the next match-history fetch fills it."""
    for statement in _statements(_PSYNET_MATCHES_TABLE):
        con.execute(statement)


def _step_drop_owner_trend(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 8: drop the index stat_values_owner_trend. No app read needs it (its last reader,
    stat_series, left; the Progress reads go through the primary key per match); it cost about 140 MB and most of
    each match write. An index holds no data: no row of stat_values changes. Safe twice (IF EXISTS) and on a file
    without the table."""
    con.execute("DROP INDEX IF EXISTS stat_values_owner_trend")


# The Match list's per-game facts in games, so the list reads no published debrief per row.
# overtime: 1 / 0 as result.overtime of the game's published debrief (reports/debrief/<id>.json); length_s: the
# whole seconds of its meta.length ("5:00", "6:25 played"). NULL = not known yet: the list then reads the file
# (matches.published_overtime), as before these columns.
LIST_FACT_COLUMNS = ("overtime", "length_s")
LIST_BACKFILL_BUDGET_S = 3.0  # The most one start reads published debriefs (step 10, then resume_list_backfill)
_LENGTH = re.compile(r"^\s*(\d+):([0-5]\d)\b")


def list_facts(payload) -> tuple[int | None, int | None]:
    """(overtime 1/0/None, length_s or None) of one published debrief payload (debrief.build's dict); None for a
    value the payload does not hold in the expected form. Never raises."""
    if not isinstance(payload, dict):
        return None, None
    result, meta = payload.get("result"), payload.get("meta")
    flag = result.get("overtime") if isinstance(result, dict) else None
    overtime = int(flag) if isinstance(flag, bool) else None
    text = meta.get("length") if isinstance(meta, dict) else None
    found = _LENGTH.match(text) if isinstance(text, str) else None
    length = int(found[1]) * 60 + int(found[2]) if found else None
    return overtime, length


def set_list_facts(con: sqlite3.Connection, game_id: int, payload) -> bool:
    """Store a game's list facts from its debrief payload (the pipeline calls this after it publishes one). Commits
    only when no transaction was open before the call (else the caller's commit carries it). True when written;
    a database without the columns or an sqlite error: False with one warning, never raises."""
    overtime, length = list_facts(payload)
    opened = con.in_transaction
    try:
        con.execute("UPDATE games SET overtime = ?, length_s = ? WHERE id = ?", (overtime, length, int(game_id)))
        if not opened:
            con.commit()
    except sqlite3.Error as exc:
        warn("db", exc, "match list facts", once="db-list-facts")
        return False
    return True


def _published_list_facts(folder: Path, game_id: int) -> tuple[int | None, int | None] | None:
    """(overtime, length_s) of one game's published debrief in `folder`; None when it has no file (never published),
    an unreadable one (one warning line per run) or neither fact."""
    path = folder / f"{int(game_id)}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn("db", exc, f"list facts of game {game_id}", once="db-list-facts-backfill")
        return None
    facts = list_facts(payload)
    return None if facts == (None, None) else facts


def backfill_list_facts(con: sqlite3.Connection, reports_dir, budget_s: float = LIST_BACKFILL_BUDGET_S,
                        clock=time.monotonic) -> tuple[int, int]:
    """Fill overtime and length_s of games rows that have neither yet from their published debriefs in
    `reports_dir`, oldest id first, until `budget_s` runs out. A row without a file or with an unreadable one stays
    NULL (the list reads the file then, as before). No commit (migrate() owns the transaction). Returns (rows
    written, rows still NULL after the run)."""
    have = {r[1] for r in con.execute("PRAGMA table_info(games)")}
    if not set(LIST_FACT_COLUMNS) <= have:
        return 0, 0
    todo = [r[0] for r in con.execute("SELECT id FROM games WHERE overtime IS NULL AND length_s IS NULL ORDER BY id")]
    folder = Path(reports_dir) / "debrief"
    if not todo or not folder.is_dir():
        return 0, len(todo)
    stop = clock() + max(0.0, budget_s)
    written = 0
    for game_id in todo:
        if clock() > stop:
            break
        facts = _published_list_facts(folder, game_id)
        if facts is None:  # never published, unreadable or no fact: the row stays NULL
            continue
        con.execute("UPDATE games SET overtime = ?, length_s = ? WHERE id = ?", (*facts, game_id))
        written += 1
    left = con.execute("SELECT COUNT(*) FROM games WHERE overtime IS NULL AND length_s IS NULL").fetchone()[0]
    return written, left


# Step 10 runs once, inside the schema upgrade; the rows its budget left read their published debrief
# at each list read. A later start goes on where the last one stopped: one budget per start (resume_list_backfill,
# from connect() once per process and database), until no row is left to look at. The meta row LIST_RESUME_KEY holds
# the highest games id a start has looked at, so a row that cannot be filled (no file, an unreadable file, no fact) is
# looked at once and a later start never spends its budget on the same rows again. A row the pipeline publishes later
# gets its facts there (set_list_facts). No schema step: meta is in the step 1 tables.
LIST_RESUME_KEY = "list_facts_after"
_RESUMED: set[str] = set()  # the databases (absolute paths) whose start already took its budget in this process
_RESUMED_LOCK = threading.Lock()


def resume_list_backfill(con: sqlite3.Connection, reports_dir, budget_s: float = LIST_BACKFILL_BUDGET_S,
                         clock=time.monotonic) -> tuple[int, int]:
    """Fill the step 9 columns of the games rows after the LIST_RESUME_KEY cursor, oldest id first, from their
    published debriefs in `reports_dir`, until `budget_s` runs out; then, in one short write transaction, the rows
    found (only rows still NULL: a fill of the pipeline in between wins) and the new cursor (the last id looked at).
    The files are read before the write lock is taken. Safe twice: a run with nothing after the cursor reads and
    writes nothing. A busy or failing write leaves the rows and the cursor as they were (one warning line; the next
    start tries again). `con` holds no open transaction. Returns (rows written, rows after the cursor not looked at
    yet)."""
    have = {r[1] for r in con.execute("PRAGMA table_info(games)")}
    if not set(LIST_FACT_COLUMNS) <= have:
        return 0, 0
    row = con.execute("SELECT value FROM meta WHERE key = ?", (LIST_RESUME_KEY,)).fetchone()
    after = int(row[0]) if row and str(row[0]).isdigit() else 0
    todo = [r[0] for r in con.execute("SELECT id FROM games WHERE id > ? AND overtime IS NULL AND length_s IS NULL "
                                      "ORDER BY id", (after,))]
    folder = Path(reports_dir) / "debrief"
    if not todo or not folder.is_dir():
        return 0, len(todo)
    stop = clock() + max(0.0, budget_s)
    found, last = [], after
    for game_id in todo:
        if clock() > stop:
            break
        facts = _published_list_facts(folder, game_id)
        last = game_id
        if facts is not None:
            found.append((*facts, game_id))
    try:
        con.execute("BEGIN IMMEDIATE")
        con.executemany("UPDATE games SET overtime = ?, length_s = ? WHERE id = ? AND overtime IS NULL "
                        "AND length_s IS NULL", found)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (LIST_RESUME_KEY, str(last)))
        con.commit()
    except sqlite3.Error as exc:
        if con.in_transaction:
            con.rollback()
        warn("db", exc, "list facts at start", once="db-list-facts-resume")
        return 0, len(todo)
    return len(found), sum(1 for game_id in todo if game_id > last)


def _resume_at_start(con: sqlite3.Connection, path, upgraded: bool) -> None:
    """connect(): the first connection of this process to the database at `path` takes the start's budget
    (resume_list_backfill on <data root>/reports). None when this connect ran schema steps (step 10 took the budget of
    this start) or for a database with no path (':memory:', ''). One "db: schema list facts" line when rows were
    filled. Never raises: a read that fails (a damaged file) gives one warning line and leaves the start to its own
    database check (StartCheck). Its row writes are no schema step, so start_check_blocks' rule stands: like the
    watcher's own first writes, they come before the background check."""
    if str(path) in ("", ":memory:"):
        return
    file = os.path.abspath(path)
    with _RESUMED_LOCK:
        if file in _RESUMED:
            return
        _RESUMED.add(file)
    if upgraded:
        return
    start = time.monotonic()
    try:
        written, left = resume_list_backfill(con, Path(file).parent / "reports")
    except (sqlite3.Error, OSError) as exc:
        if con.in_transaction:
            con.rollback()
        warn("db", exc, "list facts at start", once="db-list-facts-resume")
        return
    if written:
        _schema_log(f"list facts at start: {written} games filled, {left} left for a later start, "
                    f"{time.monotonic() - start:.2f} s")


def _step_list_columns(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 9: games gets overtime and length_s (INTEGER, NULL until filled). No row changes."""
    have = {r[1] for r in con.execute("PRAGMA table_info(games)")}
    for name in LIST_FACT_COLUMNS:
        if name not in have:
            con.execute(f"ALTER TABLE games ADD COLUMN {name} INTEGER")


def _step_list_backfill(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 10: fill the step 9 columns of old games from the published debriefs next to the database
    (<data root>/reports, the engine's reports folder), within LIST_BACKFILL_BUDGET_S. Only NULL rows are written,
    so a second run or a run after an interrupted one fills what is left; no row is added or removed. A database
    with no path (':memory:', '') has no reports: nothing to do."""
    if str(ctx.path) in ("", ":memory:"):
        return
    start = time.monotonic()
    written, left = backfill_list_facts(con, Path(os.path.abspath(ctx.path)).parent / "reports")
    if written or left:
        _schema_log(f"list facts: {written} games filled, {left} left to the file read, "
                    f"{time.monotonic() - start:.2f} s")


# Ranked 1v1: playlist 10 joined DEFAULT_PLAYLISTS. Before it, replay.qualify skipped each 1v1 replay
# with the reason "playlist 10 not in [11, 13]" (the sorted playlists of that config) and no mmr row of playlist 10 was
# stored (replay_fetch.RANK_NAMES had no 10).
DUEL_PLAYLIST = 10
DUEL_SKIP_PREFIX = f"playlist {DUEL_PLAYLIST} not in "  # replay.qualify's reason; the space keeps out "playlist 100"
# The whole reason replay.qualify wrote for a 1v1 replay: "playlist 10 not in [11, 13]" (any sorted id list)
DUEL_SKIP_REASON = re.compile(rf"playlist {DUEL_PLAYLIST} not in \[\d+(?:, \d+)*\]")
DUEL_SEED_SOURCE = "psynet-history"  # mmr.source of a seeded row: session_data._proved_before trusts only 'psynet'


def requeue_duel_replays(con: sqlite3.Connection, scanned: set[str]) -> int:
    """Delete the replays rows of 1v1 replays skipped for their playlist (status 'skipped', the whole reason matches
    DUEL_SKIP_REASON; an empty or other reason is kept) whose path is in `scanned`: the replay files the watcher's
    startup scan queues (watcher.folder_replays of the watched folder less fresh fetched files), so the startup queue (startup_unknown: a file
    `replays` does not know) takes each freed file at the same start. A row of a file outside that set (another
    folder, a file that is gone) stays. An empty `scanned` deletes nothing. No other row of any table is touched.
    No commit: the caller owns the transaction (watcher._requeue_duel_replays). Returns the count."""
    if not scanned:
        return 0
    rows = con.execute("SELECT path, reason FROM replays WHERE status = 'skipped' AND substr(reason, 1, ?) = ?",
                       (len(DUEL_SKIP_PREFIX), DUEL_SKIP_PREFIX)).fetchall()
    picked = [(p, reason) for p, reason in rows
              if p and p in scanned and DUEL_SKIP_REASON.fullmatch(str(reason or ""))]
    con.executemany("DELETE FROM replays WHERE path = ? AND status = 'skipped' AND reason = ?", picked)
    return len(picked)


def seed_duel_mmr(con: sqlite3.Connection) -> int:
    """When mmr holds no playlist 10 row: per account of psynet_matches, the newest 1v1 entry (started_at instant,
    then last_seen) with an MMR in 0..MMR_MAX and a tier above 0 (replay_fetch._store_rank's guards) becomes one mmr row:
    its mmr, tier and division, entered_at = that match's started_at (else last_seen), source DUEL_SEED_SOURCE. So the
    1v1 rank band has a value before the first close-fetch reads the 1v1 skill. No commit. Returns the rows added."""
    if con.execute("SELECT 1 FROM mmr WHERE playlist = ? LIMIT 1", (DUEL_PLAYLIST,)).fetchone():
        return 0
    newest: dict = {}
    for account, mmr, tier, division, started, seen in con.execute(
            "SELECT account_id, mmr, tier, division, started_at, last_seen FROM psynet_matches "
            "WHERE playlist = ? AND mmr IS NOT NULL AND tier IS NOT NULL AND tier > 0", (DUEL_PLAYLIST,)).fetchall():
        if not 0 <= int(mmr) <= MMR_MAX:
            continue
        when = started or seen
        key = (timeutil.instant_key(when), timeutil.instant_key(seen))
        if account not in newest or key > newest[account][0]:
            newest[account] = (key, int(mmr), int(tier), None if division is None else int(division), when)
    for account, (_key, mmr, tier, division, when) in sorted(newest.items(), key=lambda kv: str(kv[0])):
        con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (DUEL_PLAYLIST, mmr, when, DUEL_SEED_SOURCE, account, tier, division))
    return len(newest)


def _step_duel_rank(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 11: seed_duel_mmr; one "db: schema" line with the count when above 0. Runs once per database (the
    version guards it); the pre-migration backup of migrate() comes first. The skipped 1v1 replays are queued again at
    watch start (watcher._requeue_duel_replays: only while playlist 10 is read, once, by a meta key)."""
    seeded = seed_duel_mmr(con)
    if seeded:
        _schema_log(f"1v1: {seeded} 1v1 rank rows from match history")


# The journal. One entry per local calendar day (mood 1-5, the substances, the
# hours of sleep in half hours); the user's list of substance names (a stable id; a removed name keeps its row, so its
# days stay in the stats under its last name); the day marks (Rocket League started that day, the start prompt and the
# first-game popup spent). New tables only: step 12 changes no row of an existing table.
JOURNAL_START_NAMES = ("Caffeine", "Medication", "Other")


def _step_journal(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 12: the four journal tables, and the start list of names when journal_names is empty."""
    con.execute("CREATE TABLE IF NOT EXISTS journal_days (day TEXT PRIMARY KEY, mood INTEGER, sleep_half INTEGER, "
                "substances INTEGER, updated_at TEXT NOT NULL)")
    # No AUTOINCREMENT: it would write a row of sqlite_sequence (an existing table in an older file). A name is never
    # deleted (a removal sets `removed`), so an id is never given twice.
    con.execute("CREATE TABLE IF NOT EXISTS journal_names (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "position INTEGER NOT NULL, removed INTEGER NOT NULL DEFAULT 0)")
    con.execute("CREATE TABLE IF NOT EXISTS journal_day_names (day TEXT NOT NULL, name_id INTEGER NOT NULL, "
                "PRIMARY KEY (day, name_id))")
    con.execute("CREATE TABLE IF NOT EXISTS journal_marks (day TEXT NOT NULL, mark TEXT NOT NULL, at TEXT NOT NULL, "
                "PRIMARY KEY (day, mark))")
    if con.execute("SELECT COUNT(*) FROM journal_names").fetchone()[0] == 0:
        con.executemany("INSERT INTO journal_names (name, position) VALUES (?, ?)",
                        [(name, i) for i, name in enumerate(JOURNAL_START_NAMES)])


def _step_journal_session(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 13: nullable session_key column on journal_days so entries key to a play session (rl_sessions) while
    older calendar-day rows stay readable as the entry of that day's sessions. Idempotent; no table dropped, no row
    deleted."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'journal_days'").fetchone() is None:
        return
    cols = {r[1] for r in con.execute("PRAGMA table_info(journal_days)")}
    if "session_key" not in cols:
        con.execute("ALTER TABLE journal_days ADD COLUMN session_key TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS journal_days_session ON journal_days(session_key)")


def _step_read_indexes(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 14: five read indexes on mmr, games and matches. No table or column changes; no commit."""
    con.execute("CREATE INDEX IF NOT EXISTS mmr_playlist_entered ON mmr (playlist, entered_at)")
    con.execute("CREATE INDEX IF NOT EXISTS games_playlist_player_played ON games (playlist_id, player_id, played_at)")
    con.execute("CREATE INDEX IF NOT EXISTS matches_playlist_ended ON matches (playlist, ended_at)")
    con.execute("CREATE INDEX IF NOT EXISTS matches_game_id ON matches (game_id)")
    con.execute("CREATE INDEX IF NOT EXISTS matches_outcome_abandoned ON matches (outcome) WHERE outcome = 'abandoned'")


def _step_drop_unused_tables(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 15: drop the eleven unused tables (children first); their indexes go with them. No VACUUM, no commit."""
    for table in ("moment_ratings", "moment_reviews", "coach_audits", "leaks", "advice", "coach_calls",
                  "coach_attempts", "situations", "session_digests", "game_moments", "voice_history"):
        con.execute(f"DROP TABLE IF EXISTS {table}")


def _step_match_start(con: sqlite3.Connection, ctx: MigrationContext) -> None:
    """Step 16: matches gets started_at (the live match's start, the same time format as ended_at; NULL for every
    older row and for a row written without it). No default, no index, no backfill; idempotent."""
    have = {r[1] for r in con.execute("PRAGMA table_info(matches)")}
    if "started_at" not in have:
        con.execute("ALTER TABLE matches ADD COLUMN started_at TEXT")


MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(1, "baseline", _step_baseline),
    MigrationStep(2, "metric columns", _step_metric_columns),
    MigrationStep(3, "stat table", _step_stat_table),
    MigrationStep(4, "match end reason", _step_match_end_reason),
    MigrationStep(5, "match detail", _step_match_detail),
    MigrationStep(6, "live stats", _step_live_stats),
    MigrationStep(7, "psynet matches", _step_psynet_matches),
    MigrationStep(8, "drop owner trend index", _step_drop_owner_trend),
    MigrationStep(9, "list columns", _step_list_columns),
    MigrationStep(10, "list backfill", _step_list_backfill),
    MigrationStep(11, "duel rank", _step_duel_rank),
    MigrationStep(12, "journal", _step_journal),
    MigrationStep(13, "journal session", _step_journal_session),
    MigrationStep(14, "read indexes", _step_read_indexes),
    MigrationStep(15, "drop unused tables", _step_drop_unused_tables),
    MigrationStep(16, "match start", _step_match_start),
)
SCHEMA_VERSION = MIGRATIONS[-1].version

SCHEMA_BACKUP_ENV = "BACKPOST_SCHEMA_BACKUP_DIR"  # Overrides the backup folder (the test suite points it at a temp dir)
SCHEMA_BACKUP_PREFIX = "pre-schema-"  # <backup folder>/pre-schema-v<from>-v<to>-<YYYYMMDD-HHMMSS>/backpost.db
SCHEMA_BACKUP_RE = re.compile(
    rf"^{re.escape(SCHEMA_BACKUP_PREFIX)}v\d+-v\d+-(\d{{8}}-\d{{6}})(?:-([2-9]))?\Z", re.ASCII)


def backup_marker(folder: Path) -> Path:
    """An empty file tied to the final folder name survives the rename from .part without a second write."""
    return folder / f".backpost-backup-{folder.name.removesuffix('.part')}"


def _schema_log(line: str) -> None:
    print(f"db: schema {line}", flush=True)


def schema_version(con: sqlite3.Connection) -> int:
    """The database's PRAGMA user_version (0 for a database made before schema versions and for a fresh file)."""
    return int(con.execute("PRAGMA user_version").fetchone()[0])


def schema_ready(con: sqlite3.Connection) -> bool:
    """True when `con`'s schema version (PRAGMA user_version) is at least this build's SCHEMA_VERSION (a newer
    database keeps its existing path); False below it, and False with no exception when the version cannot be read.
    Works on a read-only connection."""
    try:
        return schema_version(con) >= SCHEMA_VERSION
    except Exception as exc:
        warn("db", exc, "schema version read", once="db-schema-ready")
        return False


def _set_schema_version(con: sqlite3.Connection, version: int) -> None:
    """Write user_version inside the caller's open transaction (the header write commits or rolls back with it)."""
    con.execute(f"PRAGMA user_version = {int(version)}")


def _has_content(con: sqlite3.Connection, path: str) -> bool:
    """True for an existing database file that holds at least one schema object: the case that gets a backup before
    the first step. False for ':memory:', '', a missing file and a file with no table (a 0-byte file has none)."""
    if str(path) in ("", ":memory:") or not fsutil.is_file(path):
        return False
    return con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] > 0


def _named_backup_dir(backup_dir: str | os.PathLike | None) -> Path | None:
    """The folder for the pre-migration copy that a test, a tool or a sandbox names: `backup_dir`, else the
    BACKPOST_SCHEMA_BACKUP_DIR variable. None when the player's settings decide."""
    named = str(backup_dir or "").strip() or os.environ.get(SCHEMA_BACKUP_ENV, "").strip()
    return Path(named) if named else None


def schema_backup_dir(path: str | os.PathLike, backup_dir: str | os.PathLike | None = None) -> Path:
    """The folder that receives the pre-migration copy of the database at `path`, absolute. In order: `backup_dir`
    when given; the BACKPOST_SCHEMA_BACKUP_DIR variable when set; if no config.yaml sits next to the database (not a data
    root, e.g. a scratch copy), or that config.yaml is damaged, locked, unreadable, not a YAML mapping, or gone at its
    read (its backup choice is unknown), <database folder>/backups (nothing under the user's home folder is read or
    written); else (a data root with readable config.yaml next to the database) the data backups' folder:
    backup.target_dir() with the backup_dir and backup keys of that config.yaml, a relative value read against that
    folder, only while backup.enabled; off, or with no folder chosen: <data root>/backups, a local folder made on use.
    Reads only; never raises for a missing, locked or bad config.yaml."""
    from backpost import app_settings
    folder = Path(os.path.abspath(path)).parent
    named = _named_backup_dir(backup_dir)
    if named is not None:
        chosen = named
    elif not (folder / "config.yaml").is_file() or app_settings.restore_pending(folder / "config.yaml"):
        chosen = folder / "backups"
    else:
        from types import SimpleNamespace
        from backpost import backup  # backup imports db: import at call time
        configured, switch = None, None
        try:
            import yaml
            with open(folder / "config.yaml", encoding="utf-8-sig") as fh:
                data = yaml.safe_load(fh)
            if data is not None and not isinstance(data, dict):
                _schema_log("backup folder: config.yaml holds no mapping, the local folder")
                switch = False
            else:
                value = data.get("backup_dir") if isinstance(data, dict) else None
                configured = str(value).strip() if value and str(value).strip() else None
                flag = data.get("backup") if isinstance(data, dict) else None
                switch = flag if isinstance(flag, bool) else None
        except Exception as exc:  # Gone, locked or damaged: its backup choice is unknown, never send to a cloud folder
            _schema_log(f"backup folder: config.yaml not read ({type(exc).__name__}), the local folder")
            switch = False
        saved = SimpleNamespace(backup=switch, backup_dir=configured)
        chosen = (backup.target_dir(saved, folder) if backup.enabled(saved, folder) else None) or folder / "backups"
    if not chosen.is_absolute():
        chosen = folder / chosen
    return Path(os.path.abspath(chosen))


def backup_before_migration(path: str | os.PathLike, root: str | os.PathLike, from_version: int,
                            to_version: int, *, now: datetime | None = None) -> Path:
    """Copy the database file at `path` through its own read-only connection (sqlite online backup: consistent
    under WAL; works while the caller's connection holds BEGIN IMMEDIATE and has not written yet, and it must not
    be the caller's connection: sqlite's backup of a connection inside a write transaction never finishes)
    to <root>/pre-schema-v<from>-v<to>-<stamp>/backpost.db, written under a
    `.part` name, checked (quick_check and user_version == from_version) and renamed. Creates `root` (and its
    parents) when missing. Returns the folder. Any failure raises SchemaBackupFailed; a `.part` left by a failure
    is not removed (nothing here deletes). The name is no backup.py stamp, so backup._prune never removes it;
    the nightly backup command removes older marked or exact legacy copies beyond the newest two once a newer
    nightly backup passes its check, except one that backup._removable holds back. A name already taken in the same
    second (another connection's copy) gets a suffix -2 to -9."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    base = f"{SCHEMA_BACKUP_PREFIX}v{from_version}-v{to_version}-{stamp}"
    final = Path(root) / base
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
        taken = None
        for n in range(1, 10):
            final = Path(root) / (base if n == 1 else f"{base}-{n}")
            part = final.with_name(final.name + ".part")
            if os.path.lexists(final) or os.path.lexists(part):
                continue
            try:
                part.mkdir()  # never exist_ok: a folder another connection made in between is not ours
                break
            except FileExistsError as exc:  # Taken in between: the next suffix; the last one is named below
                taken = exc
                continue
        else:
            raise FileExistsError(f"{base} and its suffixes -2 to -9 exist in {root}: {taken}")
        backup_marker(part).touch(exist_ok=False)
        from backpost import backup as backup_mod
        src_owner = backup_mod.source_id(Path(os.path.abspath(path)).parent, create=True)
        if src_owner:
            backup_mod.source_marker(part, src_owner).touch(exist_ok=False)
        source = sqlite3.connect(readonly_uri(path), uri=True, timeout=30.0)
        try:
            dest = sqlite3.connect(str(part / brand.DB_NAME))
            try:
                source.backup(dest)
            finally:
                dest.close()
        finally:
            source.close()
        damage = quick_check(part / brand.DB_NAME, immutable=True)
        if damage is not None:
            raise SchemaBackupFailed(f"the copy did not pass its check: {damage}")
        check = sqlite3.connect(readonly_uri(part / brand.DB_NAME, immutable=True), uri=True)
        try:
            copied = schema_version(check)
        finally:
            check.close()
        if copied != from_version:
            raise SchemaBackupFailed(f"the copy is at v{copied}, expected v{from_version}")
        part.rename(final)
    except SchemaBackupFailed:
        raise
    except Exception as exc:
        raise SchemaBackupFailed(f"backup to {final} failed: {type(exc).__name__}: {exc}") from exc
    return final


def _copy_before_steps(ctx: MigrationContext, from_version: int, to_version: int) -> Path:
    """backup_before_migration into schema_backup_dir. When the player's backup folder cannot be made (its drive or
    share is away) or the copy into it fails (a full or read-only folder), the copy goes to <database folder>/backups
    instead: an upgrade needs one good copy, not one in that folder. A missing parent is not made, as in backup.run:
    another drive can have the letter of the one that is away. A folder that a test, a tool or a sandbox names
    (_named_backup_dir) has no second place."""
    chosen = schema_backup_dir(ctx.path, ctx.backup_dir)
    local = Path(os.path.abspath(ctx.path)).parent / "backups"
    if _named_backup_dir(ctx.backup_dir) is None and chosen != local:
        try:
            chosen.mkdir(exist_ok=True)
            return backup_before_migration(ctx.path, chosen, from_version, to_version)
        except OSError as exc:
            from backpost import backup
            _schema_log(f"backup folder cannot be made ({backup._err_tag(exc)}), the copy goes to the local folder")
        except SchemaBackupFailed as exc:
            _schema_log(f"backup folder takes no copy ({exc}), the copy goes to the local folder")
        chosen = local
    return backup_before_migration(ctx.path, chosen, from_version, to_version)


def migrate(con: sqlite3.Connection, ctx: MigrationContext) -> int:
    """Bring the database behind `con` to the newest version in MIGRATIONS (read at call time, so a test can extend
    the list) and return the version it ends at. Contract (pinned by tests/test_db_schema.py):
    - Read user_version (schema_version). Equal to the newest: return at once, no write, no backup, no step.
    - Newer than the newest: log one line through _schema_log naming both versions and the word "newer", raise
      SchemaNewer; nothing is written (no step, no backup, no version change).
    - Older: before the first step, when _has_content(con, ctx.path), copy the database with
      _copy_before_steps(ctx, from, newest); on SchemaBackupFailed log one line and re-raise with no step run and
      the version unchanged. A fresh or in-memory database gets no backup.
    - Each missing step in version order, each in its own transaction (BEGIN IMMEDIATE): step.apply(con, ctx),
      then _set_schema_version(con, step.version), then commit. A step that raises is rolled back (its DDL and
      the version bump both), logged, and re-raised (wrapped or not); earlier committed steps stay.
    - Two processes (or connections) at once: after taking the write lock, read user_version again and skip a
      step another connection already applied; each step runs once in total and exactly one backup is made.
    - Log lines start "db: schema" (_schema_log) and never contain the word "migrated" (a test counts
      those lines).
    connect() calls this after the synchronous pragma and before the WAL pragma; `con` is a plain read-write
    connection in sqlite3's default (legacy) transaction mode with no open transaction."""
    steps = sorted(MIGRATIONS, key=lambda s: s.version)
    newest = steps[-1].version if steps else 0

    def refuse(found: int) -> SchemaNewer:
        _schema_log(f"refused: the database is at v{found}, newer than this build's v{newest}; nothing written")
        return SchemaNewer(f"database schema v{found} is newer than this build's v{newest}: {ctx.path}")

    entry = schema_version(con)
    if entry == newest:
        return entry
    if entry > newest:
        raise refuse(entry)

    first = True  # The backup question is asked once, at the first step this call applies
    while True:
        con.execute("BEGIN IMMEDIATE")  # The write lock: one connection steps at a time (waits `timeout`, else raises)
        try:
            current = schema_version(con)  # Read again under the lock: another connection may have stepped
            if current > newest:
                raise refuse(current)
            step = next((s for s in steps if s.version > current), None)
            if step is None:
                con.rollback()
                return current
            if first:  # Asked once, under the lock: after step 1 a fresh file has content too
                upgrade = _has_content(con, ctx.path)
            # current != entry: another connection moved the version since this call began, and it made the copy.
            if first and upgrade and current == entry:
                try:
                    made = _copy_before_steps(ctx, current, newest)
                except SchemaBackupFailed as exc:
                    _schema_log(f"backup failed, no step run, the database stays at v{current}: {exc}")
                    raise
                _schema_log(f"backup before v{current} -> v{newest}: {made}")
            first = False
            try:
                step.apply(con, ctx)
                _set_schema_version(con, step.version)
                con.commit()
            except BaseException as exc:
                _schema_log(f"step {step.version} ({step.name}) failed, rolled back, the database stays at "
                            f"v{current}: {type(exc).__name__}: {exc}")
                raise
        except BaseException:
            if con.in_transaction:
                con.rollback()
            raise
        if upgrade:  # A fresh database is built in silence; an upgrade of a real file is news
            _schema_log(f"step {step.version} ({step.name}) applied: v{current} -> v{step.version}")


class CheckoutDatabase(RuntimeError):
    """A database path inside a source checkout (the folder holding .git and the backpost package)."""


def source_checkout(path: str | os.PathLike) -> Path | None:
    """The source checkout (a folder with `.git`, a folder or a file, and `backpost/__init__.py`) that
    holds the file `path` directly, made absolute against the cwd; None for any other folder and for an in-memory
    or temporary database (`:memory:`, '')."""
    if str(path) in ("", ":memory:"):
        return None
    folder = Path(os.path.abspath(path)).parent
    if (folder / ".git").exists() and (folder / "backpost" / "__init__.py").is_file():
        return folder
    return None


JOURNAL_SIZE_LIMIT = 32 * 1024 * 1024  # Bytes a write connection leaves of the -wal file when it restarts the log
CHECKPOINT_WAIT_S = 2.0  # The most a shrinking checkpoint waits on a reader or a writer before it gives up


def checkpoint_truncate(con: sqlite3.Connection, when: str = "stop", *,
                        wait_s: float = CHECKPOINT_WAIT_S) -> bool:
    """`PRAGMA wal_checkpoint(TRUNCATE)` on the caller's write connection: copy the WAL into the database file
    and cut the -wal file to 0 bytes. True when it completed. `when` names the moment in the log line ("stop",
    "idle"). Skipped (False, one line) while `con` has an open transaction. A reader that holds the WAL makes the
    checkpoint busy: normal; one line (once per `when` per process), no retry; the next checkpoint or the size
    limit catches up. The statement waits at most `wait_s` (its own busy_timeout; the connection's own value is
    restored after). Never raises: an sqlite error gives one warning line and False."""
    if con.in_transaction:
        print(f"db: checkpoint at {when} skipped: a transaction is open", flush=True)
        return False
    try:
        before = int(con.execute("PRAGMA busy_timeout").fetchone()[0])
        con.execute(f"PRAGMA busy_timeout = {max(0, int(wait_s * 1000))}")
        try:
            row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            con.execute(f"PRAGMA busy_timeout = {before}")
    except sqlite3.Error as exc:
        warn("db", exc, f"checkpoint at {when}", once=f"db-checkpoint-{when}")
        return False
    if row is None or row[0]:
        warn("db", RuntimeError("busy: a reader holds the WAL; left for later"), f"checkpoint at {when}",
             once=f"db-checkpoint-busy-{when}")
        return False
    return True


def connect(path: str | os.PathLike = brand.DB_NAME, timeout: float = 5.0, *,
            primary_account: str | None = None, backup_dir: str | os.PathLike | None = None) -> sqlite3.Connection:
    """Open (and create or upgrade) the database; `timeout` is sqlite's lock wait in seconds (the live client
    passes a short one so a locked database never stalls the websocket loop). `primary_account` ('Epic:<hex>')
    tags the mmr rows of an older database on upgrade; without it those rows keep a NULL account_id.
    The schema steps run through migrate(): none when user_version is current; SchemaNewer for a database a
    newer build wrote (nothing written); SchemaBackupFailed when the pre-migration copy fails (no step ran);
    `backup_dir` overrides that copy's folder (schema_backup_dir). The connection is closed before any raise.
    A path in a source checkout (the cwd-relative default run from the repo, or the dev data root fallback
    to the checkout) raises CheckoutDatabase before any file is created; the data root is never a checkout."""
    checkout = source_checkout(path)
    if checkout is not None:
        raise CheckoutDatabase(f"database refused: {os.path.abspath(path)} lies in the source checkout {checkout}; "
                               "run from the data root (settings.json's folder) or pass a database path outside it")
    con = sqlite3.connect(str(path), timeout=timeout)
    try:
        if con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0:
            con.execute("PRAGMA auto_vacuum=INCREMENTAL")  # A new database returns freed pages (set before step 1)
        con.execute("PRAGMA synchronous=FULL")  # A commit survives a power cut (NORMAL can roll it back)
        entry = schema_version(con)
        migrate(con, MigrationContext(str(path), primary_account, backup_dir))  # Before WAL: a refused file is unwritten
        con.execute("PRAGMA journal_mode=WAL")  # An open reader never blocks a writer (persists in the file)
        # A WAL that grew past the limit is cut back to it each time this connection restarts the log (after a
        # checkpoint that every reader left); a connection setting, nothing written to the file
        con.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT}")
        # One read opens the -wal and -shm files now, as before schema versions (the schema write after the WAL pragma
        # did it); without it they appear at the first query, after connect returned (test_safe_guid lists the folder)
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        # The start's budget of the list facts backfill (once per process and database; WAL first: no reader waits)
        _resume_at_start(con, path, entry != SCHEMA_VERSION)
    except BaseException:
        close_unwritten(con)
        raise
    return con


def close_unwritten(con: sqlite3.Connection) -> None:
    """Close `con` and leave the database file as it is. A plain close of the last connection copies the -wal file of a
    hard stop into the database, and a damaged database must stay as it was found."""
    con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    con.close()


def optimize(con: sqlite3.Connection) -> None:
    """Run SQLite's lightweight query-planner statistics update on a writable connection. Never raises."""
    try:
        con.execute("PRAGMA optimize")
    except sqlite3.Error as exc:
        warn("db", exc, "sqlite optimize", once="db-optimize")


_RO_NOTED: set[str] = set()  # read-only version notes already printed in this process
_RO_LOCK = threading.Lock()


def connect_readonly(path: str | os.PathLike, timeout: float = 2.0) -> sqlite3.Connection:
    """A `mode=ro` connection that never migrates and never writes. A database at another schema version than
    SCHEMA_VERSION opens all the same (a reader of an old file sees the old tables; a missing column raises
    sqlite3.OperationalError at the query, as before schema versions) and prints one "db: schema" line per path and
    version per process. A missing file raises sqlite3.OperationalError (mode=ro creates nothing)."""
    file = Path(path).resolve()
    con = sqlite3.connect(readonly_uri(file), uri=True, timeout=timeout)
    try:
        version = schema_version(con)
    except BaseException:
        con.close()
        raise
    if version != SCHEMA_VERSION:
        line = f"read-only open of {file.name} at v{version} (this build knows v{SCHEMA_VERSION}); left as is"
        with _RO_LOCK:
            key = f"{file}|{version}"
            if key not in _RO_NOTED:
                _RO_NOTED.add(key)
                _schema_log(line)
    return con


@contextlib.contextmanager
def one_view(con: sqlite3.Connection):
    """Every read inside sees the database at the moment of the first one, whatever another connection commits
    meanwhile. For reads only: what is written inside is rolled back. Inside an open transaction that one's view
    holds."""
    if con.in_transaction:
        yield
        return
    con.execute("BEGIN")
    try:
        yield
    finally:
        con.rollback()


QUICK_CHECK_TIMEOUT = 2.0  # seconds quick_check's connection waits on a lock before it gives up
_LOCK_CODES = (5, 6)  # SQLITE_BUSY, SQLITE_LOCKED (primary codes)
_LOCK_MESSAGES = ("database is locked", "database table is locked")


def readonly_uri(path: str | os.PathLike, *, immutable: bool = False) -> str:
    """The read-only sqlite URI (`uri=True`) for the database at `path`: the absolute path percent-escaped (a
    `#`, `?` or `%` in a folder name stays part of the path), a UNC path as file:////host/share/... (an empty
    authority: sqlite refuses file://host/..., the form Path.as_uri() gives). Every `mode=ro` open uses this."""
    posix = quote(Path(path).resolve().as_posix(), safe="/:")
    uri = ("file://" if posix.startswith("//") else "file:///") + posix + "?mode=ro"  # UNC: file:// + //host/share
    return uri + ("&immutable=1" if immutable else "")


def start_check_blocks(path: str | os.PathLike) -> bool:
    """True when the engine start must run quick_check before its first write; False when the check may run
    after watch mode started. True when the stored schema version (PRAGMA user_version, read on a `mode=ro`
    connection) differs from SCHEMA_VERSION: connect() would run migrate() and write. That test is exact for schema
    writes: migrate() returns at once with no write when the version is current, and every _add_columns call is
    inside step 1 (_step_baseline). On a current version connect() still writes rows once per process
    (_resume_at_start: list facts of games rows and its meta cursor); like the watcher's first writes, those come
    before the background check. True too for a missing or 0-byte file (step 1 builds it; quick_check answers at
    once) and when the version cannot be read (a damaged or locked file: the blocking check decides, as before the start
    check).
    Never raises."""
    try:
        file = Path(path).resolve()
        if not fsutil.is_file(file) or file.stat().st_size == 0:
            return True
        con = sqlite3.connect(readonly_uri(file), uri=True, timeout=QUICK_CHECK_TIMEOUT)
        try:
            return schema_version(con) != SCHEMA_VERSION
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        print(f"db: start check runs first: the version was not read ({type(exc).__name__}: {exc})", flush=True)
        return True


def quick_check_state(path: str | os.PathLike, *, immutable: bool = False) -> tuple[str, str | None]:
    """Run `PRAGMA quick_check` on a read-only connection and distinguish 'ok', 'locked', 'unreadable' and 'damaged'.
    A missing file is 'ok'. With `immutable=False` (live check), a 0-byte file with no non-empty -wal beside it is
    'ok' (a new install has nothing to check), while a 0-byte file paired with a non-empty -wal is 'damaged'
    (truncated database). With `immutable=True` (a finished copy with no other writer), adjacent -wal files are
    ignored, so a 0-byte file is 'ok' and sqlite creates no -wal or -shm side file. Never raises, never creates the
    database file, and closes its connection."""
    try:
        file = Path(path).resolve()
        if not fsutil.is_file(file):
            return "ok", None
        if file.stat().st_size == 0:
            if not immutable:
                wal = file.with_name(file.name + "-wal")
                if fsutil.is_file(wal) and wal.stat().st_size > 0:
                    return "damaged", "database file is empty while a non-empty -wal file exists"
            return "ok", None
        con = sqlite3.connect(readonly_uri(file, immutable=immutable), uri=True, timeout=QUICK_CHECK_TIMEOUT)
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        msg = f"{type(exc).__name__}: {exc}"
        if (code & 0xFF in _LOCK_CODES) if isinstance(code, int) else (str(exc) in _LOCK_MESSAGES):
            return "locked", msg
        if isinstance(exc, sqlite3.OperationalError):
            return "unreadable", msg
        return "damaged", msg
    except OSError as exc:
        return "unreadable", f"{type(exc).__name__}: {exc}"
    if not rows:
        return "damaged", "quick_check returned no rows"
    first = str(rows[0][0])
    return ("ok", None) if len(rows) == 1 and first == "ok" else ("damaged", first[:200])


def quick_check(path: str | os.PathLike, *, immutable: bool = False) -> str | None:
    """`PRAGMA quick_check` on a read-only connection. None when the single result row is `ok`, for a missing file,
    or for a 0-byte file unless `immutable=False` finds a non-empty -wal beside it (live truncated database;
    `immutable=True` ignores adjacent -wal files and accepts a 0-byte file). Else returns the first result row cut to
    200 characters, or `<type name>: <message>` of the error. A database locked by another connection (SQLITE_BUSY or
    SQLITE_LOCKED after QUICK_CHECK_TIMEOUT) also gives None: a lock is not damage.
    Never raises, never creates the database file, and closes its connection.
    Only `immutable=True` (a finished copy with no other writer) makes sqlite create no -wal or -shm file."""
    state, detail = quick_check_state(path, immutable=immutable)
    return detail if state in ("damaged", "unreadable") else None


def insert_live_event(con: sqlite3.Connection, match_guid: str, received_at: float, event: str, data: str,
                      source: str) -> None:
    """One live_events row unless (match_guid, event, received_at) is already stored (a retried write never
    duplicates). The GUID is stored normalised (upper case, no hyphens) so lookups are equality on
    live_events_key. No commit."""
    match_guid = _norm_guid(match_guid)
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) SELECT ?, ?, ?, ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM live_events WHERE match_guid = ? AND event = ? AND received_at = ?)",
                (match_guid, received_at, event, data, source, match_guid, event, received_at))


def _norm_guid(guid) -> str:
    """live.normalize_guid (db never imports live)."""
    return str(guid or "").replace("-", "").upper()


LIVE_RETENTION_DAYS = 30
_LIVE_BULK = ("BackpostSnap", "BackpostBoost", "ClockUpdatedSeconds", "BallHit")
RUN_CLOSED = ("ready", "empty", "error")


def _epoch(value) -> float | None:
    """A received_at or ISO timestamp as epoch seconds (owner rows may hold numeric text or legacy ISO text)."""
    try:
        return float(value)
    except (TypeError, ValueError):  # silent: parse fallback: not epoch seconds, try ISO text
        pass
    when = timeutil.parse_stored(value)  # Naive legacy text is local; None when not a stamp
    return when.timestamp() if when is not None else None


def prune_live_events(con: sqlite3.Connection, now: float | None = None, days: float = LIVE_RETENTION_DAYS) -> int:
    """For each match older than `days` whose game is stored (or whose Rocket League run is
    closed), delete the BackpostSnap/BackpostBoost/ClockUpdatedSeconds/BallHit rows and every UpdateState except the
    last one before MatchEnded/PodiumStart/MatchDestroyed (what report._live_players reads). GoalScored, MatchEnded,
    StatfeedEvent, PlayerLeft and the moments table are kept. Commits per match; returns the matches pruned."""
    import time
    cutoff = (time.time() if now is None else now) - days * 86400.0
    bulk = ", ".join(f"'{e}'" for e in _LIVE_BULK)
    candidates = con.execute(
        "SELECT match_guid, MAX(CASE WHEN instr(received_at, '-') > 0 "  # Numeric age, ISO as local time
        "THEN (julianday(received_at, 'utc') - 2440587.5) * 86400.0 ELSE CAST(received_at AS REAL) END) "
        f"FROM live_events WHERE event IN ({bulk}, 'UpdateState') "
        f"GROUP BY match_guid HAVING SUM(event != 'UpdateState') > 0 OR SUM(event = 'UpdateState') > 1").fetchall()
    stored = {_norm_guid(r[0]) for r in con.execute("SELECT DISTINCT match_guid FROM games WHERE match_guid IS NOT NULL")}
    runs = None
    pruned = 0
    for guid, last in candidates:
        t = _epoch(last)
        if not guid or t is None or t >= cutoff:
            continue
        if _norm_guid(guid) not in stored:
            if runs is None:
                runs = [(_epoch(a), _epoch(b), state) for a, b, state in
                        con.execute("SELECT started_at, ended_at, state FROM rl_sessions")]
            inside = [state for a, b, state in runs if a is not None and a <= t and (b is None or t <= b)]
            if not inside or any(state not in RUN_CLOSED for state in inside):
                continue  # no closed run holds it: its replay may still arrive
        boundary = con.execute("SELECT MIN(rowid) FROM live_events WHERE match_guid = ? AND event IN "
                               "('MatchEnded', 'PodiumStart', 'MatchDestroyed')", (guid,)).fetchone()[0]
        keep = con.execute("SELECT MAX(rowid) FROM live_events WHERE match_guid = ? AND event = 'UpdateState' "
                           "AND (? IS NULL OR rowid < ?)", (guid, boundary, boundary)).fetchone()[0]
        con.execute(f"DELETE FROM live_events WHERE match_guid = ? AND event IN ({bulk})", (guid,))
        con.execute("DELETE FROM live_events WHERE match_guid = ? AND event = 'UpdateState' AND rowid IS NOT ?",
                    (guid, keep))
        con.commit()
        pruned += 1
    return pruned


def compact(con: sqlite3.Connection, rl_closed) -> None:
    """Return freed pages. A database without incremental auto_vacuum gets it once, through one
    VACUUM, only when `rl_closed()` is True; otherwise PRAGMA incremental_vacuum."""
    con.commit()
    if con.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
        con.execute("PRAGMA incremental_vacuum").fetchall()
        con.commit()
        return
    if not rl_closed():
        return
    con.execute("PRAGMA auto_vacuum=INCREMENTAL")
    con.execute("VACUUM")
    print("database: compacted (incremental auto_vacuum on)", flush=True)


def insert_game(con: sqlite3.Connection, game: dict) -> int:
    """Insert one games row from a dict keyed by GAME_COLUMNS (parsed_at defaults to now)."""
    row = {c: game.get(c) for c in GAME_COLUMNS}
    row["parsed_at"] = row["parsed_at"] or _now()
    cols = ", ".join(GAME_COLUMNS)
    marks = ", ".join(f":{c}" for c in GAME_COLUMNS)
    return int(con.execute(f"INSERT INTO games ({cols}) VALUES ({marks})", row).lastrowid)


def game_for_key(con: sqlite3.Connection, key: str) -> int | None:
    row = con.execute("SELECT id FROM games WHERE game_key = ?", (key,)).fetchone()
    return row[0] if row else None


def mark_alias(con: sqlite3.Connection, path, game_id: int) -> None:
    """Record an alias and recover a vanished primary path. Caller commits."""
    row = con.execute("SELECT path FROM games WHERE id = ?", (game_id,)).fetchone()
    if row and (not row[0] or not Path(row[0]).exists()) and Path(path).is_file():
        con.execute("UPDATE games SET path = ? WHERE id = ?", (str(path), game_id))
        if replay_status(con, row[0]) == "parsed":
            mark_replay(con, path, "parsed", f"alias of game {game_id}", game_id)
            mark_replay(con, row[0], "game", f"moved to {Path(path).name}", game_id)
            return
    mark_replay(con, path, "game", f"alias of game {game_id}", game_id)


def update_game_metrics(con: sqlite3.Connection, game_id: int, metrics: dict) -> None:
    """Overwrite the metric columns (METRICS) of one games row in place; other columns are kept."""
    sets = ", ".join(f"{m} = :{m}" for m in METRICS)
    row = {m: metrics.get(m) for m in METRICS}
    row["id"] = game_id
    con.execute(f"UPDATE games SET {sets} WHERE id = :id", row)


def mark_replay(con: sqlite3.Connection, path, status: str, reason: str | None = None,
                game_id: int | None = None) -> None:
    """Write the whole replays row for `path` (INSERT OR REPLACE). resume_tries of the row it replaces is kept
    (0 for a new path). No commit."""
    path = str(path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:  # silent: a missing replay file has no mtime
        mtime = None
    con.execute(
        "INSERT OR REPLACE INTO replays (path, file_name, mtime, status, reason, game_id, seen_at, resume_tries) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE((SELECT resume_tries FROM replays WHERE path = ?), 0))",
        (path, os.path.basename(path), mtime, status, reason or None, game_id, _now(), path))


def add_resume_try(con: sqlite3.Connection, path) -> tuple[int, int | None]:
    """Add 1 to the replays row's resume_tries. -> (the new count, the row's game_id); (0, None) when the
    path has no row. No commit."""
    con.execute("UPDATE replays SET resume_tries = resume_tries + 1 WHERE path = ?", (str(path),))
    row = con.execute("SELECT resume_tries, game_id FROM replays WHERE path = ?", (str(path),)).fetchone()
    return (row[0], row[1]) if row else (0, None)


def resume_tries(con: sqlite3.Connection, path) -> tuple[int, int | None]:
    """Read the replays row's resume_tries without adding to it. -> (the count, the row's game_id);
    (0, None) when the path has no row."""
    row = con.execute("SELECT resume_tries, game_id FROM replays WHERE path = ?", (str(path),)).fetchone()
    return (row[0] or 0, row[1]) if row else (0, None)


def replay_status(con: sqlite3.Connection, path) -> str | None:
    row = con.execute("SELECT status FROM replays WHERE path = ?", (str(path),)).fetchone()
    return row[0] if row else None


def parsed_paths(con: sqlite3.Connection) -> list[str]:
    """Replays whose game is stored but not yet reported, oldest seen_at instant
    first (timeutil.instant_key over mixed stamp forms; the SQL order is the stable pre-order)."""
    rows = con.execute("SELECT path, seen_at FROM replays WHERE status = 'parsed' ORDER BY seen_at, path").fetchall()
    return [r[0] for r in sorted(rows, key=lambda r: timeutil.instant_key(r[1]))]


def known_paths(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute("SELECT path FROM replays")}


# The replay decides the result of these lost matches (matches.end_reason): Backpost did not see their end. With each
# other reason the owner left the match, closed the game or went to another match. game_exited can also follow a lost
# link: such a match stays abandoned, also when the owner played it to its end: its row does not tell the two apart
REPLAY_DECIDES = ("engine_restart", "link_lost")
# meta key per MatchGuid: the replay of this match was read before its lost row was stored, and it shows the match to
# its end with the owner in it. insert_match reads and removes it
REPLAY_FINISHED_KEY = "replay_finished:{}"


def _left_by_owner(con: sqlite3.Connection, guid: str, end_json) -> bool:
    """The live events of the lost match or Epic's match history show that the owner left it, or Epic lists no
    contest. Unreadable live facts count as a leave: the row then stays as it is."""
    try:
        if json.loads(end_json or "{}").get("owner_left"):
            return True
    except (ValueError, AttributeError) as exc:
        warn("db", exc, "lost match facts")
        return True
    return con.execute("SELECT 1 FROM psynet_matches WHERE match_key = ? AND (abandoned OR no_contest)",
                       (guid,)).fetchone() is not None


def correct_lost_match(con: sqlite3.Connection, match_guid: str, finished) -> bool:
    """A lost match (REPLAY_DECIDES) takes the result and the score of its stored replay game when `finished()` is
    true: the replay shows the match to its end with the owner in it (metrics.played_to_end). A match that the owner
    left stays abandoned. The end_reason stays, so a normal end that comes later still replaces the row. With no
    ledger row yet but live events of the match, the fact is noted for insert_match (REPLAY_FINISHED_KEY): the engine
    stores a match that was open at its start only when the next match begins. The caller has stored the game with a
    decided winner. True when the row changed. No commit."""
    guid = _norm_guid(match_guid)
    row = con.execute("SELECT id, game_id, outcome, end_reason, end_json FROM matches WHERE match_guid = ?",
                      (guid,)).fetchone()
    if row is None:
        if (con.execute("SELECT 1 FROM live_events WHERE match_guid = ? LIMIT 1", (guid,)).fetchone() is not None
                and finished()):
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')",
                        (REPLAY_FINISHED_KEY.format(guid),))
        return False
    row_id, game_id, outcome, end_reason, end_json = row
    if (outcome != "abandoned" or end_reason not in REPLAY_DECIDES or _left_by_owner(con, guid, end_json)
            or not finished()):
        return False
    return con.execute(
        "UPDATE matches SET (won, outcome, own_score, opp_score) = (SELECT won, CASE WHEN won THEN 'win' ELSE 'loss' "
        "END, own_score, opp_score FROM games WHERE id = ?) WHERE id = ? AND EXISTS "
        "(SELECT 1 FROM games WHERE id = ?)", (game_id, row_id, game_id)).rowcount > 0


def insert_match(con: sqlite3.Connection, match_guid: str, ended_at: str, mode: str, playlist, own_score,
                 opp_score, won, outcome: str, coach_version: str, player_id: str | None = None,
                 end_reason: str | None = None, end_json: str | None = None,
                 started_at: str | None = None, replace: bool = False) -> None:
    """One matches ledger row unless match_guid is already stored (a replayed stream or a retried write never
    duplicates). focus_key stays NULL (the column is kept, nothing reads or writes it).
    A lost match carries end_reason (and end_json); a row without end_reason (the match's end event came)
    replaces a stored lost row of the same match, so the normal row wins and there is never a second row; the
    replace keeps the stored started_at when it brings none. `replace` (the owner rejoined the match) replaces any
    stored row of the match. started_at is the match's start (NULL when not given).
    A games row already stored for the match (its replay processed first) is joined at once, and it decides a lost
    match (correct_lost_match). No commit."""
    values = (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, coach_version, player_id)
    if end_reason is None:
        con.execute("UPDATE matches SET (ended_at, mode, playlist, own_score, opp_score, won, outcome, coach_version, "
                    "player_id, end_reason, end_json, started_at) = (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, "
                    "COALESCE(?, started_at)) WHERE match_guid = ? AND (end_reason IS NOT NULL OR ?)",
                    values[1:] + (started_at, match_guid, int(replace)))
    con.execute("INSERT OR IGNORE INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, "
                "outcome, coach_version, player_id, end_reason, end_json, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values + (end_reason, end_json, started_at))
    con.execute("UPDATE matches SET (game_id, playlist) = (SELECT id, playlist_id FROM games WHERE match_guid = ? "
                "ORDER BY id DESC LIMIT 1) WHERE match_guid = ? AND game_id IS NULL "
                "AND EXISTS (SELECT 1 FROM games WHERE match_guid = ?)", (match_guid, match_guid, match_guid))
    if con.execute("DELETE FROM meta WHERE key = ?", (REPLAY_FINISHED_KEY.format(_norm_guid(match_guid)),)).rowcount:
        correct_lost_match(con, match_guid, lambda: True)


def link_match(con: sqlite3.Connection, match_guid: str, game_id: int, playlist, won=None,
               finished=lambda: False) -> None:
    """Store the replay's MatchGuid (normalised) on its games row and join the match's ledger row to it, if the
    ledger row is already stored (else insert_match joins it later). When `won` is given, correct a win/loss ledger
    row to match the replay (for example a forfeit win stored as a loss), and a lost match when `finished()` is true
    (correct_lost_match). When `won` is None, leave both games.won and the ledger result unchanged. No commit."""
    guid = str(match_guid or "").replace("-", "").upper()
    con.execute("UPDATE games SET match_guid = ? WHERE id = ?", (guid, game_id))
    con.execute("UPDATE matches SET game_id = ?, playlist = ? WHERE match_guid = ?", (game_id, playlist, guid))
    if won is not None:
        won_i = int(bool(won))
        outcome = "win" if won_i else "loss"
        con.execute("UPDATE matches SET won = ?, outcome = ? WHERE match_guid = ? AND outcome IN ('win', 'loss')",
                    (won_i, outcome, guid))
        correct_lost_match(con, guid, finished)


def insert_mmr(con: sqlite3.Connection, playlist: int, value: int, source: str = "manual",
               account_id: str | None = None, tier: int | None = None, division: int | None = None) -> None:
    """One mmr snapshot entered now (timeutil.now_iso(), UTC; legacy rows are local 'YYYY-MM-DD HH:MM:SS'), of `account_id` ('Epic:<hex>') when known, with the PsyNet
    tier and division when known (NULL for manual rows). No commit."""
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (playlist, value, timeutil.now_iso(), source, account_id or None,
                 tier, division))


# the one definition (--mmr in __main__, via mmr_input)
MMR_PLAYLISTS = {"1v1": 10, "10": 10, "2v2": 11, "11": 11, "3v3": 13, "13": 13}
MMR_MAX = 3000


def mmr_input(playlist, value) -> tuple[int, int] | None:
    """(playlist id, MMR) for a valid manual entry (1v1/10, 2v2/11 or 3v3/13, an integer from 0 to MMR_MAX), else
    None."""
    pl = MMR_PLAYLISTS.get(str(playlist).strip().lower())
    try:
        mmr = int(str(value).strip())
    except ValueError:  # silent: parse fallback: not a number
        return None
    return (pl, mmr) if pl is not None and 0 <= mmr <= MMR_MAX else None


def _mmr_window_cutoff(when: datetime) -> str:
    """UTC YYYY-MM-DD lower bound for ISO/header mmr.entered_at strings that could still equal or follow `when`.
    Two days covers any +-23:59 ISO offset and any local DST clock change; Jan 1-6 widens to Dec 28 of the prior
    year so ISO week dates (YYYY-W52/W53) that land in early January stay inside the window."""
    from datetime import timedelta, timezone
    if when.year <= 1:
        return "0001-01-01"
    if when.year >= 9999 and when.month == 12 and when.day >= 26:
        return "9999-12-25"
    utc = when.astimezone(timezone.utc)
    if utc.month == 1 and utc.day <= 6:
        return f"{utc.year - 1:04d}-12-28"
    day = utc - timedelta(days=2)
    return f"{day.year:04d}-{day.month:02d}-{day.day:02d}"


def _last_mmr_row(con: sqlite3.Connection, cols: str, playlist: int, account_id: str | None) -> tuple | None:
    """The newest mmr row (`cols`) of a playlist, of one account when given (its id in any case): newest entered_at
    instant, then id (legacy local and new UTC stamps compare by instant through timeutil.parse_stored, not by text)."""
    where, args = (("playlist = ? AND LOWER(account_id) = LOWER(?)", (playlist, account_id)) if account_id
                   else ("playlist = ?", (playlist,)))
    best: tuple | None = None
    best_key: tuple[float, int] = (float("-inf"), -1)
    cutoff: str | None = None
    cur = con.execute(f"SELECT {cols}, entered_at, id FROM mmr WHERE {where} ORDER BY entered_at DESC, id DESC", args)
    try:
        while True:
            row = cur.fetchone()
            if row is None:
                break
            entered_at, row_id = row[-2], row[-1]
            when = timeutil.parse_stored(entered_at)
            key = (when.timestamp() if when is not None else float("-inf"), row_id)
            if best is None or key > best_key:
                best, best_key = row, key
                if when is not None:
                    cutoff = _mmr_window_cutoff(when)
            if cutoff is not None and (not isinstance(entered_at, str) or entered_at < cutoff):
                break
    finally:
        cur.close()
    if best is None or cutoff is None:
        return None if best is None else best[:-2]
    extras = con.execute(
        "SELECT id, entered_at FROM mmr WHERE playlist = ? AND entered_at < ? "
        "AND NOT (entered_at GLOB '[0-9][0-9][0-9][0-9]-*')",
        (playlist, cutoff),
    ).fetchall()
    if not extras:
        return best[:-2]
    better = [(k, rid) for rid, raw in extras if (k := (timeutil.instant_key(raw), rid)) > best_key]
    if not better:
        return best[:-2]
    better.sort(reverse=True)
    for _key, rid in better:
        if account_id:
            hit = con.execute(f"SELECT {cols} FROM mmr WHERE id = ? AND LOWER(account_id) = LOWER(?)",
                              (rid, account_id)).fetchone()
        else:
            hit = con.execute(f"SELECT {cols} FROM mmr WHERE id = ?", (rid,)).fetchone()
        if hit is not None:
            return hit
    return best[:-2]


def last_rank(con: sqlite3.Connection, playlist: int,
              account_id: str | None = None) -> tuple[int, int | None, int | None] | None:
    """(value, tier, division) of the last stored mmr row of a playlist (_last_mmr_row's ordering): of one account
    ('Epic:<hex>') when given, else the latest row of any account; tier and division are None on rows stored
    without them. None when there is no row."""
    row = _last_mmr_row(con, "value, tier, division", playlist, account_id)
    if row is None:
        return None
    return int(row[0]), (None if row[1] is None else int(row[1])), (None if row[2] is None else int(row[2]))


def rank_names_account(con: sqlite3.Connection, playlist: int) -> bool:
    """True when a stored mmr row of the playlist names its account (a row of an older database can hold none)."""
    return con.execute("SELECT 1 FROM mmr WHERE playlist = ? AND account_id IS NOT NULL LIMIT 1",
                       (playlist,)).fetchone() is not None


def ledger_counts(con: sqlite3.Connection, playlist: int) -> tuple[int, int, int]:
    """(baseline, next, abandoned) ledger matches of the playlist: the first BASELINE_GAMES rows are the
    baseline, the next COACHED_GAMES rows the second count; abandoned rows count in both and are also counted apart."""
    total, abandoned = con.execute("SELECT COUNT(*), COALESCE(SUM(outcome = 'abandoned'), 0) FROM matches "
                                   "WHERE playlist = ?", (playlist,)).fetchone()
    return (min(total, BASELINE_GAMES), min(max(total - BASELINE_GAMES, 0), COACHED_GAMES), int(abandoned))


STAT_VALUES_REV_KEY = "stat_values_rev"


def stat_values_rev(con: sqlite3.Connection) -> int | None:
    """The monotonic write counter of `stat_values` stored in `meta`: 0 when absent or malformed (one warning),
    None when the `meta` table does not exist (one warning). Propagates lock/busy errors."""
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (STAT_VALUES_REV_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            warn("db", exc, "stat_values revision read", once="db-stat-values-rev-missing")
            return None
        raise
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError) as exc:
        warn("db", exc, f"stat_values revision value {row[0]!r}", once="db-stat-values-rev-bad")
        return 0


def bump_stat_values_rev(con: sqlite3.Connection) -> int:
    """Increment the `stat_values` write counter in `meta` inside the caller's transaction (no commit).
    Returns the new revision (0 when `meta` does not exist). Propagates lock/busy errors."""
    try:
        row = con.execute(
            "INSERT INTO meta (key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(COALESCE(CAST(value AS INTEGER), 0) + 1 AS TEXT) "
            "RETURNING value",
            (STAT_VALUES_REV_KEY,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            warn("db", exc, "stat_values revision bump", once="db-stat-values-rev-missing")
            return 0
        raise
    return int(row[0]) if row and row[0] is not None else 0


GAMES_COUNTER_KEY = "games_counter:{}:{}"  # meta key per (account_id, playlist)
COUNTER_FALLS_KEY = "games_counter_falls"  # meta key holding the append-only list of counter falls


def _counter_int(val) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def _opt_placement_int(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        warn("db", exc, f"games counter placement value {val!r}", once="db-games-counter-placement-bad")
        return None


def _parse_games_counter(raw, key: str) -> dict | None:
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        warn("db", exc, f"games counter row {key}", once=f"db-games-counter-bad:{key}")
        return None
    if not isinstance(data, dict):
        return None
    value = _counter_int(data.get("value"))
    ts = data.get("ts")
    if value is None or not isinstance(ts, str) or not ts:
        return None
    if "first_ts" in data:
        first_ts = data.get("first_ts")
        if not isinstance(first_ts, str) or not first_ts:
            return None
    else:
        first_ts = ts  # Legacy rows omit first_ts; single-point span matches prior behavior
    prev_value = data.get("prev_value")
    prev_ts = data.get("prev_ts")
    if prev_value is None and prev_ts is None:
        pass
    elif _counter_int(prev_value) is not None and isinstance(prev_ts, str) and prev_ts:
        pass
    else:
        return None
    pm = data.get("placement_matches")
    pmp = data.get("placement_matches_played")
    if pm is not None and (not isinstance(pm, int) or isinstance(pm, bool)):
        return None
    if pmp is not None and (not isinstance(pmp, int) or isinstance(pmp, bool)):
        return None
    return {
        "value": value,
        "ts": ts,
        "first_ts": first_ts,
        "prev_value": prev_value,
        "prev_ts": prev_ts,
        "placement_matches": pm,
        "placement_matches_played": pmp,
    }


def _parse_counter_falls(raw) -> list[dict]:
    if not isinstance(raw, str):
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        warn("db", exc, "games counter falls", once="db-counter-falls-bad")
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        acct = item.get("account_id")
        pl = item.get("playlist")
        before_ts = item.get("before_fall_ts")
        fall_ts = item.get("fall_ts")
        before = _counter_int(item.get("before"))
        after = _counter_int(item.get("after"))
        if (isinstance(acct, str) and acct
                and isinstance(pl, int) and not isinstance(pl, bool)
                and isinstance(before_ts, str) and before_ts
                and isinstance(fall_ts, str) and fall_ts
                and before is not None and after is not None):
            out.append({
                "account_id": acct,
                "playlist": pl,
                "before_fall_ts": before_ts,
                "fall_ts": fall_ts,
                "before": before,
                "after": after,
            })
    return out


def games_counter(con: sqlite3.Connection, account_id: str, playlist: int, *, one_form: bool = False) -> dict | None:
    """Stored PsyNet games counter for `(account_id, playlist)` from `meta`, the account in any letter case (of two
    stored forms the newest read; `one_form`: only the row stored under exactly this form):
    `{"value", "ts", "first_ts", "prev_value", "prev_ts", "placement_matches", "placement_matches_played"}`,
    or None when absent or malformed (no exception). Legacy rows without `first_ts` read with `first_ts` equal to `ts`.
    Works on a read-only connection."""
    found = _stored_counter(con, account_id, playlist, one_form)
    return found[1] if found is not None else None


def _stored_counter(con: sqlite3.Connection, account_id: str, playlist: int, one_form: bool = False
                    ) -> tuple[str, dict] | None:
    """The meta key and the counter games_counter reads. Of two forms with one read time, the row written last."""
    acct = str(account_id or "").strip()
    if not acct or isinstance(playlist, bool):
        return None
    try:
        pl = int(playlist)
    except (TypeError, ValueError) as exc:
        warn("db", exc, f"games counter playlist {playlist!r}", once="db-games-counter-playlist-bad")
        return None
    key = GAMES_COUNTER_KEY.format(acct, pl)
    try:
        rows = con.execute(f"SELECT key, value FROM meta WHERE {'key = ?' if one_form else 'lower(key) = lower(?)'} "
                           "ORDER BY rowid DESC", (key,)).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            warn("db", exc, "games counter read", once="db-games-counter-missing")
            return None
        raise
    counters = [(stored, c) for stored, raw in rows if (c := _parse_games_counter(raw, stored)) is not None]
    return max(counters, key=lambda row: timeutil.instant_key(row[1]["ts"]), default=None)


def counter_falls(con: sqlite3.Connection, account_id: str | None = None) -> list[dict]:
    """Append-only list of recorded games-counter falls from `meta`, oldest first: each
    `{"account_id", "playlist", "before_fall_ts", "fall_ts", "before", "after"}`. Filters to `account_id` when given
    (any letter case); all accounts when None. Empty list when absent or malformed. Works on a read-only connection."""
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (COUNTER_FALLS_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            warn("db", exc, "games counter falls read", once="db-counter-falls-missing")
            return []
        raise
    if row is None or row[0] is None:
        return []
    falls = _parse_counter_falls(row[0])
    if account_id is None:
        return falls
    want = str(account_id).strip().lower()
    return [entry for entry in falls if entry["account_id"].lower() == want] if want else []


def record_games_counter(con: sqlite3.Connection, account_id: str, playlist: int, value: int, read_ts: str,
                         placement_matches: int | None = None,
                         placement_matches_played: int | None = None) -> bool:
    """Update the `meta` games-counter row for `(account_id, playlist)` inside the caller's transaction (no commit)
    and append one entry to `COUNTER_FALLS_KEY` when `value` is lower than the stored value. Returns True when a fall
    was appended, False otherwise. `playlist` and `value` are plain ints; anything else stores nothing."""
    acct = str(account_id or "").strip()
    ts = str(read_ts or "").strip()
    if not acct or not ts or not all(isinstance(n, int) and not isinstance(n, bool) for n in (playlist, value)):
        return False  # a text, float, bool or None number is no counter: never coerced
    pl, val = playlist, value
    if val < 0:
        return False
    pm = _opt_placement_int(placement_matches)
    pmp = _opt_placement_int(placement_matches_played)
    # The write goes to the row it continues: a second form of the account would hide or replace that row's span
    key, prev = _stored_counter(con, acct, pl) or (GAMES_COUNTER_KEY.format(acct, pl), None)
    if prev is None:
        row_data = {"value": val, "ts": ts, "first_ts": ts, "prev_value": None, "prev_ts": None,
                    "placement_matches": pm, "placement_matches_played": pmp}
        fell = False
    elif val == prev["value"]:
        row_data = {"value": val, "ts": ts, "first_ts": prev["first_ts"],
                    "prev_value": prev["prev_value"], "prev_ts": prev["prev_ts"],
                    "placement_matches": pm, "placement_matches_played": pmp}
        fell = False
    else:
        row_data = {"value": val, "ts": ts, "first_ts": ts, "prev_value": prev["value"], "prev_ts": prev["ts"],
                    "placement_matches": pm, "placement_matches_played": pmp}
        fell = val < prev["value"]
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, json.dumps(row_data, separators=(",", ":"))))
    if fell:
        falls = counter_falls(con)
        falls.append({
            "account_id": acct,
            "playlist": pl,
            "before_fall_ts": prev["ts"],
            "fall_ts": ts,
            "before": prev["value"],
            "after": val,
        })
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (COUNTER_FALLS_KEY, json.dumps(falls, separators=(",", ":"))))
    return fell
