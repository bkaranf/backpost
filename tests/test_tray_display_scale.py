"""Tray Display scale, Reset app position and per-monitor DPI handling."""
from __future__ import annotations

import ctypes
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

from backpost import app as rapp
from backpost import app_engine, app_settings, brand, config, display_scale, playback, rl_launch

ROOT = Path(__file__).resolve().parents[1]
WAIT = 30.0


def _until(check, limit: float = WAIT) -> bool:
    done = threading.Event()
    for _ in range(int(limit / 0.01)):
        if check():
            return True
        done.wait(0.01)
    return bool(check())


class _Item:
    def __init__(self, text, action, **kw):
        self.text, self.action, self.kw = text, action, kw

    def shown(self) -> bool:
        return bool(self.kw.get("visible", lambda _item: True)(self))

    def is_checked(self) -> bool:
        fn = self.kw.get("checked")
        return bool(fn(self)) if callable(fn) else False


class _Menu:
    SEPARATOR = object()

    def __init__(self, *items):
        self.items = items


class _Icon:
    def __init__(self, name, image, title, menu):
        self.name, self.image, self.title, self.menu = name, image, title, menu
        self.updates = 0

    def update_menu(self):
        self.updates += 1


class _Sup:
    def __init__(self):
        self.logs: list[str] = []
        self.stops = 0
        self.starts = 0

    def _log(self, line: str) -> None:
        self.logs.append(line)

    def is_off(self) -> bool:
        return False

    def status(self):
        return app_engine.Status(state="watching")

    def auto_resume(self) -> bool:
        return False

    def stop(self, *_a, **_kw):
        self.stops += 1

    def start(self, *_a, **_kw):
        self.starts += 1


class _FakeUser32:
    """Minimal user32 stand-in recording SetWindowPos and returning configurable rect/iconic/zoomed/DPI."""

    def __init__(self, *, rect=(100, 100, 1380, 900), iconic=False, zoomed=False, dpi=96, client_w=1280, client_h=800):
        self.rect = rect
        self.iconic = iconic
        self.zoomed = zoomed
        self.dpi = dpi
        self.client_w = client_w
        self.client_h = client_h
        self.moves: list[tuple[int, int, int, int, int]] = []

    def IsIconic(self, _hwnd):
        return 1 if self.iconic else 0

    def IsZoomed(self, _hwnd):
        return 1 if self.zoomed else 0

    def GetWindowRect(self, _hwnd, rect_ptr):
        rc = rect_ptr._obj
        rc.left, rc.top, rc.right, rc.bottom = self.rect
        return 1

    def SetWindowPos(self, _hwnd, _after, x, y, w, h, flags):
        self.moves.append((int(x), int(y), int(w), int(h), int(flags)))
        self.rect = (int(x), int(y), int(x) + int(w), int(y) + int(h))
        return 1

    def GetDpiForWindow(self, _hwnd):
        return self.dpi

    def GetSystemMetricsForDpi(self, idx, _dpi):
        return 4 if idx in (33, 92) else 16

    def ScreenToClient(self, _hwnd, pt_ptr):
        return 1

    def GetClientRect(self, _hwnd, rect_ptr):
        rc = rect_ptr._obj
        rc.left, rc.top, rc.right, rc.bottom = 0, 0, self.client_w, self.client_h
        return 1


def _copy_config(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "config.yaml"
    shutil.copyfile(ROOT / "config.example.yaml", cfg_path)
    return cfg_path


def _make_app(tmp_path: Path, monkeypatch, *, hwnd: int = 1234, user32: _FakeUser32 | None = None):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setattr(rapp.os, "name", "nt")
    cfg_path = _copy_config(tmp_path)
    sup = _Sup()
    api = rapp.Api(sup, tmp_path / "reports", cfg_path)
    view = SimpleNamespace(CoreWebView2=object(), ZoomFactor=1.0)
    native = SimpleNamespace(
        webview=view,
        Visible=True,
        InvokeRequired=False,
        WindowState="Normal",
        MinimumSize=(1000, 700),
        Handle=SimpleNamespace(ToInt64=lambda: hwnd),
    )
    shows: list[int] = []
    a = rapp._App.__new__(rapp._App)
    a.pystray = SimpleNamespace(Menu=_Menu, MenuItem=_Item, Icon=_Icon)
    a.sup = sup
    a.api = api
    a.window = SimpleNamespace(native=native)
    a.quitting = threading.Event()
    a.closing_for_real = False
    a.notified = True
    a.icon = None
    a._display_scale = config.display_scale_at(cfg_path)
    a._zoom_factor = 1.0
    a._placed = False
    a._placing = False
    a._scale_lock = threading.Lock()
    a._title_bar = SimpleNamespace(zoom_factor=1.0)
    a.show = lambda *_a: shows.append(1)
    a.open_latest = a.quit = lambda *_a: None
    a.has_latest = lambda *_a: False
    a._fullscreen_in_front = lambda: False
    if user32 is not None:
        monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: user32)
    return a, cfg_path, sup, native, shows


