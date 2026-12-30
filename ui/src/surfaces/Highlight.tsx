// The stat highlight, one look on every surface. A highlight is data only: the stat's label,
// this match's value, the baselines (the owner's own average on the playlist, the rank-band median) and the signed
// differences. Every difference is the Diff part (parts/Diff.tsx): the signed number, coloured
// by the side of the engine's flags (change.ts highlightSide: band_good, else neutral inside the rank's range); the
// difference against the owner's usual is the side 'usual', white. No dot, no ring, no direction word on screen.
// The class hl-good, hl-bad or hl-flat stays on each difference as the engine's flag. No sentence, no advice.
// Three sizes:
//   line   one row (the pill, list rows, Home's lead line): short label, value, "+7.6 vs your usual" (or "vs Champion"
//          with no own baseline). The label is cut with an ellipsis, never the numbers. The font size is the caller's.
//   tile   label, value, a thin bar with two ticks (your usual, band median), then a caption row per baseline.
// The own baseline has one name on every surface, "your usual" (never "avg"); its window is
// the last 20 games on the playlist before the match (highlights.OWN_GAMES), said once where a surface has a legend.
// The band in full ("Grand Champion"); the tile shows no median date.
//   empty  `[]`: one caption; null or absent: nothing.
// Every string from the payload is React text. The engine's numbers are already in display units and rounded
// (backpost/highlights.py match_highlights); this file only lays them out.
import type {CSSProperties, ReactElement} from 'react';
import type {StatHighlight} from '../bridge';
import {num as numText} from '../format';
import {Diff} from '../parts/Diff';
import {inSentence, LOBBIES, theMedian} from '../parts/lobbies';
import {changeText, highlightSide, type DiffSide} from './change';
import './highlight.css';

export const EMPTY_TEXT = 'No stat differed much from your usual.';
/** The own baseline's name. */
export const USUAL = 'Your usual';
/** A band's name in full: "Grand Champ" from older stored payloads reads "Grand Champion". */
export const bandFull = (label: string): string => label.trim().replace(/^Grand Champ\b/i, 'Grand Champion');

const RANK_SLUGS = new Set(['bronze', 'silver', 'gold', 'platinum', 'diamond', 'champion', 'grand-champion', 'ssl', LOBBIES]);
/** The rank's colour (or your lobbies' colour) for the marks under an element: --band-colour as its token; no known rank:
 * the token's default. */
export const bandStyle = (band: unknown): CSSProperties | undefined => {
  if (typeof band !== 'string') {
    return undefined;
  }
  const base = band.replace(/-[123]$/, '');
  return RANK_SLUGS.has(base) ? ({'--band-colour': `var(--rank-${base})`} as CSSProperties) : undefined;
};

const str = (value: unknown): string => (typeof value === 'string' ? value : typeof value === 'number' && Number.isFinite(value) ? numText(value, null) : '');
const num = (value: unknown): number | null => (typeof value === 'number' && Number.isFinite(value) ? value : null);
const flag = (value: unknown): boolean | null => (value === true ? true : value === false ? false : null);
/** A signed difference in the one form (change.ts): the true minus, a percent stat's change bare ("+4"). */
const signed = (value: unknown): string => changeText(str(value));

/**
 * The payload's highlight list as the surfaces read it: null when the field is null, absent or not a list (an old
 * match, an engine fault: draw nothing); else the entries that carry a label and a value, in the engine's order.
 */
export function highlightsOf(value: unknown): StatHighlight[] | null {
  if (!Array.isArray(value)) {
    return null;
  }
  return value.filter(
    (h): h is StatHighlight =>
      !!h && typeof h === 'object' && (str((h as StatHighlight).label) !== '' || str((h as StatHighlight).short) !== '') && str((h as StatHighlight).value_text) !== '',
  );
}

/** The class of a difference by its flag (data, no colour): good, bad, or flat when the flag is null. */
export function toneOf(good: boolean | null): string {
  return good === true ? 'hl-good' : good === false ? 'hl-bad' : 'hl-flat';
}

/** The one difference a line shows: against the own average, else against the band median; null with neither.
 * `side` is the side the part draws (the engine's); `against` is the spoken reference of the Diff. */
export function lineDiff(h: StatHighlight): {text: string; ref: string; good: boolean | null; side: DiffSide; against: string} | null {
  const own = signed(h.own_diff_text);
  if (own && h.own_mean_text != null) {
    return {text: own, ref: 'vs your usual', good: flag(h.own_good), side: 'usual', against: 'your usual'};
  }
  const band = signed(h.band_diff_text);
  if (band && h.band_median_text != null) {
    const name = bandFull(str(h.band_label)) || 'rank';
    return {text: band, ref: `vs ${inSentence(name)}`, good: flag(h.band_good), side: highlightSide(h), against: theMedian(name)};
  }
  return null;
}

/** The plain words of a line for aria-label and title: "Boost per minute 412/min, +38/min vs your usual". */
export function lineText(h: StatHighlight): string {
  const diff = lineDiff(h);
  const label = str(h.label) || str(h.short);
  return `${label} ${str(h.value_text)}${diff ? `, ${diff.text} ${diff.ref}` : ''}`;
}

