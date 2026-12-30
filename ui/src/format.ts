// The one number and date form of every surface. Pure functions, no React, no imports (tests run
// this file under Node's type stripping: tests/test_number_units.py). The engine's twin is backpost/report_fmt.py
// shown_number and with_unit: both give the same text for the same number.
//
// The decimal rule: a stat shows at its registry precision (stat_list.SITE_STATS "precision"), fixed decimals. A mean
// over games (`mean`) of a whole-number stat keeps one decimal under 10, so a usual of 0.7 goals does not read "1";
// at 10 and over it is whole ("19.8" reads "20"); a trailing ".0" goes ("3", not "3.0"). No registry precision (null,
// or not a finite number of 0 or more) means the value decides: a whole number bare, else up to 3 decimals under 1,
// 1 under 100, none from 100, trailing zeros dropped. Every number rounds ties away from zero on its shortest decimal form (report_fmt._away: 342.5
// reads 343), groups thousands ("1,204") and writes a negative with the true minus (U+2212). Not a number: the dash.
// Units: every unit but "%" (km/h, s, m, km, uu, /min) follows a no-break space (U+00A0), so a number never splits
// from its unit ("412 /min", as Progress shows it); "%" joins with no space ("79%"). Dates and times: in the
// user's Windows form the engine sends (setTimeForm): "Wed 25 Nov", "Wed 25 Nov 10:52" on a 24 h, day-first PC;
// "Wed, Nov 25", "Wed, Nov 25, 10:52 AM" on a 12 h, month-first one; in local time;
// the year only when it is not this year ("Tue 25 Nov 2025").

/** The dash a page shows for no value (U+2013, report_fmt.DASH). */
export const DASH = '–';
/** The true minus of every shown negative number (U+2212). */
export const MINUS = '−';
/** The no-break space between a number and its word unit (U+00A0). */
export const NBSP = String.fromCharCode(0xa0);  // written as a code: the character itself is invisible

export interface NumOpts {
  /** The value is a mean over games: a whole-number stat keeps one decimal under 10. */
  mean?: boolean;
}

export interface SignedOpts extends NumOpts {
  /** The sign of a change that rounds to zero: "" by default ("0"); the rank chips use "±" ("±0"). */
  zero?: string;
}

/** `abs` (not negative) at `digits` decimals, ties away from zero, on its shortest decimal form: the text "1,234.5". */
function rounded(abs: number, digits: number): string {
  const [mantissa = '0', exp = '0'] = abs.toExponential().split('e');
  const all = mantissa.replace('.', '');
  const keep = Number(exp) + 1 + digits;  // the digits left of the cut, counted from the first one
  let scaled = 0n;  // the result times 10^digits
  if (keep >= 0) {
    const padded = all.padEnd(keep + 1, '0');
    scaled = BigInt(padded.slice(0, keep) || '0') + (padded.charCodeAt(keep) >= 53 ? 1n : 0n);  // 53: "5"
  }
  const text = scaled.toString().padStart(digits + 1, '0');
  const whole = text.slice(0, text.length - digits).replace(/\B(?=(\d{3})+$)/g, ',');
  return digits > 0 ? `${whole}.${text.slice(text.length - digits)}` : whole;
}

const isZero = (text: string): boolean => /^[0.,]+$/.test(text);
const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/** The size of a number as shown, without its sign ("1,204", "0.7", "23.4"). */
function size(value: number, precision: number | null | undefined, opts: NumOpts): string {
  const abs = Math.abs(value);
  if (finite(precision) && precision >= 0) {  // as the twin: NaN, ±Infinity or below 0 is no precision
    const p = Math.floor(precision);
    if (opts.mean === true && p === 0 && abs < 10) {
      return rounded(abs, 1).replace(/\.0$/, '');
    }
    return rounded(abs, p);
  }
  // no registry precision: the value decides
  const digits = Number.isInteger(abs) ? 0 : abs < 1 ? 3 : abs < 100 ? 1 : 0;
  return digits ? rounded(abs, digits).replace(/\.?0+$/, '') : rounded(abs, 0);
}

