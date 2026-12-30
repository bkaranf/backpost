"""Power loss during the app start. The engine log holds the 09:14:18 start lines, then 161 NUL bytes (the file's last
cluster, allocated but never written), then the clean start at 09:15:49 glued to the NULs. The start after the unclean
stop comes up cleanly.

In backpost/ the engine log has one writer (app_engine.Supervisor._log, append) and one other user
(app_engine.Supervisor._prune_logs, by age); nothing parses its text. These tests: the writer appends after a NUL run,
the prune treats such a file like any other, and a stale backpost.lock / app.lock / app.key (NUL-filled) does not block
the next start. An app.lock that cannot be opened at all (a state folder without write access) ends the start with one
plain sentence, not a traceback."""
import os
import time
from pathlib import Path

import pytest

from backpost.lock import acquire as _real_acquire  # the real open, before any test patches it
from rulings import judgement_words_in

HEAD = ["2026-06-18T09:12:05+00:00 app: engine exited with code 1073807364; the Windows session is ending, not "
        "restarting",
        "2026-06-18T09:14:18+00:00 app: backpost version 0.1.1000+4c7e1a90",
        "2026-06-18T09:14:18+00:00 app: update: check 1 (feed D:\\feed\\releases)",
        "2026-06-18T09:14:18+00:00 config: overlay_park_open retired; the sheet opens by the chord only (key ignored)",
        "2026-06-18T09:14:18+00:00 watch: waiting for Rocket League",
        "2026-06-18T09:14:18+00:00 backpost version 0.1.1000+4c7e1a90"]
NULS = b"\x00" * 161
NL = os.linesep.encode()  # the writer opens the file in text mode: CRLF on Windows, as in the live file


