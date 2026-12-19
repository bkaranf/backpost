// The Settings page: the preferences of the app, saved one at a time. One surface in
// backpost/static/app/app.html: [data-ui-surface="settings"] inside #page-settings. The app controller
// (ui/src/shell/controller.ts) keeps the state and every bridge call and hands the surface one props object with
// window.backpostUi.update("settings", props); the surface never calls the bridge and never writes outside its host. Every
// string from data (paths, the engine's messages, the version) is React text.
// Two columns from 1200 px, one below: left Replay download, Overlay, then
// Shortcuts (half the page, no wide card); right App, then Help. Under 1200 px the DOM order: Replay download,
// Overlay, Shortcuts, App, Help. Help holds the Restore row (Setup's old Undo) while the checks say a restore is
// possible.
// The two columns always end level; the last card of the shorter column stretches and
// its blocks share the extra height (settings.css). No Live match stats, opacity, Rank medians, Advanced
// tab or restart bar: the engine restarts by itself after a save, finds the account and the replay folder by
// itself, and the settings as text open in the player's own editor (Help, "Open").
// A switch or a button choice saves on the click and shows the sent value at once; its disabled look comes only after
// SAVE_LOOK_MS of saving; a failed save puts it back and says why under its row. A text field shows
// a Save button once it differs from what is saved. Every change says "Saving", then "Saved", or why it failed, on
// its own row.
// Astryx: Card, Button. Hand-set (settings.css): the switch, the button choice, the text fields, the rows.
// The ids are the old page's where the control is the same (overlay-card, hotkeys-card, app-card, f-<key>, data-root,
// change-root, root-msg, startup, startup-note, copy-diagnostics, diagnostics-note, diagnostics-msg, config-note,
// settings-error-bar, settings-error, settings-error-fix, settings-wait, err-<key>, saved-<key>).
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type FocusEvent,
  type KeyboardEvent,
  type PointerEvent,
  type ReactElement,
  type ReactNode,
} from 'react';
import {flushSync} from 'react-dom';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {
  replayDownloadOf,
  type BindingSlot,
  type DiskState,
  type LobbyRecords,
  type ReplayDownloadState,
  type ReplaysDetail,
  type SettingsForm,
  type SettingsReply,
  type StartupReply,
} from '../bridge';
import {useDelayedBusy} from '../loading';
import {
  PREVIEW_SPECS,
  SettingPreviewPanel,
  isPreviewKey,
  useReducedMotion,
  type PreviewCut,
  type PreviewKey,
} from '../parts/SettingPreview';
import {Spinner} from '../parts/Spinner';
import {ToneIcon} from './Home';
import {Hotkeys, type CaptureState, type HotkeyAction, type HotkeysEdit} from './Hotkeys';
import type {Note} from './Setup';
import {APP_NAME, DOWNLOAD} from '../shell/words';
import './settings.css';

/** One change on its way: `value` is what was sent, `text` why it failed, `n` counts the changes of this window. */
export interface SaveState {
  state: 'saving' | 'saved' | 'failed';
  text: string;
  value?: unknown;
  n: number;
}

export interface SettingsProps {
  /** Null until the first Api.settings reply. */
  settings: SettingsReply | null;
  /** The settings call failed and there is no earlier answer to show. */
  failed: boolean;
  /** By form key, plus "startup". */
  saves: Record<string, SaveState | undefined>;
  /** Api.status `disk`: the drive with the least room. */
  disk: DiskState | null;
  /** Api.data_folder's path; null until read. */
  dataFolder: string | null;
  /** The outcome of Change ("Now using this data folder", "Saved. It applies when you close Rocket League.", "That
   * folder has no Backpost data."). The folder applies by itself, with no restart button. */
  rootNote: Note | null;
  /** Api.startup; null until read. */
  startup: StartupReply | null;
  /** The Shortcuts card's pending changes, refusals, Apply in flight and its outcome (controller.ts HK). */
  hotkeys: HotkeysEdit;
  /** Help's Restore row. `shown` while the checks say a restore is possible (and while its call
   * runs or its outcome shows); `busy` while Api.stats_api_undo runs; `note` its answer. */
  restore: {shown: boolean; busy: boolean; note: Note | null};
  /** Mouse or controller button capture state for Shortcuts. */
  capture?: CaptureState | null;
  /** A Copy diagnostics call in flight, then its reply as a note line. */
  diagnostics: {busy: boolean; note: Note | null};
  /** A Check for updates call in flight, then its reply as a note line. */
  updates?: {busy: boolean; note: Note | null};
  /** A recorded chord or mouse button for an action's key slot: pending until Apply. */
  onHotkey(action: HotkeyAction, chord: string): void;
  /** Clear (null) or Reset (the default) of one slot: pending until Apply. */
  onHotkeySet(slot: BindingSlot, value: string | null): void;
  /** "Reset all to defaults": every slot off its default becomes pending; nothing is sent. */
  onHotkeysReset(): void;
  /** Apply: the pending slots in one Api.apply_bindings call. */
  onHotkeysApply(): void;
  /** Help's Restore (Api.stats_api_undo). */
  onRestore(): void;
  onCapture?(action: HotkeyAction, slot: 'mouse' | 'pad'): void;
  onCaptureCancel?(): void;
  onSave(key: string, value: unknown): void;
  onStartup(on: boolean): void;
  onChangeRoot(): void;
  onRetry(): void;
  onCopyDiagnostics(): void;
  /** Help's "Report a bug" (Api.open_issues). */
  onOpenIssues?(): void;
  /** Help's "Support Backpost" link (Api.open_support); drawn only while the engine says a support address exists. */
  onOpenSupport?(): void;
  /** Help's "Open logs folder" (Api.open_folder('logs')). */
  onOpenLogs?(): void;
  /** Help's "Check for updates" (Api.check_updates). */
  onCheckUpdates?(): void;
  /** The settings file did not open: the note and where it goes (`bar`: under the error bar's Fix
   * settings; `help`: under Help's Settings as text). Null when the last open worked or none was asked. */
  fileNote: {from: 'bar' | 'help'; note: Note} | null;
  /** Help's "Open" and the error bar's "Fix settings": config.yaml in the player's editor
   * (Api.open_settings_file); `from` names the control that was pressed. */
  onOpenSettingsFile(from: 'bar' | 'help'): void;
  /** Null until the first Api.replays_status reply. */
  replays?: ReplaysDetail | null;
  replaysFailed?: boolean;
  /** The device-code sign-in: `busy` from the click until it ends, `code` while Epic's page waits for it. */
  signIn?: {busy: boolean; code: string | null};
  /** The sign-in's or sign-out's outcome. */
  epicNote?: Note | null;
  /** The browser sign-in. `open` while the steps show; `text` the code field; `busy` while Done runs; `filled`
   * when the field came from the clipboard; `fallback` after Epic refused the browser way (the other way leads). */
  browser?: {open: boolean; text: string; busy: boolean; filled: boolean; fallback: boolean};
  /** Download now: the last download in words ("Last download 18:42: 3 replays"; empty before the first), a download
   * in flight, the outcome. */
  fetch?: {last: string; busy: boolean; note: Note | null};
  onSignIn?(): void;
  onSignOut?(): void;
  onOpenPage?(): void;
  onCancel?(): void;
  /** The device-code sign-in ("Other way to sign in"). */
  onSignInOther?(): void;
  onBrowserOpen?(): void;
  onCodeText?(text: string): void;
  onCodeDone?(): void;
  onBrowserCancel?(): void;
  onFetch?(): void;
  /** The not-affiliated line's "Third-party notices" (Api.open_notices). */
  onOpenNotices(): void;
  /** Retry Api.replays_status after Replay download failed to load. */
  onRetryReplays?(): void;
  /** Per-row failure notes for Help open actions (support, issues, logs, notices). */
  helpNotes?: Partial<Record<'support' | 'issues' | 'logs' | 'notices', Note>>;
}

const str = (value: unknown): string => (typeof value === 'string' ? value : '');

/** A switch or a button choice whose save runs this long takes the disabled look (states.css). */
export const SAVE_LOOK_MS = 300;

/** The save of a switch or a choice. `saving` from the click on; `locked` (the disabled look) only
 * once the save has run for SAVE_LOOK_MS, so a quick save never dims the control. */
function useSaveLook(save: SaveState | undefined): {saving: boolean; locked: boolean} {
  const saving = save?.state === 'saving';
  const slow = useDelayedBusy(saving, SAVE_LOOK_MS, 0);
  return {saving, locked: saving && slow};
}

// ---- the state of one change

/** "Saving" or "Saved" (or the engine's after-match sentence), on the name's line: neither the hint nor the control
 * moves. */
function SaveMark({k, save}: {k: string; save: SaveState | undefined}): ReactElement | null {
  if (!save || save.state === 'failed') {
    return null;
  }
  const saving = save.state === 'saving';
  return (
    <span id={`saved-${k}`} className={`st-mark hm-${saving ? 'off' : 'ok'}`} data-state={save.state} role="status">
      {saving ? <Spinner /> : <ToneIcon tone="ok" />}
      <span>{saving ? 'Saving…' : save.text || 'Saved'}</span>
    </span>
  );
}

/** Why a change was not saved, under its row: a mark, the word and the engine's sentence, which names the fix. */
function SaveError({k, save, hidden}: {k: string; save: SaveState | undefined; hidden?: boolean}): ReactElement | null {
  if (!save || save.state !== 'failed' || hidden) {
    return null;
  }
  return (
    <p id={`err-${k}`} className="st-err hm-problem" data-tone="problem" role="alert">
      <ToneIcon tone="problem" />
      <span>Not saved. {save.text}</span>
    </p>
  );
}

function NoteLine({id, note}: {id: string; note: Note}): ReactElement {
  return (
    <p id={id} className={`st-note hm-${note.ok ? 'plain' : 'problem bad'}`} data-tone={note.ok ? 'ok' : 'problem'} role={note.ok ? 'status' : 'alert'}>
      {note.ok ? null : <ToneIcon tone="problem" />}
      <span>{note.text}</span>
    </p>
  );
}

// ---- rows

interface PreviewBind {
  activeKey: PreviewKey | null;
  onRowEnter(key: PreviewKey, event: PointerEvent<HTMLDivElement>): void;
  onRowLeave(key: PreviewKey, event: PointerEvent<HTMLDivElement>): void;
  onRowFocus(key: PreviewKey): void;
  onRowBlur(key: PreviewKey, event: FocusEvent<HTMLDivElement>): void;
}

