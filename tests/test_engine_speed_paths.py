"""Fast tests for the engine-speed fixes."""
from __future__ import annotations

import builtins
import json
import os
import queue
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import backpost
from backpost import (
    app_settings,
    app_signal,
    backfill,
    benchmarks,
    db,
    debrief,
    epic,
    frozen,
    highlights,
    leaks,
    live,
    live_stats,
    livestream,
    matches,
    opener,
    overlay,
    pipeline,
    progress,
    rank_benchmarks,
    report_data,
    site_stats,
    stat_list,
    stats_store,
    watcher,
)


def _mem_db() -> sqlite3.Connection:
    con = db.connect(":memory:")
    return con


def _seed_game(con: sqlite3.Connection, idx: int, *, player_id: str = "Epic:owner",
               playlist_id: int = 11, won: int = 1, played_at: str | None = None,
               guid: str | None = None, with_site_stats: bool = True) -> int:
    guid = guid or f"{idx:032X}"
    played_at = played_at or (datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
                              + timedelta(minutes=idx * 10)).strftime("%Y-%m-%d %H-%M-%S")
    game = {
        "path": f"C:/replays/g{idx}.replay",
        "player_id": player_id,
        "played_at": played_at,
        "playlist_id": playlist_id,
        "team_size": 2,
        "duration_s": 300.0,
        "won": won,
        "own_score": 3 if won else 1,
        "opp_score": 1 if won else 3,
        "active_seconds": 300.0,
        "match_guid": guid,
        "game_key": f"key-{idx}",
        "avg_amount": 40.0 + (idx % 5),
        "bcpm": 350.0 + idx,
        "avg_speed": 1400.0 + idx * 5,
        "percent_behind_ball": 70.0,
        "percent_defensive_half": 50.0,
        "percent_zero_boost": 10.0,
        "percent_supersonic_speed": 15.0,
        "amount_stolen": 200.0,
        "score": 400.0 + idx * 10,
        "goals": 2.0,
        "shots": 4.0,
        "saves": 2.0,
        "assists": 1.0,
    }
    gid = db.insert_game(con, game)
    if with_site_stats:
        rows = [
            {"player": player_id, "key": "positioning.percent_behind_ball", "value": 70.0 + (idx % 7),
             "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "movement.avg_speed", "value": 1400.0 + idx * 10,
             "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "movement.percent_supersonic_speed", "value": 14.0 + (idx % 4),
             "name": "Me", "team": 0, "is_owner": True},
            {"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0},
        ]
        stats_store.write_stats(con, guid, rows, site_stats.SOURCE, "test", played_at=played_at)
        subtr_rows = [
            {"player": player_id, "key": "core.score", "value": 400.0 + idx * 10,
             "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "core.goals", "value": 2.0, "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "core.shots", "value": 4.0, "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "core.saves", "value": 2.0, "name": "Me", "team": 0, "is_owner": True},
            {"player": player_id, "key": "boost.bcpm", "value": 350.0 + idx,
             "name": "Me", "team": 0, "is_owner": True},
            {"player": "Epic:other", "key": "core.score", "value": 250.0,
             "name": "Other", "team": 1, "is_owner": False},
        ]
        stats_store.write_stats(con, guid, subtr_rows, "subtr", "test", played_at=played_at)
    return gid


# ---------- Progress, Match detail, and owner_game_values ----------

def test_progress_dedupes_history_and_abandoned_and_bisects_queues(monkeypatch):
    con = _mem_db()
    try:
        for i in range(1, 7):
            _seed_game(con, i, won=i % 2)
        base = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
        # Overlapping PsyNet history windows + queue readings inside and outside QUEUE_NEAR_S (1200 s)
        for i, offset_min in enumerate((0, 10, 120)):
            t = (base + timedelta(minutes=offset_min)).isoformat(timespec="seconds")
            con.execute(
                "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, "
                "abandoned, no_contest, mmr, prev_mmr, tier, prev_tier, entry, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"PM{i}", f"PM{i}", "Epic:owner", 11, t, 300, 1, 0, 0, 1210 + i * 10, 1200 + i * 10, 16, 16, "{}", t, t),
            )
        # Queue 1: inside first window (base + 5 min) -> dropped
        # Queue 2: inside overlapping second window (base + 25 min, within 1200s of end of match 2) -> dropped
        # Queue 3: far outside all windows (base + 60 min) -> kept
        # Queue 4: far after all windows (base + 240 min) -> kept
        # One run of the game, opened 5 minutes before the first match: the owner's matches tie each of its queues
        opened = base - timedelta(minutes=5)
        for idx, offset_min in enumerate((5, 25, 60, 240), start=1):
            qt = (base + timedelta(minutes=offset_min)).isoformat(timespec="seconds")
            con.execute(
                "INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, queued_at, "
                "regions, playlists, mmr_raw, mmr_shown, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (opened.astimezone().replace(tzinfo=None).isoformat(), idx, 11, "Launch.log", (offset_min + 5) * 60.0,
                 qt, "USE", "11", 55.0 + idx, 1300.0 + idx * 25, qt),
            )
        con.commit()

        hist_calls = 0
        orig_hist = progress._history

        def count_hist(*a, **kw):
            nonlocal hist_calls
            hist_calls += 1
            return orig_hist(*a, **kw)

        ab_calls = 0
        orig_ab = matches.abandoned_ids

        def count_ab(*a, **kw):
            nonlocal ab_calls
            ab_calls += 1
            return orig_ab(*a, **kw)

        monkeypatch.setattr(progress, "_history", count_hist)
        monkeypatch.setattr(matches, "abandoned_ids", count_ab)

        now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
        res = progress.progress(con, "2v2", "all", now=now)
        assert res["ok"] is True
        assert hist_calls == 1
        assert ab_calls == 1

        # Verify bisect filtering matches exact expected queue values (1375 and 1400 kept; 1325 and 1350 dropped)
        readings = progress._readings(con, 11, "Epic:owner")
        values = [v for _, v, _ in readings]
        assert 1325 not in values
        assert 1350 not in values
        assert 1375 in values
        assert 1400 in values
    finally:
        con.close()


def test_match_detail_avoids_duplicate_games_scan_and_own_values(monkeypatch, tmp_path):
    con = _mem_db()
    try:
        gids = [_seed_game(con, i) for i in range(1, 8)]
        con.commit()

        own_calls = 0
        orig_own = highlights.own_values

        def count_own(*a, **kw):
            nonlocal own_calls
            own_calls += 1
            return orig_own(*a, **kw)

        ab_calls = 0
        orig_ab = matches.abandoned_ids

        def count_ab(*a, **kw):
            nonlocal ab_calls
            ab_calls += 1
            return orig_ab(*a, **kw)

        monkeypatch.setattr(highlights, "own_values", count_own)
        monkeypatch.setattr(matches, "abandoned_ids", count_ab)

        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        detail = matches.match_detail(con, gids[-1], tmp_path)
        con.set_trace_callback(None)

        assert detail["ok"] is True
        assert detail["hero"]["older"] == gids[-2]
        assert detail["hero"]["newer"] is None
        assert detail["table"] is not None
        assert own_calls == 1
        assert ab_calls == 1
        full_games_scans = [s for s in sqls if "ORDER BY played_at, id" in s and "FROM games" in s and "WHERE" not in s]
        assert len(full_games_scans) == 0
    finally:
        con.close()


def test_owner_game_values_batches_queries():
    con = _mem_db()
    try:
        owners = {}
        for i in range(1, 31):
            guid = f"{i:032X}"
            _seed_game(con, i, guid=guid)
            owners[guid] = "Epic:owner"
        con.commit()

        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        got = stat_list.owner_game_values(con, owners)
        con.set_trace_callback(None)

        assert len(got) == 30
        assert len(sqls) <= 4
        assert got[f"{1:032X}"]["core.score"] == 410.0
        assert got[f"{30:032X}"]["core.score"] == 700.0
    finally:
        con.close()


# ---------- Pipeline reuses derived, and skips unchanged leaks ----------

def _minimal_frames(player_id: str, guid: str) -> dict:
    meta_frames = [
        {"time": 0.0, "delta": 0.033, "seconds_remaining": 300, "is_overtime": False, "replicated_game_state_time_remaining": 0},
        {"time": 1.0, "delta": 1.0, "seconds_remaining": 299, "is_overtime": False, "replicated_game_state_time_remaining": 0},
        {"time": 2.0, "delta": 1.0, "seconds_remaining": 298, "is_overtime": False, "replicated_game_state_time_remaining": 0},
    ]
    ball_frames = [
        {"Sleeping": {"location": {"x": 0.0, "y": 0.0, "z": 93.0}, "linear_velocity": {"x": 0.0, "y": 0.0, "z": 0.0}}},
        {"RigidBody": {"location": {"x": 100.0, "y": 0.0, "z": 93.0}, "linear_velocity": {"x": 500.0, "y": 0.0, "z": 0.0}}},
        {"RigidBody": {"location": {"x": 200.0, "y": 0.0, "z": 93.0}, "linear_velocity": {"x": 500.0, "y": 0.0, "z": 0.0}}},
    ]
    car_frames = [
        {"RigidBody": {"location": {"x": 0.0, "y": -500.0, "z": 17.0}, "linear_velocity": {"x": 0.0, "y": 500.0, "z": 0.0}},
         "boost_amount": 100, "is_team_0": True},
        {"RigidBody": {"location": {"x": 80.0, "y": -10.0, "z": 17.0}, "linear_velocity": {"x": 0.0, "y": 500.0, "z": 0.0}},
         "boost_amount": 80, "is_team_0": True},
        {"RigidBody": {"location": {"x": 180.0, "y": 50.0, "z": 17.0}, "linear_velocity": {"x": 0.0, "y": 500.0, "z": 0.0}},
         "boost_amount": 60, "is_team_0": True},
    ]
    pid_raw = {"Epic": player_id.split(":", 1)[1]}
    return {
        "meta": {
            "all_headers": [["MatchGUID", guid], ["MapName", "Stadium_P"]],
            "team_zero": [{"remote_id": pid_raw, "local_id": 0, "name": "Me",
                           "stats": {"Goals": 1, "Shots": 2, "Saves": 1, "Assists": 0, "Score": 300, "bBot": False}}],
            "team_one": [],
        },
        "frame_data": {
            "metadata_frames": meta_frames,
            "ball_data": {"frames": ball_frames},
            "players": [(pid_raw, {"frames": car_frames})],
        },
        "touch_events": [],
        "goal_events": [],
    }


def test_pipeline_reuses_derived_and_skips_unchanged_leaks(monkeypatch, tmp_path):
    con = _mem_db()
    try:
        cfg = SimpleNamespace(player_ids=["Epic:abc"], playlists={11}, benchmark_overrides={})
        derived_calls = 0
        orig_derived = report_data.derived

        def spy_derived(frames, pid):
            nonlocal derived_calls
            derived_calls += 1
            return orig_derived(frames, pid)

        recompute_calls = 0
        orig_recompute = leaks.recompute

        def spy_recompute(c, b):
            nonlocal recompute_calls
            recompute_calls += 1
            return orig_recompute(c, b)

        monkeypatch.setattr(report_data, "derived", spy_derived)
        monkeypatch.setattr(leaks, "recompute", spy_recompute)
        monkeypatch.setattr(debrief, "write", lambda payload, reports_dir="reports": tmp_path / "d.json")
        monkeypatch.setenv("BACKPOST_NO_SUBTR_STATS", "1")

        for idx in (1, 2):
            rpath = tmp_path / f"g{idx}.replay"
            rpath.write_bytes(b"fake")
            guid = f"{idx:032X}"
            frames = _minimal_frames("Epic:abc", guid)
            game = {
                "path": str(rpath), "player_id": "Epic:abc",
                "played_at": f"2026-11-01 12-0{idx}-00", "playlist_id": 11, "team_size": 2,
                "duration_s": 300.0, "won": 1, "own_score": 2, "opp_score": 1,
                "active_seconds": 300.0, "match_guid": guid, "game_key": f"gk-{idx}",
                "avg_amount": 45.0, "bcpm": 360.0, "avg_speed": 1450.0,
                "percent_behind_ball": 72.0, "percent_defensive_half": 48.0,
                "percent_zero_boost": 8.0, "percent_supersonic_speed": 15.0,
                "amount_stolen": 210.0, "score": 300.0, "goals": 1.0, "shots": 2.0,
                "saves": 1.0, "assists": 0.0,
            }
            monkeypatch.setattr(backfill, "process_known", lambda p, c, db_c, g=game, f=frames: (g, "", f))
            res = pipeline.process_game(cfg, con, rpath, outputs=True)
            assert res.qualifying is True

        # 2 games: report_data.derived once per game (not 4), leaks.recompute once total (skipped on game 2 because
        # benchmarks did not change)
        assert derived_calls == 2
        assert recompute_calls == 1
    finally:
        con.close()


# ---------- live_stats hoists hot-loop imports ----------

def test_live_stats_hoists_live_imports(monkeypatch):
    st = live.LiveState(owner_ids={"Epic:owner"})
    col = live_stats.Collector(st)
    guid = "11111111-1111-1111-1111-111111111111"
    ev_update = {
        "Event": "UpdateState",
        "Data": {
            "MatchGuid": guid,
            "Game": {"PlaylistId": 11, "TimeSeconds": 295, "Ball": {"Speed": 60, "TeamNum": 0}},
            "Players": [{"PrimaryId": "Epic|owner|0", "Name": "Me", "TeamNum": 0, "Score": 100,
                         "Goals": 1, "Shots": 2, "Assists": 0, "Saves": 1, "Touches": 5, "CarTouches": 5,
                         "Demos": 0, "Speed": 50, "Boost": 40, "bHasCar": True}],
        },
    }
    st.feed({"Event": "RoundStarted", "Data": {"MatchGuid": guid}}, 1.0)
    st.feed(ev_update, 2.0)
    col.feed(ev_update, 2.0, lambda: 100.0)

    # Now spy on __import__ across 20 subsequent hot-loop feed calls: zero backpost.live imports
    live_imports = 0
    real_import = builtins.__import__

    def spy_import(name, *args, **kwargs):
        nonlocal live_imports
        if name == "backpost.live":
            live_imports += 1
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", spy_import)
    for i in range(20):
        ev_update["Data"]["Players"][0]["Score"] = 101 + i
        col.feed(ev_update, 3.0 + i * 0.1, lambda t=101.0 + i: t)
    assert live_imports == 0
    assert col.count >= 20


# ---------- Lazy CLI/replay/report imports + single settings.json read ----------

def test_cli_and_replay_do_not_eagerly_import_heavy_modules():
    code = (
        "import sys; "
        "import backpost.__main__ as m, backpost.replay as rp, backpost.report as rep; "
        "loaded = {k for k in ('subtr_actor', 'backpost.watcher', 'backpost.overlay', 'backpost.backfill') "
        "if k in sys.modules}; "
        "assert not loaded, f'eager imports found: {loaded}'; "
        "assert '2v2' in m.MMR_PLAYLISTS; "
        "print('OK')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "OK" in proc.stdout


def test_the_engine_messages_the_app_without_loading_the_app_file(monkeypatch):
    """The owner's plan for 0.2.9001: the engine does not load app.py. Here any import of it fails, and the engine's
    three messages (a run closed, bring it to the front once more, open a match) still go out."""
    monkeypatch.setitem(sys.modules, "backpost.app", None)
    monkeypatch.delattr(backpost, "app", raising=False)
    sent = []
    monkeypatch.setattr(app_signal, "_send", lambda folder, pipe, message, seconds: sent.append(message) or True)
    monkeypatch.setattr(app_signal, "_allow_foreground", lambda: None)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda: False)
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE rl_sessions (id INTEGER PRIMARY KEY, app_opened_at TEXT)")
    con.execute("INSERT INTO rl_sessions (id) VALUES (7)")
    watcher._signal_app(con, 7, "ready")
    watcher._forget_front(7)
    panel = overlay.Overlay()
    panel.open_runner = lambda send: send()
    panel.pending_report = "41"
    panel._open_step("menu")
    con.close()
    assert sent == ["session 7", "session 7 again", "open 41"]


def test_settings_problem_reads_settings_json_once(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "config.yaml").write_text("player_ids: []\n", encoding="utf-8")
    settings_file = frozen.settings_path()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({"data_root": str(data_root)}), encoding="utf-8")

    reads = 0
    orig = frozen._settings_file_state

    def spy_state(*a, **kw):
        nonlocal reads
        reads += 1
        return orig(*a, **kw)

    monkeypatch.setattr(frozen, "_settings_file_state", spy_state)
    assert frozen.settings_problem() is None
    assert reads == 1

    # Unreadable settings.json with valid .bak still restores cleanly
    bak = settings_file.with_name(settings_file.name + ".bak")
    bak.write_text(json.dumps({"data_root": str(data_root)}), encoding="utf-8")
    settings_file.write_text("{corrupt", encoding="utf-8")
    assert frozen.settings_problem() is None
    assert json.loads(settings_file.read_text(encoding="utf-8"))["data_root"] == str(data_root)


