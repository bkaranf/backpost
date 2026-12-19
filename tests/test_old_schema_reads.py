"""Read-only app readers wait cleanly when the database schema is below this build's SCHEMA_VERSION.

Offline tests: builds a real database at SCHEMA_VERSION - 1 using db.MIGRATIONS[:-1] (never hand-copied SQL),
verifies every app read-only caller returns its safe empty / not-ready state with no OperationalError, no warning
and no "no such column" line, then migrates the file via db.connect and verifies the exact same caller instances
answer in full (nothing cached past migration)."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import (
    app,
    brand,
    db,
    debrief,
    focus,
    journal,
    logutil,
    matches,
    opener,
    progress,
    site_stats,
    stat_views,
    stats_store,
)

NOW_EPOCH = 1_800_000_000.0
PLAYED_AT = "2026-11-20 18:10:00"
RUN_START = "2026-11-20T18:00:00+00:00"
RUN_END = "2026-11-20T19:00:00+00:00"
LIVE_END = "2026-11-20T18:05:00+00:00"
LIVE_GUID = "AAAA1111FA4E0000CCCC3333DDDD4444"
GAME_GUID = "11112222FA4E00005555666677778888"
REPLAY_HEADER = {
    "replay_meta": {
        "all_headers": [["MapName", "stadium_p"]],
        "team_zero": [],
        "team_one": [],
    }
}


def _seed_rows(con: sqlite3.Connection, tmp_path: Path, *, with_started_at: bool) -> dict:
    """Populate realistic games, live-only match, rl_sessions, stat_values, live_scoreboard, live_events and journal
    next entry on `con`. Returns inserted ids."""
    replay_file = tmp_path / "sample.replay"
    if not replay_file.exists():
        replay_file.write_bytes(b"not parsed")
    replay_path = str(replay_file)
    cur = con.execute(
        "INSERT INTO games (path, player_id, played_at, playlist_id, team_size, duration_s, won, own_score, "
        "opp_score, active_seconds, score, goals, assists, saves, shots, avg_speed, percent_behind_ball, "
        "percent_zero_boost, percent_supersonic_speed, percent_defensive_half, bcpm, amount_stolen, parsed_at, "
        "match_guid, game_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (replay_path, "Epic:me", PLAYED_AT, 11, 2, 300.0, 1, 3, 1, 300.0, 420.0, 2.0, 1.0, 2.0, 4.0, 1520.0, 62.0,
         8.0, 14.0, 48.0, 340.0, 180.0, "2026-11-20T18:15:00+00:00", GAME_GUID, GAME_GUID),
    )
    gid = int(cur.lastrowid)
    stats_store.write_stats(
        con, GAME_GUID,
        [{"player": "Epic:me", "name": "Player One", "is_owner": True, "team": 0, "key": k, "value": v}
         for k, v in (("movement.avg_speed", 1520.0), ("positioning.percent_behind_ball", 62.0),
                      ("movement.percent_supersonic_speed", 14.0))]
        + [{"player": stats_store.MATCH_PLAYER, "key": site_stats.PLAY_KEY, "value": 300.0}],
        site_stats.SOURCE, "v1", played_at=PLAYED_AT,
    )
    stats_store.write_stats(
        con, GAME_GUID,
        [{"player": "Epic:me", "name": "Player One", "is_owner": True, "team": 0, "key": k, "value": v}
         for k, v in (("core.score", 420.0), ("core.goals", 2.0), ("core.shots", 4.0), ("core.saves", 2.0))],
        "subtr", "v1", played_at=PLAYED_AT,
    )
    cur = con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        (RUN_START, RUN_END, RUN_END),
    )
    sid_closed = int(cur.lastrowid)
    cur = con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, NULL, 'playing', NULL)",
        ("2026-11-20T20:00:00+00:00",),
    )
    sid_open = int(cur.lastrowid)
    if with_started_at:
        con.execute(
            "INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
            "coach_version, player_id, end_reason, end_json, started_at) VALUES "
            "(?, ?, '2v2', 11, 2, 1, 1, 'win', 'v1', 'Epic:me', NULL, NULL, ?)",
            (LIVE_GUID, LIVE_END, "2026-11-20T18:01:00+00:00"),
        )
    else:
        con.execute(
            "INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
            "coach_version, player_id, end_reason, end_json) VALUES "
            "(?, ?, '2v2', 11, 2, 1, 1, 'win', 'v1', 'Epic:me', NULL, NULL)",
            (LIVE_GUID, LIVE_END),
        )
    con.execute(
        "INSERT INTO live_scoreboard (match_key, received_at, clock, overtime, player, player_name, team, score) "
        "VALUES (?, ?, 120.0, 0, 'Epic:me', 'Player One', 0, 300)",
        (LIVE_GUID, NOW_EPOCH - 30.0),
    )
    con.execute(
        "INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', '{}', "
        "'stats_api')",
        ("OPENMATCH11112222", NOW_EPOCH - 5.0),
    )
    con.execute(
        "INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES (?, 4, 15, 0, ?)",
        (journal.NEXT_KEY, "2026-11-20T17:00:00+00:00"),
    )
    con.commit()
    return {"gid": gid, "sid_closed": sid_closed, "sid_open": sid_open}


def _build_prev_version_db(path: Path, tmp_path: Path, monkeypatch) -> dict:
    """Build a real database at SCHEMA_VERSION - 1 using MIGRATIONS[:-1] (no hand-copied schema)."""
    prev_version = db.SCHEMA_VERSION - 1
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:-1])
        m.setattr(db, "SCHEMA_VERSION", prev_version)
        con = db.connect(path, backup_dir=tmp_path / "bk-build")
        try:
            assert db.schema_version(con) == prev_version
            cols = {r[1] for r in con.execute("PRAGMA table_info(matches)")}
            assert "started_at" not in cols
            return _seed_rows(con, tmp_path, with_started_at=False)
        finally:
            con.close()


def _make_api(tmp_path: Path, db_path: Path, monkeypatch, *, player_ids: list[str] | None = None):
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    demos = tmp_path / "demos"
    demos.mkdir(exist_ok=True)
    cfg = tmp_path / f"config-{len(list(tmp_path.glob('config-*.yaml')))}.yaml"  # each Api its own settings
    pids = ["Epic:me"] if player_ids is None else player_ids
    cfg.write_text(
        f"player_ids: {json.dumps(pids)}\ndemos_dir: {json.dumps(str(demos))}\n",
        encoding="utf-8",
    )
    sup_lines: list[str] = []
    sup = SimpleNamespace(
        status=lambda: SimpleNamespace(state="watching", label="Watching", rl_connected=True, last_line="",
                                       restart_in=None, off=False),
        _log=sup_lines.append,
    )
    api = app.Api(sup, reports, cfg, clock=lambda: NOW_EPOCH)
    import subtr_actor
    monkeypatch.setattr(subtr_actor, "get_replay_meta", lambda _path: REPLAY_HEADER)
    monkeypatch.setattr(api, "_db_path", lambda: str(db_path))
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda **_k: False)
    return api, sup_lines


def _capture_logs():
    """Install a logutil sink and reset once-keys so every warning emitted during the check is captured."""
    logutil.reset()
    sink_lines: list[str] = []
    prev = logutil.get_sink()
    logutil.set_sink(sink_lines.append)
    return sink_lines, prev


def _assert_clean_logs(capsys, sink_lines: list[str], sup_lines: list[str]) -> str:
    out = capsys.readouterr()
    combined = "\n".join([out.out, out.err, *sink_lines, *sup_lines])
    low = combined.lower()
    assert "no such column" not in low, combined
    assert "warning" not in low, combined
    assert "operationalerror" not in low, combined
    return combined


# ---------------------------------------------------------------- db.schema_ready

def test_schema_ready_below_at_above_and_unreadable(tmp_path, monkeypatch):
    """schema_ready returns False below SCHEMA_VERSION, True at and above it, and False without raising when
    the version cannot be read (closed connection, None, raising cursor, empty fetchone)."""
    old_path = tmp_path / "old.db"
    _build_prev_version_db(old_path, tmp_path, monkeypatch)
    ro_old = db.connect_readonly(old_path)
    try:
        assert db.schema_ready(ro_old) is False
    finally:
        ro_old.close()

    # Closed connection: False, no exception
    assert db.schema_ready(ro_old) is False

    # v0 raw database: False
    v0 = sqlite3.connect(":memory:")
    try:
        assert db.schema_version(v0) == 0
        assert db.schema_ready(v0) is False
    finally:
        v0.close()

    # Current version (read-only): True
    cur_path = tmp_path / "cur.db"
    db.connect(cur_path, backup_dir=tmp_path / "bk-cur").close()
    ro_cur = db.connect_readonly(cur_path)
    try:
        assert db.schema_ready(ro_cur) is True
    finally:
        ro_cur.close()

    # Newer version than this build: True (newer DB keeps existing path)
    newer = sqlite3.connect(":memory:")
    try:
        newer.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
        assert db.schema_ready(newer) is True
    finally:
        newer.close()

    # Unreadable / broken connections: False, never raises
    class _Boom:
        def execute(self, *_a):
            raise sqlite3.OperationalError("database is locked")

    class _EmptyFetch:
        def execute(self, *_a):
            return SimpleNamespace(fetchone=lambda: None)

    assert db.schema_ready(_Boom()) is False
    assert db.schema_ready(_EmptyFetch()) is False
    assert db.schema_ready(None) is False


# ---------------------------------------------------------------- old schema -> not-ready -> migrate -> full answer

def test_old_schema_callers_return_not_ready_and_recover_after_migration(tmp_path, monkeypatch, capsys):
    """Every read-only app caller sees a SCHEMA_VERSION - 1 database cleanly (safe not-ready state, no exception,
    no warning, no 'no such column', no write), and the exact same caller instances answer in full after db.connect
    migrates the file."""
    db_path = tmp_path / brand.DB_NAME
    ids = _build_prev_version_db(db_path, tmp_path, monkeypatch)
    gid, sid_closed = ids["gid"], ids["sid_closed"]

    stat_views._CACHE.clear()
    with db._RO_LOCK:
        db._RO_NOTED.clear()
    api, sup_lines = _make_api(tmp_path, db_path, monkeypatch)
    api_no_acct, sup_lines_roster = _make_api(tmp_path, db_path, monkeypatch, player_ids=[])
    api_absent, _ = _make_api(tmp_path, tmp_path / "absent" / brand.DB_NAME, monkeypatch)
    shell = app._App.__new__(app._App)
    shell.api = api
    state_dir = tmp_path / "state"
    start_logs: list[str] = []

    sink_lines, prev_sink = _capture_logs()
    try:
        # 1. journal_at_start and clear_next_entry
        assert app.journal_at_start(state_dir, db_path, start_logs.append, now=NOW_EPOCH) is None
        assert start_logs == []
        assert app.clear_next_entry(db_path) is None

        # 2. _warm_reads (must not populate caches or call latest_report)
        warm_calls: list[int] = []
        orig_owner_games = stat_views.owner_games
        monkeypatch.setattr(stat_views, "owner_games", lambda c: warm_calls.append(1) or orig_owner_games(c))
        assert api._warm_reads() is None
        assert warm_calls == []
        assert stat_views._CACHE == {}

        # 3. Home: latest_report (via _latest_stamp), _latest_card, _latest_live
        home_old = api.latest_report()
        assert home_old == {"latest": None, "empty": dict(debrief.EMPTY), "app_voice": {}}, home_old
        assert api._latest_card(gid) == {}
        assert api._latest_live(("probe",)) is None
        api._live_pick = None  # clear probe stamp before next check

        # 4. Api._read callers (every page bridge read): each answers as with no database file at all
        m_old = api.matches()
        assert m_old["ok"] is True and m_old["sessions"] == [] and m_old["has_more"] is False
        assert m_old["next_cursor"] is None and m_old["summary"] is None
        assert m_old["summaries"] == matches.strip_summaries(())

        reads = {
            "run_list": lambda a: a.run_list(),
            "session": lambda a: a.session(sid_closed),
            "match": lambda a: a.match(gid),
            "match_stats": lambda a: a.match_stats(gid),
            "progress_stats": lambda a: a.progress_stats("2v2"),
            "progress_trend": lambda a: a.progress_trend("2v2", "last8", "core.score"),
        }
        for name, read in reads.items():
            assert read(api) == read(api_absent), name

        prog_old = api.progress("2v2")
        assert prog_old == progress.empty("2v2", "last8")

        # 5. Further read-only callers: _roster_candidates / roster, _match_live_now, _engine_busy, has_latest
        monkeypatch.setattr(api_no_acct, "_signed_in", lambda _w: None)
        roster_old = api_no_acct.roster()
        assert roster_old == {"ok": True, "players": [], "needs_account": True, "account": None}
        # The two install and restart guards read a database below this build as live and busy (their doubt rule)
        assert api._match_live_now() is True
        assert api._engine_busy() is not None
        assert shell.has_latest() is False

        # 6. Focus reads on the old schema (the original live-only started_at failure)
        ro = db.connect_readonly(db_path)
        try:
            assert focus.run_live_only(ro, RUN_START, RUN_END) == []
            assert focus.live_only_matches(ro) == []
        finally:
            ro.close()

        # Verify: no warnings, no "no such column", no OperationalError, and the one "db: schema" line stayed
        combined = _assert_clean_logs(capsys, sink_lines, sup_lines + sup_lines_roster + start_logs)
        schema_lines = [line for line in combined.splitlines() if line.startswith("db: schema")]
        assert len(schema_lines) == 1 and f"v{db.SCHEMA_VERSION - 1}" in schema_lines[0], schema_lines

        # Verify no write happened: schema version is still SCHEMA_VERSION - 1 and journal next entry is intact
        check = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            assert db.schema_version(check) == db.SCHEMA_VERSION - 1
            assert check.execute("SELECT COUNT(*) FROM journal_days WHERE day = ?",
                                 (journal.NEXT_KEY,)).fetchone()[0] == 1
        finally:
            check.close()

        # --- Engine migrates the database ---
        db.connect(db_path, backup_dir=tmp_path / "bk-migrate").close()
        capsys.readouterr()
        sink_lines.clear()

        # Exact same Api / _App instances now answer in full (nothing cached past migration)
        home_now = api.latest_report()
        assert home_now.get("ok") is not False and home_now["latest"] is not None, home_now
        assert home_now["latest"]["game_id"] == gid
        card_now = api._latest_card(gid)
        assert card_now.get("own") == 3 and card_now.get("opp") == 1, card_now

        m_now = api.matches()
        assert m_now["ok"] is True and len(m_now["sessions"]) >= 1

        s_list_now = api.run_list()
        assert s_list_now["ok"] is True and len(s_list_now["sessions"]) == 2

        s_detail_now = api.session(sid_closed)
        assert s_detail_now["ok"] is True and len(s_detail_now["cards"]) == 2

        prog_now = api.progress("2v2")
        assert prog_now["ok"] is True and prog_now["total_games"] >= 1

        match_now = api.match(gid)
        assert match_now["ok"] is True and match_now["game_id"] == gid

        mstats_now = api.match_stats(gid)
        assert mstats_now["ok"] is True and mstats_now["values"]

        pstats_now = api.progress_stats("2v2")
        assert pstats_now["ok"] is True and len(pstats_now["stats"]) > 0

        ptrend_now = api.progress_trend("2v2", "last8", "core.score")
        assert ptrend_now["ok"] is True

        roster_now = api_no_acct.roster()
        assert roster_now["ok"] is True and [p["id"] for p in roster_now["players"]] == ["Epic:me"]

        assert api._match_live_now() is True
        assert api._engine_busy() == "a session playing"
        assert shell.has_latest() is True

        ro2 = db.connect_readonly(db_path)
        try:
            assert [m["match_guid"] for m in focus.run_live_only(ro2, RUN_START, RUN_END)] == [LIVE_GUID]
            assert [m["match_guid"] for m in focus.live_only_matches(ro2)] == [LIVE_GUID]
        finally:
            ro2.close()

        # _warm_reads now warms owner_games
        stat_views._CACHE.clear()
        api._latest_cache = api._live_pick = api._latest_game_cache = None
        warm_calls.clear()
        api._warm_reads()
        assert len(warm_calls) == 1

        # journal_at_start now clears the "next" entry
        app.journal_at_start(state_dir, db_path, start_logs.append, now=NOW_EPOCH)
        assert start_logs == ["app: journal: next entry cleared at start"]

        _assert_clean_logs(capsys, sink_lines, sup_lines + sup_lines_roster)
    finally:
        logutil.set_sink(prev_sink)
        stat_views._CACHE.clear()


# ---------------------------------------------------------------- current version: unchanged answers

def test_current_schema_callers_answer_as_before(tmp_path, monkeypatch, capsys):
    """On a database already at SCHEMA_VERSION, every caller answers in full with no extra warnings."""
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path, backup_dir=tmp_path / "bk")
    try:
        ids = _seed_rows(con, tmp_path, with_started_at=True)
    finally:
        con.close()
    gid, sid_closed = ids["gid"], ids["sid_closed"]

    stat_views._CACHE.clear()
    api, sup_lines = _make_api(tmp_path, db_path, monkeypatch)
    shell = app._App.__new__(app._App)
    shell.api = api
    start_logs: list[str] = []

    sink_lines, prev_sink = _capture_logs()
    try:
        assert api.matches()["ok"] is True and len(api.matches()["sessions"]) >= 1
        assert api.run_list()["ok"] is True and len(api.run_list()["sessions"]) == 2
        assert api.session(sid_closed)["ok"] is True and len(api.session(sid_closed)["cards"]) == 2
        assert api.progress("2v2")["ok"] is True
        assert api.match(gid)["ok"] is True
        assert api.match_stats(gid)["ok"] is True
        assert api.progress_stats("2v2")["ok"] is True
        assert api.progress_trend("2v2", "last8", "core.score")["ok"] is True
        assert api.latest_report()["latest"] is not None
        assert api._latest_card(gid)["own"] == 3
        assert api._match_live_now() is True
        assert api._engine_busy() == "a session playing"
        assert shell.has_latest() is True

        ro = db.connect_readonly(db_path)
        try:
            live = focus.run_live_only(ro, RUN_START, RUN_END)
            assert len(live) == 1 and live[0]["match_guid"] == LIVE_GUID and live[0]["started_at"] is not None
            assert len(focus.live_only_matches(ro)) == 1
        finally:
            ro.close()

        app.journal_at_start(tmp_path / "state", db_path, start_logs.append, now=NOW_EPOCH)
        assert start_logs == ["app: journal: next entry cleared at start"]
        _assert_clean_logs(capsys, sink_lines, sup_lines)
    finally:
        logutil.set_sink(prev_sink)
        stat_views._CACHE.clear()


# ---------------------------------------------------------------- newer schema keeps existing behaviour

def test_newer_schema_keeps_existing_behaviour(tmp_path, monkeypatch):
    """Rule 2: a database with user_version > SCHEMA_VERSION is not treated as below-version."""
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path, backup_dir=tmp_path / "bk")
    try:
        ids = _seed_rows(con, tmp_path, with_started_at=True)
        con.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
        con.commit()
    finally:
        con.close()

    api, _ = _make_api(tmp_path, db_path, monkeypatch)
    # _read does not short-circuit to missing on a newer version
    assert api.run_list()["ok"] is True and len(api.run_list()["sessions"]) == 2
    assert api.match(ids["gid"])["ok"] is True
    # clear_next_entry still refuses writes via journal.open_write (returns None with warning)
    sink_lines, prev_sink = _capture_logs()
    try:
        assert app.clear_next_entry(db_path) is None
        assert any("journal: clear the next entry" in line for line in sink_lines), sink_lines
    finally:
        logutil.set_sink(prev_sink)


def test_readers_inside_the_schema_step_and_a_connection_held_across_it(tmp_path, monkeypatch, capsys):
    """WAL: a page read while the engine's last schema step holds its write transaction (DDL done, not committed)
    answers as before the step, with no lock wait, no error and no warning; a read-only connection opened before the
    step and read after its commit sees the new schema in full (never half of it)."""
    db_path = tmp_path / brand.DB_NAME
    ids = _build_prev_version_db(db_path, tmp_path, monkeypatch)
    stat_views._CACHE.clear()
    api, sup_lines = _make_api(tmp_path, db_path, monkeypatch)
    api._read_timeout = 0.2  # a reader that waited on the step's lock would fail, not hang
    absent, _ = _make_api(tmp_path, tmp_path / "absent" / brand.DB_NAME, monkeypatch)
    held = db.connect_readonly(db_path)
    assert db.schema_ready(held) is False
    inside: dict = {}
    last = db.MIGRATIONS[-1]

    def step_with_readers(con, ctx):
        last.apply(con, ctx)
        assert con.in_transaction
        inside["run_list"] = api.run_list()
        inside["match"] = api.match(ids["gid"])
        inside["latest"] = api.latest_report()["latest"]
        inside["held_ready"] = db.schema_ready(held)

    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS[:-1], db.MigrationStep(last.version, last.name,
                                                                                    step_with_readers)))
    sink_lines, prev_sink = _capture_logs()
    try:
        db.connect(db_path, backup_dir=tmp_path / "bk-mid").close()
        assert inside["run_list"] == absent.run_list()
        assert inside["match"] == absent.match(ids["gid"])
        assert inside["latest"] is None and inside["held_ready"] is False
        _assert_clean_logs(capsys, sink_lines, sup_lines)

        assert db.schema_ready(held) is True
        cols = {r[1] for r in held.execute("PRAGMA table_info(matches)")}
        assert "started_at" in cols
        assert [m["match_guid"] for m in focus.live_only_matches(held)] == [LIVE_GUID]
        assert len(api.run_list()["sessions"]) == 2
    finally:
        held.close()
        logutil.set_sink(prev_sink)
        stat_views._CACHE.clear()


def test_two_readers_and_fresh_instance_after_migration(tmp_path, monkeypatch, capsys):
    """Two readers on an old file both return not-ready without locking out migration; after db.connect migrates
    the file, both existing readers and a fresh reader (restart) answer in full."""
    db_path = tmp_path / brand.DB_NAME
    ids = _build_prev_version_db(db_path, tmp_path, monkeypatch)
    stat_views._CACHE.clear()
    api_a, _ = _make_api(tmp_path, db_path, monkeypatch)
    api_b, _ = _make_api(tmp_path, db_path, monkeypatch)

    sink_lines, prev_sink = _capture_logs()
    try:
        assert api_a.run_list()["sessions"] == []
        assert api_b.latest_report()["latest"] is None
        _assert_clean_logs(capsys, sink_lines, [])

        db.connect(db_path, backup_dir=tmp_path / "bk-two").close()
        assert len(api_a.run_list()["sessions"]) == 2
        assert api_b.latest_report()["latest"] is not None
        api_restart, _ = _make_api(tmp_path, db_path, monkeypatch)
        assert api_restart.match(ids["gid"])["ok"] is True
        assert api_restart.session(ids["sid_closed"])["ok"] is True
    finally:
        logutil.set_sink(prev_sink)
        stat_views._CACHE.clear()
