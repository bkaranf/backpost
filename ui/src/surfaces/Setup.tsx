// The Setup page: the setup checks, Your account and the Journal row. One surface in
// backpost/static/app/app.html: [data-ui-surface="setup"] inside #page-setup. the app controller (ui/src/shell/controller.ts) keeps the poll, the
// checks run on each visit (no Run checks button) and every bridge call, and hands the surface one props object with
// window.backpostUi.update("setup", props); the surface never calls the bridge and never writes outside its host.
// Every string from data (check texts, player names, the engine's messages) is React text.
// The marks and tones are Home's Setup card's (Home.tsx ToneIcon): a tick when fine, an exclamation mark when the
// player has something to do, a dash when a row is off or not known yet. Every row says its state in a word too.
// Astryx: Card, Button. Hand-set (setup.css): the type sizes of the design scale in px, the judgement colours, the
// row grids and the summary line.
// No restart button (no "watching" word on a page);
// the "Your account" card names the account the engine found (Api.roster `account`, #you-found) once one is set; the
// checks' loading line is the shapes of the check rows (useDelayedBusy).
// No Shortcuts card here. Setup holds only what makes the app work; the shortcuts are a
// preference and live in Settings' Shortcuts card only (Hotkeys.tsx, ids hk-*).
// While config.yaml has no account, the "Your account" card (#you-card) lists the players the
// player may be (Api.roster: the last live match, the last replay) as buttons (#you-list); a click
// saves that one (Api.pick_account) and shows the outcome (#you-msg). No players yet: #you-empty.
// A PC with only the Steam version: the page is the heading and one line (#steam-only), the check's own sentence
// ("Backpost works with the Epic Games version of Rocket League only."); no checks, no cards.
import {useEffect, useRef, useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {CheckItem, ChecksReply, RosterPlayer} from '../bridge';
import {focusMoved} from '../focusKeep';
import {useKeptFocus} from '../keptFocus';
import {useDelayedBusy} from '../loading';
import {Spinner} from '../parts/Spinner';
import {ToneIcon, type Tone} from './Home';
import {entryWarns, entryWords, type JournalCardProps} from './Journal';
import './setup.css';

/** A line the engine or a click left on the page: `ok` false is a failure and takes the danger tone and mark. */
export interface Note {
  ok: boolean;
  text: string;
}

export interface OptionalOffersProps {
  controllerNote?: Note | null;
  onDismiss(): void;
  onSetController(): void;
}

export interface SetupProps {
  /** Null until the first Api.checks reply. */
  checks: ChecksReply | null;
  /** The checks call failed and there is no earlier answer to show. */
  checksFailed: boolean;
  /** A re-run of checks failed while showing earlier results; cleared only when a new run starts. */
  checksStale?: boolean;
  /** The Stats API row's "Turn on": the call in flight (null when none) and its reply. No Undo
   * here; Settings' Help card has the Restore row. */
  statsFix: {busy: 'enable' | null; note: Note | null};
  /** The Backup folder row: its folder window is open or the pick is saved (`busy`), and why a pick was not saved. */
  backupFolder?: {busy: boolean; note: Note | null};
  /** The "Your account" card: first-run pick list or the Change tick list; null hides it when an account is shown. */
  you?: YouProps | null;
  /** The saved account(s); shown with a Change button when the card is not in pick/edit mode. */
  account?: FoundAccount | null;
  /** The Optional card (Controller button); null once a button is set or the offer is dismissed. */
  optional?: OptionalOffersProps | null;
  /** The journal entry state for Setup's short row; absent: no row. */
  journal?: JournalCardProps | null;
  /** Opens the Journal page from Setup's short row. */
  onOpenJournal?(): void;
  /** Opens the Settings page from the Replay source row and the Backup folder row. */
  onOpenSettings?(): void;
  /** Opens the Your account tick list to change saved accounts. */
  onChangeAccount?(): void;
  onStatsFix(): void;
  /** The Backup folder row's "Choose folder…" (it turns backup on too) and "Not now". */
  onChooseBackup?(): void;
  onBackupLater?(): void;
  onRetryChecks?(): void;
}

/** Saved account summary for Setup's Your account card. */
export interface FoundAccount {
  name: string;
  source: string;
  /** True when two or more accounts are saved in config.yaml. */
  many?: boolean;
  /** Optional outcome note left after saving accounts. */
  note?: Note | null;
}

const str = (value: unknown): string => (typeof value === 'string' ? value : '');
const plural = (n: number, one: string, many: string): string => `${n} ${n === 1 ? one : many}`;

// [word, tone] per level of a check
const LEVEL: Record<string, [string, Tone]> = {
  ok: ['OK', 'ok'],
  warning: ['Warning', 'warn'],
  problem: ['Problem', 'problem'],
  off: ['Off', 'off'],
  // Nothing yet and nothing wrong (no replays before the first match): a quiet row
  empty: ['None yet', 'off'],
  checking: ['Checking…', 'off'],
  pending: ['Not run', 'off'],
};

// ---- the summary line over the checks

interface Summary {
  tone: Tone | 'info';
  title: string;
  text: string;
}

/** What the checks add up to. The subline lists only the non-zero counts the title does not already say. */
function summaryOf(checks: ChecksReply | null): Summary | null {
  const items = checks?.items ?? [];
  const count = (level: string): number => items.filter(item => item.level === level).length;
  const problems = checks?.problems ?? 0;
  const warnings = count('warning');
  const oks = count('ok');
  const counts = (skip: number): string =>
    [
      [oks, `${oks} OK`],
      [warnings, plural(warnings, 'warning', 'warnings')],
      [problems, plural(problems, 'problem', 'problems')],
    ]
      .filter((part, k) => part[0] && k !== skip)
      .map(part => part[1])
      .join(', ');
  if (checks?.running) {
    return {tone: 'info', title: 'Checking…', text: `${items.length - count('checking') - count('pending')} of ${items.length} done`};
  }
  if (items.length === 0 || count('pending') === items.length) {
    return null;
  }
  if (problems) {
    return {tone: 'problem', title: `Setup: ${plural(problems, 'problem', 'problems')}`, text: counts(2)};
  }
  if (warnings) {
    return {tone: 'warn', title: `Ready, with ${plural(warnings, 'warning', 'warnings')}`, text: counts(1)};
  }
  return {tone: 'ok', title: 'Ready', text: counts(-1)};
}

// ---- checks

/** The Stats API row's one-click fix, the call in flight, its reply. */
interface StatsFix {
  busy: 'enable' | null;
  note: Note | null;
  onFix(): void;
}

/** The Backup folder row's calls, the one in flight, why a pick was not saved. */
interface BackupFix {
  busy: boolean;
  note: Note | null;
  onChoose?(): void;
  onLater?(): void;
}

/** What the Backup folder row offers, by its fix (app_settings.check_backup_folder): the folder window, with Not now only
 * before the first answer, or Settings, where the switch is. */
function BackupButtons({fix, backup, onOpenSettings}: {fix: string; backup: BackupFix; onOpenSettings?: () => void}): ReactElement | null {
  if (fix === 'open_settings') {
    return onOpenSettings ? (
      <span className="su-btns su-row-btns">
        <button type="button" id="check-backup-settings" className="su-about-tog backpost-plain" onClick={onOpenSettings}>
          Open Settings
        </button>
      </span>
    ) : null;
  }
  return (
    <span className="su-btns su-row-btns su-row-pair">
      <Button
        id="check-backup-choose"
        variant="secondary"
        label="Choose folder…"
        aria-label="Choose folder: Backup folder"
        icon={backup.busy ? <Spinner /> : undefined}
        isDisabled={backup.busy}
        aria-busy={backup.busy}
        onClick={backup.onChoose}
      />
      {fix === 'choose_or_later' ? (
        <button
          type="button"
          id="check-backup-later"
          className="su-about-tog su-opt-dismiss backpost-plain"
          aria-label="Not now: Backup folder"
          disabled={backup.busy}
          onClick={backup.onLater}
        >
          Not now
        </button>
      ) : null}
    </span>
  );
}

function CheckRow({item, fix, backup, onOpenSettings}: {
  item: CheckItem; fix?: StatsFix; backup?: BackupFix; onOpenSettings?: () => void;
}): ReactElement {
  const [word, tone] = LEVEL[item.level] ?? [item.level, 'off' as Tone];
  const text = str(item.text);
  const lines = text.split('\n').filter(Boolean);
  // Only the stats_api row has the button: "Turn on" (was "Turn on for me") on a problem the engine can
  // fix. No Undo here (Settings, Help: Restore)
  const stats = item.name === 'stats_api' && fix ? fix : null;
  const showFix = !!stats && item.fix === 'stats_api' && item.level === 'problem';
  const showReplaySettings = item.name === 'replay_source' && (item.level === 'off' || item.level === 'problem') && !!onOpenSettings;
  const busy = stats?.busy ?? null;
  const folder = item.name === 'backup_folder' && backup ? backup : null;
  return (
    <li className={`su-row hm-${tone}`} data-tone={tone} data-check={item.name} title={str(item.title) || undefined}>
      {item.level === 'checking' ? <Spinner /> : <ToneIcon tone={tone} />}
      <span className="su-name">{str(item.label) || str(item.name)}</span>
      <span className="su-word">{word}</span>
      {lines.map((line, n) => (
        <span className="su-detail" key={n}>
          {line}
        </span>
      ))}
      {stats && showFix ? (
        <span className="su-btns su-row-btns">
          <Button
            id="stats-fix"
            variant="primary"
            label={busy === 'enable' ? 'Turning on…' : 'Turn on'}
            icon={busy === 'enable' ? <Spinner /> : undefined}
            isDisabled={busy !== null}
            aria-busy={busy === 'enable'}
            onClick={stats.onFix}
          />
        </span>
      ) : null}
      {showReplaySettings ? (
        <span className="su-btns su-row-btns">
          <button type="button" id="replay-source-open" className="su-about-tog backpost-plain" onClick={onOpenSettings}>
            Open Settings
          </button>
        </span>
      ) : null}
      {folder && item.fix ? <BackupButtons fix={item.fix} backup={folder} onOpenSettings={onOpenSettings} /> : null}
      {stats?.note?.text && busy === null ? <NoteLine id="stats-fix-msg" note={stats.note} /> : null}
      {folder?.note?.text && !folder.busy ? <NoteLine id="check-backup-msg" note={folder.note} /> : null}
    </li>
  );
}

function NoteLine({id, note}: {id: string; note: Note}): ReactElement {
  const tone: Tone = note.ok ? 'ok' : 'problem';
  return (
    <p id={id} className={`su-note hm-${note.ok ? 'plain' : 'problem'}`} data-tone={tone} role={note.ok ? 'status' : 'alert'}>
      {note.ok ? null : <ToneIcon tone="problem" />}
      <span>{note.text}</span>
    </p>
  );
}

// ---- Your account (a first start has no account; the player picks one of the last match's players)

export interface YouProps {
  /** The players of Api.roster's answer (the card draws only once that answer is in). */
  players: RosterPlayer[];
  /** Currently saved account ids when editing the tick list. */
  savedIds?: string[];
  /** True when showing the multi-account Change tick list instead of the first-run buttons. */
  editing?: boolean;
  /** The id whose pick_account call is in flight, or "__save__" while set_accounts runs, else null. */
  busy: string | null;
  /** The pick's outcome: ok after a save (the done state), else the refusal. */
  note: Note | null;
  /** The roster call failed and there is no earlier answer to show. */
  failed?: boolean;
  /** Engine sentence when roster answered ok: false. */
  error?: string;
  /** True while a retry of Api.roster is in flight. */
  loading?: boolean;
  onPick(id: string): void;
  onSaveAccounts?(ids: string[]): void;
  onCancelEdit?(): void;
  onRetry?(): void;
}

// No setting named here. The Live match stats switch left Settings (the engine keeps
// live stats on), and the engine finds the account from a match by itself (Api.roster).
const YOU_EMPTY = 'Play a match and come back. Your name shows once live match stats are on or a replay is saved.';
const YOU_FAILED = "Your account didn't load.";

/** "<name> (Epic)"; a name alone when the platform is not known. */
const pickLabel = (p: RosterPlayer): string => {
  const platform = str(p.platform);
  return `${str(p.name) || str(p.id)}${platform ? ` (${platform})` : ''}`;
};

/** Formats roster source tags for the tick list ("Saved now" -> "saved now", "Signed in to Epic" -> "signed in to Epic"). */
const sourceTag = (raw: string): string => {
  const s = raw.trim();
  if (!s) return '';
  return s[0]!.toLowerCase() + s.slice(1);
};

function YouCard({you, onRetry}: {you: YouProps; onRetry?: () => void}): ReactElement {
  const players = you.players;
  const editing = you.editing === true;
  const done = !editing && you.note?.ok === true;
  const shapes = useDelayedBusy(you.loading === true);
  const failedText = (str(you.error).replace(/\s*Try again\.?\s*$/i, '').trim()) || YOU_FAILED;
  const savedKey = (you.savedIds ?? []).map(id => id.toLowerCase()).join('|');
  const [checked, setChecked] = useState<string[]>(() => [...(you.savedIds ?? [])]);
  useEffect(() => {
    if (editing) {
      setChecked([...(you.savedIds ?? [])]);
    }
  }, [editing, savedKey]);
  const saving = you.busy !== null;
  const isChecked = (id: string): boolean => checked.some(c => c.toLowerCase() === id.toLowerCase());
  const toggle = (id: string): void => {
    setChecked(prev => {
      const has = prev.some(c => c.toLowerCase() === id.toLowerCase());
      if (has) return prev.filter(c => c.toLowerCase() !== id.toLowerCase());
      return [...prev, id];
    });
  };
  return (
    <Card className="su-card" id="you-card" padding={5} elevation="none">
      <h2 className="su-h" tabIndex={-1}>Your account</h2>
      {you.loading ? (
        <div id="you-wait" className="su-sk" data-state="loading" role="status" aria-busy="true"
          aria-label="Loading your account">
          {shapes ? <span className="backpost-skeleton su-sk-line" aria-hidden="true" /> : null}
        </div>
      ) : you.failed ? (
        <div className="su-err" role="alert">
          <p className="su-wait" id="you-wait" data-state="failed">
            {failedText}
          </p>
          {you.onRetry ? (
            <Button id="you-retry" variant="secondary" label="Try again" onClick={() => (onRetry ?? you.onRetry)?.()} />
          ) : null}
        </div>
      ) : editing ? (
        <>
          <p className="su-detail" id="you-edit-hint">
            Backpost saves matches for each account you tick. Saved matches stay.
          </p>
          {players.length === 0 ? (
            <p className="su-detail" id="you-empty">{YOU_EMPTY}</p>
          ) : (
            <ul id="you-check-list" className="su-checks">
              {players.map((p, i) => {
                const on = isChecked(p.id);
                const src = sourceTag(str(p.source));
                return (
                  <li key={`${i}-${p.id}`}>
                    <label className="su-check-row">
                      <input
                        type="checkbox"
                        className="su-checkbox"
                        checked={on}
                        disabled={saving}
                        data-account-id={p.id}
                        onChange={() => toggle(p.id)}
                      />
                      <span className="su-check-name">{str(p.name) || str(p.id)}</span>
                      {src ? <span className="su-check-src">{src}</span> : null}
                    </label>
                  </li>
                );
              })}
            </ul>
          )}
          <div className="su-btns">
            <Button
              id="you-save"
              variant="secondary"
              label={saving ? 'Saving…' : 'Save'}
              icon={saving ? <Spinner /> : undefined}
              isDisabled={saving || checked.length === 0}
              aria-busy={saving}
              onClick={() => you.onSaveAccounts?.(checked)}
            />
            <Button
              id="you-cancel"
              variant="secondary"
              label="Cancel"
              isDisabled={saving}
              onClick={you.onCancelEdit}
            />
          </div>
        </>
      ) : done ? null : players.length === 0 ? (
        <p className="su-detail" id="you-empty">
          {YOU_EMPTY}
        </p>
      ) : (
        <>
          <p className="su-detail" id="you-hint">
            Which player are you? Pick yourself from your latest match.
          </p>
          <ul id="you-list" className="su-you">
            {players.map((p, i) => (
              <li key={`${i}-${p.id}`}>
                <Button
                  variant="secondary"
                  label={you.busy === p.id ? 'Saving…' : pickLabel(p)}
                  icon={you.busy === p.id ? <Spinner /> : undefined}
                  isDisabled={you.busy !== null}
                  aria-busy={you.busy === p.id}
                  data-player={i}
                  onClick={() => you.onPick(p.id)}
                />
              </li>
            ))}
          </ul>
        </>
      )}
      {you.note?.text ? <NoteLine id="you-msg" note={you.note} /> : null}
    </Card>
  );
}

/** One or more accounts are saved: the card names them and offers Change. */
function FoundCard({account, onChange}: {account: FoundAccount; onChange?: () => void}): ReactElement {
  const detail = account.many
    ? 'Matches are saved for these accounts.'
    : (account.source || 'Matches are saved for this account.');
  return (
    <Card className="su-card" id="you-card" padding={5} elevation="none">
      <h2 className="su-h" tabIndex={-1}>Your account</h2>
      <div id="you-found" className="su-acct hm-ok" data-tone="ok">
        <ToneIcon tone="ok" />
        <span className="su-acct-text">
          <span className="su-name" id="you-name">
            {account.name}
          </span>
          <span className="su-detail" id="you-source">
            {detail}
          </span>
        </span>
        {onChange ? (
          <Button id="you-change" variant="secondary" label="Change" aria-label="Change your account" onClick={onChange} />
        ) : null}
      </div>
      {account.note?.text ? <NoteLine id="you-msg" note={account.note} /> : null}
    </Card>
  );
}

/** The Optional card: the controller button, until one is set or "Not now". */
function OptionalCard({optional}: {optional: OptionalOffersProps}): ReactElement {
  return (
    <Card className="su-card" id="optional-card" padding={5} elevation="none">
      <h2 className="su-h" tabIndex={-1}>Optional</h2>
      <ul className="su-opt-rows">
        <li className="su-opt-row" data-offer="controller">
          <div className="su-opt-text">
            <span className="su-name">Controller button</span>
            <span className="su-detail">Opens the report without the keyboard.</span>
          </div>
          <div className="su-opt-acts">
            <button
              type="button"
              id="opt-controller-dismiss"
              className="su-about-tog su-opt-dismiss backpost-plain"
              aria-label="Not now: Controller button"
              onClick={optional.onDismiss}
            >
              Not now
            </button>
            <Button id="opt-controller-set" variant="secondary" label="Set" aria-label="Set the controller button"
              onClick={optional.onSetController} />
          </div>
          {optional.controllerNote?.text ? <NoteLine id="opt-controller-msg" note={optional.controllerNote} /> : null}
        </li>
      </ul>
    </Card>
  );
}

// ---- The checks on their way: the shapes of the check rows

/** Five rows (one per check the engine runs): the mark, the name, the word, a line under them. */
function ChecksShapes({shown}: {shown: boolean}): ReactElement {
  return (
    <div id="checks-wait" data-state="loading" role="status" aria-busy="true" aria-label="Loading the checks">
      {shown ? (
        <ul className="su-rows" aria-hidden="true">
          {[0, 1, 2, 3, 4].map(n => (
            <li className="su-row" key={n}>
              <span className="backpost-skeleton su-sk-ico" />
              <span className="backpost-skeleton su-sk-name" />
              <span className="backpost-skeleton su-sk-word" />
              <span className="backpost-skeleton su-sk-detail" />
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

/** Setup's short Journal row: the state (mark + engine words, the yellow rule) and Open Journal. */
function JournalRowCard(props: {journal: JournalCardProps; onOpenJournal?: () => void}): ReactElement {
  const {journal, onOpenJournal} = props;
  const busy = journal.status === 'loading';
  const shapes = useDelayedBusy(busy);
  const entry = journal.entry;
  const complete = entry?.state === 'recorded';
  const tone = !entry ? null : complete ? 'ok' : entryWarns(entry, journal.reminders !== false) ? 'warn' : 'off';
  const failed = journal.status === 'failed' || (!busy && (!entry || !tone));
  const retried = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    if (!retried.current || busy) return;
    retried.current = false;
    if (focusMoved(document)) return;
    if (failed) document.getElementById('journal-row-retry')?.focus();
    else (document.getElementById('journal-open')
      ?? document.querySelector<HTMLElement>('#journal-row h2'))?.focus();
  }, [busy, failed, retryTick]);
  const handleRetry = (): void => {
    if (busy) return;
    retried.current = true;
    setRetryTick(t => t + 1);
    journal.onRetry?.();
  };
  return (
    <Card className="su-card" id="journal-row" padding={5} elevation="none">
      <h2 className="su-h" tabIndex={-1}>Journal</h2>
      {busy ? (
        <div id="journal-row-wait" className="su-sk" data-state="loading" role="status" aria-busy="true"
          aria-label="Loading the journal">
          {shapes ? <span className="backpost-skeleton su-sk-line" aria-hidden="true" /> : null}
        </div>
      ) : failed || !entry || !tone ? (
        <div className="su-err" role="alert">
          <p className="su-wait" id="journal-row-wait" data-state="failed">
            {"The journal didn't load."}
          </p>
          {journal.onRetry ? (
            <Button id="journal-row-retry" variant="secondary" label="Try again" onClick={handleRetry} />
          ) : null}
        </div>
      ) : (
        <div className="su-jr-row">
          <span id="journal-row-state" className={`su-jr-state su-jr-${tone}`} data-tone={tone}
            data-state={entry.state}>
            {tone === 'ok' ? <ToneIcon tone="ok" /> : tone === 'warn' ? <ToneIcon tone="warn" /> : null}
            <span className="su-jr-word">{entryWords(entry)}</span>
          </span>
          <button type="button" id="journal-open" className="su-about-tog backpost-plain" onClick={onOpenJournal}>
            Open Journal
          </button>
        </div>
      )}
    </Card>
  );
}

/** Where the focus goes when one of these buttons takes itself off the page: to what took its place. */
const NEXT_FOCUS: Record<string, readonly string[]> = {
  'you-change': ['#you-check-list input', '#you-card h2'],
  'you-save': ['#you-change', '#you-card h2'],
  'you-cancel': ['#you-change', '#you-card h2'],
  'opt-controller-dismiss': ['.su-h1'],
  // The checks run again after both: the rows are out of buttons until the new result
  'check-backup-choose': ['#checks-card h2'],
  'check-backup-later': ['#check-backup-choose', '#checks-card h2'],
};

// ---- the page

export function Setup(props: SetupProps): ReactElement {
  const {checks} = props;
  const summary = summaryOf(checks);
  const items = checks?.items ?? [];
  // The shapes after 200 ms of waiting for the checks, then 400 ms at least
  const checksLoading = checks === null && !props.checksFailed;
  const checksShapes = useDelayedBusy(checksLoading);
  const checksBusy = checksShapes || checksLoading;
  const checksRetried = useRef(false);
  const [checksRetryTick, setChecksRetryTick] = useState(0);
  useEffect(() => {
    if (!checksRetried.current || checksBusy) return;
    checksRetried.current = false;
    if (focusMoved(document)) return;
    if (checks === null) document.getElementById('checks-retry')?.focus();
    else (document.querySelector<HTMLElement>('#checks-card button')
      ?? document.querySelector<HTMLElement>('#checks-card h2'))?.focus();
  }, [checksBusy, checks, checksRetryTick]);
  const handleRetryChecks = (): void => {
    checksRetried.current = true;
    setChecksRetryTick(t => t + 1);
    props.onRetryChecks?.();
  };
  const youBusy = props.you?.loading === true;
  const youRetried = useRef(false);
  const [youRetryTick, setYouRetryTick] = useState(0);
  useEffect(() => {
    if (!youRetried.current || youBusy) return;
    youRetried.current = false;
    if (focusMoved(document)) return;
    if (props.you?.failed) document.getElementById('you-retry')?.focus();
    else (document.querySelector<HTMLElement>('#you-card button')
      ?? document.querySelector<HTMLElement>('#you-card h2')
      ?? document.querySelector<HTMLElement>('.su-h1'))?.focus();
  }, [youBusy, props.you, props.account, youRetryTick]);
  const handleRetryYou = (): void => {
    youRetried.current = true;
    setYouRetryTick(t => t + 1);
    props.you?.onRetry?.();
  };
  const keptFocus = useKeptFocus((props.you?.busy ?? null) !== null || props.backupFolder?.busy === true,
    el => NEXT_FOCUS[el.id] ?? null);
  // A PC with only the Steam version gets one state: the engine's one rl_install row, its sentence alone
  const steamOnly = items.find(item => item.name === 'rl_install' && item.level === 'problem');
  if (steamOnly) {
    return (
      <div className="su">
        <div className="su-head">
          <h1 className="su-h1">Setup</h1>
        </div>
        <div id="setup-summary">
          <div id="steam-only" className="su-sum hm-problem" data-tone="problem" role="alert">
            <ToneIcon tone="problem" />
            <span className="su-sum-title">{str(steamOnly.text)}</span>
          </div>
        </div>
      </div>
    );
  }
  // No Run checks button; the checks run on each visit to Setup and after each fix
  return (
    <div className="su" {...keptFocus}>
      <div className="su-head">
        <h1 className="su-h1" tabIndex={-1}>Setup</h1>
      </div>

      {/* The summary line and the checks take the full width; from 1200 px Your account and the Journal row
          share one row at equal heights (setup.css), under it they stack in the DOM order */}
      <div className="su-cols">
        <div className="su-col">
          <div id="setup-summary" aria-live="polite">
            {summary ? (
              <div className={`su-sum hm-${summary.tone}`} data-tone={summary.tone} role={summary.tone === 'problem' ? 'alert' : 'status'}>
                {summary.tone === 'info' ? <Spinner /> : <ToneIcon tone={summary.tone} />}
                <span className="su-sum-title">{summary.title}</span>
                {summary.text ? <span className="su-sum-text">{summary.text}</span> : null}
              </div>
            ) : null}
          </div>

          <Card className="su-card" id="checks-card" padding={5} elevation="none">
            <h2 className="su-h" tabIndex={-1}>Checks</h2>
            {checksShapes || checksLoading ? (
              <ChecksShapes shown={checksShapes} />
            ) : checks === null ? (
              <div className="su-err" role="alert">
                <p className="su-wait" id="checks-wait" data-state="failed">
                  {"Checks didn't load."}
                </p>
                {props.onRetryChecks ? (
                  <Button id="checks-retry" variant="secondary" label="Try again" onClick={handleRetryChecks} />
                ) : null}
              </div>
            ) : (
              <>
                {props.checksStale ? (
                  <div className="su-err" role="alert" data-state="stale">
                    <p className="su-wait" id="checks-stale">
                      Checks did not run again. Showing the last results.
                    </p>
                    {props.onRetryChecks ? (
                      <Button id="checks-retry" variant="secondary" label="Try again" onClick={handleRetryChecks} />
                    ) : null}
                  </div>
                ) : null}
                <ul id="check-list" className="su-rows">
                  {items.map((item, i) => (
                    <CheckRow item={item} fix={{...props.statsFix, onFix: props.onStatsFix}} onOpenSettings={props.onOpenSettings}
                      backup={{busy: false, note: null, ...props.backupFolder, onChoose: props.onChooseBackup, onLater: props.onBackupLater}}
                      key={`${i}-${item.name ?? item.label}`} />
                  ))}
                </ul>
              </>
            )}
            <p id="su-replay-tip" className="su-detail">
              Save your replays in Rocket League, or turn on replay download in Settings.
            </p>
          </Card>
        </div>

        <div className="su-col su-pair">
        {props.you ? <YouCard you={props.you} onRetry={handleRetryYou} />
          : props.account ? <FoundCard account={props.account} onChange={props.onChangeAccount} /> : null}
        {props.journal ? (
          <JournalRowCard journal={props.journal} onOpenJournal={props.onOpenJournal} />
        ) : null}
        </div>
        {props.optional ? (
          <div className="su-col">
            <OptionalCard optional={props.optional} />
          </div>
        ) : null}
      </div>
    </div>
  );
}
