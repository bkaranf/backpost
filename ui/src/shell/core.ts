// What each part of the app window's controller stands on: the bridge calls (ask, need, fault), the draw of a surface
// (update, flush) and the shell's state (SH).
// controller.ts and the files that hold its parts (this one, shortcuts.ts, restore.ts, journal.ts, progress.ts) import
// each other, and the parts run first: at its top level a part must use nothing of controller.ts.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {update as mountUpdate} from '../mount';
import {type Api, call, type CallResult} from '../bridge';
import type {PageName, TabStatus} from './Shell';
import {APP_NAME} from './words';
import {chipName} from './tabStatus';
import {FORM_FIELD, setTimeForm} from '../format';
import {formChanged, redrawTimes, rootChanged} from './controller';

type A = any;

// Every bridge call goes through the wrapper (bridge.ts call); `ask` also keeps the time of each method's last good
// answer (GOOD_AT; never the answer: one can hold a sign-in code). `need` turns a failed result into a rejection, so
// each call site keeps its old then / catch shape. An answer that carries the Windows time form (`time_form`: status,
// matches, sessions, session) sets it in format.ts before its page draws; a changed form draws every page again
// (formChanged).
export const GOOD_AT: Record<string, number> = {};
// The number of the data folder the pages show (bridge.ts DataChange). The first answer with a higher number, whichever
// call brings it, moves the pages to the new folder (rootChanged). An answer about the data folder (OF_FOLDER) that was
// asked before that is dropped: `ask` then never settles, so nothing that waits for it runs. rootChanged frees what
// waited and asks the new folder.
export const ROOT = {change: 0};
const OF_FOLDER = new Set<keyof Api>(['latest_report', 'matches', 'match', 'match_stats', 'live_match', 'sessions', 'session',
  'session_progress', 'progress', 'progress_stats', 'progress_trend', 'checks', 'replays_status', 'settings',
  'save_settings', 'set_target_rank', 'apply_bindings', 'data_folder', 'choose_backup_folder', 'choose_replay_folder',
  'choose_replay_download_folder',
  'roster', 'pick_account', 'set_accounts', 'journal_today', 'journal_save',
  'journal_add_name', 'journal_rename_name', 'journal_remove_name', 'journal_stats', 'journal_past',
  'restore_list', 'restore_look_in']);
// The writes into the data folder, and the download for it, carry the page's number, so the app refuses one that comes
// after a change the page has not heard of. No number is the folder of the app's start.
const FOLDER_WRITE = new Set<keyof Api>(['save_settings', 'set_target_rank', 'apply_bindings', 'choose_backup_folder',
  'choose_replay_folder', 'choose_replay_download_folder', 'pick_account', 'set_accounts', 'journal_save',
  'journal_add_name', 'journal_rename_name', 'journal_remove_name', 'replays_fetch_now', 'restore_backup']);
let formSeen = false;  // an answer brought the engine's form once (the first one is no change: nothing is drawn yet)
export function ask<K extends keyof Api>(name: K, ...args: Parameters<Api[K]>): Promise<CallResult<Awaited<ReturnType<Api[K]>>>> {
  const change = ROOT.change;
  const sent = (change && FOLDER_WRITE.has(name) ? [...args, change] : args) as Parameters<Api[K]>;
  return call(name, ...sent).then(res => {
    const now: unknown = res.ok && res.data && typeof res.data === 'object' ? (res.data as A).data_change : null;
    if (typeof now === 'number' && now > ROOT.change) { ROOT.change = now; rootChanged(); }
    if (change !== ROOT.change && OF_FOLDER.has(name)) return new Promise<typeof res>(() => {});
    const ok = res.ok && !(res.data && typeof res.data === 'object' && (res.data as A).ok === false);
    if (ok) GOOD_AT[name] = Date.now();
    const data = res.ok ? (res.data as A) : null;
    if (data && typeof data === 'object' && FORM_FIELD in data) {
      const changed = setTimeForm(data[FORM_FIELD]);
      const first = !formSeen;
      formSeen = true;
      if (changed && !first) setTimeout(formChanged, 0);  // after this answer's own draw
      else if (changed) setTimeout(redrawTimes, 0);
    }
    return res;
  });
}
// A failed call reaches a catch as a BridgeFail (the wrapper has logged it). Any other error in a catch is a fault of
// the draw code after the call: `fault(name)` logs it once per function name to console.error and changes nothing else.
class BridgeFail extends Error {}
export function need<T>(res: CallResult<T>): T {
  if (!res.ok) throw new BridgeFail(res.kind);
  return res.data;
}
const FAULTS = new Set<string>();
export const fault = (name: string) => (err: unknown): void => {
  if (err instanceof BridgeFail || FAULTS.has(name)) return;
  FAULTS.add(name);
  let text = 'unreadable error';
  try { text = err instanceof Error ? `${err.name}: ${err.message}` : String(err); } catch { /* keeps the default */ }
  console.error(`controller ${name}: ${text}`);
};
export const askAction = (name: string): Promise<unknown> => (ask as A)(name).then(need);

