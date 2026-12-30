"""Progress asks again at each visit (approved repair of reported faults). A kept answer is drawn at once, so the page is
never empty, and it was the last word: it kept the numbers from before a session with two modes, a change of account in
Setup and the end of the engine's start. A match that ends while the page is open asks again too. The page's own
controller, with a stand-in engine that counts matches."""
from helpers_page_controller import run_page

# One state gives every answer: the wins and losses of the page, the matches of the stat list and those of a trend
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
/** What Progress draws: the matches won and lost, the matches of the stat list, the stat and the matches of its trend. */
const page = (p = drawn.progress) => [p.data?.playlist, p.data && `${p.data.record.wins}-${p.data.record.losses}`,
  p.statList?.stats[p.statKey]?.games, p.trend?.key, p.trend?.n];
"""


def test_a_session_with_two_modes_shows_the_new_matches_of_both():
    """Four matches of 3v3, then one of 2v2, with the window hidden: the newest match names 2v2 only."""
    got = run_page(ENGINE + r"""
    await open();
    await go('progress');
    const before = page();
    await go('home');
    await away(() => {
      matches.first = {'2v2': [6, 5], '3v3': [23, 11]};
      engine.latest_report = () => ({latest: {game_id: 6, mode: '2v2', replay: true}});
    });
    drawn.shell.onGo('progress');
    const atTheClick = page(), waits = [drawn.progress.busy, drawn.progress.trendBusy];
    await settle();
    const after = page();
    drawn.progress.onStat('saves');
    await settle();
    const other = page();
    drawn.progress.onPlaylist('2v2');
    await settle();
    out({before, atTheClick, waits, after, other, mode: page()});
    """)
    assert got["before"] == ["3v3", "20-10", 30, "speed", 30]
    assert got["atTheClick"] == got["before"] and got["waits"] == [False, False], "the kept page shows at once"
    assert got["after"] == ["3v3", "23-11", 34, "speed", 34]
    assert got["other"] == ["3v3", "23-11", 34, "saves", 34], "a stat read before the matches too"
    assert got["mode"] == ["2v2", "6-5", 11, "saves", 11]


def test_the_way_back_from_a_match_is_a_visit_too():
    """A click on a point of the trend opens its match; "Back to Progress" shows what came in meanwhile."""
    got = run_page(ENGINE + r"""
    engine.match = () => ({ok: true});
    await open();
    await go('progress');
    drawn.progress.onOpenMatch(1);
    await settle();
    await away(() => {
      matches.first = {'2v2': [6, 5], '3v3': [23, 11]};
      engine.latest_report = () => ({latest: {game_id: 6, mode: '2v2', replay: true}});
    });
    const label = drawn['match-view'].backLabel;
    drawn['match-view'].onTable();
    await settle();
    out({label, page: page()});
    """)
    assert got == {"label": "Back to Progress", "page": ["3v3", "23-11", 34, "speed", 34]}


def test_a_visit_whose_calls_fail_keeps_the_page_and_a_late_one_ends_on_the_last_click():
    got = run_page(ENGINE + r"""
    await open();
    await go('progress');
    drawn.progress.onRange('all');
    await settle();
    drawn.progress.onRange('90d');
    await settle();
    await go('home');
    const {progress, progress_stats, progress_trend} = engine;
    engine.progress = engine.progress_stats = engine.progress_trend = () => ({ok: false, error: 'busy'});
    await go('progress');
    const p = drawn.progress, failed = {page: page(), waits: [p.busy, p.trendBusy], ok: p.data.ok};
    await go('home');
    matches.first['3v3'] = [23, 11];
    let answer;
    const held = new Promise(done => { answer = done; });
    Object.assign(engine, {progress_stats, progress_trend, progress: async (...a) => { await held; return progress(...a); }});
    await go('progress');
    drawn.progress.onRange('all');
    await settle();
    const late = page().slice(0, 2);
    answer();
    await settle();
    out({failed, late, range: drawn.progress.range, data: drawn.progress.data.range, page: page()});
    """)
    assert got["failed"] == {"page": ["3v3", "20-10", 30, "speed", 30], "waits": [False, False], "ok": True}
    assert got["late"] == ["3v3", "20-10"]
    assert (got["range"], got["data"], got["page"]) == ("all", "all", ["3v3", "23-11", 34, "speed", 34])


def test_a_trend_that_waits_gets_its_answer_when_the_stat_list_fails():
    """The trend of the page's first visit is still out when the player leaves. At the next visit the list is asked first
    and fails."""
    got = run_page(ENGINE + r"""
    let first;
    const trend = engine.progress_trend;
    engine.progress_trend = () => new Promise(done => { first = done; });
    await open();
    await go('progress');
    const waited = drawn.progress.trendBusy;
    await go('home');
    engine.progress_stats = () => ({ok: false, error: 'busy'});
    engine.progress_trend = trend;
    drawn.shell.onGo('progress');
    first({ok: false, error: 'too late'});
    await settle();
    out({waited, waits: drawn.progress.trendBusy, page: page()});
    """)
    assert got == {"waited": True, "waits": False, "page": ["3v3", "20-10", 30, "speed", 30]}


def test_after_a_change_of_account_nothing_of_the_first_one_shows():
    """The calls of the first account are still out when the second one is saved, and answer before those of the second."""
    got = run_page(ENGINE + r"""
    let gate = null;
    const hold = () => { let free; gate = new Promise(done => { free = done; }); return free; };
    for (const name of ['progress', 'progress_stats', 'progress_trend']) {
      const now = engine[name];
      engine[name] = async (...a) => { const answer = now(...a); await gate; return answer; };
    }
    Object.assign(engine, {
      roster: () => ({ok: true, needs_account: false, saved: [{id: who, name: who}], players: []}),
      set_accounts: ([id]) => { if (id === 'none') return {ok: false, message: 'No'}; who = id; return {ok: true}; },
    });
    await open();
    await go('progress');
    const first = drawn.progress;
    const answerFirst = hold();
    await go('home');
    await go('progress');
    await go('setup');
    drawn.setup.onChangeAccount();
    await settle();
    drawn.setup.you.onSaveAccounts(['none']);
    await settle();
    const refused = {page: page(), same: drawn.progress.source === first.source}, before = draws.progress.length;
    const answerSecond = hold();
    drawn.setup.you.onSaveAccounts(['second']);
    await settle();
    await go('progress');
    answerFirst();
    await settle();
    const waits = [drawn.progress.data ?? null, drawn.progress.statList ?? null, drawn.progress.trend ?? null];
    answerSecond();
    await settle();
    out({first: page(first), refused, waits, renewed: drawn.progress.source !== first.source, page: page(),
      drew: [...new Set(draws.progress.slice(before).map(p => p.data ? p.data.who : 'nothing'))]});
    """)
    assert got["first"] == ["3v3", "20-10", 30, "speed", 30]
    assert got["refused"] == {"page": got["first"], "same": True}, "a save that fails keeps the page"
    assert got["waits"] == [None, None, None], "the page waits for the second account"
    assert got["page"] == ["3v3", "0-0", 0, "speed", 0] and got["renewed"]
    assert got["drew"] == ["nothing", "second"]


def test_a_page_opened_while_the_engine_starts_is_not_kept_empty():
    """The engine returns empty answers during an upgrade. The newest match belongs to a different playlist."""
    got = run_page(ENGINE + r"""
    const now = {progress: engine.progress, progress_stats: engine.progress_stats};
    Object.assign(engine, {
      latest_report: () => ({latest: null}),
      progress: (playlist, range) => ({ok: true, playlist, range, own_band: null, who, record: {wins: 0, losses: 0}}),
      progress_stats: playlist => ({ok: true, playlist, groups: [], default: [], stats: {}}),
    });
    await open();
    await go('progress');
    const empty = [drawn.progress.data.record, drawn.progress.statList.stats, drawn.progress.trend ?? null];
    await go('home');
    await away(() => Object.assign(engine, now, {latest_report: () => ({latest: {game_id: 7, mode: '1v1', replay: true}})}));
    await go('progress');
    out({empty, page: page()});
    """)
    assert got["empty"] == [{"wins": 0, "losses": 0}, {}, None]
    assert got["page"] == ["2v2", "5-5", 10, "speed", 10]


def test_a_quick_mode_switch_and_back_on_a_visit_refreshes_the_trend():
    """After a session with two modes, clicking 2v2 and back to 3v3 while the visit's stat list is out still refreshes
    the 3v3 trend."""
    got = run_page(ENGINE + r"""
    await open();
    await go('progress');
    await go('home');
    await away(() => {
      matches.first = {'2v2': [6, 5], '3v3': [23, 11]};
      engine.latest_report = () => ({latest: {game_id: 6, mode: '2v2', replay: true}});
    });
    const list = engine.progress_stats;
    let release;
    const held = new Promise(done => { release = done; });
    engine.progress_stats = async pl => { await held; return list(pl); };
    drawn.shell.onGo('progress');
    drawn.progress.onPlaylist('2v2');
    drawn.progress.onPlaylist('3v3');
    release();
    await settle();
    out(page());
    """)
    assert got == ["3v3", "23-11", 34, "speed", 34]


def test_an_uncached_visit_after_a_failed_page_load_refreshes_the_trend():
    """An earlier page load failed while its trend succeeded: the next visit has no cached page, yet must ask the trend
    again."""
    got = run_page(ENGINE + r"""
    const progress = engine.progress;
    engine.progress = () => ({ok: false, error: 'busy'});
    await open();
    await go('progress');
    const firstTrend = drawn.progress.trend?.n;
    await go('home');
    matches.first['3v3'] = [23, 11];
    engine.progress = progress;
    await go('progress');
    out({firstTrend, page: page()});
    """)
    assert got == {"firstTrend": 30, "page": ["3v3", "23-11", 34, "speed", 34]}


# A 3v3 match ends while Progress stays open; `quiet`: no draw since then dimmed the page or its trend
MATCH_ENDS = r"""
    await open();
    await go('progress');
    const before = page(), from = draws.progress.length;
    const matchEnds = () => away(() => {
      matches.first['3v3'] = [21, 10];
      engine.latest_report = () => ({latest: {game_id: 2, mode: '3v3', replay: true}});
    });
    const quiet = () => draws.progress.slice(from).every(p => !p.busy && !p.trendBusy);
