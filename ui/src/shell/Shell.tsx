// The app window's shell: the top band (one 48 px row from 980 px; two rows under 980 px: 48 px for the mark, status
// chip, Restart, Settings gear and window controls, 36 px for the tabs; logo only under 500 px), the message bars and
// the page frames with every surface's host (<Slot>, ui/src/mount.ts).
// controller.ts hands it one props object (the surface "shell"); every string from data is React text. The shell is a
// surface host itself: app-entry.tsx puts data-ui-surface="shell" and the Neutral theme on #app, so the band and the
// frames take the Astryx Neutral dark tokens, and its look is its own sheet, shell.css. The kept ids and classes
// (.tbar, .tabbar, .seg, .st#tab-status, .ib, .mbars, #page-<name>, #m-list, #pane) are what the checks and the window
// host read (app.py: the bar drags through app-region; the three window controls sit at the right edge).
// Motion at medium strength: a tab or gear click changes
// the page in a View Transition (motion.ts swap): the old page area fades out in --dur-fast while the new one fades in
// with an 8 px rise in --dur-page; the band stays live, so the one line (.ind) under the tabs slides to the selected tab
// (--dur-line) and a second click goes through at once and ends on the last pick. A page the controller opens (a match
// from Home, Setup from a bar) has no old picture to take: it fades in with the same rise (motion.ts enter). A match
// opened from the Matches list comes in 12 px from the right (--dur-base), the list comes back with a fade (--dur-fast).
// The next change cancels each one. A change from the keyboard (the arrow keys on the tabs, Enter or Space on a tab, the
// gear or a page's control) does not move (UX principle 5). The content is in the DOM in the commit of the change (a
// View Transition commits it in the next frame, after the browser took the old picture): only its arrival moves.
// Reduced motion: no motion, the change is at once.
import {useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type MutableRefObject, type ReactElement} from 'react';
import {flushSync} from 'react-dom';
import {useDelayedBusy} from '../loading';
import {Slot} from '../mount';
import {SurfaceBoundary} from '../SurfaceBoundary';
import {FaultCard} from '../FaultCard';
import {PANE_OWED, focusFirst} from '../focusKeep';
import {enter, swap, type MotionHandle, type SwapHandle} from '../motion';
import {useTabLine} from '../parts/tabLine';
import {LiveDetail, type LiveCard, type LiveText} from '../surfaces/HomeLatest';
import type {SetupVerdict} from './setupVerdict';
import {APP_NAME} from './words';
import './shell.css';

export type {LiveCard, LiveText} from '../surfaces/HomeLatest';
export type PageName = 'home' | 'session' | 'progress' | 'matches' | 'journal' | 'setup' | 'settings';
export type PillTone = 'on' | 'off' | 'user-off' | 'busy' | 'fault';

/** One message bar: icon, title, body, action. Plain words only; the engine's raw line stays in the
 *  engine log and the diagnostics zip, so the bar has no Details control. */
export interface Bar {
  kind: 'error' | 'info';
  title: string;
  text: string;
  action?: string;
  run?: () => void;
  progress?: boolean;
}

/** The band's status chip. It is the On/Off button. */
export interface TabStatus {
  ok: boolean;
  tone: PillTone;
  why: string;
  text: string;
  small: string;
  /** The switch: true while On (the button is pressed), false after the user's Off. Absent: On. */
  on?: boolean;
  /** The accessible name: the switch first ("On: Backpost stopped"; tabStatus.chipName). Absent: the chip's words. */
  name?: string;
  /** The engine changes state (Starting, Stopping) or a click is not answered yet: a click does nothing, and a busy
   *  time that lasts gives the button the disabled look (useDelayedBusy, ui/src/loading.ts). */
  busy?: boolean;
  /** The overlay or engine stopped: Restart stands beside the chip. */
  restart?: boolean;
  /** Which target the Restart button beside the chip restarts ('overlay' default, or 'engine' on silence). */
  restartKind?: 'overlay' | 'engine';
  /** Restart was clicked and the engine has not said it recovered: a click does nothing. */
  restarting?: boolean;
}

