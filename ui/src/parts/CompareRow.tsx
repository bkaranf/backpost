// The "Compare with" rank row: one tab per rank, a dot on the picked one, your own rank tinted. Shared by Progress,
// Session and the match view; moved out of Progress.tsx unchanged. The rules live in progress.css.
import type {CSSProperties, KeyboardEvent, ReactElement} from 'react';
import type {ProgressBand} from '../bridge';
import {replaysText} from '../surfaces/StatSummary';
import {NBSP} from '../format';
import '../surfaces/progress.css';

const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const str = (value: unknown): string => (typeof value === 'string' ? value : '');

const NBSP3 = `${NBSP}${NBSP}${NBSP}`;

export function pickedRank(
  rows: ProgressBand[],
  pick: string | null | undefined,
  own: string | null | undefined,
  _compare?: string | null,
): string | null {
  if (pick && rows.some(r => r.key === pick)) {
    return pick;
  }
  // no pick and no own rank: no rank is marked (the engine's `compare` fallback, Champion, is not the player's rank)
  return own && rows.some(r => r.key === own && r.numbers) ? own : null;
}

export function compareNote(rows: ProgressBand[], picked: string | null, playlist: string): string {
  const row = rows.find(r => r.key === picked);
  const thin =
    row && row.numbers && isNum(row.replays) && row.replays >= 50 && row.replays < 100
      ? `${row.label} ${playlist}: ${replaysText(row.replays)}`
      : '';
  const off = rows.filter(r => !r.numbers).map(r => r.label);
  const none = off.length ? `No ${playlist} numbers yet: ${off.join(', ')}` : '';
  return [thin, none].filter(Boolean).join(NBSP3);
}

export interface CompareProps {
  rows: ProgressBand[];
  playlist: string;
  picked: string | null;
  own: string | null;
  onPick(band: string): void;
  idPrefix?: string;
}

export function CompareRow({rows, playlist, picked, own, onPick, idPrefix = 'pg'}: CompareProps): ReactElement {
  const on = rows.filter(r => r.numbers).map(r => r.key);
  const stop = picked && on.includes(picked) ? picked : (on[0] ?? null);
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const at = on.indexOf(str((document.activeElement as HTMLElement | null)?.dataset?.band));
    const next = {ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: on.length - 1}[event.key];
    if (at < 0 || next === undefined || on.length === 0) {
      return;
    }
    event.preventDefault();
    const key = on[(next + on.length) % on.length]!;
    onPick(key);
    event.currentTarget.querySelector<HTMLButtonElement>(`[data-band="${key}"]`)?.focus();
  };
  return (
    <div
      className="pg-seg pg-bands"
      role="tablist"
      aria-labelledby={`${idPrefix}-cmp-l`}
      id={`${idPrefix}-bands`}
      onKeyDown={onKeyDown}
    >
      {rows.map(r => {
        const isOn = r.numbers;
        const mine = r.key === own;
        const sel = r.key === picked;
        const noNums = `No ${r.label} ${playlist} numbers yet`;
        const title = mine
          ? isOn
            ? `${r.label}, your rank`
            : `${r.label}, your rank. ${noNums}`
          : isOn
            ? undefined
            : noNums;
        return (
          <button
            type="button"
            role="tab"
            className={mine ? 'backpost-plain backpost-row pg-cmp-own' : 'backpost-plain backpost-row'}
            key={r.key}
            data-band={r.key}
            style={{'--cmp-col': `var(--rank-${r.key})`} as CSSProperties}
            aria-selected={sel}
            aria-disabled={isOn ? undefined : true}
            aria-label={mine ? `${r.label}, your rank` : undefined}
            title={title}
            tabIndex={r.key === stop ? 0 : -1}
            onClick={() => {
              if (isOn) {
                onPick(r.key);
              }
            }}
          >
            {sel ? <span className="pg-cmp-dot" aria-hidden="true" /> : null}
            <span>{r.label}</span>
          </button>
        );
      })}
    </div>
  );
}
