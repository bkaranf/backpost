// The match view's data: the part of Api.match (backpost/matches.py match_detail, report_data.tab_model)
// the surface "match-view" reads, the props the app controller (ui/src/shell/controller.ts) hands it, and the small helpers its parts share. Every value
// from data goes on screen as React text; a number that sets a size or a place is coerced with Number() first.
import type {EChartsCoreOption} from 'echarts/core';
import type {MatchKickoff, MatchRank, MatchRow, MatchStats, StatTable, StatTableRow} from '../bridge';
import {num as numText} from '../format';
import type {KeyItem} from '../parts/VisualKey';

export const str = (value: unknown): string => (typeof value === 'string' ? value : '');
/** A fact as the overlay shows it: an en dash when it is missing. */
export const shown = (value: unknown): string => (value == null || value === '' ? '–' : String(value));
/** A finite number, or 0. */
export const num = (value: unknown): number => {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
};
/** A stored 0..1 share as a whole percent for a bar's width or a tick's place. */
export const share = (value: unknown): string => `${Math.round(Math.max(0, Math.min(1, num(value))) * 1000) / 10}%`;
/** A caption Python joined with " · ", back as its parts. */
export const dots = (text: unknown): string[] => str(text).split(' · ').filter(Boolean);
/** The band in full on the match view: "Grand Champ" from older stored payloads inside a model's text
 * ("above the Grand Champ median of 64%", "Grand Champ 64%", a live row's reference) reads "Grand Champion", as the
 * Overview table and the highlight tiles (Highlight.tsx bandFull) say it. */
export const fullBand = (text: unknown): string => str(text).replace(/\bGrand Champ\b/g, 'Grand Champion');
/** The match clock (elapsed seconds) as the scoreboard shows it: 5:00 down to 0:00, then +m:ss in overtime. */
export function clockOf(elapsed: number): string {
  const s = num(elapsed);
  const left = Math.round(s <= 300 ? 300 - s : s - 300);
  const sec = left % 60;
  return `${s > 300 ? '+' : ''}${Math.floor(left / 60)}:${sec < 10 ? '0' : ''}${sec}`;
}
/** "blue" or "orange", else "". Team colours are identity only. */
export const teamOf = (value: unknown): '' | 'blue' | 'orange' => (value === 'blue' || value === 0 ? 'blue' : value === 'orange' || value === 1 ? 'orange' : '');

export interface MvHero {
  result?: string;
  score?: string;
  own?: number | null;
  opp?: number | null;
  team?: string | null;
  opp_team?: string | null;
  /** "Ranked 3v3" (report_fmt.playlist_label; matches.match_detail). */
  playlist?: string | null;
  /** The game's playlist id; gameLabel reads it before the name. */
  playlist_id?: number | null;
  date?: string | null;
  /** The day played, without the time ("Sat, Nov 28"; the year only when it is not this year;
   * matches.match_detail). The result box's one line under the result. */
  day?: string | null;
  /** "5:00 played". */
  played?: string | null;
  overtime?: boolean;
  session_label?: string | null;
  session_game?: number | null;
  session_games?: number | null;
  /** "game 3 · 2W 1L · 2 losses in a row". */
  session?: string | null;
  newer?: number | null;
  older?: number | null;
}

export interface MvFlowGoal {
  s: number;
  team?: string | number | null;
  name?: string | null;
  pin?: string | null;
  against?: boolean;
  n?: number | null;
}

export interface MvFlow {
  /** [second, boost 0..100 or null] per second of play. */
  series?: [number, number | null][] | null;
  goals?: MvFlowGoal[] | null;
  length?: number | null;
  /** "12%": the share of play on empty boost. */
  zero?: string | null;
  scorers?: Record<string, string[] | undefined> | null;
  /** Every player's boost, in roster order; empty for a match not yet rebuilt. */
  players?: {id: string; name: string; team: string; own: boolean; series: [number, number | null][]}[] | null;
  /** Per second the mean boost of a team's players; [] for a team with no series. */
  teams?: Record<string, [number, number | null][] | undefined> | null;
  /** The goal scorers per team (the key under "Goals"). */
  goals_key?: Record<string, string[] | undefined> | null;
}

type Point = [number, number | null];

