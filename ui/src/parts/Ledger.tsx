// Shared Ledger part: a role="table" CSS grid for stat comparison ledgers ("You and <rank>" on Progress,
// Session stat ledger on Session). Tokens only; styles in ledger.css scoped under :where([data-ui-surface]).
import type {CSSProperties, ReactElement} from 'react';
import {DASH} from '../format';
import './ledger.css';

export type LedgerTone = 'toward' | 'away' | 'same' | 'none';

export interface LedgerCell {
  text: string;
  tone?: LedgerTone;
  strong?: boolean;
  big?: boolean;
  quiet?: boolean;
  word?: string;
}

export interface LedgerColumn {
  key: string;
  head: string;
  width?: string;
  colour?: 'rank' | 'ssl';
}

export interface LedgerRow {
  key: string;
  name: string;
  title?: string;
  cells: Record<string, LedgerCell | null>;
}

export interface LedgerProps {
  id: string;
  label: string;
  columns: LedgerColumn[];
  rows: LedgerRow[];
  rowHeight: 48 | 52;
  busy?: boolean;
  even?: boolean;
}

function cellClasses(cell: LedgerCell): string {
  const cls = ['lg-cell'];
  if (cell.strong) {
    cls.push('lg-strong');
  }
  if (cell.big) {
    cls.push('lg-big');
  }
  if (cell.quiet) {
    cls.push('lg-quiet');
  }
  if (cell.tone) {
    cls.push(`lg-tone-${cell.tone}`);
  }
  return cls.join(' ');
}

export function Ledger({id, label, columns, rows, rowHeight, busy, even}: LedgerProps): ReactElement {
  const cols = even
    ? `repeat(${columns.length + 1},minmax(0,1fr))`
    : `minmax(0,1fr) ${columns.map(c => c.width ?? '1fr').join(' ')}`;
  const style = {'--lg-cols': cols, '--lg-row-h': `${rowHeight}px`} as CSSProperties;
  return (
    <div
      className={even ? 'lg lg-even' : 'lg'}
      id={id}
      role="table"
      aria-label={label}
      aria-busy={busy ? true : undefined}
      style={style}
    >
      <div className="lg-head" role="rowgroup">
        <div className="lg-row lg-hrow" role="row">
          <div className="lg-th lg-th-stat" role="columnheader">
            Stat
          </div>
          {columns.map(col => (
            <div
              key={col.key}
              className={`lg-th${col.colour ? ` lg-col-${col.colour}` : ''}`}
              role="columnheader"
              data-col={col.key}
            >
              {col.head}
            </div>
          ))}
        </div>
      </div>
      <div className="lg-body" role="rowgroup">
        {rows.map(row => (
          <div className="lg-row lg-brow" role="row" key={row.key} data-key={row.key}>
            <div className="lg-name" role="rowheader" title={row.title ?? row.name}>
              {row.name}
            </div>
            {columns.map(col => {
              const cell = row.cells[col.key] ?? null;
              if (!cell) {
                return (
                  <div key={col.key} className="lg-cell lg-quiet" role="cell" data-col={col.key}>
                    {DASH}
                  </div>
                );
              }
              return (
                <div key={col.key} className={cellClasses(cell)} role="cell" data-col={col.key}>
                  {cell.word ? <span className="lg-word">{cell.word}</span> : null}
                  <span className="lg-val">{cell.text}</span>
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
}
