"""The overlay host, navigation lock and live report writer."""
import json
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace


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


def test_host_main_keeps_new_windows_out_of_the_browser(monkeypatch, capsys):
    """Main sets pywebview's OPEN_EXTERNAL_LINKS_IN_BROWSER off before the host
    is made, so a new-window request never reaches the system browser."""
    from backpost import debriefwin
    fake = SimpleNamespace(settings={"OPEN_EXTERNAL_LINKS_IN_BROWSER": True})
    seen = {}

    class Stop(Exception):
        pass

    def host():
        seen["at_host"] = dict(fake.settings)
        raise Stop("stopped")
    monkeypatch.setattr(debriefwin.ctypes.windll.shcore, "SetProcessDpiAwareness", lambda mode: 0)
    monkeypatch.setitem(sys.modules, "webview", fake)
    monkeypatch.setattr(debriefwin, "_block_activation_until_shown", lambda: True)
    monkeypatch.setattr(debriefwin, "_block_transparent_activation", lambda: True)
    monkeypatch.setattr(debriefwin, "_Host", host)
    assert debriefwin.main([]) == debriefwin.EXIT_NO_SAFE_WINDOW
    assert "Stop: stopped" in capsys.readouterr().err
    assert seen["at_host"]["OPEN_EXTERNAL_LINKS_IN_BROWSER"] is False, seen


def test_the_live_report_is_written_at_the_final_whistle_only(tmp_path, monkeypatch):
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)
    board = debrief_ui.DebriefController(clock=lambda: 100.0, sink=lambda op: None, playlists=[13],
                                         chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    for msg in (("stage", "x"), ("toggle",), ("chords", {}), ("report",)):
        board.on_message(msg)
    assert board.payload is None and not (tmp_path / "reports").exists()
    board.on_message(("ended", {"match_guid": "0123456789ABCDEF0123456789ABCDEF", "playlist": 13,
                                "own": 3, "opp": 4, "overtime": True,
                                "line": {"score": 226, "goals": 0, "assists": 0, "saves": 1, "shots": 3},
                                "owner_team": 0, "mode": "3v3", "ended_at": 1794420187.0, "goals": [],
                                "disk_low": {"drive": "D:", "free_gb": 8}, "clips_down": {"reason": "x"}}))
    on_disk = json.loads(Path(board.path).read_text(encoding="utf-8"))
    for data in (board.payload, on_disk):
        assert not {"disk_low", "clips_down", "clips", "clips_ready", "clips_total"} & set(data), sorted(data)
        assert data["pill_lead"] == "Loss 3-4" and data["pill_fact"] == "0 goals, 0 assists, 1 save, 3 shots", data
