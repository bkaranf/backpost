"""The Python twin of tools/ui_bundle_check.mjs for the Python tools that load the built bundle
(backpost/static/ui) in a window (tools/win_tray.py).

`require_fresh_ui_bundle(root, argv)` at the start of a tool's main: a stale bundle (a file under ui/src or ui/scripts,
or ui/package.json, ui/package-lock.json, ui/tsconfig.json newer than the oldest bundle file) or a missing one prints
one line to stderr and exits 2. `--build` in argv or BACKPOST_UI_BUILD=1 builds first with the one ui build rule
(ui_build_steps). Returns argv without `--build`.

The ui build rule itself (ui_build_steps, npm_ci_needed) lives here, the one copy: the public tree holds this
file (tools/public_allow.txt), and tools/build_release.py loads it by path."""
from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

NO_NPM_CI_ENV = "BACKPOST_NO_NPM_CI"
_ARCH_MAP = {
    "amd64": "x64",
    "x86_64": "x64",
    "arm64": "arm64",
    "aarch64": "arm64",
    "x86": "ia32",
    "i386": "ia32",
    "i686": "ia32",
}

# base.css, the shared stylesheets; chart.js, the chart engine app.js loads when a chart first shows
BUNDLE = ("app.js", "app.css", "overlay.js", "overlay.css", "base.css", "chart.js")
SMOKE_ENTRY = ("ui", "src", "smoke-entry.tsx")
SMOKE_BUNDLE = ("ui", "dist", "smoke.js")
SOURCE_DIRS = ("src", "scripts")
SOURCE_FILES = ("package.json", "package-lock.json", "tsconfig.json")
BUILD_HINT = ("cd ui && npm run typecheck && npm run build (npm ci first if node_modules is missing), "
              "or run the tool with --build")


def _stamp(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def newest_source(root: Path):
    """(path, mtime) of the newest ui source file, or None when there is none."""
    ui = Path(root) / "ui"
    files = [p for d in SOURCE_DIRS if (ui / d).is_dir() for p in (ui / d).rglob("*") if p.is_file()]
    files += [ui / f for f in SOURCE_FILES if (ui / f).is_file()]
    return max(((p, p.stat().st_mtime) for p in files), key=lambda t: t[1], default=None)


def stale_line(root: Path) -> str | None:
    """None when the bundle is fresh, else the one refuse line."""
    root = Path(root)
    paths = [root / "backpost" / "static" / "ui" / name for name in BUNDLE]
    if root.joinpath(*SMOKE_ENTRY).is_file():
        paths.append(root.joinpath(*SMOKE_BUNDLE))
    oldest = None
    for p in paths:
        if not p.is_file():
            return f"ui bundle: MISSING {_rel(root, p)}; build: {BUILD_HINT}"
        mtime = p.stat().st_mtime
        if oldest is None or mtime < oldest[1]:
            oldest = (p, mtime)
    src = newest_source(root)
    if src and src[1] > oldest[1]:
        return (f"ui bundle: STALE {_rel(root, src[0])} ({_stamp(src[1])}) is newer than {_rel(root, oldest[0])} "
                f"({_stamp(oldest[1])}); build: {BUILD_HINT}")
    return None


def _npm_arch() -> str:
    machine = platform.machine().lower()
    return _ARCH_MAP.get(machine, machine)


def _match_filter(values, current: str) -> bool:
    if not isinstance(values, list) or not values:
        return True
    blocked = {v[1:] for v in values if isinstance(v, str) and v.startswith("!")}
    allowed = {v for v in values if isinstance(v, str) and not v.startswith("!")}
    if current in blocked:
        return False
    return not allowed or current in allowed


def _platform_matches(entry: dict, os_name: str | None = None, cpu_name: str | None = None) -> bool:
    cur_os = sys.platform if os_name is None else os_name
    cur_cpu = _npm_arch() if cpu_name is None else cpu_name
    return _match_filter(entry.get("os"), cur_os) and _match_filter(entry.get("cpu"), cur_cpu)


def _is_link(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path)) or os.path.islink(path)


