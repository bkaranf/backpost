// The engine thins a long per-game series to MAX_POINTS points (backpost/progress.py _thin: evenly picked, the
// newest always kept). The chart readout names a point by its game in the full series, so the page repeats the same
// pick here. No React and no css: tests/test_progress_page_slow.py runs this file in node against progress._thin.

/** progress.MAX_POINTS. */
export const MAX_POINTS = 400;

/**
 * The index in the full series of each of the `kept` points the engine sent, for a series of `full` points before
 * thinning. A series that was not thinned (or a count that does not fit the thinning) maps each point to itself.
 */
export function fullIndex(kept: number, full: number | null | undefined): number[] {
  const same = Array.from({length: Math.max(0, kept)}, (_, i) => i);
  if (typeof full !== 'number' || !Number.isInteger(full) || full <= MAX_POINTS || kept !== MAX_POINTS) {
    return same;
  }
  const step = full / MAX_POINTS;
  const keep = new Set<number>();
  for (let i = 0; i < MAX_POINTS; i++) {
    keep.add(full - 1 - Math.floor(i * step));
  }
  const out = [...keep].sort((a, b) => a - b);
  return out.length === kept ? out : same;
}
