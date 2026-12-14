// The motion helpers every surface uses.
// - enter(el, kind, onDone): plays the arrival of an element that is already in the DOM and shown. The content never
//   waits: it is there in the same frame as the change; only its arrival moves. Opacity and transform only, with the
//   Web Animations API. The handle's cancel() ends it at once (the element shows its final look), so nothing queues.
// - enterAll(els, kind, onDone): the same for the items of a list that changed; the first six arrive --dur-stagger
//   apart, the rest with the sixth.
// - swap(host, update, onDone): a page change as a View Transition: the page area
//   (#app > main) is a picture for the move; the old picture fades out in --dur-fast, the new one fades in with an
//   8 px rise in --dur-page. The band stays live (only the page area is named) and the overlay lets every click through
//   to the real page, so a second click starts the next change at once and ends on the last pick.
//   The browser runs the update only after it drew a frame (it takes the old picture first). A window that draws
//   no frame would keep the old page for good, so the page change never waits on a frame: a hidden page changes at
//   once, and a transition whose update has not run SWAP_WAIT_MS after the click is skipped (the update runs then).
// Durations and curves come from the tokens in ui/src/tokens.css, read on the element (or the host).
// Reduced motion (prefers-reduced-motion: reduce, the Windows "Animation effects" switch as WebView2 sees it): nothing
// plays; swap() runs the update at once; every onDone fires at once and every `finished` is already resolved.
// No imports, no React: a node check runs it with stubs (tests/test_motion.py).

/** page: a page that enters (tab change), 8 px rise, --dur-page. section: a part of a page, 4 px rise, --dur-fast.
 *  side-right: a pane that comes in from the right (a match opened from the list), 12 px, --dur-base. side-left: the
 *  same from the left. fade: opacity only, --dur-fast (back to a list). */
export type EnterKind = 'page' | 'section' | 'side-right' | 'side-left' | 'fade';

export interface MotionHandle {
  /** The running animation, or null when nothing plays (no element, no animate(), duration 0, reduced motion). */
  readonly animation: Animation | null;
  /** Resolves once, when the move ends, is cancelled or never started (then at once). Never rejects. */
  readonly finished: Promise<void>;
  /** End it now: the element shows its final look at once. Safe to call twice or after the end. */
  cancel(): void;
}

interface Spec {from: string; dur: string; fallback: number}
const SPEC: Record<EnterKind, Spec> = {
  page: {from: 'translateY(8px)', dur: '--dur-page', fallback: 200},
  section: {from: 'translateY(4px)', dur: '--dur-fast', fallback: 120},
  'side-right': {from: 'translateX(12px)', dur: '--dur-base', fallback: 180},
  'side-left': {from: 'translateX(-12px)', dur: '--dur-base', fallback: 180},
  fade: {from: '', dur: '--dur-fast', fallback: 120},
};
const EASE_OUT = 'cubic-bezier(.23,1,.32,1)';
const EASE_IN = 'cubic-bezier(.4,0,1,1)';
/** The first STAGGER_MAX items of a list arrive one --dur-stagger apart; the rest arrive with the last of them. */
export const STAGGER_MAX = 6;
const DONE: Promise<void> = Promise.resolve();

/** A handle for a move that did not play: onDone has fired, finished is resolved. */
function none(onDone?: () => void): MotionHandle {
  onDone?.();
  return {animation: null, finished: DONE, cancel() {}};
}

/** True when the user asked for less motion (Windows: Settings > Accessibility > Visual effects > Animation effects). */
export function reducedMotion(): boolean {
  const mm = (globalThis as {matchMedia?: (q: string) => {matches: boolean}}).matchMedia;
  return typeof mm === 'function' && mm('(prefers-reduced-motion: reduce)').matches;
}

/** A duration token on el in ms ("200ms", ".2s", "200"); fallback when it is missing or cannot be read. */
export function tokenMs(el: Element, name: string, fallback: number): number {
  const raw = readToken(el, name);
  const m = /^(-?[\d.]+)\s*(ms|s)?$/.exec(raw);
  if (!m) return fallback;
  const n = parseFloat(m[1]!) * (m[2] === 's' ? 1000 : 1);
  return Number.isFinite(n) && n >= 0 ? n : fallback;
}

