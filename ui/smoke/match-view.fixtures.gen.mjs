// Writes ui/smoke/match-view.fixtures.json: the states of the match view tools/ui_smoke_pages.mjs runs.
// The answers are long (a boost value per two seconds, a heat cell per area), so they are built here and the JSON
// is committed. Run after a change: node ui/smoke/match-view.fixtures.gen.mjs
// Shapes: backpost/matches.py match_detail and report_data.tab_model.
import {writeFileSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const HOSTILE = '<b>x</b><img src=x onerror=alert(1)>';
const LONG = 'Supercalifragilistic_Expialidocious_The_Third_Of_His_Name';
const clone = value => JSON.parse(JSON.stringify(value));
// the match's stat highlights (matches.stat_highlights); no priority, no coach line, no voice
const HL = (key, label, short, value_text, own, band, extra = {}) => ({key, label, short, unit: '%', precision: 0, direction: 'higher',
  value: parseFloat(value_text), value_text, own_mean: own ? own[0] : null, own_mean_text: own ? `${own[0]}%` : null, own_n: own ? 20 : 3,
  own_diff: own ? own[1] : null, own_diff_text: own ? own[2] : null, own_good: own ? own[3] : null, band: band ? 'champion' : null,
  band_label: band ? 'Champion' : null, band_median: band ? band[0] : null, band_median_text: band ? `${band[0]}%` : null,
  band_date: band ? '2026-11-14T03:00:00' : null, band_replay_dates: null, band_diff: band ? band[1] : null, band_diff_text: band ? band[2] : null,
  band_good: band ? band[3] : null, good: own ? own[3] : band ? band[3] : null, ...extra});
// the labels are the engine's (stat_list SITE_STATS label and short)
// measure_keys hold the site keys (as matches.stat_highlights sends them): the stat table leaves those stats out
const HIGHLIGHTS = [HL('percent_behind_ball', 'Percent behind the ball', 'Behind the ball', '68%', [74, -6, '−6', false], [71, -3, '−3', false], {measure_keys: ['positioning.percent_behind_ball']}),
  HL('percent_supersonic_speed', 'Percent at supersonic speed', 'Supersonic', '14%', null, [10, 4, '+4', true], {measure_keys: ['movement.percent_supersonic_speed']}),
  HL('percent_zero_boost', 'Percent at zero boost', 'Zero boost', '12%', [18, -6, '−6', true], null, {direction: 'lower', measure_keys: ['boost.percent_zero_boost']})];
// one row of matches.stat_table: this match, the band median and your usual
const TR = (key, label, short, unit, value_text, bar, band, usual, series) => ({key, label, short, unit, value: parseFloat(value_text), value_text, bar,
  band_median: band ? parseFloat(band[0]) : null, band_text: band ? band[0] : null, band_tick: band ? band[1] : null, band_diff_text: band ? band[2] : null,
  usual: usual ? parseFloat(usual[0]) : null, usual_text: usual ? usual[0] : null, usual_tick: usual ? usual[1] : null, usual_diff_text: usual ? usual[2] : null,
  usual_n: usual ? 20 : 3, usual_series: usual ? series : null, usual_mean: usual ? series.slice(0, -1).reduce((a, b) => a + b, 0) / (series.length - 1) : null});
// a unit after a no-break space, "%" joined, as the engine writes them (backpost/report_fmt.py with_unit); written
// as a code, as ui/src/format.ts NBSP: the character itself is invisible
const NB = String.fromCharCode(0xa0);
const SERIES = (mean, last) =>[...Array.from({length: 20}, (_, i) => mean + ((i * 7) % 5) - 2), last];
// The three variant states (ended early, hostile, no rank) still lay these nine rows over `full`
const LEGACY_ROWS = [
  TR('core.score', 'Score', 'Score', '', '412', 0.62, ['364', 0.55, '+48'], ['378', 0.57, '+34'], SERIES(378, 412)),
  TR('core.goals', 'Goals', 'Goals', '', '2', 0.5, ['1', 0.25, '+1'], ['1', 0.25, '+1'], SERIES(1, 2)),
  TR('core.shots', 'Shots', 'Shots', '', '3', 0.5, ['3', 0.5, '0'], ['3', 0.42, '0'], SERIES(2.5, 3)),
  TR('core.saves', 'Saves', 'Saves', '', '2', 0.4, ['2', 0.36, '0'], ['2', 0.32, '0'], SERIES(1.6, 2)),
  TR('positioning.percent_behind_ball', 'Percent behind the ball', 'Behind the ball', '%', '68%', 0.68, ['71%', 0.71, '−3'], ['74%', 0.74, '−6'], SERIES(74, 68)),
  TR('positioning.percent_defensive_half', 'Percent in the defensive half', 'Defensive half', '%', '58%', 0.58, ['57%', 0.57, '+1'], ['60%', 0.6, '−2'], SERIES(60, 58)),
  TR('movement.percent_supersonic_speed', 'Percent at supersonic speed', 'Supersonic', '%', '14%', 0.14, ['10%', 0.1, '+4'], null, null),
  TR('movement.avg_speed', 'Average speed', 'Average speed', 'km/h', `58${NB}km/h`, 0.8, [`59${NB}km/h`, 0.81, `−1${NB}km/h`], [`57${NB}km/h`, 0.79, `+1${NB}km/h`], SERIES(57, 58)),
  TR('boost.bcpm', 'Boost collected per minute', 'Boost per min', '/min', `385${NB}/min`, 0.79, [`398${NB}/min`, 0.82, `−13${NB}/min`], [`371${NB}/min`, 0.76, `+14${NB}/min`], SERIES(371, 385)),
];
// The full answer's table holds the 13 kept stats in the SSL order (stat_list.KEPT)
const FLAT = (key, label, short, unit, value_text, band, usual) => ({
  ...TR(key, label, short, unit, value_text, 0.5, [band[0], 0.45, band[1]], [usual[0], 0.48, usual[1]],
    [...Array(20).fill(parseFloat(usual[0])), parseFloat(value_text)]),
  usual_mean: parseFloat(usual[0])});
const PCT = (key, label, short) => FLAT(key, label, short, '%', '12%', ['10%', '+2'], ['11%', '+1']);
const COUNT = (key, label, short) => FLAT(key, label, short, '', '25', ['22', '+3'], ['23', '+2']);
const METRES = (key, label, short) => FLAT(key, label, short, 'm', `24.0${NB}m`, [`23.0${NB}m`, `+1.0${NB}m`],
  [`23.5${NB}m`, `+0.5${NB}m`]);
const TABLE_ROWS = [
  TR('movement.percent_supersonic_speed', 'Percent at supersonic speed', 'Supersonic', '%', '14%', 0.14,
    ['10%', 0.1, '+4'], null, null),
  PCT('movement.percent_high_air', 'Percent high in the air', 'High in the air'),
  COUNT('movement.count_powerslide', 'Powerslides per 5 min', 'Powerslides per 5 min'),
  PCT('movement.percent_low_air', 'Percent low in the air', 'Low in the air'),
  COUNT('boost.count_stolen_small', 'Small pads stolen per 5 min', 'Small pads per 5 min'),
  COUNT('boost.amount_stolen', 'Boost stolen per 5 min', 'Boost stolen per 5 min'),
  FLAT('movement.avg_powerslide_duration', 'Average powerslide duration', 'Powerslide length', 's', `0.2${NB}s`,
    [`0.15${NB}s`, `+0.05${NB}s`], [`0.18${NB}s`, `+0.02${NB}s`]),
  METRES('positioning.avg_distance_to_mates', 'Average distance to team-mates', 'Distance to mates'),
  PCT('positioning.percent_neutral_third', 'Percent in the neutral third', 'Neutral third'),
  PCT('boost.percent_boost_0_25', 'Percent with 0 to 25 boost', '0 to 25 boost'),
  PCT('boost.percent_boost_50_75', 'Percent with 50 to 75 boost', '50 to 75 boost'),
  METRES('positioning.avg_distance_to_ball', 'Average distance to the ball', 'Distance to ball'),
  METRES('positioning.avg_distance_to_ball_no_possession',
    'Average distance to the ball when the other team has the ball', 'Distance, their ball'),
];
const TABLE = {rows: TABLE_ROWS, band: 'champion', band_label: 'Champion', own_label: 'Champion I', mode: '2v2', scope: '2v2', window: 20};

// boost held, 0..100, one point per two seconds: drains, refills at pads, sits on empty before the goals against
// the "Compare with" row's ranks (matches._rank_block picker), labels in full
const RANKS = [['bronze', 'Bronze'], ['silver', 'Silver'], ['gold', 'Gold'], ['platinum', 'Platinum'], ['diamond', 'Diamond'],
  ['champion', 'Champion'], ['grand-champion', 'Grand Champion'], ['ssl', 'SSL']];
const PICKER = (own, used) => RANKS.map(([band, label]) => ({band, label, own: band === own, used: band === used}));

function boostSeries(length) {
  const out = [];
  let v = 34;
  for (let s = 0; s <= length; s += 2) {
    const phase = s % 46;
    if (phase < 4) v = Math.min(100, v + 34);
    else v = Math.max(0, v - (5 + ((s * 7) % 5)));
    if ((s >= 60 && s <= 72) || (s >= 150 && s <= 158) || (s >= 226 && s <= 236)) v = 0;
    out.push([s, v]);
  }
  return out;
}
const ZERO = [[60, 72], [150, 158], [226, 236]];
// every player's boost in roster order (matches._flow_players_and_teams), made-up ids that never
// reach the page; each other player drains and refills on a rhythm of its own, Mate One sits on empty twice (two spans)
function otherSeries(length, k) {
  const out = [];
  let v = 60 - k * 10;
  for (let s = 0; s <= length; s += 2) {
    const phase = (s + k * 13) % (38 + k * 6);
    if (phase < 4) v = Math.min(100, v + 40 + k * 4);
    else v = Math.max(0, v - (2 + ((s * (k + 3)) % 4)));
    if (k === 0 && ((s >= 100 && s <= 110) || (s >= 190 && s <= 196))) v = 0;
    out.push([s, v]);
  }
  return out;
}
const flowPlayers = length => [
  {id: 'Epic:fx-me', name: 'QuietComet', team: 'blue', own: true, series: boostSeries(length)},
  {id: 'Epic:fx-mate', name: 'Mate One', team: 'blue', own: false, series: otherSeries(length, 0)},
  {id: 'Epic:fx-opp1', name: 'Opp One', team: 'orange', own: false, series: otherSeries(length, 1)},
  {id: 'Epic:fx-opp2', name: 'Opp Two', team: 'orange', own: false, series: otherSeries(length, 2)},
];
// per point the mean over the team's players with a value, one decimal; [] for a team with no series
function flowTeams(players) {
  const out = {};
  for (const side of ['blue', 'orange']) {
    const lists = players.filter(p => p.team === side && p.series.length > 0).map(p => p.series);
    out[side] = lists.length === 0 ? [] : lists[0].map(([s], i) => {
      const values = lists.map(l => l[i] && l[i][1]).filter(v => v != null);
      return [s, values.length ? Math.round((values.reduce((a, b) => a + b, 0) / values.length) * 10) / 10 : null];
    });
  }
  return out;
}
const flowOf = (length, players = flowPlayers(length)) => ({players, teams: flowTeams(players)});
// a short match's few areas, little time in each
const SHORT_CELLS = [[5, 2, 0.2], [6, 2, 1.1], [6, 3, 2.4], [7, 4, 0.6], [5, 6, 0.3], [4, 9, 0.1]];

// seconds per area: most of the time around your own box, some up the right wing
function heatCells(cx = 5.5, cy = 3, wx = 9.5, wy = 10) {
  const out = [];
  for (let x = 0; x < 12; x++) {
    for (let y = 0; y < 16; y++) {
      const home = Math.exp(-((x - cx) ** 2) / 14 - ((y - cy) ** 2) / 10) * 9;
      const wing = Math.exp(-((x - wx) ** 2) / 4 - ((y - wy) ** 2) / 12) * 4;
      const secs = Math.round((home + wing) * 10) / 10;
      if (secs >= 0.3) out.push([x, y, secs]);
    }
  }
  return out;
}

function sumHeat(lists) {
  const map = new Map();
  for (const list of lists) {
    for (const [x, y, s] of list) {
      const k = `${x},${y}`;
      map.set(k, (map.get(k) || 0) + s);
    }
  }
  return [...map.entries()].map(([k, v]) => [...k.split(',').map(Number), Math.round(v * 10) / 10]);
}

function positioningPeople(youCells) {
  const mateCells = heatCells(4.0, 5.5, 8.5, 11.5);
  const opp1Cells = heatCells(6.5, 12.5, 2.5, 6.0);
  const opp2Cells = heatCells(5.0, 11.0, 9.0, 7.5);
  const ownCells = sumHeat([youCells, mateCells]);
  const oppCells = sumHeat([opp1Cells, opp2Cells]);
  const top = list => Math.max(0, ...list.map(c => c[2]));
  return {
    players: [
      {id: 'Epic:fx-me', name: 'QuietComet', team: 'blue', own: true, heat_cells: youCells, max: top(youCells),
        thirds: {defensive: 30.2, neutral: 43.8, offensive: 26.0}},
      {id: 'Epic:fx-mate', name: 'Mate One', team: 'blue', own: false, heat_cells: mateCells, max: top(mateCells),
        thirds: {defensive: 24.4, neutral: 46.1, offensive: 29.5}},
      {id: 'Epic:fx-opp1', name: 'Opp One', team: 'orange', own: false, heat_cells: opp1Cells, max: top(opp1Cells),
        thirds: {defensive: 41.0, neutral: 35.2, offensive: 23.8}},
      {id: 'Epic:fx-opp2', name: 'Opp Two', team: 'orange', own: false, heat_cells: opp2Cells, max: top(opp2Cells),
        thirds: {defensive: 36.1, neutral: 40.4, offensive: 23.5}},
    ],
    teams: [
      {id: 'own', name: 'Your team', team: 'blue', heat_cells: ownCells, max: top(ownCells),
        thirds: {defensive: 27.3, neutral: 45.0, offensive: 27.7}},
      {id: 'opp', name: 'Opponents', team: 'orange', heat_cells: oppCells, max: top(oppCells),
        thirds: {defensive: 38.6, neutral: 37.8, offensive: 23.6}},
    ],
    you_only: false,
    you_only_reason: null,
  };
}

const TEXT = {
  tag_for: 'Your team',
  tag_against: 'Against',
};
const EMPTY = {no_goals: 'No goals', no_replay: 'The replay has no data for this.'};

// a goal is its clock, side and scorer (the goals-against analysis left)
const against = (n, num, pin, scorer) => ({side: 'against', n, num, pin, clock: `${pin} left`, scorer});
const goalFor = (n, num, pin, scorer) => ({side: 'for', n, k: n, num, pin, clock: `${pin} left`, scorer});

function base() {
  const series = boostSeries(300);
  const goals = [
    goalFor(1, 1, '4:12', 'QuietComet'),
    against(1, 2, '3:30', 'Opp One'),
    goalFor(2, 3, '2:41', 'Mate One'),
    against(2, 4, '1:05', 'Opp Two'),
    goalFor(3, 5, '0:20', 'QuietComet'),
  ];
  const flowGoals = [
    {s: 48, team: 'blue', name: 'QuietComet', pin: '4:12', against: false, n: null},
    {s: 90, team: 'orange', name: 'Opp One', pin: '3:30', against: true, n: 1},
    {s: 139, team: 'blue', name: 'Mate One', pin: '2:41', against: false, n: null},
    {s: 235, team: 'orange', name: 'Opp Two', pin: '1:05', against: true, n: 2},
    {s: 280, team: 'blue', name: 'QuietComet', pin: '0:20', against: false, n: null},
  ];
  const bands = (a, b, c, d) => ({
    platinum: {text: a[0], tick: a[1], gap_text: a[2]},
    diamond: {text: b[0], tick: b[1], gap_text: b[2]},
    champion: {text: c[0], tick: c[1], gap_text: c[2]},
    'grand-champion': {text: d[0], tick: d[1], gap_text: d[2]},
  });
  const cells = heatCells();
  return {
    ok: true,
    game_id: 301,
    hero: {
      result: 'Win', score: '3-2', own: 3, opp: 2, team: 'blue', opp_team: 'orange', playlist: 'Ranked Doubles 2v2', playlist_id: 11,
      date: 'Sat 7 Nov 2026, 21:14', day: 'Sat 7 Nov', played: '5:00 played', overtime: false, finish: 'you were MVP', session_label: 'Saturday evening',
      session_game: 3, session_games: 6, session: 'game 3 · 2W 1L · 9 min since last game', newer: 302, older: 300,
    },
    verdict: {line: null, sub: 'Score 412 · 3 shots · 2 saves'},
    highlights: HIGHLIGHTS,
    table: TABLE,
    empty: EMPTY,
    text: TEXT,
    goals,
    flow: {series, goals: flowGoals, length: 300, zero: '12%', scorers: {blue: ['QuietComet', 'Mate One'], orange: ['Opp One', 'Opp Two']},
      ...flowOf(300), goals_key: {blue: ['QuietComet', 'Mate One'], orange: ['Opp One', 'Opp Two']}},
    benchmarks: [
      {metric: 'score', label: 'Score', value: '412', bar: 0.62},
      {metric: 'percent_zero_boost', label: 'Zero boost', value: '12%', bar: 0.48},
      {metric: 'percent_behind_ball', label: 'Time behind the ball', value: '68%', bar: 0.68,
        bands: bands(['66%', 0.66, '+2'], ['69%', 0.69, '−1'], ['71%', 0.71, '−3'], ['73%', 0.73, '−5'])},
      {metric: 'bcpm', label: 'Boost per min', value: '385', bar: 0.64,
        bands: bands(['342', 0.57, '+43'], ['371', 0.62, '+14'], ['398', 0.66, '−13'], ['421', 0.7, '−36'])},
      {metric: 'avg_speed', label: 'Average speed', value: '58 km/h', bar: 0.58,
        bands: bands(['54 km/h', 0.54, '+4 km/h'], ['56 km/h', 0.56, '+2 km/h'], ['59 km/h', 0.59, '−1 km/h'], ['61 km/h', 0.61, '−3 km/h'])},
      {metric: 'percent_defensive_half', label: 'Defensive half', value: '58%', bar: 0.58,
        bands: bands(['61%', 0.61, '−3'], ['59%', 0.59, '−1'], ['57%', 0.57, '+1'], ['55%', 0.55, '+3'])},
    ],
    boost: {title: 'You spent 12% at zero boost', series, zero_spans: ZERO, goals: flowGoals.map(g => ({s: g.s, team: g.team === 'blue' ? 0 : 1}))},
    positioning: {
      title: 'You spent 61% of play in your own half, above the Champion I median of 55%',
      heat_cells: cells,
      max: Math.max(...cells.map(c => c[2])),
      x_bins: 12,
      y_bins: 16,
      ...positioningPeople(cells),
      rows: [
        // the difference to the rank median; side null: no better side (drawn white)
        {metric: 'percent_defensive_half', label: 'Time in your half', value: '61%', ref: 'Champion I 55%', diff_text: '+6', side: null},
        {metric: 'percent_behind_ball', label: 'Time behind the ball', value: '68%', ref: 'Champion I 71%', diff_text: '−3', side: null},
      ],
      trends: [
        {metric: 'percent_defensive_half', label: 'Time in your half', n: 9, values: [58, 60, 55, 62, 59, 61, 57, 60, 61], shown: [58, 60, 55, 62, 59, 61, 57, 60, 61],
          text: ['58%', '60%', '55%', '62%', '59%', '61%', '57%', '60%', '61%'], bench: 55, bench_shown: 55, ref: 'Last 9 matches; Champion I 55%, dashed', wait: null},
        {metric: 'percent_behind_ball', label: 'Time behind the ball', n: 3, values: [70, 66, 68], shown: [70, 66, 68], text: ['70%', '66%', '68%'], bench: 71, bench_shown: 71,
          ref: null, wait: 'Newer stat. 3 matches so far. The chart starts at 5.'},
      ],
    },
    speed: {
      title: 'Supersonic for 14% of play',
      slow: 120, boost: 126, supersonic: 40,
      bars: [
        // each share's difference to the rank median and its side
        {key: 'slow', name: 'Slow', range: 'under 51 km/h', secs: 120, share: 42, pct: '42%', diff_text: '−2', side: 'neutral'},
        {key: 'boost', name: 'Fast', range: '51 to 79 km/h', secs: 126, share: 44, pct: '44%', diff_text: '−2', side: 'worse'},
        {key: 'supersonic', name: 'Supersonic', range: '79 km/h and up', secs: 40, share: 14, pct: '14%', diff_text: '+4', side: 'better'},
      ],
      trends: [],
    },
    scoreboard: {
      mvp: 'QuietComet',
      teams: [
        {team: 'blue', name: 'Blue', score: 3, players: [
          {name: 'QuietComet', score: 412, goals: 2, assists: 0, saves: 2, shots: 3, owner: true, mvp: true},
          {name: 'Mate One', score: 250, goals: 1, assists: 1, saves: 1, shots: 2, owner: false, mvp: false},
        ]},
        {team: 'orange', name: 'Orange', score: 2, players: [
          {name: 'Opp One', score: 305, goals: 1, assists: 1, saves: 3, shots: 4, owner: false, mvp: false},
          {name: 'Opp Two', score: 198, goals: 1, assists: 0, saves: 0, shots: 2, owner: false, mvp: false},
        ]},
      ],
    },
    report_url: '#match/301',
    rank: {
      available: [{band: 'platinum'}, {band: 'diamond'}, {band: 'champion'}, {band: 'grand-champion'}],
      default: ['champion'], playlist_label: '2v2', detected_at: '2026-11-01', own: 'champion', current: 'champion', own_label: 'Champion I',
      current_label: 'Champion I', reference_label: 'Champion',
      // the rank the answer is against and the 8 ranks of the "Compare with" row
      used: 'champion', used_label: 'Champion', picker: PICKER('champion', 'champion'),
    },
  };
}

const full = base();
const withHero = hero => ({...full.hero, ...hero});

// ---- the variants, each a set of top-level keys laid over `full`
const loss = {
  hero: withHero({result: 'Loss', score: '1-4', own: 1, opp: 4, session_game: 4, session: 'game 4 · 2W 2L · 2 losses in a row', newer: 303, older: 301}),
  verdict: {line: null, sub: 'Score 180 · 1 shot · 0 saves'},
};
const otGoals = [...full.flow.goals, {s: 348, team: 'orange', name: 'Opp One', pin: '+0:48', against: true, n: 3}];
const overtime = {
  hero: withHero({result: 'Loss', score: '3-4', own: 3, opp: 4, played: '5:48 played', overtime: true, session: 'game 3 · 2W 1L'}),
  verdict: {line: null, sub: 'Score 412 · 3 shots · 2 saves'},
  goals: [...full.goals.slice(0, 3), against(2, 4, '1:05', 'Opp Two'), against(4, 5, '0:31', 'Opp One'), goalFor(3, 6, '0:20', 'QuietComet'), against(3, 7, '+0:48', 'Opp One')],
  flow: {...full.flow, series: boostSeries(348), goals: [...otGoals.slice(0, 4), {s: 269, team: 'orange', name: 'Opp One', pin: '0:31', against: true, n: 4}, otGoals[4], otGoals[5]], length: 348,
    ...flowOf(348)},
  boost: {...full.boost, series: boostSeries(348), goals: [...full.boost.goals, {s: 269, team: 1}, {s: 348, team: 1}]},
};
const early = {
  hero: withHero({result: 'Abandoned', score: '0-0', own: 0, opp: 0, played: '1:42 played', session: 'game 3 · 2W 0L'}),
  verdict: {line: null, sub: null}, highlights: [],
  goals: [],
  flow: {series: boostSeries(102), goals: [], length: 102, zero: '4%', scorers: {blue: [], orange: []}},
  boost: {title: 'You spent 4% at zero boost', series: boostSeries(102), zero_spans: [[60, 72]], goals: []},
  table: {...full.table, rows: LEGACY_ROWS.map((r, i) => (i ? r
    : {...r, value: 82, value_text: '82', bar: 0.12, band_diff_text: '−282', usual_diff_text: '−296'}))},
  scoreboard: {mvp: null, teams: clone(full.scoreboard.teams).map(team => ({...team, score: 0, players: team.players.map(p => ({...p, score: Math.round(p.score / 5), goals: 0, assists: 0, mvp: false}))}))},
};
const pending = {
  verdict: {line: null, sub: 'Score 412 · 3 shots · 2 saves'}, highlights: null,
};
const noReplay = {
  hero: withHero({played: null}),
  verdict: {line: null, sub: null},
  table: null,
  goals: [],
  flow: {series: [], goals: [], length: 300, zero: null, scorers: {blue: [], orange: []}},
  boost: {title: 'Boost timeline not available', series: [], zero_spans: [], goals: []},
  positioning: {title: 'Positioning not available', heat_cells: [], max: 0, x_bins: 12, y_bins: 16, rows: [], trends: []},
  speed: {title: 'Speed not available', slow: 0, boost: 0, supersonic: 0, bars: [], trends: []},
};
const manyGoals = [];
const manyFlow = [];
for (let i = 0; i < 15; i++) {  // 8 for, 7 against: a believable 8-7 win
  const s = 10 + i * 19;
  const left = 300 - s;
  const pin = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
  const mine = i % 2 === 0;
  manyGoals.push(mine ? goalFor(i / 2 + 1, i + 1, pin, i % 4 ? 'Mate One' : 'QuietComet') : against((i + 1) / 2, i + 1, pin, i % 4 === 1 ? 'Opp One' : 'Opp Two'));
  manyFlow.push({s, team: mine ? 'blue' : 'orange', name: manyGoals[i].scorer, pin, against: !mine, n: mine ? null : (i + 1) / 2});
}
const many = {
  hero: withHero({result: 'Win', score: '8-7', own: 8, opp: 7}),
  goals: manyGoals,
  flow: {...full.flow, goals: manyFlow},
  boost: {...full.boost, goals: manyFlow.map(g => ({s: g.s, team: g.team === 'blue' ? 0 : 1}))},
};
const hostileGoals = full.goals.map((g, i) => ({...g, scorer: i % 2 ? HOSTILE : LONG}));
const hostile = {
  hero: withHero({playlist: `${HOSTILE} Ranked Doubles Extra Long Playlist Name 2v2`, session_label: `${HOSTILE} ${LONG}`, date: HOSTILE, day: HOSTILE}),
  verdict: {line: null, sub: `${HOSTILE} · ${LONG}`},
  highlights: [HL('percent_behind_ball', HOSTILE, HOSTILE, '68%', [74, -6, '−6', false], null)],
  goals: hostileGoals,
  table: {...full.table, own_label: HOSTILE, rows: LEGACY_ROWS.map((r, i) => (i ? r : {...r, label: HOSTILE, short: HOSTILE}))},
  flow: {...full.flow, scorers: {blue: [LONG, HOSTILE], orange: [HOSTILE, LONG]}, goals_key: {blue: [LONG, HOSTILE], orange: [HOSTILE, LONG]},
    players: full.flow.players.map((p, i) => ({...p, name: i % 2 ? HOSTILE : LONG}))},
  scoreboard: {mvp: HOSTILE, teams: clone(full.scoreboard.teams).map((team, i) => ({...team, name: i ? HOSTILE : team.name, players: team.players.map((p, j) => ({...p, name: j ? HOSTILE : LONG, mvp: i === 1 && j === 1, owner: i === 0 && j === 0}))}))},
  positioning: {...full.positioning, title: HOSTILE, rows: full.positioning.rows.map(r => ({...r, label: HOSTILE, ref: LONG})), trends: full.positioning.trends.map(t => ({...t, label: HOSTILE}))},
  speed: {...full.speed, title: HOSTILE, bars: full.speed.bars.map((b, i) => (i ? b : {...b, name: HOSTILE, range: LONG}))},
  boost: {...full.boost, title: HOSTILE},
};
const noRank = {
  rank: null,
  speed: {...full.speed, bars: full.speed.bars.map(b => ({...b, diff_text: null, side: null}))},
  benchmarks: full.benchmarks.map(({bands, ...row}) => row),
  // no band medians for the playlist: the table has no band column values and no tick
  table: {...full.table, band: null, band_label: null, own_label: null,
    rows: LEGACY_ROWS.map(r => ({...r, band_median: null, band_text: null, band_tick: null, band_diff_text: null}))},
  positioning: {...full.positioning, title: 'You spent 61% of play in your own half, above the GC avg of 52%', rows: full.positioning.rows.map(r => ({...r, ref: r.ref.replace('Champion I', 'GC avg'), diff_text: null, side: null})),
    trends: full.positioning.trends.map(t => ({...t, ref: t.ref && t.ref.replace('Champion I', 'GC avg')}))},
};
// the answer for Platinum picked on the "Compare with" row (Api.match(301, 'platinum')): the rank block, the
// table's rank, the Positioning sentence, rows and trend, the Speed differences follow it
const platinum = {
  rank: {...full.rank, used: 'platinum', used_label: 'Platinum', picker: PICKER('champion', 'platinum')},
  table: {...full.table, band: 'platinum', band_label: 'Platinum'},
  positioning: {...full.positioning, title: 'You spent 61% of play in your own half, above the Platinum median of 59%',
    rows: full.positioning.rows.map((r, i) => ({...r, ref: r.ref.replace('Champion I', 'Platinum'), diff_text: ['+2', '−5'][i]})),
    trends: full.positioning.trends.map(t => ({...t, ref: t.ref && t.ref.replace('Champion I', 'Platinum')}))},
  speed: {...full.speed, bars: full.speed.bars.map((b, i) => ({...b, diff_text: ['−9', '+1', '+7'][i], side: ['better', 'neutral', 'better'][i]}))},
};
// an own rank with a division (Champion I) and the answer for one of its exact steps: Gold to Grand Champion carry
// the I, II, III of the second "Compare with" row (matches._rank_block picker `steps`)
const STEP_RANKS = ['gold', 'platinum', 'diamond', 'champion', 'grand-champion'];
const STEP_DATES = {from: '2025-06-14', to: '2026-04-29'};
const rankOf = band => band.replace(/-[123]$/, '');
const stepAnswer = (used, label, highInTheAir, own = 'champion-1', ownLabel = 'Champion I') => ({
  rank: {...full.rank, own, own_label: ownLabel, used, used_label: label,
    picker: PICKER(rankOf(own), rankOf(used)).map(p => (STEP_RANKS.includes(p.band) ? {...p, dates: STEP_DATES,
      steps: ['I', 'II', 'III'].map((step, i) => ({band: `${p.band}-${i + 1}`, step, label: `${p.label} ${step}`,
        own: `${p.band}-${i + 1}` === own, used: `${p.band}-${i + 1}` === used, replays: null, dates: STEP_DATES}))} : p))},
  highlights: HIGHLIGHTS.map(h => (h.band_label ? {...h, band: used, band_label: label} : h)),
  table: {...full.table, band: used, band_label: label, own_label: ownLabel, rows: full.table.rows.map(r => (r.key === 'movement.percent_high_air'
    ? FLAT(r.key, r.label, r.short, '%', '12%', highInTheAir, ['11%', '+1']) : r))},
});
// a match with Rocket League's own record of it (rank_benchmarks.kickoff_rank): its own rank is the one at kickoff
const kickoffAnswer = (used, label, highInTheAir) => ({...stepAnswer(used, label, highInTheAir, 'diamond-3', 'Diamond III'),
  kickoff: {band: 'diamond-3', label: 'Diamond III', before: 1004, after: 1013, change: 9}});
// a stored row of the old detail version (pending while it is rebuilt; ready for good when its replay
// file is gone): your series, spans, heat cells and speed bars, no players and no team means
const flowOld = {...full.flow, players: [], teams: {}};
// a 1v1 (simulated: the owner database holds none): you and one rival, no team pill
const solo1 = flowPlayers(300).filter(p => p.own || p.name === 'Opp One');
const oneVone = {
  flow: {...full.flow, ...flowOf(300, solo1), scorers: {blue: ['QuietComet'], orange: ['Opp One']}, goals_key: {blue: ['QuietComet'], orange: ['Opp One']}},
  scoreboard: {mvp: 'QuietComet', teams: full.scoreboard.teams.map(team => ({...team, players: team.players.slice(0, 1)}))},
};
// a 2v2 whose mate is a splitscreen guest (no frames): no Your team, the mate in no list
const guest = flowPlayers(300).map(p => (p.name === 'Mate One' ? {...p, series: []} : p));
// an old answer that still carries the stored voice and a priority: none of it shows
const voiced = {
  priority: {title: 'Hold the kickoff', instead: 'stay back until your mate has touched the ball', drill: null, why: null, goal: 2},
  verdict: {line: 'Kickoffs cost you both goals', sub: 'Score 412 · 3 shots · 2 saves'},
  voice: {verdict: 'Two kickoffs, two gifts.', goals: [{num: 2, hook: 'Asleep at the kickoff.'}, {num: 4, hook: 'Both of you went. Nobody stayed.'}]},
  app_voice: {mvp: 'MVP. Carried.'},
};

// Api.match_stats of a match whose band cell holds 60 replays (stat_list
// match_stat_list: `baseline_replays` only under 500): the All stats legend names the count beside the baseline.
// the values in the one number form (ui/src/format.ts): a precision, else the value decides; a unit after a
// no-break space, "%" joined.
const statsThin = {
  ok: true, game_id: 301,
  players: [{id: 'Epic:me', name: 'QuietComet', team: 0, owner: true, kind: 'player'}],
  groups: [{key: 'core', label: 'Core'}, {key: 'boost', label: 'Boost'}],
  stats: {
    'core.goals': {label: 'Goals', unit: '', scale: 1, precision: 0, group: 'core'},
    'core.shooting_percentage': {label: 'Shooting percentage', unit: '%', scale: 1, precision: 0, group: 'core'},
    'boost.bpm': {label: 'Boost used per minute', unit: '/min', scale: 1, precision: null, group: 'boost'},
    'boost.time_zero_boost': {label: 'Time at zero boost', unit: 's', scale: 1, precision: null, group: 'boost'},
  },
  values: {'Epic:me': {'core.goals': 2, 'core.shooting_percentage': 66.666, 'boost.bpm': 402.4, 'boost.time_zero_boost': 31.25}},
  baseline: {'core.goals': 1, 'core.shooting_percentage': 50, 'boost.bpm': 388, 'boost.time_zero_boost': 28.5},
  baseline_label: 'Champion · 2v2 median',
  baseline_replays: 60,
};

// Api.match_stats of a 2v2 with three other players: You, the two team pills, then one "Other
// player" drop-down with the three names; and a 1v1: You and one plain pill
const STAT_ROW = {'core.goals': 1, 'core.shooting_percentage': 50, 'boost.bpm': 380, 'boost.time_zero_boost': 30};
const statsMany = {
  ...statsThin,
  players: [
    {id: 'Epic:me', name: 'QuietComet', team: 0, owner: true, kind: 'player'},
    {id: 'team:0', name: 'Blue team', team: 0, owner: false, kind: 'team'},
    {id: 'team:1', name: 'Orange team', team: 1, owner: false, kind: 'team'},
    {id: 'Epic:mate', name: 'Mate One', team: 0, owner: false, kind: 'player'},
    {id: 'Epic:opp1', name: 'Opp One', team: 1, owner: false, kind: 'player'},
    {id: 'Epic:opp2', name: HOSTILE, team: 1, owner: false, kind: 'player'},
  ],
  values: {...statsThin.values, 'team:0': STAT_ROW, 'team:1': STAT_ROW, 'Epic:mate': STAT_ROW, 'Epic:opp1': STAT_ROW, 'Epic:opp2': STAT_ROW},
  baseline_replays: null,
  // the difference column of a player (stat_list.variance)
  variance: Object.fromEntries(['Epic:me', 'Epic:mate', 'Epic:opp1', 'Epic:opp2'].map(id => [id, {
    'core.goals': {text: '+1', side: 'better', rank: 1}, 'core.shooting_percentage': {text: '+17', side: 'better', rank: 0.33},
    'boost.bpm': {text: '+14', side: 'neutral', rank: 0.04}, 'boost.time_zero_boost': {text: '+2.8 s', side: 'worse', rank: -0.1}}])),
};
const statsSolo = {
  ...statsThin,
  players: [statsThin.players[0], {id: 'Epic:opp1', name: 'Opp One', team: 1, owner: false, kind: 'player'}],
  values: {...statsThin.values, 'Epic:opp1': STAT_ROW},
  baseline_replays: null,
};

const list = {
  ok: true,
  summary: null,
  text: TEXT,
  empty: EMPTY,
  sessions: [{
    label: 'Saturday evening', wins: 2, losses: 2, span: '20:42 to 21:36', session: true,
    // the open match (301) is game 3, Win 3-2 at 21:14, 412 pts: its rail row says the same as its head
    rows: [303, 302, 301, 300].map((id, i) => {
      const won = i >= 2;
      return {
        replay: true, match_guid: null, game_id: id, played_at: `2026-11-07 21:${String(36 - i * 11).padStart(2, '0')}`, time: `21:${String(36 - i * 11).padStart(2, '0')}`, n: 5 - i, playlist: 'Ranked Doubles', playlist_id: 11, mode: '2v2',
        result: won ? 'Win' : 'Loss', own: won ? 3 : 1, opp: won ? 2 : 4, score: won ? '3-2' : '1-4', points: [292, 352, 412, 232][i], gsa: [2, 3, 2, 0], report_url: `#match/${id}`,
      };
    }),
  }],
};

// ---- the states
const tab = name => ({click: `#m-tabs [data-tab="${name}"]`});
const HEAD = {'#m-result': 'Win 3-2', '#m-context': 'Saturday evening Match 3 of 6 2W 1L so far'};
const states = {
  loading: {pending: ['match'], expect: {'#m-skeleton': 'Loading the match', '#m-match': null, '#m-error': null}, count: {'#m-tabs': 0}, attr: {'#m-newer': {disabled: 'true'}, '#m-older': {disabled: 'true'}}},
  'call-fails': {
    fail: ['match'],
    expect: {'#m-error': "This match didn't load. Try again", '#m-match': null, '#m-skeleton': null},
    steps: [{fx: {fail: []}, click: '#m-retry', then: {expect: {'#m-result': 'Win 3-2', '#m-error': null}, calls: {match: [[301]]}}}],
  },
  refused: {merge: {match: {ok: false, error: 'Game 301 not found. Try again.'}}, expect: {'#m-error': 'Game 301 not found. Try again', '#m-match': null}},
  win: {
    expect: {
      ...HEAD,
      // the result box holds the result and the day played; no mode, time, length or Overtime
      '#m-meta': 'Sat 7 Nov',
      '#m-verdict-line': null,
      // the compact scoreboard in the head; no fact line, no scoreboard card lower down
      '#m-facts': null,
      // no record of the match: no rank at kickoff
      '#m-kickoff': null,
      // one table per team; your row has a fill, no 'you' pill
      '#m-board .mv-board:nth-of-type(1) tbody tr:nth-child(1)': 'QuietComet MVP 412 2 0 2 3',
      // "Your usual" names the own baseline; the tile shows no median date
      '#m-highlights': 'Behind the ball 68% Your usual 74% −6 Champion 71% −3 Supersonic 14% Champion 10% +4 Zero boost 12% Your usual 18% −6',
      // one table, one reference; the rank picker is the Compare with row above the
      // tabs (outside #tab-overview); highlighted stats stay out.
      // The 13 kept stats in the SSL order, Supersonic (a highlight) left out: 12 rows and the head
      // one short line; the symbols beside the title hold the words (test_match_view_slow.py)
      '#m-this-game .mv-sect-hint': 'Against your usual (your last 20 2v2 matches) and the Champion median.',
      '#m-stat-table .mv-row:nth-child(2)': 'High in the air 12% 10% 11% +1',
      // the checks read the text with each run of spaces as one plain space (the no-break space too)
      '#m-stat-table .mv-row:nth-child(8)': 'Distance to mates 24.0 m 23.0 m 23.5 m +0.5 m',
      '#bench': null, '#bench-title': null,
      '#m-cmp': 'Compare with Bronze Silver Gold Platinum Diamond Champion Grand Champion SSL',
      '#m-bands [aria-checked="true"]': 'Champion',
      '#m-error': null, '#m-skeleton': null,
    },
    attr: {
      '#m-tabs [data-tab="overview"]': {'aria-current': 'true'}, '#m-newer': {disabled: 'false'}, '#m-older': {disabled: 'false'},
      '#m-board': {'aria-label': 'Scoreboard; QuietComet was MVP'},
      '#m-stat-table .mv-row:nth-child(2)': {'data-key': 'movement.percent_high_air'},
      '#m-stat-table .mv-row:nth-child(2) .mv-row-usual .st-diff': {'data-side': 'usual', 'aria-label': '1 above your usual'},
      '#ov-flow': {'data-points': '151', 'data-goals': '5', 'data-zero': '3'},
      '#m-bands [data-band="champion"]': {'aria-label': 'Champion, your rank', class: 'backpost-plain backpost-row pg-cmp-own', tabindex: '0'},
    },
    // the Goals tab and the Overview's goal grid left; three tabs
    count: {'.mv-thumb': 0, '#m-tabs [data-tab="goals"]': 0, '#m-stat-table .mv-row': 13, '[data-band]': 8, '#m-bands': 1, '.mv-band': 0,
      '#tab-overview [data-band]': 0,
      '.mv-board': 2, '#m-key': 1, '#m-this-game .vk': 1, '#m-tiles-key': 0, '#m-table-key': 0, '#ov-flow svg': 1, '#ov-pins > span': 5, '#m-back': 0, '.mv-tab': 3},
    min: {count: {'#m-back': 1}},
    steps: [
      {click: '#m-older', leaves: true, then: {calls: {match: [[300]]}}},
    ],
  },
  loss: {merge: {match: loss}, expect: {'#m-result': 'Loss 1-4', '#m-context': 'Saturday evening Match 4 of 6 2W 2L so far Lost 2 in a row', '#m-verdict-line': null, '#m-facts': null}, attr: {'#m-result > span:first-child': {class: 'mv-l'}}},
  overtime: {merge: {match: overtime}, expect: {'#m-result': 'Loss 3-4', '#m-meta': 'Sat 7 Nov', '.mv-flow .mv-axis': '5:00 4:00 3:00 2:00 1:00 0:00'}, count: {'#ov-pins > span': 7}},
  'ended-early': {
    merge: {match: early},
    expect: {'#m-result': 'Abandoned 0-0', '#m-verdict-line': null, '#m-facts': null, '#m-highlights': 'No stat differed much from your usual.', '#m-stat-table .mv-row:nth-child(2)': 'Score 82 364 378 −296'},
    attr: {'#m-result > span:first-child': {class: 'mv-quiet'}},
    count: {'#ov-pins > span': 0},
  },
  'replay-pending': {
    merge: {match: pending},
    expect: {'#m-verdict-line': null, '#m-highlights': null, '#m-facts': null,
      '#m-stat-table .mv-row:nth-child(5)': 'Low in the air 12% 10% 11% +1'},
  },
  'no-replay': {
    merge: {match: noReplay},
    expect: {'#m-meta': 'Sat 7 Nov', '.mv-flow': null, '#m-stat-table': null},
    count: {'#ov-flow': 0},
  },
  // Positioning and speed share one tab; each part shows its own state (the Boost and Speed tabs left).
  // the no-data line is EMPTY.no_replay ("The replay has no data for this.").
  'no-replay-positioning': {merge: {match: noReplay}, pre: [tab('positioning')], mark: '#none',
    expect: {'#tab-positioning .mv-sect:nth-child(1) .mv-h': 'Positioning not available', '#tab-positioning .mv-sect:nth-child(2) .mv-h': 'Speed not available',
      '#tab-positioning .mv-sect:nth-child(1) .mv-hint': EMPTY.no_replay, '#tab-positioning .mv-sect:nth-child(2) .mv-hint': EMPTY.no_replay},
    count: {'#ps-chart': 0, '#sp-chart': 0, '#tab-positioning > .mv-sect': 2}},
  'many-goals': {
    merge: {match: many},
    expect: {'#m-result': 'Win 8-7'},
    count: {'#ov-pins > span': 15},
  },
  'long-hostile': {
    merge: {match: hostile},
    expect: {
      '#m-context': `${HOSTILE} ${LONG} Match 3 of 6 2W 1L so far`,
      '#m-verdict-line': null,
      '#m-stat-table .mv-row:nth-child(2) .mv-row-l': HOSTILE,
      '#m-board .mv-board:nth-of-type(2) tbody tr:nth-child(2) th': `${HOSTILE} MVP`,
    },
    count: {'[data-ui-surface="match-view"] img': 0, '[data-ui-surface="match-view"] b:not(:empty)': 0},
    steps: [
      // the players' names are text in the open list. A pick of one of these names is cut by design on the
      // 220 px button (an ellipsis), which the frame check here counts as a box too narrow: the long name's pick is
      // drawn in tests/test_match_flow_pick_slow.py. Escape closes the list with no pick
      {click: '#ov-other', then: {expect: {'#ov-other-list': `${HOSTILE} ${LONG} ${HOSTILE}`}, count: {'#ov-other-list img': 0, '#ov-other-list b': 0}}, shot: 'flow'},
      {key: '#ov-other-list [role="option"]', press: 'Escape', then: {expect: {'#ov-other-list': null, '#ov-other': 'Other player'}}},
      // the model's sentence (hostile here) opens the part's hint, as text
      {...tab('positioning'), then: {expect: {'#tab-positioning .mv-sect:nth-child(1) .mv-sect-hint': `${HOSTILE}. Each area is shaded by the seconds spent there.`,
        '.mv-kv tbody tr:first-child th': HOSTILE, '.mv-speed-key li:first-child .mv-speed-name': HOSTILE}}},
    ],
  },
  'no-rank': {
    merge: {match: noRank},
    expect: {'#m-this-game .mv-sect-hint': 'Against your usual (your last 20 2v2 matches).', '#m-stat-table .mv-row:nth-child(2)': 'Score 412 – 378 +34', '#bench': null, '#bench-title': null},
    count: {'#m-bands': 0, '#m-cmp': 0, '.mv-band': 0, '#m-stat-table .mv-meter i': 0},
    // no rank numbers: Positioning has two columns, Speed no header and no difference
    steps: [{...tab('positioning'), then: {
      expect: {'.mv-kv thead': 'Stat You', '.mv-kv tbody tr:nth-child(1)': 'Time in your half 61%', '.mv-speed-head': null,
        '.mv-speed-key li:nth-child(1)': 'Slow under 51 km/h 120 s 42%'},
      count: {'.mv-kv-vs': 0, '.mv-kv-d': 0, '.mv-speed-diff': 0, '.mv-speed-vs': 0}}}],
  },
  // a click on Platinum: the dot moves, the engine is asked for Platinum and the whole view follows;
  // a click on your own rank asks again with no rank (the game id alone)
  'rank-picked': {
    steps: [
      {fx: {merge: {match: platinum}}, click: '#m-bands [data-band="platinum"]', then: {
        calls: {match: [[301, 'platinum']]},
        expect: {'#m-bands [aria-checked="true"]': 'Platinum',
          '#m-this-game .mv-sect-hint': 'Against your usual (your last 20 2v2 matches) and the Platinum median.'},
        attr: {'#m-bands [data-band="champion"]': {class: 'backpost-plain backpost-row pg-cmp-own', 'aria-checked': 'false'}},
        count: {'#m-skeleton': 0}}, shot: 'platinum'},
      {...tab('positioning'), then: {expect: {'.mv-kv thead': 'Stat You vs Platinum', '.mv-kv tbody tr:nth-child(2)': 'Time behind the ball 68% −5',
        '.mv-speed-head': 'Time You vs Platinum', '.mv-speed-key li:nth-child(1)': 'Slow under 51 km/h 120 s 42% −9'}}, shot: 'platinum-positioning'},
      {fx: {merge: {match: {rank: full.rank, table: full.table, positioning: full.positioning, speed: full.speed}}}, click: '#m-bands [data-band="champion"]', then: {
        calls: {match: [[301]]}, expect: {'#m-bands [aria-checked="true"]': 'Champion', '.mv-kv thead': 'Stat You vs Champion'}}},
    ],
  },
  // a click on III of the second row: the engine is asked for that exact step, and the rank number, the words and the
  // line with the games of the rank follow it; All asks for the whole rank
  'step-picked': {
    merge: {match: stepAnswer('champion-1', 'Champion I', ['10%', '+2'])},
    expect: {'#m-steps': 'All I II III', '#m-steps [aria-checked="true"]': 'I',
      '#m-stat-table .mv-row:nth-child(2)': 'High in the air 12% 10% 11% +1',
      '#m-replays': 'Champion I 2v2: ranked matches from June 2025 to April 2026'},
    attr: {'#m-steps [data-band="champion-1"]': {'aria-label': 'Champion I, your rank', class: 'backpost-plain backpost-row pg-cmp-own'}},
    steps: [
      {fx: {merge: {match: stepAnswer('champion-3', 'Champion III', ['9%', '+3'])}}, click: '#m-steps [data-band="champion-3"]', then: {
        calls: {match: [[301, 'champion-3']]},
        expect: {'#m-bands [aria-checked="true"]': 'Champion', '#m-steps [aria-checked="true"]': 'III',
          '#m-stat-table .mv-row:nth-child(2)': 'High in the air 12% 9% 11% +1',
          '#m-this-game .mv-sect-hint': 'Against your usual (your last 20 2v2 matches) and the Champion III median.',
          '#m-replays': 'Champion III 2v2: ranked matches from June 2025 to April 2026'}}, shot: 'champion-3'},
      {fx: {merge: {match: stepAnswer('champion', 'Champion', ['8%', '+4'])}}, click: '#m-steps [data-band="champion"]', then: {
        calls: {match: [[301, 'champion']]},
        expect: {'#m-steps [aria-checked="true"]': 'All', '#m-stat-table .mv-row:nth-child(2)': 'High in the air 12% 8% 11% +1'}}},
    ],
  },
  // your rank as the match started: the line under the scoreboard, the own mark and the note name it; a pick leaves the
  // line and the mark, and its note claims no rank of yours
  kickoff: {
    merge: {match: kickoffAnswer('diamond-3', 'Diamond III', ['10%', '+2'])},
    expect: {'#m-kickoff': 'At kickoff Diamond III 1,004 to 1,013 MMR +9',
      '#m-replays': 'Diamond III 2v2, your rank at kickoff: ranked matches from June 2025 to April 2026',
      '#m-this-game .mv-sect-hint': 'Against your usual (your last 20 2v2 matches) and the Diamond III median.'},
    attr: {'#m-kickoff .mv-kickoff-change': {class: 'mv-kickoff-change mv-w'},
      '#m-bands [data-band="diamond"]': {'aria-label': 'Diamond, your rank at kickoff', 'aria-checked': 'true'},
      '#m-steps [data-band="diamond-3"]': {'aria-label': 'Diamond III, your rank at kickoff', 'aria-checked': 'true'}},
    steps: [{fx: {merge: {match: kickoffAnswer('champion', 'Champion', ['8%', '+4'])}}, click: '#m-bands [data-band="champion"]', then: {
      calls: {match: [[301, 'champion']]},
      expect: {'#m-kickoff': 'At kickoff Diamond III 1,004 to 1,013 MMR +9', '#m-replays': 'Champion 2v2: ranked matches from June 2025 to April 2026'},
      attr: {'#m-bands [data-band="diamond"]': {'aria-label': 'Diamond, your rank at kickoff', 'aria-checked': 'false'}}}, shot: 'champion'}],
  },
  // a loss: the drop is red
  'kickoff-loss': {
    merge: {match: {...loss, kickoff: {band: 'grand-champion-2', label: 'Grand Champion II', before: 1541, after: 1532, change: -9}}},
    expect: {'#m-kickoff': 'At kickoff Grand Champion II 1,541 to 1,532 MMR −9'},
    attr: {'#m-kickoff .mv-kickoff-change': {class: 'mv-kickoff-change mv-l'}},
  },
  voiced: {
    merge: {match: voiced},
    expect: {'#m-verdict-hook': null, '#m-verdict-line': null},
    attr: {'#m-board': {'aria-label': 'Scoreboard; QuietComet was MVP'}},
  },
  // the Boost tab left; Overview's match flow shades the zero-boost spans and keys them
  boost: {
    expect: {
      '#tab-overview .mv-flow .mv-axis': '5:00 4:00 3:00 2:00 1:00 0:00',
      // the line's name, the shading, then the scorers under "Goals:" (no "(your team)")
      '#tab-overview .mv-flow .mv-key': 'Your boost Zero boost 12% Goals: Blue QuietComet, Mate One Orange Opp One, Opp Two',
      '#tab-overview .mv-sect:has(#ov-flow) .mv-sect-hint': 'Your boost all match, 0 to 100. Pins are goals. Shaded: at zero boost.',
      '#ov-who [aria-pressed="true"]': 'You',
      '#ov-who': 'You Your team Orange team Other player',
      '#ov-other-list': null, '#ov-who-wait': null,
    },
    attr: {'#ov-flow': {'data-who': 'you', 'data-points': '151', 'data-goals': '5', 'data-zero': '3'},
      '#ov-who [data-who="you"]': {title: 'QuietComet'}, '#ov-other': {'aria-pressed': 'false', 'aria-expanded': 'false'}},
    count: {'#ov-flow svg': 1, '.mv-flow .mv-swatch-zero': 1, '#m-tabs [data-tab="boost"]': 0, '#bt-chart': 0, '#ov-who .mv-as-player': 4,
      '#m-flow #ov-flow-key .mv-key-team': 2, '#ov-who .mv-dot': 3},
  },
  // your team's average: one line, no shading, the sub-line and the key name the team
  'flow-team': {
    steps: [{click: '#ov-who [data-who="own-team"]', then: {
      expect: {'#ov-flow-sub': 'Your team’s average boost all match, 0 to 100. Pins are goals.',
        '#ov-flow-key': 'Your team’s average boost Goals: Blue QuietComet, Mate One Orange Opp One, Opp Two',
        '#ov-who [aria-pressed="true"]': 'Your team'},
      attr: {'#ov-flow': {'data-who': 'own-team', 'data-zero': '0', 'data-points': String(full.flow.teams.blue.length)}},
      count: {'.mv-flow .mv-swatch-zero': 0}}, shot: 'team'}],
  },
  'flow-other-team': {
    steps: [{click: '#ov-who [data-who="other-team"]', then: {
      expect: {'#ov-flow-sub': 'Orange team’s average boost all match, 0 to 100. Pins are goals.', '#ov-who [aria-pressed="true"]': 'Orange team'},
      attr: {'#ov-flow': {'data-who': 'other-team', 'data-zero': '0'}},
      count: {'.mv-flow .mv-swatch-zero': 0}}, shot: 'other-team'}],
  },
  // one other player from the drop-down: your mates first; the pick reads on the button, that player's spans shaded
  'flow-player': {
    steps: [
      {click: '#ov-other', then: {expect: {'#ov-other-list': 'Mate One Opp One Opp Two', '#ov-other-list [role="option"]:nth-child(1)': 'Mate One'},
        attr: {'#ov-other': {'aria-expanded': 'true', 'aria-controls': 'ov-other-list'}},
        count: {'#ov-other-list [role="option"]': 3, '#m-flow #ov-other-list': 1}}, shot: 'open'},
      {click: '#ov-other-list [role="option"]:nth-child(1)', then: {
        expect: {'#ov-other': 'Mate One', '#ov-other-list': null,
          '#ov-flow-sub': 'Boost of Mate One all match, 0 to 100. Pins are goals. Shaded: at zero boost.',
          '#ov-flow-key': 'Boost of Mate One Zero boost Goals: Blue QuietComet, Mate One Orange Opp One, Opp Two'},
        attr: {'#ov-other': {'aria-pressed': 'true', 'aria-expanded': 'false'}, '#ov-who [data-who="you"]': {'aria-pressed': 'false'},
          '#ov-flow': {'data-who': 'player', 'data-zero': '2'}},
        count: {'.mv-flow .mv-swatch-zero': 1}}, shot: 'picked'},
    ],
  },
  // not yet rebuilt (pending): You alone with the note; no line under the head, every part it names is drawn
  'flow-old': {
    merge: {match: {detail_state: 'pending', flow: flowOld}},
    expect: {'#ov-who-wait': 'Teams and other players show when the match timeline is ready.', '#ov-who [aria-pressed="true"]': 'You',
      '#ov-flow-key': 'Your boost Zero boost 12% Goals: Blue QuietComet, Mate One Orange Opp One, Opp Two', '#m-detail': null},
    attr: {'#ov-flow': {'data-who': 'you', 'data-zero': '3'}, '#ov-who [data-who="you"]': {title: 'QuietComet'}},
    count: {'#ov-who .mv-as-player': 1, '#ov-other': 0, '#m-detail': 0},
  },
  // an old row whose replay file is gone (ready, no players): no picker, no note
  'flow-old-ready': {
    merge: {match: {detail_state: 'ready', flow: flowOld}},
    expect: {'#ov-flow-key': 'Your boost Zero boost 12% Goals: Blue QuietComet, Mate One Orange Opp One, Opp Two'},
    count: {'#ov-who': 0, '#ov-who-wait': 0, '#ov-flow svg': 1},
  },
  'flow-1v1': {
    merge: {match: oneVone},
    expect: {'#ov-who': 'You Opp One', '#ov-who [data-who="player"]': 'Opp One'},
    count: {'#ov-who .mv-as-player': 2, '[data-who="own-team"]': 0, '[data-who="other-team"]': 0, '#ov-other': 0},
    steps: [{click: '#ov-who [data-who="player"]', then: {expect: {'#ov-flow-sub': 'Boost of Opp One all match, 0 to 100. Pins are goals. Shaded: at zero boost.'},
      attr: {'#ov-flow': {'data-who': 'player'}, '#ov-who [data-who="player"]': {'aria-pressed': 'true'}}}, shot: 'picked'}],
  },
  'flow-guest': {
    merge: {match: {flow: {...full.flow, ...flowOf(300, guest)}}},
    expect: {'#ov-who': 'You Orange team Other player'},
    count: {'[data-who="own-team"]': 0, '[data-who="other-team"]': 1},
    steps: [{click: '#ov-other', then: {expect: {'#ov-other-list': 'Opp One Opp Two'}, count: {'#ov-other-list [role="option"]': 2}}}],
  },
  positioning: {
    pre: [tab('positioning')], mark: '#none',
    expect: {
      '#m-tabs [data-tab="positioning"]': 'Positioning and speed',
      '#tab-positioning .mv-sect:nth-child(1) .mv-h': 'Positioning',
      '#tab-positioning .mv-sect:nth-child(1) .mv-sect-hint': 'You spent 61% of play in your own half, above the Champion I median of 55%. Each area is shaded by the seconds spent there.',
      '#ps-other': 'You',
      '#ps-thirds': 'Defensive 30% Neutral 44% Offensive 26%',
      '.mv-pos-key': 'Less time More time',
      '.mv-pos-ends': 'Your goal Their goal',
      '.mv-kv thead': 'Stat You vs Champion',
      '.mv-kv tbody tr:nth-child(1)': 'Time in your half 61% +6',
      '.mv-kv tbody tr:nth-child(2)': 'Time behind the ball 68% −3',
      '.mv-trend:nth-child(1)': 'Time in your half Last 9 matches; Champion I 55%, dashed 61%',
      '.mv-trend:nth-child(2)': 'Time behind the ball Newer stat. 3 matches so far. The chart starts at 5.',
    },
    // the sideways map is React's SVG: one blurred path per cell inside the pitch, no log-scale bar, no picker arrow
    attr: {'#ps-chart': {'data-cells': String(full.positioning.heat_cells.length), 'data-who': 'you'}},
    count: {'#ps-chart svg': 1, '#ps-chart svg path.mv-map-cell': full.positioning.heat_cells.length, '.mv-trend-chart svg': 1,
      '#ps-key': 0, '#ps-other svg': 0},
    steps: [
      {click: '#ps-other', then: {
        expect: {'#ps-other-list': 'You Mate One Opp One Opp Two Your team Opponents'},
        attr: {'#ps-other': {'aria-expanded': 'true'}},
        count: {'#ps-other-list [role="option"]': 6, '#ps-other-list [role="separator"]': 1},
      }, shot: 'open'},
      {click: '#ps-other-list [role="option"]:nth-of-type(3)', then: {
        expect: {
          '#ps-other': 'Opp One',
          '#ps-thirds': 'Offensive 24% Neutral 35% Defensive 41%',
          '.mv-pos-ends': 'Your goal Their goal',
          '#tab-positioning .mv-sect:nth-child(1) .mv-sect-hint': 'Opp One spent 83% of play in their own half. Each area is shaded by the seconds spent there.',
          '.mv-kv tbody tr:nth-child(1)': 'Time in your half 61% +6',
        },
        attr: {'#ps-chart': {'data-who': 'player:1', 'data-cells': String(full.positioning.players[2].heat_cells.length)}},
      }, shot: 'opponent'},
      {click: '#ps-other', then: {attr: {'#ps-other': {'aria-expanded': 'true'}}}},
      {click: '#ps-other-list [role="option"]:nth-of-type(5)', then: {
        expect: {'#ps-other': 'Your team', '#ps-thirds': 'Defensive 27% Neutral 45% Offensive 28%', '.mv-pos-ends': 'Your goal Their goal'},
        attr: {'#ps-chart': {'data-who': 'team:own', 'data-cells': String(full.positioning.teams[0].heat_cells.length)}},
      }, shot: 'own-team'},
      {click: '#ps-other', then: {attr: {'#ps-other': {'aria-expanded': 'true'}}}},
      {click: '#ps-other-list [role="option"]:nth-of-type(6)', then: {
        expect: {'#ps-other': 'Opponents', '#ps-thirds': 'Offensive 24% Neutral 38% Defensive 39%', '.mv-pos-ends': 'Your goal Their goal'},
        attr: {'#ps-chart': {'data-who': 'team:opp', 'data-cells': String(full.positioning.teams[1].heat_cells.length)}},
      }, shot: 'opponents'},
    ],
  },
  // you_only match (no_heat_players): plain non-interactive label, user's field, no listbox
  'positioning-you-only': {
    merge: {match: {positioning: {
      ...full.positioning,
      players: [full.positioning.players[0]],
      teams: [],
      you_only: true,
      you_only_reason: 'no_heat_players',
    }}},
    pre: [tab('positioning')], mark: '#none',
    expect: {'#ps-other': 'You', '#ps-thirds': 'Defensive 30% Neutral 44% Offensive 26%', '.mv-pos-ends': 'Your goal Their goal'},
    count: {'#ps-chart svg': 1, 'button#ps-other': 0, 'span#ps-other': 1, '#ps-other-list': 0},
  },
  // a pick with thirds null draws no percentage line
  'positioning-no-thirds': {
    merge: {match: {positioning: {
      ...full.positioning,
      players: full.positioning.players.map((p, i) => (i === 0 ? {...p, thirds: null} : p)),
    }}},
    pre: [tab('positioning')], mark: '#none',
    expect: {'#ps-other': 'You', '#ps-thirds': null, '.mv-pos-ends': 'Your goal Their goal'},
    count: {'#ps-chart svg': 1, '#ps-thirds': 0},
  },
  // a short match: a few cells with little time each still show
  'positioning-short': {
    merge: {match: {positioning: {
      ...full.positioning,
      heat_cells: SHORT_CELLS,
      max: 2.4,
      players: [{...full.positioning.players[0], heat_cells: SHORT_CELLS, max: 2.4}],
      teams: [],
      you_only: true,
      you_only_reason: 'no_heat_players',
    }}},
    pre: [tab('positioning')], mark: '#none',
    expect: {'#ps-other': 'You', '.mv-kv tbody tr:nth-child(1)': 'Time in your half 61% +6'},
    attr: {'#ps-chart': {'data-cells': String(SHORT_CELLS.length)}},
    count: {'#ps-chart svg path.mv-map-cell': SHORT_CELLS.length, '#ps-key': 0},
  },
  // a Grand Champion owner: "Grand Champ" from older stored payloads in
  // the tab's sentence, rows and trend reads in full, as the Overview table says it
  'positioning-gc': {
    merge: {match: {positioning: {...full.positioning,
      title: 'You spent 61% of play in your own half, above the Grand Champ median of 55%',
      rows: full.positioning.rows.map(r => ({...r, ref: r.ref.replace('Champion I', 'Grand Champ')})),
      trends: full.positioning.trends.map(t => ({...t, ref: t.ref && t.ref.replace('Champion I', 'Grand Champ')}))},
    rank: {...full.rank, used: 'grand-champion', used_label: 'Grand Champion', picker: PICKER('champion', 'grand-champion')}}},
    pre: [tab('positioning')], mark: '#none',
    expect: {
      '#tab-positioning .mv-sect:nth-child(1) .mv-sect-hint': 'You spent 61% of play in your own half, above the Grand Champion median of 55%. Each area is shaded by the seconds spent there.',
      '.mv-kv thead': 'Stat You vs Grand Champion',
      '.mv-kv tbody tr:nth-child(1)': 'Time in your half 61% +6',
      '.mv-kv tbody tr:nth-child(2)': 'Time behind the ball 68% −3',
      '.mv-trend:nth-child(1)': 'Time in your half Last 9 matches; Grand Champion 55%, dashed 61%',
    },
  },
  // Speed sits under Positioning on the one tab
  speed: {
    pre: [tab('positioning')], mark: '#none',
    expect: {
      '#tab-positioning .mv-sect:nth-child(2) .mv-h': 'Speed',
      '#tab-positioning .mv-sect:nth-child(2) .mv-sect-hint': 'Supersonic for 14% of play. Share of tracked play by speed.',
      '.mv-speed-head': 'Time You vs Champion',
      '.mv-speed-key li:nth-child(1)': 'Slow under 51 km/h 120 s 42% −2',
      '.mv-speed-key li:nth-child(3)': 'Supersonic 79 km/h and up 40 s 14% +4',
    },
    attr: {'#sp-chart': {'data-bars': '3'}, '#m-tabs [data-tab="positioning"]': {'aria-current': 'true'}},
    count: {'#sp-chart svg': 1, '#ps-chart svg': 1, '#m-tabs [data-tab="speed"]': 0, '#tab-speed': 0},
  },
  // a band cell of 60 replays: the legend names the count after the baseline
  'stats-thin-band': {
    set: {match_stats: '@statsThin'}, pre: [tab('stats')], mark: '#none',
    expect: {
      '#as-legend': '· Champion 2v2: 60 replays',
      '#as-count': '4 stats in 2 groups · Champion 2v2: 60 replays',
      '#m-all-stats .mv-sect-hint': 'Every stat of this match. Each row: this match, the Champion 2v2 median, the difference.',
      '#as-groups .mv-as-row[data-key="core.shooting_percentage"]': 'Shooting percentage 67% 50%',
      '#as-groups .mv-as-row[data-key="boost.bpm"]': 'Boost used per minute 402 /min 388 /min',
      '#as-groups .mv-as-row[data-key="boost.time_zero_boost"]': 'Time at zero boost 31.3 s 28.5 s',
    },
    attr: {'#m-tabs [data-tab="stats"]': {'aria-current': 'true'}},
    count: {'#as-loading': 0, '#as-groups .mv-as-row': 4},
  },
  // You, the two team pills, one "Other player" drop-down; a pick reads on the button; Sort: Best, Worst
  'stats-other': {
    set: {match_stats: '@statsMany'}, pre: [tab('stats')], mark: '#none',
    expect: {'.mv-as-players': 'You Blue team Orange team Other player', '#as-other': 'Other player', '#as-other-list': null, '#as-legend': null,
      '#as-sort': 'Best Worst'},
    attr: {'[data-who="you"]': {title: 'QuietComet', 'aria-pressed': 'true'}, '#as-other': {'aria-pressed': 'false', 'aria-expanded': 'false'},
      '#as-sort [data-sort="best"]': {'aria-pressed': 'true'}},
    count: {'.mv-as-player': 4, '[data-who="other"]': 0, '.mv-as-caret': 0},
    steps: [
      {click: '#as-other', then: {expect: {'#as-other-list': `Mate One Opp One ${HOSTILE}`}, attr: {'#as-other': {'aria-expanded': 'true'}},
        count: {'#as-other-list [role="option"]': 3, '#as-other-list img': 0}}, shot: 'open'},
      {click: '#as-other-list [role="option"]:nth-child(2)', then: {expect: {'#as-other': 'Opp One', '#as-other-list': null},
        attr: {'#as-other': {'aria-pressed': 'true'}, '[data-who="you"]': {'aria-pressed': 'false'}}}, shot: 'picked'},
      {click: '[data-player="team:0"]', then: {expect: {'#as-other': 'Other player', '#as-sort': null}, attr: {'[data-player="team:0"]': {'aria-pressed': 'true'}}}},
    ],
  },
  'stats-solo': {
    set: {match_stats: '@statsSolo'}, pre: [tab('stats')], mark: '#none',
    expect: {'.mv-as-players': 'You Opp One', '#as-other': null},
    count: {'.mv-as-player': 2, '[data-who="other"]': 1},
  },
  newest: {merge: {match: {hero: withHero({newer: null, session_game: 6, session: 'game 6 · 4W 2L'})}}, attr: {'#m-newer': {disabled: 'true'}, '#m-older': {disabled: 'false'}}, expect: {'#m-context': 'Saturday evening Match 6 of 6 4W 2L so far'}},
  oldest: {
    merge: {match: {hero: withHero({older: null, session_label: null, session_game: null, session_games: null, session: null})}},
    attr: {'#m-newer': {disabled: 'false'}, '#m-older': {disabled: 'true'}},
    expect: {'#m-context': null},
    steps: [{click: '#m-newer', leaves: true, then: {calls: {match: [[302]]}}}],
  },
  // Newer / Older keep the open tab; Left / Right step the same way, Esc goes back to the list
  'tab-kept': {
    pre: [tab('positioning')], mark: '#none',
    attr: {'#m-tabs [data-tab="positioning"]': {'aria-current': 'true'}},
    steps: [
      {click: '#m-older', then: {calls: {match: [[300]]}, attr: {'#m-tabs [data-tab="positioning"]': {'aria-current': 'true'}, '#m-tabs [data-tab="overview"]': {'aria-current': 'false'}}, count: {'#ps-chart svg': 1, '#tab-overview': 0}}, shot: 'older'},
      {key: 'body', press: 'ArrowLeft', then: {calls: {match: [[302]]}, attr: {'#m-tabs [data-tab="positioning"]': {'aria-current': 'true'}}, count: {'#ps-chart svg': 1}}},
    ],
  },
};
for (const st of Object.values(states)) {
  st.set = {match: '@full', matches: '@list', ...(st.set || {})};
}

const out = {
  _comment: 'the states of the match view (tools/ui_smoke_pages.mjs). Written by match-view.fixtures.gen.mjs; edit that file, not this one.',
  open: 'match:301',
  mark: '#m-result',
  full,
  list,
  statsThin,
  statsMany,
  statsSolo,
  states,
};
const file = join(dirname(fileURLToPath(import.meta.url)), 'match-view.fixtures.json');
writeFileSync(file, `${JSON.stringify(out)}\n`);
console.log(`wrote ${file}: ${Object.keys(states).length} states`);
