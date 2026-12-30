"""Regression tests for true match results, unified account ownership, and Progress/Journal alignment."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import helpers_progress_page as hist
from helpers_node_ts import run_ts

from backpost import (
    app,
    backfill,
    db,
    debrief,
    focus,
    game_clock,
    journal,
    live,
    match_store,
    matches,
    metrics,
    pipeline,
    progress,
    rank_benchmarks,
    replay,
    report,
    report_data,
    report_fmt,
    season_reset,
    site_stats,
    stat_list,
    stat_views,
    stats_store,
    timeutil,
)


def _mem_db():
    con = db.connect(":memory:")
    return con


def test_forfeit_win_replay_and_ledger_link(tmp_path, monkeypatch):
    # Rocket League omits WinningTeam when Blue (team 0) wins
    fake_meta = {
        "replay_meta": {
            "all_headers": [
                ("MatchType", "Online"),
                ("TeamSize", 2),
                ("Date", "2026-12-20 18-00-00"),
                ("TotalSecondsPlayed", 180.0),
                ("Team0Score", 1),
                ("Team1Score", 3),
                ("bForfeit", True),
                ("MatchGUID", "AABBCCDD"),
            ],
            "game_type": {"playlist_id": 11},
            "team_zero": [{"name": "BlueOne", "remote_id": {"Epic": "blue"}, "stats": {"Goals": 1}}],
            "team_one": [{"name": "OrangeOne", "remote_id": {"Epic": "orange"}, "stats": {"Goals": 3}}],
        }
    }

    class _FakeSubtr:
        @staticmethod
        def get_replay_meta(_path):
            return fake_meta

    monkeypatch.setattr(replay, "_subtr", lambda: _FakeSubtr)
    replay_path = tmp_path / "forfeit_blue.replay"
    replay_path.write_bytes(b"stub")
    info = replay.load_info(replay_path)
    assert info.forfeit is True and info.winning_team is None
    assert replay.replay_won_decided(info.forfeit, info.winning_team, owner_team=0, own_score=1, opp_score=3) is True
    assert replay.replay_won_decided(info.forfeit, info.winning_team, owner_team=1, own_score=3, opp_score=1) is False

    # Undecided replay (tied, not forfeit, no WinningTeam) must not overwrite a decided live result
    assert replay.replay_won_decided(False, None, owner_team=0, own_score=2, opp_score=2) is None

    con = _mem_db()
    gid = db.insert_game(con, {
        "path": "forfeit.replay", "player_id": "Epic:blue", "played_at": "2026-12-20 18-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 180.0, "won": 1,
        "own_score": 1, "opp_score": 3, "active_seconds": 170.0,
        "match_guid": "AABBCCDD", "game_key": "guid:AABBCCDD|Epic:blue",
    })
    db.insert_match(
        con, "AABBCCDD", "2026-12-20T18:00:00+00:00", "2v2", 11, 1, 3, 0, "loss", "test", "Epic:blue",
    )
    db.link_match(con, "AABBCCDD", gid, 11, won=True)
    row = con.execute("SELECT won, outcome, game_id FROM matches WHERE match_guid = 'AABBCCDD'").fetchone()
    assert row == (1, "win", gid)

    # Undecided link (won=None) keeps existing live win intact
    gid2 = db.insert_game(con, {
        "path": "tied.replay", "player_id": "Epic:blue", "played_at": "2026-12-20 18-05-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 0,
        "own_score": 2, "opp_score": 2, "active_seconds": 290.0,
        "match_guid": "DDEEFF00", "game_key": "guid:DDEEFF00|Epic:blue",
    })
    db.insert_match(
        con, "DDEEFF00", "2026-12-20T18:05:00+00:00", "2v2", 11, 2, 2, 1, "win", "test", "Epic:blue",
    )
    db.link_match(con, "DDEEFF00", gid2, 11, won=None)
    row2 = con.execute("SELECT won, outcome, game_id FROM matches WHERE match_guid = 'DDEEFF00'").fetchone()
    assert row2 == (1, "win", gid2)
    # _process copies a decided live win into game["won"] when the replay itself is undecided
    tied_path = tmp_path / "tied_live.replay"
    tied_path.write_bytes(b"stub")
    tied_info = replay.ReplayInfo(
        path=str(tied_path), playlist_id=11, match_type="Online", team_size=2,
        date="2026-12-20 18-05-00", total_seconds=300.0, team0_score=2, team1_score=2,
        players=[replay.Player(
            remote_id="Epic:blue", name="BlueOne", team=0,
            is_bot=False, goals=2, shots=3, saves=1, assists=0, score=300,
        )],
        match_guid="DDEEFF00", forfeit=False, winning_team=None,
    )
    monkeypatch.setattr(backfill, "load_info", lambda _p: tied_info)
    monkeypatch.setattr(backfill, "load_frames", lambda _p: {})
    monkeypatch.setattr(backfill, "compute_for", lambda _f, _me: {m: None for m in metrics.METRICS})
    monkeypatch.setattr(backfill, "active_seconds", lambda _f: 290.0)
    from types import SimpleNamespace
    cfg = SimpleNamespace(playlists=[11, 13], player_ids=["Epic:blue"], player_names=[])
    game_out, reason, _frames = backfill._process(tied_path, cfg, con=con)
    assert reason == "" and game_out is not None
    assert game_out["won"] == 1 and game_out["_won_decided"] is None


def test_stored_forfeit_win_corrected_on_reread(tmp_path, monkeypatch):
    con = _mem_db()
    rp = tmp_path / "stored_forfeit.replay"
    rp.write_bytes(b"stub")
    gid = db.insert_game(con, {
        "path": str(rp), "player_id": "Epic:blue", "played_at": "2026-12-20 18-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 180.0, "won": 0,
        "own_score": 2, "opp_score": 2, "active_seconds": 170.0,
        "match_guid": "FF112233", "game_key": "guid:FF112233|Epic:blue",
    })
    db.insert_match(con, "FF112233", "2026-12-20T18:00:00+00:00", "2v2", 11, 2, 2, 0, "loss", "test", "Epic:blue")
    db.link_match(con, "FF112233", gid, 11)
    con.commit()

    fake_frames = {
        "meta": {
            "all_headers": [("MatchGUID", "FF112233"), ("Date", "2026-12-20 18-00-00"), ("bForfeit", True)],
            "team_zero": [{"name": "BlueOne", "remote_id": {"Epic": "blue"}, "stats": {}}],
            "team_one": [{"name": "OrangeOne", "remote_id": {"Epic": "orange"}, "stats": {}}],
        },
        "frame_data": {"metadata_frames": [], "ball_data": {"frames": []}, "players": []},
    }
    monkeypatch.setattr(backfill, "load_frames", lambda _p: fake_frames)
    monkeypatch.setattr(backfill, "_check_frames", lambda _g, _f: None)
    monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: {m: None for m in metrics.METRICS})
    sr = backfill.StoredReads(con, {})
    assert sr._read(sr._game(gid), ("2026-12-20 18-00-00", gid)) is True
    assert con.execute("SELECT won FROM games WHERE id = ?", (gid,)).fetchone() == (1,)
    assert con.execute("SELECT won, outcome FROM matches WHERE match_guid = 'FF112233'").fetchone() == (1, "win")

    # Stored game whose replay file is gone still takes a decided live win from its linked ledger row
    gid_missing = db.insert_game(con, {
        "path": str(tmp_path / "gone_forfeit.replay"), "player_id": "Epic:blue", "played_at": "2026-12-20 18-10-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 180.0, "won": 0,
        "own_score": 2, "opp_score": 2, "active_seconds": 170.0,
        "match_guid": "MISSING1", "game_key": "guid:MISSING1|Epic:blue",
    })
    db.insert_match(con, "MISSING1", "2026-12-20T18:10:00+00:00", "2v2", 11, 2, 2, 1, "win", "test", "Epic:blue")
    con.execute("UPDATE matches SET game_id = ? WHERE match_guid = 'MISSING1'", (gid_missing,))
    con.commit()
    sr2 = backfill.StoredReads(con, {})
    sr2._todo.clear()
    sr2._todo.append(("2026-12-20 18-10-00", gid_missing))
    sr2.step()
    assert con.execute("SELECT won FROM games WHERE id = ?", (gid_missing,)).fetchone() == (1,)


def test_overtime_without_goal_counts_as_in_play():
    meta = [
        {"time": 0.0, "seconds_remaining": 2, "replicated_game_state_name": 1},
        {"time": 1.0, "seconds_remaining": 1, "replicated_game_state_name": 1},
        {"time": 2.0, "seconds_remaining": 0, "replicated_game_state_name": 1},
        {"time": 3.0, "seconds_remaining": 0, "replicated_game_state_name": 2},
        {"time": 4.0, "seconds_remaining": 1, "replicated_game_state_name": 1},
        {"time": 5.0, "seconds_remaining": 2, "replicated_game_state_name": 1},
        {"time": 6.0, "seconds_remaining": 3, "replicated_game_state_name": 1},
    ]
    frames = {"frame_data": {"metadata_frames": meta}, "goal_events": []}
    assert metrics.play_end(frames) == len(meta)
    assert metrics.METRICS_VERSION >= 3
    assert match_store.DETAIL_VERSION >= 4


def test_overtime_goal_clock_direct():
    ball = [{"Data": {"rigid_body": {"linear_velocity": {"x": 0.0, "y": 0.0, "z": 0.0}}}} for _ in range(8)]
    ball[5] = {"Data": {"rigid_body": {"linear_velocity": {"x": 500.0, "y": 0.0, "z": 0.0}}}}
    meta = [
        {"time": 0.0, "seconds_remaining": 2, "replicated_game_state_name": 1},
        {"time": 1.0, "seconds_remaining": 1, "replicated_game_state_name": 1},
        {"time": 2.0, "seconds_remaining": 0, "replicated_game_state_name": 1},
        {"time": 3.0, "seconds_remaining": 0, "replicated_game_state_name": 2},
        {"time": 4.0, "seconds_remaining": 0, "replicated_game_state_name": 1},
        {"time": 5.0, "seconds_remaining": 1, "replicated_game_state_name": 1},
        {"time": 7.0, "seconds_remaining": 3, "replicated_game_state_name": 1},
        {"time": 8.0, "seconds_remaining": 3, "replicated_game_state_name": 3},
    ]
    frames = {
        "frame_data": {"metadata_frames": meta, "ball_data": {"frames": ball}},
        "goal_events": [{"frame": 6}],
    }
    secs, is_ot = game_clock.goal_seconds_remaining(frames, 6)
    assert is_ot is True
    assert secs == 3.0

    # Without replicated seconds_remaining at goal frame, falls back to kickoff touch elapsed time
    meta_no_rep = [dict(m) for m in meta]
    meta_no_rep[6]["seconds_remaining"] = None
    frames_no_rep = {
        "frame_data": {"metadata_frames": meta_no_rep, "ball_data": {"frames": ball}},
        "goal_events": [{"frame": 6}],
    }
    secs2, is_ot2 = game_clock.goal_seconds_remaining(frames_no_rep, 6)
    assert is_ot2 is True
    assert secs2 == 2.0


def test_three_starts_read_a_replay_without_a_match_id_once(tmp_path, monkeypatch):
    """The owner's ask: "a start reads such a replay once and not again". The replay has no MatchGUID, so its stats lie
    under the game's own key. A match whose stats were not stored is still read at each start; a game with no key at
    all is not, because no stat row can be stored for it."""
    con = _mem_db()

    def game(name, guid, key):
        file = tmp_path / f"{name}.replay"
        file.write_bytes(b"stub")
        return db.insert_game(con, {
            "path": str(file), "player_id": "Epic:owner", "played_at": "2026-12-01 18-00-00", "playlist_id": 11,
            "team_size": 2, "duration_s": 300.0, "won": 1, "own_score": 3, "opp_score": 1, "active_seconds": 290.0,
            "match_guid": guid, "game_key": key})

    no_id = game("no_id", None, "sha256:0a1b|Epic:owner")
    with_id = game("with_id", "A1" * 16, f"guid:{'A1' * 16}|Epic:owner")
    unread = game("unread", None, "sha256:2c3d|Epic:owner")
    game("no_key", None, None)
    read = []

    def stats_child(c, gid):
        read.append(gid)
        if gid in (no_id, with_id):
            stats_store.write_stats(c, stats_store.match_key_for_game(c, gid), [
                {"player": "Epic:owner", "key": "boost.amount_collected", "value": 1.0, "is_owner": True}],
                pipeline.replay_stats.SOURCE, "v1")

    monkeypatch.setattr(pipeline.replay_stats, "start", stats_child)
    monkeypatch.setattr(match_store, "request", lambda c, gid: None)
    starts = []
    for _ in range(3):
        read.clear()
        pipeline.scan_missing_details(con, rl_up=lambda: False)
        starts.append(sorted(read))
    assert starts == [[no_id, with_id, unread], [unread], [unread]]


def test_resume_and_startup_scan_detect_missing_details(tmp_path, monkeypatch):
    con = _mem_db()
    replay_file = tmp_path / "m1.replay"
    replay_file.write_bytes(b"stub")
    gid = db.insert_game(con, {
        "path": str(replay_file), "player_id": "Epic:owner", "played_at": "2026-12-01 18-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 3, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "M1GUID", "game_key": "guid:M1GUID|Epic:owner",
    })
    # 22 newer games with missing files must not hide the older game with a file on disk
    for i in range(22):
        db.insert_game(con, {
            "path": str(tmp_path / f"gone_{i}.replay"), "player_id": "Epic:owner",
            "played_at": f"2026-12-20 18-{i:02d}-00",
            "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
            "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
            "match_guid": f"GONE{i:02d}", "game_key": f"guid:GONE{i:02d}|Epic:owner",
        })
    # A failed rebuild at current DETAIL_VERSION must not be re-queued
    failed_file = tmp_path / "failed.replay"
    failed_file.write_bytes(b"stub")
    gid_failed = db.insert_game(con, {
        "path": str(failed_file), "player_id": "Epic:owner", "played_at": "2026-12-19 18-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "FAIL01", "game_key": "guid:FAIL01|Epic:owner",
    })
    con.execute(
        "INSERT INTO match_detail (game_id, detail_version, payload, error, written_at) "
        "VALUES (?, ?, NULL, 'ParseError: bad', '2026-12-19T18:01:00+00:00')",
        (gid_failed, match_store.DETAIL_VERSION),
    )
    con.commit()
    missing_detail, missing_site, missing_subtr = pipeline._missing_stats(con, gid)
    assert (missing_detail, missing_site, missing_subtr) == (True, True, True)

    requested_detail = []
    started_subtr = []
    monkeypatch.setattr(match_store, "request", lambda c, g: requested_detail.append(g))
    monkeypatch.setattr(pipeline.replay_stats, "start", lambda c, g: started_subtr.append(g))
    # Waits while Rocket League runs
    assert pipeline.scan_missing_details(con, rl_up=lambda: True) == 0
    assert requested_detail == [] and started_subtr == []

    queued = pipeline.scan_missing_details(con, limit=20, rl_up=lambda: False)
    assert queued >= 2
    assert requested_detail == [gid]
    assert gid in started_subtr

    # watcher._loop runs deferred scan_missing_details only after Rocket League closes, never on the live turn
    from backpost import watcher
    turns = 0
    rl_now = True
    scanned = []

    def _record_scan(_c, **_kw):
        scanned.append((turns, rl_now))
        return 0

    monkeypatch.setattr(pipeline, "scan_missing_details", _record_scan)

    class _FakeWatcher:
        pending: dict = {}

        def poll_once(self, _now):
            nonlocal turns
            turns += 1
            return []

        def has_failed(self, _p):
            return False

        def newest_of(self, _p):
            return set()

    def _rl_check():
        nonlocal rl_now
        rl_now = turns <= 1
        return rl_now

    def _fake_sleep(_s):
        if turns >= 3:
            raise KeyboardInterrupt

    try:
        watcher._loop(
            {}, con, tmp_path, _FakeWatcher(), 0.1, None, set(),
            clock=lambda: 0.0, sleep=_fake_sleep, rl_up=_rl_check,
            need_detail_scan=True,
        )
    except KeyboardInterrupt:
        pass
    assert scanned == [(2, False)]


def test_owner_id_before_first_replay_and_multi_account():
    con = _mem_db()
    now = datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc)
    # Single account in live ledger before any replay -> Progress and Journal work from first evening
    for i in range(6):
        t = (now - timedelta(minutes=10 * (6 - i))).isoformat(timespec="seconds")
        db.insert_match(con, f"G{i}", t, "2v2", 11, 3, 1, 1, "win", "test", "Epic:solo")
    con.commit()
    assert progress.owner_id(con) == "Epic:solo"
    pg = progress.progress(con, "2v2", "all", now=now)
    assert pg["games"] == 6 and pg["empty"] is False

    # Second account added to live ledger before any replay:
    # - Without picked account: never combines two accounts
    # - With picked account from Setup: counts only the picked account
    db.insert_match(con, "OTHER1", (now - timedelta(minutes=5)).isoformat(timespec="seconds"),
                    "2v2", 11, 0, 4, 0, "loss", "test", "Epic:other")
    con.commit()
    assert progress.owner_id(con) is None
    assert progress.owner_id(con, player_ids=["Epic:solo"]) == "Epic:solo"
    pg_picked = progress.progress(con, "2v2", "all", now=now, player_ids=["Epic:solo"])
    assert pg_picked["games"] == 6
    assert pg_picked["record"]["wins"] == 6 and pg_picked["record"]["losses"] == 0

    # journal.past uses the same picked-account rule before the first replay (never flips to another account in matches)
    con2 = _mem_db()
    s1_start = (now - timedelta(hours=3)).isoformat(timespec="seconds")
    s1_end = (now - timedelta(hours=2)).isoformat(timespec="seconds")
    s2_start = (now - timedelta(hours=1, minutes=30)).isoformat(timespec="seconds")
    s2_end = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
    con2.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (s1_start, s1_end))
    con2.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (s2_start, s2_end))
    db.insert_match(con2, "OTHER_LIVE", (now - timedelta(minutes=45)).isoformat(timespec="seconds"),
                    "2v2", 11, 1, 2, 0, "loss", "test", "Epic:other")
    journal.save(con2, journal.session_key(1), "mood", 4)
    journal.save(con2, journal.session_key(2), "mood", 2)
    con2.commit()
    past_picked = journal.past(con2, now=now, player_ids=["Epic:picked"])
    assert [r["session"] for r in past_picked["rows"]] == [1]


def test_rank_history_and_rank_card_filter_by_account():
    con = _mem_db()
    db.insert_mmr(con, 11, 750, "psynet", account_id="Epic:acct1", tier=10, division=1)
    db.insert_mmr(con, 11, 1450, "psynet", account_id="Epic:acct2", tier=19, division=2)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        ("2026-12-20T18:00:00+00:00", "2026-12-20T19:00:00+00:00"),
    )
    con.commit()
    h1 = app._RankHistory(con, account_id="Epic:acct1")
    h2 = app._RankHistory(con, account_id="Epic:acct2")
    assert [e[1] for e in h1.mmr(11)[1]] == [750]
    assert [e[1] for e in h2.mmr(11)[1]] == [1450]
    rows = [(1, "2026-12-20T18:00:00+00:00", "2026-12-20T19:00:00+00:00", "ready")]
    mmr_entry = [{"playlist_id": 11, "mode": "2v2", "before": 740, "after": 750, "change": 10, "tier": 10,
                  "division": 1}]
    cards = app._rank_cards(con, rows, 0, mmr_entry, [], _history=h1)
    assert cards[0]["rank_label"] == "Platinum I"
    assert progress.own_band(con, 11, player_ids=["Epic:acct1"]) == "platinum-1"
    assert progress.own_band(con, 11, player_ids=["Epic:acct2"]) == "grand-champion-1"
    # progress.progress, progress.stat_trend, and Session _picked_band all follow the given account with two accounts
    p1 = progress.progress(con, "2v2", "all", now=datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc),
                           player_ids=["Epic:acct1"])
    p2 = progress.progress(con, "2v2", "all", now=datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc),
                           player_ids=["Epic:acct2"])
    assert p1["moving"] is not None and p2["moving"] is not None
    assert p1["moving"]["own"] == "platinum-1" and p2["moving"]["own"] == "grand-champion-1"
    tr1 = progress.stat_trend(con, "2v2", "all", "movement.percent_supersonic_speed",
                              now=datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc), player_ids=["Epic:acct1"])
    tr2 = progress.stat_trend(con, "2v2", "all", "movement.percent_supersonic_speed",
                              now=datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc), player_ids=["Epic:acct2"])
    assert tr1["bands"] and tr2["bands"]
    assert tr1["bands"][0]["rank"] == "Platinum I" and tr2["bands"][0]["rank"] == "Grand Champion I"
    pb1, _ = stat_views._picked_band(con, "2v2", player_id="Epic:acct1")
    pb2, _ = stat_views._picked_band(con, "2v2", player_id="Epic:acct2")
    assert pb1 and pb2 and pb1["key"] == "platinum-1" and pb2["key"] == "grand-champion-1"
    assert pb1["own_label"] == "Platinum I" and pb2["own_label"] == "Grand Champion I"


def test_each_account_compares_with_its_own_exact_rank_and_ten_game_means(tmp_path, monkeypatch):
    """The ask: compare averages with 10-game means at the exact rank step, and count only the picked account."""
    slides = "movement.count_powerslide"
    # per rank: the single-game median, then the p25, median and p75 of the 10-game means
    numbers = {"platinum": (20.0, 19.0, 21.0, 23.0), "platinum-1": (18.0, 15.0, 17.0, 19.0),
               "grand-champion": (50.0, 48.0, 51.0, 54.0), "grand-champion-1": (46.0, 40.0, 44.0, 48.0),
               "ssl": (60.0, 58.0, 61.0, 64.0)}
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"playlists": {"11": {band: {
        "n_replays": 600,
        "stats": {slides: {"median": single, "p25": single - 10, "p75": single + 10, "n": 2000}},
        "mean10": {slides: {"median": median, "p25": p25, "p75": p75, "n": 2000}},
    } for band, (single, p25, median, p75) in numbers.items()}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", baseline)
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    stat_list._BASELINE_CACHE.clear()
    con = db.connect(tmp_path / "ranks.db")
    now = datetime(2026, 12, 20, 20, 0, tzinfo=timezone.utc)
    ids: dict[str, list[int]] = {}
    try:
        # Platinum I and Grand Champion I; the second account has the newest reading and the newest games
        for n, (who, mmr, tier, presses) in enumerate((("Epic:one", 750, 10, 30), ("Epic:two", 1450, 19, 80))):
            db.insert_mmr(con, 11, mmr, "psynet", account_id=who, tier=tier, division=1)
            for i in range(14):
                played = (now - timedelta(days=5 - 2 * n, minutes=10 * (14 - i))).isoformat(timespec="seconds")
                guid = f"{n}{i:031X}"
                gid = db.insert_game(con, {
                    "path": f"{who[5:]}-{i}.replay", "player_id": who, "played_at": played, "playlist_id": 11,
                    "team_size": 2, "duration_s": 600.0, "active_seconds": 600.0, "won": 1, "own_score": 3,
                    "opp_score": 1, "match_guid": guid, "game_key": f"guid:{guid}|{who}"})
                key = stats_store.match_key_for_game(con, gid)
                stats_store.write_stats(con, key, [
                    {"player": who, "key": "powerslide.press_count", "value": float(presses + 4 * (i % 2)),
                     "is_owner": True, "team": 0, "name": "Owner"}], "subtr", "v1", played_at=played)
                stats_store.write_stats(con, key, [
                    {"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 600.0}],
                    site_stats.SOURCE, "v1", played_at=played)
                ids.setdefault(who, []).append(gid)
        con.commit()
        # Ten minutes of play halve the presses: 32 and 82 a game read 16 and 41 per 5 min
        for who, rank, mean, middle_half, median in (
            ("Epic:one", "platinum-1", 16.0, (15.0, 19.0), 17.0),
            ("Epic:two", "grand-champion-1", 41.0, (40.0, 48.0), 44.0),
        ):
            page = progress.progress(con, "2v2", "all", now=now, player_ids=[who])
            assert (page["own_band"], page["compare"]) == (rank, rank)
            block = stat_views.band_position(con, "2v2", "all", now=now, player_ids=[who])
            row = next(s for s in block["stats"] if s["key"] == slides)
            assert (block["band_key"], block["games"]) == (rank, 14)
            assert (row["mean"], (row["lo"], row["hi"]), row["median"]) == (mean, middle_half, median)
            usual = stat_views.session_usual(con, ids[who][-2:])
            row = next(s for s in usual["rows"] if s["key"] == slides)
            assert (usual["own_band"], usual["band"]["key"]) == (rank, rank)
            assert (row["tonight"], row["usual"], row["band_value"]) == (mean, mean, median)
    finally:
        con.close()
        stat_list._BASELINE_CACHE.clear()


def test_session_owner_id_uses_second_account_for_its_session():
    con = _mem_db()
    # Account 1 has 5 games, account 2 has 1 game
    for i in range(5):
        db.insert_game(con, {
            "path": f"a1_{i}.replay", "player_id": "Epic:acct1", "played_at": f"2026-12-20 18-0{i}-00",
            "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
            "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
            "match_guid": f"A1_{i}", "game_key": f"guid:A1_{i}|Epic:acct1",
        })
    g2 = db.insert_game(con, {
        "path": "a2_0.replay", "player_id": "Epic:acct2", "played_at": "2026-12-20 19-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 3, "opp_score": 2, "active_seconds": 290.0,
        "match_guid": "A2_0", "game_key": "guid:A2_0|Epic:acct2",
    })
    con.commit()
    assert progress.owner_id(con) == "Epic:acct1"
    assert stat_views.session_owner_id(con, [g2]) == "Epic:acct2"


def test_null_winner_not_loss():
    con = _mem_db()
    m = {
        "match_guid": "DRAW1", "ended_at": datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc),
        "playlist_id": 11, "own_score": 2, "opp_score": 2, "won": None, "mode": "2v2",
    }
    fields = matches.live_fields(m, Path("reports"))
    assert fields["result"] == "Draw" and fields["won"] is None
    assert app._result_counts([], [m]) == (0, 0)


def test_season_counter_fall_requires_minimum_gap():
    con = _mem_db()
    cal_end = season_reset.SEASON_CALENDAR[-1][1]
    t1_before = (cal_end + timedelta(days=70)).isoformat(timespec="seconds")
    t1_fall = (cal_end + timedelta(days=70, hours=1)).isoformat(timespec="seconds")
    t2_fall = (cal_end + timedelta(days=70, hours=3)).isoformat(timespec="seconds")
    db.record_games_counter(con, "Epic:owner", 11, 300, t1_before)
    db.record_games_counter(con, "Epic:owner", 11, 5, t1_fall)
    db.record_games_counter(con, "Epic:owner", 11, 2, t2_fall)
    con.commit()
    starts = season_reset.season_starts(con, account_id="Epic:owner", now=cal_end + timedelta(days=75))
    counter_starts = [s for s in starts if s["source"] == "counter"]
    assert len(counter_starts) == 1


def test_session_live_end_pad_and_latest_game_by_instant(tmp_path):
    db_file = tmp_path / "bp.db"
    con = db.connect(db_file)
    # A match ending 30s after rl_sessions.ended_at belongs to that run
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
        ("2026-12-20T18:00:00+00:00", "2026-12-20T18:30:00+00:00", "ready"),
    )
    db.insert_match(con, "LATE1", "2026-12-20T18:30:30+00:00", "2v2", 11, 3, 1, 1, "win", "test", "Epic:owner")
    con.commit()
    live_rows = focus.run_live_only(con, "2026-12-20T18:00:00+00:00", "2026-12-20T18:30:00+00:00")
    assert [r["match_guid"] for r in live_rows] == ["LATE1"]

    # Mixed played_at formats: ISO 'T' vs header space; instant wins over text sort
    g_earlier = db.insert_game(con, {
        "path": "a.replay", "player_id": "Epic:owner", "played_at": "2025-01-01T10:00:00+00:00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "E1", "game_key": "guid:E1|Epic:owner",
    })
    g_later = db.insert_game(con, {
        "path": "b.replay", "player_id": "Epic:owner", "played_at": "2025-01-01 21-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 3, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "E2", "game_key": "guid:E2|Epic:owner",
    })
    con.commit()
    con.close()
    assert g_earlier != g_later
    assert matches.latest_game_id(db_file) == g_later


def test_formatting_rounding_playlist_span_and_live_mode():
    # Ties away from zero everywhere
    assert stat_views._show("core.shots", 2.5, 0) == 3
    assert journal._text("mmr_total", 2.5) == "+3"
    assert journal._text("win", 50.5) == "51%"
    # Unknown playlist id reads Other
    assert report_fmt.playlist_label(17, "2v2") == "Other 2v2"
    # Same displayed minute prints once
    t1 = datetime(2026, 12, 20, 15, 10, 5)
    t2 = datetime(2026, 12, 20, 15, 10, 48)
    assert " to " not in timeutil.span_text(t1, t2)
    # 3v3 playlist with 5 players keeps "3v3"
    assert live._mode_for(13, 5) == "3v3"
    # Neutral start substances stored in a fresh database
    con = _mem_db()
    assert [n["name"] for n in journal.names(con)] == ["Caffeine", "Medication", "Other"]


def test_row_words_draw_and_session_strip_draw():
    got = run_ts("surfaces/rowWords.ts", """
