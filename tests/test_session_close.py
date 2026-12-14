"""Tests of the session close pipeline and pages."""
from __future__ import annotations
import time
import types
from datetime import datetime, timedelta, timezone
import pytest
from backpost import db, focus, replay_fetch, timeutil


# --- session relaunch ---
# Rocket League closed right after a match and started again inside the earlier run's 60 s end tail
# (replay_fetch._last_activity: last live match + focus.RUN_END_PAD). The new run keeps RocketLeague.exe's real
# creation time (no "RL start time unknown" line), the earlier run's end is trimmed to it, and the earlier run keeps
# its matches and its owed close fetch. The protection stays: a creation time before an earlier run's start
# (+ RL_START_SLACK_S) or its last live match belongs to an earlier process and is not used.
# Offline: a temporary database per test; no Rocket League, no network.
FIRST_START = datetime(2026, 11, 1, 18, 0, 0, tzinfo=timezone.utc)  # run 1: RocketLeague.exe created
LAST = FIRST_START + timedelta(minutes=40)  # run 1's last live match ended
NOW = FIRST_START + timedelta(hours=2)  # the engine clock (stored when the RL start is unknown)
GUID = "b45b45b4-0000-4000-8000-000000000001"


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(timeutil, "now_iso", lambda: iso(NOW), raising=False)
    replay_fetch.CLOSING.clear()
    con = db.connect(tmp_path / "backpost.db")
    (tmp_path / "demos").mkdir()
    lines: list[str] = []
    f = replay_fetch.ReplayFetcher(types.SimpleNamespace(), tmp_path / "demos", con, log=lines.append,
                                   clock=lambda: 0.0)
    db.insert_match(con, GUID, iso(LAST), "2v2", 11, 2, 1, 1, "win", "rules")
    con.commit()
    yield types.SimpleNamespace(con=con, f=f, lines=lines)
    replay_fetch.CLOSING.clear()
    con.close()


def runs(con):
    return con.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id").fetchall()


def closed_run(con, ended: datetime, state="fetching") -> int:
    cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                      (iso(FIRST_START), iso(ended), state))
    con.commit()
    return int(cur.lastrowid)


def open_with(env, created):
    env.f.rl_started = created if callable(created) else (lambda: created)
    env.f._open_session()
    return runs(env.con)


def back_line(sid, when):
    return replay_fetch.BACK_DATED_LINE.format(sid, time.strftime("%H:%M:%S", time.localtime(when.timestamp())))


def unknown(env):
    return [x for x in env.lines if "RL start time unknown" in x]


def test_relaunch_inside_tail_keeps_real_start(env):
    # run 1 closed by an engine that saw no exit: ended_at = last match + 60 s, its close fetch owed
    sid1 = closed_run(env.con, LAST + focus.RUN_END_PAD)
    env.f._owe([sid1])
    created = LAST + timedelta(seconds=30)  # RL closed after the match, relaunched 30 s later
    rows = open_with(env, created.timestamp())
    assert len(rows) == 2, rows
    sid2 = rows[1][0]
    assert env.f._session_id == sid2 and rows[1][3] == "playing"
    assert focus.stored_local(rows[1][1]) == created, rows  # back-dated to the real RL start
    assert not unknown(env), env.lines
    assert env.lines.count(back_line(sid2, created)) == 1, env.lines
    # run 1: end trimmed to the new start (no overlap), still 'fetching' and owed its close fetch
    assert rows[0][3] == "fetching" and focus.stored_local(rows[0][2]) == created, rows
    assert sid1 in replay_fetch.CLOSING and sid1 in env.f._closing
    # run 1 keeps its match: its window, its expected replay and the run holding the match
    assert [m["match_guid"] for m in focus.run_live_only(env.con, rows[0][1], rows[0][2])] == [GUID]
    assert focus.run_live_only(env.con, rows[1][1], None) == []
    assert env.f._missing(env.con) == {sid1: {replay_fetch._norm(GUID)}}
    assert focus.run_holding(focus.run_windows(env.con), focus.stored_local(iso(LAST)))["id"] == sid1


def test_stale_playing_row_closed_and_trimmed_in_same_call(env):
    # an engine stopped mid-run (row left 'playing'), RL closed and relaunched inside the tail, a new engine starts
    cur = env.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                          (iso(FIRST_START),))
    env.con.commit()
    sid1 = int(cur.lastrowid)
    created = LAST + timedelta(seconds=45)
    rows = open_with(env, created.timestamp())
    assert len(rows) == 2 and rows[0][3] == "fetching" and rows[1][3] == "playing", rows
    assert focus.stored_local(rows[0][2]) == created and focus.stored_local(rows[1][1]) == created, rows
    assert sid1 in replay_fetch.CLOSING and not unknown(env), env.lines
    assert [m["match_guid"] for m in focus.run_live_only(env.con, rows[0][1], rows[0][2])] == [GUID]


