// The overlay pill: what the owner reads in one glance over the game, in the 360 x 96 box.
//   line 1  the result: "Win 3-1" or "Loss 3-4" (the word in the praise or danger colour), then the muted
//           marks: the mode ("3v3"), "Overtime" and "Ended early"; or "Match abandoned". At its right end,
//           the ring that fills over the pill's 10 s on screen.
//   line 2  the match's first stat highlight in the line size (label, value, "+7.6 vs your usual"); without one,
//           the live report's own counts ("2 goals · 3 saves"); else no line 2.
//   line 3  the one option that opens the sheet, then what it does: the sheet's controller button
//           ("View opens the report") when the controller was used last, else the chord as keycaps; an option that is
//           not set gives way to the other (KeyHint.tsx hintOption).
// The old page script (ui/src/overlay-host.ts pillProps) builds the props from the payload and the
// chords; this surface only draws them. Every line is one row; a text wider than its row ends in an ellipsis
// and keeps the whole text in `title` (a highlight cuts its label, never its numbers). With no line 2 (a match
// abandoned, a match with no highlight and no counts) the two rows sit centred in the box.
// The engine hides the window after 10 s, at once: the surface plays no exit. React text only. The ids pill-lead, pill-roast and next are kept names (the page checks
// and the replica read them).
import {useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactElement} from 'react';
import type {StatHighlight} from '../bridge';
import {num, scoreText, withUnit} from '../format';
import {PILL_FACES, facesLoaded, loadFaces} from './faces';  // The faces of pill.css and keyhint.css
import {HighlightLine, lineText} from './Highlight';
import {KeyHint, hintDevice, hintOption, hintText, type HintDevice} from './KeyHint';  // Shared with the lobby
import './pill.css';

export interface PillProps {
  /** "Win", "Loss" or "Draw"; "" when there is no score to show (then `title` is line 1). */
  word: string;
  /** The owner's side's goals and the other side's; drawn only with a word. */
  own: number | null;
  opp: number | null;
  /** Line 1 without a score ("Match abandoned"). */
  title: string;
  /** Muted marks after the result: "Overtime", "Ended early". */
  marks: string[];
  /** Line 2: the first stat highlight; null or absent for none. */
  highlight?: StatHighlight | null;
  /** Line 2 without a highlight: the plain counts. "" for none. */
  line: string;
  /** Optional reminder when the match replay was not saved; shown in line 2 when there is no highlight. */
  replayHint?: string;
  /** The chord that opens the sheet, one entry per key (["Ctrl", "Shift", "F8"]); [] hides line 3. */
  keys: string[];
  /** What the chord does, after the keycaps ("opens the report"). */
  hint: string;
  /** The sheet's controller button as one keycap ("L3"); "" or absent when the user set none. */
  pad?: string;
  /** The last input device; absent: keyboard. */
  device?: HintDevice;
  /** The auto-hide ring. `left` of `total` ms on screen remain; `running` fills it to full over `left` ms;
   *  `run` changes each time the engine starts or resumes the count (the fill restarts from the shown part). */
  ring?: PillRing;
  /** The page's render number, handed back through onCommit. */
  seq: number;
  /** Called once this render is in the DOM with the faces loaded. `over` names the rows that end in an ellipsis. */
  onCommit?(seq: number, over: string[]): void;
}

export interface PillRing {
  total: number;
  left: number;
  running: boolean;
  run: number;
}

// A 20 px ring at the right end of row 1 (a span, so row 1 stays text and spans). It fills clockwise from the
// top, linear, over the on-screen time left and is full when the engine hides the window. The fill is a conic
// gradient on a registered property (--pl-ring, pill.css) so it animates; reduced motion shows the seconds left as
// static text instead. aria-hidden: the ring is decoration, the pill is not focusable.
function Ring({ring}: {ring: PillRing}): ReactElement {
  const total = Math.max(1, ring.total);
  const left = Math.max(0, Math.min(total, ring.left));
  const done = ((total - left) / total) * 100;
  const style: Record<string, string> = {'--pl-ring': `${done}%`};
  if (ring.running && left > 0) {
    style.animationDuration = `${total}ms`;
    style.animationDelay = `${-(total - left)}ms`;
  }
  return (
    <span
      key={ring.run}
      className={ring.running && left > 0 ? 'pl-ring pl-ring-run' : 'pl-ring'}
      aria-hidden="true"
      data-left={withUnit(num(Math.ceil(left / 1000), 0), 's')}
      data-done={done.toFixed(1)}
      style={style as CSSProperties}
    />
  );
}

