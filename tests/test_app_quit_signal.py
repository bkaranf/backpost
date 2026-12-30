"""The app quits cleanly on a "quit" message over its authenticated single-instance pipe."""
from __future__ import annotations

import contextlib
import os
import sys
import threading
import types
import uuid
from types import SimpleNamespace

import pytest

from backpost import app, app_engine, live, lock, logutil, playback


def _unique_pipe() -> str:
    return rf"\\.\pipe\test-quit-{uuid.uuid4().hex}"


@contextlib.contextmanager
def _acquired(tmp_path, monkeypatch, *, on_show=None, on_open=None, on_session=None, on_quit=None):
    monkeypatch.setattr(app, "_instance", {})
    pipe = _unique_pipe()
    result = app.acquire_or_signal(
        tmp_path,
        on_show or (lambda: None),
        pipe=pipe,
        on_open=on_open,
        on_session=on_session,
        on_quit=on_quit,
    )
    assert result == "acquired", result
    try:
        yield pipe
    finally:
        listener = app._instance.get("listener")
        handle = app._instance.get("lock")
        if listener is not None:
            listener.close()
        if handle is not None:
            lock.release(handle)


class _Answered:
    """A caller's end of the pipe whose reads fail after 5 s; the reads of multiprocessing.connection wait without an
    end, so an app that serves one caller at a time would hang the test."""

    def __init__(self, conn):
        self.conn, self.send_bytes = conn, conn.send_bytes

    def recv_bytes(self, *most):
        assert self.conn.poll(5.0), "the app neither answered nor closed its end within 5 s"
        return self.conn.recv_bytes(*most)


@contextlib.contextmanager
def _caller(pipe, key=None):
    """A program on the app's pipe, closed at the end; with `key` it also does the handshake, as Client does."""
    from multiprocessing.connection import Client, answer_challenge, deliver_challenge
    with Client(pipe, family="AF_PIPE") as conn:
        answered = _Answered(conn)
        if key is not None:
            answer_challenge(answered, key)
            deliver_challenge(answered, key)
        yield answered


def test_signal_quit_delivers_and_invokes_on_quit(tmp_path, monkeypatch):
    called = threading.Event()
    with _acquired(tmp_path, monkeypatch, on_quit=called.set) as pipe:
        assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
        assert app.last_signal_reason == "delivered"
        assert called.wait(5.0), "on_quit was not called within 5 s"


def test_a_silent_caller_on_the_pipe_holds_up_no_request(tmp_path, monkeypatch):
    """A program opens the pipe and says nothing, one before the handshake and one after it: a second start, an open
    and a quit still arrive, and the silent callers are dropped."""
    monkeypatch.setattr(app, "PIPE_ANSWER_S", 1.0)
    monkeypatch.setattr(app, "CLOSE_LOCK_SECONDS", 0.0)
    shown, opened, quit_ = threading.Event(), threading.Event(), threading.Event()
    with _acquired(tmp_path, monkeypatch, on_show=shown.set, on_open=lambda _p: opened.set(), on_quit=quit_.set) as pipe:
        with _caller(pipe) as silent, _caller(pipe, (tmp_path / "app.key").read_bytes()) as after_key:
            assert app.acquire_or_signal(tmp_path, lambda: None, pipe=pipe) == "signalled"
            assert app.signal_open("123", dir=tmp_path, pipe=pipe) is True
            assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
            assert shown.wait(5.0) and opened.wait(5.0) and quit_.wait(5.0)
            silent.recv_bytes()  # the challenge
            for caller in (silent, after_key):
                with pytest.raises((EOFError, BrokenPipeError)):  # the app closed its end
                    caller.recv_bytes()


def test_a_caller_with_another_key_is_refused(tmp_path, monkeypatch):
    from multiprocessing import AuthenticationError
    asked = threading.Event()
    with _acquired(tmp_path, monkeypatch, on_quit=asked.set) as pipe:
        with pytest.raises((AuthenticationError, EOFError, BrokenPipeError)), _caller(pipe, b"x" * 32):
            pass
        assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
        assert asked.wait(5.0)


