// "This session and your usual" ledger card (#s-usual, rebuilt on Ledger.tsx) and Home's NewHighestTag.
// Stats only: numbers and plain labels, no advice. Every string from data is React text.
import {useLayoutEffect, useMemo, useRef, useState, type ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {NewHighest, SessionUsual, UsualRow} from '../bridge';
import {num} from '../format';
import {reducedMotion, tokenMs} from '../motion';
import {Ledger, type LedgerCell, type LedgerColumn, type LedgerRow} from '../parts/Ledger';
import {Seg} from './Seg';
import {changeText} from './change';
import './stat-views.css';

const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const str = (value: unknown): string => (typeof value === 'string' ? value : '');

/** A template of debrief.TEXT with its {fields} filled; a missing word is the empty string. */
export function fill(template: unknown, fields: Record<string, string | number> = {}): string {
  return str(template).replace(/\{(\w+)\}/g, (all, name: string) => (name in fields ? String(fields[name]) : all));
}

/** Local typing for session_usual row fields not yet typed in bridge.ts. */
type UsualRowExtra = UsualRow & {
  short?: string | null;
  change_side?: 'toward' | 'away' | 'same' | null;
  rank_gap?: number | null;
  ssl_text?: string | null;
  ssl_word?: string | null;
};

type SortKey = 'rank' | 'toward' | 'away';

const DUR_BASE_MS = 180;
const EASE_OUT = 'cubic-bezier(.23,1,.32,1)';

// the engine's tie-break: Python compares the keys by code point (localeCompare would not)
function byKey(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

function towardScore(row: UsualRowExtra): number {
  const z = isNum(row.z) ? row.z : 0;
  if (row.change_side === 'toward') {
    return z;
  }
  if (row.change_side === 'away') {
    return -z;
  }
  return 0;
}

/** Client-side sort matching `session_usual` in backpost/stat_views.py (`rank_gap`, `change_side`, `z`, `key`). */
function sortUsualRows(rows: UsualRowExtra[], sort: SortKey): UsualRowExtra[] {
  const out = [...rows];
  out.sort((a, b) => {
    if (sort === 'toward') {
      const ta = a.change_side !== 'toward' ? 1 : 0;
      const tb = b.change_side !== 'toward' ? 1 : 0;
      if (ta !== tb) {
        return ta - tb;
      }
      const sa = -towardScore(a);
      const sb = -towardScore(b);
      if (sa !== sb) {
        return sa - sb;
      }
      return byKey(a.key, b.key);
    }
    if (sort === 'away') {
      const aa = a.change_side !== 'away' ? 1 : 0;
      const ab = b.change_side !== 'away' ? 1 : 0;
      if (aa !== ab) {
        return aa - ab;
      }
      const sa = towardScore(a);
      const sb = towardScore(b);
      if (sa !== sb) {
        return sa - sb;
      }
      return byKey(a.key, b.key);
    }
    const ga = isNum(a.rank_gap) ? 0 : 1;
    const gb = isNum(b.rank_gap) ? 0 : 1;
    if (ga !== gb) {
      return ga - gb;
    }
    const va = -(isNum(a.rank_gap) ? a.rank_gap : 0);
    const vb = -(isNum(b.rank_gap) ? b.rank_gap : 0);
    if (va !== vb) {
      return va - vb;
    }
    const za = -(isNum(a.z) ? a.z : 0);
    const zb = -(isNum(b.z) ? b.z : 0);
    if (za !== zb) {
      return za - zb;
    }
    return byKey(a.key, b.key);
  });
  return out;
}

/** The "New highest" line of a session: the tag, then each stat with its value. */
function NewLine({items, label, id}: {items: NewHighest[]; label: string; id?: string}): ReactElement | null {
  if (!items.length || !label) {
    return null;
  }
  return (
    <p className="sv-new" id={id}>
      <span className="sv-tag">{label}</span>
      {items.map(n => (
        <span className="sv-new-item" key={n.key}>
          {n.label} <span className="sv-num">{n.text}</span>
        </span>
      ))}
    </p>
  );
}

export function SessionUsualCard({u}: {u: SessionUsual}): ReactElement | null {
  const w = u.words ?? {};
  const rows = useMemo(
    () => ((u.rows ?? []) as UsualRowExtra[]).filter(r => r && r.key),
    [u.rows],
  );
  const ready = u.state === 'ready' && rows.length > 0;
  const filling = u.state === 'filling';
  const [sort, setSort] = useState<SortKey>('rank');
  const tableRef = useRef<HTMLDivElement>(null);
  const band = ready && u.band && str(u.band.label) ? u.band : null;
  const bandKey = band ? str(band.key) || str(band.label) : null;
  const prevBandRef = useRef<string | null>(bandKey);

  useLayoutEffect(() => {
    const prev = prevBandRef.current;
    prevBandRef.current = bandKey;
    if (!prev || !bandKey || prev === bandKey || reducedMotion()) {
      return;
    }
    const el = tableRef.current;
    if (!el || typeof el.animate !== 'function') {
      return;
    }
    const dur = tokenMs(el, '--dur-base', DUR_BASE_MS);
    if (dur <= 0) {
      return;
    }
    const ease = getComputedStyle(el).getPropertyValue('--ease-out').trim() || EASE_OUT;
    const anim = el.animate([{opacity: 0}, {opacity: 1}], {duration: dur, easing: ease});
    return () => anim.cancel();
  }, [bandKey]);

  if (!ready && u.state !== 'thin' && u.state !== 'ready' && !filling) {
    return null;
  }

  const mode = str(u.mode);
  const hasSsl = rows.some(r => Boolean(str(r.ssl_text)) || r.change_side === 'toward' || r.change_side === 'away');
  const solo = mode === '1v1' || (!band && !hasSsl);
  const games = u.games ?? 0;
  const gamesWord = games === 1 ? 'game' : 'games';
  const title = str(w.usual_title) || 'This session and your usual';
  const usualN = isNum(u.n) ? Math.max(0, Math.floor(u.n)) : 0;
  const usualWord = usualN === 1 ? 'game' : 'games';
  const usualDetail = usualN > 0 ? `: your mean over the ${num(usualN, 0)} ${usualWord} before` : '';
  const subtitle = `${num(games, 0)} ${gamesWord} of ${mode} against your usual${usualDetail}.${
    solo ? '' : ' The 10 stats where SSL differs most from the other ranks.'
  }`;

  const leftOut = (u.left_out ?? [])
    .filter(l => l && str(l.mode) && isNum(l.games) && l.games > 0)
    .map(l => fill(l.games === 1 ? w.usual_left_one : w.usual_left_many, {n: num(l.games, 0), mode: str(l.mode)}))
    .filter(Boolean);
  const noReplay = isNum(u.no_replay) && u.no_replay > 0 ? u.no_replay : 0;
  const noReplayLine = noReplay
    ? fill(noReplay === 1 ? w.usual_no_replay_one : w.usual_no_replay_many, {n: num(noReplay, 0)})
    : '';
  if (noReplayLine) {
    leftOut.push(noReplayLine);
  }
  const fillN = u.fill && isNum(u.fill.n) && isNum(u.fill.m) && u.fill.n < u.fill.m ? u.fill : null;
  const fillMode = mode ? `${mode} ` : '';

  const sortOptions: [string, string][] = [];
  if (!solo) {
    if (band) {
      sortOptions.push(['rank', str(band.label)]);
    }
    sortOptions.push(['toward', 'Largest move toward'], ['away', 'Largest move away']);
  }
  const activeSort: SortKey = sortOptions.some(([k]) => k === sort)
    ? sort
    : ((sortOptions[0]?.[0] as SortKey | undefined) ?? 'rank');

  const sorted = useMemo(
    () => (ready && !solo ? sortUsualRows(rows, activeSort) : rows),
    [ready, solo, rows, activeSort],
  );

  // widths: 150/130/130/170/200 px; stat-views.css narrows them when the card is small (the 1000 px window)
  const columns: LedgerColumn[] = [
    {key: 'session', head: 'This session', width: 'var(--sv-w-session,150px)'},
    {key: 'usual', head: 'Usual', width: 'var(--sv-w-usual,130px)'},
    {key: 'change', head: 'Change', width: 'var(--sv-w-change,130px)'},
  ];
  // The picked rank SSL is the fixed SSL column (its band key, stat_views._picked_band): no
  // second SSL column; the sort keeps its one "SSL" entry (rank gap to the picked rank)
  const rankColumn = !solo && band !== null && str(band.key) !== 'ssl';
  if (rankColumn) {
    columns.push({key: 'rank', head: str(band.label), width: 'var(--sv-w-rank,170px)', colour: 'rank'});
  }
  if (!solo) {
    columns.push({key: 'ssl', head: 'SSL', width: 'var(--sv-w-ssl,200px)', colour: 'ssl'});
  }

  const ledgerRows: LedgerRow[] = sorted.map(row => {
    const name = str(row.short) || row.label;
    const rawChange = changeText(row.change_text);
    let changeCell: LedgerCell | null = null;
    if (row.change === 0) {
      changeCell = {text: 'same', tone: 'same'};
    } else if (solo) {
      changeCell = rawChange ? {text: rawChange, tone: 'none'} : null;
    } else if (row.change_side === 'same') {
      changeCell = rawChange ? {text: rawChange, tone: 'same'} : {text: 'same', tone: 'same'};
    } else if (row.change_side === 'toward' || row.change_side === 'away') {
      changeCell = rawChange ? {text: rawChange, tone: row.change_side} : null;
    } else {
      changeCell = rawChange ? {text: rawChange, tone: 'none'} : null;
    }
    const cells: Record<string, LedgerCell | null> = {
      session: row.tonight_text ? {text: str(row.tonight_text), big: true} : null,
      usual: row.usual_text ? {text: str(row.usual_text), quiet: true} : null,
      change: changeCell,
    };
    if (rankColumn) {
      cells.rank = row.band_text ? {text: str(row.band_text), quiet: true} : null;
    }
    if (!solo) {
      const sslText = str(row.ssl_text);
      cells.ssl = sslText ? {text: sslText, quiet: true, word: str(row.ssl_word) || undefined} : null;
    }
    return {key: row.key, name, cells};
  });

  return (
    <Card className="sv sv-usual" id="s-usual" padding={5} elevation="none">
      <div className="sv-head">
        <h2 className="sv-h">{title}</h2>
        {ready ? <p className="sv-legend">{subtitle}</p> : null}
        {leftOut.length && !filling ? (
          <p className="sv-legend sv-left" id="s-usual-left">
            {leftOut.join(' ')}
          </p>
        ) : null}
        {fillN ? (
          <p className="sv-legend sv-fill" id="s-usual-fill" role="status">
            {`Stats for ${num(fillN.n, 0)} of ${num(fillN.m, 0)} ${fillMode}games${fillN.filling ? ' so far' : ''}`}
          </p>
        ) : null}
      </div>
      {ready ? (
        <>
          {!solo && sortOptions.length > 0 ? (
            <div className="sv-sort" id="s-usual-sort-row">
              <span className="sv-sort-l">Sort</span>
              <Seg
                id="s-usual-sort"
                label="Sort"
                attr="sort"
                className="sv-seg"
                options={sortOptions}
                value={activeSort}
                onPick={v => setSort(v as SortKey)}
              />
            </div>
          ) : null}
          <div className="sv-ledger-wrap" ref={tableRef}>
            <Ledger id="s-usual-table" label={title} columns={columns} rows={ledgerRows} rowHeight={52} />
          </div>
        </>
      ) : filling ? null : (
        <p className="sv-none" id="s-usual-thin">
          {fill(w.usual_thin, {need: num(u.need ?? 10, 0), mode, n: num(u.n ?? 0, 0)})}
        </p>
      )}
      {ready && !solo ? (
        <p className="sv-foot" id="s-usual-foot">
          <span className="sv-foot-toward">Green:</span> moved the way SSL sits.{' '}
          <span className="sv-foot-away">Red:</span> moved the other way. Grey: about the same as your usual.
        </p>
      ) : null}
      <NewLine items={(u.new ?? []).filter(n => n && n.key)} label={str(w.new_highest)} id="s-usual-new" />
    </Card>
  );
}

// ---- Home: the latest match's new highest

export function NewHighestTag({items, label}: {items: NewHighest[] | null | undefined; label: string}): ReactElement | null {
  const list = (items ?? []).filter(n => n && n.key);
  if (!list.length || !label) {
    return null;
  }
  return (
    <p className="sv-new sv-new-home" id="latest-new">
      <span className="sv-tag">{label}</span>
      {list.map(n => (
        <span className="sv-new-item" key={n.key}>
          {n.label} <span className="sv-num">{n.text}</span>
        </span>
      ))}
    </p>
  );
}
