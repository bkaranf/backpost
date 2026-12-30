// The match view's Positioning and speed tab (the old Positioning and Speed tabs on one tab; the Boost tab left, its zero-boost spans are in Overview's match flow, MatchView.tsx), drawn from
// match_detail's `positioning` and `speed` models (report_data.tab_model): the position map is React's own SVG,
// the speed bar ECharts. Each part is one section named "Positioning" or "Speed"; the model's sentence opens its hint.
// The numbers beside a chart sit in fixed columns. Every string from data is React text.
// With rank numbers, Positioning's third column and Speed's sixth read "vs <rank>" (the rank of the
// match view's "Compare with" row, d.rank.used_label) and hold the engine's difference alone (the Diff part, its side
// from the engine; side null: white). No rank numbers (casual): no such column.
import {useCallback, useEffect, useId, useState, type ReactElement} from 'react';
import {DASH, num as numText, withUnit} from '../format';
import {Chart, speedOption, trendOption, type Palette} from './MatchViewChart';
import {fullBand, num, positioningChoices, str, trendKeyItems, type MvDetail, type MvTrend} from './MatchViewModel';
import {OtherPick, Section} from './MatchViewParts';
import {VisualKey} from '../parts/VisualKey';
import {Diff} from '../parts/Diff';
import {inSentence, isLobbies, theMedian} from '../parts/lobbies';
import {sideName} from './change';
import {bandStyle} from './Highlight';

/** The rank the differences are against: its name and slug; null with no rank numbers. */
function vsRank(d: MvDetail): {label: string; slug: string} | null {
  const label = str(d.rank?.used_label);
  return d.rank && label ? {label, slug: str(d.rank.used)} : null;
}

/** The header cell "vs <rank>": "vs" in the header grey, the rank's name in its colour. */
function VsHead({label}: {label: string}): ReactElement {
  return (
    <>
      vs <span className="mv-vs-rank">{inSentence(label)}</span>
    </>
  );
}

/** A part without its data: the title says what is missing, the line why. */
function NoData({title, none}: {title: string; none: string}): ReactElement {
  return (
    <Section title={title} className="mv-stat">
      <p className="mv-hint">{none}</p>
    </Section>
  );
}

/** The model's sentence, then the fixed words: "You spent 69% of play in your own half. Each area is shaded ...". */
const hintOf = (sentence: unknown, fixed: string): string => [str(sentence).trim().replace(/\.$/, ''), fixed].filter(Boolean).join('. ');

/** One trend: its last games as a line with the reference dashed, or the wait line under five games. */
function Trend({t}: {t: MvTrend}): ReactElement {
  const build = useCallback((p: Palette) => trendOption(p, t), [t]);
  const texts = t.text ?? [];
  return (
    <li className="mv-trend trend">
      <p className="mv-trend-name">{t.label}</p>
      <p className="mv-trend-ref">{t.wait ? t.wait : fullBand(t.ref)}</p>
      {t.wait ? null : <Chart className="mv-trend-chart" label={`${t.label} over the last ${numText(num(t.n), 0)} matches: ${texts.join(', ')}`} build={build} facts={{points: (t.shown ?? []).length}} />}
    </li>
  );
}

/** A part's trends under a small "Trend" heading; none without a trend that has values. */
function Trends({trends, label}: {trends: MvTrend[] | null | undefined; label: string}): ReactElement | null {
  const rows = (trends ?? []).filter(t => (t.values ?? []).length > 0);
  if (rows.length === 0) {
    return null;
  }
  return (
    <div className="mv-pos-trends">
      <h3 className="mv-pos-trends-h">Trend</h3>
      <VisualKey label="Key: Trend" className="mv-trend-key" items={trendKeyItems(rows, isLobbies(label))} />
      <TrendList rows={rows} />
    </div>
  );
}

function TrendList({rows}: {rows: MvTrend[]}): ReactElement {
  return (
    <ul className="mv-trends trends">
      {rows.map((t, i) => (
        <Trend t={t} key={`${i}-${t.label}`} />
      ))}
    </ul>
  );
}

// ---- The position map. The pitch sideways in field units / 10 (length -512 to 512, your goal on the left;
// width -409.6 to 409.6). The engine's bins (report_fmt X_BINS x Y_BINS) are drawn as soft blurred cells clipped to
// the pitch outline on one red ramp (tokens.css --heat-1 to --heat-8); an area with no time has no fill.

const FIELD_L = 512;
const FIELD_W = 409.6;
const CORNER = 115;
const GOAL_W = 89.3;
const GOAL_D = 88;
const VX0 = -FIELD_L - GOAL_D - 4;
const VX1 = FIELD_L + GOAL_D + 4;
const VY0 = -FIELD_W - 4;
const VY1 = FIELD_W + 4;
const VW = VX1 - VX0;
const VH = VY1 - VY0;
const xPct = (x: number): number => ((x - VX0) / VW) * 100;