def _wait_tray_threads() -> None:
    prefixes = ("backpost-display-scale", "backpost-reset-position")
    assert _until(lambda: not any(t.name.startswith(prefixes) for t in threading.enumerate()))


def test_tray_menu_display_scale_submenu_order_and_radio_checks(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, cfg_path, sup, native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: ((0, 0, 1920, 1080), 96))

    icon = a.build_icon()
    top_texts = [None if item is _Menu.SEPARATOR else item.text for item in icon.menu.items]
    assert top_texts == [
        f"Open {brand.NAME}",
        rapp.TRAY_OPEN_LATEST,
        None,
        rapp.TRAY_TURN_OFF,
        rapp.TRAY_TURN_ON,
        None,
        rapp.TRAY_DISPLAY_SCALE,
        rapp.TRAY_RESET_POSITION,
        None,
        f"Quit {brand.NAME}",
    ]

    ds_item = next(i for i in icon.menu.items if i is not _Menu.SEPARATOR and i.text == rapp.TRAY_DISPLAY_SCALE)
    sub_items = ds_item.action.items
    sub_texts = [None if item is _Menu.SEPARATOR else item.text for item in sub_items]
    expected_steps = [f"{step}%" for step in range(50, 201, 10)]
    assert sub_texts == [rapp.TRAY_AUTO_SIZE, None, *expected_steps]

    clickable = [item for item in sub_items if item is not _Menu.SEPARATOR]
    assert len(clickable) == 17
    assert all(item.kw.get("radio") is True for item in clickable)

    # Default: only Auto-size checked
    assert [item.text for item in clickable if item.is_checked()] == [rapp.TRAY_AUTO_SIZE]

    # Pick 120%
    item_120 = next(item for item in clickable if item.text == "120%")
    item_120.action()
    _wait_tray_threads()
    assert [item.text for item in clickable if item.is_checked()] == ["120%"]
    assert config.display_scale_at(cfg_path) == 120
    assert native.webview.ZoomFactor == 1.2
    assert sup.stops == 0 and sup.starts == 0

    # Pick Auto-size
    item_auto = next(item for item in clickable if item.text == rapp.TRAY_AUTO_SIZE)
    item_auto.action()
    _wait_tray_threads()
    assert [item.text for item in clickable if item.is_checked()] == [rapp.TRAY_AUTO_SIZE]
    assert config.display_scale_at(cfg_path) == "auto"
    assert native.webview.ZoomFactor == 1.0
    assert sup.stops == 0 and sup.starts == 0


def test_tray_menu_has_no_optimize_display_scale(tmp_path, monkeypatch):
    """"Optimize display scale" is gone from the tray, its handlers too; Auto-size stays."""
    a, _cfg_path, _sup, _native, _shows = _make_app(tmp_path, monkeypatch, user32=_FakeUser32())
    icon = a.build_icon()

    def texts(items):
        for item in items:
            if item is _Menu.SEPARATOR:
                continue
            yield item.text
            if isinstance(item.action, _Menu):
                yield from texts(item.action.items)

    every = list(texts(icon.menu.items))
    assert rapp.TRAY_AUTO_SIZE in every and rapp.TRAY_RESET_POSITION in every, every
    assert not [t for t in every if "optimiz" in str(t).lower()], every
    assert not hasattr(rapp, "TRAY_OPTIMIZE_SCALE")
    assert not [n for n in dir(rapp._App) if "optimize" in n.lower()]


class _Ticks:
    def __init__(self, n: int, on_tick):
        self.n, self.on_tick, self.i = n, on_tick, 0

    def wait(self, _s):
        if self.i >= self.n:
            return True
        self.on_tick(self.i)
        self.i += 1
        return False


