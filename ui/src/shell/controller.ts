// The app window's controller (it replaces backpost/static/app/app.js). With its parts (core.ts, shortcuts.ts,
// restore.ts, journal.ts, progress.ts) it owns the poll, the state and every bridge call, and hands each surface one
// props object (update(id, props), ui/src/mount.ts). The shell itself is the surface "shell" (Shell.tsx): the band
// (tabs, status chip, gear), message bars and the page frames. Nothing here builds markup: every string from data
// reaches the page as React text. Nothing here focuses an element or the window on its own; only a user's click (a
// message-bar action) moves the page.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {screenChanged} from '../loading';
import {bridgeUp, type CallResult, replayDownloadOf} from '../bridge';
import {type Bar, type LiveCard, type PageName, type ShellProps, tabsOf, type TabStatus} from './Shell';
import type {CardState} from '../surfaces/MatchCard';
import {APP_NAME, barTextOn, dataFolderProblem, dataFolderText, DB_STOP_STATES, type DbAction, type DbStop, dbStop,
  DOWNLOAD, EPIC_ONLY_TITLE, FALLBACK_TEXT, REPLAY, stopText} from './words';
import {setupVerdict} from './setupVerdict';
import {CHIP_SETUP_NEEDED, chipName, tabStatus} from './tabStatus';
import {goalFacts} from './goalFacts';
import {savedWord} from './saveWord';
import {rowShown} from '../surfaces/Matches';
import {clock} from '../format';
import {LOBBIES} from '../parts/lobbies';
import {endKeyRecording} from '../surfaces/Hotkeys';
import {ask, askAction, DRAWN, fault, flush, GOOD_AT, handOver, HELD, need, NO_ANSWER, pageHidden, ROOT, setHostHidden,
  SH, SIG, update} from './core';
import {cancelCapture, CAP, HK, resetAllBindings, setBinding, startCapture, undoBinding} from './shortcuts';
import {BR, cancelBackupCopy, closeBackupRestore, confirmBackupRestore, loadBackupRestore, lookInFolder,
  openBackupRestore, pickBackupCopy, resetBackupPage, undoBackupRestore} from './restore';
import {closeJournalPast, drawJournal, journalOn, journalPoll, journalProps, JR, JS, loadJournal, loadJournalStats,
  refreshJournalStats} from './journal';
import {askProgress, drawProgress, dropProgress, dropProgressCache, loadProgress, PG, pgPlaylist, PT, PTC,
  warmProgress} from './progress';

type A = any;

const RUNNING: Record<string, 1> = {starting: 1, watching: 1, restarting: 1};
// The database stop states are terminal too: the Setup row reads Problem and the error bar shows
const BAD: Record<string, 1> = {locked: 1, config_error: 1, crashed: 1};
DB_STOP_STATES.forEach(state => { BAD[state] = 1; });
// The database stop states (words.ts dbStop): plain words and one action each, no raw engine line
let action: string | null = null;
let actionBusy = false;
let dbNow: DbStop | null = null;
let lastStatus: A = null;
const ACTION_FAILED: Record<Exclude<DbAction, 'restore'>, string> = {
  restart: 'The restart did not work. Try again.',
  update: 'The restart did not work. Try again.',
  open_data: "Data folder didn't open. Try again.",
};
function setActionError(title: string, text: string, retry?: () => void): void {
  bars.action = {kind: 'error', title, text, action: retry ? 'Try again' : undefined, run: retry};
  drawShell();
}
function clearActionError(): void {
  if (bars.action) { bars.action = null; drawShell(); }
}
function runDb(a: DbAction): void {
  if (a === 'restore') {
    clearActionError();
    go('settings');
    openBackupRestore(true);
    return;
  }
  if (!bridgeUp() || actionBusy) return;
  actionBusy = true;
  clearActionError();
  const done = (ok: boolean): void => {
    actionBusy = false;
    if (ok) { poll(); return; }
    setActionError(a === 'update' ? 'Update restart failed' : a === 'restart' ? 'Restart failed' : 'Folder did not open',
      ACTION_FAILED[a], () => runDb(a));
  };
  if (a === 'restart') {
    askAction('restart').then(() => done(true), () => done(false));
  } else if (a === 'update') {
    ask('restart_to_update').then(need).then((ok: A) => done(ok !== false), () => done(false));
  } else {
    ask('open_folder', 'data').then(need)
      .then((r: A) => done(r !== false && (!r || r.ok !== false)), () => done(false));
  }
}

let shellSig = '', shellHeld = false;
export function drawShell(): void {
  if (pageHidden()) { shellHeld = true; return; }
  shellHeld = false;
  const props: ShellProps = {
    page: SH.page, split: SH.split, status: SH.status, maximized: SH.maximized, bars: barsOf(SH.page),
    setup: setupVerdict(HS.checks, HS.replays),  // Setup tab's own verdict only
    // Journal tab's yellow dot when reminders are on; no tab and no dot while the Journal is off
    journal: JR.enabled !== false,
    journalDot: !!(JR.enabled !== false && JR.dot && JR.reminders === true),
    paneTop: SH.paneTop,
    listTop: SH.listTop,
    // A lost match has no live rows or goals: the card shows its facts, no details below it
    live: latestLive && latestLiveOpen && latestLive.lost !== true ? liveCard(latestLive) : null, text: liveText(),
    onGo: go, onGear: () => go(SH.page === 'settings' ? 'home' : 'settings'), onWindow: windowControl,
    onSwitch: switchOnOff,  // The status chip is the On/Off button
    onRestartOverlay: restartOverlay,
    onRestartEngine: () => runDb('restart'),
  };
  const sig = JSON.stringify(props);  // the data only (functions drop out): unchanged props are not handed again
  if (sig === shellSig) return;
  shellSig = sig;
  update('shell', props);
}
const pageHistory: PageName[] = [];
let goingBack = false;
function showPage(name: PageName): void {
  // Leaving Settings drops its refusals, the Saved marks with their Undo and the Restore outcome
  // (every page change comes through here: go(), the tab bar, the bars' Open Setup)
  if (SH.page !== name && !goingBack) {
    if (pageHistory[pageHistory.length - 1] !== SH.page) pageHistory.push(SH.page);
    if (pageHistory.length > 20) pageHistory.shift();
  }
  if (SH.page !== name && bars.action) bars.action = null;
  if (SH.page === 'settings' && name !== 'settings') { dropSettingsEdits(); clipboardArm(); }
  if (YOU.editing && SH.page === 'setup' && name !== 'setup') cancelAccountEdit();
  if (SH.page === 'session' && name !== 'session') { clearTimeout(SX.timer); SX.timer = 0; stopStrip(); }
  if (name !== 'journal') closeJournalPast();  // while the page still takes its props: no row stays in a hidden page
  SH.page = name;
  flush(name);
  drawShell();
  if (name === 'setup' || name === 'settings') loadReplays();  // Once per visit
  if (name === 'setup') { loadRoster(); runChecks(); loadJournal(); loadSettings(); }
}
function goBack(): void {
  if (SH.page === 'matches' && SH.split) { backFromMatch(); return; }
  while (pageHistory.length > 0) {
    const prev = pageHistory.pop()!;
    if (prev === SH.page) continue;
    if (prev === 'journal' && JR.enabled === false) continue;
    goingBack = true;
    try { go(prev); } finally { goingBack = false; }
    return;
  }
}

// ---- Matches: the table when no match is open; the rail beside the match when one is
export const MX: A = {list: null, listError: null, cursor: null, hasMore: false, moreLoading: false, moreError: false,
  listGen: 0, topGen: 0, moreGen: 0, listAsking: false, page1Count: 0,
  sel: null, liveSel: null, liveLookup: null, visit: 0, liveAsking: false, detail: null, detailId: null, tab: 'overview',
  loading: false, error: '', mode: '', seq: 0, reveal: false, band: null, bandAsk: false, listRetrying: false, olderRows: []};
// MX.visit takes a new value when a match is opened, the same one again too (one opening may raise it twice: compare it,
// never count with it). A retry, a new rank and a live-only match that becomes its game leave it as it is.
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
export const T = (key: string, values?: Record<string, unknown>): string => fill(String(TEXT[key] || ''), values);
const dots = (text: unknown): string[] => String(text == null ? '' : text).split(' · ');
const liveText = () => ({tag_for: T('tag_for'), tag_against: T('tag_against'), no_goals: none('no_goals')});

function matchesMode(mode: string): void { MX.reveal = false; MX.mode = mode; drawMatches(); }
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
  MX.backTo = null;
  const same = SH.page === 'matches' && SH.split && MX.liveSel === key;
  if (!same) { MX.reveal = true; MX.visit++; }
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
/** Targeted lookup for a live-only match not in the loaded list (e.g. an older session opened from Session).
 * Uses Api.live_match when available, falling back to loadList() when the bridge stub lacks it. */
