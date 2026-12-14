"""Real-window check: the app window in the tray makes no bridge call; shown again it refreshes once.

Runs the product's window code (backpost/app.py `_App`: on_closing, show, show_behind, on_shown, `_page_shown`) with the
built app page (backpost/static/app/app.html; run the ui build first) in a real pywebview WebView2 window. The js_api is
a counting stub (no engine, no data root, no network). Two child processes (pywebview starts once per process):

- `shown`: the page polls while shown; the native close (WM_CLOSE to the form: pywebview's closing event, then
  on_closing hides to the tray) -> document.hidden true and 0 bridge calls in 12 s; the tray's Open Backpost and the
  second-instance show (`_App.show`) -> one refresh (status and latest_report once each within 3 s); the title bar's
  close (the page calls window_control('close')) -> 0 calls in 6 s; Rocket League closed (`_App.show_behind`) -> one
  refresh.
- `hidden-start`: the --tray start at login (create_window hidden=True; on_shown) -> no poll for 8 s after the page's
  start; `_App.show` -> one refresh.

`python tools/win_tray.py [--work DIR]` prints one JSON line per mode and ends with `tray: ok` or `tray: FAIL <why>`
(exit 0 / 1). tools/replica_probes.py runs it as the tray probe (TRAY) of the release smoke, with --occasional (sandboxed
per-user folders).
Takes the desktop lock as the other real-window steps do only when the caller does (the probe runner and the lead).
Never starts Rocket League; touches no installed app (the window is this process's own)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "TRAY "
HIDDEN_S = 12.0  # the tray close: no call in this span
HIDDEN2_S = 6.0  # the title-bar close: a shorter second span
REFRESH_S = 3.0  # shown again: the one refresh lands within this (the 5 s poll does not run yet)
START_WAIT_S = 30.0  # the page's first call (WebView2 start under load)
CHILD_TIMEOUT_S = 120.0
WM_CLOSE = 0x0010
ANSWERS = {
    "status": {"state": "watching", "label": "Watching", "rl_connected": False, "last_line": None, "restart_in": None,
               "app_voice": {}, "first_run": False, "disk": None},
    "latest_report": {"latest": None, "empty": {"no_matches": "No matches yet"}},
    "checks": {"running": False, "items": [], "problems": 0},
    "update_status": {"ready": False, "version": None, "applying": False},
    "replays_status": {"signed_in": True, "count": 0},
    "settings": {"form": {}, "error": None},
    "sessions": {"ok": True, "sessions": []},
    "matches": {"ok": True, "sessions": [], "summary": None},
}
API_NAMES = ("latest_report", "status", "matches", "match", "match_stats", "sessions", "session", "progress",
             "progress_stats", "progress_trend", "checks", "run_checks",
             "replays_status", "replays_sign_in", "replays_sign_in_poll", "replays_sign_in_cancel", "replays_open_page",
             "replays_browser_sign_in", "replays_sign_in_code", "replays_clipboard_code", "replays_sign_out", "replays_fetch_now",
             "restart_watching", "settings", "save_settings",
             "data_folder", "choose_data_folder", "startup",
             "set_startup", "update_status", "check_updates", "restart_to_update", "window_control",
             "restart", "first_run_done", "roster", "pick_account", "apply_bindings",
             "open_issues",
             # the journal's calls (Home's dot and Setup's row read journal_today, Progress reads journal_stats)
             "journal_today", "journal_page", "journal_stats", "journal_save", "journal_add_name",
             "journal_rename_name", "journal_remove_name")


def judge(results: dict) -> str:
    """The verdict line of both modes' results ({mode: {"ok": bool, "detail": str}})."""
    bad = [f"{mode}: {r.get('detail') if isinstance(r, dict) else f'no result ({r!r})'}" for mode, r in results.items()
           if not (isinstance(r, dict) and r.get("ok") is True)]
    return "tray: ok" if results and not bad else f"tray: FAIL {'; '.join(bad) or 'no result'}"[:600]


# ---------------------------------------------------------------- child: one window
class _Calls:
    def __init__(self):
        self._lock = threading.Lock()
        self._seen: list[tuple[float, str]] = []

    def add(self, name):
        with self._lock:
            self._seen.append((time.monotonic(), name))

    def since(self, t0):
        with self._lock:
            return [n for t, n in self._seen if t >= t0]