/** The line size: one row. The caller sets the font size (pill 14, list rows 14, Home 24). */
export function HighlightLine({h, id, className}: {h: StatHighlight; id?: string; className?: string}): ReactElement {
  const diff = lineDiff(h);
  const label = str(h.short) || str(h.label);
  return (
    <span id={id} className={['hl-line', className].filter(Boolean).join(' ')} data-key={str(h.key)} title={lineText(h)}>
      {/* the spaces between the parts are for the text a reader or a copy takes; the flex row draws its own gaps */}
      <span className="hl-label">{label}</span>{' '}
      <span className="hl-value">{str(h.value_text)}</span>
      {diff ? (
        <>
          {' '}
          <span className="hl-cmp">
            <Diff className={`hl-diff ${toneOf(diff.good)}`} text={diff.text} side={diff.side} against={diff.against} />{' '}
            <span className="hl-ref" aria-hidden="true">{diff.ref}</span>
          </span>
        </>
      ) : null}
    </span>
  );
}

/** Where a number sits on the tile's bar, 0..1: the scale runs from 0 to the largest of the three numbers plus a fifth. */
function scale(h: StatHighlight): ((v: number | null) => number | null) | null {
  const all = [num(h.value), num(h.own_mean), num(h.band_median)].filter((v): v is number => v !== null);
  if (num(h.value) === null || all.some(v => v < 0)) {
    return null;
  }
  const top = Math.max(...all) * 1.2;
  return top > 0 ? v => (v === null ? null : Math.max(0, Math.min(1, v / top))) : null;
}

/** The tile size: label, value, the bar with its two ticks, a caption row per baseline. */
export function HighlightTile({h}: {h: StatHighlight}): ReactElement {
  const at = scale(h);
  const bar = at ? at(num(h.value)) : null;
  const ownMean = h.own_mean_text != null ? num(h.own_mean) : null;
  const bandMedian = h.band_median_text != null ? num(h.band_median) : null;
  const ownTick = at && ownMean !== null ? at(ownMean) : null;
  const bandTick = at && bandMedian !== null ? at(bandMedian) : null;
  const ownN = num(h.own_n);
  const own = h.own_mean_text != null && str(h.own_mean_text) !== '';
  const band = h.band_median_text != null && str(h.band_median_text) !== '';
  const bandName = bandFull(str(h.band_label)) || 'Rank';
  // three tiles share a 1,000 px window: the caption takes one word there, its title says the name in full
  const bandShort = h.band === LOBBIES ? 'Lobbies' : bandName;
  // Every tile names a stat by its tile name (stat_list `short`, as the line and the stat tiles beside it); the
  // full name is the title.
  const label = str(h.short) || str(h.label);
  return (
    <li className="hl-tile" data-key={str(h.key)} aria-label={lineText(h)} style={bandStyle(h.band)}>
      <span className="hl-tile-label" title={str(h.label) || label}>
        {label}
      </span>
      <span className="hl-tile-value">{str(h.value_text)}</span>
      {bar !== null ? (
        <span className="hl-meter" aria-hidden="true">
          <b style={{width: `${bar * 100}%`}} />
          {ownTick !== null ? <i className="hl-tick-own" style={{left: `${ownTick * 100}%`}} /> : null}
          {bandTick !== null ? <i className="hl-tick-band" style={{left: `${bandTick * 100}%`}} /> : null}
        </span>
      ) : null}
      {own ? (
        <span className="hl-row hl-row-own" title={`${USUAL} ${str(h.own_mean_text)}${ownN ? `, your last ${numText(ownN, 0)} ${ownN === 1 ? 'match' : 'matches'}` : ''} ${signed(h.own_diff_text)}`}>
          <i className="hl-key hl-tick-own" aria-hidden="true" />
          <span className="hl-row-name">{USUAL}</span>
          <span className="hl-row-num">{str(h.own_mean_text)}</span>
          <Diff className={`hl-diff ${toneOf(flag(h.own_good))}`} text={h.own_diff_text} side="usual" against="your usual" />
        </span>
      ) : null}
      {band ? (
        <span className="hl-row hl-row-band" title={`${bandName} median ${str(h.band_median_text)} ${signed(h.band_diff_text)}`}>
          <i className="hl-key hl-tick-band" aria-hidden="true" />
          <span className="hl-row-name">{bandShort}</span>
          <span className="hl-row-num">{str(h.band_median_text)}</span>
          <Diff className={`hl-diff ${toneOf(flag(h.band_good))}`} text={h.band_diff_text} side={highlightSide(h)} against={theMedian(bandName)} />
        </span>
      ) : null}
    </li>
  );
}

/**
 * Up to `max` tiles in one row; `[]` shows the empty caption; null draws nothing. The list's class names the count
 * (hl-n1, hl-n2, hl-n3), so a surface can size the row.
 */
export function HighlightTiles({list, max = 3, id}: {list: StatHighlight[] | null; max?: number; id?: string}): ReactElement | null {
  if (list === null) {
    return null;
  }
  if (list.length === 0) {
    return <HighlightEmpty id={id} />;
  }
  const shown = list.slice(0, max);
  return (
    <ul id={id} className={`hl-tiles hl-n${shown.length}`} aria-label="Stat highlights">
      {shown.map((h, i) => (
        <HighlightTile key={`${i}-${str(h.key)}`} h={h} />
      ))}
    </ul>
  );
}

/** The empty size: one caption. */
export function HighlightEmpty({id}: {id?: string}): ReactElement {
  return (
    <p id={id} className="hl-empty">
      {EMPTY_TEXT}
    </p>
  );
}
