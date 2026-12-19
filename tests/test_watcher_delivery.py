"""Covers backpost app, backfill, config, db, fsutil, leaks, live, pipeline, replay, report, watcher; moved from test_watcher.py:4597-4636, test_watcher.py:4639-4980, test_watcher.py:4984-5077, test_watcher.py:5080-5724. The coach left; the report step of a game is its debrief (pipeline._debrief). The clip moves, the clip retention, the trim and the screen capture left with the clips (was tests/test_watcher_delivery_and_clips.py)."""


def test_backfill_command_dedupes(tmp_path, monkeypatch, support):
    import os
    from backpost import backfill, db, leaks, pipeline, replay
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a, a2 = w.replay("a.replay", "A"), w.replay("a (2).replay", "A")
    os.utime(a, (2_000_000, 2_000_000))
    os.utime(a2, (1_000_000, 1_000_000))  # newest first: the original is stored, the copy is its alias
    backfill.run(w.cfg, w.con, limit=10, folder=w.demos)
    assert w.all("SELECT id, path, game_key FROM games") == [(1, str(a), support._FAKE_KEY_A)]
    assert w.one("SELECT status, reason, game_id FROM replays WHERE path = ?", str(a2)) == (
        "game", "alias of game 1", 1)
    assert str(a2) not in w.frames_loaded
    assert w.one("SELECT COUNT(*) FROM game_extras") == (0,)  # a backfilled game writes no game_extras row


def test_early_report_before_media(tmp_path, monkeypatch, support):
    from backpost import pipeline

    # Seams (binding): process_game(..., media_async=True) puts the game's media job
    # (pipeline._run_media, the replay's 'game' mark) on the media queue (daemon worker, FIFO, own connection on
    # the same database file); pipeline.drain_media(timeout=10.0) -> bool waits until the queue is empty and idle
    # (True) or the timeout passes (False). the debrief is the report step (was write_report and the coach call).
    import threading
    poll_thread = threading.get_ident()
    order = []
    real_media, real_write = pipeline._run_media, pipeline._debrief

    def media_spy(*a, **k):
        order.append(("media", threading.get_ident()))
        return real_media(*a, **k)

    def write_spy(cfg, con, game_id, *a, **k):
        order.append(("write", threading.get_ident()))
        return real_write(cfg, con, game_id, *a, **k)

    monkeypatch.setattr(pipeline, "_run_media", media_spy)
    monkeypatch.setattr(pipeline, "_debrief", write_spy)
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a = w.replay("a.replay", "A")
    early = []

    def on_early(result):
        order.append(("early",))
        early.append(result.game_id)

    result = w.process(a, outputs=True, on_early=on_early, media_async=True)
    assert pipeline.drain_media(timeout=60.0) is True, "media queue still busy after 60 s"
    names = [e[0] for e in order]
    assert names == ["write", "early", "media"], order  # one debrief, on the poll thread, before on_early
    assert order[0][1] == poll_thread and order[2][1] != poll_thread, ("the media job on the poll thread", order)
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("game",)
    game_id = result.game_id
    # The app model of the game (the synthetic world's frames do not parse, so the
    # model reads the replay header as the report did)
    from backpost import matches, replay
    with monkeypatch.context() as m:
        m.setattr(replay, "load_frames", lambda path: (_ for _ in ()).throw(replay.ParseError("header only")))
        detail = matches.match_detail(w.con, game_id, tmp_path / "reports", w.cfg)
    # _FakeParserWorld's owner has goals=1, shots=2, saves=1, assists=0, score=300.
    owner = next(pl for t in detail["scoreboard"]["teams"] for pl in t["players"] if pl["owner"])
    assert (owner["goals"], owner["shots"], owner["saves"], owner["assists"], owner["score"]) == (1, 2, 1, 0, 300), owner
    # the goal list comes from the replay's goal marks; the synthetic frames carry none (header only)
    assert detail["goals"] == [] and "goals_against" not in detail, detail["goals"]
    assert detail["priority"] is None and detail["voice"] is None, (detail["priority"], detail["voice"])
    assert early == [result.game_id]


