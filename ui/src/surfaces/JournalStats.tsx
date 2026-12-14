// The journal stats table, shown on the Journal page (id="jr-stats") and on Progress (default
// id="pg-journal"). One table over all ranked playlists, complete entries only. Columns: group
// name, Sessions, Games, Win rate, +/− MMR per game, 2v2, 3v3, 1v1, MMR gain, Trend (running MMR gain sparkline).
// Stats only: no arrows, no cell colours, no judgement words.
import {useEffect, useRef, useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {JournalCell, JournalRow, JournalStatsReply} from '../bridge';
import {useDelayedBusy} from '../loading';
import {Seg} from './Seg';
import {count} from './journalLogic';
import './journal-stats.css';

export type JournalGroup = 'mood' | 'substances' | 'sleep';

export interface JournalStatsProps {
  /** "loading" until the first answer; "failed" when the call failed. */
  status: 'loading' | 'failed' | 'ready';
  data: JournalStatsReply | null;
  /** A reload is in flight: rows stay visible without dimming. */
  busy: boolean;
  group: JournalGroup;
  onGroup(group: JournalGroup): void;
  onRetry(): void;
  /** Root element id (default "pg-journal"; JournalPage passes "jr-stats"). */
  id?: string;
}

/** Local extension for engine fields not yet typed in bridge.ts. */
interface CellExt extends JournalCell {
  total?: number | null;
  series?: number[];
}

interface RowExt extends JournalRow {
  sessions?: number;
  cells: Record<string, CellExt>;
}

const GROUPS: [JournalGroup, string][] = [['mood', 'Mood'], ['sleep', 'Sleep'], ['substances', 'Substances']];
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

function Trend({series, totalText, uid}: {series: number[]; totalText: string; uid: string}): ReactElement {
  if (!series.length) return <div className="js-trend" role="cell" />;
  const values = series.length === 1 ? [0, series[0]!] : [0, ...series];
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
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
  const label = `MMR gain over ${count(series.length, 'game', 'games')}, ends at ${totalText}`;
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
  if (!cell || !cell.games || cell.text == null) {
    return (
      <div className="js-n js-nogames" role="cell" data-col={col}>
        no games
      </div>
    );
  }
  return (
    <div className="js-n" role="cell" data-col={col}>
      {cell.text}
    </div>
  );
}

function Row({row, uid}: {row: RowExt; uid: string}): ReactElement {
  const sessions = row.sessions ?? row.days;
  if (row.tier === 'count') {
    return (
      <div className="js-r js-few" role="row" data-key={String(row.key ?? '')} data-tier={row.tier}>
        <div className="js-name-cell" role="rowheader" title={row.label}>
          <span className="js-name">{row.label}</span>
        </div>
        <div className="js-too-few" role="cell">
          {`${count(row.games, 'game', 'games')}: too few to show`}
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
        {win?.text ?? '—'}
      </div>
      <div className="js-n" role="cell" data-col="mmr">
        {mmr?.text ?? '—'}
      </div>
      <PlaylistCell cell={row.cells.mmr_2v2} col="mmr_2v2" />
      <PlaylistCell cell={row.cells.mmr_3v3} col="mmr_3v3" />
      <PlaylistCell cell={row.cells.mmr_1v1} col="mmr_1v1" />
      <div className="js-n" role="cell" data-col="mmr_total">
        {total?.text ?? '—'}
      </div>
      <Trend series={series} totalText={totalText} uid={uid} />
    </div>
  );
}

function Shapes({shown, id}: {shown: boolean; id: string}): ReactElement {
  return (
    <div className="js-sk" id={`${id}-loading`} role="status" aria-busy="true"
      aria-label="Loading the journal stats">
      {shown ? [0, 1, 2].map(n => <span key={n} className="backpost-skeleton js-sk-row" aria-hidden="true" />) : null}
    </div>
  );
}

export function JournalStats(props: JournalStatsProps): ReactElement {
  const rootId = props.id ?? 'pg-journal';
  const shapes = useDelayedBusy(props.status === 'loading');
  const data = props.data;
  const failed = props.status === 'failed' || (props.status === 'ready' && (!data || !data.groups));
  const busy = props.status === 'loading';
  const retried = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    if (!retried.current || busy) return;
    retried.current = false;
    if (failed) document.getElementById(`${rootId}-retry`)?.focus();
    else (document.querySelector<HTMLElement>(`#${rootId} button, #${rootId} [role="tab"]`)
      ?? document.querySelector<HTMLElement>(`#${rootId} h2`))?.focus();
  }, [busy, failed, rootId, retryTick]);
  const handleRetry = (): void => {
    retried.current = true;
    setRetryTick(t => t + 1);
    props.onRetry();
  };
  const head = (withSeg: boolean): ReactElement => (
    <div className="js-head">
      <div className="js-title-group">
        <h2 className="js-h" tabIndex={-1}>Your games by journal entry</h2>
      </div>
      {withSeg ? (
        <Seg
          id={`${rootId}-group`}
          label="Journal group"
          attr="jg"
          options={GROUPS}
          value={props.group}
          className="js-seg"
          onPick={g => props.onGroup(g as JournalGroup)}
        />
      ) : null}
    </div>
  );
  if (failed) {
    return (
      <Card className="js-card" id={rootId} padding={5} elevation="none">
        {head(false)}
        <div className="js-err" role="alert" id={`${rootId}-error`}>
          <p className="js-none-h">{"Couldn't load the journal stats."}</p>
          <Button id={`${rootId}-retry`} variant="secondary" label="Try again" onClick={handleRetry} />
        </div>
      </Card>
    );
  }
  if (props.status === 'loading' || !data || !data.groups) {
    return (
      <Card className="js-card" id={rootId} padding={5} elevation="none">
        {head(false)}
        <Shapes shown={shapes} id={rootId} />
      </Card>
    );
  }
  if (!data.games) {
    return (
      <Card className="js-card" id={rootId} padding={5} elevation="none">
        {head(false)}
        <div className="js-none" id={`${rootId}-none`}>
          <p className="js-none-h">No complete entries yet</p>
          <p className="js-none-note">
            A session shows here when its entry has all three fields and it has a game.
          </p>
        </div>
      </Card>
    );
  }
  const rows = (data.groups[props.group] ?? []) as RowExt[];
  const groupLabel = GROUPS.find(g => g[0] === props.group)?.[1] ?? 'Mood';
  const spoken = props.group === 'mood' ? 'mood' : props.group === 'sleep' ? 'sleep' : 'substance';
  return (
    <Card className="js-card" id={rootId} padding={5} elevation="none">
      {head(true)}
      <p className="js-line">
        Complete entries only, all ranked playlists. MMR is your rating change over those games.
      </p>
      <div className="js-table" role="table" aria-label={`Journal stats by ${spoken}`}>
        <div className="js-r js-th" role="row">
          <span role="columnheader" className="js-th-name">{groupLabel}</span>
          <span role="columnheader" className="js-n">Sessions</span>
          <span role="columnheader" className="js-n">Games</span>
          <span role="columnheader" className="js-n">Win rate</span>
          <span role="columnheader" className="js-n js-th-ppg">+/− MMR per game</span>
          <span role="columnheader" className="js-n">2v2</span>
          <span role="columnheader" className="js-n">3v3</span>
          <span role="columnheader" className="js-n">1v1</span>
          <span role="columnheader" className="js-n">MMR gain</span>
          <span role="columnheader" className="js-th-trend">Trend</span>
        </div>
        {rows.map((row, i) => (
          <Row row={row} key={String(row.key ?? row.label)} uid={`${rootId}-t-${props.group}-${i}`} />
        ))}
      </div>
    </Card>
  );
}