interface RowProps {
  k: string;
  label: string;
  hint?: ReactNode;
  /** The hint's id when it is not hint-<k> (an id the old page had). */
  hintId?: string;
  /** Extra class on the hint span (e.g. warning ink). */
  hintClass?: string;
  /** Role on the hint span (e.g. "status" for an account warning). */
  hintRole?: string;
  /** The id of the control the label names; without it the label is plain text. */
  htmlFor?: string;
  /** The name's id when it is not lbl-<k>. */
  labelId?: string;
  save?: SaveState | undefined;
  /** Under the row, across both columns: a note line. */
  after?: ReactNode;
  preview?: PreviewBind;
  children: ReactNode;
}

/** A setting on one line: its name and what it does on the left, the control on the right. */
function Row({
  k, label, hint, hintId, hintClass, hintRole, htmlFor, labelId, save, after, preview, children,
}: RowProps): ReactElement {
  const pvKey = preview && isPreviewKey(k) ? k : null;
  const active = pvKey !== null && preview?.activeKey === pvKey;
  const cls = pvKey ? (active ? 'st-row has-pv is-pv-active' : 'st-row has-pv') : 'st-row';
  return (
    <div
      className={cls}
      data-key={k}
      data-save={save?.state ?? 'idle'}
      onPointerEnter={pvKey ? event => preview!.onRowEnter(pvKey, event) : undefined}
      onPointerLeave={pvKey ? event => preview!.onRowLeave(pvKey, event) : undefined}
      onFocusCapture={pvKey ? () => preview!.onRowFocus(pvKey) : undefined}
      onBlurCapture={pvKey ? event => preview!.onRowBlur(pvKey, event) : undefined}
    >
      <div className="st-text">
        {/* the state of a change sits on the name's line, so neither the hint nor the control moves */}
        <span className="st-top">
          {htmlFor ? (
            <label className="st-name" id={labelId ?? `lbl-${k}`} htmlFor={htmlFor}>
              {label}
            </label>
          ) : (
            <span className="st-name" id={labelId ?? `lbl-${k}`}>
              {label}
            </span>
          )}
          <SaveMark k={k} save={save} />
        </span>
        {hint ? (
          <span className={hintClass ? `st-hint ${hintClass}` : 'st-hint'} id={hintId ?? `hint-${k}`} role={hintRole}>
            {hint}
          </span>
        ) : null}
      </div>
      <div className="st-ctl">{children}</div>
      <SaveError k={k} save={save} />
      {after}
    </div>
  );
}

interface SwitchProps {
  id: string;
  /** The saved value. */
  on: boolean;
  /** Off for a reason of the page (the overlay off, not installed); a save in flight is not one. */
  off?: boolean;
  save: SaveState | undefined;
  describedBy?: string;
  onChange(on: boolean): void;
}

/** A switch: shows the sent value from the click on; a click while the save runs changes nothing. */
function Switch({id, on, off, save, describedBy, onChange}: SwitchProps): ReactElement {
  const {saving, locked} = useSaveLook(save);
  return (
    <input
      type="checkbox"
      role="switch"
      id={id}
      className="st-switch"
      checked={saving ? save?.value === true : on}
      disabled={off === true || locked}
      aria-describedby={describedBy}
      onChange={event => {
        if (!saving) {
          onChange(event.currentTarget.checked);
        }
      }}
    />
  );
}

interface SwitchRowProps {
  k: string;
  label: string;
  hint?: ReactNode;
  on: boolean;
  disabled?: boolean;
  save: SaveState | undefined;
  preview?: PreviewBind;
  onSave(key: string, value: unknown): void;
}

function SwitchRow({k, label, hint, on, disabled, save, preview, onSave}: SwitchRowProps): ReactElement {
  return (
    <Row k={k} label={label} hint={hint} htmlFor={`f-${k}`} save={save} preview={preview}>
      <Switch id={`f-${k}`} on={on} off={disabled} save={save} describedBy={hint ? `hint-${k}` : undefined} onChange={value => onSave(k, value)} />
    </Row>
  );
}

const LOBBY_RECORDS_OPTIONS: readonly [LobbyRecords, string][] = [
  ['all_time', 'All time'],
  ['session', 'Session only'],
  ['hidden', 'Not displayed'],
];

interface RadioGroupRowProps<T extends string> {
  k: string;
  label: string;
  hint?: ReactNode;
  value: T;
  options: readonly [T, string][];
  disabled?: boolean;
  save: SaveState | undefined;
  preview?: PreviewBind;
  onSave(key: string, value: T): void;
}

/** A radio group choice on one row: arrow keys move the choice (roving tabindex), saves on change like a switch. */
function RadioGroupRow<T extends string>({
  k, label, hint, value, options, disabled, save, preview, onSave,
}: RadioGroupRowProps<T>): ReactElement {
  const {saving, locked} = useSaveLook(save);
  const shown = (saving && typeof save?.value === 'string' && options.some(([v]) => v === save.value)
    ? save.value
    : value) as T;
  const isDisabled = disabled === true || locked;
  const pick = (next: T): void => {
    if (!saving && !isDisabled && next !== shown) {
      onSave(k, next);
    }
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (isDisabled) return;
    const radios = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="radio"]')];
    const at = radios.indexOf(document.activeElement as HTMLButtonElement);
    const next = {
      ArrowRight: at + 1, ArrowDown: at + 1, ArrowLeft: at - 1, ArrowUp: at - 1, Home: 0, End: radios.length - 1,
    }[event.key];
    if (at < 0 || next === undefined) return;
    event.preventDefault();
    const index = (next + radios.length) % radios.length;
    const option = options[index];
    if (option) {
      pick(option[0]);
      radios[index]?.focus();
    }
  };
  return (
    <Row k={k} label={label} hint={hint} save={save} preview={preview}>
      <div
        id={`f-${k}`}
        className="st-seg"
        role="radiogroup"
        aria-labelledby={`lbl-${k}`}
        aria-describedby={hint ? `hint-${k}` : undefined}
        aria-disabled={isDisabled || undefined}
        onKeyDown={onKeyDown}
      >
        {options.map(([optValue, optLabel]) => {
          const checked = optValue === shown;
          return (
            <button
              key={optValue}
              type="button"
              role="radio"
              className="backpost-plain backpost-row"
              data-value={optValue}
              aria-checked={checked}
              disabled={isDisabled}
              tabIndex={isDisabled ? -1 : checked ? 0 : -1}
              onClick={() => pick(optValue)}
            >
              {optLabel}
            </button>
          );
        })}
      </div>
    </Row>
  );
}

interface FieldProps {
  k: string;
  label: string;
  hint?: ReactNode;
  /** What is saved now, as the field shows it. */
  saved: string;
  placeholder?: string;
  save: SaveState | undefined;
  /** The typed text as the value the engine takes. */
  parse(text: string): unknown;
  onSave(key: string, value: unknown): void;
}

/** A text field: what is typed stays a draft until Save (or Enter), and stays in the box when the save fails. */
function Field({k, label, hint, saved, placeholder, save, parse, onSave}: FieldProps): ReactElement {
  const id = `f-${k}`;
  const [draft, setDraft] = useState<string | null>(null);
  const [edited, setEdited] = useState(0);
  const savedAt = save?.state === 'saved' ? save.n : 0;
  useEffect(() => {
    if (savedAt) {
      setDraft(null);
    }
  }, [savedAt]);
  const value = draft ?? saved;
  const saving = save?.state === 'saving';
  const dirty = draft !== null && draft !== saved;
  const failed = save?.state === 'failed' && edited !== save.n;
  const commit = (): void => {
    if (dirty && !saving) {
      onSave(k, parse(value));
    }
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commit();
    }
  };
  const describedBy = [failed ? `err-${k}` : '', hint ? `hint-${k}` : ''].filter(Boolean).join(' ') || undefined;
  return (
    <>
      <span className="st-top">
        <label className="st-name" htmlFor={id}>
          {label}
        </label>
        {dirty || saving ? null : <SaveMark k={k} save={save} />}
      </span>
      {hint ? (
        <span className="st-hint" id={`hint-${k}`}>
          {hint}
        </span>
      ) : null}
      <div className="st-entry">
        <input
          id={id}
          className="st-input"
          type="text"
          spellCheck={false}
          autoComplete="off"
          placeholder={placeholder}
          value={value}
          aria-invalid={failed || undefined}
          aria-describedby={describedBy}
          onChange={event => {
            setDraft(event.currentTarget.value);
            setEdited(save?.n ?? 0);  // typing takes the last failure off the field
          }}
          onKeyDown={onKeyDown}
        />
        {dirty || saving ? (
          <Button
            id={`save-${k}`}
            variant="primary"
            label={saving ? 'Saving…' : 'Save'}
            icon={saving ? <Spinner /> : undefined}
            isDisabled={saving}
            aria-busy={saving}
            onClick={commit}
          />
        ) : null}
      </div>
      <SaveError k={k} save={save} hidden={!failed} />
    </>
  );
}

// ---- cards

interface CardsProps extends SettingsProps {
  form: SettingsForm;
  preview: PreviewBind;
}

/** The one hint of a row that is off because the row it depends on is off (the in-game overlay, or the lobby). */
const OVERLAY_OFF_HINT = 'Off while the in-game overlay is off.';
const LOBBY_OFF_HINT = 'Off while the lobby at match start is off.';
/** The hint of the Journal reminders row while the Journal is off (the same way as the overlay rows). */
const JOURNAL_OFF_HINT = 'Off while the Journal is off.';

/** The hint of a row that hangs on the overlay (and on the lobby when `lobby` is given): its own words while it
 * works, the off words while it does not. */
function dependentHint(own: string, overlayOn: boolean, lobbyOn = true): string {
  return !overlayOn ? OVERLAY_OFF_HINT : !lobbyOn ? LOBBY_OFF_HINT : own;
}

const EMPTY_SIGN_IN = {busy: false, code: null as string | null};
const EMPTY_BROWSER = {open: false, text: '', busy: false, filled: false, fallback: false};
const EMPTY_FETCH = {last: '', busy: false, note: null as Note | null};

