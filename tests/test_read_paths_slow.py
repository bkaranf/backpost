"""A real database lock forces these reads to wait for the busy timeout, so they run in the slow tier."""
from __future__ import annotations
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
import pytest
from rulings import JUDGEMENT_WORDS
from backpost import (
    app_signal,
    brand,
    db,
    focus,
    journal,
    logutil,
    matches,
    overlay,
    progress,
    roster,
    site_stats,
    stat_list,
    stat_views,
    stats_store,
)
from test_read_paths import (_insert_game, _make_api, _write_site_stats)

pytestmark = pytest.mark.slow  # slow tier: real busy waits on a locked database


@contextmanager
def _exclusive_lock(db_path: Path):
    """Hold a real SQLite exclusive lock on `db_path` so another connection fails with database is locked."""
    locker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        locker.execute("PRAGMA locking_mode=EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        yield locker
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

def test_latest_report_fails_on_locked_db_and_keeps_empty_on_readable_empty_db(tmp_path):
    # Missing DB and empty readable DB both answer no match
    missing_api, _ = _make_api(tmp_path / "missing", create_db=False)
    res_missing = missing_api.latest_report()
    assert res_missing.get("ok") is not False and res_missing["latest"] is None
    assert matches.latest_game_id(tmp_path / "missing" / brand.DB_NAME) is None

    empty_api, _ = _make_api(tmp_path / "empty", create_db=True, with_game=False)
    res_empty = empty_api.latest_report()
    assert res_empty.get("ok") is not False and res_empty["latest"] is None

    # Locked DB with a stored game fails with ok: False instead of "No matches yet", and recovers once unlocked
    api, db_path = _make_api(tmp_path / "locked", create_db=True, with_game=True)
    with _exclusive_lock(db_path):
        failed = api.latest_report()
        assert failed["ok"] is False and "latest" not in failed and failed.get("error")
        with pytest.raises(sqlite3.OperationalError):
            matches.latest_game_id(db_path, timeout=0.05)

    # Failed read was not cached: once unlocked, latest_report returns the match
    recovered = api.latest_report()
    assert recovered.get("ok") is not False and recovered["latest"]["game_id"] == 1


def test_latest_report_fails_when_latest_game_id_or_card_hits_locked_db(tmp_path, monkeypatch):
    api, db_path = _make_api(tmp_path / "gid_locked", create_db=True, with_game=True)
    monkeypatch.setattr(api, "_latest_live", lambda _mtime: None)
    with _exclusive_lock(db_path):
        failed = api.latest_report()
    assert failed["ok"] is False and "latest" not in failed and failed.get("error")

    # Lock lands right before _latest_card: latest_report fails without caching an empty card, and recovers
    api2, db_path2 = _make_api(tmp_path / "card_locked", create_db=True, with_game=True)
    monkeypatch.setattr(api2, "_latest_live", lambda _mtime: None)
    monkeypatch.setattr(api2, "_latest_game_id", lambda _mtime: 1)
    with _exclusive_lock(db_path2):
        with pytest.raises(sqlite3.OperationalError):
            api2._latest_card(1)
        card_failed = api2.latest_report()
    assert card_failed["ok"] is False and "latest" not in card_failed and card_failed.get("error")
    recovered = api2.latest_report()
    assert recovered.get("ok") is not False and recovered["latest"]["own"] == 3


def test_journal_missing_db_returns_empty_state_and_unreadable_db_returns_error(tmp_path):
    api, missing_db = _make_api(tmp_path / "first_start", create_db=False)
    today = api.journal_today()
    assert today["ok"] is True
    assert today["entry"]["day"] == journal.NEXT_KEY
    assert today["entry"]["recorded"] == 0 and today["entry"]["state"] == "empty"
    assert today["names"] == [] and today["dot"] is False and today["last_sleep"] is None

    jstats = api.journal_stats()
    assert jstats["ok"] is True
    assert jstats["games"] == 0 and jstats["games_in_range"] == 0 and jstats["journal_sessions"] == 0
    assert set(jstats["groups"]) == {"mood", "substances", "sleep"}

    jpage = api.journal_page()
    assert jpage["ok"] is True
    assert jpage["entry"]["day"] == journal.NEXT_KEY and jpage["stats"]["games"] == 0
    assert not missing_db.exists(), "journal reads must never create the database file"

    # Existing DB that cannot be read (locked) still fails
    locked_api, db_path = _make_api(tmp_path / "locked", create_db=True)
    with _exclusive_lock(db_path):
        assert locked_api.journal_today() == {"ok": False, "code": "read", "message": journal.READ_FAULT}
        assert locked_api.journal_stats() == {
            "ok": False, "code": "read", "message": "Journal stats didn't load.",
        }
        assert locked_api.journal_page() == {"ok": False, "code": "read", "message": journal.READ_FAULT}

    # Zero-byte file, non-DB file, and SQLite DB without journal tables all fail cleanly
    for label, setup in (
        ("zero_byte", lambda p: p.write_bytes(b"")),
        ("not_sqlite", lambda p: p.write_bytes(b"not a database")),
        ("no_journal_tables", lambda p: sqlite3.connect(p).executescript(
            "CREATE TABLE games (id INTEGER PRIMARY KEY);").close()),
    ):
        bad_api, bad_db = _make_api(tmp_path / label, create_db=False)
        setup(bad_db)
        assert bad_api.journal_today()["ok"] is False, label
        assert bad_api.journal_stats()["ok"] is False, label
        assert bad_api.journal_page()["ok"] is False, label


def test_read_callers_each_return_their_own_error_sentence(tmp_path):
    api, db_path = _make_api(tmp_path, create_db=True, with_game=True)
    expected = {
        "latest_report": (lambda: api.latest_report(), "Your latest match didn't load. Try again."),
        "matches": (lambda: api.matches(), "Matches didn't load. Try again."),
        "sessions": (lambda: api.run_list(), "Sessions didn't load. Try again."),
        "session": (lambda: api.session(1), "This session didn't load. Try again."),
        "progress": (lambda: api.progress("2v2"), "Progress didn't load. Try again."),
        "match": (lambda: api.match(1), "This match didn't load. Try again."),
        "match_stats": (lambda: api.match_stats(1), "Match stats didn't load. Try again."),
        "progress_stats": (lambda: api.progress_stats("2v2"), "Stat list didn't load. Try again."),
        "progress_trend": (
            lambda: api.progress_trend("2v2", "90d", "core.score"),
            "Stat trend didn't load. Try again.",
        ),
    }
    seen = set()
    with _exclusive_lock(db_path):
        for name, (call, sentence) in expected.items():
            res = call()
            assert res["ok"] is False, name
            assert res["error"] == sentence, (name, res)
            low = sentence.lower()
            assert not any(re.search(rf"\b{re.escape(w)}\b", low) for w in JUDGEMENT_WORDS), (name, sentence)
            seen.add(sentence)
    assert len(seen) == len(expected)


def test_match_stat_list_and_progress_narrow_missing_table_vs_locked(tmp_path, monkeypatch):
    # Missing tables still return empty stats / empty live & history rows
    con = db.connect(":memory:")
    gid = _insert_game(con, idx=1)
    con.execute("DROP TABLE stat_values")
    res = stat_list.match_stat_list(con, gid)
    assert res["ok"] is True and res["stats"] == {} and res["values"] == {}

    con.execute("DROP TABLE matches")
    con.execute("DROP TABLE psynet_matches")
    assert progress._history(con, 11, "Epic:owner1") == []
    rows = progress._rows(con, 11, "Epic:owner1")
    assert len(rows) == 1 and rows[0]["game_id"] == gid

    # Locked / busy OperationalError propagates out of stat_list.match_stat_list
    monkeypatch.setattr(stats_store, "match_stats",
                        lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        stat_list.match_stat_list(con, gid)
    con.close()

    # Real exclusive lock on a disk DB propagates out of progress._rows and progress._history
    db_path = tmp_path / brand.DB_NAME
    disk = db.connect(db_path)
    _insert_game(disk, idx=1)
    disk.commit()
    disk.close()
    ro = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.05)
    try:
        with _exclusive_lock(db_path):
            with pytest.raises(sqlite3.OperationalError):
                progress._history(ro, 11, "Epic:owner1")
            with pytest.raises(sqlite3.OperationalError):
                progress._rows(ro, 11, "Epic:owner1", abandoned=set(), history=[])
        # Also prove both `matches` except blocks in _rows re-raise a lock error (after `games` succeeds)
        for fail_on_call in (1, 2):
            calls = [0]

            class _LockOnMatches:
                def execute(self, sql, *args):
                    if "FROM matches" in sql:
                        calls[0] += 1
                        if calls[0] == fail_on_call:
                            raise sqlite3.OperationalError("database is locked")
                    return ro.execute(sql, *args)

            with pytest.raises(sqlite3.OperationalError, match="locked"):
                progress._rows(_LockOnMatches(), 11, "Epic:owner1", abandoned=set(), history=[])
    finally:
        ro.close()


def test_roster_returns_ok_false_on_locked_database(tmp_path, monkeypatch):
    api, db_path = _make_api(tmp_path, create_db=True)
    monkeypatch.setattr(api, "_take_signed_in", lambda *_a, **_kw: None)
    with _exclusive_lock(db_path):
        res = api.roster()
    assert res == {
        "ok": False,
        "error": "Your account didn't load. Try again.",
        "players": [],
        "saved": [],
        "needs_account": True,
        "account": None,
    }
    low = res["error"].lower()
    assert not any(re.search(rf"\b{re.escape(w)}\b", low) for w in JUDGEMENT_WORDS)
    recovered = api.roster()
    assert recovered["ok"] is True and recovered["needs_account"] is True


def test_overlay_newest_played_game_survives_locked_db_and_recovers(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    db_path = tmp_path / brand.DB_NAME
    # Missing DB returns None without warning
    logutil.reset()
    emitted: list[str] = []
    prev_sink = logutil.get_sink()
    logutil.set_sink(emitted.append)
    try:
        assert overlay.newest_played_game(reports) is None
        assert emitted == []

        con = db.connect(db_path)
        _insert_game(con, idx=1, played_at="2026-11-20 18:00:00")
        gid2 = _insert_game(con, idx=2, played_at="2026-11-21 18:00:00")
        con.commit()
        con.close()

        orig_latest = matches.latest_game_id
        monkeypatch.setattr(matches, "latest_game_id", lambda p, timeout=0.05: orig_latest(p, timeout=timeout))
        monkeypatch.setattr(overlay.opener, "foreground_desc", lambda: "test")
        monkeypatch.setattr(overlay.opener, "rl_running", lambda: False)

        opened: list[int] = []
        opened_ev = threading.Event()
        monkeypatch.setattr(app_signal, "signal_open", lambda target: (opened.append(target), opened_ev.set(), True)[2])

        ov = overlay.Overlay(reports_dir=reports)
        ov.phase_fn = lambda: "menu"
        ov.open_runner = lambda fn: fn()
        ov.controller = None  # Off state: exercises _run_debrief -> _tick_off -> _chord_report -> _open_step
        req_done = threading.Event()
        real_step = ov._open_step

        def tracked_step(phase):
            asked = ov.pending_report is not None
            try:
                real_step(phase)
            finally:
                if asked:
                    req_done.set()

        ov._open_step = tracked_step
        thread = threading.Thread(target=ov._run_debrief, daemon=True)
        thread.start()
        try:
            with _exclusive_lock(db_path):
                assert overlay.newest_played_game(reports) is None
                for _ in range(2):
                    req_done.clear()
                    ov.q.put(("report",))
                    assert req_done.wait(timeout=5.0), "overlay report request did not complete"
                assert thread.is_alive(), "overlay thread must stay alive when DB is locked"
                assert opened == [] and ov.pending_report is None

            warnings = [line for line in emitted if "overlay: warning newest game read:" in line]
            assert len(warnings) == 1, emitted

            # After the lock is released, direct call and next chord on the same thread both return the newest game
            assert overlay.newest_played_game(reports) == gid2
            req_done.clear()
            ov.q.put(("report",))
            assert req_done.wait(timeout=5.0)
            assert opened_ev.wait(timeout=5.0)
            assert opened == [gid2]
            assert thread.is_alive()
        finally:
            ov.q.put(("quit",))
            thread.join(timeout=5.0)
            assert not thread.is_alive()
    finally:
        logutil.set_sink(prev_sink)
        logutil.reset()


def test_roster_raises_on_locked_db_and_api_returns_error(tmp_path):
    api, db_path = _make_api(tmp_path / "roster_lock", create_db=True, with_game=False)
    con = db.connect(db_path)
    con.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                "VALUES (?, ?, ?, ?, ?)", ("M1", 10.0, "Epic:owner1", "Owner", 0))
    con.commit()
    con.close()

    with _exclusive_lock(db_path):
        with pytest.raises(sqlite3.OperationalError):
            roster.open_readonly(db_path, timeout=0.05)
        ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError):
                roster.live_players(ro)
        finally:
            ro.close()
        res = api.roster()
        assert res["ok"] is False and res.get("error") and res["players"] == []

    # Unlocked: returns the live player cleanly
    ok = api.roster()
    assert ok["ok"] is True and any(p["id"] == "Epic:owner1" for p in ok["players"])

    # Missing live_scoreboard table still returns [] (not an error)
    old_db = tmp_path / "old_no_live.db"
    old_con = sqlite3.connect(old_db)
    try:
        assert roster.live_players(old_con) == []
    finally:
        old_con.close()