out([m.resultWord({result: 'Draw'}, false), m.resultWord({result: 'Loss'}, false)]);
""")
    assert got == ["Draw", "Loss"]

    from backpost import session_strip
    con = _mem_db()
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        ("2026-12-20T18:00:00+00:00", "2026-12-20T18:30:00+00:00"),
    )
    db.insert_match(con, "DRAWCELL", "2026-12-20T18:10:00+00:00", "2v2", 11, 2, 2, None, "win", "test", "Epic:owner")
    con.commit()
    run = session_strip.run_of(con, 1)
    assert run is not None
    cells = session_strip._cells(con, run, "ready", None, None)
    assert len(cells) == 1 and cells[0].result == "Draw"


def test_journal_mmr_pairs_by_match_id_and_progress_ranges():
    t0 = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    rows = [
        {"when": t0, "won": False, "match_key": "MATCH_A"},
        {"when": t0 + timedelta(seconds=301), "won": True, "match_key": "MATCH_B"},
    ]
    history = [
        {"key": "MATCH_A", "start": t0 + timedelta(seconds=5), "end": t0 + timedelta(seconds=301),
         "won": False, "abandoned": False, "no_contest": False, "mmr": 990, "prev_mmr": 1000},
    ]
    steps = journal.mmr_steps(rows, history)
    assert steps == {0: -10.0}

    # Last 20 games counts MMR of all 20 games (+200, not +190)
    con = _mem_db()
    now = datetime(2026, 12, 20, 22, 0, tzinfo=timezone.utc)
    for i in range(20):
        start = now - timedelta(minutes=10 * (20 - i))
        end = start + timedelta(minutes=5)
        key = f"M{i:02d}"
        db.insert_match(
            con, key, end.isoformat(timespec="seconds"), "2v2", 11, 3, 1, 1, "win", "test", "Epic:owner",
            started_at=start.isoformat(timespec="seconds"),
        )
        con.execute(
            "INSERT INTO psynet_matches (match_key, guid, playlist, started_at, seconds, won, abandoned, no_contest, "
            "mmr, prev_mmr, account_id, first_seen, last_seen, entry) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, '{}')",
            (key, key, 11, start.isoformat(timespec="seconds"), 300, 1, 1000 + (i + 1) * 10, 1000 + i * 10,
             "Epic:owner", end.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        )
    # Future match excluded from current ranges
    future = now + timedelta(days=2)
    db.insert_match(con, "FUT1", future.isoformat(timespec="seconds"), "2v2", 11, 1, 0, 1, "win", "test", "Epic:owner")
    # Two separate RL runs 5 min apart count as 2 sessions
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        ((now - timedelta(minutes=210)).isoformat(timespec="seconds"),
         (now - timedelta(minutes=95)).isoformat(timespec="seconds")),
    )
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        ((now - timedelta(minutes=90)).isoformat(timespec="seconds"),
         now.isoformat(timespec="seconds")),
    )
    con.commit()
    pg = progress.progress(con, "2v2", "last20", now=now)
    assert pg["games"] == 20
    assert pg["rank"]["delta"] == 200
    assert pg["sessions"] == 2
    # The future match is in no total, and the win rate line ends at the last played match
    assert pg["total_games"] == 20
    last_played = now - timedelta(minutes=5)
    assert pg["record"]["rolling_at"][-1] == int(last_played.timestamp() * 1000)


def test_a_future_match_is_in_no_stat_list_and_no_trend_total(tmp_path):
    """Progress shows one count and one mean for a stat: a match that a wrong PC clock dated in the future is in
    neither Find a stat nor the stat's trend, also when the clock is put right while the app runs."""
    from backpost import stats_store
    con = db.connect(tmp_path / "stats.db")
    key = "movement.percent_supersonic_speed"
    now = datetime(2026, 12, 20, 22, 0, tzinfo=timezone.utc)
    ahead = now + timedelta(days=3)
    played = [(now - timedelta(minutes=10 * (12 - i)), 10.0) for i in range(12)]
    for i, (when, value) in enumerate([*played, (now + timedelta(days=2), 22.0)]):
        mk, stamp = stats_store.match_key(f"{i:032X}"), hist.header(when)
        db.insert_game(con, {
            "path": f"g{i}.replay", "player_id": "Epic:owner", "played_at": stamp, "playlist_id": 11, "team_size": 2,
            "duration_s": 300.0, "won": 1, "active_seconds": 290.0, "match_guid": mk, "game_key": f"guid:{mk}|Epic:owner",
        })
        stats_store.write_stats(con, mk, [{"player": "Epic:owner", "key": key, "value": value, "is_owner": True}],
                                "site_aligned", "v1", played_at=stamp)
    con.commit()

    def listed(playlist, at):
        row = next(r for r in stat_list.owner_stat_keys(con, playlist, at)["rows"] if r["key"] == key)
        return row["n"], row["last"], row["change"], len(row["series"])

    try:
        for playlist in ("2v2", None):
            assert listed(playlist, ahead) == (13, 11.2, 1.2, 13)
            assert listed(playlist, now) == (12, 10.0, 0.0, 12)
            assert listed(playlist, ahead) == (13, 11.2, 1.2, 13)
        trend = progress.stat_trend(con, "2v2", "all", key, now)
        assert (trend["total"], trend["n"], trend["recent"]) == (12, 12, 10.0)
    finally:
        con.close()


