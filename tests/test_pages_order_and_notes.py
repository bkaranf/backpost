"""Regression tests for Matches dateless games, live lookup, download wording/cache, tray/window state,
bridge input guards, and unified controller button names."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from backpost import app as app_mod
from backpost import app_settings, db, lobby, matches, replay_fetch

ROOT = Path(__file__).resolve().parents[1]


def _make_api(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = data_dir / "config.yaml"
    cfg_path.write_text(f"data_dir: {data_dir.as_posix()}\nplayer_ids: ['Epic:me']\n", encoding="utf-8")
    sup = types.SimpleNamespace(data_dir=data_dir, config_path=cfg_path, log=lambda *a, **k: None)
    return app_mod.Api(sup, reports_dir, cfg_path), data_dir, cfg_path


def test_dateless_game_does_not_break_matches_page(tmp_path: Path):
    """A stored game with an empty played_at date still renders in Matches without raising."""
    con = db.connect(tmp_path / "backpost.db")
    try:
        con.execute(
            "INSERT INTO games (path, played_at, playlist_id, own_score, opp_score, won) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("old.replay", "", 11, 3, 2, 1),
        )
        con.commit()
        cfg = types.SimpleNamespace(data_dir=tmp_path, playlists=[11], player_ids=["Epic:me"])
        res = matches.match_list(con, tmp_path / "reports", cfg)
        assert res["ok"] is True
        rows = [r for s in res["sessions"] for r in s["rows"]]
        assert len(rows) == 1
        assert rows[0]["played_at"] == ""
    finally:
        con.close()


def test_live_match_lookup_finds_older_live_match_and_read_game(tmp_path: Path):
    """Targeted live_match lookup finds a live-only match by GUID or returns game_id if already read."""
    con = db.connect(tmp_path / "backpost.db")
    try:
        con.execute(
            "INSERT INTO matches (match_guid, playlist, own_score, opp_score, won, outcome, ended_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("AAAA-BBBB-1111", 11, 2, 1, 1, "win", "2026-12-01T12:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO games (path, played_at, playlist_id, own_score, opp_score, won, match_guid) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("done.replay", "2026-12-02T12:00:00+00:00", 11, 4, 1, 1, "CCCC-DDDD-2222"),
        )
        con.commit()
        cfg = types.SimpleNamespace(data_dir=tmp_path, playlists=[11], player_ids=["Epic:me"])
        live_res = matches.live_match(con, tmp_path / "reports", cfg, "aaaabbbb1111")
        assert live_res["ok"] is True
        assert live_res["row"]["match_guid"] == "AAAA-BBBB-1111"

        game_res = matches.live_match(con, tmp_path / "reports", cfg, "ccccdddd2222")
        assert game_res["ok"] is True
        assert game_res["game_id"] >= 1
    finally:
        con.close()


@pytest.mark.parametrize("owed, note", [(False, "No replay"), (True, "Replay coming")])
def test_a_live_match_of_a_finished_session_opens_with_its_row_of_the_list(tmp_path: Path, monkeypatch, owed, note):
    """The owner's pick: every live-only row of Session opens. The match lies in a finished session, once with its
    replays still to download."""
    monkeypatch.setattr(app_settings, "replay_download_state", lambda: "on")
    con = db.connect(tmp_path / "backpost.db")
    try:
        run = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                          ("2026-12-01T11:30:00+00:00", "2026-12-01T12:30:00+00:00")).lastrowid
        db.insert_match(con, "AAAA-BBBB-1111", "2026-12-01T12:00:00+00:00", "2v2", 11, 2, 1, 1, "win", "rules",
                        "Epic:me")
        if owed:
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                        (replay_fetch.FETCH_OWED_KEY.format(run), "2026-12-01T12:30:00+00:00"))
        con.commit()
        cfg = types.SimpleNamespace(data_dir=tmp_path, playlists=[11], player_ids=["Epic:me"])
        [session] = matches.match_list(con, tmp_path / "reports", cfg)["sessions"]
        got = matches.live_match(con, tmp_path / "reports", cfg, "aaaabbbb1111")
        assert got["row"]["note"] == note
        assert got == {"ok": True, "row": session["rows"][0], "session": session["label"]}
    finally:
        con.close()


def test_fetch_now_clears_replay_count_cache_and_uses_non_repeating_failure_wording(tmp_path: Path, monkeypatch):
    """Manual download clears the 60 s folder count cache on success and avoids repeated failure text."""
    api, data_dir, _ = _make_api(tmp_path)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    monkeypatch.setattr(app_settings, "_demos_folder", lambda cfg, docs: str(demos))

    class FakeFetcher:
        def __init__(self, *a, **k):
            self.last_failed = 0
            self.last_error = ""

        def fetch_now(self):
            return 2

    monkeypatch.setattr(replay_fetch, "ReplayFetcher", FakeFetcher)
    api._replay_count_cache = (999999999.0, 0, (0, {"state": "empty", "level": "empty", "text": "empty"}))
    api._fetch_now()
    assert api._replay_count_cache is None

    class FailFetcher(FakeFetcher):
        def fetch_now(self):
            self.last_failed = 2
            self.last_error = "network timeout"
            return 0

    monkeypatch.setattr(replay_fetch, "ReplayFetcher", FailFetcher)
    api._fetch_now()
    msg = api._fetch_state["message"]
    assert msg == "2 replays didn't download. Backpost tries again.", msg


def test_bridge_methods_guard_odd_data(tmp_path: Path, monkeypatch):
    """save_settings, set_startup, and _last_fetch handle odd inputs safely instead of raising."""
    api, data_dir, _ = _make_api(tmp_path)

    # save_settings with non-iterable player_ids
    res = api.save_settings({"player_ids": 12345})
    assert res["ok"] is False
    assert res.get("field") == "player_ids"

    # set_startup("false") must pass False, not True
    seen = []
    monkeypatch.setattr(app_settings, "startup_here", lambda: True)
    monkeypatch.setattr(app_settings, "set_startup", lambda on: seen.append(on) or None)
    monkeypatch.setattr(app_settings, "startup_enabled", lambda: False)
    r = api.set_startup("false")
    assert r["ok"] is True
    assert seen == [False]

    # _last_fetch with non-integer count returns None instead of raising
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "replay-fetch.json").write_text(json.dumps({"time": "2026-12-20T12:00:00Z", "count": "bad"}), encoding="utf-8")
    assert api._last_fetch() is None


def test_window_state_persists_maximized_flag(tmp_path: Path, monkeypatch):
    """save_window_rect(..., maximized=True) and load_window_state() keep the maximized state."""
    rect_file = tmp_path / "window.json"
    monkeypatch.setattr(app_settings, "window_rect_path", lambda: rect_file)
    assert app_settings.save_window_rect((100, 120, 1280, 800), maximized=True) is None
    assert app_settings.load_window_rect() == (100, 120, 1280, 800)
    assert app_settings.load_window_state() == ((100, 120, 1280, 800), True)

    assert app_settings.save_window_rect((100, 120, 1280, 800), maximized=False) is None
    assert app_settings.load_window_state() == ((100, 120, 1280, 800), False)


def test_tray_open_latest_runs_off_thread_and_shows_window_even_when_empty():
    """open_latest runs on a worker thread and shows the window even when there is no latest match."""
    done = threading.Event()
    shown = []
    threads = []
    app_obj = app_mod._App.__new__(app_mod._App)
    app_obj.window = object()
    app_obj._latest = lambda: (threads.append(threading.current_thread().name), None)[1]
    app_obj.show = lambda: (shown.append(True), done.set())

    app_obj.open_latest()
    assert done.wait(2.0), "open_latest worker did not finish"
    assert shown == [True]
    assert threads and threads[0] == "backpost-open-latest"


def test_pad_caps_uses_unified_stick_press_names():
    """Controller button names match across lobby.PADS, lobby.PAD_CAPS, and Settings."""
    assert lobby.PAD_CAPS["l3"] == "Left stick press"
    assert lobby.PAD_CAPS["r3"] == "Right stick press"


# The app's window: a real WinForms form with the app's title bar. The form keeps a state and a place of its own beside
# those of Windows, and a hidden form only notes a new state. Each run gets its own hidden desktop and STA thread, so
# nothing shows on the player's screen and the desktop closes after the thread exits.
REAL_WINDOW = """
import ctypes, json, os, sys, types
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.CreateDesktopW.restype = user32.GetActiveWindow.restype = ctypes.c_void_p
user32.SetThreadDesktop.argtypes = user32.CloseDesktop.argtypes = [ctypes.c_void_p]
desk = ctypes.c_void_p(user32.CreateDesktopW(f"backpost-window-test-{os.getpid()}", None, None, 0, 0x10000000, None))
if not desk:
    sys.exit(f"CreateDesktopW failed ({ctypes.get_last_error()})")
