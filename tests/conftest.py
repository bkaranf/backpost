"""Shared assertion checks and session caches.

Each public test groups the original checks. Checks run
with separate temporary directories and monkeypatch contexts. Fixture bytes stay
unchanged; expensive parsing is shared.
"""
import atexit
import copy
import hashlib
import importlib.util
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
import types
from dataclasses import replace
from functools import cached_property, lru_cache
from pathlib import Path

import pytest

# The OneDrive variables name the owner's real OneDrive folders. They are saved once in the controller under a private
# env var so xdist workers and child pytest runs still guard those real folders, and removed process-wide before any
# product module is imported, so no test (and no child it starts) can follow them into a real OneDrive folder.
ONEDRIVE_VARS = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
_REAL_ONEDRIVE_ENV = "_BACKPOST_TEST_REAL_ONEDRIVE"
if _REAL_ONEDRIVE_ENV in os.environ:
    REAL_ONEDRIVE = json.loads(os.environ[_REAL_ONEDRIVE_ENV])
    for _key in ONEDRIVE_VARS:
        os.environ.pop(_key, None)
else:
    REAL_ONEDRIVE = {key: os.environ.pop(key, None) for key in ONEDRIVE_VARS}
    os.environ[_REAL_ONEDRIVE_ENV] = json.dumps(REAL_ONEDRIVE)

import backpost


def _check_tree(module_file, root):
    """Error text when backpost was imported from outside this tree, else None."""
    root_res = Path(os.path.normcase(str(Path(root).resolve())))
    if module_file is not None:
        mod_res = Path(os.path.normcase(str(Path(module_file).resolve())))
        if mod_res.is_relative_to(root_res):
            return None
    return (f"backpost imported from {module_file}, outside the tree {root}: "
            "run pytest with cwd = the tree")


_TREE_ERROR = _check_tree(backpost.__file__, Path(__file__).resolve().parents[1])
if _TREE_ERROR:
    pytest.exit(_TREE_ERROR, returncode=4)
REPO = Path(__file__).resolve().parents[1]
# tools/public_copy.py is private (tools/public_allow.txt leaves it out); the public tree has no owner data
PRIVATE_TREE = (REPO / "tools" / "public_copy.py").is_file()
try:
    from private_ids import DEV_DATA_DIR
except ModuleNotFoundError:  # the public tree holds no owner dev path
    DEV_DATA_DIR = ""

# The folders this process made in the temp folder (made_temp); remove_made_temp deletes them when the process exits.
MADE_TEMP = []


def made_temp(prefix, made=MADE_TEMP):
    """A new empty folder in the temp folder, kept on `made` for removal when this process exits."""
    folder = tempfile.mkdtemp(prefix=prefix)
    made.append(folder)
    return folder


def temp_env(key, prefix, environ=None, make=made_temp):
    """Point `key` at a new temp folder (make) when it is unset, and return its value. A set value wins and gets no
    folder: the caller's own folder, or the folder of the run that started this process (an xdist worker or a child
    run inherits it), which that run removes."""
    environ = os.environ if environ is None else environ
    if key not in environ:
        environ[key] = make(prefix)
    return environ[key]


def remove_made_temp(made=MADE_TEMP):
    """Delete each folder on `made` with everything in it. A link or junction inside goes without what it names
    (shutil.rmtree follows none on Windows since Python 3.8). A path that cannot go, such as a file still open, stays:
    one stderr line names its folder, and the exit status of the run does not change."""
    while made:
        folder = made.pop()
        left = []

        def keep(_func, path, exc):
            if not isinstance(exc, FileNotFoundError):  # a path that is already gone needs nothing
                left.append((path, exc))

        shutil.rmtree(folder, onexc=keep)
        if left:
            print(f"conftest: {folder} not removed whole, {len(left)} paths left (first: {type(left[0][1]).__name__}: "
                  f"{left[0][1]})", file=sys.stderr)


# atexit runs its functions last in, first out. Registered here, before any test module is imported, this one runs
# after theirs, such as the one in tests/ui_render.py that stops its render server, a child process that inherits these
# folders in its environment. It also runs in each xdist worker and after a run that pytest stops early.
atexit.register(remove_made_temp)


def playback_data_dir(repo):
    """BACKPOST_DATA_DIR when set, else data_dir from config.yaml in the owner's real data root for the
    checkout `repo` (never frozen.data_root: it honours the playback sandbox env); DEV_DATA_DIR when missing or
    unreadable. The lookup only reads: it runs at import, before LOCALAPPDATA points at the test sandbox, so a
    restore of an unreadable settings.json from its .bak (frozen.real_data_root) would write the owner's file."""
    if os.environ.get("BACKPOST_DATA_DIR"):
        return Path(os.environ["BACKPOST_DATA_DIR"])
    from backpost import config, frozen
    try:
        return Path(config.data_dir_at(frozen.real_data_root_readonly(Path(repo))) or DEV_DATA_DIR)
    except Exception as exc:  # any config fault: the default folder, said on stderr
        print(f"conftest: data_dir not read ({type(exc).__name__}: {exc}); {DEV_DATA_DIR}", file=sys.stderr)
        return Path(DEV_DATA_DIR)


def default_data_dir_env():  # unset BACKPOST_DATA_DIR -> the owner's data dir; an explicit value wins
    if not PRIVATE_TREE:  # the public tree: an empty data folder of its own, never the owner's
        return temp_env("BACKPOST_DATA_DIR", "backpost-public-data-")
    return os.environ.setdefault("BACKPOST_DATA_DIR", str(playback_data_dir(REPO)))
default_data_dir_env()
os.environ["BACKPOST_NO_LAUNCH"] = "1"  # no test can start Rocket League (backpost/rl_launch.py refuses under it)
os.environ["BACKPOST_INPUT_DEVICE"] = "keyboard"  # no input device poll; a controller test sets it itself
os.environ["BACKPOST_NO_LAUNCHLOG"] = "1"  # no test reads the real game logs (a launchlog test clears it)
os.environ["BACKPOST_NO_SUBTR_STATS"] = "1"  # process_game spawns no subtr stats child (a replay_stats test clears it)
os.environ["BACKPOST_NO_DETAIL_REBUILD"] = "1"  # a Match page read spawns no rebuild child (a rebuild test clears it)
os.environ["BACKPOST_NO_STEAM_REG"] = "1"  # no test reads the real Steam registry keys (a steam test clears it)
os.environ["BACKPOST_TIME_FORM"] = "24 dmy"  # today's time and date form, not the host's (a form test sets its own)
# A pre-migration database copy never lands in the owner's backup folder (db.schema_backup_dir reads this first)
temp_env("BACKPOST_SCHEMA_BACKUP_DIR", "backpost-schema-backup-")
GIT_WRAPPER_ENV = "BACKPOST_GIT_WRAPPER"  # set (any value) to keep the Git for Windows wrapper on PATH


def real_git_first(environ=None, which=shutil.which):
    """On Windows with an affected display driver, each exited process keeps RAM until a restart. Git for Windows puts
    <Git>\\cmd\\git.exe on PATH, a wrapper that starts <Git>\\mingw64\\bin\\git.exe as a second process for every git
    call. The suite (its tests, their tools and children) calls git a few hundred times a run, so the real git's
    folder goes first on PATH: one process per call. A git that is no such wrapper, a missing real git, or
    GIT_WRAPPER_ENV set changes nothing. Returns the folder put first, or None. Process-wide, set before any test
    runs; the xdist workers inherit it and find the real git first (no second entry)."""
    environ = os.environ if environ is None else environ
    if environ.get(GIT_WRAPPER_ENV):
        return None
    found = which("git", path=environ.get("PATH"))
    if not found or Path(found).parent.name.lower() != "cmd":
        return None
    real = Path(found).parent.parent / "mingw64" / "bin" / "git.exe"
    if not real.is_file():
        return None
    environ["PATH"] = str(real.parent) + os.pathsep + environ.get("PATH", "")
    return real.parent


real_git_first()
# Redirect the profile for the whole process. A worker or child process can outlive its test's monkeypatch and
# must not reach the installed app's folders. Each test narrows LOCALAPPDATA further with _isolated_localappdata.
# Only the guards use REAL_USER_DIRS. A private environment variable passes it to xdist workers so the backup.run
# guard still covers the real OneDrive folder.
_REAL_USER_DIRS_ENV = "_BACKPOST_TEST_REAL_USER_DIRS"
if _REAL_USER_DIRS_ENV in os.environ:
    REAL_USER_DIRS = json.loads(os.environ[_REAL_USER_DIRS_ENV])
else:
    REAL_USER_DIRS = {key: os.environ.get(key) for key in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME")}
    os.environ[_REAL_USER_DIRS_ENV] = json.dumps(REAL_USER_DIRS)
# Preserve Playwright's installed browser cache before redirecting LOCALAPPDATA and USERPROFILE to USER_SANDBOX.
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH") and REAL_USER_DIRS["LOCALAPPDATA"]:
    _pw_browsers = Path(REAL_USER_DIRS["LOCALAPPDATA"]) / "ms-playwright"
    if _pw_browsers.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_pw_browsers)
