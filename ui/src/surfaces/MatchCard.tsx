// The match card: the hero of Home's latest-match card, the first Astryx surface. It lives in the element
// [data-ui-surface="match-card"] of backpost/static/app/app.html; the app controller (ui/src/shell/controller.ts) keeps the poll and hands the data over
// with window.backpostUi.update("match-card", props). The card never polls and never writes outside its host.
// The ids are the old card's ids: the page checks read them.
// Astryx: Card, Badge, Button. Hand-set (match-card.css): the type sizes of the design scale in px (the theme's
// sizes are rem of the old page), the judgement colours --pr / --dg, and the meter (bar and reference tick).
// Stats only: the line under the result is the match's first stat highlight (Highlight.tsx, line size, 24/32
// semibold). The lead stat shows once: the other highlights as tiles (up to 2), then the
// card's stats as short rows (this match, your usual and your rank band, each with its difference; matches.stat_table),
// without a stat a highlight already shows, and one legend that names both baselines. An older answer without
// `table` keeps the stat tiles. No line of advice, tone or judgement.
// While the first call is out the card draws .backpost-skeleton boxes the size of its rows (the
// result, the lead line, the stat rows), only once the load took 200 ms and then for 400 ms at least (loading.ts
// useDelayedBusy); the loading words stay in #latest-title for a screen reader. The type sizes are the scale's tokens.
import type {ReactElement} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {LatestCard, LatestReport, LatestStat, StatHighlight, StatTable, StatTableRow} from '../bridge';
import {DASH, num as numText, scoreText} from '../format';
import {gameLabel} from '../gameLabel';
import {useDelayedBusy} from '../loading';
import {APP_NAME} from '../shell/words';
import {HighlightLine, HighlightTiles, USUAL, bandStyle, highlightsOf} from './Highlight';
import {LostFacts, NoResult, isLost} from './Lost';
import {notHighlighted} from './StatSummary';
import {NewHighestTag} from './StatViews';
import {sideName, type DiffSide} from './change';
import {Diff} from '../parts/Diff';
import './match-card.css';

/**
 * The card's five states (the controller derives them from the latest_report results):
 * loading (the first call is not back), ready (a match), empty (the call worked and there is no match), stale (data
 * shown, the last refresh failed), failed (no data and the call failed).
 */
export type CardState = 'loading' | 'ready' | 'empty' | 'stale' | 'failed';

export interface MatchCardProps {
  /** The latest_report reply; null until the first reply. */
  report: LatestReport | null;
  /** Absent (a test page that hands only `report`): ready or empty from the report, loading without one. */
  state?: CardState;
  /** The local time "21:04" of the last good reply (the stale caption). */
  updated?: string;
  /** The failed state's "Try again". */
  onRetry?(): void;
  /** Live-only match: whether the old script shows its details under the card. */
  liveOpen: boolean;
  /** Opens the match view, or toggles the details of a live-only match. */
  onOpen(): void;
}

const KICKER = 'Latest match';
const NO_MATCHES = 'No matches yet';
/** The empty Home's one sentence: what shows here and when, named as the latest card counts it (the analysed
 * playlists, matches.NOT_COUNTED_WORDS): a casual or private match never lands here. No order to the player. */
const FIRST_MATCH = 'Your first Ranked 1v1, 2v2 or 3v3 match shows here when it ends.';
const LOADING = 'Loading your latest match';
const FAILED = "Your latest match didn't load.";
const RETRY = 'Try again';
// No "engine" word; the player reads that the app tries again by itself
const NOT_ANSWERING = `${APP_NAME} is not answering; it tries again.`;
export const staleText = (time: string): string => (time ? `Shown as of ${time}. ${NOT_ANSWERING}` : NOT_ANSWERING);

const str = (value: unknown): string => (typeof value === 'string' ? value : '');
const unit = (value: unknown): number => Math.max(0, Math.min(1, Number(value) || 0));

