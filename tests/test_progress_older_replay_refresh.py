"""Open Progress refresh when an older replay of a batch finishes after a newer match, plus playlist-scoped cache
invalidation and newest-match wait preservation. Runs the real controller (ui/src/shell/controller.ts and
progress.ts) under Node."""
from helpers_page_controller import run_page

ENGINE = r"""
const STATS = {speed: 'Average speed', saves: 'Saves'};
let who = 'first', matches = {first: {'2v2': [5, 5], '3v3': [20, 10]}, second: {'2v2': [3, 7], '3v3': [0, 0]}};
const total = pl => matches[who][pl][0] + matches[who][pl][1];
Object.assign(engine, {
  latest_report: () => ({latest: {game_id: 1, mode: '3v3', replay: true}}),
  progress: (playlist, range, band) => ({ok: true, playlist, range, band: band || null, own_band: null, who,
    record: {wins: matches[who][playlist][0], losses: matches[who][playlist][1]}}),
  progress_stats: playlist => ({ok: true, playlist, groups: [], default: Object.keys(STATS),
    stats: Object.fromEntries(Object.entries(STATS).map(([key, label]) => [key, {label, games: total(playlist)}]))}),
  progress_trend: (playlist, range, key) => ({ok: true, playlist, range, key, n: total(playlist)}),
});
const page = (p = drawn.progress) => [p.data?.playlist, p.data && `${p.data.record.wins}-${p.data.record.losses}`,
  p.statList?.stats[p.statKey]?.games, p.trend?.key, p.trend?.n];
"""


def test_an_older_replay_finishing_after_the_newest_updates_open_progress_without_a_new_visit():
    """Stated intent: when the newest replay of a batch finishes first and an older replay finishes later, the open
    Progress page updates quietly to match a fresh visit on count, picker average and trend average, and stops asking
    once the batch is done."""
    got = run_page(ENGINE + r"""
    let rev = '1v1=0:0:0|2v2=30:30:200|3v3=0:0:0|r=90:0', latestId = 30, count = 30, avg = 10, wait = null;
    Object.assign(engine, {
      latest_report: () => ({latest: {game_id: latestId, mode: '2v2', replay: true}, progress_rev: rev}),
      progress: (playlist, range, band) => ({ok: true, playlist, range, band: band || null, own_band: null,
        games: count, record: {wins: count, losses: 0}, stats_wait: wait}),
      progress_stats: playlist => ({ok: true, playlist, groups: [], default: ['speed'],
        stats: {speed: {label: 'Average speed', games: count, recent: avg}}}),
      progress_trend: (playlist, range, key) => ({ok: true, playlist, range, key, n: count, recent: avg}),
    });
    const view = () => [drawn.progress.data?.games, drawn.progress.statList?.stats?.speed?.recent,
      drawn.progress.trend?.recent];
    const poll = async (step = () => {}) => {
      const seen = asked.length;
      await away(step);
      return asked.slice(seen).map(c => c[0]).filter(n => n.startsWith('progress'));
    };

    await open();
    await go('progress');
    const initial = view(), from = draws.progress.length;

    await poll(() => { latestId = 31; rev = '1v1=0:0:0|2v2=31:31:231|3v3=0:0:0|r=93:0'; count = 31; avg = 10; wait = 2; });
    await poll(() => { rev = '1v1=0:0:0|2v2=31:31:231|3v3=0:0:0|r=94:0'; wait = null; });
    const afterNewest = view();

    const olderPolls = [];
    olderPolls.push(await poll(() => { rev = '1v1=0:0:0|2v2=32:32:263|3v3=0:0:0|r=96:0'; count = 32; avg = 13; wait = null; }));
    olderPolls.push(await poll());
    olderPolls.push(await poll());
    const afterOlder = view();
    const quiet = draws.progress.slice(from).every(p => !p.busy && !p.trendBusy);

    await go('home');
    await go('progress');
    const revisit = view();

    await go('home');
    const onHome = await poll(() => { rev = '1v1=0:0:0|2v2=33:33:296|3v3=0:0:0|r=99:0'; count = 33; avg = 15; });
    await go('progress');
    const afterHomeReturn = view();

    out({initial, afterNewest, olderPolls, afterOlder, revisit, quiet, onHome, afterHomeReturn});
    """)
    asks = ["progress", "progress_stats", "progress_trend"]
    assert got["initial"] == [30, 10, 10]
    assert got["afterNewest"] == [31, 10, 10]
    assert got["olderPolls"] == [asks, [], []]
    assert got["afterOlder"] == [32, 13, 13]
    assert got["revisit"] == got["afterOlder"]
    assert got["quiet"] is True
    assert got["onHome"] == []
    assert got["afterHomeReturn"] == [33, 15, 15]