USER_SANDBOX = Path(made_temp("backpost-test-user-"))
for _key, _sub in (("LOCALAPPDATA", "Local"), ("APPDATA", "Roaming")):
    (USER_SANDBOX / _sub).mkdir()
    os.environ[_key] = str(USER_SANDBOX / _sub)
# Windows builds a known folder of a child process from its USERPROFILE and reports ERROR_FILE_NOT_FOUND when the
# directory is missing. Without AppData\Local, Edge refuses to start, and the page tests draw in Chromium instead.
for _sub in ("Downloads", "AppData/Local", "AppData/Roaming"):
    (USER_SANDBOX / _sub).mkdir(parents=True)
os.environ["USERPROFILE"] = str(USER_SANDBOX)
os.environ["HOME"] = str(USER_SANDBOX)

def stale_bundle_refusal(root):
    """The one line that refuses the run when the built ui bundle (backpost/static/ui)
    is older than the ui sources (tools/ui_bundle_check.py stale_line: a file under ui/src or
    ui/scripts, or ui/package.json, package-lock.json, tsconfig.json newer than the oldest bundle file); else None.
    The bundle's file list is the tool's own (BUNDLE), so a new layout (a new base.css) needs no change here. A
    missing bundle (stale_line's MISSING) is not refused here (a fresh checkout has none; the gate and the release
    build it first), and a tree without tools/ui_bundle_check.py has no guard."""
    root = Path(root)
    tool = root / "tools" / "ui_bundle_check.py"
    if not tool.is_file() or not (root / "backpost" / "static" / "ui").is_dir():
        return None
    spec = importlib.util.spec_from_file_location("ui_bundle_check_conftest", tool)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    line = check.stale_line(root)
    if not line or not line.startswith("ui bundle: STALE "):
        return None
    return line + " (a stale bundle makes the tests that load it fail falsely)"


def _interpreter_checkout(prefix=None):
    tool = REPO / "tools" / "band_pull.py"
    if not tool.is_file():
        return None
    mod = sys.modules.get("band_pull_conftest")
    if mod is None:
        spec = importlib.util.spec_from_file_location("band_pull_conftest", tool)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["band_pull_conftest"] = mod
        spec.loader.exec_module(mod)
    return mod.interpreter_checkout(prefix)


def default_playwright_dir_env(environ=None, prefix=None):
    """When BACKPOST_PLAYWRIGHT_DIR is unset, point it at `tools/render` of the running interpreter's git checkout
    (the main checkout's .venv) when Playwright is installed there; else tools/ui_playwright.mjs picks its own default.
    Never overwrites a set value. Returns the path set, or None."""
    environ = os.environ if environ is None else environ
    if environ.get("BACKPOST_PLAYWRIGHT_DIR"):
        return None
    checkout = _interpreter_checkout(prefix)
    if checkout is None:
        return None
    render = checkout / "tools" / "render"
    if not (render / "node_modules" / "playwright").is_dir():
        return None
    environ["BACKPOST_PLAYWRIGHT_DIR"] = str(render)
    return render


def pytest_sessionstart(session):
    """The stale-bundle guard, once per run in the controller (an xdist worker has `workerinput`). Then the run's
    heavy checks (heavy_check), before xdist starts the workers (its own hook runs last). It sets
    BACKPOST_PLAYWRIGHT_DIR from the running interpreter's checkout when unset."""
    default_playwright_dir_env()
    if hasattr(session.config, "workerinput"):
        return
    line = stale_bundle_refusal(REPO)
    if line:
        pytest.exit(line, returncode=4)
    _HEAVY["release"] = heavy_check(session.config)


_HEAVY = {}  # the controller's release of its heavy run mark (BACKPOST_HEAVY_HELD)


def heavy_check(config, root=REPO):
    """The memory floor check of an agent's pytest run (tools/heavy.py pytest_guard), before its workers start: it
    waits while free memory is under the floor and says why, and refuses the run at the wait limit. A run inside a
    heavy run skips the floor. Returns the release function, or None: no mark (inside a heavy run, --collect-only, or
    a tree without tools/heavy.py, such as the public tree)."""
    tool = Path(root) / "tools" / "heavy.py"
    if not tool.is_file() or config.getoption("collectonly", False):
        return None
    spec = importlib.util.spec_from_file_location("heavy_conftest", tool)
    heavy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(heavy)
    workers = getattr(config.option, "numprocesses", None) or heavy.session_workers(config.option)
    capman = config.pluginmanager.getplugin("capturemanager")
    try:
        if capman is None:
            return heavy.pytest_guard(workers)
        with capman.global_and_fixture_disabled():  # the wait lines show while it waits
            return heavy.pytest_guard(workers)
    except heavy.Refused as refused:
        pytest.exit(str(refused), returncode=4)


def pytest_unconfigure(config):
    """The controller clears its heavy run mark at the end of the run."""
    release = _HEAVY.pop("release", None)
    if release is not None:
        release()


def module_group(item):
    """The xdist group of a test, or None. A test that already names its group (an explicit
    `pytest.mark.xdist_group`: a shared GPU, window or file) keeps it. A test that uses a module- or class-scoped
    fixture is grouped by its file, so `--dist loadgroup` sends the whole file to one worker and the fixture (a
    headless Edge draw, a pipeline build) runs once, as in a serial run, not once per worker."""
    mark = item.get_closest_marker("xdist_group")
    if mark is not None:
        return mark.args[0] if mark.args else mark.kwargs.get("name", "default")
    defs = getattr(item, "_fixtureinfo", None)
    for name in (defs.names_closure if defs else ()):
        fixturedefs = defs.name2fixturedefs.get(name)
        if fixturedefs and fixturedefs[-1].scope in ("module", "class"):
            return Path(str(item.path)).stem
    return None


@pytest.hookimpl(tryfirst=True)  # before xdist's own hook reads the marks into the node ids
def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.get_closest_marker("slow") is None:  # one tier per test; slow is set per file or per test
            item.add_marker(pytest.mark.fast)
        group = module_group(item)
        if group and item.get_closest_marker("xdist_group") is None:
            item.add_marker(pytest.mark.xdist_group(group))


@pytest.hookimpl(tryfirst=True)  # before the fixtures of the test are set up
def pytest_runtest_setup(item):
    """Tell tests/ui_render.py the tier of the test about to run; its render() refuses in a fast-tier test."""
    try:
        import ui_render
    except ModuleNotFoundError:  # the public tree leaves out Playwright render tools
        return
    ui_render.FAST_TEST = item.get_closest_marker("slow") is None


from backpost import brand, config, db, leaks, metrics, pipeline, replay
from backpost.benchmarks import Benchmark
from backpost.metrics import METRICS, active_seconds
from backpost.replay import qualify
from backpost.watcher import Watcher


def compute_all(frames: dict) -> dict[str, dict[str, float | None]]:
    """Test helper: remote_id -> {metric: value} for every player on the rosters."""
    return metrics._compute(frames)


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


# Defense-in-depth backup.run guard: even though %USERPROFILE% and %HOME% point at USER_SANDBOX process-wide, a test
# passing an explicit path under the owner's real OneDrive (REAL_USER_DIRS or REAL_ONEDRIVE) is still redirected here
# so no test can write stamps into or prune backups from the real OneDrive folder. A test that patches backup.run
# itself still wins, and its undo returns here.
from backpost import backup as _backup_mod
def onedrive_guard_roots(home, saved) -> tuple:
    """The normalised folders the backup.run guard covers: <home>\\OneDrive and each saved OneDrive variable's folder
    (an empty or unset value adds none)."""
    roots = [_norm(Path(home) / "OneDrive")]
    for value in saved.values():
        value = (value or "").strip()
        if value and _norm(value) not in roots:
            roots.append(_norm(value))
    return tuple(roots)


_real_backup_run = _backup_mod.run


