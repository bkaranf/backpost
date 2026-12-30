"""Tests of the session replay fetch, session ready and sign-in."""
import datetime
import types
import threading
import time
import pytest
from backpost import psynet as _psynet_module


# --- session fetch ---
# A run of seven ranked matches in one Rocket League run: the close fetch at the Rocket League exit gets six replays
# (`replays: fetched 6`); the last match's replay is published late and comes with the close retry
# (`replays: fetched 1`). The six are parsed while the close retry waits for the seventh.
#
# The real ReplayFetcher, ReplayNotice, watcher.advance_sessions and app.session_detail run on a fake clock with a fake
# PsyNet history (6 entries first, then 7) and a fake download; no network, no Epic call (synthetic tokens), no Rocket
# League. The replay parse is simulated: each fetched replay becomes a games row joined to its ledger match the way the
# pipeline stores it (db.insert_game + db.link_match), the six newest first (match 6 first), then the late seventh.
# Made-up matches: (MatchGUID, match end UTC, playlist, own, opp, games.played_at: the replay header time in UTC)
MATCHES = [
    ("AA000000000000000000000000000001", "10:24:01", 11, 4, 2, "2026-08-10 10-24-07"),
    ("AA000000000000000000000000000002", "10:31:14", 11, 1, 3, "2026-08-10 10-31-14"),
    ("AA000000000000000000000000000003", "10:41:02", 11, 0, 2, "2026-08-10 10-41-13"),
    ("AA000000000000000000000000000004", "10:47:07", 11, 3, 2, "2026-08-10 10-47-07"),
    ("AA000000000000000000000000000005", "10:57:34", 11, 1, 4, "2026-08-10 10-57-38"),
    ("AA000000000000000000000000000006", "11:05:10", 11, 2, 3, "2026-08-10 11-05-10"),
    ("AA000000000000000000000000000007", "11:14:04", 13, 2, 0, "2026-08-10 11-14-04"),
]
PARSE_ORDER = [5, 4, 3, 2, 1, 0, 6]  # the six newest first (11-05-10 ... 10-24-07), then the late 11-14-04
DAY = "2026-08-10T{}+00:00"
ENGINE_START = "10:15:08"  # the engine start of the session
RL_START = "10:15:45"  # RocketLeague.exe start; the run is back-dated to it
CONNECTED = "10:16:09"  # live: connected
EXIT = "11:14:30"  # the Stats API drops; RocketLeague.exe is gone one second later


def _epoch(hms):
    return datetime.datetime.fromisoformat(DAY.format(hms)).timestamp()