def test_tray_watch_tooltip_rebuilds_when_display_scale_changes(tmp_path, monkeypatch):
    a, _cfg_path, _sup, _native, _shows = _make_app(tmp_path, monkeypatch)
    a.icon = _Icon(brand.NAME, None, "", None)
    scales = ["auto", "auto", 120, 120, 150, 150]
    menu_open = [False, False, False, False, True, False]
    cur = {"open": False}

    def on_tick(i):
        a._display_scale = scales[i]
        cur["open"] = menu_open[i]

    a.quitting = _Ticks(len(scales), on_tick)
    a._tray_menu_open = lambda: cur["open"]
    a.watch_tooltip()
    # tick 0 builds ("auto"); tick 1 same; tick 2 builds (120); tick 3 same;
    # tick 4 changed (150) but menu open (deferred); tick 5 builds (150)
    assert a.icon.updates == 3, a.icon.updates


def test_reset_app_position_with_offscreen_saved_rect_moves_to_primary(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, _cfg_path, sup, native, shows = _make_app(tmp_path, monkeypatch, user32=user32)
    primary_work = (0, 0, 1920, 1080)
    expected_default = display_scale.default_primary_rect(primary_work, 96, 100)  # (320, 140, 1280, 800)

    monkeypatch.setattr(display_scale, "primary_monitor_info", lambda: (primary_work, 96))
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: (primary_work, 96))
    monkeypatch.setattr(display_scale, "all_monitor_work_rects", lambda: [primary_work])
    monkeypatch.setattr(rl_launch, "rl_running", lambda: False)
    monkeypatch.setattr(playback, "active", lambda: False)

    # 1. Off-screen saved rect at startup -> centered default, saved to window.json, off-screen log
    assert app_settings.save_window_rect((5000, 5000, 1280, 800)) is None
    a._place_window()
    assert app_settings.load_window_rect() == expected_default
    assert user32.moves[0][:4] == expected_default
    assert "app: saved window position off-screen; reset to primary monitor" in sup.logs

    # 2. Rect with < 100 x 48 px on screen is rejected
    a._placed = False
    sup.logs.clear()
    user32.moves.clear()
    assert app_settings.save_window_rect((1850, 100, 1280, 800)) is None  # only 70 px wide on screen
    a._place_window()
    assert app_settings.load_window_rect() == expected_default
    assert "app: saved window position off-screen; reset to primary monitor" in sup.logs

    # 3. Rect on a present second monitor is kept at start, and moved to primary by Reset
    second_work = (1920, 0, 1920, 1080)
    second_rect = (2000, 100, 1280, 800)
    monkeypatch.setattr(display_scale, "all_monitor_work_rects", lambda: [primary_work, second_work])
    a._placed = False
    sup.logs.clear()
    user32.moves.clear()
    assert app_settings.save_window_rect(second_rect) is None
    a._place_window()
    assert user32.moves[0][:4] == second_rect
    assert not any("off-screen" in line for line in sup.logs), sup.logs

    # Reset with window hidden and a game in front -> moves silently, does not call show()
    native.Visible = False
    shows.clear()
    user32.moves.clear()
    monkeypatch.setattr(rl_launch, "rl_running", lambda: True)
    a.reset_app_position()
    _wait_tray_threads()
    assert app_settings.load_window_rect() == expected_default
    assert user32.moves[-1][:4] == expected_default
    assert shows == []
    assert "app: window position reset to 320,140 1280x800 on primary monitor" in sup.logs

    # Reset with window hidden and no game in front -> moves and calls show()
    shows.clear()
    user32.moves.clear()
    monkeypatch.setattr(rl_launch, "rl_running", lambda: False)
    a.reset_app_position()
    _wait_tray_threads()
    assert user32.moves[-1][:4] == expected_default
    assert shows == [1]


