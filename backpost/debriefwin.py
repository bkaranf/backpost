"""Offline, non-activating WebView2 surfaces; JSON lines on stdin, no database access."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from backpost import brand, debrief_view
from backpost.debrief_ui import LOBBY, PILL_ANALYSING, SHEET, lobby_place, pill_box, place
from backpost.logutil import warn

# EXIT_NO_SAFE_WINDOW: no window can start without taking the foreground, so another try is no use. EXIT_WINDOW_FAULT: a
# window failed; the overlay starts the host again, within its respawn count (overlay._supervise_debrief).
EXIT_QUIT, EXIT_EOF, EXIT_NO_SAFE_WINDOW, EXIT_WINDOW_FAULT = 0, 11, 20, 21
OPS = {"monitor", "payload", "pill", "sheet", "chords", "hide", "quit", "rl", "pill_timer", "lobby"}
SURFACES = ("pill", "sheet", "lobby")  # The host's three windows; the lobby is the third
EX_STYLE = 0x08000000 | 0x80 | 0x80000 | 0x20  # NOACTIVATE | TOOLWINDOW | LAYERED | TRANSPARENT
LOBBY_FADE_MAX_MS, LOBBY_FADE_STEP_S = 1000, 0.016  # The lobby's close fade (op "lobby" with "fade_ms")


# ---------- non-activating pywebview start (moved from the removed report window) ----------
GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000
_capture_allowed_logged = False  # The dev-switch line is printed once per process


def _title(name) -> str:
    return f"{brand.NAME} debrief {name}"


def _block_activation_until_shown() -> bool:
    """pywebview 6.2.1 builds the hidden form with calls that activate it, which made the hidden window take the
    foreground for ~60 ms in a probe (refusing the activation in a WH_CBT hook still left no foreground window,
    and neither WS_EX_NOACTIVATE, WS_DISABLED nor SWP_NOACTIVATE in WM_WINDOWPOSCHANGING stopped it):
    - the MinimumSize setter: avoided with min_size=(0, 0), which leaves the property unchanged;
    - the TopMost setter (SetWindowPos without SWP_NOACTIVATE): intercepted on a BrowserForm subclass with a
      no-op TopMost property so CLR Form.set_TopMost never runs; topmost is applied in the show step instead;
    - the start-up Show()/Hide() of a hidden window: skipped through _HiddenStartForm.
    Returns False (and changes nothing) when pywebview's BrowserForm is not the expected WinForms.Form subclass
    or the patch fails; main() then exits with EXIT_NO_SAFE_WINDOW instead of starting a window that could take
    the foreground."""
    from webview.platforms import winforms

    base_cls = getattr(winforms.BrowserView, "BrowserForm", None)
    form_base = getattr(getattr(winforms, "WinForms", None), "Form", None)
    if not isinstance(base_cls, type) or not isinstance(form_base, type):
        return False
    if not issubclass(base_cls, form_base) or not hasattr(form_base, "TopMost"):
        return False
    init_code = getattr(getattr(base_cls, "__init__", None), "__code__", None)
    if init_code is None or "TopMost" not in init_code.co_names:
        return False
    try:
        class _NoTopMostForm(base_cls):
            @property
            def TopMost(self):
                return False

            @TopMost.setter
            def TopMost(self, value):
                pass
    except Exception as exc:
        warn("debrief", exc, "activation patch")
        return False

    def make_form(window, cache_dir):
        if getattr(window, "title", None) != _title("sheet"):
            return _HiddenStartForm(_NoTopMostForm(window, cache_dir))
        with debrief_view.drawn_in_process(winforms.Chromium):  # a click on it stays off the game
            return _HiddenStartForm(_NoTopMostForm(window, cache_dir))

    winforms.BrowserView.BrowserForm = make_form
    return True


class _HiddenStartForm:
    """pywebview's form as its create step sees it: Show()/Hide() of the hidden start only mark the window as
    shown for pywebview (WebView2 initialises without the form being visible); everything else is the form.
    pywebview's window.show() runs on the real form (Show() + Activate()), i.e. only in our show step."""

    def __init__(self, form):
        object.__setattr__(self, "_form", form)

    def Show(self):
        self._form.pywebview_window.events.shown.set()

    def Hide(self):
        pass

    def __getattr__(self, name):
        return getattr(self._form, name)

    def __setattr__(self, name, value):
        setattr(self._form, name, value)


def _user32():
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, wintypes.UINT]
    u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    return u32


def _hwnd(window) -> int:
    return int(window.native.Handle.ToInt64())


def _set_activatable(window, on: bool) -> None:
    """Off before pywebview's start-up Show/Hide of the hidden window (disabled + WS_EX_NOACTIVATE: a disabled
    window cannot become the foreground, so the game never loses focus); on just before the window is revealed."""
    try:
        u32, hwnd = _user32(), _hwnd(window)
        u32.EnableWindow(hwnd, bool(on))
        ex = u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex & ~WS_EX_NOACTIVATE if on else ex | WS_EX_NOACTIVATE)
    except Exception as exc:
        warn("debrief", exc, "window activatable")


def parse_line(line: str) -> dict | None:
    """Ignore malformed or unknown requests without altering valid protocol objects."""
    def invalid_constant(_):
        raise ValueError("non-finite JSON")

    try:
        value = json.loads(line, parse_constant=invalid_constant)
    except (ValueError, TypeError):  # silent: parse fallback: not a message, ignored
        return None
    if not isinstance(value, dict) or not isinstance(value.get("op"), str) or value["op"] not in OPS:
        return None
    kind = value["op"]
    if kind == "monitor":
        rect = value.get("rect")
        if (not isinstance(rect, list) or len(rect) != 4
                or any(type(n) is not int for n in rect) or rect[2] <= 0 or rect[3] <= 0):
            return None
    elif kind == "payload" and not isinstance(value.get("path"), str):
        return None
    elif kind == "pill":
        if value.get("state") != "ready":  # The drill / drill_done pill goes
            return None
    elif kind == "sheet" and (type(value.get("open")) is not bool or value.get("trigger") != "chord"  # Chord only
                              or ("interactive" in value and type(value["interactive"]) is not bool)):
        return None
    elif kind == "rl" and (type(value.get("paused")) is not bool  # The latest Free Play pause state
                           or ("resume" in value and type(value["resume"]) is not bool)):
        return None
    elif kind == "pill_timer" and (type(value.get("ms")) is not int or value["ms"] < 0
                                    or type(value.get("total_ms")) is not int or value["total_ms"] <= 0):
        return None
    elif kind == "lobby" and (type(value.get("open")) is not bool  # Open with the page's data, or close
                              or (value["open"] and not isinstance(value.get("data"), dict))
                              or ("fade_ms" in value and (value["open"] or type(value["fade_ms"]) is not int
                                                          or not 0 <= value["fade_ms"] <= LOBBY_FADE_MAX_MS))):
        return None
    elif kind == "chords" and any(value.get(key) is not None and not isinstance(value[key], str)
                                   for key in ("report", "hide")):
        return None
    return value


def _native_api():
    from ctypes import wintypes

    u32 = _user32()
    u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD]
    u32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.BOOL]
    u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    u32.GetDpiForSystem.restype = wintypes.UINT
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.SetForegroundWindow.restype = wintypes.BOOL
    u32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
    u32.RegisterRawInputDevices.restype = wintypes.BOOL
    u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    u32.SendInput.restype = wintypes.UINT
    u32.GetAsyncKeyState.argtypes = [ctypes.c_int]  # Read-only modifier check before every Esc
    u32.GetAsyncKeyState.restype = ctypes.c_short
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u32.EnumChildWindows.argtypes = [wintypes.HWND, callback, wintypes.LPARAM]
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
    gdi.CreateRoundRectRgn.restype = wintypes.HANDLE
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    return u32, gdi, callback


