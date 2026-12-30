"""Run a ui/src TypeScript module under Node's type stripping (no build) and read back one JSON line.

Two module hooks (node:module registerHooks) make a surface module load as the bundler loads it: a relative import
without an extension ('../format') resolves to its '.ts' file, and 'react' resolves to a stand-in whose useState,
useEffect and useRef call `globalThis.__react` (the caller's small hook runner, see test_loading_delay.py); in
'react-dom', flushSync runs its function at once (the runner draws each change at once anyway). The script gets the
module as `m` and prints its result with `out(value)`."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui" / "src"

_HOOKS = r"""
import {registerHooks} from 'node:module';
const REACT = 'data:text/javascript,' + encodeURIComponent(
  'export const useState = (...a) => globalThis.__react.useState(...a);' +
  'export const useEffect = (...a) => globalThis.__react.useEffect(...a);' +
  'export const useRef = (...a) => globalThis.__react.useRef(...a);');
const REACT_DOM = 'data:text/javascript,' + encodeURIComponent('export const flushSync = run => run();');
registerHooks({
  resolve(spec, ctx, next) {
    if (spec === 'react') return {url: REACT, shortCircuit: true};
    if (spec === 'react-dom') return {url: REACT_DOM, shortCircuit: true};
    if (/^\.\.?\//.test(spec) && !/\.[cm]?[jt]sx?$/.test(spec)) {
      try { return next(spec + '.ts', ctx); } catch { /* not a .ts file: the plain rule */ }
    }
    return next(spec, ctx);
  },
});
const m = await import(process.argv[1]);
const out = value => console.log(JSON.stringify(value));
"""


def run_ts(module: str, body: str) -> object:
    """Import ui/src/<module> as `m`, run `body` (JavaScript that calls out(value) once) and return the value."""
    return run_node(_HOOKS + body, module)


def run_node(script: str, module: str) -> object:
    """Run `script` (an ES module; process.argv[1] is the URL of ui/src/<module>) and return its last line's JSON."""
    node = shutil.which("node")
    assert node, "node is not on PATH"
    got = subprocess.run([node, "--input-type=module", "-e", script, (UI / module).as_uri()],
                         capture_output=True, text=True, encoding="utf-8", timeout=60, cwd=ROOT)
    assert got.returncode == 0, got.stderr[-1500:]
    return json.loads(got.stdout.strip().splitlines()[-1])
