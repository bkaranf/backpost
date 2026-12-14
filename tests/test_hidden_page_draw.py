"""The replica sandbox's test copy draws its hidden window's page on the "draw hidden" pipe message, so the release
check (tools/frozen_check.py) reads Home with no window: the page resumes and its WebView2 controller goes visible
while the form stays hidden, never shown, fronted or restored, and the engine keeps hearing `hidden`. Only under
BACKPOST_REPLICA=1: the real app takes the message as any unknown one, as before. No real window here: the pipe is
real, the form a stand-in (the bundled SDK's field is read by reflection in a child process)."""
from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
import types
import uuid
from pathlib import Path

from backpost import app, lock, webview_rest

ROOT = Path(__file__).resolve().parents[1]
WAIT = 10.0  # a long limit for an event the listener's threads set; never a timing assertion


@contextlib.contextmanager
def _listening(tmp_path, monkeypatch, **handlers):
    """The app's real single-instance listener on a pipe of its own; yields the pipe."""
    monkeypatch.setattr(app, "_instance", {})
    pipe = rf"\\.\pipe\test-draw-{uuid.uuid4().hex}"
    assert app.acquire_or_signal(tmp_path, handlers.pop("on_show"), pipe=pipe, **handlers) == "acquired"
    try:
        yield pipe
    finally:
        app._instance["listener"].close()
        lock.release(app._instance["lock"])


def test_the_test_copy_takes_the_draw_message_and_the_real_app_ignores_it(tmp_path, monkeypatch):
    """Under BACKPOST_REPLICA=1 the message runs on_draw, never on_show. Without it the listener warns of an unknown
    message, as of any other, and runs no handler; the next message is served as before."""
    warned: list[str] = []  # The message warnings (a closed listener's last accept warns too: not counted)
    monkeypatch.setattr(app, "warn", lambda where, exc, what="", once=None:
                        warned.append(f"{what}: {exc}") if what == "pipe message" else None)
    shown, drew, quit_ = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    with _listening(tmp_path, monkeypatch, on_show=shown.set, on_draw=drew.set, on_quit=quit_.set) as pipe:
        assert app._send(tmp_path, pipe, app.DRAW_MESSAGE, WAIT) is True
        assert drew.wait(WAIT), "the test copy did not draw"
        assert not shown.is_set() and warned == [], warned

    drew.clear()
    monkeypatch.delenv("BACKPOST_REPLICA")
    with _listening(tmp_path, monkeypatch, on_show=shown.set, on_draw=drew.set, on_quit=quit_.set) as pipe:
        assert app._send(tmp_path, pipe, app.DRAW_MESSAGE, WAIT) is True
        assert app._send(tmp_path, pipe, app.QUIT_MESSAGE, WAIT) is True
        assert quit_.wait(WAIT), "the listener stopped serving"
        assert warned == ["pipe message: malformed pipe message: 'draw hidden'"], warned
        assert not drew.is_set() and not shown.is_set()


def _app(monkeypatch, events, controller):
    """An _App whose window rests hidden in the tray (form and control invisible), on a stand-in form."""
    import ctypes
    monkeypatch.setattr(app.os, "name", "nt")
    monkeypatch.setattr(webview_rest, "wake", lambda view, log: events.append(f"wake visible={view.Visible}"))
    monkeypatch.setattr(app._App, "_page_controller", staticmethod(controller))

    class User32:  # Any native window call would land here
        def __getattr__(self, name):
            return lambda *a: events.append(f"user32 {name}")

    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: User32())
    native = types.SimpleNamespace(webview=types.SimpleNamespace(Visible=False), Visible=False, InvokeRequired=False,
                                   WindowState="Normal", Handle=types.SimpleNamespace(ToInt64=lambda: 0))
    obj = app._App.__new__(app._App)
    obj.window = types.SimpleNamespace(native=native, show=lambda: events.append("form show"),
                                       hide=lambda: events.append("form hide"),
                                       restore=lambda: events.append("form restore"))
    obj.quitting, obj.closing_for_real, obj.notified, obj.icon = threading.Event(), False, True, None
    obj._run_js = lambda js: events.append(f"js {js}")
    obj._minimized, obj._foreground = (lambda: False), (lambda: events.append("foreground"))
    obj.sup = types.SimpleNamespace(_log=events.append, window_shown=lambda shown: events.append(f"engine {shown}"))
    return obj, native


