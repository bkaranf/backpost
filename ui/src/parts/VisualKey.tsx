// The visual key rule: one key part for every graph and visual section. A key is a
// list of marks, each a small sample of the drawn mark (a line, a dot, the band's strip, a bar, a tick, a change
// square) beside its plain data words; a lead word ("10-game mean:") has no sample. A key stands once for its section,
// above or beside the marks, and is never aria-hidden: a screen reader reads it as a list. The compared group ("Champion
// 2v2") is a strong part of an item's words, so a key names the band it compares with and follows the band filter
// with its section (the caller builds the items from the answer in use). No box, no border, no fill, except the
// symbol row of `symbols`; it wraps to a second row where one row does not fit. Look: visual-key.css (tokens only).
// `symbols` draws the bare samples in a row, each a button in the Tab order (36 x 32); its words show
// under it on hover (after the tip wait) and on keyboard focus, built like Home's .hs-tip (the Astryx tooltip sets an
// inline style the CSP refuses); Esc hides them. The words are the button's spoken name. A break starts a new group
// (a thin rule between the groups), not a new row.
import {Fragment, useId, useState, type CSSProperties, type KeyboardEvent, type ReactElement, type ReactNode} from 'react';
import './visual-key.css';

/** The drawn mark a sample stands for. 'ring' (the Matches side mark: a 2 px ring), 'meter' (a bullet meter's
 * bar: 16 x 4, round ends), 'rank' (a rank median's line: 3 x 14, the rank's colour) and 'dashed-line' (a
 * dashed reference or average line). 'trend' (a last-games line: a small zigzag) and 'sign' (a difference's
 * colour: a ± in the tone). */
export type KeyMark = 'line' | 'dot' | 'ring' | 'band' | 'bar' | 'tick' | 'square' | 'meter' | 'rank' | 'dashed-line' | 'trend' | 'sign';
/** A sample's colour: the secondary text grey, the primary white, the win green or the loss red (the chart's own). */
export type KeyTone = 'muted' | 'plain' | 'better' | 'worse';

export interface KeyItem {
  /** No mark: a lead word ("10-game mean:") that names the items after it. */
  mark: KeyMark | null;
  tone?: KeyTone;
  text: ReactNode;
  /** A page check's handle (data-key); never shown. */
  name?: string;
  /** This item starts a new row of the key (a new group in `symbols`). */
  breakBefore?: boolean;
}

export interface VisualKeyProps {
  id?: string;
  /** The key's accessible name ("Key: Stat trend"). */
  label: string;
  items: KeyItem[];
  className?: string;
  style?: CSSProperties;
  /** The bare samples, each a focusable button whose words show on hover and focus (no lead words). */
  symbols?: boolean;
}

/** The key of one section: ul.vk, an item per mark (li.vk-item[data-mark]: an aria-hidden sample and its words) or a
 * lead word (li.vk-lead). */
export function VisualKey({id, label, items, className, style, symbols}: VisualKeyProps): ReactElement {
  if (symbols) {
    return <SymbolKey id={id} label={label} items={items} className={className} style={style} />;
  }
  return (
    <ul className={['vk', className].filter(Boolean).join(' ')} id={id} aria-label={label} style={style}>
      {items.map((item, i) => (
        <Fragment key={i}>
          {item.breakBefore ? <li className="vk-break" aria-hidden="true" /> : null}
          {item.mark === null ? (
            <li className="vk-lead" data-key={item.name}>
              {item.text}
            </li>
          ) : (
            <li className="vk-item" data-mark={item.mark} data-tone={item.tone ?? 'plain'} data-key={item.name}>
              <span className="vk-s" aria-hidden="true" />
              <span className="vk-t">{item.text}</span>
            </li>
          )}
        </Fragment>
      ))}
    </ul>
  );
}

/** The trend sample: a small zigzag, the last-games line of a table row. */
const TREND = (
  <svg className="vk-s" viewBox="0 0 18 10" width="18" height="10" aria-hidden="true" focusable="false">
    <polyline points="1,6 4,3 7,7 10,2 13,6 17,4" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
  </svg>
);

/** ul.vk.vk-symbols, a li.vk-sym[data-mark] per mark with a button (its spoken name: the words) and
 * the words in a tip under it, its right edge at the symbol's (the key stands at the right of its card, so a tip opens
 * into the card); a break draws a thin rule between two groups. */
function SymbolKey({id, label, items, className, style}: Omit<VisualKeyProps, 'symbols'>): ReactElement {
  const base = useId();
  const [hidden, setHidden] = useState<number | null>(null);
  const onKey = (i: number) => (event: KeyboardEvent<HTMLButtonElement>): void => {
    // the first Esc hides the shown words and is the key's own (the page's Esc, back to the list, waits for the next)
    if (event.key === 'Escape' && hidden !== i) {
      event.preventDefault();
      event.stopPropagation();
      setHidden(i);
    }
  };
  let n = -1;
  return (
    <ul className={['vk', 'vk-symbols', className].filter(Boolean).join(' ')} id={id} aria-label={label} style={style}>
      {items.map((item, i) => {
        if (item.mark === null) {
          return null;
        }
        n += 1;
        const tip = `${base}-${i}`;
        return (
          <Fragment key={i}>
            {item.breakBefore && n > 0 ? <li className="vk-rule" aria-hidden="true" /> : null}
            <li className="vk-sym" data-mark={item.mark} data-tone={item.tone ?? 'plain'} data-key={item.name}
              data-hide={hidden === i ? 'true' : undefined}
              onMouseLeave={() => setHidden(was => (was === i ? null : was))}>
              <button type="button" className="backpost-plain vk-b" aria-labelledby={tip} onBlur={() => setHidden(was => (was === i ? null : was))} onKeyDown={onKey(i)}>
                {item.mark === 'trend' ? TREND : <span className="vk-s" aria-hidden="true">{item.mark === 'sign' ? '±' : null}</span>}
              </button>
              <span className="vk-tip" id={tip} role="tooltip">
                {item.text}
              </span>
            </li>
          </Fragment>
        );
      })}
    </ul>
  );
}
