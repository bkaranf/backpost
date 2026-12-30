"""Watcher replay fetch tests, kept here to hold the test files' size down; they import them, so they are collected
there and not here (no test_ file name). `kept_state` is the importing module's fixture: _take reads its values."""
import importlib.metadata
import inspect
import pytest
import re
import sqlite3
import threading
import time
import types
from collections import Counter
from pathlib import Path
from backpost import app, backfill, brand, config, db, epic, focus, leaks, opener, pipeline, psynet, replay_fetch
from backpost import report, watcher, winjob
from backpost.metrics import METRICS


def _take(s, names):
    return [s.get(n) for n in names.split()]


# Rockpload is retired, so watch start launches nothing and the missing-replay notice has no
# Rockpload lookup; a match end without a replay gets one notice.
def test_missing_replay_notice(tmp_path, monkeypatch, kept_state):
    support, capsys = _take(kept_state, "support capsys")
    import inspect
    import time
    import types
    from backpost import app_engine, live, winjob
    assert not hasattr(watcher, "_rockpload"), "watch start still starts Rockpload (watcher._rockpload)"
    assert "lookup" not in inspect.signature(watcher.ReplayNotice).parameters, "ReplayNotice looks up Rockpload"
    assert winjob.BREAKAWAY_OK == 0x800 and winjob.KILL_ON_JOB_CLOSE == 0x2000

    # the live client's match-end hook: once per online match, never for Free Play (empty MatchGuid)
    ended = []
    client = live.LiveClient([support.RECORDED_OWNER_ID], tmp_path / "live.db")
    client.on_match_end = lambda st: ended.append((st.match_guid, st.playlist_id, st.player_count))
    owner = {"Name": "me", "PrimaryId": f"Epic|{support.DEMO_HEX}|0", "TeamNum": 0}
    players = [owner] + [{"Name": f"p{i}", "PrimaryId": f"Steam|{i}|0", "TeamNum": i % 2} for i in range(1, 4)]

    def update(guid, playlist):
        return {"Event": "UpdateState", "Data": {"MatchGuid": guid, "Players": players, "Game": {
            "Teams": [{"TeamNum": 0, "Score": 1}, {"TeamNum": 1, "Score": 0}], "PlaylistId": playlist,
            "TimeSeconds": 0, "bOvertime": False, "bHasWinner": True}}}
    stream = [update("", 0), {"Event": "BallHit", "Data": {"MatchGuid": ""}},  # Free Play
              update("AAAA", 11), {"Event": "MatchEnded", "Data": {"MatchGuid": "AAAA", "WinnerTeamNum": 0}},
              {"Event": "PodiumStart", "Data": {"MatchGuid": "AAAA"}},
              {"Event": "MatchDestroyed", "Data": {"MatchGuid": "AAAA"}}]
    for t, ev in enumerate(stream):
        client._handle(ev, 100.0 + t)
    assert ended == [("AAAA", 11, 4)]

    clock, said = [1000.0], []
    wall = 1783506135.0
    hhmm = time.strftime("%H:%M", time.localtime(wall))
    base = dict(owner_team=0, abandoned=False, player_count=4, playlist_id=11)
    # Signed out, the fetcher still starts. This replaces NO_SOURCE_LINE and the old rule "a later sign-in takes
    # effect at the next watch start".
    # Seams assumed (binding for the implementer):
    #   watcher._start_replay_fetch(cfg, con, folder, client) starts the ReplayFetcher whether or not signed in
    #     (None only under playback); signed out, the line SIGNED_OUT_START is printed before it returns
    #   the fetcher's first fetch that finds a session after a signed-out one logs "replays: signed in" once
    #     (its log, or print); the fetcher reads epic.session() fresh on every fetch (no restart)
    #   watcher._signal_app calls app_signal.signal_session(session_id, signed_in=<epic.signed_in()>)
    #   app.session_detail carries no "sign_in" progress prompt when signed out
    # Removed (grep): watcher.NO_SOURCE_LINE, watcher._builtin_fetch, watcher.digest_sessions, focus.sessions,
    # focus.session_rows, focus.digest_session, app.SESSION_SIGN_IN_TEXT, app.SESSION_SIGN_IN_LINE.
    import datetime
    from backpost import app, app_signal, config, epic, focus, psynet, replay_fetch
    for mod, name in ((watcher, "NO_SOURCE_LINE"), (watcher, "_builtin_fetch"), (watcher, "digest_sessions"),
                      (focus, "sessions"), (focus, "session_rows"), (focus, "digest_session"),
                      (app, "SESSION_SIGN_IN_TEXT"), (app, "SESSION_SIGN_IN_LINE")):
        assert not hasattr(mod, name), f"{mod.__name__}.{name} still exists"
    # The scan of backpost/ and the shell's sources for the removed names left; the names are gone (above) and
    # the lines a user reads are checked below (no "No replay source" line)

    SIGNED_OUT_START = "replays: fetcher started signed out; sign in in Settings"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    assert epic.tokens_path().is_relative_to(tmp_path), epic.tokens_path()

    def no_epic(*a, **k):
        raise AssertionError("no Epic network call")

    monkeypatch.setattr(epic, "_post", no_epic)

    def tokens_appear():  # the app's Epic sign-in writes epic.tokens (synthetic tokens, never the owner's)
        epic._save({"account_id": "acc-test", "display_name": "TestPlayer", "access_token": "access-test",
                    "expires_at": time.time() + 86400, "refresh_token": "refresh-test",
                    "refresh_expires_at": time.time() + 30 * 86400})

    # The run close reaches backup.run; backup_dir keeps it under tmp_path
    (tmp_path / "config.yaml").write_text(f'player_ids: ["{support.RECORDED_OWNER_ID}"]\nplaylists: [11, 13]\n'
                                          f"data_dir: '{tmp_path / 'data'}'\n"
                                          f"backup_dir: '{tmp_path / 'backup'}'\n", encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    rl = [False]
    monkeypatch.setattr("backpost.opener.rl_running", lambda: rl[0])
    monkeypatch.setattr("backpost.opener.rl_running_strict", lambda: rl[0], raising=False)  # the fetcher's strict probe
    history_calls = []
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(1) or [])
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    sent = []
    monkeypatch.setattr(app_signal, "signal_session",
                        lambda sid, *a, **k: sent.append((int(sid), k.get("signed_in"))) or True, raising=False)

    # Signed out at engine start: the fetcher starts anyway, with one line.
    assert epic.signed_in() is False
    start_con = db.connect(tmp_path / "start.db")
    (tmp_path / "start-demos").mkdir()
    capsys.readouterr()
    started = watcher._start_replay_fetch(cfg, start_con, tmp_path / "start-demos", None)
    try:
        out = capsys.readouterr().out.splitlines()
        assert isinstance(started, replay_fetch.ReplayFetcher), ("no fetcher while signed out", started)
        assert started.thread is not None and started.thread.is_alive()
        assert out.count(SIGNED_OUT_START) == 1, out
    finally:
        if isinstance(started, replay_fetch.ReplayFetcher):
            started.stop()
            started.thread.join(5.0)
    start_con.close()

    # A whole run signed out: no "No replay" line while RL runs, the run row opens at RL
    # start, one SIGN_IN_LINE, the run goes 'ready' with its live-only match, the app signal says signed out.
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    engine_start = focus.stored_local("2026-07-24T13:18:42-04:00").timestamp()  # engine start, signed out
    fclock = [0.0]

    class FakeDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(engine_start + fclock[0], tz)

    monkeypatch.setattr(replay_fetch, "datetime", FakeDateTime)
    from backpost import timeutil  # the one clock name follows the same clock
    monkeypatch.setattr(timeutil, "now_iso", lambda: FakeDateTime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"), raising=False)
    created = [engine_start - 6.0]  # RocketLeague.exe created 6 s before the engine start
    lines, nsaid = [], []
    g = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append, clock=lambda: fclock[0])
    g.in_match, g.rl_running, g.rl_started = (lambda: False), (lambda: rl[0]), (lambda: created[0])
    rl_notice = watcher.ReplayNotice(types.SimpleNamespace(), clock=lambda: fclock[0],
                                     wall=lambda: engine_start + fclock[0], log=nsaid.append,
                                     builtin=True, rl_running=lambda: rl[0], fetcher=g)

    def go(until, notice_too=False):
        while fclock[0] < until:
            fclock[0] += 1.0
            g.tick(fclock[0])
            if notice_too:
                rl_notice.tick(None)

    def local(ts):
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    capsys = kept_state.get("capsys")

    def runs():
        return [tuple(r) for r in con.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id")]

    def advance(times=2):
        for _ in range(times):
            watcher.advance_sessions(cfg, con)
            assert watcher.drain_sessions(timeout=60.0) is True

    rl[0] = True
    go(2.0)
    assert len(runs()) == 1 and runs()[0][3] == "playing", runs()
    sid1 = runs()[0][0]
    assert focus.stored_local(runs()[0][1]).timestamp() == created[0], ("started_at is RL start", runs())
    go(600.0, True)
    db.insert_match(con, "B240A000000000000000000000000001", local(engine_start + fclock[0]), "2v2", 11, 2, 1, 1, "win",
                    "rules")
    con.commit()
    rl_notice.match_ended(types.SimpleNamespace(match_guid="B240A000000000000000000000000001", **base))
    go(fclock[0] + 10 * watcher.BUILTIN_WAIT_S, True)  # RL keeps running long past every wait
    assert nsaid == [], ("nothing in game while signed out", nsaid)
    rl[0] = False
    exit_at = fclock[0]
    go(exit_at + replay_fetch.RL_CLOSE_DEBOUNCE_S + replay_fetch.RL_CHECK_S + 2.0)
    assert lines.count(replay_fetch.SIGN_IN_LINE) == 1 and history_calls == [], (lines, history_calls)
    assert sid1 not in replay_fetch.CLOSING and runs()[0][3] in ("fetching", "analysing") and runs()[0][2], runs()
    assert not any("No replay source" in x for x in lines + nsaid), (lines, nsaid)
    # The close pass is done and still signed out: no per-match "No replay" notice
    assert not g.closing() and rl_notice.tick(None) == [] and nsaid == [], nsaid
    advance()
    assert runs()[0][3] == "ready", ("the signed-out run reaches 'ready'", runs())
    assert sent == [(sid1, False)], ("one app signal carrying signed_in=False", sent)
    assert not hasattr(app, "session_toast"), "the Session ready toast is retired"
    prog = app.session_detail(con, sid1, tmp_path / "reports", cfg)["progress"]
    assert prog is None, ("no Sign in progress prompt when signed out", prog)

    # Sign-in mid-run (tokens appear after the engine started): the next fetch fetches and
    # "replays: signed in" is logged once; no restart.
    sent[:] = []
    rl[0], created[0] = True, engine_start + fclock[0]
    go(fclock[0] + replay_fetch.RL_CHECK_S + 1.0)
    assert len(runs()) == 2 and runs()[1][3] == "playing", runs()
    sid2 = runs()[1][0]
    tokens_appear()
    assert epic.signed_in() is True
    go(fclock[0] + 300.0)
    db.insert_match(con, "B240B000000000000000000000000002", local(engine_start + fclock[0]), "2v2", 11, 1, 2, 0,
                    "loss", "rules")
    con.commit()
    assert history_calls == [], "no fetch while Rocket League runs"
    rl[0] = False
    exit_at = fclock[0]
    go(exit_at + 300.0 + replay_fetch.RL_CHECK_S + 2.0)  # debounce, the close try and its retries
    said = lines + capsys.readouterr().out.splitlines()
    assert history_calls, ("the fetch after the sign-in did not run", lines)
    assert said.count("replays: signed in") == 1 and lines.count(replay_fetch.SIGN_IN_LINE) == 1, said
    assert g.fetch_now() == 0 and len(history_calls) >= 2
    said += capsys.readouterr().out.splitlines()
    assert said.count("replays: signed in") == 1, ("once per sign-in", said)
    assert sid2 not in replay_fetch.CLOSING, replay_fetch.CLOSING
    advance()
    assert runs()[1][3] == "ready" and sent == [(sid2, True)], (runs(), sent)
    prog = app.session_detail(con, sid2, tmp_path / "reports", cfg)["progress"]
    assert not (prog or {}).get("sign_in"), prog
    con.close()
    # The built-in fetch only runs once RL is closed, so a due match past its 120 s wait while RL runs prints
    # nothing (no "downloads when you close")
    assert watcher.BUILTIN_WAIT_S == 120.0
    rl, bsaid = [True], []
    built = watcher.ReplayNotice(types.SimpleNamespace(), clock=lambda: clock[0], wall=lambda: wall,
                                 log=bsaid.append,
                                 builtin=True, rl_running=lambda: rl[0])
    built.match_ended(types.SimpleNamespace(match_guid="RL01", **base))
    clock[0] += 119
    assert built.tick(None) == [] and bsaid == []  # before 120 s: nothing
    clock[0] += 1
    assert built.tick(None) == [] and bsaid == []  # past the wait, RL running: nothing
    clock[0] += 10 * watcher.BUILTIN_WAIT_S
    assert built.tick(None) == [] and bsaid == []
    assert not any("downloads when you close" in x for x in bsaid)
    rl[0] = False
    built.tick(None)
    assert bsaid == []  # settled while RL ran: no notice after RL closes either
    built.match_ended(types.SimpleNamespace(match_guid="RL02", **base))  # RL closed: today's line
    clock[0] += 120
    bline = (f"No replay for the match that ended at {hhmm} - the built-in replay fetch did not get it "
             f"(Settings > Replay download)")
    assert built.tick(None) == [bline] and bsaid == [bline], bsaid
    early = clock[0]  # a replay first seen before the match ended is not its replay
    clock[0] += 5
    built.match_ended(types.SimpleNamespace(match_guid="BBBB", **base))
    clock[0] += 91
    arrived = clock[0]  # the replay lands: no notice, even long after the wait
    assert built.tick(early) == []
    clock[0] += 2 * watcher.BUILTIN_WAIT_S
    assert built.tick(arrived) == [] and bsaid == [bline]
    for i, kw in enumerate((dict(playlist_id=6), dict(playlist_id=8), dict(playlist_id=9), dict(owner_team=None),
                            dict(player_count=1), dict(abandoned=True))):  # private, offline, training, ...
        built.match_ended(types.SimpleNamespace(match_guid=f"X{i}", **{**base, **kw}))
    built.match_ended(types.SimpleNamespace(match_guid=None, **base))
    clock[0] += 2 * watcher.BUILTIN_WAIT_S
    assert built.tick(arrived) == [] and bsaid == [bline], ("no second notice", bsaid)
    folder = tmp_path / "demos"
    folder.mkdir()
    w = watcher.Watcher(folder, set())
    w.poll_once(50.0)
    assert w.last_arrival is None
    (folder / "new.replay").write_bytes(b"x" * 10)
    w.poll_once(60.0)
    assert w.last_arrival == 60.0


def test_watch_start_order(tmp_path, monkeypatch, kept_state):
    support = kept_state.get("support")
    import threading
    folder = tmp_path / "demos"
    folder.mkdir()

    def setup(mp, events):
        def rec(name):
            return lambda *a, **k: events.append((name,)) or (0, 0, 0)
        mp.setattr(backfill, "backfill_game_keys", rec("keys"), raising=False)
        mp.setattr(report, "migrate_report_names", rec("migrate"), raising=False)
        mp.setattr("backpost.fsutil.sweep_temps",
                   lambda dirs, **k: events.append(("sweep", [Path(d) for d in dirs])))
        mp.setattr(watcher, "resume_parsed", rec("resume_parsed"))
        # The repair starts on its own thread, after resume_parsed
        mp.setattr(watcher, "repair_unreported",
                   lambda cfg_, con_, log=print: events.append(("repair", threading.current_thread().name)) or [])
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup)
    names = [e[0] for e in events]
    assert names[0] == "live", names
    # migrate_report_names goes with the HTML report, so watch start runs keys and sweep before resume_parsed, no
    # migrate (the clip reconcile left with the clips)
    assert "migrate" not in names, f"watch start still runs migrate_report_names {names}"
    assert sorted(names[1:3]) == ["keys", "sweep"], names
    sweep_event = next(e for e in events if e[0] == "sweep")
    assert sweep_event[1] == [Path("reports"), Path("reports") / "debrief"], sweep_event
    assert names[3] == "resume_parsed", names
    assert ("repair", "backpost-repair") in events, events
    assert names.index("repair") > names.index("resume_parsed"), names


