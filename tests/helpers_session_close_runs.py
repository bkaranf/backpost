"""Helpers of test_session_close_slow.py: the last parts of its session close pipeline test (the run filters, a
failing close, an old database and the close backup), run in order by it. State crosses helpers in the dict
`kept_state`: _take reads the names an earlier part kept, _keep stores the names later parts read. Not collected
here: no test function."""
import os
import sqlite3
import threading
from datetime import datetime, timezone
from backpost import brand, db
from helpers_session_close import _take


def _session_close_parts_17_18(tmp_path, monkeypatch, kept_state):
    sid1, sid2, sid4, w, support, focus, gid_a = _take(kept_state, "sid1 sid2 sid4 w support focus gid_a")
    gid_b, gid_c, rows, api, advance, poll_thread = _take(kept_state, "gid_b gid_c rows api advance poll_thread")
    engine = kept_state.get("engine")

    # Run filters by SQL first, same results. Rows outside the windows: a game a week before run 1,
    # a game 1 minute before run 1 (inside a 1-day margin), a live match a week before run 4, and a fetched
    # replay (on disk, not processed) a day after run 4
    (s1, e1), (s2, _), (s4, e4) = (w.one("SELECT started_at, ended_at FROM rl_sessions WHERE id = ?", sid)
                                   for sid in (sid1, sid2, sid4))
    extra_games = [support._add_game(w.con, "2026-09-28 18-00-00", path=str(w.root / "week-before.replay")),
                   support._add_game(w.con, "2026-10-05 17-29-00", path=str(w.root / "minute-before.replay"))]
    db.insert_match(w.con, "e5e5e5e5-0000-4000-8000-00000000000e", "2026-09-28T22:20:00+00:00", "2v2", 11, 1, 2,
                    0, "loss", "rules")
    day_after = w.demos / "day-after.replay"
    day_after.write_bytes(b"C|synthetic replay|day after")
    w.con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                  ("day-after", datetime(2026, 10, 6, 22, 30, tzinfo=timezone.utc).astimezone().replace(
                      tzinfo=None).isoformat(timespec="seconds"), str(day_after)))
    w.con.commit()
    assert [g["id"] for g in focus.run_games(w.con, s1, e1)] == [gid_a, gid_b]
    assert [g["id"] for g in focus.run_games(w.con, s1, None)] == [gid_a, gid_b, gid_c]  # open run
    assert focus.run_games(w.con, s4, e4) == []
    assert [m["match_guid"] for m in focus.run_live_only(w.con, s4, e4)] == ["d4d4d4d4-0000-4000-8000-00000000000d"]
    assert [m["match_guid"] for m in focus.run_live_only(w.con, s4, None)] == [
        "d4d4d4d4-0000-4000-8000-00000000000d"]
    assert focus.run_live_only(w.con, s1, e1) == []
    assert focus.run_pending(w.con, e1, s2) == []
    assert focus.run_pending(w.con, e4, None) == [str(day_after)]
    assert focus.run_pending(w.con, e1, None) == [str(day_after)]
    w.con.execute(f"DELETE FROM games WHERE id IN ({extra_games[0]}, {extra_games[1]})")
    w.con.execute("DELETE FROM matches WHERE match_guid = 'e5e5e5e5-0000-4000-8000-00000000000e'")
    w.con.execute("DELETE FROM fetched_replays WHERE guid = 'day-after'")
    w.con.commit()
    day_after.unlink()

    # A run holding games A, B and C (3 analysed matches): saves held in 3 of 3. No EARLY READ, no tag
    # counts and no focus.FOCUS_TAG_ORDER (the goal analysis left). Clear sid1/sid2 so this synthetic run owns
    # A, B and C without overlapping them under focus.run_holding.
    w.con.execute("DELETE FROM rl_sessions WHERE id IN (?, ?)", (sid1, sid2))
    sid5 = w.con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES "
        "('2026-10-05T17:00:00+00:00', '2026-10-05T20:40:00+00:00', 'ready', '2026-10-05T20:41:00+00:00')"
    ).lastrowid
    w.con.commit()
    d5 = api.session(sid5)
    assert [c["game_id"] for c in d5["cards"]] == [gid_a, gid_b, gid_c], d5["cards"]
    assert not {"early_read", "patterns", "ga_total", "ga_tagged"} & set(d5), sorted(d5)
    assert (d5["best"]["metric"], d5["best"]["k"], d5["best"]["n"]) == ("saves", 3, 3), d5["best"]

    # A run whose close fails 5 times in a row ends in 'error', is not retried, and the Session page says so (one
    # Python string, no JS literal). A 'fetching' run waits for its close fetch, so this run starts 'analysing' (its
    # close fetch done). The close runs no session coaching and no report rewrite, so the failure is the close step
    # itself (the engine's _session_ready) raising.
    sid6 = w.con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES "
        "('2026-10-05T17:00:00+00:00', '2026-10-05T20:40:00+00:00', 'analysing', "
        "'2026-10-05T20:41:00+00:00')"
    ).lastrowid
    w.con.commit()
    failed = []

    def broken(*a, **k):
        failed.append(threading.get_ident())
        raise RuntimeError("session close failed")

    real_ready = engine[0]._session_ready
    monkeypatch.setattr(engine[0], "_session_ready", broken)
    for k in range(1, 5):
        advance()
        assert len(failed) == k and w.one("SELECT state FROM rl_sessions WHERE id = ?", sid6)[0] in (
            "fetching", "analysing"), (k, failed, rows())
    advance()
    assert len(failed) == 5 and w.one("SELECT state FROM rl_sessions WHERE id = ?", sid6)[0] == "error", (
        failed, rows())
    advance(2)
    assert len(failed) == 5, "a run in 'error' is not retried"
    assert all(t != poll_thread for t in failed), "session close on the poll thread"
    monkeypatch.setattr(engine[0], "_session_ready", real_ready)
    error_text = "Couldn't read every replay. The stats below use the matches that worked."
    d6 = api.session(sid6)
    assert d6["ok"] is True and d6["state"] == "error", d6
    assert (d6.get("progress") or {}).get("text") == error_text, d6.get("progress")  # the engine's own words

    # A run that is already 'ready' (e.g. queued again by a poll that read it before the worker's commit) handed
    # to the close is a no-op: no close step, no app signal, no failure counted (there is no digest and no report
    # rewrite any more)
    eng = engine[0]
    twice = []
    real_eng_signal, real_eng_ready = eng._signal_app, eng._session_ready
    monkeypatch.setattr(eng, "_session_ready", lambda *a, **k: twice.append(("ready",) + a[2:3]))
    monkeypatch.setattr(eng, "_signal_app", lambda con, sid, *a, **k: twice.append(("signal", sid) + a))
    try:
        started5, ended5 = w.one("SELECT started_at, ended_at FROM rl_sessions WHERE id = ?", sid5)
        assert w.one("SELECT state FROM rl_sessions WHERE id = ?", sid5) == ("ready",)
        eng._close_session(w.cfg, str(w.root / brand.DB_NAME), sid5, started5, ended5)
        assert twice == [], ("a closed run was closed again", twice)
        assert w.one("SELECT state FROM rl_sessions WHERE id = ?", sid5) == ("ready",)
        assert sid5 not in eng._close_failures, eng._close_failures
    finally:
        monkeypatch.setattr(eng, "_session_ready", real_eng_ready)
        monkeypatch.setattr(eng, "_signal_app", real_eng_signal)

    # An old-shaped database (rl_sessions without app_opened_at) upgrades in place; old rows count as opened
    old_db = tmp_path / "old.db"
    raw = sqlite3.connect(str(old_db))
    raw.executescript(
        "CREATE TABLE rl_sessions (id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, state TEXT "
        "CHECK(state IN ('playing','fetching','analysing','ready','empty')));\n"
        "INSERT INTO rl_sessions VALUES (1, '2026-10-04T17:00:00+00:00', '2026-10-04T18:00:00+00:00', 'ready');\n"
        "INSERT INTO rl_sessions VALUES (2, '2026-10-04T19:00:00+00:00', '2026-10-04T19:30:00+00:00', 'empty');\n"
        "INSERT INTO rl_sessions VALUES (3, '2026-10-04T20:00:00+00:00', '2026-10-04T21:00:00+00:00', "
        "'analysing');\n")
    raw.commit()
    before_rows = raw.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id").fetchall()
    raw.close()
    backup_module, backup_missing, close_backup_calls = _take(
        kept_state, "backup_module backup_missing close_backup_calls")
    for _ in range(2):  # idempotent
        mig = db.connect(old_db)
        try:
            assert "app_opened_at" in {r[1] for r in mig.execute("PRAGMA table_info(rl_sessions)")}
            assert mig.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id"
                               ).fetchall() == before_rows
            assert mig.execute("SELECT COUNT(*) FROM rl_sessions WHERE app_opened_at IS NULL").fetchone()[0] == 0
        finally:
            mig.close()
    # The upgraded table accepts state 'error' (the same in-place migration, of the CHECK)
    mig = db.connect(old_db)
    try:
        mig.execute("UPDATE rl_sessions SET state = 'error' WHERE id = 3")
        mig.commit()
        assert mig.execute("SELECT state FROM rl_sessions WHERE id = 3").fetchone() == ("error",)
    finally:
        mig.close()

    # The close backup: one backup.run per RL close (run 1 holds games A and B), on the watcher's config and database,
    # after the run's 'ready' is committed
    assert backup_module is not None, f"backpost/backup.py missing ({backup_missing})"
    assert len(close_backup_calls) == 1, ("backup.run calls on the close of run 1", close_backup_calls)
    b_cfg, b_db, b_written, _ = close_backup_calls[0]
    assert b_cfg is w.cfg, "backup.run gets the watcher cfg"
    assert os.path.normcase(os.path.abspath(b_db)) == os.path.normcase(str(w.root / brand.DB_NAME)), b_db
    assert b_written == "ready", ("backup.run before the run was ready", b_written)
