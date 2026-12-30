"""Fast tests for the data-and-disk read paths."""
from __future__ import annotations

import copy
import inspect
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import (
    app,
    backup,
    brand,
    config,
    db,
    debrief,
    focus,
    highlights,
    journal,
    launchlog,
    leaks,
    lobby,
    matches,
    pipeline,
    progress,
    replay_fetch,
    report,
    site_stats,
    stat_list,
    stat_views,
    stats_store,
    timeutil,
    watcher,
)


def _insert_game(con, *, idx: int, player_id: str = "Epic:owner1", playlist_id: int = 11,
                 played_at: str | None = None, won: int = 1, match_guid: str | None = None,
                 score: float = 400.0, goals: float = 2.0, shots: float = 4.0, saves: float = 1.0,
                 assists: float = 1.0) -> int:
    when = played_at or f"2026-11-{(idx % 28) + 1:02d} 18:{idx % 60:02d}:00"
    guid = match_guid if match_guid is not None else f"{idx:032X}"
    game = {
        "path": f"C:/demos/g{idx}.replay",
        "player_id": player_id,
        "played_at": when,
        "playlist_id": playlist_id,
        "team_size": 2 if playlist_id == 11 else 3,
        "duration_s": 310.0,
        "won": won,
        "own_score": 3 if won else 1,
        "opp_score": 1 if won else 3,
        "active_seconds": 300.0,
        "score": score,
        "goals": goals,
        "shots": shots,
        "saves": saves,
        "assists": assists,
        "percent_behind_ball": 72.0 + (idx % 5),
        "percent_zero_boost": 8.0 + (idx % 3),
        "percent_supersonic_speed": 14.0 + (idx % 4),
        "avg_speed": 1500.0 + idx,
        "percent_defensive_half": 48.0 + (idx % 4),
        "bcpm": 380.0 + idx,
        "amount_stolen": 250.0 + idx,
        "match_guid": guid,
        "game_key": f"guid:{guid}|{player_id}",
    }
    return db.insert_game(con, game)


def _write_site_stats(con, match_key: str, owner_id: str = "Epic:owner1", *, score: float = 400.0,
                      speed: float = 1500.0, supersonic: float = 15.0, boost_collected: float = 5100.0) -> None:
    rows = [
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "movement.avg_speed", "value": speed},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "positioning.percent_behind_ball", "value": 72.0},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "movement.percent_supersonic_speed", "value": supersonic},
        {"player": "Epic:mate1", "name": "Mate", "team": 0, "is_owner": False,
         "key": "movement.avg_speed", "value": 1400.0},
        {"player": stats_store.MATCH_PLAYER, "key": site_stats.PLAY_KEY, "value": 300.0},
    ]
    stats_store.write_stats(con, match_key, rows, site_stats.SOURCE, "test-1")
    subtr_rows = [
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True, "key": "core.score", "value": score},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True, "key": "core.goals", "value": 2.0},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True, "key": "core.shots", "value": 4.0},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True, "key": "core.saves", "value": 1.0},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "boost.small_pads_stolen", "value": 4.0},
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "boost.amount_collected", "value": boost_collected},
        {"player": "Epic:mate1", "name": "Mate", "team": 0, "is_owner": False, "key": "core.score", "value": 300.0},
    ]
    stats_store.write_stats(con, match_key, subtr_rows, "subtr", "test-1")


# --- ReplayNotice.tick + ReplayFetcher.arrived ---

def test_replay_notice_skips_arrived_while_held():
    now = [100.0]
    rl_up = [True]
    arrived_calls = []
    arrived_set = {"G1"}
    fetcher = SimpleNamespace(closing=lambda: False)
    notice = watcher.ReplayNotice(
        builtin=True,
        clock=lambda: now[0],
        wall=lambda: 1700000000.0,
        log=lambda _line: None,
        rl_running=lambda: rl_up[0],
        fetcher=fetcher,
        arrived=lambda g: (arrived_calls.append(g) or (g in arrived_set)),
    )
    # Empty _due returns immediately without checking rl_running/arrived
    assert notice.tick(None) == []
    assert arrived_calls == []

    for i in range(1, 7):
        notice.match_ended(SimpleNamespace(match_guid=f"G{i}", owner_team=0, abandoned=False,
                                           ended_early=False, player_count=4, playlist_id=11))
    # While RL runs (hold=True), tick must not call arrived() for any due match
    now[0] = 500.0
    assert notice.tick(None) == []
    assert arrived_calls == []

    # Once RL exits and close fetch finishes, tick checks arrived(), clears G1, reports G2..G6
    rl_up[0] = False
    lines = notice.tick(None)
    assert len(arrived_calls) == 6
    assert len(lines) == 5
    assert notice.tick(None) == []


def test_fetcher_arrived_uses_readonly_and_finds_match(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    con = db.connect(db_path)
    con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                ("AAAA1111BBBB2222", "2026-11-20T12:00:00+00:00", str(tmp_path / "a.replay")))
    _insert_game(con, idx=1, match_guid="CCCC3333DDDD4444")
    con.commit()
    con.close()

    ro_calls = []
    rw_calls = []
    orig_ro = db.connect_readonly
    orig_rw = db.connect
    monkeypatch.setattr(db, "connect_readonly", lambda *a, **kw: (ro_calls.append(a[0]) or orig_ro(*a, **kw)))
    monkeypatch.setattr(db, "connect", lambda *a, **kw: (rw_calls.append(a[0]) or orig_rw(*a, **kw)))

    fetcher = replay_fetch.ReplayFetcher(config.Config(player_ids=["Epic:owner1"]), tmp_path / "demos", db_path)
    assert fetcher.arrived("aaaa-1111-bbbb-2222") is True
    assert fetcher.arrived("CCCC3333DDDD4444") is True
    assert fetcher.arrived("EEEE5555FFFF6666") is False
    assert len(ro_calls) == 3
    assert rw_calls == []

    missing_fetcher = replay_fetch.ReplayFetcher(config.Config(player_ids=["Epic:owner1"]),
                                                 tmp_path / "demos", tmp_path / "none.db")
    assert missing_fetcher.arrived("AAAA1111BBBB2222") is False


# --- lobby.numbers covering-index roster lookup ---

