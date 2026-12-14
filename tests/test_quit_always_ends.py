"""A quit always ends the process, and a second start takes over a Backpost stuck quitting.

No test starts the real app, pystray or a window, and none uses the real `backpost-app-<USERNAME>` pipe: the holders are
fakes on a uuid pipe in tmp_path, and the forced exit is a stand-in."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from backpost import app, lock, logutil

REPO = Path(__file__).resolve().parent.parent
LIMIT = 5.0  # a long limit for an event the product's threads set; never a timing assertion


def _unique_pipe() -> str:
    return rf"\\.\pipe\test-stale-{uuid.uuid4().hex}"


class _Exit:
    """The forced exit's stand-in: records the code, never ends the test process."""

    def __init__(self) -> None:
        self.codes: list[int] = []
        self.called = threading.Event()
        self.at: float | None = None

    def __call__(self, code: int) -> None:
        self.at = time.monotonic()
        self.codes.append(code)
        self.called.set()


class _Sup:
    def __init__(self, stop_seconds: float = 0.0, hang: threading.Event | None = None) -> None:
        self.stop_seconds, self.hang = stop_seconds, hang
        self.quits: list[float] = []
        self.lines: list[str] = []
        self.returned_at: float | None = None

    def quit(self, timeout: float = 30.0) -> None:
        self.quits.append(timeout)
        if self.hang is not None:
            self.hang.wait(30.0)
        time.sleep(self.stop_seconds)
        self.returned_at = time.monotonic()

    def _log(self, line: str) -> None:
        self.lines.append(line)


def _shell(sup, *, icon=None, window=None, hard_exit=None, force=0.2, outer=LIMIT):
    shell = app._App(None, None, sup, SimpleNamespace())
    shell.icon, shell.window = icon, window
    shell._save_rect = lambda: None  # no real window rect
    if hard_exit is not None:
        shell.hard_exit = hard_exit
        shell.quit_force_seconds, shell.quit_outer_seconds = force, outer
    return shell


@contextlib.contextmanager
def _no_instance(monkeypatch):
    monkeypatch.setattr(app, "_instance", {})
    yield


def test_a_bare_app_has_no_forced_exit_and_starts_no_guard(monkeypatch):
    """Only run() turns the forced exit on: an _App built anywhere else (every test) can never end its process."""
    with _no_instance(monkeypatch):
        assert app._App.hard_exit is None
        sup = _Sup()
        shell = _shell(sup)
        assert shell.hard_exit is None and shell._guard_exit("tray") is None
        shell.quit(source="tray")
        deadline = time.monotonic() + LIMIT
        while not shell.closing_for_real and time.monotonic() < deadline:
            time.sleep(0.01)
        assert shell.closing_for_real and sup.quits == [app.QUIT_ENGINE_SECONDS]
        assert not [t for t in threading.enumerate() if t.name == "backpost-quit-guard"]


def test_a_quit_whose_tray_stop_hangs_still_ends_inside_the_wait(monkeypatch):
    release = threading.Event()

    class HungIcon:
        title = "Backpost - On"

        def stop(self) -> None:
            release.wait(30.0)  # pystray's stop never returns

    end = _Exit()
    sup = _Sup()
    with _no_instance(monkeypatch):
        try:
            shell = _shell(sup, icon=HungIcon(), hard_exit=end, force=0.2)
            shell.quit(source="tray")
            assert end.called.wait(LIMIT), "the forced exit did not come"
        finally:
            release.set()
    assert end.codes == [0]
    assert sup.lines[0] == "app: quit (tray)", sup.lines
    assert "app: quit step: engine stopped" in sup.lines
    assert sup.lines[-1].startswith("app: quit (tray) still hung after the engine stop"), sup.lines


def test_the_forced_exit_counts_from_the_engine_stop_return(monkeypatch):
    """The 10 s come after sup.quit() returned, so a slow but clean engine stop (a session close, the digests) is never
    cut short."""
    release = threading.Event()

    class HungWindow:
        def destroy(self) -> None:
            release.wait(30.0)  # a synchronous Invoke that never returns

    end = _Exit()
    sup = _Sup(stop_seconds=0.2)
    with _no_instance(monkeypatch):
        try:
            shell = _shell(sup, window=HungWindow(), hard_exit=end, force=0.3)
            shell.quit(source="quit message")
            assert end.called.wait(LIMIT), "the forced exit did not come"
        finally:
            release.set()
    assert sup.returned_at is not None and end.at - sup.returned_at >= 0.3 - 0.05, (sup.returned_at, end.at)
    assert sup.lines[0] == "app: quit (quit message)", sup.lines