def test_relaunch_after_tail_unchanged(env):
    sid1 = closed_run(env.con, LAST + focus.RUN_END_PAD, state="ready")
    before = runs(env.con)[0]
    created = LAST + timedelta(seconds=90)
    rows = open_with(env, created.timestamp())
    assert rows[0] == before, rows  # run 1 untouched
    assert focus.stored_local(rows[1][1]) == created and not unknown(env), (rows, env.lines)
    assert env.lines.count(back_line(rows[1][0], created)) == 1 and sid1 not in replay_fetch.CLOSING


def test_engine_restart_mid_run_adopts_playing_row(env):
    closed_run(env.con, LAST + focus.RUN_END_PAD, state="ready")
    created = LAST + timedelta(minutes=5)
    cur = env.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                          (iso(created),))
    env.con.commit()
    before = runs(env.con)
    rows = open_with(env, (created + timedelta(seconds=3)).timestamp())
    assert rows == before and env.f._session_id == int(cur.lastrowid), rows
    assert env.lines == []


@pytest.mark.parametrize("created", [FIRST_START + timedelta(minutes=20),  # between run 1's start and its last match
                                     FIRST_START,  # run 1's own creation time (a stale reading)
                                     FIRST_START - timedelta(minutes=5)])
def test_creation_of_an_earlier_process_still_unknown(env, created):
    closed_run(env.con, LAST + focus.RUN_END_PAD)
    before = runs(env.con)[0]
    rows = open_with(env, created.timestamp())
    assert rows[0] == before, rows  # run 1 not trimmed
    assert focus.stored_local(rows[1][1]) == NOW.astimezone(), rows  # engine clock
    assert unknown(env) == [replay_fetch.NO_RL_START_LINE.format(rows[1][0])], env.lines
    assert not any("back-dated" in x for x in env.lines)


def test_creation_before_last_match_without_padding(env):
    # a run closed at its exit seen (no pad): a creation time before its last match is still an earlier process
    closed_run(env.con, LAST + timedelta(seconds=20), state="ready")
    rows = open_with(env, (LAST - timedelta(seconds=5)).timestamp())
    assert focus.stored_local(rows[1][1]) == NOW.astimezone() and len(unknown(env)) == 1, (rows, env.lines)


def boom():
    raise OSError("no access")


@pytest.mark.parametrize("created", [None, boom])
def test_unreadable_creation_time(env, created):
    closed_run(env.con, LAST + focus.RUN_END_PAD)
    before = runs(env.con)[0]
    rows = open_with(env, (lambda: None) if created is None else created)
    assert rows[0] == before, rows
    assert focus.stored_local(rows[1][1]) == NOW.astimezone(), rows
    assert unknown(env) == [replay_fetch.NO_RL_START_LINE.format(rows[1][0])], env.lines


# --- watcher session close (was test_watcher_session_close.py) ---
# Covers backpost app, config, db, epic, focus, live, lock, metrics, pipeline, psynet, rank_benchmarks, replay, replay_fetch, report, watcher; moved from test_watcher.py:5725-7571.
def test_status_settings(tmp_path):
    tmp = tmp_path
    from datetime import datetime
    from types import SimpleNamespace
    from backpost import app, config, db
    # ---- an old theme key loads and is ignored; the form has no theme
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text("player_ids: [me]\ntheme: light\noverlay_opacity: 0.93\n", encoding="utf-8")
    assert not hasattr(config.load(cfg_path), "theme"), "config.load keeps a theme attribute"
    sup = SimpleNamespace(status=lambda: SimpleNamespace(state="watching", label="Watching", rl_connected=False,
                                                         last_line="", restart_in=None, off=False))
    reports = tmp / "reports"
    reports.mkdir()
    api = app.Api(sup, reports, cfg_path)
    form = (api.settings() or {}).get("form") or {}
    # the saved opacity has no effect; the form sends neither it nor a theme
    assert not {"theme", "overlay_opacity"} & set(form), sorted(form)
    # ---- status() carries no rl_closed_at close-time field (with or without a database / ended run)
    got = api.status()
    assert "rl_closed_at" not in got and not hasattr(api, "_rl_closed_at"), got
    con = db.connect(tmp / "backpost.db")
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES "
                "(1, '2026-11-05T19:00:00+01:00', '2026-11-05T20:00:00+01:00', 'ready'),"
                "(2, '2026-11-06T21:00:00+01:00', '2026-11-06T22:41:00+01:00', 'ready')")
    con.commit()
    assert "rl_closed_at" not in api.status()
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES "
                "(3, '2026-11-06T23:00:00+01:00', NULL, 'playing')")
    con.commit()
    con.close()
    assert "rl_closed_at" not in api.status()