def test_lobby_numbers_uses_covering_index_and_matches_history(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    con = db.connect(db_path)
    now_ts = 1764000000.0
    for i, (guid, outcome, mate_team) in enumerate([("M1", "win", 0), ("M2", "loss", 1), ("M3", "abandoned", 0)], 1):
        ended_iso = datetime.fromtimestamp(now_ts - i * 86400, timezone.utc).isoformat(timespec="seconds")
        db.insert_match(con, guid, ended_iso, "2v2", 11, 3 if outcome == "win" else 1, 1,
                        1 if outcome == "win" else 0, outcome, "v1", "Epic:owner1")
        roster_data = json.dumps({"MatchGuid": guid, "Players": [
            {"PrimaryId": "Epic|owner1|0", "TeamNum": 0},
            {"PrimaryId": "Epic|peer1|0", "TeamNum": mate_team},
        ]})
        db.insert_live_event(con, guid, now_ts - i * 86400 - 20, "BallHit", "{}", "stats_api")
        db.insert_live_event(con, guid, now_ts - i * 86400 - 10, "UpdateState", roster_data, "stats_api")
        db.insert_live_event(con, guid, now_ts - i * 86400 - 5, "MatchEnded", "{}", "stats_api")
        # Post-end UpdateState with swapped team must be ignored
        after_end = json.dumps({"MatchGuid": guid, "Players": [
            {"PrimaryId": "Epic|owner1|0", "TeamNum": 0},
            {"PrimaryId": "Epic|peer1|0", "TeamNum": 1 - mate_team},
        ]})
        db.insert_live_event(con, guid, now_ts - i * 86400 - 1, "UpdateState", after_end, "stats_api")
    con.commit()
    con.close()

    traced: list[str] = []
    orig_connect = lobby.sqlite3.connect

    def tracing_connect(*args, **kwargs):
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(traced.append)
        return c

    monkeypatch.setattr(lobby.sqlite3, "connect", tracing_connect)
    res = lobby.numbers(db_path, ["Epic:owner1"], [
        {"id": "Epic|owner1|0", "owner": True},
        {"id": "Epic|peer1|0", "owner": False},
    ], guid="CURRENT", now=now_ts)
    peer = res["players"]["Epic|peer1|0"]
    assert peer is not None
    assert peer["with"] == {"games": 1, "wins": 1, "losses": 0}
    assert peer["against"] == {"games": 1, "wins": 0, "losses": 1}

    json_each_sqls = [s for s in traced if "json_each" in s]
    assert json_each_sqls, traced
    assert all("rowid IN" in s for s in json_each_sqls), json_each_sqls
    assert not any("SELECT DISTINCT match_guid" in s for s in traced), traced

    ro = db.connect_readonly(db_path)
    try:
        plans = []
        live_stmts = [s for s in traced if s.lstrip().upper().startswith("SELECT") and "live_events" in s]
        assert live_stmts, traced
        for stmt in live_stmts:
            plan = [r[3] for r in ro.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
            plans.extend(plan)
            assert not any("SCAN " in p and "VIRTUAL TABLE" not in p for p in plan), (stmt, plan)
        assert any("live_events_key" in p for p in plans), plans
    finally:
        ro.close()

    # Fallback path (lobby._rosters): a ledger match with legacy unnormalised live_events GUID
    # (raw INSERT bypasses db.insert_live_event normalisation), plus a match with no live_events rows.
    wcon = db.connect(db_path)
    ended_iso = datetime.fromtimestamp(now_ts - 4 * 86400, timezone.utc).isoformat(timespec="seconds")
    db.insert_match(wcon, "M4AABBCC", ended_iso, "2v2", 11, 3, 1, 1, "win", "v1", "Epic:owner1")
    db.insert_match(wcon, "M5NOROSTER", ended_iso, "2v2", 11, 1, 3, 0, "loss", "v1", "Epic:owner1")
    alt_guid = "m4-aa-bb-cc"
    alt_roster = json.dumps({"MatchGuid": alt_guid, "Players": [
        {"PrimaryId": "Epic|owner1|0", "TeamNum": 0},
        {"PrimaryId": "Epic|peer1|0", "TeamNum": 0},
    ]})
    alt_after = json.dumps({"MatchGuid": alt_guid, "Players": [
        {"PrimaryId": "Epic|owner1|0", "TeamNum": 0},
        {"PrimaryId": "Epic|peer1|0", "TeamNum": 1},
    ]})
    wcon.executemany(
        "INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, ?, ?, ?)",
        [
            (alt_guid, now_ts - 4 * 86400 - 10, "UpdateState", alt_roster, "stats_api"),
            (alt_guid, now_ts - 4 * 86400 - 5, "MatchEnded", "{}", "stats_api"),
            (alt_guid, now_ts - 4 * 86400 - 1, "UpdateState", alt_after, "stats_api"),
        ],
    )
    wcon.commit()
    wcon.close()

    traced.clear()
    res_fb = lobby.numbers(db_path, ["Epic:owner1"], [
        {"id": "Epic|owner1|0", "owner": True},
        {"id": "Epic|peer1|0", "owner": False},
    ], guid="CURRENT", now=now_ts)
    peer_fb = res_fb["players"]["Epic|peer1|0"]
    assert peer_fb is not None
    assert peer_fb["with"] == {"games": 2, "wins": 2, "losses": 0}
    assert peer_fb["against"] == {"games": 1, "wins": 0, "losses": 1}

    distinct_sqls = [s for s in traced if "SELECT DISTINCT match_guid FROM live_events" in s]
    assert len(distinct_sqls) == 1, traced  # one read of the live ids for the call, however many players
    ro = db.connect_readonly(db_path)
    try:
        fb_plans = []
        fb_live_stmts = [s for s in traced if s.lstrip().upper().startswith("SELECT") and "live_events" in s]
        for stmt in fb_live_stmts:
            plan = [r[3] for r in ro.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
            fb_plans.extend(plan)
            assert not any("SCAN " in p and "VIRTUAL TABLE" not in p for p in plan), (stmt, plan)
        assert any("live_events_key" in p for p in fb_plans), fb_plans
    finally:
        ro.close()


def test_lobby_numbers_hidden_skips_history_queries(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    con = db.connect(db_path)
    now_ts = 1764000000.0
    ended_iso = datetime.fromtimestamp(now_ts - 600, timezone.utc).isoformat(timespec="seconds")
    db.insert_match(con, "M1", ended_iso, "2v2", 11, 3, 1, 1, "win", "v1", "Epic:owner1")
    db.insert_match(con, "CAS1", ended_iso, "2v2", 2, 2, 1, 1, "win", "v1", "Epic:owner1")
    roster_data = json.dumps({"MatchGuid": "M1", "Players": [
        {"PrimaryId": "Epic|owner1|0", "TeamNum": 0},
        {"PrimaryId": "Epic|peer1|0", "TeamNum": 1},
    ]})
    db.insert_live_event(con, "M1", now_ts - 610, "UpdateState", roster_data, "stats_api")
    db.insert_live_event(con, "M1", now_ts - 605, "MatchEnded", "{}", "stats_api")
    con.commit()
    con.close()

    traced: list[str] = []
    orig_connect = lobby.sqlite3.connect

    def tracing_connect(*args, **kwargs):
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(traced.append)
        return c

    monkeypatch.setattr(lobby.sqlite3, "connect", tracing_connect)
    players = [{"id": "Epic|owner1|0", "owner": True}, {"id": "Epic|peer1|0", "owner": False}]

    # No open run: hidden skips both matches and live_events completely
    res = lobby.numbers(db_path, ["Epic:owner1"], players, guid="CURRENT", now=now_ts, records="hidden")
    assert res == {"players": {"Epic|peer1|0": None}, "session": None}
    assert not any("matches" in s for s in traced), traced
    assert not any("live_events" in s for s in traced), traced

    # Session scope with no open run also skips both matches and live_events
    traced.clear()
    res_sess = lobby.numbers(db_path, ["Epic:owner1"], players, guid="CURRENT", now=now_ts, records="session")
    assert res_sess == {"players": {"Epic|peer1|0": None}, "session": None}
    assert not any("matches" in s for s in traced), traced
    assert not any("live_events" in s for s in traced), traced

    # With an open run: hidden still skips live_events (no With/Vs history read), while owner's Session counts all
    wcon = db.connect(db_path)
    run_iso = datetime.fromtimestamp(now_ts - 3600, timezone.utc).isoformat(timespec="seconds")
    wcon.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')", (run_iso,))
    wcon.commit()
    wcon.close()

    traced.clear()
    res_open = lobby.numbers(db_path, ["Epic:owner1"], players, guid="CURRENT", now=now_ts, records="hidden")
    assert res_open == {"players": {"Epic|peer1|0": None}, "session": {"wins": 2, "losses": 0}}
    assert not any("live_events" in s for s in traced), traced
    assert not any("playlist" in s for s in traced), traced

    # Session scope with open run uses covering index live_events_key and no full scan of live_events
    traced.clear()
    res_sess_open = lobby.numbers(db_path, ["Epic:owner1"], players, guid="CURRENT", now=now_ts, records="session")
    assert res_sess_open["players"]["Epic|peer1|0"]["against"] == {"games": 1, "wins": 1, "losses": 0}
    assert res_sess_open["session"] == {"wins": 2, "losses": 0}
    ro = db.connect_readonly(db_path)
    try:
        sess_live_stmts = [s for s in traced if s.lstrip().upper().startswith("SELECT") and "live_events" in s]
        assert sess_live_stmts, traced
        sess_plans = []
        for stmt in sess_live_stmts:
            plan = [r[3] for r in ro.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
            sess_plans.extend(plan)
            assert not any("SCAN " in p and "VIRTUAL TABLE" not in p for p in plan), (stmt, plan)
        assert any("live_events_key" in p for p in sess_plans), sess_plans
    finally:
        ro.close()

    # LobbyView under hidden: zero With/Vs history statements across loading, ready, and failed states
    traced.clear()
    sink, posted, pending = [], [], []
    match_info = {
        "event": "match", "guid": "CURRENT", "playlist": 11, "owner_team": 0, "auto": True,
        "db_path": str(db_path), "owner_ids": ["Epic:owner1"],
        "players": [{"id": "Epic|owner1|0", "name": "Owner", "team": 0, "owner": True},
                    {"id": "Epic|peer1|0", "name": "Peer", "team": 1, "owner": False}],
    }
    view = lobby.LobbyView(sink=sink.append, settings=lambda: {**lobby.DEFAULT_SETTINGS, "records": "hidden"},
                           post=posted.append, runner=pending.append)
    view.on_watch(match_info)
    assert sink[-1]["data"]["state"] == "loading" and sink[-1]["data"]["records"] == "hidden"
    assert traced == []
    pending.pop()()
    view.on_watch(posted.pop()[1])
    assert sink[-1]["data"]["state"] == "ready" and sink[-1]["data"]["records"] == "hidden"
    assert sink[-1]["data"]["session"] == {"wins": 2, "losses": 0}
    assert all("met" not in p for t in sink[-1]["data"]["teams"] for p in t["players"])
    assert not any("live_events" in s for s in traced), traced
    assert not any("playlist" in s for s in traced), traced

    # Failed state (missing DB): still no history statements, no met, session None
    traced.clear()
    view.on_watch({**match_info, "guid": "NEXT", "db_path": str(tmp_path / "missing.db")})
    pending.pop()()
    view.on_watch(posted.pop()[1])
    assert sink[-1]["data"]["state"] == "failed" and sink[-1]["data"]["records"] == "hidden"
    assert sink[-1]["data"]["session"] is None
    assert all("met" not in p for t in sink[-1]["data"]["teams"] for p in t["players"])
    assert not any("live_events" in s for s in traced), traced


# --- stat_list._ALL_ROWS single-pass scan ---

def test_all_rows_single_scan():
    con = db.connect(":memory:")
    _write_site_stats(con, "M001", score=550.0, boost_collected=5100.0)
    con.commit()

    plan = [r[3] for r in con.execute(
        f"EXPLAIN QUERY PLAN {stat_list._ALL_ROWS}",
        (*stat_list._INPUT_KEYS, stats_store.MATCH_PLAYER, stat_list.PLAY)).fetchall()]
    scans = [p for p in plan if "SCAN stat_values" in p]
    assert len(scans) == 1

    vals = stat_list.owner_match_values(con, None)
    assert "M001" in vals
    assert vals["M001"]["core.score"] == 550.0
    assert round(vals["M001"]["boost.bcpm"], 1) == 400.0


def _full_scans(con, sqls, table):
    """The traced statements whose query plan scans `table` in full (no index)."""
    out = []
    for stmt in sqls:
        plan = [r[3] for r in con.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
        if any(p.startswith(f"SCAN {table}") for p in plan):
            out.append(stmt)
    return out


# --- batched stat_values queries in stat_list ---

def _statements(con, fn):
    """Run fn() with every statement it sends to con traced; returns (fn's result, the traced SQL texts)."""
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        result = fn()
    finally:
        con.set_trace_callback(None)
    return result, seen


def _batch_world(n):
    con = db.connect(":memory:")
    gids, keys, owners = [], [], {}
    for i in range(1, n + 1):
        gid = _insert_game(con, idx=i)
        mk = f"{i:032X}"
        _write_site_stats(con, mk, score=300.0 + i * 10, speed=1400.0 + i)
        gids.append(gid)
        keys.append(mk)
        owners[mk] = "Epic:owner1"
    con.commit()
    return con, gids, keys, owners


def test_stat_list_batched_queries():
    """The batched stat reads send the same few statements at 3 matches and at 25 (bounded work, not a query per
    match), and return one row per match."""
    counts = {}
    for n in (3, 25):
        con, gids, keys, owners = _batch_world(n)
        mv, mv_sql = _statements(con, lambda: stat_list.owner_match_values(con, keys))
        gv, gv_sql = _statements(con, lambda: stat_list.owner_game_values(con, owners))
        summary, sum_sql = _statements(con, lambda: stat_list.owner_summary(con, gids))
        assert len(mv) == n and len(gv) == n and summary["games"] == n
        assert gv[keys[0]]["core.score"] == 300.0 + 1 * 10
        counts[n] = (len(mv_sql), len(gv_sql), len(sum_sql))
        con.close()
    assert counts[3] == counts[25], counts
    # A constant bound: one read per owner, one per table, no per-match query; the summary's own rank takes up to three
    # more (the account's readings, whether any reading names an account, the readings that name none).
    assert max(counts[25][:2]) <= 3 and counts[25][2] <= 2 + 3, counts


def test_owner_game_values_binds_player_on_primary_key():
    con = db.connect(":memory:")
    owners = {}
    for i in range(1, 11):
        mk = f"{i:032X}"
        owner_id = "Epic:owner1" if i <= 6 else "Steam:owner2"
        _insert_game(con, idx=i, player_id=owner_id, match_guid=mk)
        _write_site_stats(con, mk, owner_id=owner_id, score=300.0 + i * 10, boost_collected=5100.0)
        owners[mk] = owner_id
    # A match where the player's rows are not flagged as owner must be excluded
    mk_unflagged = f"{99:032X}"
    stats_store.write_stats(con, mk_unflagged, [
        {"player": "Epic:owner1", "name": "Other", "team": 1, "is_owner": False, "key": "core.score", "value": 999.0},
    ], "subtr", "test-1")
    owners[mk_unflagged] = "Epic:owner1"
    con.commit()

    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    got = stat_list.owner_game_values(con, owners)
    con.set_trace_callback(None)

    stat_sqls = [s for s in sqls if "FROM stat_values" in s]
    assert len(stat_sqls) == 3  # 2 distinct owners + 1 batched MATCH_PLAYER play-time query
    for stmt in stat_sqls:
        assert "AND player =" in stmt, stmt
        assert "is_owner = 1 OR" not in stmt, stmt
        plan = [r[3] for r in con.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
        assert any("USING PRIMARY KEY" in p and "player=?" in p for p in plan), (stmt, plan)
        assert not any("SCAN stat_values" in p for p in plan), (stmt, plan)

    assert mk_unflagged not in got
    assert len(got) == 10
    expected = stat_list.owner_match_values(con, [k for k in owners if k != mk_unflagged])
    assert got == expected
    assert round(got[f"{1:032X}"]["boost.bcpm"], 1) == 400.0
    con.close()


# --- abandoned_ids fast path + reuse across callers ---

def test_abandoned_ids_fast_and_reused():
    con = db.connect(":memory:")
    g1 = _insert_game(con, idx=1, match_guid="AAAA1111BBBB2222")
    g2 = _insert_game(con, idx=2, match_guid="CCCC3333DDDD4444")
    _write_site_stats(con, "AAAA1111BBBB2222")
    _write_site_stats(con, "CCCC3333DDDD4444")
    con.commit()

    sqls = []
    con.set_trace_callback(sqls.append)
    assert matches.abandoned_ids(con) == set()
    # Zero abandoned rows -> never touches games
    assert not any("FROM games" in s for s in sqls)

    # Progress and stat_views each query abandoned matches at most once
    sqls.clear()
    progress.progress(con, "2v2", "all")
    assert sum(1 for s in sqls if "outcome = 'abandoned'" in s) <= 1

    sqls.clear()
    stat_views._read_games(con)
    assert sum(1 for s in sqls if "outcome = 'abandoned'" in s) <= 1
    con.set_trace_callback(None)

    # Now mark g1 abandoned by game_id and g2 abandoned by hyphenated match_guid
    db.insert_match(con, "XXXX", "2026-11-01T18:00:00+00:00", "2v2", 11, 0, 1, 0, "abandoned", "v1", "Epic:owner1")
    con.execute("UPDATE matches SET game_id = ? WHERE match_guid = 'XXXX'", (g1,))
    db.insert_match(con, "cccc-3333-dddd-4444", "2026-11-02T18:00:00+00:00", "2v2", 11, 0, 1, 0,
                    "abandoned", "v1", "Epic:owner1")
    con.commit()
    assert matches.abandoned_ids(con) == {g1, g2}


# --- home_insights, debrief._rows, match_detail, match_list ---

def test_home_insights_single_wins_query():
    con = db.connect(":memory:")
    for i in range(1, 23):
        _insert_game(con, idx=i, won=1, played_at=f"2026-11-{i:02d} 18:00:00")
    target_id = _insert_game(con, idx=23, won=0, played_at="2026-11-23 18:00:00")
    con.commit()
    con.row_factory = None
    cur = con.cursor()
    cur.row_factory = __import__("sqlite3").Row
    game = dict(cur.execute("SELECT * FROM games WHERE id = ?", (target_id,)).fetchone())

    sqls = []
    con.set_trace_callback(sqls.append)
    res = matches.home_insights(con, game)
    con.set_trace_callback(None)

    avg_queries = [s for s in sqls if "AVG(" in s and "FROM games" in s]
    assert len(avg_queries) == 1  # one wins read for 22 wins, however many metrics the tiles show
    assert len(res["stats"]) == len([m for m in matches.INSIGHT_METRICS if m in matches.TILE_KEYS])
    assert all(s["wins_n"] == 22 and s["wins_avg"] is not None for s in res["stats"])


def test_debrief_rows_single_series_query():
    con = db.connect(":memory:")
    gids = [_insert_game(con, idx=i, played_at=f"2026-11-{i:02d} 18:00:00", score=300.0 + i * 20)
            for i in range(1, 7)]
    con.commit()
    cur = con.cursor()
    cur.row_factory = __import__("sqlite3").Row
    game = dict(cur.execute("SELECT * FROM games WHERE id = ?", (gids[-1],)).fetchone())

    sqls = []
    con.set_trace_callback(sqls.append)
    rows = debrief._rows(con, game, None)
    con.set_trace_callback(None)

    series_queries = [s for s in sqls if "ORDER BY played_at DESC, id DESC LIMIT" in s]
    assert len(series_queries) == 1  # one series read for six games, not one per game
    score_row = next(r for r in rows if r["key"] == "score")
    expected = report.last_series(con, game, "score")
    assert score_row["last_series"] == [round(float(v), 4) for v in expected]


def test_match_detail_single_games_scan_and_shared_own_values(tmp_path, monkeypatch):
    con = db.connect(":memory:")
    gids = []
    for i in range(1, 8):
        gid = _insert_game(con, idx=i, played_at=f"2026-11-{i:02d} 18:00:00", score=300.0 + i * 20)
        _write_site_stats(con, f"{i:032X}", score=300.0 + i * 20, speed=1500.0 + i * 10)
        gids.append(gid)
    con.commit()

    own_calls = []
    orig_own = highlights.own_values
    monkeypatch.setattr(highlights, "own_values", lambda *a, **kw: (own_calls.append(1) or orig_own(*a, **kw)))

    sqls = []
    con.set_trace_callback(sqls.append)
    detail = matches.match_detail(con, gids[-1], tmp_path)
    con.set_trace_callback(None)

    assert detail["ok"] is True
    assert detail["hero"]["older"] == gids[-2]
    assert detail["hero"]["newer"] is None
    assert len(own_calls) == 1
    full_order_scans = [s for s in sqls if "FROM games" in s and "ORDER BY played_at, id" in s and "WHERE" not in s]
    assert len(full_order_scans) == 0


def test_match_list_reuses_run_state_for_live_only(tmp_path):
    con = db.connect(":memory:")
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                ("2026-11-20T18:00:00+00:00", "2026-11-20T19:00:00+00:00", "ready"))
    for i in range(1, 5):
        db.insert_match(con, f"LIVE{i:028X}", f"2026-11-20T18:{i * 10:02d}:00+00:00",
                        "2v2", 11, 2, 1, 1, "win", "v1", "Epic:owner1")
    con.commit()

    sqls = []
    con.set_trace_callback(sqls.append)
    res = matches.match_list(con, tmp_path)
    con.set_trace_callback(None)

    assert res["ok"] is True
    session_scans = [s for s in sqls if "FROM rl_sessions" in s]
    assert len(session_scans) == 1  # one session read for four live-only matches


# --- watcher.repair_unreported single games query ---

def test_repair_unreported_single_games_query(tmp_path, monkeypatch):
    con = db.connect(":memory:")
    for i in range(1, 16):
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (f"2026-11-{i:02d}T17:00:00+00:00", f"2026-11-{i:02d}T19:00:00+00:00", "ready"))
        gid = _insert_game(con, idx=i, played_at=f"2026-11-{i:02d} 18:00:00")
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                    (f"{i:032X}", f"2026-11-{i:02d}T19:05:00+00:00", f"C:/demos/g{i}.replay"))
        if i < 15:
            p = tmp_path / "debrief" / f"{gid}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}", encoding="utf-8")
    con.commit()

    processed = []
    monkeypatch.setattr(pipeline, "process_game", lambda _cfg, _con, path, **_kw: processed.append(str(path)))

    sqls = []
    con.set_trace_callback(sqls.append)
    done = watcher.repair_unreported(config.Config(player_ids=["Epic:owner1"]), con, reports_dir=tmp_path,
                                     log=lambda _m: None)
    con.set_trace_callback(None)

    assert len(done) == 1
    assert len(processed) == 1
    games_queries = [s for s in sqls if "FROM games" in s]
    assert len(games_queries) == 1  # one games read for fifteen unreported runs


# --- focus.run_pending + replay_fetch._missing ---

def test_run_pending_indexed_and_skips_full_path_scan(tmp_path):
    con = db.connect(":memory:")
    replay_file = tmp_path / "done.replay"
    replay_file.write_bytes(b"x")
    con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                ("AAAA1111", "2026-11-20T18:35:00+00:00", str(replay_file)))
    db.mark_replay(con, replay_file, "game", None, 1)
    db.insert_match(con, "AAAA1111", "2026-11-20T18:20:00+00:00", "2v2", 11, 2, 1, 1, "win", "v1", "Epic:owner1")
    con.commit()

    sqls = []
    con.set_trace_callback(sqls.append)
    # Open window (until=None) and closed window (until set)
    assert focus.run_pending(con, "2026-11-20T18:30:00+00:00", None, started_at="2026-11-20T18:00:00+00:00") == []
    assert focus.run_pending(con, "2026-11-20T18:30:00+00:00", "2026-11-20T18:32:00+00:00",
                             started_at="2026-11-20T18:00:00+00:00") == []
    con.set_trace_callback(None)

    assert _full_scans(con, sqls, "replays") == [] and _full_scans(con, sqls, "games") == []


def test_run_pending_normcase_lookup_and_pending_poll_skips_full_scan(tmp_path):
    con = db.connect(":memory:")
    # 1) Stored under normcase (lowercase on Windows) while fetched_replays has mixed case:
    #    decided by the second exact lookup without the full replays/games path read.
    sub = tmp_path / "MixedCase"
    sub.mkdir()
    done_file = sub / "DoneMatch.replay"
    done_file.write_bytes(b"done")
    norm_done = os.path.normcase(os.path.abspath(str(done_file)))
    con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                ("BBBB2222", "2026-11-20T18:35:00+00:00", str(done_file)))
    con.execute("INSERT INTO replays (path, status) VALUES (?, 'game')", (norm_done,))
    con.commit()

    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    assert focus.run_pending(con, "2026-11-20T18:30:00+00:00", None) == []
    con.set_trace_callback(None)
    for table in ("replays", "games", "fetched_replays"):
        assert _full_scans(con, sqls, table) == [], (table, sqls)

    # 2) One genuinely pending file waiting for analysis: poll 2 must not re-run the full path read.
    pending_file = sub / "PendingMatch.replay"
    pending_file.write_bytes(b"pending")
    con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                ("CCCC3333", "2026-11-20T18:36:00+00:00", str(pending_file)))
    con.commit()

    poll1: list[str] = []
    con.set_trace_callback(poll1.append)
    got1 = focus.run_pending(con, "2026-11-20T18:30:00+00:00", None)
    con.set_trace_callback(None)
    assert got1 == [str(pending_file)]

    poll2: list[str] = []
    con.set_trace_callback(poll2.append)
    got2 = focus.run_pending(con, "2026-11-20T18:30:00+00:00", None)
    con.set_trace_callback(None)
    assert got2 == [str(pending_file)]
    reads = [s for s in poll2 if "COUNT(*)" not in s]  # the fingerprint counts rows; it reads no paths
    for table in ("replays", "games", "fetched_replays"):
        assert _full_scans(con, reads, table) == [], (table, poll2)
    assert len(poll2) < len(poll1), (len(poll2), len(poll1))

    # 3) Once marked under an alternate casing/slash variant, the cache invalidates and clears it.
    alt_path = str(pending_file).replace("\\", "/").upper()
    con.execute("INSERT INTO replays (path, status) VALUES (?, 'game')", (alt_path,))
    con.commit()
    assert focus.run_pending(con, "2026-11-20T18:30:00+00:00", None) == []
    con.close()


def test_run_pending_cache_does_not_reuse_across_connections(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    sub = tmp_path / "MixedCase"
    sub.mkdir()
    pending_file = sub / "Match.replay"
    pending_file.write_bytes(b"pending")

    writer = db.connect(db_path)
    _insert_game(writer, idx=1)
    writer.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                   ("DDDD4444", "2026-11-20T18:35:00+00:00", str(pending_file)))
    writer.commit()
    writer.close()

    # Force identical id(con) across connections to reproduce address reuse after connection A closes
    # (PRAGMA data_version and total_changes also match on fresh read-only connections).
    monkeypatch.setattr(focus, "id", lambda _obj: 0xDEAD, raising=False)

    con_a = db.connect_readonly(db_path)
    try:
        assert focus.run_pending(con_a, "2026-11-20T18:30:00+00:00", None) == [str(pending_file)]
    finally:
        con_a.close()

    # Update games.path in place to a casing/slash variant that only the full path read matches,
    # leaving replays/games COUNT and MAX(rowid/id) unchanged.
    alt_path = str(pending_file).replace("\\", "/").upper()
    writer = db.connect(db_path)
    writer.execute("UPDATE games SET path = ? WHERE id = 1", (alt_path,))
    writer.commit()
    writer.close()

    con_b = db.connect_readonly(db_path)
    try:
        assert focus.run_pending(con_b, "2026-11-20T18:30:00+00:00", None) == []
    finally:
        con_b.close()


def test_run_pending_cache_drops_closed_connections(tmp_path):
    db_path = tmp_path / "backpost.db"
    sub = tmp_path / "MixedCase"
    sub.mkdir()
    pending_file = sub / "Pending.replay"
    pending_file.write_bytes(b"pending")

    writer = db.connect(db_path)
    _insert_game(writer, idx=1)
    writer.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                   ("EEEE5555", "2026-11-20T18:35:00+00:00", str(pending_file)))
    writer.commit()
    writer.close()

    con_live = db.connect_readonly(db_path)
    closed: list = []
    try:
        assert focus.run_pending(con_live, "2026-11-20T18:30:00+00:00", None) == [str(pending_file)]
        assert any(e[0] is con_live for e in focus._DONE_ALL_CACHE)

        # 20 short-lived connections open, populate the cache, and close; none may accumulate or evict con_live.
        for _ in range(20):
            con_short = db.connect_readonly(db_path)
            try:
                assert focus.run_pending(con_short, "2026-11-20T18:30:00+00:00", None) == [str(pending_file)]
                cached_cons = [e[0] for e in focus._DONE_ALL_CACHE]
                assert all(c not in cached_cons for c in closed)
            finally:
                con_short.close()
                closed.append(con_short)

        # A cache hit on the long-lived connection drops the final closed connection and skips the full path scan.
        sqls: list[str] = []
        con_live.set_trace_callback(sqls.append)
        assert focus.run_pending(con_live, "2026-11-20T18:30:00+00:00", None) == [str(pending_file)]
        con_live.set_trace_callback(None)

        reads = [s for s in sqls if "COUNT(*)" not in s]  # the fingerprint counts rows; it reads no paths
        for table in ("replays", "games", "fetched_replays"):
            assert _full_scans(con_live, reads, table) == [], (table, sqls)
        cached_cons = [e[0] for e in focus._DONE_ALL_CACHE]
        assert any(c is con_live for c in cached_cons)
        assert all(c not in cached_cons for c in closed)
    finally:
        con_live.close()


def test_fetcher_missing_bounds_matches_by_ended_at(tmp_path):
    con = db.connect(":memory:")
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                ("2026-11-20T18:00:00+00:00", "2026-11-20T19:00:00+00:00", "fetching"))
    sid = con.execute("SELECT id FROM rl_sessions").fetchone()[0]
    db.insert_match(con, "OLDMATCH", "2026-10-01T18:00:00+00:00", "2v2", 11, 2, 1, 1, "win", "v1", "Epic:owner1")
    con.commit()

    fetcher = replay_fetch.ReplayFetcher(config.Config(player_ids=["Epic:owner1"]), tmp_path / "demos", con)
    fetcher._closing.append(sid)

    sqls = []
    con.set_trace_callback(sqls.append)
    missing = fetcher._missing(con)
    con.set_trace_callback(None)

    assert missing == {}
    match_sqls = [s for s in sqls if "FROM matches" in s]
    assert len(match_sqls) == 1  # one read of the matches in the window, not one per session
    assert "ended_at >=" in match_sqls[0]
    # No candidate matches in window -> skipped fetched_replays and games entirely
    assert not any("FROM fetched_replays" in s for s in sqls)
    assert not any("FROM games" in s for s in sqls)


