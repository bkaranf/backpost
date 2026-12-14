"""The app window's WebView2 rests while the window is in the tray (backpost/webview_rest.py) and
wakes before the form shows (backpost/app.py _page_shown, _page_wake, show, show_behind)."""
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from backpost import webview_rest

ROOT = Path(__file__).resolve().parents[1]


class Task:
    """TrySuspendAsync's Task<bool>: Wait(ms) and Result."""

    def __init__(self, result=True, answers=True):
        self.result, self.answers, self.waited = result, answers, threading.Event()

    def Wait(self, ms):
        self.waited.set()
        return self.answers

    @property
    def Result(self):
        return self.result


class Event:
    """A .NET event: += adds a handler; fire() calls them."""

    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self):
        for handler in list(self.handlers):
            handler(None, None)


class Core:
    def __init__(self, events, task=None, suspended=False):
        self.events, self.task, self.IsSuspended = events, task or Task(), suspended
        self.NavigationCompleted = Event()
        self._level = "Normal"

    @property
    def MemoryUsageTargetLevel(self):
        return self._level

    @MemoryUsageTargetLevel.setter
    def MemoryUsageTargetLevel(self, value):
        self.events.append(f"level {value}")
        self._level = value

    def TrySuspendAsync(self):
        self.events.append("suspend")
        self.IsSuspended = True
        return self.task

    def Resume(self):
        self.events.append("resume")
        self.IsSuspended = False


class View:
    def __init__(self, core, visible=False):
        self.CoreWebView2, self.Visible = core, visible
        self.CoreWebView2InitializationCompleted = Event()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """Each test: no one-time lines said, no control hooked, the level enum by name (no .NET needed)."""
    monkeypatch.setattr(webview_rest, "_said", set())
    monkeypatch.setattr(webview_rest, "_hooked", set())
    monkeypatch.setattr(webview_rest, "_level", lambda name: name)


def _settle(task):
    assert task.waited.wait(5), "the suspend watcher never waited on the task"
    for thread in threading.enumerate():
        if thread.name == "backpost-page-rest":
            thread.join(5)


def test_a_hidden_page_rests_low_and_suspended():
    events, lines = [], []
    core = Core(events)
    webview_rest.rest(View(core), lines.append)
    _settle(core.task)
    assert events == ["level Low", "suspend"], events
    assert lines == ["app: page rests in the tray (low memory target, suspended)"], lines
    # the second hide of the same run: the low target again, no second suspend, no second line
    webview_rest.rest(View(core), lines.append)
    assert events == ["level Low", "suspend", "level Low"], events
    assert len(lines) == 1, lines


def test_a_visible_page_never_rests():
    events, lines = [], []
    webview_rest.rest(View(Core(events), visible=True), lines.append)
    assert events == [] and lines == [], (events, lines)


@pytest.mark.parametrize("task, line", [
    (Task(result=False), "app: page suspend refused by WebView2 (low memory target kept)"),
    (Task(answers=False), "app: page suspend gave no answer in 10 s"),
])
def test_a_refused_or_silent_suspend_is_logged_once(task, line):
    events, lines = [], []
    core = Core(events, task=task)
    webview_rest.rest(View(core), lines.append)
    _settle(task)
    assert events == ["level Low", "suspend"], events
    assert lines == [line], lines


def test_a_page_that_loads_while_hidden_rests_after_its_load():
    """The hidden --tray start: WebView2 is not up when the window hides; the page rests when its navigation
    completes, once per load, and never while it is visible. One handler per control."""
    events, lines = [], []
    view = View(None)
    webview_rest.rest(view, lines.append)
    webview_rest.rest(view, lines.append)  # a second hide before WebView2 is up: still one hookup
    assert events == [] and len(view.CoreWebView2InitializationCompleted.handlers) == 1
    core = view.CoreWebView2 = Core(events)
    view.CoreWebView2InitializationCompleted.fire()
    assert len(core.NavigationCompleted.handlers) == 1
    core.NavigationCompleted.fire()
    _settle(core.task)
    assert events == ["level Low", "suspend"], events
    view.Visible = True  # shown: a later load does not rest
    core.NavigationCompleted.fire()
    assert events == ["level Low", "suspend"], events


def test_wake_resumes_then_normal():
    events = []
    core = Core(events, suspended=True)
    webview_rest.wake(View(core))
    assert events == ["resume", "level Normal"], events
    events.clear()
    webview_rest.wake(View(Core(events)))  # not suspended: only the target
    assert events == ["level Normal"], events
    webview_rest.wake(View(None))  # not up yet: nothing to wake
    assert events == ["level Normal"], events


class OldCore:
    """A WebView2 runtime older than the bundled SDK: the wrapper raises on every member of the newer interfaces
    (ICoreWebView2_3: IsSuspended, TrySuspendAsync, Resume; ICoreWebView2_19: MemoryUsageTargetLevel)."""

    def __init__(self):
        self.NavigationCompleted = Event()

    def _missing(self, *_):
        raise NotImplementedError("No such interface supported")

    IsSuspended = property(_missing)
    MemoryUsageTargetLevel = property(_missing, _missing)
    TrySuspendAsync = Resume = _missing