/** A number at the decimal rule: num(54.3, 0) "54", num(0.7, 0, {mean: true}) "0.7", num(19.8, 0, {mean: true}) "20",
 * num(-3, 0) "−3", num(null, 0) "–". */
export function num(value: unknown, precision: number | null | undefined, opts: NumOpts = {}): string {
  if (!finite(value)) {
    return DASH;
  }
  const text = size(value, precision, opts);
  return value < 0 && !isZero(text) ? `${MINUS}${text}` : text;
}

/** A change with its sign at the decimal rule: "+4", "−12", "+0.5"; a change that rounds to zero has `opts.zero`
 * ("" by default: "0"). */
export function signed(value: unknown, precision: number | null | undefined, opts: SignedOpts = {}): string {
  if (!finite(value)) {
    return DASH;
  }
  const text = size(value, precision, opts);
  return `${isZero(text) ? opts.zero ?? '' : value > 0 ? '+' : MINUS}${text}`;
}

/** The separator of the one score form: a hyphen with no spaces ("0-4"), as the engine's "score" texts. */
export const SCORE_SEP = '-';

/** The one score form of every surface: own goals first, the hyphen, the other team's goals, no spaces:
 * scoreText(0, 4) "0-4". */
export function scoreText(own: unknown, opp: unknown): string {
  return `${num(own, 0)}${SCORE_SEP}${num(opp, 0)}`;
}

/** Own and opponent goal strings for a row or card: finite numeric `own`/`opp` formatted with num(), else a
 * prebuilt score string ("0-4" or "0 : 4") split into its two sides; null when neither yields two goals. */
export function scoreParts(own: unknown, opp: unknown, raw?: unknown): [string, string] | null {
  if (finite(own) && finite(opp)) {
    return [num(own, 0), num(opp, 0)];
  }
  const text = typeof raw === 'string' ? raw.trim() : '';
  if (!text) return null;
  const parts = text.split(/\s*[-:]\s*/);
  return parts.length === 2 && parts[0] && parts[1] ? [parts[0], parts[1]] : null;
}

/** The one score form for a row or card that carries `own`/`opp` and/or a prebuilt `score` text. */
export function rowScore(own: unknown, opp: unknown, raw?: unknown): string {
  const parts = scoreParts(own, opp, raw);
  return parts ? `${parts[0]}${SCORE_SEP}${parts[1]}` : typeof raw === 'string' ? raw.trim() : '';
}

/** A shown number and its unit: "54 km/h" and "412 /min" (a no-break space), "79%" (no space); the dash and an empty
 * text stay bare. */
export function withUnit(text: string, unit: string | null | undefined): string {
  const u = (unit ?? '').trim();
  if (!u || !text || text === DASH) {
    return text;
  }
  return u === '%' ? `${text}${u}` : `${text}${NBSP}${u}`;
}

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const DAY_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/;

/** A Date, epoch milliseconds or an ISO text as a local Date; a day without a time ("2026-11-25") is that local day
 * (not midnight UTC). Null when it names no time. */
export function toDate(d: Date | number | string | null | undefined): Date | null {
  let t: Date | null = null;
  if (d instanceof Date) {
    t = new Date(d.getTime());
  } else if (finite(d)) {
    t = new Date(d);
  } else if (typeof d === 'string' && d.trim()) {
    const day = DAY_ONLY.exec(d.trim());
    t = day ? new Date(Number(day[1]), Number(day[2]) - 1, Number(day[3])) : new Date(d.trim());
  }
  return t && !Number.isNaN(t.getTime()) ? t : null;
}

const two = (n: number): string => String(n).padStart(2, '0');

/** The user's Windows time form as the engine sends it (the answer field `time_form`, backpost/win_format.py):
 * a 12-hour clock, and the month before the day. */
export interface TimeForm {
  hour12: boolean;
  month_first: boolean;
}
/** Today's form (24-hour, day first): the form until an answer brings the engine's. */
export const DEFAULT_FORM: TimeForm = {hour12: false, month_first: false};
let FORM: TimeForm = DEFAULT_FORM;