# The debrief fails twice
# (the live run and its one retry), the next watch start's resume publishes it.
def test_report_failure_retry_then_resume(tmp_path, monkeypatch, support):
    from backpost import pipeline, watcher
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a = w.replay("a.replay", "A")
    real = pipeline._debrief
    calls = []

    def flaky(*args, **kw):
        calls.append(1)
        if len(calls) <= 2:
            raise OSError("report disk error")
        return real(*args, **kw)
    monkeypatch.setattr(pipeline, "_debrief", flaky)
    wt = watcher.Watcher(w.demos, set(), stable_seconds=0.0)
    assert watcher._process_watched(w.cfg, w.con, a, wt) is None  # first failure: re-queued
    watcher._process_watched(w.cfg, w.con, a, wt)  # the one retry fails at the report again
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("parsed",)
    assert watcher.resume_parsed(w.cfg, w.con) == 1  # next watch start
    assert len(calls) == 3
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("game",)
    assert w.all("SELECT COUNT(*) FROM games") == [(1,)]


# a game whose report step keeps failing is resumed at most watcher.RESUME_TRIES (3)
# times. replays.resume_tries counts the resumes (added 1 and committed before each run); the third failed resume
# marks the row 'game' with the reason watcher.RESUME_GAVE_UP and prints 'report gave up: <file> after 3 tries'.
# the failing step is the debrief (was the coach call); the reason was 'coach failed', the line 'coach gave up'.
def _tries(con, path):
    """The row's resume_tries; a clear assert (not an OperationalError) while the column does not exist."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(replays)")]
    assert "resume_tries" in cols, f"replays has no resume_tries column: {cols}"
    return con.execute("SELECT resume_tries FROM replays WHERE path = ?", (str(path),)).fetchone()[0]


def _parsed_world(tmp_path, monkeypatch, support, fail):
    """A _FakeParserWorld whose one game is left 'parsed' by a first report failure (the live path, before any resume).
    The report fake raises while fail() is true, else it runs the world's debrief. -> (world, replay path, calls):
    calls gets one entry per report run made from here on."""
    from backpost import pipeline, watcher
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a = w.replay("a.replay", "A")
    calls = []
    real = pipeline._debrief

    def report_step(cfg, con, game_id, *args, **kwargs):
        calls.append(1)
        if fail(len(calls)):
            raise RuntimeError("report crashed")
        return real(cfg, con, game_id, *args, **kwargs)

    monkeypatch.setattr(pipeline, "_debrief", report_step)
    assert watcher._process_safely(w.cfg, w.con, a, outputs=True) is None
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("parsed",)
    assert calls == [1]  # the first, live failure; the resumes below are counted from here
    calls.clear()
    return w, a, calls


def test_resume_gives_up_after_three_tries(tmp_path, monkeypatch, capsys, support):
    from backpost import watcher
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: True)
    game_id = w.one("SELECT id FROM games")[0]
    row = "SELECT status, reason, game_id FROM replays WHERE path = ?"
    capsys.readouterr()

    for n in (1, 2):  # the first two failed resumes leave the row 'parsed'
        assert watcher.resume_parsed(w.cfg, w.con) == 1
        assert len(calls) == n
        assert w.one(row, str(a))[0] == "parsed", n

    assert watcher.resume_parsed(w.cfg, w.con) == 1  # the third resume runs the report once more, then gives up
    assert len(calls) == 3
    assert watcher.RESUME_GAVE_UP == "report failed"
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert watcher.RESUME_TRIES == 3
    assert _tries(w.con, a) == 3  # mark_replay kept the counter through the give-up mark
    assert not w.con.in_transaction  # the give-up mark is committed

    assert watcher.resume_parsed(w.cfg, w.con) == 0  # a fourth start runs nothing
    assert len(calls) == 3
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert w.one("SELECT COUNT(*) FROM games") == (1,)  # the game and its stats stay
    out = capsys.readouterr().out
    assert out.count("report gave up: a.replay after 3 tries") == 1, out
    assert out.count("gave up") == 1, out


def test_resume_third_try_works(tmp_path, monkeypatch, capsys, support):
    from backpost import watcher
    # the helper clears calls after the live failure, so n counts from the first resume: 1 and 2 raise, 3 works
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: n <= 2)
    game_id = w.one("SELECT id FROM games")[0]
    capsys.readouterr()
    for n in (1, 2):
        assert watcher.resume_parsed(w.cfg, w.con) == 1
        assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("parsed",), n
        assert _tries(w.con, a) == n  # counted, and committed, by the resume
    assert not w.con.in_transaction
    assert watcher.resume_parsed(w.cfg, w.con) == 1
    assert len(calls) == 3
    status, reason, gid = w.one("SELECT status, reason, game_id FROM replays WHERE path = ?", str(a))
    assert (status, gid) == ("game", game_id) and reason != watcher.RESUME_GAVE_UP, (status, reason, gid)
    assert _tries(w.con, a) == 3  # success leaves the counter as it is
    assert "gave up" not in capsys.readouterr().out
    assert watcher.resume_parsed(w.cfg, w.con) == 0
    assert len(calls) == 3


def test_media_queue_game_keeps_counter(tmp_path, monkeypatch, capsys, support):
    from backpost import pipeline, watcher
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: True)
    game_id = w.one("SELECT id FROM games")[0]
    assert watcher.resume_parsed(w.cfg, w.con) == 1
    assert _tries(w.con, a) == 1
    with monkeypatch.context() as m:
        m.setattr(pipeline, "media_busy_games", lambda: {game_id})
        for _ in range(4):  # more starts than the cap while the game's media job runs
            assert watcher.resume_parsed(w.cfg, w.con) == 0
    assert len(calls) == 1  # fix 5: skipped before the counter is touched
    assert _tries(w.con, a) == 1
    assert w.one("SELECT status, reason FROM replays WHERE path = ?", str(a))[0] == "parsed"
    assert "gave up" not in capsys.readouterr().out


# the count is checked before the run. A 'parsed' row whose stored resume_tries is
# already watcher.RESUME_TRIES is marked 'game' / RESUME_GAVE_UP with one 'report gave up' line; the report step
# does not run, the counter is not raised and the game is not counted in resume_parsed's return value.
def _set_tries(w, path, tries):
    """Store resume_tries on the row directly (committed): counted runs that never returned."""
    w.con.execute("UPDATE replays SET resume_tries = ? WHERE path = ?", (tries, str(path)))
    w.con.commit()
    assert _tries(w.con, path) == tries


def test_killed_resumes_give_up_without_a_fourth_run(tmp_path, monkeypatch, capsys, support):
    from backpost import watcher
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: True)
    game_id = w.one("SELECT id FROM games")[0]
    row = "SELECT status, reason, game_id FROM replays WHERE path = ?"
    assert watcher.RESUME_TRIES == 3
    _set_tries(w, a, 3)  # three resumes counted and committed, each killed before the give-up mark
    assert w.one(row, str(a))[0] == "parsed"
    capsys.readouterr()

    ran = watcher.resume_parsed(w.cfg, w.con)
    assert len(calls) == 0, "the report ran for a game already tried 3 times"
    assert ran == 0  # fix 3: a game closed by the check is not counted
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert _tries(w.con, a) == 3  # the counter is not raised
    assert not w.con.in_transaction  # the give-up mark is committed
    out = capsys.readouterr().out
    assert out.count("report gave up: a.replay after 3 tries") == 1, out
    assert out.count("gave up") == 1, out

    assert watcher.resume_parsed(w.cfg, w.con) == 0  # a second start runs nothing and prints nothing
    assert len(calls) == 0
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert _tries(w.con, a) == 3
    assert "gave up" not in capsys.readouterr().out
    assert w.one("SELECT COUNT(*) FROM games") == (1,)


def test_repair_after_give_up_gets_no_resume_run(tmp_path, monkeypatch, capsys, support):
    from backpost import db, watcher
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: True)
    game_id = w.one("SELECT id FROM games")[0]
    row = "SELECT status, reason, game_id FROM replays WHERE path = ?"
    for _ in range(3):  # the give-up: three failed resumes
        assert watcher.resume_parsed(w.cfg, w.con) == 1
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert (len(calls), _tries(w.con, a)) == (3, 3)

    # repair_unreported's re-queue (backpost/watcher.py repair_unreported): the row goes back to 'parsed', its counter
    # kept
    if db.replay_status(w.con, str(a)) != "parsed":
        db.mark_replay(w.con, str(a), "parsed", None, game_id)
    w.con.commit()
    assert w.one(row, str(a)) == ("parsed", None, game_id)
    assert _tries(w.con, a) == 3
    calls.clear()
    capsys.readouterr()

    ran = watcher.resume_parsed(w.cfg, w.con)  # the next start, the report still failing
    assert len(calls) == 0, "the resume ran a game the repair re-queued after a give-up"
    assert ran == 0
    assert w.one(row, str(a)) == ("game", watcher.RESUME_GAVE_UP, game_id)
    assert _tries(w.con, a) == 3
    assert not w.con.in_transaction
    out = capsys.readouterr().out
    assert out.count("report gave up: a.replay after 3 tries") == 1, out
    assert out.count("gave up") == 1, out


def test_two_tries_is_below_the_cap(tmp_path, monkeypatch, capsys, support):
    from backpost import watcher
    failing = [True]  # the live run fails; the resume below works
    w, a, calls = _parsed_world(tmp_path, monkeypatch, support, fail=lambda n: failing[0])
    game_id = w.one("SELECT id FROM games")[0]
    _set_tries(w, a, 2)
    failing[0] = False
    capsys.readouterr()

    assert watcher.resume_parsed(w.cfg, w.con) == 1  # one below the cap: counted and run
    assert len(calls) == 1
    assert _tries(w.con, a) == 3
    status, reason, gid = w.one("SELECT status, reason, game_id FROM replays WHERE path = ?", str(a))
    assert (status, gid) == ("game", game_id) and reason != watcher.RESUME_GAVE_UP, (status, reason, gid)
    assert "gave up" not in capsys.readouterr().out
    assert watcher.resume_parsed(w.cfg, w.con) == 0
    assert len(calls) == 1


def test_mark_replay_keeps_resume_tries(tmp_path):
    from backpost import db
    con = db.connect(tmp_path / "backpost.db")
    path = str(tmp_path / "a.replay")
    db.mark_replay(con, path, "parsed", None, 7)
    assert _tries(con, path) == 0  # a new row starts at 0
    con.execute("UPDATE replays SET resume_tries = 2 WHERE path = ?", (path,))
    db.mark_replay(con, path, "parsed", None, 7)
    assert _tries(con, path) == 2
    db.mark_replay(con, path, "game", "report failed", 7)
    assert _tries(con, path) == 2
    assert con.execute("SELECT status, reason, game_id FROM replays WHERE path = ?", (path,)).fetchone() == (
        "game", "report failed", 7)
    db.mark_replay(con, str(tmp_path / "b.replay"), "skipped", "not ranked")
    assert _tries(con, tmp_path / "b.replay") == 0  # another path's counter is its own
    con.close()


def test_old_database_gets_resume_tries(tmp_path, monkeypatch, capsys):
    import sqlite3
    from backpost import db
    file = tmp_path / "backpost.db"
    old = sqlite3.connect(file)  # the replays table as it is before this package (backpost/db.py:25-33 at 2f79f166)
    old.execute("CREATE TABLE replays (path TEXT PRIMARY KEY, file_name TEXT, mtime REAL, "
                "status TEXT CHECK(status IN ('game','skipped','parsed')), reason TEXT, game_id INTEGER, seen_at TEXT)")
    old.execute("INSERT INTO replays VALUES ('x.replay', 'x.replay', 1.0, 'parsed', NULL, 1, '2026-11-01T10:00:00')")
    old.commit()
    old.close()
    monkeypatch.setattr(db, "_DRIFT_NOTED", set())  # a drift line already printed in this process would hide one here
    for _ in range(2):  # the second connect finds the column in place
        con = db.connect(file)
        assert _tries(con, "x.replay") == 0
        col = next(r for r in con.execute("PRAGMA table_info(replays)") if r[1] == "resume_tries")
        assert (col[2].upper(), col[3], str(col[4])) == ("INTEGER", 1, "0"), tuple(col)  # INTEGER NOT NULL DEFAULT 0
        assert con.execute("SELECT status, game_id FROM replays").fetchall() == [("parsed", 1)]
        con.close()
    assert "resume_tries" not in capsys.readouterr().out  # no declared-type drift line for the new column


# A processed replay is marked 'game'.
def test_processed_replay_is_marked_game(tmp_path, monkeypatch, support):
    from backpost import watcher
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a = w.replay("a.replay", "A")
    assert watcher._process_safely(w.cfg, w.con, a, outputs=True) is not None
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("game",)

# with no value model a parsed game stores its game row, no key moments (no situations rows) and no game_extras row.
def test_model_unavailable_game_unchanged(tmp_path, monkeypatch, capsys, support):
    from backpost import db, pipeline
    cfg, path = support._stub_replay_env(tmp_path, monkeypatch, against=2)
    con = db.connect(tmp_path / "backpost.db")
    capsys.readouterr()
    gid = pipeline.process_game(cfg, con, path, outputs=False).game_id
    out = capsys.readouterr().out
    assert "key moments" not in out.lower(), out
    assert not hasattr(db, "game_moments_for") and not hasattr(db, "set_game_moments"), "key moments retired"
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "game_moments" not in tables and "situations" not in tables
    game, extras = support._game_snapshot(con, gid)
    assert (game["opp_score"], game["won"], game["playlist_id"]) == (2, 0, 13), game
    assert extras == [], extras


# A game already 'parsed' resumes on the media queue: no GIF is rendered; the replay is marked 'game'.
def test_resume_runs_gifs(tmp_path, monkeypatch, support):
    import importlib.util
    from backpost import db, pipeline
    cfg, path = support._stub_replay_env(tmp_path, monkeypatch, against=2)
    assert importlib.util.find_spec("backpost.clip") is None, "the GIF renderer backpost.clip is left"
    con = db.connect(tmp_path / "backpost.db")
    game, _, _ = pipeline.backfill._process(path, cfg)
    gid = db.insert_game(con, game)
    db.mark_replay(con, path, "parsed", None, gid)
    con.commit()
    pipeline.process_game(cfg, con, path, outputs=False, media_async=True)  # the media queue
    assert pipeline.drain_media(timeout=60.0) is True
    assert not list(tmp_path.rglob("*.gif")), "a GIF was rendered"
    assert db.replay_status(con, path) == "game"


# pipeline.write_report and its game lock left with
# the coach reviews; the debrief takes no lock.

# a replay whose game is on this process's media queue is not resumed concurrently; once the job is
# done (and the replay is somehow 'parsed' again) the next resume takes it
def test_resume_skips_game_on_media_queue(tmp_path, monkeypatch, support):
    from backpost import backfill, db, leaks, pipeline, replay
    from pathlib import Path
    from backpost import config, db, pipeline, report, watcher

    # Seams (binding): process_game(..., media_async=True) puts the game's media job (pipeline._run_media,
    # the replay's 'game' mark) on the media queue (daemon worker, FIFO, own connection on the same database
    # file); pipeline.drain_media(timeout=10.0) -> bool waits until the queue is empty and idle (True) or the timeout
    # passes (False). Without media_async the replay is marked inline at the end, as before.
    import threading
    w = support._FakeParserWorld(tmp_path, monkeypatch)
    a = w.replay("a.replay", "A")
    in_job, release = threading.Event(), threading.Event()
    real_media = pipeline._run_media

    def blocked_media(*args, **kw):
        in_job.set()
        release.wait(15)
        return real_media(*args, **kw)

    monkeypatch.setattr(pipeline, "_run_media", blocked_media)
    resumed = []
    monkeypatch.setattr(watcher, "_process_safely", lambda cfg, con, path, *a, **k: resumed.append(Path(path)))
    try:
        gid = w.process(a, media_async=True).game_id
        assert in_job.wait(15), "the media job never started"
        assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("parsed",)
        watcher.resume_parsed(w.cfg, w.con)  # a watch restart in the same process while the job runs
        assert Path(a) not in resumed, ("resume took a game still on the media queue", resumed)
        assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("parsed",)
    finally:
        release.set()
    assert pipeline.drain_media(timeout=60.0) is True, "media queue still busy"
    assert w.one("SELECT status FROM replays WHERE path = ?", str(a)) == ("game",)
    w.con.execute("UPDATE replays SET status = 'parsed' WHERE path = ?", (str(a),))
    w.con.commit()
    resumed.clear()
    watcher.resume_parsed(w.cfg, w.con)  # the game left the busy set when its job finished
    assert resumed == [Path(a)], ("game still marked busy after its media job", gid, resumed)


# The report page's atomic publish went with the page (fsutil.publish_text keeps its own tests).

def test_temp_files_invisible_and_swept(tmp_path, monkeypatch, support):
    import os
    from backpost import backfill, db, leaks, pipeline, replay
    from backpost import config, db, pipeline, report, watcher
    import os
    import time
    from backpost import db, fsutil, report

    monkeypatch.chdir(tmp_path)
    con = db.connect(tmp_path / "backpost.db")
    gid = support._add_game(con, "2026-10-05 18-00-00", path=str(tmp_path / "a.replay"))
    reports = tmp_path / "reports"
    # No report page; a published debrief file stands in for it
    page = reports / "debrief" / f"{gid}.json"
    fsutil.publish_text(page, "{}")
    now = time.time()
    old = [page.parent / f"{page.name}.4242.17.tmp", reports / "index.html.4242.17.tmp"]
    young = [page.parent / f"{page.name}.5151.3.tmp"]
    for p in old + young:
        p.write_text("partial", encoding="utf-8")
    for p in old:
        os.utime(p, (now - 601, now - 601))
    for p in young:
        os.utime(p, (now + 5, now + 5))  # newer than the report
    fsutil.sweep_temps([reports, page.parent], older_than_s=600)
    assert not any(p.exists() for p in old) and all(p.exists() for p in young)
    assert page.exists()