def test_signal_quit_with_no_holder_returns_false_no_app(tmp_path):
    pipe = _unique_pipe()
    assert app.signal_quit(dir=tmp_path, pipe=pipe) is False
    assert app.last_signal_reason == "no_app"

    # A stale 32-byte key with no listening pipe also reports no_app
    (tmp_path / "app.key").write_bytes(b"k" * 32)
    assert app.signal_quit(dir=tmp_path, pipe=pipe) is False
    assert app.last_signal_reason == "no_app"


def test_quit_with_no_handler_logs_and_keeps_serving(tmp_path, monkeypatch):
    logs: list[str] = []
    opened: list[str] = []
    opened_ev = threading.Event()

    def on_open(path: str) -> None:
        opened.append(path)
        opened_ev.set()

    logutil.set_sink(logs.append)
    try:
        with _acquired(tmp_path, monkeypatch, on_open=on_open, on_quit=None) as pipe:
            assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
            assert app.last_signal_reason == "delivered"
            assert app.signal_open("123", dir=tmp_path, pipe=pipe) is True
            assert opened_ev.wait(5.0), "subsequent signal_open did not reach on_open"
            assert opened == ["123"]
    finally:
        logutil.set_sink(None)

    assert logs.count("app: quit signal ignored (no handler)") == 1, logs


def _send_raw(folder, pipe, message):
    """Send `message` as signal_quit does, then read the listener's reply: "quitting" from a quitting app, None when
    the listener closes the pipe with no reply (the message went on to its handler)."""
    from multiprocessing.connection import Client
    conn = Client(pipe, family="AF_PIPE", authkey=(folder / "app.key").read_bytes())
    try:
        conn.send(message)
        try:
            return conn.recv() if conn.poll(5.0) else None
        except EOFError:
            return None
    finally:
        conn.close()


LIMIT = 30.0  # a long limit for an event the product's threads set; never a timing assertion


def test_hidden_window_app_runs_full_quit_once_on_repeated_quit_signals(tmp_path, monkeypatch):
    """The second "quit" comes after the first set the listener's quitting state (sup.quit entered), so the listener
    answers it "quitting" and never dispatches it."""
    sup_quits: list[float] = []
    sup_entered = threading.Event()
    sup_release = threading.Event()
    dispatched: list[bool] = []

    class FakeSupervisor:
        def quit(self, timeout: float = 30.0) -> None:
            sup_quits.append(timeout)
            sup_entered.set()
            sup_release.wait(5.0)

    destroyed = threading.Event()
    destroys: list[bool] = []

    class FakeHiddenWindow:
        native = SimpleNamespace(Visible=False)

        def destroy(self) -> None:
            destroys.append(True)
            destroyed.set()

    class FakeIcon:
        title = "Backpost - On"

        def __init__(self) -> None:
            self.stopped: list[bool] = []

        def stop(self) -> None:
            self.stopped.append(True)

    shell = app._App(None, None, FakeSupervisor(), SimpleNamespace())
    shell.window = FakeHiddenWindow()
    shell.icon = FakeIcon()
    holder = {"app": shell}

    def on_quit():
        dispatched.append(True)
        holder["app"].quit()

    with _acquired(tmp_path, monkeypatch, on_quit=on_quit) as pipe:
        assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
        assert app.last_signal_reason == "delivered"
        assert sup_entered.wait(5.0), "supervisor.quit was not entered"
        assert shell.quitting.is_set()
        assert app._instance["quitting"].is_set()

        # The second quit meets the quitting state: answered "quitting", not dispatched, no second quit
        assert _send_raw(tmp_path, pipe, app.QUIT_MESSAGE) == app.QUITTING

        sup_release.set()
        assert destroyed.wait(LIMIT), "window.destroy was not called"  # the quit thread's last step (app._App._quit)

    assert dispatched == [True], dispatched
    assert sup_quits == [app.QUIT_ENGINE_SECONDS], sup_quits
    assert shell.closing_for_real is True
    assert shell.icon.stopped == [True]
    assert destroys == [True]
    assert shell.window.native.Visible is False


