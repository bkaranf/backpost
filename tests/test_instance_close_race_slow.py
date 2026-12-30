"""Slow two-process app.run() check for simultaneous single-instance startup."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import test_quit_always_ends as quit_helpers

pytestmark = pytest.mark.slow

REPO = Path(__file__).resolve().parent.parent
LIMIT = 15.0


_REAL_RUN_CHILD = """
import os, sys, threading, time, types
from pathlib import Path
from types import SimpleNamespace

inst_dir, root_dir, pipe, go_file, stop_file, log_file = (
    Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3],
    Path(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6]),
)

from backpost import app, app_engine, app_settings, display_scale, frozen, rl_launch, webview_data
from backpost import secrets as token_store

app._inst_dir = lambda: inst_dir
app._default_pipe = lambda: pipe
app._start_root = lambda: (root_dir, None)
app._set_app_id = lambda: None
app._launch_startup_check = lambda _log: None
app.first_start_config = lambda _root, _log: None
app.save_found_backup_folder = lambda _root, _log: None
app.journal_at_start = lambda *_a, **_k: None
app.take_update_marker = lambda _dir: (False, None)
app.failed_update = lambda *_a, **_k: None
display_scale.set_per_monitor_dpi_aware = lambda: None
token_store.migrate = lambda _p: None
webview_data.launch_sweep = lambda *_a, **_k: None
webview_data.folder = lambda d, _k: d / "wv"
app_settings.first_run_pending = lambda: False
app_settings.tray_window_due = lambda: False

def record(kind):
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"{kind} {os.getpid()}\\n")

class FakeSup:
    def __init__(self, *_a, **_k):
        self.session_ending = threading.Event()
        self.updating = lambda: False
    def _log(self, _line):
        pass
    def window_shown(self, _v):
        pass
    def start(self):
        record("engine")
    def quit(self, timeout=30.0):
        pass

class FakeUpdater:
    def __init__(self, **_k):
        self.applying = False
        self.failed_version = None
        self.stopped = threading.Event()
    def start(self):
        pass

class FakeEvents:
    def __init__(self):
        self._items = []
    def __iadd__(self, fn):
        self._items.append(fn)
        return self

class FakeWindow:
    def __init__(self):
        self.events = SimpleNamespace(closing=FakeEvents(), shown=FakeEvents())

class FakeApi:
    def __init__(self, *_a, **_k):
        self._app = None
        self._updater = None
        self._root_problem = None
    def _db_path(self):
        return root_dir / "backpost.db"
    def _take_signed_in(self, **_k):
        pass
    def run_checks(self):
        pass

class FakeApp:
    def __init__(self, *_a, **_k):
        self.quitting = threading.Event()
        self.window = None
        self.icon = SimpleNamespace(stop=lambda: None)
    def build_icon(self):
        return SimpleNamespace(run_detached=lambda: None)
    def watch_tooltip(self):
        pass
    def on_closing(self):
        return False
    def on_shown(self):
        pass
    def _foreground(self):
        record("show")
    def show(self):
        record("show")

app_engine.Supervisor = FakeSup
app.Updater = FakeUpdater
app.Api = FakeApi
app._App = FakeApp

fake_webview = types.ModuleType("webview")
fake_webview.settings = {}
created = []
def create_window(*_a, **kw):
    w = FakeWindow()
    created.append(w)
    return w
def start_webview(**_k):
    for w in created:
        for fn in list(w.events.shown._items):
            fn()
    record("window_started")
    deadline = time.monotonic() + 15.0
    while not stop_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
fake_webview.create_window = create_window
fake_webview.start = start_webview
sys.modules["webview"] = fake_webview

fake_pystray = types.ModuleType("pystray")
sys.modules["pystray"] = fake_pystray

print("ready", os.getpid(), flush=True)
while not go_file.exists():
    time.sleep(0.01)
code = app.run(tray_silent=True)
print("exit", os.getpid(), code, flush=True)
sys.exit(code)
"""


def test_two_starts_at_once_launch_one_engine_and_show_once(tmp_path):
    """Two simultaneous app.run() starts in one state folder launch exactly one engine and deliver one show."""
    inst = tmp_path / "Backpost"
    root = tmp_path / "root"
    inst.mkdir()
    root.mkdir()
    pipe = quit_helpers._unique_pipe()
    go_file = tmp_path / "go"
    stop_file = tmp_path / "stop"
    log_file = tmp_path / "events.log"
    args = [str(inst), str(root), pipe, str(go_file), str(stop_file), str(log_file)]

    p1 = subprocess.Popen([sys.executable, "-c", _REAL_RUN_CHILD, *args], cwd=REPO,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", _REAL_RUN_CHILD, *args], cwd=REPO,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert p1.stdout.readline().startswith("ready ")
        assert p2.stdout.readline().startswith("ready ")
        go_file.write_text("go", encoding="utf-8")

        # One process acquires and waits on stop_file; the other signals it and exits 0 within a few seconds
        deadline = time.monotonic() + LIMIT
        exited = None
        while time.monotonic() < deadline:
            if p1.poll() is not None:
                exited = p1
                break
            if p2.poll() is not None:
                exited = p2
                break
            time.sleep(0.05)
        assert exited is not None, "neither concurrent start exited as signalled"
        assert exited.returncode == 0, (exited.returncode, exited.stderr.read())
        survivor = p2 if exited is p1 else p1
        assert survivor.poll() is None, "both concurrent starts exited"

        # Wait until the winner has started its window and handled show, then stop it cleanly
        deadline = time.monotonic() + LIMIT
        while time.monotonic() < deadline:
            if log_file.exists():
                text = log_file.read_text(encoding="utf-8")
                if "window_started" in text and "show" in text:
                    break
            time.sleep(0.05)
        stop_file.write_text("stop", encoding="utf-8")
        assert survivor.wait(LIMIT) == 0, survivor.stderr.read()

        events = [line.split()[0] for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert events.count("engine") == 1, events
        assert events.count("window_started") == 1, events
        assert events.count("show") == 1, events
    finally:
        stop_file.write_text("stop", encoding="utf-8")
        for proc in (p1, p2):
            if proc.poll() is None:
                proc.kill()
            proc.wait(LIMIT)
            proc.stdout.close()
            proc.stderr.close()