function readToken(el: Element, name: string): string {
  const cs = (globalThis as {getComputedStyle?: (e: Element) => {getPropertyValue(n: string): string}}).getComputedStyle;
  try {
    return typeof cs === 'function' ? cs(el).getPropertyValue(name).trim() : '';
  } catch {
    return '';  // a detached element or a stub with no style: the fallback holds
  }
}

function play(el: Element, kind: EnterKind, delay: number, onDone?: () => void): MotionHandle {
  const spec = SPEC[kind];
  const ms = tokenMs(el, spec.dur, spec.fallback);
  if (ms <= 0) return none(onDone);
  const frames: Keyframe[] = spec.from
    ? [{opacity: 0, transform: spec.from}, {opacity: 1, transform: 'none'}]
    : [{opacity: 0}, {opacity: 1}];
  const easing = readToken(el, '--ease-out') || EASE_OUT;
  // fill backwards: a staggered item waits invisible, not drawn and then hidden
  let animation: Animation | null = el.animate(frames, {duration: ms, delay, easing, fill: delay > 0 ? 'backwards' : 'none'});
  let fired = false;
  let settle: () => void = () => {};
  const finished = new Promise<void>(resolve => { settle = resolve; });
  const end = (): void => {
    if (fired) return;
    fired = true;
    animation = null;
    settle();
    onDone?.();
  };
  const ended = (animation as {finished?: Promise<unknown>}).finished;
  if (ended && typeof ended.then === 'function') ended.then(end, end);
  return {
    get animation() { return animation; },
    finished,
    cancel() {
      if (!animation) return;
      animation.cancel();  // the finished promise rejects: end() runs from there too, once
      end();
    },
  };
}

/** Play the arrival of el. The caller keeps the handle and cancels it before the next enter on the same place. */
export function enter(el: Element | null | undefined, kind: EnterKind, onDone?: () => void): MotionHandle {
  if (!el || typeof (el as Element & {animate?: unknown}).animate !== 'function' || reducedMotion()) return none(onDone);
  return play(el, kind, 0, onDone);
}

/** The arrival of a list's items (a list that changed): one handle for all; onDone fires when the last one ends. */
export function enterAll(els: ArrayLike<Element>, kind: EnterKind, onDone?: () => void): MotionHandle {
  const items = Array.from(els).filter(el => typeof (el as Element & {animate?: unknown}).animate === 'function');
  if (!items.length || reducedMotion()) return none(onDone);
  const step = tokenMs(items[0]!, '--dur-stagger', 30);
  const handles = items.map((el, i) => play(el, kind, Math.min(i, STAGGER_MAX - 1) * step));
  const finished = Promise.all(handles.map(h => h.finished)).then(() => { onDone?.(); });
  return {
    get animation() { return handles.find(h => h.animation)?.animation ?? null; },
    finished,
    cancel() { for (const h of handles) h.cancel(); },
  };
}

// ---- swap: the page change as a View Transition

/** What swap() needs of the document's View Transitions API (Chromium 111; WebView2 is past it). */
interface ViewTransitionLike {
  ready: Promise<unknown>;
  finished: Promise<unknown>;
  skipTransition(): void;
}
type StartViewTransition = (update: () => void) => ViewTransitionLike;

export interface SwapHandle {
  /** True when a View Transition runs; false when the update ran at once (reduced motion, no API, no host, a hidden
   *  page). */
  readonly moving: boolean;
  /** Resolves once, when the move ends or is skipped (at once when nothing moves). Never rejects. */
  readonly finished: Promise<void>;
  /** Skip to the end: the real page shows at once. */
  cancel(): void;
}

/** The name of the page area in the transition; only that area and nothing else is a picture. */
export const SWAP_NAME = 'backpost-page';
/** The longest time a click's page change waits for the browser's first frame of the transition. A shown window
 *  draws that frame in one to two frames (16 to 34 ms); past this bound the transition is skipped and the page changes
 *  with no motion. Without it, a window with no frames (minimized or hidden in a way the page cannot see, headless
 *  Edge on virtual time) keeps the old page until some later frame, or for good. */