def test_a_hidden_draw_wakes_the_page_and_shows_no_window(monkeypatch):
    """The page resumes, then its controller goes visible; the form and the control stay hidden, nothing is fronted
    and the engine hears nothing (its last word stays `hidden`). A second ask runs in full again."""
    events: list[str] = []
    controller = types.SimpleNamespace(IsVisible=False)
    obj, native = _app(monkeypatch, events, lambda view: controller)
    obj.draw_hidden()
    assert events == ["wake visible=False", "app: page drawn with the window hidden"], events
    assert controller.IsVisible is True
    assert native.Visible is False and native.webview.Visible is False
    obj.draw_hidden()
    assert events[2:] == events[:2], events


def test_a_draw_before_webview2_is_up_or_at_a_fault_says_so_and_shows_nothing(monkeypatch):
    events: list[str] = []
    obj, native = _app(monkeypatch, events, lambda view: None)
    obj.draw_hidden()
    assert events == ["wake visible=False", "app: hidden draw: WebView2 not up yet"], events

    def no_field(view):
        raise LookupError("the WebView2 control has no _coreWebView2Controller field")

    events.clear()
    obj, native = _app(monkeypatch, events, no_field)
    obj.draw_hidden()
    assert events == ["wake visible=False", "app: hidden draw failed (LookupError: the WebView2 control has no "
                                            "_coreWebView2Controller field)"], events
    events.clear()
    obj.quitting.set()
    obj.draw_hidden()
    assert events == [], "a quitting app draws nothing"


def test_an_ask_from_the_pipe_thread_draws_on_the_forms_thread(monkeypatch):
    """The pipe's handler thread is not the form's: the draw runs through the form's Invoke; an Invoke that fails
    (a form that is gone) is one line too, and nothing shows."""
    events: list[str] = []
    controller = types.SimpleNamespace(IsVisible=False)
    obj, native = _app(monkeypatch, events, lambda view: controller)
    monkeypatch.setitem(sys.modules, "System", types.SimpleNamespace(Action=lambda fn: fn))
    native.InvokeRequired = True
    native.Invoke = lambda action: (events.append("invoke"), action())
    obj.draw_hidden()
    assert events == ["invoke", "wake visible=False", "app: page drawn with the window hidden"], events
    assert controller.IsVisible is True and native.Visible is False

    def gone(action):
        raise RuntimeError("form gone")

    native.Invoke = gone
    events.clear()
    obj.draw_hidden()
    assert events == ["app: hidden draw failed (RuntimeError: form gone)"], events


def test_the_bundled_sdk_keeps_the_controller_field():
    """pywebview's WinForms WebView2 (the SDK the build ships) keeps its CoreWebView2Controller in the private field
    _App._page_controller reads, and a control with no WebView2 up gives None (a control made without its
    constructor: no window). Checked in a child process, so this process loads no .NET."""
    script = (
        "import clr, webview\n"
        "from pathlib import Path\n"
        "lib = Path(webview.__file__).parent / 'lib'\n"
        "clr.AddReference(str(lib / 'Microsoft.Web.WebView2.Core.dll'))\n"
        "clr.AddReference(str(lib / 'Microsoft.Web.WebView2.WinForms.dll'))\n"
        "from Microsoft.Web.WebView2.WinForms import WebView2\n"
        "from System.Reflection import BindingFlags\n"
        "from System.Runtime.Serialization import FormatterServices\n"
        "from backpost import app\n"
        "t = clr.GetClrType(WebView2)\n"
        "f = t.GetField('_coreWebView2Controller', BindingFlags.Instance | BindingFlags.NonPublic)\n"
        "print(f.FieldType.FullName, f.FieldType.GetProperty('IsVisible').CanWrite,\n"
        "      app._App._page_controller(FormatterServices.GetUninitializedObject(t)))\n")
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert run.stdout.split() == ["Microsoft.Web.WebView2.Core.CoreWebView2Controller", "True", "None"], (
        run.stdout + run.stderr[-1500:])