def test_dpi_change_between_two_monitors_updates_auto_size_only(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, cfg_path, _sup, native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    monkeypatch.setattr(a, "_reload_window_icons", lambda _native, _dpi: None)
    before_bytes = cfg_path.read_bytes()

    # Auto-size: 2560x1440@96 -> 1920x1080@144 -> 2560x1440@96 gives zoom 1.0 -> 0.9 -> 1.0
    monitor = {"info": ((0, 0, 2560, 1440), 96)}
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: monitor["info"])
    a._display_scale = "auto"
    a._apply_zoom(resize=False)
    assert native.webview.ZoomFactor == 1.0 and a._zoom_factor == 1.0

    monitor["info"] = ((0, 0, 1920, 1080), 144)
    a._on_dpi_changed(144)
    assert native.webview.ZoomFactor == 0.9 and a._zoom_factor == 0.9
    assert a._title_bar.zoom_factor == 0.9

    monitor["info"] = ((0, 0, 2560, 1440), 96)
    a._on_dpi_changed(96)
    assert native.webview.ZoomFactor == 1.0 and a._zoom_factor == 1.0
    assert cfg_path.read_bytes() == before_bytes

    # Fixed step 120%: zoom stays 1.2, only MinimumSize changes, config.yaml untouched
    a._display_scale = 120
    a._apply_zoom(resize=False)
    assert native.webview.ZoomFactor == 1.2
    min_96 = native.MinimumSize
    assert min_96 == display_scale.target_min_size(120, 2560, 1440, 96)

    monitor["info"] = ((0, 0, 1920, 1080), 144)
    a._on_dpi_changed(144)
    assert native.webview.ZoomFactor == 1.2 and a._zoom_factor == 1.2
    assert native.MinimumSize == display_scale.target_min_size(120, 1920, 1080, 144)
    assert native.MinimumSize != min_96
    assert cfg_path.read_bytes() == before_bytes


def test_display_scale_save_error_keeps_the_setting(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, cfg_path, sup, native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: ((0, 0, 1920, 1080), 96))
    cfg_path.write_text("player_ids: [\n", encoding="utf-8")  # invalid YAML: save_text refuses it

    icon = a.build_icon()
    ds_item = next(i for i in icon.menu.items if i is not _Menu.SEPARATOR and i.text == rapp.TRAY_DISPLAY_SCALE)
    clickable = [item for item in ds_item.action.items if item is not _Menu.SEPARATOR]
    item_120 = next(item for item in clickable if item.text == "120%")

    item_120.action()
    _wait_tray_threads()
    assert any(line.startswith("app: warning display scale not saved:") for line in sup.logs), sup.logs
    assert [item.text for item in clickable if item.is_checked()] == [rapp.TRAY_AUTO_SIZE]
    assert a._display_scale == "auto"
    assert a._zoom_factor == 1.0 and native.webview.ZoomFactor == 1.0


def test_title_bar_hit_scales_with_zoom():
    user32 = _FakeUser32(dpi=96, client_w=1280, client_h=800)
    tb = rapp._TitleBar.__new__(rapp._TitleBar)
    tb._ct = ctypes
    tb._wt = ctypes.wintypes
    tb._user32 = user32
    tb.zoom_factor = 1.5

    lparam = (40 << 16) | 100  # x=100, y=40
    assert tb._hit(1234, lparam) == rapp._TitleBar.HTCAPTION

    tb.zoom_factor = 1.0
    assert tb._hit(1234, lparam) == rapp._TitleBar.HTCLIENT


class _FakeComctl:
    def __init__(self, ret: int = 77):
        self.ret = ret
        self.calls: list[tuple] = []

    def DefSubclassProc(self, hwnd, msg, wparam, lparam):
        self.calls.append((hwnd, msg, wparam, lparam))
        return self.ret


def _make_title_bar(user32, comctl, *, on_dpi_changed=None, on_exit_size_move=None, skip_suggested=None):
    tb = rapp._TitleBar.__new__(rapp._TitleBar)
    tb._ct = ctypes
    tb._wt = ctypes.wintypes
    tb._user32 = user32
    tb._comctl = comctl
    tb.zoom_factor = 1.0
    tb._on_dpi_changed = on_dpi_changed
    tb._on_exit_size_move = on_exit_size_move
    tb._skip_suggested = skip_suggested
    tb._pad = lambda _hwnd, _band: None
    return tb