def test_an_engine_stop_that_never_returns_ends_at_the_outer_limit(monkeypatch):
    hang = threading.Event()
    end = _Exit()
    sup = _Sup(hang=hang)
    with _no_instance(monkeypatch):
        try:
            shell = _shell(sup, hard_exit=end, force=0.2, outer=0.5)
            started = time.monotonic()
            shell.quit(source="tray")
            assert end.called.wait(LIMIT), "the forced exit did not come"
            assert end.at - started >= 0.5 - 0.05
        finally:
            hang.set()
    assert sup.lines[-1].startswith("app: quit (tray) still hung in the engine stop"), sup.lines
    assert app.QUIT_OUTER_SECONDS == app.QUIT_ENGINE_SECONDS + 2 * app.TREE_WAIT + app.QUIT_FORCE_SECONDS


def test_a_quit_whose_steps_raise_still_runs_every_step(monkeypatch):
    destroys: list[bool] = []
    warned: list[str] = []

    class BadIcon:
        title = "Backpost - On"

        def stop(self) -> None:
            raise RuntimeError("tray gone")

    class BadWindow:
        def destroy(self) -> None:
            destroys.append(True)
            raise RuntimeError("form gone")

    class BadSup(_Sup):
        def quit(self, timeout: float = 30.0) -> None:
            super().quit(timeout)
            raise RuntimeError("engine stop failed")

    sup = BadSup()
    logutil.set_sink(warned.append)
    try:
        with _no_instance(monkeypatch):
            shell = _shell(sup, icon=BadIcon(), window=BadWindow())

            def bad_rect():
                raise RuntimeError("rect")

            shell._save_rect = bad_rect
            shell._quit_source = "tray"
            shell._quit()
    finally:
        logutil.set_sink(None)
    assert sup.quits == [app.QUIT_ENGINE_SECONDS] and destroys == [True] and shell.closing_for_real is True
    for what in ("quit: engine stop", "quit: tray stop", "quit: save window rect", "quit: window destroy"):
        assert any(what in line for line in warned), (what, warned)


def test_the_tray_quit_item_names_the_tray(monkeypatch):
    """pystray passes (icon, item) positionally; the item's quit still names its source."""
    items: dict[str, object] = {}

    class Item:
        def __init__(self, text, action=None, **_k):
            items[text] = action

    ps = SimpleNamespace(Menu=lambda *a, **k: SimpleNamespace(), MenuItem=Item,
                         Icon=lambda *a, **k: SimpleNamespace(title=""))
    ps.Menu.SEPARATOR = None
    shell = _shell(_Sup())
    shell.pystray = ps
    asked: list[tuple] = []
    shell.quit = lambda *a, **k: asked.append((a, k))
    monkeypatch.setattr(app, "_tray_icon", lambda: None)
    shell.build_icon()
    items[f"Quit {app.brand.NAME}"]("icon", "item")
    assert asked == [((), {"source": "tray"})], asked


def test_an_update_quit_answers_updating_and_a_second_start_exits(tmp_path, monkeypatch):
    """A holder whose quit hands over to an update is never taken over: the second start reads "signalled"."""
    pipe = _unique_pipe()
    monkeypatch.setattr(app, "_instance", {})
    assert app.acquire_or_signal(tmp_path, lambda: None, pipe=pipe) == "acquired"
    mine = dict(app._instance)
    try:
        hang = threading.Event()
        shell = _shell(_Sup(hang=hang))
        shell.api = SimpleNamespace(_updater=SimpleNamespace(applying=True))
        shell.quit()
        assert shell._quit_source == "update" and mine["reply"] == [app.UPDATING]
        app.instance_quitting()  # run()'s end after the window closed: the update's answer stays
        assert mine["reply"] == [app.UPDATING]

        class NoTakeOver:
            grabs: list = []

            def grab(self, conn):
                self.grabs.append(conn)

            def release(self):
                pass

        took = NoTakeOver()
        assert app.acquire_or_signal(tmp_path, lambda: None, pipe=pipe, take_over=took) == "signalled"
        assert took.grabs == []
        hang.set()
    finally:
        mine["listener"].close()
        lock.release(mine["lock"])


_HOLDER = (
    "import os, sys, threading\n"
    "from pathlib import Path\n"
    "from backpost import app\n"
    "r = app.acquire_or_signal(Path(sys.argv[1]), lambda: None, pipe=sys.argv[2])\n"
    "app.instance_quitting()\n"  # stuck mid-quit: answers 'quitting' and never exits
    "print(r, os.getpid(), flush=True)\n"
    "threading.Event().wait()\n"
)


