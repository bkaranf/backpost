// The owner's stored stats on the sheet and Home, through the registry (backpost/stat_list.py owner_summary):
// the short default set first (stat_list.DEFAULT_KEYS, each with the registry's label and unit), then, where the
// surface allows it, "Show all N stats": every other stored stat in its registry group, with counts on the group
// headings. Session renders its stats table via PerGameTable.tsx and imports only the fill helpers here. One game
// shows its values; a run shows the mean per game. Only the stat site's key set; each stat with a band baseline
// (the own band's median of the site's computed stats, stat_list.band_baseline) shows it muted after its value, named
// once in a legend line. No baseline: nothing (never invented). Facts only: no judgement.
// With the engine's `better` map, a tile's value line also holds the difference of the two
// shown numbers ("2.7% −1.4", change.ts shownDiff) as the Diff part, coloured by the engine's side (the `side` map of
// the owner summary, stat_list.range_side; change.ts sideName); the baseline line is the rank and its median alone.
// Each surface styles the parts in its own css (sheet.css, home.css), so each keeps its own type scale.
// A tile shows the stat's short name (stat_list.short_name), the full name as its hover; a Show all row shows the
// full name and no hover with the raw key.
// A run's average of a stat that only K of the N matches hold says so ("Average of 2 of 3 matches") on its tile and its row;
// the card captions of Session and Home say the same fill words while stat rows may still come (statsFillText).
// A band cell under 500 replays carries its count ("60 replays") in the legend line beside the baseline.
// Every number goes through ui/src/format.ts (the decimal rule of every surface: a mean of a whole-number stat
// keeps one decimal under 10 only; a no-break space before every unit but "%").
// Every string from data is React text.
import {useMemo, useState, type ReactElement} from 'react';
import type {OwnerStats, StatHighlight, StatInfo} from '../bridge';
import {num, withUnit} from '../format';
import {Diff} from '../parts/Diff';
import {shownDiff, sideName, type DiffSide} from './change';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');

/** A stored value as shown: times the registry's scale, at its precision, in its display unit (format.ts num and
 * withUnit: "54 km/h", "79%"). A mean per game (`mean`) of a whole-number stat keeps one decimal under 10 ("0.7",
 * "20"). Not a number: the dash. */
export function statValue(value: unknown, info: StatInfo | undefined, mean = false): string {
  const n = typeof value === 'string' && value.trim() ? Number(value) : value;
  if (typeof n !== 'number' || !Number.isFinite(n)) {
    return num(null, 0);
  }
  const scale = Number(info?.scale);
  const v = n * (Number.isFinite(scale) && scale > 0 ? scale : 1);
  return withUnit(num(v, info?.precision, {mean}), str(info?.unit));
}

interface Row {
  key: string;
  label: string;
  /** The tile name (stat_list.short_name); the full `label` is its hover title. */
  short: string;
  value: string;
  /** The band baseline as shown (same unit and precision as the value); null when the stat has none. */
  base: string | null;
  /** "Average of K of N matches" when a run's average rests on fewer matches than the card's N; null otherwise. */
  of: string | null;
  /** The shown value minus the shown baseline, the signed number alone ("+6", "0"); null with no baseline. */
  diff: string | null;
  /** The engine's side of that difference (change.ts sideName); 'none' with no side map. */
  side: DiffSide;
}

const isCount = (n: unknown): n is number => typeof n === 'number' && Number.isInteger(n) && n >= 0;

/** "60 replays" for a band cell's replay count (the engine sends one only under 500); '' with none. */
export function replaysText(n: unknown): string {
  return isCount(n) && n > 0 ? `${num(n, 0)} ${n === 1 ? 'replay' : 'replays'}` : '';
}

/** The words of a run's stats card while fewer games hold stat rows than can hold them (`fill`, the usual card's
 * words): "Stats for 2 of 3 matches so far" while more may come, "Stats for 2 of 3 matches" after; '' when all are in. */
export function statsFillText(stats: OwnerStats | null | undefined): string {
  const f = stats && typeof stats === 'object' ? stats.fill : null;
  if (!f || !isCount(f.n) || !isCount(f.m) || f.n >= f.m) {
    return '';
  }
  return `Stats for ${num(f.n, 0)} of ${num(f.m, 0)} matches${f.filling === true ? ' so far' : ''}`;
}

/** True while the run's stat rows may still come (the card waits; the controller keeps asking). */
export function statsFilling(stats: OwnerStats | null | undefined): boolean {
  return !!statsFillText(stats) && stats?.fill?.filling === true;
}

/** The site keys the highlights show: each highlight's key and the keys of its measure (`measure_keys`: speed in
 * km/h and in % of supersonic are one measure). */
