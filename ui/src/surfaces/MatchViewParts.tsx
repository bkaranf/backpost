// Small parts the match view's tabs share: a caption of parts, the meter, the minute
// axis and the goal pins over a chart, the boost chart itself, a rank emblem, a section card and the
// "Other player" drop-down.
import {Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState, type FocusEvent, type KeyboardEvent, type PointerEvent, type ReactElement, type ReactNode} from 'react';
import {Card} from '@astryxdesign/core/Card';
import {Chart, boostOption, type BoostMark, type Palette} from './MatchViewChart';
import {clockOf, num, share, str, teamOf, type MvFlowGoal} from './MatchViewModel';

/** A caption of parts: separate spans with a gap, never a middle dot. */
export function Parts({list, className, id}: {list: (string | null | undefined | false)[]; className?: string; id?: string}): ReactElement | null {
  const parts = list.filter((part): part is string => !!part);
  if (parts.length === 0 && !id) {
    return null;
  }
  return (
    <span id={id} className={`mv-parts${className ? ` ${className}` : ''}`}>
      {parts.map((part, i) => (
        <span key={i}>{part}</span>
      ))}
    </span>
  );
}

/** A section of a tab: its title, the line beside it, its body. An `aside` (the Match flow's picker) stands
 * on the title's line at the right; the hint then runs under both. `hintId` is the hint's id. */
export function Section({title, titleId, hint, hintId, aside, children, className, id}: {title: string; titleId?: string; hint?: ReactNode; hintId?: string; aside?: ReactNode; children: ReactNode; className?: string; id?: string}): ReactElement {
  return (
    <Card className={`mv mv-sect${className ? ` ${className}` : ''}`} id={id} padding={5} elevation="none">
      <div className={aside ? 'mv-sect-h mv-sect-h-side' : 'mv-sect-h'}>
        <h2 className="mv-h" id={titleId}>
          {title}
        </h2>
        {aside ?? null}
        {hint ? (
          <p className="mv-sect-hint" id={hintId}>
            {hint}
          </p>
        ) : null}
      </div>
      {children}
    </Card>
  );
}

/**
 * The bar is the player's value, the tick the reference (each 0..1 as stored); `own` is your own rank's median, a
 * small triangle under the track. The bar is always neutral.
 */
export function Meter({bar, tick, own, tickTitle, ownTitle}: {bar: unknown; tick?: unknown; own?: unknown; tickTitle?: string; ownTitle?: string}): ReactElement {
  return (
    <span className="mv-meter" aria-hidden="true">
      <b style={{width: share(bar)}} />
      {tick != null ? <i style={{left: share(tick)}} title={tickTitle} /> : null}
      {own != null ? <span className="mv-meter-own" style={{left: share(own)}} title={ownTitle} /> : null}
    </span>
  );
}

/** Each rank band's code on its chip. */
const BAND_CODES: Record<string, string> = {
  bronze: 'B',
  silver: 'S',
  gold: 'G',
  platinum: 'P',
  diamond: 'D',
  champion: 'C',
  'grand-champion': 'GC',
  ssl: 'SSL',
};

/** A rank band chip: the band colour (match-view.css) and its code; decorative, the band's name stands beside it. */
export function Emblem({band}: {band: string}): ReactElement {
  const base = band.replace(/-[123]$/, '');
  const known = Object.prototype.hasOwnProperty.call(BAND_CODES, base) ? base : 'unknown';
  // the code sits in an inline block: the own band button's underline does not reach into it
  return (
    <span className="mv-emblem" data-chip-band={known} aria-hidden="true">
      <span>{BAND_CODES[known] ?? '?'}</span>
    </span>
  );
}

/** Each minute's label at its own clock on the chart's scale; the first starts at the edge, a last one ends there. */
export function Axis({length}: {length: number}): ReactElement {
  const total = Math.max(num(length) || 300, 1);
  const marks: ReactElement[] = [];
  for (let s = 0; s <= total + 0.5; s += 60) {
    const at = Math.min(s / total, 1);
    marks.push(
      <span className={s === 0 ? 'a0' : at >= 0.999 ? 'a1' : undefined} style={{left: `${(at * 100).toFixed(3)}%`}} key={s}>
        {clockOf(s)}
      </span>,
    );
  }
  return (
    <div className="mv-axis axisx" aria-hidden="true">
      {marks}
    </div>
  );
}

const PIN_ROWS = 2;
const PIN_GAP = 6;
const PIN_ROW_H = 18;

