// The journal stats table of the Journal page (JournalPage.tsx, id="jr-stats"). One table over all ranked playlists,
// complete entries only, for one group and one period. The first row is the engine's own row over every complete entry,
// each game once; it is never worked out from the rows under it, because a game with two substances stands in two.
// Columns: group name, Sessions, Matches, Win rate, MMR per match, MMR change (1v1, 2v2, 3v3, All), Trend (running MMR
// change sparkline). Stats only: no arrows, no cell colours, no judgement words.
import {useEffect, useRef, useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {JournalCell, JournalRow, JournalStatsReply} from '../bridge';
import {focusMoved} from '../focusKeep';
import {DASH} from '../format';
import {useDelayedBusy} from '../loading';
import {Seg} from './Seg';
import {count} from './journalLogic';
import './journal-stats.css';

export type JournalGroup = 'mood' | 'substances' | 'sleep';
export type JournalRange = '30d' | '90d' | 'all';

export interface JournalStatsProps {
  /** "loading" until the first answer; "failed" when the call failed. */
  status: 'loading' | 'failed' | 'ready';
  data: JournalStatsReply | null;
  /** `data` is another period's than `range`: the picked period's answer is on its way. */
  stale: boolean;
  group: JournalGroup;
  onGroup(group: JournalGroup): void;
  range: JournalRange;
  onRange(range: JournalRange): void;
  onRetry(): void;
  /** Root element id (default "jr-stats"). */
  id?: string;
}

/** Local extension for engine fields not yet typed in bridge.ts. */
interface CellExt extends JournalCell {
  /** Every match of the playlist (`games` holds those with an MMR reading). */
  played?: number;
  total?: number | null;
  series?: number[];
}

interface RowExt extends JournalRow {
  sessions?: number;
  cells: Record<string, CellExt>;
}

const GROUPS: [JournalGroup, string][] = [['mood', 'Mood'], ['sleep', 'Sleep'], ['substances', 'Substances']];
const RANGES: [JournalRange, string][] = [['30d', '30 days'], ['90d', '90 days'], ['all', 'All time']];
const NONE_IN: Record<JournalRange, string> = {
  '30d': 'No complete entries in the last 30 days',
  '90d': 'No complete entries in the last 90 days',
  all: 'No complete entries yet',
};
const TREND_W = 176;
const TREND_H = 40;
const PAD_X = 6;
const PAD_Y = 5;

/** Smooth cubic Bezier path through `pts` using Catmull-Rom tangents. */
function smoothPath(pts: [number, number][]): string {
  if (pts.length === 0) return '';
  if (pts.length === 1) return `M${pts[0]![0].toFixed(1)},${pts[0]![1].toFixed(1)}`;
  const d: string[] = [`M${pts[0]![0].toFixed(1)},${pts[0]![1].toFixed(1)}`];
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)]!;
    const p1 = pts[i]!;
    const p2 = pts[i + 1]!;
    const p3 = pts[Math.min(pts.length - 1, i + 2)]!;
    const cp1x = p1[0] + (p2[0] - p0[0]) / 6;
    const cp1y = p1[1] + (p2[1] - p0[1]) / 6;
    const cp2x = p2[0] - (p3[0] - p1[0]) / 6;
    const cp2y = p2[1] - (p3[1] - p1[1]) / 6;
    d.push(
      `C${cp1x.toFixed(1)},${cp1y.toFixed(1)} ${cp2x.toFixed(1)},${cp2y.toFixed(1)} `
      + `${p2[0].toFixed(1)},${p2[1].toFixed(1)}`,
    );
  }
  return d.join(' ');
}

function signedWhole(v: number): string {
  const n = Math.round(v);
  if (n > 0) return `+${n}`;
  if (n < 0) return `\u2212${Math.abs(n)}`;
  return '0';
}

