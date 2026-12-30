// The rest of Home: the status card (only when something needs the player), the Last session card and Recent
// matches. Three surfaces: [data-ui-surface="home-setup"] and "home-recent" in the shell's Home rail, "home-session"
// under both columns.
// The app controller (ui/src/shell/controller.ts) keeps the poll and the bridge calls and hands each surface its data
// with window.backpostUi.update(id, props); a surface never polls, never calls the bridge and never writes outside its host.
// Every string from data is React text. The ids are the old page's ids (as the match card keeps its own).
// Astryx: Card, Button. Hand-set (home.css): the row grids; the type sizes are the scale's tokens (tokens.css), the
// result colours --pr / --dg mark only a win, a loss and a rank change. Every number and date goes through
// ui/src/format.ts (num, withUnit, dateShort, dayClockShort).
import type {CSSProperties, ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {ChecksReply, DiskState, MatchRow, OwnerStats, ReplaysStatus, SessionCard, SessionDetail, SessionRank, UpdateStatus} from '../bridge';
import {DASH, dateShort, dayClockShort, num, rowScore, toDate, withUnit} from '../format';
import {gameLabel, modeOf} from '../gameLabel';
import {isLost} from './Lost';
import {recentRowName, resultWord} from './rowWords';
import {StatSummary, baselineLine, statsFillText, statsFilling} from './StatSummary';
import {TargetRankBar, targetRankKey, targetRankLabel} from '../parts/TargetRankBar';
import {signedNumber} from './change';
import {APP_NAME, EPIC_ONLY_TEXT, EPIC_ONLY_TITLE} from '../shell/words';
import './home.css';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');

// ---- icons: the old page's 16 px glyphs (app.html sprite: i-ok, i-err, i-film) and a minus for "off"

export type Tone = 'ok' | 'warn' | 'problem' | 'off';

const GLYPH: Record<Tone, string> = {
  ok: 'M6.2 11.2 2.8 7.8 1.4 9.2l4.8 4.8L14.6 5.6l-1.4-1.4z',
  warn: 'M7 2h2v8H7zM7 12h2v2H7z',
  problem: 'M7 2h2v8H7zM7 12h2v2H7z',
  off: 'M3 7h10v2H3z',
};

export function ToneIcon({tone}: {tone: Tone}): ReactElement {
  return (
    <svg className="hm-ico" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">
      <path d={GLYPH[tone]} fill="currentColor" />
    </svg>
  );
}

// ---- The status card: shown only when something needs the player

/**
 * The engine's fault, worded by the app controller (ui/src/shell/controller.ts). The controller hands a row only for a
 * state that needs the player (crashed, locked, config_error, the database stop states, restarting, any state it does
 * not know); watching, starting and the short self-ending pause hand none: the tab bar's status chip says those.
 */
export interface StatusRow {
  level: 'problem' | 'warn' | 'off';
  name: string;
  /** The lines under the name: what the state means (section 4.2 words), then the engine's own line where it helps. */
  detail: string[];
}

/** The first-run block holds only what is still to do; it leaves by itself when that is done. */
export interface FirstRun {
  /** config.yaml has no account yet (Api.roster needs_account): one line sends the player to Setup's pick. */
  needsAccount: boolean;
}

export interface HomeSetupProps {
  /** The engine's fault rows: [] when all is well, null until the first Api.status reply (no card either way). */
  rows: StatusRow[] | null;
  /** The engine button: "Restart", "Try again" or "Open Settings" (fault states only); "" draws none. */
  engine: {label: string; disabled: boolean};
  checks: ChecksReply | null;
  replays: ReplaysStatus | null;
  update: UpdateStatus | null;
  /** Null when the first run is done. */
  firstRun: FirstRun | null;
  /** Api.status()["disk"]; the low-disk row shows while `low` is true. */
  disk?: DiskState | null;
  /** Api.status()["steam_only"]: this PC has only the Steam version. */
  steamOnly?: boolean;
  onEngine(): void;
  onSetup(): void;
}

interface SetupRow {
  id: string;
  label: string;
  tone: Tone;
  value: string;
  detail?: string[];
}

const CHECKING = 'Checking';
const NOT_CHECKED = 'Not checked';
/**
 * Replays, Updates. Every row has a word in every state: the mark never stands alone. The mark is
 * a tick when fine, an exclamation mark when the player has something to do, and a dash when the row is off,
 * empty or not known yet.
 */
function setupRows(replays: ReplaysStatus | null, update: UpdateStatus | null): SetupRow[] {
  const count = replays?.count;
  const folder = replays?.replays;
  // A replay folder that does not exist yet is a quiet state ("None yet"), as on Setup; an existing
  // folder that cannot be read (or an unreadable config) stays a warning.
  const folderMissing = folder?.level === 'empty' || folder?.state === 'missing';
  const found: SetupRow = !replays
    ? {id: 'su-replays', label: 'Replays', tone: 'off', value: CHECKING}
    : count == null
      ? folderMissing
        ? {id: 'su-replays', label: 'Replays', tone: 'off', value: 'None yet'}
        : {
            id: 'su-replays',
            label: 'Replays',
            tone: 'warn',
            value: folder?.level === 'warning' ? 'Warning' : 'No folder',
          }
      : // an empty folder is nothing to fix: the replays come after the first games
        {id: 'su-replays', label: 'Replays', tone: count > 0 ? 'ok' : 'off', value: `${num(count, 0)} found`};
  // the running version without its build tag ("0.1.3645+abc1234" reads "0.1.3645")
  const version = str(update?.running).split('+')[0] ?? '';
  const updates: SetupRow = !update
    ? {id: 'su-updates', label: 'Updates', tone: 'off', value: CHECKING}
    : update.ready
      ? {id: 'su-updates', label: 'Updates', tone: 'warn', value: `${str(update.version) || 'Update'} ready, restart to update`}
      : version
        ? {id: 'su-updates', label: 'Updates', tone: 'ok', value: version}
        : // no version to show (the answer names none): say so, with a dash
          {id: 'su-updates', label: 'Updates', tone: 'off', value: NOT_CHECKED};
  return [found, updates];
}

/** Checks hidden from Home's status card; setupVerdict.ts ignores them the same way. */
const PLAYER_CHECKS = new Set(['replay_source']);
/** The backup folder that was chosen is not there now (app_settings.check_backup_folder's fix): Setup's row and dot say
 * so, and Home does not. Only a folder that was never chosen gets a row here. */
const FOLDER_GONE = 'choose_again';
/** The one check row of a PC with only the Steam version (Setup.tsx reads it the same way). */
const STEAM_CHECK = 'rl_install';

/**
 * The Epic-only sentence on a PC with only the Steam version, else null. The words are the Setup check's own
 * text (backpost/steam.py EPIC_ONLY_TEXT, as Setup shows them); while only Api.status says steam_only, the same
 * sentence from words.ts.
 */
export function epicOnlyText(checks: ChecksReply | null, steamOnly: boolean): string | null {
  const items = checks && Array.isArray(checks.items) ? checks.items : [];
  const row = items.find(c => c.name === STEAM_CHECK && c.level === 'problem');
  if (row) return str(row.text) || EPIC_ONLY_TEXT;
  return steamOnly ? EPIC_ONLY_TEXT : null;
}
const CHECK_WORD: Record<string, string> = {problem: 'Problem', warning: 'Warning'};

/**
 * A Setup check that needs the player (setupVerdict.ts's 'fault' and 'needs' from the checks) gets its own row,
 * named as on the Setup page, so the card never shows without a reason. The replay folder check is left out while the
 * Replays row already says "No folder".
 */
function checkRows(checks: ChecksReply | null, replaysShown: boolean): SetupRow[] {
  const items = checks && Array.isArray(checks.items) ? checks.items : [];
  return items
    .filter(c => (c.level === 'problem' || c.level === 'warning') && !PLAYER_CHECKS.has(str(c.name)) && c.name !== STEAM_CHECK)
    .filter(c => !(replaysShown && c.name === 'replays') && !(c.name === 'backup_folder' && c.fix === FOLDER_GONE))
    .map(c => ({
      id: `su-check-${str(c.name) || 'other'}`,
      label: str(c.label) || str(c.name) || 'Setup',
      tone: c.level === 'problem' ? 'problem' : 'warn',
      value: CHECK_WORD[c.level] ?? '',
      detail: str(c.text) ? [str(c.text)] : undefined,
    }));
}

// A first start with no account: the pick lives on Setup ("Your account")
const PICK_ACCOUNT = 'Pick your account on Setup';

/** What is low, in whole numbers: "D: has 8 GB free." (a no-break space before the unit, format.ts withUnit) */
function diskLine(disk: DiskState): string {
  const gb = Math.max(0, Math.floor(Number(disk.free_gb) || 0));
  return `${str(disk.drive) || 'The drive'} has ${withUnit(gb < 1 ? 'under 1' : num(gb, 0), 'GB')} free.`;
}

/** The "open in" arrow (Lucide arrow-up-right, ISC), 16 px on the 24 px grid. */
function ArrowUpRight(): ReactElement {
  return (
    <svg className="hm-ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      <path d="M7 7h10v10" />
      <path d="M7 17 17 7" />
    </svg>
  );
}

/** One line of the card: mark, name, the state word, an action at the right, then its muted lines under the name. The
 *  card's first line names it: its name is the card's heading. */
function Line(p: {id?: string; tone: Tone; name: string; word?: string; detail?: string[]; action?: ReactElement | null;
  lead: boolean; className?: string; as?: 'div' | 'li'}): ReactElement {
  const Tag = p.as ?? 'div';
  return (
    <Tag id={p.id} className={`hs-line hm-${p.tone}${p.className ? ` ${p.className}` : ''}`} data-tone={p.tone}>
      <ToneIcon tone={p.tone} />
      {p.lead ? <h2 className="hm-h hs-name">{p.name}</h2> : <span className="hs-name">{p.name}</span>}
      {p.word ? <span className="hs-word">{p.word}</span> : null}
      {p.action ? <span className="hs-act">{p.action}</span> : null}
      {(p.detail ?? []).filter(Boolean).map((line, n) => (
        <span className="hs-detail" key={n}>
          {line}
        </span>
      ))}
    </Tag>
  );
}

/**
 * Home leads with stats. The
 * status card shows only when something needs the player, at the top of the rail: the engine's fault with its one
 * button (Restart, Try again, Open Settings), low disk space, the first run's account pick, and the Setup rows that need
 * the player (Epic signed out, no replay folder, an update ready, a Setup check at problem or warning). In every other
 * state (watching, starting, Rocket League closed or in a match, the short pause) no card: the tab bar's status chip
 * says the state. One "Open Setup" action appears when a row shows a problem or warning; no "Got it" (the first-run
 * block leaves by itself when its account is set).
 */
export function HomeSetup(props: HomeSetupProps): ReactElement | null {
  const {rows, engine, replays, update, checks, firstRun, disk} = props;
  // On a PC with only the Steam version the card says so in Setup's words
  const epicOnly = epicOnlyText(checks, props.steamOnly === true);
  const allSetupRows = setupRows(replays, update);
  const shown = allSetupRows.filter(row => row.tone === 'warn' || row.tone === 'problem');
  const quietReplays = allSetupRows.find(row => row.id === 'su-replays' && row.tone === 'off' && row.value === 'None yet');
  const checksNeeded = checkRows(checks, shown.some(row => row.id === 'su-replays'));
  const attention = [...shown, ...checksNeeded];
  const faults = rows ?? [];
  const lowDisk = rows !== null && disk?.low === true;
  const pick = firstRun?.needsAccount === true;
  if (!epicOnly && faults.length === 0 && !lowDisk && !pick && attention.length === 0) {
    return null;
  }
  const setupList = quietReplays && !checksNeeded.some(row => row.id === 'su-check-replays')
    ? [...attention, quietReplays]
    : attention;
  const hasProblemOrWarn = Boolean(epicOnly)
    || faults.some(row => row.level === 'problem' || row.level === 'warn')
    || lowDisk
    || pick
    || attention.some(row => row.tone === 'problem' || row.tone === 'warn');
  // the first line of the card is its heading
  let lead = true;
  const first = (): boolean => {
    const was = lead;
    lead = false;
    return was;
  };
  // the engine button, fault states only (Restart, Try again, Open Settings; the database states' one action, words.ts
  // dbStop); no label: the engine starts again by itself. No Pause or Resume.
  const button = engine.label ? (
    <Button id="engine-action" variant="secondary" size="sm" label={engine.label} isDisabled={engine.disabled} onClick={props.onEngine} />
  ) : null;
  return (
    <Card className="hm hs" id="status-card" padding={4} elevation="none">
      {epicOnly ? <Line id="home-steam-only" tone="problem" name={EPIC_ONLY_TITLE} detail={[epicOnly]} lead={first()} /> : null}
      {faults.length > 0 ? (
        <div id="status-rows" className="hs-rows">
          {faults.map((row, i) => (
            <Line key={`${i}-${row.name}`} tone={row.level} name={row.name} detail={row.detail} lead={first()}
              action={i === 0 ? button : null} />
          ))}
        </div>
      ) : null}
      {lowDisk ? <Line id="disk-row" tone="warn" name="Low disk space" detail={[diskLine(disk)]} lead={first()} /> : null}
      {pick ? (
        <div id="first-run" className="hs-rows">
          {/* the hover and focus label is home.css's own (.hs-tip): Astryx's tooltip layer sets an inline style the
              page's CSP refuses; the label repeats the button's name, so it is not announced twice (aria-hidden) */}
          <Line id="fr-account" tone="warn" name={PICK_ACCOUNT} lead={first()} action={
            <span className="hs-open">
              <Button id="fr-account-open" variant="ghost" size="sm" label={PICK_ACCOUNT} isIconOnly icon={<ArrowUpRight />}
                onClick={props.onSetup} />
              <span className="hs-tip" role="tooltip" aria-hidden="true">Open Setup</span>
            </span>} />
        </div>
      ) : null}
      {setupList.length > 0 ? (
        <ul id="setup-rows" className="hs-rows">
          {setupList.map(row => (
            <Line as="li" id={row.id} key={row.id} tone={row.tone} name={row.label} word={row.value} detail={row.detail} lead={first()} />
          ))}
        </ul>
      ) : null}
      {hasProblemOrWarn ? (
        <div className="hs-acts">
          <Button id="home-setup-open" variant="secondary" size="sm" label="Open Setup" onClick={props.onSetup} />
        </div>
      ) : null}
    </Card>
  );
}

// ---- Last session card

export interface HomeSessionProps {
  /** Undefined until the first answer; null when there is no session yet; `ok: false` when the load failed. */
  session: SessionDetail | null | undefined;
  /** The latest-match answer holds no match at all (the match card's empty state). */
  noMatches?: boolean;
  /** The user's Off stands (Api.status `off`): the card says so in its hint's place. */
  off?: boolean;
  onOpen(id: string): void;
  onTargetRank?(rank: string): void;
  targetError?: string | null;
}

const NO_SESSION = 'Shows up when you close Rocket League.';
/** While Off there are no live stats and no overlay; the matches played while Off come in at the
 *  next On, so the line never says they are lost. It takes the hint's place, as "Shows up when you
 *  close Rocket League." would be false while Off; the chip is the control, so no button here. */
export const OFF_LINE = `${APP_NAME} is Off. No live stats, no overlay.`;
/** The stats of the default set the Last session card shows (stat_list.DEFAULT_KEYS order). */
export const HOME_STATS = 4;
// The controller asks again on its 5 s poll while the load failed (controller.ts renderLatest)
const SESSION_FAILED = "The last session didn't load. It tries again in a moment.";

/**
 * One rank chip, one order for every chip: mode, rank, MMR, change: "2v2 Diamond I 900 +10";
 * "3v3 Platinum III 800" when the start value is unknown (no change to show).
 */
function RankChip({rank}: {rank: SessionRank}): ReactElement {
  const band = str(rank.rank_label) || str(rank.band_label);
  const title = gameLabel({playlist_id: rank.playlist_id ?? null, playlist: str(rank.playlist), mode: str(rank.mode)}) || undefined;
  const mmr = typeof rank.after === 'number' && Number.isFinite(rank.after) ? num(rank.after, 0) : '';
  const tone = rank.change == null ? '' : rank.change > 0 ? 'hl-up' : rank.change < 0 ? 'hl-down' : 'hl-flat';
  return (
    <li className="hl-chip" title={title}>
      {[str(rank.mode), band].filter(Boolean).join(' ')}
      {mmr ? <span className="hl-mmr"> {mmr}</span> : null}
      {rank.change != null ? <span className={`hl-num ${tone}`}> {signedNumber(rank.change)}</span> : null}
    </li>
  );
}

/** The modes of the run's own matches, the mode played most first (no lost, repeated or uncounted match). `averaged`:
 * only the matches that the run's averages hold (session_data.py _session_stats): each was read from a replay, and the
 * note of a read match says that the averages leave it out (abandoned or short). */
function playedModes(d: SessionDetail | null, averaged = false): {mode: string; games: number}[] {
  const cards: SessionCard[] = Array.isArray(d?.cards) ? d.cards : [];
  const counts = new Map<string, number>();
  for (const c of cards) {
    if (!c || c.lost === true || c.again != null || c.counted === false) continue;
    if (averaged && (c.replay !== true || c.note)) continue;
    const m = modeOf(c);
    if (!m) continue;
    counts.set(m, (counts.get(m) ?? 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1]).map(([mode, games]) => ({mode, games}));
}

/** One line of stats: what it counts and the median it is held against, then the tiles (home.css .hl-mode-block:
 * beside each other in the wide card, one under the other in the one-column page). */
function ModeStats({stats, id, name}: {stats: OwnerStats | null | undefined; id: string; name: ReactElement | null}): ReactElement {
  const base = baselineLine(stats);
  return (
    <div className="hl-mode-block">
      {name || base ? (
        <div className="hl-mode-head">
          {name}
          {base ? <p className="ss-legend" id={`${id}-legend`}>{base}</p> : null}
        </div>
      ) : null}
      <StatSummary stats={stats} id={id} mean limit={HOME_STATS} more={false} legend={false} errorClass="hl-hint" />
    </div>
  );
}

/**
 * On an empty Home (no match at all, no session) the card is not drawn and its host
 * leaves the page, so Home says one sentence, on the match card (MatchCard's FIRST_MATCH). With a
 * match but no session yet, the card keeps its hint. While the session answer is on its way on an empty Home, no
 * loading card either (it would show a moment and leave). While Off the card draws on an empty Home too, with
 * the Off line (the only sign of Off on the page besides the chip); its host comes back to the page by itself
 * (home.css hides it only while it holds no card).
 */
export function HomeSession({session, noMatches, off, onOpen, onTargetRank, targetError}: HomeSessionProps): ReactElement | null {
  if (!off && noMatches === true && (session === null || session === undefined)) {
    return null;
  }
  const d = session && session.ok ? session : null;
  // The run's day in the app's one date form ("Mon 16 Nov"; the year only when it is not this year), from the
  // run's start (Api.session started_at, local ISO); no readable start: no day
  const start = d ? dateShort(str(d.started_at)) : DASH;
  const day = start === DASH ? '' : start;
  const modeBlocks = (d?.stats?.by_mode ?? []).filter(b => b && b.mode && (b.games ?? 0) > 0);
  const played = playedModes(d);
  const captionModes = played.length > 1 ? played : modeBlocks;
  const games =
    captionModes.length > 1
      ? captionModes.map(b => `${num(b.games, 0)} ${b.games === 1 ? 'match' : 'matches'} of ${b.mode}`).join(', ')
      : d && d.matches != null
        ? `${num(d.matches, 0)} ${d.matches === 1 ? 'match' : 'matches'}`
        : '';
  const wins = d?.wins ?? 0;
  const losses = d?.losses ?? 0;
  const ranks = d?.mmr ?? [];
  const targetKey = targetRankKey(d?.target?.key);
  const targetLabel = targetRankLabel(targetKey, d?.target?.label);
  const fillText = statsFillText(d?.stats);
  const fill = fillText ? (
    <p className="hl-sub" id="home-session-fill" role="status" data-state={statsFilling(d?.stats) ? 'filling' : undefined}>
      {fillText}
    </p>
  ) : null;
  // The engine names no mode for a run whose stats are of one mode: the matches in the averages do
  const averaged = playedModes(d, true);
  const per = (mode?: string): ReactElement => <p className="hl-sub">{mode ? `${mode}, per match` : 'Per match'}</p>;
  const hasStats = (d?.stats?.games ?? 0) > 0;
  return (
    <Card className="hm hl" id="home-session" padding={4} elevation="none">
      <div id="home-session-body" className={d ? 'hl-body hl-run' : 'hl-body'} aria-busy={session === undefined ? true : undefined}>
        <div className="hm-cap">
          <h2>Last session</h2>
          {day ? <span>{day}</span> : null}
          {games ? <span>{games}</span> : null}
        </div>
        {off ? <p className="hl-hint" id="home-session-off">{OFF_LINE}</p> : session === null ? <p className="hl-hint">{NO_SESSION}</p> : null}
        {/* a load that failed is not "no session yet": say so, quietly (no judgement colour, nothing to click) */}
        {session && !d ? (
          <p className="hl-hint" data-state="failed">
            {SESSION_FAILED}
          </p>
        ) : null}
        {/* The whole app: green and red mark only a count above zero; "0W" and "0L" take the
            quiet grey (home.css .hl-zero, --color-text-secondary, as Matches) */}
        {d && wins + losses > 0 ? (
          <p className="hl-wl">
            <span className={wins > 0 ? 'hl-w' : 'hl-zero'}>{num(wins, 0)}W</span>{' '}
            <span className={losses > 0 ? 'hl-l' : 'hl-zero'}>{num(losses, 0)}L</span>
          </p>
        ) : null}
        {ranks.length > 0 ? (
          <ul className="hl-chips">
            {ranks.map((rank, i) => (
              <RankChip rank={rank} key={`${i}-${rank.mode}`} />
            ))}
          </ul>
        ) : null}
        {/* Four stats of the default set as averages per match; every stat is on the Session page (Open session).
            The same answer as the Session page, so the same words: a tile says "Average of K of N matches", and while
            fewer matches hold stat rows than can hold them the caption is the Session card's fill line */}
        {d && (modeBlocks.length > 1 || fill || hasStats || d.stats?.error === true) ? (
          <div className="hl-modes" id="home-session-modes">
            {modeBlocks.length > 1 ? (
              <>
                {fill}
                {modeBlocks.map(block => (
                  <ModeStats key={block.mode} stats={block} id={`home-session-stats-${block.mode}`} name={per(block.mode)} />
                ))}
              </>
            ) : (
              <ModeStats stats={d.stats} id="home-session-stats" name={fill ?? (hasStats ? per(averaged.length === 1 ? averaged[0]!.mode : undefined) : null)} />
            )}
          </div>
        ) : null}
        {d && onTargetRank ? (
          <TargetRankBar
            targetKey={targetKey}
            targetLabel={targetLabel}
            onPick={onTargetRank}
            error={targetError}
            idPrefix="home-target"
            className="hl-target"
          />
        ) : null}
        {d ? (
          <div className="hl-acts">
            <Button
              id="home-session-open"
              variant="secondary"
              size="sm"
              label="Open session"
              data-session={String(d.id ?? '')}
              onClick={() => onOpen(String(d.id ?? ''))}
            />
          </div>
        ) : null}
      </div>
    </Card>
  );
}

// ---- Recent matches

export interface RecentRow {
  m: MatchRow;
}

export interface HomeRecentProps {
  /** The newest matches, at most eight; none hides the card unless a load error is shown. */
  rows: RecentRow[];
  /** Error text when the matches read failed. */
  error?: string;
  retrying?: boolean;
  onRetry?(): void;
  /** Opens the match view of a game with a replay. */
  onGame(gameId: number): void;
  /** Opens Matches with the live-only match's details shown. */
  onLive(matchGuid: string): void;
  onAll(): void;
}

/** A row of today (the PC's local day) reads its time ("21:17"); an older row its date and
 * time ("Tue 24 Nov 21:17"; the year only when it is not this year); on a 12-hour or
 * month-first setting with no weekday ("Nov 24, 9:17 PM"), of another year the date only ("Nov 24, 2025"), so the row
 * stays one line (format.ts dayClockShort). The day comes from the row's own
 * played_at (local ISO), not from its session; a row with no readable played_at reads its time. "Now" is read when
 * the list draws (Home redraws it on every matches answer). */
function whenOf(m: MatchRow, now: Date = new Date()): string {
  const at = toDate(str(m.played_at));
  const today = !!at && at.getFullYear() === now.getFullYear() && at.getMonth() === now.getMonth() && at.getDate() === now.getDate();
  const when = at && !today ? dayClockShort(at, now) : DASH;
  return when === DASH ? str(m.time) : when;
}

const markOf = (m: MatchRow): string => (isLost(m) || m.result === 'Abandoned' ? '–' : m.result === 'Win' ? 'W' : m.result === 'Loss' ? 'L' : '–');
const toneOf = (mark: string): string => (mark === 'W' ? 'hr-w' : mark === 'L' ? 'hr-l' : 'hr-n');

/**
 * One compact one-line row: time, result and score, game label. No replay note
 * on Home (the owner wants no replay word on Home; Matches and Session keep it), no rank chip, no Overtime or
 * Ended early (Matches shows them). The row is the one control (it opens its match): a plain button with the shared
 * row states (states.css .backpost-plain .backpost-row: hover, pressed, focus ring, hand cursor). The mark and the score in it
 * are plain text, no chip box.
 */
function Recent({row, onGame, onLive}: {row: RecentRow} & Pick<HomeRecentProps, 'onGame' | 'onLive'>): ReactElement {
  const {m} = row;
  const live = m.replay === false;
  const when = whenOf(m);
  const mark = markOf(m);
  const tone = toneOf(mark);
  const place = gameLabel(m);
  return (
    <li className="hr-item">
      <button
        type="button"
        className="hr-row backpost-plain backpost-row"
        data-game={live ? undefined : (m.game_id ?? undefined)}
        data-live={live ? (m.match_guid ?? '') : undefined}
        aria-label={recentRowName(m, when, isLost(m))}
        onClick={() => (live ? onLive(str(m.match_guid)) : m.game_id != null ? onGame(Number(m.game_id)) : undefined)}
      >
        <span className="hr-when">{when}</span>
        <span className="hr-res">
          <span className={`hr-mark ${tone}`} title={mark === '–' ? resultWord(m, isLost(m)) : undefined}>
            {mark}
          </span>
          <span className="hr-score">{rowScore(m.own, m.opp, m.score)}</span>
        </span>
        <span className="hr-what">{place ? <span className="hr-place">{place}</span> : null}</span>
      </button>
    </li>
  );
}

/**
 * Recent matches is one element, the compact list of eight rows. The results strip
 * left (it showed the same matches a second time); no session caption either (the Last session card holds the
 * record, and the rows can run into an older session).
 */
export function HomeRecent({rows, error, retrying, onRetry, onGame, onLive, onAll}: HomeRecentProps): ReactElement | null {
  if (rows.length === 0 && !error) {
    return null;
  }
  return (
    <Card className="hm hr" id="home-recent" padding={4} elevation="none">
      <div className="hr-top">
        <h2 className="hm-h">Recent matches</h2>
        {rows.length > 0 ? <Button id="home-all" variant="secondary" size="sm" label="All matches" onClick={onAll} /> : null}
      </div>
      {rows.length === 0 && error ? (
        <div className="hr-err" role="alert" id="home-recent-error">
          <p className="hl-hint">Matches didn't load.</p>
          {onRetry ? (
            <Button id="home-recent-retry" variant="secondary" size="sm" label={retrying ? 'Trying again…' : 'Try again'}
              isDisabled={!!retrying} onClick={onRetry} />
          ) : null}
        </div>
      ) : (
        <ul id="home-recent-list" className="hr-list" style={{'--rows': rows.length} as CSSProperties}>
          {rows.map(row => (
            <Recent
              key={row.m.replay === false ? `live-${row.m.match_guid}` : `g${row.m.game_id}`}
              row={row}
              onGame={onGame}
              onLive={onLive}
            />
          ))}
        </ul>
      )}
    </Card>
  );
}