/** The spans at zero boost of a series, the engine's rule (report_data._zero_spans): a span starts at the
 * first second whose value is not null and 0 or less, it ends at the next second that is null or above 0; one still
 * open at the end runs to the last second plus 1. */
export function zeroSpans(series: Point[] | null | undefined): [number, number][] {
  const spans: [number, number][] = [];
  const list = series ?? [];
  let start: number | null = null;
  for (const [s, v] of list) {
    if (v != null && num(v) <= 0) {
      start = start ?? num(s);
    } else if (start != null) {
      spans.push([start, num(s)]);
      start = null;
    }
  }
  if (start != null && list.length > 0) {
    spans.push([start, num(list[list.length - 1]![0]) + 1]);
  }
  return spans;
}

/** Whose boost the Match flow draws: you, your team, the other team, or one player (by id). */
export type FlowWho = 'you' | 'own-team' | 'other-team' | {player: string};

/** Another player the flow can draw: the engine's entry (its id stays out of the DOM), the side for the dot. */
export interface FlowOther {
  id: string;
  name: string;
  side: '' | 'blue' | 'orange';
  series: Point[];
}

/** The Match flow's choices: your side and the other's, which team pills show (a team needs two
 * players with a series and a non-empty average), the other players with a series (your mates first, then the other
 * team, each in the engine's order), and whether the answer waits for its rebuild (pending, no players). */
export interface FlowChoices {
  own: 'blue' | 'orange';
  other: 'blue' | 'orange';
  ownTeam: boolean;
  otherTeam: boolean;
  others: FlowOther[];
  waiting: boolean;
  /** Your name, for the You pill's title. */
  you: string;
}

/** The choices of an answer, or null when no picker is drawn: no chart, no side known for you, or nothing beside You
 * on a ready answer (an old row whose replay file is gone). */
export function flowChoices(d: MvDetail): FlowChoices | null {
  const flow = d.flow ?? {};
  if ((flow.series ?? []).length === 0) {
    return null;
  }
  const players = flow.players ?? [];
  const mine = players.find(p => p.own);
  const own = teamOf(d.hero?.team) || teamOf(mine?.team);
  if (!own) {
    return null;
  }
  const other = own === 'blue' ? 'orange' : 'blue';
  const drawn = players.filter(p => (p.series ?? []).length > 0);
  const teamPill = (side: string): boolean => drawn.filter(p => teamOf(p.team) === side).length >= 2 && (flow.teams?.[side] ?? []).length > 0;
  const rest = drawn.filter(p => !p.own);
  const others = [...rest.filter(p => teamOf(p.team) === own), ...rest.filter(p => teamOf(p.team) !== own)]
    .map(p => ({id: str(p.id), name: str(p.name), side: teamOf(p.team), series: p.series}));
  const waiting = d.detail_state === 'pending' && players.length === 0;
  const ownTeam = teamPill(own);
  const otherTeam = teamPill(other);
  if (!waiting && !ownTeam && !otherTeam && others.length === 0) {
    return null;
  }
  const board = (d.scoreboard?.teams ?? []).flatMap(t => t.players ?? []).find(p => p.owner);
  return {own, other, ownTeam, otherTeam, others, waiting, you: str(mine?.name) || str(board?.name)};
}

/** The pick as drawn: a choice the answer no longer offers draws You. */
export function flowPicked(choices: FlowChoices | null, who: FlowWho): FlowWho {
  if (!choices || who === 'you') {
    return 'you';
  }
  if (who === 'own-team') {
    return choices.ownTeam ? who : 'you';
  }
  if (who === 'other-team') {
    return choices.otherTeam ? who : 'you';
  }
  return choices.others.some(p => p.id === who.player) ? who : 'you';
}

export interface MvPlayer {
  name?: string;
  score?: number;
  goals?: number;
  assists?: number;
  saves?: number;
  shots?: number;
  owner?: boolean;
  mvp?: boolean;
}

export interface MvTrend {
  label: string;
  n?: number;
  /** The values as shown ("71%"), oldest first. */
  text?: string[] | null;
  /** The same values as numbers, for the line. */
  shown?: number[] | null;
  values?: number[] | null;
  bench_shown?: number | null;
  /** "Last 9 matches; Champion I 71%, dashed". */
  ref?: string | null;
  /** Under five games: the line shown instead of a chart. */
  wait?: string | null;
  /** False when this game is left out of the series (e.g. under 3:00): no "This match" mark. Absent: true. */
  includes_this?: boolean | null;
}

