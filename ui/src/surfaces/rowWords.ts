// The spoken name of a match row. A Matches row, a rail item and a
// Home recent row are one button each, so their name was their text: a result letter and bare numbers ("W 3-2 21:14
// game 4 Ranked 3v3 412 1 0 2 3"; the names of the last four were only in `title`, which no key reaches). Each row's
// aria-label says the same facts in words, in the order the row shows them. Stats only.
// tests/test_match_list_access.py runs this file under Node's type stripping: it imports .ts files only;
// tests/test_match_list_access_slow.py reads the drawn labels.
// A Matches row no longer holds the score or G A Sv Sh (no kept stat); it says
// its stat highlight line (lineParts, lineText: the one copy of the line's words, Matches.tsx draws the same parts).
// The line shows the signed number alone, coloured by the engine's side (change.ts
// highlightSide); the direction words stand only in the spoken name (lineSpoken, change.ts diffWords).
import type {MatchRow, StatHighlight} from '../bridge';
import {num} from '../format';
import {gameLabel} from '../gameLabel';
import {changeText, diffWords, highlightSide, type DiffSide} from './change';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');

/** The result in words for a name or a hover (the one copy: Home's mark title uses it too). A lost match is
 * "No result" (Lost.tsx NO_RESULT; this file imports .ts only), never a win or a loss. */
export function resultWord(m: MatchRow, lost: boolean): string {
  return lost ? 'No result' : m.result === 'Abandoned' ? 'Abandoned' : m.result === 'Win' ? 'Win' : 'Loss';
}

/** The parts of a row's stat highlight line (its text line form): name and value; against the band,
 * the engine's signed difference alone ("+6", "−5", "0"), its side (change.ts highlightSide: the engine's range rule)
 * and the band by name and value ("vs Grand Champ 526"); without a band (1v1) the usual ("Your last 20
 * 42%"). Null when there is no highlight, or neither a band nor a usual (the line is empty). */
export interface LineParts {
  name: string;
  value: string;
  diff: string | null;
  side: DiffSide;
  ref: string | null;
  usual: string | null;
}

const SHOWN_ZERO = /^0(?:\.0+)?(?:\s[^\s\d]+)?$/;
const isZeroDiff = (n: unknown, text: string): boolean => n === 0 || SHOWN_ZERO.test(text);

export function lineParts(h: StatHighlight | null | undefined): LineParts | null {
  if (!h || typeof h !== 'object') {
    return null;
  }
  const name = str(h.short) || str(h.label);
  const value = str(h.value_text);
  const d = h.band_diff;
  const diff = changeText(h.band_diff_text);
  const hasBand = !!(str(h.band_label) && str(h.band_median_text) && typeof d === 'number' && diff);
  if (hasBand && !isZeroDiff(d, diff)) {
    return {name, value, diff, side: highlightSide(h), ref: `vs ${str(h.band_label)} ${str(h.band_median_text)}`, usual: null};
  }
  const ownDiff = changeText(h.own_diff_text);
  if (str(h.own_mean_text) && typeof h.own_diff === 'number' && ownDiff && !isZeroDiff(h.own_diff, ownDiff)) {
    return {name, value, diff: ownDiff, side: 'usual', ref: `vs your usual ${str(h.own_mean_text)}`, usual: null};
  }
  if (hasBand) {
    return {name, value, diff, side: highlightSide(h), ref: `vs ${str(h.band_label)} ${str(h.band_median_text)}`, usual: null};
  }
  if (str(h.own_mean_text)) {
    return {name, value, diff: null, side: 'none', ref: null, usual: `Your last 20 ${str(h.own_mean_text)}`};
  }
  return null;
}

/** The line as one text, as it shows: the row's hover ("Boost stolen 168 −358 vs Grand Champ 526"). */
export function lineText(h: StatHighlight | null | undefined): string {
  const p = lineParts(h);
  return p ? [p.name, p.value, p.diff, p.diff != null ? p.ref : p.usual].filter(Boolean).join(' ') : '';
}

/** The line as a screen reader speaks it: "Boost stolen 168, 358 under the Grand Champ median of 526"; a zero
 * "level with the Grand Champ median of 18"; an own-usual fallback "0.03 s under your usual of 0.14 s". Usual only,
 * or a difference with no sign: the line as it shows. */
export function lineSpoken(h: StatHighlight | null | undefined): string {
  const p = lineParts(h);
  if (!p || p.diff == null || !h) {
    return lineText(h);
  }
  if (p.side === 'usual') {
    const words = diffWords(p.diff, 'your usual');
    return words ? `${p.name} ${p.value}, ${words} of ${str(h.own_mean_text)}` : lineText(h);
  }
  const words = diffWords(p.diff, `the ${str(h.band_label)} median`);
  return words ? `${p.name} ${p.value}, ${words} of ${str(h.band_median_text)}` : lineText(h);
}

/** A live-only or lost row's line: the lost match's fact line, or the live note with "Ended early" before it. */
export function noteLine(m: MatchRow, lost: boolean, note: string): string {
  if (lost || !m.ended_early) {
    return note;
  }
  return note ? `Ended early · ${note}` : 'Ended early';
}

/** A Matches table row, in the order it shows: "Win 3-2, 21:14, game 4, Ranked 3v3, Boost stolen 168, 358 under the
 * Grand Champ median of 526". A live-only or lost row reads its note line; a replay row with a note reads its note
 * (`note`: Matches.tsx TableRow's note): an abandoned game its note alone, a short game its highlight line, then
 * its note line ("Ended early" before it where the live report set it). */
export function matchRowName(m: MatchRow, lost: boolean, note: string): string {
  const live = m.replay === false;
  const replayNote = str(note) || str(m.note);
  const spoken = lineSpoken(m.highlight);
  return [
    [resultWord(m, lost), str(m.score)].filter(Boolean).join(' '),
    str(m.time),
    m.n != null ? `game ${num(m.n, 0)}` : live ? 'live' : '',
    gameLabel(m),
    live || lost ? noteLine(m, lost, note) : spoken || (replayNote ? noteLine(m, lost, replayNote) : ''),
    !live && !lost && spoken && replayNote ? noteLine(m, lost, replayNote) : '',
  ].filter(Boolean).join(', ');
}

/** A rail item, in the order it shows: "Win 3-2, 21:14, 3v3, game 4". A live-only item reads "Ended early" (when so; a
 * lost one's "No result" is its result word) and its note (`note`: Matches.tsx RailItem's note) where a replay item
 * reads its game. */
export function railRowName(m: MatchRow, lost: boolean, note: string): string {
  const live = m.replay === false;
  return [
    [resultWord(m, lost), str(m.score)].filter(Boolean).join(' '),
    str(m.time),
    str(m.mode),
    !lost && live && m.ended_early ? 'Ended early' : '',
    live ? note : '',
    !live && m.n != null ? `game ${num(m.n, 0)}` : '',
  ].filter(Boolean).join(', ');
}

/** A Home recent row, in the order it shows: "21:17, Win 3-2, Ranked 3v3" (`when`: the row's time or date text). */
export function recentRowName(m: MatchRow, when: string, lost: boolean): string {
  return [when, [resultWord(m, lost), str(m.score)].filter(Boolean).join(' '), gameLabel(m)].filter(Boolean).join(', ');
}
