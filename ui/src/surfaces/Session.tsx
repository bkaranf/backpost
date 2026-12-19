// The Session page: one Rocket League run. The surface "session" in backpost/static/app/app.html, inside
// #page-session. the app controller (ui/src/shell/controller.ts) keeps the poll (every 2 s until the run is ready), the session id and the Epic sign-in call
// and hands the surface one props object with window.backpostUi.update; the surface never polls, never calls the bridge
// and never writes outside its host. Every string from data is React text.
// The ids are the old page's ids (#s-title, #s-progress, #s-board, ...): the page checks read them.
// States: not asked yet, no session, a load that failed, an error answer, playing now (a still note, no bar),
// Rocket League closed and the report being built ("closing", downloading or analysing: a bar, the replay count
// when known), a close that failed, signed out of Epic (Sign in), and ready: the record and the
// rank chips and this session's matches, each with its first stat highlight (stats only, no Fix line and no
// advice). Stats per game (#s-stats): the run's stored stats through the registry, the default set as tiles, then
// Show all N stats (StatSummary.tsx). The board reads Stats per game, then the session's matches. "This
// session and your usual" (#s-usual, StatViews.tsx) leads the board: the stats furthest from the owner's usual and any
// new highest. The run is "this session"; "Previous session" / "Next session" text buttons beside the hero caption;
// the bottom card "Most often above the median" left (it repeated the usual card's job against another band).
// Astryx: Card, Button. Hand-set (session.css): the type tokens, the judgement colours --pr / --dg (win, loss, MMR)
// and the row grids; the control states are ui/src/states.css. Previous session / Next
// session slide the session that comes in from the side of the button pressed (motion.ts enter); the first load shows
// grey boxes after 200 ms (sessionLoading.ts). Numbers through format.ts.
import {useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {ProgressBand, SessionCard, SessionPage, SessionRank} from '../bridge';
import {DASH, num, rowScore, scoreText} from '../format';
import {gameLabel} from '../gameLabel';
import {enter, type EnterKind, type MotionHandle} from '../motion';
import {PerGameTable, type PerGameColumn, type PerGameRow} from '../parts/PerGameTable';
import {sessionClock} from '../shell/tabStatus';
import {HighlightLine, highlightsOf} from './Highlight';
import {Icon} from './icons';
import {LostFacts, NO_RESULT, isLost, lostText} from './Lost';
import {CompareRow, pickedRank} from '../parts/CompareRow';
import {STATS_UNAVAILABLE, statsFillText, statsFilling} from './StatSummary';
import {SessionUsualCard} from './StatViews';
import {signedNumber} from './change';
import {useLoadingBoxes} from './sessionLoading';
import {REPLAY, replaysReading} from '../shell/words';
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
}

type SessionPageExtra = SessionPage & {games?: SessionGames | null; unread_note?: string | null};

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
  /** The ranks of the session's playlist for the Compare with row. */
  bands?: ProgressBand[];
  /** The picked rank key (null: default). */
  band?: string | null;
  /** The player's own rank key for the session's playlist. */
  ownBand?: string | null;
  /** Picks a rank in the Compare with row. */
  onBand?(key: string | null): void;
  /** App status reason from Api.status() (e.g. 'no_live_stats'). */
  statusReason?: string | null;
  /** App status sentence from Api.status(), shown while playing when statusReason is 'no_live_stats'. */
  statusWhy?: string | null;
}

const NO_SESSION_TITLE = 'No session yet';
const NO_SESSION = 'Your session shows here when you close Rocket League.';
const LOAD_FAILED = "Couldn't open this session. Backpost tries again.";
const PLAYING_TEXT = 'All stats come when you close Rocket League.';
const PLAYING_EMPTY = 'No matches finished yet. Each match you finish is listed here.';
const LOADING = 'Loading the session';
const GAMES_TITLE = "This session's matches";
// From the close seen ("closing") to the run ready, the page says what happens to the replays, with the count.
// The replay words of every surface (words.ts REPLAY): they download, then are read.
const DOWNLOADING = REPLAY.downloading;
const reading = replaysReading;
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

