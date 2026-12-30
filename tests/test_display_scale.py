"""Tests for display scale math, config display_scale and window.json rect persistence."""
from __future__ import annotations

import json
import pytest

from backpost import app_settings, config, display_scale, frozen, logutil


@pytest.mark.parametrize(
    ("work_w", "work_h", "dpi", "expected"),
    [
        (1920, 1080, 96, 130),
        (1920, 1080, 120, 100),
        (1920, 1080, 144, 90),
        (2560, 1440, 96, 180),
        (2560, 1440, 120, 140),
        (2560, 1440, 144, 120),
        (3840, 2160, 96, 200),
        (3840, 2160, 120, 200),
        (3840, 2160, 144, 180),
    ],
)
def test_fit_scale_matrix_work_areas_and_dpi(work_w, work_h, dpi, expected):
    step, fits = display_scale.fit_scale(work_w, work_h, dpi)
    assert step == expected
    assert fits is True
    dpi_scale = dpi / 96.0
    assert display_scale.BASE_WIDTH * dpi_scale * (step / 100.0) <= work_w + 1e-9
    assert display_scale.BASE_HEIGHT * dpi_scale * (step / 100.0) <= work_h + 1e-9
    if step < display_scale.SCALE_MAX:
        next_step = step + 10
        too_wide = display_scale.BASE_WIDTH * dpi_scale * (next_step / 100.0) > work_w + 1e-9
        too_tall = display_scale.BASE_HEIGHT * dpi_scale * (next_step / 100.0) > work_h + 1e-9
        assert too_wide or too_tall


def test_fit_scale_minimum_when_nothing_fits():
    assert display_scale.fit_scale(600, 400, 96) == (50, False)
    assert display_scale.fit_scale(800, 600, 144) == (50, False)
    assert display_scale.fit_scale(800, 600, 96) == (60, True)
    assert display_scale.fit_scale(800, 600, 120) == (50, True)
    # Zero, negative or None DPI reads as 96
    assert display_scale.fit_scale(800, 600, 0) == (60, True)
    assert display_scale.fit_scale(800, 600, -96) == (60, True)
    assert display_scale.fit_scale(800, 600, None) == (60, True)


def test_auto_scale_default_and_high_dpi_shrink():
    assert display_scale.auto_scale(1920, 1080, 96) == 100
    assert display_scale.auto_scale(1920, 1080, 120) == 100
    assert display_scale.auto_scale(2560, 1440, 96) == 100
    assert display_scale.auto_scale(3840, 2160, 144) == 100
    assert display_scale.auto_scale(1920, 1080, 144) == 90
    assert display_scale.effective_scale("auto", 1920, 1080, 144) == 90
    assert display_scale.effective_scale(130, 1920, 1080, 144) == 130


def test_parse_scale_and_target_sizes():
    assert display_scale.parse_scale("auto") == "auto"
    assert display_scale.parse_scale("AUTO") == "auto"
    assert display_scale.parse_scale("Auto") == "auto"
    for step in display_scale.SCALE_STEPS:
        assert display_scale.parse_scale(step) == step
    for bad in (40, 55, 210, True, False, "100%", "100", "large", 1.0, None):
        with pytest.raises(ValueError):
            display_scale.parse_scale(bad)
    assert not hasattr(display_scale, "overlay_factor")
    assert display_scale.target_window_size(100, 1920, 1080, 120) == (1600, 1000)
    assert display_scale.target_window_size(100, 1920, 1080, 144) == (1920, 1080)
    assert display_scale.target_min_size(100, 1920, 1080, 96) == (1000, 700)
    assert display_scale.target_min_size(100, 800, 600, 0) == (800, 600)