def test_seven_matches_fetch_six_then_the_late_one(tmp_path, monkeypatch, capsys, support):
    from backpost import (app, app_signal, brand, config, db, epic, focus, matches, opener, psynet, replay_fetch, timeutil,
                          watcher)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)

    def no_network(*a, **k):
        raise AssertionError("no Epic or PsyNet network call")

    monkeypatch.setattr(epic, "_post", no_network)
    epic._save({"account_id": "acc-session", "display_name": "TestPlayer", "access_token": "a-session",
                "expires_at": 4102444800, "refresh_token": "r-session", "refresh_expires_at": 4102444800})
    assert epic.tokens_path().is_relative_to(tmp_path) and epic.signed_in() is True
    (tmp_path / "config.yaml").write_text(f'player_ids: ["{support.RECORDED_OWNER_ID}"]\nplaylists: [11, 13]\n'
                                          f"data_dir: '{tmp_path / 'data'}'\n"
                                          f"backup_dir: '{tmp_path / 'backup'}'\n", encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    rl = [False]
    monkeypatch.setattr(opener, "rl_running", lambda: rl[0])
    monkeypatch.setattr(opener, "rl_running_strict", lambda: rl[0], raising=False)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda: rl[0])

    published = [6]  # PsyNet lists the newest match only from the second history read on
    history_calls, downloads = [], []

    def history(*a, **k):
        history_calls.append(published[0])
        listed = MATCHES[:published[0]]
        return [{"guid": g, "replay_url": f"https://replays.invalid/{g}", "start": _epoch(end) - 300}
                for g, end, *_ in reversed(listed)]  # newest first

    def get(url):
        downloads.append(url.rsplit("/", 1)[-1])
        return b"replay " + url.encode()

    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(psynet, "match_history", history)
    monkeypatch.setattr(replay_fetch, "_get", fake_download(get))
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    signals = []
    monkeypatch.setattr(app_signal, "signal_session",
                        lambda sid, *a, **k: signals.append((int(sid), clock[0])) or True, raising=False)

    t0 = _epoch(ENGINE_START)
    clock = [0.0]

    class FakeDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(t0 + clock[0], tz)

    monkeypatch.setattr(replay_fetch, "datetime", FakeDateTime)
    monkeypatch.setattr(timeutil, "now_iso", lambda: FakeDateTime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"), raising=False)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines, notices = [], []
    fetcher = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append, clock=lambda: clock[0])
    rl_start = _epoch(RL_START)  # session: run back-dated to RL start
    fetcher.in_match, fetcher.rl_running, fetcher.rl_started = (lambda: False), (lambda: rl[0]), (lambda: rl_start)
    notice = watcher.ReplayNotice(types.SimpleNamespace(), clock=lambda: clock[0], wall=lambda: t0 + clock[0],
                                  log=notices.append, builtin=True, rl_running=lambda: rl[0], fetcher=fetcher)

    def go(until):
        while clock[0] < until:
            clock[0] += 1.0
            fetcher.tick(clock[0])
            notice.tick(None)

    def at(hms):
        return _epoch(hms) - t0

    def runs():
        return [tuple(r) for r in con.execute("SELECT id, state, app_opened_at FROM rl_sessions ORDER BY id")]

    def local(ts):
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

    rl[0] = True
    go(at(CONNECTED))  # live: connected
    assert len(runs()) == 1 and runs()[0][1] == "playing", runs()
    sid = runs()[0][0]
    for guid, end, playlist, own, opp, _header in MATCHES:
        go(at(end))
        won = int(own > opp)
        db.insert_match(con, guid, local(t0 + clock[0]), "3v3" if playlist == 13 else "2v2", playlist, own, opp, won,
                        "win" if won else "loss", "rules")
        con.commit()
        notice.match_ended(types.SimpleNamespace(match_guid=guid, owner_team=0, abandoned=False,
                                                 player_count=6 if playlist == 13 else 4, playlist_id=playlist))
    assert history_calls == [], "no sign-in while Rocket League runs"
    rl[0] = False  # live: disconnected
    exit_at = clock[0]

    # the close fetch: 6 replays; the run stays 'fetching' (its close is retried for the missing one)
    go(exit_at + replay_fetch.RL_CLOSE_DEBOUNCE_S + replay_fetch.RL_CHECK_S + 2.0)
    assert lines == ["replays: fetched 6"], lines
    assert sorted(downloads) == sorted(g for g, *_ in MATCHES[:6]), downloads
    assert sid in replay_fetch.CLOSING and runs()[0][1] == "fetching" and fetcher.closing(), runs()
    assert notices == [], ("no 'No replay' notice while the close fetch still runs", notices)

    # match 6 is parsed first: the engine signals the app at once (the app logs "app: session shown, ...")
    from backpost.metrics import METRICS
    game_ids = {}

    def parse(index):
        guid, _end, playlist, own, opp, header = MATCHES[index]
        row = {m: 1.0 for m in METRICS}
        row.update(path=str(demos / f"{guid}.replay"), player_id=support.RECORDED_OWNER_ID, played_at=header,
                   playlist_id=playlist, team_size=3 if playlist == 13 else 2, duration_s=300.0, won=int(own > opp),
                   own_score=own, opp_score=opp, active_seconds=290.0)
        gid = db.insert_game(con, row)
        db.mark_replay(con, row["path"], "game", game_id=gid)
        db.link_match(con, guid, gid, playlist)
        con.commit()
        game_ids[guid] = gid

    watcher.advance_sessions(cfg, con)  # a watch poll before any game is parsed
    assert watcher.drain_sessions(timeout=30.0) is True
    signals_before_games = list(signals)
    detail_no_game = app.session_detail(con, sid, tmp_path / "reports", cfg)
    parse(PARSE_ORDER[0])
    watcher.advance_sessions(cfg, con)
    assert watcher.drain_sessions(timeout=30.0) is True
    first_signal = list(signals)
    detail = app.session_detail(con, sid, tmp_path / "reports", cfg)
    state_after_first = runs()[0][1]

    # the close retry: the late replay is listed now
    published[0] = 7
    go(exit_at + replay_fetch.RL_CLOSE_DEBOUNCE_S + max(replay_fetch.CLOSE_RETRY_AT_S) + 10.0)
    assert lines == ["replays: fetched 6", "replays: fetched 1"], lines
    assert downloads[-1] == MATCHES[6][0] and len(downloads) == 7 and len(set(downloads)) == 7, downloads
    assert not [x for x in lines if "not published" in x or "gave up" in x], lines
    assert sid not in replay_fetch.CLOSING and runs()[0][1] == "analysing", runs()
    for index in PARSE_ORDER[1:]:
        parse(index)
        go(clock[0] + 2.0)
    for _ in range(3):
        watcher.advance_sessions(cfg, con)
        assert watcher.drain_sessions(timeout=60.0) is True
    go(clock[0] + 10 * watcher.BUILTIN_WAIT_S)
    assert notices == [] and not [x for x in capsys.readouterr().out.splitlines() if x.startswith("No replay")], notices

    # all seven matches joined to their games, seven fetched replays on disk, the run 'ready'
    linked = dict(con.execute("SELECT match_guid, game_id FROM matches"))
    assert linked == game_ids and len(linked) == 7, linked
    assert sorted(p.name for p in demos.glob("*.replay")) == sorted(f"{g}.replay" for g, *_ in MATCHES)
    assert con.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 7
    assert runs()[0][1] == "ready", runs()
    assert len(focus.run_games(con, *con.execute("SELECT started_at, ended_at FROM rl_sessions").fetchone())) == 7

    # Sequence 6, pinned (today's behaviour): the app is signalled once, at the first watch poll after
    # the run went 'fetching' (Rocket League closed, close fetch owed), even before any game is parsed (the live-only
    # ledger matches count); never again. With 1 of 7 games the run is still 'fetching'; the page says "Downloading
    # replays" and shows the other six as live-only cards with the downloading note.
    assert signals_before_games == [(sid, signals_before_games[0][1])], signals_before_games
    assert detail_no_game["state"] == "fetching" and len(detail_no_game["cards"]) == 7, detail_no_game["state"]
    assert {c["note"] for c in detail_no_game["cards"]} == {matches.LIVE_NOTE}, detail_no_game["cards"]
    assert state_after_first == "fetching", state_after_first
    assert first_signal == signals_before_games and signals == first_signal, (first_signal, signals)
    assert detail["ok"] and detail["state"] == "fetching", detail.get("state")
    assert detail["progress"] == {"text": brand.REPLAYS_DOWNLOADING, "done": 1, "total": 7}, detail["progress"]
    cards = detail["cards"]
    assert len(cards) == 7, cards
    replayed = [c for c in cards if c["replay"]]
    waiting = [c for c in cards if not c["replay"]]
    assert [c["game_id"] for c in replayed] == [game_ids[MATCHES[PARSE_ORDER[0]][0]]], replayed
    assert len(waiting) == 6 and {c["note"] for c in waiting} == {matches.LIVE_NOTE}, waiting
    assert (detail["wins"], detail["losses"]) == (3, 4), (detail["wins"], detail["losses"])
    con.close()


# --- session ready ---
# the session is ready sooner after Rocket League closes.
#
# Before the fix: the first close fetch waited out a 15 s debounce plus the 5 s RL check after `live: disconnected`,
# then parsed the six fetched replays while the newest match waited for the +50 s close retry. The app logged
# `app: session ready, ...` when it opened the page (the first game parsed), not when the run was ready.
#
# The real ReplayFetcher, watcher.advance_sessions and app.session_detail run on a simulated clock with the matches
# above, a fake PsyNet history and fake downloads (no network, no Epic call, no Rocket League). PsyNet lists the
# newest match only from 55 s after the exit on.
PUBLISHED_AT = "11:15:25"  # EXIT + 55 s: the newest match is in PsyNet's history from here on
PARSE_S = 1.6  # one replay parse on the watch thread, one after the other


