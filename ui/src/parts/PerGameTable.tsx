// "Stats per match" table for the Session page. One role="table" grid with sticky Stat, Mean and (when showUsual
// is true) Usual columns, then per-game columns (oldest left, newest right) with W/L badges and target-side tints.
// Opens at its left edge so Match 1 is fully visible beside the sticky columns; shows a short fade beside the last
// sticky column when scrolled right. Styled in ui/src/surfaces/session.css.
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
  /** The team size, for the table's spoken name when the page draws one table per team size. */
  mode?: string;
  games: PerGameColumn[];
  rows: PerGameRow[];
  /** Draws the sticky Usual column when true; omits it when false (fewer than 10 earlier matches or no usual values). */
  showUsual: boolean;
}

export function PerGameTable({id, mode, games, rows, showUsual}: PerGameTableProps): ReactElement {
  const shellRef = useRef<HTMLDivElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const statRef = useRef<HTMLDivElement>(null);
  const meanRef = useRef<HTMLDivElement>(null);
  const usualRef = useRef<HTMLDivElement>(null);
  const [scrolled, setScrolled] = useState(false);
  const gamesKey = games.map(g => g.id).join(',');
  useLayoutEffect(() => {
    const el = wrapRef.current;
    const sync = (): void => {
      const statW = statRef.current ? Math.round(statRef.current.getBoundingClientRect().width || statRef.current.offsetWidth) : 0;
      const meanW = meanRef.current ? Math.round(meanRef.current.getBoundingClientRect().width || meanRef.current.offsetWidth) : 0;
      const usualW = usualRef.current ? Math.round(usualRef.current.getBoundingClientRect().width || usualRef.current.offsetWidth) : 0;
      if (shellRef.current) {
        if (statW > 0) shellRef.current.style.setProperty('--pgt-stat-w', `${statW}px`);
        if (meanW > 0) shellRef.current.style.setProperty('--pgt-mean-w', `${meanW}px`);
        if (statW + meanW + usualW > 0) {
          shellRef.current.style.setProperty('--pgt-sticky-w', `${statW + meanW + usualW}px`);
        }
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
    if (meanRef.current) ro.observe(meanRef.current);
    if (usualRef.current) ro.observe(usualRef.current);
    if (el) ro.observe(el);
    return () => ro.disconnect();
  }, [id, gamesKey, showUsual]);

  const lead = showUsual ? 'minmax(max-content,80px) minmax(max-content,80px)' : 'minmax(max-content,80px)';
  const cols =
    games.length > 0
      ? `minmax(160px,220px) ${lead} repeat(${games.length},minmax(max-content,1fr))`
      : `minmax(180px,1fr) ${lead}`;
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
        <div className={showUsual ? 'pgt' : 'pgt pgt-no-usual'} id={id} role="table" aria-label={mode ? `${mode} stats per match` : 'Stats per match'} style={style}>
          <div className="pgt-head" role="rowgroup">
            <div className="pgt-row pgt-hrow" role="row">
              <div className="pgt-th pgt-th-stat pgt-sticky" role="columnheader" ref={statRef}>
                Stat
              </div>
              <div className="pgt-th pgt-th-mean pgt-sticky-mean" role="columnheader" ref={meanRef}>
                Mean
              </div>
              {showUsual ? (
                <div className="pgt-th pgt-th-usual pgt-sticky-usual" role="columnheader" ref={usualRef}>
                  Usual
                </div>
              ) : null}
              {games.map(g => (
                <div key={g.id} className="pgt-th pgt-th-game" role="columnheader" data-game={g.id}>
                  {g.result ? (
                    <span className={`pgt-badge ${g.result === 'W' ? 'pgt-badge-w' : 'pgt-badge-l'}`}>{g.result}</span>
                  ) : null}
                  <span className="pgt-glabel">{g.label}</span>
                  <span className="pgt-gscore">{g.score}</span>
                </div>
              ))}
            </div>
          </div>
          <div className="pgt-body" role="rowgroup">
            {rows.map(row => (
              <div className="pgt-row pgt-brow" role="row" key={row.key} data-key={row.key}>
                <div className="pgt-name pgt-sticky" role="rowheader" title={row.name}>
                  {row.name}
                </div>
                <div className="pgt-cell pgt-mean pgt-sticky-mean" role="cell">
                  {row.mean || DASH}
                </div>
                {showUsual ? (
                  <div className="pgt-cell pgt-usual pgt-sticky-usual" role="cell">
                    {row.usual || DASH}
                  </div>
                ) : null}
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
              </div>
            ))}
          </div>
        </div>
      </div>
      <span className="pgt-fade" aria-hidden="true" />
    </div>
  );
}