function Tile({stat}: {stat: LatestStat}): ReactElement {
  const refLabel = str(stat.ref_label);
  const ref = str(stat.ref);
  const band = str(stat.ref_band);
  return (
    <li className="mc-tile" data-key={str(stat.site_key) || undefined} style={bandStyle(band)}>
      <span className="mc-tile-label">{stat.label}</span>
      <span className="mc-tile-value">{stat.value}</span>
      <div className="mc-meter" aria-hidden="true">
        <b style={{width: `${unit(stat.bar) * 100}%`}} />
        <i className={band ? 'hl-tick-band' : undefined} style={{left: `${unit(stat.tick) * 100}%`}} />
      </div>
      <span className="mc-tile-ref">
        {refLabel ? (
          <span className={band ? 'mc-tile-ref-name mc-tile-ref-band' : 'mc-tile-ref-name'}>{ref ? `${refLabel}:` : refLabel}</span>
        ) : null}
        {refLabel && ref ? ' ' : null}
        {ref}
      </span>
      {/* The old tile's change is the Diff part too; the engine sends no side and no reference for it,
          so it is white (side none) and speaks no direction; no difference (the engine's dash) stays a grey dash */}
      {str(stat.delta).trim() === DASH ? (
        <span className="mc-tile-delta">{DASH}</span>
      ) : (
        <Diff className="mc-tile-delta" text={str(stat.delta)} side="none" />
      )}
    </li>
  );
}

/** The legend sentence and the list's name, as the old card words them. */
function legendOf(stats: LatestStat[], rankKnown?: boolean): {legend: string; label: string} {
  const first = stats[0];
  if (!first) {
    return {legend: '', label: ''};
  }
  const name = str(first.ref_legend) || str(first.ref_label);
  if (first.ref_mode) {
    const band = str(first.ref_label);
    const known = rankKnown !== false && first.ref_known !== false;
    return known
      ? {legend: `Bar is you. Tick is the ${band} median.`, label: `Your numbers against ${band}, your rank`}
      : {legend: `Bar is you. Tick is the ${band} median, not your rank.`, label: `Your numbers against the ${band} median`};
  }
  const words = name.split(' · ').join(', ').replace(/^(Grand Champ|GC) avg(erage)?$/i, 'GC average');
  return {legend: `Bar is you. Tick is the ${words}.`, label: `Your numbers against the ${name}`};
}

/** One stat row: the short name, this match, then your usual (when present) and the band, each value with its difference.
 * Each difference is the Diff part: against your usual white, against the band in the engine's side colour
 * (the row's `side`, stat_list.range_side). `band` is the column head, for the spoken reference. */
function Row({row, band, showUsual}: {row: StatTableRow; band: string; showUsual: boolean}): ReactElement {
  const pair = (value: unknown, diff: unknown, side: DiffSide, against: string | undefined): ReactElement =>
    str(value) ? (
      <>
        <span className="mc-row-num">{str(value)}</span> <Diff className="mc-row-diff" text={str(diff)} side={side} against={against} />
      </>
    ) : (
      <span className="mc-row-num">–</span>
    );
  return (
    <tr data-key={row.key}>
      <th scope="row" aria-label={str(row.short) && str(row.short) !== row.label ? row.label : undefined} title={row.label}>
        {str(row.short) || row.label}
      </th>
      <td className="mc-row-v">{row.value_text}</td>
      {showUsual ? <td>{pair(row.usual_text, row.usual_diff_text, 'usual', 'your usual')}</td> : null}
      <td>{pair(row.band_text, row.band_diff_text, sideName((row as StatTableRow & {side?: unknown}).side), band ? `the ${band} median` : undefined)}</td>
    </tr>
  );
}