def _world(tmp_path, monkeypatch, support):
    from backpost import app_signal, config, epic, opener, psynet, replay_fetch, timeutil
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)

    def no_network(*a, **k):
        raise AssertionError("no Epic or PsyNet network call")

    monkeypatch.setattr(epic, "_post", no_network)
    epic._save({"account_id": "acc-ready", "display_name": "TestPlayer", "access_token": "a-ready",
                "expires_at": 4102444800, "refresh_token": "r-ready", "refresh_expires_at": 4102444800})
    (tmp_path / "config.yaml").write_text(f'player_ids: ["{support.RECORDED_OWNER_ID}"]\nplaylists: [11, 13]\n'
                                          f"data_dir: '{tmp_path / 'data'}'\n"
                                          f"backup_dir: '{tmp_path / 'backup'}'\n", encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    w = types.SimpleNamespace(cfg=cfg, rl=[False], live=[False], clock=[0.0], history=[], downloads=[], signals=[])
    monkeypatch.setattr(opener, "rl_running", lambda: w.rl[0])
    monkeypatch.setattr(opener, "rl_running_strict", lambda: w.rl[0], raising=False)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda: w.rl[0])
    w.t0 = _epoch(ENGINE_START)

    def at(hms):
        return _epoch(hms) - w.t0
    w.at = at

    def history(*a, **k):
        assert not w.rl[0], "a PsyNet sign-in while Rocket League runs"
        n = 7 if w.clock[0] >= at(PUBLISHED_AT) else 6
        w.history.append((w.clock[0], n))
        return [{"guid": g, "replay_url": f"https://replays.invalid/{g}", "start": _epoch(end) - 300}
                for g, end, *_ in reversed(MATCHES[:n])]  # newest first

    def get(url):
        w.downloads.append((url.rsplit("/", 1)[-1], w.clock[0]))
        return b"replay " + url.encode()

    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(psynet, "match_history", history)
    monkeypatch.setattr(replay_fetch, "_get", fake_download(get))
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    monkeypatch.setattr(app_signal, "signal_session",
                        lambda sid, *a, **k: w.signals.append((int(sid), w.clock[0])) or True, raising=False)

    class FakeDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(w.t0 + w.clock[0], tz)

    monkeypatch.setattr(replay_fetch, "datetime", FakeDateTime)
    monkeypatch.setattr(timeutil, "now_iso", lambda: FakeDateTime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"), raising=False)
    return w


def test_session_six_ready_soon_and_the_newest_soon_after_psynet_lists_it(tmp_path, monkeypatch, capsys,
                                                                          support):
    from backpost import app, db, focus, matches, replay_fetch, watcher
    from backpost.metrics import METRICS
    w = _world(tmp_path, monkeypatch, support)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    fetcher = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    rl_checks = []

    def rl_running():
        rl_checks.append(w.clock[0])
        return w.rl[0]
    fetcher.in_match, fetcher.rl_running = (lambda: False), rl_running
    fetcher.rl_started, fetcher.live_up = (lambda: _epoch(RL_START)), (lambda: w.live[0])

    def go(until):
        while w.clock[0] < until:
            w.clock[0] += 1.0
            fetcher.tick(w.clock[0])

    def runs():
        return [tuple(r) for r in con.execute("SELECT id, state FROM rl_sessions ORDER BY id")]

    w.rl[0] = True
    go(w.at(CONNECTED))
    w.live[0] = True  # live: connected
    go(w.at(CONNECTED) + 1.0)
    sid = runs()[0][0]
    for guid, end, playlist, own, opp, _header in MATCHES:
        go(w.at(end))
        won = int(own > opp)
        db.insert_match(con, guid, datetime.datetime.fromtimestamp(w.t0 + w.clock[0]).strftime("%Y-%m-%d %H:%M:%S"),
                        "3v3" if playlist == 13 else "2v2", playlist, own, opp, won, "win" if won else "loss", "rules")
        con.commit()
    assert w.history == [], "no sign-in while Rocket League runs"
    checks_while_playing = len(rl_checks)

    # the Stats API drops; RocketLeague.exe is gone one second later
    exit_at = w.at(EXIT)
    go(exit_at)
    w.live[0] = False
    go(exit_at + 1.0)
    w.rl[0] = False
    go(exit_at + 1.0 + replay_fetch.RL_CLOSE_DEBOUNCE_S + 1.0)
    # the close fetch: about 5 s after the exit, six replays, the run still 'fetching' for the newest
    assert len(w.history) == 1 and w.history[0][1] == 6, w.history
    assert w.history[0][0] - exit_at <= 6.0, ("close fetch later than exit + 6 s", w.history[0][0] - exit_at)
    assert sorted(g for g, _ in w.downloads) == sorted(g for g, *_ in MATCHES[:6]), w.downloads
    assert lines == ["replays: fetched 6"], lines
    assert runs() == [(sid, "fetching")] and sid in replay_fetch.CLOSING
    # the fast checks ran only from the live drop on (1 s), not during play (5 s)
    assert checks_while_playing <= exit_at / replay_fetch.RL_CHECK_S + 3, checks_while_playing

    # the watcher parses the six (one after the other, PARSE_S each); the page fills in while the run is 'fetching'
    game_ids = {}

    def parse(index):
        guid, _end, playlist, own, opp, header = MATCHES[index]
        row = {m: 1.0 for m in METRICS}
        row.update(path=str(demos / f"{guid}.replay"), player_id=support.RECORDED_OWNER_ID, played_at=header,
                   playlist_id=playlist, team_size=3 if playlist == 13 else 2, duration_s=300.0, won=int(own > opp),
                   own_score=own, opp_score=opp, active_seconds=290.0)
        gid = db.insert_game(con, row)
        db.mark_replay(con, row["path"], "game", game_id=gid)
        db.link_match(con, guid, gid, playlist)
        con.commit()
        game_ids[guid] = gid
        go(w.clock[0] + PARSE_S)

    watcher.advance_sessions(w.cfg, con)
    assert watcher.drain_sessions(timeout=30.0) is True
    page = app.session_detail(con, sid, tmp_path / "reports", w.cfg)
    assert page["state"] == "fetching" and len(page["cards"]) == 7, page["state"]  # every match from its live row
    assert w.signals and w.signals[0][0] == sid, w.signals  # the page opens at the close fetch
    for index in PARSE_ORDER[:6]:
        parse(index)
    six_at = w.clock[0] - exit_at
    assert six_at <= 20.0, ("six of seven later than exit + 20 s", six_at)
    page = app.session_detail(con, sid, tmp_path / "reports", w.cfg)
    replayed = [c for c in page["cards"] if c["replay"]]
    waiting = [c for c in page["cards"] if not c["replay"]]
    assert page["state"] == "fetching" and len(replayed) == 6 and len(waiting) == 1, page["cards"]
    assert waiting[0]["note"] == matches.LIVE_NOTE, waiting

    # the newest: the close retries poll every 10 s; it lands within 10 s (+ the 1 s tick) of PsyNet listing it
    newest = MATCHES[6][0]
    while not any(g == newest for g, _ in w.downloads) and w.clock[0] < w.at(PUBLISHED_AT) + 15.0:
        go(w.clock[0] + 1.0)
    go(w.clock[0] + 1.0)  # the watch poll sees the file
    got = [t for g, t in w.downloads if g == newest]
    assert len(got) == 1 and got[0] - w.at(PUBLISHED_AT) <= 11.0, (got, w.history)
    assert lines == ["replays: fetched 6"] + ["replays: fetched 0"] * (len(lines) - 2) + ["replays: fetched 1"], lines
    assert len(w.history) <= 7, ("more sign-ins than the retry schedule", w.history)
    assert sid not in replay_fetch.CLOSING and runs() == [(sid, "analysing")], runs()
    parse(PARSE_ORDER[6])
    capsys.readouterr()
    for _ in range(3):
        watcher.advance_sessions(w.cfg, con)
        assert watcher.drain_sessions(timeout=60.0) is True
    assert runs() == [(sid, "ready")], runs()
    ended = focus.stored_local(con.execute("SELECT ended_at FROM rl_sessions").fetchone()[0])  # the exit seen
    assert 1.0 <= ended.timestamp() - (w.t0 + exit_at) <= 2.0, ended  # one fast RL check after the process left
    ready_s = w.t0 + w.clock[0] - ended.timestamp()
    out = capsys.readouterr().out
    want = watcher.SESSION_READY_LINE.format(sid, 7, f"{ready_s:.0f}")
    assert want in out.splitlines(), (want, out)
    # the newest is listed 55 s after the exit, so the run is ready within ~13 s after that
    # (the 10 s poll, the download, the parse)
    assert w.clock[0] - exit_at <= w.at(PUBLISHED_AT) - exit_at + 11.0 + 1.0 + PARSE_S, w.clock[0] - exit_at
    assert len(focus.run_games(con, *con.execute("SELECT started_at, ended_at FROM rl_sessions").fetchone())) == 7
    assert dict(con.execute("SELECT match_guid, game_id FROM matches")) == game_ids
    con.close()


def test_downloads_run_in_parallel_bounded_by_the_pool(tmp_path, monkeypatch, support):
    from backpost import db, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    w.clock[0] = w.at(PUBLISHED_AT) + 1.0  # all seven listed
    lock, now, peak = threading.Lock(), [0], [0]
    gate = threading.Barrier(replay_fetch.DOWNLOAD_WORKERS, timeout=10.0)

    def get(url):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        try:
            if len(w.downloads) < replay_fetch.DOWNLOAD_WORKERS:
                w.downloads.append(url)
                gate.wait()  # only passes when DOWNLOAD_WORKERS downloads run at once
            return b"replay " + url.encode()
        finally:
            with lock:
                now[0] -= 1

    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(replay_fetch, "_get", fake_download(get))
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: False)
    assert f.fetch_now() == 7, lines
    assert peak[0] == replay_fetch.DOWNLOAD_WORKERS, peak
    assert lines == ["replays: fetched 7"], lines
    assert sorted(p.name for p in demos.glob("*.replay")) == sorted(f"{g}.replay" for g, *_ in MATCHES)
    assert not list(demos.glob("*.tmp")), list(demos.iterdir())
    assert con.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 7
    assert all(f.wrote(f"{g}.replay") for g, *_ in MATCHES)
    con.close()