@contextlib.contextmanager
def _stuck_holder(tmp_path):
    folder = tmp_path / "Backpost"
    folder.mkdir(parents=True)
    pipe = _unique_pipe()
    p = subprocess.Popen([sys.executable, "-c", _HOLDER, str(folder), pipe], cwd=REPO, stdout=subprocess.PIPE,
                         text=True)
    pid = None
    try:
        word, pid = p.stdout.readline().split()
        pid = int(pid)
        assert word == "acquired"
        yield folder, pipe, pid, p
    finally:
        if p.poll() is None:
            p.kill()
        p.wait(LIMIT)
        p.stdout.close()
        # The venv's python.exe may be a launcher: the holder is then its child, ended on its own pid if need be
        if pid is not None and pid != p.pid and not _gone(pid, 1.0):
            _end(pid)
        assert pid is None or _gone(pid, LIMIT), f"holder pid {pid} outlived its test"


def _end(pid: int) -> None:
    k = app._kernel32()
    handle = k.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
    if handle:
        try:
            k.TerminateProcess(handle, 1)
        finally:
            k.CloseHandle(handle)


def _gone(pid: int, seconds: float) -> bool:
    """The process `pid` has ended (or waits `seconds` for it to end)."""
    k = app._kernel32()
    handle = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True
    try:
        return k.WaitForSingleObject(handle, int(seconds * 1000)) == 0
    finally:
        k.CloseHandle(handle)


def _second_start(folder, pipe, monkeypatch, take_over):
    monkeypatch.setattr(app, "_instance", {})
    try:
        return app.acquire_or_signal(folder, lambda: None, pipe=pipe, take_over=take_over)
    finally:
        mine = dict(app._instance)
        if mine.get("listener") is not None:
            mine["listener"].close()
        if mine.get("lock") is not None:
            lock.release(mine["lock"])


def test_a_second_start_takes_over_a_holder_stuck_quitting(tmp_path, monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(app, "_say", said.append)
    with _stuck_holder(tmp_path) as (folder, pipe, pid, p):
        engine_asked: list[int] = []
        take_over = app.StaleHolder(after=0.0, limit=LIMIT, end_wait=LIMIT,
                                    engine_alive=lambda holder: engine_asked.append(holder) or False)
        assert _second_start(folder, pipe, monkeypatch, take_over) == "acquired"
        assert p.wait(LIMIT) == 1  # ended by the takeover (TerminateProcess code 1)
        assert take_over.pid == pid and engine_asked and engine_asked[0] == pid
        assert said == [f"app: ended a {app.brand.NAME} that was stuck quitting (pid {pid})"], said
        assert not take_over.ready()  # the handle is closed


def test_a_holder_whose_engine_still_stops_is_taken_over_only_at_the_limit(tmp_path, monkeypatch):
    with _stuck_holder(tmp_path) as (folder, pipe, _pid, p):
        take_over = app.StaleHolder(after=0.0, limit=0.5, end_wait=LIMIT, engine_alive=lambda _holder: True)
        started = time.monotonic()
        assert _second_start(folder, pipe, monkeypatch, take_over) == "acquired"
        assert time.monotonic() - started >= 0.5
        assert p.wait(LIMIT) == 1


def _fast_clock(monkeypatch) -> list[float]:
    """app's clock runs 40 times faster in its pauses: the RETRY_SECONDS wait passes in a few real pauses."""
    real_time = app.time
    fake_now = [100.0]

    def nap(d):
        fake_now[0] += d * 40
        real_time.sleep(0.01)

    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: fake_now[0], sleep=nap, time=real_time.time))
    return fake_now


def test_without_a_takeover_a_holder_stuck_quitting_is_left_alone(tmp_path, monkeypatch):
    """signal_open, signal_quit and every caller but run() pass no takeover: the holder lives on."""
    real_time = app.time
    with _stuck_holder(tmp_path) as (folder, pipe, _pid, p):
        _fast_clock(monkeypatch)
        assert _second_start(folder, pipe, monkeypatch, None) == "busy"
        monkeypatch.setattr(app, "time", real_time)
        assert p.poll() is None


def _no_end(monkeypatch) -> list:
    ends: list = []
    monkeypatch.setattr(app, "_terminate_and_wait", lambda handle, seconds: ends.append(handle) or True)
    return ends


def test_a_holder_that_runs_another_executable_is_never_ended(tmp_path, monkeypatch):
    """The pipe's server runs another image than this process: the second start leaves it alone and is "busy"."""
    real_time = app.time
    compared: list[int] = []
    monkeypatch.setattr(app, "_image_path", lambda _k, _handle: compared.append(1) or f"image-{len(compared)}")
    ends = _no_end(monkeypatch)
    with _stuck_holder(tmp_path) as (folder, pipe, _pid, p):
        take_over = app.StaleHolder(after=0.0, limit=LIMIT, end_wait=LIMIT, engine_alive=lambda _holder: False)
        _fast_clock(monkeypatch)
        assert _second_start(folder, pipe, monkeypatch, take_over) == "busy"
        monkeypatch.setattr(app, "time", real_time)
        assert p.poll() is None and ends == [] and not take_over.ready() and len(compared) == 2