# --- pipeline leaks.recompute_if_changed + launchlog read_into cache ---

def test_pipeline_uses_recompute_if_changed(tmp_path, monkeypatch):
    con = db.connect(":memory:")
    cfg = config.Config(player_ids=["Epic:owner1"])
    benches = pipeline.bm.own_band(pipeline.bm.load(cfg), cfg, con)
    leaks.recompute(con, benches)

    called_recompute = []
    orig_recompute = leaks.recompute
    monkeypatch.setattr(leaks, "recompute", lambda *a, **kw: (called_recompute.append(1) or orig_recompute(*a, **kw)))

    replay_path = tmp_path / "m1.replay"
    replay_path.write_bytes(b"fake")
    fake_game = {
        "path": str(replay_path), "player_id": "Epic:owner1", "played_at": "2026-11-20 18:00:00",
        "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1, "own_score": 2, "opp_score": 1,
        "active_seconds": 300.0, "match_guid": "F1400001", "game_key": "guid:F1400001|Epic:owner1",
    }
    monkeypatch.setattr(pipeline.backfill, "process_known", lambda *_a, **_kw: (fake_game, "", None))
    monkeypatch.setattr(pipeline.replay_stats, "start", lambda *_a, **_kw: None)

    res = pipeline.process_game(cfg, con, replay_path, outputs=False)
    assert res.qualifying is True
    assert called_recompute == []


def test_launchlog_read_into_skips_unchanged_files(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    db.connect(db_path).close()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "Launch.log"
    log_file.write_text("[0001.00] Log: Log file open, 11/20/26 18:00:00\n", encoding="utf-8")

    reads = []
    orig_read = launchlog.read_file
    monkeypatch.setattr(launchlog, "read_file", lambda p: (reads.append(p.name) or orig_read(p)))

    assert launchlog.read_into(str(db_path), log_dir) is not None
    assert reads == ["Launch.log"]

    # Unchanged file is skipped on second read_into for the same DB
    assert launchlog.read_into(str(db_path), log_dir) is not None
    assert reads == ["Launch.log"]

    # Modifying the file invalidates the cache and reads it again
    log_file.write_text("[0001.00] Log: Log file open, 11/20/26 18:00:00\n[0002.00] Log: extra\n", encoding="utf-8")
    assert launchlog.read_into(str(db_path), log_dir) is not None
    assert reads == ["Launch.log", "Launch.log"]


# --- busy and missing database read errors (rows 1, 2, 4, 6, 7, 8, 11) ---

def _make_api(tmp_path: Path, *, create_db: bool = True, with_game: bool = False) -> tuple[app.Api, Path]:
    reports = tmp_path / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    demos = tmp_path / "demos"
    demos.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"player_ids: []\ndemos_dir: {json.dumps(str(demos))}\n", encoding="utf-8")
    db_path = tmp_path / brand.DB_NAME
    if create_db:
        con = db.connect(db_path)
        if with_game:
            _insert_game(con, idx=1)
            con.commit()
        con.close()
    api = app.Api(SimpleNamespace(), reports, cfg_path)
    api._read_timeout = 0.05
    return api, db_path


def test_is_missing_table_matches_only_sqlite_missing_table():
    con = sqlite3.connect(":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError) as exc_info:
            con.execute("SELECT * FROM missing_tbl")
        assert stat_list.is_missing_table(exc_info.value) is True
    finally:
        con.close()
    for msg in (
        "database is locked",
        "database is busy",
        "unable to open database file",
        "disk I/O error",
        "no such column: end_reason",
        "error: no such table: stat_values",
    ):
        assert stat_list.is_missing_table(sqlite3.OperationalError(msg)) is False, msg
    assert stat_list.is_missing_table(RuntimeError("no such table: stat_values")) is False


def test_readonly_busy_timeouts_share_two_second_constant(tmp_path, monkeypatch):
    assert journal.READ_TIMEOUT_S == 2.0
    assert inspect.signature(journal.open_read).parameters["timeout"].default == journal.READ_TIMEOUT_S
    assert inspect.signature(matches.latest_game_id).parameters["timeout"].default == journal.READ_TIMEOUT_S

    seen: list[tuple[str, float]] = []
    orig = db.connect_readonly

    def spy(path, timeout=2.0):
        seen.append((Path(path).name, timeout))
        return orig(path, timeout=timeout)

    monkeypatch.setattr(db, "connect_readonly", spy)
    reports = tmp_path / "reports"
    reports.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: []\n", encoding="utf-8")
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    _insert_game(con, idx=1)
    con.commit()
    con.close()

    api = app.Api(SimpleNamespace(), reports, cfg_path)
    journal.open_read(db_path).close()
    matches.latest_game_id(db_path)
    api._latest_card(1)
    api.matches()
    assert len(seen) >= 4
    assert all(timeout == journal.READ_TIMEOUT_S for _name, timeout in seen), seen


# --- Row 2: journal.mmr_steps two-pointer scan, range-first cut, single session-day read ---

def _old_mmr_steps(rows: list[dict], history: list[dict]) -> dict[int, float]:
    out: dict[int, float] = {}
    free = set(range(len(rows)))
    for h in history:
        if h.get("mmr") is None or h.get("prev_mmr") is None:
            continue
        if h.get("abandoned") or h.get("no_contest") or h.get("won") is None:
            continue
        best, gap = None, journal.MMR_MATCH_GAP_S
        for i in sorted(free):
            when = rows[i]["when"]
            g = min(abs((when - h["start"]).total_seconds()), abs((when - h["end"]).total_seconds()))
            if g < gap:
                best, gap = i, g
        if best is not None:
            free.discard(best)
            out[best] = float(h["mmr"]) - float(h["prev_mmr"])
    return out


def _seed_journal_db(con, *, sessions: int = 35, start_days_ago: int = 180):
    now = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc).astimezone()
    for s in range(sessions):
        day = now - timedelta(days=start_days_ago - s * 5)
        s_start = (day - timedelta(minutes=10)).isoformat(timespec="seconds")
        s_end = (day + timedelta(minutes=60)).isoformat(timespec="seconds")
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                          (s_start, s_end, "ready"))
        sid = cur.lastrowid
        for g in range(2):
            idx = s * 2 + g + 1
            played_dt = day + timedelta(minutes=g * 12)
            played_utc = played_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            _insert_game(con, idx=idx, played_at=played_utc, won=(idx % 2), playlist_id=11)
            started_iso = (played_dt - timedelta(minutes=5)).isoformat(timespec="seconds")
            con.execute(
                "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, "
                "won, mmr, prev_mmr, abandoned, no_contest, entry, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '{}', ?, ?)",
                (f"{idx:032X}", f"{idx:032X}", "Epic:owner1", 11, started_iso, 300.0,
                 idx % 2, 1200 + idx * 9, 1200 + (idx - 1) * 9, started_iso, started_iso),
            )
        if s % 3 == 0:
            skey = f"s:{sid}"
            con.execute(
                "INSERT INTO journal_days (day, mood, sleep_half, substances, session_key, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", (skey, 4, 15, "none", skey, s_start),
            )
        elif s % 5 == 0:
            # Legacy calendar-day entry: tests start_days lookup without per-session SQL
            legacy_day = (day - timedelta(minutes=10)).date().isoformat()
            con.execute(
                "INSERT OR IGNORE INTO journal_days (day, mood, sleep_half, substances, session_key, updated_at) "
                "VALUES (?, ?, ?, ?, NULL, ?)", (legacy_day, 3, 14, "none", s_start),
            )
    con.commit()
    return now


def test_journal_mmr_steps_and_stats_match_old_algorithm_and_bound_work(tmp_path, monkeypatch):
    # Equivalence of mmr_steps on ties, out-of-order history, and skipped rows
    base = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    rows = [{"when": base + timedelta(minutes=i * 10)} for i in range(6)]
    history = [
        {"start": base + timedelta(minutes=25), "end": base + timedelta(minutes=25),
         "mmr": 1210, "prev_mmr": 1200, "won": True, "abandoned": False, "no_contest": False},
        {"start": base + timedelta(minutes=2), "end": base + timedelta(minutes=5),
         "mmr": 1190, "prev_mmr": 1200, "won": False, "abandoned": False, "no_contest": False},
        {"start": base + timedelta(minutes=30), "end": base + timedelta(minutes=35),
         "mmr": 1220, "prev_mmr": 1210, "won": True, "abandoned": True, "no_contest": False},
    ]
    assert journal.mmr_steps(rows, history) == _old_mmr_steps(rows, history)

    con = db.connect(tmp_path / "j.db")
    now = _seed_journal_db(con, sessions=35, start_days_ago=180)
    try:
        # Compare new journal.stats against reference using _old_mmr_steps over full history
        seen_sizes: list[tuple[int, int]] = []
        orig_steps = journal.mmr_steps

        def spy_steps(r, h):
            seen_sizes.append((len(r), len(h)))
            return orig_steps(r, h)

        monkeypatch.setattr(journal, "mmr_steps", spy_steps)
        sqls_all: list[str] = []
        con.set_trace_callback(sqls_all.append)
        got_all = journal.stats(con, range_="all", now=now)
        con.set_trace_callback(None)

        seen_sizes.clear()
        got_90d = journal.stats(con, range_="90d", now=now)
        # Range cut ran before mmr_steps: 90d passes far fewer rows than the 70 total games
        assert seen_sizes and all(n < 50 for n, _ in seen_sizes), seen_sizes

        # Zero per-session rl_sessions WHERE id = ? queries in stats
        per_session = [s for s in sqls_all if "FROM rl_sessions WHERE id" in s]
        assert per_session == [], per_session
        rl_scans = [s for s in sqls_all if "FROM rl_sessions" in s]
        assert len(rl_scans) == 1, rl_scans  # one session read for the whole stats call

        # Reference check: match_steps with _old_mmr_steps on full history gives exact same base/groups
        monkeypatch.setattr(journal, "mmr_steps", _old_mmr_steps)
        assert journal.stats(con, range_="all", now=now) == got_all
        assert journal.stats(con, range_="90d", now=now) == got_90d
    finally:
        con.close()


# --- Row 4: focus.run_holding with bisect & matches.match_detail single-run placement ---

def _old_run_holding(windows: list[dict], when) -> dict | None:
    if when is None:
        return None
    found = None
    for run in windows:
        if run["start"] <= when and (run["end"] is None or when <= run["end"]):
            found = run
    return found


def test_run_holding_bisect_matches_linear_and_match_detail_places_one_run(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "m.db")
    try:
        base = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
        gids = []
        # 25 sessions across 25 days, plus a same-day second session on day 24
        for d in range(25):
            s_start = base + timedelta(days=d)
            s_end = s_start + timedelta(minutes=30)
            con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                        (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds"), "ready"))
            for g in range(2):
                idx = d * 3 + g + 1
                played = (s_start + timedelta(minutes=5 + g * 8)).strftime("%Y-%m-%d %H:%M:%S")
                gids.append(_insert_game(con, idx=idx, played_at=played))
        # Second session on day 24 to verify same-day label disambiguation
        s2_start = base + timedelta(days=24, hours=4)
        s2_end = s2_start + timedelta(minutes=30)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (s2_start.isoformat(timespec="seconds"), s2_end.isoformat(timespec="seconds"), "ready"))
        target_played = (s2_start + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        target_gid = _insert_game(con, idx=200, played_at=target_played)
        con.commit()

        windows = focus.run_windows(con)
        for probe in [
            base - timedelta(hours=1),
            base + timedelta(minutes=10),
            base + timedelta(hours=2),
            s2_start + timedelta(minutes=5),
            s2_end + timedelta(seconds=30),
            s2_end + timedelta(minutes=10),
        ]:
            assert focus.run_holding(windows, probe.astimezone()) == _old_run_holding(windows, probe.astimezone())

        # Compute reference hero fields via old _placed_sessions over all games
        all_placed = matches._rows(con, "SELECT id, played_at, duration_s, player_id FROM games ORDER BY played_at, id")
        tracked = matches.tracked_playlists(None)
        ref_label = ref_num = ref_count = None
        for s in matches._placed_sessions(con, all_placed):
            if s["session"] and any(g["id"] == target_gid for g in s["games"]):
                nums = matches._numbered(s, tracked)
                ref_label, ref_num, ref_count = s["label"], nums.get(("game", target_gid)), len(nums)

        placed_calls = []
        orig_placed = matches._placed_sessions
        monkeypatch.setattr(matches, "_placed_sessions",
                            lambda *a, **kw: (placed_calls.append(1) or orig_placed(*a, **kw)))
        holding_calls = []
        orig_holding = focus.run_holding
        monkeypatch.setattr(focus, "run_holding",
                            lambda *a, **kw: (holding_calls.append(1) or orig_holding(*a, **kw)))

        detail = matches.match_detail(con, target_gid, tmp_path)
        assert detail["ok"] is True
        assert detail["hero"]["session_label"] == ref_label
        assert detail["hero"]["session_game"] == ref_num
        assert detail["hero"]["session_games"] == ref_count
        assert detail["hero"]["older"] == gids[-1]
        assert detail["hero"]["newer"] is None
        assert placed_calls == [], "match_detail must not call _placed_sessions over all history"
        # Only target run + same-day runs were placed (far fewer than all 51 games)
        assert len(holding_calls) < 15, len(holding_calls)
    finally:
        con.close()


# --- Row 5: highlights.own_values batched & shared across session_detail ---

def _old_own_values(con, game: dict, keys, *, abandoned=None) -> dict[str, list[float]]:
    keys = list(keys)
    earlier = highlights._earlier_keys(con, game, abandoned=abandoned)
    out: dict[str, list[float]] = {k: [] for k in keys}
    if not earlier or not keys:
        return out
    open_keys = set(keys)
    for mk in earlier:
        if not open_keys:
            break
        values = highlights._aligned_values(con, mk)
        if values is None:
            continue
        for k in keys:
            v = highlights._num(values.get(k))
            if v is not None and len(out[k]) < highlights.OWN_GAMES:
                out[k].append(v)
                if len(out[k]) >= highlights.OWN_GAMES:
                    open_keys.discard(k)
    return out


def test_own_values_batched_and_shared_across_session_detail(tmp_path):
    con = db.connect(tmp_path / "hl.db")
    try:
        base = datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc)
        # 22 prior games with site_aligned stats, then an 8-game session
        for i in range(1, 23):
            played = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")
            _insert_game(con, idx=i, played_at=played, score=350.0 + i * 5)
            _write_site_stats(con, f"{i:032X}", score=350.0 + i * 5, speed=1450.0 + i * 4)
        s_start = base + timedelta(days=5)
        s_end = s_start + timedelta(hours=2)
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                          (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds"), "ready"))
        sid = cur.lastrowid
        session_games = []
        for g in range(8):
            idx = 100 + g
            played = (s_start + timedelta(minutes=5 + g * 10)).strftime("%Y-%m-%d %H:%M:%S")
            gid = _insert_game(con, idx=idx, played_at=played, score=420.0 + g * 15)
            _write_site_stats(con, f"{idx:032X}", score=420.0 + g * 15, speed=1520.0 + g * 12)
            session_games.append(gid)
        con.commit()

        # Equivalence & SQL count on own_values directly (1 stat_values query instead of 20)
        last_game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (session_games[-1],))[0]
        check_keys = ["movement.avg_speed", "positioning.percent_behind_ball", "core.score"]
        expected = _old_own_values(con, last_game, check_keys)
        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        actual = highlights.own_values(con, last_game, check_keys)
        con.set_trace_callback(None)
        assert actual == expected
        sv_sqls = [s for s in sqls if "FROM stat_values" in s]
        assert len(sv_sqls) == 1, sv_sqls  # one stat read for the session's last game

        # Equivalence & SQL count on session_detail across an 8-game session
        sqls_sess: list[str] = []
        con.set_trace_callback(sqls_sess.append)
        detail = app.session_detail(con, sid, tmp_path)
        con.set_trace_callback(None)
        assert detail["ok"] is True and len(detail["cards"]) == 8
        for card in detail["cards"]:
            row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (card["game_id"],))[0]
            assert card["highlights"] == matches.stat_highlights(con, row)
        sess_sv = [s for s in sqls_sess if "FROM stat_values" in s]
        # 1 batched json_each read for all 8 games' highlights, zero per-match_key reads (was 168)
        assert len([s for s in sess_sv if "json_each" in s]) == 1, sess_sv  # one batched read for all cards
        assert not any("match_key = ?" in s for s in sess_sv), sess_sv
        assert len(sess_sv) <= 10, sess_sv
    finally:
        con.close()


# --- Row 6: app.session_list reads rl_sessions, games, matches once each ---

def _old_session_list(con, cfg=None) -> dict:
    out = []
    abandoned = matches.abandoned_ids(con)
    for sid, started_at, ended_at, state in reversed([g[:4] for g in app._session_groups(con)]):
        start, end = focus.stored_local(started_at), focus.stored_local(ended_at)
        games = focus.run_games(con, started_at, ended_at)
        every_live = focus.run_live_only(con, started_at, ended_at)
        live_only = app._counted_live(every_live, cfg)
        wins, losses = app._result_counts(games, live_only, abandoned)
        out.append({"id": sid, "state": state, "started_at": focus.shown(started_at), "ended_at": focus.shown(ended_at),
                    "date": app._session_date(start), "duration": app._session_duration(games, every_live, start, end),
                    "matches": len(games) + len(live_only), "wins": wins, "losses": losses})
    return {"ok": True, "sessions": out}