/** The rows (this match, your usual when present, and the band, each with its difference). */
function Rows({table, rows}: {table: StatTable; rows: StatTableRow[]}): ReactElement {
  const band = str(table.band_label);
  const showUsual = rows.some(row => Boolean(str(row.usual_text)));
  const label = band
    ? showUsual
      ? `Your stats against your usual and ${band}`
      : `Your stats against ${band}`
    : showUsual
      ? 'Your stats against your usual'
      : 'Your stats';
  return (
    <table id="latest-stats" className="mc-rows" aria-label={label}>
      <thead>
        <tr>
          <th scope="col">Stat</th>
          <th scope="col">This match</th>
          {showUsual ? <th scope="col">{USUAL}</th> : null}
          <th scope="col">{band || 'Rank'}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(row => (
          <Row row={row} band={band} showUsual={showUsual} key={row.key} />
        ))}
      </tbody>
    </table>
  );
}

/** Every graph has a key: the key of the rows' baselines, once, above the tiles and the rows: one item for
 * each baseline with its tick as on the tiles. Height-neutral: the same line, moved above the marks (a bar sample would
 * wrap the line at 1280 px and Home must not scroll). */
function RowsKey({table}: {table: StatTable}): ReactElement | null {
  const band = str(table.band_label);
  const usualRows = (table.rows ?? []).filter(r => Boolean(str(r.usual_text)));
  const window = Number(table.window) || 0;
  const ns = usualRows
    .map(r => r.usual_n)
    .filter((n): n is number => typeof n === 'number' && Number.isFinite(n) && n > 0);
  const earlier = ns.length > 0 ? Math.max(...ns.map(n => Math.floor(n))) : 0;
  const count = usualRows.length > 0 ? (earlier > 0 && (!window || earlier < window) ? earlier : window || earlier) : 0;
  const scope = str(table.scope);
  if (!count && !band) {
    return null;
  }
  return (
    <p id="latest-legend" className="mc-legend2" style={bandStyle(table.band)}>
      {count > 0 ? (
        <span>
          <i className="hl-key hl-tick-own" aria-hidden="true" />
          {`${USUAL}: your average in your last ${[numText(count, 0), scope].filter(Boolean).join(' ')} matches before this match`}
        </span>
      ) : null}
      {band ? (
        <span>
          <i className="hl-key hl-tick-band" aria-hidden="true" />
          {`${band}: the median ${[band, str(table.mode)].filter(Boolean).join(' ')} ranked match`}
        </span>
      ) : null}
    </p>
  );
}

/** The old tiles' legend: above the tiles, a sample before each sentence (the bar, then the tick, in the colour of
 * `band` as on the tiles); the words stay one text ("Bar is you. Tick is the Champion I median."). */
function TilesKey({legend, band, hidden}: {legend: string; band: string; hidden: boolean}): ReactElement {
  const lead = 'Bar is you. ';
  const split = legend.startsWith(lead);
  return (
    <p id="latest-legend" hidden={hidden} style={bandStyle(band)}>
      {split ? <i className="mc-key-bar" aria-hidden="true" /> : null}
      {split ? lead : null}
      <i className={band ? 'hl-tick-band' : undefined} aria-hidden="true" />
      {split ? legend.slice(lead.length) : legend}
    </p>
  );
}

/** The stat tiles that a highlight does not already show: by the tile's site key and the highlight's measure (a
 * tile without a key by its label). */
function rest(stats: LatestStat[], highlights: StatHighlight[]): LatestStat[] {
  return notHighlighted(stats, highlights, stat => stat.site_key, stat => stat.label);
}

// No replay word on this card in any state. A live-only match's
// note ("Replay pending", "Replay not available", "Analysing", ...) is neither its caption part nor its title; the
// result leads. Session and Matches keep the note.
function metaOf(latest: LatestCard, live: boolean): string[] {
  const list = live
    ? [gameLabel(latest), latest.weekday ? `${latest.weekday} ${str(latest.time)}` : str(latest.time)]
    : [
        gameLabel(latest),
        latest.weekday ? `${latest.weekday} ${str(latest.time)}` : '',
        str(latest.played),
      ];
  return list.filter(Boolean);
}