export interface TrendPalette {
  text: string;
  quiet: string;
  font: string;
  caption: number | undefined;
}

/** The key items for a Trends block: omits the "This match" dot when no trend series includes this match, and beside
 * your lobbies (`lobbies`) the dashed line when they have no median of these stats. */
export function trendKeyItems(rows: readonly MvTrend[], lobbies = false): KeyItem[] {
  const hasThis = rows.some(t => t.includes_this !== false);
  const hasRef = !lobbies || rows.some(t => t.bench_shown != null);
  return [
    {mark: 'line', tone: 'muted', name: 'games', text: 'Your last matches'},
    ...(hasThis ? [{mark: 'dot' as const, name: 'this', text: 'This match'}] : []),
    ...(hasRef
      ? [{mark: 'dashed-line' as const, tone: 'muted' as const, name: 'ref', text: 'The median named under each trend'}]
      : []),
  ];
}

/** A trend: the last games as a line, the last value marked only when this match is in the series
 * (`includes_this !== false`), the reference dashed. */
export function trendOption(p: TrendPalette, t: MvTrend): EChartsCoreOption {
  const values = (t.shown ?? []).map(num);
  const texts = t.text ?? [];
  const last = values.length - 1;
  const markThis = t.includes_this !== false;
  const all = t.bench_shown == null ? values : [...values, num(t.bench_shown)];
  const lo = Math.min(...all);
  const hi = Math.max(...all);
  const pad = (hi - lo || Math.abs(hi) || 1) * 0.25;
  return {
    grid: {left: 6, right: markThis ? 64 : 6, top: 8, bottom: 8},
    xAxis: {type: 'category', data: values.map((_, i) => i), show: false, boundaryGap: false},
    yAxis: {type: 'value', min: lo - pad, max: hi + pad, show: false},
    series: [
      {
        type: 'line',
        silent: true,
        data: values.map((value, i) =>
          markThis && i === last
            ? {
                value,
                symbol: 'circle',
                symbolSize: 8,
                label: {
                  show: true,
                  position: 'right',
                  distance: 8,
                  formatter: texts[i] ?? numText(value, null),
                  color: p.text,
                  fontFamily: p.font,
                  fontSize: p.caption,
                  fontWeight: 600,
                },
              }
            : {value, symbol: 'none'},
        ),
        lineStyle: {color: p.quiet, width: 2, join: 'round'},
        itemStyle: {color: p.text},
        markLine:
          t.bench_shown == null
            ? undefined
            : {
                silent: true,
                symbol: 'none',
                label: {show: false},
                lineStyle: {color: p.quiet, width: 1, type: [4, 3]},
                data: [{yAxis: num(t.bench_shown)}],
              },
      },
    ],
  };
}

/** Only `zero_spans` is read (Overview's match flow shades them); the flow has its own series and goals. */
export interface MvBoost {
  title?: string | null;
  series?: [number, number | null][] | null;
  zero_spans?: [number, number][] | null;
  goals?: {s: number; team?: number | string | null}[] | null;
}

export interface MvPositioningThirds {
  defensive: number;
  neutral: number;
  offensive: number;
}

export interface MvPositioningPlayer {
  id: string;
  name?: string | null;
  team?: string | null;
  own?: boolean;
  heat_cells?: [number, number, number][] | null;
  max?: number | null;
  thirds?: MvPositioningThirds | null;
}

export interface MvPositioningTeam {
  id: 'own' | 'opp' | string;
  name?: string | null;
  team?: string | null;
  heat_cells?: [number, number, number][] | null;
  max?: number | null;
  thirds?: MvPositioningThirds | null;
}

export interface MvPositioning {
  title?: string | null;
  /** [column, row, seconds]; row 0 is your goal line. */
  heat_cells?: [number, number, number][] | null;
  max?: number | null;
  x_bins?: number | null;
  y_bins?: number | null;
  /** `diff_text` is the difference to the rank median ("−5"), `side` its side (null: no better side). */
  rows?: {label: string; value: string; ref?: string | null; diff_text?: string | null; side?: string | null}[] | null;
  trends?: MvTrend[] | null;
  players?: MvPositioningPlayer[] | null;
  teams?: MvPositioningTeam[] | null;
  you_only?: boolean | null;
  you_only_reason?: 'pending' | 'unavailable' | 'no_heat_players' | string | null;
}

