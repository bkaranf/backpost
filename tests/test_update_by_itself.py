"""Updates install by themselves: the Updater checks and downloads as before; the tray loop installs a ready update with
no click, only while Rocket League is not running, no match is live, the main window is in the tray and the engine
closes no session and runs no backup (that wait has a cap). Rocket League is asked again after the engine's stop, right
before the install (the app never restarts while Rocket League runs). A failed install logs a warning line, this version
runs on, and it gets no second automatic try in this run. No real update, no real restart: every runner is a
stand-in."""
from types import SimpleNamespace

from backpost import app, app_engine, backup, brand, db, lock, opener


class _Updater:
    def __init__(self, ready=True, error=None):
        self._ready, self.error = ready, error
        self.applying, self.version, self.applied = False, "0.1.99", []
        self.failed_version = None

    def ready(self):
        return self._ready

    def failed(self):
        return app.Updater.failed(self)

    def apply(self, restart_args=None):
        self.applied.append(restart_args)
        return self.error


class _Sup:
    def __init__(self, on_stop=None, state="watching"):
        self.calls, self.lines, self.on_stop, self.state = [], [], on_stop, state

    def stop(self, timeout=30.0, source=None, hold=False):
        self.calls.append(("stop", hold))
        if self.on_stop:
            self.on_stop()

    def start(self, source=None):
        self.calls.append(("start", source))

    def status(self):
        return SimpleNamespace(state=self.state, rl_connected=False)

    def _log(self, line):
        self.lines.append(line)


class _Quitting:
    def __init__(self):
        self.on = False

    def is_set(self):
        return self.on

    def set(self):
        self.on = True


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _app(rl, live, hidden=None, updater=None, busy=None, sup=None):
    """An _App whose Rocket League check answers rl[0], whose match check answers live[0], whose window is in the
    tray while hidden[0] and whose engine is busy with busy[0] (None: not busy). restart_to_update is recorded."""
    hidden = hidden if hidden is not None else [True]
    busy = busy if busy is not None else [None]
    a = app._App.__new__(app._App)
    a.sup, a.icon, a.quitting = sup or _Sup(), None, _Quitting()
    a.api = SimpleNamespace(_updater=updater or _Updater(), _live_match=lambda: live[0], _engine_busy=lambda: busy[0])
    a.rl_check = lambda: rl[0]
    a._window_hidden = lambda: hidden[0]
    a.clock, a._busy_since = _Clock(), None
    a.started = []
    a.restart_to_update = lambda tray=False, auto=False: a.started.append((tray, auto)) or True
    return a


def test_an_update_is_not_applied_while_rocket_league_runs(tmp_path):
    rl, live = [True], [False]
    a = _app(rl, live)
    assert a.update_if_free() is False, "Rocket League runs"
    rl[0] = None
    assert a.update_if_free() is False, "an unknown answer waits"
    rl[0], live[0] = False, True
    assert a.update_if_free() is False, "a match is live"
    assert a.started == [] and a.sup.lines == []
    live[0] = False
    assert a.update_if_free() is True and a.started == [(True, True)], "closed, no match: the install starts, no click"
    assert a.sup.lines == ["app: update 0.1.99 installs now (Rocket League closed) and starts in the tray"]


def test_no_update_ready_or_one_already_applying_starts_nothing():
    a = _app([False], [False], updater=_Updater(ready=False))
    assert a.update_if_free() is False and a.started == []
    b = _app([False], [False])
    b.api._updater.applying = True
    assert b.update_if_free() is False and b.started == []
    c = _app([False], [False])
    c.quitting.set()
    assert c.update_if_free() is False and c.started == []


def test_the_update_waits_while_the_window_shows():
    """The player reads a match in the window just after Rocket League closed: the install
    waits until the window is in the tray, and the new version starts in the tray."""
    hidden = [False]
    a = _app([False], [False], hidden=hidden)
    assert a.update_if_free() is False and a.update_if_free() is False and a.started == []
    hidden[0] = True
    assert a.update_if_free() is True and a.started == [(True, True)]


def test_the_update_waits_for_a_session_close_or_a_backup_up_to_its_cap():
    """The engine's close of the run and the backup after it are not cut by the install's stop;
    a run left in a close state holds the update UPDATE_BUSY_MAX_S at most."""
    busy = ["a session fetching"]
    a = _app([False], [False], busy=busy)
    assert a.update_if_free() is False
    a.clock.t += app.UPDATE_BUSY_MAX_S - 1
    assert a.update_if_free() is False and a.started == []
    busy[0] = None  # the close ended
    assert a.update_if_free() is True and a.started == [(True, True)]
    b = _app([False], [False], busy=["a backup runs"])
    assert b.update_if_free() is False
    b.clock.t += app.UPDATE_BUSY_MAX_S
    assert b.update_if_free() is True and b.started == [(True, True)], "the cap ends the wait"
    assert b.sup.lines[0] == "app: update waited 600 s for the engine (a backup runs); it installs now"