# ---------- Overlay skips idle monitor polls, caches RL HWND, single fg pid read ----------

def test_overlay_skips_monitor_poll_when_idle_and_caches_rl_hwnd(monkeypatch):
    ov = overlay.Overlay()
    ov._debrief_monitor_at = 0.0
    monitor_calls = 0

    def spy_monitor():
        nonlocal monitor_calls
        monitor_calls += 1
        return (0, 0, 1920, 1080)

    monkeypatch.setattr(overlay, "rl_monitor_rect", spy_monitor)

    ticks = 0

    def fake_tick(now):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            ov._rl_seen = True  # becomes active -> next iteration polls monitor once
        elif ticks >= 3:
            ov._debrief_stop.set()

    monkeypatch.setattr(ov, "_tick", fake_tick)
    monkeypatch.setattr(ov, "_wait_idle", lambda: None)
    monkeypatch.setattr(ov._debrief_stop, "wait", lambda _t=None: False)
    ov._run_debrief()
    # Ticks 1 and 2 were idle (0 monitor calls); tick 3 ran with _rl_seen=True (1 monitor call)
    assert monitor_calls == 1

    # HWND cache in rl_main_window()
    enum_calls = 0
    alive = [True]

    class FakeU32:
        def IsWindow(self, h):
            return 1 if alive[0] and h == 4242 else 0

        def IsWindowVisible(self, h):
            return 1 if h == 4242 else 0

        def GetWindow(self, h, cmd):
            return 0

        def GetWindowThreadProcessId(self, h, ref):
            ref._obj.value = 999
            return 1

        def EnumWindows(self, cb, lparam):
            nonlocal enum_calls
            enum_calls += 1
            if alive[0]:
                cb(4242, 0)
            return 1

    monkeypatch.setattr(overlay, "_u32", FakeU32())
    monkeypatch.setattr(overlay, "_WNDENUMPROC", lambda fn: fn)
    monkeypatch.setattr(overlay, "image_name", lambda pid: overlay.RL_EXE if pid == 999 else "")
    monkeypatch.setattr(overlay, "_rl_hwnd_cache", None)

    assert overlay.rl_main_window() == 4242
    assert overlay.rl_main_window() == 4242
    assert overlay.rl_main_window() == 4242
    assert enum_calls == 1
    alive[0] = False
    assert overlay.rl_main_window() is None
    assert enum_calls == 2

    # _host_foreground reads opener.foreground_pid once (not twice)
    fg_calls = 0

    def spy_fg():
        nonlocal fg_calls
        fg_calls += 1
        return 777

    monkeypatch.setattr(opener, "foreground_pid", spy_fg)
    monkeypatch.setattr(opener, "in_tree", lambda fg, root: False)
    ov.debrief_proc = SimpleNamespace(pid=123)
    ov.controller.state = "sheet"
    assert ov._host_foreground() is False
    assert fg_calls == 1