def test_a_failed_download_in_the_pool_is_counted_and_its_tmp_removed(tmp_path, monkeypatch, support):
    from backpost import db, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    w.clock[0] = w.at(PUBLISHED_AT) + 1.0
    bad = MATCHES[2][0]

    def get(url):
        if bad in url:
            raise OSError("download failed: HTTP 503")
        return b"replay"

    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(replay_fetch, "_get", fake_download(get))
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: False)
    assert f.fetch_now() == 6
    assert lines[-1] == "replays: fetched 6; 1 failed: OSError: download failed: HTTP 503", lines
    assert f.last_failed == 1 and not (demos / f"{bad}.replay").exists() and not list(demos.glob("*.tmp"))
    assert not f.wrote(f"{bad}.replay")
    con.close()


@pytest.mark.parametrize("back_after_s, runs_after", [(2.0, 1), (12.0, 2)])
def test_relaunch_inside_the_debounce_keeps_the_run(tmp_path, monkeypatch, support, back_after_s, runs_after):
    """A relaunch seen inside RL_CLOSE_DEBOUNCE_S of "not running" readings keeps the run and fetches nothing; a later
    one is its own run (replica S8's shape), and no sign-in happens while the relaunched game runs."""
    from backpost import db, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lambda line: None, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: w.rl[0])
    f.rl_started, f.live_up = (lambda: w.t0 + w.clock[0]), (lambda: w.live[0])

    def go(until):
        while w.clock[0] < until:
            w.clock[0] += 1.0
            f.tick(w.clock[0])

    w.rl[0], w.live[0] = True, True
    go(100.0)
    w.live[0], w.rl[0] = False, False
    exit_at = w.clock[0]
    go(exit_at + back_after_s)
    w.rl[0], w.live[0] = True, True
    go(exit_at + back_after_s + 60.0)
    rows = [r[0] for r in con.execute("SELECT state FROM rl_sessions ORDER BY id")]
    assert len(rows) == runs_after and rows[-1] == "playing", rows
    if runs_after == 1:
        assert w.history == [], w.history
    else:
        assert len(w.history) == 1 and w.history[0][0] < exit_at + back_after_s, w.history
    assert not [t for t, _ in w.history if t >= exit_at + back_after_s], "a sign-in after the relaunch"
    con.close()


