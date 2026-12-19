// Builds the bundles into backpost/static/ui/: base.css, the stylesheets both windows share (base-entry.ts:
// shipped once, not inside both bundles), with the Figtree files beside it; app.js and app.css for the app window
// (app-entry.tsx); overlay.js and overlay.css for the overlay windows (overlay-entry.tsx); chart.js, the chart engine
// (chart-entry.ts: ECharts, no stylesheet), which app.js loads beside itself the first time a chart shows
// (surfaces/MatchViewChart.tsx). Each bundle is one classic IIFE script and one stylesheet, with relative URLs and
// fixed names. No HTML, no module script, no hashed names. One build per entry, not one with several inputs: an IIFE
// build takes one entry, and the app's files must not change when the overlay's do. The pages load base.css before
// their bundle's stylesheet.
// Why IIFE: the windows load their pages from file://, where Chromium blocks module scripts (so no import()).
// The output folder is git-ignored and never committed: the gate and tools/build_release.py build it.
import {build} from 'vite';
import postcss from 'postcss';
import {copyFileSync, existsSync, readFileSync, readdirSync, statSync, unlinkSync, writeFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import path from 'node:path';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const outDir = path.resolve(root, '..', 'backpost', 'static', 'ui');
const smokeOutDir = path.join(root, 'dist');
// [bundle name, entry]; the first build empties outDir. base has no script: its empty base.js is removed. chart has
// no stylesheet.
const BASE = 'base';
const CHART = 'chart';
const ENTRIES = [
  [BASE, path.join(root, 'src', 'base-entry.ts')],
  ['app', path.join(root, 'src', 'app-entry.tsx')],
  ['overlay', path.join(root, 'src', 'overlay-entry.tsx')],
  [CHART, path.join(root, 'src', 'chart-entry.ts')],
];
// Check-only entry (includes the diagnostic __probe surface): built into ui/dist/, outside backpost/static/ui/,
// so packaging/backpost.spec and the release export never ship it.
const SMOKE = ['smoke', path.join(root, 'src', 'smoke-entry.tsx')];
const SURFACE = '[data-ui-surface]';

// The build empties outDir first: refuse any folder that is not <repo>/backpost/static/ui.
if (path.basename(outDir) !== 'ui' || !existsSync(path.join(outDir, '..', 'tokens.css'))) {
  throw new Error(`unexpected output folder ${outDir}`);
}
if (path.basename(smokeOutDir) !== 'dist' || path.dirname(smokeOutDir) !== root) {
  throw new Error(`unexpected smoke output folder ${smokeOutDir}`);
}
for (const [, entry] of [...ENTRIES, SMOKE]) {
  if (!existsSync(entry)) {
    throw new Error(`missing entry ${entry}`);
  }
}

// Astryx's reset.css is a global reset (`:where(*)`, `:where(body)`, ...). Loaded as shipped it would restyle
// the old page, so its one `@layer reset { ... }` block is wrapped in `@scope ([data-ui-surface])`: the same
// rules, matching inside surface containers only.
const scopedReset = {
  name: 'backpost-scoped-reset',
  enforce: 'pre',
  transform(code, id) {
    if (!/@astryxdesign[\\/]core[\\/]src[\\/]reset\.css(\?|$)/.test(id)) {
      return null;
    }
    const open = '@layer reset {';
    const first = code.indexOf(open);
    const last = code.lastIndexOf('}');
    if (first < 0 || code.indexOf(open, first + 1) >= 0 || last < first || code.slice(last + 1).trim() !== '') {
      throw new Error('reset.css is not one `@layer reset { ... }` block any more: re-check the scoping');
    }
    const head = code.slice(0, first + open.length);
    return {code: `${head}\n@scope (${SURFACE}) {${code.slice(first + open.length, last)}}\n}\n`, map: null};
  },
};

async function buildOne(name, input, dest, emptyOutDir) {
  await build({
    root,
    configFile: false,
    base: './',
    logLevel: 'warn',
    publicDir: false,
    plugins: [scopedReset],
    build: {
      outDir: dest,
      emptyOutDir,
      target: 'chrome120',
      modulePreload: false,
      assetsInlineLimit: 0,
      cssCodeSplit: false,
      copyPublicDir: false,
      rolldownOptions: {
        input,
        // IIFE output has no import.meta; rolldown replaces it with {} and warns. That warning is dropped, and
        // so is the "use client" directive notice, which means nothing here.
        onwarn(warning, warn) {
          if (warning.code !== 'EMPTY_IMPORT_META' && warning.code !== 'MODULE_LEVEL_DIRECTIVE') {
            warn(warning);
          }
        },
        output: {
          format: 'iife',
          codeSplitting: false,
          entryFileNames: `${name}.js`,
          assetFileNames: asset =>
            (asset.names?.[0] ?? asset.name ?? '').endsWith('.css') ? `${name}.css` : '[name][extname]',
        },
      },
    },
  });
}

for (const [name, input] of ENTRIES) {
  await buildOne(name, input, outDir, name === ENTRIES[0][0]);
}
await buildOne(SMOKE[0], SMOKE[1], smokeOutDir, true);

// base.css carries no script: its build's base.js (the IIFE of a module that only imports CSS) is removed. Only that
// one file name, in outDir, which the guard above checked.
const baseJs = path.join(outDir, `${BASE}.js`);
if (existsSync(baseJs)) {
  if (readFileSync(baseJs, 'utf8').replace(/[\s;()=>{}]|function|var|let|const|"use strict"/g, '').length > 0) {
    throw new Error(`${BASE}.js is not empty: base-entry.ts must import stylesheets only`);
  }
  unlinkSync(baseJs);
}
for (const [name] of ENTRIES) {
  const files = name === BASE ? [`${name}.css`] : name === CHART ? [`${name}.js`] : [`${name}.js`, `${name}.css`];
  for (const file of files) {
    if (!existsSync(path.join(outDir, file))) {
      throw new Error(`build wrote no ${file} in ${outDir}`);
    }
  }
  if (name === CHART) {
    if (existsSync(path.join(outDir, `${name}.css`))) {
      throw new Error(`${name}.css was written: chart-entry.ts must import no stylesheet`);
    }
    continue;
  }
  // The scoped reset must be in base.css only (a minifier may drop the space after @scope); a bundle stylesheet
  // that carries it again ships the shared stylesheets twice.
  const css = readFileSync(path.join(outDir, `${name}.css`), 'utf8');
  const scoped = /@scope\s*\(\[data-ui-surface\]\)/.test(css);
  if (name === BASE && !scoped) {
    throw new Error(`the scoped reset is not in ${name}.css: reset.css did not pass through the build`);
  }
  if (name !== BASE && (scoped || /@layer astryx-base[\s{,;]/.test(css))) {
    throw new Error(`${name}.css carries the shared stylesheets again: import them in base-entry.ts only`);
  }
}
// Splits a CSS selector list on top-level commas, ignoring commas inside (), [] or quotes.
function splitSelectorList(selector) {
  const parts = [];
  let depth = 0;
  let quote = '';
  let start = 0;
  for (let i = 0; i < selector.length; i++) {
    const ch = selector[i];
    if (quote) {
      if (ch === '\\') i++;
      else if (ch === quote) quote = '';
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '(' || ch === '[') {
      depth++;
    } else if (ch === ')' || ch === ']') {
      depth--;
    } else if (ch === ',' && depth === 0) {
      parts.push(selector.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(selector.slice(start).trim());
  return parts;
}

// StyleX atomic classes (.x[a-z0-9]+) in one selector branch; quoted attribute values are ignored. Non-atomic classes
// (astryx-* built at run time by naming.js stableClassName, and x-default-marker) are never pruned here.
function atomicClassesIn(selector) {
  const unquoted = selector.replace(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g, '');
  const classes = new Set();
  for (const m of unquoted.matchAll(/\.([A-Za-z0-9_-]+)/g)) {
    if (/^x[a-z0-9]+$/.test(m[1])) {
      classes.add(m[1]);
    }
  }
  return classes;
}

// Cuts @layer astryx-base in base.css down to rules whose atomic classes appear in the shipped JS bundles. Everything
// outside @layer astryx-base (reset, astryx-theme, @font-face, our own rules) stays untouched, in its original order.
function pruneBaseCss(baseCssPath, bundlePaths) {
  const usedTokens = new Set();
  for (const bundlePath of bundlePaths) {
    let text;
    try {
      text = readFileSync(bundlePath, 'utf8');
    } catch (err) {
      throw new Error(`base.css cut: cannot read ${path.basename(bundlePath)}: ${err.message}`);
    }
    if (text.trim().length === 0) {
      throw new Error(`base.css cut: ${path.basename(bundlePath)} is empty`);
    }
    for (const m of text.matchAll(/[A-Za-z0-9_-]+/g)) {
      usedTokens.add(m[0]);
    }
  }
  const root = postcss.parse(readFileSync(baseCssPath, 'utf8'), {from: baseCssPath});
  const astryxLayers = root.nodes.filter(n => n.type === 'atrule' && n.name === 'layer' && n.params === 'astryx-base');
  if (astryxLayers.length === 0) {
    throw new Error('base.css cut: no @layer astryx-base found in base.css');
  }
  // Counts kept branches that name an atomic class: the :root theme blocks and class-free rules are kept whatever the
  // bundles hold, so they cannot show that the cut found the library's classes.
  let keptRules = 0;
  const keepBranch = branch => {
    if (/:root\b/.test(branch)) return true;
    const atomic = atomicClassesIn(branch);
    if (atomic.size === 0) return true;
    for (const cls of atomic) {
      if (!usedTokens.has(cls)) return false;
    }
    keptRules++;
    return true;
  };
  const pruneContainer = container => {
    for (const node of [...container.nodes]) {
      if (node.type === 'atrule') {
        if (node.name === 'property' || node.name === 'keyframes' || !node.nodes) continue;
        pruneContainer(node);
        if (node.nodes.length === 0) node.remove();
      } else if (node.type === 'rule') {
        const kept = splitSelectorList(node.selector).filter(keepBranch);
        if (kept.length === 0) {
          node.remove();
        } else {
          node.selector = kept.join(',');
        }
      }
    }
  };
  for (const layer of astryxLayers) {
    pruneContainer(layer);
  }
  if (keptRules === 0) {
    throw new Error('base.css cut: no library rule survived; refusing to write an empty @layer astryx-base');
  }
  writeFileSync(baseCssPath, root.toString(), 'utf8');
}

// A failed cut prints its one line last (tools/ui_bundle_check.py reports the last output line) and exits 1.
try {
  pruneBaseCss(path.join(outDir, `${BASE}.css`), [path.join(outDir, 'app.js'), path.join(outDir, 'overlay.js')]);
} catch (err) {
  console.error(err.message);
  process.exit(1);
}

// ui/smoke/mount.html loads base.css and app.css from backpost/static/ui/ and only needs smoke.js here, with chart.js
// beside it: smoke.js loads the chart engine from its own folder, as app.js does.
const smokeCss = path.join(smokeOutDir, `${SMOKE[0]}.css`);
if (existsSync(smokeCss)) {
  unlinkSync(smokeCss);
}
if (!existsSync(path.join(smokeOutDir, `${SMOKE[0]}.js`))) {
  throw new Error(`build wrote no ${SMOKE[0]}.js in ${smokeOutDir}`);
}
copyFileSync(path.join(outDir, `${CHART}.js`), path.join(smokeOutDir, `${CHART}.js`));
for (const name of readdirSync(outDir).sort()) {
  console.log(`${String(statSync(path.join(outDir, name)).size).padStart(8)}  ${name}`);
}
console.log(`built ${path.relative(path.resolve(root, '..'), outDir).replaceAll('\\', '/')}`);
for (const name of readdirSync(smokeOutDir).sort()) {
  console.log(`${String(statSync(path.join(smokeOutDir, name)).size).padStart(8)}  ${name}`);
}
console.log(`built ${path.relative(path.resolve(root, '..'), smokeOutDir).replaceAll('\\', '/')}`);