def test_session_list_matches_old_output_and_uses_constant_sql_queries(tmp_path):
    con = db.connect(tmp_path / "sl.db")
    try:
        base = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
        for s in range(30):
            s_start = base + timedelta(days=s)
            s_end = s_start + timedelta(minutes=40)
            con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                        (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds"), "ready"))
            played = (s_start + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
            _insert_game(con, idx=s + 1, played_at=played, won=(s % 2))
            if s % 3 == 0:
                db.insert_match(con, f"LIVE{s:028X}", (s_start + timedelta(minutes=25)).isoformat(timespec="seconds"),
                                "2v2", 11, 3, 1, 1, "win", "v1", "Epic:owner1")
        con.commit()

        expected = _old_session_list(con)
        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        actual = app.session_list(con)
        con.set_trace_callback(None)

        assert actual == expected
        assert len(actual["sessions"]) == 30
        non_pragma = [s for s in sqls if not s.lstrip().upper().startswith("PRAGMA")]
        assert len(non_pragma) <= 5, non_pragma
    finally:
        con.close()


# --- Row 7: stat_views._CACHE survives live writes, invalidates on new stored match ---

def test_stat_views_cache_survives_live_write_and_invalidates_on_new_match(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()

        reads = []
        orig_read = stat_views._read_games
        monkeypatch.setattr(stat_views, "_read_games", lambda c: (reads.append(1) or orig_read(c)))

        first = stat_views.owner_games(con)
        assert len(first) == 1 and len(reads) == 1

        # Live-match writes touch -wal (live_events + live_scoreboard) without storing a match: cache stays warm
        db.insert_live_event(con, "LIVE9999", 1764000001.0, "BallHit", "{}", "stats_api")
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                    "VALUES (?, ?, ?, ?, ?)", ("LIVE9999", 1764000001.0, "Epic:owner1", "Owner", 0))
        con.commit()

        second = stat_views.owner_games(con)
        assert second == first and len(reads) == 1, "live write must not invalidate stat_views cache"

        # Storing a new analysed match invalidates the cache and returns both games
        _insert_game(con, idx=2, played_at="2026-11-11 18:00:00", score=500.0)
        _write_site_stats(con, f"{2:032X}", score=500.0, speed=1600.0)
        con.commit()

        third = stat_views.owner_games(con)
        assert len(third) == 2 and len(reads) == 2, "new stored match must invalidate stat_views cache"
    finally:
        con.close()
        stat_views._CACHE.clear()


# --- Row 9: backup.catch_up checks stamp age before running db.quick_check ---

def test_backup_catch_up_skips_quick_check_on_fresh_stamp_and_checks_on_old(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    src = root / brand.DB_NAME
    con = db.connect(src)
    _insert_game(con, idx=1)
    con.commit()
    con.close()

    target = tmp_path / "BackpostBackup"
    cfg = SimpleNamespace(backup_dir=str(target), backup=True)
    now = datetime(2026, 11, 20, 18, 0, 0)

    # Fresh backup stamp (2 h old): catch_up returns None with zero quick_check calls
    fresh = target / (now - timedelta(hours=2)).strftime(backup.STAMP_FORMAT)
    fresh.mkdir(parents=True)
    (fresh / backup.DB_NAME).write_bytes(src.read_bytes())

    checks: list[Path] = []
    orig_qc = db.quick_check
    monkeypatch.setattr(db, "quick_check", lambda p, **kw: (checks.append(Path(p)) or orig_qc(p, **kw)))

    assert backup.catch_up(cfg, src, now=now) is None
    assert checks == [], f"fresh backup must not run quick_check: {checks}"

    # Old backup stamp (25 h old): catch_up runs a new backup and quick_checks only the new copy (not the old one)
    target2 = tmp_path / "BackpostBackupOld"
    old_stamp = target2 / (now - timedelta(hours=25)).strftime(backup.STAMP_FORMAT)
    old_stamp.mkdir(parents=True)
    (old_stamp / backup.DB_NAME).write_bytes(src.read_bytes())
    cfg2 = SimpleNamespace(backup_dir=str(target2), backup=True)

    checks.clear()
    created = backup.catch_up(cfg2, src, now=now)
    assert created == target2 / now.strftime(backup.STAMP_FORMAT)
    assert len(checks) == 1 and checks[0].parent.name == now.strftime(backup.STAMP_FORMAT) + ".part", checks


# --- Item 7: locked DB is not swallowed as empty in roster, live_only_matches, lost_matches ---


# --- Awkward data equivalence, boundary chains, cache invalidation, backup edge cases, callers ---

def test_journal_mmr_steps_boundary_chain_and_awkward_data(tmp_path):
    # Ties in timestamps, unsorted rows, inverted h[start] > h[end], and unmatched MMR rows
    base = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"when": base + timedelta(minutes=10)},
        {"when": base},
        {"when": base},
        {"when": base + timedelta(minutes=10)},
    ]
    history = [
        {"start": base + timedelta(minutes=5), "end": base - timedelta(minutes=2),
         "mmr": 1210, "prev_mmr": 1200, "won": True, "abandoned": False, "no_contest": False},
        {"start": base, "end": base,
         "mmr": 1222, "prev_mmr": 1210, "won": True, "abandoned": False, "no_contest": False},
        {"start": base + timedelta(hours=5), "end": base + timedelta(hours=5, minutes=5),
         "mmr": 1230, "prev_mmr": 1222, "won": True, "abandoned": False, "no_contest": False},
    ]
    assert journal.mmr_steps(rows, history) == _old_mmr_steps(rows, history)

    # Boundary chain-stealing test: games at -25m, -12m, and 0m (cutoff) with psynet_matches for -25m and -12m only
    con = db.connect(tmp_path / "j_chain.db")
    try:
        cutoff = datetime(2026, 9, 2, 20, 0, tzinfo=timezone.utc).astimezone()
        now = cutoff + timedelta(days=90)
        # Legacy naive started_at session + empty session + session touching the next
        s1_start = (cutoff - timedelta(minutes=40)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        s1_end = (cutoff + timedelta(minutes=10)).isoformat(timespec="seconds")
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                          (s1_start, s1_end, "ready"))
        sid1 = cur.lastrowid
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (s1_end, (cutoff + timedelta(minutes=20)).isoformat(timespec="seconds"), "empty"))
        # Legacy calendar-day entry keyed to _session_day(s1)
        legacy_day = journal._session_day(con, f"s:{sid1}")
        con.execute(
            "INSERT INTO journal_days (day, mood, sleep_half, substances, session_key, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, ?)", (legacy_day, 4, 15, "none", s1_end),
        )
        # 3 games across the 90d boundary: g0 (-25m), g1 (-12m), g2 (0m = exact first second of 90d)
        for idx, mins in [(1, -25), (2, -12), (3, 0)]:
            dt = cutoff + timedelta(minutes=mins)
            _insert_game(con, idx=idx, played_at=dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                         won=1, playlist_id=11)
        # Match history for g0 and g1 only (g2 has NO psynet_match; chain-stealing would wrongly give g2 h1's -9!)
        for idx, mins, prev_m, cur_m in [(1, -25, 1200, 1212), (2, -12, 1212, 1203)]:
            dt = cutoff + timedelta(minutes=mins)
            st_iso = (dt - timedelta(minutes=5)).isoformat(timespec="seconds")
            con.execute(
                "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, "
                "won, mmr, prev_mmr, abandoned, no_contest, entry, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '{}', ?, ?)",
                (f"{idx:032X}", f"{idx:032X}", "Epic:owner1", 11, st_iso, 300.0,
                 1, cur_m, prev_m, st_iso, st_iso),
            )
        # A game outside every session and NULLs in nullable columns
        outside_dt = cutoff + timedelta(days=5)
        _insert_game(con, idx=4, played_at=outside_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                     won=0, playlist_id=11)
        con.execute("UPDATE games SET match_guid = NULL, duration_s = NULL WHERE id = 4")
        con.execute(
            "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, "
            "won, mmr, prev_mmr, abandoned, no_contest, entry, first_seen, last_seen) "
            "VALUES (?, ?, 'Epic:owner1', 11, ?, NULL, NULL, NULL, NULL, 0, 0, '{}', ?, ?)",
            ("NULL0001", "NULL0001", outside_dt.isoformat(timespec="seconds"),
             outside_dt.isoformat(timespec="seconds"), outside_dt.isoformat(timespec="seconds")),
        )
        con.commit()

        # Compare _games_and_days against full-history _old_mmr_steps
        new_rows, _days = journal._games_and_days(con, "90d", now)
        g2_row = next(r for r in new_rows if r.get("game_id") == 3)
        assert g2_row["mmr"] is None, f"boundary chain stole an MMR step for g2: {g2_row}"

        # Empty range (90d far in the future) and single-game playlist (1v1 has no rows)
        empty_stats = journal.stats(con, range_="90d", now=now + timedelta(days=365))
        assert empty_stats["games_in_range"] == 0 and empty_stats["games"] == 0
        got = journal.stats(con, range_="90d", now=now)
        assert got["games"] == 1 and got["base"]["cells"]["mmr"]["games"] == 0
    finally:
        con.close()


