"""The Matches list's spoken row names and its keyboard focus rules, at their public functions (fast tier).

- ui/src/surfaces/rowWords.ts: a Matches row, a rail item and a Home recent row say each number in words.
  The drawn labels: tests/test_match_list_access_slow.py.
- ui/src/focusKeep.ts under Node's type stripping, a fake document: a focus that left a control of the
  Matches page (a hidden row, a turned-off nav button, a heading a load removed) is put back in the pane or on the row;
  a cold open with nothing focused and a focus on a control that still takes keys are left alone. The fake document
  keeps the focus on a hidden or turned-off control, as Chromium does for some frames. The built bundle in a real
  browser engine: tests/test_match_list_access_slow.py.
"""
from __future__ import annotations

from helpers_node_ts import run_ts


def test_row_names_say_each_part_in_words():
    got = run_ts("surfaces/rowWords.ts", r"""
// A row says its stat highlight line, no score and no counts (points and gsa left)
const hl = {short: 'Boost stolen', value_text: '168', band_label: 'Grand Champ', band_median_text: '526', band_diff: -358,
  band_diff_text: '−358', good: false, own_mean_text: '300'};
const win = {replay: true, match_guid: 'A1', game_id: 5, played_at: '', time: '21:14', n: 4, playlist: 'Ranked Standard',
  playlist_id: 13, mode: '3v3', result: 'Win', own: 3, opp: 2, score: '3-2', highlight: hl, report_url: null};
const live = {...win, replay: false, game_id: null, n: null, playlist: 'Ranked Doubles', playlist_id: 11, mode: '2v2',
  result: 'Loss', score: '1-4', time: '20:02', highlight: null, ended_early: true};
const lost = {...win, lost: true, result: 'Abandoned', score: '2-1', time: '19:40', n: 2, highlight: null};
out({
  win: m.matchRowName(win, false, ''),
  live: m.matchRowName(live, false, 'No replay yet'),
  lost: m.matchRowName(lost, true, 'Live stats not read to the end: Rocket League closed at 2:41'),
  rail: m.railRowName(win, false, ''),
  railLive: m.railRowName(live, false, 'No replay yet'),
  railLost: m.railRowName({...lost, replay: false, ended_early: true}, true, 'Live stats not read to the end'),
  recent: m.recentRowName(win, '21:14', false),
  recentLost: m.recentRowName(lost, 'Tue 24 Nov 19:40', true),
  words: [m.resultWord(win, false), m.resultWord(live, false), m.resultWord(lost, false), m.resultWord(win, true)],
});
""")
    assert got == {
        "win": "Win 3-2, 21:14, match 4, Ranked 3v3, Boost stolen 168, 358 under the Grand Champ median of 526",
        "live": "Loss 1-4, 20:02, live, Ranked 2v2, Ended early · No replay yet",
        "lost": "No result 2-1, 19:40, match 2, Ranked 3v3, Live stats not read to the end: Rocket League closed at 2:41",
        "rail": "Win 3-2, 21:14, 3v3, match 4",
        "railLive": "Loss 1-4, 20:02, 2v2, Ended early, No replay yet",
        "railLost": "No result 2-1, 19:40, 3v3, Live stats not read to the end",
        "recent": "21:14, Win 3-2, Ranked 3v3",
        "recentLost": "Tue 24 Nov 19:40, No result 2-1, Ranked 3v3",
        "words": ["Win", "Loss", "Abandoned", "No result"],
    }


def test_match_row_name_speaks_a_replay_rows_note():
    """A replay row with a note alone (an abandoned game) speaks its note; a replay row with both a highlight and a
    note (a short game) speaks the highlight followed by its note line (with "Ended early" when set); an empty note
    falls back to the highlight."""
    got = run_ts("surfaces/rowWords.ts", r"""
const hl = {short: 'Boost stolen', value_text: '168', band_label: 'Grand Champ', band_median_text: '526',
  band_diff: -358, band_diff_text: '−358', good: false, own_mean_text: '300'};
const base = {replay: true, match_guid: 'A1', game_id: 5, played_at: '', time: '21:14', n: 4,
  playlist: 'Ranked Standard', playlist_id: 13, mode: '3v3', result: 'Abandoned', own: 0, opp: 2, score: '0-2',
  highlight: null, report_url: null};
const withField = {...base, note: 'Left early'};
const shortBoth = {...base, result: 'Loss', highlight: hl, note: 'Out of averages', ended_early: true};
const shortNoHl = {...base, result: 'Loss', highlight: null, note: 'Out of averages', ended_early: true};
const emptyNote = {...base, result: 'Win', own: 3, opp: 2, score: '3-2', highlight: hl, note: ''};
out({
  arg: m.matchRowName(base, false, 'Left early'),
  field: m.matchRowName(withField, false, ''),
  shortBoth: m.matchRowName(shortBoth, false, ''),
  shortNoHl: m.matchRowName(shortNoHl, false, ''),
  empty: m.matchRowName(emptyNote, false, ''),
  none: m.matchRowName(base, false, ''),
});
""")
    assert got == {
        "arg": "Abandoned 0-2, 21:14, match 4, Ranked 3v3, Left early",
        "field": "Abandoned 0-2, 21:14, match 4, Ranked 3v3, Left early",
        "shortBoth": ("Loss 0-2, 21:14, match 4, Ranked 3v3, Boost stolen 168, "
                      "358 under the Grand Champ median of 526, Ended early · Out of averages"),
        "shortNoHl": "Loss 0-2, 21:14, match 4, Ranked 3v3, Ended early · Out of averages",
        "empty": "Win 3-2, 21:14, match 4, Ranked 3v3, Boost stolen 168, 358 under the Grand Champ median of 526",
        "none": "Abandoned 0-2, 21:14, match 4, Ranked 3v3",
    }