def test_positioning_trend_excludes_abandoned_and_session_line_counts_live():
    con = _mem_db()
    g1 = db.insert_game(con, {
        "path": "g1.replay", "player_id": "Epic:owner", "played_at": "2026-12-20 18-05-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "G1", "game_key": "guid:G1|Epic:owner",
        "percent_behind_ball": 70.0,
    })
    g2 = db.insert_game(con, {
        "path": "g2.replay", "player_id": "Epic:owner", "played_at": "2026-12-20 18-20-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 0,
        "own_score": 0, "opp_score": 3, "active_seconds": 290.0,
        "match_guid": "G2", "game_key": "guid:G2|Epic:owner",
        "percent_behind_ball": 10.0,
    })
    g3 = db.insert_game(con, {
        "path": "g3.replay", "player_id": "Epic:owner", "played_at": "2026-12-20 18-30-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 3, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": "G3", "game_key": "guid:G3|Epic:owner",
        "percent_behind_ball": 75.0,
    })
    db.insert_match(con, "G2", "2026-12-20T18:20:00+00:00", "2v2", 11, 0, 3, None, "abandoned", "test", "Epic:owner")
    db.link_match(con, "G2", g2, 11)
    con.commit()

    # Abandoned game g2 is excluded from positioning trend
    cur = con.cursor()
    cur.row_factory = db.sqlite3.Row
    game3 = dict(cur.execute("SELECT * FROM games WHERE id = ?", (g3,)).fetchone())
    trends = report_data._trends(con, game3, {}, ("percent_behind_ball",))
    assert trends[0]["values"] == [70.0, 75.0]

    # session_line includes live-only matches in game number and W-L
    live_mid = {
        "match_guid": "LIVE_MID", "ended_at": datetime(2026, 12, 20, 18, 12, tzinfo=timezone.utc),
        "playlist_id": 11, "won": 1,
    }
    rows = [
        {"id": g1, "played_at": "2026-12-20 18-05-00", "won": 1},
        {"id": g3, "played_at": "2026-12-20 18-30-00", "won": 1},
    ]
    line = report.session_line(rows, g3, abandoned=frozenset(), live=[live_mid])
    assert "game 3 of 3" in line and "3W 0L" in line

    # debrief._session honors configured playlists when counting live-only matches
    t_start = focus.try_local("2026-12-20 18-00-00")
    t_mid = focus.try_local("2026-12-20 18-15-00")
    t_end = focus.try_local("2026-12-20 18-45-00")
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        (t_start.isoformat(timespec="seconds"), t_end.isoformat(timespec="seconds")),
    )
    db.insert_match(
        con, "CAS_LIVE", t_mid.isoformat(timespec="seconds"), "2v2", 1, 2, 0, 1, "win", "test", "Epic:owner",
    )
    con.commit()
    from types import SimpleNamespace
    sess_default = debrief._session(con, g3, cfg=SimpleNamespace(playlists=[11, 13]))
    sess_with_casual = debrief._session(con, g3, cfg=SimpleNamespace(playlists=[1, 11, 13]))
    assert sess_default is not None and sess_with_casual is not None
    assert sess_default["game"] == 3 and sess_with_casual["game"] == 4