RESTORE = 9
WATCH = {0x0006: "WM_ACTIVATE", 0x0007: "WM_SETFOCUS", 0x0008: "WM_KILLFOCUS", 0x001C: "WM_ACTIVATEAPP", 0x0086: "WM_NCACTIVATE"}


def state(hwnd):
    return {"visible": bool(user32.IsWindowVisible(hwnd)), "minimized": bool(user32.IsIconic(hwnd)),
            "maximized": bool(user32.IsZoomed(hwnd))}


def place(hwnd):
    rc = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rc))
    return [rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top]


# The monitor as Windows reads it, with a taskbar of 60 px at the left and one of 48 px at the top
class Taskbar:
    def __init__(self, real):
        self.real = real

    def __getattr__(self, name):
        return getattr(self.real, name)

    def GetMonitorInfoW(self, monitor, info):
        done = self.real.GetMonitorInfoW(monitor, info)
        info._obj.rcWork.left += 60
        info._obj.rcWork.top += 48
        return done


def body():
    # SetThreadDesktop must precede COM STA init: STA creates a hidden OLE window on the current desktop, which makes
    # a later SetThreadDesktop fail with ERROR_BUSY (170).
    if not user32.SetThreadDesktop(desk):
        sys.exit(f"still on the player's desktop ({ctypes.get_last_error()})")
    from backpost import wincom
    uninit = wincom._co_init()
    import clr
    clr.AddReference("System.Windows.Forms")
    from System.Threading import Thread
    from System.Windows.Forms import Form, FormWindowState
    if str(Thread.CurrentThread.GetApartmentState()) != "STA":
        sys.exit(f"expected STA thread, got {Thread.CurrentThread.GetApartmentState()}")
    from backpost import app, app_settings, display_scale
    app_settings.window_rect_path = lambda: Path(sys.argv[1]) / "window.json"

    def window(name, game=False):
        form = Form()
        form.Show()
        hwnd = ctypes.c_void_p(form.Handle.ToInt64())
        a = app._App(None, None, types.SimpleNamespace(log=lambda *_a, **_k: None), types.SimpleNamespace())
        a.window = types.SimpleNamespace(native=form, show=form.Show, evaluate_js=lambda _script: None,
                                         restore=lambda: setattr(form, "WindowState", FormWindowState.Normal))
        a._title_bar = app._TitleBar(form)
        a._game_in_front = lambda: game
        a._scale_mode = lambda: "auto"
        user32.SetWindowPos(hwnd, None, 60, 70, 900, 600, app.SWP_NOZORDER | app.SWP_NOACTIVATE)
        if "start" in name:  # A start in the tray hides the form first
            form.Hide()
        form.WindowState = FormWindowState.Maximized if "maximized" in name else FormWindowState.Minimized
        if "tray" in name:
            form.Hide()
        return a, form, hwnd

    out = {}
    for name in ("tray maximized", "tray minimized", "tray start maximized"):
        a, form, hwnd = window(name)
        a._reset_app_position()
        target = list(app_settings.load_window_state()[0])
        out["reset " + name] = {"after": state(hwnd), "place": place(hwnd), "target": target}
        if "start" in name:  # Again, with the window's own place at the first place: nothing has to move
            form.Hide()
            form.WindowState = FormWindowState.Maximized
            a._reset_app_position()
            out["reset " + name].update(after=state(hwnd), place=place(hwnd))
        form.Dispose()

    a, form, hwnd = window("tray start maximized")
    a._save_rect()
    other = Form()
    other.Show()
    other_ptr = ctypes.c_void_p(other.Handle.ToInt64())
    c, messages = a._title_bar._comctl, []
    cb = a._title_bar.PROC(lambda h, m, w, l, _u, _r: (
        messages.append(["form" if h == hwnd.value else "other", WATCH[m], int(w)]) if m in WATCH else None,
        c.DefSubclassProc(h, m, w, l),
    )[1])
    for target in (hwnd, other_ptr):
        assert c.SetWindowSubclass(target, cb, 0xC185, 0)
    front = user32.GetActiveWindow()
    a.show_behind()
    after_front = user32.GetActiveWindow()
    for target in (hwnd, other_ptr):
        c.RemoveWindowSubclass(target, cb, 0xC185)
    out["behind"] = {
        "saved": app_settings.load_window_state(), "after": state(hwnd),
        "form": hwnd.value, "other": other_ptr.value, "before": front, "after_front": after_front,
        "messages": messages,
    }
    a.window.restore()
    out["behind"]["restored"] = place(hwnd)
    form.Hide()
    out["behind"]["closed"] = not state(hwnd)["visible"]
    form.Dispose()
    other.Dispose()

    a, form, hwnd = window("minimized")
    user32.ShowWindow(hwnd, RESTORE)
    form.WindowState = FormWindowState.Maximized
    a.window.restore()
    out["kept"] = place(hwnd)
    form.Dispose()

    for name in ("tray maximized", "tray minimized", "minimized", "maximized", "maximized, taskbar top and left"):
        if "taskbar" in name:
            display_scale._u32 = Taskbar(display_scale._u32)
        a, form, hwnd = window(name, game=True)
        a._save_rect()
        saved, before = app_settings.load_window_state(), state(hwnd)
        a._reset_app_position()
        after, target = state(hwnd), list(app_settings.load_window_state()[0])
        if "tray" in name:
            a.show()
            a.window.restore()
        else:
            user32.ShowWindow(hwnd, RESTORE)  # As the taskbar button does
        out[name] = {"saved": saved, "before": before, "after": after, "target": target, "restored": place(hwnd)}
        form.Dispose()

    if uninit:
        wincom._ole32.CoUninitialize()
    return out