/** The answer field the form travels in (win_format.FIELD). */
export const FORM_FIELD = 'time_form';

/** Keep the form of an answer's `time_form`; true when it differs from the kept one (the pages then draw again). */
export function setTimeForm(given: unknown): boolean {
  if (!given || typeof given !== 'object') return false;
  const g = given as Record<string, unknown>;
  const next: TimeForm = {hour12: g.hour12 === true, month_first: g.month_first === true};
  if (next.hour12 === FORM.hour12 && next.month_first === FORM.month_first) return false;
  FORM = next;
  return true;
}

/** The clock of a local time: "15:10" (24 h) or "3:10 PM" (12 h); '' for no time. */
export function clock(d: Date | number | string | null | undefined, form: TimeForm = FORM): string {
  const t = toDate(d);
  if (!t) return '';
  const h = t.getHours();
  return form.hour12 ? `${h % 12 || 12}:${two(t.getMinutes())} ${h < 12 ? 'AM' : 'PM'}` : `${two(h)}:${two(t.getMinutes())}`;
}

function day(t: Date, year: boolean, form: TimeForm): string {
  const wd = DAYS[t.getDay()];
  const mon = MONTHS[t.getMonth()];
  return form.month_first
    ? `${wd}, ${mon} ${t.getDate()}${year ? `, ${t.getFullYear()}` : ''}`
    : `${wd} ${t.getDate()} ${mon}${year ? ` ${t.getFullYear()}` : ''}`;
}

/** "Wed 25 Nov" or "Wed, Nov 25" (the Windows order); the year when it is not this year (`now`'s year): "Tue 25 Nov
 * 2025", "Tue, Nov 25, 2025"; the dash for no date. */
export function dateShort(d: Date | number | string | null | undefined, now: Date = new Date(), form: TimeForm = FORM): string {
  const t = toDate(d);
  return t ? day(t, t.getFullYear() !== now.getFullYear(), form) : DASH;
}

/** "Wed 25 Nov 10:52" (24 h, day first) or "Wed, Nov 25, 10:52 AM" (12 h, month first), in local time; the year when it
 * is not this year; the dash for no date. The twin of backpost/timeutil.py when_text. */
export function dateTime(d: Date | number | string | null | undefined, now: Date = new Date(), form: TimeForm = FORM): string {
  const t = toDate(d);
  return t ? `${dateShort(t, now, form)}${form.month_first ? ', ' : ' '}${clock(t, form)}` : DASH;
}

/** The date with no weekday: "25 Nov" or "Nov 25"; the year when it is not this year; the dash for no date. */
export function dayMonth(d: Date | number | string | null | undefined, now: Date = new Date(), form: TimeForm = FORM): string {
  const t = toDate(d);
  if (!t) return DASH;
  const mon = MONTHS[t.getMonth()];
  const date = form.month_first ? `${mon} ${t.getDate()}` : `${t.getDate()} ${mon}`;
  if (t.getFullYear() === now.getFullYear()) return date;
  return `${date}${form.month_first ? ', ' : ' '}${t.getFullYear()}`;
}

/** Home's Recent row of an earlier day. The 24-hour, day-first form is today's,
 * dateTime ("Wed 30 Sep 23:59", "Tue 30 Sep 2025 22:10"). Any other Windows form drops the weekday so the row stays one
 * line: this year the day and the time ("Nov 28, 11:32 PM"), another year the date only ("Nov 28, 2025"). The dash for
 * no date. */
export function dayClockShort(d: Date | number | string | null | undefined, now: Date = new Date(), form: TimeForm = FORM): string {
  if (!form.hour12 && !form.month_first) return dateTime(d, now, form);
  const t = toDate(d);
  if (!t) return DASH;
  const date = dayMonth(t, now, form);
  if (t.getFullYear() !== now.getFullYear()) return date;
  return `${date}${form.month_first ? ', ' : ' '}${clock(t, form)}`;
}
