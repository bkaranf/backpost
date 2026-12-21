// The app window's controller (it replaces backpost/static/app/app.js). It owns the poll, the state and every
// bridge call, and hands each surface one props object (update(id, props), ui/src/mount.ts). The shell itself is the
// surface "shell" (Shell.tsx): the band (tabs, status chip, gear), message bars and the page frames. Nothing here builds
// markup: every string from data reaches the page as React text. Nothing here focuses an element or the window on
// its own; only a user's click (a message-bar action) moves the page.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {update as mountUpdate} from '../mount';
import {screenChanged} from '../loading';
import {bridgeUp, call, replayDownloadOf, type Api, type CallResult, type JournalField} from '../bridge';
import type {Bar, LiveCard, PageName, ShellProps, TabStatus} from './Shell';
import type {CardState} from '../surfaces/MatchCard';
import {APP_NAME, DB_STOP_STATES, DOWNLOAD, EPIC_ONLY_TITLE, type DbAction, type DbStop, FALLBACK_TEXT, barTextOn, dataFolderProblem, dataFolderText, dbStop, stopText} from './words';
import {setupVerdict} from './setupVerdict';
import {CHIP_SETUP_NEEDED, chipName, tabStatus} from './tabStatus';
import {goalFacts} from './goalFacts';
import {savedWord} from './saveWord';
import {rowShown} from '../surfaces/Matches';
import {FORM_FIELD, clock, setTimeForm} from '../format';
import {NEXT_DAY} from '../surfaces/journalLogic';  // The next session's entry (journal.NEXT_KEY)
import {sameValue} from '../surfaces/Hotkeys';  // Two shortcut values are one (the engine's hotkeys.same)

type A = any;