def test_without_a_live_drop_the_rl_check_keeps_its_period(tmp_path, monkeypatch, support):
    """The fast checks follow a Stats API drop only; with no live client the process list is read every RL_CHECK_S,
    and an exit then still needs RL_CLOSE_DEBOUNCE_S of 1 s readings before the close fetch."""
    from backpost import db, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    seen = []

    def rl():
        seen.append(w.clock[0])
        return w.rl[0]
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lambda line: None, clock=lambda: w.clock[0])
    f.in_match, f.rl_running, f.rl_started = (lambda: False), rl, (lambda: w.t0)
    w.rl[0] = True
    for t in range(1, 61):
        w.clock[0] = float(t)
        f.tick(w.clock[0])
    assert len(seen) <= 60 / replay_fetch.RL_CHECK_S + 1, seen
    w.rl[0] = False
    seen.clear()
    for t in range(61, 80):
        w.clock[0] = float(t)
        f.tick(w.clock[0])
    exit_seen = seen[0]
    assert w.history and exit_seen < w.history[0][0] <= exit_seen + replay_fetch.RL_CLOSE_DEBOUNCE_S + 1.0, (
        seen, w.history)
    between = [t for t in seen if exit_seen < t <= w.history[0][0]]
    assert len(between) >= replay_fetch.RL_CLOSE_DEBOUNCE_S, ("readings inside the debounce", seen)
    con.close()


# --- signin and relaunch ---
# (1) One PsyNet sign-in per close, reused by every close retry, and no sign-in, WebSocket or request while a
# relaunched game runs (DuplicateLogin); (2) a quick relaunch is its own session on the Session page.
_real_match_history = _psynet_module.match_history  # kept before any test patches it


class _FakePsyNet:
    """psynet.auth_player and psynet.Rpc stand-ins: count sign-ins, WebSocket opens and requests; `refuse` makes the
    next WebSocket open fail (an expired session); `rl()` is asked at every call (contact while the game runs fails
    the test)."""

    def __init__(self, monkeypatch, rl=lambda: False, listed=lambda: [], skills=None):
        from backpost import psynet
        self.signins, self.opens, self.requests, self.refuse, self.rl, self.listed = 0, 0, [], [False], rl, listed
        self.skills = skills
        fake = self

        def auth_player(*a, **k):
            assert not fake.rl(), "AuthPlayer while Rocket League runs"
            fake.signins += 1
            return {"PerConURLv2": "wss://psynet.invalid/ws", "PsyToken": f"tok{fake.signins}", "SessionID": "s",
                    "VerifiedPlayerName": "TestPlayer"}

        class Rpc:
            def __init__(self, url, token, session_id, version):
                assert not fake.rl(), "a PsyNet WebSocket while Rocket League runs"
                fake.opens += 1
                if fake.refuse[0]:
                    fake.refuse[0] = False
                    raise psynet.PsyNetError("WebSocket: HTTP 401")
                self.token = token

            def request(self, service, data, timeout=0):
                assert not fake.rl(), "a PsyNet request while Rocket League runs"
                fake.requests.append((service, self.token))
                if service.startswith("Matches/"):
                    return {"Matches": [{"Match": {"MatchGUID": g, "RecordStartTimestamp": t}, "ReplayUrl": u}
                                        for g, t, u in fake.listed()]}
                if fake.skills is not None:
                    return fake.skills()
                return {"Skills": []}

            def close(self):
                pass

        monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
        monkeypatch.setattr(psynet, "auth_player", auth_player)
        monkeypatch.setattr(psynet, "Rpc", Rpc)
        monkeypatch.setattr(psynet, "version", lambda *a, **k: ("v1", "fs"))
        monkeypatch.setattr(psynet, "builds", lambda *a, **k: {"v1": ("fs", "secret")})


def test_psynet_history_reuses_one_sign_in_and_signs_in_again_when_refused(monkeypatch):
    from backpost import psynet
    fake = _FakePsyNet(monkeypatch)
    cache = {}
    for _ in range(3):
        psynet.match_history("acc", "tok", "me", skills=[], auth_cache=cache, may_sign_in=lambda: True)
    assert fake.signins == 1 and fake.opens == 3, (fake.signins, fake.opens)
    assert {t for _, t in fake.requests} == {"tok1"}, fake.requests
    fake.refuse[0] = True  # the kept session expired: one fresh sign-in, then the history
    psynet.match_history("acc", "tok", "me", auth_cache=cache, may_sign_in=lambda: True)
    assert fake.signins == 2 and fake.requests[-1] == ("Matches/GetMatchHistory v1", "tok2"), fake.requests
    psynet.match_history("acc", "tok", "me", auth_cache=None)  # no cache (a timer fetch): its own sign-in
    assert fake.signins == 3
    psynet.match_history("other", "tok", "me", auth_cache=cache)  # another account never reuses it
    assert fake.signins == 4


def test_psynet_asks_before_every_sign_in_and_every_request(monkeypatch):
    from backpost import psynet
    fake = _FakePsyNet(monkeypatch)
    cache = {}
    with pytest.raises(psynet.PsyNetError, match="Rocket League running"):
        psynet.match_history("acc", "tok", "me", auth_cache=cache, may_sign_in=lambda: False)
    assert (fake.signins, fake.opens) == (0, 0)
    psynet.match_history("acc", "tok", "me", auth_cache=cache, may_sign_in=lambda: True)
    with pytest.raises(psynet.PsyNetError, match="Rocket League running"):  # kept session: no WebSocket either
        psynet.match_history("acc", "tok", "me", auth_cache=cache, may_sign_in=lambda: False)
    assert (fake.signins, fake.opens) == (1, 1)
    asked = []
    fake.refuse[0] = True  # refused, and the game starts before the fresh sign-in: nothing more is sent

    def gate():
        asked.append(1)
        return len(asked) < 2
    with pytest.raises(psynet.PsyNetError, match="Rocket League running"):
        psynet.match_history("acc", "tok", "me", auth_cache=cache, may_sign_in=gate)
    assert (fake.signins, fake.opens) == (1, 2) and len(asked) == 2, (fake.signins, fake.opens, asked)


