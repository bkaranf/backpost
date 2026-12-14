// The overlay's bundle: the surfaces of the four overlay windows register here: the pill, the sheet,
// the scrim and the lobby, whose window keeps its own small host contract (lobby-host.ts). Built by scripts/build.mjs into backpost/static/ui/overlay.js and overlay.css.
// backpost/static/debrief/debrief.html loads both in every overlay window; each window draws the one surface its
// hash names, and overlay-host.ts keeps the host contract (window.backpost, the paint flag). The app window's bundle
// (app-entry.tsx) is a separate build.
// The shared stylesheets are base.css (base-entry.ts), which debrief.html loads before overlay.css.
import {install, register} from './mount';
import {Pill} from './surfaces/Pill';
import {Scrim} from './surfaces/Scrim';
import {Sheet} from './surfaces/Sheet';
import {Lobby} from './surfaces/Lobby';
import {startOverlay} from './overlay-host';
import {startLobby} from './lobby-host';

// Quiet: on a fault the surface draws nothing, so the window never paints and the host hides it
register('pill', Pill, {quiet: true});
register('sheet', Sheet, {quiet: true});
register('scrim', Scrim, {quiet: true});
register('lobby', Lobby, {quiet: true});

function boot(): void {
  install();
  if (new URLSearchParams(location.hash.slice(1)).get('surface') === 'lobby') startLobby();
  else startOverlay();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, {once: true});
} else {
  boot();
}
