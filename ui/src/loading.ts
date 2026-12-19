// Skeleton shapes after 0.2 s, one mechanism. When a surface
// shows its loading shapes (.backpost-skeleton in ui/src/states.css): only after the load took BUSY_DELAY_MS, so a fast
// load never flashes a skeleton, and then for BUSY_MIN_MS at least, so a load that ends just after the shapes came
// does not flash them off. The css has no wait of its own: this hook is the one mechanism.
// The wait counts only while the page is on screen. A page's surfaces mount when the page is first shown, and a
// hidden page's or hidden window's later props wait until it shows (shell/controller.ts update), so a wait counted
// while hidden would put shapes over a list that had come long before. No ref or context tells the hook which page
// holds it, so it reads what changes the screen: a `hidden` flip on an element that is or holds a surface host (a
// page, the Matches table or its split) and the window hidden or shown (visibilitychange). Each change drops the
// shapes of every timer and starts each wait that still runs again (screenChanged): a page that comes on screen counts
// its wait from that moment, and a list that came while it was hidden shows at once. In this shell each such change
// swaps whole pages or the Matches table and split, so no host stays on screen across one and no shape the player sees
// is dropped by it.
import {useEffect, useRef, useState} from 'react';
import {flushSync} from 'react-dom';

/** The wait before the shapes show (ms). */
export const BUSY_DELAY_MS = 200;
/** The least time the shapes stay once shown (ms). */
export const BUSY_MIN_MS = 400;

/** The clock the timer reads; the tests pass their own (no real sleep). */
export interface BusyClock {
  now(): number;
  set(run: () => void, ms: number): unknown;
  clear(handle: unknown): void;
}

const REAL_CLOCK: BusyClock = {
  now: () => (typeof performance !== 'undefined' ? performance.now() : Date.now()),
  set: (run, ms) => setTimeout(run, ms),
  clear: handle => clearTimeout(handle as ReturnType<typeof setTimeout>),
};

export interface BusyTimer {
  /** The load state now; `delay` and `min` in ms. */
  set(busy: boolean, delay?: number, min?: number): void;
  /** The screen changed: `onShow(false)` at once (also when already false), and a load still on its way waits
   *  its whole delay again. */
  screen(): void;
  /** Stops the pending timer (the surface left). */
  dispose(): void;
}

/** The state of useDelayedBusy without React: `onShow(true)` once `busy` held for `delay` ms, `onShow(false)` when it
 * ends, but not before the shapes were shown for `min` ms. A load that comes back while the shapes still show keeps
 * them; a load that ends before `delay` never shows them. */
export function busyTimer(onShow: (shown: boolean) => void, clock: BusyClock = REAL_CLOCK): BusyTimer {
  let shown = false;
  let since = 0;
  let pending: 'show' | 'hide' | null = null;
  let handle: unknown = null;
  let busyNow = false;
  let wait = BUSY_DELAY_MS;
  const stop = (): void => {
    if (pending !== null) {
      clock.clear(handle);
      pending = null;
      handle = null;
    }
  };
  const show = (value: boolean): void => {
    pending = null;
    handle = null;
    shown = value;
    since = clock.now();
    onShow(value);
  };
  const later = (kind: 'show' | 'hide', ms: number): void => {
    pending = kind;
    handle = clock.set(() => show(kind === 'show'), ms);
  };
  return {
    set(busy, delay = BUSY_DELAY_MS, min = BUSY_MIN_MS) {
      busyNow = busy;
      wait = delay;
      if (busy) {
        if (pending === 'hide') {
          stop();  // busy again inside the least time: the shapes stay
        }
        if (!shown && pending === null) {
          if (delay > 0) {
            later('show', delay);
          } else {
            show(true);
          }
        }
        return;
      }
      if (pending === 'show') {
        stop();  // done before the wait ended: never shown
      }
      if (shown && pending === null) {
        const left = min - (clock.now() - since);
        if (left > 0) {
          later('hide', left);
        } else {
          show(false);
        }
      }
    },
    screen() {
      if (busyNow && wait <= 0) {
        return;  // no wait to count again: the shapes stay
      }
      stop();
      // Shapes drawn before the change were not seen on this screen: they go at once, with no least time. Said also
      // when they are already gone here: a hide made at once in the hook's effect is drawn in a later task (React
      // gives an effect's update the default lane), and this call, in screenChanged's flushSync, draws it now.
      show(false);
      if (busyNow) {
        later('show', wait);
      }
    },
    dispose: stop,
  };
}

// The timers of the mounted hooks, for screenChanged.
const LIVE = new Set<BusyTimer>();

/** The screen changed: every timer drops its shapes, and each wait that still runs counts again from now. In
 * flushSync, so the page that just came on screen paints its first frame without the shapes drawn while it was
 * hidden: an update made here (an observer's callback, an event that is not a click) or in the hook's effect gets the
 * default lane, which React draws in a later task, after the browser may have painted. */
export function screenChanged(): void {
  if (LIVE.size === 0) {
    return;
  }
  flushSync(() => LIVE.forEach(timer => timer.screen()));
}

const HOST = '[data-ui-surface]';

/** True for an element that is or holds a surface host (ui/src/mount.ts): its `hidden` flip shows or hides surfaces.
 * (An attribute record's target is always an element.) */
function holdsSurface(node: Node): boolean {
  const el = node as Element;
  return el.matches(HOST) || el.querySelector(HOST) !== null;
}

let watching = false;

/** One watch for the whole document, started by the first hook that mounts. */
function watchScreen(): void {
  if (watching || typeof document === 'undefined') {
    return;
  }
  watching = true;
  document.addEventListener('visibilitychange', () => screenChanged());
  if (typeof MutationObserver === 'undefined') {
    return;
  }
  new MutationObserver(records => {
    if (records.some(record => holdsSurface(record.target))) {
      screenChanged();
    }
  }).observe(document, {attributes: true, attributeFilter: ['hidden'], subtree: true});
}

/** True only after `busy` held for `delay` ms on screen, then for `min` ms at least: draw the skeleton while it is
 * true. A screen change (a page or the window shown or hidden) drops the shapes and starts the wait again. */
export function useDelayedBusy(busy: boolean, delay: number = BUSY_DELAY_MS, min: number = BUSY_MIN_MS): boolean {
  const [shown, setShown] = useState(false);
  const timer = useRef<BusyTimer | null>(null);
  useEffect(() => {
    watchScreen();
    const made = busyTimer(setShown);
    timer.current = made;
    LIVE.add(made);
    return () => {
      LIVE.delete(made);
      made.dispose();
      timer.current = null;
    };
  }, []);
  useEffect(() => {
    timer.current?.set(busy, delay, min);
  }, [busy, delay, min]);
  return shown;
}