const pts = (list: readonly (readonly [number, number])[]): string => list.map(([x, y]) => `${x},${y}`).join(' ');
const PITCH_PTS: readonly (readonly [number, number])[] = [
  [-FIELD_L + CORNER, -FIELD_W], [FIELD_L - CORNER, -FIELD_W], [FIELD_L, -FIELD_W + CORNER],
  [FIELD_L, -GOAL_W], [FIELD_L + GOAL_D, -GOAL_W], [FIELD_L + GOAL_D, GOAL_W], [FIELD_L, GOAL_W],
  [FIELD_L, FIELD_W - CORNER], [FIELD_L - CORNER, FIELD_W], [-FIELD_L + CORNER, FIELD_W],
  [-FIELD_L, FIELD_W - CORNER], [-FIELD_L, GOAL_W], [-FIELD_L - GOAL_D, GOAL_W],
  [-FIELD_L - GOAL_D, -GOAL_W], [-FIELD_L, -GOAL_W], [-FIELD_L, -FIELD_W + CORNER],
];
const PITCH_OUTLINE = `M${PITCH_PTS.map(([x, y]) => `${x} ${y}`).join('L')}Z`;
const HALF_L_PTS: readonly (readonly [number, number])[] = [
  [0, -FIELD_W], [-FIELD_L + CORNER, -FIELD_W], [-FIELD_L, -FIELD_W + CORNER], [-FIELD_L, -GOAL_W],
  [-FIELD_L - GOAL_D, -GOAL_W], [-FIELD_L - GOAL_D, GOAL_W], [-FIELD_L, GOAL_W],
  [-FIELD_L, FIELD_W - CORNER], [-FIELD_L + CORNER, FIELD_W], [0, FIELD_W],
];
const HALF_L = pts(HALF_L_PTS);
const HALF_R = pts(HALF_L_PTS.map(([x, y]) => [-x, y] as const));

/** The steps of the heat ramp (tokens.css --heat-1 to --heat-8). */
export const HEAT_STEPS = 8;
/** The curve's power: above 1 keeps the top steps for the busiest areas. */
const GAMMA = 2.5;

const curve = (at: number): number => at ** GAMMA;
const atOf = (secs: number, top: number): number =>
  !(secs > 0) || !(top > 0) ? 0 : Math.min(1, Math.log1p(secs) / Math.log1p(top));
const stepAt = (at: number): number => (at > 0 ? Math.max(1, Math.ceil(curve(at) * HEAT_STEPS)) : 0);

/** A cell's ramp step, 0 (no time: no fill) to HEAT_STEPS (the most seconds in one cell). */
export function stepOf(secs: number, top: number): number {
  return stepAt(atOf(secs, top));
}

const heat = (step: number): string => `var(--heat-${step})`;