def _inside_owner_onedrive(path) -> bool:
    """True when `path` is one of the owner's OneDrive folders (onedrive_guard_roots of the real home and
    REAL_ONEDRIVE) or lies inside one."""
    norm = _norm(path)
    roots = onedrive_guard_roots(REAL_USER_DIRS["USERPROFILE"] or REAL_USER_DIRS["HOME"] or Path.home(), REAL_ONEDRIVE)
    return any(norm == root or norm.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


class _BackupCfg:
    """A cfg whose backup_dir is the sandbox (its parent folder is missing: backup.run writes nothing)."""

    def __init__(self, cfg):
        self._cfg, self.backup_dir = cfg, str(USER_SANDBOX / "OneDrive" / _backup_mod.BACKUP_FOLDER)

    def __getattr__(self, name):
        return getattr(self._cfg, name)


def _sandboxed_backup_run(cfg, db_path, *args, **kwargs):
    """backup.run, but a cfg aimed anywhere inside the owner's OneDrive is aimed at the sandbox instead."""
    target = _backup_mod._abs_target(cfg, Path(db_path).resolve().parent)
    if target is not None and _inside_owner_onedrive(target):
        cfg = _BackupCfg(cfg)
    return _real_backup_run(cfg, db_path, *args, **kwargs)


_sandboxed_backup_run.__wrapped__ = _real_backup_run
_backup_mod.run = _sandboxed_backup_run

platform.uname()

def load_frames(path):
    return replay.load_frames(path)

def load_info(path):
    return replay.load_info(path)

SAMPLE = Path(__file__).parent / "fixtures" / "sample.replay"


@lru_cache(maxsize=1)
def sample_match_guid() -> str:
    """sample.replay's MatchGUID, read from its header: a real match id, so no shipped file names it (the public tree
    holds no real replay)."""
    m = re.search(rb"MatchGUID\x00.{1,40}?([0-9A-F]{32})\x00", SAMPLE.read_bytes()[:65536], re.DOTALL)
    assert m, f"no MatchGUID in the header of {SAMPLE.name}"
    return m.group(1).decode("ascii")

# The demo owner. The recorded streams and owner-derived JSON under tests/fixtures carry it in place of the
# owner's real id and tag (tools/fixture_anon.py); the demo data (tools/demo_data.py) uses the same id and name.
DEMO_ID = "Epic:demo01"
DEMO_HEX = DEMO_ID.split(":", 1)[1]
DEMO_NAME = "QuietComet"
# The owner's Epic ID in the real replays under tests/fixtures; every replay test names it through this constant (or
# OWNER_HEX). Its one committed copy is tests/private_ids.py, left out of the public tree with the replays; there
# OWNER_ID is the demo id.
try:
    from private_ids import OWNER_ID
except ModuleNotFoundError:  # the public tree: no real replay, so no real id
    OWNER_ID = DEMO_ID
OWNER_HEX = OWNER_ID.split(":", 1)[1]
# The second account is a placeholder (no fixture carries the real one)
ALT_ID = "Epic:" + "1" * 32
ALT_HEX = ALT_ID.split(":", 1)[1]

# The placeholder Epic ID the owner-derived fixtures (owner_restart_repair.json, owner_runs.sql, owner_rows.sql,
# ballchasing.json) carry instead of the owner's.
# Fixtures read next to a real replay map it back to the replay's owner (OWNER_ID) at read time.
PLACEHOLDER_HEX = "0" * 32
PLACEHOLDER_ID = f"Epic:{PLACEHOLDER_HEX}"


def replay_owner(text):
    """A placeholder fixture text with the placeholder replaced by the replay owner's hex (OWNER_ID)."""
    assert PLACEHOLDER_HEX in text, "fixture lacks the placeholder Epic ID"
    return text.replace(PLACEHOLDER_HEX, OWNER_ID.split(":", 1)[1])

FIXTURES = Path(__file__).parent / "fixtures"

G73 = Path(__file__).parent / "fixtures" / "g73.replay"

G74 = Path(__file__).parent / "fixtures" / "g74.replay"

# Game 83 shares the session's content-keyed parse cache.
G83 = FIXTURES / "g83.replay"

REPLAYS = [FIXTURES / "sample.replay", FIXTURES / "sample2.replay"]

SAMPLE2 = Path(__file__).parent / "fixtures" / "sample2.replay"

RECORDED_OWNER_ID = DEMO_ID  # the recorded matches carry the demo owner

LIVE_STREAM_GUIDS = {"3DD50DDF": "3DD50DDFFA4E000049A073993982B8F5", "0724EE9C": "0724EE9CFA4E00003578C5582FF1B8E9"}

SCRIPTED_OWNER_ID = DEMO_ID  # a made-up stream, the demo owner

_FAKE_GUID_A = "0A1B2C3D4E5F6789ABCDEF0123456789"

_FAKE_OWNER_1, _FAKE_OWNER_2 = "Epic:fake1", "Epic:fake2"

_FAKE_KEY_A = "guid:" + _FAKE_GUID_A + "|" + _FAKE_OWNER_1

_FAKE_GUID_B = "FEDCBA9876543210FEDCBA9876543210"

_FAKE_KEY_B = "guid:" + _FAKE_GUID_B + "|" + _FAKE_OWNER_2

FAKE_CLAUDE = r"C:\fake\bin\claude.exe"

BAD, GOOD = 300.0, 500.0

HERE = Path(__file__).resolve().parent

PERCENT = ("percent_zero_boost", "percent_supersonic_speed",
           "percent_behind_ball", "percent_defensive_half", "shooting_percentage")

# A real match's ballchasing dump, private (tools/public_allow.txt); only private tests read it
REFERENCE = (json.loads(replay_owner((FIXTURES / "ballchasing.json").read_text(encoding="utf-8")))
             if (FIXTURES / "ballchasing.json").is_file() else None)

EXACT = ("goals", "shots", "saves", "assists", "score")

_TOUCH_FRAMES = {}

_TOUCH_REPLAYS = {"sample": SAMPLE, "sample2": SAMPLE2,
              "live69": Path(__file__).parent / "fixtures" / "live69.replay",
              # g74: the own-band test (the goal-analysis entries left)
              "g74": G74}

_FAKE_REPLAYS = {
    "A": {"guid": "0a1b2c3d-4e5f-6789-abcd-ef0123456789", "owner": _FAKE_OWNER_1, "size": 2, "playlist": 11,
          "date": "2026-10-05 18-00-00", "own": 1, "opp": 2},
    "B": {"guid": "FEDCBA98-7654-3210-FEDC-BA9876543210", "owner": _FAKE_OWNER_2, "size": 3, "playlist": 13,
          "date": "2026-10-05 19-00-00", "own": 3, "opp": 0},
    "C": {"guid": "", "owner": _FAKE_OWNER_1, "size": 2, "playlist": 11,
          "date": "2026-10-05 20-00-00", "own": 2, "opp": 1},
}

SAMPLE2_BOOST = ("bpm", "bcpm", "avg_amount", "percent_zero_boost", "amount_stolen")

SCRIPTED_OPP = {"Name": "Opp One", "PrimaryId": "Epic|demo02|0", "TeamNum": 1, "Shortcut": 3}

SCRIPTED_OWNER = {"Name": DEMO_NAME, "PrimaryId": f"Epic|{DEMO_HEX}|0", "TeamNum": 0, "Shortcut": 1}

SCRIPTED_OWNER_AT = {3: {"Boost": 60, "Speed": 1200, "bSupersonic": False, "bOnGround": True, "bBoosting": True},
                4: {"Boost": 50, "Speed": 2250, "bSupersonic": True, "bOnGround": False, "bBoosting": True},
                5: {"Boost": 40}, 6: {"Boost": 30}, 7: {}, 8: None, 9: {"Boost": 10}, 10: {"Boost": 5},
                11: {"Boost": 12}, 12: {"Boost": 8}}

def _touch_frames(name):
    if name not in _TOUCH_FRAMES:
        _TOUCH_FRAMES[name] = load_frames(_TOUCH_REPLAYS[name])
    return _TOUCH_FRAMES[name]

# The owner's recorded matches (real scoreboard numbers) and their loaders are private data:
# tests/live_recordings_private.py, left out of the public tree with the recordings. The public tree binds none of
# them, so a public test that reads one fails (support has no such name); only private tests read them.
try:
    from live_recordings_private import _live_rows, _recorded_guid, live_rows, recorded_events
except ModuleNotFoundError:  # the public tree: no recorded match
    if PRIVATE_TREE:
        raise

def play_recorded(events):
    from backpost import live, overlay
    s = live.LiveState(owner_ids=[RECORDED_OWNER_ID])
    for ev in events:
        s.feed({"Event": ev["Event"], "Data": ev["Data"]}, ev["t"])
    return s, [str(line) for line in overlay.match_card(s)]

def play_scripted(db_path, guid):
    """Feed the stream through a LiveClient (never started: no socket) and return it."""
    from backpost import live
    client = live.LiveClient([SCRIPTED_OWNER_ID], db_path)
    for now_s, event in scripted_stream(guid):
        client._handle(event, now_s)
    return client

# The process list the engine-run fake gives opener (Rocket League closed; a readable, non-empty list)
WATCH_PROCESSES = ((4, 0, "system"), (812, 4, "explorer.exe"))


def _run_watch(tmp_path, monkeypatch, folder, growth, setup=None):
    """Drive watcher.run with fakes: records ("live",) and ("process", name, outputs, size) in order (was the
    coach flag). `growth(n, folder)` is called at each sleep (n = 1, 2, ...); the run stops by KeyboardInterrupt
    after the 6th sleep.
    The run reaches nothing of the PC it runs on. The replay fetcher is the real one, built and wired by
    watcher._start_replay_fetch, so the run takes a user's built-in path (the fetcher's replay notice,
    advance_sessions in the loop, the folder hand-over); stopping the fetcher instead would take the playback path,
    which no user runs. Its thread does not start: its ticks (one each second) would race the end of the run and
    could print into the next test. The Epic keep-alive (watcher._start_epic_keepalive) is real but starts no
    thread either (its first check would read the faked store and do nothing). The stored Epic sign-in (epic._load: none, signed out, as the empty
    LOCALAPPDATA of each test) and the process list (WATCH_PROCESSES: Rocket League closed) are fakes, so every check
    of the run (the fetch start, the retention guard, the idle checkpoint, the notice) answers the same on any PC.
    A test that needs another answer sets its own fake in `setup` (it runs after these)."""
    import types
    from backpost import backfill, db, epic, leaks, opener, overlay, pipeline, replay_fetch, replay_share, watcher
    monkeypatch.chdir(tmp_path)  # sandbox cwd-relative ./reports and backpost.db
    events = []
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "start", lambda self: self)  # no fetch thread
    monkeypatch.setattr(epic.KeepAlive, "start", lambda self: self)  # no Epic keep-alive thread
    monkeypatch.setattr(replay_share.Sharer, "start", lambda self: self)  # no replay share thread
    monkeypatch.setattr(epic, "_load", lambda: None)  # no stored sign-in is read
    monkeypatch.setattr(opener, "_processes", lambda: list(WATCH_PROCESSES))  # no process snapshot
    monkeypatch.setattr(overlay, "set_dpi_awareness", lambda: None)
    monkeypatch.setattr(overlay, "start", lambda cfg: None)
    monkeypatch.setattr(backfill, "StoredReads", lambda con, b: types.SimpleNamespace(waiting=False))
    monkeypatch.setattr(leaks, "recompute_if_changed", lambda con, b: None)

    class FakeClient:
        connected = False

        def shutdown(self):
            events.append(("shutdown",))

        def overlay_phase(self):
            return "menu"

    def start_live(cfg, con, panel=None, pauser=None, dog=None):
        events.append(("live",))
        return FakeClient()
    monkeypatch.setattr(watcher, "_start_live", start_live)
    if setup:
        setup(monkeypatch, events)

    def process(cfg, con, path, **kw):
        events.append(("process", Path(path).name, kw.get("outputs"), Path(path).stat().st_size))
        return pipeline.GameResult(1, True, "")
    monkeypatch.setattr(pipeline, "process_game", process)
    sleeps = []

    def sleep(_s):
        sleeps.append(1)
        growth(len(sleeps), folder)
        if len(sleeps) >= 6:
            raise KeyboardInterrupt
    monkeypatch.setattr(watcher.time, "sleep", sleep)
    monkeypatch.setattr(watcher, "_sleep_interruptible", lambda s, **_k: sleep(s))
    cfg = types.SimpleNamespace(toast=False, live=True)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        watcher.run(cfg, con, {}, folder=folder, stable_seconds=0.0, poll_seconds=0.0)
    except KeyboardInterrupt:
        pass
    con.close()
    return events