def test_rocket_league_started_during_the_stop_keeps_this_version_running():
    """The stop takes up to 30 s; the game may start in that time. The check
    runs again after the stop: the engine starts again, nothing installs and the app does not quit."""
    rl = [False]
    upd = _Updater()
    sup = _Sup(on_stop=lambda: rl.__setitem__(0, True))  # the player starts Rocket League while the engine stops
    a = _app(rl, [False], updater=upd, sup=sup)
    a.quit = lambda *_: a.sup.calls.append(("quit",))
    upd.applying = True
    app._App._update(a, upd, True, True)
    assert upd.applied == [] and a.sup.calls == [("stop", True), ("start", None)], a.sup.calls
    assert a.sup.lines == ["app: update 0.1.99 waits (Rocket League runs)"]
    assert upd.applying is False and upd.failed() is False, "no failure: a later free moment installs"
    assert a.update_if_free() is False, "the game runs"
    rl[0] = False
    assert a.update_if_free() is True
    # the same after the stop for a live match and for a window the player opened meanwhile
    for live, hidden, why in (([True], [True], "a match is live"), ([False], [False], "the window is open")):
        b = _app([False], live, hidden=hidden, updater=_Updater())
        b.quit = lambda *_: b.sup.calls.append(("quit",))
        app._App._update(b, b.api._updater, True, True)
        assert b.api._updater.applied == [] and ("quit",) not in b.sup.calls, why
        assert b.sup.lines == [f"app: update 0.1.99 waits ({why})"]


def test_the_last_check_before_the_install_takes_a_fresh_snapshot(monkeypatch):
    seen = []
    monkeypatch.setattr(app_engine, "rl_state", lambda: seen.append(opener._forced_fresh()) or False)
    a = _app([False], [False])
    a.rl_check = None
    assert a._rl_answer() is False and a._rl_answer(fresh=True) is False
    assert seen == [False, True], "the tray pass reads the shared snapshot, the guard a fresh one"


def test_a_click_installs_with_no_second_check():
    """Home's Restart to update is the player's own choice: no check after the stop (the button shows only in the
    window, so the player is there)."""
    upd = _Updater()
    b = _app([True], [True], hidden=[False], updater=upd)
    b.quit = lambda *_: b.sup.calls.append(("quit",))
    app._App._update(b, upd, False)
    assert upd.applied == [None] and b.sup.calls == [("stop", True), ("quit",)]


def test_a_window_in_the_tray_comes_back_in_the_tray():
    # the hand-over passes --tray to the new version's start; Home's click starts it with no argument
    upd = _Updater()
    b = _app([False], [False], updater=upd)
    b.quit = lambda *_: b.sup.calls.append(("quit",))
    app._App._update(b, upd, True, True)
    app._App._update(b, upd, False)
    assert upd.applied == [["--tray"], None]
    assert b.sup.calls == [("stop", True), ("quit",), ("stop", True), ("quit",)], b.sup.calls


def test_a_failed_update_logs_a_warning_and_gets_no_second_automatic_try():
    """A failed install starts the engine again and this version runs on; the next tray passes do
    not stop the engine for the same failing install again (until the next app start). Home's click still tries."""
    upd = _Updater(error="OSError: the package is damaged")
    a = _app([False], [False], updater=upd)
    upd.applying = True
    a.quit = lambda *_: a.sup.calls.append(("quit",))
    app._App._update(a, upd, True, True)
    assert a.sup.lines == ["app: warning update not installed: OSError: the package is damaged"]
    assert a.sup.calls == [("stop", True), ("start", None)], "the engine starts again, no quit"
    assert upd.applying is False and upd.failed() is True
    assert a.update_if_free() is False and a.update_if_free() is False and a.started == [], "no second automatic try"
    assert a.sup.calls == [("stop", True), ("start", None)], "no stop and start loop"
    # Home's Restart to update still hands it over (the real method, not the recorder)
    b = app._App.__new__(app._App)
    b.quitting, b.api = _Quitting(), SimpleNamespace(_updater=upd)
    runs = []
    b._update = lambda *args: runs.append(args)
    assert app._App.restart_to_update(b) is True and upd.applying is True


def test_update_status_says_the_install_failed(tmp_path):
    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    u = app.Updater(feed="unused", log=lambda line: None)
    api._updater = u
    u._info, u.version = "info", "0.1.99"
    assert api.update_status()["failed"] is False and api.update_status()["ready"] is True
    u.failed_version = "0.1.99"
    assert api.update_status()["failed"] is True
    u.version = "0.1.100"  # a newer download (a later run) is not the failed one
    assert api.update_status()["failed"] is False


def test_the_engine_is_busy_while_a_run_closes_or_a_backup_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, state) VALUES ('2026-11-26T10:00:00+00:00', 'ready')")
    con.commit()
    sup = _Sup()
    api = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml")  # backpost.db beside reports\
    assert api._engine_busy() is None, "a closed run, no backup"
    for state in ("playing", "fetching", "analysing"):
        con.execute("UPDATE rl_sessions SET state = ?", (state,))
        con.commit()
        assert api._engine_busy() == f"a session {state}", state
    sup.state = "crashed"
    assert api._engine_busy() is None, "an engine that does not run closes nothing"
    sup.state = "starting"
    assert api._engine_busy() == "the engine is starting", "a restart of watching runs"
    con.execute("UPDATE rl_sessions SET state = 'ready'")
    con.commit()
    con.close()
    sup.state = "watching"
    held = lock.acquire(tmp_path / backup.RUN_LOCK)  # a backup holds its lock
    try:
        assert api._engine_busy() == "a backup runs"
    finally:
        lock.release(held)
    assert api._engine_busy() is None, "the lock is free again (and the probe gave it back)"
    again = lock.acquire(tmp_path / backup.RUN_LOCK)
    assert again is not None
    lock.release(again)


def test_the_updater_hands_the_start_arguments_to_velopack():
    seen = []

    class Manager:
        def wait_exit_then_apply_updates(self, info, silent=False, restart=True, restart_args=None):
            seen.append((info, silent, restart, restart_args))

    u = app.Updater(feed="unused", log=lambda line: None)
    u._manager, u._info = Manager(), "info"
    assert u.apply(["--tray"]) is None and u.apply() is None
    assert seen == [("info", True, True, ["--tray"]), ("info", True, True, None)]