export const SWAP_WAIT_MS = 250;
// While a swap runs (and only then; nothing here styles the document at rest, tools/ui_mount.mjs): the page area is
// the one named part, the root is not a picture (the band stays live), the overlay takes no clicks (they reach the real
// tabs and pages), and the browser's own cross-fade is off (the motion below plays instead). The browser adds the two
// pictures with plus-lighter (made for two opacities that sum to 1); the old one here leaves faster than the new one
// comes, so their sum passes 1 and a card on both pages would flash lighter: normal blending puts the new one on top.
const SWAP_CSS = `:root{view-transition-name:none}
[data-ui-surface="shell"]>main{view-transition-name:${SWAP_NAME}}
::view-transition{pointer-events:none}
::view-transition-group(${SWAP_NAME}),::view-transition-old(${SWAP_NAME}),::view-transition-new(${SWAP_NAME}){animation:none}
::view-transition-old(${SWAP_NAME}),::view-transition-new(${SWAP_NAME}){mix-blend-mode:normal}`;
let sheet: CSSStyleSheet | null = null;
let running = 0;

function adopt(on: boolean): void {
  const doc = document as Document & {adoptedStyleSheets?: CSSStyleSheet[]};
  if (!doc.adoptedStyleSheets) return;
  if (on) {
    if (!sheet) {
      sheet = new CSSStyleSheet();
      sheet.replaceSync(SWAP_CSS);
    }
    if (!doc.adoptedStyleSheets.includes(sheet)) doc.adoptedStyleSheets = [...doc.adoptedStyleSheets, sheet];
  } else if (sheet) {
    doc.adoptedStyleSheets = doc.adoptedStyleSheets.filter(s => s !== sheet);
  }
}

/** Change the page with a View Transition. update() must draw the new page synchronously (React: flushSync). The
 *  durations are read on host (the shell's surface host). A swap during a swap skips the first to its end (the
 *  browser's rule) and runs both updates in order: the last pick wins. */
export function swap(host: Element | null | undefined, update: () => void, onDone?: () => void): SwapHandle {
  const doc = (globalThis as {document?: {startViewTransition?: unknown; visibilityState?: string}}).document;
  const start = doc?.startViewTransition;
  const adoptable = typeof CSSStyleSheet === 'function' && 'replaceSync' in CSSStyleSheet.prototype;
  // a hidden page draws no frame (the browser skips the transition too): the change runs at once
  if (!host || typeof start !== 'function' || !adoptable || reducedMotion() || doc?.visibilityState === 'hidden') {
    update();
    onDone?.();
    return {moving: false, finished: DONE, cancel() {}};
  }
  const out = tokenMs(host, '--dur-fast', 120);
  const inn = tokenMs(host, '--dur-page', 200);
  const easeOut = readToken(host, '--ease-out') || EASE_OUT;
  const easeIn = readToken(host, '--ease-in') || EASE_IN;
  running++;
  adopt(true);
  // The update waits on the browser's next frame; a window with no frame skips to it after SWAP_WAIT_MS
  let called = false;
  let wait: ReturnType<typeof setTimeout> | undefined;
  const vt = (start as StartViewTransition).call(document, () => {
    called = true;
    clearTimeout(wait);
    update();
  });
  wait = setTimeout(() => { if (!called) vt.skipTransition(); }, SWAP_WAIT_MS);
  const played: Animation[] = [];
  vt.ready.then(() => {
    const root = document.documentElement;
    played.push(root.animate([{opacity: 1}, {opacity: 0}],
      {duration: out, easing: easeIn, fill: 'forwards', pseudoElement: `::view-transition-old(${SWAP_NAME})`}));
    played.push(root.animate([{opacity: 0, transform: 'translateY(8px)'}, {opacity: 1, transform: 'none'}],
      {duration: inn, easing: easeOut, fill: 'both', pseudoElement: `::view-transition-new(${SWAP_NAME})`}));
  }, () => {});  // skipped before it drew: the update still ran (the browser's rule)
  const finished = vt.finished.then(() => {}, () => {}).then(() => {
    clearTimeout(wait);
    // the pictures are gone: drop the filled animations, so none is kept on the document after the move
    for (const a of played) a.cancel();
    running--;
    if (running <= 0) {
      running = 0;
      adopt(false);
    }
    onDone?.();
  });
  return {moving: true, finished, cancel() { vt.skipTransition(); }};
}
