// The Trends card on Progress: two stacked plain Ledger tables ("Moved toward <rank>" above "Moved away from
// <rank>"). Columns: Stat, 10 games before, Last 10 games, Change (green in toward, red in away, grey when rounding
// to nothing), <rank> median. Every row the engine sends is drawn, in the engine's order.
import type {CSSProperties, ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {ProgressMoving, ProgressMovingRow} from '../bridge';
import {num} from '../format';
import {Ledger, type LedgerColumn, type LedgerRow} from '../parts/Ledger';
import {digitsOf, statText} from './Progress';
import {statChange} from './change';

function Section({
  side,
  rows,
  m,
  id,
}: {
  side: 'toward' | 'away';
  rows: ProgressMovingRow[];
  m: ProgressMoving;
  id: string;
}): ReactElement {
  const base = m.base_label || '';
  const last = m.last ?? 10;
  const title = side === 'toward' ? `Moved toward ${base}` : `Moved away from ${base}`;
  const columns: LedgerColumn[] = [
    {key: 'before', head: `${num(last, 0)} games before`},
    {key: 'now', head: `Last ${num(last, 0)} games`},
    {key: 'change', head: 'Change'},
    {key: 'base', head: `${base} median`, colour: 'rank'},
  ];
  const ledgerRows: LedgerRow[] = rows.map(r => {
    const full = r.label || r.key;
    const name = r.short || full;
    const nowText = statText(r.now, r.info, true);
    const same = r.info ? {...r.info, precision: digitsOf(nowText)} : r.info;
    const beforeText = statText(r.before, same);
    const baseText = statText(r.base, same);
    // a change that rounds to nothing is "same" in grey: the row stays (every row the engine sends is drawn)
    const shownChange = statChange(r.change, same);
    const changeText = shownChange ?? 'same';
    return {
      key: r.key,
      name,
      title: name !== full ? full : undefined,
      cells: {
        before: {text: beforeText, quiet: true},
        now: {text: nowText, strong: true},
        change: {text: changeText, tone: shownChange ? side : 'same'},
        base: {text: baseText, quiet: true},
      },
    };
  });
  return (
    <section className="pg-mv-sec" id={id} aria-labelledby={`${id}-h`}>
      <h3 className="pg-mv-h3" id={`${id}-h`}>
        {title}
      </h3>
      {rows.length ? (
        <Ledger id={`${id}-table`} label={title} columns={columns} rows={ledgerRows} rowHeight={48} even />
      ) : (
        <p className="pg-mv-none" id={`${id}-none`}>
          No stat moved {side === 'toward' ? 'toward' : 'away from'} {base} in the last {num(2 * last, 0)} games.
        </p>
      )}
    </section>
  );
}

/** The Moving card: two stacked plain tables (toward above, away below); with no rank reading, no rank numbers, or too
 * few games in the range, keeps the h2 title and says why in one line. */
export function MovingCard({m, range}: {m: ProgressMoving; range: string}): ReactElement {
  const ready = m.state === 'ready';
  const base = m.base_label || '';
  const line =
    m.state === 'no_rank'
      ? 'No rank reading yet. The lists compare your stats with your rank.'
      : m.state === 'no_band'
        ? `No ${base} ${m.mode} numbers yet.`.replace(/\s+/g, ' ')
        : `The lists need ${num(m.least ?? 20, 0)} games with a read replay ${
            range === 'last20' ? 'in the last 20 games' : 'in this range'
          }. This range holds ${num(m.games ?? 0, 0)}.`;
  return (
    <Card
      className="pg-card pg-moving"
      id="pg-moving"
      padding={5}
      elevation="none"
      style={m.base_band ? ({'--band-colour': `var(--rank-${m.base_band})`} as CSSProperties) : undefined}
    >
      <h2 className="pg-h2" id="pg-moving-h">
        Trends
      </h2>
      {ready ? (
        <>
          <p className="pg-mv-sub" id="pg-mv-cap">
            Your last {num(m.last ?? 10, 0)} games against the {num(m.last ?? 10, 0)} before, beside the {base} median.
          </p>
          <Section side="toward" rows={(m.toward ?? []).filter(r => r && r.key)} m={m} id="pg-mv-toward" />
          <Section side="away" rows={(m.away ?? []).filter(r => r && r.key)} m={m} id="pg-mv-away" />
        </>
      ) : (
        <p className="pg-mv-none" id="pg-moving-none">
          {line}
        </p>
      )}
    </Card>
  );
}