function Hero({d, runs, onStep}: {d: SessionPage; runs?: number[] | null; onStep?: OnStep}): ReactElement {
  const matches = d.matches ?? 0;
  const wins = d.wins ?? 0;
  const losses = d.losses ?? 0;
  const playing = d.state === 'playing';
  const day = str(d.day);  // The day as its own field (the date's time part is never cut out of text)
  // the Matches span, "20:42 to 21:36"; a run without games falls back to its own clock (sessionClock, next to
  // the tab bar chip's localClock)
  const clock = sessionClock(d);
  const games = matches ? plural(matches, 'game', 'games') : '';
  // the caption names what the title is (a plain stats name, no judgement); with no game yet the title says "Session"
  const caption = [matches ? 'Session' : '', day, clock, playing && games ? `${games} so far` : ''].filter(Boolean);
  const analysed = (d.cards ?? []).filter(c => c.report_url).length;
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
                  the games that hold stats ("Mean of N games", "Stats for K of M games so far"), so the two never
                  read as two counts of one thing */}
              <span id="s-replays">
                Replays read for {num(analysed, 0)} of {num(matches, 0)} {matches === 1 ? 'match' : 'matches'}
              </span>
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
  const total = !playing && progress?.total ? progress.total : 0;
  const done = total ? Math.max(0, Math.min(total, Number(progress?.done) || 0)) : 0;
  const moving = busy && !playing && !total && !stalled;
  const bar = !playing && !bad;
  const noLiveWhy = statusReason === 'no_live_stats' ? str(statusWhy).trim() : '';
  // A busy closed run (closing, fetching, analysing) says what is built, with the count when the engine has one
  const text = playing
    ? noLiveWhy || PLAYING_TEXT
    : stalled || !busy
      ? progress?.text || (bad ? ERROR_TEXT : DOWNLOADING)
      : total
        ? reading(done, total)
        : DOWNLOADING;
  const tone = playing ? 'playing' : bad ? 'failed' : moving ? 'indeterminate' : 'working';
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
      {bar && total ? (
        <div className="sx-bar" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={done} aria-label={text}>
          <b id="s-progress-bar" style={{transform: `scaleX(${done / total})`}} />
        </div>
      ) : null}
      {bar && !total ? (
        <div className="sx-bar" aria-hidden="true">
          <b id="s-progress-bar" />
        </div>
      ) : null}
    </Card>
  );
}

// ---- this session's matches, newest first

/** Each card with its game number in time order; a lost match is listed with no number and counts for none. */
function numbered(cards: SessionCard[]): [SessionCard, number | null][] {
  let n = 0;
  return cards.map(card => [card, isLost(card) ? null : ++n]);
}

/** The list's game number (numbered) of each card with a game id, by that id. */
function gameNumbers(cards: SessionCard[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const [card, no] of numbered(cards)) {
    if (card.game_id != null && no != null) {
      out.set(String(card.game_id), no);
    }
  }
  return out;
}

const hasLive = (c: SessionCard): boolean => !c.replay && ((c.live_metrics ?? []).length > 0 || (c.goals_live ?? []).length > 0);

function Game({card, no, onGame, onLive}: {card: SessionCard; no: number | null} & Pick<SessionProps, 'onGame' | 'onLive'>): ReactElement {
  // A lost match: no game number, the word "No result", its fact line and its facts at the cut below the row
  const lost = isLost(card);
  const note = lost ? lostText(card) : str(card.note) || NO_REPLAY;
  // A replay row shows its first stat highlight (none: an empty cell); a live-only row its note
  const first = card.replay ? (highlightsOf(card.highlights) ?? [])[0] ?? null : null;
  const mark = lost || card.result === 'Abandoned' ? '–' : card.result === 'Win' ? 'W' : 'L';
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
      <span className={card.replay ? 'sx-game-head' : 'sx-game-head sx-game-note'}>{card.replay ? first ? <HighlightLine h={first} /> : null : note}</span>
    </>
  );
  if (card.game_id) {
    const id = card.game_id;
    return (
      <li className="sx-game">
        <button type="button" className="sx-game-row backpost-plain backpost-row" data-game={id} onClick={() => onGame(id)}>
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
        <button type="button" className="sx-game-row backpost-plain backpost-row" data-live={guid} onClick={() => onLive(guid)}>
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
    return `Stats for ${num(f.n, 0)} of ${num(f.m, 0)} ${mode}games${f.filling ? ' so far' : ''}`;
  }
  return '';
}

