"""Seen live once: the engine stopped with the app alive (a user pause that left no line) and the
owner then played Rocket League for an hour with no engine. Every pause and resume now logs its source, and a user
pause ends when Rocket League starts (Supervisor.auto_resume, called by the tray loop).

No real engine: the supervisor's _launch is replaced by a fake engine process; the Rocket League check and the clock
are injected. Logs go to tmp_path."""
import subprocess
import threading
from types import SimpleNamespace

import pytest

from backpost import app_engine

WAIT = 30.0  # generous bound for the runner thread; never a timing assertion


class _Stdin:
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        if b"stop" in data:
            self.proc.exit(0)

    def flush(self):
        pass

    def close(self):
        pass


class _Proc:
    """The engine process: runs until `stop` arrives on stdin (or exit() is called)."""

    def __init__(self, code=None):
        self.done = threading.Event()
        self.returncode = None
        self.stdin = _Stdin(self)
        if code is not None:
            self.exit(code)

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
        self.done.set()

    def wait(self, timeout=None):
        if not self.done.wait(WAIT if timeout is None else timeout):
            raise subprocess.TimeoutExpired("fake-engine", timeout)
        return self.returncode

    def kill(self):
        self.exit(1)


class _Rig:
    """A Supervisor with a fake engine, a settable Rocket League answer and a hand-driven clock."""

    def __init__(self, tmp_path, rl=False, exit_code=None):
        self.rl = rl  # True, False or None (unknown)
        self.now = 0.0
        self.launches = []
        self.launched = threading.Semaphore(0)
        self.exit_code = exit_code
        self.sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs", clock=lambda: self.now,
                                         sleep=lambda d: None, rl_check=lambda: self.rl)
        self.sup._launch = self._launch

    def _launch(self):
        proc = _Proc(self.exit_code)
        engine = app_engine._Engine(proc, None)
        engine.reader = threading.Thread(target=lambda: None)
        engine.reader.start()
        self.launches.append(engine)
        self.launched.release()
        return engine, "", False

    def started(self, n=1):
        for _ in range(n):
            assert self.launched.acquire(timeout=WAIT), "the engine did not start"

    def tick(self, rl):
        """One tray-loop pass: the clock moves past the poll step, the check answers `rl`."""
        self.rl = rl
        self.now += app_engine.AUTO_RESUME_POLL_S
        return self.sup.auto_resume()

    def lines(self, prefix="app: "):
        return [line for line in self.sup.lines() if line.startswith(prefix)]

    def running(self):
        self.sup.start()
        self.started()


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(**kw):
        r = _Rig(tmp_path, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.sup.quit(5.0)


def test_pause_logs_its_source_and_the_state_is_paused(rig):
    r = rig()
    r.running()
    r.sup.stop(source="tray")
    assert r.sup.status().state == "paused"
    assert r.lines("app: paused") == ["app: paused (tray)"]
    assert r.launches[0].proc.returncode == 0, "the engine got no stop"


def test_resume_logs_its_source(rig):
    r = rig()
    r.sup.start(source="page")
    r.started()
    assert r.lines("app: resumed") == ["app: resumed (page)"]
    assert r.sup.status().state in ("starting", "watching")


def test_callers_name_their_source():
    """Api.restart ('page': Home's Restart / Retry), Api.restart_watching ('settings restart')."""
    from backpost import app as rapp
    calls = []
    cycled = threading.Event()

    class Sup:
        state = "crashed"

        def status(self):
            return app_engine.Status(state=self.state)

        def stop(self, timeout=30.0, source=None, hold=False):
            calls.append(("stop", source))

        def start(self, source=None):
            calls.append(("start", source))
            if source == "settings restart":
                cycled.set()

    sup = Sup()
    api = SimpleNamespace(_sup=sup)
    assert rapp.Api.restart(api) is True
    rapp.Api.restart_watching(api)
    assert cycled.wait(WAIT)
    assert calls == [("start", "page"), ("stop", "settings restart"), ("start", "settings restart")], calls


# ---------------------------------------------------------------- no pause control
def test_api_offers_no_pause_or_resume_call():
    """The page has no pause or resume call: Api has no such method (pywebview offers only Api's public names);
    Home's fault buttons keep Api.restart."""
    from backpost import app as rapp
    for name in ("pause", "resume", "toggle_pause"):
        assert not hasattr(rapp.Api, name), f"Api.{name} is still offered"
    assert callable(rapp.Api.restart) and callable(rapp.Api.restart_watching)


def test_tray_menu_has_no_pause_or_resume_item():
    """The tray menu: Open Backpost, Open latest match, a separator, the On/Off item (Turn off while On, Turn on
    while Off: one of the two shows; tests/test_on_off.py) and Quit; no Pause or Resume item."""
    from backpost import app as rapp
    from backpost import brand
    made = []

    class MenuItem:
        def __init__(self, text, action, **kw):
            self.text, self.action, self.kw = text, action, kw
            made.append(self)

    class Menu:
        SEPARATOR = object()

        def __init__(self, *items):
            self.items = items

    class Icon:
        def __init__(self, name, image, title, menu):
            self.menu = menu

    ps = SimpleNamespace(Menu=Menu, MenuItem=MenuItem, Icon=Icon)
    a = rapp._App.__new__(rapp._App)
    a.pystray = ps
    a.show = a.open_latest = a.quit = lambda *_: None
    a.has_latest = lambda *_: False
    a.sup = SimpleNamespace(is_off=lambda: False, status=lambda: app_engine.Status(state="watching"))
    icon = rapp._App.build_icon(a)
    texts = [getattr(item, "text", None) for item in icon.menu.items]
    assert texts == [
        f"Open {brand.NAME}", rapp.TRAY_OPEN_LATEST, None,
        "Turn off", "Turn on", None,
        rapp.TRAY_DISPLAY_SCALE, rapp.TRAY_RESET_POSITION, None,
        f"Quit {brand.NAME}",
    ], texts
    assert not [t for t in texts if t and ("Pause" in t or "Resume" in t)], texts
    assert not hasattr(rapp._App, "toggle_pause") and not hasattr(rapp._App, "running")


def test_a_stray_pause_resumes_by_itself(rig):
    """A stop that leaves the engine paused (no user pause exists any more) ends after STRAY_PAUSE_S on the tray
    loop's next pass, with Rocket League closed, running or unknown, and the line names why."""
    for answer in (False, True, None):
        r = rig(rl=answer)
        r.running()
        r.sup.stop()  # no source: no arming
        assert r.sup.status().state == "paused"
        r.now += app_engine.STRAY_PAUSE_S - 0.5
        assert r.sup.auto_resume() is False and len(r.launches) == 1, "resumed before the step"
        r.now += 0.5
        assert r.sup.auto_resume() is True
        r.started()
        assert len(r.launches) == 2 and r.sup.status().state in ("starting", "watching")
        assert r.lines("app: resumed") == [f"app: resumed ({app_engine.STRAY_RESUME_SOURCE})"]
        r.sup.quit(5.0)


def test_an_armed_pause_with_rocket_league_running_also_ends(rig):
    """An armed pause with Rocket League running held until a close and a start; with no Resume control left, it
    ends after STRAY_PAUSE_S too."""
    r = rig(rl=True)
    r.running()
    r.sup.stop(source="settings restart")
    for _ in range(int(app_engine.STRAY_PAUSE_S // app_engine.AUTO_RESUME_POLL_S)):
        assert r.tick(True) is False
    assert r.tick(True) is True
    r.started()
    assert r.lines("app: resumed") == [f"app: resumed ({app_engine.STRAY_RESUME_SOURCE})"]


def test_a_held_stop_and_the_first_start_are_left_alone(rig):
    """The update's stop (hold=True) stays paused while the update runs; a Supervisor that never stopped (the state
    before run()'s first start) is not started by the tray loop."""
    r = rig(rl=True)
    r.running()
    r.sup.stop(30.0, hold=True)
    r.now += app_engine.STRAY_PAUSE_S * 10
    assert r.sup.auto_resume() is False and len(r.launches) == 1 and r.sup.status().state == "paused"
    r.sup.start()  # the update failed: the app starts the engine again
    r.started()
    r2 = rig(rl=True)
    r2.now += app_engine.STRAY_PAUSE_S * 10
    assert r2.sup.auto_resume() is False and r2.launches == []


def test_update_stop_is_held():
    """_App._update stops the engine with hold=True, so the tray loop never starts one while the update applies."""
    from backpost import app as rapp
    seen = []

    class Sup:
        def stop(self, timeout=30.0, source=None, hold=False):
            seen.append(("stop", timeout, source, hold))

        def start(self, source=None):
            seen.append(("start", source))

        def _log(self, line):
            seen.append(("log", line))

    class Updater:
        applying = True

        def apply(self):
            return "no package"

    a = rapp._App.__new__(rapp._App)
    a.icon, a.sup = None, Sup()
    rapp._App._update(a, Updater())
    assert seen[0] == ("stop", 30.0, None, True), seen
    assert ("start", None) in seen, "a failed update starts the engine again"


def test_no_start_runs_an_engine_while_an_update_installs(rig):
    """Home's Restart, a save's restart and the data folder's all come through start(): none launches an engine
    between the update's stop and its end."""
    r = rig()
    r.running()
    installs = [True]
    r.sup.updating = lambda: installs[0]
    r.sup.stop(hold=True)
    for source in ("page", "settings restart", "data folder"):
        r.sup.start(source=source)
    assert len(r.launches) == 1 and r.sup.status().state == "paused"
    assert r.lines("app: engine not started") == [
        f"app: engine not started ({s}): an update installs" for s in ("page", "settings restart", "data folder")]
    installs[0] = False
    r.sup.start()
    r.started()
    assert len(r.launches) == 2, "the update's end starts the engine"


def test_rocket_league_start_ends_the_pause_once(rig):
    r = rig(rl=False)
    r.running()
    r.sup.stop(source="page")
    assert r.tick(False) is False and len(r.launches) == 1
    assert r.tick(True) is True
    r.started()
    assert len(r.launches) == 2
    assert r.lines("app: resumed") == ["app: resumed (Rocket League started)"]
    for _ in range(3):  # the game keeps running: no second start, no second line
        assert r.tick(True) is False
    assert len(r.launches) == 2 and r.lines("app: resumed") == ["app: resumed (Rocket League started)"]
    assert r.sup.status().state in ("starting", "watching")


def test_unknown_answer_is_not_a_start(rig):
    r = rig(rl=None)
    r.running()
    r.sup.stop(source="tray")
    for answer in (None, None):
        assert r.tick(answer) is False
    assert len(r.launches) == 1 and r.sup.status().state == "paused"
    # closed, then unknown: still no start; only a running answer after the close starts it
    assert r.tick(False) is False and r.tick(None) is False
    assert len(r.launches) == 1 and r.lines("app: resumed") == []
    assert r.tick(True) is True
    r.started()


def test_rocket_league_running_at_pause_holds_until_closed_and_started_again(rig):
    r = rig(rl=True)
    r.running()
    r.sup.stop(source="tray")
    for _ in range(3):
        assert r.tick(True) is False
    assert len(r.launches) == 1 and r.sup.status().state == "paused"
    assert r.tick(False) is False and len(r.launches) == 1
    assert r.tick(True) is True
    r.started()
    assert r.lines("app: resumed") == ["app: resumed (Rocket League started)"]


def test_the_check_runs_only_while_a_user_pause_stands_and_at_most_each_step(rig):
    r = rig()
    asked = []
    r.sup.rl_check = lambda: asked.append(1) or r.rl
    r.running()
    assert r.tick(True) is False and asked == [], "checked while the engine runs"
    r.sup.stop(source="tray")
    asked.clear()
    r.rl = False
    assert r.sup.auto_resume() is False and asked == [], "checked before the poll step passed"
    r.now += app_engine.AUTO_RESUME_POLL_S
    assert r.sup.auto_resume() is False and asked == [1]
    assert r.sup.auto_resume() is False and asked == [1]


def test_quit_never_auto_starts(rig):
    r = rig(rl=False)
    r.running()
    r.sup.stop(source="tray")
    r.sup.quit(5.0)
    assert r.lines("app: stopped") == ["app: stopped (quit)"]
    assert r.tick(False) is False and r.tick(True) is False
    assert len(r.launches) == 1 and r.sup.status().state == "stopped"


def test_session_end_quit_line(rig):
    r = rig()
    r.running()
    r.sup.session_ending.set()
    r.sup.quit(5.0)
    assert r.lines("app: stopped") == ["app: stopped (Windows session end)"]


def test_config_error_never_auto_starts(rig):
    r = rig(rl=False)
    r.running()
    r.sup.stop(source="page")
    r.sup.hold_config_error("config.yaml: bad", lambda: "config.yaml: bad")
    assert r.tick(False) is False and r.tick(True) is False
    assert len(r.launches) == 1 and r.sup.status().state == "config_error"
    # a held start after a pause: the state is config_error, the pause is over, no start
    r2 = rig(rl=False)
    r2.sup.hold_config_error("config.yaml: bad", lambda: "config.yaml: bad")
    r2.sup.start(source="page")
    assert r2.tick(False) is False and r2.tick(True) is False
    assert r2.launches == [] and r2.lines("app: resumed") == []


def test_crashed_never_auto_starts(rig):
    r = rig(rl=False, exit_code=1)  # every engine exits 1 at once: the 6th crash in 10 min -> crashed
    r.sup.start()
    r.started(app_engine.MAX_CRASHES)
    for _ in range(int(WAIT * 100)):
        if r.sup.status().state == "crashed":
            break
        threading.Event().wait(0.01)
    assert r.sup.status().state == "crashed"
    assert r.tick(False) is False and r.tick(True) is False
    assert len(r.launches) == app_engine.MAX_CRASHES


def test_default_check_maps_unknown_to_none(monkeypatch):
    from backpost import opener
    monkeypatch.setattr(opener, "rl_running", lambda: False)
    monkeypatch.setattr(opener, "rl_last_unknown", lambda: True)
    assert app_engine.rl_state() is None
    monkeypatch.setattr(opener, "rl_last_unknown", lambda: False)
    assert app_engine.rl_state() is False
    monkeypatch.setattr(opener, "rl_running", lambda: True)
    assert app_engine.rl_state() is True

    def broken():
        raise OSError("no inventory")
    monkeypatch.setattr(opener, "rl_running", broken)
    assert app_engine.rl_state() is None