export interface ShellProps {
  page: PageName;
  /** Matches: a match is open (the rail and the match), else the table. */
  split: boolean;
  status: TabStatus | null;
  /** The Setup tab's dot: amber while setup waits on the player, red for a fault, none else. */
  setup?: SetupVerdict;
  /** True when the Journal tab shows the yellow dot (engine dot flag and reminders on). */
  journalDot?: boolean;
  /** False while the Journal is off (Settings' Journal switch): no Journal tab and no dot. */
  journal: boolean;
  maximized: boolean;
  bars: Bar[];
  /** Counter: each step scrolls the match pane to the top. */
  paneTop: number;
  /** Counter: each step scrolls the list of Matches to the top. */
  listTop: number;
  /** A live-only last game's details under Home's card; null when closed or not live. */
  live: LiveCard | null;
  text: LiveText;
  onGo(page: PageName): void;
  onGear(): void;
  onWindow(what: 'minimize' | 'maximize' | 'close'): void;
  /** A click (or Enter, Space) on the status chip: On to Off or Off to On. */
  onSwitch(): void;
  /** A click on Restart beside "On, overlay stopped". */
  onRestartOverlay(): void;
  /** A click on Restart beside "Not answering" (restarts the engine). */
  onRestartEngine(): void;
}

/** The six tabs, in order. Every page but Settings is a tab, so the lit tab is always the page shown. */
export const TABS: [PageName, string][] = [
  ['home', 'Home'], ['session', 'Session'], ['matches', 'Matches'],
  ['progress', 'Progress'], ['journal', 'Journal'], ['setup', 'Setup'],
];
/** The tabs shown: the six, or the five without Journal while the Journal is off (only an explicit false). */
export function tabsOf(journal: boolean | undefined): [PageName, string][] {
  return journal !== false ? TABS : TABS.filter(([name]) => name !== 'journal');
}
/** The tab a page lights: its own; Settings (the gear) lights none. */
export const TAB_OF: Partial<Record<PageName, PageName>> = {
  home: 'home', session: 'session', matches: 'matches', progress: 'progress', journal: 'journal', setup: 'setup',
};
const DOT_WORDS: Record<'fault' | 'needs', string> = {fault: 'has a problem', needs: 'needs you'};

// ---- glyphs: the mark, the gear, the Lucide bar icons

function Mark(): ReactElement {
  return (
    <svg viewBox="0 0 256 256" aria-hidden="true" focusable="false">
      <path
        className="mk"
        fill="currentColor"
        fillRule="evenodd"
        d="M64 40h34v128H64zM64 182h34v34H64zM112 40h30c29 0 46 15 46 43 0 18-8 31-22 39 17 8 28 23 28 45 0 30-19 49-50 49h-32v-33h26c15 0 22-7 22-21s-7-21-22-21h-26v-31h24c13 0 20-6 20-19s-7-18-20-18h-24z"
      />
    </svg>
  );
}
function Gear(): ReactElement {
  return (
    <svg className="ico" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <path fillRule="evenodd" d="M6.8 1h2.4l.4 1.9 1.2.5 1.6-1.1 1.7 1.7-1.1 1.6.5 1.2 1.9.4v2.4l-1.9.4-.5 1.2 1.1 1.6-1.7 1.7-1.6-1.1-1.2.5-.4 1.9H6.8l-.4-1.9-1.2-.5-1.6 1.1-1.7-1.7 1.1-1.6-.5-1.2L1 9.2V6.8l1.9-.4.5-1.2-1.1-1.6 1.7-1.7 1.6 1.1 1.2-.5zM8 5.5a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z" />
    </svg>
  );
}
// Lucide (ISC), on the 24 px grid
const LUCIDE: Record<string, ReactElement> = {
  'circle-x': <><circle cx="12" cy="12" r="10" /><path d="m15 9-6 6" /><path d="m9 9 6 6" /></>,
  info: <><circle cx="12" cy="12" r="10" /><path d="M12 16v-4" /><path d="M12 8h.01" /></>,
  'loader-circle': <path d="M21 12a9 9 0 1 1-6.219-8.56" />,
};
function Lucide({name, size, spin}: {name: string; size: number; spin?: boolean}): ReactElement {
  return (
    <svg className={spin ? 'ic spin' : 'ic'} width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {LUCIDE[name]}
    </svg>
  );
}

// ---- the band: drawn on the native frame; it drags the window, its controls do not