def test_row_words_falls_back_to_your_usual_when_band_diff_is_zero():
    got = run_ts("surfaces/rowWords.ts", r"""
const tied = {short: 'Powerslide avg', value_text: '0.11 s', band_label: 'Grand Champ', band_median_text: '0.11 s',
  band_diff: 0, band_diff_text: '0.00 s', band_good: null, own_mean_text: '0.14 s', own_diff: -0.03,
  own_diff_text: '−0.03 s', own_good: null};
out({parts: m.lineParts(tied), text: m.lineText(tied), spoken: m.lineSpoken(tied)});
""")
    assert got == {
        "parts": {"name": "Powerslide avg", "value": "0.11 s", "diff": "−0.03 s", "side": "usual",
                  "ref": "vs your usual 0.14 s", "usual": None},
        "text": "Powerslide avg 0.11 s −0.03 s vs your usual 0.14 s",
        "spoken": "Powerslide avg 0.11 s, 0.03 s under your usual of 0.14 s",
    }


FOCUS = r"""
const log = [];
// A fake page: `spec` maps a selector to {hidden, off (disabled), aria (aria-disabled), gone (not in the page), out (not
// in #page-matches)}; `on` is the selector that holds the focus (else the body). focus() moves it and logs the call.
function page(spec, on) {
  const els = {};
  const doc = {body: {id: '', isConnected: true}, activeElement: null, querySelector: s => els[s] ?? null};
  for (const [sel, o] of Object.entries(spec)) {
    const el = {id: o.id ?? sel.replace(/^#/, ''), disabled: !!o.off, isConnected: !o.gone, out: !!o.out,
      getAttribute: n => (n === 'aria-disabled' && o.aria ? 'true' : null),
      getClientRects: () => (o.hidden || o.gone ? [] : [{}]),
      focus(opts) { doc.activeElement = el; log.push([sel, opts.preventScroll]); }};
    els[sel] = el;
  }
  els['#page-matches'] = {contains: el => !!el && el.isConnected && !el.out};
  doc.activeElement = on ? els[on] : doc.body;
  return doc;
}
const s0 = m.PANE_FOCUS;
const row = '#m-sessions [data-game="5"]';
const loading = {[row]: {hidden: true}, '#m-newer': {off: true}, '#m-older': {off: true}};
const drawn = {[row]: {hidden: true}, '#m-newer': {}, '#m-older': {}, '#m-result': {}};
const r = {};
// a row opens game 5 with a slow answer: the row is hidden while it still holds the focus, the match loads (no heading)
r.a1 = m.keepPaneFocus(page(loading, row), s0, 'g5', true);
// the answer draws after the browser moved the focus to the body: the heading takes it
r.a2 = m.keepPaneFocus(page(drawn), r.a1, 'g5', false);
// the focus is on the heading now: nothing moves
r.a3 = m.keepPaneFocus(page(drawn, '#m-result'), r.a2, 'g5', true);
// a fast answer: the row still holds the focus as the match draws
r.fast = m.keepPaneFocus(page(drawn, row), s0, 'g4', true);
// Newer pressed on game 5: both turn off while game 6 loads (Newer still holds the focus), then Newer is on again
r.b1 = m.keepPaneFocus(page(loading, '#m-newer'), {...r.a2, nav: '#m-newer'}, 'g6', true);
r.b2 = m.keepPaneFocus(page(drawn), r.b1, 'g6', false);
// the newest match: Newer stays off and still holds the focus as the answer draws: Older takes it (aria-disabled too)
r.c1 = m.keepPaneFocus(page({...drawn, '#m-newer': {off: true}}, '#m-newer'), r.b2, 'g7', true);
r.c2 = m.keepPaneFocus(page({...drawn, '#m-newer': {aria: true}}, '#m-newer'), r.b2, 'g7', true);
// a focus on a control that still takes keys (a rail item) is never moved
r.d1 = m.keepPaneFocus(page({...drawn, '#rail': {id: 'rail-item'}}, '#rail'), s0, 'g8', true);
// cold opens: nothing focused (the route, backpostOpenMatch), or a hidden control outside the Matches page (Home): left alone
r.e1 = m.keepPaneFocus(page(drawn), s0, 'g9', false);
r.e2 = m.keepPaneFocus(page({...drawn, '#home-row': {hidden: true, out: true}}, '#home-row'), s0, 'g10', false);
// ArrowRight on the focused heading: the load removes the heading, the focus is on the body after the draw but was on
// the page as the pane rendered; the next heading takes it
r.f1 = m.keepPaneFocus(page(loading), {key: 'g7', pending: false, nav: ''}, 'g11', true);
r.f2 = m.keepPaneFocus(page(drawn), r.f1, 'g11', false);
// a hidden heading is never focused; a focused control no longer in the page counts as left
r.g1 = m.keepPaneFocus(page({...drawn, '#m-result': {hidden: true}}, row), s0, 'g12', true);
r.h1 = m.keepPaneFocus(page({...drawn, '#x': {gone: true}}, '#x'), s0, 'g13', false);
r.none = m.keepPaneFocus(page(drawn, row), r.b2, '', true);
// back in the table: a focus left on the hidden pane (the heading after Esc, the rail's All matches) goes to the row
r.back = [
  m.returnFocus(page({[row]: {}, '#m-result': {hidden: true}}, '#m-result'), row, ''),
  m.returnFocus(page({[row]: {}, '#m-table': {hidden: true}}, '#m-table'), row, ''),
  // Esc while a match loads: the focus is on the body already, and the pane still owes it
  m.returnFocus(page({[row]: {}}), row, '', true),
];
m.returnFocus(page({[row]: {}}), row, '');  // nothing focused: left alone
m.returnFocus(page({[row]: {}, '#x': {}}, '#x'), row, '');  // a control that still takes keys: left alone
m.returnFocus(page({[row]: {}, '#m-result': {hidden: true}}, '#m-result'), row, row);  // a match still open
const list = {ok: true, sessions: [{label: 'Today', rows: [{replay: false, match_guid: 'ab-cd-ef'}, {replay: true, match_guid: 'AB', game_id: 3}]}]};
r.lost = [m.focusLost(page({})), m.focusLost(page(loading, row)), m.focusLost(page(loading, '#m-newer')),
  m.focusLost(page(drawn, '#m-newer')), m.focusLost(page({...drawn, '#x': {gone: true}}, '#x'))];
r.inPage = [m.focusInPage(page(drawn, '#m-newer')), m.focusInPage(page({'#h': {out: true}}, '#h')), m.focusInPage(page(drawn))];
out({...r, log,
  rows: [m.openRowOf(list, 5, ''), m.openRowOf(list, null, 'ABCDEF'), m.openRowOf(list, null, 'NONE'), m.openRowOf(null, null, '')],
  nav: [m.navOf('m-newer'), m.navOf('m-older'), m.navOf('m-back')],
});
"""