def test_run_holding_and_match_detail_awkward_positions_and_neighbors(tmp_path):
    con = db.connect(tmp_path / "m_awk.db")
    try:
        base = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
        # Touching sessions (s1 end + pad == s2 start), single-game session, open multi-day session, loose game
        s1_start, s1_end = base, base + timedelta(minutes=20)
        s2_start = s1_end + focus.RUN_END_PAD
        s2_end = s2_start + timedelta(minutes=20)
        s3_start, s3_end = base + timedelta(days=2), base + timedelta(days=2, minutes=15)
        open_start = base + timedelta(days=5)  # Open run spanning 3 days before its game
        same_day_after = base + timedelta(days=8, hours=4)

        for st, en in [(s1_start, s1_end), (s2_start, s2_end), (s3_start, s3_end),
                       (open_start, None), (same_day_after, same_day_after + timedelta(minutes=20))]:
            con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                        (st.isoformat(timespec="seconds"),
                         en.isoformat(timespec="seconds") if en else None, "ready"))

        # Games: loose (no run), first & last second of s1, touching boundary (goes to s2), alone in s3,
        # game in open run 3 days after open_start, same-day second run game, mixed timezone offset, and NULL played_at
        g_loose = _insert_game(con, idx=1, played_at=(base - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"))
        # Mixed timezone offset around UTC midnight: Nov 4 23:50-05:00 (= Nov 5 04:50 UTC) vs Nov 5 00:10+00:00
        g_tz_early = _insert_game(con, idx=2, played_at="2026-10-08T00:10:00+00:00")
        g_tz_late = _insert_game(con, idx=3, played_at="2026-10-07T23:50:00-05:00")
        g_s1_first = _insert_game(con, idx=4, played_at=s1_start.strftime("%Y-%m-%d %H:%M:%S"))
        g_s1_last = _insert_game(con, idx=5, played_at=(s1_end + focus.RUN_END_PAD - timedelta(seconds=1))
                                 .strftime("%Y-%m-%d %H:%M:%S"))
        g_touch = _insert_game(con, idx=6, played_at=s2_start.strftime("%Y-%m-%d %H:%M:%S"))
        g_alone = _insert_game(con, idx=7, played_at=(s3_start + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"))
        g_open = _insert_game(con, idx=8, played_at=(base + timedelta(days=8, hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
        g_same2 = _insert_game(con, idx=9, played_at=(same_day_after + timedelta(minutes=5))
                               .strftime("%Y-%m-%d %H:%M:%S"))
        g_null_time = _insert_game(con, idx=10, played_at=(base + timedelta(days=9)).strftime("%Y-%m-%d %H:%M:%S"))
        con.execute("UPDATE games SET played_at = NULL WHERE id = ?", (g_null_time,))
        g_null_player = _insert_game(con, idx=11, played_at=(base + timedelta(days=9)).strftime("%Y-%m-%d %H:%M:%S"),
                                     player_id=None)
        con.commit()

        windows = focus.run_windows(con)
        plain = list(windows)
        for probe in [s1_start, s1_end + focus.RUN_END_PAD, s2_start, s2_end + focus.RUN_END_PAD,
                      base - timedelta(hours=1), base + timedelta(days=8, hours=1), None]:
            at = probe.astimezone() if probe is not None else None
            ref = _old_run_holding(plain, at)
            assert focus.run_holding(windows, at) == ref
            assert focus.run_holding(plain, at) == ref

        # Compare match_detail hero fields against full-scan reference for every awkward game
        all_placed = matches._rows(con, "SELECT id, played_at, duration_s, player_id FROM games ORDER BY played_at, id")
        tracked = matches.tracked_playlists(None)
        placed_sessions = matches._placed_sessions(con, all_placed)
        for gid in [g_loose, g_tz_early, g_tz_late, g_s1_first, g_s1_last,
                    g_touch, g_alone, g_open, g_same2, g_null_player]:
            game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
            when = matches.try_local(game["played_at"])
            ref_label = ref_num = ref_count = None
            for s in placed_sessions:
                if s["session"] and any(g["id"] == gid for g in s["games"]):
                    nums = matches._numbered(s, tracked)
                    ref_label, ref_num, ref_count = s["label"], nums.get(("game", gid)), len(nums)
            owner_games = [g for g in all_placed if game["player_id"] is not None
                           and g["player_id"] == game["player_id"]]
            order = [g["id"] for g in sorted(owner_games,
                                             key=lambda g: (matches.try_local(g["played_at"]) or when, g["id"]))]
            at = order.index(gid) if gid in order else None
            ref_older = order[at - 1] if at is not None and at > 0 else None
            ref_newer = order[at + 1] if at is not None and at + 1 < len(order) else None

            got = matches.match_detail(con, gid, tmp_path)
            assert got["ok"] is True
            assert got["hero"]["session_label"] == ref_label, (gid, got["hero"], ref_label)
            assert got["hero"]["session_game"] == ref_num, (gid, got["hero"], ref_num)
            assert got["hero"]["session_games"] == ref_count, (gid, got["hero"], ref_count)
            assert got["hero"]["older"] == ref_older, (gid, got["hero"]["older"], ref_older)
            assert got["hero"]["newer"] == ref_newer, (gid, got["hero"]["newer"], ref_newer)
        assert g_null_time is not None
    finally:
        con.close()


def test_highlights_own_values_large_batch_and_session_no_stale_sharing(tmp_path):
    con = db.connect(tmp_path / "hl_big.db")
    try:
        base = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
        # > 1000 keys (exceeds SQLite's 999 variable limit) in one owner_aligned_reads batch
        many_keys = [f"K{i:031X}" for i in range(1100)]
        _write_site_stats(con, many_keys[-1], score=450.0, speed=1550.0)
        con.commit()
        got_many = stat_list.owner_aligned_reads(con, many_keys)
        assert len(got_many) == 1100 and got_many[many_keys[-1]] is not None and got_many[many_keys[0]] is None

        # Session sharing does not stay stale across requests after a stat update
        for i in range(1, 22):
            played = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")
            _insert_game(con, idx=i, played_at=played, score=350.0)
            _write_site_stats(con, f"{i:032X}", score=350.0, speed=1450.0)
        s_start = base + timedelta(days=3)
        s_end = s_start + timedelta(hours=1)
        sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                          (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds"), "ready")
                          ).lastrowid
        gid = _insert_game(con, idx=50, played_at=(s_start + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
                           score=350.0)
        _write_site_stats(con, f"{50:032X}", score=350.0, speed=1450.0)
        con.commit()
        first = app.session_detail(con, sid, tmp_path)["cards"][0]["highlights"]
        # Rewrite stat_values for game 50 with a supersonic spike: second request must see updated highlights
        stats_store.write_stats(con, f"{50:032X}", [
            {"player": "Epic:owner1", "name": "Owner", "team": 0, "is_owner": True,
             "key": "movement.percent_supersonic_speed", "value": 45.0},
            {"player": stats_store.MATCH_PLAYER, "key": site_stats.PLAY_KEY, "value": 300.0},
        ], site_stats.SOURCE, "test-2")
        con.commit()
        second = app.session_detail(con, sid, tmp_path)["cards"][0]["highlights"]
        assert second and second != first

        # Missing stat_values table returns None per game (matching matches.stat_highlights)
        con.execute("DROP TABLE stat_values")
        con.commit()
        highlights._CACHE.clear()  # an older database lacks the table from its first read on
        row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
        assert highlights.session_highlights(con, [row]) == {gid: None}
    finally:
        con.close()


def test_session_list_awkward_data_matches_old_output(tmp_path):
    con = db.connect(tmp_path / "sl_awk.db")
    try:
        # Empty rl_sessions
        assert app.session_list(con) == {"ok": True, "sessions": []}

        base = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
        # Touching sessions, empty session, open session, unparseable started_at
        s1_end = base + timedelta(minutes=30)
        s2_start = s1_end + timedelta(minutes=20)
        s2_end = s2_start + timedelta(minutes=30)
        s3_start = s2_end + timedelta(minutes=20)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (base.isoformat(timespec="seconds"), s1_end.isoformat(timespec="seconds"), "ready"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (s2_start.isoformat(timespec="seconds"), s2_end.isoformat(timespec="seconds"), "empty"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (s3_start.isoformat(timespec="seconds"), None, "playing"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (None, None, "empty"))
        # Boundary games (exact start, exact end + pad, ties in timestamp, loose game, NULL played_at / duration_s)
        _insert_game(con, idx=1, played_at=base.strftime("%Y-%m-%d %H:%M:%S"), won=1)
        _insert_game(con, idx=2, played_at=base.strftime("%Y-%m-%d %H:%M:%S"), won=0)
        _insert_game(con, idx=3, played_at=(s1_end + focus.RUN_END_PAD).strftime("%Y-%m-%d %H:%M:%S"), won=1)
        _insert_game(con, idx=4, played_at=(base - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"), won=1)
        g5 = _insert_game(con, idx=5, won=1)
        con.execute("UPDATE games SET played_at = NULL WHERE id = ?", (g5,))
        con.execute("UPDATE games SET duration_s = NULL WHERE id = 1")
        db.insert_match(con, "L1", s3_start.isoformat(timespec="seconds"), "2v2", 11, 2, 1, 1, "win", "v1", "Epic:me")
        db.insert_match(con, "L2", (s1_end + timedelta(seconds=1)).isoformat(timespec="seconds"),
                        "2v2", 11, 1, 2, 0, "loss", "v1", "Epic:me")
        con.commit()

        assert app.session_list(con) == _old_session_list(con)
    finally:
        con.close()


def test_stat_views_cache_invalidates_on_update_delete_rewrite_abandoned_and_restore(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        g1 = _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0, won=1)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        g2 = _insert_game(con, idx=2, played_at="2026-11-11 18:00:00", score=450.0, won=1)
        _write_site_stats(con, f"{2:032X}", score=450.0, speed=1550.0)
        con.commit()

        reads = []
        orig_read = stat_views._read_games
        monkeypatch.setattr(stat_views, "_read_games", lambda c: (reads.append(1) or orig_read(c)))

        first = stat_views.owner_games(con)
        assert len(first) == 2 and len(reads) == 1

        # 1. Live writes keep cache warm
        db.insert_live_event(con, "LIVE1", 1764000001.0, "BallHit", "{}", "stats_api")
        db.insert_match(con, "LIVE1", "2026-11-12T18:00:00+00:00", "2v2", 11, 3, 1, 1, "win", "v1", "Epic:owner1")
        con.commit()
        assert stat_views.owner_games(con) == first and len(reads) == 1

        # 2. Updating a stored game invalidates cache
        con.execute("UPDATE games SET won = 0, own_score = 1, opp_score = 4 WHERE id = ?", (g1,))
        con.commit()
        after_upd = stat_views.owner_games(con)
        assert len(reads) == 2 and after_upd[0]["won"] is False and after_upd[0]["own"] == 1

        # 3. Rewriting stat_values for an existing match within the SAME second (same written_at, same count)
        monkeypatch.setattr(timeutil, "now_iso", lambda: "2026-11-11T18:00:00+00:00")
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()
        stat_views.owner_games(con)
        reads_before = len(reads)
        _write_site_stats(con, f"{1:032X}", supersonic=18.5)
        con.commit()
        after_rw = stat_views.owner_games(con)
        assert len(reads) == reads_before + 1
        assert after_rw[0]["values"]["movement.percent_supersonic_speed"] == 18.5

        # 4. Marking a match abandoned invalidates cache
        reads_before = len(reads)
        db.insert_match(con, f"{2:032X}", "2026-11-11T18:00:00+00:00", "2v2", 11, 1, 2, 0, "abandoned", "v1",
                        "Epic:owner1")
        con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (g2, f"{2:032X}"))
        con.commit()
        after_ab = stat_views.owner_games(con)
        assert len(reads) == reads_before + 1 and len(after_ab) == 1

        # 5. Deleting a stored game invalidates cache
        reads_before = len(reads)
        con.execute("DELETE FROM games WHERE id = ?", (g2,))
        con.commit()
        stat_views.owner_games(con)
        assert len(reads) == reads_before + 1
    finally:
        con.close()

    # 6. Swapping the database file (a restore) invalidates cache even with identical row counts
    backup_copy = tmp_path / "restore_src.db"
    backup_copy.write_bytes(db_path.read_bytes())
    con2 = db.connect(db_path)
    try:
        reads_before = len(reads)
        stat_views.owner_games(con2)
        assert len(reads) == reads_before  # warm on same file
    finally:
        con2.close()
    os.replace(backup_copy, db_path)
    con3 = db.connect(db_path)
    try:
        stat_views.owner_games(con3)
        assert len(reads) == reads_before + 1, "swapped DB file (restore) must invalidate stat_views cache"
    finally:
        con3.close()
        stat_views._CACHE.clear()


def test_backup_catch_up_handles_unparseable_future_and_empty_folder(tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    src = root / brand.DB_NAME
    con = db.connect(src)
    _insert_game(con, idx=1)
    con.commit()
    con.close()
    now = datetime(2026, 11, 20, 18, 0, 0)

    # 1. Empty backup folder: logged, no raise, runs catch-up
    empty_target = tmp_path / "EmptyBackup"
    empty_target.mkdir()
    created = backup.catch_up(SimpleNamespace(backup_dir=str(empty_target), backup=True), src, now=now)
    out = capsys.readouterr().out
    assert created == empty_target / now.strftime(backup.STAMP_FORMAT)
    assert "backup: catch-up, no good copy yet" in out

    # 2. Unparseable stamp date (20260230-120000) + future stamp + non-stamp folder: all handled & logged, no raise
    weird_target = tmp_path / "WeirdBackup"
    for name in ("20260230-120000", "20261225-120000", "not-a-stamp"):
        folder = weird_target / name
        folder.mkdir(parents=True)
        (folder / backup.DB_NAME).write_bytes(src.read_bytes())
    created2 = backup.catch_up(SimpleNamespace(backup_dir=str(weird_target), backup=True), src, now=now)
    out2 = capsys.readouterr().out
    assert created2 == weird_target / now.strftime(backup.STAMP_FORMAT)
    assert "ignoring unreadable stamp 20260230-120000" in out2
    assert "ignoring future stamp 20261225-120000" in out2


# --- stat_views cheap cache key & transactional stat_values counter ---

def test_stat_views_warm_stamp_avoids_stat_values_scan(tmp_path):
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        for i in range(1, 6):
            _insert_game(con, idx=i, played_at=f"2026-11-{i:02d} 18:00:00", score=350.0 + i * 10)
            _write_site_stats(con, f"{i:032X}", score=350.0 + i * 10, speed=1500.0 + i)
        con.commit()

        # Warm the cache
        first = stat_views.owner_games(con)
        assert len(first) == 5

        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        second = stat_views.owner_games(con)
        con.set_trace_callback(None)

        assert second == first
        assert len(sqls) <= 4, sqls  # the owner-games stamp reads: a fixed number, not one per game
        assert not any("FROM stat_values" in s for s in sqls), sqls
        selects = [s for s in sqls if s.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 3, selects
        for stmt in selects:
            plan = [r[3] for r in con.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
            assert not any("stat_values" in p for p in plan), (stmt, plan)
            if "FROM meta" in stmt:
                assert any("SEARCH meta" in p for p in plan), (stmt, plan)
    finally:
        con.close()
        stat_views._CACHE.clear()


def test_stat_views_counter_transactional_and_cross_connection(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()

        reads: list[int] = []
        orig_read = stat_views._read_games
        monkeypatch.setattr(stat_views, "_read_games", lambda c: (reads.append(1) or orig_read(c)))

        first = stat_views.owner_games(con)
        assert len(first) == 1 and len(reads) == 1
        rev0 = db.stat_values_rev(con)
        assert isinstance(rev0, int) and rev0 > 0

        # 1. Outer transaction rollback leaves both counter and cache untouched
        con.execute("BEGIN")
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1999.0)
        assert db.stat_values_rev(con) > rev0
        con.rollback()
        assert db.stat_values_rev(con) == rev0
        assert stat_views.owner_games(con) == first and len(reads) == 1

        # 2. Inner savepoint failure inside write_stats leaves counter and cache untouched
        class _FailInsert:
            def __init__(self, inner):
                self._inner = inner

            def executemany(self, _sql, _rows):
                raise sqlite3.OperationalError("injected insert failure")

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with pytest.raises(sqlite3.OperationalError, match="injected insert failure"):
            stats_store.write_stats(_FailInsert(con), f"{1:032X}", [
                {"player": "Epic:owner1", "name": "Owner", "team": 0, "is_owner": True,
                 "key": "movement.avg_speed", "value": 1777.0},
            ], site_stats.SOURCE, "test-fail")
        assert db.stat_values_rev(con) == rev0
        assert stat_views.owner_games(con) == first and len(reads) == 1

        # 3. Replacing with empty rows rolled back keeps counter & cache; committed bumps counter & invalidates
        con.execute("BEGIN")
        assert stats_store.write_stats(con, f"{1:032X}", [], "subtr", "clear") == 0
        assert db.stat_values_rev(con) == rev0 + 1
        con.rollback()
        assert db.stat_values_rev(con) == rev0
        assert stat_views.owner_games(con) == first and len(reads) == 1

        assert stats_store.write_stats(con, f"{1:032X}", [], "subtr", "clear") == 0
        con.commit()
        rev1 = db.stat_values_rev(con)
        assert rev1 == rev0 + 1
        after_del = stat_views.owner_games(con)
        assert "boost.count_stolen_small" in first[0]["values"]  # of the cleared source
        assert len(reads) == 2 and "boost.count_stolen_small" not in after_del[0]["values"]
    finally:
        con.close()

    # 4. Separate writer connection (another process) invalidates a warm read-only connection before checkpoint
    ro = db.connect_readonly(db_path)
    rw = db.connect(db_path)
    try:
        reads.clear()
        warm = stat_views.owner_games(ro)
        assert len(reads) == 0  # already warm from step 3
        _write_site_stats(rw, f"{1:032X}", supersonic=18.0)
        rw.commit()
        refreshed = stat_views.owner_games(ro)
        assert len(reads) == 1
        assert refreshed[0]["values"]["boost.count_stolen_small"] == 4.0
        assert refreshed[0]["values"]["movement.percent_supersonic_speed"] == 18.0
        assert refreshed != warm
    finally:
        rw.close()
        ro.close()
        stat_views._CACHE.clear()


def _assert_plain_stamp(value) -> None:
    assert not isinstance(value, sqlite3.Row)
    if type(value) is tuple:
        for item in value:
            _assert_plain_stamp(item)
    else:
        assert type(value) in (str, int, float, type(None)), (type(value), value)


def test_stat_views_stamp_uses_plain_tuples_and_hits_across_row_factories(tmp_path):
    stat_views._CACHE.clear()
    stat_list._OWNER_KEYS_CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    writer = db.connect(db_path)
    try:
        g1 = _insert_game(writer, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(writer, f"{1:032X}", score=400.0, speed=1500.0)
        g2 = _insert_game(writer, idx=2, played_at="2026-11-11 18:00:00", score=450.0)
        _write_site_stats(writer, f"{2:032X}", score=450.0, speed=1550.0)
        db.insert_match(writer, f"{2:032X}", "2026-11-11T18:00:00+00:00", "2v2", 11, 1, 2, 0, "abandoned", "v1",
                        "Epic:owner1")
        writer.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (g2, f"{2:032X}"))
        writer.commit()
    finally:
        writer.close()

    plain_con = db.connect_readonly(db_path)
    row_con = db.connect_readonly(db_path)
    row_con.row_factory = sqlite3.Row
    try:
        stamp_plain = stat_views._stamp(plain_con)
        stamp_row = stat_views._stamp(row_con)
        assert stamp_plain is not None and stamp_row is not None
        assert stamp_plain[2] and stamp_plain[4]  # both games and abandoned matches populated
        assert stamp_plain == stamp_row
        _assert_plain_stamp(stamp_plain)
        _assert_plain_stamp(stamp_row)

        # Warm via sqlite3.Row connection, then read via plain connection: cache hits with zero stat_values SQL
        row_games = stat_views.owner_games(row_con)
        assert [g["game_id"] for g in row_games] == [g1]
        _assert_no_con_or_row(stat_views._CACHE)

        sqls: list[str] = []
        plain_con.set_trace_callback(sqls.append)
        plain_games = stat_views.owner_games(plain_con)
        plain_con.set_trace_callback(None)
        assert plain_games == row_games
        assert not any("FROM stat_values" in s for s in sqls), sqls

        # stat_list's cache keyed by stat_views._stamp also hits across connection row factories
        keys_row = stat_list.owner_stat_keys(row_con, "2v2")
        _assert_no_con_or_row(stat_list._OWNER_KEYS_CACHE)
        sqls.clear()
        plain_con.set_trace_callback(sqls.append)
        keys_plain = stat_list.owner_stat_keys(plain_con, "2v2")
        plain_con.set_trace_callback(None)
        assert keys_plain == keys_row
        assert not any("FROM stat_values" in s for s in sqls), sqls
    finally:
        row_con.close()
        plain_con.close()
        stat_views._CACHE.clear()
        stat_list._OWNER_KEYS_CACHE.clear()


# --- progress._CACHE keyed on what Progress shows ---

_PROGRESS_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def _progress_world(con, games: int = 6) -> None:
    for i in range(1, games + 1):
        _insert_game(con, idx=i, played_at=f"2026-11-{i + 1:02d} 18:00:00", score=350.0 + i * 10, won=i % 2)
        _write_site_stats(con, f"{i:032X}", score=350.0 + i * 10, speed=1500.0 + i)
    con.commit()


def _progress_rebuilds(monkeypatch) -> list[int]:
    """Counts the reads of progress._playlist_data: _history runs once per rebuild and nowhere else in a call."""
    builds: list[int] = []
    orig = progress._history
    monkeypatch.setattr(progress, "_history", lambda *a, **k: (builds.append(1) or orig(*a, **k)))
    return builds


def test_progress_cache_survives_live_match_writes(tmp_path):
    progress._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        _progress_world(con)
        cold: list[str] = []
        con.set_trace_callback(cold.append)
        first = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
        con.set_trace_callback(None)
        assert first["total_games"] == 6
        assert any("FROM stat_values" in s for s in cold), cold

        # A match in play writes live_events and moments rows (the WAL and total_changes move)
        changes = con.total_changes
        db.insert_live_event(con, "LIVE0001", 1764000001.0, "BallHit", "{}", "stats_api")
        con.execute("INSERT INTO moments (match_guid, kind, received_at, clock, data_json) VALUES (?, ?, ?, ?, ?)",
                    ("LIVE0001", "goal", 1764000002.0, 120.0, "{}"))
        con.commit()
        assert con.total_changes > changes

        warm: list[str] = []
        con.set_trace_callback(warm.append)
        second = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
        con.set_trace_callback(None)
        assert not any("FROM stat_values" in s for s in warm), warm
        assert second == first
        progress._CACHE.clear()
        assert progress.progress(con, "2v2", "all", now=_PROGRESS_NOW) == first
    finally:
        con.close()
        progress._CACHE.clear()


def test_progress_cache_rebuilds_on_rank_reading(tmp_path, monkeypatch):
    progress._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        _progress_world(con)
        builds = _progress_rebuilds(monkeypatch)
        first = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
        assert len(builds) == 1 and first["rank"]["readings"] == 0
        con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, ?, ?)",
                    (11, 1234, "2026-11-19T18:00:00+00:00", "manual", "Epic:owner1"))
        con.commit()
        second = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
        assert len(builds) == 2
        assert second["rank"]["readings"] == 1 and second["rank"]["value"] == 1234
    finally:
        con.close()
        progress._CACHE.clear()


def test_a_result_corrected_in_place_shows_at_once(tmp_path):
    """Reported fault: Progress kept the wins and losses from before a corrected result. A second correction the other
    way keeps the number of wins, so the count of wins alone does not show it."""
    progress._CACHE.clear()
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        _progress_world(con)  # wins: games 1, 3 and 5

        def wins_by_day():
            page = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
            return [day["wins"] for day in page["activity"]["buckets"]]

        assert wins_by_day() == [1, 0, 1, 0, 1, 0]
        con.execute("UPDATE games SET won = 1 WHERE id = 2")
        con.commit()
        assert wins_by_day() == [1, 1, 1, 0, 1, 0]
        con.execute("UPDATE games SET won = 0 WHERE id = 5")
        con.execute("UPDATE games SET won = 1 WHERE id = 6")
        con.commit()
        assert wins_by_day() == [1, 1, 1, 0, 0, 1]
    finally:
        con.close()
        progress._CACHE.clear()


def test_progress_cache_rebuilds_on_each_shown_change(tmp_path, monkeypatch):
    progress._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        _progress_world(con)
        builds = _progress_rebuilds(monkeypatch)

        def ask():
            return progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)

        base = ask()
        assert len(builds) == 1 and base["total_games"] == 6
        assert ask() == base and len(builds) == 1

        # 1. A new analysed game
        _insert_game(con, idx=7, played_at="2026-11-18 18:00:00", score=420.0)
        con.commit()
        after_game = ask()
        assert len(builds) == 2 and after_game["total_games"] == 7

        # 2. A recomputed stat value (meta.stat_values_rev bumps)
        rev = db.stat_values_rev(con)
        _write_site_stats(con, f"{7:032X}", score=420.0, speed=1999.0)
        con.commit()
        assert db.stat_values_rev(con) > rev
        ask()
        assert len(builds) == 3

        # 3. A live-only match end (a ledger win with no replay game)
        db.insert_match(con, "C0FFEE" * 5 + "AB", "2026-11-19T18:00:00+00:00", "2v2", 11, 3, 1, 1, "win", "v1",
                        "Epic:owner1")
        con.commit()
        after_live = ask()
        assert len(builds) == 4 and after_live["total_games"] == 8

        # 4. An abandoned match (a ledger row that marks a stored game)
        db.insert_match(con, f"{7:032X}", "2026-11-18T18:05:00+00:00", "2v2", 11, 1, 2, 0, "abandoned", "v1",
                        "Epic:owner1")
        con.commit()
        after_ab = ask()
        assert len(builds) == 5 and after_ab["total_games"] == 7

        # 4b. A lost match, then its end event: the ledger row is rewritten in place (same row count, same last id)
        lost_guid = "BEEF" * 8
        db.insert_match(con, lost_guid, "2026-11-19T19:00:00+00:00", "2v2", 11, 1, 1, None, "abandoned", "v1",
                        "Epic:owner1", "link_lost", "{}")
        con.commit()
        assert ask()["total_games"] == 7 and len(builds) == 6
        db.insert_match(con, lost_guid, "2026-11-19T19:00:00+00:00", "2v2", 11, 3, 1, 1, "win", "v1", "Epic:owner1")
        con.commit()
        assert ask()["total_games"] == 8 and len(builds) == 7

        # 5. A PsyNet match-history row (results and rank readings)
        upsert = ("INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, mmr, "
                  "prev_mmr, entry, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                  "ON CONFLICT(match_key) DO UPDATE SET mmr = excluded.mmr, last_seen = excluded.last_seen")
        con.execute(upsert, ("PSY1", "PSY1", "Epic:owner1", 11, "2026-11-19T20:00:00+00:00", 300.0, 1, None, 1240,
                             "{}", "2026-11-19T20:10:00+00:00", "2026-11-19T20:10:00+00:00"))
        con.commit()
        after_psy = ask()
        assert len(builds) == 8 and after_psy["total_games"] == 9 and after_psy["rank"]["value"] != 1250
        # 5b. A second history fetch fills the rank of the stored row in place (psynet.store_history's upsert)
        con.execute(upsert, ("PSY1", "PSY1", "Epic:owner1", 11, "2026-11-19T20:00:00+00:00", 300.0, 1, 1250, 1240,
                             "{}", "2026-11-19T21:10:00+00:00", "2026-11-19T21:10:00+00:00"))
        con.commit()
        after_psy = ask()
        assert len(builds) == 9 and after_psy["total_games"] == 9 and after_psy["rank"]["value"] == 1250

        # 6. A queue start read from the game's log (a rank reading), three hours after the match of 5 in the same run
        con.execute("INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, queued_at, "
                    "playlists, mmr_raw, mmr_shown, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("2026-11-19T14:55:00", 1, 11, "Launch.log", 11100.0, "2026-11-19T23:00:00+00:00", "11", 60.0,
                     1300.0, "2026-11-19T23:00:01+00:00"))
        con.commit()
        after_queue = ask()
        assert len(builds) == 10 and after_queue["rank"]["value"] == 1300

        # A live write after all that keeps the cache warm
        db.insert_live_event(con, "LIVE0002", 1764000003.0, "BallHit", "{}", "stats_api")
        con.commit()
        assert ask() == after_queue and len(builds) == 10
        # The key is counts SQLite works out, never the rows: its cost does not follow the history
        stamp = progress._stamp(con, 11)
        assert all(not isinstance(v, (tuple, list)) for part in stamp[3:] for v in part), stamp
    finally:
        con.close()

    # 7. Another database file, and the same path replaced by another file (a restore), each rebuild
    con = db.connect(db_path)
    try:
        warm = progress.progress(con, "2v2", "all", now=_PROGRESS_NOW)
        assert warm == after_queue and len(builds) == 10  # a new connection on the same file stays warm
    finally:
        con.close()  # the last connection checkpoints: the main file holds every row
    other_path = tmp_path / "other.db"
    restore_src = tmp_path / "restore_src.db"
    other_path.write_bytes(db_path.read_bytes())
    restore_src.write_bytes(db_path.read_bytes())
    other = db.connect(other_path)
    try:
        assert progress.progress(other, "2v2", "all", now=_PROGRESS_NOW) == warm
        assert len(builds) == 11, "another database file must rebuild"
    finally:
        other.close()
    os.replace(restore_src, db_path)
    con = db.connect(db_path)
    try:
        assert progress.progress(con, "2v2", "all", now=_PROGRESS_NOW) == warm
        assert len(builds) == 12, "the same path replaced by another file must rebuild"
    finally:
        con.close()
        progress._CACHE.clear()


# --- Home's latest card content-stamped caching ---

def test_latest_report_cache_survives_live_writes_with_no_card_reads(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    api, db_path = _make_api(tmp_path / "live_warm", create_db=True, with_game=False)
    con = db.connect(db_path)
    try:
        _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()
    finally:
        con.close()

    traced: list[str] = []
    orig_ro = db.connect_readonly

    def tracing_ro(*args, **kwargs):
        c = orig_ro(*args, **kwargs)
        c.set_trace_callback(traced.append)
        return c

    monkeypatch.setattr(db, "connect_readonly", tracing_ro)
    card_builds: list[int] = []
    orig_card = api._latest_card
    monkeypatch.setattr(api, "_latest_card", lambda gid: (card_builds.append(gid) or orig_card(gid)))

    try:
        cold = api.latest_report()
        assert cold.get("ok") is not False and cold["latest"]["game_id"] == 1
        assert len(card_builds) == 1
        assert any("SELECT * FROM games" in s for s in traced), traced

        # Live-match writes touch -wal without storing a game, stat_values, mmr or ledger match
        wcon = db.connect(db_path)
        try:
            db.insert_live_event(wcon, "LIVE9999", 1764000001.0, "BallHit", "{}", "stats_api")
            wcon.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                         "VALUES (?, ?, ?, ?, ?)", ("LIVE9999", 1764000001.0, "Epic:owner1", "Owner", 0))
            wcon.commit()
        finally:
            wcon.close()

        traced.clear()
        warm = api.latest_report()
        assert warm == cold
        assert len(card_builds) == 1, "live write must not rebuild Home's latest card"
        # None of the card's read statements run when the stamp is unchanged
        assert not any("SELECT * FROM games" in s for s in traced), traced
        assert not any("stat_values" in s and "FROM stat_values" in s for s in traced), traced
        assert not any("AVG(" in s for s in traced), traced
        assert not any("ORDER BY played_at DESC" in s for s in traced), traced
        assert not any("live_events" in s for s in traced), traced
    finally:
        stat_views._CACHE.clear()


def test_latest_report_progress_rev_tracks_older_replays_and_late_stats_but_not_live_writes(tmp_path):
    """Stated intent: open Progress refreshes when an older replay or its late stat rows finish without changing
    Home's latest game_id, while live-match writes leave progress_rev unchanged."""
    stat_views._CACHE.clear()
    api, db_path = _make_api(tmp_path / "progress_rev", create_db=True, with_game=False)
    con = db.connect(db_path)
    try:
        g_new = _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0, won=1)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.commit()
    finally:
        con.close()

    try:
        r0 = api.latest_report()
        assert r0["latest"]["game_id"] == g_new
        rev0 = r0.get("progress_rev")
        assert isinstance(rev0, str) and rev0

        # Live-match writes keep progress_rev identical.
        wcon = db.connect(db_path)
        try:
            db.insert_live_event(wcon, "LIVE9998", 1764000001.0, "BallHit", "{}", "stats_api")
            wcon.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                         "VALUES (?, ?, ?, ?, ?)", ("LIVE9998", 1764000001.0, "Epic:owner1", "Owner", 0))
            wcon.commit()
        finally:
            wcon.close()
        r_live = api.latest_report()
        assert r_live["latest"]["game_id"] == g_new
        assert r_live.get("progress_rev") == rev0

        # An older replay finishes later: latest.game_id stays on the newer match, progress_rev changes.
        wcon = db.connect(db_path)
        try:
            _insert_game(wcon, idx=2, played_at="2026-11-10 17:00:00", score=650.0, won=1)
            wcon.commit()
        finally:
            wcon.close()
        r_older = api.latest_report()
        assert r_older["latest"]["game_id"] == g_new
        rev1 = r_older.get("progress_rev")
        assert isinstance(rev1, str) and rev1 != rev0
        p0 = dict(part.split("=", 1) for part in rev0.split("|"))
        p1 = dict(part.split("=", 1) for part in rev1.split("|"))
        assert p0["1v1"] == p1["1v1"] and p0["3v3"] == p1["3v3"] and p0["2v2"] != p1["2v2"]

        # Late stat_values for the older replay change progress_rev again while latest.game_id stays unchanged.
        wcon = db.connect(db_path)
        try:
            _write_site_stats(wcon, f"{2:032X}", score=650.0, speed=1800.0)
            wcon.commit()
        finally:
            wcon.close()
        r_stats = api.latest_report()
        assert r_stats["latest"]["game_id"] == g_new
        rev2 = r_stats.get("progress_rev")
        assert isinstance(rev2, str) and rev2 != rev1

        # Also when a newer live-only match is Home's latest card, an older replay finishing still advances progress_rev.
        wcon = db.connect(db_path)
        try:
            db.insert_match(wcon, "LIVE-NEWEST", "2026-11-10T19:00:00+00:00", "2v2", 11, 3, 1, 1, "win", "rules",
                            "Epic:owner1")
            wcon.commit()
        finally:
            wcon.close()
        r_live_top = api.latest_report()
        assert r_live_top["latest"]["replay"] is False
        rev3 = r_live_top.get("progress_rev")
        assert isinstance(rev3, str) and rev3 == rev2

        wcon = db.connect(db_path)
        try:
            _insert_game(wcon, idx=3, played_at="2026-11-10 16:00:00", score=500.0, won=0)
            wcon.commit()
        finally:
            wcon.close()
        r_live_older = api.latest_report()
        assert r_live_older["latest"]["replay"] is False
        assert r_live_older.get("progress_rev") != rev3
    finally:
        stat_views._CACHE.clear()


def test_latest_report_cache_rebuilds_on_game_stats_mmr_abandoned_and_live_match(tmp_path, monkeypatch):
    stat_views._CACHE.clear()
    api, db_path = _make_api(tmp_path / "invalidate", create_db=True, with_game=False)
    con = db.connect(db_path)
    try:
        g1 = _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0, won=1)
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                    "VALUES (?, ?, ?, 'manual', 'Epic:owner1', 15, 2)",
                    (11, 1050, "2026-11-10T18:00:00+00:00"))
        con.commit()
    finally:
        con.close()

    card_builds: list[int] = []
    orig_card = api._latest_card
    monkeypatch.setattr(api, "_latest_card", lambda gid: (card_builds.append(gid) or orig_card(gid)))

    try:
        r0 = api.latest_report()
        assert r0["latest"]["game_id"] == g1 and len(card_builds) == 1
        assert r0["latest"]["band_label"] == "Diamond III"

        # 1. New stored game rebuilds the card
        con = db.connect(db_path)
        try:
            g2 = _insert_game(con, idx=2, played_at="2026-11-11 18:00:00", score=550.0, won=0)
            _write_site_stats(con, f"{2:032X}", score=550.0, speed=1550.0)
            con.commit()
        finally:
            con.close()
        r1 = api.latest_report()
        assert r1["latest"]["game_id"] == g2 and r1["latest"]["own"] == 1 and len(card_builds) == 2

        # 2. New stat_values write rebuilds the card
        con = db.connect(db_path)
        try:
            _write_site_stats(con, f"{2:032X}", score=550.0, speed=1750.0)
            con.commit()
        finally:
            con.close()
        r2 = api.latest_report()
        assert r2["latest"]["game_id"] == g2 and len(card_builds) == 3

        # 3. New MMR row for the latest game's playlist rebuilds the card with the new rank label
        con = db.connect(db_path)
        try:
            con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                        "VALUES (?, ?, ?, 'manual', 'Epic:owner1', 19, 1)",
                        (11, 1480, "2026-11-11T18:05:00+00:00"))
            con.commit()
        finally:
            con.close()
        r3 = api.latest_report()
        assert r3["latest"]["band_label"] == "Grand Champion I" and len(card_builds) == 4

        # 4. Marking the latest game abandoned in matches rebuilds the card
        con = db.connect(db_path)
        try:
            con.execute(
                "INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, "
                "outcome, game_id) VALUES (?, ?, '2v2', 11, 1, 3, 0, 'abandoned', ?)",
                (f"{2:032X}", "2026-11-11T18:00:00+00:00", g2),
            )
            con.commit()
        finally:
            con.close()
        r4 = api.latest_report()
        assert r4["latest"]["won"] is None and r4["latest"]["verdict"]["line"] == debrief.TEXT["abandoned"]
        assert len(card_builds) == 5

        # 5. A newer counted live-only match replaces the stored card on Home
        con = db.connect(db_path)
        try:
            db.insert_match(con, "LIVEONLY00000001", "2026-11-12T19:00:00+00:00", "2v2", 11, 4, 2, 1,
                            "win", "v1", "Epic:owner1")
            con.commit()
        finally:
            con.close()
        r5 = api.latest_report()
        assert r5["latest"]["replay"] is False and r5["latest"]["match_guid"] == "LIVEONLY00000001"
        assert r5["latest"]["own"] == 4 and r5["latest"]["opp"] == 2
    finally:
        stat_views._CACHE.clear()


def test_latest_report_reads_from_new_folder_after_data_folder_switch(tmp_path):
    stat_views._CACHE.clear()
    folder_a = tmp_path / "folder_a"
    folder_b = tmp_path / "folder_b"
    api, db_a = _make_api(folder_a, create_db=True, with_game=False)
    started = threading.Event()
    api._sup = SimpleNamespace(
        _log=lambda _line: None,
        stop=lambda **_kw: None,
        start=lambda **_kw: started.set(),
        cwd=folder_a,
    )
    api.rl_check = lambda: False
    api._match_live = lambda: False
    con_a = db.connect(db_a)
    try:
        _insert_game(con_a, idx=1, played_at="2026-11-10 18:00:00", won=1)
        con_a.commit()
    finally:
        con_a.close()

    folder_b.mkdir(parents=True)
    (folder_b / "reports").mkdir()
    (folder_b / "config.yaml").write_bytes(b"player_ids: []\n")
    db_b = folder_b / brand.DB_NAME
    con_b = db.connect(db_b)
    try:
        _insert_game(con_b, idx=9, played_at="2026-11-20 18:00:00", won=0)
        con_b.commit()
    finally:
        con_b.close()

    try:
        first = api.latest_report()
        assert first["latest"]["own"] == 3 and first["latest"]["opp"] == 1
        assert api._latest_cache is not None and api._live_pick is not None and api._latest_game_cache is not None

        # Switch data folder through the real restart_if_due() path (which resets the caches)
        api._root_due = folder_b
        assert api.restart_if_due() is True
        assert started.wait(5), "data folder switch thread did not finish"
        assert api._latest_cache is None and api._live_pick is None and api._latest_game_cache is None

        second = api.latest_report()
        assert second["latest"]["own"] == 1 and second["latest"]["opp"] == 3
    finally:
        stat_views._CACHE.clear()


def test_latest_report_rebuilds_on_disk_files_and_in_place_updates(tmp_path, monkeypatch):
    import json
    from backpost import benchmarks, match_store, rank_benchmarks

    stat_views._CACHE.clear()
    rank_benchmarks._THRESHOLDS_CACHE.clear()
    api, db_path = _make_api(tmp_path / "disk_and_inplace", create_db=True, with_game=False)
    replay_file = tmp_path / "disk_and_inplace" / "g1.replay"
    con = db.connect(db_path)
    try:
        g1 = _insert_game(con, idx=1, played_at="2026-11-10 18:00:00", score=400.0, won=1)
        con.execute("UPDATE games SET path = ?, overtime = NULL, saves = 1 WHERE id = ?", (str(replay_file), g1))
        _write_site_stats(con, f"{1:032X}", score=400.0, speed=1500.0)
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
            "VALUES (?, ?, ?, 'manual', 'Epic:owner1', NULL, NULL)",
            (11, 1050, "2026-11-10T18:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
            "VALUES (?, ?, ?, 'manual', 'Epic:owner2', 19, 1)",
            (11, 1480, "2026-11-10T18:05:00+00:00"),
        )
        match_store.write(con, g1, {"length_s": 300, "overtime": False, "marks": [], "boost": []})
        con.commit()
    finally:
        con.close()

    # Point THRESHOLDS_FILE at a tmp copy so we can edit it cleanly without touching repo files
    thresh_copy = tmp_path / "rank_thresholds.json"
    thresh_copy.write_text(rank_benchmarks.THRESHOLDS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(rank_benchmarks, "THRESHOLDS_FILE", thresh_copy)
    orig_thresholds = rank_benchmarks.thresholds
    monkeypatch.setattr(rank_benchmarks, "thresholds", lambda path=None: orig_thresholds(path or thresh_copy))

    # Stub _replay_card to reflect whether replay_file exists on disk (as subtr_actor.get_replay_meta does)
    def fake_replay_card(game):
        p = Path(game["path"])
        return {"team": "blue", "arena": "Mannfield"} if p.is_file() else {}

    monkeypatch.setattr(api, "_replay_card", fake_replay_card)
    signed_in = ["Epic:owner1"]
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: signed_in[0])

    try:
        r0 = api.latest_report()
        assert r0["latest"]["overtime"] is None
        assert "arena" not in r0["latest"]
        assert r0["latest"]["played"] == "5:00 played"
        assert "1 save" in r0["latest"]["verdict"]["sub"]

        # 1. Published debrief file appears with overtime=True (while games.overtime IS NULL)
        debrief_file = api._reports / "debrief" / f"{g1}.json"
        debrief_file.parent.mkdir(parents=True, exist_ok=True)
        debrief_file.write_text(json.dumps({"result": {"overtime": True}}), encoding="utf-8")
        r1 = api.latest_report()
        assert r1["latest"]["overtime"] is True

        # 2. Replay file appears on disk -> team & arena populate
        replay_file.write_bytes(b"replay-bytes")
        r2 = api.latest_report()
        assert r2["latest"]["arena"] == "Mannfield" and r2["latest"]["team"] == "blue"

        # 3. In-place UPDATE of games columns (overtime, saves) without touching stat_values or g_rows columns
        con = db.connect(db_path)
        try:
            con.execute("UPDATE games SET overtime = 0, saves = 4 WHERE id = ?", (g1,))
            con.commit()
        finally:
            con.close()
        r3 = api.latest_report()
        assert r3["latest"]["overtime"] is False
        assert "4 saves" in r3["latest"]["verdict"]["sub"]

        # 4. Same-length match_detail payload update (length_s 300 -> 305, same detail_version and compressed length)
        blob_a = match_store._pack({"length_s": 300, "overtime": False, "marks": [], "boost": []})
        blob_b = match_store._pack({"length_s": 305, "overtime": False, "marks": [], "boost": []})
        assert len(blob_a) == len(blob_b)
        con = db.connect(db_path)
        try:
            con.execute("UPDATE match_detail SET payload = ?, written_at = '2026-11-10T18:00:00Z' WHERE game_id = ?",
                        (blob_a, g1))
            con.commit()
        finally:
            con.close()
        r4a = api.latest_report()
        assert r4a["latest"]["played"] == "5:00 played"
        con = db.connect(db_path)
        try:
            con.execute("UPDATE match_detail SET payload = ?, written_at = '2026-11-10T18:00:00Z' WHERE game_id = ?",
                        (blob_b, g1))
            con.commit()
        finally:
            con.close()
        r4b = api.latest_report()
        assert r4b["latest"]["played"] == "5:05 played"

        # 5. Threshold file edit shifts the band for an untiered MMR row (1050)
        data = json.loads(thresh_copy.read_text(encoding="utf-8"))
        data["11"]["champion"] = 999
        thresh_copy.write_text(json.dumps(data, indent=2), encoding="utf-8")
        r5 = api.latest_report()
        assert r5["latest"]["band_label"] == "Champion"

        # 6. A switch of the signed-in Epic account keeps the rank of the account that played the match
        signed_in[0] = "Epic:owner2"
        r6 = api.latest_report()
        assert r6["latest"]["band_label"] == "Champion"

        # 7. A match that names no account takes the signed-in account's rank, again after each switch
        con = db.connect(db_path)
        try:
            con.execute("UPDATE games SET player_id = NULL WHERE id = ?", (g1,))
            con.commit()
        finally:
            con.close()
        assert api.latest_report()["latest"]["band_label"] == "Grand Champion I"
        signed_in[0] = "Epic:owner1"
        assert api.latest_report()["latest"]["band_label"] == "Champion"
    finally:
        stat_views._CACHE.clear()
        rank_benchmarks._THRESHOLDS_CACHE.clear()
        benchmarks._RAW_CACHE.clear()


def test_latest_report_rebuilds_on_skipped_replay_reason_and_missing_meta_fallback(tmp_path):
    stat_views._CACHE.clear()
    api, db_path = _make_api(tmp_path / "skip_and_meta", create_db=True, with_game=False)
    con = db.connect(db_path)
    try:
        db.insert_match(con, "LIVEONLY00000002", "2026-11-12T19:00:00+00:00", "2v2", 11, 3, 2, 1,
                        "win", "v1", "Epic:owner1")
        con.execute(
            "INSERT INTO replays (path, file_name, status, reason, seen_at) "
            "VALUES (?, ?, 'skipped', 'too short: 60s', '2026-11-12T19:01:00+00:00')",
            ("LIVEONLY00000002.replay", "LIVEONLY00000002.replay"),
        )
        con.commit()
    finally:
        con.close()

    try:
        r0 = api.latest_report()
        assert r0["latest"]["replay"] is False
        assert "Ended early" in r0["latest"]["note"]

        # In-place update to replays.reason with identical COUNT(*) and seen_at
        con = db.connect(db_path)
        try:
            con.execute("UPDATE replays SET reason = 'bot in lobby' WHERE file_name = ?",
                        ("LIVEONLY00000002.replay",))
            con.commit()
        finally:
            con.close()
        r1 = api.latest_report()
        assert "Bots in the lobby" in r1["latest"]["note"]

        # Missing meta table falls back cleanly to the file-time key without crashing
        con = db.connect(db_path)
        try:
            con.execute("DROP TABLE meta")
            con.commit()
        finally:
            con.close()
        r2 = api.latest_report()
        assert r2.get("ok") is not False and r2["latest"]["match_guid"] == "LIVEONLY00000002"
    finally:
        stat_views._CACHE.clear()


# --- stat_list.owner_stat_keys cache ---

def test_owner_stat_keys_cache_hit_skips_build_and_isolates_mutations(tmp_path):
    stat_list._OWNER_KEYS_CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        # Empty DB caches cleanly and refreshes once games arrive
        empty_first = stat_list.owner_stat_keys(con, "2v2")
        empty_sqls: list[str] = []
        con.set_trace_callback(empty_sqls.append)
        empty_second = stat_list.owner_stat_keys(con, "2v2")
        con.set_trace_callback(None)
        assert empty_second == empty_first
        assert not any("FROM stat_values" in s for s in empty_sqls), empty_sqls

        for i in range(1, 5):
            _insert_game(con, idx=i, playlist_id=11, played_at=f"2026-11-{i:02d} 18:00:00")
            _write_site_stats(con, f"{i:032X}", speed=1500.0 + i * 10)
        con.commit()

        # First call builds and reads stat_values
        first_sqls: list[str] = []
        con.set_trace_callback(first_sqls.append)
        first = stat_list.owner_stat_keys(con, "2v2")
        con.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in first_sqls), first_sqls
        assert first["stats"]["movement.percent_supersonic_speed"]["n"] == 4

        # Mutating every mutable container in the first (miss) and second (hit) answers does not alter cached data
        first_copy = copy.deepcopy(first)
        first["ok"] = False
        first["default"].append("bogus.miss")
        first["groups"].clear()
        first["stats"]["movement.percent_supersonic_speed"]["n"] = 777
        first["rows"][0]["info"]["label"] = "Mutated miss"
        first["rows"][0]["series"].append(-2.0)
        first["rows"].pop()

        # Second call runs only stat_views._stamp statements (no stat_values or build queries)
        second_sqls: list[str] = []
        con.set_trace_callback(second_sqls.append)
        second = stat_list.owner_stat_keys(con, "2v2")
        con.set_trace_callback(None)
        assert second == first_copy
        assert len(second_sqls) <= 4, second_sqls  # the stamp reads only: a fixed number, not one per key
        assert not any("FROM stat_values" in s for s in second_sqls), second_sqls
        assert not any("GROUP BY player_id" in s for s in second_sqls), second_sqls

        second["ok"] = False
        second["default"].append("bogus.key")
        second["groups"].clear()
        second["stats"]["movement.percent_supersonic_speed"]["n"] = 999
        second["rows"][0]["info"]["label"] = "Mutated"
        second["rows"][0]["series"].append(-1.0)
        second["rows"].pop()

        third = stat_list.owner_stat_keys(con, "2v2")
        assert third == first_copy
        assert third["ok"] is True
        assert third["stats"]["movement.percent_supersonic_speed"]["n"] == 4
    finally:
        con.close()
        stat_list._OWNER_KEYS_CACHE.clear()


def test_owner_stat_keys_cache_invalidation_and_slot_cap(tmp_path):
    stat_list._OWNER_KEYS_CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        for i in range(1, 4):
            _insert_game(con, idx=i, playlist_id=11, played_at=f"2026-11-{i:02d} 18:00:00")
            _write_site_stats(con, f"{i:032X}", speed=1500.0 + i)
        _insert_game(con, idx=10, playlist_id=13, played_at="2026-11-10 18:00:00")
        _write_site_stats(con, f"{10:032X}", speed=1600.0)
        con.commit()

        two = stat_list.owner_stat_keys(con, "2v2")
        assert two["stats"]["movement.percent_supersonic_speed"]["n"] == 3

        # Changed playlist builds again and holds at most one entry per (db_path, playlist)
        three_sqls: list[str] = []
        con.set_trace_callback(three_sqls.append)
        three = stat_list.owner_stat_keys(con, "3v3")
        con.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in three_sqls), three_sqls
        assert three["stats"]["movement.percent_supersonic_speed"]["n"] == 1
        db_entries = [k for k in stat_list._OWNER_KEYS_CACHE if k[0] == str(db_path)]
        assert len(db_entries) == 2

        # Unknown playlist shares the None slot without growing the cache
        all_a = stat_list.owner_stat_keys(con, None)
        all_b_sqls: list[str] = []
        con.set_trace_callback(all_b_sqls.append)
        all_b = stat_list.owner_stat_keys(con, "4v4")
        con.set_trace_callback(None)
        assert all_a == all_b
        assert not any("FROM stat_values" in s for s in all_b_sqls), all_b_sqls
        assert len([k for k in stat_list._OWNER_KEYS_CACHE if k[0] == str(db_path)]) == 3

        # 1. New stored game invalidates cache and drops old stamp entries for this DB
        gid_new = _insert_game(con, idx=4, playlist_id=11, played_at="2026-11-04 18:00:00")
        _write_site_stats(con, f"{4:032X}", speed=1540.0)
        con.commit()
        after_game = stat_list.owner_stat_keys(con, "2v2")
        assert after_game["stats"]["movement.percent_supersonic_speed"]["n"] == 4
        # Stale 3v3 and None entries from the old stamp were dropped
        assert [k for k in stat_list._OWNER_KEYS_CACHE if k[0] == str(db_path)] == [(str(db_path), 11, ())]

        # 2. stat_values write (without adding a game) invalidates cache
        stats_store.write_stats(con, f"{4:032X}", [
            {"player": "Epic:owner1", "name": "Owner", "team": 0, "is_owner": True,
             "key": "movement.percent_supersonic_speed", "value": 33.0},
        ], site_stats.SOURCE, "test-2")
        con.commit()
        after_write = stat_list.owner_stat_keys(con, "2v2")
        row_before = next(r for r in after_game["rows"] if r["key"] == "movement.percent_supersonic_speed")
        row_after = next(r for r in after_write["rows"] if r["key"] == "movement.percent_supersonic_speed")
        assert row_after["series"][-1] == 33.0 and row_after["series"] != row_before["series"]

        # 3. Abandoned match invalidates cache
        db.insert_match(con, f"{4:032X}", "2026-11-04T18:00:00+00:00", "2v2", 11, 0, 1, 0,
                        "abandoned", "v1", "Epic:owner1")
        con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (gid_new, f"{4:032X}"))
        con.commit()
        after_abandoned = stat_list.owner_stat_keys(con, "2v2")
        assert after_abandoned["stats"]["movement.percent_supersonic_speed"]["n"] == 3

        # 4. Changed owner pick (games.player_id switches majority owner without adding games or stat_values writes)
        con.execute(
            "UPDATE games SET player_id = 'Epic:owner2' WHERE match_guid IN (?, ?, ?)",
            (f"{1:032X}", f"{2:032X}", f"{10:032X}"),
        )
        con.commit()
        owner_sqls: list[str] = []
        con.set_trace_callback(owner_sqls.append)
        after_owner = stat_list.owner_stat_keys(con, "2v2")
        con.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in owner_sqls), owner_sqls
        # The game rows now belong to owner2, but only owner1 has stored stats for those matches.
        assert after_owner["stats"] == {}
    finally:
        con.close()
        stat_list._OWNER_KEYS_CACHE.clear()


# --- Session rank history: single read per playlist + bisect equivalence ---

def test_session_rank_history_reads_once_per_playlist(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    cfg_path = tmp_path / "config.yaml"
    reports_dir = tmp_path / "reports"
    cfg_path.write_text("player_ids:\n  - Epic:owner1\n", encoding="utf-8")

    con = db.connect(db_path)
    base = datetime(2026, 11, 1, 18, 0, 0, tzinfo=timezone.utc)
    sids = []
    for i in range(7):
        start = base + timedelta(days=i)
        end = start + timedelta(hours=1)
        cur = con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
            (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        )
        sids.append(cur.lastrowid)
        after_at = (end + timedelta(minutes=5)).isoformat(timespec="seconds")
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
            "VALUES (?, ?, ?, 'psynet', 'Epic:owner1', 17, 2)",
            (11, 1200 + i * 10, after_at),
        )
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
            "VALUES (?, ?, ?, 'psynet', 'Epic:owner1', 16, 1)",
            (13, 1100 + i * 10, after_at),
        )
    con.commit()
    con.close()

    traced: list[str] = []
    orig_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(traced.append)
        return c

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    api = app.Api(cfg_path, db_path, reports_dir)
    res = api.session(sids[-1])
    assert res["ok"] is True

    by_pl = {m["playlist_id"]: m for m in res["mmr"]}
    assert set(by_pl) == {11, 13}
    assert by_pl[11]["before"] == 1250 and by_pl[11]["after"] == 1260 and by_pl[11]["change"] == 10
    assert "sparkline" not in by_pl[11]
    assert by_pl[13]["before"] == 1150 and by_pl[13]["after"] == 1160 and by_pl[13]["change"] == 10
    assert "sparkline" not in by_pl[13]

    # Pin: at most one rank-history read per ranked playlist in matches.MMR_PLAYLISTS (3: 10, 11, 13)
    # across _session_mmr, _proved_before and _rank_cards (was 30: 6 runs * 3 playlists + 6 * 2 in _proved_before).
    hist_sqls = [s for s in traced if "FROM mmr" in s and "ORDER BY entered_at, id" in s]
    assert len(hist_sqls) <= len(matches.MMR_PLAYLISTS), hist_sqls
    for pl in matches.MMR_PLAYLISTS:
        pl_reads = [s for s in hist_sqls if f"playlist = {pl}" in s]
        assert len(pl_reads) <= 1, (pl, pl_reads)

    # Pin: at most one matches.ended_at read for _proved_before across the whole Api.session call.
    proved_match_sqls = [s for s in traced if "FROM matches WHERE playlist" in s and "ended_at" in s]
    assert len(proved_match_sqls) <= 1, proved_match_sqls

    # No module cache outlives the call: a new mmr row is visible on the next Api.session call.
    wcon = orig_connect(db_path)
    last_end = base + timedelta(days=6, hours=1)
    wcon.execute(
        "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
        "VALUES (11, 1277, ?, 'psynet', 'Epic:owner1', 17, 3)",
        ((last_end + timedelta(minutes=10)).isoformat(timespec="seconds"),),
    )
    wcon.commit()
    wcon.close()
    res2 = api.session(sids[-1])
    by_pl2 = {m["playlist_id"]: m for m in res2["mmr"]}
    assert by_pl2[11]["after"] == 1277 and by_pl2[11]["change"] == 27


def test_session_rank_history_matches_docstring_rules(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    try:
        base = datetime(2026, 11, 1, 18, 0, 0, tzinfo=timezone.utc)

        def utc_s(dt: datetime) -> str:
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

        def local_s(dt: datetime) -> str:
            return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")

        def add_run(start: datetime, end: datetime) -> int:
            return con.execute(
                "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                (utc_s(start), utc_s(end)),
            ).lastrowid

        def add_mmr(pl: int, val: int, entered: str, source: str = "psynet") -> None:
            con.execute(
                "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                "VALUES (?, ?, ?, ?, 'Epic:owner1', 17, 2)",
                (pl, val, entered, source),
            )

        # Malformed entered_at row must be ignored without error
        add_mmr(11, 9999, "not-a-timestamp", "psynet")

        # Run 1: mixed legacy local + UTC stamps, plus two rows at the exact same instant.
        # Tie-break rule: SQL ORDER BY entered_at, id stably sorted by instant -> larger (entered_at, id) wins.
        r1_s, r1_e = base, base + timedelta(hours=1)
        sid1 = add_run(r1_s, r1_e)
        tie_instant = r1_e + timedelta(minutes=5)
        s_a, s_b = local_s(tie_instant), utc_s(tie_instant)
        # Insert two rows at the same instant; the one whose entered_at text sorts later (or higher id if equal) wins.
        add_mmr(11, 1201, s_a, "psynet")
        add_mmr(11, 1209, s_b, "psynet")
        expected_r1_after = 1209 if (s_b, 2) > (s_a, 1) else 1201
        # Playlist 13: earlier UTC row + later legacy local row -> later instant (1115) wins regardless of text order.
        add_mmr(13, 1105, utc_s(r1_s + timedelta(minutes=10)), "psynet")
        add_mmr(13, 1115, local_s(r1_e + timedelta(minutes=2)), "psynet")

        # Run 2: no rank rows at all -> mmr is []
        r2_s, r2_e = base + timedelta(days=1), base + timedelta(days=1, hours=1)
        sid2 = add_run(r2_s, r2_e)

        # Run 3: 10 days after Run 1 (> RANK_PROVED_S = 7 days) -> before is unproved (None)
        r3_s, r3_e = base + timedelta(days=10), base + timedelta(days=10, hours=1)
        sid3 = add_run(r3_s, r3_e)
        add_mmr(11, 1230, utc_s(r3_e + timedelta(minutes=5)), "psynet")
        add_mmr(13, 1130, utc_s(r3_e + timedelta(minutes=5)), "psynet")

        # Run 4: 1 day after Run 3, but a match ended strictly between Run 3's reading and Run 4's start:
        # playlist 11 has a playlist-11 match between; playlist 13 has a NULL-playlist match between -> both unproved.
        r4_s, r4_e = base + timedelta(days=11), base + timedelta(days=11, hours=1)
        sid4 = add_run(r4_s, r4_e)
        db.insert_match(con, "BETWEEN11", local_s(r3_e + timedelta(hours=3)), "2v2", 11, 2, 1, 1, "win", "v1")
        db.insert_match(con, "BETWEENNULL", utc_s(r3_e + timedelta(hours=4)), "3v3", None, 2, 1, 1, "win", "v1")
        add_mmr(11, 1245, utc_s(r4_e + timedelta(minutes=5)), "psynet")
        add_mmr(13, 1140, utc_s(r4_e + timedelta(minutes=5)), "manual")  # non-psynet: unproves Run 5 for pl 13

        # Run 5: 1 day after Run 4.
        # - Playlist 11: before = 1245 (psynet, <= 7d). Add boundary matches at == when and == start, plus a match
        #   of another playlist (13) strictly between -> none of those unprove playlist 11!
        # - Playlist 13: newest before is source='manual' -> unproved (None).
        r5_s, r5_e = base + timedelta(days=12), base + timedelta(days=12, hours=1)
        sid5 = add_run(r5_s, r5_e)
        db.insert_match(con, "EDGEWHEN", utc_s(r4_e + timedelta(minutes=5)), "2v2", 11, 2, 1, 1, "win", "v1")
        db.insert_match(con, "EDGESTART", utc_s(r5_s), "2v2", 11, 2, 1, 1, "win", "v1")
        db.insert_match(con, "OTHERPL", utc_s(r4_e + timedelta(hours=3)), "3v3", 13, 2, 1, 1, "win", "v1")
        add_mmr(11, 1260, local_s(r5_e + timedelta(minutes=3)), "psynet")
        add_mmr(13, 1155, utc_s(r5_e + timedelta(minutes=3)), "psynet")
        con.commit()

        d1 = {m["playlist_id"]: m for m in app.session_detail(con, sid1, tmp_path / "reports")["mmr"]}
        assert d1[11]["before"] is None and d1[11]["after"] == expected_r1_after and d1[11]["change"] is None
        assert d1[13]["before"] is None and d1[13]["after"] == 1115 and d1[13]["change"] is None

        assert app.session_detail(con, sid2, tmp_path / "reports")["mmr"] == []

        d3 = {m["playlist_id"]: m for m in app.session_detail(con, sid3, tmp_path / "reports")["mmr"]}
        assert d3[11]["before"] is None and d3[11]["after"] == 1230 and d3[11]["change"] is None
        assert d3[13]["before"] is None and d3[13]["after"] == 1130 and d3[13]["change"] is None

        d4 = {m["playlist_id"]: m for m in app.session_detail(con, sid4, tmp_path / "reports")["mmr"]}
        assert d4[11]["before"] is None and d4[11]["after"] == 1245 and d4[11]["change"] is None
        assert d4[13]["before"] is None and d4[13]["after"] == 1140 and d4[13]["change"] is None

        d5 = {m["playlist_id"]: m for m in app.session_detail(con, sid5, tmp_path / "reports")["mmr"]}
        assert d5[11]["before"] == 1245 and d5[11]["after"] == 1260 and d5[11]["change"] == 15
        assert d5[13]["before"] is None and d5[13]["after"] == 1155 and d5[13]["change"] is None
        assert "sparkline" not in d5[11] and "sparkline" not in d5[13]
    finally:
        con.close()


# --- session_detail reads its band, match keys and replay marks once per page ---

def _seed_run(con, start: datetime, plan: list[int], idx0: int, *, no_stats: tuple[int, ...] = ()) -> int:
    """A 'ready' run at `start` with one replay game per entry of `plan` (its playlist id), each with site stats
    except the games at the positions in `no_stats`."""
    end = start + timedelta(hours=2)
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                      (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).lastrowid
    for g, playlist in enumerate(plan):
        idx = idx0 + g
        played = (start + timedelta(minutes=5 + g * 8)).strftime("%Y-%m-%d %H:%M:%S")
        _insert_game(con, idx=idx, playlist_id=playlist, played_at=played, score=410.0 + g * 9, won=g % 2)
        if g not in no_stats:
            _write_site_stats(con, f"{idx:032X}", score=410.0 + g * 9, speed=1490.0 + g * 11)
    con.commit()
    return sid


def test_session_detail_reads_band_and_match_keys_once_per_page(tmp_path):
    from backpost import rank_benchmarks
    con = db.connect(tmp_path / "pages.db")
    try:
        # The own rank: Champion in 2v2 (tier 16), Grand Champion in 3v3 (tier 19)
        db.insert_mmr(con, 11, 1450, "psynet", "Epic:owner1", 16, 1)
        db.insert_mmr(con, 13, 1620, "psynet", "Epic:owner1", 19, 1)
        base = datetime(2026, 11, 2, 18, 0, tzinfo=timezone.utc)
        small = _seed_run(con, base, [11] * 3, 200, no_stats=(1,))
        large = _seed_run(con, base + timedelta(days=2), [11] * 9, 300, no_stats=(4,))
        mixed = _seed_run(con, base + timedelta(days=4), [11, 13, 11, 13], 400)
        now = base + timedelta(days=10)

        def page(sid):
            sqls: list[str] = []
            con.set_trace_callback(sqls.append)
            try:
                detail = app.session_detail(con, sid, tmp_path / "reports", now=now)
            finally:
                con.set_trace_callback(None)
            assert detail["ok"] is True
            return detail, [s for s in sqls if not s.lstrip().upper().startswith("PRAGMA")]

        page(small), page(large)  # Warm: the page-wide caches (stat_views, highlights) fill on the first call
        d_small, sql_small = page(small)
        d_large, sql_large = page(large)
        assert len(d_small["cards"]) == 3 and len(d_large["cards"]) == 9
        # The same statements for 3 and 9 replay games: nothing is read once per card
        assert len(sql_small) == len(sql_large), (len(sql_small), len(sql_large))
        assert not [s for s in sql_large if "FROM games WHERE id =" in s.replace("\n", " ")], sql_large

        # The stats card's fill (m: games with a key) stays exact; retired card metrics are absent
        for detail in (d_small, d_large):
            assert all("metrics" not in c for c in detail["cards"])
        assert d_small["stats"]["fill"] == {"n": 2, "m": 3, "filling": False}
        assert d_large["stats"]["fill"] == {"n": 8, "m": 9, "filling": False}

        # A mixed run: card playlist ids stay intact without per-card SQL
        d_mixed, _sql = page(mixed)
        assert {c["playlist_id"] for c in d_mixed["cards"]} == {11, 13}
        assert all("metrics" not in c for c in d_mixed["cards"])
    finally:
        con.close()


def test_session_detail_reads_the_replay_marks_once_per_page(tmp_path, monkeypatch):
    """The Session page's live-only cards share one read of the fetch_owed marks; a marked ready run's matches
    read as a replay to come, an unmarked one's as no replay."""
    from backpost import app_settings
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                          ("2026-11-25T09:00:00+00:00", "2026-11-25T10:00:00+00:00")).lastrowid
        for n in (10, 20, 30):
            db.insert_match(con, f"{n:032X}", f"2026-11-25T09:{n:02d}:00+00:00", "2v2", 11, 2, 1, 1, "win", "v1",
                            "Epic:owner1")
        con.commit()

        def notes():
            reads: list[str] = []
            marks = f"'{replay_fetch.FETCH_OWED_KEY.format('')}'"
            con.set_trace_callback(lambda sql: reads.append(sql) if marks in sql else None)
            try:
                cards = app.session_detail(con, sid, tmp_path / "reports")["cards"]
            finally:
                con.set_trace_callback(None)
            assert len(reads) == 1, reads
            return [c["note"] for c in cards]

        assert notes() == [matches.MISSING_NOTE] * 3
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                    (replay_fetch.FETCH_OWED_KEY.format(sid), "2026-11-25T10:00:00+00:00"))
        con.commit()
        assert notes() == [matches.LIVE_NOTE] * 3
    finally:
        con.close()