function WindowControls({maximized, onWindow}: {maximized: boolean; onWindow: ShellProps['onWindow']}): ReactElement {
  return (
    <div className="ctl">
      <button type="button" id="win-min" aria-label="Minimize" onClick={() => onWindow('minimize')}>
        <svg viewBox="0 0 12 12" aria-hidden="true"><line x1="2" y1="6" x2="10" y2="6" /></svg>
      </button>
      <button type="button" id="win-max" aria-label={maximized ? 'Restore' : 'Maximize'} onClick={() => onWindow('maximize')}>
        <svg viewBox="0 0 12 12" aria-hidden="true">
          <rect className="g-max" x="2.5" y="2.5" width="7" height="7" />
          <path className="g-res" d="M2.5 4.5h5v5h-5zM4.5 4.5v-2h5v5h-2" />
        </svg>
      </button>
      <button type="button" id="win-close" aria-label="Close" onClick={() => onWindow('close')}>
        <svg viewBox="0 0 12 12" aria-hidden="true"><line x1="2.5" y1="2.5" x2="9.5" y2="9.5" /><line x1="9.5" y1="2.5" x2="2.5" y2="9.5" /></svg>
      </button>
    </div>
  );
}

/** A page change within this time of a key press (an arrow on the tabs, Enter or Space on a control) came from the
 *  keyboard: it does not move (UX principle 5). A pointer press clears the mark. */
const KEY_MS = 500;
const now = (): number => (typeof performance !== 'undefined' ? performance.now() : Date.now());
/** Enter or Space on a control is a click from the keyboard: mark the time, so the change it makes does not move. */
function markKey(keyAt: MutableRefObject<number>, key: string): void {
  if (key === 'Enter' || key === ' ') keyAt.current = now();
}

interface TabsMotion {
  keyAt: MutableRefObject<number>;
  /** A page change by a click: the View Transition (the arrow keys call onGo itself, with no motion). */
  clickGo(page: PageName): void;
}

function Tabs({page, setup, journalDot, journal, onGo, keyAt, clickGo}:
  Pick<ShellProps, 'page' | 'setup' | 'journalDot' | 'journal' | 'onGo'> & TabsMotion): ReactElement {
  const tabs = tabsOf(journal);
  const selected = TAB_OF[page] ?? null;
  // the roving tab stop stays on the last selected tab while Settings is open
  const [roving, setRoving] = useState<PageName>('home');
  useEffect(() => { if (selected) setRoving(selected); }, [selected]);
  const row = useRef<HTMLDivElement | null>(null);
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const line = useRef<HTMLSpanElement | null>(null);
  const slide = useRef(false);
  const placed = useRef(false);
  const prevSelected = useRef<PageName | null>(selected);
  const tabOf = (name: PageName | null): HTMLButtonElement | null =>
    name ? refs.current[tabs.findIndex(t => t[0] === name)] ?? null : null;
  // the one tab line (parts/tabLine.ts): slides to the selected tab's word (.tw) on a click; jumps on the first
  // draw, a return from Settings, a keyboard move, a Setup dot change, a resize or font load
  useLayoutEffect(() => {
    const moved = placed.current && prevSelected.current !== selected;
    prevSelected.current = selected;
    placed.current = true;
    slide.current = moved && now() - keyAt.current > KEY_MS;
  }, [selected, keyAt]);
  useTabLine({
    rowRef: row,
    lineRef: line,
    activeKey: selected,
    slideRef: slide,
    axis: 'x',
    tabSelector: '[role="tab"]',
    labelSelector: '.tw',
    getActiveTab: () => tabOf(selected),
  });
  // The focus follows the selection. A page change the tabs did not make (the tray, a toast) leaves the focus
  // where it was: the window puts it on the first tab stop when it hides to the tray, so the old tab
  // kept its ring while another tab was lit. A focus on a tab moves to the selected tab (the one tab stop of the list).
  useLayoutEffect(() => {
    const tab = tabOf(selected);
    const at = document.activeElement;
    if (tab && at !== tab && refs.current.includes(at as HTMLButtonElement)) tab.focus({preventScroll: true});
  }, [selected]);
  // arrow keys (and Home / End) move between the tabs and open the one they land on
  const keys = (event: KeyboardEvent<HTMLDivElement>): void => {
    const i = refs.current.indexOf(document.activeElement as HTMLButtonElement);
    if (i < 0) return;
    const last = tabs.length - 1;
    const next = ({ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: last} as Record<string, number>)[event.key];
    if (next == null) return;
    event.preventDefault();
    const j = (next + tabs.length) % tabs.length;
    keyAt.current = now();
    onGo(tabs[j]![0]);
    refs.current[j]?.focus();
  };
  refs.current.length = tabs.length;
  const rove = tabs.some(([name]) => name === roving) ? roving : 'home';  // the Journal tab gone while it held the stop
  return (
    <div className="seg" role="tablist" aria-label="App pages" onKeyDown={keys} ref={row}>
      {tabs.map(([name, label], i) => (
        <button key={name} ref={el => { refs.current[i] = el; }} type="button" role="tab" data-page={name} id={`tab-${name}`}
          aria-controls={`page-${name}`} aria-selected={selected === name} tabIndex={(selected ?? rove) === name ? 0 : -1}
          onClick={() => clickGo(name)}>
          <span className="tw">{label}</span>
          {name === 'journal' && journalDot ? (
            <>
              <span className="tab-dot" data-tone="needs" aria-hidden="true" />
              <span className="sr">Entry not complete</span>
            </>
          ) : null}
          {name === 'setup' && setup ? (
            <>
              <span className="tab-dot" data-tone={setup} aria-hidden="true" />
              <span className="sr">{DOT_WORDS[setup]}</span>
            </>
          ) : null}
        </button>
      ))}
      <span className="ind" aria-hidden="true" data-on="false" ref={line} />
    </div>
  );
}