def _damaged_log(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "engine-20260618.txt"
    path.write_bytes(NL.join(line.encode() for line in HEAD) + NL + NULS)
    return path


def test_engine_log_append_after_a_nul_run(tmp_path, monkeypatch):
    """The clean start appends its lines after the NUL run, whole and in order; the bytes before stay as they were;
    the file still decodes as UTF-8 and its lines split cleanly (the first new line sits on the NULs' line, as live)."""
    from backpost import app_engine, timeutil
    path = _damaged_log(tmp_path / "logs")
    before = path.read_bytes()
    stamps = iter(["2026-06-18T09:15:49+00:00", "2026-06-18T09:15:49+00:00", "2026-06-18T09:15:51+00:00"])
    monkeypatch.setattr(timeutil, "now_iso", lambda: next(stamps))
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    new = ["app: backpost version 0.1.1000+4c7e1a90", "app: update: check 1 (feed D:\\feed\\releases)",
           "app: navigation lock on"]
    for line in new:
        sup._log(line)
    data = path.read_bytes()
    assert data.startswith(before) and data.count(b"\x00") == 161, "the bytes before the append changed"
    tail = data[len(before):]
    assert tail == (b"2026-06-18T09:15:49+00:00 " + new[0].encode() + NL
                    + b"2026-06-18T09:15:49+00:00 " + new[1].encode() + NL
                    + b"2026-06-18T09:15:51+00:00 " + new[2].encode() + NL), tail
    text = data.decode("utf-8")
    lines = text.splitlines()
    assert lines[:6] == HEAD
    assert lines[6] == "\x00" * 161 + "2026-06-18T09:15:49+00:00 " + new[0], repr(lines[6][:200])
    assert lines[7:] == ["2026-06-18T09:15:49+00:00 " + new[1], "2026-06-18T09:15:51+00:00 " + new[2]]
    assert list(sup.ring) == new


def test_engine_log_prune_ignores_the_content(tmp_path):
    """Supervisor._prune_logs goes by age only: a NUL-damaged log of today stays, the same file 31 days old goes."""
    from backpost import app_engine
    logs = tmp_path / "logs"
    fresh = _damaged_log(logs)
    old = logs / "engine-20260817.txt"
    old.write_bytes(fresh.read_bytes())
    then = time.time() - 31 * 86400
    os.utime(old, (then, then))
    assert app_engine.Supervisor(["engine"], tmp_path, logs)._prune_logs() == [old.name]
    assert fresh.is_file() and not old.exists()


def test_stale_engine_lock_from_a_power_loss_does_not_block_the_start(tmp_path):
    """The power loss left backpost.lock on disk (NUL-filled, no process holds it): the next start takes it; a second
    holder is then refused, as before."""
    from backpost import lock
    path = tmp_path / lock.LOCK_FILE
    path.write_bytes(b"\x00" * 4096)
    handle = lock.acquire(path)
    try:
        assert handle is not None, "a stale lock file blocked the start"
        assert lock.acquire(path) is None, "the live lock is not exclusive"
    finally:
        lock.release(handle)
    again = lock.acquire(path)
    assert again is not None
    lock.release(again)


def test_stale_app_lock_and_key_from_a_power_loss(tmp_path, monkeypatch):
    """The app's single-instance files left by the power loss (app.lock and a NUL-filled app.key, no app running):
    the next app start acquires at once (no 'busy', no signal to a dead holder) and writes a fresh 32-byte key."""
    from backpost import app, lock
    folder = tmp_path / "Backpost"
    folder.mkdir()
    (folder / "app.lock").write_bytes(b"\x00" * 512)
    (folder / "app.key").write_bytes(b"\x00" * 161)
    monkeypatch.setattr(app, "_instance", {})
    pipe = rf"\\.\pipe\test-power-loss-{os.getpid()}"
    tries, real_acquire = [], lock.acquire
    monkeypatch.setattr(lock, "acquire", lambda p: tries.append(p) or real_acquire(p))
    result = app.acquire_or_signal(folder, lambda: None, pipe=pipe)
    try:
        # at once: the first lock try takes it (no retry loop, no signal to a dead holder), not a time bound
        assert (result, len(tries)) == ("acquired", 1), (result, tries)
        key = (folder / "app.key").read_bytes()
        assert len(key) == 32 and key != b"\x00" * 32, key
        assert not (folder / "app.key.tmp").exists()
    finally:
        listener, handle = app._instance.get("listener"), app._instance.get("lock")
        if listener is not None:
            listener.close()
        if handle is not None:
            lock.release(handle)


def test_acquire_or_signal_retries_briefly_when_old_pipe_still_closes(tmp_path, monkeypatch):
    """If app.lock is free while the previous process's named pipe is still closing, acquire_or_signal retries
    briefly and acquires the instance instead of failing with PermissionError."""
    from multiprocessing.connection import Listener
    from backpost import app, lock
    folder = tmp_path / "Backpost"
    folder.mkdir()
    monkeypatch.setattr(app, "_instance", {})
    pipe = rf"\\.\pipe\test-pipe-retry-{os.getpid()}-{time.monotonic_ns()}"
    old_listener = Listener(pipe, family="AF_PIPE")
    sleeps = []

    def close_on_retry(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            old_listener.close()

    monkeypatch.setattr(app.time, "sleep", close_on_retry)
    try:
        result = app.acquire_or_signal(folder, lambda: None, pipe=pipe)
        assert result == "acquired" and len(sleeps) >= 1, (result, sleeps)
    finally:
        old_listener.close()
        listener, handle = app._instance.get("listener"), app._instance.get("lock")
        if listener is not None:
            listener.close()
        if handle is not None:
            lock.release(handle)


def test_acquire_or_signal_still_raises_on_persistent_pipe_access_error(tmp_path, monkeypatch):
    """A pipe held past the short retry window still raises PermissionError."""
    from multiprocessing.connection import Listener
    from backpost import app, lock
    folder = tmp_path / "Backpost"
    folder.mkdir()
    monkeypatch.setattr(app, "_instance", {})
    monkeypatch.setattr(app, "PIPE_TAKE_SECONDS", 0.06)
    monkeypatch.setattr(app, "PIPE_TAKE_STEP_S", 0.01)
    handles, real_acquire = [], lock.acquire

    def track(path):
        handle = real_acquire(path)
        if handle is not None:
            handles.append(handle)
        return handle

    monkeypatch.setattr(lock, "acquire", track)
    pipe = rf"\\.\pipe\test-pipe-denied-{os.getpid()}-{time.monotonic_ns()}"
    held = Listener(pipe, family="AF_PIPE")
    try:
        with pytest.raises(PermissionError):
            app.acquire_or_signal(folder, lambda: None, pipe=pipe)
    finally:
        held.close()
        for handle in handles:
            lock.release(handle)


def _start_without_lock(base: Path, monkeypatch, error: BaseException | None = None, *, logs: Path | None = None):
    """app.run()'s start with the app.lock open raising `error` (a state folder without write access): the real
    acquire_or_signal, a stubbed box (never a real window), the engine log in `logs` (default base\\root\\logs).
    `error` None keeps the real open; its handles go to the returned list, for the test to release.
    Returns (the boxes shown, the state folder, the logs folder, the lock handles)."""
    from backpost import app, app_log, frozen, rl_launch, webview_check
    inst, root = base / "Backpost", base / "root"
    logs = root / "logs" if logs is None else logs
    boxes: list[tuple[str, str]] = []
    handles: list[int] = []
    monkeypatch.setattr(webview_check, "_default_alert", lambda title, body: boxes.append((title, body)))
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)  # after the stub: the box path runs, stubbed

    def acquire(path):
        if error is not None:
            raise error
        handle = _real_acquire(path)
        if handle is not None:
            handles.append(handle)
        return handle
    monkeypatch.setattr(app.lock, "acquire", acquire)
    monkeypatch.setattr(app, "_inst_dir", lambda: inst)
    monkeypatch.setattr(frozen, "data_root", lambda *a, **k: root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda _root: logs)
    return boxes, inst, logs, handles


def _log_lines(logs: Path) -> list[str]:
    """The engine log lines without their time stamps."""
    files = sorted(logs.glob("engine-*.txt"))
    return [line.split(" ", 1)[1] for f in files for line in f.read_text(encoding="utf-8").splitlines()]


def test_a_start_that_cannot_open_its_lock_file_ends_with_one_plain_sentence(tmp_path, monkeypatch):
    """The app.lock open is refused (PermissionError): no traceback. A plain start ends with exit code 1, one line in
    the engine log and one box with one plain sentence that names the folder; the logon start (--tray) shows
    nothing, with the same line and exit code."""
    from backpost import app, logutil
    for tray in (False, True):
        base = tmp_path / ("tray" if tray else "plain")
        error = PermissionError(13, "Permission denied", str(base / "Backpost" / "app.lock"))
        boxes, inst, logs, _handles = _start_without_lock(base, monkeypatch, error)
        assert app.run(tray_silent=tray) == 1
        assert _log_lines(logs) == [logutil.line("app", error, "app lock")], _log_lines(logs)
        if tray:
            assert boxes == [], "a --tray start showed a box"
        else:
            assert boxes == [("Backpost", f"Backpost could not start: it cannot write to {inst}.")], boxes
            assert judgement_words_in(boxes[0][1]) == [], boxes
        assert logutil.get_sink() is None


def test_only_a_state_folder_error_ends_plainly(tmp_path, monkeypatch):
    """The other writes in the state folder end the same way: its folder cannot be made (here it sits under a file,
    and the engine log under it too, as in a default install: the log write fails quietly), or the app.key write
    fails. Any other error keeps today's path, with no box: a non-OSError from the lock, and an OSError from the
    pipe (the folder was written)."""
    import multiprocessing.connection
    from backpost import app, lock
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the state folder goes", encoding="utf-8")
    boxes, inst, _logs, handles = _start_without_lock(blocked, monkeypatch, logs=blocked / "Backpost" / "data" / "logs")
    assert app.run() == 1
    assert (len(boxes), handles) == (1, []), (boxes, handles)

    boxes, inst, _logs, handles = _start_without_lock(tmp_path / "key", monkeypatch)
    (inst / "app.key.tmp").mkdir(parents=True)  # the key write opens a folder: refused
    try:
        assert app.run() == 1
        assert (len(boxes), len(handles)) == (1, 1), (boxes, handles)
    finally:
        for handle in handles:
            lock.release(handle)

    boxes, _inst, _logs, _handles = _start_without_lock(tmp_path / "other", monkeypatch, RuntimeError("lock broke"))
    with pytest.raises(RuntimeError, match="lock broke"):
        app.run()
    assert boxes == []

    def no_pipe(*a, **k):
        raise PermissionError(13, "Access is denied")
    boxes, inst, _logs, handles = _start_without_lock(tmp_path / "pipe", monkeypatch)
    monkeypatch.setattr(multiprocessing.connection, "Listener", no_pipe)
    try:
        with pytest.raises(PermissionError, match="Access is denied"):
            app.run()
        assert (boxes, len(handles)) == ([], 1), (boxes, handles)
        assert len((inst / "app.key").read_bytes()) == 32  # the folder steps before the pipe were done
    finally:
        for handle in handles:
            lock.release(handle)


class _FakeTimer:
    """threading.Timer's shape without a thread or a sleep: fire() runs the function the delay would have run."""
    made: list["_FakeTimer"] = []

    def __init__(self, delay, function):
        self.delay, self.function = delay, function
        self.daemon = False
        self.started = self.cancelled = False
        _FakeTimer.made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.function()


def _warm_api(tmp_path, monkeypatch, *, rl_up=False, games=3):
    """An Api on a database with `games` analysed ranked games (stat values written), stat_views.owner_games and
    every sqlite3 connection counted, Rocket League's state given by `rl_up`. Returns (api, owner_games calls, the
    traced statements, the log lines)."""
    import json
    import sqlite3
    import types
    from backpost import app, brand, db, opener, stat_views
    from test_read_paths import _insert_game, _write_site_stats
    demos = tmp_path / "demos"
    demos.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"player_ids: []\ndemos_dir: {json.dumps(str(demos))}\n", encoding="utf-8")
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(1, games + 1):
            _insert_game(con, idx=i, played_at=f"2026-11-1{i} 18:00:00")
            _write_site_stats(con, f"{i:032X}")
        con.commit()
    finally:
        con.close()
    lines: list[str] = []
    api = app.Api(types.SimpleNamespace(_log=lines.append), tmp_path / "reports", cfg)
    monkeypatch.setattr(api, "_db_path", lambda: tmp_path / brand.DB_NAME)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda **_k: rl_up)
    calls: list[int] = []
    real = stat_views.owner_games
    monkeypatch.setattr(stat_views, "owner_games", lambda c: calls.append(1) or real(c))
    traced: list[str] = []
    real_connect = sqlite3.connect

    def tracing(*a, **k):
        c = real_connect(*a, **k)
        c.set_trace_callback(traced.append)
        return c
    monkeypatch.setattr(sqlite3, "connect", tracing)
    stat_views._CACHE.clear()
    _FakeTimer.made.clear()
    return api, calls, traced, lines


