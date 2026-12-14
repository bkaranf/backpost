// "Your last 10" as a small trend line of the player's last N games for one stat, oldest to
// newest, this game marked (the last point, backpost/report.py last_series), and a dashed average line across it that
// carries the average as the row showed it ("2.6", "71%"). The line is drawn on a scale centred on the average, so the
// average line sits mid-height and its label beside it. Plain inline SVG; the label is real text.
import type {ReactElement} from 'react';

export interface Trend {
  /** The known points: slot index (0 = oldest) and value. */
  points: [number, number][];
  slots: number;
  mean: number;
  /** True when the newest slot (this game) has a value. */
  thisGame: boolean;
}

/** The trend of a row's last_series and last_mean, or null when there is no trend to draw (an older report, a
 * malformed field, or fewer than 2 earlier games with a value): the caller then shows the number alone. */
export function trendOf(series: unknown, mean: unknown): Trend | null {
  if (!Array.isArray(series) || series.length < 2 || typeof mean !== 'number' || !Number.isFinite(mean)) return null;
  const points: [number, number][] = [];
  series.forEach((value, i) => {
    if (typeof value === 'number' && Number.isFinite(value)) points.push([i, value]);
  });
  const last = series.length - 1;
  const earlier = points.filter(([i]) => i < last).length;
  if (earlier < 2) return null;
  return {points, slots: series.length, mean, thisGame: points.some(([i]) => i === last)};
}

export function LastTrend({
  trend,
  label,
  aria,
  width,
  height,
  className = 'trend',
}: {
  trend: Trend;
  label: string;
  aria: string;
  width: number;
  height: number;
  className?: string;
}): ReactElement {
  const pad = 4;
  const mid = height / 2;
  const spread = Math.max(...trend.points.map(([, v]) => Math.abs(v - trend.mean))) || 1;
  const x = (i: number) => pad + (trend.slots > 1 ? (i / (trend.slots - 1)) * (width - 2 * pad) : 0);
  const y = (v: number) => mid - ((v - trend.mean) / spread) * (mid - pad);
  const path = trend.points.map(([i, v]) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  const last = trend.points[trend.points.length - 1];
  return (
    <span className={className} role="img" aria-label={aria}>
      <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} aria-hidden="true" data-trend-slots={trend.slots}>
        <line className="avg" x1={0} x2={width} y1={mid} y2={mid} />
        <polyline className="series" points={path} />
        {trend.thisGame ? <circle className="this" cx={x(last[0])} cy={y(last[1])} r={3.5} /> : null}
      </svg>
      <span className="trend-n num">{label}</span>
    </span>
  );
}