/** The status pill is the On/Off button. Its words say the state
 *  (On, Off, Starting, Stopping, No live stats, or an engine fault); aria-pressed is the switch (On is pressed) and
 *  the accessible name says it first ("On: Backpost stopped"). Hover text comes from status.why (none while busy).
 *  The dot takes data-tone (on, off, user-off, busy, fault). */
function StatusSwitch({status, onSwitch}: {status: TabStatus | null; onSwitch(): void}): ReactElement {
  const on = status?.on !== false;
  const busy = !!status?.busy;
  const dim = useDelayedBusy(busy);
  const isSetupNeeded = status?.text === 'Setup needed';
  const liveText = status?.name || status?.text || '';
  return (
    <>
      <button type="button" className="st backpost-plain" id="tab-status"
        aria-pressed={isSetupNeeded ? undefined : on} data-lit={isSetupNeeded && on ? 'true' : undefined}
        aria-label={status?.name || undefined}
        aria-disabled={dim || undefined} title={dim || !status?.why ? undefined : status.why}
        data-ok={status ? String(status.ok) : undefined} data-tone={status?.tone} hidden={!status?.text}
        onClick={() => { if (!busy && !dim) onSwitch(); }}>
        <span className="st-dot" data-tone={status?.tone} aria-hidden="true" />
        <span className="st-text">{status?.text ?? ''}</span>
        {status?.small ? <small>{status.small}</small> : null}
      </button>
      <span className="sr" role="status" aria-live="polite">{liveText}</span>
    </>
  );
}

/** Starts the overlay or engine again depending on status.restartKind. */
function OverlayRestart({busy, kind, onRestart}: {busy: boolean; kind: 'overlay' | 'engine'; onRestart(): void}): ReactElement {
  const dim = useDelayedBusy(busy);
  return (
    <button type="button" className="st-restart" id="overlay-restart"
      aria-label={kind === 'engine' ? `Restart ${APP_NAME}` : 'Restart the overlay'}
      aria-disabled={dim || undefined} onClick={() => { if (!busy) onRestart(); }}>
      Restart
    </button>
  );
}

type BandProps = Pick<ShellProps, 'page' | 'status' | 'setup' | 'journalDot' | 'journal' | 'maximized' | 'onGo' | 'onWindow'
  | 'onSwitch' | 'onRestartOverlay' | 'onRestartEngine'> & TabsMotion & {onGear(): void};
function Band(props: BandProps): ReactElement {
  const {page, status, keyAt} = props;
  const restartKind = status?.restartKind === 'engine' ? 'engine' : 'overlay';
  return (
    <header className="tbar tabbar" onKeyDownCapture={e => markKey(keyAt, e.key)}
      onPointerDownCapture={() => { keyAt.current = -Infinity; }}>
      <span className="wm"><Mark />{APP_NAME}</span>
      <Tabs page={page} setup={props.setup} journalDot={props.journalDot} journal={props.journal} onGo={props.onGo}
        keyAt={props.keyAt}
        clickGo={props.clickGo} />
      <StatusSwitch status={status} onSwitch={props.onSwitch} />
      {status?.restart ? (
        <OverlayRestart busy={!!status.restarting} kind={restartKind}
          onRestart={restartKind === 'engine' ? props.onRestartEngine : props.onRestartOverlay} />
      ) : null}
      <button type="button" className="ib" data-page="settings" aria-controls="page-settings" aria-label="Settings"
        aria-current={page === 'settings' ? 'page' : undefined} title="Settings" onClick={props.onGear}>
        <Gear />
      </button>
      <WindowControls maximized={props.maximized} onWindow={props.onWindow} />
    </header>
  );
}