def test_back_to_back_quit_signals_both_dispatched_run_one_quit(tmp_path, monkeypatch):
    """Both "quit" messages reach on_quit before either quit starts (the handler holds at a barrier until the second
    one arrives, so the listener is not quitting yet when the second message comes); _App.quit then runs once."""
    sup_quits: list[float] = []
    destroys: list[bool] = []
    destroyed = threading.Event()
    both = threading.Barrier(2, timeout=LIMIT)
    dispatched: list[bool] = []
    returned: list[bool] = []
    both_returned = threading.Event()
    count = threading.Lock()

    class FakeSupervisor:
        def quit(self, timeout: float = 30.0) -> None:
            sup_quits.append(timeout)

    class FakeHiddenWindow:
        native = SimpleNamespace(Visible=False)

        def destroy(self) -> None:
            destroys.append(True)
            destroyed.set()

    shell = app._App(None, None, FakeSupervisor(), SimpleNamespace())
    shell.window = FakeHiddenWindow()
    holder = {"app": shell}

    def on_quit():
        dispatched.append(True)
        try:
            both.wait()
            holder["app"].quit()
        finally:
            with count:
                returned.append(True)
                if len(returned) == 2:
                    both_returned.set()

    with _acquired(tmp_path, monkeypatch, on_quit=on_quit) as pipe:
        assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
        assert app.signal_quit(dir=tmp_path, pipe=pipe) is True
        # Wait on what the threads do, not on the threads by name (a thread listed before it started
        # cannot be joined, and one not listed yet is missed)
        assert both_returned.wait(LIMIT), f"both on_quit calls did not return: {dispatched}, {returned}"
        assert destroyed.wait(LIMIT), "window.destroy was not called"  # the quit thread's last step

    assert dispatched == [True, True] and not both.broken, (dispatched, both.broken)
    assert sup_quits == [app.QUIT_ENGINE_SECONDS], sup_quits
    assert destroys == [True], destroys
    assert shell.quitting.is_set()
    assert shell.closing_for_real is True