"""


def test_a_match_that_ends_on_the_open_page_counts_in_the_stat_list_too():
    """The approved repair "the list and the chart agree": the chart counted the match, Find a stat did not."""
    got = run_page(ENGINE + MATCH_ENDS + r"""
    await matchEnds();
    out({before, after: page(), quiet: quiet()});
    """)
    assert got == {"before": ["3v3", "20-10", 30, "speed", 30], "after": ["3v3", "21-10", 31, "speed", 31], "quiet": True}


def test_a_stat_list_that_fails_after_a_match_stays_and_the_chart_still_counts_the_match():
    """The chart now waits for the list's answer: a list that fails must not hold it back."""
    got = run_page(ENGINE + MATCH_ENDS + r"""
    engine.progress_stats = () => ({ok: false, error: 'busy'});
    await matchEnds();
    out({after: page(), quiet: quiet()});
    """)
    assert got == {"after": ["3v3", "21-10", 30, "speed", 31], "quiet": True}


# The match of MATCH_ENDS is stored before its stat rows: the page counts it, the list and the trend do not yet.
# `poll`: the page's next 5 s check, after `play` changed what the engine holds
LATE_ROWS = MATCH_ENDS + r"""
    let late = 1, wait = 0;
    const {progress, progress_stats, progress_trend} = engine;
    Object.assign(engine, {
      progress: (...a) => ({...progress(...a), stats_wait: a[0] === '3v3' ? wait : null}),
      progress_stats: pl => { const a = progress_stats(pl); for (const s of Object.values(a.stats)) s.games -= late; return a; },
      progress_trend: (...a) => { const t = progress_trend(...a); return {...t, n: t.n - late}; },
    });
    const poll = async (play = () => {}) => {
      const seen = asked.length;
      await away(play);
      return asked.slice(seen).map(c => c[0]).filter(n => n.startsWith('progress'));
    };
    const rowsCome = () => { late = 0; wait = null; };
"""