def test_the_start_warm_up_reads_the_stat_values_once_after_the_delay(tmp_path, monkeypatch):
    """warm_after_start schedules one daemon timer of 60 s and reads nothing before it fires; the fire runs
    stat_views.owner_games once, and the next Home read (Api.latest_report) issues no stat_values statement."""
    from backpost import app, stat_views
    api, calls, traced, _lines = _warm_api(tmp_path, monkeypatch)
    try:
        timer = api.warm_after_start(timer=_FakeTimer)
        assert (timer.delay, timer.daemon, timer.started) == (app.WARM_AFTER_START_S, True, True)
        assert app.WARM_AFTER_START_S == 60.0
        assert (calls, traced) == ([], []), "a read ran before the delay"
        timer.fire()
        assert len(calls) == 1, calls
        assert any("FROM stat_values" in s for s in traced), "the warm-up read no stat values"
        traced.clear()
        home = api.latest_report()
        assert home["latest"]["game_id"] == 3
        assert [s for s in traced if "FROM stat_values" in s] == [], traced
        assert len(calls) == 1
    finally:
        stat_views._CACHE.clear()


def test_the_start_warm_up_never_runs_while_rocket_league_runs(tmp_path, monkeypatch):
    """Rocket League up (or its state unknown) when the timer fires: no read, no retry timer, one log line; the first
    page read then reads cold, as without the warm-up."""
    from backpost import stat_views
    api, calls, traced, lines = _warm_api(tmp_path, monkeypatch, rl_up=True)
    try:
        api.warm_after_start(timer=_FakeTimer).fire()
        assert (calls, traced) == ([], [])
        assert len(_FakeTimer.made) == 1, "the skipped warm-up scheduled another try"
        assert lines == ["app: start warm-up skipped (Rocket League running)"], lines
    finally:
        stat_views._CACHE.clear()


