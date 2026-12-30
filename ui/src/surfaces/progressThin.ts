// The engine thins a long per-game series to MAX_POINTS points (backpost/progress.py _thin: evenly picked, the
// newest always kept, plus the line's lowest and highest point). The chart readout names a point by its game in the
// full series, so the page repeats the same pick here. tests/test_progress_page.py compares this module in Node with
// progress._thin.

/** progress.MAX_POINTS. */
export const MAX_POINTS = 400;

/**
 * The index in the full series of each of the `kept` points the engine sent, for a series of `full` points before
 * thinning; `keep` holds the indexes the engine kept beside the even pick. A series that was not thinned (or a count
 * that does not fit the thinning) maps each point to itself.
 */
export function fullIndex(kept: number, full: number | null | undefined, keep: number[] = []): number[] {
  const same = Array.from({length: Math.max(0, kept)}, (_, i) => i);
  if (typeof full !== 'number' || !Number.isInteger(full) || full <= MAX_POINTS) {
    return same;
  }
  const step = full / MAX_POINTS;
  const picked = new Set<number>(keep);
  for (let i = 0; i < MAX_POINTS; i++) {
    picked.add(full - 1 - Math.floor(i * step));
  }
  const out = [...picked].sort((a, b) => a - b);
  return out.length === kept ? out : same;
}

/**
 * The mean of each of the `count` drawn games, null for a game without one. The engine sends the means of the newest
 * drawn games, one a game: only the first games of a history have none. Matched by place, because two games can hold
 * the same time.
 */
export function alignedMeans(count: number, rolling: [number, number][]): (number | null)[] {
  const skip = count - rolling.length;
  return Array.from({length: count}, (_, i) => rolling[i - skip]?.[1] ?? null);
}
