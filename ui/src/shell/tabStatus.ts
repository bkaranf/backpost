// The tab bar's status chip (the "pill"), from Api.status(), and the Session header's clock (one module for the
// app's local clock times; the clock in the Windows form, format.ts clock). A node check runs it under a chosen
// time zone through the test loader (tests/test_session_closing.py, tests/test_status_chip_time.py).
import type {TabStatus} from './Shell';
import {clock} from '../format';
import {APP_NAME} from './words';

/** The app's one helper for an engine instant as the local clock (format.ts clock: "21:41" or "9:41 PM");
 * the Session header uses it. The engine sends ISO 8601 with its offset (UTC "2030-01-07T19:41:00+00:00" or an older
 * row's local offset); the page's own zone is the PC's zone (a real-window probe), so the Date's hours are the local
 * clock. Never cut the clock out of the text: that showed 19:41 for 21:41 local. An ISO time with no
 * offset is read as local. '' when it cannot be read. */
export function localClock(iso: unknown): string {
  return typeof iso === 'string' && iso ? clock(iso) : '';
}

/** The Session header's clock. The Matches span ("20:42 to 21:36", Api.session()["span"], formatted by the engine
 * on the PC's clock) when the run has matches; else the run's own start to its end through localClock ("now" while it
 * is open); '' with no readable start. */
export function sessionClock(d: {span?: unknown; started_at?: unknown; ended_at?: unknown} | null | undefined): string {
  if (d && typeof d.span === 'string' && d.span) return d.span;
  const start = localClock(d && d.started_at);
  return start ? `${start} to ${localClock(d && d.ended_at) || 'now'}` : '';
}

/** The status pill is the On/Off button. No close time anywhere on the pill. */
export const CHIP_ON = 'On';
export const CHIP_OFF = 'Off';
export const CHIP_SETUP_NEEDED = 'Setup needed';
export const NO_LIVE_STATS = 'No live stats';
export const CHIP_OVERLAY_STOPPED = 'On, overlay stopped';
export const WHY_ON = `On. Rocket League is running. Click to turn ${APP_NAME} off.`;
/** Rocket League closed is not Off; the switch stays On (engine half: app_engine.PILL_WHY_RL_CLOSED). */
export const WHY_RL_CLOSED = `On. Rocket League is closed. Click to turn ${APP_NAME} off.`;
export const WHY_USER_OFF = `Off. You turned ${APP_NAME} off. Click to turn it on.`;
export const WHY_OVERLAY_STOPPED = `On. The overlay stopped after a fault. Click to turn ${APP_NAME} off.`;
export const WHY_SETUP_NEEDED = 'Live match stats are off. Click to open Setup.';

export interface StatusInput {
  state?: unknown;
  rl_connected?: unknown;
  rl_running?: unknown;
  off?: unknown;
  pill?: unknown;
  reason?: unknown;
  fault?: unknown;
  why?: unknown;
  overlay_stopped?: unknown;
}

/** Derive the pill's dot tone, label and hover text from Api.status(). The chip reads Off only
 * for the user's Off (hollow dot); watching with Rocket League closed reads On with the green dot; Starting
 * / Stopping (and pill "starting" before the process is read) show busy; live stats down or any other fault shows the
 * yellow dot with its label. Live stats down hovers the engine's own `why`. An overlay that stopped after faults reads
 * "On, overlay stopped" with the yellow dot, and the band draws Restart beside the chip. */
export function tabStatus(s: StatusInput | null | undefined, label: string, statsProblem = false): TabStatus {
  if (s && s.off === true && s.state !== 'stopping') {
    return {ok: false, tone: 'user-off', why: WHY_USER_OFF, text: CHIP_OFF, small: ''};
  }
  if (s && (s.state === 'stopping' || s.state === 'starting')) {
    return {ok: false, tone: 'busy', why: '', text: label, small: ''};
  }
  if (s && s.reason === 'no_live_stats') {
    // the hover line is the engine's own sentence (Api.status()["why"])
    const why = typeof s.why === 'string' ? s.why : '';
    return {ok: false, tone: 'fault', why, text: label || NO_LIVE_STATS, small: ''};
  }
  if (s && s.state === 'watching') {
    if (s.pill === 'starting') {
      return {ok: false, tone: 'busy', why: '', text: label && label !== CHIP_ON ? label : STARTING, small: ''};
    }
    if (statsProblem) {
      return {ok: false, tone: 'off', why: WHY_SETUP_NEEDED, text: CHIP_SETUP_NEEDED, small: ''};
    }
    if (s.overlay_stopped === true) {
      return {ok: false, tone: 'fault', why: WHY_OVERLAY_STOPPED, text: CHIP_OVERLAY_STOPPED, small: '', restart: true};
    }
    if (s.reason === 'rl_closed' || s.pill === 'off') {
      return {ok: true, tone: 'on', why: WHY_RL_CLOSED, text: CHIP_ON, small: ''};
    }
    if (s.pill === 'on') {
      return {ok: true, tone: 'on', why: WHY_ON, text: CHIP_ON, small: ''};
    }
    if (s.rl_running === true) {
      return {ok: true, tone: 'on', why: WHY_ON, text: CHIP_ON, small: ''};
    }
    if (s.rl_running === false) {
      return {ok: true, tone: 'on', why: WHY_RL_CLOSED, text: CHIP_ON, small: ''};
    }
    // Rocket League's process not read yet: drawn like Starting, never On
    return {ok: false, tone: 'busy', why: '', text: STARTING, small: ''};
  }
  // Paused, stopped or a fault: the engine's fault flag picks the dot (no flag: the states app.py counts as faults)
  const isFault = s && typeof s.fault === 'boolean' ? s.fault : !(s && NOT_FAULT[String(s.state)]);
  if (isFault) return {ok: false, tone: 'fault', why: '', text: label, small: ''};
  const closed = !!s && (s.pill === 'off' || s.reason === 'rl_closed' || s.rl_running === false);
  return {ok: false, tone: closed ? 'off' : 'busy', why: '', text: label, small: ''};
}
const STARTING = 'Starting';
const NOT_FAULT: Record<string, 1> = {starting: 1, watching: 1, stopped: 1, paused: 1};

/** The chip's accessible name names the app subject first: "Backpost: On", "Backpost: Off", or
 * "Backpost: Setup needed" / "Backpost: On, Backpost stopped". */
export function chipName(on: boolean, text: string): string {
  const word = on ? CHIP_ON : CHIP_OFF;
  if (!text) return `Backpost: ${word}`;
  if (text === CHIP_SETUP_NEEDED) return `Backpost: ${CHIP_SETUP_NEEDED}`;
  if (text === CHIP_ON || text === CHIP_OFF || text === CHIP_OVERLAY_STOPPED) return `Backpost: ${text}`;
  return `Backpost: ${word}, ${text}`;
}
