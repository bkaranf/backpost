// The keyboard's place in a card whose buttons turn off while a save runs, or go with its answer (Clear, Undo, Not now,
// Change). Chromium then drops the focus to the page body, and no blur event tells of a button that went.
import {useEffect, useRef, type FocusEvent} from 'react';
import {focusFirst, focusMoved} from './focusKeep';

export interface KeptFocus {
  onFocus(event: FocusEvent): void;
  onBlur(event: FocusEvent): void;
}

/** Handlers for the part to keep. Once `busy` ends, a focus that fell to the body goes back on the control that had it,
 * or, when that one is gone or off, on the first drawn one of `nextOf`. `nextOf` answers null for a control these rules
 * leave alone. A focus that the player moved on is never taken back. */
export function useKeptFocus(busy: boolean, nextOf: (control: Element) => readonly string[] | null): KeptFocus {
  const next = useRef<readonly string[] | null>(null);
  // Every render: the answer that removes a button may change no value that this hook gets
  useEffect(() => {
    if (busy || !next.current) return;
    if (!focusMoved(document)) focusFirst(document, next.current);
    else if (!next.current.includes(`#${document.activeElement?.id}`)) next.current = null;
  });
  return {
    onFocus: event => {
      const after = nextOf(event.target);
      next.current = after && [event.target.id ? `#${event.target.id}` : '', ...after];
    },
    // A button that turns off for its own save keeps its place; one the player leaves gives it up
    onBlur: event => {
      if (!(event.target as HTMLButtonElement).disabled) next.current = null;
    },
  };
}