# --- highlights parsed-time cache per database state ---

def _assert_no_con_or_row(obj) -> None:
    assert not isinstance(obj, (sqlite3.Connection, sqlite3.Row))
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_con_or_row(k)
            _assert_no_con_or_row(v)
    elif isinstance(obj, (tuple, list, set, frozenset)):
        for item in obj:
            _assert_no_con_or_row(item)


def _write_hl_stats(con, match_key: str, *, owner_id: str = "Epic:owner1", supersonic: float = 15.0,
                    score: float = 400.0) -> None:
    stats_store.write_stats(con, match_key, [
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True,
         "key": "movement.percent_supersonic_speed", "value": supersonic},
        {"player": "Epic:mate1", "name": "Mate", "team": 0, "is_owner": False,
         "key": "movement.percent_supersonic_speed", "value": 12.0},
        {"player": stats_store.MATCH_PLAYER, "key": site_stats.PLAY_KEY, "value": 300.0},
    ], site_stats.SOURCE, "test-1")
    stats_store.write_stats(con, match_key, [
        {"player": owner_id, "name": "Owner", "team": 0, "is_owner": True, "key": "core.score", "value": score},
    ], "subtr", "test-1")


def test_highlights_timeline_cache_limits_second_match_list_parses_and_matches_uncached(tmp_path, monkeypatch):
    highlights._CACHE.clear()
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    reports_dir = tmp_path / "reports"
    con = db.connect(db_path)
    try:
        base = datetime(2026, 9, 1, 18, 0, 0, tzinfo=timezone.utc)
        sids: list[int] = []
        null_gid: int | None = None
        for s in range(20):
            s_start = base + timedelta(days=s)
            s_end = s_start + timedelta(hours=2)
            sid = con.execute(
                "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds")),
            ).lastrowid
            sids.append(int(sid))
            for g in range(10):
                idx = s * 10 + g + 1
                pid = 11 if idx % 3 != 0 else 13
                player = "Epic:owner2" if idx % 7 == 0 else "Epic:owner1"
                played = (s_start + timedelta(minutes=5 + g * 8)).strftime("%Y-%m-%d %H:%M:%S")
                supersonic = 10.0 + (idx % 11) * 2.5
                gid = _insert_game(con, idx=idx, player_id=player, playlist_id=pid, played_at=played,
                                   score=360.0 + (idx % 17) * 15.0, won=idx % 2)
                _write_hl_stats(con, f"{idx:032X}", owner_id=player, supersonic=supersonic,
                                score=360.0 + (idx % 17) * 15.0)
                if idx == 150:
                    null_gid = gid
        con.execute("UPDATE games SET played_at = NULL WHERE id = ?", (null_gid,))
        con.commit()

        # First call warms the cache
        first = matches.match_list(con, reports_dir, limit=matches.DEFAULT_PAGE_SIZE)
        assert first["ok"] is True

        # Second call: count timeutil.try_local (what highlights._when calls)
        orig_try_local = timeutil.try_local
        parse_calls = 0

        def counting_try_local(text):
            nonlocal parse_calls
            parse_calls += 1
            return orig_try_local(text)

        monkeypatch.setattr(timeutil, "try_local", counting_try_local)
        second = matches.match_list(con, reports_dir, limit=matches.DEFAULT_PAGE_SIZE)
        monkeypatch.setattr(timeutil, "try_local", orig_try_local)

        page_rows = sum(len(s["rows"]) for s in second["sessions"])
        assert 0 < page_rows < 200
        assert parse_calls <= page_rows * 2, (parse_calls, page_rows)
        assert second == first
        assert any(r["highlight"] is not None for s in second["sessions"] for r in s["rows"])

        # Field-for-field equality against uncached (stamp=None), including two playlists, two players, and no played_at
        cached_detail = app.session_detail(con, sids[-1], reports_dir)
        all_games = matches._rows(con, "SELECT * FROM games ORDER BY played_at, id")
        cached_firsts = highlights.first_highlights(con, all_games)
        mixed_sample = [
            next(g for g in reversed(all_games) if g["playlist_id"] == 11 and g["player_id"] == "Epic:owner1"
                 and g["played_at"]),
            next(g for g in reversed(all_games) if g["playlist_id"] == 13 and g["player_id"] == "Epic:owner1"
                 and g["played_at"]),
            next(g for g in reversed(all_games) if g["playlist_id"] == 11 and g["player_id"] == "Epic:owner2"
                 and g["played_at"]),
            next(g for g in reversed(all_games) if g["playlist_id"] == 13 and g["player_id"] == "Epic:owner2"
                 and g["played_at"]),
            next(g for g in all_games if g["id"] == null_gid),
        ]
        cached_sess = highlights.session_highlights(con, mixed_sample)
        cached_single = [highlights.match_highlights(con, g) for g in mixed_sample]
        assert any(cached_sess[g["id"]] for g in mixed_sample[:4])

        monkeypatch.setattr(stat_views, "_stamp", lambda _c: None)
        uncached_list = matches.match_list(con, reports_dir, limit=matches.DEFAULT_PAGE_SIZE)
        uncached_detail = app.session_detail(con, sids[-1], reports_dir)
        uncached_firsts = highlights.first_highlights(con, all_games)
        uncached_sess = highlights.session_highlights(con, mixed_sample)
        uncached_single = [highlights.match_highlights(con, g) for g in mixed_sample]

        assert second == uncached_list
        assert cached_detail == uncached_detail
        assert cached_firsts == uncached_firsts
        assert cached_sess == uncached_sess
        assert cached_single == uncached_single
    finally:
        con.close()
        highlights._CACHE.clear()
        stat_views._CACHE.clear()