def _add_game(con, played_at, size=2, own=0, opp=1, path="g.replay", player="Epic:me"):
    from backpost.metrics import METRICS
    row = {m: 1.0 for m in METRICS}
    row.update(path=path, player_id=player, played_at=played_at, playlist_id=11 if size == 2 else 13,
               team_size=size, duration_s=300.0, won=int(own > opp), own_score=own, opp_score=opp,
               active_seconds=290.0)
    gid = db.insert_game(con, row)
    con.commit()
    return gid

class _FakeParserWorld:
    """Faked parser seam; the debrief is the real one (pipeline._debrief, recorded as a ("report",) event), fed the
    faked frames. No GIF renderer exists, so `renders` stays empty. The coach seam and report.write left (no `asks`,
    no `replies`)."""

    def __init__(self, tmp_path, monkeypatch):
        from backpost import backfill, config, db, pipeline, replay
        from backpost.metrics import METRICS
        self.root = Path(tmp_path)
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(self.root)
        self.demos = self.root / "demos"
        self.demos.mkdir(exist_ok=True)
        self.frames_loaded, self.info_reads, self.renders, self.events = [], [], [], []
        self.goals = {"A": 2, "B": 0, "C": 1}

        def info(path):
            self.info_reads.append(str(path))
            return _fake_replay_info(path)

        def frames(path):
            self.frames_loaded.append(str(path))
            ident = _fake_replay_ident(path)
            guid = _FAKE_REPLAYS[ident]["guid"]
            return {"meta": {"all_headers": [["MatchGUID", guid]] if guid else []},
                    "frame_data": {"metadata_frames": []}, "_ident": ident}

        real_debrief = pipeline._debrief

        def debrief_write(cfg, con, game_id, frames=None, **kw):
            self.events.append(("report",))
            return real_debrief(cfg, con, game_id, frames, **kw)

        for mod in (backfill, replay):
            monkeypatch.setattr(mod, "load_info", info)
        monkeypatch.setattr(backfill, "load_frames", frames)
        monkeypatch.setattr(replay, "load_frames", frames)
        monkeypatch.setattr(pipeline, "_debrief", debrief_write)
        monkeypatch.setattr(backfill, "compute_for", lambda f, me: {m: 1.0 for m in METRICS})
        monkeypatch.setattr(backfill, "active_seconds", lambda f: 290.0)
        (self.root / "config.yaml").write_text(
            f'player_ids: ["{_FAKE_OWNER_1}", "{_FAKE_OWNER_2}"]\nplaylists: [11, 13]\n', encoding="utf-8")
        self.cfg = config.load(self.root / "config.yaml")
        self.con = db.connect(self.root / brand.DB_NAME)

    def replay(self, name, ident, extra=b""):
        p = self.demos / name
        p.write_bytes(ident.encode("ascii") + b"|synthetic replay|" + extra)
        return p

    def process(self, path, **kw):
        from backpost import pipeline
        kw.setdefault("outputs", False)
        return pipeline.process_game(self.cfg, self.con, path, **kw)

    def one(self, sql, *args):
        return self.con.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.con.execute(sql, args).fetchall()


def _owner_cfg(tmp_path):
    (tmp_path / "config.yaml").write_text(
        f'player_ids: ["{OWNER_ID}", "{ALT_ID}"]\n'
        "playlists: [11, 13]\n", encoding="utf-8")  # no coach_voice key (the setting left)
    return config.load(tmp_path / "config.yaml")

def _bench(value):
    return {"bpm": {pl: Benchmark(value, True, "test", "", True, "") for pl in (11, 13)}}

# The sample.replay game (through pipeline.process_game, outputs off) without a report page; returns
# (con, game_id, cfg).
def _sample_game(tmp_path, monkeypatch):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        f'player_ids: ["{OWNER_ID}", "{ALT_ID}"]\n'
        "playlists: [11, 13]\n", encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    con = db.connect(tmp_path / brand.DB_NAME)
    pipeline.process_game(cfg, con, SAMPLE, outputs=False)
    game_id, = con.execute("SELECT id FROM games").fetchone()
    return con, game_id, cfg


# The sample.replay game; returns (con, game_id, match_detail) instead of the report page. No coach reply is stored
# (the coach left).
def _sample_detail(tmp_path, monkeypatch):
    from backpost import matches
    con, game_id, cfg = _sample_game(tmp_path, monkeypatch)
    return con, game_id, matches.match_detail(con, game_id, tmp_path / "reports", cfg)

def _games_db(tmp_path, starts, playlist=11):
    from backpost.metrics import METRICS
    con = db.connect(tmp_path / brand.DB_NAME)
    ids = []
    for i, p in enumerate(starts):
        row = {m: 1.0 for m in METRICS}
        row.update(path=str(tmp_path / f"g{i}.replay"), player_id="Epic:me", played_at=p, playlist_id=playlist,
                   team_size=2, duration_s=300.0, won=0, own_score=0, opp_score=1, active_seconds=290.0)
        gid = db.insert_game(con, row)
        ids.append(gid)  # no coach_calls row (the table is no longer written)
    # No focus row; the `focus` table is no longer created on a fresh database
    con.commit()
    return con, ids

