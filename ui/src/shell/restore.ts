// Settings' Restore a backup page: its state (BR), the list of copies, the restore and its Undo.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {bridgeUp, type RestoreKind} from '../bridge';
import {ask, need, NO_ANSWER, ROOT} from './core';
import {drawSettings, drawShell, loadSettings} from './controller';

type A = any;

// Separate Restore a backup page state (Restore.tsx). `busy` stays true across rootChanged() during our own restore
// so the Done screen with Undo stays visible while every other surface reloads for the new data_change. The answer then
// says whether the new number was our own (leftFolder).
// `done` is the last finished restore. It outlives the page: Undo is reachable until the next restore, another data
// folder or the end of the app. `listing` shows the copies while a finished restore is remembered. `looking`: the folder
// window of "Look in a folder…" is open or its copies are read; `lookError` is that row's refusal.
export const BR: A = {open: false, loading: false, failed: false, data: null, picked: null, busy: false,
  busyKind: null, error: null, done: null, listing: false, looking: false, lookError: null, seq: 0};
export function resetBackupPage(open: boolean): void {
  Object.assign(BR, {open, loading: false, failed: false, data: null, picked: null, busyKind: null, error: null,
    listing: false, looking: false, lookError: null});
  BR.seq++;
}
/** Open Restore a backup. `list` opens the copy list directly even when an earlier Done is remembered. */
export function openBackupRestore(list = false): void {
  if (!bridgeUp() || BR.busy) return;
  resetBackupPage(true);
  if (BR.done && list !== true) {
    drawSettings();
  } else {
    if (BR.done) BR.listing = true;
    loadBackupRestore();
  }
  drawShell();
}
/** Back and Escape: from Done to the copies, from the copies to Settings. */
export function closeBackupRestore(): void {
  if (BR.busy) return;
  const fromDone = BR.done && !BR.listing;
  resetBackupPage(!!fromDone);
  if (fromDone) {
    BR.listing = true;
    loadBackupRestore();
    return;
  }
  drawSettings();
  loadSettings();
  drawShell();
}
export function loadBackupRestore(): void {
  if (!bridgeUp()) return;
  const seq = ++BR.seq;
  BR.loading = true;
  BR.failed = false;
  drawSettings();
  ask('restore_list').then(need).then((r: A) => {
    if (seq !== BR.seq) return;
    BR.loading = false;
    if (!r || r.ok === false || !Array.isArray(r.copies)) { BR.failed = true; drawSettings(); return; }
    BR.data = r;
    BR.failed = false;
    drawSettings();
  }).catch(() => {
    if (seq !== BR.seq) return;
    BR.loading = false;
    BR.failed = true;
    drawSettings();
  });
}
/** "Look in a folder…": the list again with the copies of a folder the player picks. The engine keeps that folder for
 * restore_backup until the next restore_list; nothing is saved. */
export function lookInFolder(): void {
  if (!bridgeUp() || BR.busy || BR.looking) return;
  const seq = BR.seq;
  BR.looking = true;
  BR.lookError = null;
  drawSettings();
  ask('restore_look_in').then(need).then((r: A) => {
    if (seq !== BR.seq) return;
    BR.looking = false;
    if (!r || r.ok === false) BR.lookError = (r && r.message) || NO_ANSWER;
    else if (Array.isArray(r.copies)) BR.data = r;
    drawSettings();
  }).catch(() => {
    if (seq !== BR.seq) return;
    BR.looking = false;
    BR.lookError = NO_ANSWER;
    drawSettings();
  });
}
export function pickBackupCopy(copy: A): void {
  if (BR.busy) return;
  BR.picked = copy;
  BR.error = null;
  drawSettings();
}
export function cancelBackupCopy(): void {
  if (BR.busy) return;
  BR.picked = null;
  BR.error = null;
  drawSettings();
}
/** True when the pages show another data folder than that of `change`. The page and the finished restore then go, as at
 * every change of the folder: their copies and counts are of the old one, and a next click would carry the new number,
 * so the app would not refuse it. */
function leftFolder(change: number): boolean {
  if (change === ROOT.change) return false;
  BR.done = null;
  resetBackupPage(false);
  drawSettings();
  drawShell();
  return true;
}
function runBackupRestore(copyId: string, kind: RestoreKind): void {
  if (!bridgeUp() || BR.busy || !copyId) return;
  const sent = ROOT.change;
  BR.busy = true;
  BR.busyKind = kind;
  BR.error = null;
  drawSettings();
  ask('restore_backup', copyId, kind).then(need).then((r: A) => {
    BR.busy = false;
    BR.busyKind = null;
    if (leftFolder(r && (r.ok || r.changed) ? r.data_change ?? sent : sent)) return;
    if (r && r.ok) {
      BR.picked = null;
      BR.error = null;
      BR.done = r;
      BR.listing = false;
      drawSettings();
      return;
    }
    BR.error = (r && typeof r.message === 'string' && r.message) || NO_ANSWER;
    drawSettings();
  }).catch(() => {
    BR.busy = false;
    BR.busyKind = null;
    if (leftFolder(sent)) return;
    BR.error = NO_ANSWER;
    drawSettings();
  });
}
export function confirmBackupRestore(): void {
  if (BR.picked && BR.picked.id) runBackupRestore(BR.picked.id, BR.picked.kind);
}
export function undoBackupRestore(): void {
  if (BR.done && BR.done.safety_id) runBackupRestore(BR.done.safety_id, 'safety');
}
