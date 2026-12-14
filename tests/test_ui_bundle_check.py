"""The ui tools refuse a stale or missing bundle (tools/ui_bundle_check.mjs and its Python twin
tools/ui_bundle_check.py). Each test builds a small tree in tmp_path (ui/src, ui/package.json, backpost/static/ui) and
sets the file times with os.utime: no sleep, no real build."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ("app.js", "app.css", "overlay.js", "overlay.css", "base.css", "chart.js")  # the built files
SOURCES_AT = 1_780_000_000  # a fixed clock: sources at SOURCES_AT, the bundle 10 s after (fresh) or before (stale)

PROBE = """import { requireFreshUiBundle } from './ui_bundle_check.mjs';
requireFreshUiBundle(import.meta.url);
console.log(JSON.stringify({ ran: true, argv: process.argv.slice(2), build: process.env.BACKPOST_UI_BUILD ?? null }));
"""

# A stand-in for npm (found first on PATH): logs its arguments; `npm run build` writes the bundle files.
FAKE_NPM = """@echo off
echo %*>> "%~dp0npm.log"
if "%2"=="build" (
  for %%f in (app.js app.css overlay.js overlay.css base.css chart.js) do echo built> "..\\backpost\\static\\ui\\%%f"
)
"""


def _tree(tmp_path, bundle_at=SOURCES_AT + 10, sources_at=SOURCES_AT, bundle=BUNDLE):
    root = tmp_path / "repo"
    (root / "tools").mkdir(parents=True)
    shutil.copy(ROOT / "tools" / "ui_bundle_check.mjs", root / "tools")
    shutil.copy(ROOT / "tools" / "ui_bundle_check.py", root / "tools")
    (root / "tools" / "probe.mjs").write_text(PROBE, encoding="utf-8")
    src = root / "ui" / "src" / "surfaces"
    src.mkdir(parents=True)
    files = [src / "Home.tsx", root / "ui" / "src" / "app-entry.tsx", root / "ui" / "package.json",
             root / "ui" / "package-lock.json"]
    for f in files:
        f.write_text("x", encoding="utf-8")
        os.utime(f, (sources_at, sources_at))
    out = root / "backpost" / "static" / "ui"
    out.mkdir(parents=True)
    for name in bundle:
        (out / name).write_text("bundle", encoding="utf-8")
        os.utime(out / name, (bundle_at, bundle_at))
    return root


def _probe(root, *args, env=None):
    node = shutil.which("node")
    assert node, "node is not on PATH"
    run_env = {k: v for k, v in os.environ.items() if k not in ("BACKPOST_UI_BUILD", "BACKPOST_STATIC_DIR", "BACKPOST_HL_STATIC",
                                                                  "BACKPOST_HOME_STATIC")}
    run_env.update(env or {})
    return subprocess.run([node, str(root / "tools" / "probe.mjs"), *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=root, env=run_env, timeout=60)


def _ran(res):
    lines = res.stdout.strip().splitlines()
    return json.loads(lines[-1]) if lines and lines[-1].startswith("{") else None


def test_fresh_bundle_runs_the_tool(tmp_path):
    res = _probe(_tree(tmp_path))
    assert res.returncode == 0, res.stderr
    assert _ran(res) == {"ran": True, "argv": [], "build": None}
    assert res.stderr == ""


def test_stale_bundle_is_refused_with_one_line(tmp_path):
    root = _tree(tmp_path)
    home = root / "ui" / "src" / "surfaces" / "Home.tsx"
    os.utime(home, (SOURCES_AT + 20, SOURCES_AT + 20))  # one source edited after the build
    res = _probe(root)
    assert res.returncode == 2
    assert _ran(res) is None and res.stdout == ""  # the tool did not run
    lines = res.stderr.strip().splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("ui bundle: STALE ui/src/surfaces/Home.tsx (2026-05-28 20:27:00 UTC) is newer than ")
    assert "backpost/static/ui/" in line and "(2026-05-28 20:26:50 UTC)" in line
    assert "npm run build" in line and "--build" in line


def test_package_json_newer_than_the_bundle_is_stale(tmp_path):
    root = _tree(tmp_path)
    os.utime(root / "ui" / "package.json", (SOURCES_AT + 20, SOURCES_AT + 20))
    res = _probe(root)
    assert res.returncode == 2 and "STALE ui/package.json" in res.stderr


def test_oldest_bundle_file_decides(tmp_path):
    root = _tree(tmp_path)
    os.utime(root / "backpost" / "static" / "ui" / "overlay.css", (SOURCES_AT - 5, SOURCES_AT - 5))
    res = _probe(root)
    assert res.returncode == 2 and "is newer than backpost/static/ui/overlay.css" in res.stderr


def test_missing_bundle_is_refused(tmp_path):
    res = _probe(_tree(tmp_path, bundle=("app.js", "app.css")))
    assert res.returncode == 2 and _ran(res) is None
    assert res.stderr.strip().startswith("ui bundle: MISSING backpost/static/ui/overlay.js; build: ")


def test_missing_base_css_is_refused(tmp_path):
    """base.css holds the stylesheets both pages share; a bundle without it draws unstyled pages."""
    root = _tree(tmp_path, bundle=tuple(n for n in BUNDLE if n != "base.css"))
    res = _probe(root)
    assert res.returncode == 2 and _ran(res) is None
    assert res.stderr.strip().startswith("ui bundle: MISSING backpost/static/ui/base.css; build: ")
    assert _twin().stale_line(root) == res.stderr.strip()


def test_smoke_entry_bundle_missing_and_stale_are_refused(tmp_path):
    """When ui/src/smoke-entry.tsx exists, a missing or stale ui/dist/smoke.js (including after editing Probe.tsx)
    is refused with the same line by both the node helper and its Python twin."""
    root = _tree(tmp_path)
    smoke_entry = root / "ui" / "src" / "smoke-entry.tsx"
    probe_src = root / "ui" / "src" / "Probe.tsx"
    for f in (smoke_entry, probe_src):
        f.write_text("x", encoding="utf-8")
        os.utime(f, (SOURCES_AT, SOURCES_AT))
    res = _probe(root)
    assert res.returncode == 2 and _ran(res) is None
    assert res.stderr.strip().startswith("ui bundle: MISSING ui/dist/smoke.js; build: ")
    assert _twin().stale_line(root) == res.stderr.strip()
    smoke_out = root / "ui" / "dist" / "smoke.js"
    smoke_out.parent.mkdir(parents=True)
    smoke_out.write_text("smoke", encoding="utf-8")
    os.utime(smoke_out, (SOURCES_AT + 10, SOURCES_AT + 10))
    assert _probe(root).returncode == 0
    assert _twin().stale_line(root) is None
    os.utime(probe_src, (SOURCES_AT + 20, SOURCES_AT + 20))
    res = _probe(root)
    assert res.returncode == 2 and "STALE ui/src/Probe.tsx" in res.stderr
    assert _twin().stale_line(root) == res.stderr.strip()
    os.utime(probe_src, (SOURCES_AT, SOURCES_AT))
    os.utime(smoke_out, (SOURCES_AT - 5, SOURCES_AT - 5))
    res = _probe(root)
    assert res.returncode == 2 and "is newer than ui/dist/smoke.js" in res.stderr
    assert _twin().stale_line(root) == res.stderr.strip()


def test_another_static_folder_skips_the_check(tmp_path):
    root = _tree(tmp_path, bundle_at=SOURCES_AT - 10)  # stale
    other = tmp_path / "old-static"
    other.mkdir()
    res = _probe(root, "--static", str(other))
    assert res.returncode == 0 and _ran(res)["argv"] == ["--static", str(other)]
    res = _probe(root, env={"BACKPOST_STATIC_DIR": str(other)})
    assert res.returncode == 0 and _ran(res)["ran"]
    # the repo's own folder named on the command line is still checked
    res = _probe(root, "--static", str(root / "backpost" / "static"))
    assert res.returncode == 2 and "STALE" in res.stderr


def _fake_npm(tmp_path):
    if sys.platform != "win32":
        pytest.fail("the fake npm is a .cmd file: Windows only (this suite runs on Windows)")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "npm.cmd").write_text(FAKE_NPM, encoding="utf-8")
    return bin_dir, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}


def test_build_flag_builds_first_then_runs(tmp_path):
    root = _tree(tmp_path, bundle_at=SOURCES_AT - 10)  # stale
    (root / "ui" / "node_modules").mkdir()
    lock = root / "ui" / "node_modules" / ".package-lock.json"
    lock.write_text("{}", encoding="utf-8")
    os.utime(lock, (SOURCES_AT + 5, SOURCES_AT + 5))  # installed after the lockfile: no npm ci
    bin_dir, env = _fake_npm(tmp_path)
    res = _probe(root, "--only", "x", "--build", env=env)
    assert res.returncode == 0, res.stderr
    assert _ran(res) == {"ran": True, "argv": ["--only", "x"], "build": "0"}  # --build taken out; children skip it
    assert (bin_dir / "npm.log").read_text(encoding="utf-8").split() == ["run", "typecheck", "run", "build"]


def test_env_build_runs_npm_ci_when_node_modules_is_missing(tmp_path):
    root = _tree(tmp_path, bundle=())  # no bundle at all
    bin_dir, env = _fake_npm(tmp_path)
    res = _probe(root, env={**env, "BACKPOST_UI_BUILD": "1"})
    assert res.returncode == 0, res.stderr
    assert _ran(res)["ran"]
    assert (bin_dir / "npm.log").read_text(encoding="utf-8").split() == ["ci", "run", "typecheck", "run", "build"]


def test_failed_build_is_refused(tmp_path):
    root = _tree(tmp_path, bundle_at=SOURCES_AT - 10)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "npm.cmd").write_text("@echo off\nexit /b 3\n", encoding="utf-8")
    res = _probe(root, "--build", env={"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")})
    assert res.returncode == 2 and _ran(res) is None
    assert res.stderr.strip().splitlines()[-1].startswith("ui bundle: BUILD FAILED (")


# ---------------------------------------------------------------- the Python twin
def _twin():
    spec = importlib.util.spec_from_file_location("ui_bundle_check_under_test", ROOT / "tools" / "ui_bundle_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_twin_matches_the_node_helper(tmp_path):
    twin = _twin()
    root = _tree(tmp_path)
    assert twin.stale_line(root) is None
    os.utime(root / "ui" / "src" / "surfaces" / "Home.tsx", (SOURCES_AT + 20, SOURCES_AT + 20))
    line = twin.stale_line(root)
    assert line == _probe(root).stderr.strip()  # the same words as the node helper
    assert twin.BUNDLE == BUNDLE


def test_twin_refuses_and_builds(tmp_path, capsys):
    twin = _twin()
    root = _tree(tmp_path, bundle_at=SOURCES_AT - 10)
    with pytest.raises(SystemExit) as ex:
        twin.require_fresh_ui_bundle(root, ["run"], env={})
    assert ex.value.code == 2
    assert capsys.readouterr().err.startswith("ui bundle: STALE ")
    calls = []

    def build(r):
        calls.append(r)
        for name in BUNDLE:
            os.utime(r / "backpost" / "static" / "ui" / name, (SOURCES_AT + 30, SOURCES_AT + 30))

    env = {}
    assert twin.require_fresh_ui_bundle(root, ["run", "--build"], env=env, build=build) == ["run"]
    assert calls == [root] and env["BACKPOST_UI_BUILD"] == "0"
    with pytest.raises(SystemExit):
        twin.require_fresh_ui_bundle(root, ["run"], env={"BACKPOST_UI_BUILD": "1"}, build=lambda r: "build exit 1: boom")
    assert "ui bundle: BUILD FAILED (build exit 1: boom)" in capsys.readouterr().err


# Runs the node tools' build (buildUi) on the tree named by argv[2].
BUILD_PROBE = """import { buildUi } from './ui_bundle_check.mjs';
buildUi(process.argv[2]);
"""


@pytest.mark.parametrize("installed_at, want", [
    (None, ["ci", "run typecheck", "run build"]),
    (SOURCES_AT - 5, ["ci", "run typecheck", "run build"]),
    (SOURCES_AT + 5, ["run typecheck", "run build"]),
], ids=["no node_modules", "node_modules older than the lock", "node_modules newer than the lock"])
def test_node_and_python_builds_make_the_same_npm_calls(tmp_path, monkeypatch, installed_at, want):
    """one build rule. The node tools' `--build` (ui_bundle_check.mjs buildUi) and ui_bundle_check.py
    ui_build_steps (the gate, the release build, the Python tools' `--build`) call npm the same way on the same tree:
    `npm ci` when node_modules is missing or older than package-lock.json, then typecheck, then build."""
    root = _tree(tmp_path, bundle=())  # package-lock.json at SOURCES_AT
    if installed_at is not None:
        installed = root / "ui" / "node_modules" / ".package-lock.json"
        installed.parent.mkdir()
        installed.write_text("{}", encoding="utf-8")
        os.utime(installed, (installed_at, installed_at))
    (root / "tools" / "build.mjs").write_text(BUILD_PROBE, encoding="utf-8")
    bin_dir, env = _fake_npm(tmp_path)
    log = bin_dir / "npm.log"

    def calls():
        found = [line.strip() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        log.unlink()
        return found

    node = shutil.which("node")
    assert node, "node is not on PATH"
    res = subprocess.run([node, str(root / "tools" / "build.mjs"), str(root)], capture_output=True, text=True,
                         encoding="utf-8", cwd=root, env={**os.environ, **env}, timeout=60)
    assert res.returncode == 0, res.stderr
    node_calls = calls()
    monkeypatch.setenv("PATH", env["PATH"])  # ui_build_steps finds npm by shutil.which
    assert _twin().ui_build_steps(root / "ui") is None
    assert node_calls == calls() == want


def test_win_tray_refuses_a_stale_bundle(tmp_path, monkeypatch, capsys):
    root = _tree(tmp_path, bundle_at=SOURCES_AT - 10)
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    spec = importlib.util.spec_from_file_location("win_tray_under_test", ROOT / "tools" / "win_tray.py")
    tray = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tray)
    monkeypatch.setattr(tray, "ROOT", root)
    monkeypatch.setattr(tray, "run", lambda *a, **k: pytest.fail("win_tray ran on a stale bundle"))
    monkeypatch.delenv("BACKPOST_UI_BUILD", raising=False)
    with pytest.raises(SystemExit) as ex:
        tray.main(["run"])
    assert ex.value.code == 2
    assert capsys.readouterr().err.startswith("ui bundle: STALE ")


# ---------------------------------------------------------------- every tool that loads the bundle checks it
HELPERS = {"ui_smoke_home.mjs", "ui_smoke_pages.mjs", "ui_smoke_progress_setup.mjs", "ui_bundle_check.mjs"}  # imported, not run