# Synthetic with a known outcome: a 3-game DB of an older version, the run (newest match first) interrupted
# while the oldest game is computed -> the other two are committed; the next start does only the oldest, then writes
# the meta key and runs leaks.recompute once, after the loop.
def test_recompute_commits_per_game(tmp_path, monkeypatch, kept_state):
    support, capsys = _take(kept_state, "support capsys")
    import sqlite3
    import pytest
    from backpost import leaks, stats_store
    from backpost.metrics import METRICS
    new_version = "backpost-metrics 3; subtr-actor-py 9.9.9"
    monkeypatch.setattr(stats_store, "replay_version", lambda: new_version)
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    for i in range(3):
        replay_file = tmp_path / f"g{i}.replay"
        replay_file.write_bytes(b"x" * 10)
        support._add_game(con, f"2026-09-0{i + 1} 10-00-00", path=str(replay_file))
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (backfill.METRICS_VERSION_KEY, "2"))
    con.commit()
    computed, recomputed, stop = [], [], [True]

    def compute(frames, player_id):
        computed.append(Path(frames["path"]).name)
        if stop[0] and len(computed) == 3:
            raise KeyboardInterrupt  # the owner closes the app during the last game
        return {m: 2.0 for m in METRICS}
    monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
    support.stand_in_frames(monkeypatch)
    monkeypatch.setattr(backfill, "compute_for", compute)
    monkeypatch.setattr(leaks, "recompute", lambda con, benches: recomputed.append(1))
    with pytest.raises(KeyboardInterrupt):
        backfill.recompute_metrics(con, {})
    con.close()
    cols = ", ".join(METRICS)
    check = sqlite3.connect(path)
    try:
        assert [set(r) for r in check.execute(f"SELECT {cols} FROM games ORDER BY id")] == [
            {1.0}, {2.0}, {2.0}]  # the two newer games kept, the oldest untouched
        assert check.execute("SELECT value FROM meta WHERE key = ?",
                             (backfill.METRICS_VERSION_KEY,)).fetchone()[0] == "2"
    finally:
        check.close()
    assert recomputed == []
    con = db.connect(path)
    computed.clear()
    stop[0] = False
    capsys.readouterr()
    backfill.recompute_metrics(con, {})
    assert computed == ["g0.replay"], computed  # games already done are skipped
    assert [set(r) for r in con.execute(f"SELECT {cols} FROM games ORDER BY id")] == [{2.0}] * 3
    assert con.execute("SELECT value FROM meta WHERE key = ?",
                       (backfill.METRICS_VERSION_KEY,)).fetchone()[0] == new_version
    assert recomputed == [1]
    assert f"read 1 stored games again ({new_version})" in capsys.readouterr().out
    assert backfill.recompute_metrics(con, {}) is None and recomputed == [1]
    con.close()