function Trend({
  series,
  totalText,
  uid,
  scaleMin,
  scaleMax,
}: {
  series: number[];
  totalText: string;
  uid: string;
  scaleMin?: number;
  scaleMax?: number;
}): ReactElement {
  if (!series.length) return <div className="js-trend" role="cell" />;
  const values = series.length === 1 ? [0, series[0]!] : [0, ...series];
  const min = scaleMin !== undefined ? Math.min(0, scaleMin) : Math.min(0, ...values);
  const max = scaleMax !== undefined ? Math.max(0, scaleMax) : Math.max(0, ...values);
  const span = max - min || 1;
  const innerW = TREND_W - PAD_X * 2;
  const innerH = TREND_H - PAD_Y * 2;
  const yOf = (v: number): number => PAD_Y + ((max - v) / span) * innerH;
  const yZero = yOf(0);
  const pts: [number, number][] = values.map((v, i) => [
    PAD_X + (values.length > 1 ? (i / (values.length - 1)) * innerW : innerW),
    yOf(v),
  ]);
  const line = smoothPath(pts);
  const first = pts[0]!;
  const last = pts[pts.length - 1]!;
  const area = `${line} L${last[0].toFixed(1)},${yZero.toFixed(1)} L${first[0].toFixed(1)},${yZero.toFixed(1)} Z`;
  const lastVal = series[series.length - 1] ?? 0;
  const dotTone = lastVal >= 0 ? 'var(--pr)' : 'var(--dg)';
  const label = `MMR change over ${count(series.length, 'match', 'matches')}, ends at ${totalText}`;
  return (
    <div className="js-trend" role="cell">
      <svg className="js-svg" viewBox={`0 0 ${TREND_W} ${TREND_H}`} role="img" aria-label={label}>
        <defs>
          <clipPath id={`${uid}-pos`}>
            <rect x="0" y="0" width={TREND_W} height={Math.max(0, yZero)} />
          </clipPath>
          <clipPath id={`${uid}-neg`}>
            <rect x="0" y={yZero} width={TREND_W} height={Math.max(0, TREND_H - yZero)} />
          </clipPath>
          <linearGradient id={`${uid}-gpos`} x1="0" y1="0" x2="0" y2={yZero} gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="var(--pr)" stopOpacity="0.30" />
            <stop offset="100%" stopColor="var(--pr)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={`${uid}-gneg`} x1="0" y1={yZero} x2="0" y2={TREND_H} gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="var(--dg)" stopOpacity="0" />
            <stop offset="100%" stopColor="var(--dg)" stopOpacity="0.30" />
          </linearGradient>
        </defs>
        <line x1={PAD_X} y1={yZero} x2={TREND_W - PAD_X} y2={yZero} stroke="var(--color-border-emphasized)"
          strokeWidth="1" strokeDasharray="2 3" />
        <path d={area} fill={`url(#${uid}-gpos)`} clipPath={`url(#${uid}-pos)`} />
        <path d={area} fill={`url(#${uid}-gneg)`} clipPath={`url(#${uid}-neg)`} />
        <path d={line} fill="none" stroke="var(--pr)" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"
          clipPath={`url(#${uid}-pos)`} />
        <path d={line} fill="none" stroke="var(--dg)" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"
          clipPath={`url(#${uid}-neg)`} />
        <circle cx={last[0]} cy={last[1]} r="3.5" fill={dotTone} stroke="var(--color-background-card)"
          strokeWidth="1.5" />
      </svg>
    </div>
  );
}

function PlaylistCell({cell, col}: {cell: CellExt | undefined; col: string}): ReactElement {
  const none = !cell?.played;
  return (
    <div className={none ? 'js-n js-nogames' : 'js-n'} role="cell" data-col={col}>
      {none ? 'no matches' : (cell.text ?? DASH)}
    </div>
  );
}