def test_rest_and_wake_never_raise_and_log_each_fault_once():
    """The failure cases: a disposed control, a runtime without the API and a suspend task that faults. Never
    raised; each kind of fault one line in the engine log (the frozen app's windowed exe has no stdout for `warn`)."""
    class Broken:
        Visible = False

        @property
        def CoreWebView2(self):
            raise RuntimeError("control disposed")
    lines = []
    for _ in range(3):
        webview_rest.rest(Broken(), lines.append)
        webview_rest.wake(Broken(), lines.append)
    assert lines == ["app: page rest: rest failed (RuntimeError: control disposed)",
                     "app: page rest: wake failed (RuntimeError: control disposed)"], lines
    lines.clear()
    webview_rest._said.clear()  # a new process
    old = View(OldCore())
    for _ in range(3):
        webview_rest.rest(old, lines.append)
        webview_rest.wake(old, lines.append)
    assert lines == ["app: page rest: low memory target failed (NotImplementedError: No such interface supported)",
                     "app: page rest: suspend failed (NotImplementedError: No such interface supported)",
                     "app: page rest: resume failed (NotImplementedError: No such interface supported)",
                     "app: page rest: normal memory target failed (NotImplementedError: No such interface supported)"
                     ], lines

    class Faulted(Task):
        @property
        def Result(self):
            raise RuntimeError("AggregateException: the operation was aborted")
    lines.clear()
    webview_rest._said.clear()
    task = Faulted()
    webview_rest.rest(View(Core([], task=task)), lines.append)
    _settle(task)
    assert lines == ["app: page rest: suspend answer failed (RuntimeError: AggregateException: the operation was "
                     "aborted)"], lines


def test_the_bundled_sdk_has_the_calls():
    """The pywebview WebView2 SDK the build ships carries every member webview_rest uses (checked by reflection in a
    child process, so this process loads no .NET)."""
    script = (
        "import clr, webview\n"
        "from pathlib import Path\n"
        "clr.AddReference(str(Path(webview.__file__).parent / 'lib' / 'Microsoft.Web.WebView2.Core.dll'))\n"
        "from Microsoft.Web.WebView2.Core import CoreWebView2, CoreWebView2MemoryUsageTargetLevel as L\n"
        "t = clr.GetClrType(CoreWebView2)\n"
        "print(all(t.GetMethod(m) is not None for m in ('TrySuspendAsync', 'Resume')),"
        " all(t.GetProperty(p) is not None for p in ('IsSuspended', 'MemoryUsageTargetLevel')), L.Low, L.Normal)\n")
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert run.stdout.split() == ["True", "True", "Low", "Normal"], run.stdout + run.stderr[-1500:]


# --- the app's hide and show paths ---
def _app(monkeypatch, events, view=None):
    """An _App on a stand-in form. Without `view`, webview_rest's rest and wake are recorded, not run."""
    from backpost import app as app_mod
    monkeypatch.setattr(app_mod.os, "name", "nt")
    if view is None:
        monkeypatch.setattr(webview_rest, "rest", lambda view, log: events.append(f"rest visible={view.Visible}"))
        monkeypatch.setattr(webview_rest, "wake", lambda view, log: events.append(f"wake visible={view.Visible}"))
        view = types.SimpleNamespace(Visible=True)
    obj = app_mod._App.__new__(app_mod._App)
    native = types.SimpleNamespace(webview=view, Visible=True, InvokeRequired=False, WindowState="Normal",
                                   Handle=types.SimpleNamespace(ToInt64=lambda: 0))
    obj.window = types.SimpleNamespace(native=native, show=lambda: events.append("form show"),
                                       hide=lambda: events.append("form hide"), restore=lambda: events.append("form restore"))
    obj.quitting, obj.closing_for_real, obj.notified, obj.icon = threading.Event(), False, True, None
    obj._run_js = lambda js: events.append(f"js {js}")
    obj.sup = types.SimpleNamespace(_log=events.append)
    return obj, native


def test_the_tray_close_rests_the_page_after_it_went_invisible(monkeypatch):
    events = []
    obj, native = _app(monkeypatch, events)
    assert obj.on_closing() is False
    assert events == ["rest visible=False", "form hide"], events


def test_the_hidden_tray_start_rests_and_a_shown_start_does_not(monkeypatch):
    events = []
    obj, native = _app(monkeypatch, events)
    obj._page_shown(None)  # a normal start: the form shows, the page with it
    assert events == [], events
    native.Visible = False  # the --tray start's hidden form
    obj._page_shown(None)
    assert events == ["rest visible=False"], events