# Meta stores the subtr_actor version; when it changes at watch start, 'skipped' rows with
# reason parse_error* whose file still exists are deleted (one log line) and go through the startup queue.
# Assumed: the meta value is importlib.metadata.version("subtr-actor-py") (the installed parser's version).
def test_reader_update_requeues_unreadable_replays(tmp_path, monkeypatch, kept_state):
    support, capsys = _take(kept_state, "support capsys")
    import importlib.metadata
    import sqlite3
    version = importlib.metadata.version("subtr-actor-py")
    folder = tmp_path / "demos"
    folder.mkdir()
    path = tmp_path / brand.DB_NAME
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # first start: stores the version
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT COUNT(*) FROM meta WHERE value = ?", (version,)).fetchone()[0] == 1
    raw.close()
    bad, short, gone = folder / "bad.replay", folder / "short.replay", folder / "gone.replay"
    bad.write_bytes(b"x" * 10)
    short.write_bytes(b"x" * 10)
    con = db.connect(path)
    db.mark_replay(con, bad, "skipped", f"parse_error: parser could not read {bad} (game patch?): ValueError: x")
    db.mark_replay(con, gone, "skipped", "parse_error: parser could not read it (game patch?): ValueError: y")
    db.mark_replay(con, short, "skipped", "too short: 80s < 90s")
    con.commit()
    con.close()

    def rows():
        c = sqlite3.connect(path)
        try:
            return sorted(Path(p).name for p, in c.execute("SELECT path FROM replays"))
        finally:
            c.close()
    capsys.readouterr()
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # same version
    out = capsys.readouterr().out
    assert [e[1] for e in events if e[0] == "process"] == [], events
    assert rows() == ["bad.replay", "gone.replay", "short.replay"]
    assert not [line for line in out.splitlines() if "parse" in line.lower()], out
    raw = sqlite3.connect(path)
    assert raw.execute("UPDATE meta SET value = '0.0.0-old' WHERE value = ?", (version,)).rowcount == 1
    raw.commit()
    raw.close()
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None)  # the parser changed
    out = capsys.readouterr().out
    assert [e[1:3] for e in events if e[0] == "process"] == [("bad.replay", False)], events  # historical path
    assert rows() == ["gone.replay", "short.replay"]  # the missing file and the other reason stay
    assert len([line for line in out.splitlines() if "parse" in line.lower()]) == 1, out
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT COUNT(*) FROM meta WHERE value = ?", (version,)).fetchone()[0] == 1
    raw.close()


