"""Run the page's own controller (ui/src/shell/controller.ts, with its bridge.ts) under Node, with no page and no engine.

Only the React files it draws with have a stand-in: `drawn` holds the props of the newest draw of each surface and `draws`
the props of every draw, by the surface's name. `engine` holds one function per call of the bridge; a test sets the ones
it needs. `asked` lists the calls: [name, ...arguments]."""
from helpers_node_ts import run_node

_PAGE = r"""
import {registerHooks} from 'node:module';
import {existsSync} from 'node:fs';
const drawn = {}, draws = {};
globalThis.__draw = (name, props) => { drawn[name] = props; (draws[name] ||= []).push(props); return true; };
const STAND_INS = {
  mount: 'export const update = (name, props) => globalThis.__draw(name, props);',
  loading: 'export const screenChanged = () => {};',
  Shell: "export const tabsOf = () => ['home', 'session', 'matches', 'progress', 'journal', 'setup'].map(n => [n, n]);",
  Matches: 'export const rowShown = () => true;',
  Hotkeys: 'export const endKeyRecording = () => {}; export const sameValue = (a, b) => a === b;',
};
registerHooks({
  resolve(spec, ctx, next) {
    const name = spec.split('/').at(-1);
    if (spec.startsWith('.') && STAND_INS[name]) return {url: 'stand-in:' + name, shortCircuit: true};
    if (spec.startsWith('.') && ctx.parentURL?.startsWith('file:')) {
      const file = new URL(spec + '.ts', ctx.parentURL);
      if (existsSync(file)) return {url: file.href, format: 'module-typescript', shortCircuit: true};
    }
    return next(spec, ctx);
  },
  load(url, ctx, next) {
    const name = url.startsWith('stand-in:') && url.slice(9);
    return name ? {format: 'module', source: STAND_INS[name], shortCircuit: true} : next(url, ctx);
  },
});
const ears = {};
const listen = (name, f) => { (ears[name] ||= []).push(f); };
globalThis.window = globalThis;
globalThis.addEventListener = listen;
globalThis.removeEventListener = () => {};
globalThis.location = {hash: ''};
globalThis.requestAnimationFrame = globalThis.requestIdleCallback = f => setTimeout(f, 0);
globalThis.document = {hidden: false, hasFocus: () => false, addEventListener: listen, removeEventListener() {},
  getElementById: () => null, activeElement: null, body: {}, documentElement: {}};

const asked = [];
const engine = {
  status: () => ({state: 'watching', line: '', off: false, data_change: 0}), update_status: () => ({}),
  checks: () => ({ok: true, running: false, items: []}), run_checks: () => ({ok: true}),
  replays_status: () => ({ok: true}), startup: () => ({ok: true}), data_folder: () => ({ok: true}),
  latest_report: () => ({latest: {game_id: 1, mode: '2v2', replay: true}}),
  matches: () => ({ok: true, sessions: [], summary: null}), sessions: () => ({ok: true, sessions: []}),
  roster: () => ({ok: true, needs_account: false, saved: [], players: []}), settings: () => ({ok: true, form: {}}),
  journal_today: () => ({ok: true, enabled: true}), journal_stats: () => ({ok: true, rows: []}),
};
/** Waits until the page asks nothing more: the stand-in engine answers at once, and a call that follows an answer comes in
 * the same turn or at the next idle moment (0 ms here). The other ranges, asked after 3 s, are not waited for. */
const settle = async () => {
  for (let seen = -1; seen !== asked.length;) {
    seen = asked.length;
    await new Promise(done => setTimeout(done, 25));
  }
};
const go = async page => { drawn.shell.onGo(page); await settle(); };
/** The window hides, `play` changes what the engine holds, and the window shows again. */
const away = async play => {
  document.hidden = true;
  ears.visibilitychange.forEach(f => f({}));
  play();
  document.hidden = false;
  ears.visibilitychange.forEach(f => f({}));
  await settle();
};
const calls = name => asked.filter(c => c[0] === name).map(c => c.slice(1));
const open = async () => {
  globalThis.pywebview = {api: Object.fromEntries(Object.keys(engine).map(name => [name, async (...args) => {
    asked.push([name, ...args]);
    return structuredClone(await engine[name](...args));
  }]))};
  (await import(process.argv[1])).start();
  await settle();
};
const out = value => { console.log(JSON.stringify(value)); process.exit(0); };
"""


def run_page(body: str) -> object:
    """Run `body` (JavaScript: set `engine`, `await open()`, act, then out(value) once) and return the value."""
    return run_node(_PAGE + body, "shell/controller.ts")