def test_owner_stat_keys_respects_picked_account():
    from backpost import stats_store
    con = _mem_db()
    for i in range(4):
        mk = stats_store.match_key(f"p1_{i}")
        db.insert_game(con, {
            "path": f"p1_{i}.replay", "player_id": "Epic:acct1", "played_at": f"2026-12-20 18-0{i}-00",
            "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
            "own_score": 2, "opp_score": 1, "active_seconds": 290.0,
            "match_guid": mk, "game_key": f"guid:{mk}|Epic:acct1",
        })
        con.execute(
            "INSERT INTO stat_values (match_key, player, stat_key, value, source, source_version, is_owner, written_at) "
            "VALUES (?, 'Epic:acct1', 'movement.percent_supersonic_speed', 14.0, 'site_aligned', 1, 1, '2026-12-20T18:10:00+00:00')",
            (mk,),
        )
    mk2 = stats_store.match_key("p2_0")
    db.insert_game(con, {
        "path": "p2_0.replay", "player_id": "Epic:acct2", "played_at": "2026-12-20 19-00-00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1,
        "own_score": 3, "opp_score": 1, "active_seconds": 290.0,
        "match_guid": mk2, "game_key": f"guid:{mk2}|Epic:acct2",
    })
    con.execute(
        "INSERT INTO stat_values (match_key, player, stat_key, value, source, source_version, is_owner, written_at) "
        "VALUES (?, 'Epic:acct2', 'movement.percent_high_air', 7.2, 'site_aligned', 1, 1, '2026-12-20T19:05:00+00:00')",
        (mk2,),
    )
    con.commit()
    k1 = stat_list.owner_stat_keys(con, "2v2", player_ids=["Epic:acct1"])["stats"]
    k2 = stat_list.owner_stat_keys(con, "2v2", player_ids=["Epic:acct2"])["stats"]
    assert "movement.percent_supersonic_speed" in k1 and "movement.percent_high_air" not in k1
    assert "movement.percent_high_air" in k2 and "movement.percent_supersonic_speed" not in k2
