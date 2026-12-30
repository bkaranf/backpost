// The Trends card on Progress: two stacked plain Ledger tables ("Moved toward <rank>" above "Moved away from
// <rank>"). Columns: Stat, 10 matches before, Last 10 matches, Change (green in toward, red in away, grey when rounding
// to nothing), <rank> median or Your lobbies average. Every row the engine sends is drawn, in the engine's order.
import type {ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {ProgressMoving, ProgressMovingRow} from '../bridge';
import {num} from '../format';
import {Ledger, type LedgerColumn, type LedgerRow} from '../parts/Ledger';
import {inSentence, progressMiddle, theProgressMiddle} from '../parts/lobbies';
import {bandStyle} from './Highlight';
import {statText} from './Progress';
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
  const base = inSentence(m.base_label || '');
  const last = m.last ?? 10;
  const title = side === 'toward' ? `Moved toward ${base}` : `Moved away from ${base}`;
  const columns: LedgerColumn[] = [
    {key: 'before', head: `${num(last, 0)} matches before`},
    {key: 'now', head: `Last ${num(last, 0)} matches`},
    {key: 'change', head: 'Change'},
    {key: 'base', head: `${m.base_label || ''} ${progressMiddle(m.base_label || '')}`, colour: 'rank'},
  ];
  const ledgerRows: LedgerRow[] = rows.map(r => {
    const full = r.label || r.key;
    const name = r.short || full;
    const nowText = statText(r.now, r.info, true);
    const beforeText = statText(r.before, r.info, true);
    // two values that print the same read "same" in grey: the row stays (every row the engine sends is drawn)
    const change = statChange(nowText, beforeText, r.info?.unit);
    return {
      key: r.key,
      name,
      title: name !== full ? full : undefined,
      cells: {
        before: {text: beforeText, quiet: true},
        now: {text: nowText, strong: true},
        change: {text: change ?? 'same', tone: change ? side : 'same'},
        base: {text: statText(r.base, r.info, true), quiet: true},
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
          No stat moved {side === 'toward' ? 'toward' : 'away from'} {base} in the last {num(2 * last, 0)} matches.
        </p>
      )}
    </section>
  );
}

/** The Moving card: two stacked plain tables (toward above, away below); with no rank reading, no rank numbers, or too
 * few games in the range, keeps the h2 title and one line: where to pick a rank, or what is missing. */
export function MovingCard({m, range}: {m: ProgressMoving; range: string}): ReactElement {
  const ready = m.state === 'ready';
  const base = m.base_label || '';
  const line =
    m.state === 'no_rank'
      ? 'Pick a rank in Rank comparison to fill these lists.'
      : m.state === 'no_band'
        ? `No ${base} ${m.mode} numbers yet.`.replace(/\s+/g, ' ')
        : `The lists need ${num(m.least ?? 20, 0)} matches with a read replay ${
            range === 'last20' ? 'in the last 20 matches' : 'in this range'
          }. This range holds ${num(m.games ?? 0, 0)}.`;
  return (
    <Card
      className="pg-card pg-moving"
      id="pg-moving"
      padding={5}
      elevation="none"
      style={bandStyle(m.base_band)}
    >
      <h2 className="pg-h2" id="pg-moving-h">
        Trends
      </h2>
      {ready ? (
        <>
          <p className="pg-mv-sub" id="pg-mv-cap">
            Your last {num(m.last ?? 10, 0)} matches against the {num(m.last ?? 10, 0)} before, beside {theProgressMiddle(base)}.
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
