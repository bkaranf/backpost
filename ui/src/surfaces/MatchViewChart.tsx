// The match view's charts: ECharts, drawn as SVG inside a React-owned box. Only the parts used are bundled
// (line, bar; grid, mark line, mark area, tooltip). A chart never animates: it reports state. The position map is
// not ECharts (MatchViewStats.tsx draws it as React's own SVG).
// ECharts is not in app.js: it is chart.js (ui/src/chart-entry.ts), loaded once, when a match opens (prepareCharts)
// or else by the first chart that shows. The box is drawn at once in its stylesheet size and ECharts draws into it
// when chart.js has run, so nothing moves; every later chart has the engine at once. This file imports ECharts'
// types only: a value import would put it back.
// Colours are the theme's tokens, read from the box once (ECharts needs a colour value, not a var()). So is the
// one type size a chart writes (the caption step, --fs-caption): no px size here.
// Tooltips are drawn by ECharts inside the chart (rich text), never as markup.
import {useEffect, useRef, useState, type CSSProperties, type ReactElement} from 'react';
import type {EChartsCoreOption, EChartsType} from 'echarts/core';
import type {ChartEngine} from '../chart-entry';
import {num as numText, withUnit} from '../format';
import {clockOf, num, teamOf} from './MatchViewModel';
export {trendOption} from './MatchViewModel';

/** chart.js, beside the bundle this file runs in (app.js; the check tools' smoke.js), read while that script runs:
 * document.currentScript is null later. Same folder and origin as the bundle: a local file, no network. */
const ENGINE_URL = (() => {
  const script = typeof document === 'undefined' ? null : document.currentScript;
  return script instanceof HTMLScriptElement && script.src ? new URL('chart.js', script.src).href : null;
})();

let engineLoad: Promise<ChartEngine> | null = null;

/** The chart engine: chart.js is loaded once, by the first one that asks. A load that fails is forgotten (its script
 * tag leaves), so the next chart that shows (another tab or match) tries again. The fault names the file, not its full
 * address: it goes to the console, and the install folder holds the Windows user name. */
function loadEngine(): Promise<ChartEngine> {
  const ready = window.backpostChartEngine;
  if (ready) {
    return Promise.resolve(ready);
  }
  if (!engineLoad) {
    const load = new Promise<ChartEngine>((resolve, reject) => {
      if (!ENGINE_URL) {
        reject(new Error('the chart engine has no address: the bundle did not run from a script file'));
        return;
      }
      const tag = document.createElement('script');
      tag.src = ENGINE_URL;
      tag.addEventListener('load', () => {
        const engine = window.backpostChartEngine;
        if (engine) {
          resolve(engine);
        } else {
          tag.remove();
          reject(new Error('chart.js ran but set no chart engine'));
        }
      });
      tag.addEventListener('error', () => {
        tag.remove();
        reject(new Error('chart.js did not load'));
      });
      document.head.appendChild(tag);
    });
    engineLoad = load;
    load.catch(() => {
      engineLoad = null;  // the chart that asked shows the fault (Chart below); a later chart tries again
    });
  }
  return engineLoad;
}

/** Loads the chart engine ahead of the charts: MatchView calls it when a match opens, so chart.js loads while the
 * match's answer is on the way and its charts draw at once. A load that fails is the fault of the next chart that
 * asks (the load promise carries its own catch above, so nothing is left unhandled here). */
export function prepareCharts(): void {
  void loadEngine();
}

/** The colours a chart uses, each one a token of the surface, and the caption size in px. */
export interface Palette {
  text: string;
  quiet: string;
  line: string;
  strong: string;
  card: string;
  surface: string;
  /** The speed ramp, light = fast (match-view.css --mv-speed-*). */
  slow: string;
  fast: string;
  supersonic: string;
  blue: string;
  orange: string;
  font: string;
  /** The caption step of the type scale (--fs-caption, px), the size of a chart's words; undefined when the token
   * cannot be read (ECharts then uses its own size). */
  caption: number | undefined;
}

const TOKENS: Record<Exclude<keyof Palette, 'font' | 'caption'>, string> = {
  text: '--color-text-primary',
  quiet: '--color-text-secondary',
  line: '--color-border',
  strong: '--color-border-emphasized',
  card: '--color-background-card',
  surface: '--color-background-surface',
  slow: '--mv-speed-slow',
  fast: '--mv-speed-fast',
  supersonic: '--mv-speed-super',
  blue: '--team-blue',
  orange: '--team-orange',
};

