"""The app window's title bar, drawn by the page: the window subclass that gives the page's bar its native drag, Snap
and resize edges, and the WebView2 setting that reports the page's drag area. The window itself is backpost/app.py's."""
from __future__ import annotations

from backpost.logutil import warn


# The drawn title bar (docs/design-system/index.html 6.9.1), in CSS px (x the window's DPI scale)
TITLE_BAR_PX = 32
TITLE_CONTROL_PX = 44
TITLE_CONTROLS = 3


SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x2, 0x4, 0x10


def _window_is_normal(user32, hwnd: int) -> bool:
    """True when `hwnd` is neither minimized (IsIconic) nor maximized (IsZoomed)."""
    import ctypes
    if isinstance(user32, ctypes.CDLL):
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsZoomed.argtypes = [ctypes.c_void_p]
    h = ctypes.c_void_p(hwnd)
    return not bool(user32.IsIconic(h)) and not bool(user32.IsZoomed(h))


class _TitleBar:
    """A comctl32 window subclass on the WinForms form. WM_NCCALCSIZE keeps the side and
    bottom frame and moves the client top up to the window top (the frame thickness when maximized, so the client
    stays in the work area); WM_NCHITTEST answers HTCAPTION over the 32 px bar outside its three 44 px control cells
    (native drag, double-click maximize, Snap), HTTOP on the top resize strip, HTCLIENT elsewhere;
    DwmExtendFrameIntoClientArea keeps the DWM shadow and border. The ctypes callback lives as long as this object.
    The top resize band (SM_CYSIZEFRAME + SM_CXPADDEDBORDER at the window's DPI) answers HTTOP, with
    HTTOPLEFT / HTTOPRIGHT at its corners, while not maximized; the form keeps a top Padding of that band so the page
    (and its app-region: drag bar) starts below it and the form itself gets the band's hit test.
    A restored window keeps the place that Windows gives it (WM_WINDOWPOSCHANGED)."""

    HTCLIENT, HTCAPTION, HTTOP, HTTOPLEFT, HTTOPRIGHT = 1, 2, 12, 13, 14
    WM_SIZE, WM_NCCALCSIZE, WM_NCHITTEST, WM_NCDESTROY = 0x0005, 0x0083, 0x0084, 0x0082
    WM_EXITSIZEMOVE, WM_DPICHANGED, WM_WINDOWPOSCHANGED = 0x0232, 0x02E0, 0x0047
    SUBCLASS_ID = 0xC184

    def __init__(self, native, on_dpi_changed=None, on_exit_size_move=None, skip_suggested=None):
        import ctypes
        from ctypes import wintypes
        self._ct, self._wt = ctypes, wintypes
        self.native = native
        self.hwnd = native.Handle.ToInt64()
        self.zoom_factor: float = 1.0
        self._on_dpi_changed = on_dpi_changed
        self._on_exit_size_move = on_exit_size_move
        self._skip_suggested = skip_suggested
        u = self._user32 = ctypes.WinDLL("user32")  # own instances: argtypes stay local
        c = self._comctl = ctypes.WinDLL("comctl32")
        d = ctypes.WinDLL("dwmapi")
        vp, sz, ss = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ssize_t
        self.PROC = ctypes.WINFUNCTYPE(ss, vp, ctypes.c_uint, sz, ss, sz, sz)
        c.SetWindowSubclass.argtypes = [vp, self.PROC, sz, sz]
        c.SetWindowSubclass.restype = wintypes.BOOL
        c.RemoveWindowSubclass.argtypes = [vp, self.PROC, sz]
        c.DefSubclassProc.argtypes = [vp, ctypes.c_uint, sz, ss]
        c.DefSubclassProc.restype = ss
        u.IsZoomed.argtypes = u.GetDpiForWindow.argtypes = [vp]
        u.ScreenToClient.argtypes = [vp, ctypes.POINTER(wintypes.POINT)]
        u.GetClientRect.argtypes = u.GetWindowRect.argtypes = [vp, ctypes.POINTER(wintypes.RECT)]
        u.SetWindowPos.argtypes = [vp, vp, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]

        class MARGINS(ctypes.Structure):
            _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]

        self._normal = _window_is_normal(u, self.hwnd)
        self._proc = self.PROC(self._wndproc)
        if not c.SetWindowSubclass(vp(self.hwnd), self._proc, self.SUBCLASS_ID, 0):
            raise OSError("SetWindowSubclass failed")
        try:
            d.DwmExtendFrameIntoClientArea.argtypes = [vp, ctypes.POINTER(MARGINS)]
            d.DwmExtendFrameIntoClientArea(vp(self.hwnd), ctypes.byref(MARGINS(0, 0, 1, 0)))
        except Exception as exc:
            warn("app", exc, "title bar frame")
        # SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE: recalculate the frame now
        u.SetWindowPos(vp(self.hwnd), None, 0, 0, 0, 0, 0x0020 | 0x0002 | 0x0001 | 0x0004 | 0x0010)
        self._pad(vp(self.hwnd), not u.IsZoomed(vp(self.hwnd)))

    def _pad(self, hwnd, band: bool) -> None:
        """The top resize band stays the form's (Padding), never the page's; none when maximized."""
        try:
            from System.Windows.Forms import Padding
            top = self._frame(hwnd) if band else 0
            if self.native.Padding.Top != top:
                self.native.Padding = Padding(0, top, 0, 0)
        except Exception as exc:
            warn("app", exc, "title bar padding", once="app-title-pad")

    def _frame(self, hwnd) -> int:
        """The sizing frame plus padding at this window's DPI (the maximized overhang, the top resize strip)."""
        u = self._user32
        dpi = u.GetDpiForWindow(hwnd) or 96
        try:
            return u.GetSystemMetricsForDpi(33, dpi) + u.GetSystemMetricsForDpi(92, dpi)  # SM_CYFRAME, PADDEDBORDER
        except AttributeError:  # silent: pre-1607 Windows: system metrics at system DPI
            return u.GetSystemMetrics(33) + u.GetSystemMetrics(92)

    def _wndproc(self, hwnd, msg, wparam, lparam, _uid, _ref):
        ct, c = self._ct, self._comctl
        try:
            if msg == self.WM_NCCALCSIZE and wparam:
                rect = ct.cast(ct.c_void_p(lparam), ct.POINTER(self._wt.RECT)).contents
                top = rect.top
                result = c.DefSubclassProc(hwnd, msg, wparam, lparam)
                rect.top = top + (self._frame(hwnd) if self._user32.IsZoomed(hwnd) else 0)
                return result
            if msg == self.WM_SIZE and wparam in (0, 2):  # SIZE_RESTORED, SIZE_MAXIMIZED (minimized: unchanged)
                result = c.DefSubclassProc(hwnd, msg, wparam, lparam)
                self._pad(hwnd, wparam == 0)
                return result
            if msg == self.WM_WINDOWPOSCHANGED:
                was, self._normal = self._normal, _window_is_normal(self._user32, hwnd)
                if self._normal and not was:
                    # WinForms puts a restored form back at the bounds that it noted before: higher by the caption
                    # that this class drops, and at the old place after a reset. Windows holds the right place.
                    rc = self._wt.RECT()
                    self._user32.GetWindowRect(hwnd, ct.byref(rc))
                    result = c.DefSubclassProc(hwnd, msg, wparam, lparam)
                    self._user32.SetWindowPos(hwnd, None, rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top,
                                              SWP_NOZORDER | SWP_NOACTIVATE)
                    return result
            if msg == self.WM_NCHITTEST:
                result = c.DefSubclassProc(hwnd, msg, wparam, lparam)
                return result if result != self.HTCLIENT else self._hit(hwnd, lparam)
            if msg == self.WM_DPICHANGED:
                new_dpi = int(wparam) & 0xFFFF
                skip = getattr(self, "_skip_suggested", None)
                if not (callable(skip) and skip()):
                    rect = ct.cast(ct.c_void_p(lparam), ct.POINTER(self._wt.RECT)).contents
                    self._user32.SetWindowPos(
                        hwnd, None, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top,
                        SWP_NOZORDER | SWP_NOACTIVATE,
                    )
                self._pad(hwnd, not self._user32.IsZoomed(hwnd))
                if self._on_dpi_changed is not None:
                    self._on_dpi_changed(new_dpi)
                return 0
            if msg == self.WM_EXITSIZEMOVE:
                if self._on_exit_size_move is not None:
                    self._on_exit_size_move()
            if msg == self.WM_NCDESTROY:
                c.RemoveWindowSubclass(hwnd, self._proc, self.SUBCLASS_ID)
        except Exception as exc:
            warn("app", exc, "title bar hit test", once="app-title-wndproc")
        return c.DefSubclassProc(hwnd, msg, wparam, lparam)

    def _hit(self, hwnd, lparam) -> int:
        ct, wt, u = self._ct, self._wt, self._user32
        pt = wt.POINT(ct.c_short(lparam & 0xFFFF).value, ct.c_short((lparam >> 16) & 0xFFFF).value)
        u.ScreenToClient(hwnd, ct.byref(pt))
        rc = wt.RECT()
        u.GetClientRect(hwnd, ct.byref(rc))
        scale = ((u.GetDpiForWindow(hwnd) or 96) / 96.0) * self.zoom_factor
        if pt.y < 0 or pt.y >= TITLE_BAR_PX * scale:
            return self.HTCLIENT
        band = self._frame(hwnd)
        if not u.IsZoomed(hwnd) and pt.y < band:  # The top resize band, corners included
            if pt.x < band:
                return self.HTTOPLEFT
            if pt.x >= rc.right - band:
                return self.HTTOPRIGHT
            return self.HTTOP
        if pt.x >= rc.right - TITLE_CONTROLS * TITLE_CONTROL_PX * scale:
            return self.HTCLIENT  # minimize, maximize / restore, close: the page's buttons
        return self.HTCAPTION


def _enable_drag_regions(native) -> None:
    """The page covers the form, so WebView2 reports the bar's `app-region: drag` area to the host as
    caption (CoreWebView2Settings.IsNonClientRegionSupportEnabled, WebView2 SDK 1.0.2420+). Best effort."""
    try:
        view = getattr(native, "webview", None)
        if view is None:
            return

        def enable(sender=None, args=None, reload=False):
            try:
                core = view.CoreWebView2
                if core is not None and not core.Settings.IsNonClientRegionSupportEnabled:
                    core.Settings.IsNonClientRegionSupportEnabled = True
                    if reload:
                        core.Reload()  # the page had loaded: the setting applies from the next navigation
            except Exception as exc:
                warn("app", exc, "drag regions")

        def run():
            if view.CoreWebView2 is not None:
                enable(reload=True)
            else:  # the usual order: set at init, the first page already drags
                view.CoreWebView2InitializationCompleted += enable

        if native.InvokeRequired:
            from System import Action
            native.Invoke(Action(run))
        else:
            run()
    except Exception as exc:
        warn("app", exc, "drag regions")