def test_a_match_whose_stat_rows_come_later_counts_without_a_new_visit():
    """The approved repair "the open page asks again until the stats are there": it asks the page alone while nothing is
    new, the list and the chart when rows came, and nothing after that."""
    got = run_page(ENGINE + LATE_ROWS + r"""
    await matchEnds();
    const stored = page(), idle = await poll();
    const some = await poll(() => { wait = 9; });
    const came = await poll(rowsCome);
    out({stored, idle, some: some.slice(0, 3), came: came.slice(0, 3), page: page(), quiet: quiet(), after: await poll()});
    """)
    asks = ["progress", "progress_stats", "progress_trend"]
    assert got == {"stored": ["3v3", "21-10", 30, "speed", 30], "idle": ["progress"], "some": asks, "came": asks,
                   "page": ["3v3", "21-10", 31, "speed", 31], "quiet": True, "after": []}


def test_stat_rows_that_come_while_the_page_is_asked_count_too():
    """The page's answer already holds the rows, so no later check asks: the list must not be older than that answer."""
    got = run_page(ENGINE + LATE_ROWS + r"""
    let answer;
    const held = new Promise(done => { answer = done; }), now = engine.progress;
    engine.progress = async (...a) => { await held; return now(...a); };
    await matchEnds();
    rowsCome();
    answer();
    await settle();
    out({page: page(), after: await poll()});
    """)
    assert got == {"page": ["3v3", "21-10", 31, "speed", 31], "after": []}