let cached: Palette | null = null;

/**
 * Each token as an rgba() value: a probe inside the chart's own box takes the token as its colour and a 1 px
 * off-screen canvas reads what that colour paints. The probe is the one element this file makes by hand in a chart
 * (loadEngine's script tag goes in the page head); it holds no text and is removed again. The caption size is the
 * token's value on the box.
 */
function palette(box: HTMLElement): Palette {
  if (cached) {
    return cached;
  }
  const probe = box.ownerDocument.createElement('span');
  probe.style.display = 'none';
  box.appendChild(probe);
  const ctx = typeof OffscreenCanvas === 'undefined' ? null : new OffscreenCanvas(1, 1).getContext('2d', {willReadFrequently: true});
  const out: Record<string, string> = {};
  for (const [name, token] of Object.entries(TOKENS)) {
    probe.style.color = `var(${token})`;
    const css = getComputedStyle(probe).color;
    out[name] = css;
    if (ctx) {
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = css;
      ctx.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
      out[name] = `rgba(${r},${g},${b},${Math.round(((a ?? 255) / 255) * 100) / 100})`;
    }
  }
  const style = getComputedStyle(box);
  const caption = parseFloat(style.getPropertyValue('--fs-caption'));
  box.removeChild(probe);
  cached = {...(out as Omit<Palette, 'font' | 'caption'>), font: style.fontFamily, caption: Number.isFinite(caption) && caption > 0 ? caption : undefined};
  return cached;
}

interface ChartProps {
  id?: string;
  className?: string;
  /** What the chart says, for a screen reader. */
  label: string;
  /** Builds the option from the palette. Keep it stable (useCallback): a new function redraws the chart. */
  build(p: Palette): EChartsCoreOption;
  style?: CSSProperties;
  /** Facts about the drawing for the page checks (data-points="300"). */
  facts?: Record<string, string | number>;
}

/** One ECharts drawing in a box whose size the stylesheet sets; it follows the box when the window changes. A chart
 * takes no click: its hover shows the value under the pointer (the tooltip; on the match flow also BoostChart's line).
 * The box is drawn at once; the drawing comes when the engine is there (the first chart that shows loads it). A failed
 * engine load, init, or draw shows an inline "Chart unavailable." message so the match numbers stay visible. */
export function Chart({id, className, label, build, style, facts}: ChartProps): ReactElement {
  const box = useRef<HTMLDivElement>(null);
  const chart = useRef<EChartsType | null>(null);
  const logged = useRef(false);
  const [engine, setEngine] = useState<ChartEngine | null>(() => window.backpostChartEngine ?? null);
  const [fault, setFault] = useState<unknown>(null);
  useEffect(() => {
    if (engine) {
      return undefined;
    }
    let live = true;
    loadEngine().then(
      got => live && setEngine(got),
      (error: unknown) => live && setFault(error ?? new Error('the chart engine did not load')),
    );
    return () => {
      live = false;
    };
  }, [engine]);
  useEffect(() => {
    const el = box.current;
    if (!el || !engine || fault !== null) {
      return undefined;
    }
    let made: EChartsType | null = null;
    let watch: ResizeObserver | null = null;
    try {
      made = engine.init(el, null, {renderer: 'svg'});
      chart.current = made;
      watch = new ResizeObserver(() => {
        try {
          made?.resize();
        } catch (err) {
          setFault(err ?? new Error('chart resize failed'));
        }
      });
      watch.observe(el);
    } catch (err) {
      setFault(err ?? new Error('chart init failed'));
      return undefined;
    }
    return () => {
      watch?.disconnect();
      try {
        made?.dispose();
      } catch (err) {
        // This runs while the chart goes away, so there is no box left to show the fault in: it goes to the log
        console.error('MatchViewChart dispose fault:', err);
      }
      chart.current = null;
    };
  }, [engine, fault]);
  useEffect(() => {
    const el = box.current;
    if (el && chart.current && fault === null) {
      try {
        chart.current.setOption({animation: false, ...build(palette(el))}, true);
      } catch (err) {
        setFault(err ?? new Error('chart draw failed'));
      }
    }
  }, [build, engine, fault]);
  useEffect(() => {
    if (fault !== null && !logged.current) {
      logged.current = true;
      console.error('MatchViewChart fault:', fault);
    }
  }, [fault]);
  if (fault !== null) {
    return (
      <div id={id} className={`mv-chart mv-chart-error${className ? ` ${className}` : ''}`} role="status" style={style}>
        Chart unavailable.
      </div>
    );
  }
  const data = Object.fromEntries(Object.entries(facts ?? {}).map(([name, value]) => [`data-${name}`, String(value)]));
  return <div id={id} className={`mv-chart${className ? ` ${className}` : ''}`} role="img" aria-label={label} data-chart="" style={style} ref={box} {...data} />;
}