def test_programmatic_placement_skips_suggested_dpi_rect_on_startup_and_reset(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    comctl = _FakeComctl()
    a, _cfg_path, _sup, native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    monkeypatch.setattr(a, "_reload_window_icons", lambda _native, _dpi: None)
    monkeypatch.setattr(rl_launch, "rl_running", lambda: False)
    monkeypatch.setattr(playback, "active", lambda: False)

    primary_work = (0, 0, 1920, 1080)
    second_work = (1920, 0, 2560, 1440)
    saved_rect = (2000, 100, 1920, 1200)

    tb = _make_title_bar(
        user32,
        comctl,
        on_dpi_changed=a._on_dpi_changed,
        skip_suggested=lambda: getattr(a, "_placing", False),
    )
    a._title_bar = tb

    # Simulate Windows firing WM_DPICHANGED with a 1.5x suggested rect on the first SetWindowPos
    fired = {"count": 0}
    orig_set_pos = user32.SetWindowPos

    def set_pos_with_dpi(hwnd, after, x, y, w, h, flags):
        res = orig_set_pos(hwnd, after, x, y, w, h, flags)
        if fired["count"] == 0:
            fired["count"] += 1
            suggested = ctypes.wintypes.RECT(int(x), int(y), int(x) + round(int(w) * 1.5), int(y) + round(int(h) * 1.5))
            tb._wndproc(hwnd, rapp._TitleBar.WM_DPICHANGED, (144 << 16) | 144, ctypes.addressof(suggested), 0, 0)
        return res

    user32.SetWindowPos = set_pos_with_dpi

    # 1. Startup _place_window onto a 144 DPI second monitor with a saved rect
    monkeypatch.setattr(display_scale, "all_monitor_work_rects", lambda: [primary_work, second_work])
    monkeypatch.setattr(display_scale, "primary_monitor_info", lambda: (primary_work, 96))
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: (second_work, 144))
    assert app_settings.save_window_rect(saved_rect) is None
    a._display_scale = 100
    a._place_window()
    assert fired["count"] == 1
    assert user32.moves[-1][:4] == saved_rect
    assert all(m[2:4] != (round(1920 * 1.5), round(1200 * 1.5)) for m in user32.moves)
    assert a._placing is False

    # 2. Reset onto a 144 DPI primary monitor (both fixed step and Auto-size)
    primary_144 = (0, 0, 1920, 1080)
    expected_default = display_scale.default_primary_rect(primary_144, 144, 100)
    monkeypatch.setattr(display_scale, "primary_monitor_info", lambda: (primary_144, 144))
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: (primary_144, 144))
    user32.moves.clear()
    fired["count"] = 0
    a._display_scale = 100
    a._reset_app_position()
    assert fired["count"] == 1
    assert user32.moves[-1][:4] == expected_default
    assert a._placing is False

    # Also Auto-size during Reset (1920x1080@144 -> auto_scale 90%)
    expected_auto = display_scale.default_primary_rect(primary_144, 144, 90)
    user32.moves.clear()
    fired["count"] = 0
    a._display_scale = "auto"
    a._zoom_factor = 1.0
    a._reset_app_position()
    assert fired["count"] == 1
    assert user32.moves[-1][:4] == expected_auto
    assert a._placing is False


def test_place_window_keeps_saved_file_when_monitor_enumeration_empty(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, _cfg_path, sup, _native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    primary_work = (0, 0, 1920, 1080)
    expected_default = display_scale.default_primary_rect(primary_work, 96, 100)
    saved_rect = (2100, 120, 1280, 800)

    monkeypatch.setattr(display_scale, "primary_monitor_info", lambda: (primary_work, 96))
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: (primary_work, 96))
    monkeypatch.setattr(display_scale, "all_monitor_work_rects", lambda: [])
    monkeypatch.setattr(playback, "active", lambda: False)

    assert app_settings.save_window_rect(saved_rect) is None
    a._place_window()
    assert user32.moves[-1][:4] == expected_default
    assert not any("off-screen" in line for line in sup.logs), sup.logs
    assert app_settings.load_window_rect() == saved_rect


def test_wndproc_dpi_changed_and_exit_size_move(tmp_path, monkeypatch):
    user32 = _FakeUser32(rect=(120, 80, 1400, 880))
    comctl = _FakeComctl(ret=55)
    dpi_calls: list[int] = []
    exit_calls: list[int] = []
    tb = _make_title_bar(
        user32,
        comctl,
        on_dpi_changed=dpi_calls.append,
        on_exit_size_move=lambda: exit_calls.append(1),
    )

    # WM_DPICHANGED applies suggested rect, passes low word of wparam to callback, returns 0
    suggested = ctypes.wintypes.RECT(10, 20, 1610, 1020)
    res = tb._wndproc(1234, rapp._TitleBar.WM_DPICHANGED, (120 << 16) | 144, ctypes.addressof(suggested), 0, 0)
    assert res == 0
    assert user32.moves == [(10, 20, 1600, 1000, rapp.SWP_NOZORDER | rapp.SWP_NOACTIVATE)]
    assert dpi_calls == [144]
    assert comctl.calls == []

    # WM_EXITSIZEMOVE calls on_exit_size_move then falls through to DefSubclassProc
    res_exit = tb._wndproc(1234, rapp._TitleBar.WM_EXITSIZEMOVE, 0, 0, 0, 0)
    assert exit_calls == [1]
    assert res_exit == 55
    assert len(comctl.calls) == 1 and comctl.calls[0][1] == rapp._TitleBar.WM_EXITSIZEMOVE


