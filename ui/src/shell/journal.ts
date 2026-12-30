// The journal (backpost/app_engine.py JournalApi). The Journal tab (JournalPage.tsx) and Setup card
// (Journal.tsx) share JR and JS; the Journal tab's dot lights when JR.dot and JR.reminders are both true.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {bridgeUp, type JournalField, type JournalPastWay} from '../bridge';
import {NEXT_DAY} from '../surfaces/journalLogic';
import {ask, fault, handOver, HELD, pageHidden, ROOT, SH, update} from './core';
import {drawSetup, drawShell, go, openSession} from './controller';

type A = any;

// JR: the Setup card. `chain` runs the saves one after another (pywebview answers on threads of its own); `seq` the
// newest save, whose answer alone is drawn; `edits` counts the saves and name changes made, `writing` those not
// answered yet; `at` the time of the last journal_today ask; `rl` Rocket League's last running state. JS: the stats
// table; `range` the picked period, `shown` the period `data` is for, `flying` a read is out, `again` a change or
// another period came after that read was asked.
// `reminders` is unknown (null) until the settings or a journal answer say it; no reminder is drawn until then.
// `enabled` (the Journal switch) is unknown (null) until an answer says it; the tab shows until then.
export const JR: A = {status: 'loading', entry: null, names: [], moods: null, lastSleep: null, dot: false, reminders: null,
  enabled: null, saveFault: false, nameNote: null, chain: Promise.resolve(), seq: 0, edits: 0, writing: 0, at: 0,
  rl: null, asking: false};
export const JS: A = {status: 'loading', data: null, group: 'mood', range: '90d', shown: '', flying: false, again: false};
// The past entries, handed to the Journal page alone (never through journalProps, which Setup shares). `place` the
// call that reads the page on screen again; `asked` the newest call, which Try again repeats; `paging` a page the player
// asked for is on its way; `again` a change came while a read was out.
const PAST_CLOSED = {open: false, status: 'loading', data: null, place: [null, 'at'], asked: [null, 'at'], paging: false,
  flying: false, again: false};
const JP: A = {...PAST_CLOSED, seq: 0};