/** Subtitle for Stats per game: omits "your usual" when fewer than `need` earlier games exist (no usual shown),
 * and names the true count `n` otherwise (word for word at 20). */
export function perGameSubtitle(earlier: number | null | undefined, need: number | null | undefined = 10): string {
  const base = 'Each game of this session, and the session mean';
  const minGames = typeof need === 'number' && Number.isFinite(need) && need > 0 ? Math.floor(need) : 10;
  if (typeof earlier === 'number' && Number.isFinite(earlier)) {
    const n = Math.max(0, Math.floor(earlier));
    if (n >= minGames) {
      const noun = n === 1 ? 'game' : 'games';
      return `${base}, against your usual (your mean over the ${num(n, 0)} ${noun} before).`;
    }
  }
  return `${base}.`;
}

function PerGameCard({d}: {d: SessionPage}): ReactElement | null {
  const gamesData = (d as SessionPageExtra).games ?? null;
  const headers = (gamesData?.games ?? []).filter(g => g && g.game_id != null);
  const rows = (gamesData?.rows ?? []).filter(r => r && r.key);
  const ready = headers.length > 0 && rows.length > 0;
  const statsError = d.stats?.error === true;
  const fillText = perGameFillText(d);
  const filling = d.usual?.state === 'filling' || statsFilling(d.stats);
  if (!ready && !filling && !statsError) {
    return null;
  }
  const isSolo = str(gamesData?.mode) === '1v1';
  const isThin = (gamesData?.n ?? 0) < (gamesData?.need ?? 10);
  // Each column is headed with its game's number in this session's matches list (a match with no replay stats has
  // no column but keeps its number there)
  const numbers = gameNumbers(d.cards ?? []);
  const gameCols: PerGameColumn[] = headers.map(g => {
    const no = numbers.get(String(g.game_id));
    return {
      id: String(g.game_id),
      result: g.result === 'Win' || g.won === true ? 'W' : g.result === 'Loss' || g.won === false ? 'L' : null,
      label: no != null ? `Game ${no}` : 'Game',
      score: g.own != null && g.opp != null ? scoreText(g.own, g.opp) : DASH,
    };
  });
  const tableRows: PerGameRow[] = rows.map(r => ({
    key: r.key,
    name: str(r.short) || r.label,
    cells: (r.cells ?? []).map(c => ({
      text: str(c?.text) || DASH,
      side: !isSolo && !isThin && (c?.side === 'toward' || c?.side === 'away') ? c.side : null,
    })),
    mean: str(r.mean_text) || DASH,
    usual: isThin ? DASH : str(r.usual_text) || DASH,
  }));
  return (
    <Card
      className="sx sx-stats"
      id="s-stats"
      padding={5}
      elevation="none"
      data-state={filling ? 'filling' : undefined}
    >
      <div className="sx-top">
        <h2 className="sx-h">Stats per game</h2>
        {fillText ? (
          <p className="sx-cap sx-top-cap" id="s-stats-cap" role="status">
            {fillText}
          </p>
        ) : null}
      </div>
      {ready ? (
        <>
          <p className="sx-stats-sub">{perGameSubtitle(gamesData?.n, gamesData?.need)}</p>
          <PerGameTable id="s-per-game" games={gameCols} rows={tableRows} />
          {!isThin && !isSolo ? (
            <p className="pgt-key" id="s-stats-key">
              <span className="pgt-key-toward">Green:</span> on the side where SSL sits, against your usual.{' '}
              <span className="pgt-key-away">Red:</span> on the other side. No tint: about the same as your usual.
            </p>
          ) : null}
        </>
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
  bands,
  band,
  ownBand,
  onBand,
  onGame,
  onLive,
}: {d: SessionPage} & Pick<
  SessionProps,
  'bands' | 'band' | 'ownBand' | 'onBand' | 'onGame' | 'onLive'
>): ReactElement | null {
  const cards = d.cards ?? [];
  const gamesData = (d as SessionPageExtra).games ?? null;
  const hasGames = Boolean(gamesData?.games?.length && gamesData?.rows?.length);
  const showStats = hasGames || d.usual?.state === 'filling' || statsFilling(d.stats) || d.stats?.error === true;
  const bandRows = (bands ?? []).filter(r => r && r.key);
  const hasBandNumbers = bandRows.some(r => r.numbers);
  const mode = str(d.usual?.mode) || str(gamesData?.mode);
  const isSolo = mode === '1v1';
  const showCompare = !isSolo && hasBandNumbers && Boolean(d.usual);
  const drawnBand = str(d.usual?.band?.key);
  // the dot: the rank picked (at the click), else the rank the ledger compares against (the answer's band), else
  // the own rank
  const drawnOn = drawnBand && bandRows.some(r => r.key === drawnBand && r.numbers) ? drawnBand : null;
  const bandOn = band && bandRows.some(r => r.key === band) ? band : null;
  const picked = bandOn ?? drawnOn ?? pickedRank(bandRows, band, ownBand, null);
  const activeRank = !isSolo ? drawnBand || picked : null;
  if (!d.usual && cards.length === 0 && !showStats && !showCompare) {
    return null;
  }
  const boardStyle = activeRank ? ({'--band-colour': `var(--rank-${activeRank})`} as CSSProperties) : undefined;
  return (
    <div id="s-board" className="sx-board" style={boardStyle}>
      {showCompare ? (
        <div className="pg-cmp sx-cmp" id="s-cmp">
          <span className="pg-cmp-l" id="s-cmp-l">
            Compare with
          </span>
          <CompareRow
            rows={bandRows}
            playlist={mode || '2v2'}
            picked={picked}
            own={ownBand ?? null}
            onPick={key => onBand?.(key)}
            idPrefix="s"
          />
        </div>
      ) : null}
      {d.usual ? <SessionUsualCard u={d.usual} /> : null}
      {showStats ? <PerGameCard d={d} /> : null}
      {cards.length > 0 ? (
        <Card className="sx sx-games" id="s-matches" padding={5} elevation="none">
          <div className="sx-top">
            <h2 className="sx-h">{GAMES_TITLE}</h2>
            <p className="sx-cap sx-top-cap">Newest first</p>
          </div>
          <ol className="sx-game-list" reversed>
            {numbered(cards)
              .map(([card, no], i) => <Game card={card} no={no} onGame={onGame} onLive={onLive} key={card.game_id ?? `live-${card.match_guid ?? i}`} />)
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
  const moving = useRef<MotionHandle | null>(null);
  const onStep: OnStep | undefined = onOpen ? (id, kind) => {
    moving.current?.cancel();
    moving.current = null;
    pending.current = {to: id, kind};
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
      return;
    }
    if (shownId !== next.to) {
      return;
    }
    pending.current = null;
    moving.current?.cancel();
    moving.current = enter(page, next.kind);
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
          <Progress d={d} statusReason={props.statusReason} statusWhy={props.statusWhy} />
          {d.history_note ? (
            <p id="s-note" className="sx-note">
              {d.history_note}
            </p>
          ) : null}
          {d.unread_note ? <p id="s-unread" className="sx-note">{d.unread_note}</p> : null}
          <Board
            key={String(d.id ?? '')}
            d={d}
            bands={props.bands}
            band={props.band}
            ownBand={props.ownBand}
            onBand={props.onBand}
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