with ThreadPoolExecutor(1) as pool:
    out = pool.submit(body).result()
if not user32.CloseDesktop(desk):
    sys.exit(f"CloseDesktop failed ({ctypes.get_last_error()})")
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def real_window(tmp_path_factory):
    run = subprocess.run([sys.executable, "-c", REAL_WINDOW, str(tmp_path_factory.mktemp("window"))],
                         cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.splitlines()[-1])


@pytest.mark.slow
@pytest.mark.parametrize("name", ["tray maximized", "tray minimized", "tray start maximized"])
def test_reset_from_the_tray_opens_the_window_at_its_first_place(real_window, name):
    """Reset app position was lost while the hidden window was maximized or minimized, and the log said done."""
    got = real_window[f"reset {name}"]
    assert got["after"] == {"visible": True, "minimized": False, "maximized": False}, got
    assert got["place"] == got["target"], got


@pytest.mark.slow
def test_a_window_left_maximized_stays_so_after_a_start_in_the_tray(real_window):
    """It opens as the player left it: a run that never showed the window saves it so, and the open after a match shows
    it so and leaves the focus where it is."""
    got = real_window["behind"]
    detail = (
        f"form={got['form']} other={got['other']} before={got['before']} "
        f"after_front={got['after_front']} messages={got['messages']} after={got['after']}"
    )
    assert got["saved"] == [[60, 70, 900, 600], True], got
    assert got["other"] and got["before"] == got["other"], detail
    assert got["after"] == {"visible": True, "minimized": False, "maximized": True} and got["after_front"] == got["before"], detail
    assert got["messages"] == [], detail
    assert got["restored"] == [60, 70, 900, 600] and got["closed"], got