# --- Windows sign-out (a sign-out once left the games after it in no run) ---
# A session left open by a sign-out: Rocket League started (its run opened 'playing'), a few minutes later Windows
# ended the session and ended the engine (the shutdown exit, no engine line). Ranked games followed with no engine
# running. The next engine start (Rocket League closed) closed the run at its last live activity, its own start (no
# live match after it), so the run went 'empty' and the games it fetched belonged to no run. The times below are made
# up. Offline: temporary databases, fake Epic and PsyNet, no console event, no Rocket League.
SO_START = datetime(2026, 11, 10, 13, 40, 0, tzinfo=timezone.utc)  # RocketLeague.exe created: the run opens
SO_END = SO_START + timedelta(minutes=6)  # Windows ends the session
SO_NEXT = SO_END + timedelta(hours=3)  # the next engine start, Rocket League closed
SO_ACCOUNT = "b99b99b9b99b99b9"
SO_PLAYED_S = 300.0  # SecondsPlayed of each match


def so_matches(minutes) -> list[tuple[str, datetime, datetime]]:
    """Matches played while no engine ran, oldest first, as (guid, PsyNet start, replay played_at); each starts the
    given minutes after the session end. played_at is 120 s after start + SecondsPlayed (in real play it comes a few
    minutes at most after it: goal replays and countdowns are not played time)."""
    return [(f"b99b99b9-0000-4000-8000-{i:012d}", SO_END + timedelta(minutes=m),
             SO_END + timedelta(minutes=m, seconds=SO_PLAYED_S + 120)) for i, m in enumerate(minutes)]


def so_gap() -> list[tuple[str, datetime, datetime]]:
    """The gap games of an evening with one long break: one each 8 min from 4 min after the session end, the last
    after a 45 min break."""
    return so_matches([4 + 8 * i + (45 if i == 10 else 0) for i in range(11)])


def so_history(gap) -> list[dict]:
    """PsyNet's match history of those matches, newest first, in psynet.match_history's form."""
    return [{"guid": guid, "replay_url": f"https://replays.invalid/{guid}", "start": start.timestamp(),
             "match": {"MatchGUID": guid, "RecordStartTimestamp": start.timestamp(), "SecondsPlayed": SO_PLAYED_S,
                       "Playlist": 11, "WinningTeam": 0,
                       "Players": [{"PlayerID": f"Epic|{SO_ACCOUNT}|0", "LastTeam": 0}]}}
            for guid, start, _ in reversed(gap)]


class SignOutWorld:
    """One data root: a temporary database, a demos folder and the engine's wall clock (timeutil.now_iso)."""

    def __init__(self, root, monkeypatch):
        root.mkdir(parents=True)
        self.db = root / "backpost.db"
        self.demos = root / "demos"
        self.demos.mkdir()
        self.wall = [SO_START]
        self.lines: list[str] = []
        self.cfg = types.SimpleNamespace(psynet_build="test-build", data_dir=None)
        monkeypatch.setattr(timeutil, "now_iso", lambda: iso(self.wall[0]), raising=False)
        db.connect(self.db).close()

    def fetcher(self, rl_up: bool):
        """The watch's fetcher as watcher._start_replay_fetch makes it: the database path, so each step opens its own
        connection (the session-end handler runs on a thread of its own)."""
        f = replay_fetch.ReplayFetcher(self.cfg, self.demos, str(self.db), log=self.lines.append, clock=lambda: 0.0)
        f.rl_running = lambda: rl_up
        f.rl_started = lambda: SO_START.timestamp()
        return f

    def runs(self):
        con = db.connect(self.db)
        try:
            return runs(con)
        finally:
            con.close()