export function highlightedKeys(list: readonly StatHighlight[] | null | undefined): string[] {
  const keys = new Set<string>();
  for (const h of list ?? []) {
    for (const key of [h?.key, ...(Array.isArray(h?.measure_keys) ? h.measure_keys : [])]) {
      if (str(key)) {
        keys.add(str(key));
      }
    }
  }
  return [...keys];
}

/**
 * The stats (tiles, rows) that no highlight already shows. A stat goes by its site key (`keyOf`), matched
 * against the highlights' keys and measures; only a stat without a site key falls back to its label against the
 * highlights' label and short name.
 */
export function notHighlighted<T>(items: readonly T[], list: readonly StatHighlight[] | null | undefined, keyOf: (item: T) => unknown, labelOf: (item: T) => unknown): T[] {
  const keys = new Set(highlightedKeys(list));
  const names = new Set((list ?? []).flatMap(h => [str(h?.label), str(h?.short)]).filter(Boolean).map(n => n.toLowerCase()));
  return items.filter(item => {
    const key = str(keyOf(item));
    return key ? !keys.has(key) : !names.has(str(labelOf(item)).toLowerCase());
  });
}

/** "Champion · 2v2 median" -> "Champion" (the word each tile carries before its baseline). */
export function bandWord(label: unknown): string {
  return str(label).split(' · ')[0] ?? '';
}

/** The line that names the baseline of the tiles, with a thin band cell's replay count ("Champion · 3v3 median · 60
 * replays"); '' when no stat of the games has a baseline. */
export function baselineLine(stats: OwnerStats | null | undefined): string {
  const legend = str(stats?.baseline_label);
  if (!legend || !stats || (stats.games ?? 0) <= 0) {
    return '';
  }
  const {baseline: base, stats: info, values} = stats;
  if (!base || !info || !values || !Object.keys(values).some(k => info[k] && typeof base[k] === 'number' && Number.isFinite(base[k]))) {
    return '';
  }
  return [legend, replaysText(stats.baseline_replays)].filter(Boolean).join(' · ');
}

/** The default rows (in DEFAULT_KEYS order) and every stat by group (registry group order, rows by label).
 * When `includeGroups` is false, skips building folded group rows while still returning `first` and `total`. */
export function summaryRows(stats: OwnerStats, mean: boolean, includeGroups = true): {first: Row[]; groups: {key: string; label: string; rows: Row[]}[]; total: number} {
  const info = stats.stats ?? {};
  const values = stats.values ?? {};
  const base = stats.baseline ?? {};
  const counts = stats.counts ?? {};
  const games = stats.games ?? 0;
  // The engine's better side of each stat with a baseline (stat_list._with_baseline `better`)
  // (an answer without the map, an older one, draws the baseline alone, as before)
  const better = (stats as OwnerStats & {better?: Record<string, unknown>}).better;
  // The engine's side of each difference (stat_list.owner_summary `side`, the range rule)
  const sides = (stats as OwnerStats & {side?: Record<string, unknown> | null}).side;
  const row = (key: string): Row => {
    const value = statValue(values[key], info[key], mean);
    const shownBase = typeof base[key] === 'number' && Number.isFinite(base[key]) ? statValue(base[key], info[key], mean) : null;
    const diff = shownBase !== null && better && typeof better === 'object' ? shownDiff(value, shownBase, info[key]?.unit) : null;
    return {
      key,
      label: str(info[key]?.label) || key,
      short: str(info[key]?.short) || str(info[key]?.label) || key,
      value,
      base: shownBase,
      of: mean && isCount(counts[key]) && counts[key] > 0 && counts[key] < games ? `Average of ${num(counts[key], 0)} of ${num(games, 0)} matches` : null,
      diff,
      side: sideName(sides && typeof sides === 'object' ? sides[key] : null),
    };
  };
  const keys = Object.keys(values).filter(k => info[k]);
  const first = (stats.default ?? []).filter(k => k in values && info[k]).map(row);
  if (!includeGroups) {
    return {first, groups: [], total: keys.length};
  }
  const byGroup = new Map<string, Row[]>();
  for (const key of keys) {
    const g = str(info[key]?.group) || 'other';
    let list = byGroup.get(g);
    if (!list) {
      list = [];
      byGroup.set(g, list);
    }
    list.push(row(key));
  }
  const labels = new Map((stats.groups ?? []).map(g => [str(g.key), str(g.label)]));
  const order = [...labels.keys(), ...[...byGroup.keys()].filter(k => !labels.has(k)).sort()];
  const groups = order
    .filter(k => byGroup.has(k))
    .map(k => ({key: k, label: labels.get(k) || k, rows: byGroup.get(k)!.sort((a, b) => a.label.localeCompare(b.label) || a.key.localeCompare(b.key))}));
  return {first, groups, total: keys.length};
}

