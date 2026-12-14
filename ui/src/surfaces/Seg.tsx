// The Progress page's segmented control (one control for the playlist, the range and the Your highest scope).
// A tablist of plain role="tab" buttons: a click or the arrow keys (Home / End) pick an option; the
// picked one holds the focus and the only tab stop (roving tabindex). The track's look is the caller's class.
// The Seg contract: each segment is button.backpost-plain.backpost-row[role="tab"], so its hover,
// pressed (--backpost-pressed in --dur-press, no press-in), selected (aria-selected) and focus ring come from
// ui/src/states.css; a surface styles only the track and the segment's size, and needs no state rule of its own.
import type {KeyboardEvent, ReactElement} from 'react';

export interface SegProps {
  id: string;
  label: string;
  /** The data attribute that names an option ("pl", "rng", "scope"). */
  attr: string;
  options: [value: string, text: string][];
  value: string;
  onPick(value: string): void;
  /** The tablist's class (its look): "pg-seg" on the page head, "sv-seg" in a card. */
  className?: string;
}

export function Seg({id, label, attr, options, value, onPick, className = 'pg-seg'}: SegProps): ReactElement {
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const tabs = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')];
    const at = tabs.indexOf(document.activeElement as HTMLButtonElement);
    const next = {ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1}[event.key];
    if (at < 0 || next === undefined) {
      return;
    }
    event.preventDefault();
    const index = (next + tabs.length) % tabs.length;
    const option = options[index];
    if (option) {
      onPick(option[0]);
      tabs[index]?.focus();
    }
  };
  return (
    <div className={className} role="tablist" aria-label={label} id={id} onKeyDown={onKeyDown}>
      {options.map(([key, text]) => (
        <button
          type="button"
          role="tab"
          className="backpost-plain backpost-row"
          key={key}
          {...{[`data-${attr}`]: key}}
          aria-selected={key === value}
          tabIndex={key === value ? 0 : -1}
          onClick={() => onPick(key)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}