/** Replay download: the first card on Settings. Off by default; signs in with Epic to download replays. */
function ReplayDownloadCard(props: SettingsProps): ReactElement {
  const replays = props.replays ?? null;
  const signIn = props.signIn ?? EMPTY_SIGN_IN;
  const browser = props.browser ?? EMPTY_BROWSER;
  const fetch = props.fetch ?? EMPTY_FETCH;
  const state: ReplayDownloadState | null = replayDownloadOf(replays);
  const loading = replays === null && !props.replaysFailed;
  const epicShapes = useDelayedBusy(loading);
  const name = str(replays?.name) || 'Epic';
  const warning = str(replays?.account_warning);
  const signedIn = state === 'on';

  const prev = useRef<{open: boolean; code: string | null; state: ReplayDownloadState | null}>({
    open: browser.open,
    code: signIn.code,
    state,
  });
  const epicBusy = epicShapes || loading;
  const retried = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    if (!retried.current || epicBusy) return;
    retried.current = false;
    if (replays === null) document.getElementById('epic-retry')?.focus();
    else (document.querySelector<HTMLElement>('#epic-card button')
      ?? document.querySelector<HTMLElement>('#epic-card h2'))?.focus();
  }, [epicBusy, replays, retryTick]);
  const handleRetryReplays = (): void => {
    retried.current = true;
    setRetryTick(t => t + 1);
    props.onRetryReplays?.();
  };
  useEffect(() => {
    const p = prev.current;
    if (!p.open && browser.open) {
      document.getElementById('epic-paste')?.focus();
    } else if (p.code === null && signIn.code !== null) {
      document.getElementById('epic-open')?.focus();
    } else if ((p.state === 'off' || p.state === 'expired') && state === 'on') {
      document.getElementById('epic-sign-out')?.focus();
    } else if (p.state === 'on' && state === 'off') {
      document.getElementById('epic-sign-in')?.focus();
    } else if (
      (p.open && !browser.open && signIn.code === null && state !== 'on') ||
      (p.code !== null && signIn.code === null && state !== 'on')
    ) {
      document.getElementById('epic-sign-in')?.focus();
    }
    prev.current = {open: browser.open, code: signIn.code, state};
  }, [browser.open, signIn.code, state]);

  return (
    <Card className="st-card" id="epic-card" padding={5} elevation="none" data-state={state ?? undefined}>
      <h2 className="st-h sh" tabIndex={-1}>Replay download</h2>
      {epicShapes || loading ? (
        <div
          id="epic-wait"
          className="st-row"
          role="status"
          aria-busy="true"
          aria-label="Loading the Epic sign-in"
        >
          {epicShapes ? (
            <>
              <div className="st-text">
                <span className="backpost-skeleton st-sk-name" />
                <span className="backpost-skeleton st-sk-hint" />
              </div>
              <span className="backpost-skeleton st-sk-ctl" />
            </>
          ) : null}
        </div>
      ) : replays === null ? (
        <div className="st-rd" role="alert">
          <p id="epic-wait" className="st-lead" data-state="failed">
            Couldn't read the Epic sign-in.
          </p>
          {props.onRetryReplays ? (
            <Button id="epic-retry" variant="secondary" label="Try again" onClick={handleRetryReplays} />
          ) : null}
        </div>
      ) : (
        <>
          {state === 'off' ? (
            <div className="st-rd">
              <Button
                id="epic-sign-in"
                variant="primary"
                label="Turn on replay download"
                isDisabled={signIn.busy || browser.busy}
                onClick={props.onSignIn}
              />
              <p id="epic-risk" className="st-hint">
                Replay download signs in with your Epic account. Epic does not support third-party tools and could act
                against an account that uses one.
              </p>
            </div>
          ) : state === 'on' ? (
            <div className="st-rows">
              <Row
                k="epic"
                label={`Signed in as ${name}`}
                labelId="epic-status"
                hint={warning || `${APP_NAME} uses this account to download your replays.`}
                hintId={warning ? 'epic-warning' : 'epic-hint'}
                hintClass={warning ? 'st-hint-warn' : undefined}
                hintRole={warning ? 'status' : undefined}
              >
                <Button id="epic-sign-out" variant="secondary" label="Sign out" onClick={props.onSignOut} />
              </Row>
              <Row
                k="download"
                label="Replays"
                hint={fetch.last || undefined}
                hintId="setup-source"
                after={!fetch.busy && fetch.note?.text ? <NoteLine id="setup-fetch-msg" note={fetch.note} /> : null}
              >
                <Button
                  id="setup-fetch"
                  variant="secondary"
                  label={fetch.busy ? DOWNLOAD.running : DOWNLOAD.now}
                  icon={fetch.busy ? <Spinner /> : undefined}
                  isDisabled={fetch.busy}
                  aria-busy={fetch.busy}
                  onClick={props.onFetch}
                />
              </Row>
            </div>
          ) : (
            <div className="st-rows">
              <Row k="epic" label={`Signed in as ${name} (expired)`} labelId="epic-status">
                <Button
                  id="epic-sign-in"
                  variant="primary"
                  label="Sign in again"
                  isDisabled={signIn.busy || browser.busy}
                  onClick={props.onSignIn}
                />
              </Row>
            </div>
          )}

          {browser.open && !signedIn ? (
            <div id="epic-steps" className="st-steps">
              <ol className="st-step-list">
                <li className="st-step">
                  <span className="st-step-n">1</span>
                  <span className="st-step-text">Sign in on the Epic page that opened in your browser.</span>
                  <Button
                    id="epic-browser-open"
                    variant="secondary"
                    label="Open page again"
                    onClick={props.onBrowserOpen}
                  />
                </li>
                <li className="st-step">
                  <span className="st-step-n">2</span>
                  <span className="st-step-text">Epic then shows a short text. Copy all of it.</span>
                </li>
                <li className="st-step">
                  <span className="st-step-n">3</span>
                  <span className="st-step-text">Paste it here and press Done.</span>
                </li>
              </ol>
              <div className="st-entry">
                <input
                  id="epic-paste"
                  className="st-input"
                  type="text"
                  aria-label="The text from the Epic page"
                  placeholder="Paste the text here"
                  autoComplete="off"
                  spellCheck={false}
                  value={browser.text}
                  disabled={browser.busy}
                  onChange={event => props.onCodeText?.(event.target.value)}
                  onKeyDown={event => {
                    if (event.key === 'Enter') props.onCodeDone?.();
                  }}
                />
                <Button
                  id="epic-paste-done"
                  variant="primary"
                  label={browser.busy ? 'Signing in…' : 'Done'}
                  icon={browser.busy ? <Spinner /> : undefined}
                  isDisabled={browser.busy || !browser.text.trim()}
                  aria-busy={browser.busy}
                  onClick={props.onCodeDone}
                />
                <Button
                  id="epic-browser-cancel"
                  variant="secondary"
                  label="Cancel"
                  isDisabled={browser.busy}
                  onClick={props.onBrowserCancel}
                />
              </div>
              {browser.filled ? (
                <p id="epic-paste-filled" className="st-hint">
                  Found on the clipboard. Press Done.
                </p>
              ) : null}
            </div>
          ) : null}

          {signIn.code !== null && !signedIn ? (
            <div id="epic-code-row" className="st-row">
              <div className="st-text">
                <span className="st-name">Enter this code on the Epic page</span>
                <span id="epic-code-hint" className="st-hint">
                  Opened in your browser. Waiting for you to approve…
                </span>
              </div>
              <div className="st-ctl">
                <b id="epic-code" className="st-code-val">
                  {signIn.code}
                </b>
                <Button id="epic-open" variant="secondary" label="Open page" onClick={props.onOpenPage} />
                <Button id="epic-cancel" variant="secondary" label="Cancel" onClick={props.onCancel} />
              </div>
            </div>
          ) : null}

          {props.epicNote?.text ? <NoteLine id="epic-msg" note={props.epicNote} /> : null}

          {!signedIn && signIn.code === null && browser.fallback ? (
            <div className="st-rd">
              <Button
                id="epic-sign-in-other"
                variant="primary"
                label="Other way to sign in"
                isDisabled={signIn.busy || browser.busy}
                onClick={props.onSignInOther}
              />
            </div>
          ) : null}
        </>
      )}
    </Card>
  );
}

/** The overlay over the game: the report sheet, the Esc pause, the lobby at the start of a ranked match and its
 * hide in the kickoff countdown. A row that hangs on the overlay (or the lobby)
 * says why it is off and draws its switch off while it is: the saved value comes back when the overlay is on again. */
function OverlayCard({form, saves, onSave, preview}: CardsProps): ReactElement {
  const overlayOn = form.overlay === true;
  const lobbySaved = form.lobby_overlay !== false;
  const lobbyOn = overlayOn && lobbySaved;
  const recordsSaved: LobbyRecords =
    form.lobby_records === 'session' || form.lobby_records === 'hidden' ? form.lobby_records : 'all_time';
  return (
    <Card className="st-card" id="overlay-card" padding={5} elevation="none">
      <h2 className="st-h sh">Overlay</h2>
      <div className="st-rows">
        <SwitchRow
          k="overlay"
          label="In-game overlay"
          hint="Shows the report over the game after each match, and the lobby at the start of a ranked match."
          on={overlayOn}
          save={saves.overlay}
          preview={preview}
          onSave={onSave}
        />
        <SwitchRow
          k="pause_rl_on_sheet"
          label="Pause Free Play when the report opens"
          hint={dependentHint('Presses Esc once in Rocket League so its menu takes your clicks, and once more when you close the report. Off: no key goes to the game.', overlayOn)}
          on={overlayOn && form.pause_rl_on_sheet === true}
          disabled={!overlayOn}
          save={saves.pause_rl_on_sheet}
          preview={preview}
          onSave={onSave}
        />
        <SwitchRow
          k="lobby_overlay"
          label="Lobby at match start"
          hint={dependentHint('Shows both teams over the game when a ranked match starts, with your record with and against each player.', overlayOn)}
          on={lobbyOn}
          disabled={!overlayOn}
          save={saves.lobby_overlay}
          preview={preview}
          onSave={onSave}
        />
        <SwitchRow
          k="lobby_hide_at_kickoff"
          label="Hide during the countdown"
          hint={dependentHint('Fades out when the kickoff countdown starts and is gone before 1. Off: it stays until the match ends. The shortcut or the controller button shows or hides it.', overlayOn, lobbySaved)}
          on={lobbyOn && form.lobby_hide_at_kickoff !== false}
          disabled={!lobbyOn}
          save={saves.lobby_hide_at_kickoff}
          preview={preview}
          onSave={onSave}
        />
        <RadioGroupRow
          k="lobby_records"
          label="With and Vs records"
          hint={dependentHint('Counts ranked matches only.', overlayOn, lobbySaved)}
          value={recordsSaved}
          options={LOBBY_RECORDS_OPTIONS}
          disabled={!lobbyOn}
          save={saves.lobby_records}
          preview={preview}
          onSave={onSave}
        />
      </div>
    </Card>
  );
}

/** The Shortcuts card, under Overlay: two slots per action (key or mouse button, and
 * controller button), changes pending until Apply. It reads Api.settings `slots` and `defaults` only. */