def test_sign_out_handler_ends_the_open_run_through_the_close_path(tmp_path, monkeypatch):
    # The console handler on CTRL_LOGOFF_EVENT (5) and CTRL_SHUTDOWN_EVENT (6) closes the open run through the fetcher's
    # normal close (ended_at = the session end, 'fetching', in CLOSING: the next start owes it its close fetch), stops
    # the fetch loop, interrupts the main thread and holds; Ctrl+C (0), Ctrl+Break (1) and close (2) change nothing.
    from backpost import __main__ as engine
    calls: list = []
    monkeypatch.setattr(engine, "_interrupt_main", lambda: calls.append("interrupt"))
    monkeypatch.setattr(engine, "_hold", lambda seconds: calls.append(("hold", seconds)))
    for event in (0, 1, 2, 5, 6):
        replay_fetch.CLOSING.clear()
        calls.clear()
        w = SignOutWorld(tmp_path / f"event{event}", monkeypatch)
        f = w.fetcher(rl_up=True)
        f.tick(0.0)  # Rocket League runs: its run opens, back-dated to RocketLeague.exe's creation
        [(sid, started, ended, state)] = w.runs()
        assert (started, ended, state) == (iso(SO_START), None, "playing"), w.runs()
        f.start()  # the watch's running fetcher
        try:
            w.wall[0] = SO_END
            answer = engine._console_event(event)
            if event in (5, 6):
                assert answer is True, event
                assert w.runs() == [(sid, iso(SO_START), iso(SO_END), "fetching")], (event, w.runs())
                assert sid in replay_fetch.CLOSING, event
                assert calls == ["interrupt", ("hold", engine.SESSION_END_HOLD_S)], (event, calls)
                f.thread.join(5.0)
                assert not f.thread.is_alive(), f"event {event}: the fetch loop still runs after the session end"
                f.tick(10.0)  # Rocket League is still listed while Windows closes it: no run opens again
                assert w.runs() == [(sid, iso(SO_START), iso(SO_END), "fetching")], (event, w.runs())
                assert w.lines.count(replay_fetch.SESSION_END_LINE.format(sid)) == 1, (event, w.lines)
            else:
                assert answer is False and calls == [], (event, answer, calls)
                assert w.runs() == [(sid, iso(SO_START), None, "playing")], (event, w.runs())
                assert sid not in replay_fetch.CLOSING and f.thread.is_alive(), event
        finally:
            f.stop()
            f.thread.join(5.0)
    replay_fetch.CLOSING.clear()


def test_sign_out_then_games_without_engine_keep_their_run(tmp_path, monkeypatch):
    # The start after the sign-out: the run of the sign-out, closed by the handler or left 'playing' (Windows
    # ended the engine first or cut the handler), is closed at the next start 3 h later with Rocket League closed. Its
    # close fetch brings the games played while no engine ran: the run is not 'empty', it ends at or after the last
    # of them, and every one of them belongs to it.
    gap = so_gap()
    queued = so_fakes(monkeypatch, gap)
    for handler_ran in (False, True):
        replay_fetch.CLOSING.clear()
        queued.clear()
        w = SignOutWorld(tmp_path / ("closed" if handler_ran else "left-open"), monkeypatch)
        sid = so_sign_out(w, handler_ran)
        con = so_next_start(w, gap, SO_NEXT)
        try:
            rows = runs(con)
            assert len(rows) == 1 and rows[0][0] == sid, (handler_ran, rows)
            assert rows[0][3] != "empty" and queued == [sid], (handler_ran, rows, queued)
            last = max(played for _, _, played in gap)
            assert focus.stored_local(rows[0][2]) >= last, (handler_ran, rows, iso(last))
            kept = [g["match_guid"] for g in focus.run_games(con, rows[0][1], rows[0][2])]
            assert kept == [guid for guid, _, _ in gap], (handler_ran, rows, kept)
            windows = focus.run_windows(con)
            assert all(focus.run_holding(windows, played.astimezone())["id"] == sid for _, _, played in gap), rows
        finally:
            con.close()
    replay_fetch.CLOSING.clear()


def so_fakes(monkeypatch, gap) -> list[int]:
    """Epic signed in, PsyNet listing `gap`, the downloads; no main-thread interrupt and no hold. Returns the list of
    run ids watcher.advance_sessions hands to the session worker (recorded, not run; the app is not signalled)."""
    from backpost import __main__ as engine
    from backpost import epic, psynet, watcher
    history = so_history(gap)
    monkeypatch.setattr(engine, "_interrupt_main", lambda: None)
    monkeypatch.setattr(engine, "_hold", lambda seconds: None)
    monkeypatch.setattr(epic, "session", lambda: {"account_id": SO_ACCOUNT, "access_token": "t", "display_name": "me"})
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: list(history))
    monkeypatch.setattr(replay_fetch, "_get", lambda url: b"replay " + url.encode())
    queued: list[int] = []
    monkeypatch.setattr(watcher, "_queue_close", lambda cfg, con, sid, *a: queued.append(sid))
    monkeypatch.setattr(watcher, "_signal_app", lambda *a, **k: None)
    return queued


