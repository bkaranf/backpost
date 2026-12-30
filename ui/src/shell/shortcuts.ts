// The in-game shortcuts, changed in Settings' Shortcuts card. Every change saves immediately through
// Api.apply_bindings and keeps the earlier value for Undo during the current visit.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {bridgeUp} from '../bridge';
// sameValue: two shortcut values are one (the engine's hotkeys.same)
import {sameValue} from '../surfaces/Hotkeys';
import {ask, need, NO_ANSWER, SH} from './core';
import {drawSettings, drawSetup, loadSettings, ST} from './controller';

type A = any;

// Settings' Shortcuts card: immediate save on every edit, with Undo per slot for the current visit.
export const HK: A = {saving: {}, refused: {}, undo: {}, saved: {}, busy: false, err: null, seq: 0, gen: 0};

const BINDING_SLOTS = ['toggle', 'report', 'lobby', 'sheet_pad', 'report_pad', 'lobby_pad'] as const;
function savedBinding(slot: string): string | null {
  const s = ST.settings && ST.settings.slots ? ST.settings.slots[slot] : null;
  return s && typeof s.value === 'string' ? s.value : null;
}
/** A press on the card ends a failed capture's line. */
function clearCaptureFail(): void {
  if (CAP.state && CAP.state.state === 'failed') cancelCapture(false);
}
function saveBindings(changes: Record<string, string | null>, isUndo = false): void {
  if (!bridgeUp() || HK.busy) return;
  clearCaptureFail();
  const sent: Record<string, string | null> = {};
  const prevBySlot: Record<string, string | null> = {};
  for (const slot of Object.keys(changes)) {
    const prev = savedBinding(slot);
    if (!sameValue(changes[slot], prev)) {
      sent[slot] = changes[slot] ?? null;
      prevBySlot[slot] = prev;
    }
  }
  const slots = Object.keys(sent);
  if (!slots.length) {
    const refused = {...HK.refused};
    for (const slot of Object.keys(changes)) delete refused[slot];
    HK.refused = refused;
    if (!Object.keys(refused).length) HK.err = null;
    HK.seq++;
    drawSettings();
    return;
  }
  const gen = HK.gen;
  HK.busy = true;
  HK.saving = sent;
  const refused = {...HK.refused};
  for (const slot of slots) delete refused[slot];
  HK.refused = refused;
  HK.err = null;
  HK.seq++;
  drawSettings();
  ask('apply_bindings', sent as A).then(need).then((r: A) => {
    HK.busy = false;
    HK.saving = {};
    if (r && r.ok && r.slots) {
      if (ST.settings) ST.settings = {...ST.settings, slots: r.slots};
      if (ST.asking) loadSettings();  // The read on its way may hold the values from before this save
      if (gen === HK.gen) {
        HK.refused = {};
        HK.err = null;
        const undo = {...HK.undo};
        const saved = {...HK.saved};
        for (const slot of slots) {
          if (isUndo) {
            delete undo[slot];
            delete saved[slot];
          } else {
            undo[slot] = prevBySlot[slot] ?? null;
            saved[slot] = true;
          }
        }
        HK.undo = undo;
        HK.saved = saved;
      }
      drawSetup();  // Settings too, and Setup's Optional card, which offers a controller button while none is set
      // with Rocket League running the engine registers a saved key within about a second: read its state again
      const waiting = ['toggle', 'report', 'lobby'].some(slot => r.slots[slot] && r.slots[slot].state === 'saved');
      if (waiting) setTimeout(() => { if (SH.page === 'settings') loadSettings(); }, 2000);
      return;
    }
    if (gen !== HK.gen) { drawSettings(); return; }
    const nextRefused: A = {...HK.refused};
    let anyRefused = false;
    for (const slot of slots) {
      const row = r && r.slots ? r.slots[slot] : null;
      if (row && row.state === 'refused') {
        nextRefused[slot] = String(row.reason || '');
        anyRefused = true;
      }
    }
    HK.refused = nextRefused;
    HK.err = anyRefused ? null : 'Not saved. Try again.';
    drawSettings();
  }).catch(() => {
    HK.busy = false;
    HK.saving = {};
    if (gen === HK.gen) HK.err = NO_ANSWER;
    drawSettings();
  });
}
export function setBinding(slot: string, value: string | null): void {
  saveBindings({[slot]: value}, false);
}
export function undoBinding(slot: string): void {
  if (!Object.prototype.hasOwnProperty.call(HK.undo, slot)) return;
  saveBindings({[slot]: HK.undo[slot] ?? null}, true);
}
/** "Reset all to defaults": saves every slot off its default immediately, keeping Undo for each changed slot. */
export function resetAllBindings(): void {
  clearCaptureFail();
  const defaults = (ST.settings && ST.settings.defaults) || {};
  const next: Record<string, string | null> = {};
  for (const slot of BINDING_SLOTS) {
    const def = typeof defaults[slot] === 'string' ? defaults[slot] : null;
    if (!sameValue(savedBinding(slot), def)) next[slot] = def;
  }
  if (Object.keys(next).length) saveBindings(next, false);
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
export const CAP: {state: CaptureState | null; seq: number; cleanup: (() => void) | null} = {
  state: null, seq: 0, cleanup: null,
};
export function cancelCapture(redraw = true): void {
  CAP.seq++;
  if (CAP.cleanup) { const fn = CAP.cleanup; CAP.cleanup = null; fn(); }
  if (CAP.state !== null) { CAP.state = null; if (redraw) drawSettings(); }
}
export function startCapture(action: CaptureAction, slot: CaptureSlot): void {
  if (!bridgeUp()) return;
  cancelCapture(false);
  const seq = ++CAP.seq;
  CAP.state = {action, slot, state: 'waiting'};
  drawSettings();
  if (slot === 'pad') {
    (ask as A)('capture_pad').then(need).then((r: A) => {
      if (seq !== CAP.seq) return;
      if (typeof r === 'string' && r) { CAP.state = null; setBinding(PAD_KEY[action], r); return; }
      if (r && typeof r === 'object' && r.ok === false) {
        CAP.state = {action, slot, state: 'failed', text: String(r.message || 'Try again.')};
        drawSettings();
        return;
      }
      if (r && typeof r === 'object' && typeof r.button === 'string' && r.button) {
        CAP.state = null;
        setBinding(PAD_KEY[action], r.button);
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
  // auxclick are stopped. The guard outlives a side press that ends the capture by SIDE_GUARD_MS, so its release is too.
  // Any other end lifts it at once: the next side press belongs to the page.
  const unguard = sideGuard();
  let sidePress = false;
  const done = (): void => { if (CAP.cleanup) { const fn = CAP.cleanup; CAP.cleanup = null; fn(); } };
  const onDown = (e: MouseEvent): void => {
    if (seq !== CAP.seq) return;
    // The slot's own button reads Cancel now: its click must reach it
    if (e.button === 0 && e.target instanceof Element && e.target.closest(`#hk-${action}-edit`)) return;
    e.preventDefault();
    e.stopPropagation();
    const btn = MOUSE_BUTTON[e.button];
    sidePress = e.button === 3 || e.button === 4;
    done();
    if (btn) { CAP.state = null; setBinding(action, btn); }
    else { CAP.state = {action, slot, state: 'failed', text: 'Use middle or side mouse button.'}; drawSettings(); }
  };
  const onKey = (e: KeyboardEvent): void => { if (e.key === 'Escape') { e.preventDefault(); cancelCapture(true); } };
  window.addEventListener('mousedown', onDown, true);
  window.addEventListener('keydown', onKey, true);
  CAP.cleanup = () => {
    window.removeEventListener('mousedown', onDown, true);
    window.removeEventListener('keydown', onKey, true);
    unguard(sidePress ? SIDE_GUARD_MS : 0);
  };
}
const SIDE_GUARD_MS = 1000;
const SIDE_EVENTS = ['mousedown', 'mouseup', 'auxclick'] as const;
/** Stops the webview's back / forward on Mouse4 (button 3) and Mouse5 (button 4); the returned function lifts the
 * guard after `wait` ms, at once for 0. */
function sideGuard(): (wait: number) => void {
  const stop = (e: MouseEvent): void => { if (e.button === 3 || e.button === 4) e.preventDefault(); };
  SIDE_EVENTS.forEach(name => window.addEventListener(name, stop, true));
  let lifted = false;
  const lift = (): void => SIDE_EVENTS.forEach(name => window.removeEventListener(name, stop, true));
  return wait => {
    if (lifted) return;
    lifted = true;
    if (wait) setTimeout(lift, wait); else lift();
  };
}