def test_focus_goes_back_only_when_it_left_a_matches_control():
    got = run_ts("focusKeep.ts", FOCUS)
    state = lambda key, pending=False, nav="": {"key": key, "pending": pending, "nav": nav}  # noqa: E731
    assert got["a1"] == state("g5", True), "the focus that left the hidden row waits while the match loads"
    assert got["a2"] == state("g5") and got["a3"] == state("g5")
    assert got["fast"] == state("g4")
    assert got["b1"] == state("g6", True, "#m-newer")
    assert got["b2"] == state("g6", nav="#m-newer")
    assert got["c1"] == state("g7", nav="#m-older") and got["c2"] == state("g7", nav="#m-older")
    assert got["d1"] == state("g8")
    assert got["e1"] == state("g9") and got["e2"] == state("g10"), "a cold open moves no focus"
    assert got["f1"] == state("g11", True) and got["f2"] == state("g11")
    assert got["g1"] == state("g12", True)
    assert got["h1"] == state("g13")
    assert got["none"] == state("")
    assert got["back"] == ["", "", ""]
    row = '#m-sessions [data-game="5"]'
    # in order: a2, fast, b2, c1, c2, f2, h1 (the pane keeps its scroll); the three rows back, brought into view
    assert got["log"] == [["#m-result", True], ["#m-result", True], ["#m-newer", True], ["#m-older", True],
                          ["#m-older", True], ["#m-result", True], ["#m-result", True], [row, False], [row, False],
                          [row, False]]
    assert got["lost"] == [True, True, True, False, True]
    assert got["inPage"] == [True, False, False]
    assert got["rows"] == [row, '#m-sessions [data-live="ab-cd-ef"]', "", ""]
    assert got["nav"] == ["#m-newer", "#m-older", ""]


