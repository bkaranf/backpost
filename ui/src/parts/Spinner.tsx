// The one 16 px busy spinner arc shared across surfaces. Takes its colour from currentColor via each surface's
// .hm-ico rules; turns inside its 16 px box (ui/src/states.css .backpost-arc) so the row never shifts, and stops
// under reduced motion.
import type {ReactElement} from 'react';

export function Spinner(): ReactElement {
  return (
    <svg className="hm-ico" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">
      {/* the arc turns inside the icon's box, so the box itself never grows */}
      <g className="backpost-arc">
        <path d="M8 2a6 6 0 1 0 6 6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      </g>
    </svg>
  );
}
