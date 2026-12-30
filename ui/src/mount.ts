// The mount registry. A surface is a React component registered under an id; it lives in the
// element [data-ui-surface="<id>"]. Two kinds of host:
// - a slot: the app shell (ui/src/shell/Shell.tsx) renders <Slot id=...>, the host element and the surface inside
//   it, in the shell's own React root; update() stores the props and the slot re-renders;
// - a plain host element in the page (the overlay windows, a test page): update() starts a React root in it.
// window.backpostUi (owns, update, ids) is the one way in for both, so a test page can hand any surface its props.
// In both paths the surface sits in its own SurfaceBoundary (ui/src/SurfaceBoundary.tsx), so a fault in one
// surface shows that surface's fallback and leaves the shell and the other surfaces drawn.
import {createElement, memo, useSyncExternalStore, type ComponentType, type ReactElement, type ReactNode} from 'react';
import {createRoot, type Root} from 'react-dom/client';
import type {BackpostUi} from './bridge';
import {SurfaceBoundary, type FaultView} from './SurfaceBoundary';
import {PlainTheme, THEME_MODE, THEME_NAME} from './plainTheme';

/** The fallback card of an app surface. The app entry hands ui/src/FaultCard.tsx
 * at module load; the overlay hands none (its surfaces are quiet), so its bundle carries no Astryx component. */
let faultView: FaultView | undefined;
export function setFaultView(view: FaultView): void {
  faultView = view;
}

/** The element around a surface. The app entry hands ui/src/theme.tsx at module load, whose context its Astryx components
 * read; the overlay keeps the plain element, so its bundle carries no theme code. */
let surfaceTheme: ComponentType<{children?: ReactNode}> = PlainTheme;
export function setSurfaceTheme(theme: ComponentType<{children?: ReactNode}>): void {
  surfaceTheme = theme;
}

interface Surface {
  render(props: object): ReactElement;
  /** An overlay surface (pill, sheet, lobby): its fault fallback draws nothing. */
  quiet: boolean;
  root: Root | null;
  host: Element | null;
  /** The last props handed over (a slot draws from them). */
  props: object | null;
  /** The slot's re-render, while a slot of this id is mounted. */
  listeners: Set<() => void>;
}

const surfaces = new Map<string, Surface>();

export interface RegisterOptions {
  /** True for an overlay surface: on a fault it draws nothing, so the overlay host's "did not paint" path hides the window. */
  quiet?: boolean;
}

/** Adds a surface. Call it at module load, before DOMContentLoaded. */
export function register<P extends object>(id: string, component: ComponentType<P>, options: RegisterOptions = {}): void {
  if (surfaces.has(id)) {
    throw new Error(`surface ${id} is registered twice`);
  }
  surfaces.set(id, {
    render: props => createElement(component, props as P),
    quiet: options.quiet === true,
    root: null,
    host: null,
    props: null,
    listeners: new Set(),
  });
}

/** The surface inside its theme and its own error boundary: one boundary per surface id. */
function drawn(id: string, surface: Surface, props: object): ReactElement {
  return createElement(surfaceTheme, null,
    createElement(SurfaceBoundary, {id, quiet: surface.quiet, resetKey: props, fallback: surface.quiet ? undefined : faultView},
      surface.render(props)));
}

function hostOf(id: string): Element | null {
  return document.querySelector(`[data-ui-surface="${CSS.escape(id)}"]`);
}

function owns(id: string): boolean {
  return surfaces.has(id) && hostOf(id) !== null;
}

/** Hands a surface its props. A slot re-renders; a plain host gets (or keeps) its own root. */
export function update(id: string, props: object): boolean {
  const surface = surfaces.get(id);
  if (!surface) {
    return false;
  }
  if (surface.listeners.size) {
    surface.props = props;
    surface.listeners.forEach(go => go());
    return true;
  }
  const host = hostOf(id);
  if (!host) {
    surface.props = props;  // a slot not mounted yet draws these when it mounts
    return false;
  }
  surface.props = props;
  if (surface.root === null || surface.host !== host) {
    surface.root?.unmount();
    // The theme attributes sit on the container, so the theme's @scope covers this surface only.
    host.setAttribute('data-astryx-theme', THEME_NAME);
    host.setAttribute('data-theme', THEME_MODE);
    surface.root = createRoot(host);
    surface.host = host;
  }
  surface.root.render(drawn(id, surface, props));
  return true;
}

/** The last props handed to a surface (null before the first). */
export function propsOf(id: string): object | null {
  return surfaces.get(id)?.props ?? null;
}

function subscribe(id: string, go: () => void): () => void {
  const surface = surfaces.get(id);
  if (!surface) {
    return () => {};
  }
  surface.listeners.add(go);
  return () => surface.listeners.delete(go);
}

/** The props last handed to `id`, re-rendering on each update (the shell's own root reads its props so). */
export function useProps<P extends object>(id: string): P | null {
  return useSyncExternalStore(go => subscribe(id, go), () => propsOf(id)) as P | null;
}

/** A surface's host inside the shell's tree: the host element, themed, and the surface once it has props.
 * Memoized so a shell re-render skips hidden or unchanged slots until their own props update. */
export const Slot = memo(function Slot({id, className}: {id: string; className?: string}): ReactElement {
  const props = useSyncExternalStore(go => subscribe(id, go), () => propsOf(id));
  const surface = surfaces.get(id);
  return createElement('div', {'data-ui-surface': id, 'data-astryx-theme': THEME_NAME, 'data-theme': THEME_MODE, className},
    surface && props ? drawn(id, surface, props) : null);
});

const api: BackpostUi = {owns, update, ids: () => [...surfaces.keys()], props: propsOf};

/** Sets window.backpostUi once the document is parsed. */
export function install(): void {
  const set = (): void => {
    window.backpostUi ??= api;
  };
  if (document.readyState !== 'loading') {
    set();
    return;
  }
  // A deferred script runs before DOMContentLoaded; `load` covers a bundle injected after it.
  document.addEventListener('DOMContentLoaded', set, {once: true});
  window.addEventListener('load', set, {once: true});
}