def so_sign_out(w, handler_ran: bool) -> int:
    """Engine 1: Rocket League runs, its run opens; Windows ends the session (the handler closes the run, or Windows
    ends the engine first and the run stays 'playing'); the engine process ends. Returns the run id."""
    from backpost import __main__ as engine
    f1 = w.fetcher(rl_up=True)
    f1.tick(0.0)
    [(sid, _, _, _)] = w.runs()
    f1.start()
    w.wall[0] = SO_END
    if handler_ran:
        assert engine._console_event(5) is True
    f1.stop()
    f1.thread.join(5.0)
    replay_fetch.CLOSING.clear()  # the engine process ended
    return sid


def so_next_start(w, gap, at: datetime):
    """The next engine start at `at` with Rocket League closed: the close debounce, the close fetch and the release of
    the run; then the watch loop parses the fetched replays into games and advance_sessions runs once. Returns an open
    connection (the caller closes it)."""
    from backpost import watcher
    w.wall[0] = at
    f2 = w.fetcher(rl_up=False)
    for now in range(12):
        f2.tick(float(now))
        if w.runs()[0][3] == "analysing":
            break
    assert w.runs()[0][3] == "analysing", (w.runs(), w.lines)
    assert f"replays: fetched {len(gap)}" in w.lines, w.lines
    con = db.connect(w.db)
    so_parse(w, con, gap)
    watcher.advance_sessions(w.cfg, con)
    return con


def so_parse(w, con, gap) -> None:
    """The watch loop parses the fetched gap replays: one games row each, played_at in the replay header's form."""
    for guid, _, played in gap:
        path = w.demos / f"{guid}.replay"
        assert path.is_file(), path
        con.execute("INSERT INTO games (path, played_at, playlist_id, team_size, match_guid) VALUES (?, ?, 11, 2, ?)",
                    (str(path), played.strftime("%Y-%m-%d %H-%M-%S"), guid))
    con.commit()


def test_gap_after_a_break_of_more_than_two_hours_stays_without_a_run(tmp_path, monkeypatch):
    # The owner's play-session rule (progress.GAP_S, two hours without a game). The run
    # left open at the sign-out takes the gap matches only up to the first break longer than GAP_S: 3 matches, 5 hours,
    # 2 matches. The first 3 belong to the run and it ends at match 3; the last 2 stay without a run, as before.
    from backpost import progress
    assert progress.GAP_S == 7200, progress.GAP_S  # the ruling's two hours
    played = timedelta(seconds=SO_PLAYED_S)
    gap = so_matches([5, 12, 19, 19 + 5 + 5 * 60, 19 + 5 + 5 * 60 + 7])
    assert gap[3][1] - (gap[2][1] + played) == timedelta(hours=5), gap
    queued = so_fakes(monkeypatch, gap)
    replay_fetch.CLOSING.clear()
    w = SignOutWorld(tmp_path / "break", monkeypatch)
    sid = so_sign_out(w, handler_ran=False)
    con = so_next_start(w, gap, gap[-1][2] + timedelta(minutes=10))
    try:
        rows = runs(con)
        assert len(rows) == 1 and rows[0][0] == sid and rows[0][3] != "empty" and queued == [sid], (rows, queued)
        third = gap[2][1] + played + timedelta(seconds=replay_fetch.GAP_MATCH_TAIL_S)
        assert rows[0][2] == iso(third), (rows, iso(third))  # the run ends at match 3
        kept = [g["match_guid"] for g in focus.run_games(con, rows[0][1], rows[0][2])]
        assert kept == [guid for guid, _, _ in gap[:3]], (rows, kept)
        windows = focus.run_windows(con)
        assert [focus.run_holding(windows, p.astimezone()) for _, _, p in gap[3:]] == [None, None], rows
        assert w.lines.count(replay_fetch.GAP_LINE.format(sid, f"{third.astimezone():%H:%M:%S}", 3)) == 1, w.lines
    finally:
        con.close()
    replay_fetch.CLOSING.clear()