export function MatchCard({report: given, state: asked, updated, onRetry, liveOpen, onOpen}: MatchCardProps): ReactElement {
  const report0 = given ?? null;
  // Loading and failed have no data to show (a data state handed without a report shows loading); the card keeps every
  // kept id in all five states, hidden where it has nothing.
  const given0: CardState = !report0 && asked !== 'failed' ? 'loading' : asked ?? (report0?.latest ? 'ready' : 'empty');
  // The shapes show once the load took 200 ms; once shown they stay 400 ms at least, so an answer that comes
  // just after them waits that long (no flash of shapes)
  const shapes = useDelayedBusy(given0 === 'loading');
  const state: CardState = shapes ? 'loading' : given0;
  const loading = state === 'loading';
  const noData = state === 'loading' || state === 'failed';
  const report = noData ? null : report0;
  const latest = report?.latest ?? null;
  // A lost match (no normal end): no result word, no details toggle; its facts in place of the stats
  const lost = isLost(latest);
  const live = latest !== null && latest.replay === false && !lost;
  // A live-only match has details only when its live report gave a stat, a headline or a goal (what the details
  // under the card draw, HomeLatest.tsx); with no live report (the in-game overlay off) there is nothing to toggle
  const head = live && latest.live_headline && typeof latest.live_headline === 'object'
    ? latest.live_headline as {line?: unknown; sub?: unknown} : null;
  const filled = (v: unknown): boolean => Array.isArray(v) && v.length > 0;
  const details = live && (filled(latest.live_metrics) || filled(latest.goals_live) || !!(head && (head.line || head.sub)));
  const game = latest !== null && !live && latest.game_id != null;
  // The highlights of a game with a replay; null (absent, a live-only match, an abandoned match) draws nothing
  const listed = game && latest?.won != null ? highlightsOf(latest?.insights?.highlights) : null;
  const lead = listed?.[0] ?? null;
  const title = state === 'loading' ? LOADING
    : state === 'failed' ? FAILED
    : !latest
      ? str(report?.empty?.no_matches) || NO_MATCHES
      : '';
  const failed = state === 'failed';
  const stale = state === 'stale';
  const meta = latest ? metaOf(latest, live) : [];

  const scored = latest !== null && latest.own != null && latest.opp != null;
  const word = !scored || lost ? '' : latest.won === true ? 'Win' : latest.won === false ? 'Loss' : '';
  const band = latest && !lost ? str(latest.band_label) : '';
  // The rows of matches.stat_table when the answer has them (a game with a replay), else the old stat tiles
  const table = game && !lost && latest?.table && Array.isArray(latest.table.rows) ? latest.table : null;
  const rows = table ? notHighlighted(table.rows ?? [], listed ?? [], row => row.key, row => row.label) : [];
  const stats = table ? [] : rest(latest && Array.isArray(latest.stats) ? latest.stats : [], listed ?? []);
  const {legend, label} = legendOf(stats, latest?.rank_known);
  // Beside the rows the lead line holds the first highlight and the tiles at most 2 others (the
  // lead stat shows once; no empty caption when the lead is the only one). Without the rows the tiles are as before:
  // up to 3, the empty caption for `[]`.
  const tiles = table && lead ? (listed ?? []).slice(1, 3) : listed;
  const tilesShown = tiles !== null && tiles.length === 0 && lead !== null ? null : tiles;
  // The rank that the colours compare with. While the own rank is not read, the badge names no rank and the highlights
  // name the one that stands in; a match that no rank compares with, such as a Casual one, has no colour key
  const colourRank = str(table?.band_label) || (latest?.rank_known === false ? str(listed?.find(h => h.band_label)?.band_label) : band);

  return (
    <Card className="mc" padding={5} elevation="none" data-card="match" data-state={state} aria-busy={state === 'loading' ? true : undefined}>
      <div className="mc-cap">
        <h2 id="latest-kicker">{KICKER}</h2>
        <p id="latest-meta" hidden={meta.length === 0}>
          {meta.map((part, i) => (
            <span key={i}>{part}</span>
          ))}
        </p>
      </div>
      <p id="latest-stale" role="status" hidden={!stale}>
        {stale ? staleText(str(updated)) : null}
      </p>
      <div className="mc-result" hidden={!scored && !band && !lost}>
        <p id="latest-res" hidden={!scored}>
          {word ? <span className={word === 'Win' ? 'mc-win' : 'mc-loss'}>{word}</span> : null}
          {word ? ' ' : null}
          {scored ? scoreText(latest.own, latest.opp) : null}
        </p>
        {lost ? <NoResult id="latest-noresult" /> : null}
        {/* The lead stats this game set as the owner's highest (a replay game only), beside the result */}
        {game && !lost ? <NewHighestTag items={latest?.records_new?.items} label={str(latest?.records_new?.label)} /> : null}
        <Badge id="latest-rank" variant="neutral" label={band} hidden={!band} />
      </div>
      {/* The lead line and the actions share one row (they wrap when the card is narrow), so Home at 1280x800
          scrolls no more than before the highlight tiles came. Omitted on lost matches with no title/actions. */}
      {!lost || title || lead || game || details || failed ? (
        <div className="mc-lead-row">
          <h2 id="latest-title" className={lead ? 'mc-lead' : loading ? 'mc-sr' : undefined} hidden={!title && !lead}>
            {lead ? <HighlightLine h={lead} id="latest-lead" /> : title}
          </h2>
          <div className="mc-acts" hidden={!game && !details && !failed}>
            <Button id="latest-retry" size="lg" variant="secondary" label={RETRY} hidden={!failed} onClick={() => onRetry?.()} />
            <Button
              id="open-latest"
              size="lg"
              variant={live ? 'secondary' : 'primary'}
              label={live ? (liveOpen ? 'Hide details' : 'Show details') : 'Open match'}
              aria-expanded={details ? liveOpen : undefined}
              hidden={!game && !details}
              onClick={onOpen}
            />
          </div>
        </div>
      ) : null}
      {loading && shapes ? (
        <div className="mc-skel" aria-hidden="true">
          <span className="backpost-skeleton mc-skel-res" />
          <span className="backpost-skeleton mc-skel-lead" />
          <span className="mc-skel-rows">
            {[0, 1, 2, 3].map(i => (
              <span className="backpost-skeleton mc-skel-row" key={i} />
            ))}
          </span>
        </div>
      ) : null}
      <p id="latest-empty" className="mc-empty" hidden={state !== 'empty' || latest !== null}>
        {state === 'empty' && latest === null ? FIRST_MATCH : null}
      </p>
      {lost && latest ? <LostFacts m={latest} id="latest-lost" /> : null}
      <div className="mc-stats" hidden={listed === null && stats.length === 0 && rows.length === 0}>
        {/* The key stands once, above the marks it names */}
        {table && rows.length > 0 ? (
          <RowsKey table={table} />
        ) : (
          <TilesKey legend={legend} band={str(stats[0]?.ref_band)} hidden={stats.length === 0} />
        )}
        {colourRank && (rows.length > 0 || (tilesShown && tilesShown.length > 0)) ? (
          <p id="latest-colour-key" className="mc-colour-key">
            <b className="mc-key-pos">Green</b> or <b className="mc-key-neg">red</b>
            {`: outside the middle half of ${colourRank} matches. Grey: inside it.`}
          </p>
        ) : null}
        <HighlightTiles list={tilesShown} max={table ? 2 : 3} id="latest-highlights" />
        {table && rows.length > 0 ? (
          <Rows table={table} rows={rows} />
        ) : (
          <ul id="latest-stats" aria-label={label || undefined} hidden={stats.length === 0}>
            {stats.map((stat, i) => (
              <Tile key={`${i}-${stat.label}`} stat={stat} />
            ))}
          </ul>
        )}
      </div>
    </Card>
  );
}
