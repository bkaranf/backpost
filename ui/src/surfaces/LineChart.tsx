// The one chart part of the Progress page. Draws a line chart with round y-axis ticks (progressScale.ts),
// thin grid lines, date labels under the plot, one calm line and an end dot. When a rank band is present, draws the
// band strip in the rank colour (--band-fill, --band-edge), names it in a 190 px right gutter (rank name + range,
// clamped inside the plot height), cuts the line at the band edges (white in-band, green/red outside by better side),
// and draws the latest value left of its point, clear of the line and inside the plot (else over the plot with a
// leader to its point, else not at all).
import type {ReactNode} from 'react';
import {clock, dateShort, dateTime} from '../format';
import {readingTicks, tickDigits, type Scale} from './progressScale';

/** One data point of a chart for its readout: where it is drawn, and its value and its date or game in words. */
export interface Point {
  x: number;
  y: number;
  value: string;
  label: string;
  /** A second line under the value (the stat trend's rolling mean at that game). */
  note?: string;
  /** A bar chart marks the whole bar. */
  bar?: {x: number; y: number; width: number; height: number};
  /** Game id of a single-game point on Stat trend; absent for rolling/aggregate points. */
  gameId?: number | null;
}

/** What a chart draws at one width: its marks, its points in x order and the bottom of its plot area. */
export interface Drawn {
  marks: ReactNode;
  points: Point[];
  floor: number;
}

/** The width a chart label of `chars` characters takes at `px` (a tabular figure of Figtree is about 0.6 em wide;
 * letters are on average narrower, so this errs on the wide side and two labels never touch). */
export const labelWidth = (chars: number, px: number): number => chars * px * 0.6;
/** The width a bold tabular latest-value label takes at `px` (digits ~0.66 em and "%" ~0.81 em in Figtree 700 run
 * wider than `labelWidth`'s 0.6 em average, so "%" and bare integer labels are never underestimated). */
function latestWidth(text: string, px: number): number {
  let em = 0;
  for (const ch of text) {
    em += ch === '%' ? 0.86 : ch >= '0' && ch <= '9' ? 0.68 : ch === 'm' || ch === 'k' ? 0.75 : 0.55;
  }
  return Math.max(labelWidth(text.length, px), em * px);
}
/** The baseline shift that centres a label of `px` on a rule (about a third of its size). */
export const midline = (px: number): number => Math.round(px * 0.3);
/** An end-anchored label stands this far inside the plot's edge (the last glyph passes its anchor by a pixel). */
export const END_INSET = 1;
/** The room under a plot for its date labels. */
export const X_ROOM = 22;
/** The band's gutter at the plot's right (190 px; rank name and range, 20 px right of plot edge). */
export const GUTTER = 190;
/** The farthest a lifted or lowered latest-value label's text box may lie over or under its end dot's centre. */
const NEAR_DOT = 40;
/** The room over the plot's box a latest-value label may take: the gap under the value line over the Stat trend
 * (Progress.tsx passes it to progress.css as --pg-trend-gap), whose text box ends 2 px higher still. */
export const OVER_ROOM = 26;
/** The air between a leader and the latest-value label's text box. */
const LEAD_GAP = 2;
/** Extra height for season captions above the highest MMR reading, in px. */
export const SEASON_ROOM = 24;
/** Keep the vertical step clear of the latest dot and its ring, even with hundreds of readings. */
const STEP_INSET = 8;

/** "higher" or "lower": the stat's better side (stat_list.better_side); null: none. */
export type Better = 'higher' | 'lower' | null | undefined;
/** Where a value lies against the band. */
export type Side = 'above' | 'in' | 'under';
/** The line's colour class: the win green, the loss red, or white (in the band, or no better side). */
export type Tone = 'better' | 'worse' | 'plain';

export const sideOf = (v: number, band: {lo: number; hi: number}): Side =>
  v > band.hi ? 'above' : v < band.lo ? 'under' : 'in';

/** A side's colour for a stat: green on the better side, red on the other, white in the band or with no better side. */
export function toneOf(side: Side, better: Better): Tone {
  if (side === 'in' || (better !== 'higher' && better !== 'lower')) {
    return 'plain';
  }
  return (side === 'above') === (better === 'higher') ? 'better' : 'worse';
}