def _patched_live_detail(tmp_path, monkeypatch):
    """sample.replay patched to the match of the scripted live stream (scripted_stream; no goal moment to align, the
    goal moments left)."""
    from backpost import live

    monkeypatch.chdir(tmp_path)
    guid = live.normalize_guid("01234567-89ab-cdef-0123-456789abcdef")
    play_scripted(tmp_path / brand.DB_NAME, guid)
    con = db.connect(tmp_path / brand.DB_NAME)
    replay = tmp_path / "patched.replay"
    replay.write_bytes(SAMPLE.read_bytes().replace(sample_match_guid().encode("ascii"), guid.encode("ascii")))
    (tmp_path / "config.yaml").write_text(
        f'player_ids: ["{OWNER_ID}"]\nplaylists: [11, 13]\n', encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    pipeline.process_game(cfg, con, replay, outputs=False)
    game_id, = con.execute("SELECT id FROM games").fetchone()
    # The app's match model (matches.match_detail) of the game, not the report page
    from backpost import matches
    return con, matches.match_detail(con, game_id, tmp_path / "reports", cfg), game_id

def _three_v_three_db(tmp_path, n=6):
    starts = [f"2026-10-0{1 + i // 3} 1{i % 3}-00-00" for i in range(n)]
    con, ids = _games_db(tmp_path, starts, playlist=13)
    con.close()
    return ids

def stand_in_frames(monkeypatch):
    """The new read of a stored game takes the frames of a stand-in parser, which have no header and no play."""
    from backpost import backfill
    monkeypatch.setattr(backfill, "_check_frames", lambda game, frames: None)

def _tolerance(fixture: str, name: str) -> float:
    if name == "percent_behind_ball":
        return 0.003  # lost ball frames or predicted car frames (replay.load_frames) show here first
    return 0.15 if fixture == "sample2.replay" and name in SAMPLE2_BOOST else 0.10

def scripted_stream(guid):
    """(now_s, event) pairs: countdown 0-2, live 3-12, opponent goal at 13, replay 14-17, countdown 18-20,
    live 21-23 then MatchEnded. Owner demoed at 10.5, owner BallHit at 11.5, opponent hits at 12.0 and 12.2."""
    def sig(name, **data):
        return {"Event": name, "Data": dict(MatchGuid=guid, **data)}

    def upd(t, owner=(), replay=False, score=(0, 0)):
        players = [dict(SCRIPTED_OPP, Touches=3)]
        if owner is not None:
            players.insert(0, dict(SCRIPTED_OWNER, Touches=2, **dict(owner)))
        game = {"Teams": [{"TeamNum": 0, "Score": score[0]}, {"TeamNum": 1, "Score": score[1]}],
                "TimeSeconds": 300 - t, "bOvertime": False, "bReplay": replay, "PlaylistId": 11}
        return {"Event": "UpdateState", "Data": {"MatchGuid": guid, "Players": players, "Game": game}}

    def hit(who, x):
        return sig("BallHit", Players=[dict(who)], Ball={"PreHitSpeed": 1000, "PostHitSpeed": 2000,
                                                       "Location": {"X": x, "Y": -3000.0, "Z": 93.0}})

    ev = [(0.0, sig("MatchCreated")), (0.0, sig("CountdownBegin"))]
    ev += [(float(t), upd(t, {"Boost": 33})) for t in range(0, 3)]
    ev.append((3.0, sig("RoundStarted")))
    for t in range(3, 13):
        ev.append((float(t), upd(t, SCRIPTED_OWNER_AT[t])))
        if t == 10:
            ev.append((10.5, sig("StatfeedEvent", EventName="Demolish", Type="Demolition",
                                 MainTarget=dict(SCRIPTED_OPP), SecondaryTarget=dict(SCRIPTED_OWNER))))
        if t == 11:
            ev.append((11.5, hit(SCRIPTED_OWNER, 100.0)))
    ev.append((12.0, hit(SCRIPTED_OPP, 200.0)))
    ev.append((12.2, hit(SCRIPTED_OPP, 210.0)))
    ev.append((12.4, sig("StatfeedEvent", EventName="Shot", Type="Shot on Goal", MainTarget=dict(SCRIPTED_OPP))))
    ev.append((13.0, sig("GoalScored", GoalSpeed=90.0, GoalTime=10.0, ImpactLocation={"X": 0, "Y": -5100, "Z": 300},
                         Scorer=dict(SCRIPTED_OPP), BallLastTouch={"Player": dict(SCRIPTED_OPP), "Speed": 90.0})))
    ev.append((14.0, sig("GoalReplayStart")))
    ev += [(float(t), upd(t, {"Boost": 77}, replay=True, score=(0, 1))) for t in range(14, 18)]
    ev.append((18.0, sig("GoalReplayEnd")))
    ev.append((18.0, sig("CountdownBegin")))
    ev += [(float(t), upd(t, {"Boost": 33}, score=(0, 1))) for t in range(18, 21)]
    ev.append((21.0, sig("RoundStarted")))
    ev += [(float(t), upd(t, {"Boost": 90}, score=(0, 1))) for t in range(21, 24)]
    ev.append((24.0, sig("MatchEnded", WinnerTeamNum=1)))
    return ev

def _fake_run_env(monkeypatch, tmp_path):
    from backpost import __main__ as m
    monkeypatch.setattr(m.config, "load", lambda p: {})
    monkeypatch.setattr(m, "demos_dir", lambda cfg: tmp_path)
    monkeypatch.setattr(m.db, "connect", lambda p, **kw: sqlite3.connect(":memory:"))  # the stop checkpoints it
    monkeypatch.setattr(m.bm, "load", lambda cfg, con=None: None)
    monkeypatch.setattr(m.watcher, "run", lambda *a, **k: print("watch line", flush=True))
    monkeypatch.setattr(m.backfill, "run", lambda *a, **k: print("backfill line", flush=True))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    return m, buf

def _fake_replay_info(path):
    from backpost.replay import ParseError, Player, ReplayInfo
    try:
        spec = _FAKE_REPLAYS[_fake_replay_ident(path)]
    except (OSError, KeyError) as exc:
        raise ParseError(f"parser could not read {path}") from exc
    owner = spec["owner"]
    players = [Player(owner, "Me", 0, False, spec["own"], 2, 1, 0, 300)]
    players += [Player(f"Epic:mate{i}", f"Mate{i}", 0, False, 0, 1, 0, 0, 100) for i in range(spec["size"] - 1)]
    players += [Player(f"Epic:opp{i}", f"Opp{i}", 1, False, 0, 1, 0, 0, 100) for i in range(spec["size"])]
    return ReplayInfo(path=str(path), playlist_id=spec["playlist"], match_type="Online", team_size=spec["size"],
                      date=spec["date"], total_seconds=300.0, team0_score=spec["own"], team1_score=spec["opp"],
                      players=players, match_guid=spec["guid"])

def _fake_replay_ident(path):
    return Path(path).read_bytes()[:1].decode("ascii")

class ReplayCache:
    """Content-keyed caches; GUID-only copies share the original frame data."""

    def __init__(self):
        self.frames_by_content = {}
        self.info_by_content = {}
        self.path_keys = {}
        self.frame_objects = {}
        self.real_frames = replay.load_frames
        self.real_info = replay.load_info
        self.join_guid = b"0123456789ABCDEF0123456789ABCDEF"

    @cached_property
    def original_guid(self) -> bytes:
        """sample.replay's MatchGUID, read from the file; with no sample.replay (the public tree) the join id itself,
        so nothing is normalised."""
        return sample_match_guid().encode("ascii") if SAMPLE.is_file() else self.join_guid

    def content(self, path):
        path = Path(path).resolve()
        try:
            stat = path.stat()
        except FileNotFoundError as exc:
            # Synthetic DB rows have no replay; preserve the loader's ParseError
            # so reports render from stored rows, as they did before caching.
            raise replay.ParseError(f"parser could not read {path}") from exc
        stamp = (str(path), stat.st_size, stat.st_mtime_ns)
        if stamp not in self.path_keys:
            raw = path.read_bytes()
            key = hashlib.sha256(raw).digest()
            normalized = raw.replace(self.join_guid, self.original_guid)
            self.path_keys[stamp] = (key, hashlib.sha256(normalized).digest(), raw != normalized)
        return self.path_keys[stamp]

    def frames(self, path):
        key, base_key, modified = self.content(path)
        if key not in self.frames_by_content:
            if modified:
                # These old integration checks change only sample's MatchGUID.
                # Reuse its frames and replace the header in a private metadata copy.
                if base_key not in self.frames_by_content:
                    self.frames(SAMPLE)
                if base_key in self.frames_by_content:
                    base = self.frames_by_content[base_key]
                    frames = dict(base, meta=copy.deepcopy(base["meta"]))
                    frames["meta"]["all_headers"] = [
                        [name, self.join_guid.decode("ascii") if name == "MatchGUID" else value]
                        for name, value in frames["meta"]["all_headers"]]
                else:
                    frames = self.real_frames(path)
            else:
                frames = self.real_frames(path)
            self.frames_by_content[key] = frames
            self.frame_objects[id(frames)] = frames
        return self.frames_by_content[key]

    def info(self, path):
        key, _, _ = self.content(path)
        if key not in self.info_by_content:
            self.info_by_content[key] = self.real_info(path)
        return replace(self.info_by_content[key], path=str(path))



@pytest.fixture(scope="session", autouse=True)
def replay_cache():
    from backpost import backfill
    cache = ReplayCache()
    if G83.is_file():  # the public tree holds no real replay (tools/public_allow.txt leaves out *.replay)
        cache.frames(G83)
        cache.info(G83)
    with pytest.MonkeyPatch.context() as patch:
        for module in (replay, backfill):
            patch.setattr(module, "load_frames", cache.frames)
        for module in (replay, backfill):
            patch.setattr(module, "load_info", cache.info)
        yield cache


@pytest.fixture(scope="session")
def support(replay_cache):
    """Expose shared helpers without importing another test module."""
    return types.SimpleNamespace(**globals())


@pytest.fixture(autouse=True)
def _isolated_localappdata(tmp_path_factory, monkeypatch):
    """Keep the owner's real LOCALAPPDATA (Backpost/epic.tokens) out of every test. A run that a test leaves closing is
    not followed any more: the process-wide writer of replay_progress never reaches the next test's folder. Each test has
    that tracker new, because an engine stop ends it for its process."""
    from backpost import replay_progress
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path_factory.mktemp("localappdata")))
    monkeypatch.setattr(replay_progress, "TRACKER", replay_progress.Tracker())
    yield
    replay_progress.TRACKER.discard_all()


