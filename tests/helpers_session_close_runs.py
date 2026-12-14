"""Helpers of test_session_close_slow.py: the parts of its one session close test, run in order by it. State crosses
helpers in the dict `kept_state`: _take reads the names an earlier part kept, _keep stores the names later parts read.
Not collected here: no test function."""
import dataclasses
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from backpost import brand, db, pipeline
from types import SimpleNamespace


def _take(s, names):
    return [s.get(n) for n in names.split()]


def _keep(s, scope, names):
    s.update((n, scope[n]) for n in names.split() if n in scope)


def _session_close_parts_17_18(tmp_path, monkeypatch, kept_state):
    sid1, sid2, sid4, w, support, focus, gid_a = _take(kept_state, "sid1 sid2 sid4 w support focus gid_a")
    gid_b, gid_c, rows, api, advance, poll_thread = _take(kept_state, "gid_b gid_c rows api advance poll_thread")
    write_spy, spy, engine, coached = _take(kept_state, "write_spy spy engine coached")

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
    # the run_games query is served by an index on games(played_at); the other filter columns are indexed too
    def indexed(table, column):
        return [name for _, name, *_ in w.con.execute(f"PRAGMA index_list({table})")
                if [r[2] for r in w.con.execute(f"PRAGMA index_info('{name}')")] == [column]]

    for table, column in (("games", "played_at"), ("matches", "ended_at"), ("fetched_replays", "fetched_at"),
                          ("rl_sessions", "state")):
        assert indexed(table, column), f"no index on {table}({column})"
    traced = []
    w.con.set_trace_callback(traced.append)
    try:
        focus.run_games(w.con, s1, e1)
    finally:
        w.con.set_trace_callback(None)
    plans = [" | ".join(r[3] for r in w.con.execute("EXPLAIN QUERY PLAN " + sql))
             for sql in traced if sql.lstrip().upper().startswith("SELECT") and " games" in sql]
    assert plans and any(name in plan for plan in plans for name in indexed("games", "played_at")), plans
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
    assert not hasattr(focus, "FOCUS_TAG_ORDER"), "the focus tag order left"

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
        assert twice == [] and coached == [], ("a closed run was closed again", twice, coached)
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
    _keep(kept_state, locals(), "failed k")
    backup_module, backup_missing, close_backup_calls = _take(
        kept_state, "backup_module backup_missing close_backup_calls")
    w, gid_a, gid_b, real_backup_run = _take(kept_state, "w gid_a gid_b real_backup_run")
    capsys = kept_state.get("capsys")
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

    # Backup of the DB and reports, keep 7, no clips
    assert backup_module is not None, f"backpost/backup.py missing ({backup_missing})"
    import dataclasses
    import logging
    import shutil
    import subprocess
    from datetime import timedelta
    # One backup.run per RL close (run 1 holds games A and B), after the run is ready
    assert len(close_backup_calls) == 1, ("backup.run calls on the close of run 1", close_backup_calls)
    b_cfg, b_db, b_written, _ = close_backup_calls[0]
    assert b_cfg is w.cfg, "backup.run gets the watcher cfg"
    assert os.path.normcase(os.path.abspath(b_db)) == os.path.normcase(str(w.root / brand.DB_NAME)), b_db
    # backup.run runs after 'ready' is committed (it ran after the run's report rewrites, which left)
    assert b_written == "ready", ("backup.run before the run was ready", b_written)
    assert callable(real_backup_run), "backpost.backup.run missing"
    assert callable(getattr(backup_module, "target_dir", None)), "backpost.backup.target_dir missing"
    assert callable(getattr(backup_module, "register_task", None)), "backpost.backup.register_task missing"

    records = []

    class BackupLogHandler(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                records.append(record.getMessage())

    backup_log_handler = BackupLogHandler(level=logging.WARNING)
    root_logger = logging.getLogger()
    root_logger.addHandler(backup_log_handler)

    def emitted():  # printed lines plus warning records since the last call (the codebase logs with print)
        out = capsys.readouterr()
        lines = [ln for ln in (out.out + out.err).splitlines() if ln.strip()] + list(records)
        records.clear()
        return lines
    _keep(kept_state, locals(), "b_cfg emitted root_logger backup_log_handler")


def _session_close_part_19(tmp_path, monkeypatch, kept_state):
    w, backup_module, emitted, real_backup_run = _take(kept_state, "w backup_module emitted real_backup_run")
    root_logger, backup_log_handler = _take(kept_state, "root_logger backup_log_handler")

    try:
        # A WAL database (rows still in the -wal file) and a reports tree with reports/clips/x.mp4
        b_root = tmp_path / "backup"
        data = b_root / "data"
        (data / "reports" / "clips").mkdir(parents=True)
        (data / "reports" / "assets").mkdir()
        (data / "reports" / "game-1.html").write_text("<p>game report</p>", encoding="utf-8")
        (data / "reports" / "assets" / "app.css").write_text("body{}", encoding="utf-8")
        (data / "reports" / "clips" / "x.mp4").write_bytes(b"\x00game clip")
        src_db = data / brand.DB_NAME
        one_drive = b_root / "OneDrive"
        one_drive.mkdir()
        target = one_drive / "BackpostBackup"
        live_con = sqlite3.connect(str(src_db))
        try:
            assert live_con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            live_con.execute("PRAGMA wal_autocheckpoint=0")
            live_con.execute("CREATE TABLE backup_rows (id INTEGER PRIMARY KEY, v TEXT)")
            live_con.executemany("INSERT INTO backup_rows (v) VALUES (?)", [(f"row{i}",) for i in range(37)])
            live_con.commit()
            assert (data / (brand.DB_NAME + "-wal")).is_file(), "setup: rows not in the WAL file"
            b_cfg = dataclasses.replace(w.cfg, backup_dir=str(target))  # Config.backup_dir
            assert Path(backup_module.target_dir(b_cfg)) == target, "backup_dir overrides the target"
            assert Path(backup_module.target_dir(dataclasses.replace(w.cfg, backup_dir=None))) == (
                Path.home() / "OneDrive" / backup_module.BACKUP_FOLDER), "default under OneDrive"
            emitted()
            stamp = real_backup_run(b_cfg, str(src_db), now=datetime(2026, 11, 6, 3, 0, 0))
        finally:
            live_con.close()
        assert stamp is not None and Path(stamp) == target / "20261106-030000", stamp
        assert [p.name for p in target.iterdir()] == ["20261106-030000"], list(target.iterdir())
        copy = sqlite3.connect(str(Path(stamp) / backup_module.DB_NAME))
        try:
            assert copy.execute("SELECT COUNT(*) FROM backup_rows").fetchone()[0] == 37, "rows lost in the copy"
        finally:
            copy.close()
        assert (Path(stamp) / "reports" / "game-1.html").read_text(encoding="utf-8") == "<p>game report</p>"
        assert (Path(stamp) / "reports" / "assets" / "app.css").is_file(), "reports tree not mirrored"
        assert not (Path(stamp) / "reports" / "clips").exists(), "clips are excluded"
        assert (data / "reports" / "clips" / "x.mp4").is_file(), "the source clips stay"

        # Nine runs with increasing now -> seven newest stamps remain; each removal logged before the delete
        target2 = one_drive / "Keep7"
        b_cfg2 = dataclasses.replace(w.cfg, backup_dir=str(target2))
        real_rmtree = shutil.rmtree
        removed, log_lines = [], []

        def rmtree_spy(path, *a, **k):
            p = os.path.normcase(os.path.abspath(str(path)))
            if p.startswith(os.path.normcase(str(target2))):
                log_lines.extend(emitted())
                removed.append((Path(path).name, [ln for ln in log_lines if Path(path).name in ln]))
            return real_rmtree(path, *a, **k)

        monkeypatch.setattr(shutil, "rmtree", rmtree_spy)
        names = []
        emitted()
        for k in range(9):
            when = datetime(2026, 11, 6, 3, 0, 0) + timedelta(days=k)
            got = real_backup_run(b_cfg2, str(src_db), now=when)
            names.append(when.strftime("%Y%m%d-%H%M%S"))
            assert got is not None and Path(got).name == names[-1], (k, got)
            if k == 0:  # the oldest stamp's DB file and folder read-only, as OneDrive sets them
                import stat
                os.chmod(Path(got) / backup_module.DB_NAME, stat.S_IREAD)
                os.chmod(Path(got), stat.S_IREAD)
            log_lines.extend(emitted())
            failed = [ln for ln in log_lines if "prune failed" in ln]
            assert failed == [], ("prune of a read-only stamp logged 'prune failed'", k, failed)
            assert sorted(p.name for p in target2.iterdir()) == names[-7:], (k, sorted(target2.iterdir()))
        monkeypatch.setattr(shutil, "rmtree", real_rmtree)
        assert not (target2 / names[0]).exists(), "the read-only oldest stamp was not pruned"
        assert [n for n, _ in removed] == names[:2], ("the two oldest go, oldest first", removed)
        assert all(seen for _, seen in removed), ("removal not logged first", removed)
        assert not (target2 / names[0]).exists() and not (target2 / names[1]).exists()

        # OneDrive (the target parent) missing -> None, no exception, one warning line
        gone = b_root / "NoOneDrive" / "BackpostBackup"
        emitted()
        assert real_backup_run(dataclasses.replace(w.cfg, backup_dir=str(gone)), str(src_db)) is None
        warned = emitted()
        assert len(warned) == 1, ("one warning line for a missing OneDrive", warned)
        assert not gone.parent.exists(), "the missing OneDrive folder is not created"
    finally:
        root_logger.removeHandler(backup_log_handler)

    # register_task builds the schtasks argv (mocked subprocess.run); exit 1 or a missing schtasks -> False
    argvs, codes = [], [0, 1, 1]  # an /XML create, then its /TR fallback when it fails

    def fake_run(*a, **k):
        argvs.append(list(a[0] if a else k["args"]))
        code = codes.pop(0) if codes else 0
        if code is None:
            raise FileNotFoundError("schtasks not found")
        return SimpleNamespace(returncode=code, stdout="", stderr="schtasks failed" if code else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    exe = b_root / "app" / brand.APP_EXE  # backup.task_exe: the windowed exe beside the engine
    assert backup_module.register_task(exe) is True, argvs
    argv = argvs[0]
    assert os.path.basename(argv[0]).lower() in ("schtasks", "schtasks.exe"), argv
    flags = [a.upper() for a in argv]

    def after(flag):
        assert flag in flags, ("flag missing", flag, argv)
        return argv[flags.index(flag) + 1]

    assert "/CREATE" in flags and "/F" in flags and after("/TN") == "BackpostBackup", argv
    assert after("/XML").endswith("BackpostBackup.task.xml") and "/TR" not in flags, argv  # from a task XML
    assert backup_module.register_task(exe) is False, "exit 1 (XML, then /TR) returns False"
    argv = argvs[2]
    flags = [a.upper() for a in argv]
    assert after("/SC").upper() == "DAILY" and after("/ST") == "03:00" and after("/TN") == "BackpostBackup", argv
    tr = after("/TR")
    assert str(exe) in tr and tr.rstrip().endswith(" backup"), ("/TR runs <exe> backup", tr)
    codes[:] = [None, None]
    assert backup_module.register_task(exe) is False, "a missing schtasks returns False, never raises"
    assert len(argvs) == 5, argvs