def test_two_quits_at_once_run_one_quit(monkeypatch):
    """_App.quit's lock: the first caller reads "not quitting", then is held until the second caller waits on the
    lock (or, with no lock, has read "not quitting" too). With the lock the second caller then reads "quitting" and
    returns: one supervisor quit, one window destroy."""
    monkeypatch.setattr(app, "_instance", {})
    second = threading.Event()
    sup_quits: list[float] = []
    destroys: list[bool] = []

    class FakeSupervisor:
        def quit(self, timeout: float = 30.0) -> None:
            sup_quits.append(timeout)

    destroyed = threading.Event()

    class FakeWindow:
        def destroy(self) -> None:
            destroys.append(True)
            destroyed.set()

    class SpyLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.entries: list[bool] = []

        def __enter__(self):
            self.entries.append(True)
            if len(self.entries) >= 2:
                second.set()  # the second caller is about to wait on the lock
            self._lock.acquire()
            return self

        def __exit__(self, *exc) -> bool:
            self._lock.release()
            return False

    class HeldEvent(threading.Event):
        def __init__(self) -> None:
            super().__init__()
            self._count = threading.Lock()
            self.reads = 0

        def is_set(self) -> bool:
            value = super().is_set()
            with self._count:
                self.reads += 1
                first = self.reads == 1
            if first:
                second.wait(5.0)  # held after its read until the second caller arrives
            else:
                second.set()
            return value

    shell = app._App(None, None, FakeSupervisor(), SimpleNamespace())
    shell.window = FakeWindow()
    shell.quitting = HeldEvent()
    shell._quit_lock = SpyLock()
    callers = [threading.Thread(target=shell.quit) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(LIMIT)
    assert destroyed.wait(LIMIT), "window.destroy was not called"  # the quit thread's last step

    assert second.is_set()
    assert sup_quits == [app.QUIT_ENGINE_SECONDS], sup_quits
    assert destroys == [True], destroys


def test_instance_target_is_the_key_folder_and_pipe_of_the_app_under_that_env(tmp_path, monkeypatch):
    """What a tool aims signal_quit at (instance_target(env)) is what the app under that env listens on: run() takes
    _inst_dir() (frozen.state_dir) and _default_pipe()."""
    from backpost import brand, frozen
    env = {"LOCALAPPDATA": str(tmp_path / "Local"), "USERNAME": "playerone-backpostreplica"}
    monkeypatch.setattr(playback, "active", lambda: False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert app.instance_target(env) == (app._inst_dir(), app._default_pipe())
    assert app.instance_target() == app.instance_target(env)
    assert app.instance_target(env) == (frozen.state_dir(), "\\\\.\\pipe\\backpost-app-playerone-backpostreplica")
    assert frozen.state_dir() == tmp_path / "Local" / brand.STATE_FOLDER


def _fake_run(tmp_path, monkeypatch, acquire, start, on_create=None) -> dict:
    """run() with fakes for the window, the tray, the Api and the updater: what it saw (the app, each
    create_window's keywords and its form, each show, each raise, what the engine hears of the window, each quit's
    source)."""
    seen: dict = {"windows": [], "forms": [], "shows": [], "raised": [], "engine": [], "quits": [], "logs": [],
                  "held": []}

    class Sup(app_engine.Supervisor):
        def _run(self, gen):
            return None

        def _log(self, line):
            seen["logs"].append(line)
            super()._log(line)

        def hold_config_error(self, text, still=None):
            seen["held"].append(text)
            super().hold_config_error(text, still)

        def window_shown(self, shown):
            seen["engine"].append(shown)
            super().window_shown(shown)

    class Event:  # keeps its handlers: _form_shown fires the shown ones
        def __init__(self):
            self.handlers: list = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

    def create_window(*_a, **k):
        seen["windows"].append(k)
        if on_create is not None:
            on_create()
        seen["forms"].append(SimpleNamespace(events=SimpleNamespace(closing=Event(), shown=Event())))
        return seen["forms"][-1]

    wv = types.ModuleType("webview")
    wv.settings = {}
    wv.create_window = create_window
    wv.start = start

    class FakeApp:
        def __init__(self, *a, **k):
            self.quitting = threading.Event()
            self.icon = SimpleNamespace(stop=lambda: None)
            seen["app"] = self

        def quit(self, *_, source=None):
            seen["quits"].append(source)

        def show(self, *_):
            seen["shows"].append(threading.current_thread().name)

        def _foreground(self):
            seen["raised"].append(True)

        def _guard_exit(self, source):  # The window's end arms the forced exit too
            seen["guard"] = (source, threading.Event())
            return seen["guard"][1]

        def on_closing(self, *a):
            pass

        on_shown = watch_tooltip = on_closing

        def build_icon(self):
            return SimpleNamespace(run_detached=lambda: None)

    class FakeApi:
        def __init__(self, *a, **k):
            pass

        def _still_held(self):
            return None

        def _take_signed_in(self, restart=False):
            pass

        def run_checks(self):
            pass

    class FakeUpdater:
        def __init__(self, *a, **k):
            self.stopped = threading.Event()

        def start(self):
            pass

    monkeypatch.setitem(sys.modules, "webview", wv)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    monkeypatch.setattr(app, "_inst_dir", lambda: tmp_path / "inst")
    monkeypatch.setattr(app, "acquire_or_signal", acquire)
    monkeypatch.setattr(app, "_set_app_id", lambda: None)
    monkeypatch.setattr(app, "Api", FakeApi)
    monkeypatch.setattr(app, "_App", FakeApp)
    monkeypatch.setattr(app, "Updater", FakeUpdater)
    monkeypatch.setattr(app.frozen, "is_frozen", lambda: False)
    monkeypatch.setattr(app, "_start_root", lambda: (tmp_path / "root", None))
    monkeypatch.setattr(app.frozen, "data_root", lambda *a, **k: tmp_path / "root")
    monkeypatch.setattr(app.frozen, "engine_command", lambda *a, **k: ["engine"])
    monkeypatch.setattr(app_engine, "Supervisor", Sup)
    monkeypatch.setattr(playback, "active", lambda: True)
    monkeypatch.setattr(live, "coach_version", lambda: "0.0.0")
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.delenv("BACKPOST_UPDATE_FEED", raising=False)
    return seen


def _form_shown(seen: dict) -> None:
    """The form's first Shown, as pywebview fires it once: each shown handler in the order run() added it."""
    for handler in seen["forms"][0].events.shown.handlers:
        handler()


def test_run_wires_on_quit_to_holder_app(tmp_path, monkeypatch):
    captured: dict[str, object] = {}
    said: list[str] = []

    def fake_acquire(_dir, _on_show, *, on_open=None, on_session=None, on_quit=None, take_over=None, **_k):
        captured["on_quit"] = on_quit
        captured["take_over"] = take_over
        # A quit before holder["app"] exists quits nothing: one line says it was dropped
        assert on_quit is not None
        on_quit()
        assert said == ["app: quit signal before the window, ignored"], said
        return "acquired"

    def fake_start(*_a, **_k):
        # By the time webview.start() runs, holder["app"] is populated
        captured["on_quit"]()

    seen = _fake_run(tmp_path, monkeypatch, fake_acquire, fake_start)
    monkeypatch.setattr(app, "_say", said.append)

    assert app.run() == 0
    # The pipe's quit names its source; run() alone arms the forced exit and passes the takeover
    assert seen["quits"] == ["quit message"]
    assert seen["app"].hard_exit is os._exit
    assert isinstance(captured["take_over"], app.StaleHolder)
    source, engine_done = seen["guard"]
    assert source == "window end" and engine_done.is_set()  # set once the engine stop returned
    assert said.count("app: quit signal before the window, ignored") == 1, said


@pytest.mark.parametrize("problem", [None, "settings.json cannot be read"])
def test_a_start_after_a_failed_install_gives_that_version_no_automatic_try(tmp_path, monkeypatch, problem):
    """Velopack starts the old version again after a failed install. That start reads the marker and tells the
    Updater, also when settings.json cannot be read (it checks for updates then too)."""
    made = []
    seen = _fake_run(tmp_path, monkeypatch, lambda *_a, **_k: "acquired", lambda *_a, **_k: None)

    class Updater(app.Updater):
        def start(self):
            made.append(self.failed_version)

    monkeypatch.setattr(app, "Updater", Updater)
    monkeypatch.setattr(app, "_start_root", lambda: (tmp_path / "root", problem))
    for running, failed in (("0.1.98+abc1234", "0.1.99"), ("0.1.99+abc1234", None)):
        monkeypatch.setattr(live, "coach_version", lambda running=running: running)
        app.write_update_marker(tmp_path / "inst", "0.1.99")
        assert app.run() == 0
        assert made.pop() == failed, "known before the first check"
        assert not (tmp_path / "inst" / app.UPDATE_MARKER).exists()
    assert seen["held"] == ([problem] * 2 if problem else []), "the start was held"


def test_a_damaged_update_marker_does_not_stop_the_start(tmp_path, monkeypatch):
    """Bytes that are no text (a disk fault, a cut write) count as no marker, and it goes: each later start would read
    it again."""
    _fake_run(tmp_path, monkeypatch, lambda *_a, **_k: "acquired", lambda *_a, **_k: None)
    marker = tmp_path / "inst" / app.UPDATE_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"\xff\xfe\x00\x80")
    assert app.run() == 0
    assert not marker.exists()


def test_a_click_while_a_tray_start_loads_opens_the_window_once(tmp_path, monkeypatch):
    """A click on the icon seconds after the Windows logon: the second launch's "show" reaches the pipe while the
    --tray start still loads, before holder["app"] exists. A click before the window is created makes it shown (the
    engine hears "shown") and raises it once, when the form is first shown, as show() does; a click while it is
    created shows it once the app is there. Without a click the --tray start stays hidden: tests/test_sandbox.py pins
    it (hidden_of)."""
    from backpost import app_settings
    monkeypatch.setattr(app_settings, "first_run_pending", lambda: False)  # not the first run: a --tray start hides

    def acquire_and_click(_dir, on_show, **_k):
        on_show()  # the pipe answers inside acquire_or_signal, long before the app exists
        return "acquired"

    early = _fake_run(tmp_path, monkeypatch, acquire_and_click, lambda *a, **k: _form_shown(early))
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in early["windows"]] == [False], early["windows"]
    assert early["engine"] == [True] and early["shows"] == [] and early["raised"] == [True], early

    clicks: list[threading.Thread] = []

    def acquire(_dir, on_show, **_k):
        clicks.append(threading.Thread(target=on_show, name="backpost-app-request", daemon=True))
        return "acquired"

    def click_while_created():  # the "show" runs on its request thread while run() creates the window
        clicks[0].start()
        clicks[0].join(0.2)  # a show that finds no app returns at once; one that waits for the app does not

    def start(*_a, **_k):
        clicks[0].join(LIMIT)
        assert not clicks[0].is_alive(), "the click's show never returned"
        _form_shown(late)

    late = _fake_run(tmp_path, monkeypatch, acquire, start, on_create=click_while_created)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in late["windows"]] == [True], late["windows"]
    assert late["shows"] == ["backpost-app-request"], late["shows"]  # once, on the click's own thread
    assert late["raised"] == [], late  # show() raises it; the form's Shown adds no second raise


