// The error boundary around one surface. mount.ts wraps every surface in one (the slot path and the own-root
// path), one boundary per surface id, so a fault in one page leaves the shell (title bar, tab bar, message bars) and
// every other surface alive.
// - An app surface shows its fallback: an Astryx Card (role="alert") with "This page could not be shown.", the error
//   message behind a Details disclosure, a "Copy diagnostics" button, and a "Try again" button that resets the boundary
//   and mounts the surface again.
//   The card is ui/src/FaultCard.tsx, handed in as `fallback` (the
//   app entry gives it to mount.ts setFaultView), so this file, which the overlay bundle loads, imports no Astryx
//   component. The app entry sets the card before its first surface draws, so every app surface has it.
// - An overlay surface (pill, sheet, lobby; `quiet`) draws nothing; so does a surface with no fallback. Its onCommit then never comes, so the overlay
//   host's "did not paint" path keeps window.__painted false and the window stays hidden.
// tools/ui_boundary.mjs (tests/test_ui_bridge_slow.py) checks both.
import {Component, type ComponentType, type ErrorInfo, type ReactNode} from 'react';

/** What an app surface's fallback is handed: the surface id, what it threw and the reset of its boundary. */
export interface FaultProps {
  id: string;
  error: unknown;
  reset(): void;
}

/** The fallback of an app surface (ui/src/FaultCard.tsx in the app). */
export type FaultView = ComponentType<FaultProps>;

export interface SurfaceBoundaryProps {
  /** The surface id (data-surface-fault on the fallback; the log line names it). */
  id: string;
  /** True for an overlay surface: the fallback draws nothing. */
  quiet: boolean;
  /** The fallback of an app surface; none draws nothing. */
  fallback?: FaultView;
  /** The props object the surface was last handed. mount.ts gives a new object on each update(), so a change of
   *  this value means new props arrived. */
  resetKey: unknown;
  children?: ReactNode;
}

export interface SurfaceBoundaryState {
  /** True while the boundary shows its fallback instead of the surface. */
  failed: boolean;
  /** What the surface threw (any value, not only an Error). */
  error: unknown;
  /** Counts the resets; the surface's key, so each reset mounts it fresh. */
  attempt: number;
}

/** The error's message as plain text (React draws it as text, never as markup). */
export function faultText(error: unknown): string {
  if (error instanceof Error) {
    return error.message || error.name;
  }
  try {
    return String(error);
  } catch {
    return 'Unknown fault';
  }
}

export class SurfaceBoundary extends Component<SurfaceBoundaryProps, SurfaceBoundaryState> {
  state: SurfaceBoundaryState = {failed: false, error: null, attempt: 0};

  // Runs during render, so it is pure: it only gives the state that shows the fallback. `attempt` stays; reset() owns it.
  static getDerivedStateFromError(error: unknown): Partial<SurfaceBoundaryState> {
    return {failed: true, error};
  }

  // Runs after the commit: the place for the log. One call holds the surface id, the fault and the component stack.
  componentDidCatch(error: unknown, info: ErrorInfo): void {
    console.error(`surface fault: ${this.props.id}`, error, info.componentStack);
  }

  // Reset rule: the button, and also new props. A fault that stays is thrown again at each
  // update; the fallback then comes back and the fault is logged again (one try and one log line per update).
  // `prevState.failed`: only a fallback that was already on screen before this commit resets. When the surface
  // throws while it renders the new props, this commit is the one that shows the fallback (prevState.failed is
  // false) while prev.resetKey is still the old props; without the guard that same update would try a second time.
  componentDidUpdate(prev: SurfaceBoundaryProps, prevState: SurfaceBoundaryState): void {
    if (prevState.failed && this.state.failed && this.props.resetKey !== prev.resetKey) {
      this.reset();
    }
  }

  /** Clears the fault and mounts the surface again (the "Try again" button). */
  reset = (): void => {
    this.setState(state => ({failed: false, error: null, attempt: state.attempt + 1}));
  };

  render(): ReactNode {
    const {id, quiet, children} = this.props;
    const {failed, error, attempt} = this.state;
    if (!failed) {
      return <SurfaceKeyed key={attempt}>{children}</SurfaceKeyed>;
    }
    const View = this.props.fallback;
    return quiet || !View ? null : <View id={id} error={error} reset={this.reset} />;
  }
}

/** A plain wrapper whose key is the reset count: a new key unmounts the old surface tree and mounts a fresh one. */
function SurfaceKeyed({children}: {children: ReactNode}): ReactNode {
  return children;
}
