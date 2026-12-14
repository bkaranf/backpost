// "Stats per game" table for the Session page. One role="table" grid with a sticky Stat column,
// per-game columns (oldest left, newest right) with W/L badges and SSL-side cell tints, Session mean, and Usual.
// Opens at its left edge so Game 1 is fully visible beside the sticky Stat column; shows a short
// fade beside the sticky column when scrolled right. Styled in ui/src/surfaces/session.css.
import {useLayoutEffect, useRef, useState, type CSSProperties, type ReactElement} from 'react';
import {DASH} from '../format';

export interface PerGameColumn {
  id: string;
  result: 'W' | 'L' | null;  // null: the result is not known; no badge
  label: string;
  score: string;
}

export interface PerGameCell {
  text: string;
  side?: 'toward' | 'away' | null;
}

export interface PerGameRow {
  key: string;
  name: string;
  cells: PerGameCell[];
  mean: string;
  usual: string;
}

export interface PerGameTableProps {
  id: string;
  games: PerGameColumn[];
  rows: PerGameRow[];
}

export function PerGameTable({id, games, rows}: PerGameTableProps): ReactElement {
  const shellRef = useRef<HTMLDivElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const statRef = useRef<HTMLDivElement>(null);
  const [scrolled, setScrolled] = useState(false);
  const gamesKey = games.map(g => g.id).join(',');
  useLayoutEffect(() => {
    const el = wrapRef.current;
    if (el) {
      el.scrollLeft = 0;
      setScrolled(false);
    }
    const sync = (): void => {
      const statEl = statRef.current;
      if (statEl && shellRef.current) {
        const w = statEl.getBoundingClientRect().width || statEl.offsetWidth;
        if (w > 0) shellRef.current.style.setProperty('--pgt-stat-w', `${Math.round(w)}px`);
      }
      const wrap = wrapRef.current;
      if (wrap) {
        setScrolled(wrap.scrollLeft > 0);
      }
    };
    sync();
    if (typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(sync);
    if (statRef.current) ro.observe(statRef.current);
    if (el) ro.observe(el);
    return () => ro.disconnect();
  }, [id, gamesKey]);

  const tail = 'minmax(max-content,120px) minmax(max-content,120px)';
  const cols =
    games.length > 0
      ? `minmax(180px,240px) repeat(${games.length},minmax(max-content,1fr)) ${tail}`
      : `minmax(180px,1fr) ${tail}`;
  const style = {'--pgt-cols': cols} as CSSProperties;

  return (
    <div className="pgt-shell" ref={shellRef} data-scrolled={scrolled ? 'true' : undefined}>
      <div
        className="pgt-wrap"
        ref={wrapRef}
        data-scrolled={scrolled ? 'true' : undefined}
        onScroll={e => {
          const next = e.currentTarget.scrollLeft > 0;
          if (next !== scrolled) setScrolled(next);
        }}
      >
        <div className="pgt" id={id} role="table" aria-label="Stats per game" style={style}>
          <div className="pgt-head" role="rowgroup">
            <div className="pgt-row pgt-hrow" role="row">
              <div className="pgt-th pgt-th-stat pgt-sticky" role="columnheader" ref={statRef}>
                Stat
              </div>
            {games.map(g => (
              <div key={g.id} className="pgt-th pgt-th-game" role="columnheader" data-game={g.id}>
                {g.result ? (
                  <span className={`pgt-badge ${g.result === 'W' ? 'pgt-badge-w' : 'pgt-badge-l'}`}>{g.result}</span>
                ) : null}
                <span className="pgt-glabel">{g.label}</span>
                <span className="pgt-gscore">{g.score}</span>
              </div>
            ))}
            <div className="pgt-th pgt-th-mean" role="columnheader">
              Session mean
            </div>
            <div className="pgt-th pgt-th-usual" role="columnheader">
              Usual
            </div>
          </div>
        </div>
        <div className="pgt-body" role="rowgroup">
          {rows.map(row => (
            <div className="pgt-row pgt-brow" role="row" key={row.key} data-key={row.key}>
              <div className="pgt-name pgt-sticky" role="rowheader" title={row.name}>
                {row.name}
              </div>
              {games.map((g, i) => {
                const cell = row.cells[i];
                const side = cell?.side === 'toward' || cell?.side === 'away' ? cell.side : undefined;
                return (
                  <div
                    key={g.id}
                    className="pgt-cell pgt-game-cell"
                    role="cell"
                    data-game={g.id}
                    data-side={side}
                  >
                    {cell?.text || DASH}
                  </div>
                );
              })}
              <div className="pgt-cell pgt-mean" role="cell">
                {row.mean || DASH}
              </div>
              <div className="pgt-cell pgt-usual" role="cell">
                {row.usual || DASH}
              </div>
            </div>
          ))}
        </div>
      </div>
      </div>
      <span className="pgt-fade" aria-hidden="true" />
    </div>
  );
}