def test_watch_start_repairs_index_after_completed_migration(tmp_path, monkeypatch, kept_state):
    support = kept_state.get("support")

    monkeypatch.chdir(tmp_path)
    con = db.connect(tmp_path / brand.DB_NAME)
    g1 = support._add_game(con, "2026-10-05 18-00-00", 2, 0, 1, path="g1.replay")
    g2 = support._add_game(con, "2026-09-01 10-00-00", 3, 3, 1, path="g2.replay")
    reports = tmp_path / "reports"
    reports.mkdir()
    # The HTML report and migrate_report_names go; old report files named '* g<id>.html' are left as they are
    assert not hasattr(report, "migrate_report_names"), "report.migrate_report_names still defined"
    con.close()
    # An index.html left by an older build is removed once at watch start, before the first poll.
    (reports / "index.html").write_text("stale", encoding="utf-8")
    folder = tmp_path / "demos"
    folder.mkdir()
    seen = []

    def setup(mp, events):
        real_poll = watcher.Watcher.poll_once

        def poll(self, now):
            seen.append((reports / "index.html").exists())
            return real_poll(self, now)
        mp.setattr(watcher.Watcher, "poll_once", poll)
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup)
    assert seen and not any(seen), f"reports/index.html still there at poll time {seen}"
    assert not (reports / "index.html").exists(), "watch start left reports/index.html"