function askLive(key: string): void {
  MX.liveAsking = true;
  MX.liveLookup = null;
  drawMatchView();
  const finish = (): void => {
    MX.liveAsking = false;
    if (MX.liveSel === key && SH.page === 'matches' && !liveToGame()) drawMatchView();
  };
  if (bridgeUp()) {
    ask('live_match', key).then(need).then((r: A) => {
      if (MX.liveSel !== key) return;
      if (r && r.ok && r.game_id != null) {
        MX.liveAsking = false;
        openMatch(r.game_id, 'overview', MX.reveal);
        return;
      }
      if (r && r.ok && r.row) {
        MX.liveLookup = {key, row: r.row, session: String(r.session || ''), newer: null, older: null};
        finish();
        return;
      }
      void loadList().then(finish);
    }).catch(() => void loadList().then(finish));
    return;
  }
  void loadList().then(finish);
}
/** A list key from the pane's Newer and Older: "g<id>" opens the game, "live-<guid>" the live-only match. */
function openKey(key: string): void {
  if (key.startsWith('live-')) openLiveMatch(key.slice(5)); else openMatch(key.slice(1), MX.tab, undefined, true);
}
function liveOf(): A {
  if (!MX.liveSel) return null;
  const rows = listRows();
  const at = rows.findIndex(r => r.row.replay === false && guidKey(r.row.match_guid) === MX.liveSel);
  if (at >= 0) {
    const at1 = rows[at - 1], at2 = rows[at + 1];
    return {row: rows[at]!.row, session: rows[at]!.session, newer: at1 ? rowKey(at1.row) : null, older: at2 ? rowKey(at2.row) : null};
  }
  if (MX.liveLookup && MX.liveLookup.key === MX.liveSel) return MX.liveLookup;
  return null;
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
  const props = {list: MX.list, error: MX.listError || '', mode: MX.mode, sel: MX.sel, selLive: MX.liveSel,
    visit: MX.visit, hasMore: !!MX.hasMore, moreLoading: !!MX.moreLoading, moreError: !!MX.moreError,
    onGame: openMatch, onLive: openLiveMatch, onSession: openSession, onRailLive: openLiveMatch, onMode: matchesMode, onTable: showTable,
    listRetrying: !!MX.listRetrying, olderRows: MX.olderRows, onRetry: retryList, onLoadMore: loadMore, onMoreRetry: loadMore};
  update('matches-list', props);
  update('matches-rail', props);
}
// Try again on a failed list: the error stays, with its button busy, until the newest list answer (loadList's shown)
function retryList(): void {
  if (!bridgeUp() || MX.listRetrying) return;
  MX.listRetrying = true;
  void loadList(true);
  drawMatches();
}
function loadList(reset = false): Promise<void> {
  if (!bridgeUp()) return Promise.resolve();
  const merge = !reset && !!MX.list;
  const gen = merge ? MX.listGen : ++MX.listGen;
  const topGen = ++MX.topGen;
  if (!merge) {
    MX.moreGen++;
    MX.moreLoading = false;
    MX.moreError = false;
  }
  // An open live-only match follows the new list: its game once the replay is read, else its row redrawn
  // (only on Matches: the Matches tab itself opens the table, so another page never jumps there)
  const shown = (): void => { MX.listAsking = false; MX.listRetrying = false; revealOpen(); drawMatches(); renderHomeRecent(); if (MX.liveSel && SH.page === 'matches' && !liveToGame()) drawMatchView(); };
  MX.listAsking = true;
  return ask('matches').then(need).then((r: A) => {
    if (MX.listGen !== gen || MX.topGen !== topGen) return;
    takeEmpty(r);
    if (r && r.ok) {
      const freshSessions: A[] = Array.isArray(r.sessions) ? r.sessions : [];
      MX.page1Count = freshSessions.length;
      if (merge && MX.list && Array.isArray(MX.list.sessions)) {
        // New games push the oldest held sessions off the first page: they stay, with the cursor behind them. The answer
        // replaces the list when nothing is older than it, and when the two share no session: others may lie between
        // them, and only the new cursor reaches those
        const last = MX.list.sessions.map((old: A) => freshSessions.some((fresh: A) => sameSession(old, fresh))).lastIndexOf(true);
        const kept = MX.list.sessions.slice(last + 1);
        if (r.has_more && last >= 0 && (kept.length > 0 || MX.moreLoading)) {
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
      MX.moreGen++;
      MX.moreLoading = false;
      MX.moreError = false;
    } else MX.listError = (r && r.error) || "Matches didn't load. Try again.";
    shown();
  }).catch(() => { if (MX.listGen !== gen || MX.topGen !== topGen) return; MX.listError = "Matches didn't load. Try again."; shown(); });
}
function loadMore(): void {
  if (!bridgeUp() || !MX.list || !MX.hasMore || !MX.cursor || MX.moreLoading) return;
  const gen = MX.listGen;
  const moreGen = ++MX.moreGen;
  const cursor = MX.cursor;
  MX.moreLoading = true;
  MX.moreError = false;
  MX.olderRows = [];
  drawMatches();
  ask('matches', cursor).then(need).then((r: A) => {
    if (MX.listGen !== gen || MX.moreGen !== moreGen || MX.cursor !== cursor) return;
    MX.moreLoading = false;
    if (r && r.ok && Array.isArray(r.sessions)) {
      const existing: A[] = MX.list.sessions || [];
      const added = r.sessions.filter((s: A) => !existing.some((old: A) => sameSession(old, s)));
      MX.olderRows = added.flatMap((s: A) => (s.rows || []).map(rowKey));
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
  MX.backTo = null;
  MX.reveal = false;
  MX.sel = null;
  MX.liveSel = null;
  SH.split = false;
  drawShell();
  drawMatches();
}
function backFromMatch(): void {
  if (MX.backTo === 'progress') {
    MX.backTo = null;
    MX.reveal = false;
    MX.sel = null;
    MX.liveSel = null;
    SH.split = false;
    goingBack = true;
    try { showPage('progress'); } finally { goingBack = false; }
    loadProgress(false, true);
    return;
  }
  showTable();
}
function newestMatches(): void { SH.listTop++; showTable(); void loadList(true); }
function openMatches(): void { showPage('matches'); newestMatches(); }

// The match view. MX keeps the open game, its answer and the tab.
const MATCH_FAILED = "This match didn't load.";
function matchTab(tab: string): void { MX.tab = tab; drawMatchView(); if (tab === 'stats') loadStats(MX.sel); }
// Newer / Older keep the open tab, so a player reads one tab match by match
function matchNear(id: number): void { openMatch(id, MX.tab, undefined, true); }
// On an open match, Left / Right is Newer / Older (the buttons' order), Esc goes back. Not while a
// field, a picker or an editable takes the key, and not with a modifier (those keys are the field's or the system's).
function matchKeys(event: KeyboardEvent): void {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (SH.page !== 'matches' || (!MX.sel && !MX.liveSel)) return;
  const at = event.target as HTMLElement | null;
  if (at && (at.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(at.tagName))) return;
  if (event.key === 'Escape') { event.preventDefault(); backFromMatch(); return; }
  if (MX.liveSel) {  // Newer / Older beside a live-only match walk the list
    const live = liveOf();
    const key = !live ? null : event.key === 'ArrowLeft' ? live.newer : event.key === 'ArrowRight' ? live.older : null;
    if (key) { event.preventDefault(); openKey(key); }
    return;
  }
  const hero = MX.detail && MX.detailId === MX.sel && MX.detail.hero;
  if (hero) {
    const id = event.key === 'ArrowLeft' ? Number(hero.newer) : event.key === 'ArrowRight' ? Number(hero.older) : 0;
    if (id) { event.preventDefault(); matchNear(id); }
    return;
  }
  // Only while the match is still loading (!hero), fall back to the loaded list's neighbors so fast Left/Right steps are not lost.
  if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
    const rows = listRows();
    const at = rows.findIndex(r => r.row.replay !== false && r.row.game_id != null && Number(r.row.game_id) === MX.sel);
    if (at >= 0) {
      const target = event.key === 'ArrowLeft' ? rows[at - 1] : rows[at + 1];
      if (target) {
        event.preventDefault();
        openKey(rowKey(target.row));
      }
    }
  }
}
function matchRetry(): void { if (MX.liveSel) { askLive(MX.liveSel); return; } openMatch(MX.sel, MX.tab, undefined, true); }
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
    onTab: matchTab, onOpen: matchNear, onRetry: matchRetry, onTable: backFromMatch,
    backLabel: MX.backTo === 'progress' ? 'Back to Progress' : 'All matches',
    onStatsRetry: () => loadStats(MX.sel, true),
    replayDownload: replayDownloadOf(HS.replays),
    rankPick: MX.bandAsk ? (MX.band ?? MX.detail?.rank?.own ?? null) : null, onRank: pickMatchRank});
}
/** A rank of the match view's "Compare with" row. The dot moves at once; the old numbers stay until the
 * answer for the rank draws (no loading shapes, the pane keeps its scroll place). Your own rank clears the pick.
 * Keeps at most one match rank read in flight; rapid picks coalesce onto the latest wanted rank. */
function askMatchRank(id: number): void {
  const band = MX.band;
  const seq = ++MX.seq;
  MX.bandFlying = true;
  const back = (): void => {
    MX.bandFlying = false;
    if (MX.bandAsk && MX.sel && (MX.sel !== id || MX.band !== band)) { askMatchRank(MX.sel); return; }
    if (seq !== MX.seq) return;
    MX.bandAsk = false;
    const used = MX.detail?.rank;
    MX.band = used && used.used !== used.own ? used.used : null;
    drawMatchView();
    if (MS.id === id && MS.band !== MX.band && (MS.data || MS.loading)) loadStats(id);  // All stats follows the row back
  };
  (band ? ask('match', id, band) : ask('match', id)).then(need).then((d: A) => {
    MX.bandFlying = false;
    if (MX.bandAsk && MX.sel && (MX.sel !== id || MX.band !== band)) { askMatchRank(MX.sel); return; }
    if (seq !== MX.seq) return;
    if (!d || !d.ok) { back(); return; }
    MX.detail = d;
    MX.bandAsk = false;
    drawMatchView();
    if (MS.id === id && (MS.data || MS.loading)) loadStats(id);
  }).catch(back);
}
function pickMatchRank(band: string): void {
  const rank = MX.detail?.rank;
  if (!rank || MX.detailId !== MX.sel) return;
  const next = rank.own && band === rank.own ? null : band;
  const showing = MX.bandAsk ? (MX.band ?? rank.own ?? rank.used) : rank.used;
  if ((next ?? rank.own ?? rank.used) === showing) {
    // A pick held from another match can be this match's own rank: the row and the numbers stay, but the click is on
    // your own rank, so the next match must not get the pick.
    if (next === null) MX.band = null;
    return;
  }
  MX.band = next;
  MX.bandAsk = true;
  drawMatchView();
  if (!MX.bandFlying) askMatchRank(MX.sel);
}
/** owed: from liveToGame, the live-only match's owed look as it stands; else a new open (not the match already open
 * and showing on Matches) is owed one. */
export function openMatch(rawId: unknown, tab?: string, owed?: boolean, keepBack = false): void {
  const id = Number(rawId);
  if (!id) return;
  if (!keepBack) MX.backTo = null;
  const same = SH.page === 'matches' && SH.split && MX.sel === id && !MX.liveSel;
  if (owed !== undefined) MX.reveal = owed;
  else if (!same) { MX.reveal = true; MX.visit++; }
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
    window.addEventListener('pywebviewready', () => { if (MX.sel === id) openMatch(id, tab, undefined, keepBack); }, {once: true});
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
function loadStats(rawId: unknown, again = false, quietReload = false): void {
  const id = Number(rawId);
  if (!id || !bridgeUp()) return;
  const band = MX.band;
  if (MS.id === id && !again && MS.band === band && (MS.data || MS.loading)) return;
  const quiet = MS.id === id && !!MS.data && (!again || quietReload);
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
    if (d.detail_state !== 'pending' && (MX.tab === 'stats' || (MS.id === id && (MS.data || MS.loading)))) {
      loadStats(id, true, true);
    }
  }).catch(() => { detailAsking = false; });
}

