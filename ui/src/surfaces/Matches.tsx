// The Matches list and its rail. Two surfaces in backpost/static/app/app.html, inside #page-matches:
// "matches-list" (the full table, shown when no match is open) and "matches-rail" (the narrow list beside an open
// match). The match view is MatchView.tsx. A live-only row opens its match in the match pane like
// any row (MatchViewLive.tsx); no row opens details in place. The app controller keeps the list, the playlist filter
// and the open match, and hands both surfaces the same props object with window.backpostUi.update; a surface never polls,
// never calls the bridge and never writes outside its host. Every string from data is React text. The ids and data
// attributes are the page's (#m-sessions, #rail-list, [data-game], [data-live], .m-mode).
// One card with Matches title + filter in its head, one role="table" subgrid for the whole
// list (sticky header row, 40 px day rows, 48 px match rows, Length column omitted when no row carries length_s,
// muted not-counted rows, Replay state column), and the stat line key drawn under the table.
import {memo, useEffect, useLayoutEffect, useMemo, useRef, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {MatchList, MatchResult, MatchRow, MatchSession, MatchSummary} from '../bridge';
import {num, rowScore, SCORE_SEP, scoreParts} from '../format';
import {PANE_OWED, openRowOf, returnFocus} from '../focusKeep';
import {gameLabel} from '../gameLabel';
import {useDelayedBusy} from '../loading';
import {enter, type MotionHandle} from '../motion';
import {Diff} from '../parts/Diff';
import {VisualKey, type KeyItem} from '../parts/VisualKey';
import {REPLAY} from '../shell/words';
import {Icon} from './icons';
import {NO_RESULT, isLost, lostText} from './Lost';
import {lineParts, lineText, matchRowName, noteLine, railRowName} from './rowWords';
import './matches.css';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');
/** A count: a whole number (format.ts num: "1,183"; no value is the en dash). */
const whole = (value: unknown): string => num(value, 0);

/** Fields not yet typed in bridge.ts (pattern of StatViews.tsx:280): a replay row's `length_s` (whole seconds,
 * absent when unknown). backpost/matches.py match_list. */
type ExtMatchRow = MatchRow & {
  length_s?: number;
};
/** The strip (backpost/matches.py strip_summaries) of each filter, keyed "all", "1v1", "2v2",
 * "3v3", each with its label ("Last 10 ranked games", "Last 7 ranked games", "Last ranked game"). Not yet typed in
 * bridge.ts. */
type StripSummary = MatchSummary & {
  label?: string;
};
type ExtMatchList = MatchList & {
  summaries?: Record<string, StripSummary | undefined>;
};

/** The note of a live row whose playlist Backpost does not count (backpost/matches.py NOT_COUNTED_NOTE). */
const NOT_COUNTED = 'Not counted';

export interface MatchesProps {
  /** The last list that loaded; null until the first one has. */
  list: MatchList | null;
  /** Set when the last load failed: shown above the list the page keeps. */
  error: string;
  /** The playlist filter: "", "1v1", "2v2" or "3v3". */
  mode: string;
  /** The open match (the rail marks it); null in the table. */
  sel: number | null;
  /** The open live-only match by its guid, without dashes, upper case (the rail marks it); null otherwise. */
  selLive?: string | null;
  /** Opens the match view of a game. */
  onGame(gameId: number): void;
  /** Opens a live-only match in the match pane. */
  onLive(matchGuid: string): void;
  /** From the rail: opens a live-only match in the match pane (the rail keeps its place). */
  onRailLive(matchGuid: string): void;
  onMode(mode: string): void;
  /** From the rail: back to the table. */
  onTable(): void;
  /** Loads the list again (the Try again button of a failed load); no button without it. */
  onRetry?(): void;
  /** True when older sessions remain after the loaded pages. */
  hasMore?: boolean;
  /** True while the next older page is loading. */
  moreLoading?: boolean;
  /** True when the last older-page request failed (the loaded sessions stay). */
  moreError?: boolean;
  /** Loads the next older page when the user scrolls near the end of the list. */
  onLoadMore?(): void;
  /** Retries a failed older-page request. */
  onMoreRetry?(): void;
}

const NO_MATCHES = 'No matches yet';
const NO_MATCHES_NEXT = 'Your matches show here when they end.';
/** A picked playlist with no match. No button: "All" is in the same row. */
const noHits = (mode: string): string => `No Ranked ${mode} matches yet`;
const noHitsNext = (mode: string): string => `A Ranked ${mode} match shows here when it ends.`;
/** The screen-reader line while the first list loads (the boxes themselves are not read). */
const LOADING = 'Loading matches';
/** The screen-reader line while an older page loads at the end of the list. */
const LOADING_MORE = 'Loading older matches';
/** The loading boxes: one session of a typical length. */
const SKELETON_ROWS = 6;
/** The loading boxes at the end of the list while an older page loads. */
const MORE_SKELETON_ROWS = 3;
/** One text for a failed list, whatever the engine or the controller said. */
const LIST_FAILED = 'Matches could not be loaded.';
/** One text for a failed older page, at the end of the list. */
const MORE_FAILED = "Older matches didn't load.";
/** One order in the app, as the Progress switch. */
const MODES: [string, string][] = [
  ['', 'All'],
  ['1v1', '1v1'],
  ['2v2', '2v2'],
  ['3v3', '3v3'],
];
const FORM_LABEL = 'W won, L lost. One square per game, oldest left.';
/** The strip holds the last STRIP_GAMES ranked games; with none, as many empty squares and one line. */
const STRIP_GAMES = 10;
const STRIP_EMPTY = 'Each ranked game fills one square.';

// ---- row helpers and grouping

function isNotCounted(m: MatchRow): boolean {
  return m.replay === false && str(m.note).startsWith(NOT_COUNTED);
}

function lengthOf(m: MatchRow): string {
  const sec = (m as ExtMatchRow).length_s;
  if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) {
    return '';
  }
  const total = Math.round(sec);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

function hasAnyLength(list: MatchList | null): boolean {
  return (list?.sessions ?? []).some(s =>
    s.rows.some(r => {
      const sec = (r as ExtMatchRow).length_s;
      return typeof sec === 'number' && Number.isFinite(sec) && sec >= 0;
    }),
  );
}

/** Replay column state: "read" (grey), "not read" (grey), or "waiting for the file" (--color-icon-yellow). The engine
 * sends no state field: a replay row (`replay` true) is read; a live row waits while its note is the run's step
 * (matches.py live_note: LIVE_NOTE "Replay coming", ANALYSING_NOTE "Reading replay"); any other note is not read. */
function replayState(m: MatchRow, lost: boolean): {text: string; waiting: boolean} {
  if (m.replay !== false) {
    return {text: 'read', waiting: false};
  }
  const note = str(m.note);
  const waiting = !lost && !m.missing && (note === REPLAY.coming || note === REPLAY.reading);
  return waiting ? {text: 'waiting for the file', waiting: true} : {text: 'not read', waiting: false};
}

/** True when the playlist filter leaves this row. */
export function rowShown(row: MatchRow, mode: string): boolean {
  return !mode || row.mode === mode;
}

/** The rows of a session the playlist filter leaves. */
export function rowsShown(session: MatchSession, mode: string): MatchRow[] {
  return session.rows.filter(row => rowShown(row, mode));
}

const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/** A session header counts counted games (games + tracked live matches), matching Session. */
function headOf(
  session: MatchSession,
  rows: MatchRow[],
): {wins: number; losses: number; abandoned: number; lost: number; n: number; notCounted: number; span: string} {
  const notCounted = rows.filter(isNotCounted).length;
  const lostRows = rows.filter(isLost).length;
  const counted = rows.filter(r => !isNotCounted(r) && !isLost(r));
  if (rows.length === session.rows.length) {
    const n = finite(session.count)
      ? session.count
      : session.session !== false
        ? counted.length
        : rows.length;
    const wins = finite(session.wins) ? session.wins : counted.filter(r => r.result === 'Win').length;
    const losses = finite(session.losses) ? session.losses : counted.filter(r => r.result === 'Loss').length;
    const abandoned = finite(session.abandoned)
      ? session.abandoned
      : counted.filter(r => r.result === 'Abandoned').length;
    const lost = finite(session.lost) ? session.lost : lostRows;
    return {wins, losses, abandoned, lost, n, notCounted, span: session.span};
  }
  const first = rows[0];
  const last = rows[rows.length - 1];
  const span = rows.length === 1 ? str(first?.time) : `${str(last?.time)} to ${str(first?.time)}`;
  return {
    wins: counted.filter(r => r.result === 'Win').length,
    losses: counted.filter(r => r.result === 'Loss').length,
    abandoned: counted.filter(r => r.result === 'Abandoned').length,
    lost: lostRows,
    n: session.session !== false ? counted.length : rows.length,
    notCounted,
    span,
  };
}

interface Group {
  session: MatchSession;
  rows: MatchRow[];
  head: ReturnType<typeof headOf>;
}

function groupsOf(list: MatchList | null, mode: string): Group[] {
  return (list?.sessions ?? [])
    .map(session => {
      const rows = rowsShown(session, mode);
      return {session, rows, head: headOf(session, rows)};
    })
    .filter(group => group.rows.length > 0);
}

function dayMeta(session: MatchSession, head: ReturnType<typeof headOf>): string {
  const parts: string[] = [`${whole(head.n)} ${head.n === 1 ? 'game' : 'games'}`];
  if (session.session !== false) {
    const rec = [
      `${whole(head.wins)} ${head.wins === 1 ? 'win' : 'wins'}`,
      `${whole(head.losses)} ${head.losses === 1 ? 'loss' : 'losses'}`,
    ];
    if (head.abandoned > 0) {
      rec.push(`${whole(head.abandoned)} abandoned`);
    }
    parts.push(rec.join(', '));
    if (head.lost > 0) {
      parts.push(`${whole(head.lost)} no result`);
    }
    if (head.notCounted > 0) {
      parts.push(`${whole(head.notCounted)} not counted`);
    }
  }
  if (head.span) {
    parts.push(head.span);
  }
  return parts.join(' · ');
}

const keyOf = (m: MatchRow, idx: number): string =>
  m.replay === false ? (str(m.match_guid) ? `live-${m.match_guid}` : `nc-${idx}`) : `g${m.game_id}`;

// ---- small parts

/** The result as a letter in its judgement colour; an abandoned match is a dash, a lost match too. */
function Mark({result, lost, badge}: {result: MatchResult; lost?: boolean; badge?: boolean}): ReactElement {
  const cls = badge ? 'ml-mark ml-badge' : 'ml-mark';
  if (lost || result === 'Abandoned') {
    return (
      <span className={`${cls} ml-quiet`} title={lost ? NO_RESULT : 'Abandoned'}>
        –
      </span>
    );
  }
  const win = result === 'Win';
  return <span className={`${cls} ${win ? 'ml-w' : 'ml-l'}`}>{win ? 'W' : 'L'}</span>;
}

/** Wins and losses: a count above zero in its judgement colour; a zero in the quiet grey. */
function Record({wins, losses}: {wins: number; losses: number}): ReactElement {
  return (
    <span className="ml-record">
      <span className={Number(wins) > 0 ? 'ml-w' : 'ml-quiet'}>{whole(wins)}W</span>{' '}
      <span className={Number(losses) > 0 ? 'ml-l' : 'ml-quiet'}>{whole(losses)}L</span>
    </span>
  );
}

/** The playlist filter: the table card's head and the rail's head hold the same control. */
function Filters({mode, onMode}: Pick<MatchesProps, 'mode' | 'onMode'>): ReactElement {
  return (
    <div className="ml-seg m-mode" role="group" aria-label="Playlist size">
      {MODES.map(([value, label]) => (
        <button
          type="button"
          className="ml-seg-b backpost-plain backpost-row"
          data-mode={value}
          aria-pressed={mode === value}
          onClick={() => onMode(value)}
          key={value}>
          {label}
        </button>
      ))}
    </div>
  );
}

/** A failed load: one text and a Try again button, above or below the list the page keeps. */
function ListError({
  id,
  rail,
  text = LIST_FAILED,
  buttonId,
  onRetry,
}: {id: string; rail?: boolean; text?: string; buttonId?: string; onRetry?: () => void}): ReactElement {
  return (
    <div id={id} className={`ml-error${rail ? ' mr-error' : ''}`} role="alert">
      <Icon name="problem" />
      <span className="ml-error-text">{text}</span>
      {onRetry ? (
        <Button
          id={buttonId ?? (rail ? 'rail-retry' : 'm-retry')}
          variant="secondary"
          size="sm"
          label="Try again"
          onClick={onRetry}
        />
      ) : null}
    </div>
  );
}

// ---- the table

/** The strip of the picked filter (engine `summaries`, "all" for no filter); null when the answer has none. */
function stripOf(list: MatchList | null, mode: string): StripSummary | null {
  return (list as ExtMatchList | null)?.summaries?.[mode || 'all'] ?? null;
}

/** The last ranked games' record leads alone at the highlight size, with the form strip
 * (oldest left, newest right: the engine sends the form newest first). It stays under every filter and draws that
 * filter's games with the engine's label. No game yet: grey "0W 0L", ten empty squares and one line. A filter change
 * fades the new strip in (motion.ts enter 'fade', --dur-fast); under reduced motion nothing moves. */
function Summary({strip, mode}: {strip: StripSummary; mode: string}): ReactElement {
  const tile = useRef<HTMLDivElement | null>(null);
  const shown = useRef<string | null>(null);
  const move = useRef<MotionHandle | null>(null);
  useLayoutEffect(() => {
    if (shown.current !== null && shown.current !== mode) {
      move.current?.cancel();
      move.current = enter(tile.current, 'fade');
    }
    shown.current = mode;
  }, [mode]);
  useEffect(() => () => move.current?.cancel(), []);
  const form = [...(strip.form ?? [])].reverse();
  return (
    <div id="m-band" className="ml-band">
      <div className="ml-tile" ref={tile}>
        <p className="ml-tile-label">{str(strip.label)}</p>
        <div className="ml-rec-row">
          <p className="ml-tile-value">
            <Record wins={strip.wins} losses={strip.losses} />
          </p>
          {form.length > 0 ? (
            <p className="ml-form" role="img" aria-label={FORM_LABEL}>
              {form.map((result, i) => (
                <Mark result={result} key={i} />
              ))}
            </p>
          ) : (
            <>
              <p className="ml-form" aria-hidden="true">
                {Array.from({length: STRIP_GAMES}, (_, i) => (
                  <span className="ml-mark ml-slot" key={i} />
                ))}
              </p>
              <span className="ml-form-cap">{STRIP_EMPTY}</span>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

/** The key of the stat line, drawn under the table. No sample mark: each
 * colour is named by its word, drawn in that colour (matches.css .ml-key b), so the key never leans on colour alone. */
const LINE_KEY: KeyItem[] = [
  {mark: null, text: 'Difference to the rank median:'},
  {mark: null, name: 'better', text: <><b data-side="better">green</b> outside the rank’s middle half, toward the higher ranks</>},
  {mark: null, name: 'worse', text: <><b data-side="worse">red</b> outside it, away from them</>},
  {mark: null, name: 'neutral', text: <><b data-side="neutral">grey</b> inside the middle half</>},
  {mark: null, name: 'none', text: <><b data-side="none">white</b> no rank trend</>},
];

function LineKey(): ReactElement {
  return <VisualKey className="ml-key" label="Key" items={LINE_KEY} />;
}

/** Score cell: "1-4" (format.ts scoreText form), own goals 600 primary, the rest grey (muted row: all grey). */
function ScoreCell({m, muted}: {m: MatchRow; muted?: boolean}): ReactElement {
  const parts = scoreParts(m.own, m.opp, m.score);
  if (parts) {
    return (
      <span className="ml-score" role="cell">
        <span className={muted ? undefined : 'ml-score-own'}>{parts[0]}</span>
        {SCORE_SEP}
        <span>{parts[1]}</span>
      </span>
    );
  }
  return (
    <span className="ml-score" role="cell">
      {str(m.score)}
    </span>
  );
}

/** The Stat that stood out cell: live note, lost match fact line, an abandoned game's note (matches.py
 * ABANDONED_LINE), or stat highlight text line. A replay row with a highlight and a note (a short game: matches.py
 * SHORT_NOTE) shows the highlight, then the note in the note's muted style. */
function Line({m, note}: {m: MatchRow; note: string | null}): ReactElement {
  const p = lineParts(m.highlight);
  if (note != null && (!p || m.replay === false)) {
    return (
      <span className="ml-line ml-note" role="cell" title={note || undefined}>
        {note}
      </span>
    );
  }
  if (!p) {
    return <span className="ml-line" role="cell" />;
  }
  return (
    <span className="ml-line" role="cell" title={[lineText(m.highlight), note].filter(Boolean).join(' · ')}>
      <span className="ml-hl-name">{p.name}</span> <span className="ml-hl-v">{p.value}</span>{' '}
      {p.diff != null ? (
        <>
          <Diff className="ml-hl-d" text={p.diff} side={p.side} />{' '}
          <span className="ml-hl-ref">{p.ref}</span>
        </>
      ) : p.usual != null ? (
        <span className="ml-hl-ref ml-hl-usual">{p.usual}</span>
      ) : null}
      {note ? <span className="ml-note">{` · ${note}`}</span> : null}
    </span>
  );
}

function TableHeader({hasLength}: {hasLength: boolean}): ReactElement {
  return (
    <div className="ml-thead" role="row">
      <span role="columnheader" className="ml-col ml-col-res" aria-label="Result" />
      <span role="columnheader" className="ml-col ml-col-r">
        Score
      </span>
      <span role="columnheader" className="ml-col">
        Time
      </span>
      <span role="columnheader" className="ml-col">
        Playlist
      </span>
      {hasLength ? (
        <span role="columnheader" className="ml-col">
          Length
        </span>
      ) : null}
      <span role="columnheader" className="ml-col">
        Stat that stood out
      </span>
      <span role="columnheader" className="ml-col ml-col-r">
        Replay
      </span>
    </div>
  );
}

function TableRow({
  m,
  hasLength,
  onGame,
  onLive,
}: {m: MatchRow; hasLength: boolean} & Pick<MatchesProps, 'onGame' | 'onLive'>): ReactElement {
  const live = m.replay === false;
  const lost = isLost(m);
  const notCounted = isNotCounted(m);
  const note = lost ? lostText(m) : str(m.note);
  // A replay row with a note (an abandoned game: no stat highlight; a short game: beside its highlight) shows the
  // note in the line's muted style, with "Ended early" before it where the live report set it
  const shown = lost || live || note ? noteLine(m, lost, note) : null;
  const label = gameLabel(m);
  const len = hasLength ? lengthOf(m) : '';
  const rep = replayState(m, lost);

  if (notCounted) {
    const reason = str(m.note);
    const cells = (
      <>
        <span className="ml-res" role="cell" />
        <ScoreCell m={m} muted />
        <span className="ml-time" role="cell">
          {m.time}
        </span>
        <span className="ml-pl" role="cell" title={label || undefined}>
          {label}
        </span>
        <span className="ml-nc-reason ml-note" role="cell" title={reason || undefined}>
          {reason}
        </span>
      </>
    );
    const guid = str(m.match_guid);
    if (!live && m.game_id != null) {
      const id = Number(m.game_id);
      return (
        <li className="ml-item">
          <button
            type="button"
            className="ml-row ml-not-counted trow backpost-plain backpost-row"
            role="row"
            data-game={id}
            aria-label={matchRowName(m, lost, note)}
            onClick={() => onGame(id)}>
            {cells}
          </button>
        </li>
      );
    }
    if (guid) {
      return (
        <li className="ml-item">
          <button
            type="button"
            className="ml-row ml-not-counted trow backpost-plain backpost-row"
            role="row"
            data-live={guid}
            aria-label={matchRowName(m, lost, note)}
            onClick={() => onLive(guid)}>
            {cells}
          </button>
        </li>
      );
    }
    return (
      <li className="ml-item">
        <div className="ml-row ml-not-counted" role="row">
          {cells}
        </div>
      </li>
    );
  }

  const cells = (
    <>
      <span className="ml-res" role="cell">
        <Mark result={m.result} lost={lost} badge />
      </span>
      <ScoreCell m={m} />
      <span className="ml-time" role="cell">
        {m.time}
      </span>
      <span className="ml-pl" role="cell" title={label || undefined}>
        {label}
      </span>
      {hasLength ? (
        <span className="ml-len" role="cell">
          {len ? (
            <>
              <span>{len}</span>
              {m.overtime ? (
                <>
                  {' '}
                  <span className="ml-ot">OT</span>
                </>
              ) : null}
            </>
          ) : null}
        </span>
      ) : null}
      <Line m={m} note={shown} />
      <span className={`ml-rep${rep.waiting ? ' ml-rep-wait' : ''}`} role="cell">
        {rep.text}
      </span>
    </>
  );

  if (live) {
    const guid = str(m.match_guid);
    return (
      <li className="ml-item">
        <button
          type="button"
          className="ml-row trow backpost-plain backpost-row"
          role="row"
          data-live={guid}
          aria-label={matchRowName(m, lost, note)}
          onClick={() => onLive(guid)}>
          {cells}
        </button>
      </li>
    );
  }
  const id = Number(m.game_id);
  return (
    <li className="ml-item">
      <button
        type="button"
        className="ml-row trow backpost-plain backpost-row"
        role="row"
        data-game={id}
        aria-label={matchRowName(m, lost, note)}
        onClick={() => onGame(id)}>
        {cells}
      </button>
    </li>
  );
}

/** Loading boxes at the exact frame sizes of the final table (40 px day row, 48 px match rows). */
const box = (kind: string): ReactElement => <span className={`backpost-skeleton ${kind}`} />;

function SkeletonHead(): ReactElement {
  return (
    <div className="ml-band ml-skel" aria-hidden="true">
      <div className="ml-tile">
        {box('ml-sk-cap ml-sk-label')}
        <div className="ml-rec-row">
          {box('ml-sk-hl ml-sk-record')}
          {box('ml-sk-form')}
        </div>
      </div>
    </div>
  );
}

function Skeleton({mode, onMode}: Pick<MatchesProps, 'mode' | 'onMode'>): ReactElement {
  return (
    <div className="ml-skel" aria-hidden="true">
      <div className="ml-table">
        <div className="ml-card-head">
          <h2 className="ml-card-title">Matches</h2>
          <Filters mode={mode} onMode={onMode} />
        </div>
        <div className="ml-grid">
          <TableHeader hasLength />
          <div className="ml-sess">
            <div className="ml-day">
              <span className="ml-day-cell">
                {box('ml-sk-cap ml-sk-name')}
                {box('ml-sk-cap ml-sk-span')}
              </span>
            </div>
            {Array.from({length: SKELETON_ROWS}, (_, i) => (
              <div className="ml-item" key={i}>
                <div className="ml-sk-row">
                  <span className="ml-sk-cell">{box('ml-sk-badge')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w32')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w40')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w72')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w40')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-fill')}</span>
                  <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w48')}</span>
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

function MoreSkeleton({hasLength}: {hasLength: boolean}): ReactElement {
  return (
    <div className="ml-sess ml-skel ml-more-skel" aria-hidden="true">
      <div className="ml-day">
        <span className="ml-day-cell">
          {box('ml-sk-cap ml-sk-name')}
          {box('ml-sk-cap ml-sk-span')}
        </span>
      </div>
      {Array.from({length: MORE_SKELETON_ROWS}, (_, i) => (
        <div className="ml-item" key={i}>
          <div className="ml-sk-row">
            <span className="ml-sk-cell">{box('ml-sk-badge')}</span>
            <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w32')}</span>
            <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w40')}</span>
            <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w72')}</span>
            {hasLength ? <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w40')}</span> : null}
            <span className="ml-sk-cell">{box('ml-sk-line ml-sk-fill')}</span>
            <span className="ml-sk-cell">{box('ml-sk-line ml-sk-w48')}</span>
          </div>
        </div>
      ))}
    </div>
  );
}

function RailMoreSkeleton(): ReactElement {
  return (
    <div className="mr-group ml-skel mr-more-skel" aria-hidden="true">
      <div className="mr-group-h">{box('ml-sk-cap ml-sk-name')}</div>
      {Array.from({length: 2}, (_, i) => (
        <div className="mr-sk-item" key={i}>
          {box('ml-sk-line ml-sk-fill')}
        </div>
      ))}
    </div>
  );
}

/** Memoized table card so opening a match or stepping Newer/Older does not re-render the hidden table. */
const Table = memo(function Table({
  list,
  mode,
  hasMore,
  moreLoading,
  moreError,
  fadeFrom,
  onGame,
  onLive,
  onMode,
}: {
  list: MatchList | null;
  mode: string;
  hasMore: boolean;
  moreLoading: boolean;
  moreError: boolean;
  fadeFrom: number;
} & Pick<MatchesProps, 'onGame' | 'onLive' | 'onMode'>): ReactElement {
  const groups = groupsOf(list, mode);
  const any = (list?.sessions ?? []).length > 0;
  const hasLength = hasAnyLength(list);
  const showGrid = groups.length > 0 || moreLoading;
  return (
    <div id="m-sessions" className="ml-table">
      {any ? (
        <>
          <div className="ml-card-head">
            <h2 className="ml-card-title">Matches</h2>
            <Filters mode={mode} onMode={onMode} />
          </div>
          {showGrid ? (
            <div className={`ml-grid${hasLength ? '' : ' ml-no-len'}`} role="table" aria-label="Matches">
              <TableHeader hasLength={hasLength} />
              {groups.map(({session, rows, head}, i) => (
                <section
                  className={`ml-sess${i >= fadeFrom ? ' ml-sess-new' : ''}`}
                  role="rowgroup"
                  key={`${i}-${session.label}`}>
                  <div className="ml-day" role="row">
                    <span className="ml-day-cell" role="cell">
                      <span className="ml-day-name">{session.label}</span>
                      <span className="ml-sess-cap">{dayMeta(session, head)}</span>
                    </span>
                  </div>
                  <ul className="ml-rows" role="presentation">
                    {rows.map((m, idx) => (
                      <TableRow
                        m={m}
                        hasLength={hasLength}
                        onGame={onGame}
                        onLive={onLive}
                        key={keyOf(m, idx)}
                      />
                    ))}
                  </ul>
                </section>
              ))}
              {moreLoading ? <MoreSkeleton hasLength={hasLength} /> : null}
            </div>
          ) : mode && !hasMore && !moreError ? (
            <div className="ml-none ml-hits m-none">
              <p className="ml-none-title">{noHits(mode)}</p>
              <p className="ml-empty">{noHitsNext(mode)}</p>
            </div>
          ) : null}
        </>
      ) : null}
    </div>
  );
});

export function MatchesList(props: MatchesProps): ReactElement {
  const {error, mode, hasMore = false, moreLoading = false, moreError = false, onLoadMore, onMoreRetry} = props;
  const loading = props.list === null && !error;
  const boxes = useDelayedBusy(loading) && !error;
  const list = boxes ? null : props.list;
  const sessions = list?.sessions ?? [];
  const any = sessions.length > 0;
  const groups = groupsOf(list, mode);
  const hasGroups = any && groups.length > 0;
  const strip = stripOf(list, mode);
  const open = openRowOf(props.list, props.sel, str(props.selLive));
  const back = useRef('');
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const prevRef = useRef<{first: string; count: number; mode: string}>({first: '', count: 0, mode: ''});
  const firstSession = sessions[0];
  const firstKey = firstSession
    ? `${firstSession.label}|${firstSession.span}|${firstSession.rows?.[0]?.played_at ?? ''}`
    : '';
  const isAppend =
    firstKey !== '' &&
    firstKey === prevRef.current.first &&
    mode === prevRef.current.mode &&
    groups.length > prevRef.current.count;
  const fadeFrom = isAppend ? prevRef.current.count : groups.length;
  useEffect(() => {
    prevRef.current = {first: firstKey, count: groups.length, mode};
  }, [firstKey, groups.length, mode]);
  useEffect(() => {
    back.current = returnFocus(document, back.current, open, PANE_OWED.on);
    if (!open) PANE_OWED.on = false;
  }, [open]);
  useEffect(() => {
    const el = sentinelRef.current;
    if (!el || !hasMore || moreLoading || moreError || !onLoadMore || typeof IntersectionObserver === 'undefined') {
      return;
    }
    const root = el.closest('.m-list');
    const io = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) {
          onLoadMore();
        }
      },
      {root, rootMargin: '0px 0px 240px 0px'},
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasMore, moreLoading, moreError, onLoadMore, sessions.length, mode]);
  return (
    <div className="ml">
      {/* No page h1 on a tab page; the shell's tab panel (aria-labelledby its tab) names the page */}
      {/* The strip shows under every filter, and over the "No matches yet" card of a new user */}
      {boxes || strip ? (
        <div className="ml-head">{boxes ? <SkeletonHead /> : strip ? <Summary strip={strip} mode={mode} /> : null}</div>
      ) : null}
      {error ? <ListError id="m-list-error" onRetry={props.onRetry} /> : null}
      {loading || boxes ? (
        <p className="ml-sr" role="status">
          {LOADING}
        </p>
      ) : null}
      {boxes ? <Skeleton mode={mode} onMode={props.onMode} /> : null}
      <Table
        list={list}
        mode={mode}
        hasMore={hasMore}
        moreLoading={moreLoading}
        moreError={moreError}
        fadeFrom={fadeFrom}
        onGame={props.onGame}
        onLive={props.onLive}
        onMode={props.onMode}
      />
      {moreLoading ? (
        <p className="ml-sr" role="status">
          {LOADING_MORE}
        </p>
      ) : null}
      {moreError ? (
        <ListError id="m-more-error" buttonId="m-more-retry" text={MORE_FAILED} onRetry={onMoreRetry} />
      ) : null}
      {hasMore && !moreLoading && !moreError && any ? (
        <div className="ml-sentinel" ref={sentinelRef} aria-hidden="true" />
      ) : null}
      {hasGroups ? <LineKey /> : null}
      {list && !any && !error ? (
        <Card className="ml-none" id="no-matches" padding={6} elevation="none">
          <p className="ml-none-title">{NO_MATCHES}</p>
          <p className="ml-empty">{NO_MATCHES_NEXT}</p>
        </Card>
      ) : null}
    </div>
  );
}

// ---- the rail: the same list, narrow, beside the open match

/** A rail item is drawn again only when its row or its open mark changes (React.memo). */
const RailItem = memo(function RailItem({
  m,
  current,
  onGame,
  onRailLive,
}: {m: MatchRow; current: boolean} & Pick<MatchesProps, 'onGame' | 'onRailLive'>): ReactElement {
  const live = m.replay === false;
  const lost = isLost(m);
  const note = lost ? lostText(m) : live ? str(m.note) : '';
  const cells = (
    <>
      <Mark result={m.result} lost={lost} />
      <span className="ml-score">{rowScore(m.own, m.opp, m.score)}</span>
      <span className="mr-text">
        <span className="mr-when">
          <span>{m.time}</span>
          <span>{str(m.mode)}</span>
        </span>
        <span className="mr-sub">
          {live ? (
            <>
              {lost ? <span>{NO_RESULT}</span> : m.ended_early ? <span>Ended early</span> : null}
              <span className="mr-note" title={note}>
                {note}
              </span>
            </>
          ) : m.n != null ? (
            <span>game {whole(m.n)}</span>
          ) : null}
        </span>
      </span>
    </>
  );
  if (live) {
    const guid = str(m.match_guid);
    return (
      <li>
        <button
          type="button"
          className="mr-item ritem backpost-plain backpost-row"
          data-live={guid}
          aria-current={current}
          aria-label={railRowName(m, lost, note)}
          onClick={() => onRailLive(guid)}>
          {cells}
        </button>
      </li>
    );
  }
  const id = Number(m.game_id);
  return (
    <li>
      <button
        type="button"
        className="mr-item ritem backpost-plain backpost-row"
        data-game={id}
        aria-current={current}
        aria-label={railRowName(m, lost, note)}
        onClick={() => onGame(id)}>
        {cells}
      </button>
    </li>
  );
});

export function MatchesRail(props: MatchesProps): ReactElement {
  const {list, error, mode, sel, hasMore = false, moreLoading = false, moreError = false, onLoadMore, onMoreRetry} =
    props;
  const selLive = str(props.selLive);
  const groups = useMemo(() => groupsOf(list, mode), [list, mode]);
  const boxRef = useRef<HTMLDivElement>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const sessionCount = (list?.sessions ?? []).length;
  useEffect(() => {
    const el = sentinelRef.current;
    const root = boxRef.current;
    if (!el || !root || !hasMore || moreLoading || moreError || !onLoadMore || typeof IntersectionObserver === 'undefined') {
      return;
    }
    const io = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) {
          onLoadMore();
        }
      },
      {root, rootMargin: '0px 0px 200px 0px'},
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasMore, moreLoading, moreError, onLoadMore, sessionCount, mode]);
  useEffect(() => {
    const scroller = boxRef.current;
    const on = scroller?.querySelector<HTMLElement>('[aria-current="true"]');
    if (!scroller || !on) {
      return;
    }
    const scrollOpen = (): void => {
      const top = on.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
      const bottom = top + on.offsetHeight;
      if (bottom <= scroller.scrollTop || top >= scroller.scrollTop + scroller.clientHeight) {
        // A row fully out of view goes to the middle of the list box (the browser caps it at the end)
        scroller.scrollTop = Math.max(0, top - (scroller.clientHeight - on.offsetHeight) / 2);
      } else if (top < scroller.scrollTop + 40) {
        scroller.scrollTop = Math.max(0, top - 40);
      } else if (bottom > scroller.scrollTop + scroller.clientHeight - 8) {
        scroller.scrollTop = bottom - scroller.clientHeight + 8;
      }
    };
    if (scroller.clientHeight > 0) {
      scrollOpen();
      return;
    }
    if (typeof ResizeObserver === 'undefined') {
      return;
    }
    const watch = new ResizeObserver(() => {
      if (scroller.clientHeight === 0) {
        return;
      }
      scrollOpen();
      watch.disconnect();
    });
    watch.observe(scroller);
    return () => watch.disconnect();
  }, [sel, selLive, list, mode]);
  return (
    <div className="mr">
      <div className="mr-head">
        {/* No h1; the rail's aside is named "Matches" */}
        <div className="mr-top">
          <Button id="m-table" variant="secondary" label="All matches" onClick={props.onTable} />
        </div>
        <Filters mode={mode} onMode={props.onMode} />
      </div>
      {error ? <ListError id="rail-list-error" rail onRetry={props.onRetry} /> : null}
      <div id="rail-list" className="mr-list" ref={boxRef}>
        {groups.map(({session, rows, head}, i) => (
          <section className="mr-group" key={`${i}-${session.label}`}>
            <div className="mr-group-h">
              <h2 className="mr-group-name">{session.label}</h2>
              {session.session === false ? null : <Record wins={head.wins} losses={head.losses} />}
            </div>
            <ul>
              {rows.map((m, idx) => (
                <RailItem
                  m={m}
                  current={
                    m.replay === false
                      ? !!selLive && str(m.match_guid).replace(/-/g, '').toUpperCase() === selLive
                      : m.game_id != null && m.game_id === sel
                  }
                  onGame={props.onGame}
                  onRailLive={props.onRailLive}
                  key={keyOf(m, idx)}
                />
              ))}
            </ul>
          </section>
        ))}
        {moreLoading ? <RailMoreSkeleton /> : null}
        {moreError ? (
          <ListError id="rail-more-error" buttonId="rail-more-retry" rail text={MORE_FAILED} onRetry={onMoreRetry} />
        ) : null}
        {hasMore && !moreLoading && !moreError && sessionCount > 0 ? (
          <div className="ml-sentinel" ref={sentinelRef} aria-hidden="true" />
        ) : null}
        {groups.length === 0 && !moreLoading && !hasMore && !moreError && list ? (
          <p className="ml-empty m-none mr-pad">
            {(list.sessions ?? []).length > 0 && mode ? `${noHits(mode)}.` : `${NO_MATCHES}. ${NO_MATCHES_NEXT}`}
          </p>
        ) : null}
      </div>
    </div>
  );
}