def test_queued_historical_file_rechecked_before_processing(tmp_path, monkeypatch, kept_state):
    support = kept_state.get("support")
    folder = tmp_path / "demos"
    folder.mkdir()
    (folder / "locked.replay").write_bytes(b"x" * 10)
    calls = []

    def setup(mp, events):
        def can_open(path):
            calls.append(Path(path).name)
            return len(calls) != 2  # the exclusive-open check right before processing finds it locked
        mp.setattr(watcher, "can_open_exclusive", can_open)
    events = support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup)
    assert len(calls) >= 3, calls
    assert [e[1] for e in events if e[0] == "process"] == ["locked.replay"]  # back to pending, then once


def fake_download(body_fn):
    """Wrap a fake `(url) -> bytes` into replay_fetch._get's streaming contract `(url, dest, **kw) -> 'saved'`."""
    def _fake(url, dest, *, batch_stop=None, on_progress=None, **_kw):
        data = body_fn(url)
        if batch_stop is not None and batch_stop.is_set():
            return "abandoned"
        dest.write(data)
        dest.flush()
        if on_progress is not None:
            on_progress()
        return "saved"
    return _fake


# The replay fetch never signs in on an unknown Rocket League state. Offline fakes only: epic.session,
# psynet.match_history and psynet.version are stubs, every other way out raises.
def _offline_fetcher(tmp_path, monkeypatch):
    import socket
    from backpost import playback

    def no_network(*a, **k):
        raise AssertionError("this test must stay offline")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(replay_fetch, "_get", no_network)
    monkeypatch.setattr(psynet, "rlapi_build", no_network)
    monkeypatch.setattr(psynet, "auth_player", no_network)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("build", "fs"))  # a known build: no rlapi lookup
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    calls = {"session": 0, "history": 0}

    def fake_session(*a, **k):
        calls["session"] += 1
        return {"account_id": "abc", "access_token": "tok", "display_name": "me"}

    def fake_history(*a, **k):
        calls["history"] += 1
        return []
    monkeypatch.setattr(replay_fetch.epic, "session", fake_session)
    monkeypatch.setattr(psynet, "match_history", fake_history)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    cfg = type("Cfg", (), {"player_id": "Epic:abc", "player_ids": ["Epic:abc"],
                           "data_dir": str(tmp_path / "fetch-data")})()
    con = db.connect(tmp_path / brand.DB_NAME)
    lines = []
    f = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append)
    f.in_match = lambda: False
    return f, calls, lines, con