def test_a_failed_start_warm_up_is_logged_and_never_raises(tmp_path, monkeypatch):
    """A read that raises inside the warm-up goes to the log once; the timer thread ends without an exception."""
    from backpost import app_log, stat_views
    api, _calls, _traced, _lines = _warm_api(tmp_path, monkeypatch)
    warned: list[tuple] = []
    monkeypatch.setattr(app_log, "warn", lambda *a, **k: warned.append(a))

    def broken():
        raise RuntimeError("disk gone")
    monkeypatch.setattr(api, "latest_report", broken)
    try:
        api.warm_after_start(timer=_FakeTimer).fire()
        assert len(warned) == 1 and warned[0][0] == "app" and warned[0][2] == "start warm-up", warned
        assert str(warned[0][1]) == "disk gone"
    finally:
        stat_views._CACHE.clear()


def test_the_close_with_the_warm_up_still_pending_does_not_wait(tmp_path, monkeypatch):
    """The real threading.Timer, an hour away: it is a daemon, stop_warm cancels it at once, its thread ends and the
    warm-up never reads."""
    from backpost import stat_views
    api, calls, traced, _lines = _warm_api(tmp_path, monkeypatch)
    try:
        timer = api.warm_after_start(delay=3600.0)
        assert timer.daemon and timer.is_alive()
        t0 = time.monotonic()
        api.stop_warm()
        timer.join(5.0)
        assert not timer.is_alive() and time.monotonic() - t0 < 5.0
        assert (calls, traced) == ([], [])
        api.stop_warm()  # a second close finds nothing pending
    finally:
        stat_views._CACHE.clear()


