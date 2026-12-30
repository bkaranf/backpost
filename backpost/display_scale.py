"""Pure display-scale math, monitor rect helpers and Win32 DPI/monitor queries."""
from __future__ import annotations

import ctypes
import math
import sys

from backpost import logutil

Rect = tuple[int, int, int, int]

SCALE_AUTO = "auto"
SCALE_STEPS = tuple(range(50, 201, 10))
SCALE_MIN = 50
SCALE_MAX = 200
BASE_WIDTH = 1280
BASE_HEIGHT = 800
MIN_WIDTH = 1000
MIN_HEIGHT = 700
MIN_VISIBLE_W = 100
MIN_VISIBLE_H = 48

_DEFAULT_DPI = 96
_DEFAULT_WORK: Rect = (0, 0, BASE_WIDTH, BASE_HEIGHT)
_MONITOR_DEFAULTTOPRIMARY = 1
_MONITOR_DEFAULTTONEAREST = 2
_MDT_EFFECTIVE_DPI = 0
_MONITORINFOF_PRIMARY = 1


def _dpi_scale(dpi: int | float | None) -> float:
    return (dpi if dpi and dpi > 0 else _DEFAULT_DPI) / float(_DEFAULT_DPI)


def parse_scale(raw) -> str | int:
    """Validate a display_scale value: 'auto' (any case) or an int step in SCALE_STEPS."""
    if isinstance(raw, str) and raw.strip().lower() == SCALE_AUTO:
        return SCALE_AUTO
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in SCALE_STEPS:
        return raw
    raise ValueError(f"display_scale must be 'auto' or an integer step from {SCALE_MIN} to {SCALE_MAX}")


def fit_scale(work_w: int, work_h: int, dpi: int | None) -> tuple[int, bool]:
    """Largest 10% step in [SCALE_MIN, SCALE_MAX] whose BASE_WIDTH x BASE_HEIGHT window fits the work area."""
    dpi_scale = _dpi_scale(dpi)
    ratio = min(work_w / (BASE_WIDTH * dpi_scale), work_h / (BASE_HEIGHT * dpi_scale))
    raw_step = int(math.floor(ratio * 10 + 1e-9)) * 10
    if raw_step < SCALE_MIN:
        return (SCALE_MIN, False)
    return (min(SCALE_MAX, raw_step), True)


def auto_scale(work_w: int, work_h: int, dpi: int | None) -> int:
    """Automatic window scale: never larger than 100%, shrinks on small or high-DPI work areas."""
    return min(100, fit_scale(work_w, work_h, dpi)[0])


def effective_scale(setting, work_w: int, work_h: int, dpi: int | None) -> int:
    """Resolved integer scale step for the given setting and monitor work area."""
    val = parse_scale(setting)
    if val == SCALE_AUTO:
        return auto_scale(work_w, work_h, dpi)
    return int(val)


def target_window_size(pct: int, work_w: int, work_h: int, dpi: int | None) -> tuple[int, int]:
    """Target physical pixel size for BASE_WIDTH x BASE_HEIGHT at `pct`%, capped to the work area."""
    scale = _dpi_scale(dpi) * (pct / 100.0)
    return (min(work_w, round(BASE_WIDTH * scale)), min(work_h, round(BASE_HEIGHT * scale)))


def target_min_size(pct: int, work_w: int, work_h: int, dpi: int | None) -> tuple[int, int]:
    """Target physical pixel minimum size for MIN_WIDTH x MIN_HEIGHT at `pct`%, capped to the work area."""
    scale = _dpi_scale(dpi) * (pct / 100.0)
    return (min(work_w, round(MIN_WIDTH * scale)), min(work_h, round(MIN_HEIGHT * scale)))