class RAWINPUTDEVICE(ctypes.Structure):
    """One Raw Input registration entry (winuser.h)."""
    _fields_ = [("usUsagePage", ctypes.c_ushort), ("usUsage", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("hwndTarget", ctypes.c_void_p)]


RAW_USAGES = ((0x01, 0x02), (0x01, 0x06))  # Generic desktop mouse, keyboard
RIDEV_REMOVE = 0x01  # Never RIDEV_INPUTSINK/EXINPUTSINK/NOLEGACY


def _raw_devices(flags, hwnd):
    devices = (RAWINPUTDEVICE * len(RAW_USAGES))()
    for device, (page, usage) in zip(devices, RAW_USAGES):
        device.usUsagePage, device.usUsage, device.dwFlags, device.hwndTarget = page, usage, flags, hwnd
    return devices


class KEYBDINPUT(ctypes.Structure):
    """One keyboard event for SendInput (winuser.h)."""
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):  # Only sizes the INPUT union correctly
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


INPUT_KEYBOARD, VK_ESCAPE, KEYEVENTF_KEYUP = 1, 0x1B, 0x02
MODIFIER_VKS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, left Win, right Win
MODIFIER_WAIT_S = 1.0  # How long the host waits for them to be released before an Esc
HANDBACK_WAIT_S = 0.3  # How long the host waits for its foreground hand-back to land
REVEAL_SETTLE_S = 0.05  # Fixed wait after the paint flag, before reveal (a probe: 0 of 50 black)


def _esc_press():
    """One Esc press (down + up) as a SendInput array; the only key Backpost ever sends."""
    events = (INPUT * 2)()
    for event, flags in zip(events, (0, KEYEVENTF_KEYUP)):
        event.type, event.ki.wVk, event.ki.dwFlags = INPUT_KEYBOARD, VK_ESCAPE, flags
    return events


FOCUS_HINT = "Press Esc in Rocket League first, then click"  # b2: on every open where Windows refuses the focus
# (RL reads the mouse in the background unless its own menu is open)
ESC_HINT = "Press Esc to close"  # A refused open whose Esc hotkey is registered (Esc closes the sheet then)
ESC_CLOSE = {"op": "esc_close"}  # The Esc hotkey thread's close request on the ops queue; never from stdin (not in OPS)
WM_HOTKEY, WM_ESC_KEY = 0x0312, 0x8000 + 31  # WM_APP + 31: (un)register the Esc hotkey (wParam 1 / 0)
ESC_HOTKEY_ID, MOD_NOREPEAT = 0x0B75, 0x4000
ESC_ACK_S = 0.3  # How long the host waits for the Esc hotkey thread to (un)register


def _hotkey_api():
    """Own user32/kernel32 handles for the Esc hotkey thread (RegisterHotKey binds to the calling thread)."""
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    u32.RegisterHotKey.restype = wintypes.BOOL
    u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.UnregisterHotKey.restype = wintypes.BOOL
    u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    u32.GetMessageW.restype = wintypes.BOOL
    u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                 wintypes.UINT]
    u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostThreadMessageW.restype = wintypes.BOOL
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentThreadId.restype = wintypes.DWORD
    return u32, k32


class _EscKey:
    """One global Esc hotkey (RegisterHotKey, no modifier, MOD_NOREPEAT), held only while an open sheet has
    no focus (Windows refused it), so Esc still closes that sheet. A thread of its own owns the registration and its
    message loop; set() posts the wanted state and waits for the thread's answer. A press unregisters at once (the
    next Esc goes to the other apps again) and then calls `on_press` on this thread. No input injection, no
    thread-input sharing."""

    def __init__(self, on_press, api=None):
        self.on_press = on_press
        self.held = False
        self._api = api
        self._u32 = None
        self._tid = None
        self._ready = threading.Event()
        self._ack = threading.Event()
        self._set_lock = threading.Lock()

    def start(self, wait=2.0):
        threading.Thread(target=self._loop, name="debriefwin-esc", daemon=True).start()
        self._ready.wait(wait)
        return self

    def _loop(self):
        from ctypes import wintypes
        try:
            u32, k32 = self._api or _hotkey_api()
            msg = wintypes.MSG()
            u32.PeekMessageW(ctypes.byref(msg), None, 0x400, 0x400, 0)  # create the thread's queue first
            self._u32, self._tid = u32, k32.GetCurrentThreadId()
        except Exception as exc:
            warn("debrief", exc, "esc hotkey thread")
            return
        finally:
            self._ready.set()
        try:
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_ESC_KEY:
                    self._apply(u32, bool(msg.wParam))
                    self._ack.set()
                elif msg.message == WM_HOTKEY and msg.wParam == ESC_HOTKEY_ID and self.held:
                    self._apply(u32, False)
                    self.on_press()
        except Exception as exc:
            warn("debrief", exc, "esc hotkey loop")
        finally:
            self._apply(u32, False)

    def _apply(self, u32, on):
        try:
            if on and not self.held:
                self.held = bool(u32.RegisterHotKey(None, ESC_HOTKEY_ID, MOD_NOREPEAT, VK_ESCAPE))
            elif not on and self.held:
                self.held = False
                u32.UnregisterHotKey(None, ESC_HOTKEY_ID)
        except Exception as exc:
            warn("debrief", exc, "esc hotkey register")

    def set(self, on) -> bool:
        """Register (True) or unregister (False) the Esc hotkey; returns whether it is held afterwards. Waits up to
        ESC_ACK_S for the thread, so an unregister lands before the host's own resume Esc. Never raises."""
        if self._tid is None or self._u32 is None:
            return False
        if bool(on) == self.held:
            return self.held
        with self._set_lock:
            self._ack.clear()
            try:
                if not self._u32.PostThreadMessageW(self._tid, WM_ESC_KEY, int(bool(on)), 0):
                    return self.held
            except Exception as exc:
                warn("debrief", exc, "esc hotkey post")
                return self.held
            self._ack.wait(ESC_ACK_S)
            return self.held
CLOSE_REASONS = ("esc", "key", "outside")  # The owner's own closes: Esc (and the sheet's Close), a key, a click
BLUR = "blur"  # The page lost the focus; never a close (the sheet stays until the owner closes it)
WAKE = {"op": "wake"}  # Put on the ops queue so the run loop re-reads island_blur; never dispatched
PAGE_REASONS = CLOSE_REASONS + (BLUR,)


class _PageApi:
    """The calls the debrief page can make (pywebview js_api): ask the host to close the sheet."""

    def __init__(self, host):
        self._host = host

    def page_close(self, reason):
        self._host.page_close(reason)


NAV_LOG_MAX = 20  # Blocked-navigation lines per host process (one line each; a page in a loop cannot flood the log)


def _page_uri() -> str:
    return (Path(__file__).parent / "static" / "debrief" / "debrief.html").resolve().as_uri()


def same_page(uri, page_uri) -> bool:
    """`uri` is the overlay page itself (any fragment: the surface name rides there). Compared without the
    fragment, percent-decoded and case-folded (a Windows path); anything else, a query string included, is not it."""
    from urllib.parse import unquote
    return unquote(str(uri).split("#", 1)[0]).casefold() == unquote(str(page_uri).split("#", 1)[0]).casefold()


class _PageError(Exception):
    """A debrief page did not run a script or did not paint; the surface stays hidden, the host keeps running."""


@dataclass
class _Arrival:
    rect: tuple[int, int, int, int]
    alpha: int = 0