def lock_matches_installed(lock_path, installed_path, *, os_name: str | None = None,
                           cpu_name: str | None = None) -> bool:
    """True when `installed_path` (node_modules/.package-lock.json) holds the exact packages resolved in
    `lock_path` (package-lock.json) for this platform. npm omits the root '' entry and foreign-platform optional
    packages from the hidden lockfile."""
    try:
        lock = json.loads(Path(lock_path).read_text(encoding="utf-8"))
        installed = json.loads(Path(installed_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(lock, dict) or not isinstance(installed, dict):
        return False
    lv = lock.get("lockfileVersion")
    if lv is None or lv != installed.get("lockfileVersion"):
        return False
    pa, pb = lock.get("packages"), installed.get("packages")
    if not isinstance(pa, dict) or not isinstance(pb, dict):
        return False
    for key, val in pb.items():
        if key not in pa or pa[key] != val:
            return False
    for key, val in pa.items():
        if key == "" or key in pb:
            continue
        if isinstance(val, dict) and val.get("optional") is True and not _platform_matches(val, os_name, cpu_name):
            continue
        return False
    return True


def npm_ci_needed(ui):
    """True when <ui>/node_modules is missing, or when package-lock.json is newer than
    node_modules/.package-lock.json and its resolved packages do not match the installed lock."""
    ui = Path(ui)
    installed = ui / "node_modules" / ".package-lock.json"
    lock = ui / "package-lock.json"
    if not installed.is_file():
        return True
    try:
        if lock.stat().st_mtime <= installed.stat().st_mtime:
            return False
    except OSError:
        return True
    return not lock_matches_installed(lock, installed)


def ui_build_steps(ui, run=subprocess.run, *, allow_npm_ci: bool | None = None):
    """The gate and tools/build_release.py share this rule: in <ui>, `npm ci` when npm_ci_needed (refused when
    ui/node_modules is a link or when BACKPOST_NO_NPM_CI=1 / allow_npm_ci=False), then `npm run typecheck`, then
    `npm run build` (writes backpost/static/ui/). Returns None when all pass, else '<step> exit <code>: <last output
    line>' for the first that fails."""
    import shutil

    ui = Path(ui)
    if not (ui / "package.json").is_file():
        return f"no package.json in {ui}"
    need_ci = npm_ci_needed(ui)
    if need_ci:
        if _is_link(ui / "node_modules"):
            return "npm ci refused: ui/node_modules is a link and does not match package-lock.json"
        allow = (os.environ.get(NO_NPM_CI_ENV) != "1") if allow_npm_ci is None else bool(allow_npm_ci)
        if not allow:
            why = f"{NO_NPM_CI_ENV} is set" if os.environ.get(NO_NPM_CI_ENV) == "1" else "disabled (--no-npm-ci)"
            return f"npm ci refused: {why} and ui/node_modules is missing or does not match package-lock.json"
    npm = shutil.which("npm")
    if not npm:
        return "npm not found on PATH"
    steps = ([("npm ci", [npm, "ci"], 900)] if need_ci else []) + [
        ("typecheck", [npm, "run", "typecheck"], 300), ("build", [npm, "run", "build"], 300)]
    for name, cmd, limit in steps:
        try:
            res = run(cmd, cwd=ui, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=limit)
        except subprocess.TimeoutExpired:
            return f"{name} timed out after {limit} s"
        except OSError as exc:
            return f"{name}: {exc}"
        if res.returncode != 0:
            out = ((res.stdout or "") + (res.stderr or "")).strip().splitlines()
            return f"{name} exit {res.returncode}: {(out[-1] if out else 'no output')[-200:]}"
    return None


def build_ui(root: Path) -> str | None:
    """The gate's build (ui_build_steps on <root>/ui); None or the failure."""
    return ui_build_steps(Path(root) / "ui")


def require_fresh_ui_bundle(root, argv, env=None, build=build_ui) -> list:
    env = os.environ if env is None else env
    argv = list(argv)
    want = env.get("BACKPOST_UI_BUILD") == "1" or "--build" in argv
    argv = [a for a in argv if a != "--build"]
    if want:
        why = build(Path(root))
        if why:
            print(f"ui bundle: BUILD FAILED ({why}); build by hand: {BUILD_HINT}", file=sys.stderr, flush=True)
            raise SystemExit(2)
        env["BACKPOST_UI_BUILD"] = "0"  # built once: child processes do not build again
    line = stale_line(Path(root))
    if line:
        print(line, file=sys.stderr, flush=True)
        raise SystemExit(2)
    return argv