// A surface of a page that is not shown (or of a hidden window) is not drawn; its props wait in HELD and the page
// draws them when it shows (flush), in the same commit as the page change. A surface of another page is first drawn
// on that page's first show, with the newest props held for it. Every draw of controller.ts and its parts goes through
// this update (mount.ts update for the rest, the shell among them). The shell is drawn only when its props changed
// (drawShell).
const PAGE_OF: Record<string, PageName> = {'match-card': 'home', 'home-setup': 'home', 'home-session': 'home',
  'home-recent': 'home', session: 'session', progress: 'progress', journal: 'journal',
  'matches-list': 'matches', 'matches-rail': 'matches', 'match-view': 'matches', setup: 'setup', settings: 'settings'};
export const HELD: Record<string, object> = {};
// The surfaces drawn once: a surface of the page shown gets its first frame at once, also in a hidden window (start())
export const DRAWN = new Set<string>();
// The window is hidden: the document says so (minimised; the tray, where app.py hides the WebView2 control), or the host
// said so through window.backpostHostShown (app.py's fallback when it cannot reach the control).
let hostHidden = false;
// The host's word comes in through a function: a file cannot assign a `let` that it imports.
export const setHostHidden = (hidden: boolean): void => { hostHidden = hidden; };
export const pageHidden = (): boolean => document.hidden || hostHidden;
// The 5 s poll handed Home's surfaces their props again with no change check, so each poll drew them again. Now
// a surface is drawn only when its props changed: SIG holds the data of the props each surface last got (JSON: the
// functions drop out, as drawShell's check). Props that JSON cannot write (a cycle) are always handed over.
export const SIG: Record<string, string> = {};
export function handOver(id: string, props: object): void {
  let sig: string | null;
  try {
    sig = JSON.stringify(props);
  } catch {  // silent: a cycle: no signature, the props are handed over as before
    sig = null;
  }
  if (sig !== null && SIG[id] === sig) return;
  if (sig === null) delete SIG[id]; else SIG[id] = sig;
  mountUpdate(id, props);
}
export function update(id: string, props: object): void {
  const page = PAGE_OF[id];
  if (page && (page !== SH.page || (DRAWN.has(id) && pageHidden()))) { HELD[id] = props; return; }
  delete HELD[id];
  DRAWN.add(id);
  handOver(id, props);
}
export function flush(page: PageName): void {
  Object.keys(HELD).forEach(id => { if (PAGE_OF[id] === page) { const props = HELD[id]!; delete HELD[id]; DRAWN.add(id); handOver(id, props); } });
}

// The band's six tabs (Home, Session, Matches, Progress, Journal, Setup) and the gear drive the pages. Every page but
// Settings is a tab and lights its own; with Settings open no tab is selected and the gear has aria-current="page".
export const SH = {
  page: 'home' as PageName,
  split: false,
  status: {ok: false, tone: 'busy', why: '', text: 'Starting', small: '', on: true,
    name: chipName(true, 'Starting'), busy: true} as TabStatus | null,
  maximized: false,
  paneTop: 0,
  listTop: 0,
};

export const NO_ANSWER = `${APP_NAME} did not answer. Try again.`;