# --- a run left open, two more edges ---
# (a) The close fetch at the next start gets no match history (PsyNet fails every try, or Epic is signed out). The run
# keeps a stored mark that its gap cover is owed; the later fetch that gets the history covers the gap then, also after
# an engine restart and on a run already judged 'empty'. (b) Rocket League already runs at the next engine start: the
# stale run's close fetch runs at the next Rocket League close, and the run is not judged before the gap replays that
# fetch wrote are games (focus.run_pending stopped at the next run's start). Offline: temporary databases, fake Epic
# and PsyNet, no Rocket League.
def so_judged_after_parse(w, con, sid, gap, queued, own=()) -> None:
    """Run `sid` got the gap's replays: watcher.advance_sessions holds it while they are files and not games
    ('analysing', not queued); once the watch loop parsed them the run is queued for its close and holds its own games
    (`own`, MatchGUIDs) and every gap game (its window, the grouping rule, one gap line, one Session row with all)."""
    from backpost import app, watcher

    def row():
        return con.execute("SELECT started_at, ended_at, state FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
    watcher.advance_sessions(w.cfg, con)
    assert row()[2] == "analysing" and queued == [], (row(), queued, w.lines)  # the replays are not games yet
    so_parse(w, con, gap)
    watcher.advance_sessions(w.cfg, con)
    started, ended, state = row()
    assert state != "empty" and queued == [sid], (row(), queued)
    last = max(played for _, _, played in gap)
    assert focus.stored_local(ended) >= last, (row(), iso(last))
    kept = [g["match_guid"] for g in focus.run_games(con, started, ended)]
    assert kept == [*own, *(guid for guid, _, _ in gap)], (row(), kept)
    windows = focus.run_windows(con)
    assert all(focus.run_holding(windows, played.astimezone())["id"] == sid for _, _, played in gap), runs(con)
    line = replay_fetch.GAP_LINE.format(sid, f"{focus.stored_local(ended):%H:%M:%S}", len(gap))
    assert w.lines.count(line) == 1, (line, w.lines)
    sessions = app.session_list(con)["sessions"]
    non_empty = [s for s in sessions if s["state"] != "empty"]
    assert [(s["id"], s["matches"]) for s in non_empty] == [(sid, len(own) + len(gap))], sessions
    assert all(s["matches"] == 0 for s in sessions if s["state"] == "empty"), sessions


def test_left_open_close_fetch_fails_then_gap_games_get_the_run(tmp_path, monkeypatch):
    # The evening of the sign-out (the gap games, no engine), but the next start's close fetch gets no history.
    # The run ends at its last activity and is judged 'empty'. The history comes back at the timer fetch of the same
    # engine, or at the first fetch after an engine restart: the run takes the gap games then and is judged again.
    from backpost import epic, psynet, watcher
    gap = so_gap()
    queued = so_fakes(monkeypatch, gap)
    listing, signed_in = psynet.match_history, epic.session  # the fakes so_fakes set

    def down(*args, **kwargs):
        raise OSError("PsyNet down")
    for failure, restart in (("history", False), ("history", True), ("signed out", True)):
        replay_fetch.CLOSING.clear()
        queued.clear()
        w = SignOutWorld(tmp_path / f"{failure.replace(' ', '-')}-{restart}", monkeypatch)
        sid = so_sign_out(w, handler_ran=False)
        if failure == "history":
            monkeypatch.setattr(psynet, "match_history", down)
        else:
            monkeypatch.setattr(epic, "session", lambda: None)
        w.wall[0] = SO_NEXT
        f = w.fetcher(rl_up=False)
        for now in range(int(replay_fetch.CLOSE_RETRY_AT_S[-1]) + 10):  # the debounce, the close try, every retry
            f.tick(float(now))
        assert w.runs() == [(sid, iso(SO_START), iso(SO_START), "analysing")], (failure, w.runs(), w.lines)
        said = "replays: close fetch gave up after" if failure == "history" else replay_fetch.SIGN_IN_LINE
        assert any(x.startswith(said) for x in w.lines), (failure, w.lines)
        con = db.connect(w.db)
        try:
            watcher.advance_sessions(w.cfg, con)
            assert runs(con)[0][3] == "empty" and queued == [], (failure, runs(con))  # no game yet
            monkeypatch.setattr(psynet, "match_history", listing)
            monkeypatch.setattr(epic, "session", signed_in)
            w.wall[0] = SO_NEXT + timedelta(minutes=50)
            if restart:
                replay_fetch.CLOSING.clear()  # the engine process ended; the next one starts, Rocket League closed
                f = w.fetcher(rl_up=False)
            f.tick(replay_fetch.TIMER_S + replay_fetch.JITTER_S + 1.0)  # the timer fetch is due
            assert f"replays: fetched {len(gap)}" in w.lines, (failure, restart, w.lines)
            so_judged_after_parse(w, con, sid, gap, queued)
        finally:
            con.close()
    replay_fetch.CLOSING.clear()


def test_ready_run_whose_end_moves_is_judged_again(tmp_path, monkeypatch):
    # Case (a) on a run with a game of its own: one match before the sign-out (live ledger and game). The close fetch
    # gets no history, so the run closes with that game ('ready', as the session worker stores it). The later fetch
    # moves its end over the gap games: it is 'analysing' again, waits for them, gets its close again, and the
    # Session page still shows one run.
    from backpost import psynet, watcher
    gap = so_gap()
    queued = so_fakes(monkeypatch, gap)
    listing = psynet.match_history

    def down(*args, **kwargs):
        raise OSError("PsyNet down")
    replay_fetch.CLOSING.clear()
    w = SignOutWorld(tmp_path / "ready", monkeypatch)
    sid = so_sign_out(w, handler_ran=False)
    guid, ended = "b104b104-0000-4000-8000-000000000001", SO_START + timedelta(minutes=4)
    con = db.connect(w.db)
    try:
        db.insert_match(con, guid, iso(ended), "2v2", 11, 2, 1, 1, "win", "rules")
        cur = con.execute("INSERT INTO games (path, played_at, playlist_id, team_size, match_guid) VALUES "
                          "(?, ?, 11, 2, ?)", (str(w.demos / f"{guid}.replay"), ended.strftime("%Y-%m-%d %H-%M-%S"),
                                               guid))
        con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (cur.lastrowid, guid))  # as db.link_match
        con.commit()
        monkeypatch.setattr(psynet, "match_history", down)
        w.wall[0] = SO_NEXT
        f = w.fetcher(rl_up=False)
        for now in range(int(replay_fetch.CLOSE_RETRY_AT_S[-1]) + 10):
            f.tick(float(now))
        assert runs(con) == [(sid, iso(SO_START), iso(ended + focus.RUN_END_PAD), "analysing")], (runs(con), w.lines)
        watcher.advance_sessions(w.cfg, con)
        assert queued == [sid], queued
        con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (sid,))  # the session worker's close
        con.commit()
        queued.clear()
        monkeypatch.setattr(psynet, "match_history", listing)
        w.wall[0] = SO_NEXT + timedelta(minutes=50)
        f.tick(replay_fetch.TIMER_S + replay_fetch.JITTER_S + 1.0)
        assert f"replays: fetched {len(gap)}" in w.lines, w.lines
        so_judged_after_parse(w, con, sid, gap, queued, own=[guid])
    finally:
        con.close()
    replay_fetch.CLOSING.clear()