def test_a_holder_that_cannot_be_opened_is_never_ended(tmp_path, monkeypatch):
    """An elevated holder (access denied) or any other failure of the open: "busy" once RETRY_SECONDS ran out, as
    before the takeover, never at SIGNAL_SECONDS."""
    real_time = app.time
    ends = _no_end(monkeypatch)
    with _stuck_holder(tmp_path) as (folder, pipe, _pid, p):  # it survives "busy": one holder for both failures
        for failure in (OSError(5, "Access is denied"), RuntimeError("no pid")):
            def fail(_pid, failure=failure):
                raise failure

            monkeypatch.setattr(app, "_open_own_image", fail)
            take_over = app.StaleHolder(after=0.0, limit=LIMIT, end_wait=LIMIT, engine_alive=lambda _holder: False)
            fake_now = _fast_clock(monkeypatch)
            started = fake_now[0]
            assert _second_start(folder, pipe, monkeypatch, take_over) == "busy"
            waited = fake_now[0] - started
            monkeypatch.setattr(app, "time", real_time)
            assert waited >= app.RETRY_SECONDS, (failure, waited)
            assert p.poll() is None and ends == [] and not take_over.ready()


def test_the_takeover_at_its_real_waits_takes_a_lock_that_frees_late(tmp_path, monkeypatch):
    """The real after (RETRY_SECONDS) meets the "busy" end of the wait: a lock still held for a moment after the end
    is retried, not given up."""
    real_time = app.time
    real_acquire = app.lock.acquire
    ended: list[bool] = []
    late: list[bool] = []

    def acquire(path):
        if ended and not late:
            late.append(True)
            return None  # the dead holder's lock is not free yet
        return real_acquire(path)

    with _stuck_holder(tmp_path) as (folder, pipe, _pid, p):
        take_over = app.StaleHolder(end_wait=LIMIT, engine_alive=lambda _holder: False)
        real_end = take_over.end
        take_over.end = lambda: ended.append(True) or real_end()
        monkeypatch.setattr(app.lock, "acquire", acquire)
        fake_now = _fast_clock(monkeypatch)
        started = fake_now[0]
        assert _second_start(folder, pipe, monkeypatch, take_over) == "acquired"
        waited = fake_now[0] - started
        monkeypatch.setattr(app, "time", real_time)
        assert p.wait(LIMIT) == 1 and late == [True]
        assert app.RETRY_SECONDS <= waited < app.TAKEOVER_SECONDS, waited


class _FakeKernel:
    def __init__(self, terminated: bool, gone: bool) -> None:
        self.terminated, self.gone = terminated, gone
        self.closed: list = []

    def TerminateProcess(self, _handle, _code):
        return self.terminated

    def WaitForSingleObject(self, _handle, _ms):
        return 0 if self.gone else 0x102  # WAIT_OBJECT_0, WAIT_TIMEOUT

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


def test_a_holder_gone_before_its_terminate_counts_as_ended(monkeypatch):
    monkeypatch.setattr(app, "_kernel32", lambda: _FakeKernel(terminated=False, gone=True))
    assert app._terminate_and_wait(7, 0.0) is True
    monkeypatch.setattr(app, "_kernel32", lambda: _FakeKernel(terminated=False, gone=False))
    try:
        app._terminate_and_wait(7, 0.0)
    except OSError:
        pass
    else:
        raise AssertionError("a failed terminate of a live holder raised nothing")


def test_an_ended_holder_closes_its_handle_and_a_late_grab_keeps_none(monkeypatch):
    kernel = _FakeKernel(terminated=True, gone=True)
    monkeypatch.setattr(app, "_kernel32", lambda: kernel)
    monkeypatch.setattr(app, "_pipe_server_pid", lambda _fileno: 4242)
    opened: list[int] = []
    monkeypatch.setattr(app, "_open_own_image", lambda pid: opened.append(pid) or 99)
    conn = SimpleNamespace(fileno=lambda: 1)
    take_over = app.StaleHolder(end_wait=0.0)
    take_over.grab(conn)
    assert take_over.ready() and take_over.pid == 4242
    assert take_over.end() is True
    assert not take_over.ready() and kernel.closed == [99]  # closed at the end, before release()
    take_over.release()
    take_over.grab(conn)  # a signal thread that outlived acquire_or_signal
    assert opened == [4242] and not take_over.ready() and kernel.closed == [99]
