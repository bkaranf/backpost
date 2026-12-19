// The ui tools draw the pages from the built bundle backpost/static/ui (app.js, app.css, overlay.js, overlay.css,
// base.css, chart.js). A checkout does not rebuild it (the folder is git-ignored build output, written by
// `npm run build` in ui/), so a tool could draw an old look with no warning. Each tool that loads the bundle calls
// requireFreshUiBundle(import.meta.url) first:
// - stale (a source is newer than the oldest bundle file) or missing: one line on stderr, exit 2, nothing drawn;
// - `--build` on the command line or BACKPOST_UI_BUILD=1: build first by the one build rule (tools/ui_bundle_check.py
//   ui_build_steps: `npm ci` when node_modules is missing or its installed lock differs from package-lock.json,
//   refused when ui/node_modules is a link or BACKPOST_NO_NPM_CI=1, then `npm run typecheck`, `npm run build`),
//   then check; `--build` is taken out of process.argv so the tool's own argument parsing never sees it;
// - the tool renders another static folder (`--static <dir>`, BACKPOST_STATIC_DIR, BACKPOST_HL_STATIC, BACKPOST_HOME_STATIC that is
//   not <repo>/backpost/static): no check (that folder is the caller's choice, for example an older copy).
// Sources: every file under ui/src and ui/scripts, and ui/package.json, ui/package-lock.json, ui/tsconfig.json.
// The build writes no manifest or hash, so modification times decide. tools/ui_bundle_check.py is the Python twin.
import { execFileSync } from 'node:child_process';
import { existsSync, lstatSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

// base.css, the shared sheets; chart.js, the chart engine app.js loads when a chart first shows
export const BUNDLE = ['app.js', 'app.css', 'overlay.js', 'overlay.css', 'base.css', 'chart.js'];
export const SMOKE_ENTRY = ['ui', 'src', 'smoke-entry.tsx'];
export const SMOKE_BUNDLE = ['ui', 'dist', 'smoke.js'];
export const SOURCE_DIRS = ['src', 'scripts'];
export const SOURCE_FILES = ['package.json', 'package-lock.json', 'tsconfig.json'];
export const STATIC_ENVS = ['BACKPOST_STATIC_DIR', 'BACKPOST_HL_STATIC', 'BACKPOST_HOME_STATIC'];
export const BUILD_HINT = 'cd ui && npm run typecheck && npm run build (npm ci first if node_modules is missing), or run the tool with --build';

const rel = (root, p) => relative(root, p).split('\\').join('/');
const stamp = ms => new Date(ms).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';

function walk(dir, out) {
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, ent.name);
    if (ent.isDirectory()) walk(p, out);
    else if (ent.isFile()) out.push(p);
  }
}

// The newest source file under <root>/ui: {path, mtime} or null when there is none (a tree with no ui/).
export function newestSource(root) {
  const ui = join(root, 'ui');
  const files = [];
  for (const d of SOURCE_DIRS) if (existsSync(join(ui, d))) walk(join(ui, d), files);
  for (const f of SOURCE_FILES) if (existsSync(join(ui, f))) files.push(join(ui, f));
  let best = null;
  for (const f of files) {
    const mtime = statSync(f).mtimeMs;
    if (!best || mtime > best.mtime) best = { path: f, mtime };
  }
  return best;
}

// null when the bundle is fresh, else the one refuse line.
export function staleLine(root) {
  const dir = join(root, 'backpost', 'static', 'ui');
  const paths = BUNDLE.map(name => join(dir, name));
  if (existsSync(join(root, ...SMOKE_ENTRY))) paths.push(join(root, ...SMOKE_BUNDLE));
  let oldest = null;
  for (const p of paths) {
    if (!existsSync(p)) return `ui bundle: MISSING ${rel(root, p)}; build: ${BUILD_HINT}`;
    const mtime = statSync(p).mtimeMs;
    if (!oldest || mtime < oldest.mtime) oldest = { path: p, mtime };
  }
  const src = newestSource(root);
  if (src && src.mtime > oldest.mtime) {
    return `ui bundle: STALE ${rel(root, src.path)} (${stamp(src.mtime)}) is newer than ${rel(root, oldest.path)} ` +
      `(${stamp(oldest.mtime)}); build: ${BUILD_HINT}`;
  }
  return null;
}

function matchFilter(values, current) {
  if (!Array.isArray(values) || values.length === 0) return true;
  let hasAllowed = false;
  let matched = false;
  for (const v of values) {
    if (typeof v !== 'string') continue;
    if (v.startsWith('!')) {
      if (v.slice(1) === current) return false;
    } else {
      hasAllowed = true;
      if (v === current) matched = true;
    }
  }
  return !hasAllowed || matched;
}