class _Host:
    broken = frozenset()  # Surfaces whose page failed a script; replaced per instance, cleared by a good load
    unpainted = frozenset()  # Surfaces whose last reveal did not paint (logged once, retried, not broken)
    want_pill = False  # The last surface op asked for the pill (a failed paint is retried while it holds)
    RETRY_S = 1.0  # An unpainted pill is retried on the next op or after this long without one
    LOAD_S = 30  # Seconds WebView2 gets to load all three pages (15 s was short under load)
    focused = False  # The open sheet holds (or is taking) the foreground; no WS_EX_NOACTIVATE then
    raw_registered = False  # Raw Input is registered with the focused sheet as target (removed on close)
    rl_hwnd = None  # Rocket League's window, handed the foreground back when the sheet closes
    paused_rl = False  # This host's Esc opened RL's pause menu for the open sheet (resumed on close)
    rl_paused_now = False  # The latest Free Play pause state (controller `rl` op), for page closes
    held_vk = None  # The key _modifiers_up last read down (None: all up)
    open_other = False  # rl_hwnd is another app's window (in front at the chord), not Rocket League's
    resume_owed = False  # A close found another window in front; RL is resumed once it is back
    island_blur = False  # The focused sheet lost the focus and stays open; refocus it once RL is back
    ISLAND_POLL_S = 0.25  # How often the run loop looks for the island's end
    esc_key = None  # The _EscKey (main() starts it); None: no Esc hotkey (a refused sheet closes by the chord or its Close)
    _op_lock = threading.RLock()  # page_close (pywebview's bridge thread) and dispatch (run loop) in turn

    def __init__(self):
        self.u32, self.gdi, self.child_callback = _native_api()
        self.windows = {}
        self.loaded = {name: threading.Event() for name in SURFACES}
        self.ops = queue.Queue()
        self.stopped = threading.Event()
        self.exit_code = EXIT_QUIT
        self._lock = threading.Lock()
        self.monitor = (0, 0, self.u32.GetSystemMetrics(0), self.u32.GetSystemMetrics(1))
        self.pill_box = PILL_ANALYSING
        self.lobby_box = LOBBY  # Its height follows the drawn card
        self.payload = None
        self.visible = set()
        self.interactive = False  # The open sheet takes the mouse; and the focus (focused)
        self.native_ex = {}  # Each WebView2 child's own extended style, as first seen
        self.backed = set()  # Windows whose host form is already black
        self.started = time.monotonic()  # The host ready line counts from here

    def request_close(self, code):
        with self._lock:
            if not self.stopped.is_set():
                self.exit_code = code
                self.stopped.set()
        self.ops.put(None)

    def create(self, webview):
        page = Path(__file__).parent / "static" / "debrief" / "debrief.html"
        dpi = self.u32.GetDpiForSystem() / 96 or 1
        for name, box in (("pill", PILL_ANALYSING), ("sheet", SHEET), ("lobby", LOBBY)):
            x, y, width, height = (lobby_place if name == "lobby" else place)(box, self.monitor)
            window = webview.create_window(
                _title(name), page.resolve().as_uri() + f"#surface={name}",
                x=round(x / dpi), y=round(y / dpi), width=round(width / dpi), height=round(height / dpi),
                hidden=True, frameless=True, easy_drag=False, focus=False, min_size=(0, 0),
                on_top=False, transparent=True, background_color="#000000", js_api=_PageApi(self),
                text_select=True)  # pywebview's no-select <style> breaks the CSP; debrief.css sets the rule
            window.events.loaded += self.loaded[name].set
            window.events.closed += lambda: self.request_close(EXIT_QUIT)
            self.windows[name] = window

    def _styles(self, name, rect):
        window = self.windows[name]
        _set_activatable(window, False)
        hwnd = _hwnd(window)
        self._exclude_from_capture(hwnd)
        # Only the sheet, only while open, drops WS_EX_TRANSPARENT and is enabled (mouse input).
        # While it holds the focus it also drops WS_EX_NOACTIVATE; otherwise (pill, refused focus)
        # WS_EX_NOACTIVATE stays, so a click never takes the foreground or the keyboard focus.
        mouse = name == "sheet" and self.interactive
        focus = mouse and self.focused
        drop = (0x20 if mouse else 0) | (WS_EX_NOACTIVATE if focus else 0)
        want = EX_STYLE & ~drop
        ex = self.u32.GetWindowLongPtrW(hwnd, -20)
        self.u32.SetWindowLongPtrW(hwnd, -20, (ex | want) & ~0x40000 & ~drop)
        if (self.u32.GetWindowLongPtrW(hwnd, -20) & EX_STYLE) != want:
            raise OSError("non-activating styles unavailable")

        def child_style(child, _):
            # The mouse sheet keeps each child's own WS_EX_TRANSPARENT. WebView2's "Intermediate D3D Window"
            # and pywebview's transparent panel are created with it; stripping it left the 4K sheet an empty frame
            # (only the panel's edge strip painted) whenever the sheet opened interactive.
            native = self.native_ex.setdefault(child, self.u32.GetWindowLongPtrW(child, -20))
            self.u32.SetWindowLongPtrW(child, -20, native | 0x08000000 if mouse else native | 0x20 | 0x08000000)
            return True

        self.u32.EnumChildWindows(hwnd, self.child_callback(child_style), 0)
        radius = round((8 if name == "sheet" else 12) * self.monitor[3] / 1080)  # Match the CSS corners at the monitor scale.
        region = self.gdi.CreateRoundRectRgn(0, 0, rect[2] + 1, rect[3] + 1, radius * 2, radius * 2)
        if not region:
            raise OSError("rounded region unavailable")
        if not self.u32.SetWindowRgn(hwnd, region, True):
            self.gdi.DeleteObject(region)
            raise OSError("rounded region failed")
        self.u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0200)
        if mouse:
            self.u32.EnableWindow(hwnd, True)
        return hwnd

    def _exclude_from_capture(self, hwnd):
        """WDA_EXCLUDEFROMCAPTURE once per host window, so a screen capture never shows the pill, sheet or lobby;
        a failure logs one line. Dev switch for live-test recordings: BACKPOST_CAPTURE_OVERLAY=1 (read per call) skips
        it, so the overlay then also shows in a screen recording."""
        global _capture_allowed_logged
        if os.environ.get("BACKPOST_CAPTURE_OVERLAY") == "1":
            if not _capture_allowed_logged:
                _capture_allowed_logged = True
                print("debrief: capture allowed (BACKPOST_CAPTURE_OVERLAY)", flush=True)
            return
        done = self.__dict__.setdefault("_excluded", set())
        if hwnd in done:
            return
        done.add(hwnd)
        try:
            if self.u32.SetWindowDisplayAffinity(hwnd, 0x11):
                return
            print(f"debrief: not excluded from screen capture (error {ctypes.get_last_error()})", flush=True)
        except Exception as exc:
            print(f"debrief: not excluded from screen capture ({type(exc).__name__})", flush=True)

    def _mouse(self, on):
        """The sheet host takes the mouse (on) or is click-through and disabled again (off, at once)."""
        on = bool(on)
        if on == self.interactive:
            return
        self.interactive = on
        if not on and self.loaded["sheet"].is_set():
            with self._lock:
                self._styles("sheet", self._rect("sheet"))

    def _rl_in_front(self):
        """Rocket League's main window is the foreground window (overlay.rl_main_front, the rule the engine's resume nudge uses too); an error counts as not in front."""
        try:
            from backpost import overlay
            return overlay.rl_main_front(self.u32)
        except Exception as exc:
            warn("debrief", exc, "Rocket League front check", once="debriefwin-rl-front")
            return False

    def _send_esc(self):
        events = _esc_press()
        try:
            return self.u32.SendInput(len(events), events, ctypes.sizeof(INPUT)) == len(events)
        except Exception as exc:
            warn("debrief", exc, "esc send")
            return False

    def _modifiers_up(self, extra=()):
        """Wait (polling every 15 ms, at most MODIFIER_WAIT_S) until no modifier key is down, so an
        injected Esc never becomes Ctrl+Shift+Esc or Alt+Esc. Only reads key state; an error counts as not down.
        `extra` keys (the resume passes Esc) must be up too; on a timeout `held_vk` names the key last down."""
        deadline = time.monotonic() + MODIFIER_WAIT_S
        while True:
            down = None
            for vk in MODIFIER_VKS + tuple(extra):
                try:
                    if self.u32.GetAsyncKeyState(vk) & 0x8000:
                        down = vk
                        break
                except Exception as exc:
                    warn("debrief", exc, "modifier state")
            self.held_vk = down
            if down is None:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.015)

    def _pause_rl(self):
        """The sheet opens over active, unpaused Free Play: one Esc press to Rocket League
        (only if it is in front) opens its pause menu, which takes the clicks; sent before the focus attempt.
        Never while a modifier of the chord is still down."""
        if not self._modifiers_up():
            print("debrief: rl pause skipped (modifier held)", flush=True)
            return False
        if not self._rl_in_front():
            print("debrief: rl pause skipped (rl not in front)", flush=True)
            return False
        if not self._send_esc():
            print("debrief: rl pause failed", flush=True)
            return False
        self.paused_rl = True
        print("debrief: rl paused", flush=True)
        return True

    def _resume_rl(self, paused):
        """On every sheet close, after the foreground went back to Rocket League: if this host
        paused it and Free Play is still paused, one Esc press closes RL's menu. The owner already resumed: none."""
        if not self.paused_rl:
            return
        self.paused_rl = False
        if not self._rl_in_front():
            self._owe_resume()
            return
        if paused is not True:
            print("debrief: rl resume skipped (rl not paused)", flush=True)
            return
        if not self._modifiers_up((VK_ESCAPE,)):
            if self.held_vk == VK_ESCAPE:  # A synthetic Esc now would be a repeat; the `rl` nudge resumes later
                self.resume_owed = True
                print("debrief: rl resume skipped (esc held)", flush=True)
                return
            print("debrief: rl resume skipped (modifier held)", flush=True)
            return
        if not self._rl_in_front():
            self._owe_resume()
            return
        if self._send_esc():
            print("debrief: rl resumed", flush=True)
        else:
            print("debrief: rl resume failed", flush=True)

    def _owe_resume(self):
        """No Esc while another window is in front; the engine sends `rl` resume once RL is back."""
        self.resume_owed = True
        print("debrief: rl resume deferred (rl not in front)", flush=True)

    def _resume_owed_sheet_failed(self, msg):
        """A re-shown sheet that could not show must not hold an owed Free Play resume."""
        if not self.resume_owed:
            return
        self.resume_owed = False
        if msg.get("pause_rl") is True:
            print("debrief: rl resume skipped (rl not paused)", flush=True)
            return
        self.paused_rl = True
        self._resume_rl(self.rl_paused_now)

    def _restore_focus(self, hwnd) -> bool:
        """When Windows refuses SetForegroundWindow (as after a controller button), minimize and restore the sheet
        window (SW_SHOWMINNOACTIVE, then SW_RESTORE) so Windows grants it the front and clicks stay off the game.
        Holds _lock on the run-loop thread around form.Invoke so the arrival thread cannot deadlock with the UI
        thread and SW_RESTORE cannot asynchronously overwrite the physical rect or leave WebView2's bounds stale."""
        try:
            from System import Action

            rect = self._rect("sheet")
            form = self.windows["sheet"].native

            def restore():
                self.u32.ShowWindow(hwnd, 7)
                self.u32.ShowWindow(hwnd, 9)
                self.u32.SetWindowPos(hwnd, -1, *rect, 0x0010 | 0x0040)

            with self._lock:
                form.Invoke(Action(restore))
            deadline = time.monotonic() + 0.15
            granted = self.u32.GetForegroundWindow() == hwnd
            while not granted and time.monotonic() < deadline:
                time.sleep(0.015)
                granted = self.u32.GetForegroundWindow() == hwnd
            if granted:
                focus_page = getattr(getattr(form, "webview", None), "focus_page", None)
                if callable(focus_page):
                    form.Invoke(Action(focus_page))
            return granted
        except Exception as exc:
            warn("debrief", exc, "focus restore")
            return False

    def _sync_report_focus_name(self):
        """Copy the report body's text group to the host panel's UI Automation name so screen readers announce the
        focused report part as with WebView2's own control. Never raises."""
        try:
            form = self.windows["sheet"].native
            view = getattr(form, "webview", None)
            setter = getattr(view, "set_accessible_name", None)
            if not callable(setter):
                return
            name = self.windows["sheet"].evaluate_js(
                "(() => { const n = document.getElementById('sbody') || document.activeElement; "
                "return n ? (n.innerText || '').replace(/\\s+/g, ' ').trim() : ''; })()"
            )
            if not isinstance(name, str):
                return
            from System import Action

            form.Invoke(Action(lambda: setter(name)))
        except Exception as exc:
            warn("debrief", exc, "report focus name", once="debriefwin-focus-name")

    def _take_focus(self, paused=False):
        """The freshly opened sheet becomes the foreground window, so the mouse and keys reach it and
        never Rocket League. When Windows refuses SetForegroundWindow (no input event, as after a controller
        button), minimize and restore the sheet once (_restore_focus) so Windows grants it the front. If Windows
        still refuses, the sheet stays open without the focus (WS_EX_NOACTIVATE back), with one hint line and one
        log line; never retried."""
        hwnd = _hwnd(self.windows["sheet"])
        # pywebview's on_activated puts WS_EX_NOACTIVATE back on an activated window without focus
        self.windows["sheet"].focus = True
        ret, err = None, 0
        try:
            ret = self.u32.SetForegroundWindow(hwnd)
            err = ctypes.get_last_error()  # The call's result names a refusal's cause
            granted = self.u32.GetForegroundWindow() == hwnd
            if ret and not granted:
                # The switch can land after SetForegroundWindow returns; wait up to 300 ms before judging it
                deadline = time.monotonic() + 0.3
                while not granted and time.monotonic() < deadline:
                    time.sleep(0.015)
                    granted = self.u32.GetForegroundWindow() == hwnd
        except Exception as exc:
            warn("debrief", exc, "focus take")
            granted = False
        try:
            ret = int(ret)
        except (TypeError, ValueError):  # silent: parse fallback: no return code
            ret = -1
        print(f"debrief: sheet focus call ret={ret} err={err}", flush=True)  # Before the counted lines
        if not granted:
            granted = self._restore_focus(hwnd)
        if granted:
            print("debrief: sheet focused", flush=True)
            self._raw_input(hwnd)
            return
        self.focused = False
        self.windows["sheet"].focus = False
        with self._lock:
            self._styles("sheet", self._rect("sheet"))
        print("debrief: sheet focus refused", flush=True)
        # The sheet without the focus cannot read Esc; the Esc hotkey closes it instead (after the pause Esc,
        # which went out before the focus attempt)
        esc = self._esc_arm(True)
        if not paused:  # RL's pause menu takes the clicks, no hint then
            self._js("sheet", "op", {"op": "hint", "text": ESC_HINT if esc else FOCUS_HINT})

    def _esc_arm(self, on) -> bool:
        """Hold (on) or drop the Esc hotkey; one line when it is taken or unavailable. Never raises."""
        key = self.esc_key
        if key is None:
            return False
        was = key.held
        try:
            held = bool(key.set(on))
        except Exception as exc:
            warn("debrief", exc, "esc hotkey")
            held = False
        if on:
            print("debrief: esc closes the sheet (no focus)" if held else "debrief: esc hotkey unavailable", flush=True)
        elif was and not held:
            print("debrief: esc hotkey released", flush=True)
        return held

    def esc_pressed(self):
        """Esc hotkey thread: Esc on an open sheet without the focus. The press gives this process the
        foreground right, so the hand-back runs here at once (before the key-up ends that right); the close itself
        runs on the run loop (ESC_CLOSE)."""
        self._esc_hand_back()
        self.ops.put(ESC_CLOSE)

    def _esc_hand_back(self):
        """The window in front before the open (rl_hwnd) gets the foreground back when it is not Rocket League
        and Rocket League took the front meanwhile; Rocket League is never forced to the front, and a window the
        owner chose since (neither of the two) keeps it. One line when it acts. Never raises."""
        try:
            target = self.rl_hwnd
            if not target or "sheet" not in self.visible or self.focused:
                return
            from backpost import opener, overlay  # looked up at call time
            rl = overlay.rl_main_window()
            if not rl or target == rl or self.u32.GetForegroundWindow() != rl:
                return
            ok = self.u32.SetForegroundWindow(target) or self.u32.GetForegroundWindow() == target
            print(f"debrief: focus back to {opener.front_words(opener.window_desc(target))}" if ok
                  else f"debrief: focus back refused ({opener.front_words(opener.window_desc(target))})", flush=True)
        except Exception as exc:
            warn("debrief", exc, "esc hand back")

    def _esc_close(self):
        """Run loop: the Esc hotkey closes the open sheet without the focus, as the page's Esc closes a
        focused one (back to the pill; the engine follows the hidden window)."""
        with self._op_lock:
            if "sheet" not in self.visible or self.focused or self.stopped.is_set():
                self._esc_arm(False)
                return
            self._log_sheet_close("esc key")
            self.island_blur = False
            self.want_pill = True
            self._js("sheet", "op", {"op": "hide"})
            self._give_back_focus()
            self._resume_rl(self.rl_paused_now)
            self._hide("sheet")
            self._mouse(False)
            if "pill" not in self.broken:
                self._show_or_log("pill")

    def _raw_input(self, hwnd):
        """The focused sheet registers Raw Input (mouse, keyboard; flags 0, so foreground only and the
        sheet keeps its normal mouse/keyboard messages) with itself as target. The keyboard is held back
        from Rocket League's background feed, and so is a click on the sheet: the window under the mouse is
        this process's own (debrief_view).
        WM_INPUT reaches the WinForms form, whose WndProc passes it to DefWindowProc. A failure
        logs one line; the sheet works as before."""
        devices = _raw_devices(0, hwnd)
        try:
            ok = self.u32.RegisterRawInputDevices(devices, len(devices), ctypes.sizeof(RAWINPUTDEVICE))
            error = ctypes.get_last_error()
        except Exception as exc:
            ok, error = False, type(exc).__name__
        if ok:
            self.raw_registered = True
            print("debrief: raw input registered", flush=True)
        else:
            print(f"debrief: raw input failed {error}", flush=True)

    def _raw_input_remove(self):
        """Every close path drops the registration (RIDEV_REMOVE, target NULL) before the foreground
        goes back to Rocket League; nothing to remove when the register failed or never ran."""
        if not self.raw_registered:
            return
        self.raw_registered = False
        devices = _raw_devices(RIDEV_REMOVE, None)
        try:
            if self.u32.RegisterRawInputDevices(devices, len(devices), ctypes.sizeof(RAWINPUTDEVICE)):
                print("debrief: raw input removed", flush=True)
                return
            error = ctypes.get_last_error()
        except Exception as exc:
            error = type(exc).__name__
        print(f"debrief: raw input remove failed {error}", flush=True)

    def _give_back_focus(self):
        """The sheet closes while it holds the focus: the foreground goes back to the window in front before the
        open (allowed: our process is in front): Rocket League, so the car drives at once, or the other app the
        owner was in at the chord, which is never left for Rocket League. Another app in front keeps it.
        A window of the host's own process tree (WebView2) counts as the host; a kept focus logs one line."""
        self._raw_input_remove()
        self._esc_arm(False)  # Before any resume Esc of the host's own
        if not self.focused:
            return
        self.focused = False
        self.windows["sheet"].focus = False
        try:
            from backpost import opener  # looked up at call time
            front, sheet = self.u32.GetForegroundWindow(), _hwnd(self.windows["sheet"])
            ours = front in (sheet, self.rl_hwnd) or opener.in_tree(opener.window_pid(front), os.getpid())
            if self.rl_hwnd and ours:
                self.u32.SetForegroundWindow(self.rl_hwnd)
                print(f"debrief: focus back to {opener.front_words(opener.window_desc(self.rl_hwnd))}" if self.open_other
                      else "debrief: focus back to RL", flush=True)
                deadline = time.monotonic() + HANDBACK_WAIT_S  # The hand-back is async; wait, read-only
                while self.u32.GetForegroundWindow() != self.rl_hwnd and time.monotonic() < deadline:
                    time.sleep(0.015)
            elif not ours:
                print(f"debrief: focus kept by {opener.front_words(opener.window_desc(front))}", flush=True)
        except Exception as exc:
            warn("debrief", exc, "focus give back")

    def _open_front(self, front):
        """The window the focus goes back to on close = the window in front at the engine's chord press
        (the sheet op's `front`, when it is a window and not one of ours), else _rl_window()."""
        self.open_other = False
        try:
            if type(front) is int and front > 0 and front not in {_hwnd(w) for w in self.windows.values()}:
                from backpost import overlay  # looked up at call time
                self.open_other = front != overlay.rl_main_window()  # another app was in front at the chord
                return front
        except Exception as exc:
            warn("debrief", exc, "open front", once="debriefwin-open-front")
        return self._rl_window()

    def _rl_window(self):
        """Rocket League's window = the foreground window when the sheet opens (not one of ours),
        else RocketLeague.exe's main window."""
        try:
            front = self.u32.GetForegroundWindow()
            ours = {_hwnd(window) for window in self.windows.values()}
            if front and front not in ours:
                return front
            from backpost import overlay
            return overlay.rl_main_window()
        except Exception as exc:
            warn("debrief", exc, "Rocket League window", once="debriefwin-rl-window")
            return None

    def page_close(self, reason):
        """The page (via pywebview's bridge): Esc (or the sheet's Close), a driving key or a click outside the card
        closes the open sheet; the host goes back to the pill by itself and hands the foreground back to Rocket
        League. The controller is not told (it follows the hidden window). A blur never closes it: the sheet
        stays, nothing is handed back, and the run loop refocuses it once Rocket League is back in front (the engine
        hides it while another app holds the front). A sheet Windows refused the focus still takes the mouse, so its
        Close works as well; the front is not the host's to hand back then. Every call logs one line with its reason
        and what is in front (_front_desc)."""
        if reason not in PAGE_REASONS:
            return
        with self._op_lock:
            if "sheet" not in self.visible or self.stopped.is_set() or (reason == BLUR and not self.focused):
                return
            island = self._shell_island_front() if self.focused and reason in ("outside", BLUR) else None
            if island or reason == BLUR:
                # A Windows shell island (taskbar flyout, Task View) or any other window took the focus: the
                # sheet stays open, nothing is handed back; the run loop refocuses it once Rocket League is back
                self.island_blur = True
                # Wake the run loop, which may be blocked with no timeout (no op due): it then polls for
                # Rocket League in front (island_step); without this the sheet waited for the next engine op
                # (a replica run: never refocused after the shell windows)
                self.ops.put(WAKE)
                print(f"debrief: blur ignored (shell island {island})" if island
                      else f"debrief: blur kept the sheet (front {self._front_desc()})", flush=True)
                return
            print(f"debrief: page close ({reason}) front {self._front_desc()}", flush=True)
            self.island_blur = False
            self.want_pill = True
            self._js("sheet", "op", {"op": "hide"})
            self._give_back_focus()
            self._resume_rl(self.rl_paused_now)
            self._hide("sheet")
            self._mouse(False)
            if "pill" not in self.broken:
                self._show_or_log("pill")

    def _shell_island_front(self):
        """The window class of the foreground window when it is a shell island
        (overlay.is_shell_island), else None. Never raises."""
        try:
            from backpost import opener, overlay  # looked up at call time
            desc = opener.foreground_desc()
            if overlay.is_shell_island(desc):
                return desc.split(" ", 1)[1].strip() if " " in desc else desc
        except Exception as exc:
            warn("debrief", exc, "shell island check", once="debriefwin-shell-island")
        return None

    def _front_desc(self) -> str:
        """The foreground window for a log line (opener.front_words); "unknown" when it cannot be read."""
        try:
            from backpost import opener  # looked up at call time
            return opener.front_words(opener.foreground_desc()) or "unknown"
        except Exception as exc:
            warn("debrief", exc, "front window", once="debriefwin-front-desc")
            return "unknown"

    def _log_sheet_close(self, reason):
        """One line for every host-side close of a shown sheet, with its reason."""
        if "sheet" in self.visible:
            print(f"debrief: sheet closed ({reason})", flush=True)

    def island_step(self):
        """After a kept blur (a shell island or another window took the focus), the first poll with Rocket
        League's main window in front gives the open sheet the foreground once (one line either way; a refusal
        keeps the sheet open). While another window is in front it waits; a sheet hidden meanwhile (the engine
        hides it for another app, the owner closes it) ends the episode."""
        with self._op_lock:
            if not self.island_blur:
                return
            if "sheet" not in self.visible or not self.focused or self.stopped.is_set():
                self.island_blur = False
                return
            if self._shell_island_front() or not self._rl_in_front():
                return
            self.island_blur = False
            hwnd = _hwnd(self.windows["sheet"])
            try:
                self.u32.SetForegroundWindow(hwnd)
                deadline = time.monotonic() + 0.3  # The switch can land after SetForegroundWindow returns
                granted = self.u32.GetForegroundWindow() == hwnd
                while not granted and time.monotonic() < deadline:
                    time.sleep(0.015)
                    granted = self.u32.GetForegroundWindow() == hwnd
            except Exception as exc:
                warn("debrief", exc, "island step", once="debriefwin-island-step")
                granted = False
            print("debrief: sheet focused (shell island gone)" if granted
                  else "debrief: sheet focus refused (shell island gone)", flush=True)

    def _lock_navigation(self, name):
        """The window stays on debrief.html. A top-level navigation to anything else is
        cancelled, every frame navigation is cancelled (the page has no frame), and a new-window request is marked
        handled and opens nothing (main() also turns off pywebview's open-in-the-browser for it). Each block logs one
        line. The handlers are added on the form's thread, after the page loaded. A host without the WebView2
        objects (or a failing hookup) logs one line and runs on: the page's content security policy still stands."""
        try:
            from System import Action

            form = self.windows[name].native
            page = _page_uri()

            def starting(sender, args):
                uri = str(args.Uri)
                if not same_page(uri, page):
                    args.Cancel = True
                    self._nav_blocked(name, "navigation", uri)

            def frame(sender, args):
                args.Cancel = True
                self._nav_blocked(name, "frame", str(args.Uri))

            def new_window(sender, args):
                args.Handled = True
                self._nav_blocked(name, "new window", str(args.Uri))

            def hook():
                core = form.webview.CoreWebView2  # read on the form's thread: WebView2 refuses any other
                core.NavigationStarting += starting
                core.FrameNavigationStarting += frame
                core.NewWindowRequested += new_window

            form.Invoke(Action(hook))
        except Exception as exc:
            print(f"debrief: navigation lock unavailable ({name}): {type(exc).__name__}", flush=True)

    def _nav_blocked(self, name, kind, uri):
        """One line per blocked navigation, NAV_LOG_MAX per process. The line names the target without its query
        string or fragment, cut to 120 characters."""
        count = self.__dict__.get("_nav_logged", 0)
        if count >= NAV_LOG_MAX:
            return
        self._nav_logged = count + 1
        target = str(uri).split("#", 1)[0].split("?", 1)[0][:120]
        print(f"debrief: navigation blocked ({name}, {kind}): {target}", flush=True)

    def _rect(self, name):
        if name == "lobby":  # Never under scale 1, centred (debrief_ui.lobby_place)
            return lobby_place(getattr(self, "lobby_box", LOBBY), self.monitor)
        return place(self.pill_box if name == "pill" else SHEET, self.monitor)

    def _card_rect(self, name, rect):
        """The pill window takes the shown card's height (the overlay host (ui/src/overlay-host.ts) backpost.card(), stage px), so the window is
        never taller than its card: the strip below a shorter card showed the host's light window background (the
        live ready pill without a Next line sat in the 214 px box under a 178 px card)."""
        if name not in ("pill", "lobby"):
            return rect
        try:
            height = self.windows[name].evaluate_js("window.backpost && window.backpost.card ? window.backpost.card() : null")
        except Exception as exc:
            warn("debrief", exc, "card size", once="debriefwin-card-rect")
            return rect
        if type(height) not in (int, float) or not 40 <= height <= (400 if name == "pill" else 900):
            return rect
        if name == "lobby":  # The lobby card's height on the 1920 x 1080 stage
            x, y, width, _ = self.lobby_box
            self.lobby_box = (x, y, width, height)
            return lobby_place(self.lobby_box, self.monitor)
        x, y, width, _ = self.pill_box
        self.pill_box = (x, y, width, height)
        return place(self.pill_box, self.monitor)

    def _dark_backing(self, name):
        """The host form behind the transparent page is black, never WinForms' light default (SystemColors
        Control), for every host window. Once per window, on the form's thread."""
        backed = getattr(self, "backed", set())
        if name in backed:
            return
        self.backed = backed | {name}
        try:
            from System import Action
            from System.Drawing import Color

            form = self.windows[name].native

            def black():
                form.BackColor = Color.Black

            form.Invoke(Action(black))
        except Exception as exc:
            warn("debrief", exc, "dark backing")

    @cached_property
    def _arrivals(self) -> dict[str, _Arrival]:
        return {}

    def _arrival_curve(self, name):
        # The page samples its motion tokens once, after the final paint. Missing motion
        # support must not keep a usable report off screen.
        try:
            curve = self.windows[name].evaluate_js("window.__arrival()")
        except Exception as exc:
            warn("debrief", exc, "arrival timing", once="debriefwin-arrival")
            return None
        if (isinstance(curve, list) and 2 <= len(curve) <= 1001 and curve[0] == 0 and curve[-1] == 255
                and all(type(a) is int and 0 <= a <= 255 for a in curve)):
            return curve
        return None

    def _arrive(self, name, hwnd, rect, curve):
        # Called under _lock. A hide, replacement or exit revokes this specific reveal
        # under the same lock, even if the same HWND is already visible again at the next tick.
        arrival = self._arrivals[name] = _Arrival(rect)
        x, y = rect[:2]
        rise = 4 * self.monitor[3] / 1080  # Stage pixels, like the window corners.

        def animate():
            start = time.perf_counter()
            offset = 0
            try:
                while not self.stopped.is_set():
                    with self._lock:
                        if self.stopped.is_set() or self._arrivals.get(name) is not arrival:
                            return
                        elapsed = (time.perf_counter() - start) * 1000
                        alpha = curve[min(round(elapsed), len(curve) - 1)]
                        shift = round(rise * (1 - alpha / 255))
                        if shift != offset:
                            # SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE: keep the fitted
                            # region and the existing keyboard and foreground owner.
                            if not self.u32.SetWindowPos(hwnd, 0, x, y + shift, 0, 0, 0x15):
                                raise OSError("surface movement failed")
                            offset = shift
                        if alpha != arrival.alpha:
                            if not self.u32.SetLayeredWindowAttributes(hwnd, 0, alpha, 2):
                                raise OSError("surface alpha unavailable")
                            arrival.alpha = alpha
                        if alpha == 255:
                            del self._arrivals[name]
                            return
                    self.stopped.wait(min(.016, (len(curve) - 1 - elapsed) / 1000))
            except Exception as exc:
                warn("debrief", exc, "window arrival")
                self.request_close(EXIT_WINDOW_FAULT)

        threading.Thread(target=animate, name=f"{name}-arrival", daemon=True).start()

    def _hide(self, name):
        with self._lock:
            self._arrivals.pop(name, None)
            self.u32.ShowWindow(_hwnd(self.windows[name]), 0)
            self.visible.discard(name)

    def _fade_out(self, name, fade_ms, clock=time.monotonic):
        """A shown window's alpha falls linearly to 0 over `fade_ms` (the same LWA_ALPHA call the reveal
        uses, so it works on the click-through layered window), then the window hides; a window not on screen, or no
        fade, hides at once. The next reveal sets the alpha again (0 until painted, then 255)."""
        if fade_ms > 0 and name in self.visible:
            hwnd, total = _hwnd(self.windows[name]), fade_ms / 1000
            with self._lock:
                arrival = self._arrivals.pop(name, None)
                initial = arrival.alpha if arrival else 255
            end = clock() + total
            while not self.stopped.is_set():
                left = end - clock()
                if left <= 0:
                    break
                with self._lock:
                    self.u32.SetLayeredWindowAttributes(hwnd, 0, max(0, min(255, round(initial * left / total))), 2)
                self.stopped.wait(min(LOBBY_FADE_STEP_S, left))
            with self._lock:
                self.u32.SetLayeredWindowAttributes(hwnd, 0, 0, 2)
        self._hide(name)

    def _js(self, name, method, value) -> bool:
        """Run one page call; a failing page is logged once (`debrief:` reaches the engine log) and marked
        broken instead of ending the host. A good load clears the mark."""
        try:
            self.windows[name].evaluate_js(f"window.backpost.{method}({json.dumps(value, ensure_ascii=True, allow_nan=False)});true")
        except Exception as exc:
            self._page_failed(name, f"{method} {value.get('op', '') if method == 'op' else 'payload'}".strip(), exc)
            return False
        if method == "load":
            self.broken = self.broken - {name}
        return name not in self.broken

    def _page_failed(self, name, what, exc):
        if name not in self.broken:
            print(f"debrief: {name} page failed ({what}): {type(exc).__name__}: {str(exc)[:200]}", flush=True)
        self.broken = self.broken | {name}

    def _overflow(self, name):
        """Guard: the overlay host (ui/src/overlay-host.ts) leaves "debrief: overflow <list>" when text still overflows after fit(); log it once."""
        try:
            line = self.windows[name].evaluate_js(
                "(() => { const l = window.__overflow || ''; window.__overflow = ''; return l; })()")
        except Exception as exc:
            warn("debrief", exc, "overflow read", once="debriefwin-overflow")
            return
        if isinstance(line, str) and line:
            for one in line.split("\n"):
                print(f"{one} ({name})", flush=True)

    def _reveal(self, name):
        self._dark_backing(name)
        rect = self._card_rect(name, self._rect(name))
        already_visible = name in self.visible
        deadline = time.monotonic() + 3  # One limit for every paint wait of this reveal

        def painted_after_placement():
            """A placement can resize the window, and a frame chain the page started earlier (hidden, or at the
            old size) may already have set the flag. The page restarts its chain (the overlay host (ui/src/overlay-host.ts) window.__repaint);
            the host then waits for the flag. Never called while the lock is held."""
            try:
                armed = self.windows[name].evaluate_js(
                    "(typeof window.__repaint==='function')?(window.__repaint(),true):false")
            except Exception as exc:
                raise _PageError(f"paint re-arm failed: {type(exc).__name__}: {exc}") from exc
            if armed is not True:
                raise _PageError("paint re-arm unavailable")
            while not self.stopped.is_set():
                try:
                    painted = self.windows[name].evaluate_js("window.__painted===true")
                except Exception as exc:
                    raise _PageError(f"paint check failed: {type(exc).__name__}: {exc}") from exc
                if painted:
                    break
                if time.monotonic() >= deadline:
                    raise _PageError("surface did not paint in 3 s")
                self.stopped.wait(.016)

        if already_visible:
            with self._lock:
                active = self._arrivals.get(name)
                if active and active.rect != rect:
                    self._arrivals.pop(name)
            if active and active.rect == rect:
                # A lobby result can replace its loading text during the same arrival.
                self._overflow(name)
                return
        with self._lock:
            if self.stopped.is_set():
                return
            hwnd = self._styles(name, rect)
            if not already_visible:
                self.u32.SetLayeredWindowAttributes(hwnd, 0, 0, 2)
            # ShowWindow is deliberately native SW_SHOWNOACTIVATE; never pywebview.show/focus.
            self.u32.ShowWindow(hwnd, 4)
            if not self.u32.SetWindowPos(hwnd, -1, *rect, 0x10 | 0x40):
                raise OSError("surface placement failed")
            self._styles(name, rect)  # WinForms may drop styles when the form is mapped
        if not already_visible:
            painted_after_placement()
        fitted = self._card_rect(name, rect)  # The painted card (fonts loaded, fit() done) sizes the window
        if not already_visible and fitted != rect:
            with self._lock:  # The second placement of a hidden surface, then a paint at that size
                if self.stopped.is_set():
                    self.u32.ShowWindow(hwnd, 0)
                    return
                rect = fitted
                if not self.u32.SetWindowPos(hwnd, -1, *rect, 0x10 | 0x40):
                    raise OSError("surface placement failed")
            painted_after_placement()
        curve = None if already_visible else self._arrival_curve(name)
        if not already_visible:
            self.stopped.wait(REVEAL_SETTLE_S)  # Outside the 3 s paint limit; a stopped host hides below
        with self._lock:
            if self.stopped.is_set():
                self.u32.ShowWindow(hwnd, 0)
                return
            if fitted != rect:
                rect = fitted
                if not self.u32.SetWindowPos(hwnd, -1, *rect, 0x10 | 0x40):
                    raise OSError("surface placement failed")
            self._styles(name, rect)
            if curve:
                self._arrive(name, hwnd, rect, curve)
            elif not self.u32.SetLayeredWindowAttributes(hwnd, 0, 255, 2):
                raise OSError("surface alpha unavailable")
            self.visible.add(name)
        self._overflow(name)

    def _show_or_log(self, name) -> bool:
        """Reveal a surface; a page that does not paint is hidden again and logged, never shown empty.
        A paint failure is not a broken page: it is logged once per failing streak and the next op (or the
        run loop's retry tick) reveals the surface again, so one late paint never hides the pill for good."""
        try:
            self._reveal(name)
        except _PageError as exc:
            self._hide(name)
            if name not in self.unpainted:
                print(f"debrief: {name} page failed (reveal): {type(exc).__name__}: {str(exc)[:200]}", flush=True)
            self.unpainted = self.unpainted | {name}
            return False
        self.unpainted = self.unpainted - {name}
        return True

    def retry(self):
        """Reveal the pill again after a failed paint, while the pill is still wanted."""
        if self.want_pill and "pill" in self.unpainted and "pill" not in self.broken and not self.stopped.is_set():
            self._show_or_log("pill")

    def dispatch(self, msg):
        with self._op_lock:
            self._dispatch(msg)

    def _dispatch(self, msg):
        kind = msg["op"]
        if kind == "monitor":
            self.monitor = tuple(msg["rect"])
            for name in tuple(self.visible):
                self._reveal(name)
        elif kind == "payload":
            try:
                # read_text closes its handle before evaluate_js; atomic report replacement stays free.
                data = json.loads(Path(msg["path"]).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:  # logged, never dropped silently
                print(f"debriefwin: payload read failed: {msg['path']}: {type(exc).__name__}", flush=True)
                return
            if isinstance(data, dict):
                self.payload = data
                for name in ("pill", "sheet"):
                    self._js(name, "load", data)
                    if name in self.visible:
                        self._overflow(name)
                if "sheet" in self.visible:
                    self._sync_report_focus_name()
        elif kind == "chords":
            for name in ("pill", "sheet"):
                self._js(name, "op", msg)
        elif kind == "pill":
            self.want_pill = True
            self.pill_box = pill_box(msg["state"], self.payload)
            self._log_sheet_close("engine pill op")
            self._js("sheet", "op", {"op": "hide"})
            self._give_back_focus()
            self._resume_rl(self.rl_paused_now)
            self._hide("sheet")
            self._mouse(False)
            if self._js("pill", "op", msg):
                self._show_or_log("pill")
        elif kind == "sheet":
            self.want_pill = False
            ok = self._js("sheet", "op", msg)
            if msg["open"]:
                if not ok:  # Never an empty frame; the pill (if shown) stays, the failure is already logged
                    self._resume_owed_sheet_failed(msg)
                    return
                self.interactive = msg.get("interactive") is True  # applied by the reveal's style steps
                fresh = "sheet" not in self.visible
                if fresh and self.interactive:  # Open = focus (styles first, then the foreground)
                    self.rl_hwnd = self._open_front(msg.get("front"))
                    self.focused = True
                pill_was_visible = "pill" in self.visible
                self._hide("pill")
                if pill_was_visible:
                    # Its ring stops before the paint and focus waits, which its page would count as time on screen.
                    # Not the sheet op: the page would count the sheet as open until the next pill op, and a page
                    # close shows the pill before that op comes
                    self._js("pill", "op", {"op": "hide"})
                if not self._show_or_log("sheet"):
                    self.focused = False
                    self._hide("sheet")
                    self._mouse(False)
                    if pill_was_visible:
                        self.want_pill = True
                        self._show_or_log("pill")
                    self._resume_owed_sheet_failed(msg)
                elif fresh:
                    if msg.get("pause_rl") is True:
                        self.rl_paused_now = False  # pause_rl is only sent for unpaused Free Play
                        if self.resume_owed:
                            # pause_rl = Free Play runs unpaused, so the owner already closed RL's menu
                            self.resume_owed = False
                            print("debrief: rl resume skipped (rl not paused)", flush=True)
                        paused = self._pause_rl()  # design 1: before the focus
                    elif self.resume_owed:
                        # re-shown over Free Play paused before an away hide; the sheet carries the owed
                        # resume so any host close (even before the next overlay poll) resumes RL once.
                        self.resume_owed = False
                        self.paused_rl = True
                        paused = bool(self.rl_paused_now)
                    else:
                        self.rl_paused_now = False
                        paused = False
                    if self.focused:
                        self._sync_report_focus_name()
                        self._take_focus(paused)
            else:
                self._log_sheet_close("engine sheet op")
                self._give_back_focus()
                if "rl_paused" in msg:
                    self.rl_paused_now = msg["rl_paused"]
                self._resume_rl(msg.get("rl_paused", self.rl_paused_now))
                self._hide("sheet")
                self._mouse(False)
        elif kind == "hide":
            self._log_sheet_close("engine hide op")
            self.want_pill = False
            for name in ("pill", "sheet"):
                self._js(name, "op", msg)
            self._give_back_focus()  # Ctrl+Shift+F8 on the focused sheet hands the foreground back to RL
            if "rl_paused" in msg:
                self.rl_paused_now = msg["rl_paused"]
            self._resume_rl(msg.get("rl_paused", self.rl_paused_now))  # Then RL's menu closes
            for name in self.windows:
                if name != "lobby":  # The lobby follows its own op only
                    self._hide(name)
            self._mouse(False)
        elif kind == "rl":
            self.rl_paused_now = msg["paused"]  # Page closes resume RL by this state
            if msg.get("resume") is True and self.resume_owed:  # RL is back in front
                self.resume_owed = False
                self.paused_rl = True
                self._resume_rl(msg["paused"])
        elif kind == ESC_CLOSE["op"]:
            self._esc_close()
        elif kind == "pill_timer":  # The ring on the pill fills over the on-screen time left
            self._js("pill", "op", msg)
        elif kind == "lobby":  # Never the focus, never the mouse; shown over the game or hidden
            if not msg["open"]:
                self._fade_out("lobby", msg.get("fade_ms", 0))
            elif self._js("lobby", "load", msg["data"]):
                self._show_or_log("lobby")

    def run(self):
        try:
            deadline = time.monotonic() + self.LOAD_S
            for event in self.loaded.values():
                while not event.wait(.05):
                    if self.stopped.is_set():
                        return
                    if time.monotonic() >= deadline:
                        raise OSError("WebView2 did not load")
            for name, window in self.windows.items():
                if self.stopped.is_set():
                    return
                if window.evaluate_js("typeof window.backpost") != "object":
                    raise OSError(f"debrief page not loaded: {name}")
                _set_activatable(window, False)
                self._styles(name, self._rect(name))
                self._lock_navigation(name)
            # Every surface is loaded, styled and hidden; a pill op from here on is a show, not a start
            print(f"debrief: host ready {round((time.monotonic() - getattr(self, 'started', time.monotonic())) * 1000)} ms", flush=True)
            while not self.stopped.is_set():
                timeout = self.RETRY_S if self.want_pill and "pill" in self.unpainted else None
                if self.island_blur:  # Poll for the island's end
                    timeout = self.ISLAND_POLL_S if timeout is None else min(timeout, self.ISLAND_POLL_S)
                try:
                    msg = self.ops.get(timeout=timeout)
                except queue.Empty:  # silent: no message this tick: retry and island step
                    self.retry()
                    self.island_step()
                    continue
                if msg is None:
                    break
                if msg is WAKE:  # The loop picks its wait again (island_blur set on the page thread)
                    continue
                self.dispatch(msg)
                self.retry()  # Any later op retries a pill whose paint failed
        except Exception as exc:
            print(f"debriefwin: window fault: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            self.request_close(EXIT_WINDOW_FAULT)
        finally:
            try:
                self._log_sheet_close(f"host exit {self.exit_code}")
            except Exception as exc:
                warn("debrief", exc, "host exit cleanup")
            try:
                self._raw_input_remove()  # Host exit drops a live registration too
                self._esc_arm(False)  # and the Esc hotkey
            except Exception as exc:
                warn("debrief", exc, "host exit cleanup")
            for name, window in self.windows.items():
                try:
                    if self.loaded[name].is_set():
                        self._hide(name)
                    window.destroy()
                except Exception as exc:
                    warn("debrief", exc, "host exit cleanup")


QUIT_DRAIN_S = 1.0  # How long `quit` waits for the run loop to take the queued ops


def _read_stdin(host):
    try:
        sys.stdin.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):  # silent: no reconfigure on this stream: default encoding
        pass
    try:
        for line in sys.stdin:
            msg = parse_line(line)
            if msg is None:
                continue
            if msg["op"] == "quit":
                # Let the run loop take the ops already queued (a `hide` runs its normal raw-input remove and
                # focus give-back) before closing; bounded below the overlay's 1.5 s quit grace
                deadline = time.monotonic() + QUIT_DRAIN_S
                while not host.ops.empty() and not host.stopped.is_set() and time.monotonic() < deadline:
                    time.sleep(.02)
                host.request_close(EXIT_QUIT)
                return
            host.ops.put(msg)
    except (OSError, ValueError) as exc:
        warn("debrief", exc, "stdin read")
    host.request_close(EXIT_EOF)


def _watch_parent(host):
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x100000, False, os.getppid())  # SYNCHRONIZE, no parent mutation
    if not handle:
        host.request_close(EXIT_EOF)
        return
    try:
        while not host.stopped.wait(.25):
            if k32.WaitForSingleObject(handle, 0) == 0:
                host.request_close(EXIT_EOF)
                return
    finally:
        k32.CloseHandle(handle)