/**
 * The goals' clocks and scorer names over a chart, each at its own second. A label near an edge stays inside the box;
 * one that would run into the label before it moves to the second row; if the full label still does not fit, it falls
 * back to clock-only before being hidden (its mark stays on the chart).
 */
export function Pins({id, goals, length}: {id?: string; goals: MvFlowGoal[]; length: number}): ReactElement {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [placed, setPlaced] = useState<{left: number; row: number; clockOnly: boolean}[]>([]);
  const total = Math.max(num(length) || 300, 1);
  const sig = goals.map(g => `${num(g.s)}:${str(g.pin)}:${str(g.name)}`).join('|');
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) {
      return undefined;
    }
    setWidth(el.clientWidth);
    const watch = new ResizeObserver(() => setWidth(el.clientWidth));
    watch.observe(el);
    return () => watch.disconnect();
  }, []);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || !width) {
      return;
    }
    const spans = [...el.children] as HTMLElement[];
    const ends: number[] = [];
    const out: {left: number; row: number; clockOnly: boolean}[] = goals.map(() => ({left: 0, row: PIN_ROWS, clockOnly: false}));
    goals
      .map((g, i) => [num(g.s), i] as const)
      .sort((a, b) => a[0] - b[0])
      .forEach(([s, i]) => {
        const span = spans[i];
        const nameEl = span?.querySelector<HTMLElement>('.mv-pin-name');
        const prevDisplay = nameEl ? nameEl.style.display : '';
        if (nameEl) {
          nameEl.style.display = 'inline';
        }
        const fullW = span?.offsetWidth ?? 0;
        const nameW = nameEl?.offsetWidth ?? 0;
        const clockW = nameEl ? Math.max(0, fullW - nameW - 4) : fullW;
        if (nameEl) {
          nameEl.style.display = prevDisplay;
        }
        const tryFit = (w: number): {left: number; row: number} => {
          const left = Math.max(0, Math.min(width - w, (s / total) * width - w / 2));
          let row = 0;
          while (row < PIN_ROWS && ends[row] !== undefined && left < (ends[row] ?? 0) + PIN_GAP) {
            row += 1;
          }
          return {left, row};
        };
        const full = tryFit(fullW);
        if (full.row < PIN_ROWS) {
          out[i] = {...full, clockOnly: false};
          ends[full.row] = full.left + fullW;
        } else if (nameEl && clockW < fullW) {
          const compact = tryFit(clockW);
          out[i] = {...compact, clockOnly: compact.row < PIN_ROWS};
          if (compact.row < PIN_ROWS) {
            ends[compact.row] = compact.left + clockW;
          }
        } else {
          out[i] = {...full, clockOnly: false};
        }
      });
    setPlaced(out);
    // `sig` stands for the goals: the same clocks place the same way
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sig, total, width]);
  const rows = Math.max(1, ...placed.filter(p => p.row < PIN_ROWS).map(p => p.row + 1));
  return (
    <div id={id} className="mv-pins pins" style={{height: 4 + rows * PIN_ROW_H}} ref={box} aria-hidden="true">
      {goals.map((g, i) => {
        const at = placed[i];
        const team = teamOf(g.team);
        const shown = at && at.row < PIN_ROWS;
        const scorer = str(g.name);
        const hideName = Boolean(at?.clockOnly);
        return (
          <span
            className={team ? `mv-${team}` : undefined}
            title={scorer ? `${str(g.pin)} ${scorer}` : str(g.pin) || undefined}
            // A label left out keeps its box (never `hidden`): the next placing measures its width
            style={shown ? {left: at.left, top: 2 + at.row * PIN_ROW_H} : {left: at ? at.left : `${(num(g.s) / total) * 100}%`, top: 2, visibility: 'hidden'}}
            key={i}
          >
            {str(g.pin)}
            {scorer ? (
              <em className="mv-pin-name" style={hideName ? {display: 'none'} : undefined}>
                {scorer}
              </em>
            ) : null}
          </span>
        );
      })}
    </div>
  );
}

interface BoostChartProps {
  id: string;
  label: string;
  series: [number, number | null][];
  length: number;
  goals: BoostMark[];
  zero?: [number, number][] | null;
  area?: boolean;
  className?: string;
  /** The tooltip's word for the value: "boost" (the default), "average boost" for a team's line. */
  word?: string;
  /** Whose line it is ("you", "own-team", "other-team", "player"), as data-who for the page checks. */
  who?: string;
}

