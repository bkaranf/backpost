// The scrim: the dimmed game behind the open sheet, one flat fill over the whole scrim window. The host
// (backpost/debriefwin.py) shows and hides the window; nothing here moves. Its colour is in sheet.css.
import type {ReactElement} from 'react';
import './sheet.css';

export interface ScrimProps {
  seq: number;
  /** Called once the fill is in the DOM. */
  onCommit?(seq: number): void;
}

export function Scrim({seq, onCommit}: ScrimProps): ReactElement {
  return <div className="scrim-fill" ref={node => void (node && onCommit?.(seq))} />;
}