# The process list could not be read (opener._processes gives []), no injected probe,
# playback off -> the state is unknown, so no Epic session read and no PsyNet call.
def test_failed_snapshot_blocks_the_fetch(tmp_path, monkeypatch, capsys):
    f, calls, lines, con = _offline_fetcher(tmp_path, monkeypatch)
    try:
        assert f.rl_running is None, "this case needs the fetcher's default probe"
        # control: a readable process list without Rocket League lets the same fetcher reach the sign-in
        monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
        assert f.fetch_now() == 0 and calls == {"session": 1, "history": 1}, (calls, lines)
        assert replay_fetch.RL_RUNNING_LINE not in lines, lines
        calls.update(session=0, history=0)
        lines.clear()
        capsys.readouterr()
        monkeypatch.setattr(opener, "_processes", lambda: [])
        assert f.fetch_now() == 0
        assert calls == {"session": 0, "history": 0}, ("a failed snapshot read as 'not running'", calls)
        assert lines == [replay_fetch.RL_RUNNING_LINE], lines
        assert f.last_error == "rocket league running", f.last_error
        assert "Rocket League running check" in capsys.readouterr().out, "the probe error is not reported"
    finally:
        con.close()


def _second_check(tmp_path, monkeypatch, capsys, second):
    f, calls, lines, con = _offline_fetcher(tmp_path, monkeypatch)
    try:
        asked = []

        def probe():
            asked.append(calls["session"])  # how many Epic session reads came before this question
            if len(asked) == 1:
                return False
            return second()
        f.rl_running = probe
        capsys.readouterr()
        assert f.fetch_now() == 0
        assert calls["history"] == 0, ("PsyNet sign-in while Rocket League may run", calls, asked)
        # the first question comes before the Epic session read, the second one after it (right before the sign-in)
        assert asked == [0, 1] and calls["session"] == 1, (asked, calls)
        assert f.last_error == "rocket league running", f.last_error
        assert lines == [replay_fetch.RL_RUNNING_LINE], lines
        return capsys.readouterr().out
    finally:
        con.close()