/** The clock of the series point nearest to `at` (seconds), as the chart's tooltip picks it; `at` when there is none. */
function nearest(series: [number, number | null][], at: number): number {
  let best = at;
  let gap = Infinity;
  for (const [s] of series) {
    const d = Math.abs(num(s) - at);
    if (d < gap) {
      gap = d;
      best = num(s);
    }
  }
  return best;
}

/** Boost held over the match clock (MatchViewChart boostOption), in a box as wide as its column. The chart
 * takes no click since the Goals tab left (its click to a second and the shown goal's mark went
 * with it), so no hand and no crosshair. Its hover cue: the tooltip (the clock and the boost) and a 1 px guide line at
 * the point the tooltip names, which fades in and out in --dur-fast with --ease-out, as the other state changes
 * (match-view.css .mv-guide; the chart's own axis line shows at once, so it is off). */
export function BoostChart({id, label, series, length, goals, zero, area, className, word = 'boost', who}: BoostChartProps): ReactElement {
  const total = Math.max(num(length) || 300, 1);
  const build = useCallback((p: Palette) => boostOption(p, series, total, goals, zero ?? null, !!area, word), [series, total, goals, zero, area, word]);
  const guide = useRef<HTMLElement | null>(null);
  const move = (event: PointerEvent<HTMLDivElement>): void => {
    const line = guide.current;
    const width = event.currentTarget.clientWidth;
    if (!line || !width) {
      return;
    }
    const at = nearest(series, ((event.clientX - event.currentTarget.getBoundingClientRect().left) / width) * total);
    line.style.transform = `translateX(${Math.round(Math.max(0, Math.min(1, at / total)) * (width - 1))}px)`;
    line.dataset.on = 'true';
  };
  const leave = (): void => {
    if (guide.current) {
      guide.current.dataset.on = 'false';
    }
  };
  return (
    <div className="mv-guide-box" onPointerMove={move} onPointerLeave={leave}>
      <Chart id={id} className={className} label={label} build={build} facts={{...(who ? {who} : {}), points: series.length, goals: goals.length, zero: (zero ?? []).length}} />
      <i className="mv-guide" ref={guide} aria-hidden="true" />
    </div>
  );
}

// ---- The "Other player" drop-down. Shared: All stats draws it with the id prefix "as" (#as-other,
// #as-other-list), the match flow with "ov". A pill-shaped button; a click, Enter, Space or Down opens the
// list of names under it. Up and Down move (no wrap), Home and End jump, Enter, Space or a click pick; Escape, a click
// outside or the focus leaving close it with no pick. No mark on the button (no ">" or triangle: owner rule). Every
// key it takes is prevented, so the match view's own keys (controller.ts matchKeys: Left, Right, Escape) skip it.
// The list hangs from the host's row, not from the button's box: the host gives the row `position: relative`, and the
// part writes the button's place into --pop-left, --pop-right and --pop-top on the list as it opens (the default list
// hangs left, under the button; a right-hung class reads --pop-right). So the button's box never holds the wider list.

/** One name of the list: its key, the name as React text, its team ("blue" or "orange") for the dot. */
export interface OtherName {
  key: string;
  name: string;
  side: '' | 'blue' | 'orange';
  /** Draws a subtle horizontal divider above this entry in the open list. */
  dividerBefore?: boolean;
}

export interface OtherPickProps {
  /** The ids' prefix: `${idPrefix}-other` (the button), `${idPrefix}-other-list` (the list). */
  idPrefix: string;
  names: OtherName[];
  /** The picked name's key; null or a key not in `names`: none of them is picked (the button reads `placeholder`). */
  picked: string | null;
  onPick(key: string): void;
  /** The button's own classes beside backpost-plain backpost-row mv-seg-b mv-as-other. */
  className?: string;
  /** The list's own class beside mv-as-pop (its place: hung left or right). */
  popClass?: string;
  /** The picked name is also the button's title (the Match flow caps the button at 220 px). */
  titled?: boolean;
  /** Accessible name of the listbox (defaults to "Other player"). */
  listLabel?: string;
  /** Button label when nothing is picked (defaults to "Other player"). */
  placeholder?: string;
  /** Whether the button sets `aria-pressed` when a value is picked (defaults to true). */
  pressable?: boolean;
}

const OPEN_KEYS = new Set(['ArrowDown']);
const LIST_KEYS = new Set(['Escape', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'Enter', ' ', 'ArrowLeft', 'ArrowRight']);

