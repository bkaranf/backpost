// The chart engine's bundle entry: the ECharts parts the match view's charts draw with (line, bar; grid, mark line,
// mark area, tooltip; the SVG renderer). Built into backpost/static/ui/chart.js beside app.js, never inside it: the app
// window loads it the first time a chart shows (surfaces/MatchViewChart.tsx loadEngine), so a window that shows no
// chart never loads or parses it. It holds no React and no surface code: the chart box, its colours and its options
// stay in the app bundle, and this file only hands ECharts' init over on the window.
import {init, use} from 'echarts/core';
import {BarChart, LineChart} from 'echarts/charts';
import {GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent} from 'echarts/components';
import {SVGRenderer} from 'echarts/renderers';

/** What chart.js puts on the window: ECharts' init, with the parts above registered. */
export interface ChartEngine {
  init: typeof init;
}

declare global {
  interface Window {
    /** Set by chart.js when it has run; undefined until a chart first shows. */
    backpostChartEngine?: ChartEngine;
  }
}

use([BarChart, LineChart, GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent, SVGRenderer]);
window.backpostChartEngine = {init};