const wide = (node: HTMLElement | null): boolean => !!node && node.scrollWidth > node.clientWidth + 1;

export function Pill(props: PillProps): ReactElement {
  const {word, own, opp, title, marks, keys, hint, ring, seq, onCommit} = props;
  const pad = typeof props.pad === 'string' ? props.pad : '';
  const device = hintDevice(props.device);
  const option = hintOption(device, keys, pad);
  const highlight = props.highlight ?? null;
  const replayHint = !highlight && typeof props.replayHint === 'string' ? props.replayHint : '';
  const unsaved = !highlight && replayHint !== '';
  const line = highlight ? '' : replayHint || (typeof props.line === 'string' ? props.line : '');
  const two = !highlight && line === '';
  const row1 = useRef<HTMLDivElement>(null);
  const row2 = useRef<HTMLDivElement>(null);
  const row3 = useRef<HTMLDivElement>(null);
  const [faces, setFaces] = useState(() => facesLoaded(PILL_FACES));
  const [cut, setCut] = useState('');

  useEffect(() => {
    if (faces) {
      return;
    }
    let live = true;
    loadFaces(PILL_FACES).then(() => {
      if (live) {
        setFaces(true);
      }
    });
    return () => {
      live = false;
    };
  }, [faces]);

  // After every commit: which rows are cut (they get their whole text as a title), then the report to the page.
  useLayoutEffect(() => {
    const rows: [string, HTMLElement | null][] = [
      ['#pill-lead', row1.current],
      ['#pill-roast', row2.current],
      ['#next', row3.current],
    ];
    const over = rows.filter(([, node]) => node && !node.hidden && wide(node)).map(([name]) => name);
    const now = over.join(',');
    if (now !== cut) {
      setCut(now);
      return;
    }
    if (faces) {
      onCommit?.(seq, over);
    }
  });

  const scored = word !== '' && own != null && opp != null;
  const tone = word === 'Win' ? 'pl-win' : word === 'Loss' ? 'pl-loss' : '';
  const score = scored ? scoreText(own, opp) : '';
  const lead = scored ? `${word} ${score}` : title;
  const full1 = [lead, ...marks].join(', ');
  const chord = hintText(option);

  return (
    <div className={two ? 'pl pl-two' : 'pl'}>
      <div id="pill-lead" className="pl-1" ref={row1} title={cut.includes('#pill-lead') ? full1 : undefined}>
        {scored ? (
          <span className="pl-res">
            <span className={tone ? `pl-word ${tone}` : 'pl-word'}>{word}</span>
            {` ${score}`}
          </span>
        ) : (
          <span className="pl-res">{title}</span>
        )}
        {marks.map(mark => (
          <span className="pl-mark" key={mark}>
            {' '}
            {mark}
          </span>
        ))}
        {ring ? <Ring ring={ring} /> : null}
      </div>
      <div
        id="pill-roast"
        className={highlight ? 'pl-2 pl-hl' : unsaved ? 'pl-2 pl-unsaved' : 'pl-2'}
        data-unsaved={unsaved ? 'true' : undefined}
        ref={row2}
        hidden={two}
        title={cut.includes('#pill-roast') ? (highlight ? lineText(highlight) : line) : undefined}
      >
        {highlight ? <HighlightLine h={highlight} /> : line}
      </div>
      <div
        id="next"
        className="pl-3"
        role="note"
        ref={row3}
        hidden={keys.length === 0 && pad === ''}
        data-device={device}
        data-shows={option.pad ? 'button' : option.keys.length ? 'key' : undefined}
        aria-label={`${chord} ${hint}`}
        title={cut.includes('#next') ? `${chord} ${hint}` : undefined}
      >
        <KeyHint keys={keys} pad={pad} device={device} hint={hint} />
      </div>
    </div>
  );
}