def test_match_list_day_row_count_length_and_not_counted(tmp_path, monkeypatch):
    """E4: day rows carry count, wins, losses and span (no record string); replay rows carry length_s only when
    games.length_s is not null (no rank change field); non-ranked live rows get the read-time not-counted note."""
    from datetime import datetime, timedelta, timezone
    from backpost import db, matches
    from backpost.metrics import METRICS

    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    reports.mkdir()
    assert matches.match_list(con, reports)["sessions"] == []

    def add_game(when_utc, playlist, won, n, length_s=None):
        row = {m: 1.0 for m in METRICS}
        guid = f"{n:08X}E40040008000000000000001"
        row.update(path=f"e4-{n}.replay", player_id="Epic:me", played_at=when_utc.strftime("%Y-%m-%d %H-%M-%S"),
                   playlist_id=playlist, team_size=3 if playlist == 13 else 2, duration_s=300.0, won=won,
                   own_score=3 if won else 1, opp_score=1 if won else 3, active_seconds=290.0,
                   match_guid=guid, game_key=f"guid:{guid}|Epic:me#{n}")
        gid = db.insert_game(con, row)
        if length_s is not None:
            con.execute("UPDATE games SET length_s = ? WHERE id = ?", (length_s, gid))
        return gid

    base = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)
    # Run session: 2 replay games (1 with length_s=312, 1 with length_s=None) + 1 non-ranked live-only (no skip row)
    # + 1 lost match -> count=2 (counted games only), wins=1, losses=1, abandoned=0, lost=1
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
                ((base - timedelta(minutes=5)).isoformat(), (base + timedelta(minutes=50)).isoformat(),
                 (base - timedelta(minutes=5)).isoformat()))
    g_len = add_game(base + timedelta(minutes=10), 13, 1, 1, length_s=312)
    g_null = add_game(base + timedelta(minutes=20), 11, 0, 2, length_s=None)
    guid_casual = "E4000001000040008000000000000001"
    db.insert_match(con, guid_casual, (base + timedelta(minutes=30)).isoformat(), "3v3", 3, 4, 2, 1, "win", "avg_speed")
    guid_lost = "E4000002000040008000000000000002"
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
                "end_reason) VALUES (?, ?, '3v3', 13, 1, 2, NULL, 'abandoned', 'game_exited')",
                (guid_lost, (base + timedelta(minutes=40)).isoformat()))
    # Loose day group outside any run: 1 replay game with length_s=0
    older = base - timedelta(days=2)
    g_zero = add_game(older, 10, 1, 3, length_s=0)
    con.commit()

    listing = matches.match_list(con, reports)
    con.close()
    assert len(listing["sessions"]) == 2
    sess, loose = listing["sessions"][0], listing["sessions"][1]
    assert sess["session"] is True and sess["count"] == 2 and len(sess["rows"]) == 4
    assert (sess["wins"], sess["losses"], sess["abandoned"], sess["lost"]) == (1, 1, 0, 1)
    assert sess["label"] and " to " in sess["span"]
    assert "record" not in sess
    assert loose["session"] is False and loose["count"] == 1 and len(loose["rows"]) == 1
    assert (loose["wins"], loose["losses"]) == (1, 0) and loose["label"] and loose["span"]
    assert "record" not in loose

    by_id = {r["game_id"]: r for s in listing["sessions"] for r in s["rows"] if r["game_id"] is not None}
    assert by_id[g_len]["length_s"] == 312 and isinstance(by_id[g_len]["length_s"], int)
    assert "length_s" not in by_id[g_null]
    assert by_id[g_zero]["length_s"] == 0 and isinstance(by_id[g_zero]["length_s"], int)

    by_guid = {r["match_guid"]: r for r in sess["rows"] if r["match_guid"]}
    assert "length_s" not in by_guid[guid_casual] and "length_s" not in by_guid[guid_lost]
    assert by_guid[guid_casual]["note"] == matches.NOT_COUNTED_NOTE
    for s in listing["sessions"]:
        for r in s["rows"]:
            assert not ({"rank_change", "mmr_delta", "mmr_change"} & set(r)), r