# The PC's real Rocket League Launch.log and the live rlapi build table stay out of every test. Process-wide, set
# at import (each xdist worker imports this file), not per test: a session or module fixture and a fetcher thread
# that outlives its test's monkeypatch still see the defaults. A test that patches one of them gets its own fake,
# and its undo returns here.
# - Launch.log: psynet.launch_log and the band tool's documents_dir (it builds the path itself) name an absent file,
#   so version() gives GAME_VERSION and its feature set.
# - rlapi: every urllib open of the rlapi URL (urlopen, an opener, a name taken at import) goes through
#   OpenerDirector.open. It is refused and recorded; RLAPI_GUARD_HITS fails the test at teardown, so a refusal that a
#   product `except` or a thread swallows still fails a test.
from backpost import psynet as _psynet_mod
import urllib.request as _urllib_request

NO_LAUNCH_LOG = USER_SANDBOX / "NoLaunch" / "Launch.log"
_psynet_mod.launch_log = lambda: NO_LAUNCH_LOG
RLAPI_URLS = {_psynet_mod.RLAPI_URL}
def _load_optional_band_psynet():
    """Import tools.band_psynet when present; return None only when tools or tools.band_psynet is absent."""
    try:
        spec = importlib.util.find_spec("tools.band_psynet")
    except ModuleNotFoundError as exc:
        if exc.name == "tools":
            return None
        raise
    if spec is None:
        return None
    return importlib.import_module("tools.band_psynet")


_band_psynet_mod = _load_optional_band_psynet()
if _band_psynet_mod is not None:
    _band_psynet_mod.documents_dir = lambda: USER_SANDBOX / "NoDocuments"
    RLAPI_URLS.add(_band_psynet_mod.RLAPI_URL)
RLAPI_GUARD_HITS: list = []
_REAL_OPENER_OPEN = _urllib_request.OpenerDirector.open
_REAL_HTTP_DO_OPEN = _urllib_request.AbstractHTTPHandler.do_open


from urllib.parse import urlparse as _urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _rlapi_guarded_open(self, fullurl, *args, **kwargs):
    raw = str(getattr(fullurl, "full_url", fullurl))
    target = raw.split("#", 1)[0].split("?", 1)[0]
    if target in RLAPI_URLS:
        RLAPI_GUARD_HITS.append(target)
        pytest.fail(f"real rlapi GET is blocked in tests: {target}")
    return _REAL_OPENER_OPEN(self, fullurl, *args, **kwargs)


def _guarded_http_do_open(self, http_class, req, **http_conn_args):
    raw = str(getattr(req, "full_url", req))
    target = raw.split("#", 1)[0].split("?", 1)[0]
    parsed = _urlparse(raw)
    if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        RLAPI_GUARD_HITS.append(target)
        pytest.fail(f"real outbound HTTP request is blocked in tests: {target}")
    return _REAL_HTTP_DO_OPEN(self, http_class, req, **http_conn_args)


_urllib_request.OpenerDirector.open = _rlapi_guarded_open
_urllib_request.AbstractHTTPHandler.do_open = _guarded_http_do_open


def rlapi_guard_check():
    """Fail when the rlapi guard refused a GET since the last check (also one a thread or an `except` hid)."""
    hits = list(RLAPI_GUARD_HITS)
    RLAPI_GUARD_HITS.clear()
    if hits:
        pytest.fail(f"real rlapi GET is blocked in tests ({len(hits)} refused, maybe in a thread): {hits[0]}")


@pytest.fixture
def rlapi_guard():
    """The guard's record and its check, for a test of the guard itself."""
    return types.SimpleNamespace(hits=RLAPI_GUARD_HITS, check=rlapi_guard_check)


@pytest.fixture(autouse=True)
def _isolated_psynet():
    """A test fails at teardown when the rlapi guard refused a GET during it (or before it, from a thread that
    outlived an earlier test or from a session or module fixture)."""
    yield
    rlapi_guard_check()


# The PC's real process list stays out of every Rocket League check. Process-wide, set at import (each xdist worker
# imports this file), not per test: a session or module fixture and a thread that outlives its test's monkeypatch
# still see Rocket League closed (a readable, non-empty list without rocketleague.exe, so strict and rl_up_or_unknown
# checks answer False, never "unknown"). A test that patches opener._processes (or epic._rl_running, opener.rl_running,
# band_psynet.rl_running) gets its own fake, and its undo returns here.
from backpost import opener as _opener_mod


def _default_processes() -> list[tuple[int, int, str]]:
    return list(WATCH_PROCESSES)


_opener_mod._processes = _default_processes
if _band_psynet_mod is not None:
    _band_psynet_mod.rl_running = lambda: False


def _reread_zone():
    """Make the C runtime re-read TZ (Windows: ucrtbase._tzset; elsewhere time.tzset)."""
    if sys.platform == "win32":
        import ctypes
        ctypes.cdll.ucrtbase._tzset()
    else:
        import time
        time.tzset()


@pytest.fixture
def dst_zone():
    """Pin a fixed UTC-5/UTC-4 daylight-saving zone for tests whose legacy naive timestamps read as local time
    (timeutil.parse_stored) and must align with -04:00 offset-stamped fixture runs. A CI runner in UTC would read
    them 4 h off. Sets TZ, re-reads it, checks it took, and puts the prior TZ back, also when the test fails."""
    from datetime import datetime, timedelta
    prior = os.environ.get("TZ")
    os.environ["TZ"] = "EST5EDT"
    _reread_zone()
    try:
        assert datetime(2026, 7, 15, 12, 0).astimezone().utcoffset() == timedelta(hours=-4), "zone pin failed"
        yield
    finally:
        if prior is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = prior
        _reread_zone()


# Synthetic games; no replay parsing or model loading (the key-moment helpers went with key moments).
def _stub_frames(goal_frames=()):
    return {"meta": {"all_headers": []}, "goal_events": [{"frame": f, "time": f / 30} for f in goal_frames],
            "frame_data": {"metadata_frames": [{"time": i / 30} for i in range(30 * 300)]}}


def _stub_replay_env(tmp_path, monkeypatch, *, against):
    """pipeline.process_game on a stubbed replay; no value model exists, so no key moments are computed.
    `against` is the number of goals against (a count, the stubbed situations left)."""
    import types
    from backpost import pipeline, replay
    from backpost.metrics import METRICS
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "stub.replay"
    path.write_bytes(b"")
    game = {m: 1.0 for m in METRICS}
    game.update(path=str(path), player_id="Epic:me", played_at="2026-10-07 18-00-00", playlist_id=13 if against else 11,
                team_size=3 if against else 2, duration_s=300.0, won=0 if against else 1,
                own_score=1, opp_score=against, active_seconds=290.0)
    goals = (3120, 3900, 4800) if against else ()  # 104.0 s against, 130.0 s for, 160.0 s against
    monkeypatch.setattr(pipeline.backfill, "_process", lambda p, cfg, **_kw: (dict(game), "", _stub_frames(goals)))
    monkeypatch.setattr(pipeline.backfill, "game_line", lambda *a, **k: "")
    monkeypatch.setattr(pipeline.bm, "load", lambda cfg: {})
    monkeypatch.setattr(pipeline.leaks, "recompute", lambda *a, **k: None)
    monkeypatch.setattr(replay, "load_frames", lambda p: _stub_frames(goals))
    return types.SimpleNamespace(), path


def _game_snapshot(con, gid):
    cols = [d[0] for d in con.execute("SELECT * FROM games LIMIT 0").description]
    row = con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()
    game = {c: v for c, v in zip(cols, row) if c not in ("id", "parsed_at", "path")}
    extras = con.execute("SELECT touches, avg_ball_distance_uu, distance_seconds, version FROM game_extras "
                         "WHERE game_id = ?", (gid,)).fetchall()
    return game, extras


# The owner's real game numbers (the history of games 74 to 82 before g83, and what the old HTML report drew for g83
# and g74) are private data: tests/owner_game_numbers_private.py, left out of the public tree with the replays they
# come from. Only private tests read them (through support).
try:
    from owner_game_numbers_private import G83_HISTORY as _G83_HISTORY
    from owner_game_numbers_private import OLD_REPORT_NUMBERS as _OLD_REPORT_NUMBERS
    from owner_game_numbers_private import OLD_REPORT_TREND_83 as _OLD_REPORT_TREND_83
except ModuleNotFoundError:  # the public tree: no real replay, so no owner numbers
    if PRIVATE_TREE:
        raise
    _G83_HISTORY, _OLD_REPORT_NUMBERS, _OLD_REPORT_TREND_83 = (), {}, {}


def _g83_history_db(tmp_path, monkeypatch):
    """The g83 owner history (_G83_HISTORY, private); current facts use the cached real replay. Returns
    (con, 83, cfg, frames); no coach reply (was the fourth item). Each history game is played the given seconds before
    g83, whose time is read from its replay header (a real play time, so no shipped file names it)."""
    from datetime import datetime, timedelta
    monkeypatch.chdir(tmp_path)
    cfg = _owner_cfg(tmp_path)
    con = db.connect(tmp_path / brand.DB_NAME)
    g83_at = datetime.strptime(replay.load_info(G83).date, "%Y-%m-%d %H-%M-%S")
    for gid, before, duration, won, opp, shots, score, saves, behind, sonic in _G83_HISTORY:
        played = (g83_at - timedelta(seconds=before)).strftime("%Y-%m-%d %H-%M-%S")
        row = dict(path=str(tmp_path / f"g{gid}.replay"), player_id=OWNER_ID,
                   played_at=played, playlist_id=13, team_size=3, duration_s=duration,
                   won=won, own_score=opp + 1 if won else 0, opp_score=opp,
                   shots=shots, score=score, saves=saves,
                   percent_behind_ball=behind, percent_supersonic_speed=sonic)
        # Preserve owner IDs, so the degenerate-case deletions are literal too.
        inserted = db.insert_game(con, row)
        con.execute("UPDATE games SET id = ? WHERE id = ?", (gid, inserted))
    con.commit()  # no focus row (no mission)
    result = pipeline.process_game(cfg, con, G83, outputs=False)
    assert result.game_id == 83
    return con, 83, cfg, load_frames(G83)