function ShortcutsCard(props: CardsProps): ReactElement {
  const {form, settings, hotkeys, capture, onCapture, onCaptureCancel} = props;
  const overlayOn = form.overlay === true;
  const lobbySaved = form.lobby_overlay !== false;
  const overlayOff = overlayOn ? null : OVERLAY_OFF_HINT;
  const lobbyOff = overlayOff ?? (lobbySaved ? null : LOBBY_OFF_HINT);
  return (
    <Card className="st-card" id="hotkeys-card" padding={5} elevation="none">
      <h2 className="st-h sh">Shortcuts</h2>
      <Hotkeys
        prefix="hk"
        noteId="hotkeys-note"
        slots={settings?.slots}
        defaults={settings?.defaults}
        edit={hotkeys}
        offReasons={{toggle: overlayOff, report: overlayOff, lobby: lobbyOff}}
        capture={capture ?? null}
        onBind={props.onHotkey}
        onSet={props.onHotkeySet}
        onResetAll={props.onHotkeysReset}
        onApply={props.onHotkeysApply}
        onCapture={onCapture}
        onCaptureCancel={onCaptureCancel}
      />
    </Card>
  );
}

function diskLine(disk: DiskState): string {
  const gb = Math.max(0, Math.floor(Number(disk.free_gb) || 0));
  return `${str(disk.drive) || 'The drive'} has ${gb < 1 ? 'under 1' : gb} GB free. Free up space on it.`;
}

function FolderRow({dataFolder, rootNote, onChangeRoot}: Pick<SettingsProps, 'dataFolder' | 'rootNote' | 'onChangeRoot'>): ReactElement {
  return (
    <div className="st-row st-field" data-key="root">
      <span className="st-name">Data folder</span>
      <span className="st-hint">Your settings, matches and reports are saved here.</span>
      <div className="st-entry">
        <span id="data-root" className="st-path">
          {dataFolder ?? '–'}
        </span>
        <Button id="change-root" variant="secondary" label="Change" onClick={onChangeRoot} />
      </div>
      {rootNote?.text ? <NoteLine id="root-msg" note={rootNote} /> : null}
    </div>
  );
}

function AppCard(props: CardsProps): ReactElement {
  const {saves, startup} = props;
  const note = startup && !startup.available ? `Works in the installed ${APP_NAME} only.` : str(startup?.message);
  return (
    <Card className="st-card" id="app-card" padding={5} elevation="none">
      <h2 className="st-h sh">App</h2>
      <div className="st-rows">
        <FolderRow dataFolder={props.dataFolder} rootNote={props.rootNote} onChangeRoot={props.onChangeRoot} />
        <Row k="startup" label="Start with Windows" hint={note || undefined} hintId="startup-note" htmlFor="startup" save={saves.startup}>
          <Switch
            id="startup"
            on={startup?.enabled === true}
            off={!startup || !startup.available}
            save={saves.startup}
            describedBy={note ? 'startup-note' : undefined}
            onChange={props.onStartup}
          />
        </Row>
      </div>
    </Card>
  );
}

function BackupJournalCard(props: CardsProps): ReactElement {
  const {form, saves, onSave, preview} = props;
  // The folder the engine uses when the field is empty (OneDrive\BackpostBackup), as the
  // engine resolved it; no folder name is written here
  const backup = str(props.settings?.default_backup);
  // Backup is off for a new user (the switch shows the engine's value); while off (or while a save
  // turns it off) the folder field takes no input, except while a backup_dir error is shown (e.g. non-OneDrive PC)
  // so the player can type an existing folder and enable Backup cleanly.
  const backupSave = saves.backup;
  const backupDirErr = saves.backup_dir?.state === 'failed';
  const backupOn = backupSave?.state === 'saving' ? backupSave.value === true : form.backup === true;
  const backupFieldEnabled = backupOn || backupDirErr;
  const backupDirActive = preview.activeKey === 'backup_dir';
  // The Journal switch; while a save of it is on its way, the value being saved (as backupOn). Off: the
  // reminders row is drawn off and disabled; its saved value shows again with the Journal on.
  const journalSave = saves.journal_enabled;
  const journalOn = journalSave?.state === 'saving' ? journalSave.value === true : form.journal_enabled !== false;
  return (
    <Card className="st-card" id="backup-card" padding={5} elevation="none">
      <h2 className="st-h sh">Backup and Journal</h2>
      <div className="st-rows">
        <SwitchRow
          k="backup"
          label="Back up every night"
          hint="A copy of your matches and reports goes to the backup folder each night and after you close Rocket League. Off: no copy, no scheduled task."
          on={form.backup === true}
          save={backupSave}
          preview={preview}
          onSave={onSave}
        />
        <div
          className={backupDirActive ? 'st-row st-field has-pv is-pv-active' : 'st-row st-field has-pv'}
          data-key="backup_dir"
          data-save={saves.backup_dir?.state ?? 'idle'}
          onPointerEnter={event => preview.onRowEnter('backup_dir', event)}
          onPointerLeave={event => preview.onRowLeave('backup_dir', event)}
          onFocusCapture={() => preview.onRowFocus('backup_dir')}
          onBlurCapture={event => preview.onRowBlur('backup_dir', event)}
        >
          <fieldset
            id="backup-folder"
            className="st-field"
            disabled={!backupFieldEnabled}
            data-off={!backupFieldEnabled}
          >
            <Field
              k="backup_dir"
              label="Backup folder"
              hint={`Leave empty for ${backup || 'the default folder'}.`}
              saved={str(form.backup_dir)}
              placeholder={backup || 'default'}
              save={saves.backup_dir}
              parse={text => text.trim()}
              onSave={onSave}
            />
          </fieldset>
        </div>
        {props.disk?.low === true ? (
          <div id="st-disk" className="st-row st-warn hm-warn" data-tone="warn" role="status">
            <ToneIcon tone="warn" />
            <div className="st-text">
              <span className="st-name">Low disk space</span>
              <span className="st-hint">{diskLine(props.disk)}</span>
            </div>
          </div>
        ) : null}
        <SwitchRow
          k="journal_enabled"
          label="Journal"
          hint="Mood, sleep and substances for each play session. Off: the Journal tab, its Setup row and its reminders are hidden. Your entries stay stored."
          on={journalOn}
          save={journalSave}
          preview={preview}
          onSave={onSave}
        />
        <SwitchRow
          k="journal_reminders"
          label="Journal reminders"
          hint={journalOn ? 'Shows the journal notice over the game and marks an entry that is not complete.' : JOURNAL_OFF_HINT}
          on={journalOn && form.journal_reminders !== false}
          disabled={!journalOn}
          save={saves.journal_reminders}
          preview={preview}
          onSave={onSave}
        />
      </div>
    </Card>
  );
}

/** The quiet Support Backpost link (only while the engine has a support address: Api.settings `support`), Copy
 * diagnostics (the zip stays on the PC until the player sends it), the settings as text
 * in the player's editor, the Restore row, the version line and the not-affiliated line (README.md)
 * with the third-party notices. */
function HelpCard({settings, diagnostics, updates, fileNote, helpNotes, restore, onCopyDiagnostics, onOpenIssues, onOpenSupport, onOpenLogs, onCheckUpdates, onOpenSettingsFile, onOpenNotices, onRestore}: SettingsProps): ReactElement {
  const busy = diagnostics.busy;
  const updBusy = updates?.busy === true;
  // after a restore the button stays, off (nothing is left to restore); a refusal gives it back
  const restored = restore.note?.ok === true;
  const version = str(settings?.version);
  const opened = fileNote?.from === 'help' ? fileNote.note : null;
  return (
    <Card className="st-card" id="help-card" padding={5} elevation="none">
      <h2 className="st-h sh">Help</h2>
      <div className="st-rows">
        {settings?.support === true ? (
          <div className="st-row st-support" data-key="support">
            <button type="button" id="open-support" className="backpost-plain st-link" onClick={onOpenSupport}>
              Support {APP_NAME}
            </button>
            {helpNotes?.support?.text ? <NoteLine id="support-msg" note={helpNotes.support} /> : null}
          </div>
        ) : null}
        <Row
          k="diagnostics"
          label="Diagnostics"
          hint="A zip of the app's logs for a bug report. Your account ids, Windows user name and most player names are taken out. Nothing is sent."
          hintId="diagnostics-note"
          after={!busy && diagnostics.note?.text ? <NoteLine id="diagnostics-msg" note={diagnostics.note} /> : null}
        >
          <Button
            id="copy-diagnostics"
            variant="secondary"
            label={busy ? 'Copying…' : 'Copy diagnostics'}
            icon={busy ? <Spinner /> : undefined}
            isDisabled={busy}
            aria-busy={busy}
            onClick={onCopyDiagnostics}
          />
        </Row>
        <Row
          k="issues"
          label="Report a bug"
          hint="Opens GitHub in your browser to file a bug report."
          hintId="issues-note"
          after={helpNotes?.issues?.text ? <NoteLine id="issues-msg" note={helpNotes.issues} /> : null}
        >
          <Button
            id="open-issues"
            variant="secondary"
            label="Report a bug"
            aria-describedby="issues-note"
            onClick={onOpenIssues}
          />
        </Row>
        <Row
          k="logs"
          label="Logs folder"
          hint="Opens the folder holding the app's log files."
          hintId="logs-note"
          after={helpNotes?.logs?.text ? <NoteLine id="logs-msg" note={helpNotes.logs} /> : null}
        >
          <Button
            id="open-logs"
            variant="secondary"
            label="Open logs folder"
            aria-describedby="logs-note"
            onClick={onOpenLogs}
          />
        </Row>
        <Row
          k="updates"
          label="Updates"
          hint={`Checks for a newer release of ${APP_NAME}.`}
          hintId="updates-note"
          after={!updBusy && updates?.note?.text ? <NoteLine id="updates-msg" note={updates.note} /> : null}
        >
          <Button
            id="check-updates"
            variant="secondary"
            label={updBusy ? 'Checking…' : 'Check for updates'}
            icon={updBusy ? <Spinner /> : undefined}
            isDisabled={updBusy}
            aria-busy={updBusy}
            aria-describedby="updates-note"
            onClick={onCheckUpdates}
          />
        </Row>
        <Row k="config" label="Settings as text" hint={`Every setting ${APP_NAME} reads, one per line, shortcuts included.`} hintId="config-note"
          after={opened ? <NoteLine id="config-msg" note={opened} /> : null}>
          <Button id="open-settings-file" variant="secondary" label="Open" aria-describedby="config-note" onClick={() => onOpenSettingsFile('help')} />
        </Row>
        {restore.shown ? (
          <Row
            k="stats_restore"
            label="Restore Rocket League original live-stats file"
            labelId="lbl-stats-restore"
            hint={`Puts the file back as it was before ${APP_NAME} turned on live match stats. They are off until you press Turn on in Setup.`}
            hintId="stats-restore-note"
            after={!restore.busy && restore.note?.text ? <NoteLine id="stats-restore-msg" note={restore.note} /> : null}
          >
            <Button
              id="stats-restore"
              variant="secondary"
              label={restore.busy ? 'Restoring…' : 'Restore'}
              icon={restore.busy ? <Spinner /> : undefined}
              isDisabled={restore.busy || restored}
              aria-busy={restore.busy}
              aria-describedby="stats-restore-note"
              onClick={onRestore}
            />
          </Row>
        ) : null}
      </div>
      <div className="st-about" id="about">
        {version ? (
          <p id="version-line">
            {APP_NAME} release {version}. Updates install by themselves when Rocket League and this window are closed.
          </p>
        ) : null}
        <p id="not-affiliated">
          {APP_NAME} is not affiliated with or endorsed by Psyonix or Epic Games.{' '}
          <button type="button" id="third-party-notices" className="backpost-plain st-link" onClick={onOpenNotices}>
            Third-party notices
          </button>
        </p>
        {helpNotes?.notices?.text ? <NoteLine id="notices-msg" note={helpNotes.notices} /> : null}
      </div>
    </Card>
  );
}

