"""app._on_top, the z-order read behind "app: session shown, on top", on a fake user32 z-order; and the
banned calls of the session-ready front step (no thread-input attach, no synthetic input, nothing on the game)."""
import ctypes

from backpost import app

APP, PID = 0x100, 7
SCREEN = (0, 0, 1920, 1080)


class FakeZ:
    """user32 over a z-order list (top first) of dicts: hwnd, pid, visible, iconic, exstyle, rect, alpha (LWA)."""

    def __init__(self, above, me=None):
        me = me or {}
        self.wins = above + [{"hwnd": APP, "pid": PID, **me}]
        self.by = {w["hwnd"]: w for w in self.wins}

    def __getattr__(self, name):
        raise AttributeError(name)

    def _w(self, h):
        return self.by.get(int(getattr(h, "value", h) or 0), {})

    def GetWindow(self, h, cmd):
        assert cmd == app.GW_HWNDPREV
        hwnds = [w["hwnd"] for w in self.wins]
        i = hwnds.index(int(getattr(h, "value", h)))
        return hwnds[i - 1] if i > 0 else None

    def IsWindowVisible(self, h):
        return int(self._w(h).get("visible", True))

    def IsIconic(self, h):
        return int(self._w(h).get("iconic", False))

    def GetWindowLongW(self, h, idx):
        assert idx == -20
        return self._w(h).get("exstyle", 0)

    def GetWindowThreadProcessId(self, h, ref):
        ref._obj.value = self._w(h).get("pid", 1)
        return 1

    def GetWindowRect(self, h, ref):
        r = ref._obj
        r.left, r.top, r.right, r.bottom = self._w(h).get("rect", (100, 100, 900, 700))
        return 1

    def GetLayeredWindowAttributes(self, h, key, alpha, flags):
        a = self._w(h).get("alpha")
        if a is None:
            return 0
        alpha._obj.value, flags._obj.value = a, 2
        return 1

    def GetSystemMetrics(self, i):
        return {76: SCREEN[0], 77: SCREEN[1], 78: SCREEN[2], 79: SCREEN[3]}[i]


def test_nothing_above_is_on_top():
    assert app._on_top(FakeZ([]), APP) is True


def test_a_visible_normal_window_above_is_not_on_top():
    assert app._on_top(FakeZ([{"hwnd": 0x200, "pid": 9}]), APP) is False


def test_skipped_windows_above_leave_it_on_top():
    above = [
        {"hwnd": 0x201, "pid": 9, "exstyle": app.WS_EX_TOPMOST},  # the taskbar, an overlay
        {"hwnd": 0x202, "pid": 9, "visible": False},
        {"hwnd": 0x203, "pid": 9, "iconic": True},
        {"hwnd": 0x204, "pid": PID},  # the app's own window (the debrief host)
        {"hwnd": 0x205, "pid": 9, "rect": (0, 0, 0, 0)},
        {"hwnd": 0x206, "pid": 9, "rect": (-32000, -32000, -31800, -31900)},  # parked off every monitor
        {"hwnd": 0x207, "pid": 9, "alpha": 0},
    ]
    assert app._on_top(FakeZ(above), APP) is True
    # one plain window among them, anywhere in the walk, puts the app under it
    assert app._on_top(FakeZ(above + [{"hwnd": 0x208, "pid": 9, "alpha": 255}]), APP) is False


def test_hidden_or_minimized_app_is_not_on_top():
    assert app._on_top(FakeZ([], {"visible": False}), APP) is False
    assert app._on_top(FakeZ([], {"iconic": True}), APP) is False


def test_an_error_reads_as_not_on_top():
    class Broken(FakeZ):
        def GetWindow(self, h, cmd):
            raise OSError("boom")
    assert app._on_top(Broken([]), APP) is False


class _RecordingU32:
    """A user32 that records every function the code asks for by name and each call's arguments."""

    def __init__(self, front=0):
        self.calls, self.front = [], front

    def __getattr__(self, name):
        calls, front = self.calls, self.front

        class Fn:
            def __call__(self, *args):
                calls.append((name, tuple(getattr(a, "value", a) for a in args)))
                return front if name == "GetForegroundWindow" else (0 if name == "SetForegroundWindow" else 1)
        fn = Fn()
        object.__setattr__(self, name, fn)
        return fn


def _front_app(monkeypatch, u32):
    from types import SimpleNamespace
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: u32)
    monkeypatch.setattr(app, "_on_top", lambda user32, hwnd: True)
    a = object.__new__(app._App)
    a.window = SimpleNamespace(native=SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: APP)))
    a.sup, a.lines = SimpleNamespace(), []
    a._log_line = a.lines.append
    return a


def test_front_step_source_has_no_banned_call(monkeypatch):
    """The front step is the topmost toggle and one foreground
    try on the app's own window, nothing else: no AttachThreadInput, no synthetic input, no window of the game
    touched."""
    u32 = _RecordingU32()
    assert _front_app(monkeypatch, u32)._to_front() == "top"
    assert [name for name, _ in u32.calls] == ["SetWindowPos", "SetWindowPos", "SetForegroundWindow", "GetForegroundWindow"]
    assert [args[:2] for name, args in u32.calls if name == "SetWindowPos"] == [
        (APP, ctypes.c_void_p(app.HWND_TOPMOST).value), (APP, ctypes.c_void_p(app.HWND_NOTOPMOST).value)]
    assert u32.calls[2] == ("SetForegroundWindow", (APP,))


def test_session_front_step_never_runs_over_a_running_game(monkeypatch):
    """With Rocket League running (or unknown) the session request shows and flashes only; no front step."""
    from backpost import opener
    u32 = _RecordingU32()
    a = _front_app(monkeypatch, u32)
    a.quitting = __import__("threading").Event()
    for name in ("_run_js", "show_behind", "flash"):
        setattr(a, name, lambda *args: None)
    a._fullscreen_in_front = lambda: False
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda *a, **k: True)
    a.open_session(5)
    assert u32.calls == [] and a.lines[-1] == "app: session shown, Rocket League running, flash only", a.lines


def test_topmost_toggle_values():
    assert (app.HWND_TOPMOST, app.HWND_NOTOPMOST) == (-1, -2)
    assert ctypes.c_void_p(app.HWND_TOPMOST).value == ctypes.c_void_p(-1).value
    assert app.SWP_NOSIZE | app.SWP_NOMOVE | app.SWP_NOACTIVATE == 0x13
