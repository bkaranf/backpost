// The match view's All stats tab: every stat of the match in the stat site's key set (only site keys; a
// parser or detector stat with no site key never shows), read through Api.match_stats (backpost/stat_list.py). Each
// row with a band baseline (the picked rank's median of the site's computed stats) shows it muted after the value,
// named in the section hint; no baseline: a dash. One player at a time, grouped by the registry's group or the
// stat's module, each row the registry's label and the value in its display unit. A text filter narrows the rows;
// group headings carry their counts. Several hundred rows stay readable: compact rows in two columns where the width
// allows. No judgement word.
// A variance column at the end of each row of a player chip: the value
// minus the baseline as the engine wrote it (stat_list.variance: "+2", "−307", "+50 s", a percent stat bare), green on
// the better side of the stat, red on the worse side, grey for a stat with no better side or a 0 difference; the sign
// always shows, so the colour is never the only signal. The cell is the Diff part (parts/Diff.tsx), coloured
// by the engine's side (change.ts sideName: neutral inside the rank's range grey, a stat with no better side white).
// A missing baseline: a grey dash. Team and match chips have no
// variance and no baseline column or caption (a per-player median says nothing about a team sum).
// The picker is You, the team pills, then one "Other player" drop-down (MatchViewParts.tsx OtherPick) with the other
// players (a 1v1: one plain pill); the sort control on the filter's line: Best, Worst (inside each group; the graded
// rows from the best to the worst or the reverse, then the grey rows, a dash last), shown only with a difference
// column; with none the rows stand by label. The choice is kept while the user moves between matches in one run. The
// rank of the medians is the match view's "Compare with" row (controller.ts asks match_stats with it). In two columns
// a group reads down the left column, then the right one, so a sorted order reads top to bottom.
// Loading, empty and failed look different: grey placeholder rows; one quiet line; the red mark with Try again.
// Every string from data is React text.
import {useMemo, useState, type CSSProperties, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import type {MatchStats as BridgeMatchStats, StatInfo, StatPlayer} from '../bridge';
import {DASH, num as numText, withUnit} from '../format';
import {useDelayedBusy} from '../loading';
import {fullBand, str, teamOf, type MatchStatsState} from './MatchViewModel';
import {OtherPick, Section} from './MatchViewParts';
import {bandWord, replaysText} from './StatSummary';
import {Diff} from '../parts/Diff';
import {isLobbies, theMedian} from '../parts/lobbies';
import {sideName} from './change';
import {Icon} from './icons';

export const STATS_LOADING = 'Loading every stat of this match';
export const STATS_EMPTY = 'No stats for this match yet. They come when the replay is read.';
export const STATS_FAILED = "The stats of this match didn't load.";
export const STATS_NO_HITS = 'No stat fits the filter.';
export const SORT_WORD = 'Sort';
export const SORT_MODES = [['best', 'Best'], ['worst', 'Worst']] as const;
export type SortMode = (typeof SORT_MODES)[number][0];

/** One variance cell of Api.match_stats (backpost/stat_list.py variance). `side` is 'better' or
 * 'worse' outside the rank's middle half, 'neutral' inside it, 'even' with no range in the answer (drawn neutral),
 * 'flat' with no better side (drawn white). */
export interface Variance {
  text: string;
  side: 'better' | 'worse' | 'neutral' | 'even' | 'flat' | (string & {});
  /** The direction-corrected relative difference (plus = better); null for a grey stat or a baseline of 0. */
  rank: number | null;
}
/** Api.match_stats with the variance (player id to {stat key: cell}; player rows only). */
export type MatchStats = BridgeMatchStats & {variance?: Record<string, Record<string, Variance>>};

// The sort is kept while the user moves between matches in one run (no setting row).
let keptSort: SortMode = 'best';

/** A stored value as shown: times the registry's scale, in the one number form (format.ts num: its precision, or the
 * value decides when it has none) and its display unit ("%" joined, any other unit after a no-break space). */
export function valueText(value: unknown, info: StatInfo | undefined): string {
  const n = Number(value);
  if (!Number.isFinite(n)) {
    return DASH;
  }
  const v = n * (Number.isFinite(Number(info?.scale)) && Number(info?.scale) > 0 ? Number(info?.scale) : 1);
  return withUnit(numText(v, info?.precision), str(info?.unit));
}

interface Row {
  key: string;
  label: string;
  value: string;
  base: string | null;
  vari: Variance | null;
}
interface Group {
  key: string;
  label: string;
  rows: Row[];
}

const byLabel = (a: Row, b: Row): number => a.label.localeCompare(b.label) || a.key.localeCompare(b.key);
const GRADED = new Set(['better', 'even', 'neutral', 'worse']);

/** A graded row's place on one scale, better side up: its rank (the direction-corrected relative difference:
 * plus on the better side, 0 for a 0 difference, minus on the worse side). A baseline of 0 gives no rank: its
 * relative difference has no bound, so it sits at the far end of its side. */
function score(v: Variance): number {
  if (typeof v.rank === 'number') return v.rank;
  return v.side === 'better' ? Infinity : v.side === 'worse' ? -Infinity : 0;
}

/** One group's rows in a sort mode; no mode (no difference column): by label. Best: the graded rows from the
 * best to the worst (the better rows, the 0 rows, the worse rows); Worst: the same graded rows in the reverse order.
 * Then, in both modes, the grey rows (no better side) and last the rows with no baseline, each by label. */
export function sortRows(rows: Row[], mode: SortMode | null): Row[] {
  const out = [...rows];
  if (!mode) return out.sort(byLabel);
  const tier = (r: Row): number => (!r.vari ? 2 : GRADED.has(String(r.vari.side)) ? 0 : 1);
  return out.sort((a, b) => {
    const ta = tier(a);
    const tb = tier(b);
    if (ta !== tb) return ta - tb;
    if (ta === 0) {
      const sa = score(a.vari!);
      const sb = score(b.vari!);
      if (sa !== sb) return (mode === 'best' ? sa > sb : sa < sb) ? -1 : 1;
    }
    return byLabel(a, b);
  });
}

/** The groups of one player's stats in the answer's group order, rows by the sort mode (by label by default); `q`
 * keeps the rows whose label, key or group name holds it (case-insensitive). */
export function groupsOf(data: MatchStats, player: string, q: string, mode: SortMode | null = null): {groups: Group[]; total: number} {
  const mine = data.values?.[player] ?? {};
  const graded = data.variance?.[player] ?? {};
  const stats = data.stats ?? {};
  const query = q.trim().toLowerCase();
  const byGroup = new Map<string, Row[]>();
  let total = 0;
  const labels = new Map((data.groups ?? []).map(g => [str(g.key), str(g.label)]));
  for (const key of Object.keys(mine)) {
    const info = stats[key];
    const group = str(info?.group) || 'other';
    const label = str(info?.label) || key;
    total += 1;
    if (query && !`${label}\n${key}\n${labels.get(group) ?? group}`.toLowerCase().includes(query)) {
      continue;
    }
    const list = byGroup.get(group) ?? [];
    const b = data.baseline?.[key];
    const v = graded[key];
    list.push({key, label, value: valueText(mine[key], info), base: typeof b === 'number' && Number.isFinite(b) ? valueText(b, info) : null,
      vari: v && typeof v.text === 'string' ? v : null});
    byGroup.set(group, list);
  }
  const order = [...(data.groups ?? []).map(g => str(g.key)), ...[...byGroup.keys()].filter(k => !labels.has(k)).sort()];
  const groups = order
    .filter(k => byGroup.has(k))
    .map(k => ({key: k, label: labels.get(k) || k, rows: sortRows(byGroup.get(k)!, mode)}));
  return {groups, total};
}

function playerWord(p: StatPlayer): string {
  return p.owner ? `You (${str(p.name)})` : str(p.name);
}

const sideOf = (p: StatPlayer): '' | 'blue' | 'orange' => (p.kind === 'player' ? teamOf(p.team) : '');

/** You first; then the rows that are not a player (the teams, the match), in the engine's order;
 * then the other players: two or more in one "Other player" drop-down, exactly one (1v1) as a plain pill. */
function Picker({players, sel, onPick}: {players: StatPlayer[]; sel: string; onPick(id: string): void}): ReactElement {
  const me = players.find(p => p.owner && p.kind === 'player');
  const groups = players.filter(p => p.kind !== 'player');
  const others = players.filter(p => p.kind === 'player' && !p.owner);
  const pill = (p: StatPlayer, word: string, data: Record<string, string | undefined>): ReactElement => {
    const side = sideOf(p);
    return (
      <button type="button" className="backpost-plain backpost-row mv-seg-b mv-as-player" {...data} aria-pressed={p.id === sel} onClick={() => onPick(p.id)} key={p.id}>
        {side ? <i className={`mv-dot mv-bg-${side}`} aria-hidden="true" /> : null}
        <span>{word}</span>
      </button>
    );
  };
  return (
    <div className="mv-as-players" role="group" aria-label="Whose stats">
      {me ? pill(me, 'You', {'data-who': 'you', title: str(me.name) || undefined}) : null}
      {groups.map(p => pill(p, str(p.name), {'data-player': p.id}))}
      {others.length === 1 ? pill(others[0]!, str(others[0]!.name), {'data-who': 'other'}) : null}
      {others.length > 1 ? (
        <OtherPick
          idPrefix="as"
          className="mv-as-player"
          names={others.map(p => ({key: p.id, name: str(p.name), side: sideOf(p)}))}
          picked={others.some(p => p.id === sel) ? sel : null}
          onPick={onPick}
        />
      ) : null}
    </div>
  );
}

const HINT = 'Every stat of this match.';

/** The words and the rows' shapes (.backpost-skeleton, a row's line high), drawn only once the load
 * took 200 ms (`shapes`, ui/src/loading.ts useDelayedBusy); before that the status box is empty. */
function Loading({shapes}: {shapes: boolean}): ReactElement {
  return (
    <div id="as-loading" className="mv-as-loading" role="status" aria-busy="true" aria-label={STATS_LOADING}>
      {shapes ? (
        <>
          <p className="mv-hint">{STATS_LOADING}</p>
          {Array.from({length: 6}, (_, i) => (
            <span className="backpost-skeleton mv-as-skel" key={i} aria-hidden="true" />
          ))}
        </>
      ) : null}
    </div>
  );
}

export function AllStats({state, onRetry}: {state: MatchStatsState | null | undefined; onRetry?(): void}): ReactElement {
  const data = state?.data ?? null;
  const players = useMemo(() => (data?.players ?? []).filter(p => Object.keys(data?.values?.[p.id] ?? {}).length > 0), [data]);
  const [picked, setPicked] = useState<string | null>(null);
  const [q, setQ] = useState('');
  const [sort, setSortState] = useState<SortMode>(keptSort);
  const setSort = (mode: SortMode): void => {
    keptSort = mode;
    setSortState(mode);
  };
  const sel = picked && players.some(p => p.id === picked) ? picked : (players.find(p => p.owner) ?? players[0])?.id ?? '';
  const who = players.find(p => p.id === sel);
  const legend = str(data?.baseline_label);
  const band = bandWord(legend);
  // "Grand Champ · 3v3 median" reads "Grand Champion 3v3 median" in the hint and the thin-rank note
  const words = fullBand(legend).replace(' · ', ' ');
  const against = isLobbies(band) ? theMedian(band) : `the ${words}`;
  // The baseline is a per-player median; a team chip holds the team's sums and the match chip the play
  // time, so neither shows the baseline column or its caption (the median is not scaled: no stat of our own making).
  const isPlayer = !!who && who.kind !== 'team' && who.kind !== 'match';
  const hasBase = isPlayer && !!legend && Object.keys(data?.baseline ?? {}).length > 0;
  const replays = replaysText(data?.baseline_replays);
  const hasVar = hasBase && Object.keys((data as MatchStats | null)?.variance?.[sel] ?? {}).length > 0;
  const mode: SortMode | null = hasVar ? sort : null;
  const shown = useMemo(() => (data && sel ? groupsOf(data, sel, q, mode) : {groups: [], total: 0}), [data, sel, q, mode]);
  const hits = shown.groups.reduce((s, g) => s + g.rows.length, 0);
  // The rows' shapes show once the load took 200 ms; once shown they stay 400 ms at least (no flash)
  const shapes = useDelayedBusy(!data && !state?.error);
  let body: ReactElement;
  if (shapes) {
    body = <Loading shapes />;
  } else if (!data && state?.error) {
    body = (
      <div id="as-error" className="mv-error" role="alert">
        <Icon name="problem" />
        <span>{STATS_FAILED}</span>
        {onRetry ? <Button id="as-retry" variant="secondary" label="Try again" onClick={onRetry} /> : null}
      </div>
    );
  } else if (!data) {
    body = <Loading shapes={false} />;
  } else if (players.length === 0) {
    body = (
      <p id="as-empty" className="mv-as-empty">
        <Icon name="minus" />
        <span>{STATS_EMPTY}</span>
      </p>
    );
  } else {
    body = (
      <>
        <Picker players={players} sel={sel} onPick={setPicked} />
        <div className="mv-as-ctrl">
          <label className="mv-as-filter">
            <Icon name="search" />
            <input type="search" id="as-filter" placeholder="Filter stats" aria-label="Filter stats" value={q} onChange={event => setQ(event.target.value)} />
          </label>
          <p id="as-count" className="mv-hint" aria-live="polite">
            {q.trim()
              ? `${numText(hits, 0)} of ${numText(shown.total, 0)} stats`
              : `${numText(shown.total, 0)} stats in ${numText(shown.groups.length, 0)} ${shown.groups.length === 1 ? 'group' : 'groups'}`}
            {/* A rank cell under 500 replays names its count, in the form of the Progress note */}
            {hasBase && replays ? <span id="as-legend" className="mv-as-legend">{` · ${words.replace(/ median$/, '')}: ${replays}`}</span> : null}
          </p>
          {hasVar ? (
            <div className="mv-as-sort">
              <span className="mv-hint" id="as-sort-word">{SORT_WORD}</span>
              <div id="as-sort" className="mv-as-seg" role="group" aria-labelledby="as-sort-word">
                {SORT_MODES.map(([m, word]) => (
                  <button type="button" className="backpost-plain backpost-row mv-seg-b" data-sort={m} aria-pressed={mode === m} onClick={() => setSort(m)} key={m}>
                    {word}
                  </button>
                ))}
              </div>
            </div>
          ) : null}
        </div>
        {shown.groups.length === 0 ? <p className="mv-as-empty mv-hint">{STATS_NO_HITS}</p> : null}
        <div id="as-groups" className="mv-as-groups" role="region" aria-label={who ? `Stats of ${playerWord(who)}` : undefined}>
          {shown.groups.map(g => (
            <section className="mv-as-group" data-group={g.key} key={g.key}>
              <h3 className="mv-as-h">
                <span>{g.label}</span>
                <span className="mv-as-n">{numText(g.rows.length, 0)}</span>
              </h3>
              <dl className="mv-as-rows" style={{'--as-rows': String(Math.ceil(g.rows.length / 2))} as CSSProperties}>
                {g.rows.map(r => (
                  <div className="mv-as-row" data-key={r.key} key={r.key}>
                    <dt>{r.label}</dt>
                    <dd>{r.value}</dd>
                    {hasBase ? (
                      <dd className="mv-as-base" aria-label={r.base !== null ? `${legend} ${r.base}` : `No ${legend}`}>
                        {r.base ?? DASH}
                      </dd>
                    ) : null}
                    {hasVar ? (
                      <dd className="mv-as-var" aria-label={r.vari ? undefined : 'No baseline to compare'}>
                        {r.vari ? <Diff text={r.vari.text} side={sideName(r.vari.side)} against={band ? theMedian(band) : undefined} /> : DASH}
                      </dd>
                    ) : null}
                  </div>
                ))}
              </dl>
            </section>
          ))}
        </div>
      </>
    );
  }
  return (
    <Section title="All stats" id="m-all-stats" hint={hasBase && words ? `${HINT} Each row: this match, ${against}, the difference.` : HINT}>
      {body}
    </Section>
  );
}