@pytest.mark.parametrize("relaunch_s", [None, 30.0])
def test_one_sign_in_per_close_and_none_while_a_relaunched_game_runs(tmp_path, monkeypatch, support, relaunch_s):
    """The seven-match session's close: the close try and every retry share one AuthPlayer. A relaunch inside the retry
    window stops the retries; no sign-in, WebSocket or request while the relaunched game runs, and the kept session
    is dropped (the next close signs in afresh)."""
    from backpost import db, psynet, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    monkeypatch.setattr(psynet, "match_history", _real_match_history)

    def listed():
        n = 7 if w.clock[0] >= w.at(PUBLISHED_AT) else 6
        return [(g, _epoch(end) - 300, f"https://replays.invalid/{g}") for g, end, *_ in reversed(MATCHES[:n])]
    fake = _FakePsyNet(monkeypatch, rl=lambda: w.rl[0], listed=listed)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: w.rl[0])
    f.rl_started, f.live_up = (lambda: _epoch(RL_START)), (lambda: w.live[0])

    def go(until):
        while w.clock[0] < until:
            w.clock[0] += 1.0
            f.tick(w.clock[0])

    w.rl[0], w.live[0] = True, True
    for guid, end, playlist, own, opp, _h in MATCHES:
        go(w.at(end))
        db.insert_match(con, guid, datetime.datetime.fromtimestamp(w.t0 + w.clock[0]).strftime("%Y-%m-%d %H:%M:%S"),
                        "2v2", playlist, own, opp, int(own > opp), "win", "rules")
        con.commit()
    exit_at = w.at(EXIT)
    go(exit_at)
    w.live[0] = False
    go(exit_at + 1.0)
    w.rl[0] = False
    if relaunch_s is None:
        go(w.at(PUBLISHED_AT) + 15.0)
        assert (demos / f"{MATCHES[6][0]}.replay").is_file(), lines
        tries = len([x for x in lines if x.startswith("replays: fetched")])
        assert tries >= 4 and fake.signins == 1, ("one sign-in per close", tries, fake.signins, lines)
        assert sum(1 for s, _ in fake.requests if s.startswith("Matches/")) == tries
        assert sum(1 for s, _ in fake.requests if s.startswith("Skills/")) == 1
        assert f._psy_auth is None, "the kept session outlived its close"
        assert f._close_skills is None, "the kept rank answer outlived its close"
    else:
        go(exit_at + relaunch_s)
        before = (fake.signins, fake.opens, len(fake.requests))
        assert before[0] == 1 and f._psy_auth, before
        w.rl[0], w.live[0] = True, True  # the owner starts the game again inside the retry window
        go(exit_at + 300.0)
        assert (fake.signins, fake.opens, len(fake.requests)) == before, "PsyNet contact while the game ran"
        assert f._psy_auth is None
        w.rl[0], w.live[0] = False, False  # the second exit: its own close signs in afresh
        go(w.clock[0] + 10.0)
        assert fake.signins == 2, fake.signins
    con.close()


@pytest.mark.parametrize("relaunch", [False, True], ids=["stays_closed", "relaunches"])
def test_timer_due_inside_close_wait_signs_in_once_on_close_and_never_on_relaunch(tmp_path, monkeypatch, support,
                                                                                  relaunch):
    """When the 45-60 min timer comes due inside RL_CLOSE_DEBOUNCE_S, no sign-in runs during the wait: if the game
    stays closed, the close fetch and its retries share one sign-in; if it relaunches inside the wait, none runs."""
    from backpost import db, psynet, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    monkeypatch.setattr(psynet, "match_history", _real_match_history)
    # EXIT is at 3562 s, RL exit seen at 3564 s, wait is [3564, 3567): jitter 865.0 lands at 3565 s (inside wait).
    monkeypatch.setattr(replay_fetch.random, "uniform", lambda a, b: 865.0)

    def listed():
        n = 7 if w.clock[0] >= w.at(PUBLISHED_AT) else 6
        return [(g, _epoch(end) - 300, f"https://replays.invalid/{g}") for g, end, *_ in reversed(MATCHES[:n])]

    fake = _FakePsyNet(monkeypatch, rl=lambda: w.rl[0], listed=listed)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: w.rl[0])
    f.rl_started, f.live_up = (lambda: _epoch(RL_START)), (lambda: w.live[0])

    def go(until):
        while w.clock[0] < until:
            w.clock[0] += 1.0
            f.tick(w.clock[0])

    w.rl[0], w.live[0] = True, True
    for guid, end, playlist, own, opp, _h in MATCHES:
        go(w.at(end))
        db.insert_match(con, guid, datetime.datetime.fromtimestamp(w.t0 + w.clock[0]).strftime("%Y-%m-%d %H:%M:%S"),
                        "2v2", playlist, own, opp, int(own > opp), "win", "rules")
        con.commit()
    exit_at = w.at(EXIT)
    go(exit_at)
    w.live[0] = False
    go(exit_at + 1.0)
    w.rl[0] = False
    go(exit_at + 3.0)  # t = 3565 s: timer due inside the 3 s close wait [3564, 3567)
    assert fake.signins == 0 and fake.opens == 0, ("timer signed in inside close wait", fake.signins, lines)
    if relaunch:
        w.rl[0], w.live[0] = True, True
        go(exit_at + 60.0)
        assert (fake.signins, fake.opens, fake.requests) == (0, 0, []), (fake.signins, fake.requests, lines)
        rows = [r[0] for r in con.execute("SELECT state FROM rl_sessions ORDER BY id")]
        assert rows == ["playing"], rows
    else:
        go(w.at(PUBLISHED_AT) + 15.0)
        assert (demos / f"{MATCHES[6][0]}.replay").is_file(), lines
        tries = len([x for x in lines if x.startswith("replays: fetched")])
        assert tries >= 4 and fake.signins == 1, ("one sign-in per close", tries, fake.signins, lines)
        assert sum(1 for s, _ in fake.requests if s.startswith("Matches/")) == tries
        assert f._psy_auth is None
    con.close()


