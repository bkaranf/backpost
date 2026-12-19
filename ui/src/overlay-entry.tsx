// The overlay's bundle: the surfaces of the three overlay windows register here: the pill, the sheet
// and the lobby, whose window keeps its own small host contract (lobby-host.ts). Built by scripts/build.mjs into backpost/static/ui/overlay.js and overlay.css.
// backpost/static/debrief/debrief.html loads both in every overlay window; each window draws the one surface its
// hash names, and overlay-host.ts keeps the host contract (window.backpost, the paint flag). The app window's bundle
// (app-entry.tsx) is a separate build.
// The shared stylesheets are base.css (base-entry.ts), which debrief.html loads before overlay.css.
import {install, register} from './mount';
import {Pill} from './surfaces/Pill';
import {Sheet} from './surfaces/Sheet';
import {Lobby} from './surfaces/Lobby';
import {startOverlay} from './overlay-host';
import {startLobby} from './lobby-host';
import {tokenMs} from './motion';

declare global {
  interface Window {
    __arrival?: () => number[] | null;
  }
}

// The fitted window clips a CSS rise and has a black backing. Give the native host one
// alpha per millisecond instead, so it can move the whole window without per-frame JS.
function arrival(): number[] | null {
  const surface = document.body.dataset.surface;
  const host = document.querySelector(`[data-ui-surface="${surface}"]`);
  if (!host || (surface === 'lobby' && !host.querySelector('.lb'))) return null;
  const style = getComputedStyle(host);
  const duration = Math.round(tokenMs(host, '--dur-base', 0));
  if (!duration || style.getPropertyValue('--move').trim() !== '1') return null;
  const easing = style.getPropertyValue('--ease-out').trim();
  const effect = new KeyframeEffect(null, [], {duration, easing, fill: 'both'});
  const sample = new Animation(effect, null);
  return Array.from({length: duration + 1}, (_, ms) => {
    sample.currentTime = ms;
    // Full alpha starts the pill timer. Do not round up to it before the final frame.
    return ms === duration ? 255 : Math.min(254, Math.round(255 * (effect.getComputedTiming().progress ?? 0)));
  });
}

// Quiet: on a fault the surface draws nothing, so the window never paints and the host hides it
register('pill', Pill, {quiet: true});
register('sheet', Sheet, {quiet: true});
register('lobby', Lobby, {quiet: true});

function boot(): void {
  install();
  window.__arrival = arrival;
  if (new URLSearchParams(location.hash.slice(1)).get('surface') === 'lobby') startLobby();
  else startOverlay();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, {once: true});
} else {
  boot();
}
