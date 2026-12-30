// The "Compare with" rank row: a radio group with one button per rank, a dot on the picked one, your own rank tinted,
// plus a second line with "Your lobbies" (the players of your own matches in place of a rank) and the step row
// [ All | I | II | III ] for Gold..Grand Champion in 2v2 and 3v3. Shared by Progress, Session and the match view. The
// rules live in progress.css.
import {useRef, type CSSProperties, type KeyboardEvent, type ReactElement} from 'react';
import type {LobbyChoice, ProgressBand, ProgressBandStep} from '../bridge';
import {replaysText} from '../surfaces/StatSummary';
import {NBSP, num} from '../format';
import {LOBBIES} from './lobbies';
import '../surfaces/progress.css';

const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const str = (value: unknown): string => (typeof value === 'string' ? value : '');

const NBSP3 = `${NBSP}${NBSP}${NBSP}`;
const FULL_MONTHS = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
];

/** Strip trailing exact-rank step ('champion-1' -> 'champion', 'grand-champion-3' -> 'grand-champion'). */
export function baseBand(band: unknown): string {
  if (typeof band !== 'string') {
    return '';
  }
  return band.replace(/-[123]$/, '');
}

/** Format YYYY-MM-DD as "June 2025". */
export function monthYearFull(day: unknown): string {
  const m = /^(\d{4})-(\d\d)-\d\d/.exec(str(day));
  if (!m) {
    return '';
  }
  const month = FULL_MONTHS[Number(m[2]) - 1];
  return month ? `${month} ${m[1]}` : '';
}

/** Format YYYY-MM-DD as "December 14". */
function monthDay(day: unknown): string {
  const m = /^\d{4}-(\d\d)-(\d\d)/.exec(str(day));
  const month = m ? FULL_MONTHS[Number(m[1]) - 1] : undefined;
  return m && month ? `${month} ${Number(m[2])}` : '';
}

/** "Your lobbies: 31 of 50 ranked matches": the choice has no numbers yet. */
const lobbiesShort = (l: LobbyChoice): string =>
  `${l.label}: ${num(l.matches, 0)} of ${num(l.need, 0)} ranked matches`;

function findEntry(rows: ProgressBand[], key: string | null | undefined): (ProgressBand | ProgressBandStep) | null {
  if (!key) {
    return null;
  }
  for (const r of rows) {
    if (r.key === key) {
      return r;
    }
    const step = r.steps?.find(s => s.key === key);
    if (step) {
      return step;
    }
  }
  return null;
}

export function pickedRank(
  rows: ProgressBand[],
  pick: string | null | undefined,
  own: string | null | undefined,
  lobbies?: LobbyChoice | null,
): string | null {
  if (pick && (pick === LOBBIES ? lobbies?.numbers : findEntry(rows, pick))) {
    return pick;
  }
  // no pick and no own rank: no rank is marked (the engine's `compare` fallback, Champion, is not the player's rank)
  if (own) {
    const ownEntry = findEntry(rows, own);
    if (ownEntry && ownEntry.numbers) {
      return own;
    }
    const base = baseBand(own);
    const baseEntry = base && base !== own ? findEntry(rows, base) : null;
    if (baseEntry && baseEntry.numbers) {
      return base;
    }
  }
  return null;
}

/** `whose`: what the picked rank is to you, after the mode ("Diamond III 2v2, your rank at kickoff: ..."). */
export function compareNote(
  rows: ProgressBand[],
  picked: string | null,
  playlist: string,
  whose = '',
  lobbies?: LobbyChoice | null,
): string {
  if (picked === LOBBIES && lobbies) {
    const since = monthDay(lobbies.since);
    const who = `${num(lobbies.players, 0)} other players in your last ${num(lobbies.matches, 0)} ranked matches`;
    return `${lobbies.label} ${playlist}: ${who}${since ? `, since ${since}` : ''}`;
  }
  const entry = findEntry(rows, picked);
  let source = '';
  if (entry && entry.numbers) {
    const from = monthYearFull(entry.dates?.from);
    const to = monthYearFull(entry.dates?.to);
    const label = entry.label.replace(/^Grand Champ\b/i, 'Grand Champion');
    const mode = whose ? `${playlist}, ${whose}` : playlist;
    if (from && to) {
      const count = isNum(entry.replays) ? `${num(entry.replays, 0)} ` : '';
      source = `${label} ${mode}: ${count}ranked matches from ${from} to ${to}`;
    } else if (isNum(entry.replays)) {
      source = `${entry.label} ${mode}: ${replaysText(entry.replays)}`;
    }
  }
  const off = rows.filter(r => !r.numbers).map(r => r.label);
  const none = off.length ? `No ${playlist} numbers yet: ${off.join(', ')}` : '';
  const short = lobbies && !lobbies.numbers ? lobbiesShort(lobbies) : '';
  return [source, none, short].filter(Boolean).join(NBSP3);
}