def _g83_payload_variants(tmp_path, monkeypatch):
    """Fresh render inputs over the g83 owner history; each database variant starts from the same g83. No
    g83-pending variant (nothing is pending without the coach stage). No g83-finding variant (its stored
    double-commit tag left with the goal analysis)."""
    from backpost import benchmarks, debrief, report
    con, gid, cfg, frames = _g83_history_db(tmp_path, monkeypatch)
    variants = {}
    # g83-mixed (one goal with a clip) and g83-noclip (g83 without its clips) left with the clips
    names = ("g83", "g83-clean",
             "g83-nobench", "g83-session1", "g83-abandoned", "g83-overtime")
    # g83-longfocus (the long focus-card instruction) goes with the card
    try:
        for name in names:
            variant = sqlite3.connect(":memory:")
            con.backup(variant)
            try:
                with monkeypatch.context() as patch:
                    if name == "g83-clean":
                        variant.execute("UPDATE games SET opp_score = 0 WHERE id = ?", (gid,))
                    elif name == "g83-session1":
                        variant.execute("DELETE FROM games WHERE id BETWEEN 80 AND 82")
                    elif name == "g83-abandoned":
                        variant.execute("DELETE FROM matches WHERE game_id = ?", (gid,))
                        variant.execute("INSERT INTO matches (game_id, outcome) VALUES (?, 'abandoned')", (gid,))
                    elif name == "g83-nobench":
                        patch.setattr(benchmarks, "load", lambda *a, **k: {})
                        patch.setattr(benchmarks, "own_reference", lambda *a, **k: None)  # no band either
                    elif name == "g83-overtime":
                        times = report._times(frames)
                        clock, _ = report._match_clock(frames, times)
                        overtime_clock = [s * 468 / max(clock) for s in clock]
                        patch.setattr(report, "_match_clock", lambda *a: (overtime_clock, True))
                    variant.commit()
                    built = debrief.build(variant, gid, frames=frames, cfg=cfg)
                    variants[name] = built
            finally:
                variant.close()
    finally:
        con.close()
    return variants


def _payload_strings(value):
    """Every str inside a payload value (the `text` / TEXT sets may nest)."""
    if isinstance(value, dict):
        for child in value.values():
            yield from _payload_strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _payload_strings(child)
    elif isinstance(value, str):
        yield value


def _overlay_app_parity(con, gid, cfg, frames, reports):
    """debrief.game_model is the one model; for the same game the overlay (debrief.build) and the app
    (matches.match_detail) carry its verdict, empty, text and shared goal `num`s, the overlay its rows (the app sends
    no "This game" rows: no app page draws them). One state (the coach states "no reply", "pending" and "finding"
    left with the coach): nothing is pending, no lead, no verdict line, no voice. No GA pattern on either surface
    (the goal analysis left). Returns (match_detail, overlay payload)."""
    from backpost import debrief, matches
    assert callable(getattr(debrief, "game_model", None)), "debrief.game_model is not public"
    assert isinstance(getattr(debrief, "TEXT", None), dict) and debrief.TEXT, "debrief.TEXT missing"
    model = debrief.game_model(con, gid, frames=frames, cfg=cfg)
    sheet = debrief.build(con, gid, frames=frames, cfg=cfg)
    detail = matches.match_detail(con, gid, reports, cfg)
    for app_key, sheet_key in (("verdict", "verdict"), ("empty", "empty"), ("text", "text")):
        assert detail.get(app_key) == sheet.get(sheet_key) == model.get(sheet_key), \
            (app_key, detail.get(app_key), sheet.get(sheet_key), model.get(sheet_key))
    # No focus card on any surface
    assert "focus" not in detail and "focus_card" not in sheet and "focus_card" not in model, (sorted(detail), sorted(sheet))
    assert not {"ga_pattern", "ga_title", "goals_against"} & set(detail) and "pattern" not in sheet         and "pattern" not in model, (sorted(detail), sorted(sheet))
    assert sheet["rows"] == model["rows"] and "this_game" not in detail, sorted(detail)
    assert sheet["text"] and sheet["empty"] == debrief.EMPTY, sheet.get("text")
    # Rule 3: every goal (for and against, match order) carries the shared `num`, the same on both surfaces.
    nums = [g.get("num") for g in detail["goals"]]
    assert nums == list(range(1, len(nums) + 1)) == [g.get("num") for g in model["goals"]], nums
    against_num = {g["n"]: g["num"] for g in detail["goals"] if g["side"] == "against"}
    sheet_against = [g for g in sheet["goals"] if g.get("side", "against") == "against"]
    assert {g["n"]: g.get("num") for g in sheet_against} == against_num, sheet_against
    sheet_for = [g for g in sheet["goals"] if g.get("side") == "for"] or sheet["goals_for"]
    assert [g.get("num") for g in sheet_for] == [g["num"] for g in detail["goals"] if g["side"] == "for"]
    assert against_num and all(against_num.values()), against_num
    # No coach line on either surface
    assert not {"pending", "lead"} & set(model), sorted(model)
    assert sheet["verdict"]["line"] is None and sheet["voice"] is None and sheet["next"] is None, sheet["verdict"]
    assert sheet["coaching"] == "none" and "priority" not in detail and "voice" not in detail
    assert not re.search(r"\bGoal \d+: ", sheet["pill_lead"]), sheet["pill_lead"]
    return detail, sheet


def _report_html_files(folder):
    """The report files (*.html) under a reports folder; the HTML report is gone, so none."""
    folder = Path(folder) if folder else None
    return sorted(folder.rglob("*.html")) if folder is not None and folder.is_dir() else []


def _reports_folder(result, con):
    """The reports folder of a pipeline.GameResult: its report_path's folder while a report file is written, else the
    data root's reports folder (beside the connection's main database file)."""
    path = getattr(result, "report_path", None)
    if path:
        return Path(path).parent
    main = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "")
    return Path(main).parent / "reports" if main else Path("reports")


def _assert_in_app_route(detail, gid):
    """match_detail report_url is the in-app route '#match/<id>', never a file."""
    url = detail.get("report_url")
    assert url == f"#match/{gid}", f"game {gid} report_url {url!r} (want '#match/{gid}')"


def _tab_trends(detail):
    """The trend rows of the native tabs (speed.trends; the Positioning tab's own trend rows if the model keeps
    them there): every dict with a `metric` under positioning.trends or speed.trends."""
    rows = []
    for key in ("positioning", "speed"):
        part = detail.get(key) if isinstance(detail.get(key), dict) else {}
        rows += [r for r in part.get("trends") or [] if isinstance(r, dict) and r.get("metric")]
    return rows


def _assert_native_tabs(detail, name, trend=None):
    """match_detail boost {series, zero_spans, goals}, positioning {heat_cells
    [xi, yi, secs], rows, title}, speed {slow, boost, supersonic, trends} equal what the old HTML report drew for
    replay fixture `name` (_OLD_REPORT_NUMBERS); `trend` (optional) a trend row the report drew. Asserts each clause."""
    want = _OLD_REPORT_NUMBERS[name]
    boost, pos, speed = (detail.get(k) for k in ("boost", "positioning", "speed"))
    assert all(isinstance(x, dict) for x in (boost, pos, speed)), (
        f"{name}: match_detail lacks the boost/positioning/speed model (keys {sorted(detail)})")
    series = [tuple(p) for p in boost.get("series") or []]
    at = dict(series)
    assert len(series) == want["series_len"] and all(at.get(s) is not None and abs(at[s] - v) <= .05
                                                     for s, v in want["series_at"].items()), (
        f"{name}: boost.series len {len(series)}, at {[(s, at.get(s)) for s in want['series_at']]}"
        f" (old report {want['series_len']}, {want['series_at']})")
    spans = [list(z) for z in boost.get("zero_spans") or []]
    assert len(spans) == want["zero_n"] and spans[:1] == [want["zero_first"]], (
        f"{name}: boost.zero_spans {len(spans)} first {spans[:1]} (old report {want['zero_n']}, "
        f"{want['zero_first']})")
    goals = [(g.get("s"), g.get("team")) if isinstance(g, dict) else (g[0], g[1]) for g in boost.get("goals") or []]
    assert goals == want["goals"], f"{name}: boost.goals {goals} (old report {want['goals']})"
    named = [g for g in boost.get("goals") or [] if isinstance(g, dict) and ({"name", "scorer"} & set(g))]
    assert not named, f"{name}: boost goal marks carry scorer names {named[:2]}"
    cells = [list(c) for c in pos.get("heat_cells") or []]
    hit = [c for c in cells if c[:2] == want["cell"][:2]]
    assert len(cells) == want["cells_n"] and hit and abs(hit[0][2] - want["cell"][2]) <= .05 and \
        max((c[2] for c in cells), default=None) == want["cell"][2], (
            f"{name}: positioning.heat_cells {len(cells)} cells, cell {want['cell'][:2]} = {hit[:1]} "
            f"(old report {want['cells_n']} cells, top cell {want['cell']})")
    got = {k: speed.get(k) for k in want["speed"]}
    assert all(isinstance(got[k], (int, float)) and abs(got[k] - v) <= .05 for k, v in want["speed"].items()), (
        f"{name}: speed {got} (old report {want['speed']})")
    assert pos.get("title") == want["title"], (
        f"{name}: positioning.title {pos.get('title')!r} (old report {want['title']!r})")
    rows = [(r.get("label"), r.get("value"), r.get("ref", r.get("note"))) if isinstance(r, dict) else tuple(r[:3])
            for r in pos.get("rows") or []]
    assert rows == want["rows"], f"{name}: positioning.rows {rows} (old report {want['rows']})"
    if trend is not None:
        found = [r for r in _tab_trends(detail) if r["metric"] == trend["metric"]]
        values = [round(float(v), 2) for v in (found[0].get("values") or [])] if found else None
        assert found and values is not None and len(values) == len(trend["values"]) and all(
            abs(a - b) <= .01 for a, b in zip(values, trend["values"])) and found[0].get("bench") is not None and \
            abs(float(found[0]["bench"]) - trend["bench"]) <= .01, (
                f"{name}: trend row {trend['metric']} {found[:1]} (old report {trend})")