def test_live_only_matches_raises_on_locked_db_and_keeps_missing_table_empty(tmp_path):
    db_path = tmp_path / "live_lock.db"
    con = db.connect(db_path)
    db.insert_match(con, "LIVE1", "2026-11-20T18:10:00+00:00", "2v2", 11, 2, 1, 1, "win", "v1", "Epic:owner1")
    con.commit()
    con.close()

    with _exclusive_lock(db_path):
        ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError):
                focus.live_only_matches(ro)
        finally:
            ro.close()
    ro = db.connect_readonly(db_path, timeout=0.05)
    try:
        assert len(focus.live_only_matches(ro)) == 1
    finally:
        ro.close()

    # Missing table still returns []
    empty = sqlite3.connect(":memory:")
    try:
        assert focus.live_only_matches(empty) == []
    finally:
        empty.close()


def test_lost_matches_raises_on_locked_db_and_keeps_missing_table_empty(tmp_path):
    db_path = tmp_path / "lost_lock.db"
    con = db.connect(db_path)
    db.insert_match(con, "LOST1", "2026-11-20T18:10:00+00:00", "2v2", 11, 1, 2, 0, "abandoned", "v1", "Epic:owner1")
    con.execute("UPDATE matches SET end_reason = 'rl_closed' WHERE match_guid = 'LOST1'")
    con.commit()
    con.close()

    with _exclusive_lock(db_path):
        ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError):
                matches.lost_matches(ro)
        finally:
            ro.close()
    ro = db.connect_readonly(db_path, timeout=0.05)
    try:
        assert len(matches.lost_matches(ro)) == 1
    finally:
        ro.close()

    # Missing table still returns []
    empty = sqlite3.connect(":memory:")
    try:
        assert matches.lost_matches(empty) == []
    finally:
        empty.close()