function platformMatches(entry, osName = process.platform, cpuName = process.arch) {
  return matchFilter(entry.os, osName) && matchFilter(entry.cpu, cpuName);
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) if (!deepEqual(a[i], b[i])) return false;
    return true;
  }
  const ka = Object.keys(a);
  const kb = Object.keys(b);
  if (ka.length !== kb.length) return false;
  for (const k of ka) {
    if (!Object.prototype.hasOwnProperty.call(b, k) || !deepEqual(a[k], b[k])) return false;
  }
  return true;
}

function isPlainObject(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function lockMatchesInstalled(lockPath, installedPath, { osName = process.platform, cpuName = process.arch } = {}) {
  let lock;
  let installed;
  try {
    lock = JSON.parse(readFileSync(lockPath, 'utf8'));
    installed = JSON.parse(readFileSync(installedPath, 'utf8'));
  } catch {
    return false;
  }
  if (!isPlainObject(lock) || !isPlainObject(installed)) return false;
  const lv = lock.lockfileVersion;
  if (lv === undefined || lv === null || lv !== installed.lockfileVersion) return false;
  const pa = lock.packages;
  const pb = installed.packages;
  if (!isPlainObject(pa) || !isPlainObject(pb)) return false;
  for (const [k, v] of Object.entries(pb)) {
    if (!Object.prototype.hasOwnProperty.call(pa, k) || !deepEqual(pa[k], v)) return false;
  }
  for (const [k, v] of Object.entries(pa)) {
    if (k === '' || Object.prototype.hasOwnProperty.call(pb, k)) continue;
    if (isPlainObject(v) && v.optional === true && !platformMatches(v, osName, cpuName)) continue;
    return false;
  }
  return true;
}

function isLink(p) {
  try { return lstatSync(p).isSymbolicLink(); } catch { return false; }
}

function npmCiNeeded(ui) {
  const installed = join(ui, 'node_modules', '.package-lock.json');
  const lock = join(ui, 'package-lock.json');
  if (!existsSync(installed)) return true;
  try {
    if (statSync(lock).mtimeMs <= statSync(installed).mtimeMs) return false;
  } catch {
    return true;
  }
  return !lockMatchesInstalled(lock, installed);
}

// The build rule of tools/ui_bundle_check.py ui_build_steps (the gate and the release build use it); npm's output goes to
// stderr so a tool's stdout stays its own.
export function buildUi(root, { env = process.env } = {}) {
  const ui = join(root, 'ui');
  const needCi = npmCiNeeded(ui);
  if (needCi) {
    if (isLink(join(ui, 'node_modules'))) {
      throw new Error('npm ci refused: ui/node_modules is a link and does not match package-lock.json');
    }
    if (env.BACKPOST_NO_NPM_CI === '1') {
      throw new Error('npm ci refused: BACKPOST_NO_NPM_CI is set and ui/node_modules is missing or does not match package-lock.json');
    }
  }
  const steps = [...(needCi ? [['ci']] : []), ['run', 'typecheck'], ['run', 'build']];
  for (const args of steps) {
    // npm is npm.cmd on Windows: a .cmd file runs only through the shell (Node 20 and later).
    execFileSync('npm', args, { cwd: ui, stdio: ['ignore', 2, 2], shell: process.platform === 'win32' });
  }
}

function otherStatic(root, argv, env) {
  const own = resolve(root, 'backpost', 'static');
  const i = argv.indexOf('--static');
  const picked = [i > 1 && argv[i + 1] ? argv[i + 1] : null, ...STATIC_ENVS.map(k => env[k] || null)];
  return picked.some(p => p && resolve(p).toLowerCase() !== own.toLowerCase());
}

// Called at the start of each tool. Returns true when the check ran and passed, false when it was skipped; on a stale
// or missing bundle it prints the line and exits 2. `build` and `exit` are seams for the tests.
export function requireFreshUiBundle(metaUrl, { argv = process.argv, env = process.env, build = buildUi,
  exit = code => process.exit(code), log = line => process.stderr.write(line + '\n') } = {}) {
  const root = resolve(dirname(fileURLToPath(metaUrl)), '..');
  let wantBuild = env.BACKPOST_UI_BUILD === '1';
  for (let i = argv.indexOf('--build'); i > 1; i = argv.indexOf('--build')) {
    argv.splice(i, 1);
    wantBuild = true;
  }
  if (wantBuild) {
    try {
      build(root);
    } catch (err) {
      log(`ui bundle: BUILD FAILED (${String(err.message || err).split('\n')[0].slice(0, 200)}); build by hand: ${BUILD_HINT}`);
      exit(2);
      return false;
    }
    env.BACKPOST_UI_BUILD = '0';  // built once: child processes of this tool do not build again
  }
  if (otherStatic(root, argv, env)) return false;
  const line = staleLine(root);
  if (line) {
    log(line);
    exit(2);
    return false;
  }
  return true;
}