def test_config_display_scale_defaults_roundtrip_and_invalid(tmp_path):
    logutil.reset()
    missing = tmp_path / "missing.yaml"
    assert config.load(missing).display_scale == "auto"
    assert config.display_scale_at(missing) == "auto"

    no_key = tmp_path / "no_key.yaml"
    no_key.write_text("player_ids: []\n", encoding="utf-8")
    assert config.load(no_key).display_scale == "auto"
    assert config.display_scale_at(no_key) == "auto"

    null_key = tmp_path / "null_key.yaml"
    null_key.write_text("display_scale: null\n", encoding="utf-8")
    assert config.load(null_key).display_scale == "auto"
    assert config.display_scale_at(null_key) == "auto"

    for text, expected in (
        ("display_scale: auto\n", "auto"),
        ("display_scale: AUTO\n", "auto"),
        ("display_scale: 50\n", 50),
        ("display_scale: 100\n", 100),
        ("display_scale: 200\n", 200),
    ):
        p = tmp_path / f"ok_{expected}_{len(text)}.yaml"
        p.write_text(text, encoding="utf-8")
        assert config.load(p).display_scale == expected
        assert config.display_scale_at(p) == expected

    broken_yaml = tmp_path / "broken.yaml"
    broken_yaml.write_text("display_scale: [\n", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(broken_yaml)
    assert config.display_scale_at(broken_yaml) == "auto"

    for i, bad_line in enumerate(("40", "55", "210", "true", '"100%"', "large")):
        p = tmp_path / f"bad_{i}.yaml"
        p.write_text(f"display_scale: {bad_line}\n", encoding="utf-8")
        with pytest.raises(config.ConfigError) as exc_info:
            config.load(p)
        assert "display_scale" in str(exc_info.value)
        assert config.display_scale_at(p) == "auto"


def test_rect_on_monitors_and_default_primary_rect():
    primary = (0, 0, 1920, 1080)
    second = (1920, 0, 2560, 1440)
    left = (-1920, 0, 1920, 1080)
    above = (0, -1080, 1920, 1080)
    assert display_scale.rect_on_monitors((5000, 5000, 1280, 800), [primary]) is False
    assert display_scale.rect_on_monitors((0, 0, 0, 800), [primary]) is False
    assert display_scale.rect_on_monitors((0, 0, 1280, 0), [primary]) is False
    assert display_scale.rect_on_monitors((100, 100, 1280, 800), []) is False
    # 99 x 48 overlap on right/bottom edge -> False
    assert display_scale.rect_on_monitors((1920 - 99, 1080 - 48, 500, 500), [primary]) is False
    # 100 x 47 overlap -> False
    assert display_scale.rect_on_monitors((1920 - 100, 1080 - 47, 500, 500), [primary]) is False
    # 100 x 48 overlap -> True
    assert display_scale.rect_on_monitors((1920 - 100, 1080 - 48, 500, 500), [primary]) is True
    # Rect on second monitor
    assert display_scale.rect_on_monitors((2100, 100, 1280, 800), [primary]) is False
    assert display_scale.rect_on_monitors((2100, 100, 1280, 800), [primary, second]) is True
    # Negative-origin monitors (left of / above primary)
    assert display_scale.rect_on_monitors((-1500, 100, 1280, 800), [primary, left]) is True
    assert display_scale.rect_on_monitors((-1500, 100, 1280, 800), [primary]) is False
    assert display_scale.rect_on_monitors((100, -900, 1280, 800), [primary, above]) is True
    assert display_scale.rect_on_monitors((100, -900, 1280, 800), [primary]) is False
    assert display_scale.clamp_rect_to_work((-2000, -50, 1280, 800), left) == (-1920, 0, 1280, 800)
    # Default primary rect centered on work area (including top taskbar offset)
    assert display_scale.default_primary_rect((0, 0, 1920, 1040), 96, 100) == (320, 120, 1280, 800)
    assert display_scale.default_primary_rect((0, 40, 1920, 1040), 96, 100) == (320, 160, 1280, 800)
    # Clamp overhanging rect fully inside work area
    assert display_scale.clamp_rect_to_work((-50, -30, 1280, 800), (0, 0, 1920, 1040)) == (0, 0, 1280, 800)
    assert display_scale.clamp_rect_to_work((900, 500, 1280, 800), (0, 0, 1920, 1040)) == (640, 240, 1280, 800)
    assert display_scale.clamp_rect_to_work((100, 100, 2400, 1400), (0, 0, 1920, 1040)) == (0, 0, 1920, 1040)


def test_window_rect_store_roundtrip_and_broken_file(tmp_path, monkeypatch):
    logutil.reset()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    expected_path = frozen.state_dir() / "window.json"
    assert app_settings.window_rect_path() == expected_path

    # Missing file -> None, no warning logged
    lines: list[str] = []
    logutil.set_sink(lines.append)
    try:
        assert app_settings.load_window_rect() is None
        assert lines == []

        # Save then load roundtrip (including negative origin)
        rect = (320, 120, 1280, 800)
        assert app_settings.save_window_rect(rect) is None
        assert expected_path.is_file()
        assert app_settings.load_window_rect() == rect

        neg_rect = (-1600, -200, 1280, 800)
        assert app_settings.save_window_rect(neg_rect) is None
        assert app_settings.load_window_rect() == neg_rect

        # Bad rects return an error string and write no file
        expected_path.unlink()
        for bad_rect in ((0, 0, True, 800), (0, 0, 0, 800), (0, 0, 1280)):
            err = app_settings.save_window_rect(bad_rect)
            assert isinstance(err, str) and err
            assert not expected_path.exists()
        lines.clear()

        # Broken files return None and leave the file in place
        bad_payloads = (
            "{not json",
            json.dumps([1, 2, 3, 4]),
            json.dumps({"x": 0, "y": 0, "width": 1280}),
            json.dumps({"x": "1", "y": 0, "width": 1280, "height": 800}),
            json.dumps({"x": True, "y": 0, "width": 1280, "height": 800}),
            json.dumps({"x": 0, "y": 0, "width": 0, "height": 800}),
            json.dumps({"x": 0, "y": 0, "width": 1280, "height": -1}),
        )
        for payload in bad_payloads:
            expected_path.write_text(payload, encoding="utf-8")
            assert app_settings.load_window_rect() is None
            assert expected_path.is_file()
            assert expected_path.read_text(encoding="utf-8") == payload
        assert len(lines) == 1  # logged once via once="app.window_rect"

        # Save failure path returns an error string and never raises
        def boom(*_args, **_kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(app_settings.fsutil, "publish_text", boom)
        err = app_settings.save_window_rect(rect)
        assert isinstance(err, str) and "Windows refused access" in err
    finally:
        logutil.set_sink(None)


def test_win32_helper_fallbacks_callback_error_and_dpi_refusal(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    # Non-win32 fallbacks
    monkeypatch.setattr(display_scale.sys, "platform", "linux")
    assert display_scale.primary_monitor_info() == ((0, 0, 1280, 800), 96)
    assert display_scale.window_monitor_info(1234) == ((0, 0, 1280, 800), 96)
    assert display_scale.all_monitor_work_rects() == []
    assert display_scale.set_per_monitor_dpi_aware() is False

    monkeypatch.setattr(display_scale.sys, "platform", "win32")

    # Private user32 has explicit restype/argtypes (HMONITOR on monitor queries)
    assert display_scale._u32 is not ctypes.windll.user32
    assert display_scale._u32.MonitorFromPoint.restype is ctypes.wintypes.HMONITOR
    assert display_scale._u32.MonitorFromWindow.restype is ctypes.wintypes.HMONITOR
    assert display_scale._u32.GetMonitorInfoW.argtypes is not None
    assert display_scale._u32.EnumDisplayMonitors.argtypes is not None

    lines: list[str] = []
    logutil.set_sink(lines.append)
    try:
        # MonitorFromPoint raises -> fallback value + one display_scale: log line
        logutil.reset()
        lines.clear()

        class _BoomUser32:
            def MonitorFromPoint(self, *_a):
                raise RuntimeError("monitor query boom")

        monkeypatch.setattr(display_scale, "_u32", _BoomUser32())
        assert display_scale.primary_monitor_info() == ((0, 0, 1280, 800), 96)
        assert len(lines) == 1 and lines[0].startswith("display_scale:") and "monitor query boom" in lines[0]

        # Callback error inside all_monitor_work_rects is preserved and logged (not masked as EnumDisplayMonitors)
        logutil.reset()
        lines.clear()

        class _CbBoomUser32:
            def GetMonitorInfoW(self, *_a):
                raise RuntimeError("callback monitor fault")

            def EnumDisplayMonitors(self, _hdc, _lprc, cb, _lparam):
                cb(1, 0, None, 0)
                return 0

        monkeypatch.setattr(display_scale, "_u32", _CbBoomUser32())
        assert display_scale.all_monitor_work_rects() == []
        assert len(lines) == 1 and lines[0].startswith("display_scale:")
        assert "callback monitor fault" in lines[0]

        # Both DPI calls refused (FALSE and E_ACCESSDENIED) -> returns False + one display_scale: log with HRESULT
        logutil.reset()
        lines.clear()

        class _RefusedUser32:
            def SetProcessDpiAwarenessContext(self, _ctx):
                ctypes.set_last_error(5)
                return 0

        class _ShcoreFn:
            argtypes = None
            restype = None

            def __call__(self, _val):
                return -2147024891  # 0x80070005 E_ACCESSDENIED

        fake_shcore = SimpleNamespace(SetProcessDpiAwareness=_ShcoreFn())
        monkeypatch.setattr(display_scale, "_u32", _RefusedUser32())
        monkeypatch.setattr(display_scale.ctypes, "WinDLL", lambda name, **_kw: fake_shcore)
        assert display_scale.set_per_monitor_dpi_aware() is False
        assert len(lines) == 1 and lines[0].startswith("display_scale:")
        assert "0x80070005" in lines[0]
    finally:
        logutil.set_sink(None)
