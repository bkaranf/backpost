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
import {memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {MatchList, MatchResult, MatchRow, MatchSession, MatchSummary} from '../bridge';
import {num, rowScore, SCORE_SEP, scoreParts} from '../format';
import {PANE_OWED, focusFirst, focusMoved, openRowOf, returnFocus} from '../focusKeep';
import {gameLabel} from '../gameLabel';
import {useDelayedBusy} from '../loading';
import {enter, type MotionHandle} from '../motion';
import {Diff} from '../parts/Diff';
import {Spinner} from '../parts/Spinner';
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
 * "3v3", each with its label ("Last 10 ranked matches", "Last 7 ranked matches", "Last ranked match"). Not yet typed in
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
  /** Changes each time a match is opened, the same one again too: the rail brings its row into view. */
  visit?: number;
  /** Opens the match view of a game. */
  onGame(gameId: number): void;
  /** Opens a live-only match in the match pane. */
  onLive(matchGuid: string): void;
  /** Opens the whole session of a heading on the Session page, by its run id. */
  onSession(runId: number): void;
  /** From the rail: opens a live-only match in the match pane (the rail keeps its place). */
  onRailLive(matchGuid: string): void;
  onMode(mode: string): void;
  /** From the rail: back to the table. */
  onTable(): void;
  /** Loads the list again (the Try again button of a failed load); no button without it. */
  onRetry?(): void;
  /** True while that load runs: the error stays, and its button is busy. */
  listRetrying?: boolean;
  /** True when older sessions remain after the loaded pages. */
  hasMore?: boolean;
  /** True while the next older page is loading. */
  moreLoading?: boolean;
  /** True when the last older-page request failed (the loaded sessions stay). */
  moreError?: boolean;
  /** The keys ("g<id>", "live-<guid>") of the matches that the last older page added. */
  olderRows?: string[];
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
const LIST_FAILED = "Matches didn't load.";
/** One text for a failed older page, at the end of the list. */
const MORE_FAILED = "Older matches didn't load.";
/** One order in the app, as the Progress switch. */
const MODES: [string, string][] = [
  ['', 'All'],
  ['1v1', '1v1'],
  ['2v2', '2v2'],
  ['3v3', '3v3'],
];
/** The strip holds the last STRIP_GAMES ranked matches; with none, as many empty squares and one line. */
const STRIP_GAMES = 10;
const STRIP_EMPTY = 'Each ranked match fills one square.';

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

/** Replay column state using the shared words (words.ts REPLAY): "Read", "Replay coming", "Reading replay",
 * "Skipped", or "No replay". */
function replayState(m: MatchRow, lost: boolean): {text: string; waiting: boolean} {
  if (m.replay !== false) {
    return {text: 'Read', waiting: false};
  }
  const note = str(m.note);
  if (!lost && !m.missing && (note === REPLAY.coming || note === REPLAY.reading)) {
    return {text: note, waiting: true};
  }
  if (note === REPLAY.skipped || note.startsWith(`${REPLAY.skipped}:`)) {
    return {text: REPLAY.skipped, waiting: false};
  }
  return {text: REPLAY.none, waiting: false};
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
  mode: string,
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
  return {
    wins: counted.filter(r => r.result === 'Win').length,
    losses: counted.filter(r => r.result === 'Loss').length,
    abandoned: counted.filter(r => r.result === 'Abandoned').length,
    lost: lostRows,
    n: session.session !== false ? counted.length : rows.length,
    notCounted,
    span: str(session.spans?.[mode]),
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
      return {session, rows, head: headOf(session, rows, mode)};
    })
    .filter(group => group.rows.length > 0);
}