def test_debriefwin_activation_patch_blocks_real_winforms_topmost():
    """On the real pythonnet System.Windows.Forms.Form (in a child process so System.Drawing does not leak into
    the fast pytest process), _block_activation_until_shown intercepts self.TopMost = window.on_top on a
    BrowserForm subclass so CLR Form.TopMost stays False."""
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    script = (
        "import sys, types, clr\n"
        "clr.AddReference('System.Windows.Forms')\n"
        "import System.Windows.Forms as WinForms\n"
        "from backpost import debriefwin\n"
        "class RealBrowserForm(WinForms.Form):\n"
        "    def __init__(self, window, cache_dir):\n"
        "        super().__init__()\n"
        "        self.pywebview_window = window\n"
        "        self.TopMost = window.on_top\n"
        "fake_winforms = types.ModuleType('webview.platforms.winforms')\n"
        "fake_winforms.WinForms = WinForms\n"
        "fake_winforms.BrowserView = types.SimpleNamespace(BrowserForm=RealBrowserForm)\n"
        "fake_platforms = types.ModuleType('webview.platforms')\n"
        "fake_platforms.winforms = fake_winforms\n"
        "fake_webview = types.ModuleType('webview')\n"
        "fake_webview.platforms = fake_platforms\n"
        "sys.modules['webview'] = fake_webview\n"
        "sys.modules['webview.platforms'] = fake_platforms\n"
        "sys.modules['webview.platforms.winforms'] = fake_winforms\n"
        "assert debriefwin._block_activation_until_shown() is True\n"
        "wrapped = fake_winforms.BrowserView.BrowserForm(types.SimpleNamespace(on_top=True), 'cache')\n"
        "try:\n"
        "    assert isinstance(wrapped, debriefwin._HiddenStartForm)\n"
        "    assert wrapped.TopMost is False\n"
        "    assert WinForms.Form.TopMost.__get__(wrapped._form) is False\n"
        "    assert wrapped._form.Visible is False\n"
        "finally:\n"
        "    wrapped._form.Dispose()\n"
    )
    env = dict(os.environ, PYTHONPATH=str(repo))
    done = subprocess.run([sys.executable, "-c", script], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)