function Row({row, uid, scaleMin, scaleMax}: {row: RowExt; uid: string; scaleMin: number; scaleMax: number}): ReactElement {
  const sessions = row.sessions ?? row.days;
  if (row.tier === 'count') {
    return (
      <div className="js-r js-few" role="row" data-key={String(row.key ?? '')} data-tier={row.tier}>
        <div className="js-name-cell" role="rowheader" title={row.label}>
          <span className="js-name">{row.label}</span>
        </div>
        <div className="js-n" role="cell" data-col="sessions">
          {sessions}
        </div>
        <div className="js-n" role="cell" data-col="games">
          {row.games}
        </div>
        <div className="js-too-few" role="cell" aria-colspan={7}>
          {row.games ? 'Stats start at 5 matches across 2 sessions' : 'no matches'}
        </div>
      </div>
    );
  }
  const win = row.cells.win;
  const mmr = row.cells.mmr;
  const total = row.cells.mmr_total;
  const totalText = total?.text ?? '0';
  const series = Array.isArray(total?.series) ? total.series : [];
  return (
    <div className="js-r" role="row" data-key={String(row.key ?? '')} data-tier={row.tier}>
      <div className="js-name-cell" role="rowheader" title={row.label}>
        <span className="js-name">{row.label}</span>
      </div>
      <div className="js-n" role="cell" data-col="sessions">
        {sessions}
      </div>
      <div className="js-n" role="cell" data-col="games">
        {row.games}
      </div>
      <div className="js-n js-win" role="cell" data-col="win">
        {win?.text ?? DASH}
      </div>
      <div className="js-n" role="cell" data-col="mmr">
        {mmr?.text ?? DASH}
      </div>
      <PlaylistCell cell={row.cells.mmr_1v1} col="mmr_1v1" />
      <PlaylistCell cell={row.cells.mmr_2v2} col="mmr_2v2" />
      <PlaylistCell cell={row.cells.mmr_3v3} col="mmr_3v3" />
      <div className="js-n" role="cell" data-col="mmr_total">
        {total?.text ?? DASH}
      </div>
      <Trend series={series} totalText={totalText} uid={uid} scaleMin={scaleMin} scaleMax={scaleMax} />
    </div>
  );
}

function Shapes({shown, id, rows}: {shown: boolean; id: string; rows: number}): ReactElement {
  return (
    <div className="js-sk" id={`${id}-loading`} role="status" aria-busy="true"
      aria-label="Loading the journal stats">
      {/* One placeholder row for each row of the table stands before the shapes show, so the card does not fall
          together at a new period; a row whose long name wraps is taller than its placeholder */}
      {Array.from({length: rows}, (_, n) => (
        <span key={n} className={shown ? 'backpost-skeleton js-sk-row' : 'js-sk-row'} aria-hidden="true" />
      ))}
    </div>
  );
}