def test_the_page_wakes_before_the_form_shows(monkeypatch):
    import ctypes
    events = []
    obj, native = _app(monkeypatch, events)
    obj._page_shown(False)
    events.clear()
    obj._minimized, obj._foreground = (lambda: False), (lambda: events.append("foreground"))
    obj.show()
    assert events[:2] == ["wake visible=False", "form show"], events
    assert native.webview.Visible is True
    obj._page_shown(False)
    events.clear()

    class Fn:
        def __init__(self, fn):
            self.fn, self.argtypes = fn, None

        def __call__(self, *a):
            return self.fn(*a)

    class User32:
        def __init__(self, *_):
            self.IsZoomed = Fn(lambda h: 0)
            self.ShowWindow = Fn(lambda h, n: events.append(f"ShowWindow {n}"))
    monkeypatch.setattr(ctypes, "WinDLL", User32)
    obj.show_behind()
    assert events == ["wake visible=False", "ShowWindow 4"], events
    assert native.webview.Visible is True


def test_the_window_stays_usable_on_a_runtime_without_the_api(monkeypatch):
    """A WebView2 runtime without the calls: the tray close still hides the page and the form, the tray's Open still
    shows both, ten times in a row; the engine log has one line per kind of fault."""
    events = []
    view = View(OldCore(), visible=True)
    obj, native = _app(monkeypatch, events, view=view)
    obj._minimized, obj._foreground = (lambda: False), (lambda: None)
    for _ in range(10):
        assert obj.on_closing() is False
        assert view.Visible is False
        obj.show()
        assert view.Visible is True
    assert events.count("form hide") == 10 and events.count("form show") == 10, events
    assert [e for e in events if e.startswith("app: page rest")] == [
        "app: page rest: low memory target failed (NotImplementedError: No such interface supported)",
        "app: page rest: suspend failed (NotImplementedError: No such interface supported)",
        "app: page rest: resume failed (NotImplementedError: No such interface supported)",
        "app: page rest: normal memory target failed (NotImplementedError: No such interface supported)"], events


class PendingCore(Core):
    """A suspend WebView2 has not answered yet: IsSuspended stays False and the task's Wait blocks until answer()."""

    def __init__(self, events):
        super().__init__(events, task=Task())
        self.answered = threading.Event()
        self.task.Wait = lambda ms: self.task.waited.set() or self.answered.wait(ms / 1000)

    def TrySuspendAsync(self):
        self.events.append("suspend")
        return self.task

    def answer(self, result):
        self.task.result = self.IsSuspended = result
        self.answered.set()


@pytest.mark.parametrize("answer", [True, False])
def test_a_show_while_the_suspend_is_pending(monkeypatch, answer):
    """Review fault: the tray's Open right after the tray close, before WebView2 answers TrySuspendAsync
    (IsSuspended still False). The wake asks no Resume of a page that is not suspended, sets the Normal target and
    raises nothing; the form and the control show. The late answer, either way, touches nothing on the control: the
    watcher only waits and logs."""
    events = []
    core = PendingCore(events)
    view = View(core, visible=True)
    obj, native = _app(monkeypatch, events, view=view)
    obj._minimized, obj._foreground = (lambda: False), (lambda: None)
    assert obj.on_closing() is False
    assert view.Visible is False and core.IsSuspended is False
    assert core.task.waited.wait(5), "the watcher never waited on the suspend"
    obj.show()  # the suspend is still pending
    assert view.Visible is True and core.MemoryUsageTargetLevel == "Normal"
    calls = [e for e in events if e.startswith(("level", "suspend", "resume", "form"))]
    assert calls == ["level Low", "suspend", "form hide", "level Normal", "form show"], events
    core.answer(answer)
    _settle(core.task)
    assert [e for e in events if e.startswith(("level", "suspend", "resume", "form"))] == calls, events
    assert view.Visible is True and core.MemoryUsageTargetLevel == "Normal"
    assert not [e for e in events if e.startswith("app: page rest:")], events  # no fault line


def test_a_failed_resume_still_sets_the_normal_target():
    """Review fault: Resume() and the Normal target fail apart. A failed Resume() leaves no shown page on the
    Low target, and a failed target still resumes; each fault is one line, once."""
    class NoResume(Core):
        def Resume(self):
            self.events.append("resume")
            raise RuntimeError("resume refused")

    events, lines = [], []
    core = NoResume(events, suspended=True)
    core._level = "Low"
    for _ in range(2):
        webview_rest.wake(View(core), lines.append)
    assert events == ["resume", "level Normal", "resume", "level Normal"], events
    assert core.MemoryUsageTargetLevel == "Normal"
    assert lines == ["app: page rest: resume failed (RuntimeError: resume refused)"], lines

    class NoLevel(Core):
        @property
        def MemoryUsageTargetLevel(self):
            return "Low"

        @MemoryUsageTargetLevel.setter
        def MemoryUsageTargetLevel(self, value):
            raise RuntimeError("level refused")

    events, lines = [], []
    core = NoLevel(events, suspended=True)
    webview_rest.wake(View(core), lines.append)
    assert events == ["resume"] and core.IsSuspended is False, events
    assert lines == ["app: page rest: normal memory target failed (RuntimeError: level refused)"], lines
