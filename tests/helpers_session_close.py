"""Helpers of test_session_close_slow.py: the parts of its one session close test, run in order by it. State crosses
helpers in the dict `kept_state`: _take reads the names an earlier part kept, _keep stores the names later parts read.
Not collected here: no test function."""
import ctypes
import importlib.util
import json
import os
import pytest
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from backpost import app, brand, db, epic, lock, matches, pipeline, psynet, rank_benchmarks, replay
from backpost import replay as replay_mod, replay_fetch, report, watcher
from backpost.metrics import METRICS
from types import SimpleNamespace
from app_shell_source import rendered_app_html  # the shell the bundle draws


# the goal-analysis keys of a Session answer (the goals-against card left)
_GONE_SESSION_KEYS = ("patterns", "early_read", "ga_total", "ga_tagged")


def _take(s, names):
    return [s.get(n) for n in names.split()]


def _keep(s, scope, names):
    s.update((n, scope[n]) for n in names.split() if n in scope)


# One Rocket League run = one session, the close pipeline, the app pipe "session <id>" and the Session page data.
# Assumed seams (named here, binding for the implementer):
#   db: rl_sessions(id, started_at, ended_at, state in playing/fetching/analysing/ready/empty)
#   ReplayFetcher.tick: opens the row at the first RL-running check, closes it (ended_at, 'fetching') at the
#     debounced close, the same tick that runs the close fetch; times from backpost.replay_fetch.datetime.now()
#   watcher.advance_sessions(cfg, con): 'fetching'/'analysing' -> 'analysing' while a replay the close fetch wrote
#     is not yet a game, then (no session coaching) over the session's
#     games (played_at inside [started_at, ended_at], oldest first) -> 'ready'; no game -> 'empty'
#   app.signal_session(session_id, dir=None, pipe=None) -> bool sends "session <id>" (looked up on backpost.app),
#     once per non-empty session; acquire_or_signal(..., on_session=fn) calls fn(id) per "session <id>";
#     _App.open_session(id) runs window.backpostOpenSession(<id>) and shows the window behind (see below)
#   Api.sessions() -> {ok, sessions: [{id, state, ...}] newest first}; Api.session(id) -> {ok, id, state,
#     started_at, ended_at, matches, wins, losses, cards: [{game_id, playlist, result, score,
#     metrics}] oldest first (no goals_against); no focus, mission,
#     mission_note or proposal key}
# Session worker seams, binding for the implementer:
#   watcher.advance_sessions(cfg, con) never closes a run on the calling (poll) thread: it hands the run to the
#     session worker (daemon thread, own connection on the same database file, one run at a time, a run queued
#     or in progress is not queued again); watcher.drain_sessions(timeout=10.0) -> bool waits until nothing is
#     queued or running (True) or the timeout passes (False); watch stop calls it
#   the worker (no digest, no focus install, no report rewrite): was write_report(con, game_id, ...,
#     media=False) (looked up on the module) for each run game (focus.run_games) with a report, each rewritten
#     once while the run is not yet 'ready', then state 'ready' (no index page is built)
#   5 consecutive failed closes of a run -> state 'error' (not retried); Api.session(id) then has state 'error'
#     and progress.text "Couldn't finish analysing this session. The matches below ..."
#   focus.run_games / run_live_only / run_pending filter by SQL first (same results); an index on
#     games(played_at) serves the run_games query


