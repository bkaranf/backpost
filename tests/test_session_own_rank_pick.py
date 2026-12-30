"""A click on the own rank on Session is no pick (approved repair of a reported fault): the page then compares each session
with the own rank of its own account, as Progress and the match page do. The rank's key as a pick stayed after a
promotion, for the other account's sessions, on Progress and in another data folder. The page's own controller, with a
stand-in engine: session 2 is of the first account, session 1 of the second."""
from helpers_page_controller import run_page

# `engine` answers as backpost/stat_views.py does: the pick of the mode, else the own rank of the session's account
ENGINE = r"""
const own = {1: {'2v2': 'diamond-2', '3v3': 'gold'}, 2: {'2v2': 'champion-1', '3v3': 'platinum-1'}};
let modes = ['2v2'], change = 0;
Object.assign(engine, {
  status: () => ({state: 'watching', line: '', off: false, data_change: change}),
  sessions: () => ({ok: true, sessions: [{id: 2, state: 'ready'}, {id: 1, state: 'ready'}]}),
  session: (id, picks) => {
    const rows = modes.map(mode => ({ok: true, state: 'ready', mode, own_band: own[id][mode], other_account: id === 1,
      band: {key: picks?.[mode] || own[id][mode]}, rows: []}));
    return {ok: true, id, state: 'ready', cards: [], mmr: [], usual: {...rows[0], modes: rows}};
  },
  progress: (playlist, range, band) => ({ok: true, playlist, range, band: band || null, own_band: own[2][playlist],
    record: {wins: 1, losses: 1}}),
  progress_stats: playlist => ({ok: true, playlist, groups: [], default: [], stats: {}}),
});
/** What the engine got as picks at the last read of a session, and the rank each mode is compared with. */
const session = () => ({picks: calls('session').at(-1)[1],
  ranks: drawn.session.session.usual.modes.map(m => m.band.key)});
const pick = async (key, mode) => { drawn.session.onBand(key, mode); await settle(); };
const show = async id => { drawn.session.onOpen(id); await settle(); };
"""


def test_the_own_rank_follows_a_promotion_the_account_and_the_data_folder():
    got = run_page(ENGINE + r"""
    await open();
    await go('session');
    await pick('platinum');
    const other = session();
    await pick('champion-1');
    const back = session(), dot = drawn.session.band;
    own[2]['2v2'] = 'champion-2';
    await go('home');
    await go('session');
    const promoted = session();
    await show(1);
    const second = session();
    await go('progress');
    const progress = [drawn.progress.band, calls('progress').at(-1)];
    change = 1;
    own[2]['2v2'] = 'silver';
    await go('home');
    await away(() => {});
    await show(2);
    out({other, back, dot, promoted, second, progress, folder: session()});
    """)
    assert got["other"] == {"picks": {"2v2": "platinum"}, "ranks": ["platinum"]}
    assert got["back"] == {"picks": None, "ranks": ["champion-1"]} and got["dot"] is None
    assert got["promoted"] == {"picks": None, "ranks": ["champion-2"]}
    assert got["second"] == {"picks": None, "ranks": ["diamond-2"]}
    assert got["progress"] == [None, ["2v2", "90d"]]
    assert got["folder"] == {"picks": None, "ranks": ["silver"]}


def test_the_own_rank_of_one_mode_leaves_the_pick_of_the_other():
    got = run_page(ENGINE + r"""
    modes = ['2v2', '3v3'];
    await open();
    await go('session');
    await pick('ssl', '2v2');
    await pick('ssl', '3v3');
    const both = session();
    await pick('platinum-1', '3v3');
    out({both, after: session()});
    """)
    assert got["both"] == {"picks": {"2v2": "ssl", "3v3": "ssl"}, "ranks": ["ssl", "ssl"]}
    assert got["after"] == {"picks": {"2v2": "ssl"}, "ranks": ["ssl", "platinum-1"]}


def test_the_second_accounts_own_rank_leaves_your_lobbies_of_the_first_on_progress():
    """"Your lobbies" are the players of the matches of one account. Only the account that Progress shows clears it there."""
    got = run_page(ENGINE + r"""
    await open();
    await go('progress');
    drawn.progress.onBand('lobbies');
    await settle();
    await go('session');
    await show(1);
    const shared = session();
    await pick('diamond-2');
    const second = {...session(), dot: drawn.session.band};
    await go('progress');
    const progress = [drawn.progress.band, calls('progress').at(-1)];
    await go('session');
    await show(1);
    const again = session();
    await pick('lobbies');
    const lobbies = session();
    await show(2);
    await pick('champion-1');
    const first = session();
    await go('progress');
    out({shared, second, progress, again, lobbies, first, cleared: drawn.progress.band});
    """)
    lobbies, own = {"picks": {"2v2": "lobbies"}, "ranks": ["lobbies"]}, {"picks": None, "ranks": ["diamond-2"]}
    assert got["shared"] == lobbies, "one pick for the two pages"
    assert got["second"] == {**own, "dot": None} and got["again"] == own
    assert got["progress"] == ["lobbies", ["2v2", "90d", "lobbies"]]
    assert got["lobbies"] == lobbies
    assert got["first"] == {"picks": None, "ranks": ["champion-1"]} and got["cleared"] is None


def test_a_pick_on_progress_ends_the_own_rank_kept_for_session():
    """The second account's own rank on Session stands beside "Your lobbies" on Progress, and for no other pick there."""
    got = run_page(ENGINE + r"""
    await open();
    await go('progress');
    drawn.progress.onBand('lobbies');
    await settle();
    await go('session');
    await show(1);
    await pick('diamond-2');
    await go('progress');
    const seen = [];
    for (const key of ['gold', 'lobbies']) {
      drawn.progress.onBand(key);
      await settle();
      await go('session');
      await show(1);
      seen.push(session().picks);
      await go('progress');
    }
    out(seen);
    """)
    assert got == [{"2v2": "gold"}, {"2v2": "lobbies"}]