def test_real_api_older_sixth_match_and_late_rows_match_a_new_visit(tmp_path):
    """Real Api + SQLite + controller check: five 2v2 matches of 1,000, then an older sixth of 1,600 in the same
    range. Each stage (older game stored, late site_aligned rows, late subtr rows) refreshes open Progress once and
    quietly to count 6 and average 1,100 matching a fresh visit; live-match writes and idle polls ask nothing."""
    import json
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from backpost import app, brand, db, progress as pg_mod, site_stats, stat_list, stat_views, stats_store

    stat_views._CACHE.clear()
    pg_mod.clear_cache()
    owner = "Epic:player1"
    data_dir = tmp_path / "data"
    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = data_dir / "config.yaml"
    cfg_path.write_text(f"player_ids:\n  - {owner}\n", encoding="utf-8")
    db_path = data_dir / brand.DB_NAME
    now = datetime.now(timezone.utc)
    fmt = lambda dt: dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S")

    def insert_match(con, idx, when, value, *, include_later=True):
        key = f"REAL{idx:028d}"
        gid = db.insert_game(con, {
            "path": f"real-{idx}.replay", "player_id": owner, "played_at": fmt(when),
            "playlist_id": 11, "team_size": 2, "won": 1, "own_score": 3, "opp_score": 1,
            "duration_s": 300.0, "match_guid": key, "game_key": key,
            "percent_supersonic_speed": value, "avg_speed": 1450.0, "bcpm": 400.0,
            "amount_stolen": 400.0, "percent_behind_ball": 70.0,
        })
        con.execute("UPDATE games SET parsed_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), gid))
        stats_store.write_stats(con, key, [
            {"player": owner, "key": "percent_supersonic_speed", "value": value, "is_owner": True},
            {"player": owner, "key": "avg_speed", "value": 1450.0, "is_owner": True},
            {"player": owner, "key": "bcpm", "value": 400.0, "is_owner": True},
            {"player": owner, "key": "amount_stolen", "value": 400.0, "is_owner": True},
            {"player": owner, "key": "percent_behind_ball", "value": 70.0, "is_owner": True},
        ], "replay", "test", played_at=fmt(when))
        if include_later:
            write_site(con, key, when, value)
            write_subtr(con, key, when, value)
        else:
            con.commit()
        return gid, key

    def write_site(con, key, when, value):
        stats_store.write_stats(con, key, [
            {"player": owner, "key": "positioning.avg_distance_to_ball", "value": value, "is_owner": True},
            {"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0},
        ], site_stats.SOURCE, "test", played_at=fmt(when))
        con.commit()

    def write_subtr(con, key, when, value):
        stats_store.write_stats(con, key, [
            {"player": owner, "key": "powerslide.press_count", "value": value, "is_owner": True},
        ], "subtr", "test", played_at=fmt(when))
        con.commit()

    sup = SimpleNamespace(
        status=lambda: SimpleNamespace(state="watching", rl_connected=False, last_line="", restart_in=None,
                                       off=False, replay_folder_missing=False, overlay_stopped=False),
        is_off=lambda: False,
    )
    api = app.Api(sup, reports_dir, cfg_path)
    keys = ("movement.percent_supersonic_speed", "positioning.avg_distance_to_ball", "movement.count_powerslide")

    def snap():
        return {
            "latest_report": api.latest_report(),
            "progress": api.progress("2v2", "90d"),
            "progress_stats": api.progress_stats("2v2"),
            "trends": {k: api.progress_trend("2v2", "90d", k) for k in keys},
        }

    try:
        con = db.connect(db_path)
        for i in range(1, 5):
            insert_match(con, i, now - timedelta(days=10 - i), 1000.0)
        newest_gid, _ = insert_match(con, 5, now - timedelta(hours=1), 1000.0)
        con.close()
        s0 = snap()

        older_when = now - timedelta(days=5)
        con = db.connect(db_path)
        _, older_key = insert_match(con, 6, older_when, 1600.0, include_later=False)
        con.close()
        s1 = snap()

        con = db.connect(db_path)
        write_site(con, older_key, older_when, 1600.0)
        con.close()
        s2 = snap()

        con = db.connect(db_path)
        write_subtr(con, older_key, older_when, 1600.0)
        con.close()
        s3 = snap()

        con = db.connect(db_path)
        db.insert_live_event(con, "LIVE1000", 1766000001.0, "BallHit", "{}", "stats_api")
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                    "VALUES (?, ?, ?, ?, ?)", ("LIVE1000", 1766000001.0, owner, "Player1", 0))
        con.commit()
        con.close()
        s4 = snap()
    finally:
        stat_views._CACHE.clear()
        pg_mod.clear_cache()

    assert [s["latest_report"]["latest"]["game_id"] for s in (s0, s1, s2, s3, s4)] == [newest_gid] * 5
    revs = [s["latest_report"]["progress_rev"] for s in (s0, s1, s2, s3, s4)]
    assert revs[0] != revs[1] != revs[2] != revs[3] and revs[3] == revs[4], revs
    assert [s["progress"]["games"] for s in (s0, s1, s2, s3)] == [5, 6, 6, 6]
    # Newest match already has its rows; older late writes rely on progress_rev without 10-minute polling.
    assert [s["progress"]["stats_wait"] for s in (s0, s1, s2, s3)] == [None, None, None, None]

    stages_file = tmp_path / "stages.json"
    stages_file.write_text(json.dumps([s0, s1, s2, s3, s4]), encoding="utf-8")
    got = run_page(f"const STAGES_PATH = {json.dumps(str(stages_file))};\n" + r"""
    const {readFileSync} = await import('node:fs');
    const STAGES = JSON.parse(readFileSync(STAGES_PATH, 'utf8'));
    let stage = 0;
    Object.assign(engine, {
      latest_report: () => STAGES[stage].latest_report,
      progress: () => STAGES[stage].progress,
      progress_stats: () => STAGES[stage].progress_stats,
      progress_trend: (_pl, _range, key) => STAGES[stage].trends[key] || STAGES[stage].trends['movement.count_powerslide'],
    });
    const rowLast = key => (drawn.progress.statList?.rows || []).find(r => r.key === key)?.last ?? null;
    const snapView = () => ({
      games: drawn.progress.data?.games,
      picker: {
        replay: rowLast('movement.percent_supersonic_speed'),
        site: rowLast('positioning.avg_distance_to_ball'),
        subtr: rowLast('movement.count_powerslide'),
      },
      trend: {key: drawn.progress.trend?.key, n: drawn.progress.trend?.n, recent: drawn.progress.trend?.recent},
    });
    const poll = async (nextStage = stage) => {
      const seen = asked.length;
      await away(() => { stage = nextStage; });
      return asked.slice(seen).map(c => c[0]).filter(n => n.startsWith('progress'));
    };

    await open();
    await go('progress');
    drawn.progress.onStat('movement.count_powerslide');
    await settle();
    const initial = snapView(), from = draws.progress.length;

    const asks1 = await poll(1), v1 = snapView();
    const asks2 = await poll(2), v2 = snapView();
    const asks3 = await poll(3), v3 = snapView();
    const asksLive = await poll(4), asksIdle1 = await poll(4), asksIdle2 = await poll(4);
    const quiet = draws.progress.slice(from).every(p => !p.busy && !p.trendBusy);

    await go('home');
    await go('progress');
    const revisit = snapView();

    out({initial, asks1, v1, asks2, v2, asks3, v3, asksLive, asksIdle1, asksIdle2, quiet, revisit});
    """)
    assert got["initial"] == {
        "games": 5, "picker": {"replay": 1000.0, "site": 1000.0, "subtr": 1000.0},
        "trend": {"key": "movement.count_powerslide", "n": 5, "recent": 1000.0},
    }
    assert got["asks1"].count("progress") == 1 and got["v1"]["games"] == 6
    assert got["v1"]["picker"] == {"replay": 1100.0, "site": 1000.0, "subtr": 1000.0}
    assert got["asks2"].count("progress") == 1
    assert got["v2"]["picker"] == {"replay": 1100.0, "site": 1100.0, "subtr": 1000.0}
    assert got["asks3"].count("progress") == 1
    assert got["v3"] == {
        "games": 6, "picker": {"replay": 1100.0, "site": 1100.0, "subtr": 1100.0},
        "trend": {"key": "movement.count_powerslide", "n": 6, "recent": 1100.0},
    }
    assert got["v3"] == got["revisit"]
    assert got["asksLive"] == [] and got["asksIdle1"] == [] and got["asksIdle2"] == []
    assert got["quiet"] is True


def test_two_playlists_in_one_poll_drops_other_playlist_cache_and_starts_at_most_one_read():
    """When one poll brings both a new 2v2 latest game and an older 3v3 replay, kept 3v3 answers across ranges are
    dropped too and the poll starts at most one progress read."""
    got = run_page(ENGINE + r"""
    let rev = '1v1=0:0:0|2v2=10:10:30|3v3=30:30:200|r=120:0', latest = {game_id: 1, mode: '3v3', replay: true};
    Object.assign(engine, {
      latest_report: () => ({latest, progress_rev: rev}),
      progress: (playlist, range, band) => ({ok: true, playlist, range, band: band || null, own_band: null,
        games: total(playlist), record: {wins: matches[who][playlist][0], losses: matches[who][playlist][1]}}),
    });
    const poll = async (step = () => {}) => {
      const seen = asked.length;
      await away(step);
      return asked.slice(seen).map(c => c[0]).filter(n => n.startsWith('progress'));
    };

    await open();
    await go('progress');
    drawn.progress.onRange('all');
    await settle();
    drawn.progress.onRange('90d');
    await settle();
    const from = draws.progress.length;

    const bothAsks = await poll(() => {
      matches.first = {'2v2': [6, 5], '3v3': [21, 10]};
      latest = {game_id: 6, mode: '2v2', replay: true};
      rev = '1v1=0:0:0|2v2=11:41:71|3v3=31:42:242|r=126:0';
    });
    const open3v3 = page();
    const quiet = draws.progress.slice(from).every(p => !p.busy && !p.trendBusy);

    let answerAll;
    const heldAll = new Promise(done => { answerAll = done; });
    const origProgress = engine.progress;
    engine.progress = async (...a) => { const r = origProgress(...a); await heldAll; return r; };
    drawn.progress.onRange('all');
    const allBeforeAnswer = [drawn.progress.busy, drawn.progress.data?.games];
    answerAll();
    await settle();
    engine.progress = origProgress;
    const all3v3 = page();

    drawn.progress.onPlaylist('2v2');
    await settle();
    const mode2v2 = page();

    await go('home');
    const homeAsks = await poll(() => {
      matches.first = {'2v2': [7, 5], '3v3': [22, 10]};
      latest = {game_id: 8, mode: '2v2', replay: true};
      rev = '1v1=0:0:0|2v2=12:43:114|3v3=32:44:286|r=132:0';
    });
    await go('progress');
    const return2v2 = page();
    drawn.progress.onPlaylist('3v3');
    await settle();
    const return3v3 = page();

    out({bothAsks, open3v3, quiet, allBeforeAnswer, all3v3, mode2v2, homeAsks, return2v2, return3v3});
    """)
    assert got["bothAsks"].count("progress") == 1
    assert got["open3v3"] == ["3v3", "21-10", 31, "speed", 31]
    assert got["quiet"] is True
    assert got["allBeforeAnswer"] == [True, 31], "stale 30-match all range must not be drawn from cache"
    assert got["all3v3"] == ["3v3", "21-10", 31, "speed", 31]
    assert got["mode2v2"] == ["2v2", "6-5", 11, "speed", 11]
    assert got["homeAsks"] == []
    assert got["return2v2"] == ["2v2", "7-5", 12, "speed", 12]
    assert got["return3v3"] == ["3v3", "22-10", 32, "speed", 32]


def test_return_to_unrelated_playlist_keeps_quiet_first_draw_and_recovers_on_failure():
    """Open 3v3, leave to Home or a match, let one 2v2 replay and its late stat writes finish with real progress_rev
    changes, then return to Progress with a delayed or failing reply: 3v3 draws at once without dimming and keeps
    good data on failure."""
    got = run_page(ENGINE + r"""
    let rev = '1v1=0:0:0|2v2=10:10:30|3v3=30:30:200|r=120:0', latest = {game_id: 1, mode: '3v3', replay: true};
    Object.assign(engine, {
      match: () => ({ok: true}),
      latest_report: () => ({latest, progress_rev: rev}),
      progress: (playlist, range, band) => ({ok: true, playlist, range, band: band || null, own_band: null,
        games: total(playlist), record: {wins: matches[who][playlist][0], losses: matches[who][playlist][1]}}),
    });

    await open();
    await go('progress');
    const before = page();

    await go('home');
    await away(() => {
      matches.first['2v2'] = [6, 5];
      latest = {game_id: 41, mode: '2v2', replay: true};
      rev = '1v1=0:0:0|2v2=11:41:71|3v3=30:30:200|r=121:0';
    });
    await away(() => { rev = '1v1=0:0:0|2v2=11:41:71|3v3=30:30:200|r=122:0'; });
    await away(() => { rev = '1v1=0:0:0|2v2=11:41:71|3v3=30:30:200|r=123:0'; });

    let release;
    const held = new Promise(done => { release = done; });
    const origProgress = engine.progress, origTrend = engine.progress_trend;
    engine.progress = async (...a) => { const r = origProgress(...a); await held; return r; };
    engine.progress_trend = async (...a) => { const r = origTrend(...a); await held; return r; };

    drawn.shell.onGo('progress');
    const tabFirstDraw = {page: page(), waits: [drawn.progress.busy, drawn.progress.trendBusy]};
    release();
    await settle();
    engine.progress = origProgress;
    engine.progress_trend = origTrend;
    const afterTab = page();

    drawn.progress.onOpenMatch(1);
    await settle();
    await away(() => {
      matches.first['2v2'] = [7, 5];
      latest = {game_id: 42, mode: '2v2', replay: true};
      rev = '1v1=0:0:0|2v2=12:42:113|3v3=30:30:200|r=124:0';
    });
    await away(() => { rev = '1v1=0:0:0|2v2=12:42:113|3v3=30:30:200|r=125:0'; });

    engine.progress = () => ({ok: false, error: 'busy'});
    drawn['match-view'].onTable();
    const backFirstDraw = {page: page(), waits: [drawn.progress.busy, drawn.progress.trendBusy]};
    await settle();
    const afterFailedBack = {page: page(), ok: drawn.progress.data?.ok,
      waits: [drawn.progress.busy, drawn.progress.trendBusy]};

    out({before, tabFirstDraw, afterTab, backFirstDraw, afterFailedBack});
    """)
    assert got["before"] == ["3v3", "20-10", 30, "speed", 30]
    assert got["tabFirstDraw"] == {"page": got["before"], "waits": [False, False]}
    assert got["afterTab"] == got["before"]
    assert got["backFirstDraw"] == {"page": got["before"], "waits": [False, False]}
    assert got["afterFailedBack"] == {"page": got["before"], "ok": True, "waits": [False, False]}


def test_open_playlist_keeps_saved_non_default_stat_quiet_on_other_playlist_late_stats():
    """While 3v3 stays open, late stat_values writes from another playlist advance only the global stat counter: the
    open 3v3 page refreshes quietly without evicting a previously viewed non-default 3v3 stat trend."""
    got = run_page(ENGINE + r"""
    let rev = '1v1=0:0:0|2v2=10:10:30|3v3=30:30:200|r=120:0';
    Object.assign(engine, {
      latest_report: () => ({latest: {game_id: 1, mode: '3v3', replay: true}, progress_rev: rev}),
      progress_stats: playlist => ({ok: true, playlist, groups: [], default: ['speed'],
        stats: {speed: {label: 'Average speed', games: total(playlist)},
          extra: {label: 'Extra stat', games: total(playlist)}}}),
    });

    await open();
    await go('progress');
    drawn.progress.onStat('extra');
    await settle();
    drawn.progress.onStat('speed');
    await settle();

    await away(() => { rev = '1v1=0:0:0|2v2=10:10:30|3v3=30:30:200|r=121:0'; });

    let release;
    const held = new Promise(done => { release = done; });
    const origTrend = engine.progress_trend;
    engine.progress_trend = async (...a) => { const r = origTrend(...a); await held; return r; };

    drawn.progress.onStat('extra');
    const firstDraw = {key: drawn.progress.trend?.key, n: drawn.progress.trend?.n,
      waits: [drawn.progress.busy, drawn.progress.trendBusy]};
    release();
    await settle();
    const afterReply = {key: drawn.progress.trend?.key, n: drawn.progress.trend?.n,
      waits: [drawn.progress.busy, drawn.progress.trendBusy]};

    out({firstDraw, afterReply});
    """)
    assert got["firstDraw"] == {"key": "extra", "n": 30, "waits": [False, False]}
    assert got["afterReply"] == {"key": "extra", "n": 30, "waits": [False, False]}


def test_newest_match_late_rows_with_progress_rev_invalidate_other_range_and_older_rows_still_refresh():
    """With progress_rev present, advancing only the global stat counter preserves an active newest-match stats_wait
    so other cached ranges of that playlist are evicted when the wait clears, while an older match's late rows still
    refresh the stat list even if stats_wait stays unchanged."""
    got = run_page(ENGINE + r"""
    let rev = '1v1=0:0:0|2v2=10:10:30|3v3=30:30:200|r=120:0', latestId = 1, late = 0, wait = null, bonus = 0;
    const {progress, progress_stats, progress_trend} = engine;
    Object.assign(engine, {
      latest_report: () => ({latest: {game_id: latestId, mode: '3v3', replay: true}, progress_rev: rev}),
      progress: (...a) => ({...progress(...a), stats_wait: a[0] === '3v3' ? wait : null}),
      progress_stats: pl => {
        const a = progress_stats(pl);
        for (const s of Object.values(a.stats)) s.games = s.games - late + bonus;
        return a;
      },
      progress_trend: (...a) => { const t = progress_trend(...a); return {...t, n: t.n - late + bonus}; },
    });
    const poll = async (step = () => {}) => {
      const seen = asked.length;
      await away(step);
      return asked.slice(seen).map(c => c[0]).filter(n => n.startsWith('progress'));
    };

    await open();
    await go('progress');

    await poll(() => {
      matches.first['3v3'] = [21, 10];
      latestId = 2;
      rev = '1v1=0:0:0|2v2=10:10:30|3v3=31:31:231|r=121:0';
      late = 1;
      wait = 0;
    });
    const saved90d = page();

    drawn.progress.onRange('all');
    await settle();

    // Older match late rows arrive while newest match's stats_wait stays 0 -> forced list refresh still runs.
    await poll(() => { rev = '1v1=0:0:0|2v2=10:10:30|3v3=31:31:231|r=122:0'; bonus = 1; });
    const olderWhileWaiting = page();

    // Newest match late rows arrive: progress_rev advances r and stats_wait clears 0 -> null.
    await poll(() => { rev = '1v1=0:0:0|2v2=10:10:30|3v3=31:31:231|r=123:0'; late = 0; bonus = 0; wait = null; });
    const allAfterRows = page();

    let release;
    const held = new Promise(done => { release = done; });
    const origProgress = engine.progress, origTrend = engine.progress_trend;
    engine.progress = async (...a) => { const r = origProgress(...a); await held; return r; };
    engine.progress_trend = async (...a) => { const r = origTrend(...a); await held; return r; };

    drawn.progress.onRange('90d');
    const back90dBeforeReply = {range: drawn.progress.data?.range, waits: [drawn.progress.busy, drawn.progress.trendBusy],
      trendN: drawn.progress.trend?.n};
    release();
    await settle();
    const back90dAfterReply = {range: drawn.progress.data?.range, page: page()};

    out({saved90d, olderWhileWaiting, allAfterRows, back90dBeforeReply, back90dAfterReply});
    """)
    assert got["saved90d"] == ["3v3", "21-10", 30, "speed", 30]
    assert got["olderWhileWaiting"] == ["3v3", "21-10", 31, "speed", 31]
    assert got["allAfterRows"] == ["3v3", "21-10", 31, "speed", 31]
    assert got["back90dBeforeReply"] == {"range": "all", "waits": [True, True], "trendN": 31}
    assert got["back90dAfterReply"] == {"range": "90d", "page": ["3v3", "21-10", 31, "speed", 31]}
