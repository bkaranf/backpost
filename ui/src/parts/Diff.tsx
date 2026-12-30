// The one part that draws a difference on every page. The signed number alone (change.ts
// changeText: the true minus, a percent stat bare, any other unit after the number), coloured by the side the engine
// sends (stat-side.css). The page passes the side on; it never works one out. No dot, no ring, no word on screen: the
// direction words ("above", "under", "level with") stand only in the aria-label a screen reader speaks.
import type {ReactElement} from 'react';
import {changeText, diffWords, type DiffSide} from '../surfaces/change';
import '../surfaces/stat-side.css';

export interface DiffProps {
  /** The difference as the engine or the page sends it: "+59", "-0.9 m", "−3%", "0", "3 vs 1.6". */
  text: string | null | undefined;
  /** The side to draw. The page passes it on; it does not work it out. */
  side: DiffSide;
  /** What the difference is against, for the spoken text only: "the Grand Champion median", "your usual". */
  against?: string;
  /** The host's own class. Layout only (place, size, min-width). Never a colour. */
  className?: string;
}

export function Diff({text, side, against, className}: DiffProps): ReactElement | null {
  const shown = changeText(text);
  if (!shown) {
    return null;
  }
  const spoken = against ? diffWords(shown, against) : '';
  return (
    <span
      className={[className, 'st-diff'].filter(Boolean).join(' ')}
      data-side={side}
      {...(spoken ? {role: 'img', 'aria-label': spoken} : {})}
    >
      {shown}
    </span>
  );
}