function PitchMap({
  cells,
  nx,
  ny,
  top,
  whose,
  whoKey,
  ownSide,
  oppSide,
  thirds,
}: {
  cells: [number, number, number][];
  nx: number;
  ny: number;
  top: number;
  whose: string;
  whoKey: string;
  ownSide: '' | 'blue' | 'orange';
  oppSide: '' | 'blue' | 'orange';
  thirds?: {defensive?: number; neutral?: number; offensive?: number} | null;
}): ReactElement {
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const dx = (FIELD_L * 2) / ny;
  const dy = (FIELD_W * 2) / nx;
  const leftCls = ownSide ? `mv-map-half mv-map-${ownSide}` : 'mv-map-half';
  const rightCls = oppSide ? `mv-map-half mv-map-${oppSide}` : 'mv-map-half';
  const baseLabel = whose === 'You' ? 'Your time on the pitch, your goal on the left' : `Time on the pitch for ${whose}, your goal on the left`;
  const thirdsText = thirds
    ? `: ${numText(thirds.defensive, 0)}% defensive third, ${numText(thirds.neutral, 0)}% neutral third, ${numText(thirds.offensive, 0)}% offensive third`
    : '';
  return (
    <div
      id="ps-chart"
      className="mv-chart mv-heat"
      role="img"
      aria-label={`${baseLabel}${thirdsText}`}
      data-chart=""
      data-who={whoKey}
      data-cells={String(cells.length)}
    >
      <svg viewBox={`${VX0} ${VY0} ${VW} ${VH}`} preserveAspectRatio="xMidYMid meet">
        <defs>
          <clipPath id={`${uid}-clip`}>
            <path d={PITCH_OUTLINE} />
          </clipPath>
          <filter
            id={`${uid}-blur`}
            filterUnits="userSpaceOnUse"
            x={-FIELD_L - GOAL_D}
            y={-FIELD_W}
            width={(FIELD_L + GOAL_D) * 2}
            height={FIELD_W * 2}
          >
            <feGaussianBlur stdDeviation={dx * 0.85} edgeMode="duplicate" />
          </filter>
        </defs>
        <path className="mv-map-ground" d={PITCH_OUTLINE} />
        <g clipPath={`url(#${uid}-clip)`}>
          <g filter={`url(#${uid}-blur)`}>
            {cells.map(([xi, yi, secs], i) => {
              const step = stepOf(num(secs), top);
              const x = -FIELD_L + num(yi) * dx;
              const y = -FIELD_W + num(xi) * dy;
              return (
                <path
                  className="mv-map-cell"
                  d={`M${x} ${y}h${dx}v${dy}h${-dx}Z`}
                  style={{fill: step > 0 ? heat(step) : 'none'}}
                  data-step={String(step)}
                  key={`${i}-${xi}-${yi}`}
                />
              );
            })}
          </g>
        </g>
        <g className="mv-map-lines" aria-hidden="true">
          <polyline className={leftCls} points={HALF_L} />
          <polyline className={rightCls} points={HALF_R} />
          <line className="mv-map-mid" x1="0" y1={-FIELD_W} x2="0" y2={FIELD_W} />
          <line className="mv-map-third" x1={-FIELD_L / 3} y1={-FIELD_W} x2={-FIELD_L / 3} y2={FIELD_W} />
          <line className="mv-map-third" x1={FIELD_L / 3} y1={-FIELD_W} x2={FIELD_L / 3} y2={FIELD_W} />
        </g>
      </svg>
    </div>
  );
}

