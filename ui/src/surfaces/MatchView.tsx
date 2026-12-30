// The match view: one game, beside the Matches rail or, under 1200 px, on its own. The surface
// "match-view" in backpost/static/app/app.html, inside #pane. the app controller (ui/src/shell/controller.ts) keeps the open game, its answer (api.match),
// the tab and the shown goal and hands the surface one props object with window.backpostUi.update; the surface never
// polls, never calls the bridge and never writes outside its host. Every string from data is React text.
// The ids are the old page's where a page check reads them (#m-result, #m-tabs [data-tab], #tab-overview, ...).
// This file: the head (where the game sits in its session, Newer and Older, the result and score, the compact
// scoreboard beside them, your rank at kickoff under them), the tabs, the loading and failed states, and the Overview:
// "This match" (the stat highlight tiles, then one table of the site stats against one reference, your rank band, and
// your usual) and the match flow
// (with the zero-boost spans; the Boost tab left). Stats only: no line of advice. Three tabs: Overview, Positioning and
// speed (MatchViewStats.tsx), All stats (MatchViewAll.tsx). The stored detail's pending and unavailable states are
// MatchViewDetail.tsx. A live-only match draws MatchViewLive.tsx in the same pane.
// One "Compare with" row between the head card and the tabs (the shared parts/CompareRow) sets
// the rank of all three tabs; the controller asks the engine again with the pick (controller.ts pickMatchRank).
// Astryx: Card, Button. Hand-set (match-view.css): the judgement colours --pr / --dg, the team colours (identity only),
// the speed ramp, the table grids and the meter; the type sizes are the scale's tokens (ui/src/tokens.css).
// A tab's section arrives (motion.ts enter, 'section') and the one tab line slides to
// the tab; the loading shapes show only after 200 ms (loading.ts useDelayedBusy). Every number in the one form of
// ui/src/format.ts.
import {useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {num as numText, scoreText} from '../format';
import {PANE_FOCUS, PANE_OWED, focusInPage, keepPaneFocus, navOf, type PaneFocus} from '../focusKeep';
import {modeOf} from '../gameLabel';
import {useDelayedBusy} from '../loading';
import {enter, type MotionHandle} from '../motion';
import {useTabLine} from '../parts/tabLine';
import {VisualKey, type KeyItem, type KeyTone} from '../parts/VisualKey';
import {HighlightTiles, bandFull, bandStyle, highlightsOf} from './Highlight';
import {dots, flowChoices, flowPicked, num, shown, str, teamOf, zeroSpans, type FlowWho, type MatchTab, type MatchViewProps as MatchViewBaseProps, type MvDetail, type MvFlowGoal, type MvTable, type MvTableRow} from './MatchViewModel';
import {Axis, BoostChart, Emblem, Meter, OtherPick, Parts, Pins, Section} from './MatchViewParts';
import {prepareCharts} from './MatchViewChart';
import {Positioning, Speed} from './MatchViewStats';
import {AllStats} from './MatchViewAll';
import {DetailBody, DetailLine, WaitSection, detailOf} from './MatchViewDetail';
import {LiveMatch} from './MatchViewLive';
import {Icon} from './icons';
import {LastTrend, trendOf} from './LastTrend';
import {notHighlighted} from './StatSummary';
import {Diff} from '../parts/Diff';
import {CompareRow, compareNote} from '../parts/CompareRow';
import {inSentence, LOBBIES, theMedian} from '../parts/lobbies';
import {highlightSide, sideName, signedNumber, type DiffSide} from './change';
import type {MatchKickoff, MatchRank, ReplayDownloadState} from '../bridge';
import './match-view.css';

export type MatchViewProps = MatchViewBaseProps & {
  replayDownload?: ReplayDownloadState | null;
  /** Back button label: "All matches" normally, "Back to Progress" when opened from a Progress chart point. */
  backLabel?: string;
};

const TABS: [MatchTab, string][] = [
  ['overview', 'Overview'],
  ['positioning', 'Positioning and speed'],
  ['stats', 'All stats'],
];
const LOAD_FAILED = "This match didn't load.";
const LIVE_TEXT = {no_goals: '', tag_for: 'For', tag_against: 'Against'};
const SIDE_NAME = {blue: 'Blue', orange: 'Orange'} as const;
const KICKOFF_RANK = 'your rank at kickoff';
const NO_POINTS: [number, number | null][] = [];
const NO_GOALS: MvFlowGoal[] = [];
const NO_SPANS: [number, number][] = [];

// ---- the head

/** Where the match sits in its session: "Sunday", "Match 3 of 6", "2W 1L so far", "Lost 2 in a row". */
function contextOf(d: MvDetail): string[] {
  const h = d.hero;
  const session = dots(h.session)
    .filter(part => /^(\d+W \d+L|\d+ losses in a row|Lost \d+ in a row)$/.test(part))
    .map(part => part.replace(/^(\d+) losses in a row$/, 'Lost $1 in a row'))
    .map(part => (/^\d+W \d+L$/.test(part) ? `${part} so far` : part));
  const game = h.session_game && h.session_games ? `Match ${numText(num(h.session_game), 0)} of ${numText(num(h.session_games), 0)}` : '';
  return [str(h.session_label), game, ...session].filter(Boolean);
}

/** The scoreboard in the head card, beside the result: both teams, each player's score,
 * goals, assists (not in 1v1), saves and shots (the scoreboard's order), the MVP and you marked. No scoreboard lower down.
 * One small table per team beside the result; your row has a fill, no pill; the MVP pill. */
function Board({d}: {d: MvDetail}): ReactElement | null {
  const board = d.scoreboard ?? {};
  const teams = board.teams ?? [];
  // No assists in 1v1, so no Assists header and no cell (not a CSS hide)
  const pid = d.hero?.playlist_id;
  const solo = modeOf({playlist_id: typeof pid === 'number' ? pid : null, playlist: str(d.hero?.playlist)}) === '1v1';
  if (teams.length === 0) {
    return null;
  }
  return (
    <div id="m-board" className="mv-boards" role="group" aria-label={board.mvp ? `Scoreboard; ${board.mvp} was MVP` : 'Scoreboard'}>
      {teams.map((team, i) => {
        const side = teamOf(team.team);
        return (
          <table className="mv-board" aria-label={str(team.name) || undefined} key={i}>
            <thead>
              <tr>
                <th scope="col" className={`mv-board-team${side ? ` ${side}` : ''}`}>
                  <span className="mv-board-teamline">
                    <i className={`mv-dot${side ? ` mv-bg-${side}` : ''}`} />
                    <span className="mv-board-teamname">{str(team.name)}</span>
                    <span className="mv-board-total">{numText(team.score, 0)}</span>
                  </span>
                </th>
                <th scope="col">Score</th>
                <th scope="col">Goals</th>
                {solo ? null : <th scope="col" className="mv-col-assists">Assists</th>}
                <th scope="col">Saves</th>
                <th scope="col">Shots</th>
              </tr>
            </thead>
            <tbody>
              {(team.players ?? []).map((player, j) => (
                <tr className={player.owner ? 'mv-you' : undefined} key={j}>
                  <th scope="row" aria-label={player.owner ? `${str(player.name)}, you${player.mvp ? ', MVP' : ''}` : undefined}>
                    <span className="mv-board-name">
                      <span className="mv-player" title={str(player.name)}>{str(player.name)}</span>
                      {player.mvp ? <span className="mv-tag">MVP</span> : null}
                    </span>
                  </th>
                  <td>{numText(player.score, 0)}</td>
                  <td>{numText(player.goals, 0)}</td>
                  {solo ? null : <td>{numText(player.assists, 0)}</td>}
                  <td>{numText(player.saves, 0)}</td>
                  <td>{numText(player.shots, 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        );
      })}
    </div>
  );
}

/** The line under the scoreboard: your rank as the match started, the MMR before and after it and the change (the form
 * of Session's rank chips). No line without a valid record of the match. */
function Kickoff({at}: {at: MatchKickoff | null | undefined}): ReactElement | null {
  if (!at) {
    return null;
  }
  const tone = at.change > 0 ? 'mv-w' : at.change < 0 ? 'mv-l' : 'mv-quiet';
  return (
    <p id="m-kickoff" className="mv-kickoff" style={bandStyle(at.band)}>
      <span>At kickoff</span> <span className="mv-kickoff-rank">{str(at.label)}</span>{' '}
      <span>{`${numText(at.before, 0)} to ${numText(at.after, 0)} MMR`}</span>{' '}
      <span className={`mv-kickoff-change ${tone}`}>{signedNumber(at.change)}</span>
    </p>
  );
}

/** The result box holds the result and the day played only (the engine's `day`, matches.match_detail: no
 * time, no year this year); no mode, time, game length or Overtime line on the match page. An answer without `day`
 * shows none. The date sits on the first player row (match-view.css). */
function Head({d}: {d: MvDetail}): ReactElement {
  const h = d.hero;
  const day = str(h.day);
  const result = str(h.result);
  const tone = result === 'Win' ? 'mv-w' : result === 'Loss' ? 'mv-l' : 'mv-quiet';
  const score = scoreText(h.own, h.opp);
  return (
    <Card className="mv mv-head" padding={6} elevation="none">
      <div className="mv-head-main">
        <h1 id="m-result" className="mv-result" tabIndex={-1}>
          <span className={tone}>{result}</span>
          {' '}
          <span className="mv-score">{score}</span>
        </h1>
        {day ? (
          <p id="m-meta" className="mv-meta">
            <span id="m-date">{day}</span>
          </p>
        ) : null}
      </div>
      <Board d={d} />
      <Kickoff at={d.kickoff} />
    </Card>
  );
}

// ---- Overview

/** The one short line under the title: what the card compares with, "Against your usual (your last 20
 * 2v2 matches) and the Grand Champion median."; omits "your usual" while no row has usual_text, names the real
 * count while fewer than table.window earlier matches exist, and keeps the full window once it is reached. */
export function tableHint(t: MvTable | null | undefined): string {
  if (!t) {
    return '';
  }
  const band = str(t.band_label);
  const window = num(t.window);
  const scope = str(t.scope);
  const usualRows = (t.rows ?? []).filter(r => Boolean(str(r.usual_text)));
  let usual = '';
  if (usualRows.length > 0) {
    const ns = usualRows
      .map(r => r.usual_n)
      .filter((n): n is number => typeof n === 'number' && Number.isFinite(n) && n > 0);
    const earlier = ns.length > 0 ? Math.max(...ns.map(n => Math.floor(n))) : 0;
    const count = earlier > 0 && (!window || earlier < window) ? earlier : window || earlier;
    if (count > 0) {
      usual = `your usual (your last ${[numText(count, 0), scope].filter(Boolean).join(' ')} matches)`;
    }
  }
  const parts = [usual, band ? theMedian(band) : ''].filter(Boolean);
  return parts.length ? `Against ${parts.join(' and ')}.` : '';
}

/** The words of the rank median's symbol: single ranked matches, and "your rank" only when your rank is known: at
 * kickoff, or from a rank reading. */
function medianWords(t: MvTable | null | undefined, band: string, rank?: MatchRank | null, kickoff?: MatchKickoff | null): string {
  const own = str(t?.own_label);
  const mode = str(t?.mode);
  if (rank?.used === LOBBIES) {
    const match = [mode, 'ranked match'].filter(Boolean).join(' ');
    return `the median ${match} of the other players in your lobbies. The pink tick on a bar.`;
  }
  const isOwn = Boolean(rank?.own) && rank?.used === rank?.own;
  const who = isOwn
    ? `the median ${[mode, 'ranked match'].filter(Boolean).join(' ')} of ${kickoff ? KICKOFF_RANK : 'your rank'}${own && own !== band ? ` (${own})` : ''}`
    : `the median ${[band, mode, 'ranked match'].filter(Boolean).join(' ')}`;
  return `${who}. The tick in the rank’s colour on a bar.`;
}

function Usual({row}: {row: MvTableRow}): ReactElement {
  const text = str(row.usual_text);
  const trend = text ? trendOf(row.usual_series, row.usual_mean) : null;
  if (!trend) {
    return <>{shown(text || null)}</>;
  }
  const n = num(row.usual_n);
  return <LastTrend trend={trend} label={text} aria={`Your usual ${text}${n ? `, ${numText(n, 0)} matches` : ''}`} width={56} height={20} className="mv-last" />;
}

/** The rows the Overview's table draws: the table's rows less a stat a highlight tile shows. */
function tableRows(d: MvDetail): MvTableRow[] {
  return notHighlighted(d.table?.rows ?? [], highlightsOf(d.highlights), row => row.key, row => row.label);
}

/** One table of the site stats, one reference (the rank of the "Compare with"
 * row, your own at the start), and your usual with the trend of its games. A stat a highlight tile shows stays out.
 * Five fixed columns, Stat (the short name), This match (centred), the bar (no header text), the
 * rank (the median, then the difference), Your usual (trend, average and difference); the card's one key
 * stands above the tiles. */
function StatTable({t, rows}: {t: MvTable | null; rows: MvTableRow[]}): ReactElement | null {
  if (!t || rows.length === 0) {
    return null;
  }
  const band = str(t.band_label);
  const hasUsual = rows.some(row => Boolean(str(row.usual_text)));
  const label = band
    ? hasUsual
      ? `Your stats against ${inSentence(band)} and your usual`
      : `Your stats against ${inSentence(band)}`
    : hasUsual
      ? 'Your stats and your usual'
      : 'Your stats';
  return (
    <div className={hasUsual ? 'mv-table mv-tg' : 'mv-table mv-tg mv-no-usual'} id="m-stat-table" role="table" style={bandStyle(t.band)} aria-label={label}>
      <div className="mv-row mv-row-h" role="row">
        <span role="columnheader">Stat</span>
        <span role="columnheader" className="mv-c">
          This match
        </span>
        <span role="columnheader" aria-label={band ? `This match as a bar, with ${theMedian(band)}` : 'This match as a bar'} />
        <span role="columnheader" className={band ? 'mv-row-band' : undefined}>
          {band && t.band && t.band !== LOBBIES ? <Emblem band={str(t.band)} /> : null}
          {band || 'Rank'}
        </span>
        {hasUsual ? (
          <span role="columnheader" className="mv-r">
            Your usual
          </span>
        ) : null}
      </div>
      {rows.map(row => {
        const short = str(row.short);
        const full = str(row.label);
        return (
          <div className="mv-row" role="row" data-key={row.key} key={row.key}>
            <span className="mv-row-l" role="rowheader" aria-label={short && short !== full ? full : undefined}>
              <span title={short && short !== full ? full : undefined}>{short || full}</span>
            </span>
            <span className="mv-row-v" role="cell">
              {str(row.value_text)}
            </span>
            <span role="cell">
              <Meter bar={row.bar ?? 0} tick={row.band_tick} tickTitle={band ? `${band} ${str(row.band_text)}` : undefined} />
            </span>
            <span className="mv-row-ref" role="cell">
              {/* The median, then the engine's difference (the Diff part, its side from the engine's
                  range rule), on one line: two right-aligned figure columns. An answer without `side` draws
                  the median alone */}
              <span className="mv-row-med">{shown(str(row.band_text) || null)}</span>
              {str(row.band_text) && 'side' in row && str(row.band_diff_text) ? (
                <Diff
                  className="mv-row-diff"
                  text={row.band_diff_text}
                  side={sideName((row as MvTableRow & {side?: unknown}).side)}
                  against={band ? theMedian(band) : undefined}
                />
              ) : null}
            </span>
            {hasUsual ? (
              <span className="mv-row-usual" role="cell">
                <Usual row={row} />
                {str(row.usual_text) ? <Diff text={row.usual_diff_text} side="usual" against="your usual" /> : null}
              </span>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

/** The difference colours, in the key's order, with their words (drawn as ± signs); `whose` has the middle half. */
const sidesOf = (whose: string): [DiffSide, KeyTone, string, string][] => [
  ['better', 'better', 'Green difference:', `outside ${whose} middle half, toward the higher ranks.`],
  ['worse', 'worse', 'Red difference:', `outside ${whose} middle half, away from the higher ranks.`],
  ['neutral', 'muted', 'Grey difference:', `inside ${whose} middle half.`],
  ['none', 'plain', 'White difference:', 'the stat has no rank trend.'],
];

/** The stat highlight tiles first, then the one table. The card's one key is a row of bare
 * symbols beside the title (parts/VisualKey `symbols`), each one's words on hover and on keyboard focus; a symbol the
 * card does not draw drops out (a difference colour no tile and no row shows, the trend line with no trend drawn). */
function ThisMatch({d}: {d: MvDetail}): ReactElement | null {
  const highlights = highlightsOf(d.highlights);
  const hint = tableHint(d.table);
  if (highlights === null && !(d.table?.rows ?? []).length) {
    return null;
  }
  const t = d.table ?? null;
  const rows = tableRows(d);
  const tableDrawn = !!t && rows.length > 0;
  const drawn = (highlights ?? []).slice(0, 3);
  const ownTick = drawn.some(h => str(h.own_mean_text) !== '');
  const firstBand = drawn.find(h => str(h.band_label) !== '');
  const band = str(t?.band_label) || (firstBand ? bandFull(str(firstBand.band_label)) : '');
  const slug = str(t?.band) || (firstBand ? str(firstBand.band) : '');
  const keyDrawn = drawn.length > 0 || tableDrawn;
  const trends = tableDrawn && rows.some(row => !!str(row.usual_text) && trendOf(row.usual_series, row.usual_mean) !== null);
  // the sides a difference is drawn in: a tile's against the rank median (Highlight.tsx), a row's (StatTable)
  const sides = new Set<DiffSide>([
    ...drawn.filter(h => str(h.band_median_text) && str(h.band_diff_text)).map(h => highlightSide(h)),
    ...(tableDrawn ? rows.filter(row => str(row.band_text) && 'side' in row && str(row.band_diff_text)).map(row => sideName((row as MvTableRow & {side?: unknown}).side)) : []),
  ]);
  const window = num(t?.window);
  const usualWords = window > 0 ? `your average in your last ${[numText(window, 0), str(t?.scope)].filter(Boolean).join(' ')} matches before this match` : 'your average in your last matches before this match';
  const items: KeyItem[] = [
    {mark: 'meter', tone: 'muted', name: 'bar', text: <><strong>This match:</strong> the bar on a tile or a table row.</>},
    ...(ownTick ? [{mark: 'tick' as const, name: 'own', text: <><strong>Your usual:</strong> {usualWords}. The white tick on a tile’s bar.</>}] : []),
    ...(band ? [{mark: 'rank' as const, name: 'band', text: <><strong><span className="vk-rank">{band}</span> median:</strong> {medianWords(t, band, d.rank, d.kickoff)}</>}] : []),
    ...(trends ? [
      {mark: 'trend' as const, breakBefore: true, name: 'last', text: <><strong>{window > 0 ? `Your last ${numText(window, 0)} matches:` : 'Your last matches:'}</strong> the line beside Your usual, one point per match before this match.</>},
      {mark: 'dashed-line' as const, tone: 'muted' as const, name: 'avg', text: <><strong>Your usual</strong> on the line: the dashed line, the average of those matches.</>},
      {mark: 'dot' as const, name: 'this', text: <><strong>This match</strong> on the line: the dot at its end.</>},
    ] : []),
    ...sidesOf(slug === LOBBIES ? 'your lobbies’' : 'the rank’s').filter(([side]) => band && sides.has(side)).map(([side, tone, lead, words], i) => ({
      mark: 'sign' as const, tone, breakBefore: i === 0, name: side, text: <><strong>{lead}</strong> {words}</>,
    })),
  ];
  const key = keyDrawn ? <VisualKey id="m-key" label="Key: This match" style={bandStyle(slug)} symbols items={items} /> : undefined;
  return (
    <Section title="This match" id="m-this-game" hint={hint || undefined} aside={key}>
      <HighlightTiles list={highlights} id="m-highlights" />
      <StatTable t={t} rows={rows} />
    </Section>
  );
}

/** The match flow: a boost line all game, the goals pinned; the spans at zero boost shaded (the Boost
 * tab's chart joined it here), the share at zero boost in the key. It opens on your line only; a
 * picker on the title's line draws your team's or the other team's average, or one other player's line. The line
 * stays grey for every pick; blue and orange mark the goals, the pills' dots and the key's goal samples. The key: the
 * line, the zero-boost shading (you and a player), then "Goals:" with each team's scorers. */
function Flow({d, none, who, onWho}: {d: MvDetail; none: string; who: FlowWho; onWho(who: FlowWho): void}): ReactElement {
  const flow = d.flow ?? {};
  const series = flow.series ?? NO_POINTS;
  const goals = flow.goals ?? NO_GOALS;
  const length = num(flow.length) || 300;
  const choices = flowChoices(d);
  const picked = flowPicked(choices, who);
  const player = choices && typeof picked === 'object' ? (choices.others.find(p => p.id === picked.player) ?? null) : null;
  const team = choices && picked === 'own-team' ? choices.own : choices && picked === 'other-team' ? choices.other : null;
  const playerSeries = player?.series ?? null;
  // the spans of another player, worked out once per series (a new array on each draw would redraw the chart)
  const playerSpans = useMemo(() => (playerSeries ? zeroSpans(playerSeries) : null), [playerSeries]);
  const line = player ? player.series : team ? (flow.teams?.[team] ?? NO_POINTS) : series;
  const zero = player ? playerSpans : team ? null : (d.boost?.zero_spans ?? NO_SPANS);
  const spans = zero ?? NO_SPANS;
  // "Your team" is the engine's word (debrief.TEXT tag_for, the answer's `text`): the page writes no engine wording
  const ours = str(d.text?.tag_for) || 'Your team';
  const whose = player ? `Boost of ${player.name}` : team ? `${picked === 'own-team' ? ours : `${SIDE_NAME[team]} team`}’s average boost` : 'Your boost';
  const dataWho = player ? 'player' : team ? str(picked) : 'you';
  const scorers = flow.goals_key ?? flow.scorers ?? {};
  const sides = (['blue', 'orange'] as const).filter(side => (scorers[side] ?? []).length > 0);
  const zeroItem = player ? (spans.length > 0 ? 'Zero boost' : null) : team ? null : spans.length > 0 || flow.zero ? (flow.zero ? `Zero boost ${str(flow.zero)}` : 'Zero boost') : null;
  const hint = (
    <>
      <span className="mv-flow-whose">{whose}</span> all match, 0 to 100. Pins are goals.{team ? '' : ' Shaded: at zero boost.'}
    </>
  );
  const pill = (value: FlowWho, word: string, side: string, title?: string): ReactElement => (
    <button
      type="button"
      className="backpost-plain backpost-row mv-seg-b mv-as-player"
      data-who={typeof value === 'object' ? 'player' : value}
      title={title || undefined}
      aria-pressed={typeof value === 'object' ? typeof picked === 'object' && picked.player === value.player : picked === value}
      onClick={() => onWho(value)}
    >
      {side ? <i className={`mv-dot mv-bg-${side}`} aria-hidden="true" /> : null}
      <span>{word}</span>
    </button>
  );
  const lone = choices && choices.others.length === 1 ? choices.others[0]! : null;
  const aside = choices ? (
    <div className="mv-flow-who" id="ov-who" role="group" aria-label="Whose boost">
      {/* fixed places: the You button is the same element before and after the rebuilt answer lands */}
      {choices.waiting ? (
        <span className="mv-flow-wait" id="ov-who-wait" role="status">
          Teams and other players show when the match timeline is ready.
        </span>
      ) : null}
      {pill('you', 'You', choices.own, choices.you)}
      {choices.ownTeam ? pill('own-team', ours, choices.own) : null}
      {choices.otherTeam ? pill('other-team', `${SIDE_NAME[choices.other]} team`, choices.other) : null}
      {lone ? pill({player: lone.id}, lone.name, lone.side, lone.name) : null}
      {choices.others.length > 1 ? (
        <OtherPick
          idPrefix="ov"
          className="mv-as-player"
          popClass="mv-flow-pop"
          titled
          names={choices.others.map(p => ({key: p.id, name: p.name, side: p.side}))}
          picked={player ? player.id : null}
          onPick={id => onWho({player: id})}
        />
      ) : null}
    </div>
  ) : null;
  return (
    <Section title="Match flow" id="m-flow" hint={hint} hintId="ov-flow-sub" aside={aside}>
      {series.length === 0 && detailOf(d) !== 'ready' ? (
        <DetailBody d={d} part="Match flow" />
      ) : series.length > 0 ? (
        <div className="mv-flow flow">
          <Pins id="ov-pins" goals={goals} length={length} />
          <BoostChart
            id="ov-flow"
            className="mv-flow-chart"
            label={`${whose} over the match clock; ${numText(goals.length, 0)} ${goals.length === 1 ? 'goal' : 'goals'} marked${spans.length > 0 ? `; ${numText(spans.length, 0)} ${spans.length === 1 ? 'span' : 'spans'} at zero boost shaded` : ''}`}
            series={line}
            length={length}
            goals={goals}
            zero={zero}
            word={team ? 'average boost' : 'boost'}
            who={dataWho}
            area
          />
          <Axis length={length} />
          <ul className="mv-key key" id="ov-flow-key">
            <li>
              <i className="mv-swatch mv-swatch-line" />
              <span>{whose}</span>
            </li>
            {zeroItem ? (
              <li>
                <i className="mv-swatch mv-swatch-zero" />
                <span>{zeroItem}</span>
              </li>
            ) : null}
            {sides.length > 0 ? (
              <li className="mv-key-goals">
                <span className="mv-key-word">Goals:</span>
                {sides.map(side => (
                  <span className="mv-key-team" key={side}>
                    <i className={`mv-swatch mv-swatch-pin mv-bg-${side}`} />
                    <span className="mv-key-name">{SIDE_NAME[side]}</span>
                    <span>{(scorers[side] ?? []).join(', ')}</span>
                  </span>
                ))}
              </li>
            ) : null}
          </ul>
        </div>
      ) : (
        <p className="mv-hint">{none}</p>
      )}
    </Section>
  );
}

function Overview({d, props, who, onWho}: {d: MvDetail; props: MatchViewProps; who: FlowWho; onWho(who: FlowWho): void}): ReactElement {
  return (
    <>
      <ThisMatch d={d} />
      <Flow d={d} none={props.text.no_replay} who={who} onWho={onWho} />
    </>
  );
}

/** The pending line under the head is not drawn when every part it names is drawn (the old row
 * hands back the flow, the heat cells and the speed bars while its rebuild runs); the Match flow card's note says what
 * still waits. */
const partsDrawn = (d: MvDetail): boolean =>
  (d.flow?.series ?? []).length > 0 && (d.positioning?.heat_cells ?? []).length > 0 && (d.speed?.bars ?? []).length > 0;

/** Positioning and Speed on one tab. A part without its data while the detail is pending or
 * unavailable shows that state in its place; each part has its own. */
function PositioningAndSpeed({d, none, gameId}: {d: MvDetail; none: string; gameId?: number | null}): ReactElement {
  const waiting = detailOf(d) !== 'ready';
  return (
    <>
      {waiting && (d.positioning?.heat_cells ?? []).length === 0 ? <WaitSection d={d} title="Positioning" /> : <Positioning d={d} none={none} gameId={gameId} />}
      {waiting && (d.speed?.bars ?? []).length === 0 ? <WaitSection d={d} title="Speed" /> : <Speed d={d} none={none} />}
    </>
  );
}

// ---- The "Compare with" row. One pick for the whole match view (Overview, Positioning and speed, All
// stats); drawn only when the answer holds a rank block with ranks to pick (no row on a casual match). Its keys
// (Left, Right, Home, End) are the part's, prevented, so the match view's Left and Right do not open another match.

function CompareWith({rank, kickoff, pick, onRank}: {
  rank: MatchRank | null | undefined;
  kickoff: MatchKickoff | null | undefined;
  pick: string | null | undefined;
  onRank?(band: string): void;
}): ReactElement | null {
  const picker = rank?.picker ?? [];
  if (!rank || picker.length === 0) {
    return null;
  }
  const mode = str(rank.playlist_label);
  const rows = picker.map(p => ({
    key: str(p.band),
    label: str(p.label),
    replays: p.replays ?? null,
    dates: p.dates ?? null,
    numbers: true,
    steps: p.steps?.map(s => ({
      key: str(s.band),
      step: str(s.step),
      label: str(s.label),
      replays: s.replays ?? null,
      dates: s.dates ?? null,
      numbers: true,
    })),
  }));
  const lobbies = rank.lobbies ?? null;
  // a pick of your lobbies holds from match to match; in a mode with too few matches the answer's own rank shows
  const picked = pick && !(pick === LOBBIES && !lobbies?.numbers) ? pick : str(rank.used);
  const own = str(rank.own) || null;
  const note = compareNote(rows, picked, mode, kickoff && picked === own ? KICKOFF_RANK : '', lobbies);
  return (
    <div className="mv-cmp" id="m-cmp">
      <span className="pg-cmp-l" id="m-cmp-l">
        Compare with
      </span>
      <CompareRow rows={rows} playlist={mode} picked={picked} own={own} idPrefix="m" ownWords={kickoff ? KICKOFF_RANK : undefined} lobbies={lobbies} onPick={band => onRank?.(band)} />
      {note ? (
        <p className="pg-cmp-note" id="m-replays">
          {note}
        </p>
      ) : null}
    </div>
  );
}

// ---- the tabs: one line under the current tab's label text, placed by parts/tabLine.ts

function Tabs({tab, onTab}: {tab: MatchTab; onTab(tab: MatchTab): void}): ReactElement {
  const nav = useRef<HTMLElement | null>(null);
  const line = useRef<HTMLSpanElement | null>(null);
  // a pointer click slides the line; Enter or Space on a tab (a click with no pointer, detail 0) does not move it
  const slide = useRef(false);
  useTabLine({
    rowRef: nav,
    lineRef: line,
    activeKey: tab,
    slideRef: slide,
    tabSelector: '[data-tab]',
    labelSelector: '.mv-tab-label',
    getActiveTab: () => nav.current?.querySelector<HTMLElement>(`[data-tab="${tab}"]`) ?? null,
  });
  const pick = (name: MatchTab, event: MouseEvent<HTMLButtonElement>): void => {
    slide.current = name !== tab && event.detail > 0;
    onTab(name);
  };
  return (
    <nav className="mv-tabs tabs" id="m-tabs" aria-label="Match sections" ref={nav}>
      {TABS.map(([name, label]) => (
        <button type="button" className="backpost-plain backpost-row mv-tab" data-tab={name} aria-current={tab === name ? 'true' : 'false'} onClick={event => pick(name, event)} key={name}>
          <span className="mv-tab-label">{label}</span>
        </button>
      ))}
      <span className="mv-tab-line" ref={line} aria-hidden="true" />
    </nav>
  );
}

/** The open tab's body. A change of tab (not the first draw, not a new match) plays the section's arrival (motion.ts
 * enter 'section': opacity 0 to 1 and a 4 px rise in --dur-fast); under reduced motion nothing moves. */
function TabPane({tab, children}: {tab: MatchTab; children: ReactElement | null}): ReactElement {
  const pane = useRef<HTMLDivElement | null>(null);
  const shown = useRef<MatchTab | null>(null);
  const move = useRef<MotionHandle | null>(null);
  useLayoutEffect(() => {
    if (shown.current !== null && shown.current !== tab) {
      move.current?.cancel();
      move.current = enter(pane.current, 'section');
    }
    shown.current = tab;
  }, [tab]);
  useEffect(() => () => move.current?.cancel(), []);
  return (
    <div id={`tab-${tab}`} className="mv-tabpane" ref={pane}>
      {children}
    </div>
  );
}

// ---- the view

/** An old tab name opens the tab that holds it now (Speed: Positioning and speed; Boost: Overview, whose match
 * flow holds the zero-boost spans); any other name opens Overview. */
const tabOf = (tab: string): MatchTab => (tab === 'speed' ? 'positioning' : TABS.some(([id]) => id === tab) ? (tab as MatchTab) : 'overview');

export function MatchView(props: MatchViewProps): ReactElement {
  const {detail, loading, error} = props;
  const live = props.live ?? null;
  // The loading shapes show once the load took 200 ms; once shown they stay 400 ms at least (no flash)
  const shapes = useDelayedBusy(!live && loading);
  const waiting = !live && (loading || shapes);
  // A match opening: the chart engine (chart.js) loads while the match's answer is on the way, so its charts draw
  // at once (the first chart that shows loads it otherwise)
  useEffect(() => {
    if (!live && loading && props.id) {
      prepareCharts();
    }
  }, [live, loading, props.id]);
  const d = !live && !waiting && detail && detail.ok && !error ? detail : null;
  const tab = tabOf(props.tab);
  const context = live ? [str(live.session)].filter(Boolean) : d ? contextOf(d) : [];
  const newer = d ? num(d.hero.newer) : 0;
  const older = d ? num(d.hero.older) : 0;
  const near = (key: string | null | undefined, id: number): {off: boolean; go(): void} =>
    live ? {off: !key || !props.onKey, go: () => key && props.onKey?.(key)} : {off: !id, go: () => props.onOpen(id)};
  // Whose boost the Match flow draws, per match (it holds over a tab change, the pending poll and a rank
  // pick; another match, Newer and Older start on You)
  const [flowPick, setFlowPick] = useState<{game: number | null; who: FlowWho}>({game: props.id, who: 'you'});
  const who: FlowWho = flowPick.game === props.id ? flowPick.who : 'you';
  useEffect(() => setFlowPick(was => (was.game === props.id ? was : {game: props.id, who: 'you'})), [props.id]);
  const onWho = (pick: FlowWho): void => setFlowPick({game: props.id, who: pick});
  const up = near(live?.newer, newer);
  const down = near(live?.older, older);
  // A focus dropped by the hidden table row or a nav button that turned off lands
  // in the pane (focusKeep.ts); a cold open with nothing focused is left alone (no ring on the heading); the nav
  // button the player was on is noted as it takes the focus
  const focus = useRef<PaneFocus>(PANE_FOCUS);
  const key = live ? `live-${str(live.row.match_guid)}` : props.id != null ? `g${props.id}` : '';
  const before = focusInPage(document);  // read as the pane renders: before this draw removes a focused control
  useEffect(() => {
    // PANE_OWED is also set and cleared outside the pane: another page opened the match (Shell.tsx), or the table took
    // the focus back (Matches.tsx)
    const was = {...focus.current, pending: PANE_OWED.on, nav: PANE_OWED.opened ? '' : focus.current.nav};
    PANE_OWED.opened = false;
    focus.current = keepPaneFocus(document, was, key, before);
    PANE_OWED.on = focus.current.pending;
  });
  return (
    <div className="mv-page" aria-busy={waiting ? true : undefined} onFocus={event => { focus.current = {...focus.current, nav: navOf(event.target.id)}; }}>
      <div className="mv-top ptop">
        <span className="mv-back">
          <Button
            id="m-back"
            variant="secondary"
            label={props.backLabel || 'All matches'}
            endContent={<kbd className="mv-keycap" aria-hidden="true">Esc</kbd>}
            onClick={props.onTable}
          />
        </span>
        <Parts id="m-context" className="mv-context" list={context} />
        <span className="mv-nav">
          <Button
            id="m-newer"
            variant="secondary"
            label="Newer"
            endContent={<kbd className="mv-keycap" aria-hidden="true">{'\u2190'}</kbd>}
            isDisabled={up.off}
            onClick={up.go}
          />
          <Button
            id="m-older"
            variant="secondary"
            label="Older"
            endContent={<kbd className="mv-keycap" aria-hidden="true">{'\u2192'}</kbd>}
            isDisabled={down.off}
            onClick={down.go}
          />
        </span>
      </div>
      {live ? <LiveMatch m={live.row} text={{...LIVE_TEXT, ...(props.liveText ?? {})}} replayDownload={props.replayDownload} /> : null}
      {waiting ? (
        // The words and the shapes of the head card, the tabs and a section, only once the load
        // took 200 ms (a fast load shows nothing)
        <div id="m-skeleton" className="mv-skel" role="status" aria-label="Loading the match">
          {shapes ? (
            <>
              <p className="mv-hint">Loading the match</p>
              <span className="backpost-skeleton mv-skel-head" aria-hidden="true" />
              <span className="backpost-skeleton mv-skel-tabs" aria-hidden="true" />
              <span className="backpost-skeleton mv-skel-body" aria-hidden="true" />
            </>
          ) : null}
        </div>
      ) : null}
      {!live && !waiting && error ? (
        <div id="m-error" className="mv-error" role="alert">
          <Icon name="problem" />
          {/* a server text ending in "Try again." would say it twice beside the button */}
          <span>{error.replace(/\s*Try again\.?\s*$/i, '') || LOAD_FAILED}</span>
          <Button id="m-retry" variant="secondary" label="Try again" onClick={props.onRetry} />
        </div>
      ) : null}
      {d ? (
        <div id="m-match" className="mv-match">
          <Head d={d} />
          {detailOf(d) === 'pending' && partsDrawn(d) ? null : <DetailLine d={d} />}
          <CompareWith rank={d.rank} kickoff={d.kickoff} pick={props.rankPick} onRank={props.onRank} />
          {str(d.table?.band_label) ? (
            <p id="m-colour-key" className="mv-colour-key">
              <span className="mv-key-pos">Green</span> or <span className="mv-key-neg">red</span>
              {`: outside the middle half of ${d.table?.band === LOBBIES ? 'the players in your lobbies' : `${str(d.table?.band_label)} matches`}. Grey: inside it. White: no better side.`}
            </p>
          ) : null}
          <Tabs tab={tab} onTab={props.onTab} />
          <TabPane tab={tab}>
            {tab === 'overview' ? <Overview d={d} props={props} who={who} onWho={onWho} /> : tab === 'positioning' ? <PositioningAndSpeed d={d} none={props.text.no_replay} gameId={props.id} /> : <AllStats key={String(d.game_id ?? '')} state={props.stats} onRetry={props.onStatsRetry} />}
          </TabPane>
        </div>
      ) : null}
    </div>
  );
}
