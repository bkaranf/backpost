"""Tests of the overlay items."""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
import pytest


# --- overlay ---
# The overlay's five items.
#
# 1. A hidden surface schedules no work (tools/ui_sheet.mjs `idle`: callbacks counted over 3 s in Edge headless).
# 2. The low-disk notice: Home's row is checked by tools/ui_smoke_home.mjs (ui/smoke/home.fixtures.json); the
#    pill's notice line and the live report's `disk_low` / `clips_down` keys left with the clips.
# 3. The content security policy of debrief.html and the host's navigation lock (overlay half).
# 4. The live report is written at the final whistle only.
# 5. Hostile text is drawn as text on the sheet and the pill.
ROOT = Path(__file__).resolve().parents[1]


def test_home_low_disk_row_is_in_the_fixtures_and_the_surface():
    spec = json.loads((ROOT / "ui" / "smoke" / "home.fixtures.json").read_text(encoding="utf-8"))
    low, fine = spec["states"]["setup-low-disk"], spec["states"]["setup-disk-ok"]
    assert low["merge"]["status"]["disk"] == {"low": True, "free_gb": 8.9, "drive": "D:", "threshold_gb": 10}
    assert low["expect"]["#disk-row"] == "Low disk space D: has 8 GB free."
    assert low["tone"]["#disk-row"] == "warn" and fine["expect"]["#disk-row"] is None


class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self, uri):
        args = SimpleNamespace(Uri=uri, Cancel=False, Handled=False)
        for fn in self.handlers:
            fn(None, args)
        return args


def _locked_host(monkeypatch):
    from backpost import debriefwin
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    host = debriefwin._Host.__new__(debriefwin._Host)
    core = SimpleNamespace(NavigationStarting=_Event(), FrameNavigationStarting=_Event(), NewWindowRequested=_Event())
    form = SimpleNamespace(webview=SimpleNamespace(CoreWebView2=core), Invoke=lambda action: action())
    host.windows = {"sheet": SimpleNamespace(native=form)}
    host._lock_navigation("sheet")
    return debriefwin, host, core


def test_navigation_lock_keeps_the_window_on_its_page(monkeypatch, capsys):
    debriefwin, host, core = _locked_host(monkeypatch)
    page = debriefwin._page_uri()
    assert page.startswith("file:///") and page.endswith("/static/debrief/debrief.html")
    assert capsys.readouterr().out == ""
    # the page itself, whatever its fragment, goes through: no line
    for uri in (page, page + "#surface=sheet", page.replace("/static/", "/STATIC/") + "#surface=pill"):
        assert core.NavigationStarting.fire(uri).Cancel is False, uri
    assert capsys.readouterr().out == ""
    # everything else is cancelled, with one line each (no query string, no fragment in the line)
    blocked = core.NavigationStarting.fire("https://example.com/path?token=secret#frag")
    assert blocked.Cancel is True
    assert capsys.readouterr().out == "debrief: navigation blocked (sheet, navigation): https://example.com/path\n"
    for uri in ("file:///C:/Windows/win.ini", page + "?x=1", page.replace("debrief.html", "other.html"), "about:blank",
                "javascript:alert(1)", "data:text/html,<b>x</b>"):
        assert core.NavigationStarting.fire(uri).Cancel is True, uri
    assert len(capsys.readouterr().out.splitlines()) == 6
    assert core.FrameNavigationStarting.fire(page).Cancel is True, "the page has no frame: every frame navigation stops"
    opened = core.NewWindowRequested.fire("https://example.com/new")
    assert opened.Handled is True
    assert capsys.readouterr().out.splitlines() == [
        f"debrief: navigation blocked (sheet, frame): {page[:120]}", "debrief: navigation blocked (sheet, new window): https://example.com/new"]


def test_navigation_lock_logs_a_bounded_number_of_lines_and_a_long_target_cut(monkeypatch, capsys):
    debriefwin, host, core = _locked_host(monkeypatch)
    core.NavigationStarting.fire("https://example.com/" + "a" * 500)
    line = capsys.readouterr().out.strip()
    assert line.endswith("a" * 100) and len(line.split(": ", 2)[2]) == 120, line
    for n in range(debriefwin.NAV_LOG_MAX + 30):
        assert core.NavigationStarting.fire(f"https://example.com/{n}").Cancel is True, "still cancelled past the log cap"
    assert len(capsys.readouterr().out.splitlines()) == debriefwin.NAV_LOG_MAX - 1


def test_navigation_lock_failure_is_one_line_and_the_host_runs_on(monkeypatch, capsys):
    from backpost import debriefwin
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    host = debriefwin._Host.__new__(debriefwin._Host)
    host.windows = {"pill": SimpleNamespace(native=SimpleNamespace())}  # no WebView2 control
    host._lock_navigation("pill")
    assert capsys.readouterr().out == "debrief: navigation lock unavailable (pill): AttributeError\n"


def test_host_run_styles_and_locks_each_window_before_it_is_ready(monkeypatch, capsys):
    """The run loop styles and locks each window before it says the host is ready."""
    from backpost import debriefwin
    order = []

    class Window:
        def evaluate_js(self, script):
            return "object"

        def destroy(self):
            order.append("destroy")
    run = object.__new__(debriefwin._Host)
    run.windows, run.loaded = {"pill": Window()}, {"pill": threading.Event()}
    run.loaded["pill"].set()
    run.stopped, run.ops, run.want_pill, run.unpainted, run.island_blur = threading.Event(), queue.Queue(), False, set(), False
    run.exit_code = 0
    run.ops.put(None)
    run._rect = lambda name: (0, 0, 10, 10)
    run._styles = lambda name, rect: order.append(("styles", name))
    run._lock_navigation = lambda name: order.append(("lock", name, "host ready" in capsys.readouterr().out))
    for name in ("_log_sheet_close", "_raw_input_remove", "_esc_arm", "_hide"):
        setattr(run, name, lambda *a: None)
    monkeypatch.setattr(debriefwin, "_set_activatable", lambda window, on: None)
    capsys.readouterr()
    run.run()
    assert "debrief: host ready" in capsys.readouterr().out
    assert order == [("styles", "pill"), ("lock", "pill", False), "destroy"], order