def _session_close_parts_1_2(tmp_path, monkeypatch, kept_state):
    support = kept_state.get("support")
    import time
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import importlib.util
    import sqlite3
    import threading
    from backpost import app, db, epic, focus, lock, pipeline, psynet, replay_fetch, watcher

    w = support._FakeParserWorld(tmp_path, monkeypatch)
    poll_thread = threading.get_ident()  # this test thread plays the watch loop's poll thread
    wall = [None]

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall[0].astimezone(tz) if tz is not None else wall[0].astimezone().replace(tzinfo=None)

    def at(hhmm):  # the harness's played_at is UTC ("2026-10-05 18-00-00" = game A)
        wall[0] = datetime(2026, 10, 5, int(hhmm[:2]), int(hhmm[3:]), tzinfo=timezone.utc)

    monkeypatch.setattr(replay_fetch, "datetime", FakeDateTime)
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    from backpost import timeutil  # the one clock name follows the same wall
    monkeypatch.setattr(timeutil, "now_iso", lambda: (wall[0] or datetime.now(timezone.utc)).astimezone(
        timezone.utc).isoformat(timespec="seconds"), raising=False)
    rl = [True]
    monkeypatch.setattr(w.cfg, "data_dir", str(w.root / "data"))  # the status file stays in tmp
    monkeypatch.setattr(w.cfg, "backup", True)  # a user with backup on, so the close reaches backup.run
    monkeypatch.setattr(w.cfg, "psynet_build", {})  # no host Launch.log read or rlapi_build network call
    fetcher = replay_fetch.ReplayFetcher(w.cfg, w.demos, w.con, log=lambda line: None, clock=lambda: 0.0)
    fetcher.rl_running = lambda: rl[0]
    fetcher.rl_started = lambda: wall[0].timestamp()  # RocketLeague.exe created when the fetcher first sees it
    guid_b = support._FAKE_REPLAYS["B"]["guid"]
    history: list = []
    seen_in_fetch = []

    def session():
        seen_in_fetch.append(w.one("SELECT state FROM rl_sessions ORDER BY id DESC LIMIT 1")[0])
        return {"account_id": "acc", "access_token": "tok", "display_name": "Me"}

    monkeypatch.setattr(epic, "session", session)
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: list(history))
    bodies = {"https://replays.example/b": b"B|synthetic replay|",
              "https://replays.example/c": b"C|synthetic replay|",
              "https://replays.example/old": b"B|synthetic replay|older"}
    monkeypatch.setattr(replay_fetch, "_get", lambda url: bodies[url])
    # session coaching left with the coach (no coach_rules module); `coached` stays empty, the run-state
    # asserts below keep their shape
    assert importlib.util.find_spec("backpost.coach_rules") is None
    coached = []
    coach_threads = []
    spy = None
    real_signal = getattr(app, "signal_session", None)
    sent = []
    answers: list = []  # queued pipe-send results (empty: the app answers)

    def fake_signal(sid, *a, **k):
        sent.append(int(sid))
        return answers.pop(0) if answers else True

    monkeypatch.setattr(app, "signal_session", fake_signal, raising=False)
    monkeypatch.setattr("backpost.opener.rl_running", lambda: False)  # RL is closed whenever this case signals the app

    def rows():
        return w.all("SELECT id, state, started_at IS NOT NULL, ended_at IS NOT NULL FROM rl_sessions ORDER BY id")

    engine = [watcher]  # the watcher module of the running engine (a restart loads a fresh copy)
    # The close backup waits on a timer; each engine copy hands its timer here instead, so no close in this case
    # backs up later, after the case ends. A part fires a held timer itself when it checks the backup.
    backup_timers = []

    def hold_backup_timers(mod):
        monkeypatch.setattr(mod, "_start_backup_timer",
                            lambda delay_s, fn: backup_timers.append(fn) or SimpleNamespace(cancel=lambda: None))

    hold_backup_timers(watcher)

    def restart_engine():
        spec = importlib.util.spec_from_file_location("backpost_fresh_watcher", watcher.__file__)
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        hold_backup_timers(fresh)
        engine[0] = fresh

    def advance(times=1):
        for _ in range(times):
            engine[0].advance_sessions(w.cfg, w.con)
            drain = getattr(engine[0], "drain_sessions", None)  # no worker: the close runs inline
            assert drain is None or drain(timeout=60.0) is True, "session worker still busy after 60 s"

    # The close runs on the session worker. The per-game pipeline.write_report rewrite left with the coach reviews:
    # the close writes no report; `written` stays empty, the close's thread is the backup call's thread (below)
    closing = [None]
    written = []
    gif_calls = []
    write_spy = None
    assert not hasattr(pipeline, "write_report") and not hasattr(pipeline, "ensure_gifs")

    def opened(sid):  # the app was asked to open this session (stored on its row)
        return w.one("SELECT app_opened_at FROM rl_sessions WHERE id = ?", sid)[0] is not None

    # run 1: RL starts 17:30 UTC; game A played (2 goals against, both kickoff goals) while it runs
    at("17:30")
    fetcher.tick(0.0)
    assert [r[1:] for r in rows()] == [("playing", 1, 0)], rows()
    sid1 = rows()[0][0]
    gid_a = w.process(w.replay("a.replay", "A")).game_id
    advance()
    assert rows()[0][1] == "playing" and coached == [] and sent == []  # nothing before RL closes
    # RL exits at 19:30; the debounced close fetch downloads game B's replay (played 19:00)
    at("19:30")
    rl[0] = False
    history[:] = [{"guid": guid_b, "replay_url": "https://replays.example/b"}]
    fetcher.tick(100.0)
    assert rows()[0][1] == "playing" and seen_in_fetch == []  # exit seen, debounce running
    fetcher.tick(100.0 + replay_fetch.RL_CLOSE_DEBOUNCE_S)
    assert seen_in_fetch == ["fetching"], seen_in_fetch  # the close fetch runs with the session 'fetching'
    assert rows()[0][2:] == (1, 1), rows()
    fetched_b = w.demos / f"{guid_b}.replay"
    assert fetched_b.is_file()
    advance(2)
    assert rows()[0][1] == "analysing" and coached == [], rows()  # B fetched, not yet a game
    assert sent == [sid1], sent  # the session left 'playing' (non-empty): the app is asked once
    assert opened(sid1), "a successful send stores app_opened_at on the session row"
    # the engine restarts while the session is still 'analysing': no second "session <id>"
    restart_engine()
    advance(2)
    _keep(kept_state, locals(), "advance at coached engine fetcher focus gid_a history opened poll_thread")
    _keep(kept_state, locals(), "real_signal restart_engine rl rows seen_in_fetch sent sid1 spy w write_spy")
    assert rows()[0][1] == "analysing" and sent == [sid1], (rows(), sent)
    api = app.Api(SimpleNamespace(), w.root / "reports", w.root / "config.yaml")
    assert api.session(sid1)["state"] == "analysing"
    gid_b = w.process(fetched_b).game_id
    renders_before = list(w.renders)
    # the run's close batch calls backpost.backup.run
    # (looked up on the module) exactly once, after the run's last report rewrite, never on the poll thread.
    # The spy stays for the rest of this case so no close here copies to the real OneDrive folder.
    try:
        from backpost import backup as backup_module
        backup_missing = None
    except ImportError as exc:  # red until the implementer adds backpost/backup.py; asserted at the case end
        backup_module, backup_missing = None, exc
    real_backup_run = getattr(backup_module, "run", None)
    backup_calls = []

    def backup_run_spy(cfg, db_path, *a, **k):
        probe = sqlite3.connect(str(w.root / brand.DB_NAME), timeout=10)
        try:  # the run's state when the backup runs (after 'ready' was committed)
            state = probe.execute("SELECT state FROM rl_sessions WHERE id = ?", (closing[0],)).fetchone()
        finally:
            probe.close()
        backup_calls.append((cfg, str(db_path), state[0] if state else None, threading.get_ident()))
        return None

    if backup_module is not None:
        monkeypatch.setattr(backup_module, "run", backup_run_spy, raising=False)
    closing[0] = sid1
    del backup_timers[:]
    advance(3)
    assert len(backup_timers) == 1, ("close backups held for run 1", backup_timers)
    backup_timers.pop()()  # the held close backup fires now, while the spy still reads run 1
    closing[0] = None
    close_backup_calls = list(backup_calls)  # asserted at the case end (run 1: games A and B)
    assert rows()[0][1] == "ready", rows()
    # The close runs no session coaching; neither focus nor session_digests exists in a fresh database
    assert coached == [] and coach_threads == [], ("session coaching at close", coached)
    tables = {r[0] for r in w.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "session_digests" not in tables and "focus" not in tables, tables
    for gone in ("store_digest", "digest_for_game", "_rules_games", "set_first_focus"):
        assert not hasattr(focus, gone), gone
    assert sent == [sid1]
    # the close backup runs once, after 'ready' is committed (no report rewrite and no GIF pass)
    if backup_module is not None:
        assert [s for _, _, s, _ in close_backup_calls] == ["ready"], close_backup_calls
    assert written == [] and gif_calls == [] and w.renders == renders_before, (gif_calls, w.renders)
    # The run's games carry no Focus part and no "Fix next session" in the app model of each (the fake parser
    # world's synthetic frames do not parse, so the model reads the replay header)
    import json
    from backpost import matches, replay
    with monkeypatch.context() as m:
        m.setattr(replay, "load_frames",
                  lambda path: (_ for _ in ()).throw(replay.ParseError("fake parser: header only")))
        for gid in (gid_a, gid_b):
            detail = matches.match_detail(w.con, gid, w.root / "reports", w.cfg)
            assert detail.get("ok") and "focus" not in detail and "Fix next session" not in json.dumps(detail), gid

    # run 2: RL 19:45-20:30; game C (20:00, outside run 1) is this session's only game. Its replay comes
    # with the close fetch, together with an older replay (a 19:00 match, before this run): n/N counts C only
    at("19:45")
    rl[0] = True
    history[:] = []
    fetcher.tick(200.0)
    sid2 = rows()[1][0]
    assert sid2 != sid1 and rows()[1][1] == "playing"
    guid_c_fetch, guid_old = "c0c0c0c0-0000-4000-8000-00000000000c", "0b0b0b0b-0000-4000-8000-00000000000b"
    at("20:30")
    rl[0] = False
    history[:] = [{"guid": guid_c_fetch, "replay_url": "https://replays.example/c"},
                  {"guid": guid_old, "replay_url": "https://replays.example/old"}]
    answers[:] = [False]  # the first pipe send fails (no app answering)
    fetcher.tick(300.0)
    fetcher.tick(300.0 + replay_fetch.RL_CLOSE_DEBOUNCE_S)
    fetched_c, fetched_old = w.demos / f"{guid_c_fetch}.replay", w.demos / f"{guid_old}.replay"
    assert fetched_c.is_file() and fetched_old.is_file()
    advance()
    assert rows()[1][1] == "analysing" and sent == [sid1, sid2], (rows(), sent)
    assert not opened(sid2), "a failed send leaves app_opened_at NULL"
    progress = api.session(sid2)["progress"]
    assert (progress["done"], progress["total"], progress["text"]) == (0, 1, "Reading replays: 0 of 1"), progress
    # header dates are read once per file version; a repeat poll re-reads nothing, a touched file is read
    # again, an unreadable header is counted in N and cached as unreadable
    from backpost import replay as replay_mod
    real_load_info, header_reads, broken = replay_mod.load_info, [], set()
    watched = {os.path.normcase(str(fetched_c)), os.path.normcase(str(fetched_old))}

    def counting_load_info(path, *a, **k):
        key = os.path.normcase(str(path))
        if key in watched:
            header_reads.append(key)
        if key in broken:
            raise ValueError("unreadable header")
        return real_load_info(path, *a, **k)

    def bump(path):
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    def analysing_text(sid):
        p = api.session(sid)["progress"]
        return (p["done"], p["total"], p["text"])

    monkeypatch.setattr(replay_mod, "load_info", counting_load_info)
    bump(fetched_c)
    bump(fetched_old)  # new file versions: nothing cached for them yet
    assert [analysing_text(sid2) for _ in range(2)] == [(0, 1, "Reading replays: 0 of 1")] * 2
    assert sorted(header_reads) == sorted(watched), ("k=2 pending replays -> 2 reads over 2 polls", header_reads)
    header_reads.clear()
    bump(fetched_c)
    assert analysing_text(sid2) == (0, 1, "Reading replays: 0 of 1")
    assert header_reads == [os.path.normcase(str(fetched_c))], ("touched file read again, once", header_reads)
    header_reads.clear()
    broken.add(os.path.normcase(str(fetched_old)))
    bump(fetched_old)
    assert [analysing_text(sid2) for _ in range(2)] == [(0, 2, "Reading replays: 0 of 2")] * 2  # unreadable counts in N
    assert header_reads == [os.path.normcase(str(fetched_old))], ("unreadable header read once", header_reads)
    broken.clear()
    monkeypatch.setattr(replay_mod, "load_info", real_load_info)
    gid_c = w.process(fetched_c).game_id
    assert w.process(fetched_old).game_id == gid_b  # the older replay is processed (a duplicate of game B)
    advance(3)
    assert rows()[1][1] == "ready" and coached == [], coached  # no session coaching
    assert sent == [sid1, sid2, sid2] and opened(sid2), sent  # the failed send is retried once

    # run 3: Free Play only (21:00-21:30, no game) -> 'empty', no coaching, no app message
    at("21:00")
    rl[0] = True
    fetcher.tick(400.0)
    at("21:30")
    rl[0] = False
    fetcher.tick(500.0)
    _keep(kept_state, locals(), "api broken gid_b gid_c gone m sid2 backup_module close_backup_calls backup_missing")
    _keep(kept_state, locals(), "real_backup_run")


def _session_close_parts_3_4(tmp_path, monkeypatch, kept_state):
    rows, seen_in_fetch, w, fetcher, advance = _take(kept_state, "rows seen_in_fetch w fetcher advance")
    coached, sent, sid1, sid2, api, gid_a, gid_b = _take(kept_state, "coached sent sid1 sid2 api gid_a gid_b")
    gid_c = kept_state.get("gid_c")
    # The close tick finds the fetch lock busy (another process holds the demos dir's lock file):
    # no fetch runs, the session id stays in replay_fetch.CLOSING and the session waits in 'fetching'; the
    # next tick after the release runs the fetch and clears it.
    import subprocess
    import sys
    sid3 = rows()[2][0]
    fetches_before = len(seen_in_fetch)
    child_code = (
        "import os, sys\n"
        "f = open(sys.argv[1], 'a+b')\n"
        "f.seek(0)\n"
        "if os.name == 'nt':\n"
        "    import msvcrt; msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "else:\n"
        "    import fcntl; fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "print('locked', flush=True)\n"
        "sys.stdin.readline()\n")
    child = subprocess.Popen([sys.executable, "-c", child_code, str(w.demos / replay_fetch.LOCK_NAME)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked", "child could not take the lock"
        fetcher.tick(500.0 + replay_fetch.RL_CLOSE_DEBOUNCE_S)
        assert len(seen_in_fetch) == fetches_before, seen_in_fetch  # busy: no sign-in, no fetch
        assert sid3 in replay_fetch.CLOSING, (sid3, replay_fetch.CLOSING)
        assert fetcher._pending is True and fetcher.last_error == "busy"
        advance(3)
        assert rows()[2][1] == "fetching", rows()  # advance_sessions waits on CLOSING
    finally:
        child.stdin.close()
        child.wait(30)
    fetcher.tick(500.0 + replay_fetch.RL_CLOSE_DEBOUNCE_S + replay_fetch.RL_CHECK_S + 1.0)
    assert len(seen_in_fetch) == fetches_before + 1, seen_in_fetch  # the retry ran the fetch
    assert sid3 not in replay_fetch.CLOSING, (sid3, replay_fetch.CLOSING)
    advance(3)
    assert rows()[2][1:] == ("empty", 1, 1), rows()
    assert coached == [] and sent == [sid1, sid2, sid2]

    # Api.session / Api.sessions (read-only, the Matches view's per-game data)
    listed = api.sessions()
    assert listed["ok"] is True
    assert [s["id"] for s in listed["sessions"] if s["state"] != "empty"] == [sid2, sid1], listed
    d = api.session(sid1)
    assert d["ok"] is True and d["id"] == sid1 and d["state"] == "ready", d
    assert d["started_at"] and d["ended_at"]
    assert (d["matches"], d["wins"], d["losses"]) == (2, 1, 1), d
    # the Session page has no digest focus lines, no mission,
    # no note and no proposal; renderBoard has no Mission block, no "Fix next session" list and no Keep / Change
    assert not {"focus", "mission", "mission_note", "proposal"} & set(d), sorted(d)
    # the Session.tsx / app.js text pins (no Mission, no Keep / Change, no chevron) left: the answer above has
    # no such key, and the ui smoke draws the board from session.fixtures.json
    assert not d.get("mmr"), d.get("mmr")  # no rank snapshot inside the session window
    assert [c["game_id"] for c in d["cards"]] == [gid_a, gid_b], d["cards"]
    listed_rows = {r["game_id"]: r for s in api.matches()["sessions"] for r in s["rows"]}
    for card in d["cards"]:
        for key in ("playlist", "result", "score"):
            assert card[key] == listed_rows[card["game_id"]][key], (key, card)
        assert len(card["metrics"]) == 3, card
    # the Session cards carry no goals-against rows (the goal analysis left)
    assert not [c for c in d["cards"] if "goals_against" in c], d["cards"]
    for card in d["cards"]:
        text = json.dumps(card)
        # no GIF and no `diagram`; no clip or poster either
        assert not (".gif" in text or "diagram" in card), f"Session card carries a GIF: {text[:300]}"
        assert not ({"clip", "poster_s"} & set(card)), f"Session card carries a clip key: {sorted(card)}"
    d2 = api.session(sid2)
    assert [c["game_id"] for c in d2["cards"]] == [gid_c] and (d2["wins"], d2["losses"]) == (1, 0), d2
    assert api.session(sid3 + 99)["ok"] is False

    # The Coach board fields of Api.session. Binding names: mmr[] (one rank card per playlist) gains band
    # (rank_benchmarks.current_band), wl ("W"/"L" per card of that playlist, oldest first) and sparkline (MMR after
    # of the last <= 5 runs, this one included); best {metric, gap, k, n} | None; cards[].duration_s
    # (games.duration_s); no patterns, no early_read. Fixture additions:
    # MMR snapshots around runs 1-2, own-band medians where only saves is favourable (every other metric sits on
    # its median), game A's first goal tagged kickoff + double commit, its second goal kickoff + demoed.
    from backpost import rank_benchmarks, report
    from backpost.metrics import METRICS

    def utc(hhmm, day=5):  # day > 0: that October day; day <= 0: September 30 + day
        return datetime(2026, 10 if day > 0 else 9, day if day > 0 else 30 + day, int(hhmm[:2]), int(hhmm[3:]),
                        tzinfo=timezone.utc)

    def local(hhmm, day=5):
        return utc(hhmm, day).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    # `before` = the newest snapshot at or before the run start, only when proved unchanged
    # since: a close-fetch read (source 'psynet'), no match of that playlist between it and the run start, read
    # <= 7 days before the run start; else before and change None. Run 1 opens 10-05 17:30 UTC; the 2v2 row of
    # 09-21 is 14 days old; 3v3 900 (10-03 18:00) has a 3v3 match before it and only 2v2 matches after it
    for playlist, value, at_local in ((11, 1000, local("17:30", -9)), (13, 900, local("18:00", 3)),
                                      (11, 1010, local("19:35")), (13, 880, local("19:35")),
                                      (11, 1020, local("20:35"))):
        w.con.execute("INSERT INTO mmr (playlist, value, entered_at, source) VALUES (?, ?, ?, 'psynet')",
                      (playlist, value, at_local))
    match_1, match_2 = "b2510001-0000-4000-8000-000000000001", "b2510002-0000-4000-8000-000000000002"
    db.insert_match(w.con, match_1, utc("12:00", -10).isoformat(), "2v2", 11, 1, 2, 0, "loss", "rules")  # first
    db.insert_match(w.con, match_2, utc("15:00", 3).isoformat(), "3v3", 13, 3, 1, 1, "win", "rules")
    cur = w.con.execute("SELECT * FROM games WHERE id IN (?, ?, ?)", (gid_a, gid_b, gid_c))
    cols = [c[0] for c in cur.description]
    played = [dict(zip(cols, r)) for r in cur.fetchall()]
    benches = report._benchmarks(w.con)
    medians: dict = {}
    for playlist in (11, 13):
        assert report._bench(benches, "saves", playlist)[1] is True  # saves: higher is better on both playlists
        for metric in METRICS:
            seen = {g[metric] for g in played if g["playlist_id"] == playlist and g[metric] is not None}
            assert len(seen) <= 1, ("fixture: one value per metric and playlist", metric, seen)
            value = next(iter(seen), 1.0)
            medians.setdefault(playlist, {})[metric] = value / 2 if metric == "saves" else value
    # the own-band medians reach the Session board from the one band file (every band of both playlists)
    import helpers_band_file as band_file
    band_file.use(monkeypatch, tmp_path, {pl: dict.fromkeys(rank_benchmarks.BAND_ORDER, vals)
                                          for pl, vals in medians.items()})
    w.con.execute("UPDATE games SET duration_s = 312.0 WHERE id = ?", (gid_a,))
    w.con.commit()
    _keep(kept_state, locals(), "card gone seen text")
    api, sid1, w, gid_a, gid_b, sid2, real_signal = _take(kept_state, "api sid1 w gid_a gid_b sid2 real_signal")

    d = api.session(sid1)
    ranks = {r["playlist_id"]: r for r in d["mmr"]}
    assert sorted(ranks) == [11, 13], d["mmr"]
    # A 1-2 (2v2), B 3-0 (3v3). The 14-day-old 2v2 row proves nothing (age): no before, no change, the
    # current MMR; 3v3 900 two days back with no 3v3 match after it is proved: -20
    for playlist, before, after, change, wl in ((11, None, 1010, None, ["L"]), (13, 900, 880, -20, ["W"])):
        r = ranks[playlist]
        assert (r["before"], r["after"], r["change"]) == (before, after, change), ("age > 7 days", r)
        assert r["band"] == rank_benchmarks.current_band(w.con, playlist), r
        assert r["wl"] == wl, r
        assert r["sparkline"] in ([], [after]), r  # one point: hidden
    assert d["best"] is not None and (d["best"]["metric"], d["best"]["k"], d["best"]["n"]) == ("saves", 2, 2), d["best"]
    assert d["best"]["gap"], d["best"]
    assert not {"fix", *_GONE_SESSION_KEYS} & set(d), sorted(d)  # no Fix line, pattern, tag or early-read key
    assert all("headline" not in c for c in d["cards"]), [c.get("headline") for c in d["cards"]]
    assert [c["duration_s"] for c in d["cards"]] == [
        312.0, w.one("SELECT duration_s FROM games WHERE id = ?", gid_b)[0]], d["cards"]

    def mmr_cards():
        return {r["playlist_id"]: (r["before"], r["after"], r["change"]) for r in api.session(sid1)["mmr"]}

    # a 2v2 psynet read two days before run 1, then a 2v2 match (10-04): not proved, no change
    w.con.execute("INSERT INTO mmr (playlist, value, entered_at, source) VALUES (11, 1005, ?, 'psynet')",
                  (local("12:00", 3),))
    w.con.execute("UPDATE matches SET ended_at = ? WHERE match_guid = ?", (utc("12:00", 4).isoformat(), match_1))
    w.con.commit()
    cards = mmr_cards()
    assert cards == {11: (None, 1010, None), 13: (900, 880, -20)}, ("2v2 match in between", cards)
    # that 2v2 match moved before the read (only a 3v3 match in between): proved, +5
    w.con.execute("UPDATE matches SET ended_at = ? WHERE match_guid = ?", (utc("12:00", 2).isoformat(), match_1))
    w.con.commit()
    cards = mmr_cards()
    assert cards == {11: (1005, 1010, 5), 13: (900, 880, -20)}, ("proved before, signed change", cards)
    # a newer manual (--mmr) row inside 7 days, no 2v2 match after it: not a close-fetch read
    w.con.execute("INSERT INTO mmr (playlist, value, entered_at, source) VALUES (11, 1007, ?, 'manual')",
                  (local("09:00"),))
    w.con.commit()
    cards = mmr_cards()
    assert cards == {11: (None, 1010, None), 13: (900, 880, -20)}, ("manual row proves nothing", cards)
    w.con.execute("DELETE FROM matches WHERE match_guid IN (?, ?)", (match_1, match_2))
    w.con.commit()
    # run 2 (19:45) starts on run 1's close-fetch read 1010 (19:35), no 2v2 match in between: +10
    d2 = api.session(sid2)
    assert [(r["playlist_id"], r["before"], r["after"], r["change"], r["wl"], r["sparkline"]) for r in d2["mmr"]] == [
        (11, 1010, 1020, 10, ["W"], [1010, 1020])], d2["mmr"]  # no 3v3 snapshot after run 2: no 3v3 card
    assert d2["best"] is None and "early_read" not in d2, d2  # one match: no metric in >= 2 matches
    # Each mmr card carries tier, division, rank_label (the tier name, else the band label) and reference_label
    # (the own band's label). Data: run 1's rows above (no tier: band labels), then the 3v3 880
    # row read as tier 17 div 1 (Champion II; 880 alone is Diamond by the thresholds)
    for r in api.session(sid1)["mmr"]:
        assert {"tier", "division", "rank_label", "reference_label"} <= set(r), ("card keys", sorted(r))
        assert (r["tier"], r["division"]) == (None, None), r
        assert r["rank_label"] == rank_benchmarks.LABELS[r["band"]], r
        assert r["reference_label"] == rank_benchmarks.LABELS[r["band"]] == r["band_label"], r  # own band
    w.con.execute("UPDATE mmr SET tier = 17, division = 1 WHERE playlist = 13 AND value = 880")
    w.con.commit()
    card13 = next(r for r in api.session(sid1)["mmr"] if r["playlist_id"] == 13)
    assert (card13["after"], card13["tier"], card13["division"], card13["band"]) == (880, 17, 1, "champion"), card13
    assert (card13["rank_label"], card13["reference_label"]) == ("Champion II", "Champion"), card13

    # Api.progress on the watcher-built database is the history of every match of the
    # playlist, live runs or not. 2v2 holds A (a 1-2 loss) and C (a win); 3v3 holds
    # only B (below). The two inserted matches are deleted above: no live-only games.
    assert callable(getattr(api, "progress", None)), "Api.progress(playlist, range) does not exist"
    from backpost import progress as progress_mod
    p2v2, p3v3 = api.progress("2v2", "all") or {}, api.progress("3v3", "all") or {}
    # the Api adds the band position to the engine's shape; "Your highest" (records) left
    assert set(p2v2) == set(progress_mod.empty("2v2", "all")) | {"band_position"}, (
        f"progress keys {sorted(p2v2)}")
    assert (p2v2["range"], p2v2["games"], p2v2["with_replay"], p2v2["record"]["wins"],
            p2v2["record"]["losses"]) == ("all", 2, 2, 1, 1), f"2v2 history {p2v2}"
    assert (p2v2["empty"], p2v2["need"]) == (True, 3), "two 2v2 games are fewer than five"
    assert "goals_against" not in p2v2, "the Progress goals-against card left"
    assert p2v2["rank"]["value"] == 1020 and [v for _, v in p2v2["rank"]["series"]][-2:] == [1010, 1020], (
        f"2v2 rank {p2v2['rank']}")
    # B is the second configured account's game (conftest _FAKE_OWNER_2): Progress reads the main account only (the
    # one with the most games), so 3v3 holds no game here
    assert (p3v3["empty"], p3v3["need"], p3v3["games"]) == (True, 5, 0), f"3v3 {p3v3}"
    # asserted with the shell clauses at the end of the test, so a red progress check never cuts the later cases short

    # the app side: "session <id>" on the existing pipe reaches on_session; the handler shows the window on Session
    assert callable(real_signal), "app.signal_session missing"
    inst = tmp_path / "LocalAppData" / brand.STATE_FOLDER
    pipe = f"{app.PIPE_PREFIX}session-close-{os.getpid()}"
    got = []
    # the signal carries signed_in; on_session(id, signed_in) gets it
    assert app.acquire_or_signal(inst, lambda: None, pipe=pipe, on_session=lambda *a: got.append(a)) == "acquired"
    _keep(kept_state, locals(), "after got inst pipe wl")


def _session_close_parts_5_6(tmp_path, monkeypatch, kept_state):
    real_signal, sid1, inst, pipe, got, w = _take(kept_state, "real_signal sid1 inst pipe got w")
    try:
        for flag in (True, False):
            assert real_signal(sid1, signed_in=flag, dir=inst, pipe=pipe) is True, flag
        end = time.monotonic() + 15
        while len(got) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        assert [(int(a[0]), a[1]) for a in got] == [(sid1, True), (sid1, False)], got
        assert real_signal(sid1, dir=tmp_path / "Nobody", pipe=pipe + "-gone") is False  # no app: no raise
    finally:
        listener = app._instance.pop("listener", None)
        if listener is not None:
            listener.close()
        held = app._instance.pop("lock", None)
        if held is not None:
            lock.release(held)

    FAKE_HWND = 0x5A17  # the fake native window handle FlashWindowEx must get
    class FakeWindow:
        def __init__(self):
            self.calls = []
            self.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: FAKE_HWND), WindowState="Normal",
                                          InvokeRequired=False)

        def show(self):
            self.calls.append(("show",))

        def restore(self):
            self.calls.append(("restore",))

        def focus(self):
            self.calls.append(("focus",))

        def evaluate_js(self, js):
            self.calls.append(("js", js))

    # The session signal never takes the foreground (open_session no longer shows and focuses the window). Seams,
    # binding for the implementer: _App.session_signal(id, signed_in) shows no toast (the Session ready toast is
    # retired, whatever the config's toast key says) and no tray balloon.
    # Then open_session(id): backpostOpenSession, self.show_behind() (native only: one
    # user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE); no window.show()/restore()/focus(), no _foreground()), self.flash():
    # ctypes.WinDLL("user32").FlashWindowEx(byref or pointer to FLASHWINFO) once with hwnd native.Handle,
    # dwFlags FLASHW_TRAY | FLASHW_TIMERNOFG, uCount 0, and _say("app: session shown, flashing") once.
    # signal_session no longer calls AllowSetForegroundWindow. show() (tray "Open") keeps
    # _foreground(). Data: FakeWindow/FakeUser32 below, configs cfg_dir/loud.yaml (toast on), cfg_dir/quiet.yaml.
    import ctypes
    import pytest
    FLASHW_TRAY, FLASHW_TIMERNOFG, SW_SHOWNOACTIVATE = 0x2, 0xC, 4

    # After show_behind + flash, the window comes to the front once per run
    # (session id) when no full-screen app is in front (_App._fullscreen_in_front); the flash stays as the fallback.
    # FakeUser32.grant: SetForegroundWindow takes effect (GetForegroundWindow then answers the hwnd it got).
    # FakeUser32.top: the z-order read (app._on_top) sees the window visible with nothing above it; without it
    # IsWindowVisible answers 0, so the read says "not on top".
    class FakeUser32:
        def __init__(self, grant=False, top=False):
            self.calls, self.grant, self.fg, self.top = [], grant, 0, top

        def __getattr__(self, name):
            calls, me = self.calls, self

            def fn(*args):
                calls.append((name, args))
                if name == "SetForegroundWindow" and me.grant:
                    me.fg = int(getattr(args[0], "value", args[0]) or 0)
                if name == "GetForegroundWindow":
                    return me.fg
                if name == "IsWindowVisible":
                    return 1 if me.top else 0
                return 1 if name in ("FlashWindowEx", "SetWindowPos") else 0
            return fn

    def flash_info(arg):  # (hwnd, dwFlags, uCount) of the FLASHWINFO FlashWindowEx got (byref, pointer or struct)
        info = getattr(arg, "_obj", None) or getattr(arg, "contents", None) or arg
        return (int(getattr(info, "hwnd", 0) or 0), int(getattr(info, "dwFlags", -1)), int(getattr(info, "uCount", -1)))

    cfg_dir = tmp_path / "cfg_dir"
    cfg_dir.mkdir()
    (cfg_dir / "loud.yaml").write_text('player_ids: ["epic:session-owner"]\ntoast: true\n', encoding="utf-8")
    (cfg_dir / "quiet.yaml").write_text('player_ids: ["epic:session-owner"]\ntoast: false\n', encoding="utf-8")
    real_windll = ctypes.WinDLL

    def run_signal(cfg_name, signed_in, fullscreen=True, grant=False, times=1, top=False, rl_up=False):
        """`times` session_signal(sid1, signed_in) on a fresh shell, a full-screen app in front or not, Rocket League
            running or not: (shell, window calls, shell method calls, user32 calls, toasts, log lines)."""
        from backpost import opener
        user32, seen, notes, said = FakeUser32(grant, top), [], [], []
        shell = app._App(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(),
                         app.Api(SimpleNamespace(), w.root / "reports", cfg_dir / cfg_name))
        shell.window = FakeWindow()
        shell.icon = SimpleNamespace(notify=lambda *a: notes.append(("balloon",) + a))
        shell._fullscreen_in_front = lambda: (seen.append(("_fullscreen_in_front",)), fullscreen)[1]
        for name in ("show", "show_behind", "_foreground", "_to_front"):
            real = getattr(shell, name, None)
            if callable(real):
                setattr(shell, name, lambda *a, _n=name, _r=real, **k: (seen.append((_n,)), _r(*a, **k))[1])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ctypes, "WinDLL", lambda n, *a, **k: user32 if str(n).lower().startswith("user32")
                       else real_windll(n, *a, **k))
            mp.setattr(app, "_say", said.append)
            mp.setattr(opener, "rl_up_or_unknown", lambda *a, **k: rl_up)
            for _ in range(times):
                shell.session_signal(sid1, signed_in)
            end = time.monotonic() + 10  # condition poll, 10 s limit: ends as soon as the page call is seen
            while not any(c[0] == "js" for c in shell.window.calls) and time.monotonic() < end:
                time.sleep(0.02)
            assert real_signal(sid1, dir=tmp_path / "Nobody", pipe=pipe + "-gone") is False  # no app
        return shell, shell.window.calls, seen, user32.calls, notes, said

    # No full-screen app in front -> the window comes to the front once per run (a second signal of the same
    # run does not take it again); the flash still runs first (the fallback)
    shell, wcalls, seen, ucalls, notes, said = run_signal("quiet.yaml", True, fullscreen=False, grant=True, times=2)
    assert seen.count(("_to_front",)) == 1 and seen.count(("show_behind",)) == 2, seen
    assert ("show",) not in seen and ("_foreground",) not in seen, seen  # never pywebview's show()
    fronts = [a for n, a in ucalls if n == "SetForegroundWindow"]
    assert len(fronts) == 1 and getattr(fronts[0][0], "value", fronts[0][0]) == FAKE_HWND, ucalls
    assert [n for n, _ in ucalls].index("FlashWindowEx") < [n for n, _ in ucalls].index("SetForegroundWindow")
    # the topmost toggle (HWND_TOPMOST then HWND_NOTOPMOST, no activation) runs before the foreground try
    poses = [(i, a) for i, (n, a) in enumerate(ucalls) if n == "SetWindowPos"]
    assert [getattr(a[1], "value", a[1]) for _, a in poses] == [ctypes.c_void_p(-1).value,
                                                                 ctypes.c_void_p(-2).value], poses  # TOPMOST, NOTOPMOST
    assert all(a[6] == 0x1 | 0x2 | 0x10 for _, a in poses), poses  # SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    assert poses[-1][0] < [n for n, _ in ucalls].index("SetForegroundWindow"), ucalls
    assert said.count("app: session shown, in front") == 1, said
    assert said.count("app: session shown, flashing") == 2, said
    # Windows refuses the foreground, the z-order read finds the window on top -> "on top", no refused line
    shell, wcalls, seen, ucalls, notes, said = run_signal("quiet.yaml", True, fullscreen=False, top=True)
    assert said.count("app: session shown, on top") == 1, said
    assert not [x for x in said if "in front" in x or "front refused" in x], said
    # Windows refuses the foreground and the window is not on top -> the flash is the fallback, logged once
    shell, wcalls, seen, ucalls, notes, said = run_signal("quiet.yaml", True, fullscreen=False, grant=False)
    assert said.count("app: session shown, front refused, flash only") == 1, said
    assert said.count("app: session shown, on top") == 0, said
    assert len([a for n, a in ucalls if n == "FlashWindowEx"]) == 1, ucalls
    # Rocket League still runs (or unknown) -> nothing is raised: no SetWindowPos, no foreground try
    shell, wcalls, seen, ucalls, notes, said = run_signal("quiet.yaml", True, fullscreen=False, grant=True,
                                                          rl_up=True)
    assert said.count("app: session shown, Rocket League running, flash only") == 1, said
    assert not {"SetWindowPos", "SetForegroundWindow"} & {n for n, _ in ucalls}, ucalls
    # banned calls: no thread-input attach, no synthetic input, on any path
    for banned in ("AttachThreadInput", "SendInput", "keybd_event", "mouse_event"):
        assert banned not in {n for n, _ in ucalls}, banned
    # A full-screen app in front: as before (shown behind, flash only, nothing takes the foreground)
    for cfg_name, signed_in in (("loud.yaml", False), ("loud.yaml", True), ("quiet.yaml", True)):
        shell, wcalls, seen, ucalls, notes, said = run_signal(cfg_name, signed_in)
        assert said.count("app: session shown, full-screen app in front, flash only") == 1, said
        assert ("_to_front",) not in seen, seen
        where = (cfg_name, signed_in, wcalls, seen, ucalls)
        assert any(c[0] == "js" and "backpostOpenSession" in c[1] and str(sid1) in c[1] for c in wcalls), where
        assert seen.count(("show_behind",)) == 1 and ("show",) not in seen and ("_foreground",) not in seen, where
        assert not {("show",), ("focus",), ("restore",)} & set(wcalls), where  # pywebview show() activates
        shows = [a for n, a in ucalls if n in ("ShowWindow", "SetWindowPlacement")]
        assert len(shows) == 1 and getattr(shows[0][0], "value", shows[0][0]) == FAKE_HWND, where
        assert shows[0][1] == SW_SHOWNOACTIVATE, where  # shown (and un-minimized) without activation
        flashes = [a for n, a in ucalls if n == "FlashWindowEx"]
        assert len(flashes) == 1 and len(flashes[0]) == 1, where
        assert flash_info(flashes[0][0]) == (FAKE_HWND, FLASHW_TRAY | FLASHW_TIMERNOFG, 0), (
            flash_info(flashes[0][0]), where)
        stolen = {"SetForegroundWindow", "BringWindowToTop", "AllowSetForegroundWindow", "SetWindowPos"} & \
            {n for n, _ in ucalls}
        assert not stolen, (stolen, where)
        assert said.count("app: session shown, flashing") == 1, (said, where)
        assert notes == [], (notes, where)  # no toast and no tray balloon, toast key on or off
    # tray "Open": show() still takes the foreground (an explicit user action)
    user32 = FakeUser32()
    _keep(kept_state, locals(), "said seen text")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ctypes, "WinDLL", lambda n, *a, **k: user32 if str(n).lower().startswith("user32")
                   else real_windll(n, *a, **k))
        app._App.show(shell)
    assert ("_foreground",) in seen and "SetForegroundWindow" in {n for n, _ in user32.calls}, (seen, user32.calls)
    nav = rendered_app_html()  # the shell the bundle draws
    # the band reads Home, Session, Matches, Progress, Setup
    order = [nav.find(f'data-page="{p}"') for p in ("home", "session", "matches", "progress", "setup")]
    assert -1 < order[0] and order == sorted(order), "app.html tab order Home, Session, Matches, Progress, Setup"
    # the pins on the text of app.js (the shell's sources), app.css, MatchCard.tsx, Settings.tsx, Session.tsx and
    # tools/ui_walk.mjs left; what a user sees of them is drawn in the drawn tests of test_session_close_slow.py (the
    # Settings views as tabs, no <details>, the Session board's gone parts and words, no video in the match view)
    # no '>' chevron expanders in the drawn shell
    assert "<details" not in nav and 'class="chev"' not in nav, "app.html: no <details> chevron expander"

    # the fixture session (2 modes, 3 patterns, best) is the row "board-two-modes" of
    # ui/smoke/session.fixtures.json; tools/ui_smoke_pages.mjs renders it in the gate's ui smoke step and its expected
    # texts are read here
    mmr = [{"mode": "2v2", "playlist": "Ranked Doubles", "band": "diamond2", "band_label": "Diamond II", "before": 1010,
            "after": 1030, "change": 20, "wl": ["W", "L", "W"], "sparkline": [1010, 1001, 1030]},
           {"mode": "3v3", "playlist": "Ranked Standard", "band": "plat3", "band_label": "Platinum III", "before": None,
            "after": 888, "change": None, "wl": ["L"], "sparkline": [900, 888]}]  # no proved change
    best = {"metric": "saves", "label": "Saves", "value": "2.3", "median": "1.5", "k": 3, "n": 3}
    card = {"game_id": 7, "result": "Loss", "score": "1-3", "playlist": "Ranked Doubles", "time": "21:00",
            "duration_s": 300, "replay": True, "metrics": [{"label": "Saves", "value": "2", "gap": "on par"}]}
    # no patterns, early_read, ga_total, ga_tagged or cards[].goals_against (the goal analysis left)
    board = {"mmr": mmr, "best": best, "band_strip": [], "cards": [card]}
    sx_spec = json.loads((Path(app.__file__).parents[1] / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))
    sx_states = sx_spec["states"]
    # board_detail is a session detail (ok, id, wins, losses). The "uncoached" state (its first pattern) is the same
    # answer now that the patterns left
    board_detail = dict(board, ok=True, id=9, wins=1, losses=3, matches=4, state="ready")
    for name, want in (("board-two-modes", board_detail), ("board-two-modes-no-best", dict(board_detail, best=None)),
                       ("board-two-modes-uncoached", board_detail),
                       ("board-two-modes-unproved", dict(board_detail, mmr=[mmr[1]]))):
        # the state's api.session answer: the file's named answer ("@two_modes") with the state's `merge` keys laid over
        got = sx_states[name]["set"]["session"]
        got = dict(sx_spec[got[1:]] if isinstance(got, str) else got, **(sx_states[name].get("merge") or {}).get("session", {}))
        got.pop("text", None)  # the engine's sentences (debrief.TEXT) ride along with a session answer

        def bare(d):  # the fixture holds no coach keys and its first replay card carries a stat highlight
            return dict(d, cards=[{k: v for k, v in c.items() if k != "highlights"} for c in d.get("cards") or []])
        assert not set(_GONE_SESSION_KEYS) & set(got) and not any(
                "goals_against" in c for c in got.get("cards") or []), (
            f"session.fixtures.json {name} still carries the goal analysis", sorted(got))
        assert bare(got) == bare(want), f"session.fixtures.json {name} is not the board fixture"
    two_modes_state = sx_states["board-two-modes"]
    out = two_modes_state["expect"]
    flat = out["#s-board"]
    _keep(kept_state, locals(), "board_detail board card flat mmr nav out sx_states two_modes_state")