def test_debriefwin_activation_patch_subclasses_without_recompiling(monkeypatch):
    """_block_activation_until_shown intercepts WinForms.Form.TopMost on a BrowserForm subclass without
    calling inspect.getsource, wraps created forms in _HiddenStartForm, and fails closed on an unexpected shape."""
    import inspect
    import sys
    import types
    from backpost import debriefwin

    base_setter_calls: list[bool] = []

    class FakeForm:
        @property
        def TopMost(self):
            return False

        @TopMost.setter
        def TopMost(self, value):
            base_setter_calls.append(bool(value))

    class FakeBrowserForm(FakeForm):
        def __init__(self, window, cache_dir):
            self.window = window
            self.cache_dir = cache_dir
            self.TopMost = window.on_top

    fake_winforms = types.ModuleType("webview.platforms.winforms")
    fake_winforms.WinForms = types.SimpleNamespace(Form=FakeForm)
    fake_winforms.BrowserView = types.SimpleNamespace(BrowserForm=FakeBrowserForm)
    fake_platforms = types.ModuleType("webview.platforms")
    fake_platforms.winforms = fake_winforms
    fake_webview = types.ModuleType("webview")
    fake_webview.platforms = fake_platforms
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setitem(sys.modules, "webview.platforms", fake_platforms)
    monkeypatch.setitem(sys.modules, "webview.platforms.winforms", fake_winforms)

    def no_getsource(*_a, **_k):
        raise AssertionError("inspect.getsource must not run")

    monkeypatch.setattr(inspect, "getsource", no_getsource)

    assert debriefwin._block_activation_until_shown() is True
    wrapped = fake_winforms.BrowserView.BrowserForm(types.SimpleNamespace(on_top=True), "cache")
    assert isinstance(wrapped, debriefwin._HiddenStartForm)
    assert wrapped.TopMost is False
    assert base_setter_calls == [], base_setter_calls

    # Unexpected BrowserForm without TopMost in __init__ fails closed and leaves BrowserForm unchanged
    class OtherForm(FakeForm):
        def __init__(self, window, cache_dir):
            self.window = window

    fake_winforms.BrowserView.BrowserForm = OtherForm
    assert debriefwin._block_activation_until_shown() is False
    assert fake_winforms.BrowserView.BrowserForm is OtherForm

    # Non-Form base class fails closed too
    class NotAForm:
        def __init__(self, window, cache_dir):
            self.TopMost = window.on_top

    fake_winforms.BrowserView.BrowserForm = NotAForm
    assert debriefwin._block_activation_until_shown() is False
    assert fake_winforms.BrowserView.BrowserForm is NotAForm