export interface StatSummaryProps {
  stats: OwnerStats | null | undefined;
  /** The id of the block; the parts carry `${id}-more` and `${id}-all`. */
  id: string;
  /** A run: the values are means per game. */
  mean?: boolean;
  /** How many default stats show (all of the default set when absent). */
  limit?: number;
  /** Offer "Show all N stats" (Home leaves it to the Session page). */
  more?: boolean;
  /** The line when the games hold no stored stat; nothing is drawn when absent. */
  emptyText?: string;
  /** The class of the surface's own error line (`stats.error`: the engine's stats read failed). */
  errorClass?: string;
  /** Draw the baseline line under the tiles; false when the surface draws baselineLine at its own place (Home). */
  legend?: boolean;
  /** Site keys the surface already shows (its highlight tiles and their measures, highlightedKeys): left out of
   * the default set, kept in Show all. */
  skip?: readonly string[];
}

/** The words in place of the tiles when the engine's stats read failed (the rest of the surface still shows). */
export const STATS_UNAVAILABLE = 'Stats unavailable';

export function StatSummary({stats, id, mean = false, limit, more = true, emptyText, errorClass = 'ss-error', legend: drawLegend = true, skip}: StatSummaryProps): ReactElement | null {
  const [open, setOpen] = useState(false);
  const isError = !!(stats && typeof stats === 'object' && (stats as {error?: unknown}).error === true);
  const includeGroups = more && open;
  const data = useMemo(
    () => (!isError && stats && typeof stats === 'object' && (stats.games ?? 0) > 0 ? summaryRows(stats, mean, includeGroups) : null),
    [isError, stats, mean, includeGroups],
  );
  const legend = str(stats?.baseline_label);
  const line = useMemo(() => (isError ? '' : baselineLine(stats)), [stats, isError]);
  const hasBase = line !== '';
  if (isError) {
    return (
      <p className={errorClass} id={id} data-state="failed" role="status">
        <span>{STATS_UNAVAILABLE}</span>
      </p>
    );
  }
  if (!data || data.total === 0) {
    return emptyText ? (
      <p className="ss-empty" id={id} data-state="empty">
        {emptyText}
      </p>
    ) : null;
  }
  const shown = skip && skip.length ? data.first.filter(r => !skip.includes(r.key)) : data.first;
  const first = typeof limit === 'number' ? shown.slice(0, limit) : shown;
  const band = bandWord(legend);
  // A thin band cell's replay count, said once with the legend and on each baseline's spoken label
  const replays = replaysText(stats?.baseline_replays);
  const spoken = (value: string): string => `${legend} ${value}${replays ? `, ${replays}` : ''}`;
  return (
    <div className="ss" id={id} data-state={open ? 'all' : 'default'}>
      {first.length ? (
        <dl className="ss-tiles">
          {first.map(r => (
            <div className="ss-tile" key={r.key} data-key={r.key}>
              <dt title={r.short !== r.label ? r.label : undefined}>{r.short}</dt>
              <dd className="num">
                {r.value}
                {hasBase && r.base !== null && r.diff ? (
                  <>
                    {' '}
                    <Diff className="ss-diff" text={r.diff} side={r.side} against={`the ${band} median`} />
                  </>
                ) : null}
              </dd>
              {hasBase && r.base !== null ? (
                <dd className="ss-base num" role="definition" aria-label={spoken(r.base)}>
                  {band} {r.base}
                </dd>
              ) : null}
              {r.of ? <dd className="ss-of">{r.of}</dd> : null}
            </div>
          ))}
        </dl>
      ) : null}
      {drawLegend && hasBase ? (
        <p className="ss-legend" id={`${id}-legend`}>
          {line}
        </p>
      ) : null}
      {more ? (
        <button type="button" className="ss-more backpost-plain" id={`${id}-more`} aria-expanded={open} aria-controls={`${id}-all`} onClick={() => setOpen(!open)}>
          {open ? 'Show fewer stats' : `Show all ${num(data.total, 0)} stats`}
        </button>
      ) : null}
      {more && open ? (
        <div className="ss-all" id={`${id}-all`}>
          {data.groups.map(g => (
            <section className="ss-group" data-group={g.key} key={g.key}>
              <h4 className="ss-h">
                <span>{g.label}</span>
                <span className="ss-n">{num(g.rows.length, 0)}</span>
              </h4>
              <dl className="ss-rows">
                {g.rows.map(r => (
                  <div className="ss-row" key={r.key}>
                    <dt>
                      {r.label}
                      {r.of ? <span className="ss-of">{r.of}</span> : null}
                    </dt>
                    <dd className="num">{r.value}</dd>
                    {hasBase ? (
                      <dd className="ss-base num" role="definition" aria-label={r.base !== null ? spoken(r.base) : `No ${legend}`}>
                        {r.base ?? '–'}
                      </dd>
                    ) : null}
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>
      ) : null}
    </div>
  );
}