def test_left_open_rl_running_at_start_gap_games_get_the_run(tmp_path, monkeypatch):
    # After the sign-out the player played the gap games in a Rocket League run no engine saw, started Rocket League
    # again 3 min after the last one, and only then the app: the next start finds Rocket League running. The run of the
    # sign-out (closed by the handler, or left 'playing') is owed its close fetch until Rocket League closes; a new run
    # opens at the relaunch. The close fetch brings the gap replays: the old run waits for them and then holds them.
    from backpost import watcher
    gap = so_gap()
    queued = so_fakes(monkeypatch, gap)
    relaunch = gap[-1][2] + timedelta(minutes=3)  # RocketLeague.exe created again
    assert relaunch < SO_NEXT, iso(relaunch)
    for handler_ran in (False, True):
        replay_fetch.CLOSING.clear()
        queued.clear()
        w = SignOutWorld(tmp_path / ("closed" if handler_ran else "left-open"), monkeypatch)
        sid = so_sign_out(w, handler_ran)
        w.wall[0] = SO_NEXT
        rl = [True]
        f = w.fetcher(rl_up=True)
        f.rl_running = lambda: rl[0]
        f.rl_started = lambda: relaunch.timestamp()
        f.tick(0.0)  # the next start: Rocket League runs
        rows = w.runs()
        assert [(r[0], r[3]) for r in rows] == [(sid, "fetching"), (sid + 1, "playing")], (handler_ran, rows)
        assert rows[1][1] == iso(relaunch), rows  # the new run starts at the relaunch
        con = db.connect(w.db)
        try:
            watcher.advance_sessions(w.cfg, con)
            assert runs(con)[0][3] == "fetching" and queued == [], runs(con)  # owed its close fetch: not judged
            w.wall[0] = SO_NEXT + timedelta(minutes=20)
            rl[0] = False  # Rocket League closes: the close fetch of both runs
            for now in range(1, 30):
                f.tick(float(now))
                if [r[3] for r in w.runs()] == ["analysing", "analysing"]:
                    break
            assert [r[3] for r in w.runs()] == ["analysing", "analysing"], (handler_ran, w.runs(), w.lines)
            assert f"replays: fetched {len(gap)}" in w.lines, w.lines
            so_judged_after_parse(w, con, sid, gap, queued)
        finally:
            con.close()
    replay_fetch.CLOSING.clear()