def _block_transparent_activation() -> bool:
    """Skip pywebview's transparent-window Show/Activate only when its source is exactly as expected."""
    try:
        import inspect
        import textwrap

        from webview.platforms import edgechromium

        src = textwrap.dedent(inspect.getsource(edgechromium.EdgeChrome.on_navigation_start))
        expected = ("def on_navigation_start(self, sender, args):\n"
                    "    if self.pywebview_window.transparent:\n"
                    "        self.form.Show()\n"
                    "        self.form.Activate()")
        if "\n".join(line.rstrip() for line in src.splitlines()) != expected:
            return False

        def on_navigation_start(self, sender, args):
            """Our hosts are shown only by the native SW_SHOWNOACTIVATE show step in _reveal."""
            pass

        edgechromium.EdgeChrome.on_navigation_start = on_navigation_start
    except Exception as exc:
        warn("debrief", exc, "activation patch")
        return False
    return True


def main(argv=None) -> int:
    # Before importing pywebview or creating any GUI object; all placement below is physical.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except OSError:  # silent: an inherited/already configured DPI context is valid
        pass  # an inherited/already configured DPI context is valid
    parser = argparse.ArgumentParser(prog="python -m backpost.debriefwin")
    parser.parse_args(argv)  # no options: an unknown argument still exits 2
    print(f"debrief: host started pid {os.getpid()}", flush=True)  # stdout is the engine log
    try:
        import webview  # lazy: importing the protocol parser never loads a GUI

        if not _block_activation_until_shown() or not _block_transparent_activation():
            return EXIT_NO_SAFE_WINDOW
        # A new-window request (window.open, a target=_blank link) never opens the system browser; pywebview
        # then loads the address in the same window, where the navigation lock cancels it and logs the line
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
        host = _Host()
        host.esc_key = _EscKey(host.esc_pressed).start()  # Idle until a sheet opens without the focus
        host.create(webview)
        threading.Thread(target=_read_stdin, args=(host,), name="debriefwin-stdin", daemon=True).start()
        threading.Thread(target=_watch_parent, args=(host,), name="debriefwin-parent", daemon=True).start()
        from backpost import replica_hook  # None (inert) unless BACKPOST_REPLICA=1, the replica sandbox
        hook = replica_hook.start_debrief(host.windows, lambda line: print(line, flush=True))
        from backpost import playback, webview_data
        data = webview_data.folder(playback.instance_dir(), webview_data.OVERLAY)
        try:
            webview.start(host.run, gui="edgechromium", storage_path=str(data))
        finally:
            if hook is not None:
                hook.stop()
        return host.exit_code
    except Exception as exc:
        print(f"debriefwin: window fault: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return EXIT_WINDOW_FAULT


if __name__ == "__main__":
    sys.exit(main())