// ---- message bars

const BAR_ICON: Record<Bar['kind'], string> = {error: 'circle-x', info: 'info'};

function Bars({where, page, bars}: {where: PageName; page: PageName; bars: Bar[]}): ReactElement {
  const list = where === page ? bars : [];
  return (
    <div className="mbars" data-bars={where}>
      {list.map(b => (
        <div className={`mbar ${b.kind}`} role={b.kind === 'error' ? 'alert' : 'status'} key={`${b.kind}-${b.title}`}>
          {b.progress ? <Lucide name="loader-circle" size={18} spin /> : <Lucide name={BAR_ICON[b.kind]} size={18} />}
          <div className="txt">
            {/* A space after the title, so the bar's text (and its alert) reads "title text", not "titletext" */}
            <b>{b.title}</b>{' '}
            {b.text ? <span>{b.text}</span> : null}
          </div>
          {b.action ? <button type="button" onClick={b.run}>{b.action}</button> : null}
        </div>
      ))}
    </div>
  );
}

// ---- the shell

export function Shell(props: ShellProps): ReactElement {
  const {page, split, bars} = props;
  const pane = useRef<HTMLElement | null>(null);
  useEffect(() => { if (pane.current) pane.current.scrollTop = 0; }, [props.paneTop]);
  const barProps = {page, bars};
  // The arrival of the page or the Matches pane that just opened; the next change cancels it first
  const keyAt = useRef(-Infinity);
  const list = useRef<HTMLDivElement | null>(null);
  useEffect(() => { if (list.current) list.current.scrollTop = 0; }, [props.listTop]);
  const motion = useRef<MotionHandle | null>(null);
  const was = useRef({page, split});
  // a click: the page changes inside a View Transition, which plays the page's own motion (no enter() on top)
  const swapping = useRef(false);
  const swapped = useRef<SwapHandle | null>(null);
  const latest = useRef(props);
  latest.current = props;
  // the last pick wins: a click's change runs in the frame after the click (the browser takes the old picture first);
  // a change made at once in that gap (the keyboard, a click on the page shown) drops the changes still waiting.
  // picks: the clicks that change the page in a View Transition; ran: the last of them whose change ran or was dropped.
  const picks = useRef(0);
  const ran = useRef(0);
  const clickSwap = (change: (p: ShellProps) => void): void => {
    const mine = ++picks.current;
    swapped.current = swap(document.querySelector('[data-ui-surface="shell"]'), () => {
      if (mine <= ran.current) return;
      ran.current = mine;
      swapping.current = true;
      try {
        flushSync(() => change(latest.current));
      } finally {
        swapping.current = false;
      }
    });
  };
  const goNow = (change: () => void): void => {
    if (ran.current < picks.current) {
      ran.current = picks.current;
      swapped.current?.cancel();
    }
    change();
  };
  const keyed = (): boolean => now() - keyAt.current <= KEY_MS;
  // the tab of the page shown: no page change (Matches with a match open goes back to its list: a section change);
  // Enter or Space on a tab or the gear: the page changes at once, with no motion (UX principle 5)
  const clickGo = (name: PageName): void => (latest.current.page === name || keyed() ? goNow(() => props.onGo(name)) : clickSwap(p => p.onGo(name)));
  const clickGear = (): void => (keyed() ? goNow(() => props.onGear()) : clickSwap(p => p.onGear()));
  useLayoutEffect(() => {
    const before = was.current;
    was.current = {page, split};
    if (before.page === page && before.split === split) return;
    motion.current?.cancel();
    motion.current = null;
    if (before.page !== page) {
      // Keep keyboard focus out of a newly hidden page (runs BEFORE the keyed() early return, and picks only a drawn
      // element via focusFirst so a heading inside a hidden Matches table is skipped).
      const active = document.activeElement as HTMLElement | null;
      const oldSec = document.getElementById(`page-${before.page}`);
      if (active && oldSec && oldSec.contains(active) && page === 'matches' && split) {
        // A match that loads has no heading yet: the match pane puts the focus on it (MatchView.tsx). On the tab, Left
        // and Right would change the page and not the match.
        if (!focusFirst(document, ['#m-result'])) { active.blur(); PANE_OWED.on = PANE_OWED.opened = true; }
      } else if (active && oldSec && oldSec.contains(active)) {
        const candidates = [
          `#page-${page} h1`,
          `#page-${page} h2`,
          `#tab-${page}`,
          `.tbar button[data-page="${page}"]`,
        ];
        for (const sel of candidates.slice(0, 2)) {
          const el = document.querySelector(sel) as HTMLElement | null;
          if (el && el.getClientRects().length > 0 && el.tabIndex < 0 && !el.hasAttribute('tabindex')) {
            el.setAttribute('tabindex', '-1');
          }
        }
        focusFirst(document, candidates);
      }
    }
    if (keyed()) return;  // a keyboard move: no motion
    if (before.page !== page) {
      if (!swapping.current) motion.current = enter(document.getElementById(`page-${page}`), 'page');
    } else if (page === 'matches') motion.current = split ? enter(pane.current, 'side-right') : enter(list.current, 'fade');
  }, [page, split]);
  useEffect(() => () => { motion.current?.cancel(); swapped.current?.cancel(); }, []);
  return (
    <>
      <Band page={page} status={props.status} setup={props.setup} journalDot={props.journalDot}
        journal={props.journal} maximized={props.maximized} onGo={props.onGo} onGear={clickGear} onWindow={props.onWindow}
        onSwitch={props.onSwitch} onRestartOverlay={props.onRestartOverlay} onRestartEngine={props.onRestartEngine}
        keyAt={keyAt} clickGo={clickGo} />
      {/* Enter or Space on a page's control (a bar's action, a match row) that changes the page: no motion either */}
      <main onKeyDownCapture={e => markKey(keyAt, e.key)} onPointerDownCapture={() => { keyAt.current = -Infinity; }}>
        <section id="page-home" className="page" role="tabpanel" aria-labelledby="tab-home" hidden={page !== 'home'}>
          <Bars where="home" {...barProps} />
          <div className="card" id="latest-card">
            <Slot id="match-card" />
            {props.live ? (
              <SurfaceBoundary id="home-live" quiet={false} fallback={FaultCard} resetKey={props.live}>
                <LiveDetail c={props.live} text={props.text} />
              </SurfaceBoundary>
            ) : null}
          </div>
          {/* The rail is as tall as Latest match: the status card (only when something needs the player), then Recent
              matches as one list of eight rows (no results strip). Last session comes after it, under both columns: in
              the rail its height, which grows with each mode played, stretched the Latest match card over an empty part */}
          <aside className="home-rail">
            <Slot id="home-setup" />
            <Slot id="home-recent" />
          </aside>
          <Slot id="home-session" />
        </section>
        <section id="page-session" className="page" role="tabpanel" aria-labelledby="tab-session" hidden={page !== 'session'}>
          <Bars where="session" {...barProps} />
          <Slot id="session" />
        </section>
        <section id="page-progress" className="page" role="tabpanel" aria-labelledby="tab-progress" hidden={page !== 'progress'}>
          <Bars where="progress" {...barProps} />
          <Slot id="progress" />
        </section>
        <section id="page-journal" className="page" role="tabpanel" aria-labelledby="tab-journal"
          hidden={page !== 'journal'}>
          <Bars where="journal" {...barProps} />
          <Slot id="journal" />
        </section>
        <section id="page-matches" className="page" role="tabpanel" aria-labelledby="tab-matches" hidden={page !== 'matches'}>
          <Bars where="matches" {...barProps} />
          <div id="m-list" className="m-list" hidden={split} ref={list}><Slot id="matches-list" /></div>
          <div id="m-split" className="m-split" hidden={!split}>
            <aside className="rail" aria-label="Matches"><Slot id="matches-rail" /></aside>
            <section id="pane" className="pane" ref={pane}><Slot id="match-view" /></section>
          </div>
        </section>
        <section id="page-setup" className="page" role="tabpanel" aria-labelledby="tab-setup" hidden={page !== 'setup'}>
          <Bars where="setup" {...barProps} />
          <Slot id="setup" />
        </section>
        <section id="page-settings" className="page" aria-label="Settings" hidden={page !== 'settings'}>
          <Bars where="settings" {...barProps} />
          <Slot id="settings" />
        </section>
      </main>
    </>
  );
}