export function OtherPick({
  idPrefix,
  names,
  picked,
  onPick,
  className,
  popClass,
  titled,
  listLabel = 'Other player',
  placeholder = 'Other player',
  pressable = true,
}: OtherPickProps): ReactElement {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLSpanElement | null>(null);
  const pop = useRef<HTMLDivElement | null>(null);
  const button = useRef<HTMLButtonElement | null>(null);
  const at = names.findIndex(n => n.key === picked);
  const shown = at >= 0 ? names[at]! : null;
  const options = (): HTMLButtonElement[] => [...(pop.current?.querySelectorAll<HTMLButtonElement>('[role="option"]') ?? [])];
  useLayoutEffect(() => {
    if (!open) {
      return;
    }
    const list = pop.current;
    const b = button.current;
    const row = b?.offsetParent as HTMLElement | null | undefined;
    if (list && b) {
      list.style.setProperty('--pop-left', `${b.offsetLeft}px`);
      list.style.setProperty('--pop-right', `${row ? row.clientWidth - b.offsetLeft - b.offsetWidth : 0}px`);
      list.style.setProperty('--pop-top', `${b.offsetTop + b.offsetHeight + 4}px`);
      list.style.setProperty('--pop-min', `${b.offsetWidth}px`);
    }
    list?.scrollIntoView?.({block: 'nearest'});
    options()[Math.max(0, at)]?.focus();
    // the focus goes to the picked name (else the first) once, as the list opens
  }, [open]);
  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const outside = (event: Event): void => {
      if (box.current && !box.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('pointerdown', outside, true);
    return () => document.removeEventListener('pointerdown', outside, true);
  }, [open]);
  const close = (refocus: boolean): void => {
    setOpen(false);
    if (refocus) {
      button.current?.focus();
    }
  };
  const pick = (key: string): void => {
    close(true);
    onPick(key);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLSpanElement>): void => {
    if (!open) {
      if (event.target === button.current && OPEN_KEYS.has(event.key)) {
        event.preventDefault();
        setOpen(true);
      }
      return;
    }
    if (!LIST_KEYS.has(event.key)) {
      return;
    }
    event.preventDefault();
    const list = options();
    const here = list.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === 'Escape') {
      close(true);
    } else if (event.key === 'Enter' || event.key === ' ') {
      const name = names[here];
      if (name) {
        pick(name.key);
      }
    } else if (event.key === 'ArrowUp' || event.key === 'ArrowDown' || event.key === 'Home' || event.key === 'End') {
      const next = {ArrowUp: here - 1, ArrowDown: here + 1, Home: 0, End: list.length - 1}[event.key];
      list[Math.max(0, Math.min(list.length - 1, next))]?.focus();
    }
    // Left and Right are taken and do nothing: no other match opens under an open list
  };
  const onBlur = (event: FocusEvent<HTMLSpanElement>): void => {
    if (open && !(event.relatedTarget instanceof Node && box.current?.contains(event.relatedTarget))) {
      setOpen(false);
    }
  };
  return (
    <span className="mv-as-otherbox" ref={box} onKeyDown={onKeyDown} onBlur={onBlur}>
      <button
        type="button"
        className={['backpost-plain backpost-row mv-seg-b', className, 'mv-as-other'].filter(Boolean).join(' ')}
        id={`${idPrefix}-other`}
        ref={button}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? `${idPrefix}-other-list` : undefined}
        aria-pressed={pressable ? !!shown : undefined}
        title={titled && shown ? shown.name : undefined}
        onClick={() => setOpen(!open)}
      >
        {shown?.side ? <i className={`mv-dot mv-bg-${shown.side}`} aria-hidden="true" /> : null}
        <span>{shown ? shown.name : placeholder}</span>
      </button>
      {open ? (
        <div className={['mv-as-pop', popClass].filter(Boolean).join(' ')} id={`${idPrefix}-other-list`} role="listbox" aria-label={listLabel} ref={pop}>
          {names.map(n => (
            <Fragment key={n.key}>
              {n.dividerBefore ? <div className="mv-as-sep" role="separator" /> : null}
              <button
                type="button"
                role="option"
                className="backpost-plain backpost-row mv-as-opt"
                aria-selected={n.key === picked}
                title={titled ? n.name : undefined}
                tabIndex={-1}
                onClick={() => pick(n.key)}
              >
                {n.side ? <i className={`mv-dot mv-bg-${n.side}`} aria-hidden="true" /> : null}
                <span>{n.name}</span>
              </button>
            </Fragment>
          ))}
        </div>
      ) : null}
    </span>
  );
}
