// The Progress page: the history of every match of one ranked playlist (backpost/progress.py), live or not. One surface
// in the app window: [data-ui-surface="progress"] inside #page-progress. The app controller (ui/src/shell/progress.ts)
// keeps the playlist, the range and the api.progress call and hands the answer over with
// window.backpostUi.update("progress", props); the surface never calls the bridge and never writes outside its host.
// Every string from data is React text. Numbers only: no advice text on this page.
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactElement,
  type ReactNode,
  type RefObject,
} from 'react';
import {flushSync} from 'react-dom';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {
  BandPosition,
  BandStat,
  ProgressReply,
  ProgressStatList,
  ProgressTrend,
  RankBand,
  ReplayDownloadState,
  StatInfo,
} from '../bridge';
import {VisualKey, type KeyItem} from '../parts/VisualKey';
import {Ledger, type LedgerCell, type LedgerColumn, type LedgerRow, type LedgerTone} from '../parts/Ledger';
import {TargetRankBar, targetColourStyle, targetRankKey, targetRankLabel} from '../parts/TargetRankBar';
import {CompareRow, baseBand, compareNote, pickedRank} from '../parts/CompareRow';
import {LOBBIES, isLobbies, progressMiddle, theProgressMiddle} from '../parts/lobbies';
import {statChange} from './change';
import {alignedMeans, fullIndex} from './progressThin';
import {mmrScale, rateScale, roundScale, roundSteps, trendScale, type Scale} from './progressScale';
import {
  axisWidth,
  END_INSET,
  labelWidth,
  lineChart,
  OVER_ROOM,
  SEASON_ROOM,
  sideOf,
  tickText,
  X_ROOM,
  yAxis,
  type Drawn,
} from './LineChart';
import {MovingCard} from './Moving';
import {Seg} from './Seg';
import {gameLabel, RANKED_PLAYLIST_ID} from '../gameLabel';
import {APP_NAME} from '../shell/words';
import {DASH, NBSP, dateShort, dateTime, num, signed, withUnit} from '../format';
import {useDelayedBusy, type BusyClock} from '../loading';
import {reducedMotion, tokenMs} from '../motion';
import './progress.css';

export interface ProgressProps {
  /** Undefined until the first answer; null when the call failed. */
  data: ProgressReply | null | undefined;
  /** The asked playlist ("1v1", "2v2", "3v3") and range (RANGES); the answer echoes them. */
  playlist: string;
  range: string;
  /** A call is in flight: the page keeps the last answer on screen until the new one lands. */
  busy: boolean;
  /** Changes with the account and the data folder that the answers come from. */
  source?: number;
  /** The answer for the picked playlist, range and rank was kept in cache (on screen with no wait). */
  kept?: boolean;
  onPlaylist(playlist: string): void;
  onRange(range: string): void;
  onRetry(): void;
  /** A failed switch put `view` back on the screen: the controller takes its choices back too. */
  onRevert?(view: DrawnView): void;
  /** The stat picker's list; undefined while asked, null when the call failed. */
  statList?: ProgressStatList | null;
  /** The picked stat key. */
  statKey?: string;
  /** The picked stat's trend; undefined until the first answer, null when the call failed. */
  trend?: ProgressTrend | null;
  trendBusy?: boolean;
  onStat?(key: string): void;
  onTrendRetry?(): void;
  /** The rank band picked for the selected playlist (null: the default, the own rank). */
  band?: string | null;
  /** The own rank's band the controller last knew for the selected playlist. */
  ownBand?: string | null;
  /** A band pick's page answer is on its way. */
  bandBusy?: boolean;
  /** A click on a rank of the compare row (null: the own rank, the default). */
  onBand?(band: string | null): void;
  /** Picks a whole target rank (persisted in config.yaml). */
  onTargetRank?(rank: string): void;
  /** Error message when saving the target rank failed. */
  targetError?: string | null;
  /** Replay download state (replays_status.replay_download): off, on, expired, or null before loaded. */
  replayDownload?: ReplayDownloadState | null;
  /** Click or Enter on a single-game point on the Stat trend chart opens that match. */
  onOpenMatch?(gameId: number): void;
}

/** Matches backpost/progress.py MIN_GAMES = 5. */
export const PROGRESS_MIN_GAMES = 5;

export function progressEmptyNote(
  playlist: string,
  replayDownload: ReplayDownloadState | null | undefined,
  need?: number | null,
  totalGames?: number | null,
): string {
  const label = playlistName(playlist);
  if ((totalGames ?? 0) > 0) {
    return `Play ${plural(need ?? 0, 'more match', 'more matches')} of ${label}.`;
  }
  const minGames = typeof need === 'number' && need > 0 ? need : PROGRESS_MIN_GAMES;
  const base = `Play ${minGames} matches of ${label} and your trends show here.`;
  return replayDownload === 'on' ? `${base} Matches played without ${APP_NAME} running count too.` : base;
}

/** Local typing for fields not yet in bridge.ts. */
interface StatListRow {
  key: string;
  label?: string;
  short?: string;
  info?: StatInfo;
  n?: number;
  last?: number | null;
  before?: number | null;
  change?: number | null;
  side?: 'toward' | 'away' | null;
  series?: number[];
  sort?: number | null;
}

type ProgressStatListExtra = ProgressStatList & {rows?: StatListRow[]};

type BandStatExtra = BandStat & {
  short?: string;
  gap?: number | null;
  gap_text?: string | null;
  ssl?: number | null;
  ssl_text?: string | null;
};

const playlistName = (playlist: string): string =>
  gameLabel({playlist_id: RANKED_PLAYLIST_ID[playlist] ?? null, mode: playlist}) || playlist;
const RANGES: [string, string][] = [
  ['last20', 'Last 20 matches'],
  ['30d', '30 days'],
  ['90d', '90 days'],
  ['all', 'All time'],
];
const PLAYLISTS: [string, string][] = [
  ['1v1', '1v1'],
  ['2v2', '2v2'],
  ['3v3', '3v3'],
];
const RANGE_WORDS: Record<string, string> = {
  last20: 'over the last 20 matches',
  '30d': 'in the last 30 days',
  '90d': 'in the last 90 days',
  all: 'all time',
};
const DEFAULT_RANGE = '90d';
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const str = (value: unknown): string => (typeof value === 'string' ? value : '');
const whole = (n: unknown): string => num(n, 0);
const plural = (n: number, one: string, many: string): string => `${whole(n)} ${n === 1 ? one : many}`;

/** The page's number formatter for MMR, games and the win rate. */
export function progressNumber(value: unknown, unit?: string | null): string {
  return unit === '%' ? withUnit(whole(value), '%') : whole(value);
}

const scaleOf = (info: StatInfo | undefined): number => (isNum(info?.scale) && info.scale > 0 ? info.scale : 1);

/** A stored stat value as shown: times the registry's scale, at its precision, with its unit. */
export function statText(value: unknown, info: StatInfo | undefined, mean = false): string {
  const n = isNum(value) ? value : NaN;
  return displayText(n * scaleOf(info), info, mean);
}

/** A value already in display units as statText prints it. */
export function displayText(value: unknown, info: StatInfo | undefined, mean = false): string {
  return withUnit(num(value, info?.precision, {mean}), str(info?.unit));
}

/** The digits after the decimal point of a shown number ("4.1%" -> 1, "418 /min" -> 0). */
const digitsOf = (text: string): number => /\.(\d+)/.exec(text)?.[1]?.length ?? 0;

/** Print a value and its band's two ends one digit finer when a value outside the band prints equal to an end. */
export function bandInfo(
  value: unknown,
  lo: unknown,
  hi: unknown,
  info: StatInfo | undefined,
  mean = false,
): StatInfo | undefined {
  if (!isNum(value) || !isNum(lo) || !isNum(hi)) {
    return info;
  }
  if (sideOf(value, {lo, hi}) === 'in') {
    return info;
  }
  const same = (i: StatInfo | undefined): boolean => {
    const v = displayText(value, i, mean);
    return v === displayText(lo, i, mean) || v === displayText(hi, i, mean);
  };
  if (!same(info)) {
    return info;
  }
  const d = digitsOf(displayText(value, info, mean));
  const base: StatInfo = info ?? {label: '', unit: '', scale: 1, precision: null, group: ''};
  for (let p = d + 1; p <= d + 3; p++) {
    const next = {...base, precision: p};
    if (!same(next) || p === d + 3) {
      return next;
    }
  }
  return info;
}

// ---- dates

function parseDay(text: unknown): Date | null {
  const m = /^(\d{4})-(\d\d)-(\d\d)$/.exec(str(text));
  return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : null;
}
const monthYear = (d: Date): string => `${MONTHS[d.getMonth()]} ${d.getFullYear()}`;
const day = (d: Date | number): string => dateShort(d);
const when = (t: Date | number): string => dateTime(t);

function span(first: unknown, last: unknown): string | null {
  const a = parseDay(first);
  const b = parseDay(last);
  if (!a || !b) {
    return null;
  }
  return a.getTime() === b.getTime() ? day(b) : `${day(a)} to ${day(b)}`;
}

function dateOf(value: unknown): Date | null {
  const d = isNum(value) ? new Date(value) : parseDay(value);
  return d && !Number.isNaN(d.getTime()) ? d : null;
}

function sinceWords(first: unknown): string | null {
  const d = dateOf(first);
  return d ? `since ${day(d)}` : null;
}

function ownWords(range: string, words: string, first: unknown): string {
  return (range === 'all' ? sinceWords(first) : null) ?? words;
}

// ---- charts

const CAPTION_PX = 13;
function useBox(ref: RefObject<HTMLDivElement | null>): {width: number; px: number} {
  const [box, setBox] = useState({width: 0, px: CAPTION_PX});
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) {
      return;
    }
    const measure = (): void => {
      const width = Math.floor(el.getBoundingClientRect().width);
      const px = parseFloat(getComputedStyle(el).getPropertyValue('--fs-caption')) || CAPTION_PX;
      setBox(b => (b.width === width && b.px === px ? b : {width, px}));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [ref]);
  return box;
}

/** The index of the point nearest to `px` along the x axis (the first one on a tie); -1 with no point. */
export function nearestPoint(xs: number[], px: number): number {
  let best = -1;
  for (let i = 0; i < xs.length; i++) {
    if (best < 0 || Math.abs((xs[i] as number) - px) < Math.abs((xs[best] as number) - px)) {
      best = i;
    }
  }
  return best;
}

