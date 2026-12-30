// The app window's bundle: the whole window is React. backpost/static/app/app.html is the host
// page: it loads this bundle, its own app.css (the page base) and holds one element, #app, the shell's own host, where
// the shell (shell/Shell.tsx, shell/shell.css) renders the band, the message bars and the pages; every page surface
// renders inside the shell in its host [data-ui-surface="<id>"] (mount.ts Slot). shell/controller.ts and its parts
// keep the poll and the bridge calls.
// The shared stylesheets (the reset, scoped to surfaces by the build, component styles, theme
// tokens, Figtree, ours) are one build, base-entry.ts -> base.css, which app.html loads before app.css; this bundle
// carries only the app's own styles.
import {Component, createElement, type ReactNode} from 'react';
import {flushSync} from 'react-dom';
import {createRoot} from 'react-dom/client';
import {install, register, setFaultView, setSurfaceTheme, useProps} from './mount';
import {FaultCard} from './FaultCard';
import {THEME_MODE, THEME_NAME} from './plainTheme';
import {SurfaceTheme} from './theme';
import {HomeRecent, HomeSession, HomeSetup} from './surfaces/Home';
import {MatchCard} from './surfaces/MatchCard';
import {MatchesList, MatchesRail} from './surfaces/Matches';
import {Session} from './surfaces/Session';
import {Progress} from './surfaces/Progress';
import {JournalPage} from './surfaces/JournalPage';
import {Setup} from './surfaces/Setup';
import {MatchView} from './surfaces/MatchView';
import {Settings} from './surfaces/Settings';
import {Shell, type ShellProps} from './shell/Shell';
import {start} from './shell/controller';

setSurfaceTheme(SurfaceTheme);  // Astryx's own Theme (the overlay bundle carries a plain element)
setFaultView(FaultCard);  // The app's fault card (the overlay bundle carries none)
register('shell', Shell);  // The window's frame (its own root, below)
register('match-card', MatchCard);  // The hero of Home's latest-match card
register('home-setup', HomeSetup);  // Home's Setup card
register('home-session', HomeSession);  // Home's Last session card
register('home-recent', HomeRecent);  // Home's Recent matches
register('session', Session);  // The Session page
register('matches-list', MatchesList);  // The Matches table
register('matches-rail', MatchesRail);  // The rail beside an open match
register('progress', Progress);  // The Progress page
register('journal', JournalPage);  // The Journal page
register('setup', Setup);  // The Setup page
register('match-view', MatchView);  // The match view beside the rail
register('settings', Settings);  // The Settings page

class ShellBoundary extends Component<{children: ReactNode}, {fault: boolean}> {
  override state = {fault: false};
  static getDerivedStateFromError(): {fault: boolean} {
    return {fault: true};
  }
  override componentDidCatch(error: unknown): void {
    console.error('[backpost] shell render fault', error);
  }
  override render(): ReactNode {
    if (!this.state.fault) return this.props.children;
    return createElement(
      'div',
      {role: 'alert', style: {padding: '24px', color: '#E7E9ED', fontFamily: 'Figtree, system-ui, sans-serif'}},
      createElement('p', {style: {margin: '0 0 12px'}}, 'Backpost could not draw this window.'),
      createElement(
        'button',
        {
          type: 'button',
          onClick: () => {
            window.location.reload();
          },
          style: {padding: '6px 14px', cursor: 'pointer'},
        },
        'Restart',
      ),
    );
  }
}

function ShellRoot() {
  const props = useProps<ShellProps>('shell');
  return props ? createElement(ShellBoundary, null, createElement(Shell, props)) : null;
}

function boot(): void {
  const host = document.getElementById('app');
  if (host) {
    start();  // the shell's first props, then the shown page's surfaces' (#app is no host yet: update() only stores them)
    // #app is the shell's surface host, themed like every other host: the band and the page frames take the
    // Neutral dark tokens and shell.css, and the bundle still styles nothing outside a host (tools/ui_mount.mjs)
    host.setAttribute('data-ui-surface', 'shell');
    host.setAttribute('data-astryx-theme', THEME_NAME);
    host.setAttribute('data-theme', THEME_MODE);
    // drawn at once, so the surface hosts are in the page when window.backpostUi is set
    flushSync(() => createRoot(host).render(createElement(ShellRoot)));
  }
  install();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, {once: true});
} else {
  boot();
}