def test_on_closing_quit_reset_states_playback_and_run_dpi_gate(tmp_path, monkeypatch):
    # 1. on_closing and _quit save the current normal rect to window.json
    user32 = _FakeUser32(rect=(200, 150, 1480, 950))
    a, _cfg_path, _sup, native, shows = _make_app(tmp_path, monkeypatch, user32=user32)
    a.window.hide = lambda: None
    a.window.destroy = lambda: None
    a.sup.quit = lambda _s: None
    monkeypatch.setattr(playback, "active", lambda: False)

    assert a.on_closing() is False
    assert app_settings.load_window_rect() == (200, 150, 1280, 800)

    user32.rect = (300, 250, 1580, 1050)
    a._quit()
    assert app_settings.load_window_rect() == (300, 250, 1280, 800)

    # 2. Reset with a game in front and maximized or minimized window -> no SetWindowPos, no show()
    primary_work = (0, 0, 1920, 1080)
    expected_default = display_scale.default_primary_rect(primary_work, 96, 100)
    monkeypatch.setattr(display_scale, "primary_monitor_info", lambda: (primary_work, 96))
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: (primary_work, 96))
    monkeypatch.setattr(rl_launch, "rl_running", lambda: True)

    for zoomed, iconic in ((True, False), (False, True)):
        user32.zoomed, user32.iconic = zoomed, iconic
        user32.moves.clear()
        shows.clear()
        a._reset_app_position()
        assert user32.moves == []
        assert shows == []

    # 3. Reset with no game in front and a maximized window -> WindowState Normal, SetWindowPos, show()
    user32.zoomed, user32.iconic = True, False
    native.WindowState = "Maximized"
    user32.moves.clear()
    shows.clear()
    monkeypatch.setattr(rl_launch, "rl_running", lambda: False)
    a._reset_app_position()
    assert str(native.WindowState) == "Normal"
    assert user32.moves[-1][:4] == expected_default
    assert shows == [1]

    # 4. Playback reads and writes no window.json
    win_path = app_settings.window_rect_path()
    if win_path.exists():
        win_path.unlink()
    monkeypatch.setattr(playback, "active", lambda: True)
    user32.zoomed, user32.iconic = False, False
    a._placed = False
    a._place_window()
    a._save_rect()
    a._reset_app_position()
    assert not win_path.exists()

    # 5. run() does not call set_per_monitor_dpi_aware after a "signalled" return
    dpi_aware_calls: list[int] = []
    monkeypatch.setattr(display_scale, "set_per_monitor_dpi_aware", lambda: dpi_aware_calls.append(1) or True)
    monkeypatch.setattr(rapp, "acquire_or_signal", lambda *_a, **_kw: "signalled")
    monkeypatch.setattr(rapp.frozen, "state_dir", lambda: tmp_path / "state")
    assert rapp.run([]) == 0
    assert dpi_aware_calls == []


def test_concurrent_display_scale_picks_match_config_file(tmp_path, monkeypatch):
    user32 = _FakeUser32()
    a, cfg_path, _sup, _native, _shows = _make_app(tmp_path, monkeypatch, user32=user32)
    monkeypatch.setattr(display_scale, "window_monitor_info", lambda _h: ((0, 0, 1920, 1080), 96))

    real_save = a.api._save_display_scale
    t1_saved = threading.Event()
    t2_done = threading.Event()

    def slow_first_save(value):
        err = real_save(value)
        if value == 120:
            t1_saved.set()
            t2_done.wait(0.25)
        return err

    monkeypatch.setattr(a.api, "_save_display_scale", slow_first_save)

    def pick_second():
        t1_saved.wait(WAIT)
        a._apply_display_scale(150)
        t2_done.set()

    t1 = threading.Thread(target=a._apply_display_scale, args=(120,))
    t2 = threading.Thread(target=pick_second)
    t1.start()
    t2.start()
    t1.join(WAIT)
    t2.join(WAIT)
    assert not t1.is_alive() and not t2.is_alive()
    assert a._display_scale == config.display_scale_at(cfg_path) == 150