def test_pick_account_and_page_callers_return_error_on_locked_db(tmp_path):
    api, db_path = _make_api(tmp_path / "caller_lock", create_db=True, with_game=True)
    con = db.connect(db_path)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                ("2026-11-20T18:00:00+00:00", "2026-11-20T18:30:00+00:00", "ready"))
    con.commit()
    con.close()

    with _exclusive_lock(db_path):
        picked = api.pick_account("Epic:me")
        assert picked == {"ok": False, "message": "Your account didn't load. Try again."}
        assert api.matches()["ok"] is False
        assert api.match(1)["ok"] is False
        assert api.session(1)["ok"] is False
        assert api.latest_report()["ok"] is False


def test_stat_views_rev_edge_cases_and_locked_db(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        # Fresh DB before any stat_values write has rev 0
        assert db.stat_values_rev(con) == 0

        _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()

        # Malformed meta value reads as 0 and recovers on next write
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (db.STAT_VALUES_REV_KEY, "corrupt-value"))
        con.commit()
        assert db.stat_values_rev(con) == 0
        reads: list[int] = []
        orig_read = stat_views._read_games
        monkeypatch.setattr(stat_views, "_read_games", lambda c: (reads.append(1) or orig_read(c)))
        assert len(stat_views.owner_games(con)) == 1 and len(reads) == 1
        _write_site_stats(con, f"{1:032X}", supersonic=16.5)
        con.commit()
        assert db.stat_values_rev(con) == 2  # two write_stats calls in _write_site_stats: 0 -> 1 -> 2
        updated = stat_views.owner_games(con)
        assert len(reads) == 2 and updated[0]["values"]["movement.percent_supersonic_speed"] == 16.5
    finally:
        con.close()

    # Exclusive lock propagates out of owner_games (never swallowed as missing table)
    ro = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.05)
    try:
        with _exclusive_lock(db_path):
            with pytest.raises(sqlite3.OperationalError):
                stat_views.owner_games(ro)
    finally:
        ro.close()

    # Missing meta table disables caching cleanly (no stale reads, no crash on bump)
    no_meta = db.connect(tmp_path / "nometa.db")
    try:
        _insert_game(no_meta, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(no_meta, f"{1:032X}", score=400.0, speed=1500.0)
        no_meta.execute("DROP TABLE meta")
        no_meta.commit()
        assert db.stat_values_rev(no_meta) is None
        assert db.bump_stat_values_rev(no_meta) == 0
        reads_nm: list[int] = []
        monkeypatch.setattr(stat_views, "_read_games", lambda c: (reads_nm.append(1) or orig_read(c)))
        assert len(stat_views.owner_games(no_meta)) == 1
        assert len(stat_views.owner_games(no_meta)) == 1
        assert len(reads_nm) == 2  # uncached without meta
    finally:
        no_meta.close()
        stat_views._CACHE.clear()


def test_owner_stat_keys_uncached_without_stamp_and_baseline_change(tmp_path, monkeypatch):
    stat_list._OWNER_KEYS_CACHE.clear()
    # 1. In-memory DB: stamp is None, never cached
    mem = db.connect(":memory:")
    try:
        _insert_game(mem, idx=1, playlist_id=11, played_at="2026-11-01 18:00:00")
        _write_site_stats(mem, f"{1:032X}")
        mem.commit()
        stat_list.owner_stat_keys(mem, "2v2")
        sqls: list[str] = []
        mem.set_trace_callback(sqls.append)
        stat_list.owner_stat_keys(mem, "2v2")
        mem.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in sqls), sqls
        assert stat_list._OWNER_KEYS_CACHE == {}
    finally:
        mem.close()

    # 2. Missing meta table: stamp is None, never cached
    no_meta = db.connect(tmp_path / "nometa_keys.db")
    try:
        _insert_game(no_meta, idx=1, playlist_id=11, played_at="2026-11-01 18:00:00")
        _write_site_stats(no_meta, f"{1:032X}")
        no_meta.execute("DROP TABLE meta")
        no_meta.commit()
        stat_list.owner_stat_keys(no_meta, "2v2")
        sqls_nm: list[str] = []
        no_meta.set_trace_callback(sqls_nm.append)
        stat_list.owner_stat_keys(no_meta, "2v2")
        no_meta.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in sqls_nm), sqls_nm
        assert stat_list._OWNER_KEYS_CACHE == {}
    finally:
        no_meta.close()

    # 3. Baseline file change invalidates cached row side without DB writes
    db_path = tmp_path / "base_change.db"
    con = db.connect(db_path)
    try:
        for i in range(1, 21):
            _insert_game(con, idx=i, playlist_id=11, played_at=f"2026-11-{i:02d} 18:00:00")
            stats_store.write_stats(con, f"{i:032X}", [
                {"player": "Epic:owner1", "name": "Owner", "team": 0, "is_owner": True,
                 "key": "movement.percent_supersonic_speed", "value": 20.0 if i > 10 else 10.0},
            ], site_stats.SOURCE, "test-1")
        con.commit()
        with_base = stat_list.owner_stat_keys(con, "2v2")
        row_with = next(r for r in with_base["rows"] if r["key"] == "movement.percent_supersonic_speed")
        assert row_with["side"] == "toward"
        warm_sqls: list[str] = []
        con.set_trace_callback(warm_sqls.append)
        assert stat_list.owner_stat_keys(con, "2v2") == with_base
        con.set_trace_callback(None)
        assert not any("FROM stat_values" in s for s in warm_sqls), warm_sqls

        monkeypatch.setattr(stat_list, "BASELINE_FILE", tmp_path / "missing_baseline.json")
        stat_list._BASELINE_CACHE.clear()
        without_base = stat_list.owner_stat_keys(con, "2v2")
        row_without = next(r for r in without_base["rows"] if r["key"] == "movement.percent_supersonic_speed")
        assert row_without["side"] is None
    finally:
        con.close()
        stat_list._BASELINE_CACHE.clear()
        stat_list._OWNER_KEYS_CACHE.clear()

    # 4. Exclusive lock propagates out of owner_stat_keys without populating cache
    ro = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.05)
    try:
        with _exclusive_lock(db_path):
            with pytest.raises(sqlite3.OperationalError):
                stat_list.owner_stat_keys(ro, "2v2")
        assert stat_list._OWNER_KEYS_CACHE == {}
    finally:
        ro.close()
