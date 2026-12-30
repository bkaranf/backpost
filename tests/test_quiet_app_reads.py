"""Quiet-app read, cache, cleanup, and single-source game state behavior."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

from backpost import (
    app,
    app_settings,
    backfill,
    config,
    db,
    epic,
    journal,
    lobby,
    matches,
    opener,
    overlay,
    progress,
    report,
    rl_launch,
    stat_list,
)


def test_tray_has_latest_caches_true_and_unchanged_empty_until_folder_changes(tmp_path, monkeypatch):
    db_path = tmp_path / "backpost.db"
    con = db.connect(db_path)
    try:
        con.execute(
            "INSERT INTO games (played_at, player_id, playlist_id, own_score, opp_score, won) "
            "VALUES ('2026-12-22T12:00:00', 'Epic:p1', 11, 2, 1, 1)"
        )
        con.commit()
    finally:
        con.close()

    api = SimpleNamespace(_db_path=lambda: str(db_path), _cfg_or_none=lambda: None, _data_change=0)
    shell = app._App.__new__(app._App)
    shell.api = api

    opens = 0
    real_ro = db.connect_readonly

    def counted_ro(*a, **kw):
        nonlocal opens
        opens += 1
        return real_ro(*a, **kw)

    monkeypatch.setattr(db, "connect_readonly", counted_ro)
    assert [shell.has_latest() for _ in range(6)] == [True] * 6
    assert opens == 1

    # Switching data folder invalidates the cached True answer.
    empty_path = tmp_path / "empty.db"
    db.connect(empty_path).close()
    api._db_path = lambda: str(empty_path)
    api._data_change = 1
    assert shell.has_latest() is False
    opens_after_first_empty = opens
    # Steady-state idle empty database does not reopen SQLite on subsequent tray passes.
    assert [shell.has_latest() for _ in range(5)] == [False] * 5
    assert opens <= opens_after_first_empty + 1


def test_has_latest_false_cache_invalidates_on_config_change(tmp_path):
    db_path = tmp_path / "backpost.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: [x]\nplaylists: [11]\n", encoding="utf-8")
    con = db.connect(db_path)
    try:
        con.execute(
            "INSERT INTO matches (match_guid, playlist, mode, ended_at, won, own_score, opp_score, outcome) "
            "VALUES ('G-OTHER', 13, '3v3', '2026-12-22T12:00:00+00:00', 1, 2, 1, 'win')"
        )
        con.commit()
    finally:
        con.close()

    api = SimpleNamespace(
        _db_path=lambda: str(db_path),
        _config=cfg_path,
        _cfg_or_none=lambda: config.load(cfg_path),
        _data_change=0,
    )
    shell = app._App.__new__(app._App)
    shell.api = api
    assert shell.has_latest() is False
    assert shell.has_latest() is False  # Settle WAL stamp so the False cache is active
    # Enabling playlist 13 in config.yaml must invalidate the cached False answer.
    cfg_path.write_text("player_ids: [x]\nplaylists: [11, 13]\n", encoding="utf-8")
    assert shell.has_latest() is True


def test_journal_rl_check_settles_once_nothing_left_to_ask(tmp_path):
    db_path = tmp_path / "journal.db"
    con = db.connect(db_path)
    try:
        con.execute("INSERT INTO rl_sessions (started_at, ended_at) VALUES ('2026-12-22T12:00:00', NULL)")
        con.commit()
        key = journal.live_session_of(con)
        journal.save(con, key, "mood", 4)
        journal.save(con, key, "sleep", 7.5)
        journal.save(con, key, "substances", ["none"])
        journal.mark(con, key, journal.MARK_START)
        journal.mark(con, key, journal.MARK_POPUP)
        con.commit()
    finally:
        con.close()

    opens = 0
    real_connect = db.connect

    def counted_open(p):
        nonlocal opens
        opens += 1
        return real_connect(p)

    tracker = journal.Tracker(db_path, enabled=True, reminders=True, opener=counted_open)
    for i in range(8):
        tracker.rl_check(True, "live")
        # Live client writes every ~2 s during a match must not make settled rl_check reopen SQLite.
        wcon = db.connect(db_path)
        try:
            wcon.execute(
                "INSERT INTO live_events (match_guid, event, data) VALUES (?, 'UpdateState', '{}')",
                (f"G{i}",),
            )
            wcon.commit()
        finally:
            wcon.close()
    assert opens == 1

    # Game close resets the settled state so the next launch checks again.
    tracker.rl_check(False, "menu")
    tracker.rl_check(True, "menu")
    assert opens == 2
    # Settled in the menu also skips reopening SQLite when nothing writes to the database.
    for _ in range(5):
        tracker.rl_check(True, "menu")
    assert opens == 2


def test_overlay_pad_polls_throttle_config_stat_and_refresh_on_bindings_check(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: [x]\nsheet_pad: l3\nreport_pad: r3\n", encoding="utf-8")
    ov = overlay.Overlay.__new__(overlay.Overlay)
    ov.config_path = cfg_path
    ov._keys_posted = True
    ov._keys_stamp = None
    ov._keys_target = None
    ov.hotkeys = {}
    ov._hotkey_tid = None

    stats = 0
    real_stat = Path.stat
    cfg_str = str(cfg_path).lower()

    def counted_stat(self, *a, **kw):
        nonlocal stats
        if str(self).lower() == cfg_str:
            stats += 1
        return real_stat(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", counted_stat)
    for _ in range(20):
        assert ov._sheet_button() == lobby.PADS["l3"][0]
        assert ov._report_button() == lobby.PADS["r3"][0]
    assert stats == 2

    # A Settings save is picked up once _check_bindings observes the file change.
    cfg_path.write_text("player_ids: [x]\nsheet_pad: back\nreport_pad: start\n", encoding="utf-8")
    ov._check_bindings()
    assert ov._sheet_button() == lobby.PADS["back"][0]
    assert ov._report_button() == lobby.PADS["start"][0]


def test_match_detail_skips_live_players_when_stored_detail_exists(tmp_path, monkeypatch):
    db_path = tmp_path / "detail.db"
    con = db.connect(db_path)
    try:
        cur = con.execute(
            "INSERT INTO games (played_at, player_id, playlist_id, own_score, opp_score, won, match_guid) "
            "VALUES ('2026-12-22T12:00:00', 'Epic:p1', 11, 2, 1, 1, 'GUIDDETAIL')"
        )
        gid = cur.lastrowid
        con.execute(
            "INSERT INTO live_events (match_guid, event, data) VALUES ('GUIDDETAIL', 'UpdateState', ?)",
            (json.dumps({"Game": {"bOvertime": True}, "Players": []}),),
        )
        con.commit()
        fake_detail = {
            "match_guid": "GUIDDETAIL",
            "overtime": True,
            "length_s": 320.0,
            "boost": [],
            "marks": [],
            "goals": [],
            "cells": [],
            "speed": {},
            "players": [{"name": "Me", "remote_id": "Epic:p1", "team": 0, "score": 300,
                         "goals": 2, "assists": 0, "saves": 1, "shots": 3, "is_bot": False}],
        }
        calls = 0
        real_lp = report._live_players

        def counted_lp(*a, **kw):
            nonlocal calls
            calls += 1
            return real_lp(*a, **kw)

        monkeypatch.setattr(report, "_live_players", counted_lp)
        monkeypatch.setattr("backpost.match_store.lookup", lambda _c, _g: ("ready", fake_detail))
        res = matches.match_detail(con, gid, tmp_path)
        assert res["hero"]["overtime"] is True
        assert calls == 0

        # Header-only detail (frames=False) must still consult live_events for overtime.
        header_only = dict(fake_detail, overtime=False, frames=False)
        monkeypatch.setattr("backpost.match_store.lookup", lambda _c, _g: ("unavailable", header_only))
        res_hdr = matches.match_detail(con, gid, tmp_path)
        assert res_hdr["hero"]["overtime"] is True
        assert calls == 1
    finally:
        con.close()


def test_better_side_caches_results_per_baseline_data(monkeypatch):
    stat_list._BETTER_CACHE.clear()
    calls = 0
    real_sp = stat_list.spearman

    def counted_sp(*a, **kw):
        nonlocal calls
        calls += 1
        return real_sp(*a, **kw)

    monkeypatch.setattr(stat_list, "spearman", counted_sp)
    keys = stat_list.listed_keys()
    first = {k: stat_list.better_side(11, k) for k in keys}
    first_calls = calls
    assert first_calls > 0
    second = {k: stat_list.better_side(11, k) for k in keys}
    third = {k: stat_list.better_side(11, k) for k in keys}
    assert second == first and third == first
    assert calls == first_calls


def test_db_optimize_runs_safely(tmp_path):
    db_path = tmp_path / "opt.db"
    con = db.connect(db_path)
    try:
        for i in range(5):
            con.execute(
                "INSERT INTO games (played_at, player_id, playlist_id, own_score, opp_score, won) "
                "VALUES (?, 'Epic:p1', 11, 2, 1, 1)",
                (f"2026-12-22T12:0{i}:00",),
            )
        con.commit()
        con.execute("SELECT id FROM games WHERE played_at > '2026-01-01'").fetchall()
        db.optimize(con)
        stat_rows = con.execute("SELECT tbl FROM sqlite_stat1 WHERE tbl = 'games'").fetchall()
        assert len(stat_rows) >= 1
    finally:
        con.close()
    # Closed connection never raises.
    db.optimize(con)


def test_replay_key_skips_guid_rows_and_prunes_stale_entries(tmp_path):
    db_path = tmp_path / "keys.db"
    con = db.connect(db_path)
    try:
        r1 = tmp_path / "with_guid.replay"
        r1.write_bytes(b"abc")
        key, guid = backfill._stored_game_key(con, r1, "Epic:p1", guid="ABCD-1234")
        assert key.startswith("guid:") and guid is not None
        assert con.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'replay_key:%'").fetchone()[0] == 0

        keep_file = tmp_path / "no_guid_keep.replay"
        keep_file.write_bytes(b"keep")
        gone_file = tmp_path / "no_guid_gone.replay"
        gone_file.write_bytes(b"gone")
        backfill._stored_game_key(con, keep_file, "Epic:p1", guid=None)
        backfill._stored_game_key(con, gone_file, "Epic:p1", guid=None)
        # Legacy row with a guid stored in meta should also be pruned.
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            ("replay_key:" + json.dumps([str(r1), "Epic:p1"]), json.dumps([3, 1, "guid:abcd1234|Epic:p1", "abcd1234"])),
        )
        con.commit()
        gone_file.unlink()

        removed = backfill.prune_replay_keys(con)
        assert removed == 2
        remaining = [r[0] for r in con.execute("SELECT key FROM meta WHERE key LIKE 'replay_key:%'").fetchall()]
        assert len(remaining) == 1
        assert json.loads(remaining[0][len("replay_key:"):])[0] == str(keep_file)
    finally:
        con.close()


def test_settings_and_replays_status_avoid_duplicate_reads_and_ignore_replay_dirs(tmp_path, monkeypatch):
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    (demos / "real.replay").write_bytes(b"x")
    (demos / "dir.replay").mkdir()

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(config.bootstrap_text() + f"\ndemos_dir: {demos.as_posix()}\n", encoding="utf-8")

    api = app.Api(SimpleNamespace(status=lambda: {}, _log=lambda *a: None), tmp_path / "reports", cfg_path)
    api._check_env = lambda: {"documents": tmp_path}

    cfg_loads = 0
    real_load = config.load

    def counted_load(*a, **kw):
        nonlocal cfg_loads
        cfg_loads += 1
        return real_load(*a, **kw)

    monkeypatch.setattr(config, "load", counted_load)
    res = api.settings()
    assert res["error"] is None
    assert cfg_loads == 1

    scandirs = 0
    real_scandir = os.scandir

    def counted_scandir(p, *a, **kw):
        nonlocal scandirs
        if Path(p).resolve() == demos.resolve():
            scandirs += 1
        return real_scandir(p, *a, **kw)

    acct_reads = 0

    def fake_acct():
        nonlocal acct_reads
        acct_reads += 1
        return {"account_id": "abc12345", "display_name": "Tester", "needs_sign_in": False}

    api._replay_count_cache = None
    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(epic, "account", fake_acct)
    rs = api.replays_status()
    assert rs["count"] == 1
    assert scandirs == 1
    assert acct_reads == 1

    dir_only = tmp_path / "DirOnly"
    dir_only.mkdir()
    (dir_only / "folder.replay").mkdir()
    cnt, chk = app_settings.scan_replays(dir_only)
    assert cnt == 0
    assert chk.level == "empty"
    assert app_settings.check_replays(dir_only).level == "empty"


def test_on_closing_clears_progress_cache():
    progress._CACHE[("test", 11)] = (1, ("owner", [], [], [], {}))
    shell = app._App.__new__(app._App)
    shell.closing_for_real = False
    shell.notified = True
    shell.icon = None
    shell.window = SimpleNamespace(hide=lambda: None)
    shell._save_rect = lambda: None
    shell._page_shown = lambda _shown: None

    assert shell.on_closing() is False
    assert len(progress._CACHE) == 0


def test_rl_launch_follows_opener_shared_state_without_lag(monkeypatch):
    rl_launch._reset()
    now = [100.0]
    procs = [[(1234, 0, "rocketleague.exe")]]
    monkeypatch.setattr(opener, "_clock", lambda: now[0])
    monkeypatch.setattr(opener, "_processes", lambda: procs[0])
    monkeypatch.setattr(opener, "_open_process", lambda _pid: None)

    assert opener.rl_running(fresh=True) is True
    assert rl_launch.rl_running() is True

    # Flip game closed in opener within 0.1 s: rl_launch reflects False immediately.
    now[0] = 100.1
    procs[0] = [(1, 0, "explorer.exe")]
    assert opener.rl_running(fresh=True) is False
    assert rl_launch.rl_running() is False
    rl_launch._reset()


def test_rl_launch_failed_snapshot_stays_unknown(monkeypatch):
    rl_launch._reset()
    monkeypatch.setattr(opener, "_processes", lambda: [])
    rl_launch._refresh()
    assert opener.rl_last_unknown() is True
    assert opener._rl_answer is None
    assert opener._rl_stamp is None
    rl_launch._reset()


def test_rl_launch_held_handle_end_returns_false_not_none(monkeypatch):
    rl_launch._reset()
    alive = [True]
    closed = []
    monkeypatch.setattr(opener, "_processes", lambda: [(1234, 0, "rocketleague.exe")])
    monkeypatch.setattr(opener, "_open_process", lambda _pid: 99)
    monkeypatch.setattr(opener, "_process_running", lambda _h: alive[0])
    monkeypatch.setattr(opener, "_close_handle", lambda h: closed.append(h))
    monkeypatch.setattr(opener, "_start_window_watch", lambda _p, _h: None)

    assert opener.rl_running(fresh=True) is True
    assert rl_launch.rl_running() is True
    alive[0] = False
    answer, fresh = opener.cached_rl_running()
    assert answer is False and fresh is False
    assert closed == [99]
    assert opener._rl_answer is False and opener._rl_stamp is None
    rl_launch._reset()


def test_rl_launch_never_waits_on_busy_snapshot_lock(monkeypatch):
    rl_launch._reset()
    entered, release = threading.Event(), threading.Event()

    def blocked_procs():
        entered.set()
        release.wait(5)
        return [(1, 0, "explorer.exe")]

    monkeypatch.setattr(opener, "_processes", blocked_procs)
    t = threading.Thread(target=lambda: opener.rl_running(fresh=True), daemon=True)
    t.start()
    assert entered.wait(5)
    try:
        answer, fresh = opener.cached_rl_running()
        assert fresh is False and answer is None
    finally:
        release.set()
        t.join(5)
        rl_launch._reset()


def _extract_fn(src: str, name: str) -> str:
    start = src.index("function " + name + "(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


def test_ui_controller_quiet_polls_rank_picks_and_prefetch(tmp_path):
    node = shutil.which("node")
    assert node, "node runs the controller checks"
    root = Path(app.__file__).resolve().parents[1]
    ts = (root / "ui" / "src" / "shell" / "controller.ts").read_text(encoding="utf-8")
    progress_ts = (root / "ui" / "src" / "shell" / "progress.ts").read_text(encoding="utf-8")
    script = (
        "type A = any;\n"
        "const PG_RANGES = ['last20', '30d', '90d', 'all'] as const;\n"
        "const PREFETCH_DELAY_MS = 10;\n"
        "const EPIC_POLL_MS = 2000;\n"
        "const SH: A = {page: 'home'};\n"
        "const SX: A = {timer: 0};\n"
        "const SU: A = {fetchBusy: false, replaysAsking: false, replaysFailed: false, lastFetch: null, replays: null};\n"
        "const HS: A = {replays: null};\n"
        "const BW: A = {open: false, busy: false};\n"
        "const document: A = {hidden: false, hasFocus: () => false};\n"
        "let hostHidden = false;\n"
        "const pageHidden = (): boolean => document.hidden || hostHidden;\n"
        "const bridgeUp = (): boolean => true;\n"
        "const need = (res: A): A => { if (!res.ok) throw new Error('bad'); return res.data; };\n"
        "const fault = () => () => {};\n"
        "const PG: A = {bgTimer: 0, bgQueue: [], cache: new Map(), flying: '', bgFlying: '', game: 1, playlist: '2v2', bands: {}};\n"
        "const pgKey = (pl: string, r: string, b: string | null) => `${pl}|${r}|${b || ''}`;\n"
        "const pgPlaylist = () => PG.playlist;\n"
        "const pgBand = () => null;\n"
        "const timers: {id: number; fn: Function; ms: number; cleared?: boolean}[] = [];\n"
        "let nextId = 1;\n"
        "(globalThis as A).setTimeout = (fn: Function, ms: number) => { const id = nextId++; timers.push({id, fn, ms}); return id; };\n"
        "(globalThis as A).clearTimeout = (id: number) => { const t = timers.find(x => x.id === id); if (t) t.cleared = true; };\n"
        "(globalThis as A).setInterval = () => 999;\n"
        "(globalThis as A).clearInterval = () => {};\n"
        "const MX: A = {sel: 1, detailId: 1, detail: {rank: {own: 'champion', used: 'champion'}}, band: null, bandAsk: false, bandFlying: false, seq: 0};\n"
        "const MS: A = {id: 0, data: null, loading: false, band: null};\n"
        "const matchAsks: A[] = [];\n"
        "const resolvers: Function[] = [];\n"
        "let replayLoads = 0;\n"
        "function drawMatchView(): void {}\n"
        "function loadStats(): void {}\n"
        "function ask(name: string, ...args: A[]): Promise<A> {\n"
        "  if (name === 'match') { matchAsks.push(args); return new Promise(res => resolvers.push(() => res({ok: true, data: {ok: true, rank: {own: 'champion', used: args[1] || 'champion'}}}))); }\n"
        "  return Promise.resolve({ok: true, data: {status: 'pending'}});\n"
        "}\n"
        + _extract_fn(progress_ts, "scheduleRangePrefetch") + "\n"
        + _extract_fn(ts, "askMatchRank") + "\n"
        + _extract_fn(ts, "pickMatchRank") + "\n"
        "let epicTimer: A = null, epicTry = 1, epicEnds = Date.now() + 60000, epicPaused = 0;\n"
        "let fetchTimer: A = null, pollTimer: A = null, wasHidden = false, shellHeld = false;\n"
        "function endEpicForm(): number { return ++epicTry; }\n"
        "function epicMessage(): void {}\n"
        "function dropSignIn(): void {}\n"
        "function epicSignedIn(): void {}\n"
        "function loadReplays(): void { replayLoads += 1; }\n"
        "function clipboardArm(): void {}\n"
        "function clipboardCheck(): void {}\n"
        "function closeJournalPast(): void {}\n"
        "function stopStrip(): void {}\n"
        "function flush(): void {}\n"
        "function loadSettings(): void {}\n"
        "function drawShell(): void {}\n"
        "function loadSession(): void {}\n"
        "function poll(): void {}\n"
        "function pollRun(): void {}\n"
        "function drawAccount(): void {}\n"
        "function replaysMessage(): void {}\n"
        "const DOWNLOAD = {failed: 'f', busy: 'b'};\n"
        "function fetchError(s: string): string { return s; }\n"
        + _extract_fn(ts, "pollEpic") + "\n"
        + _extract_fn(ts, "renderReplays") + "\n"
        + _extract_fn(ts, "onVisibility") + "\n"
        "async function main() {\n"
        "  // 1. Prefetch skipped while on Home, scheduled on Progress\n"
        "  scheduleRangePrefetch('2v2', '90d', null, 1);\n"
        "  const homeTimers = timers.length;\n"
        "  SH.page = 'progress';\n"
        "  scheduleRangePrefetch('2v2', '90d', null, 1);\n"
        "  const progressTimers = timers.length;\n"
        "  // 2. Match A rank pick in flight, switch to Match B and pick rank -> Match B asked when A lands\n"
        "  pickMatchRank('grand_champion');\n"
        "  pickMatchRank('ssl');\n"
        "  const inFlightAfterRapid = matchAsks.length;\n"
        "  MX.sel = 2; MX.detailId = 2; MX.band = null; MX.bandAsk = false;\n"
        "  pickMatchRank('diamond');\n"
        "  resolvers.shift()!();\n"
        "  await new Promise(r => setImmediate(r));\n"
        "  await new Promise(r => setImmediate(r));\n"
        "  // 3. Sign-in poll and download poll stop while hidden and resume when shown\n"
        "  pollEpic(1);\n"
        "  renderReplays({fetching: true, signed_in: false});\n"
        "  const activeBeforeHide = !!(epicTimer && fetchTimer);\n"
        "  document.hidden = true;\n"
        "  onVisibility();\n"
        "  const clearedOnHide = epicTimer === null && fetchTimer === null && epicPaused === 1;\n"
        "  const countWhileHidden = timers.length;\n"
        "  pollEpic(1);\n"
        "  renderReplays({fetching: true, signed_in: false});\n"
        "  const scheduledWhileHidden = timers.length - countWhileHidden;\n"
        "  document.hidden = false;\n"
        "  onVisibility();\n"
        "  const resumedOnShow = epicTimer !== null && epicPaused === 0 && replayLoads >= 1;\n"
        "  console.log(JSON.stringify({homeTimers, progressTimers, inFlightAfterRapid, matchAsks, activeBeforeHide, clearedOnHide, scheduledWhileHidden, resumedOnShow}));\n"
        "}\nmain();\n"
    )
    mts = tmp_path / "quiet_ui_check.mts"
    mts.write_text(script, encoding="utf-8")
    run = subprocess.run([node, str(mts)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    out = json.loads(run.stdout)
    assert out["homeTimers"] == 0
    assert out["progressTimers"] == 1
    assert out["inFlightAfterRapid"] == 1
    assert out["matchAsks"] == [[1, "grand_champion"], [2, "diamond"]]
    assert out["activeBeforeHide"] is True
    assert out["clearedOnHide"] is True
    assert out["scheduledWhileHidden"] == 0
    assert out["resumedOnShow"] is True


def test_ui_stat_summary_skips_folded_groups_and_slot_skips_unchanged_rerender(tmp_path):
    node = shutil.which("node")
    assert node, "node runs the StatSummary and Slot checks"
    root = Path(app.__file__).resolve().parents[1]
    src = (root / "ui" / "src" / "surfaces" / "StatSummary.tsx").read_text(encoding="utf-8")
    start = src.index("export function summaryRows(")
    body_start = src.index("total: number} {", start) + len("total: number} ")
    depth, i = 0, body_start
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            fn_src = src[start:i + 1].replace("export function ", "function ")
            break
        i += 1
    mount_src = (root / "ui" / "src" / "mount.ts").read_text(encoding="utf-8")
    slot_start = mount_src.index("export const Slot") if "export const Slot" in mount_src else mount_src.index("export function Slot")
    slot_end = mount_src.index("const api:", slot_start)
    slot_decl = mount_src[slot_start:slot_end]
    react_path = (root / "ui" / "node_modules" / "react" / "index.js").as_posix()
    script = (
        "import {createRequire} from 'node:module';\n"
        f"const React = createRequire(import.meta.url)('{react_path}');\n"
        "const {createElement, memo} = React;\n"
        "const useSyncExternalStore = (_sub: any, snap: any) => snap();\n"
        "const THEME_NAME = 'dark', THEME_MODE = 'dark';\n"
        "const surfaces = new Map();\n"
        "const subscribe = () => () => {};\n"
        "const propsOf = () => null;\n"
        "const drawn = () => null;\n"
        + slot_decl.replace("export ", "") + "\n"
        "const slotIsMemo = Slot && Slot.$$typeof === Symbol.for('react.memo');\n"
        "type OwnerStats = any; type Row = any;\n"
        "const str = (v: unknown): string => typeof v === 'string' ? v : '';\n"
        "const num = (v: number, d: number): string => v.toFixed(d);\n"
        "const isCount = (v: unknown): v is number => typeof v === 'number';\n"
        "const statValue = (v: unknown): string => String(v ?? '–');\n"
        "const shownDiff = (): string | null => null;\n"
        "const sideName = (): string => 'neutral';\n"
        + fn_src + "\n"
        "const stats = {\n"
        "  games: 2,\n"
        "  default: ['a'],\n"
        "  groups: [{key: 'g1', label: 'Group 1'}],\n"
        "  stats: {a: {label: 'Alpha', group: 'g1'}, b: {label: 'Beta', group: 'g1'}},\n"
        "  values: {a: 10, b: 20},\n"
        "  baseline: {a: 9, b: 18},\n"
        "  counts: {a: 2, b: 2},\n"
        "};\n"
        "const folded = summaryRows(stats, false, false);\n"
        "const opened = summaryRows(stats, false, true);\n"
        "console.log(JSON.stringify({slotIsMemo, folded, opened}));\n"
    )
    mts = tmp_path / "stat_summary_and_slot_check.mts"
    mts.write_text(script, encoding="utf-8")
    run = subprocess.run([node, str(mts)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    out = json.loads(run.stdout)
    assert out["slotIsMemo"] is True
    assert out["folded"]["total"] == 2
    assert out["folded"]["groups"] == []
    assert [r["key"] for r in out["folded"]["first"]] == ["a"]
    assert len(out["opened"]["groups"]) == 1
    assert [r["key"] for r in out["opened"]["groups"][0]["rows"]] == ["a", "b"]

