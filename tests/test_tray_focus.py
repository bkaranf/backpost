"""a tray close and a tray open put no focus ring on a tab (backpost/app.py _App._page_shown, on_closing, show).

The real-window probe found the cause in the host: WinForms hides a control that holds the focus by
first selecting the next control as the Tab key does (Control.SelectNextIfFocused). The app window has one control, the
WebView2, so it selects itself; WebView2.Select(directed) keeps the reason "Next", and the GotFocus that the hide gives
the control calls CoreWebView2Controller.MoveFocus(Next): the page's first tab stop (the selected tab) took a keyboard
focus with :focus-visible 4 to 8 ms after WM_CLOSE, and its ring showed at the next activation (the front step after
Rocket League closed, or the first click after a tray open). The fix takes the focus off the window (SetFocus(NULL))
before the control goes invisible; the form keeps its ActiveControl, so the next activation hands the page its own focus
back (MoveFocus(Programmatic)). The stand-ins below act as the probe saw the WinForms control act."""
import threading
import types

import pytest

from backpost import logutil, webview_rest


class Desk:
    """Where the window's keyboard focus is: 'page' (inside the WebView2), 'form', or None (nowhere: SetFocus(NULL))."""

    def __init__(self, focus="page"):
        self.focus = focus


class Control:
    """The WebView2 WinForms control as the probe saw it. Hidden while it holds the focus: SelectNextIfFocused selects
    the same control with the reason "Next" and the hide's GotFocus hands it to MoveFocus (the ring). Any later
    GotFocus (the form's activation) calls MoveFocus with the kept reason, then the reason is "Programmatic" again."""

    def __init__(self, events, desk):
        self.events, self.desk = events, desk
        self.reason = "Programmatic"
        self._visible = True

    @property
    def ContainsFocus(self):
        return self.desk.focus == "page"

    @property
    def Visible(self):
        return self._visible

    @Visible.setter
    def Visible(self, value):
        if not value and self.ContainsFocus:
            self.reason = "Next"  # WebView2.Select(directed=True, forward=True), as the Tab key
            self.got_focus()
        self._visible = bool(value)
        self.events.append(f"control visible={self._visible}")

    def got_focus(self):
        self.events.append(f"MoveFocus {self.reason}")
        self.desk.focus = "page"
        self.reason = "Programmatic"


def activate(native):
    """The form's activation (the front step's SetForegroundWindow, a click on the window, Alt+Tab): WinForms gives
    its ActiveControl the focus when the control shows."""
    if native.ActiveControl is not None and native.ActiveControl.Visible:
        native.ActiveControl.got_focus()


@pytest.fixture()
def app(monkeypatch):
    """An _App on a stand-in form with one WebView2 control that holds the focus; webview_rest's rest and wake and the
    user32 SetFocus are recorded."""
    import ctypes

    from backpost import app as app_mod
    events, desk = [], Desk()
    monkeypatch.setattr(app_mod.os, "name", "nt")
    monkeypatch.setattr(webview_rest, "rest", lambda view, log: events.append(f"rest visible={view.Visible}"))
    monkeypatch.setattr(webview_rest, "wake", lambda view, log: events.append(f"wake visible={view.Visible}"))

    class User32:
        def __init__(self, *_):
            pass

        def SetFocus(self, hwnd):
            events.append(f"SetFocus {hwnd}")
            desk.focus = hwnd

    monkeypatch.setattr(ctypes, "WinDLL", User32)
    control = Control(events, desk)
    native = types.SimpleNamespace(webview=control, Visible=True, InvokeRequired=False, WindowState="Normal",
                                   ActiveControl=control, Handle=types.SimpleNamespace(ToInt64=lambda: 0))
    obj = app_mod._App.__new__(app_mod._App)
    obj.window = types.SimpleNamespace(native=native, show=lambda: events.append("form show"),
                                       hide=lambda: events.append("form hide"), restore=lambda: events.append("form restore"))
    obj.quitting, obj.closing_for_real, obj.notified, obj.icon = threading.Event(), False, True, None
    obj._run_js = lambda js: events.append(f"js {js}")
    obj.sup = types.SimpleNamespace(_log=events.append)
    obj._minimized, obj._foreground = (lambda: False), (lambda: events.append("foreground"))
    return types.SimpleNamespace(obj=obj, native=native, control=control, events=events, desk=desk)


def test_no_focus_ring_the_tray_close_takes_the_focus_off_before_the_page_hides(app):
    assert app.obj.on_closing() is False
    # the focus leaves the window first, so hiding the control selects nothing: no MoveFocus(Next), no keyboard focus
    assert app.events == ["SetFocus None", "control visible=False", "rest visible=False", "form hide"], app.events
    assert app.native.ActiveControl is app.control, "the form keeps its active control for the next activation"


def test_no_focus_ring_the_open_and_the_next_activation_give_the_page_its_own_focus(app):
    for _ in range(3):  # each close and open of a run
        app.obj.on_closing()
        assert "MoveFocus Next" not in app.events, app.events  # the close gave no keyboard focus (no ring)
        app.events.clear()
        app.obj.show()  # the tray's Open: the page wakes before the form shows, shows after it
        assert app.events == ["wake visible=False", "form show", "control visible=True", "foreground"], app.events
        activate(app.native)  # the front step, or the first click on the window
        assert app.events[-1] == "MoveFocus Programmatic", app.events
    assert app.control.reason == "Programmatic"


def test_no_focus_ring_a_close_without_the_page_focus_moves_no_focus(app):
    """A close while the page holds no focus (the taskbar's close of an inactive window) and the hidden --tray start:
    no focus call, the page and the form hide as before."""
    app.desk.focus = "form"
    assert app.obj.on_closing() is False
    assert app.events == ["control visible=False", "rest visible=False", "form hide"], app.events
    app.native.Visible = False
    app.events.clear()
    app.obj._page_shown(None)  # the --tray start's hidden form
    assert app.events == ["control visible=False", "rest visible=False"], app.events


def test_no_focus_ring_a_failed_focus_call_still_hides_the_page(app, monkeypatch, capsys):
    """A refused SetFocus: the page and the form still hide (the ring may come back, nothing else breaks); one line."""
    import ctypes

    def refused(*_):
        raise OSError("refused")

    monkeypatch.setattr(ctypes, "WinDLL", refused)
    logutil.reset()
    for _ in range(2):
        assert app.obj.on_closing() is False
        assert app.control.Visible is False and app.events[-2:] == ["rest visible=False", "form hide"], app.events
        app.obj.show()
        app.desk.focus = "page"
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "page focus" in ln]
    assert lines == ["app: warning page focus: OSError: refused"], lines
