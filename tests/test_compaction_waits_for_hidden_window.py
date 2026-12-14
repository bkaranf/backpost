"""The engine's compaction of the database (after the pruning of old live data) waits while the Backpost window shows,
so an open page's reads never wait on its write lock (backpost/watcher.py _loop, backpost/app_engine.py).

The app says `shown` or `hidden` on the engine's stdin: before its first engine start (app.run, pinned in
tests/test_sandbox.py), at each show and hide (app._App._page_shown) and at once to every engine it starts
(Supervisor._run). The engine keeps the last word (app_engine.window_hidden); no word is no window (the playback tool's
engine and watch mode run by hand prune and compact as before, tests/test_start_and_idle_watcher.py). The pruning runs
RETENTION_DELAY_S after the loop starts, whatever the window does; the compaction is due then too, and from then on
each turn asks again: the first turn with the window hidden runs it, once per engine run. No real window and no real
engine: the loop, the stdin reader and the supervisor run on stand-ins (the real reader in a real process:
tests/test_watcher_poll_slow.py)."""
from __future__ import annotations

import subprocess
import sys
import threading
import time
import types

import pytest

from backpost import app_engine, db, logutil, watcher, webview_rest

WAIT = 30.0  # generous bound for the supervisor's threads; never a timing assertion


class _Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def _no_word_yet(monkeypatch):
    """Each test starts with the engine's window state as a fresh process has it, and gets it back after."""
    monkeypatch.setattr(app_engine, "window_state", None)


def _say(*chunks: bytes) -> None:
    """The app's bytes reach the engine's stdin reader, then the pipe ends."""
    queue = list(chunks)
    app_engine.read_app_lines(lambda: queue.pop(0) if queue else b"")


def _loop(monkeypatch, script, step=6.0):
    """The watch loop on stand-ins. Turn n (from 1) first hands script[n - 1] to the engine's stdin; each sleep moves
    the clock `step` s, so the work is due from turn 4 at 6 s a turn. The loop asks the real app_engine.window_hidden.
    Returns (the turns that pruned, the turns that compacted)."""
    con = db.connect(":memory:")
    now, turn, pruned, compacted = [100.0], [0], [], []

    def poll_once(ts):
        if turn[0] >= len(script):
            raise _Stop()
        turn[0] += 1
        _say(script[turn[0] - 1])
        return []

    fake_watcher = types.SimpleNamespace(
        poll_once=poll_once, notice=None, fetcher=None, last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    monkeypatch.setattr(watcher, "_live_events_retention", lambda c: pruned.append(turn[0]))
    monkeypatch.setattr(watcher, "_live_events_compact", lambda c: compacted.append(turn[0]))
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, None, fake_watcher, 2.0, None, set(), idle=idle,
                          retention_delay=watcher.RETENTION_DELAY_S, clock=lambda: now[0],
                          sleep=lambda s: now.__setitem__(0, now[0] + step), rl_up=lambda: False)
    finally:
        con.close()
    return pruned, compacted


# --- the engine: the wait --------------------------------------------------------------------------------------------
def test_a_shown_window_puts_the_compaction_off_for_hours_and_the_first_hidden_turn_runs_it_once(monkeypatch):
    """The pruning runs when due (turn 2 at an hour a turn) though the window shows. The compaction never runs while
    it shows, not even ten hours past the delay; the first turn with the window hidden runs it; later hides in the
    same engine run never run it again."""
    script = [b"shown\n"] + [b""] * 9 + [b"hidden\n", b"shown\n", b"hidden\n", b""]
    assert _loop(monkeypatch, script, step=3600.0) == ([2], [11])


def test_shown_during_the_wait_puts_the_compaction_off_again(monkeypatch):
    """Hidden at the start, then shown before the delay ends: pruned when due, not compacted. The last word of a chunk
    counts."""
    script = [b"hidden\n", b"shown\n", b"", b"hidden\nshown\n", b"", b"hidden\n", b""]
    assert _loop(monkeypatch, script) == ([4], [6])


# --- the engine: the stdin lines ---------------------------------------------------------------------------------------
def test_only_shown_or_hidden_sets_the_state_and_stop_still_stops():
    """Before any word there is no window (the playback tool's engine hears only `stop`); a bad or unknown line changes
    nothing; `stop` ends the reading."""
    _say(b"SHOWN\n\xff\xfe\x00\n  \nstop\n")
    assert app_engine.window_state is None and app_engine.window_hidden()
    chunks = [b"hid", b"den\r\n\xff\xfe\x00\n", b"SHOWN\n\nshown please\n  \n", b"stop\nshown\n", b"shown\n"]
    app_engine.read_app_lines(lambda: chunks.pop(0) if chunks else b"")
    assert app_engine.window_state == "hidden" and app_engine.window_hidden()
    assert chunks == [b"shown\n"], "stop ended the reading; nothing after it was handled"
    _say(b"shown\n")  # The pipe's end stops too
    assert app_engine.window_state == "shown" and not app_engine.window_hidden()