const tooltip = (p: Palette): object => ({
  renderMode: 'richText',
  confine: true,
  backgroundColor: p.surface,
  borderColor: p.strong,
  borderWidth: 1,
  padding: [6, 8],
  textStyle: {color: p.text, fontFamily: p.font, fontSize: p.caption},
});

export interface BoostMark {
  s: number;
  team?: unknown;
}

/**
 * Boost held (0 to 100) over the match clock, one mark per goal in its team's colour. `zero`: the spans on empty
 * boost, shaded. `area`: the line is filled down to zero. The hover cue: the clock with the
 * boost at the pointer; no axis line of the chart's own (it shows at once): MatchViewParts.tsx BoostChart draws the
 * 1 px guide line, which fades in. `word` names the value in the tooltip ("average boost" for a team's line).
 */
export function boostOption(p: Palette, series: [number, number | null][], length: number, goals: BoostMark[], zero: [number, number][] | null, area: boolean, word = 'boost'): EChartsCoreOption {
  const marks = goals.map(g => ({xAxis: num(g.s), lineStyle: {color: teamOf(g.team) === 'orange' ? p.orange : p.blue, width: 3, type: 'solid'}}));
  return {
    grid: {left: 0, right: 0, top: 4, bottom: 2},
    xAxis: {type: 'value', min: 0, max: Math.max(num(length), 1), show: false},
    yAxis: {type: 'value', min: 0, max: 100, interval: 50, axisLabel: {show: false}, axisLine: {show: false}, axisTick: {show: false}, splitLine: {lineStyle: {color: p.line, width: 1}}},
    tooltip: {
      ...tooltip(p),
      trigger: 'axis',
      axisPointer: {type: 'none'},
      formatter: (items: unknown): string => {
        const first = (Array.isArray(items) ? items[0] : items) as {value?: [number, number | null]} | undefined;
        const value = first?.value;
        return value && value[1] != null ? `${clockOf(value[0])}   ${word} ${numText(value[1], 0)}` : '';
      },
    },
    series: [
      {
        type: 'line',
        data: series.map(point => [num(point[0]), point[1] == null ? null : num(point[1])]),
        showSymbol: false,
        connectNulls: false,
        silent: true,
        lineStyle: {color: p.quiet, width: 1.5, join: 'round'},
        itemStyle: {color: p.quiet},
        areaStyle: area ? {color: p.quiet, opacity: 0.16} : undefined,
        markArea: zero && zero.length > 0 ? {silent: true, itemStyle: {color: '#676F82', opacity: 1}, data: zero.map(span => [{xAxis: num(span[0])}, {xAxis: num(span[1])}])} : undefined,
        markLine: {silent: true, symbol: 'none', label: {show: false}, data: marks},
      },
    ],
  };
}

/** The share of tracked play slow, fast and supersonic: one bar of three parts in the grey ramp
 * (light = fast). Each part has a 1 px edge in the card colour, so two parts stand 2 px apart. */
export function speedOption(p: Palette, bars: {name: string; range: string; secs?: number; share?: number; pct: string}[]): EChartsCoreOption {
  const colours = [p.slow, p.fast, p.supersonic];
  return {
    grid: {left: 0, right: 0, top: 0, bottom: 0},
    xAxis: {type: 'value', min: 0, max: 100, show: false},
    yAxis: {type: 'category', data: [''], show: false},
    tooltip: {
      ...tooltip(p),
      trigger: 'item',
      formatter: (item: unknown): string => {
        const bar = bars[num((item as {seriesIndex?: number}).seriesIndex)];
        return bar ? `${bar.pct} ${bar.name.toLowerCase()}, ${bar.range}, ${withUnit(numText(num(bar.secs), 0), 's')}` : '';
      },
    },
    series: bars.map((bar, i) => ({
      type: 'bar',
      stack: 'speed',
      name: bar.name,
      data: [num(bar.share)],
      barWidth: '100%',
      barMinHeight: num(bar.share) > 0 ? 2 : 0,
      itemStyle: {color: colours[i % colours.length], borderColor: p.card, borderWidth: 1},
      emphasis: {disabled: true},
    })),
  };
}