def test_left_open_gap_mark_goes_only_after_a_cover_that_finished(tmp_path, monkeypatch):
    # The stored mark that a run's gap cover is owed (meta gap_owed:<id>) goes only when the cover
    # finished. The close fetch at the next start gets the history: the cover finishes and the mark goes. The same
    # close with a cover that fails (an unreadable run row: one line) keeps the mark, so the first fetch of the next
    # engine start covers the gap, and the run gets the gap games.
    gap = so_gap()
    queued = so_fakes(monkeypatch, gap)
    windows = focus.run_windows

    def mark(con, sid):
        return con.execute("SELECT value FROM meta WHERE key = ?", (replay_fetch.GAP_OWED_KEY.format(sid),)).fetchone()

    replay_fetch.CLOSING.clear()
    w = SignOutWorld(tmp_path / "finished", monkeypatch)
    sid = so_sign_out(w, handler_ran=False)
    con = so_next_start(w, gap, SO_NEXT)
    try:
        assert focus.stored_local(runs(con)[0][2]) >= max(p for _, _, p in gap), (runs(con), w.lines)  # covered
        assert mark(con, sid) is None, (mark(con, sid), w.lines)
    finally:
        con.close()

    def broken(con):
        raise TypeError("an unreadable run row")
    replay_fetch.CLOSING.clear()
    queued.clear()
    w = SignOutWorld(tmp_path / "failed", monkeypatch)
    sid = so_sign_out(w, handler_ran=False)
    w.wall[0] = SO_NEXT
    monkeypatch.setattr(focus, "run_windows", broken)
    f = w.fetcher(rl_up=False)
    for now in range(12):
        f.tick(float(now))
        if w.runs()[0][3] == "analysing":
            break
    monkeypatch.setattr(focus, "run_windows", windows)
    assert w.runs() == [(sid, iso(SO_START), iso(SO_START), "analysing")], (w.runs(), w.lines)  # not covered
    assert f"replays: fetched {len(gap)}" in w.lines, w.lines
    assert "replays: session gap error TypeError: an unreadable run row" in w.lines, w.lines
    con = db.connect(w.db)
    try:
        assert mark(con, sid) is not None, w.lines  # the cover is still owed
        replay_fetch.CLOSING.clear()  # the engine process ended; the next one starts, Rocket League closed
        w.wall[0] = SO_NEXT + timedelta(minutes=50)
        w.fetcher(rl_up=False).tick(replay_fetch.TIMER_S + replay_fetch.JITTER_S + 1.0)  # its first fetch
        so_judged_after_parse(w, con, sid, gap, queued)
        assert mark(con, sid) is None, (mark(con, sid), w.lines)
    finally:
        con.close()
    replay_fetch.CLOSING.clear()


def test_hidden_window_hears_the_session_end(monkeypatch):
    # The engine loads user32.dll (backpost.overlay), so Windows calls no console handler on events 5 and 6 there; a
    # hidden top-level window hears the session end instead. WM_QUERYENDSESSION answers 1 (never a veto); WM_ENDSESSION
    # maps a sign-out to event 5 and a shutdown to 6; a cancelled end (wParam FALSE) and a Restart Manager close
    # (ENDSESSION_CLOSEAPP) end nothing. The messages go to this test's own hidden window; no session ends.
    import ctypes
    from ctypes import wintypes
    from backpost import __main__ as engine
    seen: list[int] = []
    monkeypatch.setattr(engine, "_session_end", lambda event: seen.append(event) or True)
    window = engine.SessionEndWindow().start()
    try:
        assert window.ready.wait(5.0) and window.hwnd, "the hidden window was not made"
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        assert not user32.IsWindowVisible(window.hwnd)
        assert user32.SendMessageW(window.hwnd, engine.WM_QUERYENDSESSION, 0, engine.ENDSESSION_LOGOFF) == 1
        for wparam, lparam in ((1, engine.ENDSESSION_LOGOFF), (1, 0), (0, engine.ENDSESSION_LOGOFF),
                               (1, engine.ENDSESSION_CLOSEAPP)):
            assert user32.SendMessageW(window.hwnd, engine.WM_ENDSESSION, wparam, lparam) == 0, (wparam, lparam)
        assert seen == [engine.CTRL_LOGOFF_EVENT, engine.CTRL_SHUTDOWN_EVENT], seen
    finally:
        window.close()
        window.thread.join(5.0)
    assert not window.thread.is_alive() and window.hwnd is None