def default_primary_rect(primary_work: Rect, primary_dpi: int | None, pct: int) -> Rect:
    """Centered default window rect on `primary_work` at `pct`%."""
    work_left, work_top, work_w, work_h = primary_work
    w, h = target_window_size(pct, work_w, work_h, primary_dpi)
    x = work_left + max(0, (work_w - w) // 2)
    y = work_top + max(0, (work_h - h) // 2)
    return (x, y, w, h)


def clamp_rect_to_work(rect: Rect, work: Rect) -> Rect:
    """Cap width and height to `work`, then shift x and y so the whole rect lies inside `work`."""
    x, y, w, h = rect
    wx, wy, ww, wh = work
    w = min(w, ww)
    h = min(h, wh)
    x = max(wx, min(x, wx + ww - w))
    y = max(wy, min(y, wy + wh - h))
    return (x, y, w, h)


def rect_on_monitors(rect: Rect, work_rects: list[Rect] | tuple[Rect, ...]) -> bool:
    """True when rect has positive size and overlaps at least one work area by >= MIN_VISIBLE_W x MIN_VISIBLE_H."""
    rx, ry, rw, rh = rect
    if rw <= 0 or rh <= 0:
        return False
    rx2, ry2 = rx + rw, ry + rh
    for wx, wy, ww, wh in work_rects:
        if ww <= 0 or wh <= 0:
            continue
        ov_w = min(rx2, wx + ww) - max(rx, wx)
        ov_h = min(ry2, wy + wh) - max(ry, wy)
        if ov_w >= MIN_VISIBLE_W and ov_h >= MIN_VISIBLE_H:
            return True
    return False


if sys.platform == "win32":
    from ctypes import wintypes

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _u32.GetMonitorInfoW.restype = wintypes.BOOL
    _u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    _u32.MonitorFromPoint.restype = wintypes.HMONITOR
    _u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _u32.MonitorFromWindow.restype = wintypes.HMONITOR
    _u32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC, ctypes.POINTER(wintypes.RECT), _MONITORENUMPROC, wintypes.LPARAM
    ]
    _u32.EnumDisplayMonitors.restype = wintypes.BOOL
    if hasattr(_u32, "GetDpiForWindow"):
        _u32.GetDpiForWindow.argtypes = [wintypes.HWND]
        _u32.GetDpiForWindow.restype = wintypes.UINT
    if hasattr(_u32, "SetProcessDpiAwarenessContext"):
        _u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _u32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL


def _monitor_info(user32, hmon) -> "_MONITORINFO":
    if not hmon:
        raise OSError("null monitor handle")
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        raise OSError("GetMonitorInfoW failed")
    return info


def _work_rect_for_monitor(user32, hmon) -> Rect:
    rc = _monitor_info(user32, hmon).rcWork
    return (int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top))


