// The Session page: one Rocket League run. The surface "session" in backpost/static/app/app.html, inside
// #page-session. the app controller (ui/src/shell/controller.ts) keeps the poll (every 2 s until the run is ready), the session id and the Epic sign-in call
// and hands the surface one props object with window.backpostUi.update; the surface never polls, never calls the bridge
// and never writes outside its host. Every string from data is React text.
// The ids are the old page's ids (#s-title, #s-progress, #s-board, ...): the page checks read them.
// States: not asked yet, no session, a load that failed, an error answer, playing now (a still note, no bar), Rocket
// League closed and the report being built ("closing", downloading or analysing: the match strip, one cell per match
// with the real state of its replay; a moving bar while no match is known), a close that failed, signed out of Epic
// (Sign in), and ready: the record and the rank chips and this session's matches, each with its first stat highlight
// (stats only, no Fix line and no advice). Stats per match (#s-stats): the run's stored stats through the registry,
// drawn as a per-game table with Show all N stats (PerGameTable.tsx; fill captions from StatSummary.tsx). The board
// reads "This session and your usual" (#s-usual, StatViews.tsx) first: the stats furthest from the owner's usual and
// any new highest, followed by Stats per match and the session's matches. The run is "this session"; "Previous session"
// / "Next session" text buttons beside the hero caption.
// Astryx: Card, Button. Hand-set (session.css): the type tokens, the judgement colours --pr / --dg (win, loss, MMR)
// and the row grids; the control states are ui/src/states.css. Previous session / Next
// session slide the session that comes in from the side of the button pressed (motion.ts enter); the first load shows
// grey boxes after 200 ms (sessionLoading.ts). Numbers through format.ts.
import {useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {MatchRow, SessionCard, SessionPage, SessionRank, SessionStrip, StripCell} from '../bridge';
import {DASH, num, rowScore, scoreText} from '../format';
import {gameLabel} from '../gameLabel';
import {enter, type EnterKind, type MotionHandle} from '../motion';
import {PerGameTable, type PerGameColumn, type PerGameRow} from '../parts/PerGameTable';
import {matchRowName} from './rowWords';
import {sessionClock} from '../shell/tabStatus';
import {HighlightLine, highlightsOf} from './Highlight';
import {Icon} from './icons';
import {LostFacts, NO_RESULT, isLost, lostText} from './Lost';
import {CompareRow, baseBand, compareNote, pickedRank} from '../parts/CompareRow';
import {TargetRankBar, targetRankKey, targetRankLabel} from '../parts/TargetRankBar';
import {STATS_UNAVAILABLE, statsFillText, statsFilling} from './StatSummary';
import {SessionUsualCard} from './StatViews';
import {signedNumber} from './change';
import {useLoadingBoxes} from './sessionLoading';
import {APP_NAME, REPLAY} from '../shell/words';
import './session.css';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');

/** Local typing for the session.games payload not yet typed in bridge.ts. */
interface SessionGameHeader {
  game_id: number;
  won?: boolean | null;
  own?: number | null;
  opp?: number | null;
  result?: 'Win' | 'Loss' | null;
}

interface SessionGameCell {
  game_id: number;
  won?: boolean | null;
  value?: number | null;
  text?: string | null;
  side?: 'toward' | 'away' | 'same' | null;
}

interface SessionGameRow {
  key: string;
  label: string;
  short?: string | null;
  unit?: string;
  mean?: number | null;
  mean_text?: string | null;
  usual?: number | null;
  usual_text?: string | null;
  cells?: SessionGameCell[];
}

interface SessionGames {
  ok?: boolean;
  mode?: string;
  n?: number;
  need?: number;
  games?: SessionGameHeader[];
  rows?: SessionGameRow[];
  target?: {key?: string; label?: string} | null;
  modes?: SessionGames[] | null;
}

type SessionPageExtra = SessionPage & {games?: SessionGames | null; unread_note?: string | null; missing_note?: string | null};

export interface SessionProps {
  /** Undefined until the first answer; null when there is no session yet; `ok: false` with `error` when refused. */
  session: SessionPage | null | undefined;
  /** The last load threw: the page says so above what it already shows. */
  failed: boolean;
  /** Opens the match view of a game. */
  onGame(gameId: number): void;
  /** Opens Matches with the live-only match's details shown. */
  onLive(matchGuid: string): void;
  /** The ids of the sessions with matches, newest first (the run list); absent until it is read. */
  runs?: number[] | null;
  /** Opens another session (Previous session / Next session). */
  onOpen?(id: number): void;
  /** The picked rank key (null: default). */
  band?: string | null;
  /** Picks a rank in the Compare with row. */
  onBand?(key: string | null, mode?: string): void;
  /** Picks a whole target rank (persisted in config.yaml). */
  onTargetRank?(rank: string): void;
  /** Error message when saving the target rank failed. */
  targetError?: string | null;
  /** App status reason from Api.status() (e.g. 'no_live_stats'). */
  statusReason?: string | null;
  /** App status sentence from Api.status(), shown while playing when statusReason is 'no_live_stats'. */
  statusWhy?: string | null;
}

const NO_SESSION_TITLE = 'No session yet';
const NO_SESSION = 'Your session shows here when you close Rocket League.';
const LOAD_FAILED = `This session didn't load. ${APP_NAME} tries again.`;
const PLAYING_TEXT = 'All stats come when you close Rocket League.';
const PLAYING_EMPTY = 'No matches finished yet. Each match you finish is listed here.';
const LOADING = 'Loading the session';
const GAMES_TITLE = "This session's matches";
const NEWEST_FIRST = 'Newest first';
// The page's line from the close seen ("closing") while no match is known (words.ts REPLAY); the match strip has its
// own words from the engine
const DOWNLOADING = REPLAY.downloading;
// A failed or stalled close with no engine text says what went wrong; never a bare "Working"
const ERROR_TEXT = REPLAY.failed;
// A live-only row with no note from the engine (matches.MISSING_NOTE)
const NO_REPLAY = REPLAY.none;
const BUSY = ['playing', 'closing', 'fetching', 'analysing'];

// ---- what the page says, from the answer

const plural = (n: number, one: string, many: string): string => `${n} ${n === 1 ? one : many}`;

/**
 * One rank chip in Home's order (Home.tsx RankChip): mode and rank, MMR, change. "3v3 Diamond I 900 to 920
 * +20"; with no start value "3v3 Platinum III 800". No hover title: the chip names the mode.
 */
function RankChip({rank}: {rank: SessionRank}): ReactElement {
  const band = str(rank.rank_label) || str(rank.band_label);
  const head = [str(rank.mode), band].filter(Boolean).join(' ');
  const mmr = (n: number | null | undefined): string => (n == null ? '' : num(n, 0));
  if (rank.change == null) {
    return (
      <li className="sx-chip">
        {head ? <span>{head}</span> : null}
        {rank.after != null ? <span className="sx-num">{mmr(rank.after)}</span> : null}
      </li>
    );
  }
  const tone = rank.change > 0 ? 'sx-up' : rank.change < 0 ? 'sx-down' : 'sx-flat';
  return (
    <li className="sx-chip">
      {head ? <span>{head}</span> : null}
      <span className="sx-num sx-quiet">
        {mmr(rank.before)} to {mmr(rank.after)}
      </span>
      <span className={`sx-num ${tone}`}>{signedNumber(rank.change)}</span>
    </li>
  );
}

// ---- the hero: the record and the rank chips

/** Opens another session; `kind` is the side the session that comes slides in from (the side of the button). */
type OnStep = (id: number, kind: EnterKind) => void;

// the two step words: the button and the dimmed stand-in read the same constant
const STEP_PREV = 'Previous session';
const STEP_NEXT = 'Next session';

/** "Previous session" (older) and "Next session" (newer) text buttons; a button shows only when its
 * session exists in the run list, else its word stands dimmed in its place. No chevron. Previous sits left and its
 * session comes in from the left; Next from the right. */
function Steps({d, runs, onStep}: {d: SessionPage; runs?: number[] | null; onStep?: OnStep}): ReactElement | null {
  const list = runs ?? [];
  const at = typeof d.id === 'number' ? list.indexOf(d.id) : -1;
  if (at < 0 || !onStep) {
    return null;
  }
  const older = list[at + 1];
  const newer = at > 0 ? list[at - 1] : undefined;
  if (older === undefined && newer === undefined) {
    return null;
  }
  // The steps sit at the header's right edge; a side with no session keeps its word in place, dimmed and not a
  // control (no text node: the word is CSS content from data-label), so the other button never moves
  return (
    <nav className="sx-steps" id="s-steps" aria-label="Sessions">
      {older !== undefined ? (
        <button type="button" className="sx-step backpost-plain" id="s-prev" data-session={older} onClick={() => onStep(older, 'side-left')}>
          {STEP_PREV}
        </button>
      ) : (
        <span className="sx-step-none" data-label={STEP_PREV} aria-hidden="true" />
      )}
      {newer !== undefined ? (
        <button type="button" className="sx-step backpost-plain" id="s-next" data-session={newer} onClick={() => onStep(newer, 'side-right')}>
          {STEP_NEXT}
        </button>
      ) : (
        <span className="sx-step-none" data-label={STEP_NEXT} aria-hidden="true" />
      )}
    </nav>
  );
}

/** The engine's count, not the rows with stats: a stored game that is not joined to its match has a row, and a replay
 * that could not be read may have none. */
const replaysReadFor = ({replays}: SessionPage): string =>
  replays ? `Replays read for ${num(replays.read, 0)} of ${num(replays.total, 0)} ${replays.total === 1 ? 'match' : 'matches'}` : '';

function Hero({d, runs, onStep}: {d: SessionPage; runs?: number[] | null; onStep?: OnStep}): ReactElement {
  const matches = d.matches ?? 0;
  const wins = d.wins ?? 0;
  const losses = d.losses ?? 0;
  const playing = d.state === 'playing';
  const day = str(d.day);  // The day as its own field (the date's time part is never cut out of text)
  // the Matches span, "20:42 to 21:36"; a run without games falls back to its own clock (sessionClock, next to
  // the tab bar chip's localClock)
  const clock = sessionClock(d);
  const games = matches ? plural(matches, 'match', 'matches') : '';
  // the caption names what the title is (a plain stats name, no judgement); with no game yet the title says "Session"
  const caption = [matches ? 'Session' : '', day, clock, playing && games ? `${games} so far` : ''].filter(Boolean);
  const ranks = d.mmr ?? [];
  const side = matches > 0 && (!playing || ranks.length > 0);
  return (
    <Card className="sx sx-hero" padding={3} elevation="none">
      {/* One compact row, in reading order: the record, the session line, games and replays with the rank
          chips, the steps (session.css lays them on two lines). The record is the hero's headline, not a
          page h1; the shell's tab names the page. The record is a highlight line (24 px); the word
          "Session" is a card title. A zero count ("0W", "0L") takes the quiet grey
          (--color-text-secondary, as Matches); green and red only for a count above zero */}
      <h2 id="s-title" className={matches ? 'sx-title' : 'sx-title sx-title-word'}>
        {matches ? (
          <>
            <span className={wins > 0 ? 'sx-w' : 'sx-quiet'}>{num(wins, 0)}W</span>{' '}
            <span className={losses > 0 ? 'sx-l' : 'sx-quiet'}>{num(losses, 0)}L</span>
          </>
        ) : (
          'Session'
        )}
      </h2>
      <p id="s-when" className="sx-cap">
        {caption.map((part, i) => (
          <span key={i}>{part}</span>
        ))}
      </p>
      {side ? (
        <div id="s-res" className="sx-res">
          {playing ? null : (
            <p className="sx-cap">
              <span>{games}</span>
              {/* The head counts the replays read, in those words; the stats cards count
                  the matches that hold stats ("Average of N matches", "Stats for K of M matches so far"), so the two never
                  read as two counts of one thing. While the strip shows it holds the count */}
              {d.strip || !d.replays ? null : <span id="s-replays">{replaysReadFor(d)}</span>}
            </p>
          )}
          {ranks.length > 0 ? (
            <ul className="sx-chips">
              {ranks.map((rank, i) => (
                <RankChip rank={rank} key={`${i}-${rank.mode}`} />
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
      <Steps d={d} runs={runs} onStep={onStep} />
    </Card>
  );
}

// ---- the state of the run: playing now, the close pipeline, its failure

function Progress({
  d,
  statusReason,
  statusWhy,
}: {
  d: SessionPage;
  statusReason?: string | null;
  statusWhy?: string | null;
}): ReactElement | null {
  const state = str(d.state);
  const busy = BUSY.includes(state);
  const progress = d.progress ?? null;
  const failed = state === 'error' && !!progress;
  if (!busy && !failed) {
    return null;
  }
  const playing = state === 'playing';
  const stalled = busy && !!progress?.stalled;
  // a close that failed, or a busy run with nothing coming in, gets the error look and no bar
  const bad = (failed && !busy) || stalled;
  const moving = busy && !playing && !stalled;
  const noLiveWhy = statusReason === 'no_live_stats' ? str(statusWhy).trim() : '';
  const text = playing ? noLiveWhy || PLAYING_TEXT : bad ? progress?.text || ERROR_TEXT : DOWNLOADING;
  const tone = playing ? 'playing' : bad ? 'failed' : 'indeterminate';
  return (
    <Card
      className={`sx sx-progress ${tone}`}
      id="s-progress"
      padding={5}
      elevation="none"
      role="status"
      aria-live="polite"
      data-state={tone}
    >
      <h2 id="s-progress-h" className="sx-h">
        {playing ? 'Playing now' : 'Rocket League closed'}
      </h2>
      <p id="s-progress-text" className="sx-progress-text">
        {bad ? <Icon name="problem" /> : null}
        <span>{text}</span>
      </p>
      {playing && !d.matches ? (
        <p id="s-progress-hint" className="sx-hint">
          {PLAYING_EMPTY}
        </p>
      ) : null}
      {playing && d.waiting ? (
        <div id="s-waiting" className="sx-waiting">
          <p className="sx-waiting-count">{d.waiting.text}</p>
          <p className="sx-hint">{d.waiting.note}</p>
        </div>
      ) : null}
      {moving ? (
        <div className="sx-bar" aria-hidden="true">
          <b id="s-progress-bar" />
        </div>
      ) : null}
      {moving && progress?.again ? (
        <p id="s-progress-again" className="sx-hint">
          {progress.again}
        </p>
      ) : null}
    </Card>
  );
}

// ---- the match strip: one cell per match of the closing run, newest first (backpost/session_strip.py)

const RESULT_MARK: Record<string, [mark: string, tone: string]> = {Win: ['W', 'sx-w'], Loss: ['L', 'sx-l']};
// In these the engine works on the match now, or its replay is read: the word is white
const STRIP_LIT = ['downloading', 'reading', 'read'];

/** The strip's columns: rows of at most five, as even as they go (10: 5 and 5, 12: 4, 4 and 4). `most` caps them in a
 * narrow window. Each is a whole track list, so a width rule of session.css only names the one it takes. */
const stripTracks = (n: number, most = 5): string =>
  `repeat(${Math.min(most, Math.ceil(n / Math.ceil(n / 5)))}, minmax(0, 1fr))`;

function Cell({c}: {c: StripCell}): ReactElement {
  const [mark, tone] = RESULT_MARK[str(c.result)] ?? [DASH, 'sx-quiet'];
  return (
    <li className="sx-cell" data-state={c.state}>
      <span className="sx-cell-bar" aria-hidden="true" />
      <span className="sx-cell-match">
        <span className="sx-cell-no">{c.n ?? DASH}</span>
        {c.result ? (
          <>
            <span className={tone}>{mark}</span>
            <span>{str(c.score)}</span>
          </>
        ) : null}
      </span>
      <span className="sx-word" data-lit={STRIP_LIT.includes(c.state) || undefined}>
        {c.word}
      </span>
    </li>
  );
}

function Strip({strip}: {strip: SessionStrip}): ReactElement {
  const n = strip.cells.length;
  const tracks = {'--sx-cells': stripTracks(n), '--sx-cells-3': stripTracks(n, 3), '--sx-cells-2': stripTracks(n, 2)};
  return (
    <Card className="sx sx-strip" id="s-progress" padding={5} elevation="none" data-state="strip">
      <div className="sx-top">
        <h2 id="s-progress-h" className="sx-h">
          {strip.head}
        </h2>
        <p className="sx-cap sx-top-cap">{NEWEST_FIRST}</p>
      </div>
      <div className="sx-strip-line">
        <p
          id="s-progress-text"
          className="sx-strip-count"
          role="progressbar"
          aria-label="Replays read"
          aria-valuemin={0}
          aria-valuemax={strip.total}
          aria-valuenow={strip.read}
          aria-valuetext={strip.count}
        >
          {strip.count}
        </p>
        <p id="s-progress-time" className="sx-strip-time">
          {strip.eta}
        </p>
      </div>
      {strip.again ? (
        <p id="s-progress-again" className="sx-again">
          {strip.again}
        </p>
      ) : null}
      <ol className="sx-cells" id="s-strip" reversed style={tracks as CSSProperties}>
        {strip.cells.map((c, i) => (
          <Cell c={c} key={c.match_guid ?? c.game_id ?? `cell-${i}`} />
        ))}
      </ol>
    </Card>
  );
}

/** The strip's changes for a screen reader: what happens now and the count, never the running time. The elements stand
 * on the page before the close, so the first line is heard too; when the strip goes, the header's count is said once.
 * That Rocket League can open again has its own element: in the first one it would be said again with each count. */
function Live({d}: {d: SessionPage}): ReactElement {
  const strip = d.strip ?? null;
  const id = d.id ?? null;
  const [followed, setFollowed] = useState<unknown>(null);
  useEffect(() => {
    if (strip) {
      setFollowed(id);
    }
  }, [strip, id]);
  const text = strip ? `${strip.head}. ${strip.count}` : followed !== null && followed === id && d.state === 'ready' ? replaysReadFor(d) : '';
  return (
    <>
      <p id="s-live" className="sx-live" role="status">
        {text}
      </p>
      <p id="s-live-again" className="sx-live" role="status">
        {strip?.again}
      </p>
    </>
  );
}

// ---- this session's matches, newest first

/** Each card with its game number in time order, the number the match has in the strip too. A lost match, a match that is
 * not counted, and the row of a second account in one match are listed with no number. The Matches list, the match page
 * and the overlay agree while each match is stored for one account: they number a second account's row as its own match. */
function numbered(cards: SessionCard[]): [SessionCard, number | null][] {
  let n = 0;
  return cards.map(card => [card, isLost(card) || card.counted === false || card.again ? null : ++n]);
}

/** The list's game number (numbered) of each card with a game id, by that id. A second account's row has its match's:
 * the stats table has one column per match, and its game can be either row. */
function gameNumbers(cards: SessionCard[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const [card, no] of numbered(cards)) {
    if (card.game_id != null && no != null) {
      out.set(String(card.game_id), no);
    }
  }
  for (const card of cards) {
    const no = card.again ? out.get(String(card.again)) : undefined;
    if (card.game_id != null && no != null) {
      out.set(String(card.game_id), no);
    }
  }
  return out;
}

const hasLive = (c: SessionCard): boolean => !c.replay && ((c.live_metrics ?? []).length > 0 || (c.goals_live ?? []).length > 0);

const matchKey = (guid: unknown): string => str(guid).replace(/-/g, '').toUpperCase();

/** The strip's cell of each match that is not read yet, by its match id: the row says the same word as its cell. */
function stripCells(strip: SessionStrip | null | undefined): Map<string, StripCell> {
  const waiting = (strip?.cells ?? []).filter(c => c.state !== 'read' && c.match_guid);
  return new Map(waiting.map(c => [str(c.match_guid), c]));
}

function Game({
  card,
  no,
  cell,
  onGame,
  onLive,
}: {card: SessionCard; no: number | null; cell?: StripCell} & Pick<SessionProps, 'onGame' | 'onLive'>): ReactElement {
  // A lost match: no game number, the word "No result", its fact line and its facts at the cut below the row
  const lost = isLost(card);
  // While the run closes the note is the strip's word; a skipped replay keeps the note that says why
  const note = lost ? lostText(card) : cell && cell.state !== 'skipped' ? cell.word : str(card.note) || NO_REPLAY;
  const lit = !lost && !!cell && STRIP_LIT.includes(cell.state);
  // A replay row shows its first stat highlight (none: an empty cell); a live-only row its note
  const first = card.replay ? (highlightsOf(card.highlights) ?? [])[0] ?? null : null;
  const mark = lost || card.result === 'Abandoned' ? '–' : card.result === 'Win' ? 'W' : card.result === 'Loss' ? 'L' : '–';
  const tone = mark === 'W' ? 'sx-w' : mark === 'L' ? 'sx-l' : 'sx-quiet';
  const score = rowScore(card.own, card.opp, card.score);
  const cells = (
    <>
      <span className="sx-game-no">{no ?? ''}</span>
      <span className="sx-game-time">{str(card.time)}</span>
      <span className="sx-game-res">
        <span className={`sx-mark ${tone}`} title={lost ? NO_RESULT : card.result === 'Abandoned' ? 'Abandoned' : undefined}>
          {mark}
        </span>
        <span>{score}</span>
        {lost ? <span className="sx-game-early">{NO_RESULT}</span> : !card.replay && card.ended_early ? <span className="sx-game-early">Ended early</span> : null}
      </span>
      <span className="sx-game-mode">
        <span>{gameLabel(card)}</span>
        {card.overtime ? <span>Overtime</span> : null}
      </span>
      <span className={card.replay && first ? 'sx-game-head' : 'sx-game-head sx-game-note'} data-lit={lit || undefined}>
        {card.replay ? (
          first ? (
            <>
              <HighlightLine h={first} />
              {card.note ? <span className="sx-game-note">{card.note}</span> : null}
            </>
          ) : card.note ? (
            card.note
          ) : null
        ) : (
          note
        )}
      </span>
    </>
  );
  const rowName = matchRowName({
    ...card,
    match_guid: card.match_guid ?? null,
    played_at: '',
    time: str(card.time),
    playlist: str(card.playlist),
    mode: str(card.mode),
    score: str(card.score),
    n: no,
    highlight: first,
  } as MatchRow, lost, card.replay ? str(card.note) : note);
  if (card.game_id) {
    const id = card.game_id;
    return (
      <li className="sx-game">
        <button type="button" className="sx-game-row backpost-plain backpost-row" data-game={id}
          aria-label={rowName} onClick={() => onGame(id)}>
          {cells}
        </button>
      </li>
    );
  }
  if (lost) {
    return (
      <li className="sx-game sx-game-lost" data-lost="true">
        <div className="sx-game-row">{cells}</div>
        <div className="sx-lost">
          <LostFacts m={card} score={score} compact />
        </div>
      </li>
    );
  }
  if (hasLive(card)) {
    const guid = str(card.match_guid);
    return (
      <li className="sx-game">
        <button type="button" className="sx-game-row backpost-plain backpost-row" data-live={guid}
          aria-label={rowName} onClick={() => onLive(guid)}>
          {cells}
        </button>
      </li>
    );
  }
  return (
    <li className="sx-game">
      <div className="sx-game-row">{cells}</div>
    </li>
  );
}

// ---- the board: Compare with, ledger, stats per game, then this session's matches

function perGameFillText(d: SessionPage): string {
  const statsText = statsFillText(d.stats);
  if (statsText) {
    return statsText;
  }
  const u = d.usual;
  const f = u?.fill;
  if (f && typeof f.n === 'number' && typeof f.m === 'number' && f.n < f.m) {
    const mode = str(u?.mode) ? `${str(u?.mode)} ` : '';
    return `Stats for ${num(f.n, 0)} of ${num(f.m, 0)} ${mode}matches${f.filling ? ' so far' : ''}`;
  }
  return '';
}

/** Subtitle for Stats per match: omits "your usual" when fewer than `need` earlier matches exist (no usual shown),
 * and names the true count `n` otherwise (word for word at 20). */
export function perGameSubtitle(earlier: number | null | undefined, need: number | null | undefined = 10): string {
  const base = 'Each match of this session, and the session average';
  const minGames = typeof need === 'number' && Number.isFinite(need) && need > 0 ? Math.floor(need) : 10;
  if (typeof earlier === 'number' && Number.isFinite(earlier)) {
    const n = Math.max(0, Math.floor(earlier));
    if (n >= minGames) {
      const noun = n === 1 ? 'match' : 'matches';
      return `${base}, against your usual (your average over the ${num(n, 0)} ${noun} before).`;
    }
  }
  return `${base}.`;
}

function PerGameBlock({
  gamesData,
  cards,
  tableId,
  modeHeading,
  keyId,
}: {
  gamesData: SessionGames;
  cards: SessionPage['cards'];
  tableId: string;
  modeHeading?: string;
  keyId: string;
}): ReactElement | null {
  const headers = (gamesData.games ?? []).filter(g => g && g.game_id != null);
  const rows = (gamesData.rows ?? []).filter(r => r && r.key);
  if (!headers.length || !rows.length) return null;
  const isSolo = str(gamesData.mode) === '1v1';
  const hasUsual = rows.some(r => Boolean(str(r.usual_text)));
  const targetLabel = targetRankLabel(targetRankKey(gamesData.target?.key), gamesData.target?.label);
  const numbers = gameNumbers(cards ?? []);
  const gameCols: PerGameColumn[] = headers.map(g => {
    const no = numbers.get(String(g.game_id));
    return {
      id: String(g.game_id),
      result: g.result === 'Win' || g.won === true ? 'W' : g.result === 'Loss' || g.won === false ? 'L' : null,
      label: no != null ? `Match ${no}` : 'Match',
      score: g.own != null && g.opp != null ? scoreText(g.own, g.opp) : DASH,
    };
  });
  const tableRows: PerGameRow[] = rows.map(r => ({
    key: r.key,
    name: str(r.short) || r.label,
    cells: (r.cells ?? []).map(c => ({
      text: str(c?.text) || DASH,
      side: !isSolo && hasUsual && (c?.side === 'toward' || c?.side === 'away') ? c.side : null,
    })),
    mean: str(r.mean_text) || DASH,
    usual: str(r.usual_text) || DASH,
  }));
  return (
    <div className="sx-pg-mode" data-mode={str(gamesData.mode) || undefined}>
      {modeHeading ? <h3 className="sx-h-sub">{modeHeading}</h3> : null}
      <p className="sx-stats-sub">{perGameSubtitle(hasUsual ? gamesData.n : null, gamesData.need)}</p>
      <PerGameTable
        id={tableId}
        mode={modeHeading && str(gamesData.mode)}
        games={gameCols}
        rows={tableRows}
        showUsual={hasUsual}
      />
      {hasUsual && !isSolo ? (
        <p className="pgt-key" id={keyId}>
          <span className="pgt-key-toward">Green:</span> moved the way {targetLabel} sits, against your usual.{' '}
          <span className="pgt-key-away">Red:</span> moved the other way. No tint: about the same as your usual.
        </p>
      ) : null}
    </div>
  );
}

function PerGameCard({d}: {d: SessionPage}): ReactElement | null {
  const gamesData = (d as SessionPageExtra).games ?? null;
  const modeBlocks = (gamesData?.modes ?? []).filter(m => m && m.games?.length && m.rows?.length);
  const ready =
    modeBlocks.length > 0 || Boolean(gamesData?.games?.length && gamesData?.rows?.length);
  const statsError = d.stats?.error === true;
  const fillText = perGameFillText(d);
  const filling = d.usual?.state === 'filling' || statsFilling(d.stats);
  if (!ready && !filling && !statsError) {
    return null;
  }
  return (
    <Card
      className="sx sx-stats"
      id="s-stats"
      padding={5}
      elevation="none"
      data-state={filling ? 'filling' : undefined}
    >
      <div className="sx-top">
        <h2 className="sx-h">Stats per match</h2>
        {fillText ? (
          <p className="sx-cap sx-top-cap" id="s-stats-cap" role="status">
            {fillText}
          </p>
        ) : null}
      </div>
      {ready ? (
        modeBlocks.length > 1 ? (
          modeBlocks.map((mb, i) => (
            <PerGameBlock
              key={str(mb.mode) || i}
              gamesData={mb}
              cards={d.cards}
              tableId={i === 0 ? 's-per-game' : `s-per-game-${str(mb.mode) || i}`}
              modeHeading={`${str(mb.mode)}, per match`}
              keyId={i === 0 ? 's-stats-key' : `s-stats-key-${str(mb.mode) || i}`}
            />
          ))
        ) : gamesData ? (
          <PerGameBlock gamesData={gamesData} cards={d.cards} tableId="s-per-game" keyId="s-stats-key" />
        ) : null
      ) : statsError ? (
        <p className="sx-error" id="s-stats-error" data-state="failed" role="status">
          <Icon name="problem" />
          <span>{STATS_UNAVAILABLE}</span>
        </p>
      ) : null}
    </Card>
  );
}

function Board({
  d,
  band,
  onBand,
  onTargetRank,
  targetError,
  onGame,
  onLive,
}: {d: SessionPage} & Pick<
  SessionProps,
  'band' | 'onBand' | 'onTargetRank' | 'targetError' | 'onGame' | 'onLive'
>): ReactElement | null {
  const cards = d.cards ?? [];
  const waiting = stripCells(d.strip);
  const gamesData = (d as SessionPageExtra).games ?? null;
  const hasGames = Boolean(gamesData?.games?.length && gamesData?.rows?.length);
  const showStats = hasGames || d.usual?.state === 'filling' || statsFilling(d.stats) || d.stats?.error === true;
  const usualModes = (d.usual?.modes ?? []).filter(m => m && m.mode);
  const isMixed = usualModes.length > 1;
  const own = d.usual?.own_band ?? null;
  const bandRows = (d.usual?.bands ?? []).filter(r => r && r.key);
  const hasBandNumbers = bandRows.some(r => r.numbers);
  const mode = str(d.usual?.mode) || str(gamesData?.mode);
  const isSolo = mode === '1v1';
  const showCompare = !isMixed && !isSolo && hasBandNumbers && Boolean(d.usual);
  const drawnBand = str(d.usual?.band?.key);
  // the dot: the rank picked, else the own rank, both at the click; with neither, the rank the ledger compares against
  const lobbies = d.usual?.lobbies ?? null;
  const picked = pickedRank(bandRows, band, own, lobbies)
    ?? pickedRank(bandRows, drawnBand || null, null, lobbies);
  const activeRank = !isSolo ? drawnBand || picked : null;
  if (!d.usual && cards.length === 0 && !showStats && !showCompare) {
    return null;
  }
  const activeColour = baseBand(activeRank);
  const boardStyle = activeColour ? ({'--band-colour': `var(--rank-${activeColour})`} as CSSProperties) : undefined;
  const note = showCompare ? compareNote(bandRows, picked, mode || '2v2', '', lobbies) : '';
  const targetKey = targetRankKey(d.target?.key ?? d.usual?.target?.key);
  const targetLabel = targetRankLabel(targetKey, d.target?.label ?? d.usual?.target?.label);
  const mixedHasTeam = isMixed && usualModes.some(mu => str(mu.mode) !== '1v1');
  return (
    <div id="s-board" className="sx-board" style={boardStyle}>
      {isMixed ? (
        <>
          {mixedHasTeam && onTargetRank ? (
            <TargetRankBar
              targetKey={targetKey}
              targetLabel={targetLabel}
              onPick={onTargetRank}
              error={targetError}
              idPrefix="s-target"
            />
          ) : null}
          {usualModes.map((mu, i) => {
            const mMode = str(mu.mode);
            const mSolo = mMode === '1v1';
            const mOwn = mu.own_band ?? null;
            const mBandRows = (mu.bands ?? []).filter(r => r && r.key);
            const mHasBandNumbers = mBandRows.some(r => r.numbers);
            const mDrawnBand = str(mu.band?.key);
            const mLobbies = mu.lobbies ?? null;
            const mPicked = pickedRank(mBandRows, mDrawnBand || null, mOwn, mLobbies);
            const mColour = baseBand(!mSolo ? mDrawnBand || mPicked : null);
            const mStyle = mColour ? ({'--band-colour': `var(--rank-${mColour})`} as CSSProperties) : undefined;
            const mNote = !mSolo && mHasBandNumbers ? compareNote(mBandRows, mPicked, mMode, '', mLobbies) : '';
            const prefix = i === 0 ? 's' : `s-${mMode}`;
            const usualId = i === 0 ? 's-usual' : `s-usual-${mMode}`;
            return (
              <div className="sx-mode-group" key={mMode || i} data-mode={mMode} style={mStyle}>
                {!mSolo && mHasBandNumbers ? (
                  <div className="pg-cmp sx-cmp" id={`${prefix}-cmp`}>
                    <span className="pg-cmp-l" id={`${prefix}-cmp-l`}>
                      Compare {mMode} with
                    </span>
                    <CompareRow
                      rows={mBandRows}
                      playlist={mMode}
                      picked={mPicked}
                      own={mOwn}
                      onPick={key => onBand?.(key, mMode)}
                      idPrefix={prefix}
                      lobbies={mLobbies}
                    />
                    {mNote ? (
                      <p className="pg-cmp-note" id={`${prefix}-cmp-note`}>
                        {mNote}
                      </p>
                    ) : null}
                  </div>
                ) : null}
                <SessionUsualCard
                  u={mu}
                  idPrefix={usualId}
                  modeHeading={`${mMode} against your usual`}
                />
              </div>
            );
          })}
        </>
      ) : (
        <>
          {showCompare ? (
            <div className="pg-cmp sx-cmp" id="s-cmp">
              <span className="pg-cmp-l" id="s-cmp-l">
                Compare with
              </span>
              <CompareRow
                rows={bandRows}
                playlist={mode || '2v2'}
                picked={picked}
                own={own}
                onPick={key => onBand?.(key)}
                idPrefix="s"
                lobbies={lobbies}
              />
              {note ? (
                <p className="pg-cmp-note" id="s-cmp-note">
                  {note}
                </p>
              ) : null}
            </div>
          ) : null}
          {d.usual ? <SessionUsualCard u={d.usual} onTargetRank={onTargetRank} targetError={targetError} /> : null}
        </>
      )}
      {showStats ? <PerGameCard d={d} /> : null}
      {cards.length > 0 ? (
        <Card className="sx sx-games" id="s-matches" padding={5} elevation="none">
          <div className="sx-top">
            <h2 className="sx-h">{GAMES_TITLE}</h2>
            <p className="sx-cap sx-top-cap">{NEWEST_FIRST}</p>
          </div>
          <ol className="sx-game-list" reversed>
            {numbered(cards)
              .map(([card, no], i) => (
                <Game
                  card={card}
                  no={no}
                  cell={waiting.get(matchKey(card.match_guid))}
                  onGame={onGame}
                  onLive={onLive}
                  key={card.game_id ?? `live-${card.match_guid ?? i}`}
                />
              ))
              .reverse()}
          </ol>
        </Card>
      ) : null}
    </div>
  );
}

/** The first load's grey boxes, the size of the hero and of the two cards under it; the words
 * are there for a screen reader (.backpost-skeleton draws them transparent). */
function Loading(): ReactElement {
  return (
    <div className="sx-loading" role="status">
      <span className="backpost-skeleton sx-skel-hero">{LOADING}</span>
      <span className="backpost-skeleton sx-skel-card" aria-hidden="true" />
      <span className="backpost-skeleton sx-skel-list" aria-hidden="true" />
    </div>
  );
}

export function Session(props: SessionProps): ReactElement {
  const {session, failed, onOpen} = props;
  const d: SessionPageExtra | null = session && session.ok ? (session as SessionPageExtra) : null;
  const refused = session && !session.ok ? (str(session.error).trim() || LOAD_FAILED) : '';
  const error = failed ? LOAD_FAILED : refused;
  const [page, setPage] = useState<HTMLDivElement | null>(null);
  // The boxes only after the page waited 200 ms on screen for its first answer
  const waiting = session === undefined && !failed;
  const boxes = useLoadingBoxes(page, waiting);
  // The session a step opens slides in 12 px from the side of the button pressed (motion.ts
  // enter, --dur-base and --ease-out; nothing moves under reduced motion) once its answer is drawn; a second click ends
  // the first move at once. A step whose answer fails, or another session shown first, ends the wait: a later open of
  // that session from elsewhere (Home, a retry) does not slide.
  const pending = useRef<{to: number; kind: EnterKind} | null>(null);
  const stepFocus = useRef<'prev' | 'next' | null>(null);
  const moving = useRef<MotionHandle | null>(null);
  const onStep: OnStep | undefined = onOpen ? (id, kind) => {
    moving.current?.cancel();
    moving.current = null;
    pending.current = {to: id, kind};
    stepFocus.current = kind === 'side-left' ? 'prev' : 'next';
    onOpen(id);
  } : undefined;
  const shownId = d && typeof d.id === 'number' ? d.id : null;
  useLayoutEffect(() => {
    const next = pending.current;
    if (!next) {
      return;
    }
    if (failed || (shownId !== null && shownId !== next.to)) {
      pending.current = null;
      stepFocus.current = null;
      return;
    }
    if (shownId !== next.to) {
      return;
    }
    pending.current = null;
    const dir = stepFocus.current;
    stepFocus.current = null;
    moving.current?.cancel();
    moving.current = enter(page, next.kind);
    if (dir && page) {
      const active = document.activeElement;
      if (!active || active === document.body || !page.contains(active)) {
        const primary = dir === 'prev' ? '#s-prev' : '#s-next';
        const fallback = dir === 'prev' ? '#s-next' : '#s-prev';
        (page.querySelector<HTMLButtonElement>(primary) ?? page.querySelector<HTMLButtonElement>(fallback))?.focus({preventScroll: true});
      }
    }
  }, [shownId, page, failed]);
  useEffect(() => () => moving.current?.cancel(), []);
  return (
    // No page h1 on a tab page; the shell's tab panel (aria-labelledby its tab) names the page
    // While the boxes show (their 400 ms at least, loading.ts) they stand in for the whole page.
    <div className="sx-page" ref={setPage} aria-busy={waiting || boxes ? true : undefined}>
      {boxes ? <Loading /> : null}
      {error && !boxes ? (
        <p id="s-error" className="sx-error" role="alert">
          <Icon name="problem" />
          <span>{error}</span>
        </p>
      ) : null}
      {boxes ? null : d ? (
        <>
          <Hero d={d} runs={props.runs} onStep={onStep} />
          <Live d={d} />
          {d.strip ? <Strip strip={d.strip} /> : <Progress d={d} statusReason={props.statusReason} statusWhy={props.statusWhy} />}
          {d.history_note ? (
            <p id="s-note" className="sx-note">
              {d.history_note}
            </p>
          ) : null}
          {d.unread_note ? <p id="s-unread" className="sx-note">{d.unread_note}</p> : null}
          {d.missing_note ? <p id="s-missing" className="sx-note">{d.missing_note}</p> : null}
          <Board
            key={String(d.id ?? '')}
            d={d}
            band={props.band}
            onBand={props.onBand}
            onTargetRank={props.onTargetRank}
            targetError={props.targetError}
            onGame={props.onGame}
            onLive={props.onLive}
          />
        </>
      ) : session !== undefined && !error ? (
        <Card className="sx sx-empty" id="s-none" padding={6} elevation="none">
          <h2 className="sx-h">{NO_SESSION_TITLE}</h2>
          <p className="sx-hint">{NO_SESSION}</p>
        </Card>
      ) : null}
    </div>
  );
}