def _stub_api(calls: _Calls, holder: dict):
    def method(name):
        def call(self, *args):
            calls.add(name)
            if name == "window_control":
                if args and args[0] == "close" and holder.get("app") is not None:
                    holder["app"].on_closing()  # as Api.window_control does
                return {"maximized": False}
            return json.loads(json.dumps(ANSWERS.get(name, {})))
        call.__name__ = name
        return call

    cls = type("CountingApi", (), {name: method(name) for name in API_NAMES})
    return cls()


def _hidden(window):
    try:
        return window.evaluate_js("document.hidden")
    except Exception as exc:  # the verdict counts the calls; this only names the mechanism
        return f"unread ({type(exc).__name__})"


def _refresh(calls, t0):
    got = calls.since(t0)
    return got.count("status") == 1 and got.count("latest_report") == 1, got


def child(mode: str) -> dict:
    sys.path.insert(0, str(ROOT))
    import ctypes

    import webview

    from backpost import app as appmod
    page = ROOT / "backpost" / "static" / "app" / "app.html"
    if not (ROOT / "backpost" / "static" / "ui" / "app.js").is_file():
        return {"ok": False, "detail": "no built app bundle (run the ui build first)"}
    calls, holder, out, log = _Calls(), {}, {"mode": mode}, []
    sup = type("Sup", (), {"_log": staticmethod(log.append),
                           "status": staticmethod(lambda: type("S", (), {"state": "watching"})())})()
    app = appmod._App(webview, None, sup, None)
    holder["app"] = app
    window = webview.create_window("Backpost tray check", page.as_uri(), js_api=_stub_api(calls, holder),
                                   width=1000, height=700, hidden=(mode == "hidden-start"), text_select=True)
    app.window = window
    window.events.closing += app.on_closing
    window.events.shown += app.on_shown

    def wait_first(t0):
        end = time.monotonic() + START_WAIT_S
        while time.monotonic() < end and not calls.since(t0):
            time.sleep(0.2)
        return bool(calls.since(t0))

    def page_started():
        end = time.monotonic() + START_WAIT_S
        while time.monotonic() < end:
            try:
                if window.evaluate_js("!!(window.backpostUi && window.backpostHostShown)") is True:
                    return True
            except Exception:  # silent: the page is not up yet
                pass
            time.sleep(0.3)
        return False

    def drive():
        try:
            t0 = time.monotonic()
            started = wait_first(t0) if mode == "shown" else page_started()
            if not started:
                out.update(ok=False, detail=f"the page did not start in {START_WAIT_S:.0f} s")
                return
            fails = []
            if mode == "shown":
                time.sleep(6.0)
                out["shown_calls"] = len(calls.since(t0))
                if "status" not in calls.since(t0):
                    fails.append("no status poll while shown")
                hwnd = ctypes.c_void_p(window.native.Handle.ToInt64())
                user32 = ctypes.WinDLL("user32")
                user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                time.sleep(1.0)
                out["close_hidden"] = _hidden(window)
                out["close_form_visible"] = bool(window.native.Visible)
                t1 = time.monotonic()
                time.sleep(HIDDEN_S)
                out["close_calls"] = calls.since(t1)
                if out["close_form_visible"]:
                    fails.append("the native close left the form visible")
                if out["close_calls"]:
                    fails.append(f"{len(out['close_calls'])} calls in {HIDDEN_S:g} s in the tray "
                                 f"({out['close_calls'][:5]}, document.hidden {out['close_hidden']})")
                t2 = time.monotonic()
                app.show()
                time.sleep(REFRESH_S)
                ok, got = _refresh(calls, t2)
                out["show_calls"] = got
                if not ok:
                    fails.append(f"tray Open: {got}, want status and latest_report once each")
                try:  # the drawn title bar's close
                    window.evaluate_js("void window.pywebview.api.window_control('close')")
                except Exception as exc:
                    fails.append(f"title-bar close did not run ({type(exc).__name__})")
                time.sleep(1.0)
                out["titlebar_hidden"] = _hidden(window)
                t3 = time.monotonic()
                time.sleep(HIDDEN2_S)
                out["titlebar_calls"] = calls.since(t3)
                if out["titlebar_calls"]:
                    fails.append(f"{len(out['titlebar_calls'])} calls in {HIDDEN2_S:g} s after the title-bar close")
                t4 = time.monotonic()
                app.show_behind()
                time.sleep(REFRESH_S)
                ok, got = _refresh(calls, t4)
                out["behind_calls"] = got
                if not ok:
                    fails.append(f"Rocket League closed (show_behind): {got}, want status and latest_report once each")
            else:
                time.sleep(1.0)
                out["start_hidden"] = _hidden(window)
                t1 = time.monotonic()
                time.sleep(8.0)
                out["start_calls"] = calls.since(t1)
                out["first_calls"] = calls.since(t0)
                if any(n in ("status", "latest_report") for n in calls.since(t0)):
                    fails.append(f"the hidden start polled: {calls.since(t0)[:6]} (document.hidden {out['start_hidden']})")
                elif out["start_calls"]:
                    fails.append(f"{len(out['start_calls'])} calls in 8 s at the hidden start")
                t2 = time.monotonic()
                app.show()
                time.sleep(REFRESH_S)
                ok, got = _refresh(calls, t2)
                out["show_calls"] = got
                if not ok:
                    fails.append(f"first show: {got}, want status and latest_report once each")
            out.update(ok=not fails, detail="; ".join(fails) or "no call while hidden, one refresh on each show")
        except Exception as exc:
            out.update(ok=False, detail=f"check error {type(exc).__name__}: {exc}")
        finally:
            out["log"] = [ln for ln in log if "page visibility" in ln or "navigation" in ln][:5]
            app.closing_for_real = True
            try:
                window.destroy()
            except Exception:  # silent: the process ends anyway
                pass

    webview.start(drive, gui="edgechromium")
    return out