# "Not running" at fetch_now(), "running" right before the sign-in (Rocket League started
# during the token refresh) -> no PsyNet call.
def test_running_at_the_second_check_blocks_the_sign_in(tmp_path, monkeypatch, capsys):
    out = _second_check(tmp_path, monkeypatch, capsys, lambda: True)
    assert "Rocket League running check" not in out, ("a plain 'running' answer is no warning", out)


# The probe raises at the second check -> unknown counts as running, and the
# error is reported through warn("replays", exc, "Rocket League running check").
def test_probe_error_at_the_second_check_blocks_the_sign_in(tmp_path, monkeypatch, capsys):
    def broken():
        raise OSError("game process inventory unavailable")
    out = _second_check(tmp_path, monkeypatch, capsys, broken)
    assert "replays: warning Rocket League running check: OSError: game process inventory unavailable" in out, out


# watcher.py gives the fetcher the strict probe; client.connected stays the first operand. The fetcher's thread
# never starts here (start is stubbed). The rank refresher left (the engine starts no rank worker), so the fetcher
# is the one probe left to check.
def test_watcher_gives_the_fetcher_the_strict_probe(tmp_path, monkeypatch, capsys):
    from backpost import playback
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "start", lambda self: self)
    cfg = type("Cfg", (), {"player_id": "Epic:abc", "player_ids": ["Epic:abc"],
                           "data_dir": str(tmp_path / "data")})()
    (tmp_path / "demos").mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        client = types.SimpleNamespace(connected=False)
        fetcher = watcher._start_replay_fetch(cfg, con, tmp_path / "demos", client)
        assert isinstance(fetcher, replay_fetch.ReplayFetcher), (fetcher, capsys.readouterr().out)
        assert not hasattr(watcher, "_start_rank_refresh"), "the engine still starts a rank worker"
        probes = {"fetcher": fetcher.rl_running}
        for name, probe in probes.items():
            assert callable(probe), name
            monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
            assert probe() is False, name
            monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (900, 4, "rocketleague.exe")])
            assert probe() is True, name
            monkeypatch.setattr(opener, "_processes", lambda: [])  # the snapshot failed
            client.connected = True
            assert probe() is True, f"{name}: client.connected is no longer the first operand"
            client.connected = False
            try:
                answer = probe()
            except OSError as exc:
                assert str(exc) == "game process inventory unavailable", exc
            else:
                raise AssertionError(f"the {name}'s probe reads a failed snapshot as {answer!r}")
    finally:
        con.close()