/** The line cut where it crosses a band edge: runs of points on one side, each run's ends on the edge it crosses (so a
 * coloured run never lies on the band). `ys` are the values; `y` maps a value to px. No band: one run. */
export function pieces(
  xs: number[],
  ys: number[],
  band: {lo: number; hi: number} | null | undefined,
  y: (v: number) => number,
): {side: Side; pts: [number, number][]}[] {
  if (xs.length === 0) {
    return [];
  }
  if (!band || xs.length === 1) {
    return [{side: band ? sideOf(ys[0] as number, band) : 'in', pts: xs.map((x, i) => [x, y(ys[i] as number)])}];
  }
  const runs: {side: Side; pts: [number, number][]}[] = [];
  const add = (side: Side, a: [number, number], b: [number, number]): void => {
    const run = runs[runs.length - 1];
    if (run && run.side === side) {
      run.pts.push(b);
    } else {
      runs.push({side, pts: [a, b]});
    }
  };
  for (let i = 1; i < xs.length; i++) {
    const x0 = xs[i - 1] as number;
    const x1 = xs[i] as number;
    const v0 = ys[i - 1] as number;
    const v1 = ys[i] as number;
    const ts = [band.lo, band.hi]
      .map(e => (e - v0) / (v1 - v0))
      .filter(t => Number.isFinite(t) && t > 0 && t < 1)
      .sort((a, b) => a - b);
    const cuts = [0, ...ts, 1];
    for (let k = 1; k < cuts.length; k++) {
      const ta = cuts[k - 1] as number;
      const tb = cuts[k] as number;
      const at = (t: number): [number, number] => [x0 + t * (x1 - x0), y(v0 + t * (v1 - v0))];
      add(sideOf(v0 + ((ta + tb) / 2) * (v1 - v0), band), at(ta), at(tb));
    }
  }
  return runs;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** The date labels of a per-point axis as point indexes: first point, first point of a later day where there is room,
 * last point; points of one day name the first with date+time and the last with time. */
export function dateTicks(
  times: number[],
  x: (i: number) => number,
  px: number,
  plot: number,
): {ticks: number[]; text(i: number): string} {
  const n = times.length;
  const t0 = times[0] ?? 0;
  const t1 = times[n - 1] ?? t0;
  const months = (t1 - t0) / 86400000 > 330;
  const day = (t: number): string =>
    months ? `${MONTHS[new Date(t).getMonth()]} ${new Date(t).getFullYear()}` : dateShort(t);
  if (n >= 2 && day(t0) === day(t1)) {
    return {ticks: [0, n - 1], text: i => (i === 0 ? dateTime(times[0] as number) : clock(times[i] as number))};
  }
  const room = 1.5 * labelWidth(Math.max(0, ...times.map(t => day(t).length)), px) + 8;
  return {ticks: readingTicks(times, x, Math.max(80, plot / 4, room), day), text: i => day(times[i] as number)};
}

/** The y axis of a chart: a thin grid line and a label at each tick (the Rank chart's). */
export function yAxis(
  ticks: number[],
  y: (v: number) => number,
  left: number,
  right: number,
  px: number,
  text: (v: number) => string,
): ReactNode {
  return ticks.map(v => (
    <g key={v} className="pg-tick">
      <line className="pg-grid" x1={left} y1={y(v)} x2={right} y2={y(v)} />
      <text className="pg-t" x={0} y={y(v) + midline(px)}>
        {text(v)}
      </text>
    </g>
  ));
}

/** The label width of a y axis: its longest tick text and a gap. */
export const axisWidth = (ticks: number[], text: (v: number) => string, px: number): number =>
  labelWidth(Math.max(...ticks.map(v => text(v).length)), px) + 10;

/** A tick's text at the scale's own digits (format.ts num through `fmt`). */
export const tickText = (ticks: number[], fmt: (v: number, digits: number) => string): ((v: number) => string) => {
  const digits = tickDigits(ticks);
  return v => fmt(v, digits);
};

/** Fit a label inside `maxPx` with an ellipsis when too long (keeps a long rank name inside the 190 px gutter). */
function fitGutterText(text: string, px: number, maxPx: number): string {
  if (labelWidth(text.length, px) <= maxPx) {
    return text;
  }
  const maxChars = Math.max(2, Math.floor(maxPx / (px * 0.6)) - 1);
  return `${text.slice(0, maxChars).trimEnd()}…`;
}

export interface LineSpec {
  /** One value per x step (display units, oldest first); null: no line point there (the start of a settling mean). */
  values: (number | null)[];
  /** The epoch ms of each x step, for the date labels; absent: no labels under the plot. */
  times?: number[];
  scale: Scale;
  /** The plot area's height in px (the date labels go under it). */
  height: number;
  /** A y tick's text; absent: no axis and no grid. */
  axis?: (v: number) => string;
  /** The rank band (display units) and its 2-line gutter [rankName, rangeText]. */
  band?: {lo: number; hi: number} | null;
  /** False: draw no strip and no gutter (for example when there is no mean line). */
  strip?: boolean;
  gutter?: string[] | null;
  better?: Better;
  /** The line's class: "pg-line" (grey) or "pg-line pg-tone" (white, green and red by the band). */
  tone?: boolean;
  /** Latest value text drawn left of the last point (13 px 700 with card-colour halo). */
  latestLabel?: string | null;
  /** Index of the first reading in the new season, or values.length while awaiting that reading. */
  breakAt?: number | null;
  seasonLabels?: readonly [string, string] | null;
  /** The readout of x step i; `at`: the value its marker sits on when the line has none there. */
  point(i: number): {value: string; label: string; note?: string; at?: number; gameId?: number | null};
}

/** The shared line chart at one width (Progress.tsx Plot calls it): Drawn marks, points and floor. */
export function lineChart(spec: LineSpec, width: number, px: number): Drawn {
  const {values, scale, height: h, axis, band, gutter} = spec;
  const n = values.length;
  const pad = 6;
  const left = axis ? axisWidth(scale.ticks, axis, px) : pad;
  const bandFits =
    band !== null &&
    band !== undefined &&
    (band.lo === band.hi ? band.lo >= scale.lo && band.hi <= scale.hi : band.hi > scale.lo && band.lo < scale.hi);
  const shownBand = bandFits && spec.strip !== false ? band : null;
  const right = gutter && shownBand ? width - GUTTER : width;
  const breakAt =
    typeof spec.breakAt === 'number' &&
    Number.isInteger(spec.breakAt) &&
    spec.breakAt > 0 &&
    spec.breakAt <= n &&
    n >= 2
      ? spec.breakAt
      : null;
  const labels = breakAt === null ? null : spec.seasonLabels;
  const caption = labels ? SEASON_ROOM : 0;
  const floor = h + caption;
  const plotWidth = right - left;
  // Let each season keep its share of the readings, but leave room for both names at either extreme.
  const room = (side: 0 | 1): number => Math.min(plotWidth / 2, labels ? labelWidth(labels[side].length, px) + 6 : 16);
  const slots = breakAt === n ? n + 1 : n;
  const splitX = breakAt === null
    ? null
    : left + Math.max(room(0), Math.min(plotWidth - room(1), (plotWidth * breakAt) / slots));
  const xi = (i: number): number => {
    if (n < 2) return right - pad;
    if (breakAt === null || splitX === null) return left + (i * (right - left - pad)) / (n - 1);
    if (i < breakAt) {
      return left + (splitX - STEP_INSET - left) * i / Math.max(1, breakAt - 1);
    }
    if (i === n - 1) return right - pad;
    const start = splitX + STEP_INSET;
    return start + (right - pad - start) * (i - breakAt) / (n - breakAt - 1);
  };
  const span = scale.hi - scale.lo || 1;
  const yIn = (v: number): number => floor - pad - ((v - scale.lo) / span) * (h - 2 * pad);
  const y = (v: number): number => yIn(Math.max(scale.lo, Math.min(scale.hi, v)));
  const at = values.map((v, i) => (typeof v === 'number' && Number.isFinite(v) ? i : -1)).filter(i => i >= 0);
  const beforeAt = breakAt === null ? [] : at.filter(i => i < breakAt);
  const afterAt = breakAt === null ? at : at.filter(i => i >= breakAt);
  const prior = beforeAt.at(-1);
  const next = afterAt[0];
  const runs = [
    ...pieces(
      beforeAt.map(xi),
      beforeAt.map(i => values[i] as number),
      band,
      y,
    ).map(r => ({...r, before: true})),
    ...pieces(
      afterAt.map(xi),
      afterAt.map(i => values[i] as number),
      band,
      y,
    ).map(r => ({...r, before: false})),
  ];
  const lastI = at[at.length - 1];
  const last = lastI === undefined ? null : (values[lastI] as number);
  const tone = (side: Side): string => (spec.tone ? ` pg-tone pg-${toneOf(side, spec.better)}` : '');
  const x = spec.times && spec.times.length === n && n > 0 ? dateTicks(spec.times, xi, px, plotWidth) : null;
  // A date directly under the step would read as the start date, not the date of a reading.
  const ticks = breakAt === null ? x?.ticks : [0, n - 1];
  // A year or clock can make the two dates wider than the shaded region. Use the axis margin first.
  const dateRoom = x && breakAt !== null ? labelWidth(x.text(0).length + x.text(n - 1).length, px) + 4 : 0;
  const lastTickX = breakAt === n ? Math.min(right - END_INSET, Math.max(xi(n - 1) + 4, dateRoom)) : right - END_INSET;
  const firstTickX = breakAt === null ? left : Math.max(0, Math.min(left, lastTickX - dateRoom));
  const edge = (v: number): number => Math.round(v) + 0.5;
  const top = shownBand ? edge(y(Math.min(shownBand.hi, scale.hi))) : 0;
  const bottom = shownBand ? edge(y(Math.max(shownBand.lo, scale.lo))) : 0;
  const lines = gutter ?? [];
  const labelTop = Math.max(0, Math.min(top, h - 34));
  const maxGutterPx = GUTTER - 24;

  // Latest value label, right-anchored 14 px left of the last point: 12 px above it when it fits under the plot's top,
  // no line point lies within 4 px of its box and its text keeps 4 px of air off the line and the end dot; else 12 px
  // below it, slid left (never down) by the least that keeps 4 px of air off the line and the end dot, at most its
  // text's width and inside the plot. No such slide: lifted above the line just far enough that its box clears every
  // line point, segment and overlapping end dot under it by 4 px, or, when that does not fit or lies more than
  // NEAR_DOT px above the end dot's centre, lowered under the line the same way; a lifted or lowered place whose text
  // box lies more than NEAR_DOT px over or under the end dot's centre is refused. Neither holds: the below place slid
  // left by at most its box width w the same way, else a tight lift/lower over the text alone. None of these: over
  // the plot, its text box in the OVER_ROOM px over the plot's box and 4 px or more over the line's 2 px stroke,
  // centred over the end dot (end-aligned at the plot's right edge when that passes it), when that box lies at most
  // NEAR_DOT px over the dot's centre; a 1 px leader runs straight up from the dot's edge to LEAD_GAP px under the
  // text box. Else no label: the value stands in the line over the chart.
  let latestPos: {x: number; y: number; text: string; lead: {x: number; y1: number; y2: number} | null} | null = null;
  if (spec.latestLabel && last !== null && lastI !== undefined) {
    const lx = xi(lastI);
    const ly = y(last);
    const textW = latestWidth(spec.latestLabel, px);
    const w = textW + 8;
    const tx = Math.min(right - END_INSET, Math.max(left + w, lx - 14));
    const boxLeft = tx - w;
    const boxRight = tx;
    const path = at.map((i): [number, number] => [xi(i), y(values[i] as number)]);
    // The drawn line's (and any horizontally overlapping end dot's) lowest and highest y over x in [a, b].
    const reach = (a: number, b: number): [number, number] | null => {
      let lo = Infinity;
      let hi = -Infinity;
      const take = (v: number): void => {
        lo = Math.min(lo, v);
        hi = Math.max(hi, v);
      };
      path.forEach(([x0, y0], k) => {
        if (x0 >= a && x0 <= b) {
          take(y0);
        }
        const next = path[k + 1];
        if (next) {
          const [x1, y1] = next;
          for (const e of [a, b]) {
            if (e > Math.min(x0, x1) && e < Math.max(x0, x1)) {
              take(y0 + ((y1 - y0) * (e - x0)) / (x1 - x0));
            }
          }
        }
      });
      if (lx + 4 > a && lx - 4 < b) {
        take(ly - 4);
        take(ly + 4);
      }
      return lo <= hi ? [lo, hi] : null;
    };
    // A line point within 4 px of the label's box (its text and 8 px of air).
    const nearPoint = (ty: number): boolean =>
      path.some(([x0, y0]) => x0 >= boxLeft - 4 && x0 <= boxRight + 4 && y0 >= ty - px - 4 && y0 <= ty + 7);
    const textLeft = tx - textW;
    // The drawn text box runs from ty - px + 1 to ty + 3 and ends about 1 px right of xAt, so keeping the line's
    // centre 5 px off its left/top/right and 6 px under its baseline leaves at least 4 px of air off the 2 px stroke.
    const clear = (xAt: number, yAt: number): boolean => {
      const r = reach(xAt - textW - 5, xAt + 6);
      return !r || r[1] <= yAt - px - 4 || r[0] >= yAt + 9;
    };
    const fits = (v: number): boolean => v - px >= 2 && v <= h - 4;
    // True when the text box (v - px + 1 to v + 3, checked with 1 px margin towards refusal on both sides) lies at
    // most NEAR_DOT px over or under the end dot's centre.
    const near = (v: number): boolean => v - px + 2 - ly <= NEAR_DOT && ly - (v + 2) <= NEAR_DOT;
    const place = (span: [number, number] | null, upGap = 9): number | null => {
      if (!span) {
        return null;
      }
      const up = span[0] - upGap;
      if (fits(up) && near(up)) {
        return up;
      }
      const down = span[1] + px + 5;
      return fits(down) && near(down) ? down : null;
    };
    const aboveY = ly - 12;
    const belowY = Math.min(h - 4, ly + 12 + px - 2);
    // The smallest left shift (0 or more in 1 px steps, at most `most`, inside the plot) whose text at the below place
    // keeps at least 4 px of air off the line's 2 px stroke and the end dot.
    const slide = (most: number): number | null => {
      for (let s = 0; s <= Math.min(most, textLeft - left); s++) {
        if (clear(tx - s, belowY)) {
          return s;
        }
      }
      return null;
    };
    // The place over the plot with its leader, or null when it does not fit.
    const overPlot = (): {x: number; y: number; lead: {x: number; y1: number; y2: number}} | null => {
      const v = px - 1 - OVER_ROOM;
      const xAt = Math.min(right - END_INSET, lx + textW / 2);
      const lead = {x: Math.round(lx) + 0.5, y1: ly - 4, y2: v + 3 + LEAD_GAP};
      const room = v + 3 <= pad - 5 && near(v) && lead.y1 - lead.y2 >= 2 && xAt - textW >= left;
      return room ? {x: xAt, y: v, lead} : null;
    };
    let ty = aboveY;
    let shift = 0;
    let lead: {x: number; y1: number; y2: number} | null = null;
    let shown = true;
    if (aboveY - px < 2 || nearPoint(aboveY) || !clear(tx, aboveY)) {
      ty = belowY;
      const s = slide(textW);
      if (s !== null) {
        shift = s;
      } else {
        const v = place(reach(boxLeft - 4, boxRight + 6)) ?? place(reach(textLeft - 5, tx + 6));
        if (v !== null) {
          ty = v;
        } else {
          const wide = slide(w);
          if (wide !== null) {
            shift = wide;
          } else {
            const tight = place(reach(textLeft, tx + 1), 8);
            const over = tight === null ? overPlot() : null;
            if (tight !== null) {
              ty = tight;
            } else if (over) {
              ty = over.y;
              shift = tx - over.x;
              lead = over.lead;
            } else {
              shown = false;
            }
          }
        }
      }
    }
    latestPos = shown ? {x: tx - shift, y: ty, text: spec.latestLabel, lead} : null;
  }

  return {
    floor,
    points: values.map((v, i) => {
      const p = spec.point(i);
      const value = typeof v === 'number' && Number.isFinite(v) ? v : (p.at ?? scale.lo);
      return {x: xi(i), y: y(value), value: p.value, label: p.label, note: p.note, gameId: p.gameId};
    }),
    marks: (
      <>
        {shownBand ? (
          <g className="pg-band">
            <rect x={left} y={top} width={Math.max(0, right - left)} height={Math.max(0, bottom - top)} />
            <line className="pg-band-edge" x1={left} y1={top} x2={right} y2={top} />
            {bottom > top ? <line className="pg-band-edge" x1={left} y1={bottom} x2={right} y2={bottom} /> : null}
          </g>
        ) : null}
        {splitX !== null ? (
          <g>
            <rect className="pg-season-shade" x={left} y={0} width={splitX - left} height={floor} />
            {labels ? (
              <g textAnchor="middle">
                <text className="pg-t pg-season-label" x={(left + splitX) / 2} y={16}>{labels[0]}</text>
                <text className="pg-t pg-season-label pg-current" x={(splitX + right) / 2} y={16}>{labels[1]}</text>
              </g>
            ) : null}
          </g>
        ) : null}
        {axis ? yAxis(scale.ticks, y, left, right, px, axis) : null}
        {shownBand && lines.length ? (
          <g className="pg-gutter">
            {lines.map((t, i) => (
              <text
                key={i}
                className={`pg-t${i === 0 ? ' pg-gutter-h' : ''}`}
                x={right + 20}
                y={labelTop + (i === 0 ? 13 : 31)}
              >
                {fitGutterText(t, px, maxGutterPx)}
              </text>
            ))}
          </g>
        ) : null}
        {splitX !== null && prior !== undefined && next !== undefined ? (
          <polyline
            className="pg-season-step"
            points={[
              [xi(prior), y(values[prior] as number)],
              [splitX, y(values[prior] as number)],
              [splitX, y(values[next] as number)],
              [xi(next), y(values[next] as number)],
            ].map(p => p.join(',')).join(' ')}
          />
        ) : null}
        {runs.map((r, i) =>
          r.pts.length > 1 ? (
            <polyline
              key={i}
              className={`pg-line${r.before ? ' pg-line-before' : ''}${tone(r.side)}`}
              data-side={r.side}
              points={r.pts.map(([px0, py]) => `${px0.toFixed(1)},${py.toFixed(1)}`).join(' ')}
            />
          ) : null,
        )}
        {last !== null && lastI !== undefined ? (
          <circle
            className={`pg-dot${spec.tone && band ? ` pg-dot-${toneOf(sideOf(last, band), spec.better)}` : ''}`}
            cx={xi(lastI)}
            cy={y(last)}
            r={4}
          />
        ) : null}
        {latestPos?.lead ? (
          <line
            className="pg-lead"
            x1={latestPos.lead.x}
            y1={latestPos.lead.y1}
            x2={latestPos.lead.x}
            y2={latestPos.lead.y2}
            style={{stroke: 'var(--color-text-secondary)', strokeWidth: 1}}
          />
        ) : null}
        {latestPos ? (
          <text className="pg-t pg-latest" x={latestPos.x} y={latestPos.y} textAnchor="end">
            {latestPos.text}
          </text>
        ) : null}
        {x && ticks
          ? ticks.map((i, k) => (
              <text
                key={i}
                className="pg-t pg-x"
                x={k === 0 ? firstTickX : k === ticks.length - 1 ? lastTickX : xi(i)}
                y={floor + 18}
                textAnchor={k === 0 ? 'start' : k === ticks.length - 1 ? 'end' : 'middle'}
              >
                {x.text(i)}
              </text>
            ))
          : null}
      </>
    ),
  };
}