@pytest.mark.slow
def test_a_restored_window_has_the_place_it_had(real_window):
    """After a minimize and after a maximize. It grew by the height of the dropped caption each time."""
    assert real_window["kept"] == [60, 70, 900, 600]


@pytest.mark.slow
@pytest.mark.parametrize("name", ["tray maximized", "tray minimized", "minimized", "maximized"])
def test_reset_while_the_game_runs_opens_nothing_and_places_the_next_restore(real_window, name):
    """Nothing may open over the game, and Reset app position is not lost (a minimized or maximized window)."""
    got = real_window[name]
    assert got["before"]["visible"] is not name.startswith("tray"), got
    assert got["before"][name.split()[-1]] is True, got
    assert got["after"] == got["before"], got
    assert got["restored"] == got["target"] != [60, 70, 900, 600], got


@pytest.mark.slow
def test_a_maximized_window_saves_the_place_it_restores_to(real_window):
    """The next start opens maximized, and Restore then gives the window its own size, not the screen's."""
    assert real_window["maximized"]["saved"] == [[60, 70, 900, 600], True], real_window["maximized"]


@pytest.mark.slow
def test_a_taskbar_at_the_top_or_left_does_not_move_the_saved_place(real_window):
    """Windows counts the restore place of a window from the work area. The saved place is in screen pixels, else a
    maximized window's place moves by the taskbar at each start."""
    got = real_window["maximized, taskbar top and left"]
    x, y, w, h = got["target"]
    assert got["saved"] == [[60 + 60, 70 + 48, 900, 600], True], got
    assert got["restored"] == [x - 60, y - 48, w, h], got