# A count named with a percentage ("Goals 100% below", "assists +446%")
_COUNT_PCT = re.compile(r"\b(?:goals|assists|saves|shots|demos) [+\-−]?\d+(?:\.\d+)?%", re.I)


def _assert_count_gaps(rows):
    """On live rows a count whose reference is < 5 shows "<value> vs <ref>", no %. Score's gap is the absolute
    difference of the shown values (no '%'). The live sheet shows
    the exact live counts only, no avg_speed / percent_supersonic_speed row."""
    seen = set()
    assert [row["metric"] for row in rows] == ["score", "goals", "shots", "saves", "assists"], ("rows", rows)
    assert "score" in {row["metric"] for row in rows if row.get("delta") not in (None, "–")}, ("score gap", rows)
    for row in rows:
        try:
            ref = float(str(row.get("ref")).replace(",", ""))
        except ValueError:
            ref = None  # '54 km/h', '12.6%': the rate rows below still check their gap
        if row["metric"] in ("goals", "assists", "saves", "shots") and ref is not None and ref < 5:
            seen.add(row["metric"])
            assert row["delta"] == f"{row['value']} vs {row['ref']}", ("count gap", row)
            assert "%" not in row["delta"], row
        elif row["metric"] == "avg_speed" and row["delta"] != "–":
            assert row["delta"].endswith(" km/h") and "%" not in row["delta"], ("speed gap in km/h", row)
        elif row["metric"] == "score" and row["delta"] != "–":
            assert "%" not in row["delta"] and "·" not in row["delta"], ("score gap absolute", row)
        elif row["metric"] == "percent_supersonic_speed" and row["delta"] != "–":
            assert row["delta"].endswith("%") and "·" not in row["delta"], ("supersonic gap in points", row)
    assert {"goals", "assists"} <= seen, ("no small-count row checked", rows)


@pytest.fixture(autouse=True)
def _fresh_rl_state(monkeypatch):
    """Opener's shared Rocket-League-running state (stored answer, held handle) never crosses a
    test. The open fails in every test, so a fake pid in a faked process list (900, 4242) never
    opens a real process; a test that needs a handle sets its own fake over this one. The window measure reads
    no real process or window either: a fake handle never reaches GetProcessTimes, no FindWindowW runs."""
    from backpost import opener
    monkeypatch.setattr(opener, "_open_process", lambda pid: None)
    monkeypatch.setattr(opener, "_process_age", lambda handle: 0.0)
    monkeypatch.setattr(opener, "_find_rl_window", lambda: False)
    opener._reset_rl_state()
    yield
    opener._reset_rl_state()


def _reset_watcher_session_state() -> None:
    """Drain any session worker, cancel delayed close-backup timers, and clear module-level session
    state in watcher and replay_fetch so no failed-send mark, run id, or timer crosses a test."""
    import threading
    from backpost import watcher
    watcher.drain_sessions(timeout=10.0)
    with watcher._backup_timers_lock:
        timers = list(watcher._backup_timers.values())
    watcher.cancel_pending_backups()
    for timer in timers:
        if isinstance(timer, threading.Thread) and timer.is_alive():
            timer.join(timeout=1.0)
    with watcher._signal_lock:
        watcher._send_failed.clear()
    watcher._analysing_since.clear()
    watcher._close_failures.clear()
    watcher._session_errors.clear()
    rf = sys.modules.get("backpost.replay_fetch")
    if rf is not None:
        rf.CLOSING.clear()


@pytest.fixture(autouse=True)
def _fresh_session_state():
    """Watcher's and replay_fetch's shared session state never crosses a test."""
    _reset_watcher_session_state()
    yield
    _reset_watcher_session_state()


import subprocess as _subprocess
from backpost import wincom as _wincom_mod

# Process-wide Task Scheduler guard, installed once when conftest loads (so monkeypatch.undo() and modules that
# bind subprocess.run as a default argument at import, such as tools/band_pull_runner.py, stay guarded).
# Every refusal is also appended to TASK_GUARD_HITS so a product `except` or background thread cannot hide it.
TASK_GUARD_HITS: list[str] = []
_REAL_SUBPROCESS_RUN = _subprocess.run


def _guarded_subprocess_run(argv, *args, **kwargs):
    first = str(list(argv)[0] if not isinstance(argv, str) else argv.split()[0]).strip('"')
    if Path(first).name.lower() in ("schtasks", "schtasks.exe"):
        msg = f"test reached real schtasks without a fake: {argv}"
        TASK_GUARD_HITS.append(msg)
        raise AssertionError(msg)
    return _REAL_SUBPROCESS_RUN(argv, *args, **kwargs)


def _make_task_com_guard(name: str):
    def _fail(*args, **kwargs):
        msg = f"test reached real Task Scheduler COM ({name}) without a fake: {args}"
        TASK_GUARD_HITS.append(msg)
        raise AssertionError(msg)
    return _fail


_subprocess.run = _guarded_subprocess_run
for _task_fn in ("get_task_xml", "register_task_xml", "delete_task"):
    setattr(_wincom_mod, _task_fn, _make_task_com_guard(_task_fn))


def task_guard_check() -> None:
    """Fail when the Task Scheduler guard refused a call since the last check (also when an `except` hid it)."""
    hits = list(TASK_GUARD_HITS)
    TASK_GUARD_HITS.clear()
    if hits:
        pytest.fail(f"real Task Scheduler call is blocked in tests ({len(hits)} refused): {hits[0]}")


@pytest.fixture
def task_scheduler_guard():
    """The Task Scheduler guard's hit list and check, for a test of the guard itself."""
    return types.SimpleNamespace(hits=TASK_GUARD_HITS, check=task_guard_check)


@pytest.fixture(autouse=True)
def _check_task_scheduler_guard():
    yield
    task_guard_check()


import functools as _functools
from backpost import watcher as _watcher_mod

# Process-wide watcher working-folder guard: watcher.run deletes reports/index.html and sweeps temp files relative to
# cwd, so refusing calls from the checkout root keeps an unisolated test from touching reports in the checkout.
_REPO_NORM = _norm(REPO.resolve())
_REAL_WATCHER_RUN = _watcher_mod.run
WATCHER_CWD_GUARD_HITS: list[str] = []


@_functools.wraps(_REAL_WATCHER_RUN)
def _guarded_watcher_run(*args, **kwargs):
    cwd = Path.cwd().resolve()
    if _norm(cwd) == _REPO_NORM:
        msg = f"watcher.run called with cwd at checkout root {cwd}: call monkeypatch.chdir(tmp_path) first"
        WATCHER_CWD_GUARD_HITS.append(msg)
        pytest.fail(msg)
    return _REAL_WATCHER_RUN(*args, **kwargs)


_watcher_mod.run = _guarded_watcher_run


def watcher_cwd_guard_check() -> None:
    """Fail when the watcher cwd guard refused a call since the last check (also when a thread or `except` hid it)."""
    hits = list(WATCHER_CWD_GUARD_HITS)
    WATCHER_CWD_GUARD_HITS.clear()
    if hits:
        pytest.fail(f"watcher.run at checkout root is blocked in tests ({len(hits)} refused): {hits[0]}")


@pytest.fixture
def watcher_cwd_guard():
    """The watcher cwd guard's hit list and check, for a test of the guard itself."""
    return types.SimpleNamespace(hits=WATCHER_CWD_GUARD_HITS, check=watcher_cwd_guard_check)


@pytest.fixture(autouse=True)
def _check_watcher_cwd_guard():
    yield
    watcher_cwd_guard_check()
