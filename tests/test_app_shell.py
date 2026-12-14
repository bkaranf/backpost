"""Tests of the app shell: the band, the tabs and the one colour scheme."""
import re
import shutil
import subprocess
import types
from pathlib import Path
import pytest


# --- react shell ---
# The app window is React from the title bar down (ui/src/shell), the overlay host contract is the bundle's
# (ui/src/overlay-host.ts); app.js and debrief.js are gone. The app page's content security policy and the app
# window's navigation lock. Hostile names show as text (tools/ui_hostile.mjs, a real browser engine). The
# data-folder bar names the fix and the supervisor's line in the bar itself.
ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backpost" / "static"


def test_old_scripts_are_gone_and_the_host_pages_load_only_the_bundles():
    # What each host page loads is read on the drawn page (test_app_shell_slow.py, same name)
    assert not (STATIC / "app" / "app.js").exists() and not (STATIC / "debrief" / "debrief.js").exists()


class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self


class _Args:
    def __init__(self, uri):
        self.Uri, self.Cancel, self.Handled = uri, False, False


def _app_with_view(core_ready):
    from backpost import app as app_mod

    core = types.SimpleNamespace(NavigationStarting=_Event(), FrameNavigationStarting=_Event(), NewWindowRequested=_Event())
    view = types.SimpleNamespace(CoreWebView2=core if core_ready else None, CoreWebView2InitializationCompleted=_Event())
    native = types.SimpleNamespace(webview=view, InvokeRequired=False)
    lines = []
    obj = app_mod._App.__new__(app_mod._App)
    obj.window = types.SimpleNamespace(native=native)
    obj.sup = types.SimpleNamespace(_log=lines.append)
    return app_mod, obj, view, core, lines


def test_navigation_lock_keeps_the_window_on_app_html(monkeypatch):
    app_mod, obj, view, core, lines = _app_with_view(core_ready=True)
    monkeypatch.setattr(app_mod.os, "name", "nt")
    obj._lock_navigation()
    obj._lock_navigation()  # once per window
    assert [len(core.NavigationStarting.handlers), len(core.FrameNavigationStarting.handlers),
            len(core.NewWindowRequested.handlers)] == [1, 1, 1]
    page = app_mod.HTML.as_uri()
    starting = core.NavigationStarting.handlers[0]
    for uri, cancel in ((page, False), (page + "#match/105", False), (page.upper(), False),
                        ("https://example.com/", True), (page + "?x=1", True), ("file:///C:/evil.html", True)):
        args = _Args(uri)
        starting(None, args)
        assert args.Cancel is cancel, uri
    frame, popup = _Args(page), _Args("https://example.com/")
    core.FrameNavigationStarting.handlers[0](None, frame)
    core.NewWindowRequested.handlers[0](None, popup)
    assert frame.Cancel is True and popup.Handled is True
    assert lines[0] == "app: navigation lock on"
    assert "app: navigation blocked (navigation): https://example.com/" in lines
    assert "app: navigation blocked (new window): https://example.com/" in lines


def test_navigation_lock_waits_for_webview2(monkeypatch):
    app_mod, obj, view, core, lines = _app_with_view(core_ready=False)
    monkeypatch.setattr(app_mod.os, "name", "nt")
    obj._lock_navigation()
    assert len(view.CoreWebView2InitializationCompleted.handlers) == 1 and lines == []
    view.CoreWebView2 = core
    view.CoreWebView2InitializationCompleted.handlers[0](None, None)
    assert len(core.NavigationStarting.handlers) == 1 and lines == ["app: navigation lock on"]


def test_navigation_lock_runs_on_shown_and_external_links_are_off(monkeypatch, tmp_path):
    """Showing the window locks its navigation (on_shown calls the lock; its rules are checked above). The
    OPEN_EXTERNAL_LINKS_IN_BROWSER pin on app.py's text left (set in main() before webview.start; a page link that
    leaves app.html is cancelled by the lock above)."""
    app_mod, obj, view, core, lines = _app_with_view(core_ready=True)
    monkeypatch.setattr(app_mod.os, "name", "nt")
    monkeypatch.setattr(app_mod, "ICONS", tmp_path)  # no icon file: on_shown sets no taskbar icon in a test
    done = []
    for name in ("_hook_session_end", "_hook_title_bar", "_page_shown"):
        monkeypatch.setattr(obj, name, lambda *a, _n=name: done.append(_n), raising=False)
    obj.on_shown()
    assert lines == ["app: navigation lock on"] and len(core.NavigationStarting.handlers) == 1, lines
    assert sorted(done) == ["_hook_session_end", "_hook_title_bar", "_page_shown"], done