// Every bridge call goes through the wrapper (bridge.ts call); `ask` also keeps each method's last good data and
// time (LAST) and whether its last call failed (FAILS). `need` turns a failed result into a rejection, so each call
// site keeps its old then / catch shape. An answer that carries the Windows time form (`time_form`: status,
// matches, sessions, session) sets it in format.ts before its page draws; a changed form draws every page
// again (formChanged).
const LAST: Record<string, {data: unknown; at: number}> = {};
const FAILS: Record<string, boolean> = {};
let formSeen = false;  // an answer brought the engine's form once (the first one is no change: nothing is drawn yet)
function ask<K extends keyof Api>(name: K, ...args: Parameters<Api[K]>): Promise<CallResult<Awaited<ReturnType<Api[K]>>>> {
  return call(name, ...args).then(res => {
    const ok = res.ok && !(res.data && typeof res.data === 'object' && (res.data as A).ok === false);
    if (ok) { LAST[name] = {data: res.data, at: Date.now()}; FAILS[name] = false; } else FAILS[name] = true;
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
function need<T>(res: CallResult<T>): T {
  if (!res.ok) throw new BridgeFail(res.kind);
  return res.data;
}
const FAULTS = new Set<string>();
const fault = (name: string) => (err: unknown): void => {
  if (err instanceof BridgeFail || FAULTS.has(name)) return;
  FAULTS.add(name);
  let text = 'unreadable error';
  try { text = err instanceof Error ? `${err.name}: ${err.message}` : String(err); } catch { /* keeps the default */ }
  console.error(`controller ${name}: ${text}`);
};
const askAction = (name: string): Promise<unknown> => (ask as A)(name).then(need);

// A surface of a page that is not shown (or of a hidden window) is not drawn; its props wait in HELD and the page
// draws them when it shows (flush), in the same commit as the page change. A surface of another page is first drawn
// on that page's first show, with the newest props held for it. Every draw below goes through this update (mount.ts
// update for the rest, the shell among them). The shell is drawn only when its props changed (drawShell).
const PAGE_OF: Record<string, PageName> = {'match-card': 'home', 'home-setup': 'home', 'home-session': 'home',
  'home-recent': 'home', session: 'session', progress: 'progress', journal: 'journal',
  'matches-list': 'matches', 'matches-rail': 'matches', 'match-view': 'matches', setup: 'setup', settings: 'settings'};
const HELD: Record<string, object> = {};
// The surfaces drawn once: a surface of the page shown gets its first frame at once, also in a hidden window (start())
const DRAWN = new Set<string>();
// The window is hidden: the document says so (minimised; the tray, where app.py hides the WebView2 control), or the host
// said so through window.backpostHostShown (app.py's fallback when it cannot reach the control).
let hostHidden = false;
const pageHidden = (): boolean => document.hidden || hostHidden;
// The 5 s poll handed Home's surfaces their props again with no change check, so each poll drew them again. Now
// a surface is drawn only when its props changed: SIG holds the data of the props each surface last got (JSON: the
// functions drop out, as drawShell's check). Props that JSON cannot write (a cycle) are always handed over.
const SIG: Record<string, string> = {};
function handOver(id: string, props: object): void {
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
function update(id: string, props: object): void {
  const page = PAGE_OF[id];
  if (page && (page !== SH.page || (DRAWN.has(id) && pageHidden()))) { HELD[id] = props; return; }
  delete HELD[id];
  DRAWN.add(id);
  handOver(id, props);
}
function flush(page: PageName): void {
  Object.keys(HELD).forEach(id => { if (PAGE_OF[id] === page) { const props = HELD[id]!; delete HELD[id]; DRAWN.add(id); handOver(id, props); } });
}
const RUNNING: Record<string, 1> = {starting: 1, watching: 1, restarting: 1};
// The database stop states are terminal too: the Setup row reads Problem and the error bar shows
const BAD: Record<string, 1> = {locked: 1, config_error: 1, crashed: 1};
DB_STOP_STATES.forEach(state => { BAD[state] = 1; });
// The database stop states (words.ts dbStop): plain words and one action each, no raw engine line
let action: string | null = null;
let dbNow: DbStop | null = null;
let lastStatus: A = null;
function runDb(a: DbAction): void {
  if (!bridgeUp()) return;
  if (a === 'restart') askAction('restart').then(poll, () => {});
  else if (a === 'update') ask('restart_to_update').then(need).then(poll, () => {});
  else ask('open_folder', a === 'open_backup' ? 'backup' : 'data').then(need).catch(fault('open_folder'));
}

// The band's five tabs (Home, Session, Matches, Progress, Setup) and the gear drive the pages. Every page but
// Settings is a tab and lights its own; with Settings open no tab is selected and the gear is expanded.
const SH = {
  page: 'home' as PageName,
  split: false,
  status: {ok: false, tone: 'busy', why: '', text: 'Starting', small: '', on: true,
    name: chipName(true, 'Starting'), busy: true} as TabStatus | null,
  maximized: false,
  paneTop: 0,
};
// The journal's state (the functions: the journal block before `go`). Declared here, before the first drawShell.
// JR: the Setup card. `chain` runs the saves one after another (pywebview answers on threads of its own); `seq` the
// newest save, whose answer alone is drawn; `at` the time of the last journal_today ask; `rl` Rocket League's last
// running state. JS: the Progress section; `wish` the playlist and range its answer is for, `flying` the one asked.
// `reminders` is unknown (null) until the settings or a journal answer say it; no reminder is drawn until then.
// `enabled` (the Journal switch) is unknown (null) until an answer says it; the tab shows until then.
const JR: A = {status: 'loading', entry: null, names: [], moods: null, lastSleep: null, dot: false, reminders: null,
  enabled: null, saveFault: false, nameNote: null, chain: Promise.resolve(), seq: 0, at: 0, rl: null, asking: false};
const JS: A = {status: 'loading', data: null, busy: false, group: 'mood', flying: false, again: false};
let shellSig = '', shellHeld = false;
function drawShell(): void {
  if (pageHidden()) { shellHeld = true; return; }
  shellHeld = false;
  const props: ShellProps = {
    page: SH.page, split: SH.split, status: SH.status, maximized: SH.maximized, bars: barsOf(SH.page),
    setup: setupVerdict(HS.checks, HS.replays),  // Setup tab's own verdict only
    // Journal tab's yellow dot when reminders are on; no tab and no dot while the Journal is off
    journal: JR.enabled !== false,
    journalDot: !!(JR.enabled !== false && JR.dot && JR.reminders === true),
    paneTop: SH.paneTop,
    // A lost match has no live rows or goals: the card shows its facts, no details below it
    live: latestLive && latestLiveOpen && latestLive.lost !== true ? liveCard(latestLive) : null, text: liveText(),
    onGo: go, onGear: () => go(SH.page === 'settings' ? 'home' : 'settings'), onWindow: windowControl,
    onSwitch: switchOnOff,  // The status chip is the On/Off button
  };
  const sig = JSON.stringify(props);  // the data only (functions drop out): unchanged props are not handed again
  if (sig === shellSig) return;
  shellSig = sig;
  update('shell', props);
}
function showPage(name: PageName): void {
  // Leaving Settings drops its pending shortcut changes, refusals, Applied mark and the Restore outcome
  // (every page change comes through here: go(), the tab bar, the bars' Open Setup)
  if (SH.page === 'settings' && name !== 'settings') dropSettingsEdits();
  if (SH.page === 'session' && name !== 'session') { clearTimeout(SX.timer); SX.timer = 0; }
  SH.page = name;
  flush(name);
  drawShell();
  if (name === 'setup' || name === 'settings') loadReplays();  // Once per visit
  if (name === 'setup') loadRoster();  // The Your account card
  if (name === 'setup') runChecks();  // The checks run on each visit (no Run checks button)
  if (name === 'setup') loadJournal();  // The Journal card
}

// ---- Matches: the table when no match is open; the rail beside the match when one is
const MX: A = {list: null, listError: null, cursor: null, hasMore: false, moreLoading: false, moreError: false,
  listGen: 0, topGen: 0, moreGen: 0, pages: 0,
  sel: null, liveSel: null, liveAsking: false, detail: null, detailId: null, tab: 'overview',
  loading: false, error: '', mode: '', q: '', seq: 0, reveal: false, band: null, bandAsk: false};
// MX.band is the rank picked on the match view's "Compare with" row (a slug; null: your own rank). It holds
// while the app runs, over Newer, Older, the tabs and Matches; openMatch never resets it. MX.bandAsk is true from a
// pick until its answer lands (the row's dot shows the clicked rank meanwhile).
// Each match and match_stats call sends the pick as its second argument only when one is set: your own rank sends the
// game id alone (the engine reads an absent band as your rank), as the calls did before.
// A match that opens is owed a look at the playlist filter once (MX.reveal). When the held list holds its row
// and the filter hides it, the filter goes to "All", so the rail beside the match has its row, marked.
function revealOpen(): void {
  if (!MX.reveal) return;
  if (!MX.mode) { MX.reveal = false; return; }
  const hit = MX.liveSel
    ? listRows().find(r => r.row.replay === false && guidKey(r.row.match_guid) === MX.liveSel)
    : MX.sel ? listRows().find(r => r.row.replay !== false && r.row.game_id != null && Number(r.row.game_id) === MX.sel) : undefined;
  if (!hit) return;
  MX.reveal = false;
  if (!rowShown(hit.row, MX.mode)) MX.mode = '';
}
// The empty-state strings are the overlay's (debrief.EMPTY), read from the Api; a response without the key keeps the
// previous map. Stats only: the app reads facts and these fixed strings, no line of advice.
let EMPTY: A = {};
function takeEmpty<T>(r: T): T {
  const x = r as A;
  if (x && x.empty && typeof x.empty === 'object') EMPTY = x.empty;
  takeText(x && x.latest);
  takeText(x);
  return r;
}
const vstr = (v: A, key: string): string => (v && typeof v[key] === 'string' && v[key] ? v[key] : '');
const none = (key: string): string => vstr(EMPTY, key);
// The report sentences are debrief.TEXT; a game's own sentences travel with its data
const TEXT: Record<string, string> = {}, PER_GAME: Record<string, 1> = {clean_sheet: 1};
function takeText(r: A): void {
  if (!r || !r.text || typeof r.text !== 'object') return;
  Object.keys(r.text).forEach(k => { if (!PER_GAME[k]) TEXT[k] = r.text[k]; });
}
function fill(template: string, values?: Record<string, unknown>): string {
  return template.replace(/\{(\w+)\}/g, (all, name: string) => (values && values[name] != null ? String(values[name]) : all));
}
const T = (key: string, values?: Record<string, unknown>): string => fill(String(TEXT[key] || ''), values);
const dots = (text: unknown): string[] => String(text == null ? '' : text).split(' · ');
const liveText = () => ({tag_for: T('tag_for'), tag_against: T('tag_against'), no_goals: none('no_goals')});

function matchesMode(mode: string): void { MX.reveal = false; MX.mode = mode; drawMatches(); }
function matchesQuery(q: string): void { MX.q = q; drawMatches(); }
// A live-only match (no replay read) opens in the match pane like any match, from the table, the
// rail, Session and the overlay's chord; the data is its list row (no extra call). MX.liveSel holds its guid.
const guidKey = (guid: unknown): string => String(guid || '').replace(/-/g, '').toUpperCase();
/** Every list row, newest first, with its session label. */
function listRows(): {row: A; session: string}[] {
  const out: {row: A; session: string}[] = [];
  ((MX.list && MX.list.sessions) || []).forEach((s: A) => (s.rows || []).forEach((row: A) => out.push({row, session: String(s.label || '')})));
  return out;
}
const rowKey = (row: A): string => (row.replay === false ? 'live-' + row.match_guid : 'g' + row.game_id);
/** The game of the open live-only match once its replay is read (the list then holds a replay row with its guid and
 * no live row: matches.match_list): the pane moves to that game. True when it moved. */
function liveToGame(): boolean {
  if (!MX.liveSel) return false;
  const hit = listRows().find(r => r.row.replay !== false && r.row.game_id != null && guidKey(r.row.match_guid) === MX.liveSel);
  if (!hit) return false;
  openMatch(hit.row.game_id, 'overview', MX.reveal);  // the same match: its owed look goes with it, nothing new
  return true;
}
function openLiveMatch(guid: unknown): void {
  const key = guidKey(guid);
  if (!key) return;
  const same = SH.page === 'matches' && SH.split && MX.liveSel === key;
  if (!same) MX.reveal = true;
  MX.liveSel = key;
  if (liveToGame()) return;  // a held list already has its replay: the game itself
  showPage('matches');
  MX.seq++;  // an answer still on its way for a replay game is not drawn
  MX.sel = null; MX.liveSel = key; MX.loading = false; MX.error = '';
  SH.split = true;
  SH.paneTop++;  // the pane opens at its top, as a game's does
  drawShell();
  revealOpen();
  drawMatches();
  if (!liveOf()) askLive(key); else drawMatchView();
}
/** The list asked again for a live-only match the held list does not hold (none yet, or a match that ended after it
 * was read: Session and the overlay's chord name such matches): the pane shows its loading state until the answer,
 * then the match, its game (liveToGame) or the failed state. */
function askLive(key: string): void {
  MX.liveAsking = true;
  drawMatchView();
  void loadList().then(() => {
    MX.liveAsking = false;
    if (MX.liveSel === key && SH.page === 'matches' && !liveToGame()) drawMatchView();
  });
}
/** A list key from the pane's Newer and Older: "g<id>" opens the game, "live-<guid>" the live-only match. */
function openKey(key: string): void {
  if (key.startsWith('live-')) openLiveMatch(key.slice(5)); else openMatch(key.slice(1), MX.tab);
}
function liveOf(): A {
  if (!MX.liveSel) return null;
  const rows = listRows();
  const at = rows.findIndex(r => r.row.replay === false && guidKey(r.row.match_guid) === MX.liveSel);
  if (at < 0) return null;
  const at1 = rows[at - 1], at2 = rows[at + 1];
  return {row: rows[at]!.row, session: rows[at]!.session, newer: at1 ? rowKey(at1.row) : null, older: at2 ? rowKey(at2.row) : null};
}
function sameSession(a: A, b: A): boolean {
  const aRows: A[] = (a && a.rows) || [];
  const bRows: A[] = (b && b.rows) || [];
  const aIds = new Set<number>();
  const aGuids = new Set<string>();
  for (const r of aRows) {
    if (r.game_id != null) aIds.add(Number(r.game_id));
    const g = guidKey(r.match_guid);
    if (g) aGuids.add(g);
  }
  for (const r of bRows) {
    if (r.game_id != null && aIds.has(Number(r.game_id))) return true;
    const g = guidKey(r.match_guid);
    if (g && aGuids.has(g)) return true;
  }
  return Boolean(
    a && b && a.label === b.label && a.span === b.span && Boolean(a.session) === Boolean(b.session) &&
    aRows.length > 0 && bRows.length > 0 &&
    aRows[aRows.length - 1]?.played_at === bRows[bRows.length - 1]?.played_at,
  );
}
function drawMatches(): void {
  // No live words here; the match pane takes them (liveText)
  const props = {list: MX.list, error: MX.listError || '', mode: MX.mode, q: MX.q, sel: MX.sel, selLive: MX.liveSel,
    hasMore: !!MX.hasMore, moreLoading: !!MX.moreLoading, moreError: !!MX.moreError,
    onGame: openMatch, onLive: openLiveMatch, onRailLive: openLiveMatch, onMode: matchesMode, onQuery: matchesQuery, onTable: showTable,
    onRetry: () => { void loadList(true); }, onLoadMore: loadMore, onMoreRetry: loadMore};
  update('matches-list', props);
  update('matches-rail', props);
}
function loadList(reset = false): Promise<void> {
  if (!bridgeUp()) return Promise.resolve();
  const merge = !reset && !!MX.list && (MX.pages > 1 || MX.moreLoading);
  const gen = merge ? MX.listGen : ++MX.listGen;
  const topGen = ++MX.topGen;
  if (!merge) {
    MX.moreGen++;
    MX.moreLoading = false;
    MX.moreError = false;
  }
  // An open live-only match follows the new list: its game once the replay is read, else its row redrawn
  // (only on Matches: the Matches tab itself opens the table, so another page never jumps there)
  const shown = (): void => { revealOpen(); drawMatches(); renderHomeRecent(); if (MX.liveSel && SH.page === 'matches' && !liveToGame()) drawMatchView(); };
  return ask('matches').then(need).then((r: A) => {
    if (MX.listGen !== gen || MX.topGen !== topGen) return;
    takeEmpty(r);
    if (r && r.ok) {
      const freshSessions: A[] = Array.isArray(r.sessions) ? r.sessions : [];
      if (merge && MX.list && Array.isArray(MX.list.sessions)) {
        const kept = MX.list.sessions.filter((old: A) => !freshSessions.some((fresh: A) => sameSession(old, fresh)));
        if (kept.length > 0 || MX.moreLoading) {
          MX.list = {
            ...r,
            sessions: [...freshSessions, ...kept],
            has_more: MX.hasMore,
            next_cursor: MX.cursor,
          };
          MX.listError = null;
          shown();
          return;
        }
      }
      MX.list = r;
      MX.listError = null;
      MX.cursor = typeof r.next_cursor === 'string' && r.next_cursor ? r.next_cursor : null;
      MX.hasMore = Boolean(r.has_more && MX.cursor);
      MX.pages = 1;
    } else MX.listError = (r && r.error) || 'Matches could not be loaded. Try again.';
    shown();
  }).catch(() => { if (MX.listGen !== gen || MX.topGen !== topGen) return; MX.listError = 'Matches could not be loaded. Try again.'; shown(); });
}
function loadMore(): void {
  if (!bridgeUp() || !MX.list || !MX.hasMore || !MX.cursor || MX.moreLoading) return;
  const gen = MX.listGen;
  const moreGen = ++MX.moreGen;
  const cursor = MX.cursor;
  MX.moreLoading = true;
  MX.moreError = false;
  drawMatches();
  ask('matches', cursor).then(need).then((r: A) => {
    if (MX.listGen !== gen || MX.moreGen !== moreGen || MX.cursor !== cursor) return;
    MX.moreLoading = false;
    if (r && r.ok && Array.isArray(r.sessions)) {
      const existing: A[] = MX.list.sessions || [];
      const added = r.sessions.filter((s: A) => !existing.some((old: A) => sameSession(old, s)));
      const rawNext = typeof r.next_cursor === 'string' && r.next_cursor ? r.next_cursor : null;
      const nextCursor = rawNext && rawNext !== cursor ? rawNext : null;
      const hasMore = Boolean(r.has_more && nextCursor);
      MX.list = {
        ...MX.list,
        sessions: [...existing, ...added],
        has_more: hasMore,
        next_cursor: nextCursor,
      };
      MX.cursor = nextCursor;
      MX.hasMore = hasMore;
      MX.pages = Math.max(1, MX.pages) + 1;
      MX.moreError = false;
    } else {
      MX.moreError = true;
    }
    drawMatches();
  }).catch(() => {
    if (MX.listGen !== gen || MX.moreGen !== moreGen || MX.cursor !== cursor) return;
    MX.moreLoading = false;
    MX.moreError = true;
    drawMatches();
  });
}
function showTable(): void {
  MX.reveal = false;
  MX.sel = null;
  MX.liveSel = null;
  SH.split = false;
  drawShell();
  drawMatches();
}
function openMatches(): void { showPage('matches'); showTable(); void loadList(true); }

// The match view. MX keeps the open game, its answer and the tab.
const MATCH_FAILED = "Couldn't open this match.";
function matchTab(tab: string): void { MX.tab = tab; drawMatchView(); if (tab === 'stats') loadStats(MX.sel); }
// Newer / Older keep the open tab, so a player reads one tab match by match
function matchNear(id: number): void { openMatch(id, MX.tab); }
// On an open match, Left / Right is Newer / Older (the buttons' order), Esc goes back to the list. Not while a
// field, a picker or an editable takes the key, and not with a modifier (those keys are the field's or the system's).
function matchKeys(event: KeyboardEvent): void {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (SH.page !== 'matches' || (!MX.sel && !MX.liveSel)) return;
  const at = event.target as HTMLElement | null;
  if (at && (at.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(at.tagName))) return;
  if (event.key === 'Escape') { event.preventDefault(); showTable(); return; }
  if (MX.liveSel) {  // Newer / Older beside a live-only match walk the list
    const live = liveOf();
    const key = !live ? null : event.key === 'ArrowLeft' ? live.newer : event.key === 'ArrowRight' ? live.older : null;
    if (key) { event.preventDefault(); openKey(key); }
    return;
  }
  const hero = MX.detail && MX.detailId === MX.sel && MX.detail.hero;
  const id = !hero ? 0 : event.key === 'ArrowLeft' ? Number(hero.newer) : event.key === 'ArrowRight' ? Number(hero.older) : 0;
  if (!id) return;
  event.preventDefault();
  matchNear(id);
}
function matchRetry(): void { if (MX.liveSel) { askLive(MX.liveSel); return; } openMatch(MX.sel, MX.tab); }
function drawMatchView(): void {
  const live = liveOf();
  // A live-only guid the list does not hold (yet): loading while the list loads, else the failed state
  const liveMissing = !!MX.liveSel && !live;
  update('match-view', {id: MX.sel, detail: MX.detail && MX.detailId === MX.sel ? MX.detail : null,
    live, liveText: liveText(), onKey: openKey,
    loading: liveMissing ? MX.liveAsking || (!MX.list && !MX.listError) : !!MX.loading && !(MX.detail && MX.detailId === MX.sel),
    error: liveMissing ? (!MX.liveAsking && (MX.list || MX.listError) ? MATCH_FAILED : '') : MX.error || '', tab: MX.tab,
    text: {no_replay: none('no_replay')},
    stats: {data: MS.id === MX.sel ? MS.data : null, loading: MS.id === MX.sel && MS.loading, error: MS.id === MX.sel ? MS.error : ''},
    onTab: matchTab, onOpen: matchNear, onRetry: matchRetry, onTable: showTable,
    onStatsRetry: () => loadStats(MX.sel, true),
    replayDownload: replayDownloadOf(HS.replays),
    rankPick: MX.bandAsk ? (MX.band ?? MX.detail?.rank?.own ?? null) : null, onRank: pickMatchRank});
}
/** A rank of the match view's "Compare with" row. The dot moves at once; the old numbers stay until the
 * answer for the rank draws (no loading shapes, the pane keeps its scroll place). Your own rank clears the pick. */
function pickMatchRank(band: string): void {
  const rank = MX.detail?.rank;
  if (!rank || MX.detailId !== MX.sel) return;
  const next = band === rank.own ? null : band;
  const showing = MX.bandAsk ? (MX.band ?? rank.own) : rank.used;
  if ((next ?? rank.own) === showing) return;
  MX.band = next;
  MX.bandAsk = true;
  drawMatchView();
  const id = MX.sel;
  const seq = ++MX.seq;
  const back = (): void => {
    if (seq !== MX.seq) return;
    MX.bandAsk = false;
    const used = MX.detail?.rank;
    MX.band = used && used.used !== used.own ? used.used : null;
    drawMatchView();
    if (MS.id === id && MS.band !== MX.band && (MS.data || MS.loading)) loadStats(id);  // All stats follows the row back
  };
  (MX.band ? ask('match', id, MX.band) : ask('match', id)).then(need).then((d: A) => {
    if (seq !== MX.seq) return;
    if (!d || !d.ok) { back(); return; }
    MX.detail = d;
    MX.bandAsk = false;
    drawMatchView();
  }).catch(back);
  if (MS.id === id && (MS.data || MS.loading)) loadStats(id);
}
/** owed: from liveToGame, the live-only match's owed look as it stands; else a new open (not the match already open
 * and showing on Matches) is owed one. */
function openMatch(rawId: unknown, tab?: string, owed?: boolean): void {
  const id = Number(rawId);
  if (!id) return;
  const same = SH.page === 'matches' && SH.split && MX.sel === id && !MX.liveSel;
  if (owed !== undefined) MX.reveal = owed;
  else if (!same) MX.reveal = true;
  showPage('matches');
  MX.sel = id;
  MX.liveSel = null;
  MX.tab = tab || 'overview';
  MX.error = '';
  MX.loading = true;
  MX.bandAsk = false;
  SH.split = true;
  drawShell();
  revealOpen();
  drawMatches();
  drawMatchView();
  if (!bridgeUp()) {  // A '#match/<id>' route before the api is ready opens once it is
    window.addEventListener('pywebviewready', () => { if (MX.sel === id) openMatch(id, tab); }, {once: true});
    return;
  }
  if (!MX.list) void loadList();
  const seq = ++MX.seq;
  (MX.band ? ask('match', id, MX.band) : ask('match', id)).then(need).then((d: A) => {
    if (seq !== MX.seq) return;
    MX.loading = false;
    takeEmpty(d);
    if (!d || !d.ok) { MX.error = (d && d.error) || MATCH_FAILED; drawMatchView(); return; }
    MX.detail = d;
    MX.detailId = id;
    drawMatchView();
    SH.paneTop++;
    drawShell();
    if (MX.tab === 'stats') loadStats(id);
  }).catch(() => {
    if (seq !== MX.seq) return;
    MX.loading = false;
    MX.error = MATCH_FAILED;
    drawMatchView();
  });
}

// The All stats tab's answer (Api.match_stats) for one game, asked when the tab opens; kept while that game is open.
// The answer is good for one rank (MS.band, the pick it was asked with). A new rank for the same match
// reloads quietly: the held answer stays drawn (no loading shapes) until the new one replaces it.
const MS: A = {id: null, data: null, loading: false, error: '', seq: 0, band: null};
function loadStats(rawId: unknown, again = false): void {
  const id = Number(rawId);
  if (!id || !bridgeUp()) return;
  const band = MX.band;
  if (MS.id === id && !again && MS.band === band && (MS.data || MS.loading)) return;
  const quiet = MS.id === id && !!MS.data && !again;
  const seq = ++MS.seq;
  MS.id = id; MS.band = band; MS.error = '';
  if (quiet) MS.loading = false; else { MS.data = null; MS.loading = true; }
  drawMatchView();
  (band ? ask('match_stats', id, band) : ask('match_stats', id)).then(need).then((r: A) => {
    if (seq !== MS.seq) return;
    MS.loading = false;
    if (r && r.ok) MS.data = r; else { MS.data = null; MS.error = (r && r.error) || 'failed'; }
    drawMatchView();
  }).catch(() => {
    if (seq !== MS.seq) return;
    MS.loading = false;
    MS.data = null;
    MS.error = 'failed';
    drawMatchView();
  });
}
// While the open match's stored detail is being rebuilt (detail_state "pending"), each 5 s poll asks for
// the match again, quietly (no loading state); the parts fill in when the answer says "ready". The poll stops while
// the window is hidden, so this does too.
let detailAsking = false;
function refreshPendingMatch(): void {
  const id = MX.sel;
  if (detailAsking || SH.page !== 'matches' || !id || MX.detailId !== id || !MX.detail || MX.detail.detail_state !== 'pending') return;
  detailAsking = true;
  const band = MX.band;
  (band ? ask('match', id, band) : ask('match', id)).then(need).then((d: A) => {
    detailAsking = false;
    if (MX.sel !== id || MX.detailId !== id || MX.loading || band !== MX.band || MX.bandAsk || !d || !d.ok) return;
    MX.detail = d;
    drawMatchView();
  }).catch(() => { detailAsking = false; });
}

// One route, '#match/<id>': the tray's "Open latest match", the overlay's chord and Home's latest card
function openRoute(raw: unknown): void {
  const id = Number(raw);
  if (!id) { openMatches(); return; }
  openMatch(id, 'overview');
  if (MX.list) void loadList();
}
function routeHash(): void {
  const m = /^#match\/(\d+)$/.exec(location.hash || '');
  if (m) openRoute(+m[1]!);
}
// The overlay's report chord on a live-only match: Home's latest-live card when it is that match, else the
// match pane with that match (its replay report comes later)
function openLive(guid: unknown): void {
  const key = String(guid || '').replace(/-/g, '').toUpperCase();
  if (!key) { openMatches(); return; }
  if (latestLive && String(latestLive.match_guid || '').replace(/-/g, '').toUpperCase() === key) {
    latestLiveOpen = true;
    showPage('home');
    renderLatest(latestResult);
    return;
  }
  openLiveMatch(key);  // In the match pane, like any match (a match the held list lacks: the list is asked again)
}

// The details of a live-only match on Home's latest card (the Matches table draws its own, Matches.tsx)
function liveCard(c: A): LiveCard {
  const rows = Array.isArray(c.live_metrics) ? c.live_metrics : [];
  const head = c.live_headline || {};
  const opp = c.team === 'blue' ? 'orange' : c.team === 'orange' ? 'blue' : '';
  return {
    stats: rows.map((m: A) => ({label: String(m.label ?? ''), value: String(m.value ?? ''),
      // The reference and the signed gap; no trailing 'below' word or 'N vs M' text
      parts: [[m.ref_label, m.ref].filter(x => x != null && x !== '').join(' ')].concat(
        dots(m.delta).filter(x => x && !/^(below|above)$/.test(x) && !/ vs /.test(x))).filter(Boolean),
      bar: m.bar == null && m.tick == null ? null : Number(m.bar) || 0, tick: m.tick == null ? null : Number(m.tick)})),
    line: String(head.line || ''), sub: head.sub ? dots(head.sub) : [],
    // null: the goals are not known (matches.live_fields), which is not a match with no goal
    goals: !Array.isArray(c.goals_live) ? null : c.goals_live.map((g: A) => {
      const kind = g.kind === 'for' ? 'for' : 'against';
      return {kind, side: kind === 'for' ? (opp ? String(c.team) : '') : opp,
        clock: String(g.clock == null ? '' : g.clock).replace(/ left$/, ''), scorer: String(g.scorer || ''),
        facts: goalFacts(g)};  // "81 km/h" with a no-break space
    }),
  };
}

// ---- Session page: one Rocket League run, polled every 2 s while it plays or is analysed
const SX: A = {id: null, seq: 0, timer: 0, asking: false, askedAt: 0, data: undefined, failed: false, last: undefined,
  runs: null, bandsFlying: false, statusReason: null, statusWhy: ''};
function sessionPlaylist(): string | null {
  const m = SX.data && SX.data.usual && typeof SX.data.usual.mode === 'string' ? SX.data.usual.mode : '';
  return m === '1v1' || m === '2v2' || m === '3v3' ? m : null;
}
function pickSessionBand(band: string | null): void {
  const pl = sessionPlaylist();
  if (!pl || pl === '1v1') return;
  // A click on the own rank picks it by its key; null (the engine's default, the rank above the
  // own one) is never sent from a click
  const next = band || null;
  if ((PG.bands[pl] || null) === next) return;
  if (next) PG.bands[pl] = next; else delete PG.bands[pl];
  drawSession();
  drawProgress();
  loadSession();
}
function drawSession(): void {
  const pl = sessionPlaylist();
  const solo = !pl || pl === '1v1';
  const bands = solo ? [] : (Array.isArray(SX.data?.usual?.bands) ? SX.data.usual.bands : PG.bandsList[pl] || []);
  const band = solo ? null : (PG.bands[pl] || null);
  const ownBand = solo ? null : (pl in PG.own ? PG.own[pl] : null);
  update('session', {session: SX.data, failed: SX.failed, runs: SX.runs,
    statusReason: SX.statusReason, statusWhy: SX.statusWhy,
    bands, band, ownBand, onBand: pickSessionBand,
    onOpen: openSession, onGame: (id: unknown) => openMatch(id, 'overview'), onLive: openLiveRow});
}
// The sessions with matches, newest first, for the page's Previous session / Next session
function loadSessionRuns(): void {
  ask('sessions').then(need).then((r: A) => {
    if (r && r.ok) { SX.runs = r.sessions.filter((x: A) => x.state !== 'empty').map((x: A) => x.id); drawSession(); }
  }).catch(() => { SX.runs = null; });
}
// "No run yet" (null) is asked again too: a run that starts while the page shows lands within 2 s. A run
// Rocket League closed ("closing") is asked again, and a ready run whose usual card waits for stat rows (usual.fill);
// Or whose Stats per game card waits for them (stats.fill)
const SESSION_BUSY = ['playing', 'closing', 'fetching', 'analysing'];
const statsWait = (d: A): boolean => !!(d && d.ok && d.stats && d.stats.fill && d.stats.fill.filling === true);
const sessionWaits = (d: A): boolean => d === null || (!!d && d.ok === false) || !!(d && d.ok &&
  (SESSION_BUSY.indexOf(d.state) >= 0 || (d.usual && d.usual.fill && d.usual.fill.filling === true) || statsWait(d)));
function pollSession(d: A): void {
  clearTimeout(SX.timer);
  SX.timer = 0;
  if (SH.page !== 'session' || pageHidden()) return;  // No 2 s chain while the window is hidden
  if (sessionWaits(d)) {
    SX.timer = setTimeout(() => { SX.timer = 0; if (SH.page === 'session' && !pageHidden()) loadSession(); }, 2000);
  }
}
// The 5 s poll starts the 2 s chain again when it stopped while the run still waits (nothing pending)
function sessionWatch(): void {
  // an answer that never came (a hung call) does not stop the chain for good: after 10 s it is asked again
  const asking = SX.asking && Date.now() - SX.askedAt < 10000;
  const wantsRetry = SX.failed || (SX.data !== undefined && sessionWaits(SX.data));
  if (SH.page === 'session' && !SX.timer && !asking && wantsRetry) {
    loadSession();
  }
}
function loadSession(): void {
  if (!bridgeUp()) return;
  clearTimeout(SX.timer);
  SX.timer = 0;
  const seq = ++SX.seq;
  SX.asking = true;
  SX.askedAt = Date.now();
  // the Compare with pick of the session's playlist; the first load (no answer yet) learns the playlist from its
  // answer and asks once more when that playlist has a pick, so the usual block is the picked rank's
  const modeOf = (d: A): string => (d && d.usual && typeof d.usual.mode === 'string' ? d.usual.mode : '');
  const bandOf = (pl: string): string | null => (pl && pl !== '1v1' ? (PG.bands[pl] || null) : null);
  const askBand = (id: number, band: string | null): Promise<A> =>
    (band ? (ask as A)('session', id, band) : ask('session', id)).then(need);
  const askSession = (id: number): Promise<A> => {
    const band = bandOf(modeOf(SX.data));
    return askBand(id, band).then((d: A) => {
      const want = bandOf(modeOf(d));
      return want !== band && seq === SX.seq ? askBand(id, want) : d;
    });
  };
  const get: Promise<A> = SX.id ? askSession(SX.id) : ask('sessions').then(need).then((r: A) => {
    if (!r || !r.ok) throw new Error('run list');  // A failed list read is a failed load, not "No session yet"
    const s = r.sessions.filter((x: A) => x.state !== 'empty')[0];
    if (!s) return null;
    SX.id = s.id;
    return askSession(s.id);
  });
  get.then((d: A) => {
    if (seq !== SX.seq) return;
    SX.asking = false;
    takeEmpty(d);
    // The surface is handed a new answer only
    const text = JSON.stringify(d === undefined ? null : d);
    if (text !== SX.last || SX.failed) {
      SX.last = text;
      SX.data = d || null;
      SX.failed = false;
      drawSession();
    }
    // A finished session can be unchanged when revisited after a promotion or demotion.
    if (modeOf(d)) ensureSessionBands();
    pollSession(d);
  }).catch(() => {
    if (seq !== SX.seq) return;
    SX.asking = false;
    SX.last = undefined;
    SX.failed = true;
    drawSession();
    pollSession({ok: true, state: 'fetching'});
  });
}
function openSession(id: unknown): void {
  const next = id ? Number(id) : null;
  SX.id = next;
  showPage('session');
  loadSession();
  loadSessionRuns();
}

// ---- Message bars: top of the content area, error > warning > success > info
const bars: {engine: Bar | null; setup: Bar | null; update: Bar | null} = {engine: null, setup: null, update: null};
const ORDER: Record<string, number> = {error: 0, warn: 1, ok: 2, info: 3};
function barsOf(page: PageName): Bar[] {
  if (page !== 'home' && page !== 'setup' && page !== 'settings') return [];
  // Home shows the engine's fault and the Setup checks once, in its status card, not also in a bar
  // While a database stop state's one action is Update now, the update bar's Restart to update does not repeat it
  const update = dbNow && dbNow.action === 'update' ? null : bars.update;
  // The config error's sentence on Settings names the page's Fix settings (words.ts barTextOn);
  // Only while the page's answer has its error, so its own bar with Fix settings shows
  const engine = bars.engine && {...bars.engine, text: barTextOn(page, bars.engine.text, !!(ST.settings && ST.settings.error))};
  return [page === 'home' ? null : engine, page === 'setup' || page === 'home' ? null : bars.setup, update].filter((b): b is Bar => !!b)
    .sort((a, b) => ORDER[a.kind]! - ORDER[b.kind]!);
}

// ---- Home: the status card's engine row (only a state that needs the player draws one)
// Player words for the engine's labels, never 'watcher'
const STATE_LABEL: Record<string, string> = {crashed: `${APP_NAME} stopped`, locked: `${APP_NAME} is already open`,
  config_error: 'Settings problem'};
const stateLabel = (s: A): string => STATE_LABEL[s.state] || String(s.label || '').replace(/\s*\bwatcher\b/gi, '');
// Watching, starting and the short self-ending pause (app_engine.Supervisor.auto_resume) are not faults: no card, the
// tab bar's status chip says them. Nor are the user's Off (the chip reads Off) and the stop before it (Stopping,
// up to 30 s). Every other state (the stop states, restarting, a state this file does not know) draws the engine row.
const CALM: Record<string, 1> = {watching: 1, starting: 1, paused: 1, off: 1, stopping: 1};
const RESTARTING_TEXT = `${APP_NAME} hit a snag and is restarting.`;
/** The engine row of the status card, or none while all is well. A stop state reads the error bar's words (`text`;
 * plain words only, never the engine's raw line). */
function engineRows(s: A, label: string, text: string): A[] {
  if (CALM[s.state]) return [];
  if (s.state === 'restarting') return [{level: 'warn', name: label, detail: [RESTARTING_TEXT]}];
  if (BAD[s.state]) return [{level: 'problem', name: label, detail: [text]}];
  return [{level: 'off', name: label, detail: []}];
}
function statsApiProblem(): boolean {
  const items = HS.checks && Array.isArray(HS.checks.items) ? HS.checks.items : [];
  return items.some((c: A) => c && c.name === 'stats_api' && c.level === 'problem');
}
let lastChipLabel = '';
function updateChip(s: A, label: string): void {
  lastChipLabel = label;
  const on = s.off !== true;
  // While a click is out the pill says where it goes; pill "starting" draws like Starting
  const chip: TabStatus = SW.pending ? {ok: false, tone: 'busy', why: '', text: SW.word, small: ''}
    : s.steam_only === true && on ? {ok: false, tone: 'fault', why: '', text: EPIC_ONLY_TITLE, small: ''}
      : tabStatus(s, label, statsApiProblem());
  SH.status = {...chip, on, name: chipName(on, chip.text),
    // the grey busy dot of a paused or stopped engine keeps the switch: only the unread process (watching) blocks it
    busy: SW.pending || !!SWITCH_BUSY[s.state] || (chip.tone === 'busy' && s.state === 'watching')};
}
// The tab bar's status pill: tabStatus.ts (tone, label and hover text; no close time)
function renderStatus(s: A): void {
  // A config error that ends (Retry after the player fixed the text) reads Settings again, so
  // the page's red bar leaves with the shell's
  const wasConfigError = !!(lastStatus && lastStatus.state === 'config_error');
  lastStatus = s;
  if (wasConfigError && !(s && s.state === 'config_error') && SH.page === 'settings') loadSettings();
  renderFirstRun(!!(s && s.first_run));
  const line: string = s.last_line || '', m = /^(\d\d:\d\d):\d\d\s+(.*)$/.exec(line);
  const rawLine = m ? m[2]! : line;
  dbNow = dbStop(String(s.state), rawLine, !!(HS.update && HS.update.ready));
  const folder = s.state === 'config_error' && dataFolderProblem(rawLine);
  // A stop the words do not name (the fallback) names no setting: the chip, bar and card say the stopped title
  const fallback = !!BAD[s.state] && !dbNow && !folder && stopText(String(s.state), rawLine) === FALLBACK_TEXT;
  const label = dbNow ? dbNow.title : fallback ? STATE_LABEL.crashed! : stateLabel(s);
  HOME.disk = s.disk || null;
  HOME.steamOnly = s.steam_only === true;
  journalPoll(s);  // The Setup dot follows Rocket League's start and the day's turn
  drawSettings();
  // The engine watches on a Steam-only PC too (its state never reads Steam); the chip says what the card says.
  // The chip is the On/Off button (switchOnOff); the switch is status().off itself, never the state's name; the
  // user's Off wins over every other word
  const on = s.off !== true;
  updateChip(s, label);
  const userOff = !on;  // Home's Off line shows only in user-off
  if (HOME.off !== userOff) { HOME.off = userOff; drawHomeSession(); }
  const statusReason = s && typeof s.reason === 'string' ? s.reason : null;
  const statusWhy = s && typeof s.why === 'string' ? s.why : '';
  if (SX.statusReason !== statusReason || SX.statusWhy !== statusWhy) {
    SX.statusReason = statusReason;
    SX.statusWhy = statusWhy;
    drawSession();
  }

  let button = '';
  // No Pause or Resume; a running or paused engine draws no button (the app ends a paused
  // state by itself: app_engine.Supervisor.auto_resume). Nor do the user's Off and its Stopping (the chip is
  // the switch)
  if (folder) { action = 'settings'; button = 'Open Settings'; }
  else if (RUNNING[s.state] || CALM[s.state]) { action = null; button = ''; }
  else if (s.state === 'crashed') { action = 'restart'; button = 'Restart'; }
  else if (s.state === 'locked' || s.state === 'config_error') { action = 'restart'; button = 'Retry'; }
  else if (dbNow) { action = 'db'; button = dbNow.button; }  // The state's one action
  else { action = null; button = label; }
  HOME.engine = {label: button, disabled: action === null};
  const toSettings = (): void => showPage('settings');
  const db = dbNow;
  bars.engine = !BAD[s.state] ? null : db
    ? {kind: 'error', title: db.title, text: db.text, action: db.button, run: () => runDb(db.action)}
    : folder ? {kind: 'error', title: label, text: dataFolderText(rawLine), action: 'Open Settings', run: toSettings}
    : {kind: 'error', title: label, text: stopText(String(s.state), rawLine), action: button, run: engineAction};
  // On Home the fault shows once, in the status card, with the bar's own words
  HOME.rows = engineRows(s, label, bars.engine ? bars.engine.text : '');
  drawHomeSetup();
  drawShell();
}

// ---- Home: the last game
// latestKey: undefined before the first latest_report answer, null after a failed first one
let latestLive: A = null, latestLiveOpen = false, latestKey: string | null | undefined, latestResult: A = null,
  latestGame: number | null = null;
// The card's state from the latest_report results: no result yet (loading), the last one failed (stale with data
// shown, failed without), else ready or empty. Try again asks once more.
let latestRetry = false;
function latestState(): CardState {
  const failed = !!FAILS.latest_report && !latestRetry;
  if (!latestResult) return failed ? 'failed' : 'loading';
  if (failed) return 'stale';
  return latestResult.latest ? 'ready' : 'empty';
}
// The surfaces that draw a time or a date through format.ts draw again in the kept form. Their props hold no
// form, so the signature check (handOver) would keep the old frame: their signatures go first.
const TIMED = ['match-card', 'home-session', 'home-recent', 'session', 'progress', 'journal', 'matches-list',
  'matches-rail', 'match-view', 'setup'];
function redrawTimes(): void {
  TIMED.forEach(id => { delete SIG[id]; });
  drawLatestCard(); drawHomeSession(); renderHomeRecent(); drawSession(); drawProgress(); drawJournal(); drawMatches();
  drawMatchView(); drawSetup();
}
// The Windows time form changed (read again when the window opens, app.py): the engine's own times and dates
// (rows, spans, labels, the match head) are asked again, and every page draws in the new form.
function formChanged(): void {
  redrawTimes();
  if (!bridgeUp()) return;
  if (MX.list) void loadList(true);
  loadLatest();
  loadHomeSession();
  if (SX.data || SH.page === 'session') loadSession();  // the Session page shows the new form when it opens next
  loadReplays();  // Settings' "Last download" time (app.py replays_status)
  if (MX.sel && MX.detail && !MX.liveSel) {
    const id = MX.sel;
    (MX.band ? ask('match', id, MX.band) : ask('match', id)).then(need).then((d: A) => {
      if (d && d.ok && MX.sel === id && !MX.liveSel) { MX.detail = d; drawMatchView(); }
    }).catch(fault('formChanged/match'));
  }
}
function drawLatestCard(): void {
  const report = latestResult ? {...latestResult, empty: EMPTY} : null;
  const good = LAST.latest_report;
  const state = latestState();
  // The card shows the time of the last good answer only when stale: any other state hands no time, so the card
  // keeps its props when a good answer lands in a new minute.
  update('match-card', {report, state, updated: state === 'stale' && good ? clock(good.at) : '',
    liveOpen: latestLiveOpen, onOpen: openLatest, onRetry: retryLatest});
}
function loadLatest(): void {
  if (!bridgeUp()) return;
  ask('latest_report').then(res => {
    latestRetry = false;
    if (res.ok && res.data && (res.data as A).ok !== false) { renderLatest(res.data); return; }
    // A game may land before the first good answer, after Progress opened: that answer
    // then counts as a new key
    if (latestKey === undefined) { latestKey = null; warmProgress(); }
    drawLatestCard();
  }).catch(fault('loadLatest'));
}
function retryLatest(): void {
  if (!bridgeUp() || latestRetry) return;
  latestRetry = true;  // the card shows loading until the answer
  drawLatestCard();
  loadLatest();
}
function openLatest(): void {
  if (latestLive) {  // A live-only match opens its live card here (no report page yet)
    latestLiveOpen = !latestLiveOpen;
    renderLatest(latestResult);
    return;
  }
  if (latestGame) openMatch(latestGame);
}
function onFreshLatest(latest: A, hadKey: boolean): void {
  if (!hadKey) { warmProgress(); return; }
  const mode = latest ? String(latest.mode || latest.playlist || '') : '';
  const pm = /\b(1v1|2v2|3v3)\b/.exec(mode);
  const playlist = pm?.[1] ?? null;
  dropProgressCache(playlist);
  // A finished session has no poll of its own. Remove the old marker even from the held page.
  const current = sessionPlaylist();
  if (current && (!playlist || playlist === current)) {
    drawSession();
    ensureSessionBands();
  }
}
function renderLatest(r: A): void {
  if (!r) return;
  takeEmpty(r);
  latestResult = r;
  const latest = r.latest;
  const key = latest ? (latest.game_id != null ? 'g' + latest.game_id : 'live-' + latest.match_guid) : '';
  const hadKey = latestKey !== undefined;
  const fresh = key !== latestKey;
  if (fresh) latestLiveOpen = true;  // A live-only last game opens with its details
  latestKey = key;
  // A new game drops the kept answers of its playlist, then reloads an open Progress page quietly
  if (fresh) {
    void loadList();
    loadHomeSession();
    onFreshLatest(latest, hadKey);
    if (hadKey && SH.page === 'progress') loadProgress(true);
  }
  if (fresh && hadKey) loadJournal();  // A new game may be the day's first (the Setup dot)
  // A Last session load that failed is asked again on the next poll ("It tries again");
  // So is one whose stats card waits for its stat rows (stats.fill.filling)
  else if (HOME.session && (HOME.session.ok === false || statsWait(HOME.session))) loadHomeSession();
  latestLive = latest && latest.replay === false ? latest : null;
  latestGame = latest && !latestLive && latest.game_id != null ? +latest.game_id : null;
  drawLatestCard();
  drawHomeSession();
  drawShell();
}
// Last session on Home: the newest non-empty run that holds a counted match, a hint without one. A run that is
// still 'playing' or 'fetching' with no match yet (Rocket League open a minute) is not 'empty' yet; it read "0 games".
const homeRun = (x: A): boolean => x.state !== 'empty' && x.matches !== 0;
let homeSeq = 0;
function loadHomeSession(): void {
  if (!bridgeUp()) return;
  const seq = ++homeSeq;
  const FAILED = {ok: false};
  ask('sessions').then(need).then((r: A) => {
    if (r && r.ok === false) return FAILED;
    const s = r && r.ok && r.sessions ? r.sessions.filter(homeRun)[0] : null;
    return s ? ask('session', s.id).then(need).then((d: A) => d || FAILED) : null;
  }).then((d: A) => { if (seq === homeSeq) { HOME.session = d; drawHomeSession(); } })
    .catch(() => { if (seq === homeSeq) { HOME.session = FAILED; drawHomeSession(); } });
}
// HS: the Setup checks, Epic and Replays, Updates. HOME: the engine rows and button, the last session.
const HS: A = {checks: null, replays: null, update: null};
const HOME: A = {rows: null, engine: {label: '', disabled: true}, session: undefined, disk: null, off: false};
function engineAction(): void {
  if (action === 'settings') { showPage('settings'); return; }
  if (action === 'db') { if (dbNow) runDb(dbNow.action); return; }
  if (action && bridgeUp()) askAction(action).then(poll, () => {});
}
// The status chip is the On/Off button. A click asks Api.set_on: Off answers
// when the engine has stopped (at most 30 s), On at once with the engine starting. The direction is status().off, the
// switch itself. While the call is out, until the status read after its answer has landed, and while the engine starts
// or stops the chip is busy: a click does nothing (Shell.tsx shows the disabled look when it lasts: useDelayedBusy), so
// a quick second click never repeats the first one's direction. While the call is out the chip reads the target's word
// (SW.word: Stopping or Starting). After the answer the status is read each second until the engine settles (the 5 s
// poll is slow for a click), 30 reads at most.
const SWITCH_BUSY: Record<string, 1> = {starting: 1, stopping: 1};
const SW = {pending: false, word: '', follow: 0 as ReturnType<typeof setTimeout> | 0};
// Each status read has its number (STAT.sent). An answer older than the user's click (a 5 s poll sent before it
// that lands after the switch's own read) or older than an answer already drawn is dropped: it would draw the word
// from before the click. readStatus answers null for a dropped one.
const STAT = {sent: 0, floor: 0};
function readStatus(): Promise<A> {
  const n = ++STAT.sent;
  return ask('status').then(need).then((s: A) => {
    if (n <= STAT.floor) return null;
    STAT.floor = n;
    return s;
  });
}
function switchOnOff(): void {
  if (SH.status && SH.status.text === CHIP_SETUP_NEEDED) {
    go('setup');
    return;
  }
  const s = lastStatus;
  if (!bridgeUp() || SW.pending || !s || SWITCH_BUSY[s.state]) return;
  const on = s.off === true;
  SW.pending = true;
  SW.word = on ? 'Starting' : 'Stopping';
  STAT.floor = STAT.sent;  // Every status read sent before the click is older than it
  // The ask goes out before the draw, so a draw that throws cannot hold the chip busy (the answer frees it)
  const done = (): void => followSwitch(0);
  ask('set_on', on).then(need).then(done, done);
  try { renderStatus(s); } catch (err) { fault('switchOnOff')(err); }  // the busy chip at once
}
function followSwitch(n: number): void {
  clearTimeout(SW.follow);
  SW.follow = 0;
  const free = (): void => { if (SW.pending) { SW.pending = false; if (lastStatus) renderStatus(lastStatus); } };
  if (!bridgeUp()) { free(); return; }
  readStatus().then((got: A) => {
    SW.pending = false;  // the switch's own answer has landed: the chip reads it now
    // A newer read (a poll sent after this one) landed first: the chip reads that one
    const s = got || lastStatus;
    if (!s) return;
    renderStatus(s);
    if (SWITCH_BUSY[s.state] && n < 30 && !pageHidden()) SW.follow = setTimeout(() => followSwitch(n + 1), 1000);
  }).catch((err: unknown) => { free(); fault('followSwitch')(err); });
}
function drawHomeSetup(): void {
  firstRunCheck();
  update('home-setup', {rows: HOME.rows, engine: HOME.engine, checks: HS.checks, replays: HS.replays, disk: HOME.disk,
    steamOnly: HOME.steamOnly === true, update: HS.update, firstRun: FR.on ? {needsAccount: needsAccount()} : null,
    onEngine: engineAction, onSetup: () => showPage('setup')});
}
// While status().first_run is true the status card holds the first run's one open item, the
// account pick. No "Got it" and no start-with-Windows switch on Home (on by default; the switch is in
// Settings): once Api.roster says an account is set, the first run is done by itself (first_run_done writes the
// marker), once per window.
let FR: A = {on: false, done: false};
function renderFirstRun(on: boolean): void {
  if (on === FR.on) return;
  FR = {on, done: FR.done};
  drawHomeSetup();
  if (on) loadRoster();  // The pick line shows while config.yaml has no account
}
function firstRunCheck(): void {
  if (!FR.on || FR.done || !YOU.reply || needsAccount() || !bridgeUp()) return;
  FR.done = true;
  ask('first_run_done').then(need).then(() => renderFirstRun(false)).catch(() => { FR.done = false; });
}
// ---- Your account. Api.roster says whether config.yaml has an account (needs_account) and lists the players the
// player may be; Setup shows the card while it has none (and the outcome of a pick made in this window), Home's
// first-run block one line that opens Setup. Read on each Setup visit, at the first run, and on the poll while needed.
const YOU: A = {reply: null, failed: false, error: '', loading: false, asking: false, busy: null, note: null, seq: 0};
function needsAccount(): boolean { return !!(YOU.reply && YOU.reply.needs_account === true); }
/** `after` (a done sign-in) runs once the answer is in or the call failed, never before it. */
function loadRoster(after?: () => void): void {
  if (!bridgeUp()) return;
  const seq = ++YOU.seq;
  YOU.asking = true;
  ask('roster').then(need).then((r: A) => {
    if (seq !== YOU.seq) return;
    YOU.asking = false;
    YOU.loading = false;
    if (!r || r.ok === false) {
      if (!YOU.reply) {
        YOU.failed = true;
        YOU.error = (r && typeof r.error === 'string' && r.error) || (r && typeof r.message === 'string' && r.message) || '';
      }
      drawSetup();
      drawHomeSetup();
      drawShell();
      return;
    }
    // The account was just saved (a sign-in or a pick): the Epic card's answer
    // (account_warning) reads it again. The engine started a check run after the save (app._take_signed_in):
    // one checks read now, not at the next 5 s poll (a sign-in's `after` starts a run and reads them itself)
    const gotAccount = needsAccount() && r.needs_account === false;
    YOU.reply = r;
    YOU.failed = false;
    YOU.error = '';
    if (gotAccount) { loadReplays(); if (!after) readChecks(); }
    drawSetup();
    drawHomeSetup();
    drawShell();
  }).catch((err: unknown) => {
    if (seq !== YOU.seq) return;
    YOU.asking = false;
    YOU.loading = false;
    if (!YOU.reply) { YOU.failed = true; YOU.error = ''; }
    fault('loadRoster')(err);
    drawSetup();
    drawHomeSetup();
    drawShell();
  }).then(() => { if (after) after(); });
}
function retryRoster(): void {
  if (!bridgeUp()) return;
  if (YOU.asking) {
    if (!YOU.loading) { YOU.failed = false; YOU.error = ''; YOU.loading = true; drawSetup(); }
    return;
  }
  YOU.failed = false;
  YOU.error = '';
  YOU.loading = true;
  drawSetup();
  loadRoster();
}
function youProps(): A {
  if (YOU.loading) return {players: [], busy: null, note: null, loading: true, onPick: pickAccount, onRetry: retryRoster};
  if (!YOU.reply && YOU.failed) {
    return {players: [], busy: null, note: null, failed: true, error: YOU.error || undefined,
      onPick: pickAccount, onRetry: retryRoster};
  }
  if (!needsAccount() && YOU.note === null) return null;
  const list: A[] = YOU.reply && Array.isArray(YOU.reply.players) ? YOU.reply.players : [];
  const players = list.filter((p: A) => p && typeof p.id === 'string' && p.id)
    .map((p: A) => ({id: p.id, name: typeof p.name === 'string' ? p.name : '', platform: typeof p.platform === 'string' ? p.platform : '',
      source: typeof p.source === 'string' ? p.source : ''}));
  return {players, busy: YOU.busy, note: YOU.note, onPick: pickAccount, onRetry: retryRoster};
}
// The account the engine found (Api.roster `account`: the Epic sign-in it took, or the stored
// account that is the signed-in one), so Setup names it; null while none is known
function foundAccount(): {name: string; source: string} | null {
  const a = YOU.reply && YOU.reply.account;
  if (!a || typeof a.name !== 'string' || !a.name) return null;
  return {name: a.name, source: typeof a.source === 'string' ? a.source : ''};
}
function pickAccount(id: string): void {
  if (!bridgeUp() || YOU.busy !== null) return;
  YOU.busy = id;
  YOU.note = null;
  drawSetup();
  ask('pick_account', id).then(need).then((r: A) => {
    YOU.busy = null;
    const ok = !!(r && r.ok);
    YOU.note = {ok, text: (r && typeof r.message === 'string' && r.message) || (ok ? 'Saved.' : "That didn't work. Try again.")};
    drawSetup();
    loadRoster();
    if (ok) poll();
  }).catch(() => {
    YOU.busy = null;
    YOU.note = {ok: false, text: NO_ANSWER};
    drawSetup();
  });
}
// An empty Home (the latest answer holds no match) draws no Last session card while there is no session;
// while Off it does, with the Off line (Home.tsx HomeSession)
function drawHomeSession(): void {
  update('home-session', {session: HOME.session, noMatches: !latestResult || !latestResult.latest, off: HOME.off === true,
    onOpen: openSession});
}
// Recent matches, the newest 5 rows of every session (Home.tsx dates a row of an older day from its played_at)
function openLiveRow(guid: string): void { openLiveMatch(guid); }
function renderHomeRecent(): void {
  let rows: A[] = [];
  ((MX.list && MX.list.sessions) || []).forEach((s: A) => {
    rows = rows.concat((s.rows || []).map((m: A) => ({m})));
  });
  // One element, the five rows (no results strip)
  update('home-recent', {rows: rows.slice(0, 5), onGame: openMatch, onLive: openLiveRow, onAll: openMatches});
}

// ---- Setup: the poll and checks state
const SU: A = {checks: null, checksFailed: false, checksAsking: false, run: 'idle', lastRunAt: 0,
  replays: null, replaysFailed: false, replaysAsking: false, busy: false, code: null, note: null,
  lastFetch: '', fetchBusy: false, fetchNote: null};
const BW: A = {open: false, text: '', busy: false, filled: false, fallback: false, armed: false};
let checksRunning = false, doneTimer: ReturnType<typeof setTimeout> | null = null;
// Settings' Shortcuts card. `pending` maps a slot to its new value (null: not set) until Apply;
// `refused` maps a slot to the engine's reason from the last Apply; `busy` while Apply runs; `flash` the 4 s
// "Applied" mark; `err` the foot's error line; `seq` counts the changes made (the card ends a key recording that a
// mouse capture answered); `gen` counts the drops (an Apply answer after a page change touches no new state).
const HK: A = {pending: {}, refused: {}, busy: false, flash: false, err: null, seq: 0, gen: 0, flashSeq: 0};
// `now` hands the props over while a drawn Setup is hidden too (its Journal row gets the first journal answer at
// once); a Setup not drawn yet holds them for its first show, as every page
function drawSetup(now = false): void {
  drawSettings();
  const props = {checks: SU.checks, checksFailed: SU.checksFailed, onRetryChecks: retryChecks,
    statsFix: {busy: SF.busy, note: SF.note}, onStatsFix: statsFix, onOpenSettings: () => go('settings'),
    you: youProps(),
    // No Journal row while the Journal is off
    account: foundAccount(), journal: JR.enabled === false ? undefined : journalProps(), onOpenJournal: () => go('journal')};
  if (!now || !DRAWN.has('setup')) { update('setup', props); return; }
  delete HELD.setup;
  handOver('setup', props);
}
function renderChecks(r: A): void {
  HS.checks = r;
  if (lastStatus) updateChip(lastStatus, lastChipLabel);
  drawHomeSetup();
  const items = r.items || [];
  // Settings' Restore row follows the stats_api item's undo flag; a run in flight keeps the last
  // value, so the row does not blink
  const stats = items.find((c: A) => c && c.name === 'stats_api');
  if (stats && stats.level !== 'checking' && stats.level !== 'pending') SU.undo = stats.undo === true;
  const problems = r.problems || 0;
  const firstProblem = items.filter((c: A) => c.level === 'problem')[0];
  bars.setup = problems ? {kind: 'error', title: 'Setup: ' + problems + (problems === 1 ? ' problem' : ' problems'),
    text: firstProblem ? firstProblem.text : '', action: 'Open Setup', run: () => showPage('setup')} : null;
  drawShell();
  const running = !!r.running;
  if (checksRunning && !running) {
    SU.lastRunAt = Date.now();  // drawn in the Windows form (format.ts clock)
    SU.run = 'done';
    if (doneTimer) clearTimeout(doneTimer);
    doneTimer = setTimeout(() => { if (!checksRunning) { SU.run = 'idle'; drawSetup(); } }, 3000);
  } else if (running) {
    if (doneTimer) clearTimeout(doneTimer);
    SU.run = 'working';
  } else if (!doneTimer) {
    SU.run = 'idle';
  }
  checksRunning = running;
  SU.checks = r;
  SU.checksFailed = false;
  drawSetup();
}
function runChecks(): void {
  if (!bridgeUp()) return;
  checksRunning = true;
  SU.run = 'working';
  drawSetup();
  ask('run_checks').then(need).then(poll, () => {});
}
function readChecks(): void {
  if (!bridgeUp() || SU.checksAsking) return;
  SU.checksAsking = true;
  ask('checks').then(need).then((r: A) => {
    SU.checksAsking = false;
    if (!r || r.ok === false || !Array.isArray(r.items)) {
      if (!SU.checks) { SU.checksFailed = true; drawSetup(); }
      return;
    }
    renderChecks(r);
  }).catch(() => { SU.checksAsking = false; if (!SU.checks) { SU.checksFailed = true; drawSetup(); } });
}
function retryChecks(): void {
  if (!bridgeUp()) return;
  if (SU.checksFailed) { SU.checksFailed = false; drawSetup(); }
  readChecks();
}
// The Stats API row's "Turn on": one call at a time; the reply is the row's note line, then the checks are read
// again (the engine starts a new run after each call). No Undo on Setup; Settings' Help card has
// the Restore row (statsRestore).
const SF: {busy: 'enable' | null; note: {ok: boolean; text: string} | null} = {busy: null, note: null};
const TRY_AGAIN = "That didn't work. Try again.";
function statsFix(): void {
  if (!bridgeUp() || SF.busy || RS.busy) return;
  SF.busy = 'enable';
  SF.note = null;
  drawSetup();
  ask('stats_api_enable').then(need).then((r: A) => {
    SF.busy = null;
    SF.note = r && r.text ? {ok: !!r.ok, text: String(r.text)} : null;
    checksRunning = true;
    SU.run = 'working';
    drawSetup();
    poll();
  }).catch(() => {
    SF.busy = null;
    SF.note = {ok: false, text: TRY_AGAIN};
    drawSetup();
  });
}
// Settings' Help "Restore" puts the live-stats file back (Api.stats_api_undo, what Setup's Undo
// did). The row shows while the checks' stats_api item says `undo` (SU.undo), while the call runs and while its
// outcome line shows; the outcome clears where the pending shortcut changes clear (dropSettingsEdits).
const RS: {busy: boolean; note: {ok: boolean; text: string} | null} = {busy: false, note: null};
function statsRestore(): void {
  if (!bridgeUp() || RS.busy || SF.busy) return;
  RS.busy = true;
  RS.note = null;
  drawSettings();
  ask('stats_api_undo').then(need).then((r: A) => {
    RS.busy = false;
    RS.note = r && r.text ? {ok: !!r.ok, text: String(r.text)} : null;
    checksRunning = true;
    SU.run = 'working';
    drawSetup();
    poll();
  }).catch(() => {
    RS.busy = false;
    RS.note = {ok: false, text: TRY_AGAIN};
    drawSettings();
  });
}

// ---- The in-game shortcuts, changed in Settings' Shortcuts card. A change is pending (no
// engine call) until Apply sends every pending slot in one Api.apply_bindings call (all or nothing). The saved
// values and their states are Api.settings `slots` (ST.settings); the defaults `defaults`.
const NO_ANSWER = `${APP_NAME} did not answer. Try again.`;
const BINDING_SLOTS = ['toggle', 'report', 'lobby', 'sheet_pad', 'report_pad', 'lobby_pad'] as const;
function savedBinding(slot: string): string | null {
  const s = ST.settings && ST.settings.slots ? ST.settings.slots[slot] : null;
  return s && typeof s.value === 'string' ? s.value : null;
}
/** A press on the card ends a failed capture's line. */
function clearCaptureFail(): void {
  if (CAP.state && CAP.state.state === 'failed') cancelCapture(false);
}
/** One slot's new value: pending, or no change when it equals the saved one. */
function setPending(slot: string, value: string | null): void {
  clearCaptureFail();
  const next = {...HK.pending};
  if (sameValue(value, savedBinding(slot))) delete next[slot];
  else next[slot] = value;
  HK.pending = next;
  const refused = {...HK.refused};
  delete refused[slot];
  HK.refused = refused;
  if (!Object.keys(refused).length) HK.err = null;
  HK.flash = false;
  HK.seq++;
  drawSettings();
}
/** "Reset all to defaults": every slot whose saved value is not its default waits with the default; nothing is sent. */
function resetAllBindings(): void {
  clearCaptureFail();
  const defaults = (ST.settings && ST.settings.defaults) || {};
  const next: A = {};
  for (const slot of BINDING_SLOTS) {
    const def = typeof defaults[slot] === 'string' ? defaults[slot] : null;
    if (!sameValue(savedBinding(slot), def)) next[slot] = def;
  }
  HK.pending = next;
  HK.refused = {};
  HK.err = null;
  HK.flash = false;
  HK.seq++;
  drawSettings();
}
/** After a settings read: a pending value that now equals the saved one is no change. */
function prunePending(): void {
  const keep: A = {};
  let dropped = false;
  for (const slot of Object.keys(HK.pending)) {
    if (sameValue(HK.pending[slot], savedBinding(slot))) dropped = true;
    else keep[slot] = HK.pending[slot];
  }
  if (dropped) HK.pending = keep;
}
function applyBindings(): void {
  if (!bridgeUp() || HK.busy || !Object.keys(HK.pending).length) return;
  clearCaptureFail();
  const sent: A = {...HK.pending};
  const gen = HK.gen;
  HK.busy = true;
  HK.refused = {};  // a refused mark leaves at the next Apply
  HK.err = null;
  HK.flash = false;
  drawSettings();
  ask('apply_bindings', sent).then(need).then((r: A) => {
    HK.busy = false;
    if (r && r.ok && r.slots) {
      if (ST.settings) ST.settings = {...ST.settings, slots: r.slots};
      if (gen === HK.gen) {
        HK.pending = {};
        HK.refused = {};
        HK.err = null;
        HK.flash = true;
        const n = ++HK.flashSeq;
        setTimeout(() => { if (HK.flashSeq === n && HK.flash) { HK.flash = false; drawSettings(); } }, 4000);
      }
      drawSettings();
      loadSettings();
      // with Rocket League running the engine registers a saved key within about a second: read its state again
      const waiting = ['toggle', 'report', 'lobby'].some(slot => r.slots[slot] && r.slots[slot].state === 'saved');
      if (waiting) setTimeout(() => { if (SH.page === 'settings') loadSettings(); }, 2000);
      return;
    }
    if (gen !== HK.gen) { drawSettings(); return; }
    const refused: A = {};
    for (const slot of Object.keys(sent)) {
      const row = r && r.slots ? r.slots[slot] : null;
      if (row && row.state === 'refused') refused[slot] = String(row.reason || '');
    }
    HK.refused = refused;
    HK.err = Object.keys(refused).length ? 'Nothing was applied.' : 'Nothing was applied. Try again.';
    drawSettings();
  }).catch(() => {
    HK.busy = false;
    if (gen === HK.gen) HK.err = NO_ANSWER;
    drawSettings();
  });
}
/** Leaving Settings (or opening it): the pending changes, refusals, the foot's error, the Applied mark, a running
 * capture and the Restore outcome go. A hidden or minimised window keeps them (the page is still Settings). */
function dropSettingsEdits(): void {
  HK.pending = {};
  HK.refused = {};
  HK.err = null;
  HK.flash = false;
  HK.gen++;
  RS.note = null;
  cancelCapture(false);
}

// Controller and mouse button capture for Settings' Shortcuts card
type CaptureAction = 'toggle' | 'report' | 'lobby';
type CaptureSlot = 'mouse' | 'pad';
interface CaptureState {
  action: CaptureAction;
  slot: CaptureSlot;
  state: 'waiting' | 'failed';
  text?: string;
}
const PAD_KEY: Record<CaptureAction, string> = {toggle: 'sheet_pad', report: 'report_pad', lobby: 'lobby_pad'};
const MOUSE_BUTTON: Record<number, string> = {1: 'mouse3', 3: 'mouse4', 4: 'mouse5'};
const CAP: {state: CaptureState | null; seq: number; cleanup: (() => void) | null} = {
  state: null, seq: 0, cleanup: null,
};
function cancelCapture(redraw = true): void {
  CAP.seq++;
  if (CAP.cleanup) { const fn = CAP.cleanup; CAP.cleanup = null; fn(); }
  if (CAP.state !== null) { CAP.state = null; if (redraw) drawSettings(); }
}
function startCapture(action: CaptureAction, slot: CaptureSlot): void {
  if (!bridgeUp()) return;
  cancelCapture(false);
  const seq = ++CAP.seq;
  CAP.state = {action, slot, state: 'waiting'};
  drawSettings();
  if (slot === 'pad') {
    (ask as A)('capture_pad').then(need).then((r: A) => {
      if (seq !== CAP.seq) return;
      if (typeof r === 'string' && r) { CAP.state = null; setPending(PAD_KEY[action], r); return; }
      if (r && typeof r === 'object' && r.ok === false) {
        CAP.state = {action, slot, state: 'failed', text: String(r.message || 'Try again.')};
        drawSettings();
        return;
      }
      if (r && typeof r === 'object' && typeof r.button === 'string' && r.button) {
        CAP.state = null;
        setPending(PAD_KEY[action], r.button);
        return;
      }
      CAP.state = null;
      drawSettings();
    }).catch(() => {
      if (seq !== CAP.seq) return;
      CAP.state = {action, slot, state: 'failed', text: NO_ANSWER};
      drawSettings();
    });
    return;
  }
  // Mouse4 / Mouse5 go back and forward in the webview: while a mouse capture runs, their press, release and
  // auxclick are stopped. The guard outlives the press that ends the capture by SIDE_GUARD_MS, so its release is too.
  const unguard = sideGuard();
  const done = (): void => { if (CAP.cleanup) { const fn = CAP.cleanup; CAP.cleanup = null; fn(); } };
  const api = (window as A).pywebview?.api;
  if (api && typeof api.capture_mouse === 'function') {
    CAP.cleanup = unguard;
    (ask as A)('capture_mouse').then(need).then((r: A) => {
      if (seq !== CAP.seq) return;
      done();
      const btn = typeof r === 'string' ? r : (r && typeof r.button === 'string' ? r.button : '');
      if (btn) { CAP.state = null; setPending(action, btn); return; }
      if (r && typeof r === 'object' && r.ok === false) {
        CAP.state = {action, slot, state: 'failed', text: String(r.message || 'Try again.')};
        drawSettings();
        return;
      }
      CAP.state = null;
      drawSettings();
    }).catch(() => {
      if (seq !== CAP.seq) return;
      done();
      CAP.state = {action, slot, state: 'failed', text: NO_ANSWER};
      drawSettings();
    });
    return;
  }
  const onDown = (e: MouseEvent): void => {
    if (seq !== CAP.seq) return;
    e.preventDefault();
    e.stopPropagation();
    const btn = MOUSE_BUTTON[e.button];
    done();
    if (btn) { CAP.state = null; setPending(action, btn); }
    else { CAP.state = {action, slot, state: 'failed', text: 'Use middle or side mouse button.'}; drawSettings(); }
  };
  const onKey = (e: KeyboardEvent): void => { if (e.key === 'Escape') { e.preventDefault(); cancelCapture(true); } };
  const timer = setTimeout(() => { if (seq === CAP.seq) cancelCapture(true); }, 10000);
  window.addEventListener('mousedown', onDown, true);
  window.addEventListener('keydown', onKey, true);
  CAP.cleanup = () => {
    clearTimeout(timer);
    window.removeEventListener('mousedown', onDown, true);
    window.removeEventListener('keydown', onKey, true);
    unguard();
  };
}
const SIDE_GUARD_MS = 1000;
const SIDE_EVENTS = ['mousedown', 'mouseup', 'auxclick'] as const;
/** Stops the webview's back / forward on Mouse4 (button 3) and Mouse5 (button 4); the returned function lifts the
 * guard SIDE_GUARD_MS later. */
function sideGuard(): () => void {
  const stop = (e: MouseEvent): void => { if (e.button === 3 || e.button === 4) e.preventDefault(); };
  SIDE_EVENTS.forEach(name => window.addEventListener(name, stop, true));
  let lifted = false;
  return () => {
    if (lifted) return;
    lifted = true;
    setTimeout(() => SIDE_EVENTS.forEach(name => window.removeEventListener(name, stop, true)), SIDE_GUARD_MS);
  };
}

// ---- Settings: a change is saved on its own; the row shows Saving, then Saved or why not
const ST: A = {settings: null, failed: false, asking: false, saves: {}, seq: 0, folder: null, rootNote: null,
  startup: null, fileNote: null, helpNotes: {}};
function drawSettings(): void {
  update('settings', {settings: ST.settings, failed: ST.failed, saves: ST.saves,
    disk: HOME.disk || null,
    dataFolder: ST.folder, rootNote: ST.rootNote,
    startup: ST.startup,
    hotkeys: {pending: HK.pending, refused: HK.refused, busy: HK.busy, flash: HK.flash, err: HK.err, seq: HK.seq},
    onHotkey: setPending, onHotkeySet: setPending, onHotkeysReset: resetAllBindings, onHotkeysApply: applyBindings,
    restore: {shown: SU.undo === true || RS.busy || !!RS.note, busy: RS.busy, note: RS.note}, onRestore: statsRestore,
    capture: CAP.state, onCapture: startCapture, onCaptureCancel: () => cancelCapture(true),
    onSave: saveSetting, onStartup: setStartup,
    onChangeRoot: changeRoot, onRetry: retrySettings,
    diagnostics: ST.diagnostics || {busy: false, note: null}, onCopyDiagnostics: copyDiagnostics,
    updates: ST.updates || {busy: false, note: null}, onCheckUpdates: checkUpdates,
    onOpenIssues: openIssues, onOpenSupport: openSupport, onOpenLogs: openLogs,
    fileNote: ST.fileNote, helpNotes: ST.helpNotes, onOpenSettingsFile: openSettingsFile, onOpenNotices: openNotices,
    replays: SU.replays, replaysFailed: SU.replaysFailed, onRetryReplays: retryReplays,
    signIn: {busy: SU.busy, code: SU.code}, epicNote: SU.note,
    browser: {open: BW.open, text: BW.text, busy: BW.busy, filled: BW.filled, fallback: BW.fallback},
    fetch: {last: SU.lastFetch, busy: SU.fetchBusy, note: SU.fetchNote},
    onSignIn: epicSignIn, onSignOut: epicSignOut, onOpenPage: epicOpen, onCancel: epicCancel,
    onSignInOther: epicDeviceSignIn, onBrowserOpen: browserOpen, onCodeText: browserText,
    onCodeDone: browserDone, onBrowserCancel: browserCancel, onFetch: fetchNow});
}
// Settings' Help card opens the settings file and the shipped third-party notices in the player's
// editor (Api.open_settings_file, Api.open_notices); the version line reads settings.version (Api.settings).
// A file that did not open (Api._open_file ok false: no config.yaml in the data folder, an OS
// error) puts a note under the control that was pressed (`from`: the error bar's Fix settings or Help's Open)
const OPEN_FAILED = "Couldn't open your settings file. Check your data folder with Change.";
function openSettingsFile(from: 'bar' | 'help'): void {
  if (!bridgeUp()) return;
  const done = (ok: boolean): void => { ST.fileNote = ok ? null : {from, note: {ok: false, text: OPEN_FAILED}}; drawSettings(); };
  ask('open_settings_file').then(need).then((r: A) => done(!!(r && r.ok)))
    .catch((err: unknown) => { fault('openSettingsFile')(err); done(false); });
}
const HELP_OPEN_FALLBACK: Record<'support' | 'issues' | 'logs' | 'notices', string> = {
  support: "Support page didn't open.",
  issues: "Bug report page didn't open.",
  logs: "Logs folder didn't open.",
  notices: "Third-party notices didn't open.",
};
function setHelpNote(key: 'support' | 'issues' | 'logs' | 'notices', text: string | null): void {
  const next = {...ST.helpNotes};
  if (text) next[key] = {ok: false, text};
  else delete next[key];
  ST.helpNotes = next;
  drawSettings();
}
function runHelpOpen(
  key: 'support' | 'issues' | 'logs' | 'notices',
  tag: string,
  callOpen: () => Promise<CallResult<A>>,
): void {
  if (!bridgeUp()) return;
  callOpen().then(need).then((r: A) => {
    if (r && r.ok !== false) { setHelpNote(key, null); return; }
    const msg = (r && typeof r.message === 'string' && r.message.trim())
      || (r && typeof r.error === 'string' && r.error.trim())
      || HELP_OPEN_FALLBACK[key];
    setHelpNote(key, msg);
  }).catch((err: unknown) => { fault(tag)(err); setHelpNote(key, HELP_OPEN_FALLBACK[key]); });
}
function openNotices(): void { runHelpOpen('notices', 'openNotices', () => ask('open_notices')); }
function openIssues(): void { runHelpOpen('issues', 'openIssues', () => ask('open_issues')); }
function openSupport(): void { runHelpOpen('support', 'openSupport', () => ask('open_support')); }
function openLogs(): void { runHelpOpen('logs', 'openLogs', () => ask('open_folder', 'logs')); }
function checkUpdates(): void {
  if (!bridgeUp() || (ST.updates && ST.updates.busy)) return;
  ST.updates = {busy: true, note: null};
  drawSettings();
  ask('check_updates').then(need).then((r: A) => {
    const state = r && typeof r.state === 'string' ? r.state : 'error';
    const ok = !!(r && r.ok);
    const text = state === 'up_to_date'
      ? 'Up to date.'
      : (r && typeof r.message === 'string' && r.message) || NO_ANSWER;
    // A "downloading" note follows the download (renderUpdate)
    ST.updates = {busy: false, note: {ok, text}, downloading: state === 'downloading'};
    drawSettings();
    if (state === 'ready') ask('update_status').then(need).then(renderUpdate).catch(fault('checkUpdates/status'));
  }).catch(() => { ST.updates = {busy: false, note: {ok: false, text: NO_ANSWER}}; drawSettings(); });
}
function markSave(key: string, state: string, text?: string, value?: unknown): void {
  const n = ++ST.seq;
  ST.saves = {...ST.saves, [key]: {state, text: text || '', value, n}};
  drawSettings();
  if (state === 'saved') setTimeout(() => {
    if (ST.saves[key] && ST.saves[key].n === n) { const next = {...ST.saves}; delete next[key]; ST.saves = next; drawSettings(); }
  }, 4000);
}
function saveDone(key: string, r: A, value: unknown): void {
  if (!r || !r.ok) {
    const field = r && typeof r.field === 'string' && r.field ? r.field : key;
    if (field !== key && ST.saves[key]) {
      const next = {...ST.saves};
      delete next[key];
      ST.saves = next;
    }
    markSave(field, 'failed', (r && r.message) || 'Try again.');
    return;
  }
  if (ST.settings && ST.settings.form) ST.settings.form[key] = value;
  if (key === 'journal_reminders' && typeof value === 'boolean') {
    JR.reminders = value;
    drawShell();
    drawJournal();
    drawSetup();
  }
  if (key === 'journal_enabled' && typeof value === 'boolean') {
    journalOn(value);
  }
  markSave(key, 'saved', savedWord(r));  // A save in a live match says when it applies (SaveReply.after_match)
  loadSettings();
}
function saveSetting(key: string, value: unknown): void {
  if (!bridgeUp()) return;
  markSave(key, 'saving', '', value);
  ask('save_settings', {[key]: value} as A).then(need).then((r: A) => saveDone(key, r, value))
    .catch(() => markSave(key, 'failed', NO_ANSWER));
}
function loadSettings(): void {
  if (!bridgeUp()) return;
  ST.asking = true;
  ask('settings').then(need).then((r: A) => {
    ST.asking = false;
    if (!r || r.ok === false) { if (!ST.settings) { ST.failed = true; drawSettings(); } return; }
    ST.settings = r;
    ST.failed = false;
    prunePending();  // A pending value that now equals the saved one is no change
    if (r && r.form && typeof r.form.journal_enabled === 'boolean') journalOn(r.form.journal_enabled);
    if (r && r.form && typeof r.form.journal_reminders === 'boolean') {
      JR.reminders = r.form.journal_reminders;
      drawJournal();
      drawSetup();
    } else if (r && r.form && JR.reminders === null) {
      JR.reminders = true;  // A form without the key: the engine's default (app_engine._journal_reminders)
      drawJournal();
      drawSetup();
    }
    drawSettings();
    drawShell();  // The shell bar's sentence follows the page's own bar (barsOf)
  }).catch(() => { ST.asking = false; if (!ST.settings) { ST.failed = true; drawSettings(); } });
}
function retrySettings(): void {
  if (!bridgeUp()) return;
  if (ST.failed) { ST.failed = false; drawSettings(); }
  if (!ST.asking) loadSettings();
}

// ---- Update bar
function renderUpdate(r: A): void {
  HS.update = r;
  // Check for updates said "downloading": the note goes once the bar shows, and a failed download says so
  if (ST.updates && ST.updates.downloading && (r.ready || r.check_error)) {
    ST.updates = {busy: false, note: r.ready ? null : {ok: false, text: String(r.check_error)}};
    drawSettings();
  }
  // A database from a newer Backpost offers Update now once an update is ready
  if (lastStatus && lastStatus.state === 'schema_newer' && (dbNow?.action === 'update') !== !!r.ready) renderStatus(lastStatus);
  drawHomeSetup();
  if (!r.ready) bars.update = null;
  else if (r.applying) bars.update = {kind: 'info', title: 'Updating…', text: `${APP_NAME} restarts when the update is installed.`, progress: true};
  // The update installs by itself once Rocket League is closed and the window is in the tray
  // (Api.update_status `failed`: its install failed in this run, so it waits for the button); the button installs now
  else bars.update = {kind: 'info', title: 'Update ready',
    text: (r.version ? 'Version ' + r.version : 'The new version') + (r.failed ? ' did not install. Restart to update tries again.'
      : ' installs by itself when Rocket League and this window are closed.'),
    action: 'Restart to update', run: () => { if (bridgeUp()) ask('restart_to_update').then(need).then(poll, () => {}); }};
  drawShell();
}

// The App card's data folder and Start with Windows switch
function renderStartup(r: A): void {
  ST.startup = {available: !!r.available, enabled: !!r.enabled, message: r.message || ''};
  drawSettings();
}
function setStartup(on: boolean): void {
  if (!bridgeUp()) return;
  markSave('startup', 'saving', '', !!on);
  ask('set_startup', !!on).then(need).then((r: A) => {
    renderStartup({available: true, enabled: r && r.enabled, message: ''});
    if (r && r.message) markSave('startup', 'failed', r.message); else markSave('startup', 'saved', 'Saved');
  }).catch(() => { markSave('startup', 'failed', NO_ANSWER); loadApp(); });
}
const ROOT_OPEN_FAILED = "Data folder didn't open.";
function changeRoot(): void {
  if (!bridgeUp()) return;
  ask('choose_data_folder').then(need).then(r => {
    if (r.changed && r.path) { ST.folder = r.path; ST.fileNote = null; }  // The failed open was of the old folder
    const msg = (typeof r.message === 'string' && r.message.trim()) || (r.ok === false ? ROOT_OPEN_FAILED : '');
    ST.rootNote = msg ? {ok: !!r.ok, text: msg} : null;
    drawSettings();
  }).catch((err: unknown) => {
    fault('changeRoot')(err);
    ST.rootNote = {ok: false, text: ROOT_OPEN_FAILED};
    drawSettings();
  });
}
function loadApp(): void {
  if (!bridgeUp()) return;
  ask('data_folder').then(need).then(r => { ST.folder = (r && r.path) || ''; drawSettings(); }).catch(fault('loadApp/data_folder'));
  ask('startup').then(need).then(renderStartup).catch(fault('loadApp/startup'));
}

// Replay download: Epic sign-in (browser way and device-code fallback) and Download now on Settings
let epicUrl = '', epicTimer: ReturnType<typeof setInterval> | null = null;
function replaysMessage(ok: boolean, text: string): void { SU.fetchNote = text ? {ok, text} : null; }
function epicMessage(ok: boolean, text: string): void { SU.note = text ? {ok, text} : null; drawSettings(); }
// The engine's last fetch error keys in player words
function fetchError(raw: unknown): string {
  const e = String(raw);
  if (e === 'signed out') return 'signed out of Epic';
  if (e === 'rocket league running') return 'Rocket League was open';
  if (e === 'busy') return 'another download was running';
  if (/^Rocket League updated/.test(e)) return e;
  return 'download failed';
}
function renderReplays(r: A): void {
  if (!r || r.ok === false) return;
  HS.replays = r;
  drawHomeSetup();
  drawShell();
  const lf = r.last_fetch;
  let last = '';
  // Settings says "download" (one word set); the build table stays in the log, never on a page
  if (lf) last = 'Last download ' + lf.time + ': ' + (lf.error ? fetchError(lf.error) : lf.count + (lf.count === 1 ? ' replay' : ' replays'));
  const source = [String(r.source || '').replace(/\.$/, ''), last].filter(Boolean).join('. ');
  if (r.fetch_message) {
    if (source.indexOf(r.fetch_message) !== -1) replaysMessage(true, '');
    else {
      let text: string = r.fetch_message;
      const m = /^(.*Could not download \d+ replays?): (.+)$/.exec(text);
      if (m) text = lf && lf.error && fetchError(m[2]) === fetchError(lf.error) ? m[1]! : m[1] + ': ' + fetchError(m[2]);
      replaysMessage(!(/^(Could not|Replay folder|Rocket League updated|Close Rocket League|Sign in to Epic)/.test(text) ||
        text === DOWNLOAD.failed || text === DOWNLOAD.busy), text);
    }
  }
  SU.replays = r;
  SU.replaysFailed = false;
  SU.lastFetch = last;
  SU.fetchBusy = !!r.fetching;
  drawSettings();
  drawMatchView();
  drawProgress();
}
function loadReplays(): void {
  if (!bridgeUp() || SU.replaysAsking) return;
  SU.replaysAsking = true;
  ask('replays_status').then(need).then((r: A) => {
    SU.replaysAsking = false;
    if (!r || r.ok === false) { if (!SU.replays) { SU.replaysFailed = true; drawSettings(); } return; }
    renderReplays(r);
  }).catch(() => { SU.replaysAsking = false; if (!SU.replays) { SU.replaysFailed = true; drawSettings(); } });
}
function retryReplays(): void {
  if (!bridgeUp()) return;
  if (SU.replaysFailed) { SU.replaysFailed = false; drawSettings(); }
  loadReplays();
}
function epicCode(code: unknown): void { SU.code = code || ''; drawSettings(); }
function stopEpicPoll(): void {
  if (epicTimer) clearInterval(epicTimer);
  epicTimer = null;
  SU.code = null;
  SU.busy = false;
  drawSettings();
}
function pollEpic(): void {
  if (!bridgeUp()) return;
  ask('replays_sign_in_poll').then(need).then((r: A) => {
    if (!r || r.status === 'pending') return;
    stopEpicPoll();
    if (r.status === 'done') { epicSignedIn(); return; }
    if (r.status === 'expired') epicMessage(false, 'The code expired. Sign in again.');
    else if (r.status === 'error') epicMessage(false, (r.message || 'Epic sign-in failed.'));
    loadReplays();
  }).catch(() => { stopEpicPoll(); epicMessage(false, TRY_AGAIN); });
}
function epicSignedIn(): void {
  epicMessage(true, '');
  if (SH.page === 'session') { SX.last = undefined; loadSession(); }
  loadReplays();
  loadRoster(runChecks);
}
function epicSignIn(): void {
  if (!bridgeUp() || SU.busy || BW.busy) return;
  epicMessage(true, '');
  Object.assign(BW, {open: true, text: '', filled: false, fallback: false, armed: true});
  drawSettings();
  ask('replays_browser_sign_in').then(need).then((r: A) => {
    epicUrl = (r && r.url) || '';
    if (r && r.ok === false) epicMessage(false, String(r.message || TRY_AGAIN));
  }).catch(() => { epicMessage(false, TRY_AGAIN); });
}
function browserOpen(): void { if (bridgeUp()) { BW.armed = true; void ask('replays_open_page'); } }
function browserText(text: string): void { BW.text = text; BW.filled = false; drawSettings(); }
function browserCancel(): void {
  Object.assign(BW, {open: false, text: '', filled: false, fallback: false, armed: false});
  epicMessage(true, '');
}
function browserDone(): void {
  if (!bridgeUp() || BW.busy || !String(BW.text).trim()) return;
  BW.busy = true;
  epicMessage(true, '');
  ask('replays_sign_in_code', BW.text).then(need).then((r: A) => {
    BW.busy = false;
    if (r && r.status === 'done') {
      Object.assign(BW, {open: false, text: '', filled: false, fallback: false, armed: false});
      epicSignedIn();
      return;
    }
    BW.fallback = !!(r && r.fallback);
    BW.filled = false;
    epicMessage(false, (r && r.message) || 'Epic sign-in failed.');
  }).catch(() => { BW.busy = false; epicMessage(false, TRY_AGAIN); });
}
function clipboardCheck(): void {
  if (!BW.open || !BW.armed || BW.busy || String(BW.text).trim() || !bridgeUp()) return;
  BW.armed = false;
  ask('replays_clipboard_code').then(need).then((r: A) => {
    if (r && r.code && BW.open && !String(BW.text).trim()) { BW.text = r.code; BW.filled = true; drawSettings(); }
  }).catch(fault('clipboardCheck'));
}
function clipboardArm(): void { if (BW.open) BW.armed = true; }
function epicDeviceSignIn(): void {
  if (!bridgeUp() || SU.busy || BW.busy) return;
  Object.assign(BW, {open: false, text: '', filled: false, armed: false});
  SU.busy = true;
  epicMessage(true, '');
  ask('replays_sign_in').then(need).then((r: A) => {
    if (!r || !r.ok) { SU.busy = false; epicMessage(false, (r && r.message) || 'Epic sign-in failed.'); return; }
    epicUrl = r.url || '';
    epicCode(r.user_code);
    if (epicTimer) clearInterval(epicTimer);
    epicTimer = setInterval(pollEpic, 2000);
  }).catch(() => { SU.busy = false; epicMessage(false, TRY_AGAIN); });
}
function epicOpen(): void { if (epicUrl && bridgeUp()) void ask('replays_open_page'); }
function epicCancel(): void { BW.fallback = false; stopEpicPoll(); if (bridgeUp()) void ask('replays_sign_in_cancel'); }
function epicSignOut(): void {
  if (!bridgeUp()) return;
  ask('replays_sign_out').then(need).then(r => {
    epicMessage(!!(r && r.ok), (r && r.message) || '');
    loadReplays();
    readChecks();
  }).catch(() => { epicMessage(false, 'Sign-out failed. Try again.'); });
}
function fetchNow(): void {
  if (!bridgeUp() || SU.fetchBusy) return;
  SU.fetchBusy = true;
  replaysMessage(true, DOWNLOAD.running);
  drawSettings();
  ask('replays_fetch_now').then(need).then(() => {
    const t = setInterval(() => {
      ask('replays_status').then(need).then((r: A) => { renderReplays(r); if (!r.fetching) clearInterval(t); })
        .catch(() => { clearInterval(t); SU.fetchBusy = false; replaysMessage(false, DOWNLOAD.failed); drawSettings(); });
    }, 1500);
  }).catch(() => { SU.fetchBusy = false; replaysMessage(false, DOWNLOAD.failed); drawSettings(); });
}

function poll(): void {
  if (!bridgeUp() || pageHidden()) return;  // No polling while the window is hidden or minimised
  refreshPendingMatch();
  sessionWatch();
  readStatus().then((s: A) => { if (s) renderStatus(s); }).catch(fault('poll/status'));
  loadLatest();
  readChecks();
  ask('update_status').then(need).then(renderUpdate).catch(fault('poll/update_status'));
  // While there is no account, the pick list follows the matches played (Setup open or the first run)
  // In the first run also while no answer came yet (the first run ends by itself on the answer)
  if ((SH.page === 'setup' || FR.on) && (needsAccount() || (FR.on && !YOU.reply))) loadRoster();
  // Home's Setup card reads the Epic sign-in on each poll; the Setup tab's dot and Match view need it once on any page
  if (SH.page === 'home' || !HS.replays) loadReplays();
}
// No work while the window is hidden. The 5 s poll runs only while the document shows; hidden stops it and the
// Session page's 2 s chain; shown again: the held surfaces of the page draw, one refresh at once, the poll again.
let pollTimer: ReturnType<typeof setInterval> | null = null, wasHidden = false;
function pollRun(): void {
  if (pollTimer === null && !pageHidden()) pollTimer = setInterval(poll, 5000);
}
function onVisibility(): void {
  if (pageHidden()) {
    wasHidden = true;
    if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; }
    clearTimeout(SX.timer);
    SX.timer = 0;  // No 2 s chain is pending (sessionWatch and the show below read it)
    return;
  }
  flush(SH.page);
  // The player may have fixed the settings text in the editor meanwhile
  if (SH.page === 'settings') loadSettings();
  if (shellHeld) drawShell();
  // the 2 s chain stopped while hidden (also when no hidden event came first: nothing pending)
  if (SH.page === 'session' && (wasHidden || !SX.timer)) loadSession();
  poll();
  wasHidden = false;
  pollRun();
}

// ---- Progress: one playlist's sessions from api.progress(playlist, range)
// The fault this guards against ("none of the stats change ... using any of the buttons", then "Couldn't load
// progress."): each click asked the engine again while the earlier answers were still on their way. pywebview runs
// each call on a thread of its own and the engine answers many reads at once far slower than one by one (22 calls in
// flight: 23 to 30 s each measured), so the page kept the old answer while the buttons moved, and the 30 s
// timer (bridge.ts TIMEOUT_MS) then drew the error card. Now each of the page's three reads (the page, the stat list, a
// trend) has at most one call in flight: a click while one waits only changes what the page wants; the answer to an
// older wish is dropped and the newest wish is asked when it lands.
// The page opens on 90 days, the range it shows selected (Progress.tsx DEFAULT_RANGE) and the engine's default.
// `game` changes when any page sees a new game (renderLatest); an answer to a call sent before the
// newest one is dropped and asked again, like one for a playlist or range the page left.
// `bands` the rank band picked for each playlist (none: the default, the own rank), kept for the app's life as the
// playlist and the range are; `own` the own rank's band each playlist's last answer named, so the compare row shows its
// tag and its default at once on a later visit; `bandLoad`: the load in flight is a band pick (the page does not dim:
// only the parts that follow the pick, Progress.tsx pg-band-busy). The band is part of each wish and each trend key.
const PG_RANGES = ['last20', '30d', '90d', 'all'] as const;
// The other ranges are asked 3 s after the page's last answer, once the user stops clicking: a call asked
// sooner competes with the next click's call on the engine and lands after it.
const PREFETCH_DELAY_MS = 3000;
const PG: A = {playlist: null, range: '90d', flying: '', data: undefined, busy: false, kept: false, game: 0,
  bands: {} as Record<string, string>, own: {} as Record<string, string | null>,
  bandsList: {} as Record<string, A[]>, bandLoad: false,
  cache: new Map<string, A>(), bgQueue: [] as {pl: string; range: string; band: string | null; key: string}[],
  bgTimer: 0 as ReturnType<typeof setTimeout> | 0, bgFlying: ''};
const pgPlaylist = (): string => PG.playlist || pgDefault();
const pgBand = (): string | null => PG.bands[pgPlaylist()] || null;
const pgKey = (pl: string, range: string, band: string | null): string => `${pl}|${range}|${band || ''}`;
const pgWish = (): string => pgKey(pgPlaylist(), PG.range, pgBand());
function pgDefault(): string {  // the playlist of the newest game, else 2v2
  const latest = latestResult && latestResult.latest, mode = latest ? String(latest.mode || latest.playlist || '') : '';
  const m = /\b(1v1|2v2|3v3)\b/.exec(mode);
  return m ? m[1]! : '2v2';
}
function takeProgressData(key: string, d: A): void {
  if (!d || d.ok === false) return;
  PG.cache.set(key, d);
  if (typeof d.playlist === 'string') {
    if ('own_band' in d) PG.own[d.playlist] = d.own_band || null;
    if (Array.isArray(d.bands)) PG.bandsList[d.playlist] = d.bands;
    if (sessionPlaylist() === d.playlist) drawSession();
  }
}
function dropProgressCache(playlist?: string | null): void {
  PG.game++;  // a call sent before the new game lands as stale: it cannot put an old answer back in the cache
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  PG.bgQueue = [];
  // Only the player's rank can change with a match. Keep the shipped band rows and the player's comparison.
  if (playlist) delete PG.own[playlist]; else PG.own = {};
  if (!playlist) {
    PG.cache.clear();
    PT.lists.clear();
    PTC.cache.clear();
    PTC.got.clear();
    PTC.asking.clear();
    return;
  }
  const prefix = `${playlist}|`;
  for (const k of [...PG.cache.keys()]) if (k.startsWith(prefix)) PG.cache.delete(k);
  for (const k of [...PTC.cache.keys()]) if (k.startsWith(prefix)) PTC.cache.delete(k);
  PT.lists.delete(playlist);
  if (PTC.for.startsWith(prefix)) { PTC.got.clear(); PTC.asking.clear(); }
}
function ensureSessionBands(): void {
  const pl = sessionPlaylist();
  if (!pl || pl === '1v1' || SH.page !== 'session' || pageHidden() || !bridgeUp()) return;
  // Only Progress supplies the player's rank. A null rank is a valid answer, not a missing one.
  if (pl in PG.own && (PG.bandsList[pl] || Array.isArray(SX.data.usual.bands))) return;
  // Each reader checks again when it finishes, so a stale or unrelated read cannot block the marker.
  if (PG.flying || PG.bgFlying || SX.bandsFlying) return;
  const game = PG.game;
  SX.bandsFlying = true;
  ask('progress', pl, '90d').then(need).then((d: A) => {
    if (PG.game === game) takeProgressData(pgKey(pl, '90d', null), d);
  }).catch(fault('ensureSessionBands')).finally(() => {
    SX.bandsFlying = false;
    if (PG.game !== game || sessionPlaylist() !== pl) ensureSessionBands();
  });
}
// A click on a rank of the compare row: the own rank (null) clears the pick. The page asks again at once; the
// pick shows at the click (the row reads PG.bands), never after the answer.
function pickBand(band: string | null): void {
  const pl = pgPlaylist();
  const next = band && band !== PG.own[pl] ? band : null;
  if ((PG.bands[pl] || null) === next) return;
  if (next) PG.bands[pl] = next; else delete PG.bands[pl];
  // a band pick while a playlist, range or retry load is in flight joins that load (its switch and its boxes stay):
  // only a load that is a band pick from its start takes the band pick's look
  PG.bandLoad = !PG.busy || PG.bandLoad;
  PG.refreshKept = true;
  drawSession();
  loadProgress();
}
// The stat trend: the picker's list (api.progress_stats, asked once per page open) and one stat's trend
// (api.progress_trend) for the page's playlist and range; the picked key stays for the app's life.
// The list follows the page's playlist (its stats and game counts are that playlist's): `listFor` is the playlist
// it was asked for; a new playlist asks it again and keeps the old list on screen until the answer lands.
// `listQuiet`: the list call in flight is a quiet one (no normal load waits for it); `held`: a new user's first
// list with stats, kept off the screen ("No stats yet" stays) until its trend answer is in.
const PT: A = {list: undefined, listFor: '', lists: new Map<string, A>(), key: '', trend: undefined, busy: false,
  seq: 0, listFlying: '', listQuiet: false, held: null};
const hasStats = (list: A): boolean => !!(list && Object.keys(list.stats || {}).length);
function drawProgress(): void {
  const pl = pgPlaylist();
  update('progress', {data: PG.data, playlist: pl, range: PG.range, busy: PG.busy && !PG.bandLoad, kept: PG.kept,
    onPlaylist: (p: string) => {
      PG.forceReload = p === PG.playlist; PG.refreshKept = true; PG.playlist = p; PG.bandLoad = false; loadProgress();
    },
    onRange: (r: string) => {
      PG.forceReload = r === PG.range; PG.refreshKept = true; PG.range = r; PG.bandLoad = false; loadProgress();
    },
    onRetry: () => { PG.forceReload = true; PG.refreshKept = true; PG.bandLoad = false; loadProgress(); },
    statList: PT.list, statKey: PT.key, trend: PT.trend, trendBusy: PT.busy,
    onStat: (key: string) => { PT.key = key; loadTrend(); },
    onTrendRetry: () => { if (PT.list === null) loadStatList(); else loadTrend(); },
    band: pgBand(), ownBand: pl in PG.own ? PG.own[pl] : undefined, bandBusy: PG.busy && PG.bandLoad, onBand: pickBand,
    replayDownload: replayDownloadOf(HS.replays),
    journal: journalStatsProps()});  // The Journal section (JournalStats.tsx)
}
function scheduleRangePrefetch(pl: string, currentRange: string, band: string | null, game: number): void {
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  PG.bgQueue = PG_RANGES.filter(r => r !== currentRange)
    .map(range => ({pl, range, band, key: pgKey(pl, range, band)}))
    .filter(item => !PG.cache.has(item.key));
  if (!PG.bgQueue.length) return;
  PG.bgTimer = setTimeout(() => { PG.bgTimer = 0; runRangePrefetch(game); }, PREFETCH_DELAY_MS);
}
function runRangePrefetch(game: number): void {
  if (!bridgeUp() || pageHidden() || PG.flying || PG.bgFlying || PG.game !== game) return;
  const pl = pgPlaylist(), band = pgBand();
  while (PG.bgQueue.length) {
    const item = PG.bgQueue.shift()!;
    if (item.pl !== pl || item.band !== band) { PG.bgQueue = []; return; }
    if (PG.cache.has(item.key)) continue;
    PG.bgFlying = item.key;
    (item.band ? ask('progress', item.pl, item.range, item.band) : ask('progress', item.pl, item.range))
      .then(need).then((d: A) => d || null, () => null).then((d: A) => {
        PG.bgFlying = '';
        if (PG.game === game && d && d.ok !== false) takeProgressData(item.key, d);
        if (PG.busy && !PG.flying) { askProgress(); return; }
        if (PG.bgQueue.length) PG.bgTimer = setTimeout(() => { PG.bgTimer = 0; runRangePrefetch(game); }, 0);
      }).catch(fault('runRangePrefetch')).finally(ensureSessionBands);
    return;
  }
}
// Kept answers draw immediately with kept=true, busy=false and refresh quietly in the background.
// Uncached answers keep the old data on screen with busy=true until the new answer lands.
function loadProgress(game = false): void {
  const background = !!PG.bgLoad;
  const forceReload = !!PG.forceReload;
  const refreshKept = !!PG.refreshKept;
  PG.bgLoad = false;
  PG.forceReload = false;
  PG.refreshKept = false;
  if (!PG.playlist) PG.playlist = pgDefault();
  if (!bridgeUp()) { drawProgress(); return; }
  if (game) PG.game++;
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  PG.bgQueue = [];
  const pl = PG.playlist, range = PG.range, band = pgBand(), wish = pgKey(pl, range, band);
  const hit = !game && !forceReload ? PG.cache.get(wish) : undefined;
  if (hit) {
    PG.data = hit;
    PG.kept = true;
    PG.busy = false;
    PG.bandLoad = false;
    const cachedList = PT.lists.get(pl);
    if (cachedList && hasStats(cachedList)) {
      PT.list = cachedList;
      PT.listFor = pl;
      if (!PT.key || !(cachedList.stats && cachedList.stats[PT.key])) {
        PT.key = (cachedList.default || [])[0] || Object.keys(cachedList.stats || {})[0] || '';
      }
    }
    const cachedTrend = PT.key ? PTC.cache.get(`${wish}|${PT.key}`) : undefined;
    if (cachedTrend) { PT.trend = cachedTrend; PT.busy = false; }
    drawProgress();
    // the refresh schedules the other ranges when it lands; with no refresh they are asked now (the clear above
    // dropped a queue a page open cut short)
    if (refreshKept) askProgress(); else scheduleRangePrefetch(pl, range, band, PG.game);
    if (hasStats(PT.list) && PT.listFor === pl) {
      if (refreshKept || !cachedTrend) loadTrend(true);
      else trendAhead();  // A kept trend drawn on the page's open asks the other chips ahead, as a landed one
    } else if (refreshKept || PT.listFor !== pl) loadStatList(true);
    return;
  }
  PG.kept = false;
  if (!game || PG.busy) {
    if (!background) {
      PG.busy = true;
      if (forceReload) PTC.for = '';  // An explicit reload asks each trend again
      if (PT.key) PT.busy = true;
      drawProgress();
    }
  }
  askProgress();
  const cachedList = !game && !forceReload ? PT.lists.get(pl) : undefined;
  if (hasStats(PT.list) && PT.listFor === pl) {
    if (background) loadTrend(true); else loadTrend(game);
  } else if (cachedList && hasStats(cachedList)) {
    PT.list = cachedList;
    PT.listFor = pl;
    if (!PT.key || !(cachedList.stats && cachedList.stats[PT.key])) {
      PT.key = (cachedList.default || [])[0] || Object.keys(cachedList.stats || {})[0] || '';
    }
    drawProgress();
    if (PT.key) { if (background) loadTrend(true); else loadTrend(game); }
  } else {
    if (background) loadStatList(true); else loadStatList(game);
  }
}
// One api.progress call at a time; stores valid answers in PG.cache and schedules background
// prefetch of the other ranges of the active playlist and band.
// An answer is quiet only while no click waits for it (PG.busy read when it lands, not when it was asked): a click
// that comes while a background refresh is out waits for that refresh, so its answer, same or failed, ends the wait.
function askProgress(): void {
  if (PG.flying) return;  // the call in flight asks again for the newest wish when it lands
  const pl = pgPlaylist(), range = PG.range, band = pgBand();
  const wish = PG.flying = pgKey(pl, range, band), game = PG.game;
  const landed = (d: A): void => {
    PG.flying = '';
    if (PG.game === game && d && d.ok !== false) takeProgressData(wish, d);
    if (pgWish() !== wish || PG.game !== game) { askProgress(); return; }
    const busy = !!PG.busy;
    if (!(d && d.ok !== false)) {
      if (!busy && ((PG.data && PG.data.ok !== false) || SH.page !== 'progress')) return;
      PG.data = d;
      PG.busy = false;
      PG.bandLoad = false;
      drawProgress();
      return;
    }
    const same = !busy && PG.data && JSON.stringify(PG.data) === JSON.stringify(d);
    if (!same) PG.data = d;
    PG.busy = false;
    PG.bandLoad = false;
    if (!same) drawProgress();
    scheduleRangePrefetch(pl, range, band, game);
  };
  (band ? ask('progress', pl, range, band) : ask('progress', pl, range))
    .then(need).then((d: A) => d || null, () => null).then(landed).catch(fault('askProgress')).finally(ensureSessionBands);
}
function warmProgress(): void {
  if (!bridgeUp() || PG.data !== undefined || PG.flying) return;
  PG.bgLoad = true;
  loadProgress();
}
function loadStatList(game = false): void {
  if (!bridgeUp()) return;
  // Quiet only while no normal load of the page or the list waits
  const quiet = game && !PG.busy && !(PT.listFlying && !PT.listQuiet);
  PT.held = null;
  ++PT.seq;  // a trend in flight belongs to the list asked before; its answer is not drawn
  if (!quiet) {
    PT.listQuiet = false;
    if (!hasStats(PT.list)) { PT.list = undefined; drawProgress(); }
  }
  if (PT.listFlying) return;  // One call at a time; the call in flight asks again when the playlist moved on
  PT.listQuiet = quiet;
  askStatList();
}
function askStatList(): void {
  const playlist = PT.listFlying = PG.playlist || pgDefault(), game = PG.game;
  const landed = (d: A): void => {
    PT.listFlying = '';
    const list = d && d.ok !== false ? d : null;
    if (PG.game === game && list) PT.lists.set(playlist, list);
    if ((PG.playlist || pgDefault()) !== playlist || PG.game !== game) { askStatList(); return; }
    const quiet = PT.listQuiet;
    PT.listQuiet = false;
    // A quiet call's failed answer keeps the drawn list of this playlist (only of this playlist)
    if (quiet && !list && PT.list && PT.listFor === playlist) { if (!PT.key || !hasStats(PT.list)) PT.busy = false; return; }
    const key = list && !(PT.key && list.stats && list.stats[PT.key])
      ? (list.default || [])[0] || Object.keys(list.stats || {})[0] || '' : PT.key;
    // A first list with stats waits off the screen for its trend: the drawn "No stats yet" (or the list's
    // error) stays, no boxes
    if (quiet && list && key && PT.list !== undefined && !hasStats(PT.list)) {
      PT.held = {list, for: playlist};
      PT.key = key;
      loadTrend(true);
      return;
    }
    PT.list = list;
    PT.listFor = playlist;
    PT.key = key;
    // the card shows the list's Try again (a failed list) or "No stats yet" (no key): no trend is asked, nothing waits
    if (!PT.list || !PT.key) PT.busy = false;
    drawProgress();
    if (PT.list && PT.key) loadTrend(quiet);
  };
  ask('progress_stats', playlist).then(need).then((d: A) => d, () => null).then(landed).catch(fault('askStatList'));
}
// Trend answers kept in PTC.cache across playlist/range/band switches until a new game drops them.
const PTC: A = {for: '', got: new Map<string, A>(), cache: new Map<string, A>(), asking: new Map<string, Promise<A>>(),
  ahead: 0, gate: Promise.resolve()};
class Stale extends Error {}
// The picked band is part of the key: a band pick asks each trend again (the band's strip)
const trendFor = (): string => `${PG.playlist || pgDefault()}|${PG.range}|${pgBand() || ''}`;
function askTrend(key: string, ahead = false): Promise<A> {
  const at = trendFor();
  if (PTC.for !== at) { PTC.for = at; PTC.got.clear(); PTC.asking.clear(); }
  const held = PTC.asking.get(key);
  if (held) return held;
  const playlist = PG.playlist || pgDefault(), range = PG.range, band = pgBand(), game = PG.game;
  const mine = (): boolean => PTC.for === at && PTC.asking.get(key) === call;
  const call: Promise<A> = PTC.gate.then(() => {
    if (PTC.for !== at) throw new Stale('the page left this playlist and range');
    if (!ahead && key !== PT.key) throw new Stale('a newer click replaced this stat');
    return (band ? ask('progress_trend', playlist, range, key, band) : ask('progress_trend', playlist, range, key)).then(need);
  }).then((d: A) => {
    if (PG.game === game && d && d.ok !== false) PTC.cache.set(`${at}|${key}`, d);
    if (mine()) { PTC.asking.delete(key); if (d && d.ok !== false) PTC.got.set(key, d); }
    return d;
  }, (e: unknown) => { if (mine()) PTC.asking.delete(key); throw e; });
  PTC.asking.set(key, call);
  PTC.gate = call.then(() => undefined, () => undefined);
  return call;
}
const onIdle = (f: () => void): void => {
  const w = window as A;
  if (typeof w.requestIdleCallback === 'function') w.requestIdleCallback(f, {timeout: 1000}); else setTimeout(f, 50);
};
function trendAhead(): void {
  const at = trendFor(), run = ++PTC.ahead;
  const next = (): void => {
    if (run !== PTC.ahead || PTC.for !== at || SH.page !== 'progress' || pageHidden()) return;
    const busy = [...PTC.asking.values()][0];
    if (busy) { busy.then(() => onIdle(next), () => onIdle(next)); return; }
    const key = ((PT.list && PT.list.default) || [])
      .find((k: string) => !PTC.got.has(k) && !PTC.cache.has(`${at}|${k}`));
    if (key) askTrend(key, true).then(() => onIdle(next), () => {});
  };
  onIdle(next);
}
// Checks PTC.cache first on a switch; on a new game drops cached trends and reloads quietly.
function loadTrend(game = false): void {
  if (!bridgeUp() || !PT.key) return;
  const quiet = game && !PT.busy;
  const seq = ++PT.seq;
  const at = trendFor();
  if (game) { PTC.got.clear(); PTC.asking.clear(); }  // calls sent before the game no longer fill the cache (mine())
  const got = !game
    ? (PTC.for === at ? PTC.got.get(PT.key) : undefined) ?? PTC.cache.get(`${at}|${PT.key}`)
    : undefined;
  if (got) {
    PT.trend = got;
    PT.busy = false;
    drawProgress();
    return;
  }
  if (!quiet) { PT.busy = true; drawProgress(); }
  const landed = (d: A): void => {
    if (seq !== PT.seq || at !== trendFor()) return;
    if (PT.held) { PT.list = PT.held.list; PT.listFor = PT.held.for; PT.held = null; PT.trend = undefined; }
    if (d && d.ok !== false) { PT.trend = d; PT.busy = false; drawProgress(); trendAhead(); return; }
    if (PT.busy || !PT.trend) { PT.trend = null; PT.busy = false; drawProgress(); }  // quiet: a good drawn trend stays
  };
  askTrend(PT.key).then(landed, (e: unknown) => { if (!(e instanceof Stale)) landed(null); })
    .catch(fault('loadTrend'));
}

// ---- The journal (backpost/app_engine.py JournalApi). The Journal tab (JournalPage.tsx) and Setup card
// (Journal.tsx) share JR and JS; the Journal tab's dot lights when JR.dot and JR.reminders are both true.
const JOURNAL_POLL_MS = 60000;  // the day's turn and Rocket League's start reach the dot within a minute
function journalTake(r: A, entry: boolean): void {
  if (entry && r.entry && typeof r.entry === 'object' && !Array.isArray(r.entry)) JR.entry = r.entry;
  if (Array.isArray(r.names)) JR.names = r.names;
  if (Array.isArray(r.moods)) JR.moods = r.moods;
  if ('last_sleep' in r) JR.lastSleep = typeof r.last_sleep === 'number' ? r.last_sleep : null;
  if (typeof r.dot === 'boolean') JR.dot = r.dot;
  if (typeof r.enabled === 'boolean') journalOn(r.enabled, false);
  if (typeof r.reminders === 'boolean') JR.reminders = r.reminders;
  else if (typeof r.journal_reminders === 'boolean') JR.reminders = r.journal_reminders;
  // Until a settings answer says it, the engine's own entry tells: a lit dot, or an entry not complete whose
  // `incomplete` flag is the reminders setting (journal.entry: incomplete = not complete and reminders)
  const e = JR.entry;
  if (JR.reminders === null && r.dot === true) JR.reminders = true;
  else if (JR.reminders === null && e && e.complete === false && typeof e.incomplete === 'boolean') {
    JR.reminders = e.incomplete;
  }
}
/** The Journal switch as an answer says it. A change draws the shell (the tab and its dot), the Journal and
 * Setup (its row); turned off while the Journal page is open, the shell goes to Home; on again (a save or a settings
 * answer), the entry is read again: nothing was read while it was off. `draw` false: the caller draws. */
function journalOn(on: boolean, draw = true): void {
  if (JR.enabled === on) return;
  const back = on && JR.enabled === false;
  JR.enabled = on;
  if (!on && SH.page === 'journal') go('home');
  if (back) loadJournal();  // on again: the card shows the engine's entry (the entries stay stored)
  if (!draw) return;
  drawShell();
  drawJournal();
  drawSetup();
}
function drawJournal(): void {
  update('journal', {entry: journalProps(), stats: journalStatsProps(), reminders: JR.reminders === true});
}
function loadJournal(): void {
  if (!bridgeUp() || JR.asking) return;
  JR.asking = true;
  JR.at = Date.now();
  const seq = JR.seq;
  ask('journal_today').then((res: A) => {
    const r = res.ok ? res.data : null;
    const first = JR.status === 'loading';
    if (r && typeof r === 'object' && r.ok !== false) {
      journalTake(r, seq === JR.seq);  // a save sent meanwhile: its own answer holds the entry
      if (JR.entry) JR.status = 'ready';
      else JR.status = 'failed';
    } else if (JR.status !== 'ready') JR.status = 'failed';
    JR.asking = false;
    // Journal opened first: Setup's row leaves its loading form now, not at Setup's first open
    drawSetup(first && JR.status !== 'loading');
    drawJournal();
    drawShell();
  }).catch((err: unknown) => {
    JR.asking = false;
    if (JR.status !== 'ready') { JR.status = 'failed'; drawSetup(); drawJournal(); }
    fault('loadJournal')(err);
  });
}
function retryJournal(): void {
  if (!bridgeUp()) return;
  if (JR.status !== 'loading') { JR.status = 'loading'; drawJournal(); drawSetup(); }
  loadJournal();
}
// The status poll: a read when Rocket League starts or stops and once a minute (never while the window is hidden).
// Also at each poll (5 s) while the entry and Rocket League disagree: Rocket League runs and the entry is the
// next session's, or it does not run and the entry is a session's (the session row opens and closes a moment after the
// process). It stops when they agree. While the Journal is off nothing is read.
function journalPoll(s: A): void {
  const rl = s && typeof s.rl_running === 'boolean' ? s.rl_running : null;
  const turned = rl !== JR.rl;
  JR.rl = rl;
  if (pageHidden() || JR.enabled === false) return;
  const day = JR.entry ? JR.entry.day : null;
  const disagree = rl !== null && day !== null && (rl ? day === NEXT_DAY : day !== NEXT_DAY);
  if (turned || disagree || Date.now() - JR.at >= JOURNAL_POLL_MS) loadJournal();
}
// A pick shows at the click; the answer holds the entry as stored (also on a refusal or a fault: the pick goes back).
function journalSave(field: JournalField, value: A): void {
  if (!JR.entry) return;
  const seq = ++JR.seq;
  JR.entry = {...JR.entry, [field]: value};
  drawSetup();
  drawJournal();
  JR.chain = JR.chain.then(() => ask('journal_save', field, value)).then((res: A) => {
    const r = res.ok ? res.data : null;
    JR.saveFault = !(r && r.ok !== false);
    if (r && typeof r.enabled === 'boolean') journalOn(r.enabled);
    if (seq !== JR.seq) return;
    if (r && r.entry) JR.entry = r.entry;
    if (JR.entry && JR.entry.state !== 'empty') JR.dot = false;
    drawSetup();
    drawJournal();
    drawShell();
    // an unknown stored entry (the call failed) or an entry emptied again (the dot may light): read the day again
    if (!(r && r.entry) || (JR.entry && JR.entry.state === 'empty')) loadJournal();
  }).catch(fault('journalSave'));
}
function journalNames(name: 'journal_add_name' | 'journal_rename_name' | 'journal_remove_name', ...args: A[]): void {
  JR.chain = JR.chain.then(() => (ask as A)(name, ...args)).then((res: A) => {
    const r = res.ok ? res.data : null;
    if (r && Array.isArray(r.names)) JR.names = r.names;
    JR.nameNote = r && r.ok !== false ? null : (r && r.message) || "Couldn't save the journal.";
    drawSetup();
    drawJournal();
  }).catch(fault('journalNames'));
}
function journalProps(): A {
  return {status: JR.status, entry: JR.entry, names: JR.names, moods: JR.moods || undefined, lastSleep: JR.lastSleep,
    saveFault: JR.saveFault, nameNote: JR.nameNote, onSave: journalSave, reminders: JR.reminders === true,
    onAddName: (n: string) => journalNames('journal_add_name', n),
    onRenameName: (id: number, n: string) => journalNames('journal_rename_name', id, n),
    onRemoveName: (id: number) => journalNames('journal_remove_name', id),
    onRetry: retryJournal};
}
// journal_stats covers all ranked playlists and no longer follows Progress playlist/range.
function loadJournalStats(quiet = false): void {
  if (!bridgeUp()) return;
  if (!quiet) {
    if (JS.status === 'ready') JS.busy = true; else JS.status = 'loading';
    drawJournal();
  }
  if (JS.flying) { JS.again = true; return; }
  JS.flying = true;
  (ask as A)('journal_stats').then((res: A) => {
    JS.flying = false;
    if (JS.again) { JS.again = false; loadJournalStats(true); return; }
    const r = res.ok ? res.data : null;
    const hasGroups = !!(r && r.ok !== false && r.groups && typeof r.groups === 'object' && !Array.isArray(r.groups));
    if (hasGroups) { JS.data = r; JS.status = 'ready'; }
    else if (!quiet || JS.status !== 'ready') JS.status = 'failed';
    JS.busy = false;
    drawProgress();
    drawJournal();
  }).catch((err: unknown) => {
    JS.flying = false;
    JS.busy = false;
    if (!quiet || JS.status !== 'ready') { JS.status = 'failed'; drawJournal(); }
    fault('loadJournalStats')(err);
  });
}
function retryJournalStats(): void {
  if (!bridgeUp()) return;
  if (JS.flying) {
    if (JS.status !== 'loading') { JS.status = 'loading'; drawJournal(); }
    return;
  }
  loadJournalStats();
}
function journalStatsProps(): A {
  return {status: JS.status, data: JS.data, busy: JS.busy, group: JS.group,
    onGroup: (g: string) => { JS.group = g; drawProgress(); drawJournal(); },
    onRetry: retryJournalStats};
}

function go(name: PageName): void {
  if (name === 'journal' && JR.enabled === false) name = 'home';  // No Journal page while it is off
  cancelCapture(true);  // a page change ends a capture on its way
  if (name === 'settings') dropSettingsEdits();  // Settings always opens clean
  showPage(name);
  if (name === 'matches') openMatches();
  if (name === 'home') { loadHomeSession(); void loadList(); }
  if (name === 'session') openSession(null);  // The newest non-empty run
  if (name === 'progress') loadProgress();
  if (name === 'progress' && JS.status === 'loading') loadJournalStats(true);
  if (name === 'journal') { loadJournal(); loadJournalStats(); }
  if (name === 'settings') { ST.fileNote = null; ST.helpNotes = {}; loadApp(); loadSettings(); }  // A new read drops an old open's note
  if (name === 'settings' && !SU.checks) readChecks();  // The Restore row needs the checks' undo flag
}
// The drawn title bar's controls (close hides to the tray through on_closing)
function renderWinState(r: A): void {
  if (r && typeof r.maximized === 'boolean' && r.maximized !== SH.maximized) { SH.maximized = r.maximized; drawShell(); }
}
function windowControl(what: string): void {
  if (bridgeUp()) ask('window_control', what as A).then(need).then(renderWinState).catch(fault('windowControl'));
}
// Settings' Copy diagnostics: the zip goes to Downloads and the clipboard; the reply is the card's note line
function copyDiagnostics(): void {
  if (!bridgeUp() || (ST.diagnostics && ST.diagnostics.busy)) return;
  ST.diagnostics = {busy: true, note: null};
  drawSettings();
  ask('copy_diagnostics').then(need).then((r: A) => {
    ST.diagnostics = {busy: false, note: {ok: !!(r && r.ok), text: (r && r.text) || NO_ANSWER}};
    drawSettings();
  }).catch(() => { ST.diagnostics = {busy: false, note: {ok: false, text: NO_ANSWER}}; drawSettings(); });
}

declare global {
  interface Window {
    backpostOpenMatch?: (id: unknown) => void;
    backpostOpenLive?: (guid: unknown) => void;
    backpostOpenSession?: (id: unknown) => void;
    /** app.py's fallback when it cannot hide the WebView2 control: false while in the tray, true when shown. */
    backpostHostShown?: (shown: unknown) => void;
  }
}

/** Starts the app window: the shell's first frame, the shown page's surfaces with what they have (the other pages
 * hold theirs until they show), the routes and the poll. */
export function start(): void {
  // app.py runs these (evaluate_js): the tray, the overlay's chord and a session's end open their page
  window.backpostOpenMatch = openRoute;
  window.backpostOpenLive = openLive;
  window.backpostOpenSession = openSession;
  // A real change is a screen change for the loading shapes (loading.ts hears only visibilitychange and page flips)
  window.backpostHostShown = (shown: unknown) => { const was = pageHidden(); hostHidden = shown === false; onVisibility(); if (pageHidden() !== was) screenChanged(); };
  drawShell();
  drawLatestCard();
  drawHomeSetup(); drawHomeSession(); renderHomeRecent();
  drawSetup(); drawProgress(); drawJournal(); drawSession(); drawMatches(); drawMatchView(); drawSettings();
  window.addEventListener('hashchange', routeHash);
  window.addEventListener('keydown', matchKeys);  // Newer / Older / back keys on an open match
  window.addEventListener('focus', clipboardCheck);
  window.addEventListener('blur', clipboardArm);
  let winStateTimer: ReturnType<typeof setTimeout> | undefined;
  window.addEventListener('resize', () => {
    clearTimeout(winStateTimer);
    winStateTimer = setTimeout(() => windowControl('state'), 200);
  });
  window.addEventListener('pywebviewready', poll);
  if (bridgeUp()) poll();
  routeHash();  // The app opened on '#match/<id>' shows that match
  document.addEventListener('visibilitychange', onVisibility);
  pollRun();
}