def test_highlights_timeline_cache_follows_db_changes_and_thread_safety(tmp_path, monkeypatch):
    highlights._CACHE.clear()
    stat_views._CACHE.clear()
    db_path = tmp_path / brand.DB_NAME
    reports_dir = tmp_path / "reports"
    con = db.connect(db_path)
    try:
        base = datetime(2026, 10, 1, 18, 0, 0, tzinfo=timezone.utc)
        s_start = base
        s_end = base + timedelta(hours=3)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                    (s_start.isoformat(timespec="seconds"), s_end.isoformat(timespec="seconds")))
        gids: list[int] = []
        for i in range(1, 11):
            played = (s_start + timedelta(minutes=i * 10)).strftime("%Y-%m-%d %H:%M:%S")
            gid = _insert_game(con, idx=i, playlist_id=11, played_at=played, score=350.0 + i * 10)
            supersonic = 12.0 + (i % 4) * 1.5 if i < 10 else 35.0
            _write_hl_stats(con, f"{i:032X}", supersonic=supersonic, score=350.0 + i * 10)
            gids.append(gid)
        con.commit()

        # Warm via a sqlite3.Row connection: bounded to 1 entry, zero Connection/Row retained, and tuple con hits it
        target_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gids[-1],))[0]
        con.row_factory = sqlite3.Row
        try:
            row_hl = highlights.session_highlights(con, [target_row])[gids[-1]]
        finally:
            con.row_factory = None
        assert row_hl and row_hl[0]["own_n"] == 9
        assert len(highlights._CACHE) == 1
        _assert_no_con_or_row(highlights._CACHE)

        orig_try = timeutil.try_local
        warm_parses = 0

        def count_warm(text):
            nonlocal warm_parses
            warm_parses += 1
            return orig_try(text)

        other_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gids[-2],))[0]
        monkeypatch.setattr(timeutil, "try_local", count_warm)
        tuple_hl = highlights.session_highlights(con, [target_row, other_row])[gids[-1]]
        monkeypatch.setattr(timeutil, "try_local", orig_try)
        assert tuple_hl == row_hl
        assert warm_parses == 2  # the two games' own times

        # 1. Insert a new game -> next call sees the new game in the answer, still 1 cache entry
        new_played = (s_start + timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S")
        new_gid = _insert_game(con, idx=12, playlist_id=11, played_at=new_played, score=500.0)
        _write_hl_stats(con, f"{12:032X}", supersonic=42.0, score=500.0)
        con.commit()
        res1 = matches.match_list(con, reports_dir, limit=matches.DEFAULT_PAGE_SIZE)
        ids1 = {r["game_id"] for s in res1["sessions"] for r in s["rows"] if r.get("replay")}
        assert new_gid in ids1
        assert len(highlights._CACHE) == 1

        # 2. Mark an earlier game abandoned -> dropped from its own highlight and from the later game's own baseline
        ab_gid = gids[-1]
        ab_before = next(r for s in res1["sessions"] for r in s["rows"] if r.get("game_id") == ab_gid)
        assert ab_before["highlight"] is not None
        new_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (new_gid,))[0]
        before_ab = highlights.session_highlights(con, [new_row])[new_gid]
        assert before_ab and before_ab[0]["own_n"] == 10
        db.insert_match(con, f"{10:032X}", (s_start + timedelta(minutes=101)).isoformat(timespec="seconds"),
                        "2v2", 11, 1, 2, 0, "abandoned", "v1", "Epic:owner1")
        con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (ab_gid, f"{10:032X}"))
        con.commit()
        res2 = matches.match_list(con, reports_dir, limit=matches.DEFAULT_PAGE_SIZE)
        ab_row = next(r for s in res2["sessions"] for r in s["rows"] if r.get("game_id") == ab_gid)
        assert ab_row["highlight"] is None
        after_ab = highlights.session_highlights(con, [new_row])[new_gid]
        assert after_ab and after_ab[0]["own_n"] == 9

        # 3. Bump meta.stat_values_rev (stat rewrite) -> cache rebuilds and sees updated highlight
        rev_target_gid = gids[-2]
        rev_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (rev_target_gid,))[0]
        before_hl = highlights.session_highlights(con, [rev_row])[rev_target_gid]
        stats_store.write_stats(con, f"{9:032X}", [
            {"player": "Epic:owner1", "name": "Owner", "team": 0, "is_owner": True,
             "key": "movement.percent_supersonic_speed", "value": 55.0},
            {"player": stats_store.MATCH_PLAYER, "key": site_stats.PLAY_KEY, "value": 300.0},
        ], site_stats.SOURCE, "test-rev")
        con.commit()
        rev_parses = 0

        def count_rev(text):
            nonlocal rev_parses
            rev_parses += 1
            return orig_try(text)

        monkeypatch.setattr(timeutil, "try_local", count_rev)
        after_hl = highlights.session_highlights(con, [rev_row])[rev_target_gid]
        monkeypatch.setattr(timeutil, "try_local", orig_try)
        assert rev_parses > 1
        assert after_hl != before_hl

        # 4. In-place repair of an unreadable played_at drops cache via games rows (no stat_values_rev bump)
        bad_gid = _insert_game(con, idx=13, playlist_id=11, played_at="not-a-timestamp", score=410.0)
        _write_hl_stats(con, f"{13:032X}", supersonic=38.0, score=410.0)
        later_played = (s_start + timedelta(minutes=130)).strftime("%Y-%m-%d %H:%M:%S")
        later_gid = _insert_game(con, idx=14, playlist_id=11, played_at=later_played, score=420.0)
        _write_hl_stats(con, f"{14:032X}", supersonic=46.0, score=420.0)
        con.commit()
        bad_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (bad_gid,))[0]
        later_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (later_gid,))[0]
        before_repair = highlights.session_highlights(con, [bad_row, later_row])
        assert before_repair[bad_gid] and before_repair[bad_gid][0]["own_n"] == 0
        own_before = before_repair[later_gid][0]["own_n"]

        rev_before = db.stat_values_rev(con)
        con.execute("UPDATE games SET played_at = ? WHERE id = ?",
                    ((s_start + timedelta(minutes=115)).strftime("%Y-%m-%d %H:%M:%S"), bad_gid))
        con.commit()
        assert db.stat_values_rev(con) == rev_before

        repaired_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (bad_gid,))[0]
        after_repair = highlights.session_highlights(con, [repaired_row, later_row])
        assert after_repair[bad_gid] and after_repair[bad_gid][0]["own_n"] > 0
        assert after_repair[later_gid][0]["own_n"] == own_before + 1
    finally:
        con.close()

    # 5. Concurrent multi-thread cold-miss reads on the same file DB succeed and agree
    highlights._CACHE.clear()
    results: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def worker():
        c = db.connect_readonly(db_path)
        try:
            barrier.wait(timeout=5)
            for _ in range(3):
                results.append(matches.match_list(c, reports_dir, limit=matches.DEFAULT_PAGE_SIZE))
        except Exception as exc:
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert errors == [], errors
    assert len(results) == 12 and all(r == results[0] for r in results[1:])

    # 6. None stamp (:memory: and missing meta table) never caches and parses on every call
    highlights._CACHE.clear()
    mem = db.connect(":memory:")
    try:
        for i in range(1, 8):
            _insert_game(mem, idx=i, playlist_id=11, played_at=f"2026-10-0{i} 18:00:00")
            _write_hl_stats(mem, f"{i:032X}", supersonic=12.0 + i * 2.0)
        mem.commit()
        row = matches._rows(mem, "SELECT * FROM games ORDER BY id DESC LIMIT 1")[0]
        highlights.session_highlights(mem, [row])
        assert highlights._CACHE == {}
        orig_try = timeutil.try_local
        calls_mem: list[int] = []
        monkeypatch.setattr(timeutil, "try_local", lambda t: (calls_mem.append(1) or orig_try(t)))
        highlights.session_highlights(mem, [row])
        monkeypatch.setattr(timeutil, "try_local", orig_try)
        assert len(calls_mem) >= 7
        assert highlights._CACHE == {}
    finally:
        mem.close()

    no_meta = db.connect(tmp_path / "nometa_hl.db")
    try:
        for i in range(1, 8):
            _insert_game(no_meta, idx=i, playlist_id=11, played_at=f"2026-10-0{i} 18:00:00")
            _write_hl_stats(no_meta, f"{i:032X}", supersonic=12.0 + i * 2.0)
        no_meta.execute("DROP TABLE meta")
        no_meta.commit()
        row = matches._rows(no_meta, "SELECT * FROM games ORDER BY id DESC LIMIT 1")[0]
        highlights.session_highlights(no_meta, [row])
        assert highlights._CACHE == {}
        calls_nm: list[int] = []
        orig_try = timeutil.try_local
        monkeypatch.setattr(timeutil, "try_local", lambda t: (calls_nm.append(1) or orig_try(t)))
        highlights.session_highlights(no_meta, [row])
        monkeypatch.setattr(timeutil, "try_local", orig_try)
        assert len(calls_nm) >= 7
        assert highlights._CACHE == {}
    finally:
        no_meta.close()
        highlights._CACHE.clear()
        stat_views._CACHE.clear()