def _session_close_parts_7_8(tmp_path, monkeypatch, kept_state):
    out, flat, sx_states, two_modes_state, nav = _take(kept_state, "out flat sx_states two_modes_state nav")
    # the board has no rank row (drawn in test_session_close_slow.py).
    # the hero carries the record; the board never repeats it
    assert not re.search(r"\b\d+W \d+L\b", flat), ("the Session board repeats the record", flat)
    # the record is the title (the pattern headline left); the hero's results line does not repeat it
    assert out["#s-title"] == "1W 3L" and "1W 3L" not in out["#s-res"], ("the record shows once", out)
    assert "Fix next session" not in flat, ("Fix next session on the board", flat)
    assert "Hold back-post" not in flat and "Leave the ball" not in flat, "no next-session instructions"
    # the board has no "What worked" list and no "Rank median 1.5. Above it in 3 of 3." line; the Keep card with the
    # caption 'Most often above the median' left, the usual card does its job
    assert "What worked" not in flat and "Most often above" not in flat, (
        "the bottom card 'Most often above the median' is back", flat)
    plain = sx_states["board-two-modes-no-best"]["expect"]
    assert "What worked" not in plain["#s-board"] and "Most often above" not in plain["#s-board"], (
        "no Keep card without best")
    # tonight's games are rows that open the match view (a button with data-game); no
    # marks, no jump button, no captions (drawn in test_session_close_slow.py)
    assert two_modes_state["count"]['#s-matches button[data-game="7"]'] == 1, "tonight's games rows"
    # the row carries the playlist label and the stat highlight
    assert out["#s-matches .sx-game:nth-child(1)"] == "1 21:00 L 1-3 Ranked 2v2 Behind ball 79% +8 vs your usual", out
    # no pattern leads (the record is the title), no 'Not coached' mark
    unc = sx_states["board-two-modes-uncoached"]["expect"]
    assert "Fix next session" not in unc["#s-board"] and unc["#s-title"] == "1W 3L", unc
    assert "Not coached" not in unc["#s-board"], unc

    # the Last session card is the React surface "home-session"; its states are rows of ui/smoke/home.fixtures.json
    # that tools/ui_smoke_home.mjs renders in the gate's ui smoke step: the record once, one chip per playlist with the
    # signed change or "<after> now in <mode>", never an instruction, Open session, and the hint without a session.
    repo = Path(app.__file__).parents[1]
    home_fx = json.loads((repo / "ui" / "smoke" / "home.fixtures.json").read_text(encoding="utf-8"))
    r_txt = home_fx["states"]["session-full"]["expect"]["#home-session-body"]
    assert r_txt.count("4W 2L") == 1 and "Diamond II" in r_txt and "Platinum III" in r_txt, (
        "the card shows the record once and a chip per playlist", r_txt)
    # one chip order, mode, rank, MMR, change ("2v2 Diamond II 1,030 +20"; the MMR in the
    # one number form, thousands grouped); with no start value the chip reads mode, rank, MMR ("3v3 Platinum III 888")
    assert re.search(r"2v2 Diamond II 1,030 \+20\b", r_txt) and re.search(r"3v3 Platinum III 888\b", r_txt) and not re.search(
        r"[−±]|null|undefined|now in", r_txt), ("rank changes in one chip order", r_txt)
    # the card has no "<tag> on k of n goals against." sentence
    assert "Also this session" not in r_txt and "goals against" not in r_txt and "Empty net" not in r_txt, (
        f"the Last session card still names a goals-against pattern: {r_txt!r}")
    assert "Fix next session" not in r_txt and "Hold back-post" not in r_txt and "Not coached" not in r_txt, (
        "no instruction on the card", r_txt)
    assert r_txt.endswith("Open session") and home_fx["states"]["session-full"]["then"]["page"] == "session", (
        "Open session opens the Session page", r_txt)
    assert home_fx["states"]["session-plain"]["expect"]["#home-session-body"].count("4W 2L") == 1, "card without mmr"
    assert home_fx["states"]["session-none"]["expect"]["#home-session-body"] == (
        "Last session Shows up when you close Rocket League."), "the hint without a session"
    # the changes are the hero's chips; #s-title is the record, with or without a proved rank change. A chip with no
    # start value reads in Home's order, mode, rank, MMR ("3v3 Platinum III 888"), never "<after> now in <mode>"
    titles = [out["#s-title"], sx_states["board-two-modes-unproved"]["expect"]["#s-title"]]
    assert titles == ["1W 3L"] * 2, f"#s-title {titles}, want the record '1W 3L' twice"
    unproved = sx_states["board-two-modes-unproved"]["expect"]["#s-res"]
    assert out["#s-res"].endswith("2v2 Diamond II 1,010 to 1,030 +20 3v3 Platinum III 888") and (
        unproved.endswith("matches 3v3 Platinum III 888") and "1W 3L" not in unproved), out["#s-res"]
    assert "now in" not in out["#s-res"] + unproved, ("Home's chip order on Session", out["#s-res"])
    # the pins on the text of session.css, home-latest.css / shell.css (app_window_css), MatchViewParts.tsx,
    # match-view.css and sheet.css (meters, boxes and case, page grid) left. Drawn in
    # test_session_close_slow.py: the sheet meter (4 px square track, 2 px tick), the own-rank triangle, no gradient on
    # the board, no uppercase text and no instruction in a heading, Home's two columns (360 px rail, 32 px gap, 1176 px
    # content, one column under 1180 px with a rule above the rail), Recent matches across the grid, the Session
    # chips' wrap and its empty card, no Home clip row.
    # the Last session card and Recent matches are React surfaces; the drawn shell holds their hosts
    for sid in ("home-session", "home-recent"):
        assert f'data-ui-surface="{sid}"' in nav, f"app.html Home has the {sid} host"
    assert 'id="last-line"' not in nav, "#last-line removed (status caption joins the first row)"
    # at most 30 middle dots in the drawn shell; no em dash and no chevron icon
    mid = re.compile(r"·|&middot;|&#183;|&#xb7;|·", flags=re.I)
    _keep(kept_state, locals(), "mid")
