/**
 * The one TypeScript formatter of a change, the twin of backpost/report_fmt.py
 * change_text. A percent stat's change is a bare signed number ("+4", "−1"): no "%" (that reads as a relative rise)
 * and no "pts"; the value next to it keeps its "%". Any other unit stays ("−12 km/h"). A true minus sign; zero has no
 * sign unless the caller asks for "±". The numbers and units go through ui/src/format.ts (signed, withUnit: the
 * decimal rule and the unit spacing of every surface, a no-break space before every unit but "%").
 * One part draws a difference (parts/Diff.tsx, stat-side.css): the signed number, coloured
 * by the side the engine sends (sideName, highlightSide). A page no longer works out a side. diffWords gives the
 * spoken form; the direction words stand nowhere else.
 */
import type {StatInfo} from '../bridge';
import {MINUS, signed, withUnit} from '../format';

/** The sign of a change: "+", the true minus, or `zero` ("" by default; the rank chips use "±"). */
export const signOf = (n: number, zero = ''): string => (n > 0 ? '+' : n < 0 ? MINUS : zero);

/** A whole number with its sign: "+20", "−9" (the true minus), "±0" (the MMR change of a rank chip). */
export const signedNumber = (n: number, zero = '±'): string => signed(n, 0, {zero});

/** A stat's change at the registry's precision (StatInfo, times its scale): "+3" for a percent stat, "−12 km/h";
 * null when it rounds to nothing. */
export function statChange(delta: number, info: StatInfo | undefined): string | null {
  const scale = Number(info?.scale);
  const text = signed(delta * (Number.isFinite(scale) && scale > 0 ? scale : 1), info?.precision);
  return /^[+−]/.test(text) ? withUnit(text, info?.unit === '%' ? '' : info?.unit) : null;
}

const SIGNED_PCT = /^([+\-−±]?\s*\d[\d,]*(?:\.\d+)?)\s*(?:%|pts?|points?)$/;

/** A change the engine wrote as text, in the one form: a leading "-" becomes the true minus, and a percent stat's
 * "%" or "pts" after a signed number or a zero goes ("+4%" -> "+4", "0%" -> "0"; an older stored payload may still
 * carry it). Any other text ("−12 km/h", "3 vs 5", "–") is kept. */
export function changeText(value: unknown): string {
  const text = (typeof value === 'string' ? value : '').trim().replace(/^-/, MINUS);
  const pct = SIGNED_PCT.exec(text);
  const signedOrZero = pct && (/^[+−±]/.test(text) || Number(pct[1].replace(/,/g, '')) === 0);
  return pct && signedOrZero ? pct[1].replace(/\s+/g, '') : text;
}

/** The side a Diff is drawn in (stat-side.css). 'better' and 'worse' are outside the rank's middle half,
 * 'neutral' inside it, 'none' a stat with no better side (or no side sent), 'usual' a difference against your usual.
 * Code values only: a page never shows them as words. */
export type DiffSide = 'better' | 'worse' | 'neutral' | 'none' | 'usual';

/** An engine side (stat_list.range_side, stat_list.variance) as the part's side. The engine decides; this
 * only renames: 'even' draws as 'neutral', any other value ('flat', null, an unknown word) as 'none'. */
export function sideName(value: unknown): DiffSide {
  if (value === 'better' || value === 'worse') {
    return value;
  }
  return value === 'neutral' || value === 'even' ? 'neutral' : 'none';
}

/** The side of a highlight's difference against the rank median, from the engine's flags (band_good is
 * the range rule: true or false outside the range, null inside it or with no better side). A `side` string wins. */
export function highlightSide(h: {side?: unknown; band_good?: unknown; direction?: unknown}): DiffSide {
  if (typeof h.side === 'string') {
    return sideName(h.side);
  }
  if (h.band_good === true) {
    return 'better';
  }
  if (h.band_good === false) {
    return 'worse';
  }
  return h.direction === 'higher' || h.direction === 'lower' ? 'neutral' : 'none';
}

const SHOWN_ZERO = /^0(?:\.0+)?(?:\s[^\s\d]+)?$/;  // "0", "0.0", "0 m" (\s holds the no-break space)

/** The spoken form of a shown difference (after changeText): "+59" "59 above the Grand Champ median",
 * "−29" "29 under your usual", a zero "level with the Champion median". '' for any other text ("3 vs 1.6", "–"). The
 * only place the direction words stand: a screen reader speaks them; the screen shows the signed number. */
export function diffWords(text: string, against: string): string {
  const t = text.trim();
  if (t.startsWith('+') && t.length > 1) {
    return `${t.slice(1)} above ${against}`;
  }
  if (t.startsWith(MINUS) && t.length > 1) {
    return `${t.slice(1)} under ${against}`;
  }
  return SHOWN_ZERO.test(t) ? `level with ${against}` : '';
}

/** A shown number back as a number ("1,234 /min" 1234, "−3" -3, "79%" 79) and its decimals; null for the dash. */
function shownNumber(text: string): {n: number; d: number} | null {
  const m = /[−-]?\d[\d,]*(?:\.(\d+))?/.exec(text);
  if (!m) {
    return null;
  }
  const n = Number(m[0].replace(MINUS, '-').replace(/,/g, ''));
  return Number.isFinite(n) ? {n, d: m[1] ? m[1].length : 0} : null;
}

/**
 * The difference of two shown numbers (the value and the band median, as the tile prints them) as the
 * signed number alone: "+3", "−3 km/h", "0" (equal shown numbers, in the unit's form: "0 m"). A percent stat's
 * difference is bare ("+4", change.ts), any other unit stays. No side: the engine sends it. Null when a number is
 * missing.
 */
export function shownDiff(value: string, base: string, unit: unknown): string | null {
  const a = shownNumber(value);
  const b = shownNumber(base);
  if (!a || !b) {
    return null;
  }
  const d = Math.max(a.d, b.d);
  const diff = Math.round((a.n - b.n) * 10 ** d) / 10 ** d;
  const u = typeof unit === 'string' && unit !== '%' ? unit : '';
  return withUnit(diff === 0 ? '0' : signed(diff, d), u);
}