// One route, '#match/<id>': the tray's "Open latest match", the overlay's chord and Home's latest card
function openRoute(raw: unknown): void {
  const id = Number(raw);
  if (!id) { openMatches(); return; }
  MX.visit++;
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
  MX.visit++;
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
export const SX: A = {id: null, seq: 0, timer: 0, asking: false, askedAt: 0, wantReload: false, data: undefined, failed: false, last: undefined,
  runs: null, statusReason: null, statusWhy: '', own: {} as Record<string, boolean>};
function sessionPlaylist(): string | null {
  const m = SX.data && SX.data.usual && typeof SX.data.usual.mode === 'string' ? SX.data.usual.mode : '';
  return m === '1v1' || m === '2v2' || m === '3v3' ? m : null;
}
// The rank that Session compares a mode with; null: each session with the own rank of its own account. `SX.own` holds
// the modes where the player went back to that own rank while Progress keeps "Your lobbies" of its account.
const sessionBand = (pl: string): string | null =>
  SX.own[pl] && PG.bands[pl] === LOBBIES ? null : PG.bands[pl] || null;
// A click on the own rank clears the pick, as on Progress (pickBand): a rank kept by its key would stay after a promotion
// and stand for another account's own rank.
function pickSessionBand(band: string | null, mode?: string): void {
  const pl = mode || sessionPlaylist();
  if (!pl || pl === '1v1') return;
  const usual = (SX.data && SX.data.usual) || {};
  const row = [usual, ...(usual.modes || [])].find((m: A) => m.mode === pl) || {};
  const next = band && band !== row.own_band ? band : null;
  if (sessionBand(pl) === next) return;
  if (!next && row.other_account && PG.bands[pl] === LOBBIES) SX.own[pl] = true;
  else {
    delete SX.own[pl];
    if (next) PG.bands[pl] = next; else delete PG.bands[pl];
  }
  drawSession();
  drawProgress();
  reloadSession();
}
export let targetError: string | null = null;
let targetWish = '';  // The newest pick, until its save fails
let targetSaving = false;
function redrawTargetSurfaces(): void {
  drawHomeSession();
  drawSession();
  drawProgress();
}
// `drawn`: the rank on the bar. The bar shows a pick only after its save and a read, so a pick of the drawn rank is a
// change too while another rank is on its way, and after a failed save, which the engine can still end.
export function pickTargetRank(rank: string, drawn?: string): void {
  if (!rank || !bridgeUp() || (rank === drawn && !targetError && (!targetWish || targetWish === drawn))) return;
  targetWish = rank;
  if (targetError) { targetError = null; redrawTargetSurfaces(); }
  if (!targetSaving) saveTargetRank();
}
// One save at a time: the engine could end two in either order. A newer pick is saved after the answer of the one before
// it, whose result is then not drawn.
function saveTargetRank(): void {
  const rank = targetWish;
  targetSaving = true;
  const landed = (error: string | null): void => {
    targetSaving = false;
    if (targetWish !== rank) { saveTargetRank(); return; }
    if (error) {
      targetWish = '';
      targetError = error;
      redrawTargetSurfaces();
    }
    // Also after a failed save: the file can hold an older pick, whose result was not drawn
    dropProgressCache();
    PG.forceReload = true;
    if (SH.page === 'session' || SX.data) loadSession();
    if (SH.page === 'progress' || PG.data) loadProgress();
    if (HOME.session) loadHomeSession();
  };
  const failed = "Couldn't save your target rank.";
  ask('set_target_rank', rank).then(need)
    .then((res: A) => (res && res.ok ? null : (res && typeof res.error === 'string' && res.error) || failed), () => failed)
    .then(landed).catch(fault('saveTargetRank'));
}
export function drawSession(): void {
  const pl = sessionPlaylist();
  const band = !pl || pl === '1v1' ? null : sessionBand(pl);
  update('session', {session: SX.data, failed: SX.failed, runs: SX.runs,
    statusReason: SX.statusReason, statusWhy: SX.statusWhy,
    band, onBand: pickSessionBand, onTargetRank: pickTargetRank, targetError,
    onOpen: openSession, onGame: (id: unknown) => openMatch(id, 'overview'), onLive: openLiveRow});
}
// The sessions with matches, newest first, for the page's Previous session / Next session (serialized with order guard).
let sessionsAsking = false, sessionsSeq = 0;
function loadSessionRuns(followNewest = false): void {
  if (!bridgeUp() || sessionsAsking) return;
  const seq = ++sessionsSeq;
  sessionsAsking = true;
  ask('sessions').then(need).then((r: A) => {
    if (seq !== sessionsSeq) return;
    sessionsAsking = false;
    if (!r || !r.ok || !Array.isArray(r.sessions)) return;
    const ids = r.sessions.filter((x: A) => x.state !== 'empty').map((x: A) => x.id);
    const newest = ids[0] ?? null;
    if (JSON.stringify(ids) !== JSON.stringify(SX.runs)) {
      SX.runs = ids;
      drawSession();
    }
    if (newest != null && SX.id === newest) SX.pinned = false;
    if (followNewest && newest != null && newest !== SX.id && !SX.pinned && SH.page === 'session') {
      SX.id = newest;
      SX.data = undefined;
      SX.last = undefined;
      SX.failed = false;
      drawSession();
      const pageEl = document.getElementById('page-session');
      if (pageEl) pageEl.scrollTop = 0;
      loadSession();
    }
  }).catch(() => {
    if (seq === sessionsSeq) {
      sessionsAsking = false;
      if (!followNewest) SX.runs = null;
    }
  });
}
// "No run yet" (null) is asked again every 5 s: a run that starts while the page shows lands within 5 s. A run
// Rocket League closed ("closing") is asked again, and a ready run whose usual card waits for stat rows (usual.fill);
// Or whose Stats per match card waits for them (stats.fill)
const SESSION_BUSY = ['playing', 'closing', 'fetching', 'analysing'];
const statsWait = (d: A): boolean => !!(d && d.ok && d.stats && d.stats.fill && d.stats.fill.filling === true);
const sessionWaits = (d: A): boolean => d === null || (!!d && d.ok === false) || !!(d && d.ok &&
  (SESSION_BUSY.indexOf(d.state) >= 0 || (d.usual && d.usual.fill && d.usual.fill.filling === true) || statsWait(d)));
function pollSession(d: A): void {
  pollStrip();
  clearTimeout(SX.timer);
  SX.timer = 0;
  if (SH.page !== 'session' || pageHidden()) return;  // No polling while the window is hidden
  if (sessionWaits(d)) {
    const waitMs = d === null ? 5000 : 2000;
    SX.timer = setTimeout(() => { SX.timer = 0; if (SH.page === 'session' && !pageHidden()) loadSession(); }, waitMs);
  }
}
// The match strip while the run closes: its small answer (session_progress) is asked one call at a time, half a second
// after the last answer, only while the page shows a closing run. The app reads the engine's status at most that often
// (session_strip.py STATUS_GAP_S), so each call finds it read anew. The answer draws the strip alone; the full answer is
// asked when it shows another state or another count of read replays, and the 2 s chain stays the way back from anything
// it missed. `turn` numbers every call of both kinds in the order they were sent, so an older answer never takes a newer
// strip back.
const STRIP_MS = 500;
const STRIP_LOST_MS = 5000;  // A call with no answer by then does not hold the next one
const STRIP_STATES = ['closing', 'fetching', 'analysing'];
// `out`: the call that has no answer yet. A bridge call cannot be taken back, so it holds the next one also after the page
// or the window went and came back; `asking` is the same call while its answer may still be drawn.
const STRIP: A = {timer: 0, lost: 0, asking: 0, out: 0, at: 0, turn: 0, drawn: 0, full: 0, base: ''};
const stripBase = (d: A): string => `${d.id}|${d.state}|${d.strip ? d.strip.read : ''}`;
const stripWanted = (): boolean => SH.page === 'session' && !pageHidden() && bridgeUp()
  && !!(SX.data && SX.data.ok && STRIP_STATES.indexOf(SX.data.state) >= 0);
function stopStrip(): void {
  clearTimeout(STRIP.timer);
  STRIP.timer = 0;
  STRIP.asking = 0;
}
function pollStrip(): void {
  if (!stripWanted()) { stopStrip(); return; }
  if (STRIP.timer || STRIP.out) return;
  STRIP.timer = setTimeout(askStrip, Math.max(0, STRIP_MS - (Date.now() - STRIP.at)));
}
function askStrip(): void {
  STRIP.timer = 0;
  if (!stripWanted()) return;
  const turn = ++STRIP.turn, id = SX.data.id;
  STRIP.asking = STRIP.out = turn;
  STRIP.at = Date.now();
  const over = (): boolean => {  // The call is answered, refused or lost; true: its answer may be drawn
    if (STRIP.out !== turn) return false;
    const drawn = STRIP.asking === turn;
    clearTimeout(STRIP.lost);
    STRIP.asking = STRIP.out = 0;
    STRIP.at = Date.now();
    return drawn;
  };
  STRIP.lost = setTimeout(() => { over(); pollStrip(); }, STRIP_LOST_MS);
  ask('session_progress', id).then(need).then((r: A) => {
    if (over()) takeStrip(r, turn);
    pollStrip();
  }).catch(() => { over(); pollStrip(); });
}
function takeStrip(r: A, turn: number): void {
  if (!r || !r.ok || !SX.data || SX.data.id !== r.id || turn < STRIP.full) return;
  if (r.strip && SX.data.state === r.state && JSON.stringify(r.strip) !== JSON.stringify(SX.data.strip)) {
    SX.data = {...SX.data, strip: r.strip};
    SX.last = JSON.stringify(SX.data);
    STRIP.drawn = turn;
    drawSession();
  }
  // One full answer at a time: a call sent over one in flight would drop it, and a slow one would never land. After a
  // failed one the 2 s chain asks again
  if (stripBase(r) !== STRIP.base && !SX.failed && !(SX.asking && Date.now() - SX.askedAt < 10000)) loadSession();
}
// The 5 s poll starts the 2 s chain again when it stopped while the run still waits (nothing pending),
// and checks for a newer Rocket League run so an open Session page follows play without a click.
function sessionWatch(): void {
  if (SH.page !== 'session') return;
  // an answer that never came (a hung call) does not stop the chain for good: after 10 s it is asked again
  const asking = SX.asking && Date.now() - SX.askedAt < 10000;
  const wantsRetry = SX.failed || (SX.data !== undefined && sessionWaits(SX.data));
  if (!SX.timer && !asking && wantsRetry) {
    loadSession();
  }
  if (SX.id != null) loadSessionRuns(true);  // With no session yet, loadSession reads the list itself
}
// One full answer at a time: while a call is out, the page asks again when it lands
function reloadSession(): void {
  if (SX.asking && Date.now() - SX.askedAt < 10000) { SX.wantReload = true; return; }
  loadSession();
}
function loadSession(): void {
  if (!bridgeUp()) return;
  clearTimeout(SX.timer);
  SX.timer = 0;
  const seq = ++SX.seq;
  const turn = ++STRIP.turn;
  SX.asking = true;
  SX.askedAt = Date.now();
  // Send every picked Compare with rank by mode in one call; only the shown page follows a closing run.
  const bandMap = (): A => {
    const out: Record<string, string> = {};
    for (const k of Object.keys(PG.bands)) {
      const band = sessionBand(k);
      if (band) out[k] = band;
    }
    return Object.keys(out).length ? out : null;
  };
  const askSession = (id: number): Promise<A> =>
    ask('session', id, bandMap(), null, SH.page === 'session' && !pageHidden()).then(need);
  const get: Promise<A> = SX.id ? askSession(SX.id) : ask('sessions').then(need).then((r: A) => {
    if (seq !== SX.seq) return null;  // A session picked meanwhile stays the picked one: its retry reads SX.id
    if (!r || !r.ok) throw new Error('run list');  // A failed list read is a failed load, not "No session yet"
    const active = r.sessions.filter((x: A) => x.state !== 'empty');
    SX.runs = active.map((x: A) => x.id);
    const s = active[0];
    if (!s) return null;
    SX.id = s.id;
    return askSession(s.id);
  });
  get.then((d: A) => {
    if (seq !== SX.seq) return;
    SX.asking = false;
    if (SX.wantReload) { SX.wantReload = false; loadSession(); return; }
    takeEmpty(d);
    STRIP.full = turn;
    STRIP.base = d && d.ok ? stripBase(d) : '';
    if (d && d.strip && turn < STRIP.drawn && SX.data && SX.data.id === d.id && SX.data.state === d.state) {
      d = {...d, strip: SX.data.strip};  // The strip drawn meanwhile is newer than this answer's
    }
    // The surface is handed a new answer only
    const text = JSON.stringify(d === undefined ? null : d);
    if (text !== SX.last || SX.failed) {
      SX.last = text;
      SX.data = d || null;
      SX.failed = false;
      drawSession();
    }
    pollSession(d);
  }).catch(() => {
    if (seq !== SX.seq) return;
    SX.asking = false;
    if (SX.wantReload) { SX.wantReload = false; loadSession(); return; }
    SX.last = undefined;
    SX.failed = true;
    drawSession();
    pollSession({ok: true, state: 'fetching'});
  });
}
export function openSession(id: unknown): void {
  const next = id ? Number(id) : null;
  const newestKnown = Array.isArray(SX.runs) && SX.runs.length > 0 ? SX.runs[0] : null;
  const leavingPinned = next === null && SX.pinned === true;
  const switched = (next !== null && SX.id !== null && next !== SX.id) || leavingPinned;
  // An older session stays (pinned); the newest one follows play. An id not known to be the newest is pinned until
  // loadSessionRuns finds it at the top of the list.
  SX.pinned = next !== null && (newestKnown === null || next !== newestKnown);
  SX.id = next;
  SX.wantReload = false;
  if (switched) {
    SX.data = undefined;
    SX.last = undefined;
    SX.failed = false;
    drawSession();
    const pageEl = document.getElementById('page-session');
    if (pageEl) pageEl.scrollTop = 0;
  }
  showPage('session');
  loadSession();
  if (next) loadSessionRuns();
}

// ---- Message bars: top of the content area, error > warning > success > info
const bars: {engine: Bar | null; setup: Bar | null; update: Bar | null; silence: Bar | null; action: Bar | null} =
  {engine: null, setup: null, update: null, silence: null, action: null};
const ORDER: Record<string, number> = {error: 0, warn: 1, ok: 2, info: 3};
function barsOf(page: PageName): Bar[] {
  // Home shows the engine's fault and the Setup checks once, in its status card, not also in a bar.
  // Session, Matches, Progress and Journal show only error bars (not info bars like Update ready).
  const isMainTab = page === 'home' || page === 'setup' || page === 'settings';
  // While a database stop state's one action is Update now, the update bar's Restart to update does not repeat it
  const update = isMainTab && !(dbNow && dbNow.action === 'update') ? bars.update : null;
  // The config error's sentence on Settings names the page's Fix settings (words.ts barTextOn);
  // Only while the page's answer has its error, so its own bar with Fix settings shows
  // On Restore a backup, the tab bar status chip names the damage and the bar's button would only reopen this page
  const onRestore = page === 'settings' && BR.open && dbNow?.action === 'restore';
  const engine = !onRestore && bars.engine
    ? {...bars.engine, text: barTextOn(page, bars.engine.text, !!(ST.settings && ST.settings.error))}
    : null;
  return [
    bars.silence,
    bars.action,
    page === 'home' ? null : engine,
    page === 'setup' || page === 'home' ? null : bars.setup,
    update,
  ].filter((b): b is Bar => !!b && (isMainTab || b.kind === 'error'))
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
const RESTARTING_TEXT = `${APP_NAME} stopped unexpectedly and is restarting.`;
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
    busy: SW.pending || !!SWITCH_BUSY[s.state] || (chip.tone === 'busy' && s.state === 'watching'),
    restarting: OVERLAY.asked};
}
// The tab bar's status pill: tabStatus.ts (tone, label and hover text; no close time)
function renderStatus(s: A): void {
  // A config error that ends (Try again after the player fixed the text) reads Settings again, so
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
  else if (s.state === 'locked' || s.state === 'config_error') { action = 'restart'; button = 'Try again'; }
  else if (dbNow) { action = 'db'; button = dbNow.button; }  // The state's one action
  else { action = null; button = label; }
  HOME.engine = {label: button, disabled: action === null};
  const toSettings = (): void => go('settings');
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
export let latestLive: A = null, latestLiveOpen = false, latestKey: string | null | undefined, latestResult: A = null,
  latestGame: number | null = null;
let latestProgressRev: string | null | undefined;
// The card's state from the latest_report results: no result yet (loading), the newest one failed (stale with data
// shown, failed without), else ready or empty. Try again asks once more.
let latestRetry = false, latestFailed = false;
function latestState(): CardState {
  const failed = latestFailed && !latestRetry;
  if (!latestResult) return failed ? 'failed' : 'loading';
  if (failed) return 'stale';
  return latestResult.latest ? 'ready' : 'empty';
}
// The surfaces that draw a time or a date through format.ts draw again in the kept form. Their props hold no
// form, so the signature check (handOver) would keep the old frame: their signatures go first.
const TIMED = ['match-card', 'home-session', 'home-recent', 'session', 'progress', 'journal', 'matches-list',
  'matches-rail', 'match-view', 'setup'];
export function redrawTimes(): void {
  TIMED.forEach(id => { delete SIG[id]; });
  drawLatestCard(); drawHomeSession(); renderHomeRecent(); drawSession(); drawProgress(); drawJournal(); drawMatches();
  drawMatchView(); drawSetup();
}
// The Windows time form changed (read again when the window opens, app.py): the engine's own times and dates
// (rows, spans, labels, the match head) are asked again, and every page draws in the new form.
export function formChanged(): void {
  redrawTimes();
  if (!bridgeUp()) return;
  if (MX.list) void loadList(true);
  loadLatest();
  loadHomeSession();
  if (SX.data || SH.page === 'session') loadSession();  // the Session page shows the new form when it opens next
  loadReplays();  // Settings' "Last download" time (app.py replays_status)
  if (MX.sel && MX.detail && !MX.liveSel) {
    const id = MX.sel;
    const band = MX.band;
    const seq = MX.seq;
    (band ? ask('match', id, band) : ask('match', id)).then(need).then((d: A) => {
      if (d && d.ok && MX.sel === id && !MX.liveSel && MX.band === band && MX.seq === seq) { MX.detail = d; drawMatchView(); }
    }).catch(fault('formChanged/match'));
  }
}
function drawLatestCard(): void {
  const report = latestResult ? {...latestResult, empty: EMPTY} : null;
  const goodAt = GOOD_AT.latest_report;
  const state = latestState();
  // The card shows the time of the last good answer only when stale: any other state hands no time, so the card
  // keeps its props when a good answer lands in a new minute.
  update('match-card', {report, state, updated: state === 'stale' && goodAt ? clock(goodAt) : '',
    liveOpen: latestLiveOpen, onOpen: openLatest, onRetry: retryLatest});
}
// No ask waits for the one before it, which may hang until its time limit; the newest ask alone sets the card.
let latestSeq = 0;
function loadLatest(): void {
  if (!bridgeUp()) return;
  const seq = ++latestSeq;
  ask('latest_report').then(res => {
    if (seq !== latestSeq) return;
    latestRetry = false;
    const good = res.ok && !!res.data && (res.data as A).ok !== false;
    latestFailed = !good;
    if (good) { renderLatest(res.data); return; }
    // A game may land before the first good answer, after Progress opened: that answer
    // then counts as a new key
    if (latestKey === undefined) { latestKey = null; latestProgressRev = null; warmProgress(); }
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
function revParts(rev: string | null | undefined): Record<string, string> | null {
  if (!rev || !rev.includes('|')) return null;
  const out: Record<string, string> = {};
  for (const part of rev.split('|')) {
    const i = part.indexOf('=');
    if (i > 0) out[part.slice(0, i)] = part.slice(i + 1);
  }
  return out;
}
function onFreshLatest(latest: A, hadKey: boolean, changed: string[] | null = null): void {
  if (!hadKey) { warmProgress(); return; }
  const mode = latest ? String(latest.mode || latest.playlist || '') : '';
  const pm = /\b(1v1|2v2|3v3)\b/.exec(mode);
  const playlist = pm?.[1] ?? null;
  if (changed === null) {
    dropProgressCache(playlist);
  } else {
    const drop = new Set<string>(changed);
    if (playlist) drop.add(playlist);
    for (const pl of drop) dropProgressCache(pl);
  }
  // A match can change the player's rank, and a finished session has no poll of its own
  if (SH.page === 'session' && !pageHidden()) reloadSession();
}
function renderLatest(r: A): void {
  if (!r) return;
  takeEmpty(r);
  latestResult = r;
  const latest = r.latest;
  const key = latest ? (latest.game_id != null ? 'g' + latest.game_id : 'live-' + latest.match_guid) : '';
  const rev = typeof r.progress_rev === 'string' ? r.progress_rev : null;
  const hadKey = latestKey !== undefined;
  const fresh = key !== latestKey;
  const prevRev = latestProgressRev;
  // An older replay in a batch or its late stat rows can finish without changing Home's latest match by play time.
  const progressFresh = hadKey && rev !== null && prevRev !== undefined && rev !== prevRev;
  const prevParts = progressFresh ? revParts(prevRev) : null;
  const nextParts = progressFresh ? revParts(rev) : null;
  const changed = prevParts && nextParts ? ['1v1', '2v2', '3v3'].filter(pl => prevParts[pl] !== nextParts[pl]) : null;
  const statChanged = !prevParts || !nextParts || prevParts.r !== nextParts.r;
  if (fresh) latestLiveOpen = true;  // A live-only last game opens with its details
  latestKey = key;
  latestProgressRev = rev;
  // Drops kept answers of each changed playlist (leaving unrelated playlists quiet on return), then reloads an open
  // Progress page quietly without evicting kept trends on a global stat-only counter bump
  if (fresh) {
    void loadList();
    loadHomeSession();
    onFreshLatest(latest, hadKey, changed);
    if (hadKey && SH.page === 'progress') loadProgress(true);
  } else if (progressFresh) {
    const active = pgPlaylist();
    if (changed) for (const pl of changed) dropProgressCache(pl);
    if (SH.page === 'progress' && (statChanged || !changed || changed.includes(active))) loadProgress(true);
  } else if (SH.page === 'progress' && PG.wait[pgPlaylist()]) askProgress();
  if (fresh && hadKey) { loadJournal(); refreshJournalStats(); }  // It may be the day's first (the Setup dot)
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
let homeSeq = 0, homeAsking = false, homeAgain = false;
function loadHomeSession(): void {
  if (!bridgeUp()) return;
  if (homeAsking) { homeAgain = true; return; }
  const seq = ++homeSeq;
  homeAsking = true;
  homeAgain = false;
  const FAILED = {ok: false};
  const finish = (d: A): void => {
    if (seq !== homeSeq) return;
    homeAsking = false;
    HOME.session = d;
    drawHomeSession();
    if (homeAgain) { homeAgain = false; loadHomeSession(); }
  };
  ask('sessions').then(need).then((r: A) => {
    if (r && r.ok === false) return FAILED;
    const s = r && r.ok && r.sessions ? r.sessions.filter(homeRun)[0] : null;
    return s ? ask('session', s.id).then(need).then((d: A) => d || FAILED) : null;
  }).then(finish).catch(() => finish(FAILED));
}
// HS: the Setup checks, Epic and Replays, Updates. HOME: the engine rows and button, the last session.
export const HS: A = {checks: null, replays: null, update: null};
const HOME: A = {rows: null, engine: {label: '', disabled: true}, session: undefined, disk: null, off: false};
function engineAction(): void {
  if (action === 'settings') { go('settings'); return; }
  if (action === 'db') { if (dbNow) runDb(dbNow.action); return; }
  if (action && bridgeUp() && !actionBusy) {
    const act = action;
    actionBusy = true;
    clearActionError();
    askAction(act).then(() => { actionBusy = false; poll(); }, () => {
      actionBusy = false;
      setActionError('Action failed', ACTION_FAILED.restart, engineAction);
    });
  }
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
// from before the click. So is one of an earlier data folder: it holds that drive's warning. readStatus answers null
// for a dropped one.
const STAT = {sent: 0, floor: 0};
function readStatus(): Promise<A> {
  const n = ++STAT.sent;
  return ask('status').then(need).then((s: A) => {
    if (n <= STAT.floor || s?.data_change < ROOT.change) return null;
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
// Restart beside "On, overlay stopped". The engine answers with its next status, so the button stays busy and the status
// is read each second until the overlay is on, for at most OVERLAY_WAIT_READS reads; then a new click is possible.
const OVERLAY = {asked: false};
const OVERLAY_WAIT_READS = 5;
function restartOverlay(): void {
  if (!bridgeUp() || OVERLAY.asked) return;
  OVERLAY.asked = true;
  const free = (err?: unknown): void => {
    OVERLAY.asked = false;
    if (err !== undefined) fault('restartOverlay')(err);
    if (lastStatus) renderStatus(lastStatus);
  };
  const follow = (left: number): void => {
    readStatus().then((got: A) => {
      const s = got || lastStatus;
      if (!s || s.overlay_stopped !== true || left <= 1) OVERLAY.asked = false;
      if (s) renderStatus(s);
      if (OVERLAY.asked) setTimeout(() => follow(left - 1), 1000);
    }).catch(free);
  };
  ask('restart_overlay').then(need).then(() => follow(OVERLAY_WAIT_READS)).catch(free);
  if (lastStatus) renderStatus(lastStatus);
}
function drawHomeSetup(): void {
  firstRunCheck();
  update('home-setup', {rows: HOME.rows, engine: HOME.engine, checks: HS.checks, replays: HS.replays, disk: HOME.disk,
    steamOnly: HOME.steamOnly === true, update: HS.update, firstRun: FR.on ? {needsAccount: needsAccount()} : null,
    onEngine: engineAction, onSetup: () => showPage('setup')});
}
// While status().first_run is true the status card holds the first run's one open item, the
// account pick. No "Got it" and no start-with-Windows switch on Home (the switch is in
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
// ---- Your account. Api.roster says whether config.yaml has an account (needs_account), the saved accounts
// (`saved`), and candidates (`players`). Setup shows the saved account(s) with Change (opening a tick list) or the
// first-run pick list; Home's first-run block shows one line that opens Setup.
const YOU: A = {reply: null, failed: false, error: '', loading: false, asking: false, again: false, after: null, busy: null,
  note: null, editing: false, seq: 0};
const OPT: A = {backupBusy: false, notes: {}};
function needsAccount(): boolean { return !!(YOU.reply && YOU.reply.needs_account === true); }
/** `after` (a done sign-in) runs once the answer is in or the call failed, never before it. */
function loadRoster(after?: () => void): void {
  if (!bridgeUp()) return;
  if (YOU.asking) {
    YOU.again = true;
    if (after) YOU.after = after;
    return;
  }
  const seq = ++YOU.seq;
  YOU.asking = true;
  YOU.again = false;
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
    if (gotAccount) { loadReplays(true); if (!after) readChecks(); }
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
  }).then(() => {
    if (after) after();
    if (YOU.again && seq === YOU.seq) {
      const nextAfter = YOU.after;
      YOU.again = false;
      YOU.after = null;
      loadRoster(nextAfter || undefined);
    }
  });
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
  const list: A[] = YOU.reply && Array.isArray(YOU.reply.players) ? YOU.reply.players : [];
  const players = list.filter((p: A) => p && typeof p.id === 'string' && p.id)
    .map((p: A) => ({id: p.id, name: typeof p.name === 'string' ? p.name : '', platform: typeof p.platform === 'string' ? p.platform : '',
      source: typeof p.source === 'string' ? p.source : ''}));
  if (YOU.editing) {
    const savedList: A[] = YOU.reply && Array.isArray(YOU.reply.saved) ? YOU.reply.saved : [];
    const savedIds = savedList.filter((p: A) => p && typeof p.id === 'string' && p.id).map((p: A) => String(p.id));
    return {players, savedIds, editing: true, busy: YOU.busy, note: YOU.note,
      onPick: pickAccount, onSaveAccounts: saveAccounts, onCancelEdit: cancelAccountEdit, onRetry: retryRoster};
  }
  if (!needsAccount()) {
    if (YOU.note && !foundAccount()) {
      return {players: [], busy: null, note: YOU.note, done: true, onPick: pickAccount, onRetry: retryRoster};
    }
    return null;
  }
  return {players, busy: YOU.busy, note: YOU.note, onPick: pickAccount, onRetry: retryRoster};
}
// The saved account(s) for Setup's Your account card (with Change button); null while none is saved.
function foundAccount(): {name: string; source: string; many?: boolean; note?: {ok: boolean; text: string} | null} | null {
  const saved: A[] = YOU.reply && Array.isArray(YOU.reply.saved) ? YOU.reply.saved : [];
  if (saved.length > 0) {
    const names = saved.map((p: A) => (typeof p?.name === 'string' && p.name ? p.name : String(p?.id || ''))).filter(Boolean);
    if (names.length > 0) {
      const many = names.length > 1;
      return {
        name: names.join(', '),
        source: many ? 'Matches are saved for these accounts.' : 'Matches are saved for this account.',
        many,
        note: YOU.note,
      };
    }
  }
  const a = YOU.reply && YOU.reply.account;
  if (!a || typeof a.name !== 'string' || !a.name) return null;
  return {name: a.name, source: typeof a.source === 'string' ? a.source : '', note: YOU.note};
}
function openAccountEdit(): void {
  YOU.editing = true;
  YOU.note = null;
  drawSetup();
  loadRoster();
}
function cancelAccountEdit(): void {
  YOU.editing = false;
  YOU.note = null;
  drawSetup();
}
function changeAccountFromSettings(): void {
  YOU.editing = true;
  YOU.note = null;
  go('setup');
  requestAnimationFrame(() => document.getElementById('you-card')?.scrollIntoView({block: 'nearest'}));
}
// Progress shows the matches and the rank of the account in Setup
function savedAccountChanged(): void {
  dropProgress();
  drawProgress();
  warmProgress();
  poll();
}
function pickAccount(id: string): void {
  if (!bridgeUp() || YOU.busy !== null) return;
  YOU.busy = id;
  YOU.note = null;
  drawSetup();
  ask('pick_account', id).then(need).then((r: A) => {
    YOU.busy = null;
    const ok = !!(r && r.ok);
    YOU.note = {ok, text: (r && typeof r.message === 'string' && r.message) || (ok ? 'Saved.' : "Couldn't save your account. Try again.")};
    drawSetup();
    loadRoster();
    if (ok) savedAccountChanged();
  }).catch(() => {
    YOU.busy = null;
    YOU.note = {ok: false, text: NO_ANSWER};
    drawSetup();
  });
}
function saveAccounts(ids: string[]): void {
  if (!bridgeUp() || YOU.busy !== null) return;
  YOU.busy = '__save__';
  YOU.note = null;
  drawSetup();
  ask('set_accounts', ids).then(need).then((r: A) => {
    YOU.busy = null;
    const ok = !!(r && r.ok);
    if (ok) YOU.editing = false;
    YOU.note = {ok, text: (r && typeof r.message === 'string' && r.message) || (ok ? 'Saved.' : ACCOUNTS_TRY_AGAIN)};
    drawSetup();
    if (ok) { loadRoster(); loadReplays(true); savedAccountChanged(); }
  }).catch(() => {
    YOU.busy = null;
    YOU.note = {ok: false, text: NO_ANSWER};
    drawSetup();
  });
}
function optionalProps(): A {
  const s = ST.settings;
  if (!s || !s.form) return null;
  const dismissed: string[] = Array.isArray(s.setup_offers_dismissed) ? s.setup_offers_dismissed : [];
  const slots = s.slots || {};
  const hasPad = ['sheet_pad', 'report_pad', 'lobby_pad'].some(k => !!(slots[k] && slots[k].value));
  if (dismissed.includes('controller') || hasPad) return null;
  return {
    controllerNote: OPT.notes.controller || null,
    onDismiss: () => dismissSetupOffer('controller'),
    onSetController: openShortcutsFromSetup,
  };
}
function dismissSetupOffer(offer: 'controller' | 'backup'): void {
  if (!bridgeUp()) return;
  const notes = {...OPT.notes};
  delete notes[offer];
  OPT.notes = notes;
  drawSetup();
  ask('dismiss_setup_offer', offer).then(need).then((r: A) => {
    if (r && r.ok) {
      if (ST.settings) {
        const cur: string[] = Array.isArray(ST.settings.setup_offers_dismissed) ? ST.settings.setup_offers_dismissed : [];
        const next = Array.isArray(r.dismissed) ? r.dismissed : (cur.includes(offer) ? cur : [...cur, offer]);
        ST.settings = {...ST.settings, setup_offers_dismissed: next};
      }
      if (ST.asking) loadSettings();  // The read on its way may still hold the offer
      drawSetup();
      if (offer === 'backup') runChecks();  // The Backup folder check reads the answer
      return;
    }
    OPT.notes = {...OPT.notes, [offer]: {ok: false, text: (r && r.message) || OFFER_TRY_AGAIN}};
    drawSetup();
  }).catch(() => {
    OPT.notes = {...OPT.notes, [offer]: {ok: false, text: NO_ANSWER}};
    drawSetup();
  });
}
function openShortcutsFromSetup(): void {
  go('settings');
  requestAnimationFrame(() => document.getElementById('hotkeys-card')?.scrollIntoView({block: 'nearest'}));
}
/** A saved folder ends each refusal that is still on a page: Setup and Settings choose the same folder. */
function endBackupRefusals(): void {
  const notes = {...OPT.notes};
  delete notes.backup;
  OPT.notes = notes;
  clearSave('backup_dir');
  drawSetup();
}
/** The Backup folder check's "Choose folder…": the folder window, the write test and the switch in one call. */
function chooseBackupFromSetup(): void {
  if (!bridgeUp() || OPT.backupBusy) return;
  OPT.backupBusy = true;
  const notes = {...OPT.notes};
  delete notes.backup;
  OPT.notes = notes;
  drawSetup();
  ask('choose_backup_folder', true).then(need).then((r: A) => {
    OPT.backupBusy = false;
    if (!r || r.ok === false) {
      OPT.notes = {...OPT.notes, backup: {ok: false, text: notSaved(r) || BACKUP_ON_TRY_AGAIN}};
      drawSetup();
      return;
    }
    if (!r.changed) {
      drawSetup();
      return;
    }
    endBackupRefusals();
    loadSettings();
    runChecks();
  }).catch(() => {
    OPT.backupBusy = false;
    OPT.notes = {...OPT.notes, backup: {ok: false, text: NO_ANSWER}};
    drawSetup();
  });
}
// An empty Home (the latest answer holds no match) draws no Last session card while there is no session;
// while Off it does, with the Off line (Home.tsx HomeSession)
function drawHomeSession(): void {
  update('home-session', {session: HOME.session, noMatches: !latestResult || !latestResult.latest, off: HOME.off === true,
    onOpen: openSession, onTargetRank: pickTargetRank, targetError});
}
// Recent matches, the newest 8 rows of every session (Home.tsx dates a row of an older day from its played_at)
const HOME_RECENT_LIMIT = 8;
function openLiveRow(guid: string): void { openLiveMatch(guid); }
function renderHomeRecent(): void {
  let rows: A[] = [];
  ((MX.list && MX.list.sessions) || []).forEach((s: A) => {
    rows = rows.concat((s.rows || []).map((m: A) => ({m})));
  });
  // One element (no results strip); pass error/retry so a failed read shows Try again
  update('home-recent', {rows: rows.slice(0, HOME_RECENT_LIMIT), error: MX.listError || '', retrying: !!MX.listRetrying,
    onRetry: retryList, onGame: openMatch, onLive: openLiveRow, onAll: openMatches});
}

// ---- Setup: the poll and checks state
const SU: A = {checks: null, checksFailed: false, runFailed: false, checksAsking: false, run: 'idle', lastRunAt: 0,
  replays: null, replaysFailed: false, replaysAsking: false, busy: false, code: null, note: null,
  unopened: false, signingOut: false,
  lastFetch: '', fetchBusy: false, fetchFails: 0, fetchNote: null};  // `fetchFails`: the reads lost one after another
// `restart`: the engine was told to forget the login page, so the next opening asks it for the page again
const BW: A = {open: false, text: '', busy: false, filled: false, fallback: false, armed: false, restart: false};
// Share ranked replays: the question under the row, and the key as typed (never kept past the question)
const SQ: A = {asking: false, key: '', pageNote: null};
let checksRunning = false, doneTimer: ReturnType<typeof setTimeout> | null = null;
// `now` hands the props over while a drawn Setup is hidden too (its Journal row gets the first journal answer at
// once); a Setup not drawn yet holds them for its first show, as every page
export function drawSetup(now = false): void {
  drawSettings();
  const props = {checks: SU.checks, checksFailed: SU.checksFailed, checksStale: SU.runFailed, onRetryChecks: retryChecks,
    statsFix: {busy: SF.busy, note: SF.note}, onStatsFix: statsFix, onOpenSettings: () => go('settings'),
    backupFolder: {busy: OPT.backupBusy === true, note: OPT.notes.backup || null}, onChooseBackup: chooseBackupFromSetup,
    onBackupLater: () => dismissSetupOffer('backup'),
    you: youProps(), onChangeAccount: openAccountEdit,
    // No Journal row while the Journal is off
    account: foundAccount(), optional: optionalProps(),
    journal: JR.enabled === false ? undefined : journalProps(), onOpenJournal: () => go('journal')};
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
    SU.runFailed = false;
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
  SU.run = 'working';
  SU.runFailed = false;
  drawSetup();
  ask('run_checks').then(need).then((r: A) => {
    if (r && r.ok === false) {
      checksRunning = false;
      SU.run = 'idle';
      SU.runFailed = true;
      drawSetup();
      return;
    }
    checksRunning = true;
    SU.runFailed = false;
    poll();
  }, () => {
    checksRunning = false;
    SU.run = 'idle';
    SU.runFailed = true;
    drawSetup();
  });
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
  if (SU.runFailed) { runChecks(); return; }
  if (SU.checksFailed) { SU.checksFailed = false; drawSetup(); }
  readChecks();
}
// The Stats API row's "Turn on": one call at a time; the reply is the row's note line, then the checks are read
// again (the engine starts a new run after each call). No Undo on Setup; Settings' Help card has
// the Restore row (statsRestore).
const SF: {busy: 'enable' | null; note: {ok: boolean; text: string} | null} = {busy: null, note: null};
const TRY_AGAIN = "Live stats couldn't be changed. Try again.";
const EPIC_TRY_AGAIN = "Couldn't sign in to Epic. Try again.";
// The spare sentence of each save, for an answer that says it failed and gives no reason
const ACCOUNTS_TRY_AGAIN = "Your accounts couldn't be changed. Try again.";
const OFFER_TRY_AGAIN = "Your choice couldn't be saved. Try again.";
const BACKUP_ON_TRY_AGAIN = "Backup couldn't be turned on. Try again.";
const BACKUP_DIR_TRY_AGAIN = "The backup folder couldn't be changed. Try again.";
const REPLAY_DIR_TRY_AGAIN = "The replay folder couldn't be changed. Try again.";
const REPLAY_DOWNLOAD_DIR_TRY_AGAIN = "The download folder couldn't be changed. Try again.";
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
// outcome line shows; the outcome clears where the shortcut marks clear (dropSettingsEdits).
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

/** Leaving Settings (or opening it): Undo state, refusals, errors, a running recording, the outcome of Help's
 * Restore and the open Restore a backup page go; the finished restore with its Undo stays (BR.done). */
function dropSettingsEdits(): void {
  HK.saving = {};
  HK.refused = {};
  HK.undo = {};
  HK.saved = {};
  HK.err = null;
  HK.gen++;
  RS.note = null;
  Object.assign(SQ, {asking: false, key: '', pageNote: null});
  clearSave('replay_share');
  drawSettings();
  if (!BR.busy) resetBackupPage(false);
  cancelCapture(false);
  endKeyRecording();
}

// ---- Settings: a change is saved on its own; the row shows Saving, then Saved or why not
// `rootWaits`: rootNote says that the picked data folder waits for Rocket League to close
export const ST: A = {settings: null, failed: false, asking: false, saves: {}, seq: 0, readSeq: 0, folder: null, rootNote: null, rootWaits: false,
  startup: null, fileNote: null, helpNotes: {}};
// One function for every draw: the page puts its key listener on again when this prop changes, and a draw in the
// middle of a key press then loses that press.
const cancelRecording = (): void => cancelCapture(true);
const openBackupRestorePage = (): void => openBackupRestore(false);
export function drawSettings(): void {
  update('settings', {settings: ST.settings, failed: ST.failed, saves: ST.saves,
    disk: HOME.disk || null,
    dataFolder: ST.folder, rootNote: ST.rootNote,
    startup: ST.startup,
    hotkeys: {saving: HK.saving, undo: HK.undo, saved: HK.saved, refused: HK.refused, busy: HK.busy, err: HK.err, seq: HK.seq},
    onHotkey: setBinding, onHotkeySet: setBinding, onHotkeyUndo: undoBinding, onHotkeysReset: resetAllBindings,
    restore: {shown: SU.undo === true || RS.busy || !!RS.note, busy: RS.busy, note: RS.note}, onRestore: statsRestore,
    backupRestore: {open: BR.open, loading: BR.loading, failed: BR.failed, data: BR.data, picked: BR.picked,
      busy: BR.busy, busyKind: BR.busyKind, error: BR.error, done: BR.listing ? null : BR.done,
      looking: BR.looking, lookError: BR.lookError},
    onLookInFolder: lookInFolder,
    onOpenBackupRestore: openBackupRestorePage, onCloseBackupRestore: closeBackupRestore,
    onRetryBackupRestore: loadBackupRestore, onPickBackupCopy: pickBackupCopy,
    onCancelBackupCopy: cancelBackupCopy, onConfirmBackupRestore: confirmBackupRestore,
    onUndoBackupRestore: undoBackupRestore,
    capture: CAP.state, onCapture: startCapture, onCaptureCancel: cancelRecording,
    onSave: saveSetting, onStartup: setStartup,
    onOpenRoot: openRoot, onChangeRoot: changeRoot,
    onChooseBackupFolder: () => chooseBackupFolder(false), onTurnOnBackup: () => chooseBackupFolder(true),
    onChooseReplayFolder: chooseReplayFolder,
    onChooseReplayDownloadFolder: chooseReplayDownloadFolder,
    onChangeAccount: changeAccountFromSettings, onRetry: retrySettings,
    diagnostics: ST.diagnostics || {busy: false, note: null}, onCopyDiagnostics: copyDiagnostics,
    updates: ST.updates || {busy: false, note: null}, onCheckUpdates: checkUpdates,
    onOpenIssues: openIssues, onOpenSupport: openSupport, onOpenLogs: openLogs,
    fileNote: ST.fileNote, helpNotes: ST.helpNotes, onOpenSettingsFile: openSettingsFile, onOpenNotices: openNotices,
    replays: SU.replays, replaysFailed: SU.replaysFailed, onRetryReplays: retryReplays,
    signIn: {busy: SU.busy, code: SU.code}, epicNote: SU.note, epicUnopened: SU.unopened && !!epicUrl,
    signingOut: SU.signingOut,
    browser: {open: BW.open, text: BW.text, busy: BW.busy, filled: BW.filled, fallback: BW.fallback},
    fetch: {last: SU.lastFetch, busy: SU.fetchBusy, note: SU.fetchNote},
    onSignIn: epicSignIn, onSignOut: epicSignOut, onOpenPage: epicOpen, onCopyAddress: epicCopyAddress,
    onCancel: epicCancel, onSignInOther: epicDeviceSignIn, onCodeText: browserText,
    onCodeDone: browserDone, onBrowserCancel: epicCancel, onFetch: fetchNow,
    share: {asking: SQ.asking, key: SQ.key, pageNote: SQ.pageNote}, onShareAsk: shareAsk, onShareKey: shareKey,
    onShareOn: shareOn, onShareOff: shareOff, onSharePage: sharePage});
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
function markSave(key: string, state: string, text?: string, value?: unknown, shownMs = 4000): void {
  const n = ++ST.seq;
  ST.saves = {...ST.saves, [key]: {state, text: text || '', value, n}};
  drawSettings();
  if (state === 'saved') setTimeout(() => {
    if (ST.saves[key] && ST.saves[key].n === n) { const next = {...ST.saves}; delete next[key]; ST.saves = next; drawSettings(); }
  }, shownMs);
}
function clearSave(key: string): void {
  if (!ST.saves[key]) return;
  const next = {...ST.saves};
  delete next[key];
  ST.saves = next;
}
function saveDone(key: string, r: A, value: unknown): void {
  if (!r || !r.ok) {
    const field = r && typeof r.field === 'string' && r.field ? r.field : key;
    if (field !== key) clearSave(key);
    markSave(field, 'failed', (r && r.message) || 'Try again.');
    return;
  }
  if (ST.settings && ST.settings.form) {
    ST.settings.form[key] = value;
    if (key === 'replay_download_folder') {
      ST.settings.form.replay_download_dir = '';
      ST.settings.replay_download_info = null;
    }
  }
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
  ST.readSeq++;
  loadSettings();
}
function saveSetting(key: string, value: unknown): void {
  if (!bridgeUp()) return;
  ST.readSeq++;  // Invalidate any in-flight pre-save settings read
  markSave(key, 'saving', '', value);
  ask('save_settings', {[key]: value} as A).then(need).then((r: A) => saveDone(key, r, value))
    .catch(() => markSave(key, 'failed', NO_ANSWER));
}
export function loadSettings(): void {
  if (!bridgeUp()) return;
  const seq = ++ST.readSeq;
  ST.asking = true;
  ask('settings').then(need).then((r: A) => {
    if (seq !== ST.readSeq) return;
    ST.asking = false;
    if (!r || r.ok === false) { if (!ST.settings) { ST.failed = true; drawSettings(); } return; }
    ST.settings = r;
    ST.failed = false;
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
    drawSetup();  // Settings too, and Setup's Optional card
    drawShell();  // The shell bar's sentence follows the page's own bar (barsOf)
  }).catch(() => { if (seq !== ST.readSeq) return; ST.asking = false; if (!ST.settings) { ST.failed = true; drawSettings(); } });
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
    action: 'Restart to update', run: () => runDb('update')};
  drawShell();
}

function renderStartup(r: A): void {
  ST.startup = {available: !!r.available, enabled: !!r.enabled, note: r.note || ''};
  drawSettings();
}
function setStartup(on: boolean): void {
  if (!bridgeUp()) return;
  markSave('startup', 'saving', '', !!on);
  ask('set_startup', !!on).then(need).then((r: A) => {
    const kept = !!r.enabled === !!on;
    if (!r.message && !kept) clearSave('startup');  // Windows keeps it off: the note under the name says so
    renderStartup({available: true, enabled: r.enabled, note: r.note});
    if (r.message) markSave('startup', 'failed', r.message); else if (kept) markSave('startup', 'saved', 'Saved');
  }).catch(() => { markSave('startup', 'failed', NO_ANSWER); loadApp(); });
}
const ROOT_OPEN_FAILED = "Data folder didn't open.";
function openRoot(): void {
  if (!bridgeUp()) return;
  ask('open_folder', 'data').then(need).then((r: A) => {
    if (r && r.ok !== false) {
      if (ST.rootNote && !ST.rootNote.ok) { ST.rootNote = null; drawSettings(); }
      return;
    }
    ST.rootNote = {ok: false, text: ROOT_OPEN_FAILED};
    drawSettings();
  }).catch((err: unknown) => {
    fault('openRoot')(err);
    ST.rootNote = {ok: false, text: ROOT_OPEN_FAILED};
    drawSettings();
  });
}
const EARLIER_COPIES_MS = 12000;  // The mark that names the earlier folder holds a path to read
/** The refusal of a folder in the words of Settings' SaveError; '' with no sentence from the engine. */
function notSaved(r: A): string {
  return r && typeof r.message === 'string' && r.message ? `Not saved. ${r.message}` : '';
}
/** Settings: "Choose…", and with `turnOn` the switch while no folder is chosen. "Saved" goes to the
    row pressed; a refusal and a lost answer are about the folder, so they go to the Backup folder row. */
function chooseBackupFolder(turnOn: boolean): void {
  if (!bridgeUp()) return;
  ask('choose_backup_folder', turnOn).then(need).then((r: A) => {
    if (!r || r.ok === false) {
      markSave('backup_dir', 'failed', (r && r.message) || BACKUP_DIR_TRY_AGAIN);
      return;
    }
    if (!r.changed) return;
    const s = ST.settings;
    if (s && s.form && typeof r.path === 'string') {
      ST.settings = {...s, form: {...s.form, backup_dir: r.path, ...(turnOn ? {backup: true} : {})},
        backup_info: s.backup_info ? {...s.backup_info, folder: r.path, warn: false} : s.backup_info};
    }
    endBackupRefusals();
    const word = savedWord(r);
    markSave(turnOn ? 'backup' : 'backup_dir', 'saved', r.earlier ? `${word}. ${r.earlier}` : word, undefined,
      r.earlier ? EARLIER_COPIES_MS : undefined);
    ST.readSeq++;  // A read from before the change would bring the earlier folder back
    loadSettings();
  }).catch(() => markSave('backup_dir', 'failed', NO_ANSWER));
}
function chooseReplayFolder(): void {
  if (!bridgeUp()) return;
  ask('choose_replay_folder').then(need).then((r: A) => {
    if (!r || r.ok === false) {
      markSave('demos_dir', 'failed', (r && r.message) || REPLAY_DIR_TRY_AGAIN);
      return;
    }
    if (!r.changed) return;
    if (ST.settings && ST.settings.form && typeof r.path === 'string') {
      ST.settings = {...ST.settings, form: {...ST.settings.form, demos_dir: r.path}};
    }
    markSave('demos_dir', 'saved', savedWord(r));
    loadSettings();
    loadReplays(true);
    runChecks();
  }).catch(() => markSave('demos_dir', 'failed', NO_ANSWER));
}
function chooseReplayDownloadFolder(): void {
  if (!bridgeUp()) return;
  ask('choose_replay_download_folder').then(need).then((r: A) => {
    if (!r || r.ok === false) {
      markSave('replay_download_folder', 'failed', (r && r.message) || REPLAY_DOWNLOAD_DIR_TRY_AGAIN);
      return;
    }
    if (!r.changed) return;
    const s = ST.settings;
    if (s && s.form && typeof r.path === 'string') {
      ST.settings = {
        ...s,
        form: {...s.form, replay_download_dir: r.path},
        replay_download_info: {path: r.path, exists: true},
      };
    }
    markSave('replay_download_folder', 'saved', savedWord(r));
    ST.readSeq++;
    loadSettings();
    loadReplays(true);
    runChecks();
  }).catch(() => markSave('replay_download_folder', 'failed', NO_ANSWER));
}
function changeRoot(): void {
  if (!bridgeUp()) return;
  ask('choose_data_folder').then(need).then(r => {
    if (r.superseded) return;  // the newer pick's answer speaks
    // The path on screen follows the folder in use (data_folder), never the pick itself
    const msg = (typeof r.message === 'string' && r.message.trim()) || (r.ok === false ? ROOT_OPEN_FAILED : '');
    ST.rootNote = msg ? {ok: !!r.ok, text: msg} : null;
    ST.rootWaits = r.waiting === true;
    // The wait ended first: the pages already show a later folder than this answer knew
    if (ST.rootWaits && (r.data_change ?? ROOT.change) < ROOT.change) { ST.rootNote = null; ST.rootWaits = false; }
    if (r.changed) { ST.fileNote = null; readRoot(); }  // The failed open was of the old folder
    drawSettings();
  }).catch((err: unknown) => {
    fault('changeRoot')(err);
    ST.rootNote = {ok: false, text: ROOT_OPEN_FAILED};
    drawSettings();
  });
}
/** The status read now, also in a hidden window: its number brings a changed data folder before the pages show again. */
function readRoot(): void {
  if (bridgeUp()) readStatus().then((s: A) => { if (s) renderStatus(s); }).catch(fault('readRoot'));
}
/** The app uses another data folder: everything read from the old one goes, with what waited for its answers, and the
 * page shown is asked again. What the player picked for the app's life stays (rank, range, playlist, filter, search). */
export function rootChanged(): void {
  for (const key of Object.keys(GOOD_AT)) delete GOOD_AT[key];
  Object.assign(MX, {list: null, listError: null, cursor: null, hasMore: false, moreLoading: false, moreError: false,
    listAsking: false, page1Count: 0,
    sel: null, liveSel: null, liveLookup: null, liveAsking: false, detail: null, detailId: null, loading: false, error: '',
    reveal: false, bandAsk: false, listRetrying: false});
  detailAsking = false;
  SH.split = false;
  Object.assign(MS, {id: null, data: null, loading: false, error: ''});
  clearTimeout(SX.timer);
  sessionsAsking = false;
  sessionsSeq++;
  Object.assign(SX, {id: null, pinned: false, timer: 0, asking: false, data: undefined, failed: false, last: undefined, runs: null});
  stopStrip();
  clearTimeout(STRIP.lost);
  Object.assign(STRIP, {lost: 0, out: 0, at: 0, drawn: 0, full: 0, base: ''});  // `turn` goes on: it orders the calls
  latestLive = null; latestLiveOpen = false; latestKey = undefined; latestProgressRev = undefined; latestResult = null; latestGame = null;
  latestRetry = false; latestFailed = false; latestSeq++;
  homeAsking = false; homeAgain = false; homeSeq++;
  statusAsking = false; updateAsking = false;
  HOME.session = undefined;
  HOME.disk = null;
  if (lastStatus) lastStatus.disk = null;  // The chip's click draws this status again before the next read
  Object.assign(YOU, {reply: null, failed: false, error: '', loading: false, asking: false, again: false, after: null, busy: null,
    note: null, editing: false});
  Object.assign(OPT, {backupBusy: false, notes: {}});
  Object.assign(SU, {checks: null, checksFailed: false, runFailed: false, checksAsking: false, run: 'idle', replays: null,
    replaysFailed: false, replaysAsking: false, lastFetch: '', fetchBusy: false, fetchFails: 0, fetchNote: null});
  checksRunning = false;
  HS.checks = null; HS.replays = null;
  bars.setup = null;
  Object.assign(ST, {settings: null, failed: false, asking: false, saves: {}, folder: null, fileNote: null});
  if (ST.rootWaits) { ST.rootWaits = false; ST.rootNote = null; }
  targetWish = ''; targetSaving = false; targetError = null;
  HK.busy = false;
  if (!BR.busy) BR.done = null;  // Its kept copy lies in the old folder
  dropSettingsEdits();
  dropProgress();
  Object.assign(PG, {flying: '', bgFlying: ''});  // `ask` drops the answers of the old folder: nothing lands to free these
  Object.assign(PT, {listFlying: '', listQuiet: false});
  Object.assign(PTC, {for: '', gate: Promise.resolve()});
  Object.assign(JR, {status: 'loading', entry: null, names: [], moods: null, lastSleep: null, dot: false,
    reminders: null, enabled: null, saveFault: false, nameNote: null, chain: Promise.resolve(), writing: 0, at: 0,
    asking: false});
  Object.assign(JS, {status: 'loading', data: null, shown: '', flying: false, again: false});
  closeJournalPast();  // another folder's sessions use the same ids, so an old row could open a wrong session
  drawAll();
  go(SH.page);
  loadLatest();
  readChecks();
  loadReplays();
}
function loadApp(): void {
  if (!bridgeUp()) return;
  ask('data_folder').then(need).then(r => { ST.folder = (r && r.path) || ''; drawSettings(); }).catch(fault('loadApp/data_folder'));
  ask('startup').then(need).then(renderStartup).catch(fault('loadApp/startup'));
}

// Replay download: Epic sign-in (browser way and device-code fallback) and Download now on Settings
let epicUrl = '', epicTimer: ReturnType<typeof setTimeout> | null = null;
const CODE_EXPIRED = 'The code expired. Sign in again.';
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
  const lf = r.last_fetch;
  let last = '';
  // Settings says "download" (one word set); the build table stays in the log, never on a page
  if (lf) last = 'Last download ' + lf.time + ': ' + (lf.error ? fetchError(lf.error) : lf.count + (lf.count === 1 ? ' replay' : ' replays'));
  const source = [String(r.source || '').replace(/\.$/, ''), last].filter(Boolean).join('. ');
  if (r.fetch_message) {
    if (source.indexOf(r.fetch_message) !== -1) replaysMessage(true, '');
    else {
      const text: string = r.fetch_message;
      replaysMessage(!(/^(Couldn't|Replay folder|Rocket League updated|Close Rocket League|Sign in to Epic|Your match database is damaged)/.test(text) ||
        /\bdidn't download\b/i.test(text) ||
        text === DOWNLOAD.failed || text === DOWNLOAD.busy), text);
    }
  }
  HS.replays = SU.replays = r;
  SU.replaysFailed = false;
  SU.lastFetch = last;
  SU.fetchBusy = !!r.fetching;
  SU.fetchFails = 0;
  if (r.share) {
    const shareIsOn = r.share.state !== 'off';
    if (shareIsOn && (SQ.asking || SQ.key || SQ.pageNote)) Object.assign(SQ, {asking: false, key: '', pageNote: null});
    if (ST.saves.replay_share?.state === 'failed' && ST.saves.replay_share.value === shareIsOn) clearSave('replay_share');
  }
  if (r.fetching && !fetchTimer && !pageHidden()) fetchTimer = setTimeout(() => { fetchTimer = null; loadReplays(); }, 1500);
  drawAccount();
  if (r.signed_in === true && BW.open && !BW.busy) { endEpicForm(); epicSignedIn(); }  // its own answer was lost
}
function drawAccount(): void {
  drawHomeSetup();
  drawShell();
  drawSettings();
  drawMatchView();
  drawProgress();
}
// A sign-in, a sign-out, a cancel and the start of a download make older answers wrong (`fresh`). An answer that was
// asked before is dropped, and one new read is asked when it lands: at most one read of the account runs.
let accountGen = 0, onAccountRead: (() => void) | null = null;
let fetchTimer: ReturnType<typeof setTimeout> | null = null;
let accountSure = true;  // false from a change of the account to the next good read: the account shown can be wrong
function accountChanged(): void { accountSure = false; loadReplays(true); }
function loadReplays(fresh = false): void {
  if (fresh) accountGen += 1;
  if (!bridgeUp() || SU.replaysAsking) return;
  SU.replaysAsking = true;
  const gen = accountGen;
  const land = (r: A): void => {
    SU.replaysAsking = false;
    if (gen !== accountGen) { loadReplays(); return; }
    const done = onAccountRead;
    onAccountRead = null;
    done?.();
    if (r && r.ok !== false) { accountSure = true; renderReplays(r); return; }
    if (!accountSure) HS.replays = SU.replays = null;
    if (!SU.replays) SU.replaysFailed = true;
    if (SU.fetchBusy) {
      SU.fetchFails += 1;
      if (SU.fetchFails < 3) {
        if (!fetchTimer && !pageHidden()) fetchTimer = setTimeout(() => { fetchTimer = null; loadReplays(); }, 1500);
        return;
      }
      SU.fetchBusy = false;
      replaysMessage(false, DOWNLOAD.failed);
    }
    drawAccount();
  };
  ask('replays_status').then(res => land(res.ok ? res.data : null)).catch(fault('loadReplays'));
}
function retryReplays(): void {
  if (!bridgeUp()) return;
  if (SU.replaysFailed) { SU.replaysFailed = false; drawSettings(); }
  loadReplays();
}
// `epicTry` is the number of the sign-in form that shows (the browser steps or the code row). Each form that opens or
// ends makes a new number, and an answer asked under another number changes nothing.
const EPIC_POLL_MS = 2000;
// The engine says itself that the code expired; the page ends the wait only when no answer came by then.
const EPIC_EXPIRY_GRACE_MS = 40000;
let epicTry = 0, epicEnds = 0, epicPaused = 0;
/** Ends the form and forgets its code. `keepOther`: "Other way to sign in" stays. */
function endEpicForm(keepOther = false): number {
  if (epicTimer) clearTimeout(epicTimer);
  epicTimer = null;
  epicPaused = 0;
  epicUrl = '';
  clipRead += 1;
  Object.assign(BW, {open: false, text: '', busy: false, filled: false, fallback: keepOther && BW.fallback, armed: false,
    restart: false});
  Object.assign(SU, {code: null, busy: false, unopened: false});
  drawSettings();
  // Settings is not shown: its last frame still holds the code
  if (HELD.settings && DRAWN.has('settings')) {
    const props = HELD.settings;
    delete HELD.settings;
    handOver('settings', props);
  }
  return ++epicTry;
}
/** Ends the sign-in in the engine too: a call without an answer can still run there. It can have saved the account. */
function dropSignIn(): void {
  if (bridgeUp()) void ask('replays_sign_in_cancel').then(accountChanged);
}
function pollEpic(mine: number): void {
  if (pageHidden()) { epicPaused = mine; return; }
  epicPaused = 0;
  epicTimer = setTimeout(() => {
    epicTimer = null;
    if (mine !== epicTry) return;
    if (pageHidden()) { epicPaused = mine; return; }
    const again = (): void => {
      if (mine !== epicTry) return;
      if (Date.now() < epicEnds) { pollEpic(mine); return; }
      endEpicForm(true);
      epicMessage(false, CODE_EXPIRED);
      dropSignIn();
    };
    if (!bridgeUp()) { again(); return; }
    ask('replays_sign_in_poll').then(res => {
      if (mine !== epicTry) return;
      const r = res.ok ? (res.data as A) : null;
      if (!r || r.status === 'pending') { again(); return; }  // no answer: the code is still good at Epic
      endEpicForm(true);
      // "none": the engine ended this sign-in and its last answer was lost, so it can have saved the account
      if (r.status === 'done' || r.status === 'none') { epicSignedIn(); return; }
      if (r.status === 'expired') epicMessage(false, CODE_EXPIRED);
      else if (r.status === 'error') epicMessage(false, (r.message || 'Epic sign-in failed.'));
      loadReplays(true);
    }).catch(fault('pollEpic'));
  }, EPIC_POLL_MS);
}
function epicSignedIn(): void {
  epicMessage(true, '');
  if (SH.page === 'session') { SX.last = undefined; loadSession(); }
  accountChanged();
  loadRoster(runChecks);
}
function epicSignIn(): void {
  if (!bridgeUp() || SU.busy || BW.busy || SU.signingOut) return;
  endEpicForm();
  Object.assign(BW, {open: true, armed: true});
  epicMessage(true, '');
  openLoginPage();
}
// A call that works ends the note of the one that did not
function clearTryAgain(): void {
  if (SU.note && (SU.note.text === TRY_AGAIN || SU.note.text === EPIC_TRY_AGAIN)) SU.note = null;
  drawSettings();
}
function openLoginPage(): void {
  const mine = epicTry;
  ask('replays_browser_sign_in').then(need).then((r: A) => {
    if (mine !== epicTry) return;
    epicUrl = (r && r.url) || '';
    BW.restart = false;
    SU.unopened = !!(r && r.opened === false);
    if (r && r.ok === false) epicMessage(false, String(r.message || EPIC_TRY_AGAIN)); else clearTryAgain();
  }).catch(() => { if (mine === epicTry) epicMessage(false, EPIC_TRY_AGAIN); });
}
function epicOpen(): void {
  if (!bridgeUp()) return;
  if (BW.open) BW.armed = true;
  // A new start ends the sign-in in progress in the engine: not while it checks a pasted code
  if (!epicUrl || BW.restart) { if (BW.open && !BW.busy) openLoginPage(); return; }
  const mine = epicTry;
  ask('replays_open_page').then(need).then(opened => {
    if (mine === epicTry) { SU.unopened = opened === false; clearTryAgain(); }
  }).catch(() => { if (mine === epicTry) epicMessage(false, EPIC_TRY_AGAIN); });
}
function epicCopyAddress(): void {
  if (!epicUrl) return;
  const mine = epicTry;
  Promise.resolve().then(() => navigator.clipboard.writeText(epicUrl))
    .then(() => { if (mine === epicTry) clearTryAgain(); })
    .catch(() => { if (mine === epicTry) epicMessage(false, EPIC_TRY_AGAIN); });
}
function browserText(text: string): void { BW.text = text; BW.filled = false; drawSettings(); }
function browserDone(): void {
  if (!bridgeUp() || BW.busy || SU.signingOut || !String(BW.text).trim()) return;
  const mine = epicTry;
  BW.busy = true;
  epicMessage(true, '');
  ask('replays_sign_in_code', BW.text).then(need).then((r: A) => {
    if (mine !== epicTry) return;
    if (r && r.status === 'done') { endEpicForm(); epicSignedIn(); return; }
    BW.busy = false;
    BW.fallback = !!(r && r.fallback);
    BW.filled = false;
    epicMessage(false, (r && r.message) || 'Epic sign-in failed.');
  }).catch(() => {
    if (mine !== epicTry) return;
    Object.assign(BW, {busy: false, restart: true});
    epicMessage(false, EPIC_TRY_AGAIN);
    dropSignIn();
  });
}
// The clipboard is read once per return to the window, only while the empty code field shows. Its answer passes the same
// test, and only when the form did not end and the player did not leave since: `clipRead` is the number that counts.
let clipRead = 0;
const codeFieldWaits = (): boolean => SH.page === 'settings' && !pageHidden() && BW.open && !BW.busy
  && !String(BW.text).trim() && !!SU.replays && !SU.replays.signed_in;
function clipboardCheck(): void {
  if (!BW.armed || !codeFieldWaits() || !bridgeUp()) return;
  BW.armed = false;
  const mine = ++clipRead;
  ask('replays_clipboard_code').then(need).then((r: A) => {
    if (r && r.code && mine === clipRead && codeFieldWaits()) { BW.text = r.code; BW.filled = true; drawSettings(); }
  }).catch(fault('clipboardCheck'));
}
function clipboardArm(): void { clipRead += 1; if (BW.open) BW.armed = true; }
function epicDeviceSignIn(): void {
  if (!bridgeUp() || SU.busy || BW.busy || SU.signingOut) return;
  const mine = endEpicForm(true);
  SU.busy = true;
  epicMessage(true, '');
  ask('replays_sign_in').then(need).then((r: A) => {
    if (mine !== epicTry) return;
    if (!r || !r.ok) { SU.busy = false; epicMessage(false, (r && r.message) || 'Epic sign-in failed.'); return; }
    epicUrl = r.url || '';
    epicEnds = Date.now() + (Number(r.expires_in) || 600) * 1000 + EPIC_EXPIRY_GRACE_MS;
    SU.unopened = r.opened === false;
    SU.code = r.user_code || '';
    drawSettings();
    pollEpic(mine);
  }).catch(() => {
    if (mine !== epicTry) return;
    SU.busy = false;
    epicMessage(false, EPIC_TRY_AGAIN);
    dropSignIn();
  });
}
function epicCancel(): void {
  endEpicForm();
  epicMessage(true, '');
  dropSignIn();
}
function epicSignOut(): void {
  if (!bridgeUp() || SU.signingOut || BW.busy) return;
  endEpicForm();  // the engine's sign-out ends a sign-in in progress too
  SU.signingOut = true;
  epicMessage(true, '');
  const end = (ok: boolean, text: string): void => {
    onAccountRead = () => { SU.signingOut = false; SU.note = text ? {ok, text} : null; };
    accountChanged();
  };
  ask('replays_sign_out').then(need).then(r => {
    end(!!(r && r.ok), (r && r.message) || '');
    readChecks();
  }).catch(() => end(false, 'Sign-out failed. Try again.'));
}
function fetchNow(): void {
  if (!bridgeUp() || SU.fetchBusy) return;
  SU.fetchBusy = true;
  SU.fetchFails = 0;
  replaysMessage(true, DOWNLOAD.running);
  drawSettings();
  ask('replays_fetch_now').then(need).then(() => loadReplays(true))
    .catch(() => { SU.fetchBusy = false; replaysMessage(false, DOWNLOAD.failed); drawSettings(); });
}
// Share ranked replays. The switch opens the question; only its "Share my replays" (shareOn) turns sharing on.
function shareAsk(open: boolean): void {
  if (ST.saves.replay_share?.state === 'saving') return;
  Object.assign(SQ, {asking: open, key: '', pageNote: null});
  clearSave('replay_share');
  drawSettings();
}
function shareKey(text: string): void {
  SQ.key = text;
  clearSave('replay_share');
  drawSettings();
}
function shareSave(on: boolean, call: () => Promise<CallResult<A>>): void {
  if (!bridgeUp() || ST.saves.replay_share?.state === 'saving') return;
  markSave('replay_share', 'saving', '', on);
  call().then(need).then((r: A) => {
    if (!r || !r.ok || !r.share) {
      markSave('replay_share', 'failed', (r && r.message) || 'Try again.', on);
      loadReplays(true);  // a failure after the write can leave sharing already changed
      return;
    }
    if (SU.replays) HS.replays = SU.replays = {...SU.replays, share: r.share};
    Object.assign(SQ, {asking: false, key: '', pageNote: null});
    markSave('replay_share', 'saved');
    loadReplays(true);  // an answer that was asked before the change holds the old row
  }).catch(() => {
    markSave('replay_share', 'failed', 'Try again.', on);
    loadReplays(true);  // the lost answer can have been a yes
  });
}
function shareOn(): void { shareSave(true, () => ask('replays_share_on', SQ.key)); }
function shareOff(): void { shareSave(false, () => ask('replays_share_off')); }
function sharePage(): void {
  if (!bridgeUp()) return;
  const done = (ok: boolean): void => {
    SQ.pageNote = ok || !SQ.asking ? null : {ok: false, text: "Upload page didn't open."};
    drawSettings();
  };
  ask('replays_share_page').then(need).then((r: A) => done(!!(r && r.ok)))
    .catch((err: unknown) => { fault('sharePage')(err); done(false); });
}

const SILENCE_MS = 15000;
let engineLost = false;  // the last poll got no answer, or one of an engine that did not run
let lastGoodStatusAt = Date.now();
let statusAsking = false, updateAsking = false;
function checkSilence(): void {
  if (pageHidden()) return;
  if (Date.now() - lastGoodStatusAt >= SILENCE_MS) {
    if (!bars.silence) {
      bars.silence = {kind: 'error', title: `${APP_NAME} is not answering`,
        text: 'The engine did not answer for 15 seconds.', action: 'Restart', run: () => runDb('restart')};
      SH.status = {ok: false, tone: 'fault', why: `${APP_NAME} is not answering.`, text: 'Not answering',
        small: '', on: true, name: `${APP_NAME}: Not answering`, restart: true, restartKind: 'engine'};
      drawShell();
    }
  }
}
function hasPendingReplayRow(): boolean {
  const sessions: A[] = (MX.list && Array.isArray(MX.list.sessions)) ? MX.list.sessions : [];
  const firstPage = MX.page1Count > 0 ? sessions.slice(0, MX.page1Count) : sessions;
  return firstPage.some((s: A) => (s.rows || []).some((row: A) => row.replay === false && !row.missing
    && (row.note === REPLAY.coming || row.note === REPLAY.reading)));
}
function poll(): void {
  if (pageHidden()) return;  // No polling while the window is hidden or minimised
  if (wasHidden) {  // the first poll since the window shows again
    lastGoodStatusAt = Date.now();
    // A question from before it hid may never answer: ask anew, homeSeq drops the old answer
    homeAsking = false;
  }
  if (!bridgeUp()) { checkSilence(); return; }
  refreshPendingMatch();
  sessionWatch();
  if (!statusAsking) {
    statusAsking = true;
    readStatus().then((s: A) => {
      statusAsking = false;
      if (s) {
        lastGoodStatusAt = Date.now();
        bars.silence = null;
        // A failed button's line (setActionError) goes when the engine comes back. An engine that ran all the time
        // says nothing about that button, so its polls leave the line.
        const runs = !!(RUNNING[s.state] || CALM[s.state]);
        if (runs && engineLost) bars.action = null;
        engineLost = !runs;
        renderStatus(s);
      }
    }).catch((err: unknown) => { statusAsking = false; engineLost = true; checkSilence(); fault('poll/status')(err); });
  }
  loadLatest();
  if (wasHidden && SH.page === 'home') loadHomeSession();
  readChecks();
  if (!updateAsking) {
    updateAsking = true;
    ask('update_status').then(need).then((r: A) => { updateAsking = false; renderUpdate(r); })
      .catch((err: unknown) => { updateAsking = false; fault('poll/update_status')(err); });
  }
  // While there is no account, the pick list follows the matches played (Setup open or the first run)
  // In the first run also while no answer came yet (the first run ends by itself on the answer)
  if ((SH.page === 'setup' || FR.on) && (needsAccount() || (FR.on && !YOU.reply))) loadRoster();
  // Home's Setup card and Settings read the Epic sign-in on each poll; the Setup tab's dot and Match view need it once
  if (SH.page === 'home' || SH.page === 'settings' || !HS.replays) loadReplays();
  // Older rows on page 1 waiting for a replay refresh even when the newest match did not change (skip if a list read is already out)
  if ((SH.page === 'matches' || SH.page === 'home') && !MX.listAsking && hasPendingReplayRow()) void loadList();
}
// No work while the window is hidden. The 5 s poll runs only while the document shows; hidden stops it and the
// Session page's 2 s chain; shown again: the held surfaces of the page draw, one refresh at once, the poll again.
let pollTimer: ReturnType<typeof setInterval> | null = null, wasHidden = pageHidden();
function pollRun(): void {
  if (pollTimer === null && !pageHidden()) pollTimer = setInterval(poll, 5000);
}
function onVisibility(): void {
  if (pageHidden()) {
    wasHidden = true;
    clipboardArm();
    if (pollTimer !== null) { clearInterval(pollTimer); pollTimer = null; }
    if (fetchTimer) { clearTimeout(fetchTimer); fetchTimer = null; }
    if (epicTimer) { clearTimeout(epicTimer); epicTimer = null; epicPaused = epicTry; }
    clearTimeout(SX.timer);
    SX.timer = 0;  // No 2 s chain is pending (sessionWatch and the show below read it)
    stopStrip();
    closeJournalPast();
    return;
  }
  flush(SH.page);
  // The player may have fixed the settings text in the editor meanwhile
  if (SH.page === 'settings') loadSettings();
  if (shellHeld) drawShell();
  // the 2 s chain stopped while hidden (also when no hidden event came first: nothing pending)
  if (SH.page === 'session' && (wasHidden || !SX.timer)) loadSession();
  if (epicPaused && epicPaused === epicTry) { const mine = epicPaused; epicPaused = 0; pollEpic(mine); }
  if (SU.fetchBusy && !fetchTimer) loadReplays();
  if (document.hasFocus()) clipboardCheck();  // Windows can give a restored window the focus before it shows
  poll();
  wasHidden = false;
  pollRun();
}

export function go(name: PageName): void {
  if (name === 'journal' && JR.enabled === false) name = 'home';  // No Journal page while it is off
  const samePage = SH.page === name;
  cancelCapture(true);  // a page change ends a capture on its way
  if (name === 'settings') dropSettingsEdits();  // Settings always opens clean
  showPage(name);
  if (name === 'matches') {
    // First press returns to the player's last place; a second press resets to newest
    if (samePage) newestMatches();
    else if (!MX.list) void loadList(true);
    else void loadList();
  }
  if (name === 'home') { loadHomeSession(); void loadList(); }
  if (name === 'session') {
    if (samePage || SX.id == null || !SX.pinned) openSession(null);
    else { loadSession(); loadSessionRuns(); }
  }
  if (name === 'progress') loadProgress(false, true);
  if (name === 'journal') { loadJournal(); loadJournalStats(); }
  if (name === 'settings') {
    // Clear old notes when entering Settings from another page, unless their work is still running
    if (!samePage) {
      ST.fileNote = null;
      ST.helpNotes = {};
      if (ST.updates && !ST.updates.busy && !ST.updates.downloading) ST.updates = {busy: false, note: null};
      if (ST.diagnostics && !ST.diagnostics.busy) ST.diagnostics = {busy: false, note: null};
      if (!ST.rootWaits) ST.rootNote = null;
      if (!SU.busy && !BW.open && !BW.busy && !SU.signingOut) SU.note = null;
      if (!SU.fetchBusy) SU.fetchNote = null;
      drawSettings();
    }
    loadApp();
    loadSettings();
  }
  if (name === 'settings' && !SU.checks) readChecks();  // The Restore row needs the checks' undo flag
}
// The drawn title bar's controls (close hides to the tray through on_closing)
function renderWinState(r: A): void {
  if (r && typeof r.maximized === 'boolean' && r.maximized !== SH.maximized) { SH.maximized = r.maximized; drawShell(); }
}
function windowControl(what: string): void {
  if (bridgeUp()) ask('window_control', what as A).then(need).then(renderWinState).catch(fault('windowControl'));
}
// Settings' Copy diagnostics: the zip goes to Downloads, and to the clipboard unless some player names may still be in
// it; the reply is the card's note line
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
    /** app.py: the app uses another data folder now. */
    backpostRootChanged?: () => void;
  }
}

/** Every surface with what it has now (the pages not shown hold theirs until they show). */
function drawAll(): void {
  drawShell();
  drawLatestCard();
  drawHomeSetup(); drawHomeSession(); renderHomeRecent();
  drawSetup(); drawProgress(); drawJournal(); drawSession(); drawMatches(); drawMatchView(); drawSettings();
}

/** Starts the app window: the shell's first frame, the shown page's surfaces with what they have (the other pages
 * hold theirs until they show), the routes and the poll. */
export function start(): void {
  // app.py runs these (evaluate_js): the tray, the overlay's chord and a session's end open their page
  window.backpostOpenMatch = openRoute;
  window.backpostOpenLive = openLive;
  window.backpostOpenSession = openSession;
  window.backpostRootChanged = readRoot;
  // A real change is a screen change for the loading shapes (loading.ts hears only visibilitychange and page flips)
  window.backpostHostShown = (shown: unknown) => { const was = pageHidden(); setHostHidden(shown === false); onVisibility(); if (pageHidden() !== was) screenChanged(); };
  drawAll();
  window.addEventListener('hashchange', routeHash);
  window.addEventListener('keydown', matchKeys);  // Newer / Older / back keys on an open match
  // Before the focused control: a tab, a chart or the sleep field would take the key as its own Left and save a value.
  // On the document and not on the window, where a shortcut recording takes its keys first.
  document.addEventListener('keydown', (event: KeyboardEvent) => {
    if (event.key !== 'ArrowLeft' || !event.altKey) return;
    // Only a text field keeps Alt+Left: a switch and a check box are inputs too
    const at = event.target;
    if (at instanceof HTMLElement
      && (at.isContentEditable || at.matches('textarea, input:not([type="checkbox"], [type="radio"], [type="range"])'))) return;
    // Also where the key does not go back: a controller recording has no key listener, so the control would take it
    event.preventDefault();
    event.stopPropagation();
    if (CAP.state?.state === 'waiting' || event.ctrlKey || event.metaKey || event.shiftKey) return;
    goBack();
  }, true);
  // Page shortcuts (Ctrl+1..6, Ctrl+,)
  window.addEventListener('keydown', (event: KeyboardEvent) => {
    if (event.defaultPrevented || CAP.state?.state === 'waiting') return;
    // Ctrl+1..6 and Ctrl+, never type text, so they work even when a Settings switch or input holds focus.
    if (event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey) {
      if (event.key === ',') { event.preventDefault(); go('settings'); return; }
      if (/^[1-6]$/.test(event.key)) {
        const tabs = tabsOf(JR.enabled !== false);
        const tab = tabs[Number(event.key) - 1];
        if (tab) { event.preventDefault(); go(tab[0]); }
      }
    }
  });
  // Mouse Back button (button 3) returns from a match to the list or to the previous page. A shortcut recording's sideGuard
  // prevents the event, so the press that sets Mouse4 does not also go back.
  window.addEventListener('mouseup', (event: MouseEvent) => {
    if (event.button === 3 && !event.defaultPrevented && CAP.state?.state !== 'waiting') { event.preventDefault(); goBack(); }
  });
  window.addEventListener('auxclick', (event: MouseEvent) => {
    if (event.button === 3 && CAP.state?.state !== 'waiting') event.preventDefault();
  });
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