// ---- The loading shapes, the size of the cards and rows they stand for

/** One card of the loading shapes: its title, then `rows` rows of a name, a two-line hint and a control. */
function SkeletonCard({rows}: {rows: number}): ReactElement {
  return (
    <div className="st-card st-sk-card" aria-hidden="true">
      <span className="backpost-skeleton st-sk-title" />
      <div className="st-rows">
        {Array.from({length: rows}, (_, n) => (
          <div className="st-row" key={n}>
            <div className="st-text">
              <span className="backpost-skeleton st-sk-name" />
              <span className="backpost-skeleton st-sk-hint" />
            </div>
            <span className="backpost-skeleton st-sk-ctl" />
          </div>
        ))}
      </div>
    </div>
  );
}

/** While the first settings answer is on its way: nothing for 200 ms, then the shapes of the six cards
 * (useDelayedBusy): Replay download 1, Overlay 5 and Shortcuts 3 at the left, App 2, Backup and Journal 4 and Help 5 at the right. */
function Loading({shown}: {shown: boolean}): ReactElement {
  return (
    <div id="settings-wait" className="st-cols st-paired" data-state="loading" role="status" aria-busy="true" aria-label="Loading your settings">
      {shown ? (
        <>
          <div className="st-col">
            <SkeletonCard rows={1} />
            <SkeletonCard rows={5} />
            <SkeletonCard rows={3} />
          </div>
          <div className="st-col">
            <SkeletonCard rows={2} />
            <SkeletonCard rows={4} />
            <SkeletonCard rows={5} />
          </div>
        </>
      ) : null}
    </div>
  );
}

// ---- the page

const HOVER_OPEN_MS = 150;
const HOVER_CLOSE_MS = 150;
const PANEL_LEAVE_MS = 100;
/** Twin panel: the least picture height it is cut to the pane for (a 160 x 90 picture). */
const TWIN_MIN_FIG_H = 90;

const CARD_PARTNER: Readonly<Record<string, string>> = {
  'epic-card': 'app-card',
  'app-card': 'epic-card',
  'overlay-card': 'backup-card',
  'backup-card': 'overlay-card',
  'hotkeys-card': 'help-card',
  'help-card': 'hotkeys-card',
};

/** Whole-pixel row stretch for paired cards in 2-column mode: clears old inline sizes, lets CSS grid stretch each
 * row's pair to the taller card, then distributes extra height in whole pixels via min-height among the shorter
 * card's rows with any remainder pixels given to the last rows, so every divider and card edge lands on a whole pixel
 * while dynamic local content (e.g. hotkey recording help) can still grow without clipping. */
function settleCards(cols: HTMLElement): void {
  const cards = [...cols.querySelectorAll<HTMLElement>('.st-card')];
  for (const card of cards) {
    const box = card.querySelector<HTMLElement>(':scope > .st-rows') ?? card.querySelector<HTMLElement>('.hk-rows');
    if (!box) continue;
    box.style.flex = '';
    if (box.classList.contains('hk-rows')) {
      const hk = card.querySelector<HTMLElement>('.hk');
      const grid = card.querySelector<HTMLElement>('.hk-grid');
      if (hk) hk.style.flex = '';
      if (grid) grid.style.flex = '';
    }
    for (const r of [...box.children] as HTMLElement[]) {
      r.style.flex = '';
      r.style.height = '';
      r.style.minHeight = '';
      r.style.alignContent = '';
    }
  }
  const two = getComputedStyle(cols).gridTemplateColumns.trim().split(/\s+/).length === 2;
  if (!two) return;
  for (const card of cards) {
    const box = card.querySelector<HTMLElement>(':scope > .st-rows') ?? card.querySelector<HTMLElement>('.hk-rows');
    if (!box) continue;
    const rows = ([...box.children] as HTMLElement[]).filter(r => r.getClientRects().length > 0);
    if (rows.length === 0) continue;
    const cardRect = card.getBoundingClientRect();
    if (cardRect.height <= 0) continue;
    const cs = getComputedStyle(card);
    const cardH = Math.round(cardRect.height);
    const padV =
      parseFloat(cs.paddingTop) +
      parseFloat(cs.paddingBottom) +
      parseFloat(cs.borderTopWidth) +
      parseFloat(cs.borderBottomWidth);
    const cardGap = parseFloat(cs.rowGap) || 16;
    const isHk = box.classList.contains('hk-rows');
    const hk = isHk ? card.querySelector<HTMLElement>('.hk') : null;
    const grid = isHk ? card.querySelector<HTMLElement>('.hk-grid') : null;
    box.style.flex = 'none';
    if (hk) hk.style.flex = 'none';
    if (grid) grid.style.flex = 'none';
    rows.forEach(r => {
      r.style.flex = 'none';
    });
    const natRaw = rows.map(r => r.getBoundingClientRect().height);
    const nat = natRaw.map(h => Math.ceil(h - 0.01));
    let otherH = 0;
    if (isHk && hk) {
      const h2 = card.querySelector<HTMLElement>(':scope > h2');
      const head = card.querySelector<HTMLElement>('.hk-head');
      const foot = card.querySelector<HTMLElement>('.hk-foot');
      const hkGap = parseFloat(getComputedStyle(hk).rowGap) || 12;
      otherH =
        (h2 ? Math.round(h2.getBoundingClientRect().height) : 0) +
        cardGap +
        (head ? Math.round(head.getBoundingClientRect().height) : 0) +
        (foot ? Math.round(foot.getBoundingClientRect().height) + hkGap : 0);
    } else {
      const kids = ([...card.children] as HTMLElement[]).filter(c => c.getClientRects().length > 0);
      otherH =
        kids.filter(c => c !== box).reduce((sum, c) => sum + Math.round(c.getBoundingClientRect().height), 0) +
        cardGap * Math.max(0, kids.length - 1);
    }
    const avail = Math.round(cardH - padV - otherH);
    const sumNat = nat.reduce((a, b) => a + b, 0);
    const extra = Math.max(0, avail - sumNat);
    const anyFrac = natRaw.some(h => Math.abs(h - Math.round(h)) > 0.01);
    if (extra === 0 && !anyFrac) {
      box.style.flex = '';
      if (hk) hk.style.flex = '';
      if (grid) grid.style.flex = '';
      rows.forEach(r => {
        r.style.flex = '';
      });
      continue;
    }
    const base = Math.floor(extra / rows.length);
    const rem = extra - base * rows.length;
    rows.forEach((r, i) => {
      const add = base + (i >= rows.length - rem ? 1 : 0);
      r.style.minHeight = `${nat[i]! + add}px`;
      r.style.alignContent = 'center';
    });
  }
}

function canHover(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(hover: hover)').matches
    : false;
}

function scrollParentOf(el: HTMLElement): HTMLElement | null {
  for (let p = el.parentElement; p && p !== document.documentElement; p = p.parentElement) {
    if (/(auto|scroll)/.test(getComputedStyle(p).overflowY)) {
      return p;
    }
  }
  return null;
}

function previewValuesOf(form: SettingsForm, saves: SettingsProps['saves']): Record<PreviewKey, boolean | LobbyRecords> {
  const overlayOn = saves.overlay?.state === 'saving' ? saves.overlay.value === true : form.overlay === true;
  const lobbySaved =
    saves.lobby_overlay?.state === 'saving' ? saves.lobby_overlay.value === true : form.lobby_overlay !== false;
  const lobbyOn = overlayOn && lobbySaved;
  const pauseVal =
    saves.pause_rl_on_sheet?.state === 'saving'
      ? saves.pause_rl_on_sheet.value === true
      : form.pause_rl_on_sheet === true;
  const hideVal =
    saves.lobby_hide_at_kickoff?.state === 'saving'
      ? saves.lobby_hide_at_kickoff.value === true
      : form.lobby_hide_at_kickoff !== false;
  const recSave = saves.lobby_records?.state === 'saving' ? saves.lobby_records.value : null;
  const recordsVal: LobbyRecords =
    recSave === 'all_time' || recSave === 'session' || recSave === 'hidden'
      ? recSave
      : form.lobby_records === 'session' || form.lobby_records === 'hidden'
        ? form.lobby_records
        : 'all_time';
  const journalOn =
    saves.journal_enabled?.state === 'saving' ? saves.journal_enabled.value === true : form.journal_enabled !== false;
  const remindersVal =
    saves.journal_reminders?.state === 'saving'
      ? saves.journal_reminders.value === true
      : form.journal_reminders !== false;
  const backupOn = saves.backup?.state === 'saving' ? saves.backup.value === true : form.backup === true;
  return {
    overlay: overlayOn,
    pause_rl_on_sheet: overlayOn && pauseVal,
    lobby_overlay: lobbyOn,
    lobby_hide_at_kickoff: lobbyOn && hideVal,
    lobby_records: recordsVal,
    backup: backupOn,
    backup_dir: backupOn,
    journal_enabled: journalOn,
    journal_reminders: journalOn && remindersVal,
  };
}