export function JournalStats(props: JournalStatsProps): ReactElement {
  const rootId = props.id ?? 'jr-stats';
  const shapes = useDelayedBusy(props.status === 'loading' || props.stale);
  const data = props.data;
  const failed = props.status === 'failed' || (props.status === 'ready' && (!data || !data.groups));
  const busy = props.status === 'loading';
  const retried = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    if (!retried.current || busy) return;
    retried.current = false;
    if (focusMoved(document)) return;
    if (failed) document.getElementById(`${rootId}-retry`)?.focus();
    else (document.querySelector(`#${rootId} .js-table`)
      ? document.querySelector<HTMLElement>(`#${rootId}-group [aria-selected="true"]`)
      : document.querySelector<HTMLElement>(`#${rootId} h2`))?.focus();
  }, [busy, failed, rootId, retryTick]);
  const handleRetry = (): void => {
    retried.current = true;
    setRetryTick(t => t + 1);
    props.onRetry();
  };
  const groupRows = (data?.groups?.[props.group] ?? []) as RowExt[];
  const rows = data?.base ? [data.base as RowExt, ...groupRows] : groupRows;
  const groupLabel = GROUPS.find(g => g[0] === props.group)?.[1] ?? 'Mood';
  const spoken = props.group === 'mood' ? 'mood' : props.group === 'sleep' ? 'sleep' : 'substance';
  const body = (): ReactElement => {
    if (failed) {
      return (
        <div className="js-err" role="alert" id={`${rootId}-error`}>
          <p className="js-none-h">{"Journal stats didn't load."}</p>
          <Button id={`${rootId}-retry`} variant="secondary" label="Try again" onClick={handleRetry} />
        </div>
      );
    }
    if (busy || !data || props.stale) return <Shapes shown={shapes} id={rootId} rows={Math.max(3, rows.length)} />;
    const few = !!data.games && rows.some(row => row.tier === 'few');
    const allTrendValues = rows.flatMap(r => (r.tier !== 'count' && Array.isArray(r.cells?.mmr_total?.series) ? r.cells.mmr_total.series : []));
    const hasTrend = allTrendValues.length > 0;
    const trendMin = hasTrend ? Math.min(0, ...allTrendValues) : 0;
    const trendMax = hasTrend ? Math.max(0, ...allTrendValues) : 0;
    return (
      <>
        <p className="js-line">
          {'All ranked playlists · '}
          <strong>{count(data.games ?? 0, 'match', 'matches')}</strong>
          {` with complete entries · ${data.games_no_entry ?? 0} without`}
          {few ? ' · Dim win rates: under 15 matches or under 3 sessions' : null}
        </p>
        {data.games && hasTrend ? (
          <p className="js-line js-trend-key" id={`${rootId}-trend-key`}>
            {'Trend: your MMR change, match by match. '}
            <span className="js-key-pos">Green</span>
            {': above zero. '}
            <span className="js-key-neg">Red</span>
            {`: below zero. One scale for every row, ${signedWhole(trendMin)} to ${signedWhole(trendMax)}.`}
          </p>
        ) : null}
        {data.games ? (
          <div className="js-table" role="table" aria-label={`Journal stats by ${spoken}`}>
            <div className="js-th-group" role="row" aria-hidden="true">
              <span className="js-th-mmr-group">MMR change</span>
            </div>
            <div className="js-r js-th" role="row">
              <span role="columnheader" className="js-th-name">{groupLabel}</span>
              <span role="columnheader" className="js-n">Sessions</span>
              <span role="columnheader" className="js-n">Matches</span>
              <span role="columnheader" className="js-n">Win rate</span>
              <span role="columnheader" className="js-n js-th-ppg">MMR per match</span>
              <span role="columnheader" className="js-n" aria-label="1v1 MMR change">1v1</span>
              <span role="columnheader" className="js-n" aria-label="2v2 MMR change">2v2</span>
              <span role="columnheader" className="js-n" aria-label="3v3 MMR change">3v3</span>
              <span role="columnheader" className="js-n" aria-label="All MMR change">All</span>
              <span role="columnheader" className="js-th-trend">Trend</span>
            </div>
            {rows.map((row, i) => (
              <Row
                row={row}
                key={String(row.key ?? row.label)}
                uid={`${rootId}-t-${props.group}-${i}`}
                scaleMin={trendMin}
                scaleMax={trendMax}
              />
            ))}
          </div>
        ) : (
          <div className="js-none" id={`${rootId}-none`}>
            <p className="js-none-h">{NONE_IN[props.range]}</p>
            <p className="js-none-note">
              A session shows here when its entry has all three fields and it has a match.
            </p>
          </div>
        )}
      </>
    );
  };
  // The head stands in every state: a pick keeps its focus, and an empty or failed period can be left
  return (
    <Card className="js-card" id={rootId} padding={5} elevation="none">
      <div className="js-head">
        <div className="js-title-group">
          <h2 className="js-h" tabIndex={-1}>Your matches by journal entry</h2>
        </div>
        <div className="js-picks">
          <Seg
            id={`${rootId}-range`}
            label="Time range"
            attr="jrng"
            options={RANGES}
            value={props.range}
            className="js-seg"
            onPick={r => props.onRange(r as JournalRange)}
          />
          <Seg
            id={`${rootId}-group`}
            label="Journal group"
            attr="jg"
            options={GROUPS}
            value={props.group}
            className="js-seg"
            onPick={g => props.onGroup(g as JournalGroup)}
          />
        </div>
      </div>
      {body()}
    </Card>
  );
}