# ---------------------------------------------------------------- parent
def run(work: Path | None = None, python: str | None = None) -> dict:
    """Both modes, each in its own child python; {mode: result}."""
    results = {}
    env = dict(os.environ, BACKPOST_NO_LAUNCH="1", PYTHONIOENCODING="utf-8")
    for key in ("BACKPOST_REPLICA", "BACKPOST_PLAYBACK"):
        env.pop(key, None)
    for mode in ("shown", "hidden-start"):
        try:
            proc = subprocess.run([python or sys.executable, str(Path(__file__).resolve()), "child", mode],
                                  cwd=str(work or ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=CHILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            results[mode] = {"ok": False, "detail": f"child timed out after {CHILD_TIMEOUT_S:.0f} s"}
            continue
        line = next((ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith(RESULT_PREFIX)), None)
        if line is None:
            tail = " | ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-4:])
            results[mode] = {"ok": False, "detail": f"child exit {proc.returncode}, no result: {tail}"[:600]}
        else:
            results[mode] = json.loads(line[len(RESULT_PREFIX):])
    return results


def main(argv=None) -> int:
    from ui_bundle_check import require_fresh_ui_bundle  # refuse a stale or missing ui bundle
    argv = require_fresh_ui_bundle(ROOT, sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="win_tray.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", nargs="?", default="run", choices=("run", "child"))
    ap.add_argument("mode", nargs="?", choices=("shown", "hidden-start"))
    ap.add_argument("--work", help="the children's working folder (default: the checkout)")
    args = ap.parse_args(argv)
    if args.cmd == "child":
        try:
            result = child(args.mode or "shown")
        except Exception as exc:
            result = {"ok": False, "detail": f"child error {type(exc).__name__}: {exc}"}
        print(RESULT_PREFIX + json.dumps(result, default=str), flush=True)
        return 0
    if sys.platform != "win32":
        print("tray: unavailable (Windows only)")
        return 0
    results = run(Path(args.work) if args.work else None)
    for mode, result in results.items():
        print(json.dumps({mode: result}, default=str), flush=True)
    line = judge(results)
    print(line, flush=True)
    return 0 if line == "tray: ok" else 1


if __name__ == "__main__":
    sys.exit(main())
