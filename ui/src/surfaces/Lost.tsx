// A lost match, one look on Home's latest card, a Matches row and a Session game. A lost match ended
// without a normal end (Rocket League closed, the Stats API link dropped, a new match started, ...): matches.lost_fields
// gives result "Abandoned", won null, the fact line `lost_text`, the clock and the owner's scoreboard line at the cut.
// Facts only: the word "No result" (never Win or Loss, never a judgement colour), the engine's fact line as text, the
// clock, the score and the owner's numbers at that moment. A missing number is an en dash, never a zero.
// Every string from data is React text. Styles: lost.css (every selector starts at a surface host). No control here:
// the row or the card that holds these facts is the focusable control (its focus ring: ui/src/states.css).
// Each number through format.ts num (a whole number, "1,183"); the clock and the score are engine texts.
import type {ReactElement} from 'react';
import type {LostFields, LostLine} from '../bridge';
import {num} from '../format';
import './lost.css';

/** The result word of a lost match on every surface. */
export const NO_RESULT = 'No result';

const str = (value: unknown): string => (typeof value === 'string' ? value : '');
/** A number of the scoreboard line; a missing one is the en dash (format.ts DASH), never a zero. */
const count = (value: unknown): string => num(value, 0);

/** True for a row, card or latest match the engine marks lost. */
export const isLost = (x: LostFields | null | undefined): boolean => !!x && x.lost === true;

/** The engine's fact line ("Live stats not read to the end: Rocket League closed at 2:41"), or the bare word when it sent none. */
export const lostText = (x: LostFields): string => str(x.lost_text) || NO_RESULT;

const LINE: [keyof LostLine, string][] = [
  ['score', 'Score'], // "Score" is the 412, never "Points"
  ['goals', 'Goals'],
  ['shots', 'Shots'],
  ['saves', 'Saves'],
  ['assists', 'Assists'],
];

/**
 * The facts of a lost match: the fact line, then a row of cells (the clock at the cut, the result then, the owner's
 * score, goals, shots, saves and assists at that moment). `score` is the "own-opp" text the row already holds.
 */
export function LostFacts({m, score, id, compact}: {m: LostFields & {overtime?: boolean | null}; score?: string; id?: string; compact?: boolean}): ReactElement {
  const line = m.lost_line && typeof m.lost_line === 'object' ? m.lost_line : null;
  const clock = str(m.lost_clock);
  return (
    <div className={`lx${compact ? ' lx-compact' : ''}`} id={id} data-lost="true">
      <p className="lx-text">{lostText(m)}</p>
      <dl className="lx-cells">
        <div className="lx-cell">
          <dt>Clock</dt>
          <dd>{clock ? `${clock}${m.overtime ? ' Overtime' : ''}` : '–'}</dd>
        </div>
        {score ? (
          <div className="lx-cell">
            <dt>Result then</dt>
            <dd>{score}</dd>
          </div>
        ) : null}
        {LINE.map(([key, label]) => (
          <div className="lx-cell" key={key}>
            <dt>{label}</dt>
            <dd>{line ? count(line[key]) : '–'}</dd>
          </div>
        ))}
      </dl>
      {line ? null : <p className="lx-note">Your scoreboard line was not read.</p>}
    </div>
  );
}

/** The quiet result chip: "No result", grey, the same on every surface. */
export function NoResult({id}: {id?: string}): ReactElement {
  return (
    <span className="lx-chip" id={id}>
      {NO_RESULT}
    </span>
  );
}