# ---------- livestream idle blocking + LiveClient._idle full sleep ----------

def test_livestream_blocks_without_timeout_when_idle(tmp_path):
    rec = livestream.StreamWriter.__new__(livestream.StreamWriter)
    rec.dir = tmp_path
    rec._cur = None
    rec._dirty = False
    rec._reported = set()
    rec._last_flush = time.monotonic()
    timeouts: list = []

    class SpyQueue:
        def __init__(self):
            self._items = [("stop", None, None, None, None)]

        def get(self, timeout=None):
            timeouts.append(timeout)
            if self._items:
                return self._items.pop(0)
            raise queue.Empty

    rec._q = SpyQueue()
    rec._run()
    assert timeouts == [None]

    # When dirty with an open recording, timeout is POLL_S
    timeouts.clear()
    rec._cur = SimpleNamespace(ended_at=None, fh=None)
    rec._dirty = True
    rec._finish = lambda reason: None
    rec._q = SpyQueue()
    rec._run()
    assert timeouts == [livestream.POLL_S]


def test_live_idle_sleeps_full_interval_when_nothing_pending(monkeypatch):
    client = live.LiveClient(owner_ids=(), db_path=":memory:")
    sleeps: list[float] = []
    clock = [100.0]

    def fake_monotonic():
        return clock[0]

    def fake_sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    monkeypatch.setattr(live.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(live.time, "sleep", fake_sleep)
    monkeypatch.setattr(client, "_handle", lambda raw, now_s: None)

    client._idle(5.0)
    assert sleeps == [5.0]

    # When rows are pending, still ticks at 1.0 s intervals
    sleeps.clear()
    client._pending.append(("live_events", ("g", 1.0, "E", "{}", "stats_api")))
    client._idle(3.0)
    assert sleeps == [1.0, 1.0, 1.0]


# ---------- Benchmark/threshold cache, Epic DPAPI cache, scandir ----------

def test_benchmarks_and_thresholds_cached_by_stat(monkeypatch, tmp_path):
    bfile = tmp_path / "benchmarks.json"
    bfile.write_text(json.dumps({
        "bcpm": {"higher_is_better": True, "definition": "d", "playlists": {"11": {"value": 350.0}}}
    }), encoding="utf-8")
    tfile = tmp_path / "thresholds.json"
    tfile.write_text(json.dumps({"11": {"champion": 1200}, "13": {"champion": 1200}}), encoding="utf-8")

    b_loads = 0
    orig_json_load = benchmarks.json.load

    def spy_load(fh):
        nonlocal b_loads
        b_loads += 1
        return orig_json_load(fh)

    monkeypatch.setattr(benchmarks.json, "load", spy_load)
    assert benchmarks.load(path=bfile)["bcpm"][11].value == 350.0
    assert benchmarks.load(path=bfile)["bcpm"][11].value == 350.0
    assert b_loads == 1

    # Modify file size -> cache busts
    bfile.write_text(json.dumps({
        "bcpm": {"higher_is_better": True, "definition": "d2", "playlists": {"11": {"value": 410.0}}}
    }), encoding="utf-8")
    assert benchmarks.load(path=bfile)["bcpm"][11].value == 410.0
    assert b_loads == 2

    t_loads = 0
    orig_loads = rank_benchmarks.json.loads

    def spy_loads(text):
        nonlocal t_loads
        t_loads += 1
        return orig_loads(text)

    monkeypatch.setattr(rank_benchmarks.json, "loads", spy_loads)
    first = rank_benchmarks.thresholds(path=tfile)
    first["11"]["champion"] = 9999  # caller mutation must not pollute cache
    second = rank_benchmarks.thresholds(path=tfile)
    assert second["11"]["champion"] == 1200
    assert t_loads == 1


def test_epic_load_caches_dpapi_decryption(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(epic, "_load_cache", None)
    unprotect_calls = 0

    def fake_dpapi(data: bytes, protect: bool) -> bytes:
        nonlocal unprotect_calls
        if not protect:
            unprotect_calls += 1
            return data[::-1]
        return data[::-1]

    monkeypatch.setattr(epic, "_dpapi", fake_dpapi)
    epic._save({"account_id": "abc123", "refresh_token": "rt1", "display_name": "P"})
    # Clear cache once to simulate cold process start reading existing file
    monkeypatch.setattr(epic, "_load_cache", None)

    for _ in range(5):
        got = epic._load()
        assert got is not None and got["account_id"] == "abc123"
        got["account_id"] = "mutated"
    assert unprotect_calls == 1

    # Updating the file busts cache cleanly
    epic._save({"account_id": "def456", "refresh_token": "rt2", "display_name": "P2"})
    assert epic._load()["account_id"] == "def456"
    assert unprotect_calls == 1  # populated directly by _save


def test_check_replays_uses_scandir(monkeypatch, tmp_path):
    old = tmp_path / "a.replay"
    new = tmp_path / "B.REPLAY"
    other = tmp_path / "notes.txt"
    old.write_bytes(b"1")
    new.write_bytes(b"2")
    other.write_bytes(b"3")
    now = 1_700_000_000.0
    os.utime(old, (now - 600, now - 600))
    os.utime(new, (now - 30, now - 30))
    os.utime(other, (now - 1, now - 1))

    scandir_calls = 0
    orig_scandir = os.scandir

    def spy_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return orig_scandir(path)

    monkeypatch.setattr(app_settings.os, "scandir", spy_scandir)
    chk = app_settings.check_replays(tmp_path, now=now)
    assert scandir_calls == 1
    assert chk.level == "ok"
    assert "30 s ago" in chk.text