export interface CompareProps {
  rows: ProgressBand[];
  playlist: string;
  picked: string | null;
  own: string | null;
  onPick(band: string): void;
  idPrefix?: string;
  /** The words of the own rank's buttons ("Diamond, your rank"). */
  ownWords?: string;
  /** The one choice that is no rank; null: no button. */
  lobbies?: LobbyChoice | null;
}

export function CompareRow({
  rows,
  playlist,
  picked,
  own,
  onPick,
  idPrefix = 'pg',
  ownWords = 'your rank',
  lobbies = null,
}: CompareProps): ReactElement {
  const stack = useRef<HTMLDivElement>(null);
  const pickedBase = baseBand(picked);
  const ownBase = baseBand(own);
  // "Your lobbies" stands on the second line, yet it is one more choice of the ranks' group: one pick, one Tab stop,
  // one run of arrow keys
  const on = [...rows.filter(r => r.numbers).map(r => r.key), ...(lobbies?.numbers ? [LOBBIES] : [])];
  const stop = pickedBase && on.includes(pickedBase) ? pickedBase : (on[0] ?? null);

  const pickWhole = (bandKey: string): void => {
    if (bandKey === LOBBIES) {
      if (lobbies?.numbers) {
        onPick(LOBBIES);
      }
      return;
    }
    const row = rows.find(r => r.key === bandKey);
    if (!row || !row.numbers) {
      return;
    }
    // Own rank starts on own step when known; another rank starts on All (whole band)
    if (bandKey === ownBase && own && row.steps?.some(s => s.key === own && s.numbers)) {
      onPick(own);
    } else {
      onPick(bandKey);
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const at = on.indexOf(str((document.activeElement as HTMLElement | null)?.dataset?.band));
    const next = {
      ArrowRight: at + 1,
      ArrowDown: at + 1,
      ArrowLeft: at - 1,
      ArrowUp: at - 1,
      Home: 0,
      End: on.length - 1,
    }[event.key];
    if (at < 0 || next === undefined || on.length === 0) {
      return;
    }
    event.preventDefault();
    const key = on[(next + on.length) % on.length]!;
    pickWhole(key);
    stack.current?.querySelector<HTMLButtonElement>(`[data-band="${key}"]`)?.focus();
  };

  const activeRow = rows.find(r => r.key === pickedBase && r.numbers);
  const steps = activeRow?.steps?.filter(s => s.numbers) ?? [];
  const stepKeys = activeRow && steps.length > 0 ? [activeRow.key, ...steps.map(s => s.key)] : [];
  const stepStop = picked && stepKeys.includes(picked) ? picked : (stepKeys[0] ?? null);

  const onStepKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const at = stepKeys.indexOf(str((document.activeElement as HTMLElement | null)?.dataset?.band));
    const next = {
      ArrowRight: at + 1,
      ArrowDown: at + 1,
      ArrowLeft: at - 1,
      ArrowUp: at - 1,
      Home: 0,
      End: stepKeys.length - 1,
    }[event.key];
    if (at < 0 || next === undefined || stepKeys.length === 0) {
      return;
    }
    event.preventDefault();
    const key = stepKeys[(next + stepKeys.length) % stepKeys.length]!;
    onPick(key);
    event.currentTarget.querySelector<HTMLButtonElement>(`[data-band="${key}"]`)?.focus();
  };

  const mainRow = (
    <div
      className="pg-seg pg-bands"
      role="radiogroup"
      aria-labelledby={`${idPrefix}-cmp-l`}
      aria-owns={lobbies ? `${idPrefix}-lobbies` : undefined}
      id={`${idPrefix}-bands`}
      onKeyDown={onKeyDown}
    >
      {rows.map(r => {
        const isOn = r.numbers;
        const mine = ownBase !== '' && r.key === ownBase;
        const sel = pickedBase !== '' && r.key === pickedBase;
        const noNums = `No ${r.label} ${playlist} numbers yet`;
        const title = mine
          ? isOn
            ? `${r.label}, ${ownWords}`
            : `${r.label}, ${ownWords}. ${noNums}`
          : isOn
            ? undefined
            : noNums;
        return (
          <button
            type="button"
            role="radio"
            className={mine ? 'backpost-plain backpost-row pg-cmp-own' : 'backpost-plain backpost-row'}
            key={r.key}
            data-band={r.key}
            style={{'--cmp-col': `var(--rank-${r.key})`} as CSSProperties}
            aria-checked={sel}
            aria-disabled={isOn ? undefined : true}
            aria-label={title}
            title={title}
            tabIndex={r.key === stop ? 0 : -1}
            onClick={() => pickWhole(r.key)}
          >
            {sel ? <span className="pg-cmp-dot" aria-hidden="true" /> : null}
            <span>{r.label}</span>
          </button>
        );
      })}
    </div>
  );

  const stepsBox = activeRow !== undefined && steps.length > 0 ? (
    <div
      className="pg-seg pg-bands pg-steps"
      role="radiogroup"
      aria-label={`${activeRow.label} ${playlist} rank step`}
      id={`${idPrefix}-steps`}
      onKeyDown={onStepKeyDown}
    >
      <button
        type="button"
        role="radio"
        className={own === activeRow.key ? 'backpost-plain backpost-row pg-cmp-own' : 'backpost-plain backpost-row'}
        data-band={activeRow.key}
        style={{'--cmp-col': `var(--rank-${activeRow.key})`} as CSSProperties}
        aria-checked={picked === activeRow.key}
        tabIndex={activeRow.key === stepStop ? 0 : -1}
        onClick={() => onPick(activeRow.key)}
      >
        {picked === activeRow.key ? <span className="pg-cmp-dot" aria-hidden="true" /> : null}
        <span>All</span>
      </button>
      {steps.map(s => {
        const mine = own === s.key;
        const sel = picked === s.key;
        return (
          <button
            type="button"
            role="radio"
            className={mine ? 'backpost-plain backpost-row pg-cmp-own' : 'backpost-plain backpost-row'}
            key={s.key}
            data-band={s.key}
            style={{'--cmp-col': `var(--rank-${activeRow.key})`} as CSSProperties}
            aria-checked={sel}
            aria-label={mine ? `${s.label}, ${ownWords}` : s.label}
            title={mine ? `${s.label}, ${ownWords}` : s.label}
            tabIndex={s.key === stepStop ? 0 : -1}
            onClick={() => onPick(s.key)}
          >
            {sel ? <span className="pg-cmp-dot" aria-hidden="true" /> : null}
            <span>{s.step}</span>
          </button>
        );
      })}
    </div>
  ) : null;

  const lobbiesOn = picked === LOBBIES;
  const lobbiesOff = lobbies && !lobbies.numbers ? lobbiesShort(lobbies) : undefined;
  const lobbiesBox = lobbies ? (
    <div className="pg-seg pg-bands pg-lobbies" onKeyDown={onKeyDown}>
      <button
        type="button"
        role="radio"
        className="backpost-plain backpost-row"
        id={`${idPrefix}-lobbies`}
        data-band={LOBBIES}
        // the disabled look dims the text to 45%: from the row's grey it would fall under 3:1
        style={{'--cmp-col': lobbiesOff ? 'var(--color-text-primary)' : `var(--rank-${LOBBIES})`} as CSSProperties}
        aria-checked={lobbiesOn}
        aria-disabled={lobbiesOff ? true : undefined}
        aria-label={lobbiesOff}
        title={lobbiesOff}
        tabIndex={stop === LOBBIES ? 0 : -1}
        onClick={() => pickWhole(LOBBIES)}
      >
        {lobbiesOn ? <span className="pg-cmp-dot" aria-hidden="true" /> : null}
        <span>{lobbies.label}</span>
      </button>
    </div>
  ) : null;

  // The stack stays for a rank without steps: a pick that added or removed it would build the rank buttons again, and
  // the keyboard would lose its place.
  return (
    <div className="pg-cmp-stack" ref={stack}>
      {mainRow}
      {lobbiesBox || stepsBox ? (
        <div className="pg-cmp-second">
          {lobbiesBox}
          {stepsBox}
        </div>
      ) : null}
    </div>
  );
}