def test_the_reader_interrupts_the_main_thread_only_when_the_app_is_done(monkeypatch):
    """`stop` or the pipe's end: the pipe closes, then watch mode is interrupted. A read that raises closes the pipe
    and ends the reader with its error; watch mode runs on."""
    calls = []
    monkeypatch.setattr(app_engine._thread, "interrupt_main", lambda: calls.append("interrupt"))
    lines = [b"hidden\n", b"stop\n"]
    app_engine._watch_app(lambda: lines.pop(0), lambda: calls.append("close"))
    assert calls == ["close", "interrupt"] and app_engine.window_state == "hidden"
    calls.clear()
    app_engine._watch_app(lambda: b"", lambda: calls.append("close"))
    assert calls == ["close", "interrupt"]
    calls.clear()

    def broken():
        raise OSError(6, "The handle is invalid")

    with pytest.raises(OSError):
        app_engine._watch_app(broken, lambda: calls.append("close"))
    assert calls == ["close"]


# --- the app: show, hide and every new engine ------------------------------------------------------------------------
class _Pipe:
    """The engine's stdin: keeps each line; `stop` runs `on_stop` and ends the engine; `gone` raises as a pipe whose
    engine is gone."""

    def __init__(self, proc):
        self.proc, self.data, self.gone, self.on_stop = proc, b"", False, None

    def write(self, data):
        if self.gone:
            raise BrokenPipeError(32, "The pipe is being closed")
        self.data += data
        if b"stop" in data:
            if self.on_stop is not None:
                self.on_stop()
            self.proc.exit(0)

    def flush(self):
        pass

    def close(self):
        pass


class _Proc:
    """The engine process: runs until `stop` arrives on stdin or exit() is called. `running` is set once the
    supervisor's runner waits on it (past the start's window line)."""

    def __init__(self):
        self.done, self.running = threading.Event(), threading.Event()
        self.returncode = None
        self.stdin = _Pipe(self)

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
        self.done.set()

    def wait(self, timeout=None):
        if timeout is None:
            self.running.set()
        if not self.done.wait(WAIT if timeout is None else timeout):
            raise subprocess.TimeoutExpired("fake-engine", timeout)
        return self.returncode

    def kill(self):
        self.exit(1)

    def lines(self):
        return self.stdin.data.decode("ascii").split()


def _written():
    """Every window line the app started to write has landed (each write runs on its own short thread)."""
    for thread in threading.enumerate():
        if thread.name == "backpost-engine-window":
            thread.join(WAIT)
            assert not thread.is_alive(), "a window line never landed"


@pytest.fixture
def sup(tmp_path):
    """A Supervisor whose engines are stand-ins (`sup.engines`, newest last); a crash restarts at once."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs", sleep=lambda d: None,
                                on_off=types.SimpleNamespace(off_stored=lambda: False, save_on_off=lambda on: None))
    sup.engines = []

    def launch():
        proc = _Proc()
        engine = app_engine._Engine(proc, None)
        engine.reader = threading.Thread(target=lambda: None)
        engine.reader.start()
        sup.engines.append(proc)
        return engine, "", False

    sup._launch = launch
    yield sup
    sup.quit(5.0)
    _written()


def _running(sup, n):
    """Engine number `n` (from 1) is up and its runner is past the start's window line."""
    end = time.monotonic() + WAIT
    while len(sup.engines) < n and time.monotonic() < end:
        time.sleep(0.01)
    assert len(sup.engines) >= n, "the engine did not start"
    assert sup.engines[n - 1].running.wait(WAIT), "the runner did not reach the engine's wait"
    return sup.engines[n - 1]