export interface PositioningEntry {
  key: string;
  name: string;
  side: '' | 'blue' | 'orange';
  cells: [number, number, number][];
  max: number;
  thirds: MvPositioningThirds | null;
  dividerBefore?: boolean;
}

export interface PositioningChoices {
  entries: PositioningEntry[];
  youOnly: boolean;
  ownSide: '' | 'blue' | 'orange';
  oppSide: '' | 'blue' | 'orange';
}

const cleanThirds = (t: MvPositioningThirds | null | undefined): MvPositioningThirds | null =>
  t && Number.isFinite(Number(t.defensive)) && Number.isFinite(Number(t.neutral)) && Number.isFinite(Number(t.offensive))
    ? {defensive: num(t.defensive), neutral: num(t.neutral), offensive: num(t.offensive)}
    : null;

/** The positioning picker's entries: You (default), teammates, opponents (spectators with team null are
 * excluded), then a divider, Your team and Opponents. With `you_only` true, offers You alone. */
export function positioningChoices(d: MvDetail): PositioningChoices {
  const p = d.positioning ?? {};
  const rawPlayers = Array.isArray(p.players) ? p.players : [];
  const rawTeams = Array.isArray(p.teams) ? p.teams : [];
  const fallbackCells = p.heat_cells ?? [];
  const fallbackMax = num(p.max) || Math.max(0, ...fallbackCells.map(c => num(c[2])));
  const youOnly = Boolean(p.you_only) || rawPlayers.length === 0;
  const youPlayer = rawPlayers.find(pl => pl.own) ?? (youOnly ? rawPlayers[0] : undefined);
  const ownSide = teamOf(youPlayer?.team) || teamOf(d.hero?.team);
  const oppSide: '' | 'blue' | 'orange' = ownSide === 'blue' ? 'orange' : ownSide === 'orange' ? 'blue' : '';
  const youCells = youPlayer ? (youPlayer.heat_cells ?? []) : fallbackCells;
  const youMax = youPlayer ? (num(youPlayer.max) || Math.max(0, ...youCells.map(c => num(c[2])))) : fallbackMax;
  const youEntry: PositioningEntry = {
    key: 'you',
    name: 'You',
    side: teamOf(youPlayer?.team) || ownSide,
    cells: youCells,
    max: youMax,
    thirds: cleanThirds(youPlayer?.thirds),
  };
  if (youOnly) {
    return {entries: [youEntry], youOnly: true, ownSide, oppSide};
  }
  const others = rawPlayers.filter(pl => !pl.own && teamOf(pl.team) !== '');
  const mates = ownSide ? others.filter(pl => teamOf(pl.team) === ownSide) : [];
  const opps = ownSide ? others.filter(pl => teamOf(pl.team) !== ownSide) : others;
  const playerEntries: PositioningEntry[] = [...mates, ...opps].map((pl, idx) => {
    const cells = pl.heat_cells ?? [];
    return {
      key: `player:${idx}`,
      name: str(pl.name).trim() || 'Player',
      side: teamOf(pl.team),
      cells,
      max: num(pl.max) || Math.max(0, ...cells.map(c => num(c[2]))),
      thirds: cleanThirds(pl.thirds),
    };
  });
  const orderedTeams = [rawTeams.find(t => t.id === 'own'), rawTeams.find(t => t.id === 'opp')].filter(
    (t): t is MvPositioningTeam => Boolean(t),
  );
  const teamEntries: PositioningEntry[] = orderedTeams.map((t, idx) => {
    const cells = t.heat_cells ?? [];
    return {
      key: `team:${t.id}`,
      name: str(t.name) || (t.id === 'own' ? 'Your team' : 'Opponents'),
      side: teamOf(t.team) || (t.id === 'own' ? ownSide : oppSide),
      cells,
      max: num(t.max) || Math.max(0, ...cells.map(c => num(c[2]))),
      thirds: cleanThirds(t.thirds),
      dividerBefore: idx === 0,
    };
  });
  const entries = [youEntry, ...playerEntries, ...teamEntries];
  return {entries, youOnly: entries.length <= 1, ownSide, oppSide};
}