def test_tray_start_shows_window_once_while_first_run_is_pending(tmp_path, monkeypatch):
    """Two --tray starts while the first run is not done (no account picked, no first-run-done marker): the first
    shows the window and writes the tray-window-shown marker beside first-run-done; the second stays hidden in the
    tray while first-run-done stays missing. A manual start (no --tray) always shows the window without writing the
    marker, and a click during a later hidden --tray start still opens it."""
    from backpost import app_settings, frozen

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    state = frozen.state_dir()
    assert app_settings.first_run_pending() is True

    def acquired(*_a, **_k):
        return "acquired"

    def noop(*_a, **_k):
        pass

    # Manual start before any --tray start: window shows, neither marker is written
    manual_before = _fake_run(tmp_path / "m0", monkeypatch, acquired, noop)
    assert app.run(tray_silent=False) == 0
    assert [w["hidden"] for w in manual_before["windows"]] == [False]
    assert app_settings.first_run_pending() is True
    assert not (state / app_settings.FIRST_RUN_MARKER).exists()
    assert not list(state.glob("tray-window-*"))

    # First --tray start with first run pending: window shows once
    first = _fake_run(tmp_path / "t1", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in first["windows"]] == [False], first["windows"]
    assert first["engine"] == [True]
    assert "app: tray start (first run: window shown)" in first["logs"], first["logs"]
    assert app_settings.first_run_pending() is True, "first-run-done must stay absent"

    # Second --tray start with first run still pending: must stay hidden in the tray
    second = _fake_run(tmp_path / "t2", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in second["windows"]] == [True], second["windows"]
    assert second["engine"] == [False]
    assert "app: tray start (hidden)" in second["logs"], second["logs"]
    assert (state / app_settings.TRAY_SHOWN_MARKER).is_file()
    assert app_settings.tray_window_due() is False
    assert app_settings.first_run_pending() is True, "first-run-done still stays absent"

    # Manual start after the marker exists: window still shows
    manual_after = _fake_run(tmp_path / "m1", monkeypatch, acquired, noop)
    assert app.run(tray_silent=False) == 0
    assert [w["hidden"] for w in manual_after["windows"]] == [False]

    # Early click on a later --tray start: still opens and raises the window
    def acquire_and_click(_dir, on_show, **_k):
        on_show()
        return "acquired"

    clicked = _fake_run(tmp_path / "t3", monkeypatch, acquire_and_click, lambda *a, **k: _form_shown(clicked))
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in clicked["windows"]] == [False]
    assert clicked["raised"] == [True]
    assert "app: tray start (a click: window shown)" in clicked["logs"], clicked["logs"]