function dayMeta(session: MatchSession, head: ReturnType<typeof headOf>): string {
  const parts: string[] = [`${whole(head.n)} ${head.n === 1 ? 'match' : 'matches'}`];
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

/** A session's React key: its run's id, or the day of a group outside every run (the engine sends one per day). Never its
 * place in the list: a new session at the top would rebuild every row under it, and the list would lose its scroll and
 * the focus. */
const sessionKey = (s: MatchSession): string => (s.run_id === undefined ? `day-${s.label}` : `run-${s.run_id}`);

const keyOf = (m: MatchRow, idx: number): string =>
  m.replay === false ? (str(m.match_guid) ? `live-${m.match_guid}` : `nc-${idx}`) : `g${m.game_id}`;

// ---- small parts

/** The result as a letter in its judgement colour; an abandoned match is a dash, a lost match too. */
function Mark({result, lost, badge}: {result: MatchResult; lost?: boolean; badge?: boolean}): ReactElement {
  const cls = badge ? 'ml-mark ml-badge' : 'ml-mark';
  if (lost || result === 'Abandoned' || (result !== 'Win' && result !== 'Loss')) {
    return (
      <span className={`${cls} ml-quiet`} title={lost ? NO_RESULT : result === 'Abandoned' ? 'Abandoned' : result === 'Draw' ? 'Draw' : NO_RESULT}>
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

const NONE_TITLE = '#no-matches .ml-none-title';

/** The focus after Try again in the table (`page` "#m-list") or the rail ("#m-split"). The button leaves with its error, so
 * the focus falls to the page body: once the load ends, it goes to Try again when the load failed again, else to the
 * first shown match of `older` (the keys a load of older matches added; none shown: the last match), else to the picked
 * filter. Returns the press handler of the button. */
function useRetryFocus(page: string, button: string, busy: boolean, run?: () => void, older?: string[]): (() => void) | undefined {
  const pressed = useRef(false);
  const [press, setPress] = useState(0);
  useEffect(() => {
    if (!pressed.current || busy) return;
    pressed.current = false;
    if (focusMoved(document)) return;
    // Buttons only: the open match beside the rail carries the same attributes on parts that take no focus
    const rows = older ? [...document.querySelectorAll<HTMLElement>(`${page} button:is([data-game], [data-live])`)] : [];
    const added = rows.find(({dataset: {game, live}}) => older?.includes(game ? `g${game}` : `live-${live}`));
    (document.getElementById(button) ?? added ?? rows[rows.length - 1]
      ?? document.querySelector<HTMLElement>(`${page} .m-mode [aria-pressed="true"]`)
      ?? document.querySelector<HTMLElement>(`${page} ${NONE_TITLE}`))?.focus({preventScroll: true});
  }, [busy, press]);
  return run && (() => {
    pressed.current = true;
    setPress(n => n + 1);
    run();
  });
}

/** A failed load: one text and a Try again button, above or below the list the page keeps. */
function ListError({
  id,
  rail,
  text = LIST_FAILED,
  buttonId,
  busy = false,
  onRetry,
}: {id: string; rail?: boolean; text?: string; buttonId?: string; busy?: boolean; onRetry?: () => void}): ReactElement {
  // No wait before the arc: a load that fails again at once must still show that it ran
  const working = useDelayedBusy(busy, 0);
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
          icon={working ? <Spinner /> : undefined}
          aria-busy={working || undefined}
          onClick={onRetry}
        />
      ) : null}
      {working ? (
        <span className="ml-sr" role="status">
          {LOADING}
        </span>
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
            <p
              className="ml-form"
              role="img"
              aria-label={`Oldest first: ${form.map(r => (r === 'Win' || r === 'W' ? 'won' : r === 'Loss' || r === 'L' ? 'lost' : 'abandoned')).join(', ')}`}
            >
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
      <span className="ml-score">
        <span className={muted ? undefined : 'ml-score-own'}>{parts[0]}</span>
        {SCORE_SEP}
        <span>{parts[1]}</span>
      </span>
    );
  }
  return (
    <span className="ml-score">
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
      <span className="ml-line ml-note" title={note || undefined}>
        {note}
      </span>
    );
  }
  if (!p) {
    return <span className="ml-line" />;
  }
  return (
    <span className="ml-line" title={[lineText(m.highlight), note].filter(Boolean).join(' · ')}>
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
        <span className="ml-res" />
        <ScoreCell m={m} muted />
        <span className="ml-time">
          {m.time}
        </span>
        <span className="ml-pl" title={label || undefined}>
          {label}
        </span>
        <span className="ml-nc-reason ml-note" title={reason || undefined}>
          {reason}
        </span>
      </>
    );
    const guid = str(m.match_guid);
    if (!live && m.game_id != null) {
      const id = Number(m.game_id);
      return (
        <li className="ml-item" role="row">
          <div className="ml-row-cell" role="cell">
            <button
              type="button"
              className="ml-row ml-not-counted trow backpost-plain backpost-row"
              data-game={id}
              aria-label={matchRowName(m, lost, note)}
              onClick={() => onGame(id)}>
              {cells}
            </button>
          </div>
        </li>
      );
    }
    if (guid) {
      return (
        <li className="ml-item" role="row">
          <div className="ml-row-cell" role="cell">
            <button
              type="button"
              className="ml-row ml-not-counted trow backpost-plain backpost-row"
              data-live={guid}
              aria-label={matchRowName(m, lost, note)}
              onClick={() => onLive(guid)}>
              {cells}
            </button>
          </div>
        </li>
      );
    }
    return (
      <li className="ml-item" role="row">
        <div className="ml-row-cell" role="cell">
          <div className="ml-row ml-not-counted">
            {cells}
          </div>
        </div>
      </li>
    );
  }

  const cells = (
    <>
      <span className="ml-res">
        <Mark result={m.result} lost={lost} badge />
      </span>
      <ScoreCell m={m} />
      <span className="ml-time">
        {m.time}
      </span>
      <span className="ml-pl" title={label || undefined}>
        {label}
      </span>
      {hasLength ? (
        <span className="ml-len">
          {len ? (
            <>
              <span>{len}</span>
              {m.overtime ? (
                <>
                  {' '}
                  <span className="ml-ot">Overtime</span>
                </>
              ) : null}
            </>
          ) : null}
        </span>
      ) : null}
      <Line m={m} note={shown} />
      <span className={`ml-rep${rep.waiting ? ' ml-rep-wait' : ''}`}>
        {rep.text}
      </span>
    </>
  );

  if (live) {
    const guid = str(m.match_guid);
    return (
      <li className="ml-item" role="row">
        <div className="ml-row-cell" role="cell">
          <button
            type="button"
            className="ml-row trow backpost-plain backpost-row"
            data-live={guid}
            aria-label={matchRowName(m, lost, note)}
            onClick={() => onLive(guid)}>
            {cells}
          </button>
        </div>
      </li>
    );
  }
  const id = Number(m.game_id);
  return (
    <li className="ml-item" role="row">
      <div className="ml-row-cell" role="cell">
        <button
          type="button"
          className="ml-row trow backpost-plain backpost-row"
          data-game={id}
          aria-label={matchRowName(m, lost, note)}
          onClick={() => onGame(id)}>
          {cells}
        </button>
      </div>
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

function Skeleton(): ReactElement {
  return (
    <div className="ml-grid ml-skel" aria-hidden="true">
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

const OPEN_SESSION = 'Open session';

/** The heading's link to its whole session, whatever the playlist filter shows; none on a day group outside every
 * run. Its spoken name holds the date and the times: two sessions can share a date. */
function OpenSession({session, onSession}: {session: MatchSession} & Pick<MatchesProps, 'onSession'>): ReactElement | null {
  const id = session.run_id;
  if (id === undefined) {
    return null;
  }
  return (
    <span className="ml-open-cell" role="cell">
      <button
        type="button"
        className="ml-open backpost-plain"
        data-session={id}
        aria-label={`${OPEN_SESSION}, ${session.label}, ${session.span}`}
        onClick={() => onSession(id)}>
        {OPEN_SESSION}
      </button>
    </span>
  );
}

/** Memoized table card so opening a match or stepping Newer/Older does not re-render the hidden table. The loading
 * boxes stand in the same card, under the same filter: a filter button the player is on keeps the focus when the list
 * comes. */
const Table = memo(function Table({
  boxes,
  list,
  mode,
  hasMore,
  moreLoading,
  moreError,
  fadeFrom,
  onGame,
  onLive,
  onSession,
  onMode,
}: {
  boxes: boolean;
  list: MatchList | null;
  mode: string;
  hasMore: boolean;
  moreLoading: boolean;
  moreError: boolean;
  fadeFrom: number;
} & Pick<MatchesProps, 'onGame' | 'onLive' | 'onSession' | 'onMode'>): ReactElement {
  const groups = groupsOf(list, mode);
  const any = (list?.sessions ?? []).length > 0;
  const hasLength = hasAnyLength(list);
  const showGrid = groups.length > 0 || moreLoading;
  return (
    <div id="m-sessions" className="ml-table">
      {boxes || any ? (
        <>
          <div className="ml-card-head">
            <h2 className="ml-card-title">Matches</h2>
            <Filters mode={mode} onMode={onMode} />
          </div>
          {boxes ? (
            <Skeleton />
          ) : showGrid ? (
            <div className={`ml-grid${hasLength ? '' : ' ml-no-len'}`} role="table" aria-label="Matches">
              <TableHeader hasLength={hasLength} />
              {groups.map(({session, rows, head}, i) => (
                <section
                  className={`ml-sess${i >= fadeFrom ? ' ml-sess-new' : ''}`}
                  role="rowgroup"
                  key={sessionKey(session)}>
                  <div className="ml-day" role="row">
                    <span className="ml-day-cell" role="cell">
                      <span className="ml-day-name">{session.label}</span>
                      <span className="ml-sess-cap">{dayMeta(session, head)}</span>
                    </span>
                    <OpenSession session={session} onSession={onSession} />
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
  const retrying = props.listRetrying === true;
  const retryList = useRetryFocus('#m-list', 'm-retry', retrying, props.onRetry);
  const retryMore = useRetryFocus('#m-list', 'm-more-retry', moreLoading, onMoreRetry, props.olderRows ?? []);
  const list = boxes ? null : props.list;
  const sessions = list?.sessions ?? [];
  const any = sessions.length > 0;
  const groups = groupsOf(list, mode);
  const hasGroups = any && groups.length > 0;
  const strip = stripOf(list, mode);
  const open = openRowOf(props.list, props.sel, str(props.selLive));
  const none = list !== null && !any && !error;
  const back = useRef('');
  // Read before the draw: a first load that fails or brings no match takes the loading boxes away with the filter, and
  // its focus falls to the page body
  const onFilter = document.activeElement?.closest('#m-list .m-mode') != null;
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
    if (onFilter && !focusMoved(document)) focusFirst(document, error ? ['#m-retry'] : none ? [NONE_TITLE] : []);
  }, [error, none]);
  useEffect(() => {
    back.current = returnFocus(document, back.current, open, PANE_OWED.on);
    if (!open) PANE_OWED.on = false;
  }, [open]);
  useEffect(() => {
    const el = sentinelRef.current;
    // A retry of the whole list can bring a new cursor, which drops an older page asked before it
    if (!el || retrying || !hasMore || moreLoading || moreError || !onLoadMore || typeof IntersectionObserver === 'undefined') {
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
  }, [retrying, hasMore, moreLoading, moreError, onLoadMore, sessions.length, mode]);
  return (
    <div className="ml">
      {/* No page h1 on a tab page; the shell's tab panel (aria-labelledby its tab) names the page */}
      {/* The strip shows under every filter, and over the "No matches yet" card of a new user */}
      {boxes || strip ? (
        <div className="ml-head">{boxes ? <SkeletonHead /> : strip ? <Summary strip={strip} mode={mode} /> : null}</div>
      ) : null}
      {error ? <ListError id="m-list-error" busy={retrying} onRetry={retryList} /> : null}
      {loading || boxes ? (
        <p className="ml-sr" role="status">
          {LOADING}
        </p>
      ) : null}
      <Table
        boxes={boxes}
        list={list}
        mode={mode}
        hasMore={hasMore}
        moreLoading={moreLoading}
        moreError={moreError}
        fadeFrom={fadeFrom}
        onGame={props.onGame}
        onLive={props.onLive}
        onSession={props.onSession}
        onMode={props.onMode}
      />
      {moreLoading ? (
        <p className="ml-sr" role="status">
          {LOADING_MORE}
        </p>
      ) : null}
      {moreError ? (
        <ListError id="m-more-error" buttonId="m-more-retry" text={MORE_FAILED} onRetry={retryMore} />
      ) : null}
      {hasMore && !moreLoading && !moreError && any ? (
        <div className="ml-sentinel" ref={sentinelRef} aria-hidden="true" />
      ) : null}
      {hasGroups ? <LineKey /> : null}
      {none ? (
        <Card className="ml-none" id="no-matches" padding={6} elevation="none">
          <p className="ml-none-title" tabIndex={-1}>{NO_MATCHES}</p>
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
            <span>Match {whole(m.n)}</span>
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
  const {list, error, mode, sel, visit = 0, hasMore = false, moreLoading = false, moreError = false, onLoadMore, onMoreRetry} =
    props;
  const retrying = props.listRetrying === true;
  const retryList = useRetryFocus('#m-split', 'rail-retry', retrying, props.onRetry);
  const retryMore = useRetryFocus('#m-split', 'rail-more-retry', moreLoading, onMoreRetry, props.olderRows ?? []);
  const selLive = str(props.selLive);
  const groups = useMemo(() => groupsOf(list, mode), [list, mode]);
  const boxRef = useRef<HTMLDivElement>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const placed = useRef({open: '', done: false});
  const sessionCount = (list?.sessions ?? []).length;
  useEffect(() => {
    const el = sentinelRef.current;
    const root = boxRef.current;
    if (!el || !root || retrying || !hasMore || moreLoading || moreError || !onLoadMore || typeof IntersectionObserver === 'undefined') {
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
  }, [retrying, hasMore, moreLoading, moreError, onLoadMore, sessionCount, mode]);
  // One scroll for each opening and filter, once its row is there: older matches, a new match and a retry change
  // `list` too, and must leave the list where the player scrolled it
  useEffect(() => {
    const open = `${visit}|${mode}`;
    if (placed.current.open !== open) {
      placed.current = {open, done: false};
    }
    if (placed.current.done) {
      return;
    }
    const scroller = boxRef.current;
    const on = scroller?.querySelector<HTMLElement>('[aria-current="true"]');
    if (!scroller || !on) {
      return;
    }
    const scrollOpen = (): void => {
      placed.current.done = true;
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
  }, [visit, sel, selLive, list, mode]);
  return (
    <div className="mr">
      <div className="mr-head">
        {/* No h1; the rail's aside is named "Matches" */}
        <div className="mr-top">
          <Button id="m-table" variant="secondary" label="All matches" onClick={props.onTable} />
        </div>
        <Filters mode={mode} onMode={props.onMode} />
      </div>
      {error ? <ListError id="rail-list-error" rail busy={retrying} onRetry={retryList} /> : null}
      <div id="rail-list" className="mr-list" ref={boxRef}>
        {groups.map(({session, rows, head}) => (
          <section className="mr-group" key={sessionKey(session)}>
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
          <ListError id="rail-more-error" buttonId="rail-more-retry" rail text={MORE_FAILED} onRetry={retryMore} />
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