def test_pending_and_failed_close_write_start_no_fetch_inside_close_wait(tmp_path, monkeypatch, support):
    """A pending fetch set before Rocket League closes and a close write that fails once on a timer-due tick both
    wait for the close instead of signing in inside the close wait."""
    from backpost import db, psynet, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    monkeypatch.setattr(psynet, "match_history", _real_match_history)
    monkeypatch.setattr(replay_fetch.random, "uniform", lambda a, b: 5.0)
    fake = _FakePsyNet(monkeypatch, rl=lambda: w.rl[0], listed=lambda: [])
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: w.rl[0])
    f.rl_started, f.live_up = (lambda: _epoch(RL_START)), (lambda: w.live[0])

    def go(until):
        while w.clock[0] < until:
            w.clock[0] += 1.0
            f.tick(w.clock[0])

    # (1) _pending set before close: no fetch during the close wait [6.0, 9.0), one sign-in when the close runs.
    w.rl[0], w.live[0] = True, True
    go(5.0)
    f._pending = True
    w.rl[0], w.live[0] = False, False
    go(7.0)
    assert fake.signins == 0 and fake.opens == 0, ("_pending fetched inside close wait", fake.signins, lines)
    go(10.0)
    assert fake.signins == 1 and fake.opens == 1, (fake.signins, fake.opens, lines)

    # (2) Close write fails once at t=2705 s (exact tick the timer is due): no fetch until try 2 succeeds at t=2708 s.
    w.rl[0], w.live[0] = True, True
    go(15.0)
    w.clock[0] = replay_fetch.TIMER_S
    go(replay_fetch.TIMER_S + 1.0)
    real_close = f._close_session
    fail_once = [True]

    def flaky_close(*a, **k):
        if fail_once[0]:
            fail_once[0] = False
            return None
        return real_close(*a, **k)

    monkeypatch.setattr(f, "_close_session", flaky_close)
    w.rl[0], w.live[0] = False, False
    go(replay_fetch.TIMER_S + 2.0)  # exit seen at 2702 s; first close try at 2705 s (fails), retry at 2708 s
    assert f._closed_at == replay_fetch.TIMER_S + 2.0, f._closed_at
    go(replay_fetch.TIMER_S + 7.0)  # past failed write at 2705 s and inside retry wait [2705, 2708)
    assert fake.signins == 1 and fake.opens == 1, ("timer fetched on failed close write", fake.signins, lines)
    go(replay_fetch.TIMER_S + 9.0)  # second write succeeds at 2708 s -> one close fetch
    assert fake.signins == 2 and fake.opens == 2, (fake.signins, fake.opens, lines)
    con.close()


def test_close_retry_reuses_rank_answer_and_retries_only_after_failure_or_new_close(tmp_path, monkeypatch, support):
    """A close retry makes no second Skills/GetPlayerSkill request when the first try got an answer; a try whose
    rank request failed asks again; a later close asks again; the stored rank is equal to before."""
    from backpost import db, psynet, replay_fetch
    w = _world(tmp_path, monkeypatch, support)
    monkeypatch.setattr(psynet, "match_history", _real_match_history)
    state = {"published": set(), "skills_mode": "ok1"}

    def listed():
        return [(g, _epoch(end) - 300, f"https://replays.invalid/{g}") for g, end in state["published"]]

    def skills_reply():
        mode = state["skills_mode"]
        if mode == "fail":
            state["skills_mode"] = "ok2"
            raise psynet.PsyNetError("Skills/GetPlayerSkill v1: timeout")
        mu = 55.0 if mode == "ok1" else (56.0 if mode == "ok2" else 57.0)
        return {"Skills": [{"Playlist": 11, "Mu": mu, "Tier": 15, "Division": 2, "MatchesPlayed": 30}]}

    fake = _FakePsyNet(monkeypatch, rl=lambda: w.rl[0], listed=listed, skills=skills_reply)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    lines = []
    f = replay_fetch.ReplayFetcher(w.cfg, demos, con, log=lines.append, clock=lambda: w.clock[0])
    f.in_match, f.rl_running = (lambda: False), (lambda: w.rl[0])
    f.rl_started, f.live_up = (lambda: w.t0 + w.clock[0] - 60.0), (lambda: w.live[0])

    def go(seconds):
        end = w.clock[0] + seconds
        while w.clock[0] < end:
            w.clock[0] += 1.0
            f.tick(w.clock[0])

    def skill_calls():
        return sum(1 for s, _ in fake.requests if s.startswith("Skills/"))

    def match_calls():
        return sum(1 for s, _ in fake.requests if s.startswith("Matches/"))

    def add_match(guid):
        stamp = datetime.datetime.fromtimestamp(w.t0 + w.clock[0]).strftime("%Y-%m-%d %H:%M:%S")
        db.insert_match(con, guid, stamp, "2v2", 11, 3, 1, 1, "win", "rules")
        con.commit()

    # Close 1: first try answers skills (1200 MMR), match not published yet -> retry makes NO second skills request.
    w.rl[0], w.live[0] = True, True
    go(5.0)
    add_match("A" * 32)
    w.rl[0], w.live[0] = False, False
    go(30.0)  # debounce (3 s) + first retry at +15 s + second retry at +25 s
    assert match_calls() >= 2 and skill_calls() == 1, (match_calls(), skill_calls())
    assert con.execute("SELECT value FROM mmr WHERE playlist = 11 ORDER BY id").fetchall() == [(1200,)]
    state["published"].add(("A" * 32, "10:21:19"))
    go(15.0)
    assert f._close_skills is None and skill_calls() == 1

    # Close 2: first try's skills request fails -> second try asks again and stores the new rank (1220 MMR).
    state["skills_mode"] = "fail"
    w.rl[0], w.live[0] = True, True
    go(5.0)
    add_match("B" * 32)
    w.rl[0], w.live[0] = False, False
    go(20.0)  # try 1 fails skills (call #2), retry at +15 s asks again (call #3) and succeeds
    assert skill_calls() == 3, fake.requests
    assert con.execute("SELECT value FROM mmr WHERE playlist = 11 ORDER BY id").fetchall() == [(1200,), (1220,)]
    state["published"].add(("B" * 32, "10:26:19"))
    go(15.0)
    assert f._close_skills is None and skill_calls() == 3

    # Close 3: a new close asks for rank again (call #4) and stores 1240 MMR.
    state["skills_mode"] = "ok3"
    w.rl[0], w.live[0] = True, True
    go(5.0)
    add_match("C" * 32)
    state["published"].add(("C" * 32, "10:31:19"))
    w.rl[0], w.live[0] = False, False
    go(10.0)
    assert skill_calls() == 4
    assert con.execute("SELECT value FROM mmr WHERE playlist = 11 ORDER BY id").fetchall() == [(1200,), (1220,), (1240,)]
    con.close()