const READ_GAP = 12;

function Plot({
  label,
  height,
  className,
  draw,
  onOpenMatch,
}: {
  label: string;
  height: number;
  className?: string;
  draw(width: number, px: number): Drawn;
  onOpenMatch?(gameId: number): void;
}): ReactElement {
  const box = useRef<HTMLDivElement>(null);
  const svg = useRef<SVGSVGElement>(null);
  const read = useRef<HTMLDivElement>(null);
  const pointerDown = useRef(false);
  const {width, px} = useBox(box);
  const [hoverAt, setHoverAt] = useState<number | null>(null);
  const [keyAt, setKeyAt] = useState<number | null>(null);
  const at = hoverAt ?? keyAt;
  const drawn = useMemo(() => (width > 0 ? draw(width, px) : null), [draw, width, px]);
  const points = drawn?.points ?? [];
  const xs = useMemo(() => points.map(p => p.x), [points]);
  const on = at !== null ? points[Math.min(at, points.length - 1)] : undefined;
  const clickable = typeof on?.gameId === 'number' && on.gameId > 0 && !!onOpenMatch;
  const floor = drawn?.floor ?? height;
  useLayoutEffect(() => {
    const el = read.current;
    if (!el || !on) {
      return;
    }
    const w = el.offsetWidth;
    const h = el.offsetHeight;
    let left = on.x + READ_GAP;
    if (left + w > width) {
      left = on.x - READ_GAP - w;
    }
    left = Math.max(0, Math.min(left, width - w));
    const top = on.y < floor / 2 ? Math.max(0, floor - h) : 0;
    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
  }, [on, width, floor]);
  const pointAt = (clientX: number): void => {
    const rect = svg.current?.getBoundingClientRect();
    if (!rect || points.length === 0) {
      return;
    }
    const i = nearestPoint(xs, clientX - rect.left);
    setHoverAt(i < 0 ? null : i);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const n = points.length;
    if ((event.key === 'Enter' || event.key === ' ') && clickable && on?.gameId != null) {
      event.preventDefault();
      onOpenMatch?.(on.gameId);
      return;
    }
    if (event.key === 'Escape') {
      setHoverAt(null);
      setKeyAt(null);
      return;
    }
    if (n === 0) {
      return;
    }
    const cur = keyAt ?? hoverAt;
    let target: number | undefined;
    if (event.key === 'Home') {
      target = 0;
    } else if (event.key === 'End') {
      target = n - 1;
    } else if (event.key === 'ArrowRight') {
      target = cur === null ? n - 1 : Math.min(n - 1, cur + 1);
    } else if (event.key === 'ArrowLeft') {
      target = cur === null ? n - 1 : Math.max(0, cur - 1);
    }
    if (target === undefined) {
      return;
    }
    event.preventDefault();
    setHoverAt(null);
    setKeyAt(target);
  };
  return (
    <div className={`pg-plot${className ? ` ${className}` : ''}`} ref={box}>
      <div
        className="pg-hit"
        data-clickable={clickable ? 'true' : undefined}
        tabIndex={points.length > 0 ? 0 : undefined}
        role="group"
        aria-label={
          onOpenMatch
            ? 'Chart points: the left and right arrows move from point to point, Enter opens the match'
            : 'Chart points: the left and right arrows move from point to point'
        }
        onPointerMove={event => pointAt(event.clientX)}
        onPointerDown={event => {
          pointerDown.current = true;
          pointAt(event.clientX);
        }}
        onPointerUp={() => {
          pointerDown.current = false;
        }}
        onClick={() => {
          if (clickable && on?.gameId != null) {
            onOpenMatch?.(on.gameId);
          }
        }}
        onPointerLeave={() => {
          pointerDown.current = false;
          setHoverAt(null);
        }}
        onFocus={() => {
          if (!pointerDown.current) {
            setKeyAt(cur => cur ?? (points.length > 0 ? points.length - 1 : null));
          }
        }}
        onBlur={() => {
          pointerDown.current = false;
          setHoverAt(null);
          setKeyAt(null);
        }}
        onKeyDown={onKeyDown}
      >
        <svg
          ref={svg}
          role="img"
          aria-label={label}
          width={width || undefined}
          height={height}
          viewBox={`0 0 ${width || 1} ${height}`}
        >
          {drawn ? drawn.marks : null}
          {on ? (
            <g className="pg-hover" aria-hidden="true">
              <line className="pg-guide" x1={on.x} y1={0} x2={on.x} y2={floor} />
              {on.bar ? (
                <rect
                  className="pg-bar-on"
                  x={on.bar.x}
                  y={on.bar.y}
                  width={on.bar.width}
                  height={on.bar.height}
                  rx={Math.min(2, on.bar.width / 2)}
                />
              ) : null}
              <circle className="pg-mark" cx={on.x} cy={on.y} r={5} />
            </g>
          ) : null}
        </svg>
        {on ? (
          <div className="pg-read" ref={read} role="status" data-i={points.indexOf(on)}>
            <span className="pg-read-v">{on.value}</span>
            {on.note ? <span className="pg-read-n">{on.note}</span> : null}
            <span className="pg-read-l">{on.label}</span>
            {clickable ? <span className="pg-read-go">Click opens this match</span> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

const gameOf = (i: number, n: number): string => `Match ${whole(i + 1)} of ${whole(n)}`;
const fullCount = (full: unknown, drawn: number): number => (isNum(full) && full >= drawn ? full : drawn);

const TREND_H = 112;
const STAT_H = 168;
const CHART_SIZES = {
  '--pg-chart': `${TREND_H + 22}px`,
  '--pg-trend-chart': `${STAT_H + 22}px`,
  '--pg-trend-gap': `${OVER_ROOM}px`,
} as CSSProperties;

function seasonLabels(current?: number | null, first?: number | null): [string, string] | null {
  if (!isNum(current)) return null;
  const previous = whole(current - 1);
  const prior = isNum(first) && first < current - 1
    ? `Seasons ${whole(first)}–${previous}`
    : `${first === null ? '≤ ' : ''}Season ${previous}`;
  return [prior, `Season ${whole(current)}`];
}

function RankChart({
  series,
  playlist,
  boundary,
}: {
  series: [number, number][];
  playlist: string;
  boundary: {at: number; labels: [string, string] | null} | null;
}): ReactElement {
  const labels = boundary?.labels;
  const label = `${playlist} MMR readings: ${series.map(p => whole(p[1])).join(', ')}.`;
  const scale = mmrScale(series.map(p => p[1]));
  return (
    <Plot
      label={labels ? `${labels[0]} to ${labels[1]}. ${label}` : label}
      height={TREND_H + X_ROOM + (labels ? SEASON_ROOM : 0)}
      draw={(width, px) =>
        lineChart(
          {
            values: series.map(p => p[1]),
            times: series.map(p => p[0]),
            scale,
            height: TREND_H,
            axis: v => whole(v),
            breakAt: boundary?.at,
            seasonLabels: labels,
            point: i => ({value: withUnit(whole(series[i]?.[1]), 'MMR'), label: when(series[i]?.[0] ?? 0)}),
          },
          width,
          px,
        )
      }
    />
  );
}

const bandsOf = (trend: ProgressTrend): RankBand[] =>
  (trend.bands ?? []).filter(b => b && isNum(b.lo) && isNum(b.hi) && b.lo <= b.hi);

/** The Stat trend's y scale: the round scale of the rolling mean line and of the picked rank's band (the first band),
 * near the line or far from it, so the band and its gutter always show; the axis grows only to the band's round tick. */
function trendScaleOf(trend: ProgressTrend): Scale {
  const scale = scaleOf(trend.info);
  const rolling = (trend.rolling ?? []).filter(p => Array.isArray(p) && isNum(p[0]) && isNum(p[1])).map(p => p[1] * scale);
  const band = bandsOf(trend)[0];
  return trendScale(rolling.length && band ? [...rolling, band.lo, band.hi] : rolling, trend.info?.unit === '%');
}

const statTick = (ticks: number[], unit?: string): ((v: number) => string) => {
  const fmt = tickText(ticks, (v, d) => num(v, d));
  const allWhole = ticks.every(t => Number.isInteger(t));
  return v => {
    const raw = allWhole ? num(v, 0) : fmt(v).replace(/\.0$/, '');
    return unit ? withUnit(raw, unit) : raw;
  };
};

/** 2-line gutter [rankName, rangeText]; under Your lobbies, whose band is the one line of the average, [name, value]. */
function gutterOf(b: RankBand, info: StatInfo | undefined, recent?: unknown): string[] {
  const rank = str(b.rank) || str(b.label).replace(/ middle half$/, '');
  const shown = bandInfo(isNum(recent) ? recent * scaleOf(info) : null, b.lo, b.hi, info, true);
  if (isLobbies(rank)) {
    return [rank, displayText(b.lo, shown, true)];
  }
  return [rank, `${displayText(b.lo, {...shown, unit: ''} as StatInfo, true)} to ${displayText(b.hi, shown, true)}`];
}

function StatChart({
  trend,
  label,
  onOpenMatch,
}: {
  trend: ProgressTrend;
  label: string;
  onOpenMatch?(gameId: number): void;
}): ReactElement {
  const info = trend.info;
  const scale = scaleOf(info);
  const points = (trend.points ?? []).filter(p => Array.isArray(p) && isNum(p[0]) && isNum(p[1]));
  const rolling = (trend.rolling ?? []).filter(p => Array.isArray(p) && isNum(p[0]) && isNum(p[1]));
  const now = rolling[rolling.length - 1];
  const sc = trendScaleOf(trend);
  const band = bandsOf(trend)[0] ?? null;
  // the scale holds the band whenever the line has a value (trendScaleOf); with no mean line it is not drawn
  const drawn = band !== null && rolling.length > 0;
  const gutter = band ? gutterOf(band, info, trend.recent) : null;
  const latestInfo = band && now ? bandInfo(now[1] * scale, band.lo, band.hi, info, true) : info;
  const latestLabel = now ? statText(now[1], latestInfo, true) : null;
  const full = fullCount(trend.n, points.length);
  const index = fullIndex(points.length, full, trend.keep);
  // The mean of a drawn point runs over the last 10 games of all time, or over fewer near the first game
  const earlier = fullCount(trend.total, full) - full;
  const meanName = (game: number): string => `${Math.min(10, earlier + game)}-match average`;
  const words = `${label} per match, ${trend.playlist}: ${plural(full, 'match', 'matches')}; rolling ${meanName(full)} now ${
    latestLabel ?? DASH
  }${band && gutter ? `; ${gutter[0]} ${gutter[1]}${drawn ? '' : ', off the scale'}` : ''}.`;
  const means = alignedMeans(points.length, rolling);
  const values = means.map(m => (m === null ? null : m * scale));
  return (
    <Plot
      label={words}
      height={STAT_H + X_ROOM}
      className="pg-trend-plot"
      onOpenMatch={onOpenMatch}
      draw={(width, px) =>
        lineChart(
          {
            values,
            times: points.map(p => p[0]),
            scale: sc,
            height: STAT_H,
            axis: statTick(sc.ticks, str(info?.unit)),
            band: band ? {lo: band.lo, hi: band.hi} : null,
            strip: drawn,
            gutter,
            better: trend.better,
            tone: true,
            latestLabel,
            point: i => {
              const p = points[i] as [number, number, boolean | null, (number | null)?];
              const mean = means[i];
              const gid = typeof p[3] === 'number' && p[3] > 0 ? p[3] : null;
              return {
                value: statText(p[1], info, true),
                note: isNum(mean) ? `${meanName((index[i] ?? i) + 1)} ${statText(mean, info, true)}` : undefined,
                label: `${gameOf(index[i] ?? i, full)}, ${when(p[0])}`,
                at: p[1] * scale,
                gameId: gid,
              };
            },
          },
          width,
          px,
        )
      }
    />
  );
}

function ActivityChart({buckets, unit}: {buckets: {start: string; games: number}[]; unit: string}): ReactElement {
  const word = unit === 'month' ? 'month' : unit === 'week' ? 'week' : 'day';
  const fmt = (start: string): string => {
    const d = parseDay(start);
    return !d ? '' : unit === 'month' ? monthYear(d) : day(d);
  };
  const label = `Matches per ${word}: ${buckets.map(b => `${fmt(b.start)} ${whole(b.games)}`).join(', ')}.`;
  const most = Math.max(1, ...buckets.map(b => b.games));
  const scale = roundScale([0, most], roundSteps(most).filter(s => Number.isInteger(s)), {floor: 0});
  return (
    <Plot
      label={label}
      height={TREND_H + X_ROOM}
      draw={(width, px) => {
        const n = buckets.length;
        const pad = 6;
        const left = axisWidth(scale.ticks, whole, px);
        const slot = (width - left) / Math.max(n, 1);
        const bar = Math.max(1.5, Math.min(24, slot - Math.max(1, slot * 0.25)));
        const first = buckets[0];
        const last = buckets[n - 1];
        const y = (v: number): number => TREND_H - pad - ((v - scale.lo) / (scale.hi - scale.lo || 1)) * (TREND_H - 2 * pad);
        const tall = (games: number): number => y(0) - y(games);
        const bx = (i: number): number => left + slot * i + (slot - bar) / 2;
        return {
          points: buckets.map((b, i) => {
            const d = parseDay(b.start);
            const name = !d ? '' : unit === 'week' ? `Week of ${day(d)}` : unit === 'month' ? monthYear(d) : day(d);
            return {
              x: left + slot * i + slot / 2,
              y: y(b.games),
              value: plural(b.games, 'match', 'matches'),
              label: name,
              bar: b.games > 0 ? {x: bx(i), y: y(b.games), width: bar, height: tall(b.games)} : undefined,
            };
          }),
          floor: TREND_H,
          marks: (
            <>
              {yAxis(scale.ticks, y, left, width, px, whole)}
              {buckets.map((b, i) =>
                b.games > 0 ? (
                  <rect key={i} className="pg-bar" x={bx(i)} y={y(b.games)} width={bar} height={tall(b.games)} rx={Math.min(2, bar / 2)} />
                ) : null,
              )}
              {first ? (
                <text className="pg-t pg-x" x={left} y={TREND_H + 18} textAnchor="start">
                  {fmt(first.start)}
                </text>
              ) : null}
              {last && first && n > 1 && width - left > labelWidth(fmt(first.start).length + fmt(last.start).length, px) + 16 ? (
                <text className="pg-t pg-x" x={width - END_INSET} y={TREND_H + 18} textAnchor="end">
                  {fmt(last.start)}
                </text>
              ) : null}
            </>
          ),
        };
      }}
    />
  );
}

// ---- top cards (Rank, Win rate, Games)

interface TileProps {
  id: string;
  title: string;
  aside?: ReactNode;
  className?: string;
  children: ReactNode;
}

function Tile({id, title, aside, className, children}: TileProps): ReactElement {
  return (
    <Card className={`pg-card${className ? ` ${className}` : ''}`} id={id} padding={5} elevation="none">
      <div className="pg-top">
        <h3 className="pg-h3">{title}</h3>
        {aside ? <span className="pg-aside">{aside}</span> : null}
      </div>
      {children}
    </Card>
  );
}

function NoData({title, note}: {title: string; note: string}): ReactElement {
  return (
    <div className="pg-none">
      <p className="pg-none-h">{title}</p>
      <p className="pg-none-note">{note}</p>
    </div>
  );
}

function TopKey({id, label, items}: {id: string; label: string; items: KeyItem[]}): ReactElement {
  return <VisualKey id={id} label={label} items={items} className="pg-top-key" />;
}

function RankShare({data}: {data: ProgressReply}): ReactElement | null {
  const top = data.rank?.top;
  const text = str(top?.text);
  if (!top || !text) {
    return null;
  }
  const words = `Top ${top.floor ? '< ' : ''}${text}%`;
  const season = isNum(top.season) ? `the season ${whole(top.season)} rank table` : 'the rank table';
  const name = `${words} of ${playlistName(data.playlist)} players, by ${season}`;
  return (
    <span className="pg-share" id="pg-rank-share" title={name}>
      {words}
    </span>
  );
}

function tone(delta: number | null): 'ok' | 'warn' | 'same' {
  if (!isNum(delta) || delta === 0) {
    return 'same';
  }
  return delta > 0 ? 'ok' : 'warn';
}

function RankCard({data, words: rangeWords, range}: {data: ProgressReply; words: string; range: string}): ReactElement {
  const rank = data.rank;
  const series = (rank?.series ?? []).filter(p => Array.isArray(p) && isNum(p[0]) && isNum(p[1]));
  const value = rank?.value;
  if (!rank || !isNum(value)) {
    return (
      <Tile id="pg-rank" title="Rank">
        <p className="pg-none-note">Rank not read yet</p>
      </Tile>
    );
  }
  const words = ownWords(range, rangeWords, series[0]?.[0]);
  const delta = rank.delta;
  const since = parseDay(rank.since);
  const period = since ? `since ${day(since)}` : words;
  const seasonStart = isNum(rank.season_start) ? rank.season_start : null;
  const split = seasonStart === null ? -1 : series.findIndex(p => p[0] >= seasonStart);
  const boundary = seasonStart !== null && split !== 0 && series.length > 1
    ? {at: split < 0 ? series.length : split, labels: seasonLabels(rank.season, rank.first_season)}
    : null;
  const key: KeyItem[] = [
    {mark: 'line', tone: 'muted', text: boundary ? 'MMR' : 'MMR per reading'},
    {mark: 'dot', text: 'Latest'},
  ];
  const subText = isNum(delta)
    ? period
    : seasonStart !== null
      ? rank.readings === 1
        ? `One reading ${series.length === 1 ? words : period}`
        : `No reading since ${day(seasonStart)}`
      : series.length === 1
        ? `One reading ${words}`
        : `No reading ${words}`;
  const aside =
    str(rank.label) || str(rank.top?.text) ? (
      <>
        <span>{str(rank.label)}</span>
        <RankShare data={data} />
      </>
    ) : null;
  return (
    <Tile id="pg-rank" title="Rank" aside={aside}>
      <p className="pg-hero">
        {whole(value)}
        <span className="pg-unit">{`${NBSP}MMR`}</span>
      </p>
      <p className="pg-sub">
        {isNum(delta) ? (
          <span className={`pg-${tone(delta)}`}>{delta === 0 ? 'No change' : withUnit(signed(delta, 0), 'MMR')}</span>
        ) : null}
        <span>{subText}</span>
      </p>
      {series.length > 1 ? (
        <>
          <TopKey id="pg-rank-key" label="Key: Rank" items={key} />
          <RankChart series={series} playlist={data.playlist} boundary={boundary} />
        </>
      ) : (
        <p className="pg-gap">The line starts with the next reading.</p>
      )}
    </Tile>
  );
}

function RecordCard({data, words: rangeWords, range}: {data: ProgressReply; words: string; range: string}): ReactElement {
  const record = data.record;
  const rate = record?.rate;
  const rolling = (record?.rolling ?? []).filter(isNum);
  if (!record || !isNum(rate)) {
    return (
      <Tile id="pg-record" title="Win rate">
        <NoData title="No wins or losses yet" note="Win rate shows after your first result." />
      </Tile>
    );
  }
  const window = isNum(record.window) && record.window > 0 ? record.window : 20;
  const times = (record.rolling_at ?? []).filter(isNum);
  const full = fullCount(record.rolling_n, rolling.length);
  const index = fullIndex(rolling.length, full, record.rolling_keep);
  const games = isNum(data.games) && data.games >= full ? data.games : full;
  const gameAt = (i: number): string => gameOf((index[i] ?? i) + games - full, games);
  const scale = rateScale(rolling);
  return (
    <Tile id="pg-record" title="Win rate">
      <p className="pg-hero">{progressNumber(rate, '%')}</p>
      <p className="pg-sub">
        <span className={isNum(record.wins) && record.wins > 0 ? 'pg-ok' : 'pg-zero'}>{whole(record.wins)}W</span>
        <span className={isNum(record.losses) && record.losses > 0 ? 'pg-warn' : 'pg-zero'}>{whole(record.losses)}L</span>
        <span>{ownWords(range, rangeWords, data.first)}</span>
      </p>
      {rolling.length === 0 ? (
        <p className="pg-gap">The line starts at match {whole(window)}.</p>
      ) : (
        <>
          <TopKey
            id="pg-record-key"
            label="Key: Win rate"
            items={[
              {mark: 'line', tone: 'muted', text: `Last ${whole(window)} matches`},
              {mark: 'dot', text: 'Latest'},
            ]}
          />
          <Plot
            label={`Win rate over the last ${whole(window)} matches at each match, ${data.playlist}: now ${progressNumber(
              rolling[rolling.length - 1],
              '%',
            )}.`}
            height={TREND_H + X_ROOM}
            draw={(width, px) =>
              lineChart(
                {
                  values: rolling,
                  times: times.length === rolling.length ? times : undefined,
                  scale,
                  height: TREND_H,
                  axis: v => progressNumber(v, '%'),
                  point: i => ({
                    value: progressNumber(rolling[i], '%'),
                    label: times.length === rolling.length ? `${gameAt(i)}, ${when(times[i] as number)}` : gameAt(i),
                  }),
                },
                width,
                px,
              )
            }
          />
        </>
      )}
    </Tile>
  );
}

function ActivityCard({data}: {data: ProgressReply}): ReactElement {
  const games = data.games ?? 0;
  const activity = data.activity;
  const buckets = (activity?.buckets ?? []).filter(b => b && isNum(b.games));
  const unit = str(activity?.unit) || 'day';
  const sessions = data.sessions ?? 0;
  const live = games - (data.with_replay ?? games);
  const word = unit === 'month' ? 'month' : unit === 'week' ? 'week' : 'day';
  return (
    <Tile id="pg-activity" title="Matches">
      <p className="pg-hero">{whole(games)}</p>
      <p className="pg-sub">
        <span>{plural(sessions, 'session', 'sessions')}</span>
        {live > 0 ? <span>{whole(live)} without a replay</span> : null}
      </p>
      <TopKey id="pg-activity-key" label="Key: Matches" items={[{mark: 'bar', tone: 'muted', text: `Matches per ${word}`}]} />
      <ActivityChart buckets={buckets} unit={unit} />
    </Tile>
  );
}

// ---- Find a stat (flat list, sorted by largest relative change)

export interface PickerRow {
  key: string;
  short: string;
  label: string;
  info?: StatInfo;
  last: number | null;
  before: number | null;
  change: number | null;
  side: 'toward' | 'away' | null;
  series: number[];
  sortKey: number;
}

function buildPickerRows(list: ProgressStatList): PickerRow[] {
  const extra = list as ProgressStatListExtra;
  const stats = list.stats ?? {};
  const raw: StatListRow[] =
    Array.isArray(extra.rows) && extra.rows.length > 0
      ? extra.rows
      : Object.keys(stats).map(key => ({
          key,
          label: stats[key]?.label,
          short: stats[key]?.short,
          info: stats[key],
          n: stats[key]?.n,
        }));
  return raw
    .filter(r => r && r.key)
    .map((r, idx) => {
      const info = r.info ?? stats[r.key];
      const full = str(r.label) || str(info?.label) || r.key;
      const short = str(r.short) || str(info?.short) || full;
      const last = isNum(r.last) ? r.last : null;
      const before = isNum(r.before) ? r.before : null;
      const change = isNum(r.change) ? r.change : null;
      const side = r.side === 'toward' || r.side === 'away' ? r.side : null;
      const series = Array.isArray(r.series) ? r.series.filter(isNum) : [];
      let sortKey = -1;
      if (isNum(r.sort)) {
        sortKey = Math.abs(r.sort);
      } else if (change !== null) {
        const denom = before !== null && Math.abs(before) > 1e-6 ? Math.abs(before) : 1;
        sortKey = Math.abs(change) / denom;
      }
      return {key: r.key, short, label: full, info, last, before, change, side, series, sortKey, idx};
    })
    .sort((a, b) => (b.sortKey !== a.sortKey ? b.sortKey - a.sortKey : a.idx - b.idx))
    .map(({idx: _idx, ...row}) => row);
}

export function pickRows(list: ProgressStatList, q: string): PickerRow[] {
  const all = buildPickerRows(list);
  const query = q.trim().toLowerCase();
  if (!query) {
    return all;
  }
  return all.filter(r => `${r.short}\n${r.label}\n${r.key}`.toLowerCase().includes(query));
}

const optId = (key: string): string => `pg-opt-${key.replace(/\./g, '-')}`;

function MiniSpark({series}: {series: number[]}): ReactElement {
  if (series.length < 2) {
    return <span className="pg-opt-spark" aria-hidden="true" />;
  }
  const w = 64;
  const h = 20;
  const pad = 2;
  const lo = Math.min(...series);
  const hi = Math.max(...series);
  const span = hi - lo || 1;
  const pts = series
    .map((v, i) => {
      const x = pad + (i * (w - 2 * pad)) / (series.length - 1);
      const y = h - pad - ((v - lo) / span) * (h - 2 * pad);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(' ');
  return (
    <svg className="pg-opt-spark" width={w} height={h} viewBox={`0 0 ${w} ${h}`} aria-hidden="true" focusable="false">
      <polyline points={pts} />
    </svg>
  );
}

function StatPicker({
  list,
  quick,
  value,
  onPick,
}: {
  list: ProgressStatList;
  quick: string[];
  value: string;
  onPick(key: string): void;
}): ReactElement {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState('');
  const [lit, setLit] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const pop = useRef<HTMLDivElement>(null);
  const rows = useMemo(() => pickRows(list, q), [list, q]);
  const flat = useMemo(() => rows.map(r => r.key), [rows]);
  const on =
    lit !== null && flat.includes(lit)
      ? lit
      : q.trim()
        ? (flat[0] ?? null)
        : flat.includes(value)
          ? value
          : (flat[0] ?? null);

  const pickedRow = useMemo(() => buildPickerRows(list).find(r => r.key === value) ?? null, [list, value]);
  const outsideQuick = Boolean(value && !quick.includes(value));
  const inputValue = open ? q : outsideQuick ? (pickedRow?.short ?? value) : '';

  // The card clips what crosses its edge (the Card's overflow: clip), so the list ends at the card's inner
  // bottom edge, shows whole rows and scrolls; it is measured again when the window changes size.
  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    const fit = (): void => {
      const el = pop.current;
      const card = box.current?.closest<HTMLElement>('.pg-card');
      if (!el || !card) {
        return;
      }
      const bottom = card.getBoundingClientRect().bottom - parseFloat(getComputedStyle(card).paddingBottom || '0');
      const room = Math.floor(bottom - el.getBoundingClientRect().top);
      const opts = [...el.querySelectorAll<HTMLElement>('.pg-opt')];
      if (!opts.length) {
        return;
      }
      // whole rows only: the head, the rows as drawn (a long name takes two lines) and the two border lines; one row
      // at least, so the list never crosses the card's edge (the shortest card, the "No <stat> in <range>" text,
      // holds three)
      const fixed = (el.querySelector<HTMLElement>('.pg-find-head')?.offsetHeight ?? 0) + 2;
      let total = 0;
      for (const opt of opts) {
        if (total > 0 && fixed + total + opt.offsetHeight > room) {
          break;
        }
        total += opt.offsetHeight;
      }
      el.style.maxHeight = `${fixed + total}px`;
    };
    fit();
    window.addEventListener('resize', fit);
    return () => window.removeEventListener('resize', fit);
  }, [open, rows]);

  useLayoutEffect(() => {
    if (open && on) {
      document.getElementById(optId(on))?.scrollIntoView({block: 'nearest'});
    }
  }, [open, on]);

  const close = (): void => {
    setOpen(false);
    setQ('');
    setLit(null);
  };
  const pick = (key: string): void => {
    close();
    onPick(key);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!open) {
        setOpen(true);
        return;
      }
      const i = on ? flat.indexOf(on) : -1;
      const next = event.key === 'ArrowDown' ? Math.min(flat.length - 1, i + 1) : Math.max(0, i - 1);
      setLit(flat[next] ?? null);
    } else if (event.key === 'Enter') {
      if (open && on) {
        event.preventDefault();
        pick(on);
      }
    } else if (event.key === 'Escape') {
      if (open || q) {
        event.preventDefault();
        close();
      }
    } else if (event.key === 'Tab') {
      close();
    }
  };
  return (
    <div
      className="pg-find"
      id="pg-find"
      ref={box}
      onBlur={event => {
        if (!box.current?.contains(event.relatedTarget as Node | null)) {
          close();
        }
      }}
    >
      <label className="pg-search">
        <svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">
          <path d="M7 2a5 5 0 1 0 3.1 8.9l3.5 3.5 1.1-1.1-3.5-3.5A5 5 0 0 0 7 2Zm0 1.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7Z" />
        </svg>
        <input
          ref={field}
          type="text"
          id="pg-find-q"
          role="combobox"
          placeholder="Find a stat"
          aria-label="Find a stat"
          aria-expanded={open}
          aria-controls="pg-find-list"
          aria-autocomplete="list"
          aria-activedescendant={open && on ? optId(on) : undefined}
          autoComplete="off"
          spellCheck={false}
          value={inputValue}
          onChange={event => {
            setQ(event.target.value);
            setLit(null);
            setOpen(true);
          }}
          onClick={() => {
            if (!open) {
              setQ('');
              setOpen(true);
            }
          }}
          onKeyDown={onKeyDown}
        />
      </label>
      {open ? (
        <div className="pg-find-pop" ref={pop}>
          {rows.length > 0 ? (
            <div className="pg-find-head" id="pg-find-head">
              <span>Stat</span>
              <span>Mean</span>
              <span>Last 20</span>
              <span>Change</span>
            </div>
          ) : null}
          <div className="pg-find-list" id="pg-find-list" role="listbox" aria-label="Stats">
            {rows.length === 0 ? <p className="pg-find-none">No stat fits the search.</p> : null}
            {rows.map(r => {
              const meanText = r.last !== null ? statText(r.last, r.info, true) : DASH;
              const chg = r.change !== null ? statChange(meanText, statText(r.before, r.info, true), r.info?.unit) : null;
              const chgText = r.change === null ? DASH : (chg ?? 'same');
              const chgClass =
                r.change === null || chg === null
                  ? 'pg-same'
                  : r.side === 'toward'
                    ? 'pg-better'
                    : r.side === 'away'
                      ? 'pg-worse'
                      : 'pg-plain';
              return (
                <div
                  className={`pg-opt${r.key === on ? ' pg-lit' : ''}`}
                  role="option"
                  id={optId(r.key)}
                  data-stat={r.key}
                  aria-selected={r.key === value}
                  aria-label={r.short !== r.label ? `${r.label} ${meanText} ${chgText}`.trim() : undefined}
                  key={r.key}
                  onMouseDown={event => event.preventDefault()}
                  onMouseMove={() => setLit(r.key)}
                  onClick={() => pick(r.key)}
                >
                  <span className="pg-opt-l" title={r.short !== r.label ? r.label : undefined}>
                    {r.short}
                  </span>
                  <span className="pg-opt-val">{meanText}</span>
                  <MiniSpark series={r.series} />
                  <span className={`pg-opt-chg ${chgClass}`}>{chgText}</span>
                </div>
              );
            })}
          </div>
        </div>
      ) : null}
    </div>
  );
}

// ---- Stat trend card

const TREND_LOADING = 'Loading the stat list';

function TrendLoading({label, shown, list}: {label: string; shown: boolean; list: boolean}): ReactElement {
  return (
    <div
      className={`pg-skel${list ? ' pg-skel-list' : ''}`}
      role="status"
      aria-busy="true"
      aria-label={label}
      id="pg-trend-loading"
    >
      {shown ? (
        <>
          {list ? <span className="backpost-skeleton pg-skel-chips" /> : null}
          <span className="backpost-skeleton pg-skel-line" />
          <span className="backpost-skeleton pg-skel-plot" />
        </>
      ) : null}
    </div>
  );
}

interface DrawnTrend {
  id: string;
  answer: ProgressTrend;
  fade?: boolean;
}
const GHOST_MS = 400;
const motion = (): boolean => !reducedMotion();

function TrendCard(
  props: ProgressProps & {words: string; range: string; isSwitch?: boolean; lateTrendHold?: boolean},
): ReactElement {
  const {statList, statKey = '', trend, trendBusy, words, isSwitch = false, lateTrendHold = false} = props;
  const stats = statList?.stats ?? {};
  const info: StatInfo | undefined = stats[statKey];
  const full = str(info?.label) || statKey;
  const short = str(info?.short) || full;
  // Five buttons from statList.default, in order; no sixth button when a stat is picked from Find a stat
  const quick = (statList?.default ?? []).filter(k => stats[k]);
  const answer = !lateTrendHold && trend && trend.key === statKey ? trend : null;
  const idOf = (t: ProgressTrend): string => `${t.key}|${t.playlist}|${t.range}|${str(t.band)}`;
  const answerId = answer ? idOf(answer) : '';
  const [view, setView] = useState<DrawnTrend | null>(() => (answer ? {id: answerId, answer, fade: !isSwitch} : null));
  const [ghost, setGhost] = useState<DrawnTrend | null>(null);

  useEffect(() => {
    if (!ghost) {
      return;
    }
    const done = setTimeout(() => setGhost(null), GHOST_MS);
    return () => clearTimeout(done);
  }, [ghost]);

  const pick = (key: string): void => {
    props.onStat?.(key);
  };

  // Never blank: while a late trend is in flight, keep holding the previous drawn trend (view?.answer)
  const shown = answer ?? view?.answer ?? null;
  const waiting =
    statList === undefined || (statList !== null && trend !== null && Object.keys(stats).length > 0 && !shown);
  const delayedBoxes = useDelayedBusy(waiting);

  const shownInfo = shown?.info ?? info;
  const shownFull = str(shownInfo?.label) || shown?.key || full;
  const shownShort = str(shownInfo?.short) || shownFull || 'Stat trend';

  if (statList === undefined && !shown) {
    return (
      <Card className="pg-card pg-wide pg-trend" id="pg-trend" padding={5} elevation="none">
        <div className="pg-trend-head">
          <h2 className="pg-h2">Stat trend</h2>
        </div>
        <TrendLoading label={TREND_LOADING} shown={delayedBoxes} list />
      </Card>
    );
  }
  if (!lateTrendHold && (statList === null || trend === null)) {
    return (
      <Card className="pg-card pg-wide pg-trend" id="pg-trend" padding={5} elevation="none">
        <div className="pg-trend-head">
          <h2 className="pg-h2">{short || 'Stat trend'}</h2>
        </div>
        <div className="pg-trend-err" role="alert" id="pg-trend-error">
          <p className="pg-none-h">{statList === null ? "The stat list didn't load." : `${full} didn't load.`}</p>
          <Button
            id="pg-trend-retry"
            variant="secondary"
            label="Try again"
            isDisabled={trendBusy}
            onClick={() => props.onTrendRetry?.()}
          />
        </div>
      </Card>
    );
  }
  if (!lateTrendHold && Object.keys(stats).length === 0) {
    return (
      <Card className="pg-card pg-wide pg-trend" id="pg-trend" padding={5} elevation="none">
        <div className="pg-trend-head">
          <h2 className="pg-h2">Stat trend</h2>
        </div>
        <NoData title="No stats yet" note="Stats come when a replay is read." />
      </Card>
    );
  }

  const shownId = shown ? idOf(shown) : '';
  if (shown && shownId !== view?.id) {
    setGhost(view && motion() ? view : null);
    setView({id: shownId, answer: shown, fade: true});
  } else if (shown && view && view.answer !== shown) {
    setView({id: shownId, answer: shown, fade: false});
  }

  const tools = (
    <div className="pg-trend-tools">
      <div className="pg-pick" role="group" aria-label="Stat">
        {quick.map(k => {
          const kFull = str(stats[k]?.label) || k;
          const kShort = str(stats[k]?.short) || kFull;
          return (
            <button
              type="button"
              className="backpost-plain pg-chip"
              data-stat={k}
              aria-pressed={k === statKey}
              title={kShort !== kFull ? kFull : undefined}
              key={k}
              onClick={() => pick(k)}
            >
              {kShort}
            </button>
          );
        })}
      </div>
      {statList ? <StatPicker list={statList} quick={quick} value={statKey} onPick={pick} /> : null}
    </div>
  );

  const bodyOf = (a: ProgressTrend, isGhost: boolean): ReactNode => {
    const aLabel = str((stats[a.key] ?? a.info)?.label) || a.key;
    const points = (a.points ?? []).filter(p => Array.isArray(p) && isNum(p[1]));
    const id = (name: string): string | undefined => (isGhost ? undefined : name);
    if (points.length === 0) {
      return (
        <div className="pg-none" id={id('pg-trend-none')}>
          <p className="pg-none-h">
            No {aLabel} {words}
          </p>
          <p className="pg-none-note">
            {a.total > 0
              ? `All time holds ${plural(a.total, 'match', 'matches')} with it.`
              : `No ${playlistName(props.playlist)} replay holds it.`}
          </p>
          {a.total > 0 && props.range !== 'all' && !isGhost ? (
            <Button
              id="pg-trend-all"
              variant="secondary"
              label="Set the page to All time"
              isDisabled={props.busy}
              onClick={() => props.onRange('all')}
            />
          ) : null}
        </div>
      );
    }
    const first = bandsOf(a)[0];
    const scale = scaleOf(a.info);
    const recentInfo = first && isNum(a.recent) ? bandInfo(a.recent * scale, first.lo, first.hi, a.info, true) : a.info;
    const recentText = statText(a.recent, recentInfo, true);
    const nGames = Math.min(10, points.length);
    return (
      <>
        <p className="pg-trend-sub">
          <span className="pg-trend-val" id={id('pg-trend-value')}>
            {recentText}
          </span>
          {`, average of your last ${plural(nGames, 'match', 'matches')}.`}
        </p>
        <StatChart trend={a} label={aLabel} onOpenMatch={isGhost ? undefined : props.onOpenMatch} />
      </>
    );
  };

  const fadeClass = view?.fade === false ? '' : ' pg-trend-in';
  const body: ReactNode = shown ? (
    <div className={`pg-trend-layer${fadeClass}`} key={shownId}>
      {bodyOf(shown, false)}
    </div>
  ) : (
    <TrendLoading label={`Loading ${full}`} shown={delayedBoxes} list={false} />
  );
  // Busy on a stat click, and while a late trend holds the line of the choice before: that line is not the new choice's
  const bodyBusy = !!shown && (lateTrendHold || (!isSwitch && (trendBusy || shown !== answer)));
  return (
    <Card className="pg-card pg-wide pg-trend" id="pg-trend" padding={5} elevation="none">
      <div className="pg-trend-head">
        <h2 className="pg-h2" aria-label={shownShort !== shownFull ? shownFull : undefined} title={shownShort !== shownFull ? shownFull : undefined}>
          {shownShort}
        </h2>
        {tools}
      </div>
      <div className="pg-trend-body" aria-busy={bodyBusy ? true : undefined} data-stat={statKey}>
        {body}
        {ghost && shown && ghost.id !== shownId ? (
          <div
            className="pg-trend-layer pg-trend-out"
            key={`ghost-${ghost.id}`}
            aria-hidden="true"
            inert
            onAnimationEnd={() => setGhost(null)}
          >
            {bodyOf(ghost.answer, true)}
          </div>
        ) : null}
      </div>
    </Card>
  );
}

// ---- The "Comparison to peers" ledger card (#pg-band)

function fillWord(template: string | undefined, values: Record<string, string>): string {
  return str(template).replace(/\{(\w+)\}/g, (_, k: string) => values[k] ?? '');
}

function gapTone(s: BandStatExtra): LedgerTone {
  const txt = str(s.gap_text).trim();
  if (txt === '0' || txt.toLowerCase() === 'same' || s.gap === 0) {
    return 'same';
  }
  if (s.side === 'better') {
    return 'toward';
  }
  if (s.side === 'worse') {
    return 'away';
  }
  return 'none';
}

function BandLedgerCard({
  b,
  bandKey,
  onTargetRank,
  targetError,
}: {
  b: BandPosition;
  bandKey: string;
  onTargetRank?(rank: string): void;
  targetError?: string | null;
}): ReactElement {
  const w = b.words ?? {};
  const band = str(b.band);
  const solo = str(b.mode) === '1v1';
  const hasTarget = !solo;
  const targetKey = targetRankKey(b.target?.key);
  const targetLabel = targetRankLabel(targetKey, b.target?.label);
  // When the compared rank is the same as the target rank, show that rank once; its range and gap stay.
  // In 1v1 the target column is omitted (stat_views.band_position leaves ssl_cell empty), so the rank column stays.
  const rankColumn = !hasTarget || bandKey !== targetKey;
  const stats = ((b.stats ?? []) as BandStatExtra[]).filter(s => s && s.key);
  const title = 'Comparison to peers';
  const rankHead = band || 'Rank';
  // your lobbies have an average and no middle half: no range column and no colour on the gap
  const ranged = bandKey !== LOBBIES;
  const columns: LedgerColumn[] = [
    {key: 'you', head: 'You'},
    ...(rankColumn ? [{key: 'rank', head: rankHead, colour: 'rank'} as LedgerColumn] : []),
    ...(ranged ? [{key: 'range', head: `${rankHead} range`, colour: 'rank'} as LedgerColumn] : []),
    {key: 'gap', head: 'Gap'},
    ...(hasTarget ? [{key: 'ssl', head: targetLabel, colour: 'ssl'} as LedgerColumn] : []),
  ];
  const rows: LedgerRow[] = stats.map(s => {
    const name = str(s.short) || str(s.label) || s.key;
    const loText = str(s.lo_text);
    const hiText = str(s.hi_text);
    const rangeCell: LedgerCell | null = loText && hiText ? {text: `${loText} to ${hiText}`, quiet: true} : null;
    const gTone = gapTone(s);
    const rawGap = str(s.gap_text);
    const gapCell: LedgerCell | null =
      rawGap || gTone === 'same'
        ? {text: gTone === 'same' ? 'same' : rawGap, tone: gTone}
        : null;
    const sslText = str(s.ssl_text);
    const sslCell: LedgerCell | null = sslText
      ? {text: sslText, quiet: true}
      : null;
    return {
      key: s.key,
      name,
      cells: {
        you: s.mean_text ? {text: s.mean_text, strong: true} : null,
        ...(rankColumn ? {rank: s.median_text ? {text: s.median_text, quiet: true} : null} : {}),
        ...(ranged ? {range: rangeCell} : {}),
        gap: gapCell,
        ...(hasTarget ? {ssl: sslCell} : {}),
      },
    };
  });
  const notReady =
    fillWord(b.state === 'no_band' ? w.band_no_band : w.band_none, {mode: str(b.mode)}) ||
    (b.state === 'no_band' ? `No ${str(b.mode)} rank numbers yet.` : 'No matches with a read replay in this range.');
  return (
    <Card className="pg-card pg-band-card" id="pg-band" padding={5} elevation="none" style={targetColourStyle(targetKey)}>
      <h2 className="pg-h2">{title}</h2>
      {b.state === 'ready' && rows.length > 0 ? (
        <>
          <p className="pg-band-sub">
            {(() => {
              const sample = Math.min(10, Math.max(0, Number(b.games ?? 0)));
              const n = sample > 0 ? sample : 10;
              const range = ranged ? ` Range: the middle half of 10-match averages of ${band} players.` : '';
              return `Your average of the last ${n} ${n === 1 ? 'match' : 'matches'} beside ${theProgressMiddle(band)}.${range} Gap: how far you are from the ${progressMiddle(band)}.`;
            })()}
          </p>
          {hasTarget && onTargetRank ? (
            <TargetRankBar
              targetKey={targetKey}
              targetLabel={targetLabel}
              onPick={onTargetRank}
              error={targetError}
              idPrefix="pg-target"
              className="pg-target"
            />
          ) : null}
          {ranged ? (
            <p className="pg-band-key" id="pg-band-key">
              {'Gap: '}
              <span className="pg-key-pos">green</span>
              {' or '}
              <span className="pg-key-neg">red</span>
              {' is outside the range. White is inside it, or has no better side.'}
            </p>
          ) : null}
          <Ledger id="pg-band-table" label={title} columns={columns} rows={rows} rowHeight={48} even />
        </>
      ) : (
        <p className="pg-mv-none" id="pg-band-none">
          {notReady}
        </p>
      )}
    </Card>
  );
}

// ---- Filled page body

function Filled({
  data,
  words,
  props,
  range,
  isSwitch,
  lateTrendHold,
  rankRow,
  frozen,
}: {
  data: ProgressReply;
  words: string;
  props: ProgressProps;
  range: string;
  isSwitch: boolean;
  lateTrendHold: boolean;
  rankRow: ReactNode;
  frozen: boolean;
}): ReactElement {
  const bodyRef = useRef<HTMLDivElement>(null);
  // While a switch waits, the drawn old body takes no click; the rank row stays live, so a rank can still be picked
  // (the row used to sit in the head, outside the body). The body's children stay flat: each one but the row is inert.
  useLayoutEffect(() => {
    for (const child of Array.from(bodyRef.current?.children ?? [])) {
      (child as HTMLElement).inert = frozen && child.id !== 'pg-rank-cmp';
    }
  });
  const bandKey = str(data.band);
  return (
    <div id="pg-body" className="pg-body" ref={bodyRef}>
      <div className="pg-row3">
        <RankCard data={data} words={words} range={range} />
        <RecordCard data={data} words={words} range={range} />
        <ActivityCard data={data} />
      </div>
      {rankRow}
      <TrendCard {...props} words={words} range={range} isSwitch={isSwitch} lateTrendHold={lateTrendHold} />
      {data.band_position ? (
        <BandLedgerCard
          key={`${data.playlist}-${data.range}-${bandKey}`}
          b={data.band_position}
          bandKey={bandKey || str(data.own_band)}
          onTargetRank={props.onTargetRank}
          targetError={props.targetError}
        />
      ) : null}
      {data.moving ? (
        <MovingCard key={`moving-${data.playlist}-${data.range}-${bandKey}`} m={data.moving} range={range} />
      ) : null}
    </div>
  );
}

/** First paint loading boxes only (before data is ever defined). Never shown after first paint. */
function PageLoading({shown}: {shown: boolean}): ReactElement {
  return (
    <div className="pg-skel-page" id="pg-loading" role="status" aria-busy="true" aria-label="Loading progress">
      {shown ? (
        <>
          <div className="pg-row3">
            {[0, 1, 2].map(i => (
              <span className="backpost-skeleton pg-skel-top" key={i} />
            ))}
          </div>
          <span className="pg-skel-cmp" aria-hidden="true" />
          <span className="backpost-skeleton pg-skel-trend" />
        </>
      ) : null}
    </div>
  );
}

// ---- The rank row under Rank, Win rate and Games (the buttons are the shared ../parts/CompareRow)

function Compare({
  data,
  playlist,
  pick,
  ownBand,
  onBand,
}: {
  data: ProgressReply;
  playlist: string;
  pick: string | null;
  ownBand: string | null | undefined;
  onBand(band: string | null): void;
}): ReactElement {
  const rows = (data.bands ?? []).filter(r => r && r.key);
  const mode = str(data.playlist) || playlist;
  const own = ownBand !== undefined ? ownBand : str(data.own_band) || null;
  const lobbies = data.lobbies ?? null;
  const picked = rows.length > 0 ? pickedRank(rows, pick, own, lobbies) : null;
  const note = rows.length > 0 ? compareNote(rows, picked, mode, '', lobbies) : '';
  return (
    <section className="pg-rank-cmp" id="pg-rank-cmp" aria-labelledby="pg-cmp-l">
      <div className="pg-rc-words">
        <h2 className="pg-h2" id="pg-cmp-l">
          Rank comparison
        </h2>
        <p className="pg-rc-sub">Your stats compared to other ranks</p>
      </div>
      <div className="pg-rc-tools">
        {rows.length > 0 ? (
          <CompareRow
            rows={rows}
            playlist={mode}
            picked={picked}
            own={own}
            onPick={key => onBand(key === own ? null : key)}
            lobbies={lobbies}
          />
        ) : (
          <p className="pg-rc-none" id="pg-cmp-none">
            No {mode} rank numbers yet
          </p>
        )}
        {note ? (
          <p className="pg-cmp-note" id="pg-replays">
            {note}
          </p>
        ) : null}
      </div>
    </section>
  );
}

// ---- Never-blank switch state machine

export const TREND_GRACE_MS = 300;
const DUR_BASE_MS = 180;
const DUR_STAGGER_MS = 30;

export type SwitchPhase = 'idle' | 'wait' | 'arrival';
export type SwitchKind = 'page' | 'rank';

export interface SwitchSnapshot {
  phase: SwitchPhase;
  kind: SwitchKind;
  runSeq: number;
  revealId: number;
  lateTrend: boolean;
}

export interface SwitchTimings {
  reduced: boolean;
  durBase: number;
  durStagger: number;
}

export interface SwitchSync {
  pageLanded: boolean;
  pageIsStateCard: boolean;
  trendLanded: boolean;
  /** The page answer was kept: it is drawn at once, with no wait for its trend. */
  kept: boolean;
}

export interface SwitchMachine {
  state(): SwitchSnapshot;
  click(timings: SwitchTimings, kind?: SwitchKind): void;
  sync(info: SwitchSync): void;
  abort(fromTimer?: boolean): void;
  dispose(): void;
}

const SWITCH_CLOCK: BusyClock = {
  now: () => (typeof performance !== 'undefined' ? performance.now() : Date.now()),
  set: (run, ms) => setTimeout(run, ms),
  clear: handle => clearTimeout(handle as ReturnType<typeof setTimeout>),
};

/** Never-blank switch state machine: keeps the old page at opacity 1 while waiting for the new answer (with
 * TREND_GRACE_MS for the trend), then fades the new groups in top-to-bottom (5 groups for page, 4 for rank). */
export function switchMachine(
  onChange: (snap: SwitchSnapshot, fromTimer: boolean) => void,
  clock: BusyClock = SWITCH_CLOCK,
): SwitchMachine {
  let phase: SwitchPhase = 'idle';
  let kind: SwitchKind = 'page';
  let runSeq = 0;
  let revealId = 0;
  let reduced = false;
  let durBase = DUR_BASE_MS;
  let durStagger = DUR_STAGGER_MS;
  let pageLanded = false;
  let pageIsStateCard = false;
  let trendLanded = false;
  let graceDone = false;
  let lateTrend = false;

  let graceTimer: unknown = null;
  let arrivalTimer: unknown = null;

  const stop = (handle: unknown): null => {
    if (handle !== null) {
      clock.clear(handle);
    }
    return null;
  };

  const stopTimers = (): void => {
    graceTimer = stop(graceTimer);
    arrivalTimer = stop(arrivalTimer);
  };

  const snap = (): SwitchSnapshot => ({phase, kind, runSeq, revealId, lateTrend});
  const emit = (fromTimer: boolean): void => onChange(snap(), fromTimer);
  const isReady = (): boolean => pageLanded && (pageIsStateCard || trendLanded || graceDone);

  const onArrivalEnd = (): void => {
    arrivalTimer = null;
    if (phase !== 'arrival') {
      return;
    }
    phase = 'idle';
    emit(true);
  };

  const maybeReveal = (fromTimer: boolean): void => {
    if (phase !== 'wait' || !isReady()) {
      return;
    }
    stopTimers();
    revealId += 1;
    lateTrend = !pageIsStateCard && !trendLanded;
    if (reduced || durBase <= 0) {
      phase = 'idle';
    } else {
      phase = 'arrival';
      const steps = pageIsStateCard ? 0 : kind === 'rank' ? 3 : 4;
      arrivalTimer = clock.set(onArrivalEnd, durBase + steps * durStagger);
    }
    emit(fromTimer);
  };

  const onGraceEnd = (): void => {
    graceTimer = null;
    if (phase !== 'wait') {
      return;
    }
    graceDone = true;
    maybeReveal(true);
  };

  return {
    state: snap,
    click(t: SwitchTimings, nextKind: SwitchKind = 'page') {
      stopTimers();
      runSeq += 1;
      kind = phase === 'wait' && kind === 'page' ? 'page' : nextKind;
      reduced = t.reduced;
      durBase = t.reduced ? 0 : t.durBase;
      durStagger = t.reduced ? 0 : t.durStagger;
      pageLanded = false;
      pageIsStateCard = false;
      trendLanded = false;
      graceDone = false;
      lateTrend = false;
      phase = 'wait';
      emit(false);
    },
    sync(info: SwitchSync) {
      if (phase === 'wait') {
        pageIsStateCard = info.pageIsStateCard;
        if (info.pageLanded && !pageLanded) {
          pageLanded = true;
          if (info.kept) {
            graceDone = true;
          } else if (!pageIsStateCard && !info.trendLanded && graceTimer === null) {
            graceTimer = clock.set(onGraceEnd, TREND_GRACE_MS);
          }
        }
        if (info.trendLanded) {
          trendLanded = true;
          graceTimer = stop(graceTimer);
        }
        maybeReveal(false);
        return;
      }
      if (lateTrend && info.trendLanded) {
        lateTrend = false;
        emit(false);
      }
    },
    abort(fromTimer = true) {
      if (phase === 'idle' && !lateTrend) {
        return;
      }
      stopTimers();
      phase = 'idle';
      lateTrend = false;
      emit(fromTimer);
    },
    dispose() {
      stopTimers();
    },
  };
}

export interface DrawnView {
  data: ProgressReply | null;
  playlist: string;
  range: string;
  band: string | null;
  statList: ProgressStatList | null | undefined;
  statKey: string;
  trend: ProgressTrend | null | undefined;
}

interface RequestTrack {
  seenBusy: boolean;
  pageDone: boolean;
  isSwitch: boolean;
  dataRef: ProgressReply | null | undefined;
  listRef: ProgressStatList | null | undefined;
  awaitingList: boolean;
  trendDone: boolean;
}

const isKnownRange = (key: string): boolean => RANGES.some(([k]) => k === key);
const resolveRange = (propRange: string, data: ProgressReply | null | undefined): string => {
  const failed = data === null || (data !== undefined && data.ok === false);
  const answer = !failed && data != null ? data : null;
  return isKnownRange(propRange) ? propRange : isKnownRange(str(answer?.range)) ? str(answer?.range) : DEFAULT_RANGE;
};
const isStateCardData = (data: ProgressReply | null | undefined): boolean => {
  if (data === undefined) {
    return false;
  }
  if (data === null || data.ok === false) {
    return true;
  }
  return data.empty !== false || (data.games ?? 0) === 0;
};

export function Progress(props: ProgressProps): ReactElement {
  const {data, playlist, busy, bandBusy = false, kept = false} = props;
  const anyBusy = busy || bandBusy;
  const selectedRange = resolveRange(props.range, data);
  const firstBoxes = useDelayedBusy(data === undefined && busy);

  const rootRef = useRef<HTMLDivElement>(null);
  const capRef = useRef<HTMLParagraphElement>(null);
  const liveRef = useRef<HTMLDivElement>(null);
  const activeAnimsRef = useRef<{el: Element; anim: Animation}[]>([]);
  const moveFocusRef = useRef<boolean>(false);
  const frozenRef = useRef<DrawnView | null>(null);
  const lastGoodRef = useRef<DrawnView | null>(null);
  const [reverted, setReverted] = useState<DrawnView | null>(null);
  const revertDataRef = useRef<ProgressReply | null | undefined>(undefined);
  const listForRef = useRef<string>('');
  const reqRef = useRef<RequestTrack>({
    seenBusy: false,
    pageDone: false,
    isSwitch: false,
    dataRef: data,
    listRef: props.statList,
    awaitingList: false,
    trendDone: false,
  });

  const [sw, setSw] = useState<SwitchSnapshot>({
    phase: 'idle',
    kind: 'page',
    runSeq: 0,
    revealId: 0,
    lateTrend: false,
  });

  const machineRef = useRef<SwitchMachine | null>(null);
  if (machineRef.current === null) {
    machineRef.current = switchMachine((next, fromTimer) => {
      if (fromTimer) {
        flushSync(() => setSw(next));
      } else {
        setSw(next);
      }
    });
  }

  // Another account or data folder: a failed load goes back to a page that is kept here, and that page may not be the old
  // one's. No key on Progress for this: the folder can change by itself, and a key takes the focus from the head's buttons.
  const sourceRef = useRef(props.source);
  if (sourceRef.current !== props.source) {
    sourceRef.current = props.source;
    frozenRef.current = null;
    lastGoodRef.current = null;
    revertDataRef.current = undefined;
    listForRef.current = '';
    setReverted(null);
    machineRef.current.abort(false);
  }

  useEffect(() => {
    const m = machineRef.current!;
    const onHiddenCheck = (): void => {
      const hidden = document.visibilityState === 'hidden' || Boolean(rootRef.current?.closest('[hidden]'));
      // A switch that waits keeps its frozen view: ended here, the old numbers would stand under the new playlist's name
      if (hidden && m.state().phase !== 'wait') {
        m.abort();
      }
    };
    document.addEventListener('visibilitychange', onHiddenCheck);
    let observer: MutationObserver | null = null;
    if (typeof MutationObserver !== 'undefined') {
      observer = new MutationObserver(onHiddenCheck);
      let cur: Element | null = rootRef.current;
      while (cur && cur !== document.documentElement) {
        observer.observe(cur, {attributes: true, attributeFilter: ['hidden']});
        cur = cur.parentElement;
      }
    }
    return () => {
      document.removeEventListener('visibilitychange', onHiddenCheck);
      observer?.disconnect();
      m.dispose();
      for (const item of activeAnimsRef.current) {
        item.anim.cancel();
      }
      activeAnimsRef.current = [];
    };
  }, []);

  const hasStatsNow = !!props.statList && Object.keys(props.statList.stats ?? {}).length > 0;
  if (sw.phase === 'idle' && hasStatsNow && !listForRef.current) {
    listForRef.current = playlist;
  }

  // Record last known good filled page for error recovery on a failed switch
  if (sw.phase === 'idle' && data && data.ok !== false && !reverted) {
    lastGoodRef.current = {
      data,
      playlist,
      range: selectedRange,
      band: props.band ?? null,
      statList: props.statList,
      statKey: props.statKey ?? '',
      trend: props.trend,
    };
  }

  const readTimings = (): SwitchTimings => {
    const reduced = reducedMotion();
    const el = rootRef.current;
    return {
      reduced,
      durBase: el ? tokenMs(el, '--dur-base', DUR_BASE_MS) : DUR_BASE_MS,
      durStagger: el ? tokenMs(el, '--dur-stagger', DUR_STAGGER_MS) : DUR_STAGGER_MS,
    };
  };

  const startSwitch = (kind: 'playlist' | 'range' | 'retry' | 'rank', nextPlaylist?: string): void => {
    if (data === undefined) {
      return;
    }
    setReverted(null);
    const m = machineRef.current!;
    const curPhase = m.state().phase;
    if (curPhase !== 'wait') {
      const baseView = reverted ?? {
        data,
        playlist,
        range: selectedRange,
        band: props.band ?? null,
        statList: props.statList,
        statKey: props.statKey ?? '',
        trend: props.trend,
      };
      frozenRef.current = baseView;
      // the rank row stays live while the switch waits: focus on a rank button stays there
      const active = document.activeElement;
      if (liveRef.current?.contains(active) && !active?.closest('#pg-rank-cmp')) {
        moveFocusRef.current = true;
      }
    }
    const prevAwaitingList = curPhase === 'wait' && reqRef.current.awaitingList;
    const switchingList =
      kind === 'playlist' && hasStatsNow && nextPlaylist !== undefined && nextPlaylist !== listForRef.current;
    reqRef.current = {
      seenBusy: false,
      pageDone: false,
      isSwitch: kind !== 'retry',
      dataRef: data,
      listRef: props.statList,
      awaitingList: switchingList || prevAwaitingList,
      trendDone: false,
    };
    m.click(readTimings(), kind === 'rank' ? 'rank' : 'page');
  };

  const handlePlaylist = (next: string): void => {
    const waitingNow = machineRef.current!.state().phase === 'wait';
    if (next !== playlist || waitingNow || reverted) {
      startSwitch('playlist', next);
    }
    props.onPlaylist(next);
  };

  const handleRange = (next: string): void => {
    const waitingNow = machineRef.current!.state().phase === 'wait';
    if (next !== selectedRange || waitingNow || reverted) {
      startSwitch('range');
    }
    props.onRange(next);
  };

  const handleBand = (next: string | null): void => {
    const waitingNow = machineRef.current!.state().phase === 'wait';
    if (next !== (props.band ?? null) || waitingNow || reverted) {
      startSwitch('rank');
    }
    props.onBand?.(next);
  };

  const handleRetry = (): void => {
    startSwitch('retry');
    props.onRetry();
  };

  // Sync request completion into the switch state machine
  useLayoutEffect(() => {
    const m = machineRef.current!;
    const nowState = m.state();
    // after a failed switch a quiet reload (a new game) brings a good answer: it is drawn in place of the kept page
    if (reverted && nowState.phase === 'idle' && data && data.ok !== false && data !== revertDataRef.current) {
      revertDataRef.current = undefined;
      setReverted(null);
      return;
    }
    if (nowState.phase !== 'wait' && !nowState.lateTrend) {
      if (hasStatsNow) {
        listForRef.current = playlist;
      }
      return;
    }
    const req = reqRef.current;
    const statsObj = props.statList?.stats ?? {};
    const noTrendCall = props.statList === undefined || props.statList === null || Object.keys(statsObj).length === 0;
    if (anyBusy) {
      req.seenBusy = true;
    } else if (kept || req.seenBusy || data !== req.dataRef) {
      req.pageDone = true;
    } else if (nowState.phase === 'wait' && !req.pageDone) {
      // First draw after the click carries no busy and no new data (e.g. bridge down): end cleanly
      m.abort(false);
      return;
    }
    if (props.statList !== req.listRef) {
      req.awaitingList = false;
      req.listRef = props.statList;
      if (props.statList && Object.keys(props.statList.stats ?? {}).length > 0) {
        listForRef.current = playlist;
      }
    }
    if (props.trendBusy) {
      req.awaitingList = false;
    }
    if (!req.awaitingList && (noTrendCall || !props.trendBusy)) {
      req.trendDone = true;
    }
    // Error recovery: a failed switch goes back to the page on the screen at the click. That page can still fade in at
    // the click, so it can be newer than the last good page
    const drawn = frozenRef.current;
    const back = drawn?.data && drawn.data.ok !== false ? drawn : lastGoodRef.current;
    if (
      nowState.phase === 'wait' &&
      req.pageDone &&
      req.isSwitch &&
      (data === null || data?.ok === false) &&
      back
    ) {
      revertDataRef.current = data;
      setReverted(back);
      m.abort(false);
      props.onRevert?.(back);
      return;
    }
    m.sync({
      pageLanded: req.pageDone,
      pageIsStateCard: isStateCardData(data),
      trendLanded: req.trendDone,
      kept,
    });
  });

  useLayoutEffect(() => {
    if (moveFocusRef.current) {
      moveFocusRef.current = false;
      rootRef.current?.querySelector<HTMLElement>('#pg-rng [aria-selected="true"]')?.focus();
    }
  }, [sw.runSeq, selectedRange]);

  // Play staggered opacity-only arrival animations (4 groups for page switch, 3 groups for rank click)
  useLayoutEffect(() => {
    const root = rootRef.current;
    const cancelAll = (): void => {
      for (const item of activeAnimsRef.current) {
        item.anim.cancel();
      }
      activeAnimsRef.current = [];
    };
    if (!root || typeof root.animate !== 'function' || reducedMotion()) {
      cancelAll();
      return;
    }
    if (sw.phase !== 'arrival') {
      cancelAll();
      return;
    }
    cancelAll();
    const css = getComputedStyle(root);
    const durBase = tokenMs(root, '--dur-base', DUR_BASE_MS);
    const durStagger = tokenMs(root, '--dur-stagger', DUR_STAGGER_MS);
    const easeOut = css.getPropertyValue('--ease-out').trim() || 'ease-out';
    if (durBase <= 0) {
      return;
    }
    const live = liveRef.current;
    const body = live?.querySelector('#pg-body') ?? null;
    const groups: [Element, number][] = [];
    if (body) {
      const row3 = body.querySelector('.pg-row3');
      const trendEl = body.querySelector('#pg-trend');
      const bandEl = body.querySelector('#pg-band');
      const movingEl = body.querySelector('#pg-moving');
      if (sw.kind === 'rank') {
        // 3 groups: Stat trend 0, Comparison to peers 30, Trends 60
        if (trendEl) groups.push([trendEl, 0]);
        if (bandEl) groups.push([bandEl, durStagger]);
        if (movingEl) groups.push([movingEl, 2 * durStagger]);
      } else {
        // 4 groups: caption+row3 0, Stat trend 30, Comparison to peers 60, Trends 90
        if (capRef.current) groups.push([capRef.current, 0]);
        if (row3) groups.push([row3, 0]);
        if (trendEl) groups.push([trendEl, durStagger]);
        if (bandEl) groups.push([bandEl, 2 * durStagger]);
        if (movingEl) groups.push([movingEl, 3 * durStagger]);
      }
    } else {
      if (capRef.current) groups.push([capRef.current, 0]);
      const stateCard = live?.querySelector('.pg-state') ?? null;
      if (stateCard) groups.push([stateCard, 0]);
    }
    for (const [el, delay] of groups) {
      const anim = el.animate([{opacity: 0}, {opacity: 1}], {duration: durBase, delay, easing: easeOut, fill: 'backwards'});
      activeAnimsRef.current.push({el, anim});
    }
  }, [sw.phase, sw.kind, sw.runSeq, sw.revealId]);

  const waiting = sw.phase === 'wait';
  const view: DrawnView | null =
    waiting && frozenRef.current
      ? frozenRef.current
      : reverted
        ? reverted
        : data === undefined
          ? null
          : {
              data,
              playlist,
              range: selectedRange,
              band: props.band ?? null,
              statList: props.statList,
              statKey: props.statKey ?? '',
              trend: props.trend,
            };

  const viewData = view ? view.data : undefined;
  const failed = viewData === null || (viewData !== undefined && viewData.ok === false);
  const answer = !failed && viewData != null ? viewData : null;
  const viewPlaylist = view ? view.playlist : playlist;
  const viewRange = view ? view.range : selectedRange;
  const empty = !!answer && answer.empty !== false;
  const none = !!answer && !empty && (answer.games ?? 0) === 0;
  const filled = answer && !empty && !none ? answer : null;
  const name = playlistName(viewPlaylist);
  const words = RANGE_WORDS[viewRange] ?? '';
  const dates = filled ? span(filled.first, filled.last) : null;

  // Controls reflect the clicked choice immediately (or revert to the drawn view on a failed switch)
  const shownPlaylist = reverted ? reverted.playlist : playlist;
  const shownRange = reverted ? reverted.range : selectedRange;
  const shownBandPick = reverted ? reverted.band : (props.band ?? null);

  // Active rank colour on .pg (--band-colour: var(--rank-<key>))
  const bandRows = (filled?.bands ?? []).filter(r => r && r.key);
  // the colour follows the drawn answer (its picked band, else the own rank), so a rank click keeps the old colour
  // with the old numbers until the new answer lands; no pick and no own rank: no rank colour
  const drawnRank = filled ? str(filled.band) || str(filled.own_band) || null : null;
  const drawnBase = baseBand(drawnRank);
  const activeRank = drawnBase && (drawnBase === LOBBIES || bandRows.some(r => r.key === drawnBase)) ? drawnBase : null;
  const rootStyle: CSSProperties = activeRank
    ? ({...CHART_SIZES, '--band-colour': `var(--rank-${activeRank})`} as CSSProperties)
    : CHART_SIZES;

  const viewProps: ProgressProps = {
    ...props,
    data: viewData,
    playlist: viewPlaylist,
    range: viewRange,
    busy: waiting ? false : busy,
    statList: view ? view.statList : props.statList,
    statKey: view ? view.statKey : props.statKey,
    trend: view ? view.trend : props.trend,
    trendBusy: waiting ? false : props.trendBusy,
    onPlaylist: handlePlaylist,
    onRange: handleRange,
    onRetry: handleRetry,
    onBand: handleBand,
  };

  const switching = machineRef.current.state().phase !== 'idle';

  let bodyNode: ReactNode = null;
  if (viewData === undefined) {
    bodyNode = <PageLoading shown={firstBoxes} />;
  } else if (failed) {
    bodyNode = (
      <Card className="pg-state" padding={8} elevation="none">
        <p className="pg-state-h" id="pg-error">
          Progress didn't load.
        </p>
        <Button id="pg-retry" variant="secondary" label="Try again" isDisabled={viewProps.busy} onClick={handleRetry} />
      </Card>
    );
  } else if (empty && answer) {
    bodyNode = (
      <Card className="pg-state" id="pg-empty" padding={8} elevation="none">
        <p className="pg-state-h">Progress starts after {PROGRESS_MIN_GAMES} matches.</p>
        <p className="pg-state-note">
          {progressEmptyNote(viewPlaylist, props.replayDownload, answer.need, answer.total_games)}
        </p>
      </Card>
    );
  } else if (none && answer) {
    bodyNode = (
      <Card className="pg-state" id="pg-range-empty" padding={8} elevation="none">
        <p className="pg-state-h">
          No {name} matches {words}.
        </p>
        <p className="pg-state-note">All time holds {plural(answer.total_games ?? 0, 'match', 'matches')}.</p>
        <Button
          id="pg-all"
          variant="secondary"
          label="Show all time"
          isDisabled={viewProps.busy}
          onClick={() => handleRange('all')}
        />
      </Card>
    );
  } else if (filled) {
    bodyNode = (
      <Filled
        data={filled}
        words={words}
        props={viewProps}
        range={viewRange}
        isSwitch={sw.phase === 'arrival'}
        lateTrendHold={sw.lateTrend}
        frozen={waiting && !!frozenRef.current}
        rankRow={
          <Compare
            data={filled}
            playlist={viewPlaylist}
            pick={shownBandPick}
            ownBand={props.ownBand}
            onBand={handleBand}
          />
        }
      />
    );
  }

  return (
    <div
      className="pg"
      ref={rootRef}
      style={rootStyle}
      aria-busy={busy || data === undefined ? true : undefined}
      data-switch={switching ? '' : undefined}
    >
      <div className="pg-head">
        <p className="pg-cap" id="pg-cap" ref={capRef}>
          <span className="pg-cap-name">{name}</span>
          {filled ? <span>{plural(filled.games ?? 0, 'match', 'matches')}</span> : null}
          {dates ? <span>{dates}</span> : null}
        </p>
        <div className="pg-ctrls">
          <Seg id="pg-pl" label="Playlist" attr="pl" options={PLAYLISTS} value={shownPlaylist} onPick={handlePlaylist} />
          <Seg id="pg-rng" label="Time range" attr="rng" options={RANGES} value={shownRange} onPick={handleRange} />
        </div>
      </div>
      {/* The Stat trend card holds its last line until a new one comes: the key drops the old account's or folder's */}
      <div className="pg-fade" key={props.source}>
        {bodyNode !== null ? (
          <div
            className="pg-fade-live"
            ref={liveRef}
            inert={waiting && frozenRef.current && !filled ? true : undefined}
          >
            {bodyNode}
          </div>
        ) : null}
      </div>
    </div>
  );
}