export function Settings(props: SettingsProps): ReactElement {
  const {settings} = props;
  const form = settings?.form ?? null;
  const error = str(settings?.error);
  const loading = settings === null && !props.failed;
  const shapes = useDelayedBusy(loading);
  const reducedMotion = useReducedMotion();

  const stRef = useRef<HTMLDivElement>(null);
  const colsRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const openTimer = useRef<number | null>(null);
  const closeTimer = useRef<number | null>(null);
  const unmountTimer = useRef<number | null>(null);

  const [active, setActive] = useState<{key: PreviewKey; via: 'hover' | 'focus'} | null>(null);
  const [renderedKey, setRenderedKey] = useState<PreviewKey | null>(null);
  const [playSeq, setPlaySeq] = useState(0);
  const [posState, setPosState] = useState<{
    twin: boolean;
    style: CSSProperties;
    innerWidth: number | null;
    figureSize: {w: number; h: number} | null;
    fit: 'normal' | 'tight' | null;
    cut: PreviewCut | null;
  }>(() => ({
    twin: typeof window !== 'undefined' ? window.innerWidth >= 1200 : true,
    style: {},
    innerWidth: null,
    figureSize: null,
    fit: null,
    cut: null,
  }));

  const activeRef = useRef(active);
  activeRef.current = active;

  const clearTimers = useCallback((): void => {
    if (openTimer.current !== null) {
      window.clearTimeout(openTimer.current);
      openTimer.current = null;
    }
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
      closeTimer.current = null;
    }
  }, []);

  const showPreview = useCallback((key: PreviewKey, via: 'hover' | 'focus'): void => {
    if (unmountTimer.current !== null) {
      window.clearTimeout(unmountTimer.current);
      unmountTimer.current = null;
    }
    const prev = activeRef.current;
    if (!prev || prev.key !== key) {
      setPlaySeq(s => s + 1);
    }
    setRenderedKey(key);
    setActive({key, via});
  }, []);

  const hidePreview = useCallback((): void => {
    clearTimers();
    setActive(null);
  }, [clearTimers]);

  useEffect(() => {
    if (active !== null) {
      if (unmountTimer.current !== null) {
        window.clearTimeout(unmountTimer.current);
        unmountTimer.current = null;
      }
      return;
    }
    if (renderedKey === null) return;
    if (reducedMotion) {
      setRenderedKey(null);
      return;
    }
    unmountTimer.current = window.setTimeout(() => {
      unmountTimer.current = null;
      setRenderedKey(null);
    }, PANEL_LEAVE_MS);
    return () => {
      if (unmountTimer.current !== null) {
        window.clearTimeout(unmountTimer.current);
        unmountTimer.current = null;
      }
    };
  }, [active, renderedKey, reducedMotion]);

  useEffect(() => () => {
    clearTimers();
    if (unmountTimer.current !== null) window.clearTimeout(unmountTimer.current);
  }, [clearTimers]);

  // Escape closes an open preview anywhere on the page.
  useEffect(() => {
    if (active === null) return;
    const onKeyDown = (event: globalThis.KeyboardEvent): void => {
      if (event.key === 'Escape') {
        hidePreview();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [active, hidePreview]);

  // Close if settings unload.
  useEffect(() => {
    if (!form) {
      hidePreview();
      setRenderedKey(null);
    }
  }, [form, hidePreview]);

  const measurePosition = useCallback((key: PreviewKey): void => {
    const st = stRef.current;
    const cols = colsRef.current;
    if (!st || !cols) return;
    const row = st.querySelector<HTMLElement>(`.st-row[data-key="${key}"]`);
    if (!row) return;
    const stRect = st.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    const scroller = scrollParentOf(st);
    const paneRect = scroller ? scroller.getBoundingClientRect() : null;
    const vpTop = Math.max(0, paneRect ? paneRect.top : 0);
    const vpBottom = Math.min(window.innerHeight, paneRect ? paneRect.bottom : window.innerHeight);
    const pad = 8;
    const vTop = vpTop + pad;
    const vBot = vpBottom - pad;
    const panel = panelRef.current;
    const inner = panel?.querySelector<HTMLElement>('.pv-in') ?? null;
    const children = [...cols.children] as HTMLElement[];
    const twoCol =
      children.length === 2 &&
      children[0]!.getBoundingClientRect().right < children[1]!.getBoundingClientRect().left - 1;

    interface ColumnLine {
      y: number;
      card: number;
      kind: 'top' | 'div' | 'bottom';
    }
    const linesOf = (container: HTMLElement): ColumnLine[] => {
      const out: ColumnLine[] = [];
      container.querySelectorAll<HTMLElement>('.st-card').forEach((card, ci) => {
        const r = card.getBoundingClientRect();
        if (r.height <= 0 && r.width <= 0) return;
        out.push({y: r.top, card: ci, kind: 'top'});
        card
          .querySelectorAll<HTMLElement>('.st-row + .st-row, .st-about, .hk-row + .hk-row, .hk-foot')
          .forEach(el => {
            const er = el.getBoundingClientRect();
            if (er.height > 0 || er.width > 0) out.push({y: er.top, card: ci, kind: 'div'});
          });
        card.querySelectorAll<HTMLElement>('.hk-head').forEach(el => {
          const er = el.getBoundingClientRect();
          if (er.height > 0 || er.width > 0) out.push({y: er.bottom - 1, card: ci, kind: 'div'});
        });
        out.push({y: r.bottom, card: ci, kind: 'bottom'});
      });
      return out.sort((a, b) => a.y - b.y);
    };

    interface TightStops {
      end: number;
      backup: number[];
      tree: number[];
      treeHasCopies: boolean;
      facts: number[];
    }

    const count = PREVIEW_SPECS[key].options.length;
    const measureNatural = (
      targetW: number,
      inW?: number,
      fit?: 'normal' | 'tight',
    ): {h: number; picH: number; measured: boolean; stops?: TightStops} => {
      if (panel && panel.dataset.previewKey === key && !panel.classList.contains('pv-twin')) {
        const prevW = panel.style.width;
        const prevH = panel.style.height;
        const prevMaxH = panel.style.maxHeight;
        const prevInW = inner ? inner.style.width : '';
        const prevFit = panel.getAttribute('data-fit');
        const cutEls = [...panel.querySelectorAll<HTMLElement>('[data-cut]')];
        const endEls = [...panel.querySelectorAll<HTMLElement>('[data-col-end]')];
        let h = 0;
        let picH = 0;
        let stops: TightStops | undefined;
        // the stops are read uncut, whatever the last cut was; the finally puts every value back on every path
        try {
          cutEls.forEach(el => el.removeAttribute('data-cut'));
          endEls.forEach(el => el.removeAttribute('data-col-end'));
          panel.style.width = `${targetW}px`;
          panel.style.height = 'auto';
          panel.style.maxHeight = '';
          if (inner) inner.style.width = inW !== undefined ? `${inW}px` : '';
          if (fit) panel.setAttribute('data-fit', fit);
          const panelRect = panel.getBoundingClientRect();
          h = panelRect.height;
          const vp = panel.querySelector<HTMLElement>('.pv-vp, .pv-band');
          picH = vp ? vp.getBoundingClientRect().height : 0;
          if (fit === 'tight' && count === 0 && h > 0) {
            const top = panelRect.top;
            const cs = getComputedStyle(panel);
            const end = parseFloat(cs.paddingBottom) + parseFloat(cs.borderBottomWidth);
            const factRows = [...panel.querySelectorAll<HTMLElement>('.pv-pi-row')];
            const valBottom = (el: HTMLElement | undefined): number => {
              const v = el?.querySelector<HTMLElement>('.pv-pi-v');
              return v ? v.getBoundingClientRect().bottom - top : 0;
            };
            if (key === 'backup') {
              const perCol = Math.floor(factRows.length / 2);
              const backup: number[] = [];
              for (let r = 0; r < perCol; r++) {
                backup.push(Math.max(valBottom(factRows[r]), valBottom(factRows[r + perCol])));
              }
              stops = {end, backup, tree: [], treeHasCopies: false, facts: []};
            } else if (key === 'backup_dir') {
              const treeEl = panel.querySelector<HTMLElement>('.pv-tree');
              const treeCs = treeEl ? getComputedStyle(treeEl) : null;
              const treeEnd = treeCs
                ? parseFloat(treeCs.paddingBottom) + parseFloat(treeCs.borderBottomWidth)
                : 0;
              const listEl = treeEl?.querySelector<HTMLElement>('.pv-tree-list') ?? null;
              const copyBlocks = listEl ? ([...listEl.children] as HTMLElement[]) : [];
              const emptyEl = treeEl?.querySelector<HTMLElement>('.pv-tree-empty') ?? null;
              const treeHasCopies = copyBlocks.length > 0;
              const tree = treeHasCopies
                ? copyBlocks.map(el => el.getBoundingClientRect().bottom - top + treeEnd)
                : emptyEl
                  ? [emptyEl.getBoundingClientRect().bottom - top + treeEnd]
                  : [];
              const facts = factRows.map(el => valBottom(el));
              stops = {end, backup: [], tree, treeHasCopies, facts};
            }
          }
        } finally {
          panel.style.width = prevW;
          panel.style.height = prevH;
          panel.style.maxHeight = prevMaxH;
          if (inner) inner.style.width = prevInW;
          if (fit) {
            if (prevFit === null) panel.removeAttribute('data-fit');
            else panel.setAttribute('data-fit', prevFit);
          }
          cutEls.forEach(el => el.setAttribute('data-cut', ''));
          endEls.forEach(el => el.setAttribute('data-col-end', ''));
        }
        if (h > 0) return {h, picH, measured: true, stops};
      }
      const gapW = 20 * Math.max(0, count - 1);
      const effW = inW !== undefined ? inW : Math.max(0, targetW - 42);
      const fw = count > 0 ? Math.max(0, (effW - gapW) / count) : effW;
      const picH = count > 0 ? (fw * 9) / 16 : 0;
      return {h: Math.ceil(count > 0 ? picH + 160 : 420), picH, measured: false};
    };

    let next: CSSProperties;
    let nextInnerWidth: number | null = null;
    let nextTwin = false;
    let nextFigureSize: {w: number; h: number} | null = null;
    let nextFit: 'normal' | 'tight' | null = null;
    let nextCut: PreviewCut | null = null;

    if (twoCol) {
      nextTwin = true;
      const card = row.closest<HTMLElement>('.st-card');
      const partnerId = card ? CARD_PARTNER[card.id] : undefined;
      const partner = partnerId ? st.querySelector<HTMLElement>(`#${partnerId}`) : null;
      const target = partner ?? (PREVIEW_SPECS[key].column === 'left' ? children[1]! : children[0]!);
      const pr = target.getBoundingClientRect();
      const targetW = Math.round(pr.width);
      const fullH = Math.round(pr.height);
      const left = Math.round(pr.left - stRect.left);
      // The partner card's box, cut to the pane only where the card runs past it (8 px clear of the pane's edge),
      // so the panel's edges and corners always show and lie on the card's own wherever those are in the pane. When
      // the cut box cannot hold the content whole (pictures at TWIN_MIN_FIG_H, or the facts at their own height),
      // the panel keeps the card's height and slides inside the pane instead.
      const cardTop = Math.round(pr.top);
      const cardBot = Math.round(pr.bottom);
      const innerTop = Math.ceil(vTop);
      const innerBot = Math.floor(vBot);
      const cutTop = cardTop >= vpTop ? cardTop : innerTop;
      const cutBot = cardBot <= vpBottom ? cardBot : innerBot;
      let need = Infinity;
      if (count > 0) {
        need = 2 + 38 + 28 + 16 + count * TWIN_MIN_FIG_H + 20 * (count - 1);
      } else if (panel && panel.dataset.previewKey === key) {
        const title = panel.querySelector<HTMLElement>('.pv-title');
        const facts = panel.querySelector<HTMLElement>('.pv-body > *');
        if (title && facts) {
          const pvC = panel.querySelector<HTMLElement>('.pv-c');
          const prevW = panel.style.width;
          const prevH = panel.style.height;
          const prevOverflow = pvC ? pvC.style.overflowY : '';
          panel.style.width = `${targetW}px`;
          panel.style.height = `${fullH}px`;
          if (pvC) pvC.style.overflowY = 'hidden';
          need = Math.ceil(2 + 38 + title.getBoundingClientRect().height + 16 + facts.getBoundingClientRect().height);
          panel.style.width = prevW;
          panel.style.height = prevH;
          if (pvC) pvC.style.overflowY = prevOverflow;
        }
      }
      let panelTop = cutTop;
      let panelH = cutBot - cutTop;
      const slidH = Math.min(fullH, Math.max(0, innerBot - innerTop));
      if (panelH < need && panelH < slidH) {
        panelH = slidH;
        panelTop = Math.max(innerTop, Math.min(cardTop, innerBot - panelH));
      }
      next = {
        top: Math.round(pr.top - stRect.top) + panelTop - cardTop,
        bottom: undefined,
        left,
        width: targetW,
        height: panelH,
        maxHeight: undefined,
      };
      if (count > 0) {
        const innerW = targetW - 2 - 38;
        const boxH = panelH - 2;
        const availH = boxH - 38 - 28 - 16;
        const gap = 20;
        let h = Math.floor((availH - gap * (count - 1)) / count);
        let w = Math.round((h * 16) / 9);
        if (innerW - w - gap < 120) {
          w = Math.max(80, innerW - gap - 120);
          h = Math.round((w * 9) / 16);
        }
        nextFigureSize = {w: Math.max(80, w), h: Math.max(45, h)};
      }
    } else if (count === 0) {
      // One-column facts panel (backup / backup_dir): sits below or above the hovered row, card-wide, never over
      // the row. The normal layout where it fits on a side (below first); else the tight layout on the side with
      // more room, which keeps 8 px of air to the pane edge and is cut there (a hover panel never scrolls).
      const card = row.closest<HTMLElement>('.st-card');
      const box = card ? card.getBoundingClientRect() : rowRect;
      const left = Math.round(box.left - stRect.left);
      const fullW = Math.round(box.width);
      const normal = measureNatural(fullW, undefined, 'normal');
      const tight = measureNatural(fullW, undefined, 'tight');
      const measured = normal.measured && tight.measured;
      const lines = linesOf(cols);
      const under = lines.find(x => x.y >= rowRect.bottom - 1.5 && x.kind !== 'top') ?? null;
      const above = [...lines].reverse().find(x => x.y <= rowRect.top + 1.5 && x.kind !== 'bottom') ?? null;
      const belowY = under ? Math.max(rowRect.bottom, under.y) : rowRect.bottom;
      const aboveY = above ? Math.min(rowRect.top, above.y) : rowRect.top;
      const spaceBelow = Math.floor(vBot - belowY);
      const spaceAbove = Math.floor(aboveY - vTop);
      const placedBottom = Math.round(stRect.bottom - aboveY);
      const placedTop = Math.round(belowY - stRect.top);
      let placeAbove: boolean;
      let clampH: number | undefined;
      let hide = false;
      if (measured && normal.h <= spaceBelow + 0.5) {
        nextFit = 'normal';
        placeAbove = false;
      } else if (measured && normal.h <= spaceAbove + 0.5) {
        nextFit = 'normal';
        placeAbove = true;
      } else {
        nextFit = 'tight';
        placeAbove = spaceAbove > spaceBelow;
        // the room from the placed (rounded) edge to the pane edge less 8 px, so the panel never comes closer
        const room = Math.max(
          0,
          Math.floor(placeAbove ? stRect.bottom - placedBottom - vTop : vBot - (stRect.top + placedTop)),
        );
        if (!measured) {
          clampH = room;
        } else if (tight.h > room && !tight.stops) {
          clampH = room;
        } else if (tight.h > room && tight.stops) {
          const {end, backup, tree, treeHasCopies, facts} = tight.stops;
          const fitCount = (arr: number[]): number => {
            let n = 0;
            for (let i = 0; i < arr.length; i++) {
              if (Math.ceil(arr[i]! + end) <= room) n = i + 1;
            }
            return n;
          };
          if (key === 'backup' && backup.length > 0) {
            const k = fitCount(backup);
            if (k === 0) {
              clampH = 0;
              hide = true;
            } else if (k < backup.length) {
              clampH = Math.ceil(backup[k - 1]! + end);
              nextCut = {facts: 2 * k, copies: 0};
            }
          } else if (key === 'backup_dir' && tree.length > 0 && facts.length > 0) {
            const m = fitCount(tree);
            const f = fitCount(facts);
            if (m === 0 || f === 0) {
              clampH = 0;
              hide = true;
            } else if (m < tree.length || f < facts.length) {
              clampH = Math.ceil(Math.max(tree[m - 1]!, facts[f - 1]!) + end);
              nextCut = {facts: f, copies: treeHasCopies ? m : 0};
            }
          } else {
            clampH = room;
          }
        }
      }
      next = placeAbove
        ? {
            top: undefined,
            bottom: placedBottom,
            left,
            width: fullW,
            height: undefined,
            maxHeight: clampH,
            visibility: hide ? 'hidden' : undefined,
          }
        : {
            top: placedTop,
            bottom: undefined,
            left,
            width: fullW,
            height: undefined,
            maxHeight: clampH,
            visibility: hide ? 'hidden' : undefined,
          };
    } else {
      const card = row.closest<HTMLElement>('.st-card');
      const box = card ? card.getBoundingClientRect() : rowRect;
      const left = Math.round(box.left - stRect.left);
      const fullW = Math.round(box.width);
      const fullInW = Math.max(0, fullW - 42);
      const minInW = count > 0 ? Math.min(fullInW, count * 200 + 20 * (count - 1)) : fullInW;
      const {h: nat, picH} = measureNatural(fullW);
      const lines = linesOf(cols);
      const under = lines.find(x => x.y >= rowRect.bottom - 1.5 && x.kind !== 'top') ?? null;
      const above = [...lines].reverse().find(x => x.y <= rowRect.top + 1.5 && x.kind !== 'bottom') ?? null;

      const fitInner = (availH: number): number | null | -1 => {
        if (nat <= availH + 0.5) return null;
        if (count === 0) return null;
        if (measureNatural(fullW, minInW).h > availH + 0.5) return -1;
        let lo = minInW;
        let hi = fullInW;
        while (lo < hi) {
          const mid = Math.ceil((lo + hi) / 2);
          if (measureNatural(fullW, mid).h <= availH + 0.5) {
            lo = mid;
          } else {
            hi = mid - 1;
          }
        }
        return lo;
      };

      let placed = false;
      next = {top: Math.round(vTop - stRect.top), bottom: undefined, left, width: fullW, height: undefined};

      if (under) {
        let bestB: ColumnLine | null = null;
        for (const b of lines) {
          if (b.y <= under.y || b.kind === 'top' || b.y > vBot + 0.5) continue;
          const sp = b.y - under.y - nat;
          if (sp < -picH / 4) continue;
          if (!bestB || Math.abs(sp) < Math.abs(bestB.y - under.y - nat)) bestB = b;
        }
        if (bestB) {
          const inW = fitInner(bestB.y - under.y);
          if (inW !== -1) {
            next = {
              top: Math.round(under.y - stRect.top),
              bottom: undefined,
              left,
              width: fullW,
              height: count > 0 ? Math.round(bestB.y - under.y) : undefined,
            };
            nextInnerWidth = inW;
            placed = true;
          }
        }
      }

      if (!placed && above) {
        let bestT: ColumnLine | null = null;
        for (const t of lines) {
          if (t.y >= above.y || t.kind === 'bottom' || t.y < vTop - 0.5) continue;
          const sp = above.y - t.y - nat;
          if (sp < -picH / 4) continue;
          if (!bestT || Math.abs(sp) < Math.abs(above.y - bestT.y - nat)) bestT = t;
        }
        if (bestT) {
          const inW = fitInner(above.y - bestT.y);
          if (inW !== -1) {
            next = {
              top: Math.round(bestT.y - stRect.top),
              bottom: undefined,
              left,
              width: fullW,
              height: count > 0 ? Math.round(above.y - bestT.y) : undefined,
            };
            nextInnerWidth = inW;
            placed = true;
          }
        }
      }

      if (!placed) {
        const minH = Math.ceil(measureNatural(fullW, minInW).h);
        const spaceBelow = under ? Math.floor(vBot - under.y) : Math.floor(vBot - rowRect.bottom);
        const spaceAbove = above ? Math.floor(above.y - vTop) : Math.floor(rowRect.top - vTop);
        const placeAbove = spaceAbove > spaceBelow;
        const availH = placeAbove ? spaceAbove : spaceBelow;

        if (!placeAbove && under) {
          const farB = [...lines]
            .reverse()
            .find(b => b.y > under.y && b.kind !== 'top' && b.y <= vBot + 0.5 && b.y - under.y >= minH);
          if (farB) {
            const inW = fitInner(farB.y - under.y);
            if (inW !== -1) {
              next = {
                top: Math.round(under.y - stRect.top),
                bottom: undefined,
                left,
                width: fullW,
                height: count > 0 ? Math.round(farB.y - under.y) : undefined,
              };
              nextInnerWidth = inW;
              placed = true;
            }
          }
        } else if (placeAbove && above) {
          const farT = lines.find(
            t => t.y < above.y && t.kind !== 'bottom' && t.y >= vTop - 0.5 && above.y - t.y >= minH,
          );
          if (farT) {
            const inW = fitInner(above.y - farT.y);
            if (inW !== -1) {
              next = {
                top: Math.round(farT.y - stRect.top),
                bottom: undefined,
                left,
                width: fullW,
                height: count > 0 ? Math.round(above.y - farT.y) : undefined,
              };
              nextInnerWidth = inW;
              placed = true;
            }
          }
        }

        if (!placed && minH <= availH) {
          const inW = fitInner(availH);
          const fittedW = inW === -1 ? minInW : inW;
          next = placeAbove
            ? {
                top: undefined,
                bottom: Math.round(stRect.bottom - (above ? above.y : rowRect.top)),
                left,
                width: fullW,
                height: undefined,
              }
            : {
                top: Math.round((under ? under.y : rowRect.bottom) - stRect.top),
                bottom: undefined,
                left,
                width: fullW,
                height: undefined,
              };
          nextInnerWidth = fittedW;
          placed = true;
        }

        if (!placed) {
          // Window too low even at the 200 px picture-width floor: align to the pane edge on the roomier side,
          // never covering the row's own control.
          const gap = 6;
          let edgeVpTop = placeAbove ? vTop : Math.max(vTop, vBot - minH);
          const ctl = row.querySelector<HTMLElement>('.st-ctl');
          const avoidRect = ctl ? ctl.getBoundingClientRect() : rowRect;
          const panelLeft = stRect.left + left;
          if (panelLeft + fullW > avoidRect.left && panelLeft < avoidRect.right) {
            if (placeAbove && edgeVpTop + minH > avoidRect.top - gap) {
              edgeVpTop = avoidRect.top - gap - minH;
            } else if (!placeAbove && edgeVpTop < avoidRect.bottom + gap) {
              edgeVpTop = avoidRect.bottom + gap;
            }
          }
          next = {
            top: Math.round(edgeVpTop - stRect.top),
            bottom: undefined,
            left,
            width: fullW,
            height: undefined,
            maxHeight: undefined,
          };
          nextInnerWidth = minInW;
        }
      }
    }

    setPosState(prev =>
      prev.twin === nextTwin &&
      prev.style.top === next.top &&
      prev.style.bottom === next.bottom &&
      prev.style.left === next.left &&
      prev.style.width === next.width &&
      prev.style.height === next.height &&
      prev.style.maxHeight === next.maxHeight &&
      prev.style.visibility === next.visibility &&
      prev.innerWidth === nextInnerWidth &&
      prev.figureSize?.w === nextFigureSize?.w &&
      prev.figureSize?.h === nextFigureSize?.h &&
      prev.fit === nextFit &&
      prev.cut?.facts === nextCut?.facts &&
      prev.cut?.copies === nextCut?.copies
        ? prev
        : {
            twin: nextTwin,
            style: next,
            innerWidth: nextInnerWidth,
            figureSize: nextFigureSize,
            fit: nextFit,
            cut: nextCut,
          },
    );
  }, []);

  // Settle paired cards to whole-pixel row heights whenever state, fonts, or card sizes change.
  useLayoutEffect(() => {
    const cols = colsRef.current;
    if (!cols) return;
    let settling = false;
    let lastSig = '';
    const sigOf = (): string =>
      `${Math.round(cols.getBoundingClientRect().width)}:` +
      [...cols.querySelectorAll<HTMLElement>('.st-card')]
        .map(c => Math.round(c.getBoundingClientRect().height))
        .join(',');
    const run = (force = false): void => {
      if (settling) return;
      const before = sigOf();
      if (!force && before === lastSig) return;
      settling = true;
      try {
        settleCards(cols);
        lastSig = sigOf();
      } finally {
        settling = false;
      }
    };
    run(true);
    const onResize = (): void => run(true);
    window.addEventListener('resize', onResize);
    const ro = typeof ResizeObserver === 'function' ? new ResizeObserver(() => run(false)) : null;
    if (ro) {
      ro.observe(cols);
      cols.querySelectorAll<HTMLElement>('.st-card').forEach(c => ro.observe(c));
    }
    const fonts = typeof document !== 'undefined' ? document.fonts : null;
    let alive = true;
    fonts?.ready.then(() => {
      if (alive) run(true);
    });
    return () => {
      alive = false;
      window.removeEventListener('resize', onResize);
      ro?.disconnect();
    };
  }, [
    form,
    props.replays,
    props.replaysFailed,
    props.signIn,
    props.browser,
    props.fetch,
    props.epicNote,
    props.disk,
    props.dataFolder,
    props.rootNote,
    props.startup,
    props.hotkeys,
    props.capture,
    props.restore,
    props.diagnostics,
    props.updates,
    props.fileNote,
    props.helpNotes,
    props.saves,
    settings?.support,
  ]);

  useLayoutEffect(() => {
    if (!renderedKey) return;
    measurePosition(renderedKey);
    const onMove = (): void => measurePosition(renderedKey);
    // A scroll lays the panel out again and draws it in the same frame; each picture redraws at its new width itself.
    const onScroll = (): void => flushSync(() => measurePosition(renderedKey));
    window.addEventListener('resize', onMove);
    const scroller = stRef.current ? scrollParentOf(stRef.current) : null;
    scroller?.addEventListener('scroll', onScroll, {passive: true});
    const panel = panelRef.current;
    const cols = colsRef.current;
    const ro = typeof ResizeObserver === 'function' ? new ResizeObserver(onMove) : null;
    if (ro) {
      if (panel) ro.observe(panel);
      if (cols) {
        ro.observe(cols);
        cols.querySelectorAll<HTMLElement>('.st-card').forEach(c => ro.observe(c));
      }
    }
    return () => {
      window.removeEventListener('resize', onMove);
      scroller?.removeEventListener('scroll', onScroll);
      ro?.disconnect();
    };
  }, [renderedKey, measurePosition, form, props.saves, props.disk]);

  const previewBind: PreviewBind = {
    activeKey: active?.key ?? null,
    onRowEnter(key, event) {
      if (event.pointerType === 'touch' || !canHover()) return;
      clearTimers();
      if (activeRef.current !== null) {
        showPreview(key, 'hover');
      } else {
        openTimer.current = window.setTimeout(() => {
          openTimer.current = null;
          showPreview(key, 'hover');
        }, HOVER_OPEN_MS);
      }
    },
    onRowLeave(key, event) {
      if (event.pointerType === 'touch') return;
      if (openTimer.current !== null) {
        window.clearTimeout(openTimer.current);
        openTimer.current = null;
      }
      if (closeTimer.current !== null) {
        window.clearTimeout(closeTimer.current);
      }
      closeTimer.current = window.setTimeout(() => {
        closeTimer.current = null;
        if (activeRef.current?.via === 'hover' && activeRef.current.key === key) {
          setActive(null);
        }
      }, HOVER_CLOSE_MS);
    },
    onRowFocus(key) {
      clearTimers();
      showPreview(key, 'focus');
    },
    onRowBlur(key, event) {
      const next = event.relatedTarget as Node | null;
      if (next && event.currentTarget.contains(next)) return;
      if (activeRef.current?.key === key) {
        hidePreview();
      }
    },
  };

  const cards: CardsProps | null = form ? {...props, form, preview: previewBind} : null;
  const previewValues = form ? previewValuesOf(form, props.saves) : null;
  return (
    <div className="st" ref={stRef}>
      <div className="st-head">
        <h1 className="st-h1">Settings</h1>
      </div>

      {error ? (
        <div id="settings-error-bar" className="st-bar hm-problem" data-tone="problem" role="alert">
          <ToneIcon tone="problem" />
          <span className="st-bar-text">
            <span className="st-name">Your settings have a problem</span>
            <span className="st-hint" id="settings-error">
              {error}
            </span>
          </span>
          {/* the settings as text open in the player's editor (no text view in the page) */}
          <Button id="settings-error-fix" variant="primary" label="Fix settings" onClick={() => props.onOpenSettingsFile('bar')} />
          {props.fileNote?.from === 'bar' ? <NoteLine id="settings-error-msg" note={props.fileNote.note} /> : null}
        </div>
      ) : null}

      {loading || (shapes && settings === null) ? (
        <Loading shown={shapes} />
      ) : settings === null ? (
        <Card className="st-card st-state" id="settings-wait" padding={5} elevation="none" data-state="failed">
          <h2 className="st-h">Couldn't load your settings</h2>
          <p className="st-lead">Try again. If it keeps failing, close {APP_NAME} from the tray icon and open it again.</p>
          <Button id="settings-retry" variant="primary" label="Try again" onClick={props.onRetry} />
        </Card>
      ) : shapes ? (
        <Loading shown />
      ) : cards ? (
        <>
          <div className="st-cols st-paired" ref={colsRef}>
            <div className="st-col">
              <ReplayDownloadCard {...props} />
              <OverlayCard {...cards} />
              <ShortcutsCard {...cards} />
            </div>
            <div className="st-col">
              <AppCard {...cards} />
              <BackupJournalCard {...cards} />
              <HelpCard {...props} />
            </div>
          </div>
          {renderedKey && previewValues ? (
            <SettingPreviewPanel
              previewKey={renderedKey}
              currentValue={previewValues[renderedKey]}
              open={active !== null}
              twin={posState.twin}
              positionStyle={posState.style}
              innerWidth={posState.innerWidth}
              figureSize={posState.figureSize}
              fit={posState.fit}
              cut={posState.cut}
              backup={{
                info: settings?.backup_info,
                folderValue: str(form?.backup_dir),
                defaultBackup: str(settings?.default_backup),
              }}
              playSeq={playSeq}
              panelRef={panelRef}
            />
          ) : null}
        </>
      ) : (
        // the settings could not be read: what is left to change here is where Backpost looks for them, and the text
        <div className="st-cols">
          <div className="st-col">
            <ReplayDownloadCard {...props} />
            <Card className="st-card" id="app-card" padding={5} elevation="none">
              <h2 className="st-h sh">App</h2>
              <div className="st-rows">
                <FolderRow dataFolder={props.dataFolder} rootNote={props.rootNote} onChangeRoot={props.onChangeRoot} />
              </div>
              <p className="st-foot" id="settings-error-help">
                If this is not your {APP_NAME} data folder, pick the right one with Change. If it is, fix the text with Fix settings.
              </p>
            </Card>
          </div>
          <div className="st-col">
            <HelpCard {...props} />
          </div>
        </div>
      )}
    </div>
  );
}