export function Positioning({d, none, gameId}: {d: MvDetail; none: string; gameId?: number | null}): ReactElement {
  const matchKey = gameId ?? d.game_id ?? null;
  const [pick, setPick] = useState<{game: unknown; key: string}>(() => ({game: matchKey, key: 'you'}));
  useEffect(() => setPick(was => (was.game === matchKey ? was : {game: matchKey, key: 'you'})), [matchKey]);
  const p = d.positioning ?? {};
  const ownCells = p.heat_cells ?? [];
  const nx = num(p.x_bins) > 0 ? num(p.x_bins) : 12;
  const ny = num(p.y_bins) > 0 ? num(p.y_bins) : 16;
  const choices = positioningChoices(d);
  const activeKey = pick.game === matchKey ? pick.key : 'you';
  const active = choices.entries.find(e => e.key === activeKey) ?? choices.entries[0]!;
  if (ownCells.length === 0 && active.cells.length === 0) {
    return <NoData title={str(p.title) || 'Positioning not available'} none={none} />;
  }
  const rows = p.rows ?? [];
  const vs = vsRank(d);
  const withVs = !!vs && rows.some(row => str(row.diff_text) !== '');
  const oppPick = active.side !== '' && active.side === choices.oppSide;
  let posTitle: unknown = fullBand(p.title);
  if (active.key !== 'you') {
    const total = active.cells.reduce((sum, cell) => sum + num(cell[2]), 0);
    const ownHalf = active.cells.reduce(
      (sum, cell) => sum + ((oppPick ? num(cell[1]) >= ny / 2 : num(cell[1]) < ny / 2) ? num(cell[2]) : 0),
      0,
    );
    if (total > 0) {
      const pct = Math.round((ownHalf / total) * 100);
      posTitle =
        active.key === 'team:own'
          ? `Your team spent ${pct}% of play in your own half`
          : `${active.name} spent ${pct}% of play in their own half`;
    } else {
      posTitle = '';
    }
  }
  return (
    <Section
      title="Positioning"
      className="mv-stat mv-pos-card"
      hint={hintOf(posTitle, 'Each area is shaded by the seconds spent there.')}
    >
      <div className="mv-pos-heat">
        <div className="mv-pos-bar">
          {choices.youOnly ? (
            <span id="ps-other" className="mv-pos-only">
              {active.side ? <i className={`mv-dot mv-bg-${active.side}`} aria-hidden="true" /> : null}
              <span>{active.name}</span>
            </span>
          ) : (
            <OtherPick
              idPrefix="ps"
              className="mv-pos-pick"
              popClass="mv-pos-pop"
              listLabel="Whose positioning"
              placeholder="You"
              pressable={false}
              titled
              names={choices.entries.map(e => ({
                key: e.key,
                name: e.name,
                side: e.side,
                dividerBefore: e.dividerBefore,
              }))}
              picked={active.key}
              onPick={key => setPick({game: matchKey, key})}
            />
          )}
          <p className="mv-pos-key" aria-hidden="true">
            <span>Less time</span>
            <i className="mv-pos-ramp" />
            <span>More time</span>
          </p>
        </div>
        {active.thirds ? (
          <div className="mv-pos-thirds" id="ps-thirds">
            <span style={{left: `${xPct((-2 * FIELD_L) / 3)}%`}}>
              {oppPick ? 'Offensive' : 'Defensive'}{' '}
              <span className="mv-pos-pct">
                {numText(oppPick ? active.thirds.offensive : active.thirds.defensive, 0)}%
              </span>
            </span>
            <span style={{left: `${xPct(0)}%`}}>
              Neutral <span className="mv-pos-pct">{numText(active.thirds.neutral, 0)}%</span>
            </span>
            <span style={{left: `${xPct((2 * FIELD_L) / 3)}%`}}>
              {oppPick ? 'Defensive' : 'Offensive'}{' '}
              <span className="mv-pos-pct">
                {numText(oppPick ? active.thirds.defensive : active.thirds.offensive, 0)}%
              </span>
            </span>
          </div>
        ) : null}
        <PitchMap
          cells={active.cells}
          nx={nx}
          ny={ny}
          top={active.max}
          whose={active.name}
          whoKey={active.key}
          ownSide={choices.ownSide}
          oppSide={choices.oppSide}
          thirds={active.thirds}
        />
        <p className="mv-pos-ends">
          <span>Your goal</span>
          <span>Their goal</span>
        </p>
      </div>
      {rows.length > 0 ? (
        <table className={withVs ? 'mv-kv kv mv-kv-vs' : 'mv-kv kv'} style={withVs ? bandStyle(vs.slug) : undefined}>
          <thead>
            <tr>
              <th scope="col">Stat</th>
              <th scope="col">You</th>
              {withVs ? (
                <th scope="col">
                  <VsHead label={vs.label} />
                </th>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={`${i}-${row.label}`}>
                <th scope="row">{row.label}</th>
                <td className="mv-kv-v">{row.value}</td>
                {withVs ? (
                  <td className="mv-kv-d">
                    <Diff text={row.diff_text} side={sideName(row.side)} against={theMedian(vs.label)} />
                  </td>
                ) : null}
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      <Trends trends={p.trends} label={vs?.label ?? ''} />
    </Section>
  );
}

export function Speed({d, none}: {d: MvDetail; none: string}): ReactElement {
  const sp = d.speed ?? {};
  const bars = sp.bars ?? [];
  const build = useCallback((pal: Palette) => speedOption(pal, bars), [bars]);
  if (bars.length === 0) {
    return <NoData title={str(sp.title) || 'Speed not available'} none={none} />;
  }
  const vs = vsRank(d);
  const withVs = !!vs && bars.some(bar => str(bar.diff_text) !== '');
  return (
    <Section title="Speed" className="mv-stat" hint={hintOf(sp.title, 'Share of tracked play by speed.')}>
      <Chart id="sp-chart" className="mv-speed-chart" label={`Share of tracked play by speed: ${bars.map(bar => `${bar.name} ${bar.pct}`).join(', ')}`} build={build} facts={{bars: bars.length}} />
      <div className="mv-speed-list">
        {withVs ? (
          // each difference speaks its rank in its own aria-label
          <div className="mv-speed-head" aria-hidden="true" style={bandStyle(vs.slug)}>
            <span>Time</span>
            <span>You</span>
            <span>
              <VsHead label={vs.label} />
            </span>
          </div>
        ) : null}
        <ul className={withVs ? 'mv-speed-key key mv-speed-vs' : 'mv-speed-key key'}>
          {bars.map((bar, i) => (
            <li key={`${i}-${bar.name}`}>
              <i className={`mv-swatch mv-speed-${i + 1}`} />
              <span className="mv-speed-name">{bar.name}</span>
              <span className="mv-speed-range">{bar.range}</span>
              <span className="mv-speed-secs">{withUnit(numText(num(bar.secs), 0), 's')}</span>
              <span className="mv-speed-pct">{bar.pct}</span>
              {withVs ? (
                str(bar.diff_text) ? (
                  <Diff className="mv-speed-diff" text={bar.diff_text} side={sideName(bar.side)} against={theMedian(vs.label)} />
                ) : (
                  <span className="mv-speed-diff mv-speed-none" role="img" aria-label="No baseline to compare">
                    {DASH}
                  </span>
                )
              ) : null}
            </li>
          ))}
        </ul>
      </div>
      <Trends trends={sp.trends} label={vs?.label ?? ''} />
    </Section>
  );
}