export interface MvSpeed {
  title?: string | null;
  /** `diff_text` is the share's difference to the rank median ("−12"), `side` its side. */
  bars?: {key?: string; name: string; range: string; secs?: number; share?: number; pct: string; diff_text?: string | null; side?: string | null}[] | null;
  trends?: MvTrend[] | null;
}

/** The one stat table and its rows (matches.stat_table; bridge.ts holds the shape, the Home card reads it too). */
export type MvTableRow = StatTableRow;
export type MvTable = StatTable;

/** Api.match for a game that exists. */
export interface MvDetail {
  ok: boolean;
  game_id?: number;
  hero: MvHero;
  /** The match's stat highlights (matches.stat_highlights); null or absent: none drawn. */
  highlights?: unknown;
  /** The one stat table (matches.stat_table); null or absent: no table. */
  table?: MvTable | null;
  /** The rank choice the answer is against (matches._rank_block); null: no rank numbers (casual). */
  rank?: MatchRank | null;
  /** Your rank and MMR as the match started (rank_benchmarks.kickoff_rank); null: no valid record of the match. */
  kickoff?: MatchKickoff | null;
  /** The game's own sentences. */
  text?: Record<string, string | null> | null;
  flow?: MvFlow | null;
  scoreboard?: {teams?: {team?: string; name?: string; score?: number | null; players?: MvPlayer[]}[] | null; mvp?: string | null} | null;
  boost?: MvBoost | null;
  positioning?: MvPositioning | null;
  speed?: MvSpeed | null;
  /**
   * The stored frame detail (match flow, boost, positioning, speed; match_store.lookup): "ready", "pending"
   * (being rebuilt; the page asks again on the 5 s poll) or "unavailable". Absent on an older answer: ready.
   */
  detail_state?: 'ready' | 'pending' | 'unavailable' | (string & {}) | null;
  /** Why the detail is unavailable (matches.detail_reason); null otherwise. */
  detail_reason?: string | null;
}

/** The sentences the view takes from the engine (debrief.TEXT / debrief.EMPTY through the app controller (ui/src/shell/controller.ts)), {name} templates. */
export interface MatchViewText {
  no_replay: string;
}

/** Three tabs. The Boost tab's zero-boost spans joined Overview's match flow; Speed
 * joined Positioning on one tab ("Positioning and speed", id `positioning`). */
export type MatchTab = 'overview' | 'positioning' | 'stats';

/** A live-only match (no replay read) open in the match pane: its Matches list row, where it
 * sits, and the list keys ("g<id>" or "live-<guid>") of the matches beside it. */
export interface MvLive {
  row: MatchRow;
  /** The row's session or day label ("Wednesday 25 Nov"). */
  session?: string | null;
  newer?: string | null;
  older?: string | null;
}

/** The live-only words the engine sends (debrief.TEXT / debrief.EMPTY). */
export interface MvLiveText {
  no_goals: string;
  tag_for: string;
  tag_against: string;
}

/** The All stats tab's data (Api.match_stats), loaded by the controller when the tab opens. */
export interface MatchStatsState {
  /** The answer for the open game; null while it loads or after it failed. */
  data: MatchStats | null;
  loading: boolean;
  /** Set when the call failed. */
  error: string;
}

export interface MatchViewProps {
  /** The open game; null when none is. */
  id: number | null;
  /** The game's answer; null while the first one loads or after it failed. */
  detail: MvDetail | null;
  loading: boolean;
  /** Set when the call failed or the game was refused. */
  error: string;
  tab: string;
  text: MatchViewText;
  /** The All stats tab; absent on an older controller: the tab shows its loading state. */
  stats?: MatchStatsState | null;
  /** The open live-only match; set, the view draws it in place of `detail`. */
  live?: MvLive | null;
  liveText?: MvLiveText | null;
  /** Opens a list key ("g<id>" or "live-<guid>"): Newer and Older beside a live-only match. */
  onKey?(key: string): void;
  onTab(tab: MatchTab): void;
  /** Asks for the All stats data again after a failed load. */
  onStatsRetry?(): void;
  /** Newer, Older: opens another game on the same tab family. */
  onOpen(gameId: number): void;
  onRetry(): void;
  /** The rank clicked while its answer is on the way (the row's dot); null: the row follows `rank.used`. */
  rankPick?: string | null;
  /** A rank of the "Compare with" row is picked. */
  onRank?(band: string): void;
  /** Back to the Matches table. */
  onTable(): void;
}