def workspace_offset(rect: Rect) -> tuple[int, int]:
    """(dx, dy) to add to a WINDOWPLACEMENT place for screen pixels; never raises. Windows counts that place from the
    corner of the monitor's work area, so a taskbar at the top or left moves it."""
    if sys.platform != "win32":
        return (0, 0)
    try:
        x, y, w, h = rect
        info = _monitor_info(_u32, _u32.MonitorFromPoint(wintypes.POINT(x + w // 2, y + h // 2),
                                                         _MONITOR_DEFAULTTONEAREST))
        return (int(info.rcWork.left - info.rcMonitor.left), int(info.rcWork.top - info.rcMonitor.top))
    except Exception as exc:
        logutil.warn("display_scale", exc, "workspace_offset", once="display_scale.workspace_offset")
        return (0, 0)


def primary_monitor_info() -> tuple[Rect, int]:
    """Return (work_rect, dpi) of the primary monitor; never raises."""
    if sys.platform != "win32":
        return (_DEFAULT_WORK, _DEFAULT_DPI)
    try:
        hmon = _u32.MonitorFromPoint(wintypes.POINT(0, 0), _MONITOR_DEFAULTTOPRIMARY)
        work = _work_rect_for_monitor(_u32, hmon)
    except Exception as exc:
        logutil.warn("display_scale", exc, "primary_monitor_info", once="display_scale.primary_monitor_info")
        return (_DEFAULT_WORK, _DEFAULT_DPI)
    dpi = _DEFAULT_DPI
    try:
        dpi_x = ctypes.c_uint(0)
        dpi_y = ctypes.c_uint(0)
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [
            wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        hr = shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        if hr == 0 and dpi_x.value > 0:
            dpi = int(dpi_x.value)
    except Exception as exc:
        logutil.warn("display_scale", exc, "primary_monitor_info", once="display_scale.primary_monitor_info")
    return (work, dpi)


def window_monitor_info(hwnd) -> tuple[Rect, int]:
    """Return (work_rect, dpi) for the monitor nearest `hwnd`; never raises."""
    if sys.platform != "win32":
        return (_DEFAULT_WORK, _DEFAULT_DPI)
    try:
        hmon = _u32.MonitorFromWindow(wintypes.HWND(hwnd), _MONITOR_DEFAULTTONEAREST)
        work = _work_rect_for_monitor(_u32, hmon)
    except Exception as exc:
        logutil.warn("display_scale", exc, "window_monitor_info", once="display_scale.window_monitor_info")
        return (_DEFAULT_WORK, _DEFAULT_DPI)
    dpi = _DEFAULT_DPI
    try:
        got = int(_u32.GetDpiForWindow(wintypes.HWND(hwnd)))
        if got > 0:
            dpi = got
    except Exception as exc:
        logutil.warn("display_scale", exc, "window_monitor_info", once="display_scale.window_monitor_info")
    return (work, dpi)


def all_monitor_work_rects() -> list[Rect]:
    """Return the work-area rects of all attached monitors; never raises."""
    if sys.platform != "win32":
        return []
    try:
        rects: list[Rect] = []
        errors: list[Exception] = []

        def _cb(hmon, _hdc, _lprect, _lparam):
            try:
                rects.append(_work_rect_for_monitor(_u32, hmon))
                return True
            except Exception as exc:
                errors.append(exc)
                return False

        cb = _MONITORENUMPROC(_cb)
        ok = _u32.EnumDisplayMonitors(None, None, cb, 0)
        if errors:
            raise errors[0]
        if not ok:
            raise OSError("EnumDisplayMonitors failed")
        return rects
    except Exception as exc:
        logutil.warn("display_scale", exc, "all_monitor_work_rects", once="display_scale.all_monitor_work_rects")
        return []


def screens() -> list[tuple[int, int, int, bool]]:
    """(width, height, dpi, primary) of each attached monitor, for the diagnostics text. Raises OSError when Windows
    gives no list. The sizes are in real pixels only in a per-monitor DPI aware process, as the app is."""
    if sys.platform != "win32":
        raise OSError("not on Windows")
    found: list[tuple[int, int, int, bool]] = []
    shcore = ctypes.WinDLL("shcore")
    shcore.GetDpiForMonitor.argtypes = [
        wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
    ]
    shcore.GetDpiForMonitor.restype = ctypes.c_long

    def _cb(hmon, _hdc, _lprect, _lparam):
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        dpi_x, dpi_y = ctypes.c_uint(0), ctypes.c_uint(0)
        if _u32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            hr = shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            rc = info.rcMonitor
            found.append((int(rc.right - rc.left), int(rc.bottom - rc.top),
                          int(dpi_x.value) if hr == 0 else 0, bool(info.dwFlags & _MONITORINFOF_PRIMARY)))
        return True

    if not _u32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0) or not found:
        raise OSError("EnumDisplayMonitors gave no monitor")
    return found


def set_per_monitor_dpi_aware() -> bool:
    """Enable per-monitor DPI awareness (v2, falling back to v1). True when one took effect; never raises."""
    if sys.platform != "win32":
        return False
    first_exc: Exception | None = None
    last_err = 0
    try:
        ctypes.set_last_error(0)
        if _u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
        last_err = ctypes.get_last_error()
    except Exception as exc:
        first_exc = exc
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        hr = shcore.SetProcessDpiAwareness(2)
        if hr == 0:
            return True
        detail = f"SetProcessDpiAwareness HRESULT=0x{hr & 0xFFFFFFFF:08X}"
        if last_err:
            detail += f", last_error={last_err}"
        elif first_exc is not None:
            detail += f", v2={first_exc}"
        logutil.warn("display_scale", OSError(detail), "set_per_monitor_dpi_aware",
                     once="display_scale.set_per_monitor_dpi_aware")
        return False
    except Exception as exc:
        logutil.warn("display_scale", exc, "set_per_monitor_dpi_aware", once="display_scale.set_per_monitor_dpi_aware")
        return False