def test_stat_rows_that_come_beside_a_range_click_reach_the_range_shown_before():
    """The kept answers of the playlist miss the rows too: a click on that range must not draw its old trend."""
    got = run_page(ENGINE + LATE_ROWS + r"""
    await matchEnds();
    drawn.progress.onRange('all');
    await settle();
    let answer;
    const held = new Promise(done => { answer = done; }), now = engine.progress;
    engine.progress = async (...a) => { const r = now(...a); await held; return r; };
    await poll(rowsCome);
    drawn.progress.onRange('90d');
    answer();
    await settle();
    const range = drawn.progress.data.range, counted = page(), after = await poll();
    drawn.progress.onRange('all');
    out({range, counted, after, atTheClick: page()});
    """)
    counted = ["3v3", "21-10", 31, "speed", 31]
    assert got == {"range": "90d", "counted": counted, "after": [], "atTheClick": counted}


def test_a_failed_answer_keeps_the_wait_for_the_stat_rows():
    got = run_page(ENGINE + LATE_ROWS + r"""
    await matchEnds();
    const now = engine.progress;
    const failed = await poll(() => { rowsCome(); engine.progress = () => ({ok: false, error: 'busy'}); });
    const kept = page();
    await poll(() => { engine.progress = now; });
    out({failed, kept, page: page(), after: await poll()});
    """)
    assert got == {"failed": ["progress"], "kept": ["3v3", "21-10", 30, "speed", 30],
                   "page": ["3v3", "21-10", 31, "speed", 31], "after": []}


def test_a_failed_first_answer_after_a_match_keeps_the_wait_for_the_stat_rows():
    """The list and the chart still ask at once; the next good answer is news for them, and so are the rows after it."""
    got = run_page(ENGINE + LATE_ROWS + r"""
    const now = engine.progress;
    engine.progress = () => ({ok: false, error: 'busy'});
    await matchEnds();
    const failed = page();
    await poll(() => { engine.progress = now; });
    const stored = page();
    await poll(rowsCome);
    out({failed, stored, page: page(), after: await poll()});
    """)
    assert got == {"failed": ["3v3", "20-10", 30, "speed", 30], "stored": ["3v3", "21-10", 30, "speed", 30],
                   "page": ["3v3", "21-10", 31, "speed", 31], "after": []}