def test_tray_start_marker_write_failure_shows_window_and_logs(tmp_path, monkeypatch):
    """When the tray-window-shown marker cannot be written or checked, the start never crashes: the window shows
    (the safe side) and the fault is logged, not swallowed."""
    from backpost import app_settings, frozen

    def acquired(*_a, **_k):
        return "acquired"

    def noop(*_a, **_k):
        pass

    # 1. A directory occupies the marker path: write fails with OSError, logged, window shows; next start also shows
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad_dir"))
    blocker = frozen.state_dir() / app_settings.TRAY_SHOWN_MARKER
    blocker.mkdir(parents=True)
    assert app_settings.tray_window_due() is True

    first = _fake_run(tmp_path / "d1", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in first["windows"]] == [False], first["windows"]
    assert any("warning tray window marker:" in line for line in first["logs"]), first["logs"]

    second = _fake_run(tmp_path / "d2", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in second["windows"]] == [False], "unwritten marker keeps safe side on next start"
    assert any("warning tray window marker:" in line for line in second["logs"]), second["logs"]

    # 2. The state dir cannot be created (a file sits where LOCALAPPDATA points)
    file_lad = tmp_path / "file_lad"
    file_lad.write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(file_lad))
    assert app_settings.tray_window_due() is True
    blocked = _fake_run(tmp_path / "d3", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in blocked["windows"]] == [False]
    assert any("warning tray window marker:" in line for line in blocked["logs"]), blocked["logs"]

    # 3. Reading the marker raises OSError: logged, defaults to True (show the window)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad_read"))
    marker = frozen.state_dir() / app_settings.TRAY_SHOWN_MARKER
    real_stat = type(marker).stat

    def bad_stat(self, *args, **kwargs):
        if self == marker:
            raise PermissionError(13, "Access is denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(type(marker), "stat", bad_stat)
    read_fail = _fake_run(tmp_path / "d4", monkeypatch, acquired, noop)
    assert app.run(tray_silent=True) == 0
    assert [w["hidden"] for w in read_fail["windows"]] == [False]
    assert any("warning tray window marker check:" in line for line in read_fail["logs"]), read_fail["logs"]


def test_tray_start_writes_no_marker_before_window_exists(tmp_path, monkeypatch):
    """tray-window-shown is written only after the window exists: a start that fails in create_window writes no
    marker, and the marker is still absent while create_window runs, so the next --tray start still shows."""
    from backpost import app_settings, frozen

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    marker = frozen.state_dir() / app_settings.TRAY_SHOWN_MARKER

    def acquired(*_a, **_k):
        return "acquired"

    def noop(*_a, **_k):
        pass

    def fail_create():
        raise RuntimeError("window creation failed")

    _fake_run(tmp_path / "f1", monkeypatch, acquired, noop, on_create=fail_create)
    with pytest.raises(RuntimeError, match="window creation failed"):
        app.run(tray_silent=True)
    assert not marker.exists() and app_settings.tray_window_due() is True

    # Next --tray start succeeds: still absent inside create_window, written once the window exists
    existed_during_create: list[bool] = []
    ok = _fake_run(tmp_path / "f2", monkeypatch, acquired, noop,
                   on_create=lambda: existed_during_create.append(marker.exists()))
    assert app.run(tray_silent=True) == 0
    assert existed_during_create == [False]
    assert [w["hidden"] for w in ok["windows"]] == [False]
    assert marker.is_file() and app_settings.tray_window_due() is False