def _app(monkeypatch, sup, visible):
    """An _App on a stand-in form (no real window) with the real supervisor `sup`."""
    from backpost import app as app_mod
    monkeypatch.setattr(app_mod.os, "name", "nt")
    monkeypatch.setattr(webview_rest, "rest", lambda view, log: None)
    monkeypatch.setattr(webview_rest, "wake", lambda view, log: None)
    native = types.SimpleNamespace(webview=types.SimpleNamespace(Visible=visible), Visible=visible,
                                   InvokeRequired=False, WindowState="Normal",
                                   Handle=types.SimpleNamespace(ToInt64=lambda: 0))
    obj = app_mod._App.__new__(app_mod._App)
    obj.window = types.SimpleNamespace(native=native, show=lambda: setattr(native, "Visible", True),
                                       hide=lambda: setattr(native, "Visible", False), restore=lambda: None)
    obj.quitting, obj.closing_for_real, obj.notified, obj.icon = threading.Event(), False, True, None
    obj._run_js = lambda js: None
    obj._minimized, obj._foreground = (lambda: False), (lambda: None)
    obj.sup = sup
    return obj


def test_a_tray_start_says_hidden_from_the_start_and_each_show_hide_and_new_engine_hears_it(monkeypatch, sup):
    obj = _app(monkeypatch, sup, visible=False)
    sup.window_shown(False)  # run() on a --tray start, before the engine starts
    _written()
    sup.start()
    first = _running(sup, 1)
    assert first.lines() == ["hidden"]
    obj._page_shown(None)  # The --tray start's hidden form (on_shown)
    _written()
    obj.show()  # The tray's open
    _written()
    assert obj.on_closing() is False  # The close hides to the tray
    _written()
    assert first.lines() == ["hidden", "hidden", "shown", "hidden"]
    first.exit(1)  # A crash: the supervisor starts a new engine
    second = _running(sup, 2)
    assert second.lines() == ["hidden"]
    obj.show()
    _written()
    sup.stop()
    sup.start()  # A resume's new engine hears the window too
    third = _running(sup, 3)
    assert second.lines() == ["hidden", "shown", "stop"] and third.lines() == ["shown"]


def test_a_shown_form_says_shown(monkeypatch, sup):
    obj = _app(monkeypatch, sup, visible=True)
    sup.start()
    first = _running(sup, 1)
    obj._page_shown(None)  # The shown form (on_shown)
    _written()
    assert first.lines() == ["shown"]


def test_a_full_pipe_never_holds_the_caller(sup):
    """A pipe that no engine reads fills up and then blocks a write. A show or hide (the UI thread at a close) returns
    at once all the same; the last state lands once the pipe drains."""
    sup.start()
    first = _running(sup, 1)
    drained, write = threading.Event(), first.stdin.write

    def full(data):
        assert drained.wait(WAIT), "the caller waited on the pipe"
        write(data)

    first.stdin.write = full
    sup.window_shown(False)
    sup.window_shown(True)
    assert first.lines() == []
    drained.set()
    _written()
    assert first.lines()[-1] == "shown"


def test_a_hide_while_the_engine_stops_writes_nothing(sup, capsys):
    """The engine's reader ends at `stop`: a hide during the stop writes no line and no warning; the next engine hears
    it at its start."""
    logutil.reset()
    sup.start()
    first = _running(sup, 1)

    def hide():
        sup.window_shown(False)
        _written()

    first.stdin.on_stop = hide
    sup.stop()
    assert first.lines() == ["stop"]
    sup.start()
    assert _running(sup, 2).lines() == ["hidden"]
    assert "engine window state" not in capsys.readouterr().out
    logutil.reset()


def test_a_write_to_a_gone_engine_is_one_warning_and_the_app_goes_on(sup, capsys):
    """A broken pipe never blocks or kills the app: one warning line (then counted), and the next engine still
    hears the state at its start."""
    logutil.reset()
    sup.start()
    first = _running(sup, 1)
    first.stdin.gone = True
    sup.window_shown(False)
    _written()
    sup.window_shown(True)
    _written()
    out = capsys.readouterr().out
    assert out.count("app: warning engine window state: BrokenPipeError: ") == 1, out
    first.exit(1)
    assert _running(sup, 2).lines() == ["shown"]
    logutil.reset()


def test_a_real_pipe_whose_process_ended_is_handled(tmp_path, capsys):
    """The real error of a write to an ended process's stdin pipe is caught, not raised (no engine: `python -c pass`)."""
    logutil.reset()
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=app_engine.CREATE_NO_WINDOW)
    try:
        proc.wait(WAIT)
        sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs",
                                    on_off=types.SimpleNamespace(off_stored=lambda: False, save_on_off=lambda on: None))
        sup._engine = app_engine._Engine(proc, None)
        sup.window_shown(False)
        _written()
        assert "app: warning engine window state: " in capsys.readouterr().out
    finally:
        try:
            proc.stdin.close()
        except OSError as exc:  # The unsent line stays in the buffer of a pipe with no reader
            print(f"test cleanup: {exc}")
        logutil.reset()