def _run(con, start, end, state):
    return con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                       (start, end, state)).lastrowid


def _match(con, guid, ended, won):
    from backpost import db
    db.insert_match(con, guid, ended, "2v2", 11, 3 if won else 1, 2, int(won), "win" if won else "loss", "rules")


def test_a_quick_relaunch_is_its_own_session_on_the_session_page(tmp_path):
    """Every Rocket League start is its own session on the Session page, even a relaunch 28 s after exit;
    a run's state changes (fetching or empty) never alter an earlier run's session."""
    from backpost import app, db
    con = db.connect(tmp_path / "backpost.db")
    r1 = _run(con, "2026-08-10T10:15:45+00:00", "2026-08-10T10:43:16+00:00", "ready")
    r2 = _run(con, "2026-08-10T10:43:44+00:00", "2026-08-10T11:14:32+00:00", "ready")  # relaunch after 28 s
    r3 = _run(con, "2026-08-10T11:37:07+00:00", "2026-08-10T12:00:25+00:00", "ready")
    _match(con, "A" * 32, "2026-08-10T10:24:01+00:00", True)
    _match(con, "B" * 32, "2026-08-10T10:31:14+00:00", False)
    _match(con, "C" * 32, "2026-08-10T11:05:10+00:00", True)
    _match(con, "D" * 32, "2026-08-10T11:48:35+00:00", True)
    con.commit()
    listed = app.session_list(con)["sessions"]
    assert [s["id"] for s in listed] == [r3, r2, r1], listed
    by_id = {s["id"]: s for s in listed}
    assert by_id[r1]["matches"] == 2 and (by_id[r1]["wins"], by_id[r1]["losses"]) == (1, 1), by_id[r1]
    assert by_id[r2]["matches"] == 1 and (by_id[r2]["wins"], by_id[r2]["losses"]) == (1, 0), by_id[r2]
    assert by_id[r3]["matches"] == 1 and (by_id[r3]["wins"], by_id[r3]["losses"]) == (1, 0), by_id[r3]
    d1 = app.session_detail(con, r1, tmp_path / "reports")
    d2 = app.session_detail(con, r2, tmp_path / "reports")
    d3 = app.session_detail(con, r3, tmp_path / "reports")
    assert d1["ok"] and d1["id"] == r1 and len(d1["cards"]) == 2, d1
    assert d2["ok"] and d2["id"] == r2 and len(d2["cards"]) == 1, d2
    assert d3["ok"] and d3["id"] == r3 and len(d3["cards"]) == 1, d3
    # Each run keeps its own state: fetching or empty on r2 does not change r1
    con.execute("UPDATE rl_sessions SET state = 'fetching' WHERE id = ?", (r2,))
    con.commit()
    assert app.session_detail(con, r1, tmp_path / "reports")["state"] == "ready"
    assert app.session_detail(con, r2, tmp_path / "reports")["state"] == "fetching"
    con.execute("UPDATE rl_sessions SET state = 'empty' WHERE id = ?", (r2,))
    con.commit()
    after = {s["id"]: s for s in app.session_list(con)["sessions"]}
    assert after[r1]["state"] == "ready" and after[r2]["state"] == "empty"
    con.close()


# --- watcher replay fetch (was test_watcher_replay_fetch.py) ---
# Covers backpost app, app_engine, backfill, config, db, leaks, live, metrics, opener, pipeline, psynet, replay_fetch, report, watcher, winjob; moved from test_watcher.py:2522-3671.
@pytest.fixture(autouse=True)
def _stop_capture_grace_timers():
    """a live client driven here arms its capture grace timer (backpost/live.py, thread name
    'backpost-capture-grace') and nothing stops it. The finalizer cancels and joins every such timer this test
    started, so no test that runs after this file finds one alive."""
    before = set(threading.enumerate())
    yield
    left = [t for t in threading.enumerate() if t.name == "backpost-capture-grace" and t not in before]
    for t in left:
        t.cancel()
    for t in left:
        t.join(timeout=5)
    assert not [t.name for t in left if t.is_alive()], "a capture grace timer outlives its test"


from helpers_watcher_replay_fetch import test_missing_replay_notice  # collected here
from helpers_watcher_replay_fetch import test_watch_start_order  # collected here
from helpers_watcher_replay_fetch import test_recompute_commits_per_game  # collected here
from helpers_watcher_replay_fetch import test_reader_update_requeues_unreadable_replays  # collected here
from helpers_watcher_replay_fetch import test_watch_start_repairs_index_after_completed_migration  # collected here
from helpers_watcher_replay_fetch import test_queued_historical_file_rechecked_before_processing  # collected here
from helpers_watcher_replay_fetch import test_failed_snapshot_blocks_the_fetch  # collected here
from helpers_watcher_replay_fetch import test_running_at_the_second_check_blocks_the_sign_in  # collected here
from helpers_watcher_replay_fetch import test_probe_error_at_the_second_check_blocks_the_sign_in  # collected here
from helpers_watcher_replay_fetch import test_watcher_gives_the_fetcher_the_strict_probe  # collected here


@pytest.fixture
def kept_state(support, capsys):
    """The values the packed test passed to its helpers_watcher_replay_fetch blocks, built per test."""
    return {"capsys": capsys, "support": support}
