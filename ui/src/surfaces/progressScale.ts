// The scales of the Progress page's charts (LineChart.tsx draws them; Progress.tsx picks one per chart). No React
// and no css: tests/test_progress_page.py runs this file in node.
// One round scale for every chart, the same principles as the rank graph: ticks at one step of 1, 2, 2.5 or
// 5 x 10^k, at most MAX_BANDS bands (MAX_BANDS + 1 ticks).

const MMR_STEPS = [5, 10, 20, 25, 50, 100, 200, 250, 500, 1000];
/** The Win rate axis steps; 50 % is always inside it. */
export const RATE_STEPS = [5, 10, 20, 25, 50];
export const MAX_BANDS = 4;

export interface Scale {
  lo: number;
  hi: number;
  ticks: number[];
}

/** 1, 2, 2.5 and 5 times the powers of ten around a span, smallest first. */
export function roundSteps(span: number): number[] {
  const k = Math.floor(Math.log10(Math.max(Math.abs(span), 1e-6) / MAX_BANDS));
  const out: number[] = [];
  for (let e = k - 1; e <= k + 2; e++) {
    for (const m of [1, 2, 2.5, 5]) {
      out.push(Number((m * 10 ** e).toPrecision(6)));
    }
  }
  return out;
}

/**
 * The round y scale of a chart: the bounds at the smallest of `steps` that holds every value in at most
 * MAX_BANDS bands. `strict`: every value strictly inside (a value on a tick gets one band more; the MMR line). A flat
 * line gets one band on each side. `floor` and `cap` are natural bounds (0 for a count, 100 for a percent): the scale
 * never passes them. `lo` and `hi` are the first and the last tick.
 */
export function roundScale(values: number[], steps: number[], opts: {strict?: boolean; floor?: number; cap?: number} = {}): Scale {
  const data = values.filter(Number.isFinite);
  if (data.length === 0) {
    return {lo: 0, hi: 1, ticks: [0, 1]};
  }
  const min = Math.min(...data);
  const max = Math.max(...data);
  const fix = (v: number): number => Number(v.toFixed(10));
  for (const step of steps) {
    let lo = fix(Math.floor(min / step + 1e-9) * step);
    let hi = fix(Math.ceil(max / step - 1e-9) * step);
    if (opts.strict || hi - lo < 1e-9) {
      lo = Math.abs(lo - min) < 1e-9 ? fix(lo - step) : lo;
      hi = Math.abs(hi - max) < 1e-9 ? fix(hi + step) : hi;
    }
    if (opts.floor !== undefined && lo < opts.floor) {
      lo = opts.floor;
    }
    if (opts.cap !== undefined && hi > opts.cap) {
      hi = opts.cap;
    }
    const bands = Math.round((hi - lo) / step);
    if (bands >= 1 && bands <= MAX_BANDS) {
      return {lo, hi, ticks: Array.from({length: bands + 1}, (_, i) => fix(lo + i * step))};
    }
  }
  return {lo: min - 1, hi: max + 1, ticks: [min - 1, max + 1]};
}

/** The y scale of an MMR line: rounded bounds at the smallest step of MMR_STEPS that gives at most 4 bands (5
 * ticks), every reading strictly inside the bounds. */
export function mmrScale(values: number[]): Scale {
  return roundScale(values, MMR_STEPS, {strict: true});
}

/** The Win rate line's scale in percent: fitted to the line with 50 % always on it, steps
 * RATE_STEPS, within 0 and 100. */
export function rateScale(values: number[]): Scale {
  return roundScale([...values, 50], RATE_STEPS, {floor: 0, cap: 100});
}

/** The digits a tick label needs at the scale's step ("2.5" one, "0.25" two, "25" none). */
export function tickDigits(ticks: number[]): number {
  const step = ticks.length > 1 ? Math.abs((ticks[1] as number) - (ticks[0] as number)) : 1;
  for (let d = 0; d < 6; d++) {
    if (Math.abs(Math.round(step * 10 ** d) - step * 10 ** d) < 1e-6) {
      return d;
    }
  }
  return 6;
}

/**
 * The y scale of a stat's trend in display units: the round scale (roundScale) of the given values (the rolling
 * mean line and the picked rank's band, when present). Natural bounds: never below 0 when no value is below 0,
 * never above 100 for a percent.
 */
export function trendScale(values: number[], percent: boolean): Scale {
  const data = values.filter(Number.isFinite);
  if (data.length === 0) {
    return {lo: 0, hi: 1, ticks: [0, 1]};
  }
  const lo = Math.min(...data);
  const hi = Math.max(...data);
  const width = hi - lo;
  // a flat line (and no wider band) gets a 10 % span around its value (at least 1 each side), so its axis is not a
  // sliver of one rounding step
  const span = 2 * Math.max(1, Math.abs(hi) * 0.05);
  const fit = width > 1e-9 ? data : [hi - span / 2, hi + span / 2];
  return roundScale(fit, roundSteps(width > 1e-9 ? width : span), {
    floor: lo >= 0 ? 0 : undefined,
    cap: percent ? 100 : undefined,
  });
}

/** The date labels of a per-reading axis, as reading indexes: the first reading; between it and the last, the first
 * reading of a day that is at least `room` px from the label before and from the last reading; the last reading
 * (a label of the last day found between moves there). No day twice. `x` places a reading index in px. `day` is the
 * label a time prints, so an axis that names months prints no month twice. */
export function readingTicks(
  times: number[],
  x: (i: number) => number,
  room: number,
  day: (t: number) => string = t => new Date(t).toDateString(),
): number[] {
  const n = times.length;
  if (n === 0) {
    return [];
  }
  const out = [0];
  for (let i = 1; i < n - 1; i++) {
    const at = out[out.length - 1] as number;
    if (day(times[i] as number) !== day(times[i - 1] as number) && x(i) - x(at) >= room && x(n - 1) - x(i) >= room) {
      out.push(i);
    }
  }
  const at = out[out.length - 1] as number;
  if (n > 1 && day(times[n - 1] as number) !== day(times[at] as number)) {
    out.push(n - 1);
  } else if (at > 0) {
    out[out.length - 1] = n - 1;  // the last day is named at the end of the line, where its last reading is
  }
  return out;
}