const JOURNAL_POLL_MS = 60000;  // the day's turn and Rocket League's start reach the dot within a minute
// Every answer's entry comes through here, a save's too. Another session's entry: the one before it closed and may be
// the newest past entry now
function journalEntry(entry: A): void {
  const day = JR.entry && JR.entry.day;
  JR.entry = entry;
  if (day && entry.day !== day) refreshJournalPast();
}
/** `current` false: a save or a name change was made since the read, whose answer is older than the screen. */
function journalTake(r: A, current: boolean): void {
  if (current && r.entry && typeof r.entry === 'object' && !Array.isArray(r.entry)) journalEntry(r.entry);
  if (current && Array.isArray(r.names)) JR.names = r.names;
  if (Array.isArray(r.moods)) JR.moods = r.moods;
  if ('last_sleep' in r) JR.lastSleep = typeof r.last_sleep === 'number' ? r.last_sleep : null;
  if (current && typeof r.dot === 'boolean') JR.dot = r.dot;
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
export function journalOn(on: boolean, draw = true): void {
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
export function drawJournal(): void {
  update('journal', journalPageProps());
}
function journalPageProps(): object {
  return {folder: ROOT.change, entry: journalProps(), stats: journalStatsProps(), past: journalPastProps(),
    reminders: JR.reminders === true};
}
// A read that overlaps a save or a name change may hold the day from before it: none starts while one is on its way,
// and one that was out when it began gives no entry and no names. The next poll reads again (`at` 0).
export function loadJournal(): void {
  if (!bridgeUp() || JR.asking) return;
  if (JR.writing) { JR.at = 0; return; }
  JR.asking = true;
  JR.at = Date.now();
  const edits = JR.edits;
  ask('journal_today').then((res: A) => {
    const r = res.ok ? res.data : null;
    const first = JR.status === 'loading';
    if (r && typeof r === 'object' && r.ok !== false) {
      if (edits !== JR.edits) JR.at = 0;
      journalTake(r, edits === JR.edits);
      if (JP.data && !JP.flying && r.games_mark !== JP.data.games_mark) refreshJournalPast();
      if (JR.entry) JR.status = 'ready';
      else JR.status = 'failed';
      // A game the latest match does not tell of (an older replay, a match of the history alone, one that came before
      // the first latest answer): the table's own mark tells. While a read is out the next poll compares again.
      if (JS.status === 'ready' && !JS.flying && r.games_mark !== JS.data.games_mark) refreshJournalStats();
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
// process). It stops when they agree. While the Journal page is open each poll reads: the answer's games mark tells
// the table of a new game. While the Journal is off nothing is read.
export function journalPoll(s: A): void {
  const rl = s && typeof s.rl_running === 'boolean' ? s.rl_running : null;
  const turned = rl !== JR.rl;
  JR.rl = rl;
  if (pageHidden() || JR.enabled === false) return;
  const day = JR.entry ? JR.entry.day : null;
  const disagree = rl !== null && day !== null && (rl ? day === NEXT_DAY : day !== NEXT_DAY);
  if (turned || disagree || SH.page === 'journal' || Date.now() - JR.at >= JOURNAL_POLL_MS) loadJournal();
}
/** Sends one save or name change after the ones before it. One that waited while the data folder changed is not sent:
 * it was made on the old folder's journal. */
function journalWrite(send: () => Promise<A>): Promise<A> {
  const change = ROOT.change;
  JR.edits++;
  JR.writing++;
  return JR.chain.then(() => change === ROOT.change ? send() : new Promise<A>(() => {})).finally(() => { JR.writing--; });
}
// A pick shows at the click; the answer holds the entry as stored (also on a refusal or a fault: the pick goes back).
function journalSave(field: JournalField, value: A): void {
  if (!JR.entry) return;
  const seq = ++JR.seq;
  JR.entry = {...JR.entry, [field]: value};
  drawSetup();
  drawJournal();
  JR.chain = journalWrite(() => ask('journal_save', field, value)).then((res: A) => {
    const r = res.ok ? res.data : null;
    JR.saveFault = !(r && r.ok !== false);
    if (r && typeof r.enabled === 'boolean') journalOn(r.enabled);
    // Before the check below: a stored save changes the table also when a newer save, which may fail, is on its way
    if (!JR.saveFault) refreshJournalStats();
    if (seq !== JR.seq) return;
    if (r && r.entry) journalEntry(r.entry);
    if (JR.entry && JR.entry.state !== 'empty') JR.dot = false;
    drawSetup();
    drawJournal();
    drawShell();
    // an unknown stored entry (the call failed) or an entry emptied again (the dot may light): read the day again
    if (!(r && r.entry) || (JR.entry && JR.entry.state === 'empty')) loadJournal();
  }).catch(fault('journalSave'));
}
function journalNames(name: 'journal_add_name' | 'journal_rename_name' | 'journal_remove_name', ...args: A[]): void {
  JR.chain = journalWrite(() => (ask as A)(name, ...args)).then((res: A) => {
    const r = res.ok ? res.data : null;
    if (r && Array.isArray(r.names)) JR.names = r.names;
    JR.nameNote = r && r.ok !== false ? null : (r && r.message) || "Couldn't save the journal.";
    if (JR.nameNote === null) { refreshJournalStats(); refreshJournalPast(); }
    drawSetup();
    drawJournal();
  }).catch(fault('journalNames'));
}
export function journalProps(): A {
  return {status: JR.status, entry: JR.entry, names: JR.names, moods: JR.moods || undefined, lastSleep: JR.lastSleep,
    saveFault: JR.saveFault, nameNote: JR.nameNote, onSave: journalSave, reminders: JR.reminders === true,
    onAddName: (n: string) => journalNames('journal_add_name', n),
    onRenameName: (id: number, n: string) => journalNames('journal_rename_name', id, n),
    onRemoveName: (id: number) => journalNames('journal_remove_name', id),
    onRetry: retryJournal};
}
// The stats table over all ranked playlists for the picked period. One api.journal_stats call at a time (as
// askProgress): a change or another period picked while an answer is on its way makes that answer old, so it is dropped
// and the period picked by then is asked once. A failed refresh shows as failed: the rows on screen would miss the
// change that asked for it.
export function loadJournalStats(): void {
  if (!bridgeUp()) return;
  if (JS.status === 'failed') { JS.status = 'loading'; drawJournal(); }
  if (JS.flying) { JS.again = true; return; }
  const range = JS.range;
  JS.flying = true;
  JS.again = false;
  const land = (r: A): void => {
    JS.flying = false;
    if (JS.again) { loadJournalStats(); return; }
    const ok = !!(r && r.ok !== false && r.groups && typeof r.groups === 'object' && !Array.isArray(r.groups));
    if (ok) { JS.data = r; JS.shown = range; }
    JS.status = ok ? 'ready' : 'failed';
    drawJournal();
  };
  ask('journal_stats', null, range).then((res: A) => land(res.ok ? res.data : null)).catch((err: unknown) => {
    land(null);
    fault('loadJournalStats')(err);
  });
}
/** A stored change or a new game: the open table reads again (`go` reads it when the page opens). */
export function refreshJournalStats(): void {
  if (SH.page === 'journal') loadJournalStats();
}
function retryJournalStats(): void {
  if (!JS.flying) loadJournalStats();
}
function journalStatsProps(): A {
  return {status: JS.status, data: JS.data, stale: JS.status === 'ready' && JS.shown !== JS.range,
    group: JS.group, range: JS.range,
    onGroup: (g: string) => { JS.group = g; drawJournal(); },
    onRange: (range: string) => {
      if (range === JS.range) return;
      JS.range = range;
      loadJournalStats();
      drawJournal();
    },
    onRetry: retryJournalStats};
}

// The past entries. Nothing is read before the footer's link is pressed; Hide, another page, a hidden window, another
// data folder and the Journal switched off drop the rows and the answer on its way.
function askJournalPast(session: number | null, way: JournalPastWay, paging: boolean): void {
  if (!bridgeUp()) return;
  const seq = ++JP.seq;
  Object.assign(JP, {asked: [session, way], paging, flying: true, again: false});
  const land = (r: A): void => {
    if (seq !== JP.seq) return;
    JP.flying = JP.paging = false;
    if (r && r.enabled === false) { journalOn(false); return; }
    const ok = !!(r && r.ok !== false && Array.isArray(r.rows));
    JP.status = ok ? 'ready' : 'failed';
    JP.data = ok ? r : null;
    // The first page opened has no fixed top: a session that closes joins it. The newest page reached by Newer may be
    // a short one, so it stays above the page it was asked from and repeats none of its rows
    if (ok) JP.place = r.newer && r.rows.length ? [r.rows[0].session, 'at'] : way === 'newer' ? [session, way] : [null, 'at'];
    drawJournal();
    if (ok && JP.again) refreshJournalPast();
  };
  ask('journal_past', session, way).then((res: A) => land(res.ok ? res.data : null)).catch((err: unknown) => {
    land(null);
    fault('askJournalPast')(err);
  });
}
/** A name change, a new game or a session that closed: the open page is read again in its place. A save alone does
 * not ask: it goes to the current entry, which is not a past one. A failed page waits for its Try again. */
function refreshJournalPast(): void {
  if (!JP.open || JP.status === 'failed') return;
  if (JP.flying) { JP.again = true; return; }
  askJournalPast(JP.place[0], JP.place[1], false);
}
export function closeJournalPast(): void {
  if (!JP.open) return;
  Object.assign(JP, PAST_CLOSED);
  JP.seq++;
  // Not through update(): a hidden window holds props back, and the rows would stay in its page
  delete HELD.journal;
  handOver('journal', journalPageProps());
}
function journalPastProps(): A {
  const rows = JP.data ? JP.data.rows : [];
  return {open: JP.open, status: JP.status, paging: JP.paging, rows,
    newer: !!(JP.data && JP.data.newer), older: !!(JP.data && JP.data.older),
    onToggle: () => {
      if (JP.open) { closeJournalPast(); return; }
      JP.open = true;
      askJournalPast(null, 'at', false);
      drawJournal();
    },
    onStep: (way: 'older' | 'newer') => {
      if (JP.paging || !rows.length) return;
      askJournalPast(rows[way === 'older' ? rows.length - 1 : 0].session, way, true);
      drawJournal();
    },
    onRetry: () => {
      JP.status = 'loading';
      askJournalPast(JP.asked[0], JP.asked[1], false);
      drawJournal();
    },
    onSession: openSession};
}
