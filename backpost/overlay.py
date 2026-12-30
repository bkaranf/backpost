"""In-game post-game overlay: the debrief controller and its host process (backpost.debriefwin) over Rocket League,
the hotkeys and the open-in-app route. Other threads post through a queue; the overlay thread drains it.
The classic tk card is gone. One fault of the loop or of a window does not end the overlay; faults that keep coming
turn it off (a debrief fallback) until the app's Restart button or an engine start."""
from __future__ import annotations

import ctypes
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from backpost import brand
from backpost import app_engine, frozen, opener, report_fmt, winjob
from backpost.opener import RL_EXE, image_name, rl_foreground
from backpost.logutil import warn

POLL_MS = 100
# With Rocket League not seen and nothing to show, the overlay thread waits on its queue this long between ticks
# (a queued message wakes it at once); the game start is then seen within IDLE_WAIT_S + opener.NOT_SEEN_TTL_S
IDLE_WAIT_S = 2.0
ABANDONED = "Match abandoned"
ENDED_EARLY = "Ended early"  # A teammate left / forfeit after live play
REPORT_HIDDEN_PHASES = ("live", "countdown", "replay")  # a goal replay is mid-match
REPORT_CONFIRMED_PHASES = ("ended", "menu")  # post-game or menu, confirmed by the Stats API
SHOWN_MATCH = "shown"  # pending_report of a chord: the match is picked when it opens
PAD_SHOWN_MATCH = "shown by pad"  # The same of a controller press; a match drops it (_open_step)
REPORT_NO_SAFE_WINDOW = 20  # backpost.debriefwin exit code: it could not start without taking the foreground
# A fault in a turn of the overlay loop: the wait after it, and how many within the window turn the overlay off
LOOP_FAULT_WAIT_S, LOOP_FAULTS, LOOP_FAULT_WINDOW_S = 1.0, 5, 60.0
REPORT_CLOSE_GRACE_S = 1.0  # a stopping debrief host still alive after this is killed
DEBRIEF_QUIT_GRACE_S = 1.5  # After `quit` the host gets this long to run its queued ops and exit on its own
# The debrief host starts warm (all windows hidden) once Rocket League is seen running, outside a match, and
# stays up through the matches until Rocket League closes, so the first pill is a show, not a host start.
WARM_LINE = "debrief: host warming pid {pid}"
WARM_FAILED_LINE = "debrief: warm host failed ({reason}); cold start at the next pill"
NO_APP_LINE = f"report: {brand.NAME} app not running"
REPORT_SENT_LINE = f"report: sent to {brand.NAME} app"  # Every successful signal_open
NO_ANSWER_LINE = f"report: {brand.NAME} app did not answer"
# The report chord is a round trip. One decision line per chord: the Backpost app in front with Rocket League
# running brings Rocket League back (the deferred resume then unpauses it); else the chord opens the report.
CHORD_OPEN_LINE = "report: chord opens the report (front {desc})"
BACK_TO_RL_LINE = "report: back to Rocket League"
BACK_TO_RL_MSG = ("back_to_rl",)  # Queued by the hotkey thread after the round trip; the tick closes an open sheet
BACK_TO_RL_FAILED_LINE = "report: back to Rocket League failed ({reason})"
APP_IMAGE = brand.APP_EXE.lower()  # the Backpost app (Backpost.exe; the engine is backpost-engine.exe)
DEV_APP_IMAGES = ("python.exe", "pythonw.exe")  # from source: the app is the engine's parent python process
# Windows shell islands (flyouts, Start, search, taskbar) are not another app. Matched on the
# opener.window_desc text "<image> <class>": image in the first tuple and class in the second.
SHELL_ISLANDS = (("explorer.exe", "ShellExperienceHost.exe", "StartMenuExperienceHost.exe", "SearchHost.exe"),
                 ("XamlExplorerHostIslandWindow", "Windows.UI.Core.CoreWindow", "Shell_TrayWnd",
                  "Shell_SecondaryTrayWnd", "ForegroundStaging"))  # Explorer's ForegroundStaging step too
SHELL_ISLAND_LINE = "debrief: shell island in front ("  # Logged once per episode as "<desc>), kept"
# A surface hides for another app only after that app has held the front this long (on consecutive polls);
# a shorter focus change (a toast, a staging window, a quick Alt+Tab) leaves the pill and the sheet as they are
FOREGROUND_HIDE_S = 1.5
_now = time.monotonic  # The debounce clock (tests replace it)
AWAY_LINE = "debrief: {front} in front, hide in {s} s unless Rocket League returns"
FOLLOW_LINE = "debrief: host closed the sheet (window gone)"  # The engine follows the host's own close
# The toggle that closes a sheet without the focus gives the front back to the app in front at the open
FRONT_BACK_LINE = "debrief: chord gave the front back to {desc}"
FRONT_BACK_FAILED_LINE = "debrief: chord front back to {desc} failed ({reason})"
SHEET_TITLE = f"{brand.NAME} debrief sheet"  # the sheet window's title (backpost/debriefwin.py _Host.create)


def open_failure_line(reason) -> str:
    """The log line for an open request the app did not take, by app_signal.last_signal_reason."""
    if not reason or reason == "no_app":
        return NO_APP_LINE
    if reason == "no_answer":
        return NO_ANSWER_LINE
    return f"report: {brand.NAME} app open failed {reason}"


class Line(str):
    """A text line of the card/summary with its look: style is one of result, head, row, me, text, strong, dim;
    table lines (head/row/me) separate cells with tabs; team (0/1) colours a row's team bar."""

    def __new__(cls, text: str, style: str = "text", team: int | None = None):
        obj = str.__new__(cls, text)
        obj.style, obj.team = style, team
        return obj


def open_allowed(phase: str, rl_foreground: bool = False) -> bool:
    """A report request may go to the Backpost app (which then comes to the front) only when post-game or menu is
    confirmed. Never in live play, a kickoff countdown or a goal replay; with the phase unknown (Stats API socket
    closed, no match seen) only while RocketLeague.exe is not the foreground process."""
    if phase in REPORT_HIDDEN_PHASES:
        return False
    if phase in REPORT_CONFIRMED_PHASES:
        return True
    return not rl_foreground


_LIVE_TARGET = re.compile(r"^live-[0-9A-Za-z]+$")


def newest_played_game(reports_dir) -> int | None:
    """The game id of the
    match played last (matches.latest_game_id) in the data root's backpost.db (reports_dir.parent, as
    app.Api._db_path); None when there is none or the database cannot be read."""
    from backpost import matches
    try:
        return matches.latest_game_id(Path(reports_dir).parent / brand.DB_NAME)
    except (sqlite3.Error, OSError) as exc:
        warn("overlay", exc, "newest game read", once="overlay-newest-game")
        return None


def open_target(text) -> str | int | None:
    """What an open request names for the app: "live-<guid>" (a live-only match) or a game id (int,
    "#match/<id>" in the app). Anything else (a file path) is no target."""
    text = str(text).strip()
    if _LIVE_TARGET.match(text):
        return text
    found = re.fullmatch(r"(?:#?match/)?(\d+)", text)
    return int(found.group(1)) if found else None


def _result(own: int, opp: int, won: bool | None = None) -> str:
    """The result line. `won` is the known winner: a forfeit can end on a level or trailing score. None: the score."""
    word = ("Win" if won else "Loss") if won is not None else "Win" if own > opp else "Loss" if own < opp else "Draw"
    return f"{word} {report_fmt.score_text(own, opp)}"  # The one result form, word and hyphen


def match_card(state) -> list[str]:
    """The match card at the first end event: one result line, the result and corrected score or an abandoned
    label (the product reads card[0]). No replay/full-analysis tail (replays only arrive after RL closes)."""
    team = getattr(state, "owner_team", None)
    scores = dict(getattr(state, "scores", {}) or {})
    early = getattr(state, "ended_early", False) is True  # Decided by the score, labelled
    if getattr(state, "no_contest", False) or (getattr(state, "abandoned", False) and not early):
        return [Line(ABANDONED, "result")]
    if team is not None:
        opp = max((s for t, s in scores.items() if t != team), default=0)
        winner = getattr(state, "winner_team", None)
        label = _result(scores.get(team, 0), opp, None if winner is None else winner == team)
        return [Line(f"{label} · {ENDED_EARLY}" if early else label, "result")]
    return [Line(f"Blue {report_fmt.score_text(scores.get(0, 0), scores.get(1, 0))} Orange", "result")]


# ---------- Win32 ----------

MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x2, 0x4, 0x4000
WM_HOTKEY = 0x0312
WM_MAIN_KEYS = 0x8000 + 22  # WM_APP + 22: Rocket League started (wParam 1) or closed (0); (un)register ids 1 and 2
WM_BIND_KEYS = 0x8000 + 23  # WM_APP + 23: config.yaml holds new bindings for ids 1 and 2; register them again
REBIND_LINE = "overlay: hotkey {action} now {spec}"
REBIND_REFUSED_LINE = "overlay: hotkey {action} {spec} unavailable (in use); {old} kept"
PM_NOREMOVE = 0
DEFAULT_TOGGLE, DEFAULT_REPORT = "ctrl+shift+f8", "ctrl+shift+r"
DEFAULT_LOBBY, LOBBY_ID = "ctrl+shift+l", 6  # The lobby chord and its hotkey id (1, 2: toggle, report)
LOBBY_KEY_MSG = "lobby_key"  # ("lobby_key", "chord" | "pad"), queued by the hotkey thread or the pad poll
LOBBY_NO_HOST_LINE = "lobby: no overlay host; match {guid} not shown"
RESTART_MSG = "restart overlay"  # Overlay.restart
DEVICE_MSG = "device"  # ("device", "controller" | "keyboard"), queued by the input device poll on a change
# The ops after which Backpost's own Esc must not read as the keyboard (and `rl` with "resume": the host's
# deferred resume Esc, _send_debrief)
QUIET_OPS = ("sheet", "hide", "pill")
_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "shift": MOD_SHIFT, "alt": 0x1, "win": 0x8}


def parse_hotkey(spec: str) -> tuple[int, int]:
    """"ctrl+shift+f8" -> (modifiers, virtual key); modifiers ctrl/shift/alt/win, key a letter, digit or F1-F24,
    or a bare mouse button mouse3..mouse5. Raises ValueError when the text is not such a combination."""
    from backpost import hotkeys
    parts = [p.strip().lower() for p in str(spec).split("+") if p.strip()]
    if len(parts) == 1 and parts[0] in hotkeys.MOUSE_BUTTONS:
        return 0, hotkeys.MOUSE_BUTTONS[parts[0]]
    if not parts or any(p not in _MODS for p in parts[:-1]):
        raise ValueError(f"bad hotkey {spec!r}")
    key, mods = parts[-1], 0
    for p in parts[:-1]:
        mods |= _MODS[p]
    if len(key) == 1 and key.isalnum():
        return mods, ord(key.upper())
    if key[0] == "f" and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return mods, 0x6F + int(key[1:])  # VK_F1 = 0x70
    raise ValueError(f"bad hotkey {spec!r}")


def hotkey_state_path() -> Path:
    """hotkeys.json in frozen.state_dir(), the engine's last register pass of the two chords."""
    return frozen.state_dir() / "hotkeys.json"


def write_hotkey_state(hotkeys: dict, ok: dict, refused: dict | None = None) -> None:
    """Store which of the two chords Windows gave the engine at its last register pass (Rocket League
    just started): {"toggle": {"chord": "ctrl+shift+f8", "ok": true}, "report": {...}}. The app's Settings page reads
    it (each slot's state in Api.settings `slots`). A new binding Windows refused while the old one stayed adds
    "refused": "<new chord>" to its row (`refused` by action). Never raises."""
    import json
    try:
        state = {action: {"chord": spec, "ok": bool(ok.get(action))} for spec, action in hotkeys.values()}
        for action, spec in (refused or {}).items():
            if action in state:
                state[action]["refused"] = spec
        path = hotkey_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"overlay: hotkey state not written ({type(exc).__name__})", flush=True)


def read_hotkey_state() -> dict:
    """The stored register pass, {} when there is none or it cannot be read."""
    import json
    try:
        data = json.loads(hotkey_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):  # silent: no register pass stored yet
        return {}
    return data if isinstance(data, dict) else {}


def hotkey_states(chords: dict) -> dict:
    """Per action ("toggle", "report") what the last register pass said about the chord config.yaml holds
    now: "ok" (Windows gave it to Backpost, or a polled mouse button), "taken" (another program held it), None
    (no pass with this chord yet). A row whose "refused" chord is the one config.yaml holds is "taken" too.
    "not_set" for a key that is not set ("off": never registered)."""
    from backpost import hotkeys
    stored, out = read_hotkey_state(), {}
    for action, chord in chords.items():
        if hotkeys.is_not_set(chord):
            out[action] = "not_set"
            continue
        if hotkeys.is_mouse(chord):
            out[action] = "ok"
            continue
        row = stored.get(action)
        if not isinstance(row, dict):
            out[action] = None
            continue
        want = str(chord or "").lower()
        if str(row.get("refused") or "").lower() == want:
            out[action] = "taken"
        elif str(row.get("chord") or "").lower() == want:
            out[action] = "ok" if row.get("ok") is True else "taken"
        else:
            out[action] = None
    return out

if sys.platform == "win32":
    from ctypes import wintypes

    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    _u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wintypes.UINT]
    _u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    _u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                  wintypes.UINT]
    _u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _u32.PostThreadMessageW.restype = wintypes.BOOL  # 0 is a failed post, kept for a retry
    _u32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _u32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _u32.IsWindow.argtypes = [wintypes.HWND]
    _u32.IsWindowVisible.argtypes = [wintypes.HWND]
    _u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _u32.GetWindow.restype = wintypes.HWND
    _u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _u32.GetForegroundWindow.argtypes = []  # rl_main_front compares it with rl_main_window's HWND
    _u32.GetForegroundWindow.restype = wintypes.HWND
    _u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _u32.MonitorFromWindow.restype = wintypes.HANDLE
    _u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _u32.IsIconic.argtypes = [wintypes.HWND]
    _u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _u32.BringWindowToTop.argtypes = [wintypes.HWND]
    _u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _u32.GetAsyncKeyState.restype = ctypes.c_short
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def set_dpi_awareness() -> None:
    """Per-monitor DPI awareness (SetProcessDpiAwareness(2)) so window and capture coordinates are physical
    pixels; call before any window or capture. Failure (already set, older Windows) is ignored."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception as exc:
        warn("overlay", exc, "DPI awareness")


def _job_for(proc) -> int | None:
    """A kill-on-close Job Object holding `proc`."""
    job = None
    try:
        job = winjob.create()
        winjob.assign(job, int(proc._handle))
    except OSError as exc:
        warn("overlay", exc, "job object")
        winjob.close(job)
        return None
    return job


_rl_hwnd_cache: int | None = None


def _is_rl_main_window(hwnd: int) -> bool:
    if not hwnd:
        return False
    is_win = getattr(_u32, "IsWindow", None)
    if is_win is not None and not is_win(hwnd):
        return False
    if not (_u32.IsWindowVisible(hwnd) and not _u32.GetWindow(hwnd, 4)):  # GW_OWNER
        return False
    pid = wintypes.DWORD(0)
    _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return image_name(pid.value) == RL_EXE


def rl_main_window() -> int | None:
    """The visible, unowned top-level window of RocketLeague.exe, or None."""
    global _rl_hwnd_cache
    cached = _rl_hwnd_cache
    if cached and _is_rl_main_window(cached):
        return cached
    _rl_hwnd_cache = None
    found: list[int] = []

    def visit(hwnd, _):
        if _u32.IsWindowVisible(hwnd) and not _u32.GetWindow(hwnd, 4):  # GW_OWNER
            pid = wintypes.DWORD(0)
            _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if image_name(pid.value) == RL_EXE:
                found.append(hwnd)
                return False
        return True

    _u32.EnumWindows(_WNDENUMPROC(visit), 0)
    if found:
        _rl_hwnd_cache = found[0]
        return found[0]
    return None


PILL_TITLE = f"{brand.NAME} debrief pill"  # the pill window's title (backpost/debriefwin.py _Host.create)


def host_pill_shown(pid: int, u32=None) -> bool | None:
    """True once the debrief host `pid` shows its pill window: visible at full alpha (debriefwin._reveal shows
    the window at alpha 0, waits for the page's painted frame, then reaches 255). False: no such window yet, hidden,
    or still arriving. None: the alpha cannot be read."""
    u32 = u32 or _u32
    hwnd = host_window(pid, PILL_TITLE, u32)
    if not hwnd or not u32.IsWindowVisible(hwnd):
        return False
    alpha, flags = ctypes.c_ubyte(0), wintypes.DWORD(0)
    if not u32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags)):
        return None
    return alpha.value == 255


def host_window(pid: int, title: str, u32=None) -> int | None:
    """The top-level window of process `pid` titled `title` (a debrief host surface), or None."""
    u32 = u32 or _u32
    found: list[int] = []

    def visit(hwnd, _):
        owner = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            text = ctypes.create_unicode_buffer(64)
            u32.GetWindowTextW(hwnd, text, 64)
            if text.value == title:
                found.append(hwnd)
                return False
        return True

    u32.EnumWindows(_WNDENUMPROC(visit), 0)
    return found[0] if found else None


def rl_main_front(u32=None) -> bool:
    """Rocket League's main window (rl_main_window) is the foreground window. The one "RL in front" rule
    for an Esc to RL: the host checks it before its pause and resume Esc (debriefwin._Host._rl_in_front, with
    its own user32), the engine before it sends the owed resume nudge (Overlay._tick_debrief). Never
    playback-aware (the host inherits BACKPOST_PLAYBACK). An error counts as not in front."""
    try:
        rl = rl_main_window()
        return bool(rl) and (_u32 if u32 is None else u32).GetForegroundWindow() == rl
    except Exception as exc:
        warn("overlay", exc, "Rocket League front check", once="overlay-rl-front")
        return False


def app_in_front(pid: int | None = None) -> bool:
    """The foreground window belongs to the Backpost app: image Backpost.exe (installed, test sandbox), or, from
    source, the engine's parent python process (the app started the engine). `pid`: the foreground pid
    (opener.foreground_pid when None). An error counts as not in front."""
    try:
        pid = opener.foreground_pid() if pid is None else pid
        if not pid:
            return False
        if image_name(pid) == APP_IMAGE:
            return True
        parent = os.getppid()
        return bool(parent) and pid == parent and image_name(parent) in DEV_APP_IMAGES
    except Exception as exc:
        warn("overlay", exc, "app front check", once="overlay-app-front")
        return False


def bring_to_front(hwnd, u32=None) -> str | None:
    """Put window `hwnd` (Rocket League's main window) in the foreground; None when it worked, else the reason.
    Restores it when minimized, then SetForegroundWindow. Windows allows that while this process holds the
    foreground right, which the report chord's WM_HOTKEY gives it until the next input goes elsewhere (the chord's
    key-up), so the hotkey thread calls this at once (Overlay._hotkey_pressed). No input injection and no
    thread-input sharing (EAC). Never raises."""
    u32 = _u32 if u32 is None else u32
    try:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.BringWindowToTop(hwnd)
        if u32.SetForegroundWindow(hwnd) or u32.GetForegroundWindow() == hwnd:
            return None
        return "refused"
    except Exception as exc:
        return type(exc).__name__


def rl_monitor_rect() -> tuple[int, int, int, int]:
    """Rocket League's full physical monitor rectangle, falling back to primary."""
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    hwnd = rl_main_window()
    monitor = _u32.MonitorFromWindow(hwnd, 1)  # MONITOR_DEFAULTTOPRIMARY
    info = MonitorInfo()
    info.cbSize = ctypes.sizeof(info)
    if monitor and _u32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        rect = info.rcMonitor
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    return 0, 0, _u32.GetSystemMetrics(0), _u32.GetSystemMetrics(1)


def is_shell_island(desc: str) -> bool:
    """`desc` ("<image> <class>", opener.window_desc) names a Windows shell island
    (SHELL_ISLANDS). Under playback (BACKPOST_PLAYBACK=1) or the test sandbox (BACKPOST_REPLICA=1, launch.cmd) only,
    python.exe with an island class counts too: the test sandbox's S4S window (never in production)."""
    image, _, klass = str(desc).partition(" ")
    images, classes = SHELL_ISLANDS
    if klass.strip() not in classes:
        return False
    low = image.lower()
    if low in {i.lower() for i in images}:
        return True
    return low == "python.exe" and "1" in (os.environ.get("BACKPOST_PLAYBACK"), os.environ.get("BACKPOST_REPLICA"))


def is_rl_desc(desc: str) -> bool:
    """`desc` ("<image> <class>", opener.window_desc) names a Rocket League window, by the image rule
    opener.rl_foreground uses. Under playback rl_foreground follows the fake Stats API, so a description never
    counts there."""
    from backpost import playback
    if playback.active():
        return False
    image, _, _ = str(desc).partition(" ")
    return image.lower() == RL_EXE


class WakeQueue(queue.Queue):
    """The overlay's queue: every put also sets `wake`, so the idle overlay thread blocks on it, not on a
    100 ms poll."""

    def __init__(self, maxsize: int = 0):
        super().__init__(maxsize)
        self.wake = threading.Event()

    def put(self, item, block=True, timeout=None):
        super().put(item, block, timeout)
        self.wake.set()


class MousePoll:
    """Polls mouse3..mouse5 with GetAsyncKeyState every POLL_S while Rocket League is in front (no input hook).
    The first read after an idle spell arms the poll so a button already held does not fire a press."""
    POLL_S = 0.05
    IDLE_S = 0.5

    def __init__(self, wanted, bindings, press, get_key_state=None):
        self.wanted = wanted
        self.bindings = bindings
        self.press = press
        if get_key_state is not None:
            self.get_key_state = get_key_state
        elif sys.platform == "win32":
            self.get_key_state = _u32.GetAsyncKeyState
        else:
            self.get_key_state = None
        self.stop = threading.Event()
        self._down: dict[int, bool] = {}
        self._armed = False

    def start(self) -> "MousePoll | None":
        if self.get_key_state is None:
            return None
        threading.Thread(target=self._run, name="backpost-mouse-poll", daemon=True).start()
        return self

    def step(self, active: dict[int, int] | None = None, arm: bool = False) -> None:
        active = self.bindings() if active is None else active
        for ident in list(self._down):
            if ident not in active:
                self._down.pop(ident, None)
        for ident, vk in active.items():
            down = bool(self.get_key_state(vk) & 0x8000)
            if down and not self._down.get(ident, False) and not arm:
                self.press(ident)
            self._down[ident] = down

    def poll(self) -> bool:
        active = self.bindings()
        if not active or not self.wanted():
            self._down.clear()
            self._armed = False
            return False
        self.step(active, arm=not self._armed)
        self._armed = True
        return True

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                if self.poll():
                    self.stop.wait(self.POLL_S)
                    continue
            except Exception as exc:
                warn("overlay", exc, "mouse poll", once="overlay-mouse-poll")
            self.stop.wait(self.IDLE_S)


class Overlay:
    """The overlay thread. Other threads and the hotkeys only put messages on `q`."""

    def __init__(self, reports_dir="reports",
                 hotkey_toggle: str = DEFAULT_TOGGLE, hotkey_report: str = DEFAULT_REPORT,
                 playlists=None, hotkey_lobby: str = DEFAULT_LOBBY, demos_dir=None):
        self.demos_dir = demos_dir
        self.hotkeys = {1: (hotkey_toggle, "toggle"), 2: (hotkey_report, "report"), LOBBY_ID: (hotkey_lobby, "lobby")}
        self.hotkey_ok = {"toggle": False, "report": False, "lobby": False}
        self._hotkey_tid = None  # the hotkey thread's id, once its message queue exists
        self._main_posted = False  # The last Rocket League state posted to the hotkey thread (True = register)
        self._main_failed = set()  # Chords whose "unavailable" line printed (once per chord per engine run)
        # The bindings config.yaml holds, read when the file changes (_check_bindings); `_keys_wanted` waits for
        # the hotkey thread (WM_BIND_KEYS), `_keys_target` is what the next register pass tries
        self._keys_stamp = None
        self._keys_wanted: dict | None = None
        self._keys_posted = True
        self._keys_target: dict | None = None
        self.freeplay_fn = lambda: None  # set by watch mode to the live client's snapshot
        self._debrief_stop = threading.Event()
        self.debrief_proc = None
        self._sheet_had_focus = False  # The open sheet was seen holding the foreground
        self._sheet_hwnd = None  # The host's sheet window, seen holding the foreground (or shown without it)
        self._chord_front = None  # The foreground window at the toggle press that opened the sheet
        self._island_logged = False  # The shell-island kept line was logged this episode
        self._away_since = None  # Monotonic time another app took the front while a surface shows
        self.debrief_job = None
        self._debrief_writer_q = None
        self._debrief_writer_done = None
        self._debrief_writers = []
        self._debrief_ops = {}
        self._debrief_wanted = False
        self._debrief_respawns = 0
        self._loop_faults: list[float] = []  # time.monotonic of each turn of the loop that raised lately
        self._debrief_monitor_at = 0.0
        self._debrief_guid = None
        self._rl_check_at = 0.0  # Next opener.rl_running check (monotonic; at most once a second)
        self._rl_was_running = False  # cleared only on an observed running -> closed change (replay path)
        self._rl_seen = False  # The last Rocket League check succeeded and saw it running (an error: False)
        self._warm_off = False  # A warm start failed in this Rocket League run; the cold path only
        self._warming = False  # _start_debrief runs for a warm start (its failures go to _warm_failed)
        # Background opacity, read fresh from config.yaml so a Settings save reaches the next sheet (dark
        # only; no theme rides along)
        self.config_path: Path | None = None
        self._look_stamp = None
        from backpost.config import OVERLAY_OPACITY_DEFAULT
        # "pad", the sheet button's keycap; "report_pad", the open-in-app button's keycap
        self._look = {"opacity": OVERLAY_OPACITY_DEFAULT, "pad": "", "report_pad": ""}
        self._look_sent = None
        self._monitor_sent = None  # The monitor op the running host has
        from backpost.constants import DEFAULT_PLAYLISTS
        from backpost.debrief_ui import DebriefController

        def new_controller() -> DebriefController:
            board = DebriefController(
                clock=time.time, sink=self._send_debrief,
                playlists=DEFAULT_PLAYLISTS if playlists is None else playlists,
                chords={"report": None, "hide": None})
            board.pill_shown = self._pill_window_shown  # The pill's 10 s count from when it is on screen
            board.pause_allowed = self._pause_rl_setting  # The Esc pause only when the user turned it on
            return board
        self._new_controller = new_controller
        self.controller = new_controller()  # None once a debrief fallback turned the overlay off
        self.reports_dir = reports_dir
        self.q: queue.Queue = WakeQueue()
        self.phase_fn = lambda: "unknown"  # set by watch mode to the live client's overlay_phase
        self.thread: threading.Thread | None = None
        self._reported: set[str] = set()
        # overlay-thread state
        self.pending_report: str | None = None  # an open-in-app request waiting for a phase that allows it
        # runs one open-in-app attempt; a short-lived daemon thread so signal_open (up to app_signal.OPEN_SECONDS)
        # never blocks the overlay thread
        self.open_runner = lambda fn: threading.Thread(target=fn, name="backpost-open", daemon=True).start()
        self.open_in_flight = threading.Event()  # Set while an open attempt runs
        # The lobby (both teams at the start of a ranked match); its settings are read fresh from config.yaml
        from backpost import lobby
        self.mmr_watch = None  # live_mmr.LiveMmrWatch, set by watch mode (in-memory ranked MMR from Launch.log)
        self.lobby = lobby.LobbyView(sink=self._send_lobby, settings=self._lobby_settings, post=self.q.put,
                                     game_front=self._game_front, session_mmr=self._lobby_session_mmr)
        # The last input device (controller or keyboard); its poll runs while Rocket League runs with a controller
        # button set, and posts a change on the queue, so the hints are sent again from the overlay thread
        from backpost import input_device
        self.device_watch = input_device.DeviceWatch(wanted=self._device_wanted,
                                              on_change=lambda device: self.q.put((DEVICE_MSG, device)))
        self.lobby.device = self.device_watch.device
        self._lobby_no_host = None  # The match whose missing host was logged
        self.journal = None  # journal.Tracker, set by watch mode (watcher._journal_start)
        self.red = None  # red_notice.RedNotice, set by watch mode (watcher._red_notice_start)
        self.pad = None  # The lobby's controller button poll (start())
        self.sheet_pad = None  # The sheet's controller button poll (start())
        self.report_pad = None  # The open-in-app controller button poll (start())
        self.mouse = None  # GetAsyncKeyState poll for mouse3..mouse5 bindings (start())

    def start(self) -> "Overlay":
        self.thread = threading.Thread(target=self._run, name="backpost-overlay", daemon=True)
        self.thread.start()
        threading.Thread(target=self._hotkeys, name="backpost-hotkeys", daemon=True).start()
        from backpost import lobby
        self.pad = lobby.PadPoll(wanted=lambda: self.lobby.active and self.controller is not None,
                                 button=self._lobby_button, press=self._lobby_pad_pressed).start()
        self.sheet_pad = lobby.PadPoll(wanted=self._sheet_pad_wanted, button=self._sheet_button,
                                       press=self._sheet_pad_pressed, name="sheet").start()
        self.report_pad = lobby.PadPoll(wanted=self._report_pad_wanted, button=self._report_button,
                                        press=self._report_pad_pressed, name="report").start()
        self.mouse = MousePoll(wanted=self._mouse_wanted, bindings=self._mouse_bindings,
                               press=self._mouse_pressed).start()
        self.device_watch.start()
        return self

    # ----- the last input device -----
    def _device_wanted(self) -> bool:
        """The device poll reads all four pads, so it runs only when the player set a controller button. With none set
        every hint names the key, whatever the device (ui/src/surfaces/KeyHint.tsx hintOption)."""
        return bool(getattr(self, "_rl_seen", False)
                    and (self._lobby_button() or self._sheet_button() or self._report_button()))

    def _device(self) -> str:
        """The device the hints follow now: the poll's, else the fixed one (BACKPOST_INPUT_DEVICE), else the keyboard (an
        Overlay built without __init__)."""
        watch = getattr(self, "device_watch", None)
        if watch is not None:
            return watch.device
        from backpost import input_device
        return input_device.fixed() or input_device.KEYBOARD

    def _input_from(self, device: str) -> None:
        """A Backpost trigger sets the device first: a hotkey "keyboard", a controller button "controller"."""
        watch = getattr(self, "device_watch", None)
        if watch is not None:
            watch.set(device)

    def _device_changed(self, device) -> None:
        """Overlay thread, on DEVICE_MSG: the hints follow at once. One chords op with the new look (the stored op
        too, so a restarted host gets the device of now) and, when the lobby shows, one open lobby op. Nothing else:
        no pill_timer, no show, no hide (a chords op never moves a window, backpost/debriefwin.py _dispatch)."""
        from backpost import input_device
        device = input_device.normalize(device)
        if self.controller is not None:
            self._push_look()
        lobby = getattr(self, "lobby", None)
        if lobby is not None:
            lobby.device_changed(device)

    def _mouse_pressed(self, ident: int) -> None:
        self._input_from("keyboard")  # A mouse button bound as a key is the key option
        self._hotkey_pressed(ident)

    def _lobby_pad_pressed(self) -> None:
        self._input_from("controller")
        self.q.put((LOBBY_KEY_MSG, "pad"))

    def _mouse_bindings(self) -> dict[int, int]:
        from backpost import hotkeys
        out = {}
        for ident, (spec, _action) in list(self.hotkeys.items()):
            key = str(spec or "").strip().lower()
            if key in hotkeys.MOUSE_BUTTONS:
                out[ident] = hotkeys.MOUSE_BUTTONS[key]
        return out

    def _mouse_wanted(self) -> bool:
        return bool(rl_foreground())

    PAD_STAT_TTL_S = 1.0  # Stat config.yaml at most once a second from 20 Hz controller polls

    def _pad_config_read(self, at_attr: str, held_attr: str, reader):
        """Read config.yaml through `reader` only when its mtime or size changed, statting at most once per
        PAD_STAT_TTL_S (and immediately after _check_bindings observes a file change)."""
        now = time.monotonic()
        held = getattr(self, held_attr, None)
        if held is not None and now - getattr(self, at_attr, 0.0) < self.PAD_STAT_TTL_S:
            return held[1]
        try:
            st = Path(self.config_path).stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError as exc:
            stamp = (type(exc).__name__,)
        if held is None or held[0] != stamp:
            held = (stamp, reader(self.config_path))
            setattr(self, held_attr, held)
        setattr(self, at_attr, now)
        return held[1]

    def _report_button(self) -> int:
        from backpost import config, lobby
        if self.config_path is None:
            return 0
        pad = self._pad_config_read("_report_pad_at", "_report_pad_held", config.report_pad_at)
        return lobby.PADS.get(pad, lobby.PADS["off"])[0]

    def _report_pad_wanted(self) -> bool:
        """Never in a match (live, countdown or goal replay): the button is one the player uses there. Never over
        another app: Rocket League, the Backpost app or the open sheet holds the front."""
        if not getattr(self, "_rl_seen", False) or self._phase() in REPORT_HIDDEN_PHASES:
            return False
        return (rl_foreground() or app_in_front()
                or bool(getattr(self.controller, "_visible", False)) and self._host_foreground())

    def _report_pad_pressed(self) -> None:
        self._input_from("controller")  # before the hotkey path, which is the keyboard's only from WM_HOTKEY
        self._hotkey_pressed(2, pad=True)

    # ----- the sheet's controller button -----
    def _pad_settings(self) -> dict:
        """config.lobby_at for the pad polls, statting config.yaml at most once per PAD_STAT_TTL_S (or immediately
        after _check_bindings sees a save), so a Settings save arrives within 1 s without 20 Hz stat wake-ups.
        Defaults (both buttons off) with no config path or no file."""
        from backpost import config, lobby
        if self.config_path is None:
            return dict(lobby.DEFAULT_SETTINGS)
        return self._pad_config_read("_pads_at", "_pads_held", config.lobby_at)

    def _sheet_button(self) -> int:
        """The XInput mask of the sheet's button (config.yaml sheet_pad; 0: off, also with no config)."""
        from backpost import lobby
        return lobby.PADS.get(self._pad_settings()["sheet_pad"], lobby.PADS["off"])[0]

    def _sheet_pad_wanted(self) -> bool:
        """The sheet's button acts only when a report can show (the chord's rule), never in a match (live, countdown
        or goal replay: the controller is blocked and cleared then) and not while a ranked match is on (the lobby's
        button owns the pad then, even when both are set to the same button)."""
        board = self.controller
        return (board is not None and not self.lobby.active and not getattr(board, "_blocked_phase", False)
                and getattr(board, "payload", None) is not None and getattr(board, "state", "hidden") != "hidden")

    def _sheet_pad_pressed(self) -> None:
        """Pad thread: a press shows or hides the sheet, as the toggle chord (the controller's `toggle`). No foreground
        right comes with a pad press; the host's sheet asks for the front as it does after a chord. As the chord,
        a press that opens the sheet notes the front window, so the sheet's close gives it the focus back."""
        self._input_from("controller")
        self._allow_host_foreground()
        self._toggle_front()
        self.q.put(("toggle",))

    # ----- the lobby -----
    def _lobby_settings(self) -> dict:
        from backpost import config, lobby
        return config.lobby_at(self.config_path) if self.config_path is not None else dict(lobby.DEFAULT_SETTINGS)

    def _lobby_session_mmr(self, playlist) -> int | None:
        watch = getattr(self, "mmr_watch", None)
        return watch.session_mmr(playlist) if watch is not None else None

    def _pause_rl_setting(self) -> bool:
        """"Pause Free Play when the report opens", read fresh from config.yaml (off with no config)."""
        from backpost import config
        return config.pause_rl_at(self.config_path) if self.config_path is not None else False

    def _game_front(self) -> bool:
        """Rocket League is the foreground window now. A failing check counts as yes, as on each tick."""
        try:
            return bool(rl_foreground())
        except Exception as exc:
            warn("overlay", exc, "Rocket League foreground check", once="overlay-rl-foreground")
            return True

    def _lobby_button(self) -> int:
        from backpost import lobby
        return lobby.PADS.get(self._pad_settings()["pad"], lobby.PADS["off"])[0]  # The held read

    def _send_lobby(self, op) -> bool:
        """A lobby op goes to the overlay host the debrief controller keeps (warm while Rocket League runs); with no
        host the lobby is not shown (one line per match). The lobby never starts a host mid-match."""
        if op.get("open") and self._debrief_writer_q is None:
            if self._lobby_no_host != self.lobby.guid:
                self._lobby_no_host = self.lobby.guid
                print(LOBBY_NO_HOST_LINE.format(guid=str(self.lobby.guid)[:8]), flush=True)
            return False
        self._send_debrief(op)
        return True

    def _lobby_message(self, msg) -> None:
        if msg[0] == LOBBY_KEY_MSG:
            self.lobby.toggle(msg[1] if len(msg) > 1 else "chord")
        elif len(msg) > 1:
            self.lobby.on_watch(msg[1])

    def _mmr_message(self, info) -> None:
        if not isinstance(info, dict):
            return
        if info.get("event") == "session" and getattr(self, "lobby", None) is not None and self.lobby.active:
            self.lobby.on_watch({"event": "mmr", "guid": self.lobby.guid,
                                 "playlist": info.get("playlist"), "total": info.get("total")})

    def _report(self, where: str, exc: BaseException) -> None:
        key = f"{where}:{type(exc).__name__}:{exc}"
        if key not in self._reported:
            self._reported.add(key)
            print(f"overlay: {where} error {type(exc).__name__}: {exc}", flush=True)

    # ----- hotkey thread (WM_HOTKEY is a thread message; this thread owns the registrations) -----
    def _hotkeys(self) -> None:
        main, on = set(), False  # ids 1 / 2 held; Rocket League runs
        try:
            msg = wintypes.MSG()
            _u32.PeekMessageW(ctypes.byref(msg), None, 0x400, 0x400, PM_NOREMOVE)  # create the thread's queue
            self._hotkey_tid = _k32.GetCurrentThreadId()
            # Nothing is registered here. Ids 1 and 2 register when the overlay's Rocket League check posts
            # WM_MAIN_KEYS(1) and unregister on WM_MAIN_KEYS(0).
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_MAIN_KEYS:
                    on = bool(msg.wParam)
                    self._main_keys(main, on)
                elif msg.message == WM_HOTKEY and msg.wParam in main:
                    self._input_from("keyboard")
                    self._hotkey_pressed(msg.wParam)
                elif msg.message == WM_BIND_KEYS:
                    self._rebind_keys(main, on)
        except Exception as exc:
            self._report("hotkeys", exc)
        finally:  # The loop ended, by return or by an exception: no chord stays taken from other apps
            self._main_keys(main, False)

    def _hotkey_pressed(self, ident: int, pad: bool = False) -> None:
        """Hotkey thread, on WM_HOTKEY of id 1 or 2. The press gives this process the foreground right, so what
        needs it runs here, at once: the toggle lets the debrief host take the front; the report chord with the
        Backpost app in front goes back to Rocket League (_chord_back_to_rl). Everything else is queued; a press of
        the open-in-app controller button (`pad`) keeps its source in the message."""
        action = self.hotkeys[ident][1]
        if action == "lobby":  # No foreground right needed; the lobby never takes the focus
            self.q.put((LOBBY_KEY_MSG, "chord"))
            return
        if action == "toggle":
            self._allow_host_foreground()  # The hotkey gives us the foreground right
            self._toggle_front()
        elif action == "report" and self._chord_back_to_rl():
            # Rocket League is (asked to be) back in front; the overlay tick closes an open sheet and sends the owed
            # resume
            self.q.put(BACK_TO_RL_MSG)
            return
        self.q.put((action, "pad") if pad else (action,))

    def _chord_back_to_rl(self) -> bool:
        """The report chord is a round trip. With the Backpost app in front and Rocket League's main window
        there, bring Rocket League back to the front and log one line (done or refused; a refusal is not retried);
        True then: the chord sends no report. False (Rocket League in front, another app, Rocket League closed,
        a failing check): the chord opens the report as before. Never raises."""
        try:
            if not app_in_front():
                return False
            rl = rl_main_window()
        except Exception as exc:
            warn("overlay", exc, "report chord check", once="overlay-chord-check")
            return False
        if not rl:
            return False
        reason = bring_to_front(rl)
        print(BACK_TO_RL_LINE if reason is None else BACK_TO_RL_FAILED_LINE.format(reason=reason), flush=True)
        return True

    def _toggle_front(self) -> None:
        """Hotkey thread, at the toggle press. A press that opens the sheet notes the foreground window; the sheet
        op carries it to the host (`front`), whose close gives that window the focus back. A press that closes a sheet
        without the focus (Windows refused it) gives that window the front back here, while the press's foreground
        right holds, when it is another app and Rocket League took the front meanwhile; Rocket League is never forced
        to the front, and a focused sheet hands back on the host. Never raises."""
        board = self.controller
        try:
            if getattr(board, "state", None) != "sheet" or getattr(board, "user_hidden", False):
                self._chord_front = self._front_hwnd()
                return
            target, front = self._chord_front, self._front_hwnd()
            rl = rl_main_window()
            if not target or not rl or target == rl or front != rl:
                return
        except Exception as exc:
            warn("overlay", exc, "toggle front", once="overlay-toggle-front")
            return
        reason = bring_to_front(target)
        desc = opener.front_words(opener.window_desc(target))
        print(FRONT_BACK_LINE.format(desc=desc) if reason is None
              else FRONT_BACK_FAILED_LINE.format(desc=desc, reason=reason), flush=True)

    def _main_keys(self, main: set, on: bool) -> None:
        """Hotkey thread: register ids 1 and 2 when Rocket League starts, unregister the held ones when it
        closes, so the chords never leave other apps while it is closed. A register pass sets `hotkey_ok` and queues
        the chords that registered; an unregister pass does neither. A failed chord prints once per engine run.
        A not-set key ("off") is never registered; its `hotkey_ok` is False, so no hint names it."""
        if not on:
            for ident in tuple(main):
                _u32.UnregisterHotKey(None, ident)
                main.discard(ident)
            return
        failed = []
        if self._keys_target is not None and not main:  # A binding refused earlier is tried again at this pass
            self.hotkeys, self._keys_target = self._keys_target, None
        from backpost import hotkeys
        for ident, (spec, action) in self.hotkeys.items():
            if hotkeys.is_not_set(spec):
                self.hotkey_ok[action] = False
                continue
            if hotkeys.is_mouse(spec):
                self.hotkey_ok[action] = True
                continue
            if ident in main:
                continue
            mods, vk = parse_hotkey(spec)
            ok = bool(_u32.RegisterHotKey(None, ident, mods | MOD_NOREPEAT, vk))
            self.hotkey_ok[action] = ok
            if ok:
                main.add(ident)
            elif spec not in self._main_failed:
                self._main_failed.add(spec)
                failed.append(spec)
        write_hotkey_state(self.hotkeys, self.hotkey_ok)  # Settings says when a chord is taken
        self._queue_chords()
        if failed:
            print(f"overlay: hotkey {', '.join(failed)} unavailable (in use)", flush=True)

    def _queue_chords(self) -> None:
        """The chords Windows gave the engine go to the controller (the pill's and the sheet's hints)."""
        if self.controller is not None:
            self.q.put(("chords", {"report": self.hotkeys[2][0] if self.hotkey_ok["report"] else None,
                                   "hide": self.hotkeys[1][0] if self.hotkey_ok["toggle"] else None}))
        lobby = self.hotkeys.get(LOBBY_ID)
        if lobby is not None and getattr(self, "lobby", None) is not None:  # The lobby page names its chord
            from backpost.debrief import format_hotkey
            self.lobby.keys = format_hotkey(lobby[0]) if self.hotkey_ok.get("lobby") else []

    def _rebind_keys(self, main: set, on: bool) -> None:
        """Hotkey thread, on WM_BIND_KEYS: take the bindings config.yaml holds now (`_keys_wanted`). Rocket League
        closed: they are simply the ones the next register pass uses. Rocket League running: each changed id is
        unregistered and registered with its new chord; a chord Windows refuses gets the old one back (it stays
        active), and hotkeys.json says the new one is taken. The hints follow the chords held. A key set to not
        set ("off") is unregistered and not registered again (`hotkey_ok` False, no hint names it)."""
        wanted, self._keys_wanted = self._keys_wanted, None
        if not wanted:
            return
        new = {1: (wanted["toggle"], "toggle"), 2: (wanted["report"], "report")}
        if "lobby" in wanted:
            new[LOBBY_ID] = (wanted["lobby"], "lobby")
        changed = [i for i in new if i not in self.hotkeys or new[i][0].lower() != self.hotkeys[i][0].lower()]
        if not changed:  # back to the chords held: a refused one is not tried again
            self._keys_target = None
            return
        if not on:
            self.hotkeys, self._keys_target = new, None
            for i in changed:
                print(REBIND_LINE.format(action=new[i][1], spec=new[i][0]), flush=True)
            return
        for i in changed:  # all first, so two chords that swap never meet
            if i in main:
                _u32.UnregisterHotKey(None, i)
                main.discard(i)
        from backpost import hotkeys
        final, refused = dict(self.hotkeys), {}
        for i in changed:
            spec, action = new[i]
            old = self.hotkeys.get(i, new[i])[0]
            if hotkeys.is_not_set(spec):
                final[i], self.hotkey_ok[action] = new[i], False
                print(REBIND_LINE.format(action=action, spec=spec), flush=True)
                continue
            if hotkeys.is_mouse(spec):
                final[i], self.hotkey_ok[action] = new[i], True
                print(REBIND_LINE.format(action=action, spec=spec), flush=True)
                continue
            mods, vk = parse_hotkey(spec)
            if _u32.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk):
                main.add(i)
                final[i], self.hotkey_ok[action] = new[i], True
                print(REBIND_LINE.format(action=action, spec=spec), flush=True)
                continue
            refused[action] = spec
            if hotkeys.is_not_set(old):
                ok = False
            elif hotkeys.is_mouse(old):
                ok = True
            else:
                mods, vk = parse_hotkey(old)
                ok = bool(_u32.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk))
                if ok:
                    main.add(i)
            self.hotkey_ok[action] = ok
            print(REBIND_REFUSED_LINE.format(action=action, spec=spec, old=old), flush=True)
        self.hotkeys = final
        self._keys_target = new if refused else None
        write_hotkey_state(self.hotkeys, self.hotkey_ok, refused)
        self._queue_chords()

    def _check_bindings(self) -> None:
        """Overlay thread (each Rocket League check, once a second): a config.yaml that changed is read for the
        two bindings; new ones go to the hotkey thread (WM_BIND_KEYS), or straight into `hotkeys` before that thread
        has a queue. A failed post is retried on the next check. Never raises."""
        if not hasattr(self, "_keys_posted"):  # an Overlay built without __init__ (tests): no bindings to follow
            return
        if self.config_path is not None:
            try:
                st = self.config_path.stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError as exc:
                warn("overlay", exc, "hotkey bindings stat", once="overlay-bindings-stat")
                stamp = self._keys_stamp
            if stamp != self._keys_stamp:
                self._keys_stamp = stamp
                self._pads_at = 0.0
                self._report_pad_at = 0.0
                from backpost import config
                chords = config.hotkeys_at(self.config_path)
                held = {action: spec for spec, action in (self._keys_target or self.hotkeys).values()}
                if chords and any(chords[a].lower() != held[a].lower() for a in held if a in chords):
                    self._keys_wanted, self._keys_posted = chords, False
        if self._keys_posted:
            return
        if self._hotkey_tid is None:
            self._keys_posted = True
            self._rebind_keys(set(), False)
            return
        try:
            if _u32.PostThreadMessageW(self._hotkey_tid, WM_BIND_KEYS, 0, 0):
                self._keys_posted = True
            else:
                warn("overlay", OSError("PostThreadMessageW returned 0"), "hotkeys bind post",
                     once="overlay-hotkeys-bind-post")
        except Exception as exc:
            warn("overlay", exc, "hotkeys bind post", once="overlay-hotkeys-bind-post")

    # ----- overlay thread -----
    def _run(self) -> None:
        self._run_debrief()

    def _read_look(self) -> dict:
        """{"opacity", "pad", "report_pad"} from config.yaml, re-read only when the file changed (no theme). "pad"
        is the sheet button's keycap ("L3"; "" when off), so the pill names the button; "report_pad" the
        open-in-app button's (config.report_pad_at, as _report_button reads it), for the sheet's line."""
        if self.config_path is None:
            return self._look
        try:
            st = self.config_path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:  # silent: an unreadable config keeps the current look
            return self._look
        if stamp != self._look_stamp:
            from backpost import config
            from backpost import lobby
            pad = lobby.PAD_CAPS.get(config.sheet_pad_at(self.config_path), "")
            report_pad = lobby.PAD_CAPS.get(config.report_pad_at(self.config_path), "")
            self._look_stamp, self._look = stamp, {"opacity": config.overlay_opacity_at(self.config_path), "pad": pad,
                                                   "report_pad": report_pad}
        return self._look

    def _current_look(self) -> dict:
        """What every chords op carries: the look (_read_look, under the config stamp) and the input "device", read
        fresh on every call, so a hint never keeps the device of the last Settings change."""
        return {"report_pad": "", **self._read_look(), "device": self._device()}

    def _push_look(self) -> None:
        """Before a pill or an opening sheet: a changed look rides on the chords op (the page applies any
        opacity field it carries), so the next sheet shows it without a restart."""
        from backpost.debrief_ui import encode
        look = self._current_look()
        if look == self._look_sent:
            return
        self._look_sent = dict(look)
        chords = dict(self._debrief_ops.get("chords") or {"op": "chords", "report": None, "hide": None})
        chords.update(look)
        self._debrief_ops["chords"] = chords
        if self._debrief_writer_q is not None:
            self._debrief_writer_q.put(encode(chords))

    def _allow_host_foreground(self) -> None:
        """The debrief host may take the foreground (its opened sheet calls SetForegroundWindow)."""
        proc = self.debrief_proc
        if proc is not None and getattr(proc, "pid", None):
            opener.allow_foreground(proc.pid)

    def _front_hwnd(self):
        try:
            return _u32.GetForegroundWindow()
        except Exception as exc:
            warn("overlay", exc, "foreground window", once="overlay-front-hwnd")
            return None

    def _pill_window_shown(self) -> bool | None:
        """The debrief host's pill window is on screen; False while the host has not started or shown it."""
        proc = getattr(self, "debrief_proc", None)
        pid = getattr(proc, "pid", None)
        return host_pill_shown(pid) if pid else False

    def _shown_sheet_hwnd(self):
        """The host's sheet window when it is on screen (visible), else None. Never raises."""
        pid = getattr(getattr(self, "debrief_proc", None), "pid", None)
        if not pid:
            return None
        try:
            hwnd = host_window(pid, SHEET_TITLE)
            return hwnd if hwnd and _u32.IsWindowVisible(hwnd) else None
        except Exception as exc:
            warn("overlay", exc, "sheet window lookup", once="overlay-sheet-lookup")
            return None

    def _sheet_window_gone(self) -> bool:
        """The host's signal that it closed the sheet itself: the sheet window (seen holding the
        foreground) is no longer visible while the controller still shows it. Unknown (no window seen, a failing
        call) is never "gone"."""
        hwnd = self._sheet_hwnd
        if not hwnd or not getattr(self.controller, "_sheet_visible", False):
            return False
        try:
            return not _u32.IsWindowVisible(hwnd)
        except Exception as exc:
            warn("overlay", exc, "sheet window check", once="overlay-sheet-gone")
            return False

    def _host_foreground(self) -> bool:
        """The foreground window is the debrief host's (our own focused sheet)."""
        proc = self.debrief_proc
        try:
            if proc is None or not proc.pid:
                return False
            fg = opener.foreground_pid()
            if not fg:
                return False
            if fg == proc.pid:
                return True
            # While a sheet is open, a window of the host's process tree (WebView2) counts too
            return getattr(self.controller, "state", None) == "sheet" and opener.in_tree(fg, proc.pid)
        except Exception as exc:
            warn("overlay", exc, "host foreground check", once="overlay-host-front")
            return False

    def _debounce_away(self, front, desc, rl_front, shown):
        """(front, desc, rl_front) after the short-focus-change rule. While a surface shows, another app in front
        counts only once it has held the front FOREGROUND_HIDE_S on consecutive polls (one line at its start); before
        the hide, Rocket League's foreground is read once more (a stale first read must not hide the pill). With
        nothing shown there is nothing to keep: the answer passes through."""
        if front or not shown:
            self._away_since = None
            return front, desc, rl_front
        now = _now()
        if getattr(self, "_away_since", None) is None:
            self._away_since = now
            print(AWAY_LINE.format(front=opener.front_words(desc or "unknown window"), s=FOREGROUND_HIDE_S), flush=True)
        if now - self._away_since < FOREGROUND_HIDE_S:
            return True, "", rl_front
        try:
            if rl_foreground():
                self._away_since = None
                return True, "", True
        except Exception as exc:
            warn("overlay", exc, "Rocket League foreground check", once="overlay-rl-foreground")
        return False, desc, rl_front

    def _send_debrief(self, op) -> None:
        """The poll only queues UTF-8 lines; pipe I/O belongs to the writer."""
        from backpost.debrief_ui import encode
        kind = op["op"]
        if kind == "lobby" and op.get("open"):
            # The controller sends the monitor with its first pill; a lobby or a notice can come before it
            rect = getattr(self.controller, "monitor", None)
            if rect is not None:
                self._send_debrief({"op": "monitor", "rect": rect})
        if kind == "sheet" and op.get("open"):
            self._allow_host_foreground()  # Before the sheet op reaches the host
            if self._chord_front:  # The window in front at the chord; the host's close gives it the focus back
                op = {**op, "front": int(self._chord_front)}
        if kind in QUIET_OPS or (kind == "rl" and op.get("resume") is True):
            watch = getattr(self, "device_watch", None)
            if watch is not None:
                watch.quiet()  # The host's Esc for this op is not the user's keyboard
        if kind == "chords":
            self._look_sent = dict(self._current_look())
            op = {**op, **self._look_sent}
        elif kind == "pill" or (kind == "sheet" and op.get("open")):
            self._push_look()
        if kind == "quit":
            self._debrief_wanted = False
            self._debrief_ops.clear()
            if self.debrief_proc is not None and self._warm_wanted():
                return  # The controller's `hide` just went out; the hidden host stays warm for the next pill
            self._stop_debrief()
            return
        if kind == "hide":
            for key in ("pill", "sheet"):
                self._debrief_ops.pop(key, None)
        elif kind == "pill_timer":
            pass  # A timer belongs to one reveal; a respawned host's pill gets the next one, never a stale one
        else:
            # A replay to a respawned host never pauses RL again (its Esc would close RL's menu) and names no stale front
            self._debrief_ops[kind] = {key: value for key, value in op.items() if key not in ("pause_rl", "front")}
            if kind == "sheet" and op["open"]:
                self._debrief_ops.pop("pill", None)
        if self._debrief_writer_q is None:
            return
        if kind == "monitor":
            if op == getattr(self, "_monitor_sent", None):  # The host places each shown window again on this op
                return
            self._monitor_sent = op
        self._debrief_writer_q.put(encode(op))

    @staticmethod
    def _debrief_writer(proc, job, lines, done) -> None:
        quit_at = None
        try:
            while True:
                line = lines.get()
                if line is None:
                    if proc.poll() is None:  # _stop_debrief wrote `quit` to a live host (an exited one: no grace)
                        quit_at = time.monotonic()
                    break
                proc.stdin.write(line)
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            warn("overlay", exc, "debrief host write")
        finally:
            if quit_at is not None:  # Bounded grace, then the kill path below
                try:
                    proc.wait(DEBRIEF_QUIT_GRACE_S)
                except (OSError, subprocess.TimeoutExpired):  # silent: cleanup: grace over, checked next
                    pass
                try:
                    alive = proc.poll() is None
                except OSError:  # silent: cleanup: a failed poll counts as alive
                    alive = True
                if alive:
                    print("debrief: host killed after quit grace", flush=True)
                else:
                    print(f"debrief: host exited {round((time.monotonic() - quit_at) * 1000)} ms after quit",
                          flush=True)
            try:
                winjob.terminate(job)
            except OSError:  # silent: cleanup: the job may already be gone
                pass
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(REPORT_CLOSE_GRACE_S)
            except (OSError, subprocess.TimeoutExpired):  # silent: cleanup: kill after the grace
                pass
            try:
                proc.stdin.close()
            except (OSError, ValueError):  # silent: cleanup: the host's stdin is already closed
                pass
            winjob.close(job)
            done.set()

    def _start_debrief(self) -> None:
        from backpost.debrief_ui import encode
        proc, job = None, None
        try:
            proc = subprocess.Popen(frozen.module_command("backpost.debriefwin"),
                                    stdin=subprocess.PIPE, text=True, encoding="utf-8",
                                    cwd=str(Path(__file__).resolve().parent.parent))
            job = _job_for(proc)
            if not job:
                proc.kill()
                self._start_failed("no job object")
                return
            lines, done = queue.Queue(), threading.Event()
            self.debrief_proc = proc
            self.debrief_job = job
            self._look_sent = None
            self._monitor_sent = self._debrief_ops.get("monitor")  # The replay below sends it
            self._debrief_writer_q, self._debrief_writer_done = lines, done
            self._debrief_writers = [event for event in self._debrief_writers if not event.is_set()]
            self._debrief_writers.append(done)
            threading.Thread(target=self._debrief_writer, args=(proc, job, lines, done),
                             name="backpost-debrief-writer", daemon=True).start()
            # Replay the current view after a crash, including a previously sent payload.
            replayed = [kind for kind in ("monitor", "chords", "payload", "pill", "sheet", "lobby")
                        if kind in self._debrief_ops]
            for kind in replayed:
                op = self._debrief_ops[kind]
                if kind == "chords":  # The device of now, never the one stored with the op
                    op = {**op, "device": self._device()}
                lines.put(encode(op))
            if self._warming:  # One line names the warm start (the host logs its own start too)
                print(WARM_LINE.format(pid=proc.pid), flush=True)
            elif self._debrief_respawns:  # The host logs its own start; a restart also names the replay
                surface = [kind for kind in replayed if kind in ("pill", "sheet")]
                print(f"debrief: host restarted pid {proc.pid} (respawn {self._debrief_respawns}; "
                      f"re-sent {'+'.join(surface) or 'nothing'})", flush=True)
                if self.controller is not None:
                    self.controller.host_restarted()
        except OSError as exc:
            warn("overlay", exc, "debrief host start")
            if job:
                try:
                    winjob.terminate(job)
                except OSError:  # silent: cleanup: the job may already be gone
                    pass
                winjob.close(job)
            elif proc is not None:
                proc.kill()
            self._start_failed("host start failed")

    def _start_failed(self, reason) -> None:
        """A failed warm start only ends warming for this Rocket League run (the cold start at the pill is
        unchanged); a failed cold start is the overlay-off fallback, as before."""
        if self._warming:
            self._warm_failed(reason)
        else:
            self._debrief_fallback(reason)

    def _warm_failed(self, reason) -> None:
        if not self._warm_off:
            self._warm_off = True
            print(WARM_FAILED_LINE.format(reason=reason), flush=True)

    def _warm_wanted(self) -> bool:
        """A hidden host is kept ready while Rocket League runs (last check), the overlay is on and no warm
        start failed in this Rocket League run."""
        return self.controller is not None and self._rl_seen and not self._warm_off

    def _warm_start(self) -> None:
        self._warming = True
        try:
            self._start_debrief()
        finally:
            self._warming = False

    def _stop_debrief(self) -> None:
        from backpost.debrief_ui import encode
        proc, job = self.debrief_proc, self.debrief_job
        lines, done = self._debrief_writer_q, self._debrief_writer_done
        self.debrief_proc = self._debrief_writer_q = self._debrief_writer_done = None
        self.debrief_job = None
        if proc is None:
            return
        lines.put(encode({"op": "quit"}))
        lines.put(None)
        # A child that stops reading must not strand its writer or any WebView2 descendants.
        def force_stop():
            if not done.is_set() and proc.poll() is None:
                try:
                    winjob.terminate(job)
                except OSError:  # silent: cleanup: the job may already be gone
                    pass
                try:
                    proc.kill()
                except OSError:  # silent: cleanup: the host may already be gone
                    pass
        timer = threading.Timer(DEBRIEF_QUIT_GRACE_S + .25, force_stop)  # After the writer's grace
        timer.daemon = True
        timer.start()

    def _debrief_fallback(self, reason) -> None:
        """The overlay is off until a restart: the app's Restart button (restart) or an engine start. The host stops
        and its queued ops go; the hotkeys, the watcher, the app and reports keep working (Ctrl+Shift+R still reaches
        the app). The app reads the printed line (app_engine.OVERLAY_OFF_END) for the status chip."""
        if self.controller is None:
            return
        self.controller = None  # First: a fault in the stop below leaves the overlay off, as the line says
        self.lobby.end("overlay off")  # Its own end message is dropped while the overlay is off
        self._debrief_wanted = False
        self._debrief_ops.clear()
        print(f"debrief: {reason}{app_engine.OVERLAY_OFF_END}", flush=True)
        self._stop_debrief()

    def restart(self) -> None:
        """Any thread: the user asked for the overlay again (the status chip's Restart)."""
        self.q.put((RESTART_MSG,))

    def _restart_overlay(self) -> None:
        """Overlay thread: an overlay that a fallback turned off is on again, with a new controller and no fault counted
        against it. Nothing shows before the next match end; the live match and the watcher go on."""
        if self.controller is None:
            self._debrief_respawns = 0
            self._loop_faults.clear()
            self._debrief_guid = None
            self._warm_off = False
            self._look_sent = None
            self._debrief_monitor_at = 0.0
            self.controller = self._new_controller()
            self._queue_chords()
        print(app_engine.OVERLAY_ON_LINE, flush=True)  # Also when it is on already: the app's chip follows this line

    def _supervise_debrief(self, phase) -> None:
        if self.debrief_proc is not None and self.debrief_proc.poll() is not None:
            code = self.debrief_proc.returncode
            if code != REPORT_NO_SAFE_WINDOW:  # Exit 20 logs its fallback line below
                print(f"debrief: host exited code {code}", flush=True)
            self._stop_debrief()
            if not self._debrief_wanted and self._rl_seen and self.controller is not None:
                # A host that exits while no surface is wanted was the warm one: warming ends for this Rocket
                # League run; no fallback and no respawn count, the next `ended` starts a host cold as before
                self._warm_failed(f"exit {code}")
                return
            if code == REPORT_NO_SAFE_WINDOW:
                self._debrief_fallback("no safe window")
                return
            # Requested shutdowns detach the process in _stop_debrief. Any exit
            # still attached here (including 0/EOF) is unexpected.
            if self._debrief_respawns >= 3:
                self._debrief_fallback("host crash budget exhausted")
                return
            self._debrief_respawns += 1
        if self.debrief_proc is None and phase not in REPORT_HIDDEN_PHASES:
            if self._debrief_wanted:
                self._start_debrief()
            elif self._warm_wanted():  # Never started mid-match; once up it stays through the matches
                self._warm_start()

    def _idle(self) -> bool:
        """Nothing for the overlay thread to do at POLL_MS: the last Rocket League check did not see the game (and
        was not unknown), no host runs or is wanted, nothing shows, no report request waits and the lobby is off."""
        if self._rl_seen or self._rl_was_running or self.debrief_proc is not None or self._debrief_wanted:
            return False
        if getattr(self, "pending_report", None) is not None:
            return False
        controller = self.controller
        if controller is not None and (getattr(controller, "state", "hidden") != "hidden"
                                       or getattr(controller, "_visible", False)):
            return False
        return not getattr(getattr(self, "lobby", None), "active", False)

    def _wait_idle(self) -> None:
        """Wait for at most IDLE_WAIT_S until a message is put on the queue (its wake event), so a show, hide,
        hotkey or stop is served at once; the next tick drains it. A queue without a wake event (a test's own queue)
        keeps the POLL_MS step."""
        wake = getattr(self.q, "wake", None)
        if wake is None:
            self._debrief_stop.wait(POLL_MS / 1000)
            return
        wake.wait(IDLE_WAIT_S)
        wake.clear()  # a put after this sets it again; one before it is drained by the next tick

    def _run_debrief(self) -> None:
        """Supervise the host; after a fallback (controller None) only the queue and the open route run. A turn that
        raises is reported and the loop goes on after LOOP_FAULT_WAIT_S; LOOP_FAULTS of them within LOOP_FAULT_WINDOW_S
        are the fallback, and the loop still runs then, for the queue and a restart."""
        try:
            while not self._debrief_stop.is_set():
                try:
                    if len(self._loop_faults) >= LOOP_FAULTS and self.controller is not None:
                        self._debrief_fallback("repeated faults")
                    self._turn()
                except Exception as exc:
                    self._report("debrief", exc)
                    now = time.monotonic()
                    self._loop_faults = [at for at in self._loop_faults if now - at < LOOP_FAULT_WINDOW_S] + [now]
                    self._debrief_stop.wait(LOOP_FAULT_WAIT_S)
        finally:
            self._debrief_wanted = False
            self._stop_debrief()
            for done in self._debrief_writers:
                done.wait(.5)

    def _turn(self) -> None:
        """One turn of the loop. While the overlay is idle (_idle) it ends with a wait on the queue for up to
        IDLE_WAIT_S instead of the POLL_MS step."""
        now = time.monotonic()
        if self.controller is not None and not self._idle() and now >= self._debrief_monitor_at:
            self.controller.on_message(("monitor", rl_monitor_rect()))
            self._debrief_monitor_at = now + 1.0
        self._tick(now)
        if self._debrief_stop.is_set():
            return
        if self._idle():
            self._wait_idle()
        else:
            self._debrief_stop.wait(POLL_MS / 1000)

    def _phase(self) -> str:
        try:
            return str(self.phase_fn())
        except Exception as exc:
            self._report("phase", exc)
            return "unknown"

    def _tick(self, now: float) -> None:
        if self.controller is not None:
            self._tick_debrief()
            return
        self._tick_off()

    def _tick_off(self) -> None:
        """The overlay is off (a debrief fallback): drain the queue so Ctrl+Shift+R requests
        still reach the app; `quit` stops the loop, a restart turns the overlay on for the next tick; everything else
        is dropped."""
        phase = self._phase()
        while True:
            try:
                msg = self.q.get_nowait()
            except queue.Empty:  # silent: queue drained
                break
            if msg[0] == "report":
                self._chord_report(*msg[1:])
            elif msg[0] == "open":
                self.pending_report = str(msg[1])
            elif msg[0] == "quit":
                self._debrief_stop.set()
            elif msg[0] == RESTART_MSG:
                self._restart_overlay()
                break  # The rest of the queue is for the overlay that is on again
        self._check_rl_closed()  # The hotkeys follow Rocket League in the off state too
        self._journal_step(phase)
        self._open_step(phase)

    def _tick_debrief(self) -> None:
        phase = self._phase()
        self._supervise_debrief(phase)
        if self.controller is None:
            self._tick_off()
            return
        while True:
            try:
                msg = self.q.get_nowait()
            except queue.Empty:  # silent: queue drained
                break
            if msg[0] == "report":  # The chord opens a report in the app, not the sheet (back to RL: hotkey thread)
                self._chord_report(*msg[1:])  # The shown match
            elif msg[0] == BACK_TO_RL_MSG[0]:
                # The report chord's round trip closes the open sheet when it returns to Rocket League, so
                # the sheet (hidden while the app held the front) does not come back over the game. Not at the first
                # press: the app takes the front then, and a resume sent at that close lands outside Rocket League
                # (a test sandbox run: RL stayed paused); the resume owed since the foreground hide goes out once
                # Rocket League is in front. Never an open (the controller's open branch).
                if getattr(self.controller, "state", None) == "sheet":
                    self.controller.on_message(("report",))
            elif msg[0] in ("ended", "stage", "debrief", "toggle", "chords", "quit"):
                if msg[0] == "ended":
                    demos = getattr(self, "demos_dir", None)
                    if (demos is not None and len(msg) > 1 and isinstance(msg[1], dict)
                            and "replay_saved" not in msg[1] and msg[1].get("abandoned") is not True):
                        from backpost import app_settings, debrief_ui
                        if app_settings.replay_download_state() != "on":
                            ended_info = dict(msg[1])
                            ended_info["replay_saved"] = bool(debrief_ui.has_replay_for_match(
                                demos, ended_info.get("match_guid"), ended_at=ended_info.get("ended_at")))
                            msg = ("ended", ended_info)
                self.controller.on_message(msg)
                if msg[0] == "ended":
                    phase = self._phase()  # The tick's can be older than the message; a match phase drops its report
                    info = msg[1] if len(msg) > 1 and isinstance(msg[1], dict) else {}
                    guid = info.get("match_guid")
                    if guid != self._debrief_guid:
                        self._debrief_guid = guid
                        self._debrief_respawns = 0
                        self._debrief_ops.clear()
                    # No host for an `ended` that shows nothing (ineligible, or left by the owner)
                    self._debrief_wanted = bool(getattr(self.controller, "_eligible", True)
                                                and getattr(self.controller, "_expect", True))
                    self._debrief_monitor_at = 0.0
                if msg[0] == "quit":
                    self._debrief_stop.set()
            elif msg[0] == "open":
                self.pending_report = str(msg[1])
            elif msg[0] in ("lobby", LOBBY_KEY_MSG):
                self._lobby_message(msg)
            elif msg[0] == "mmr":
                self._mmr_message(msg[1] if len(msg) > 1 else None)
            elif msg[0] == DEVICE_MSG:  # The hints follow the last input device
                self._device_changed(msg[1] if len(msg) > 1 else None)
            elif msg[0] == RESTART_MSG:
                self._restart_overlay()
        self._check_rl_closed()
        self._journal_step(phase)
        try:
            snap = self.freeplay_fn()
        except Exception as exc:
            self._report("freeplay", exc)
            snap = None
        rl_front = False
        try:
            front = rl_front = bool(rl_foreground())
        except Exception as err:
            warn("overlay", err, "Rocket League foreground check", once="overlay-rl-foreground")
            front = True  # A failing foreground check counts as Rocket League in front
        shown = bool(getattr(self.controller, "_visible", True))  # The host check and the window description matter only while something shows
        host_front = not front and shown and self._host_foreground()
        if host_front:
            front = True  # Our own focused sheet in front keeps it shown
        desc = "" if front or not shown else opener.foreground_desc()  # The hide line shows its front_words
        if desc and is_rl_desc(desc):
            # The foreground changed to Rocket League between the two reads of this tick (the host check's
            # process snapshot is slow); the later read wins, so one tick decides on one window
            front = rl_front = True
            desc = ""
        if rl_front:
            self._island_logged = False  # An island episode ends when Rocket League is back in front
        elif desc and is_shell_island(desc):  # A shell island in front counts as Rocket League
            if not getattr(self, "_island_logged", False):
                self._island_logged = True
                print(f"{SHELL_ISLAND_LINE}{desc}), kept", flush=True)
            front, desc = True, ""
        front, desc, rl_front = self._debounce_away(front, desc, rl_front, shown)
        self._journal_front = front  # Decides when an already-shown notice leaves (_notice_front)
        if getattr(self, "lobby", None) is not None:  # The lobby steps aside while another app holds the front
            self.lobby.front(front, _now())
        # The engine follows a host-side close (Esc, a key, a click, the sheet's Close) only on the host's own
        # signal: the sheet window the host showed and that held the foreground is no longer visible (the host hides
        # it with ShowWindow(hwnd, 0) on every close). A blur never closes the sheet (the host keeps it open and
        # the engine hides it while another app holds the front), so a focus change is never read as a close.
        if not getattr(self.controller, "_sheet_visible", False):
            self._sheet_hwnd = None  # re-learned once the re-shown sheet holds the foreground again
        if getattr(self.controller, "state", None) != "sheet":
            self._sheet_had_focus = False
            self._sheet_hwnd = None
        elif host_front:
            self._sheet_had_focus = True
            hwnd = self._front_hwnd()
            if hwnd and opener.window_pid(hwnd) == getattr(self.debrief_proc, "pid", None):
                self._sheet_hwnd = hwnd
        elif self._sheet_hwnd is None and getattr(self.controller, "_sheet_visible", False):
            # A sheet Windows refused the focus never holds the foreground; its window is learned once shown,
            # so the host's own close of it (the Esc hotkey) is followed too
            self._sheet_hwnd = self._shown_sheet_hwnd()
        # the window-gone signal stands alone (the sheet hwnd is learned only while it held the foreground), so a host
        # hide that lands after Rocket League is already in front still closes on a later tick
        if self._sheet_window_gone():
            print(FOLLOW_LINE, flush=True)
            self._sheet_had_focus = False
            self._sheet_hwnd = None
            self.controller.host_closed()
            self._debrief_ops.pop("sheet", None)  # a host respawn must not reopen it
        elif rl_front:
            self._sheet_had_focus = False  # the focus is Rocket League's now
        now_phase = self._phase()
        if now_phase in REPORT_HIDDEN_PHASES:  # A kickoff since the tick began: no sheet or app may take the front
            phase = now_phase
        nudge = getattr(self.controller, "_resume_owed", False) or getattr(self.controller, "_resume_sent", False)  # The main-window check runs only while a nudge is owed or out
        self.controller.step(phase, snap, foreground=front, front_desc=desc, rl_front=bool(rl_front and nudge and rl_main_front()))
        self._supervise_debrief(phase)
        self._open_step(phase)  # Ctrl+Shift+R: the phase-gated route to the app

    def _check_rl_closed(self) -> None:
        """When Rocket League closes (opener.rl_running, checked at most once a second; never
        inferred from a socket drop) the lobby ends, the debrief state clears and its host stops; it is not started
        again until the next `ended`. An error counts as running. Runs in every overlay state (controller None
        too) and tells the hotkey thread to register ids 1 and 2 while Rocket League runs, unregister once it closed."""
        now = time.monotonic()
        if now < self._rl_check_at:
            return
        self._rl_check_at = now + 1.0
        try:
            up = bool(opener.rl_running())
            running = up or opener.rl_last_unknown()  # A failed snapshot is unknown, not "closed"
            self._rl_seen = up  # The warm host follows a check that worked and saw the game
        except Exception as exc:
            warn("overlay", exc, "Rocket League running check", once="overlay-rl-running")
            running = True
            self._rl_seen = False
        Overlay._journal_rl(self, self._rl_seen)  # Only a check that saw the game marks the day
        if getattr(self, "red", None) is not None:
            self.red.rl_check(running)
        if not running:
            self._warm_off = False  # The next Rocket League run tries a warm start again
        if running != self._main_posted and self._hotkey_tid is not None:  # None: retried on the next check
            try:  # A failed post (zero return or exception) keeps `_main_posted`; the next check posts again
                if _u32.PostThreadMessageW(self._hotkey_tid, WM_MAIN_KEYS, int(running), 0):
                    self._main_posted = running
                else:
                    warn("overlay", OSError("PostThreadMessageW returned 0"), "hotkeys main post",
                         once="overlay-hotkeys-main-post")
            except Exception as exc:
                warn("overlay", exc, "hotkeys main post", once="overlay-hotkeys-main-post")
        Overlay._check_bindings(self)  # A binding saved on Setup or Settings is registered again at once
        if not running and self._rl_was_running:
            self.lobby.end("Rocket League closed")
            if self.controller is not None:
                self.controller.rl_closed()
                self._debrief_wanted = False
                self._debrief_ops.clear()
                self._sheet_had_focus = False
                self._stop_debrief()
        self._rl_was_running = running

    # ----- the journal (journal.Tracker, set by watch mode; None: no journal prompts) -----
    def _journal_rl(self, up: bool) -> None:
        """Each Rocket League check: the journal marks the day Rocket League ran and the start prompt. Tolerates an
        Overlay built without __init__ (tests); never raises."""
        tracker = getattr(self, "journal", None)
        if tracker is None:
            return
        try:
            tracker.rl_check(bool(up), self._phase())
        except Exception as exc:
            warn("overlay", exc, "journal check", once="overlay-journal-check")

    def _notice_front(self, shown: bool, due: bool) -> bool:
        """The game is in front for a notice in the lobby window. One that is not open yet checks Rocket League's real
        foreground right now (no 1.5 s away debounce), matching the lobby card; an already-shown one follows the tick's
        debounced front."""
        return getattr(self, "_journal_front", True) if shown else due and self._game_front()

    def _red_step(self, phase: str, send, lobby_active: bool) -> bool:
        """Each tick, before the journal's notice: the red notice in the host's lobby window (red_notice.RedNotice).
        True: the journal's notice does not open now."""
        red = getattr(self, "red", None)
        if red is None:
            return False
        try:
            now, tracker = _now(), getattr(self, "journal", None)
            card = red.card(phase, now)
            shown = red.show(card, send, front=self._notice_front(red.shown is not None, card is not None),
                             taken=lobby_active, waits=tracker is not None and tracker.waits(phase), now=now)
            # A journal notice that is on screen stays until the red one opens: only its own step closes it
            return shown or (getattr(tracker, "_shown", None) is None and red.pending(now))
        except Exception as exc:
            warn("overlay", exc, "red notice step", once="overlay-red-notice-step")
            return False

    def _journal_step(self, phase: str) -> None:
        """Each tick: the red notice, then the journal's. A match start spends or hides a prompt; a counted ranked match
        end makes the popup due. While the Journal is off, no notice is asked for (an already-shown notice is still
        closed)."""
        send = self._send_debrief if getattr(self, "_debrief_writer_q", None) is not None else None
        taken = bool(getattr(getattr(self, "lobby", None), "active", False))
        taken = Overlay._red_step(self, phase, send, taken) or taken
        tracker = getattr(self, "journal", None)
        if tracker is None:
            return
        try:
            tracker.step(phase)
            if callable(getattr(tracker, "is_enabled", None)) and not tracker.is_enabled():
                if getattr(tracker, "_shown", None) is None:
                    return
            # The journal notice in the host's lobby window; no host: nothing shows (Setup shows the mark).
            front = Overlay._notice_front(self, getattr(tracker, "_shown", None) is not None,
                                          getattr(tracker, "due", None) is not None)
            tracker.notice_step(phase, send, lobby_active=taken, now=_now(), front=front)
        except Exception as exc:
            warn("overlay", exc, "journal step", once="overlay-journal-step")

    # ----- report requests: shown in the Backpost app, never in a window of our own or a browser -----
    def _shown_report(self):
        """The match the debrief shows: its game id, or "live-<guid>" for a live-only
        match; None when nothing is shown, or a cancelled match with no replay, which the app's list does not hold
        (then the match played last)."""
        controller = self.controller
        payload = getattr(controller, "payload", None)
        if not isinstance(payload, dict) or getattr(controller, "state", "hidden") == "hidden":
            return None
        game_id = payload.get("game_id")
        if game_id is not None and not isinstance(game_id, bool):
            try:
                return int(game_id)
            except (TypeError, ValueError):  # silent: parse fallback: not a game id
                pass
        guid = payload.get("match_guid")
        result = payload.get("result")
        if isinstance(result, dict) and result.get("abandoned"):
            return None
        if guid and (payload.get("live") or game_id is None):
            target = f"live-{str(guid).replace('-', '').upper()}"
            if _LIVE_TARGET.match(target):
                return target
        return None

    def _chord_report(self, source: str = "chord") -> None:
        """A queued report chord (the hotkey thread already took the back-to-Rocket-League branch when the app
        was in front): one decision line, then the request for the shown match."""
        print(CHORD_OPEN_LINE.format(desc=opener.front_words(opener.foreground_desc())), flush=True)
        self._request_report(source)

    def _request_report(self, source: str = "chord") -> None:
        if source != "pad":
            self.pending_report = SHOWN_MATCH
        elif self.pending_report is None:  # Never in place of a held chord, which a match keeps
            self.pending_report = PAD_SHOWN_MATCH

    def _open_step(self, phase: str) -> None:
        """Send the newest pending request to the running Backpost app once the phase allows it (never in live play,
        a countdown or a goal replay; an unknown phase only while Rocket League is not in front). A press opens the
        match shown at that time, else the one played last. A chord pressed in a match waits for its end; a
        controller press still waiting at the kickoff is dropped, as the button is the game's there. One attempt per
        request: when no app answers nothing opens, one line is logged and the request is dropped."""
        if self.pending_report is None:
            return
        if self.pending_report == PAD_SHOWN_MATCH and phase in REPORT_HIDDEN_PHASES:
            self.pending_report = None
            return
        rl_front = False
        if phase not in REPORT_HIDDEN_PHASES and phase not in REPORT_CONFIRMED_PHASES:
            rl_front = rl_foreground()
        if not open_allowed(phase, rl_front):
            return
        pending = self.pending_report
        if pending in (SHOWN_MATCH, PAD_SHOWN_MATCH):
            pending = self._shown_report() or newest_played_game(self.reports_dir)
        now_phase = self._phase()
        if now_phase in REPORT_HIDDEN_PHASES:  # A kickoff meanwhile: the database read can wait seconds
            self._open_step(now_phase)  # Drops a controller press, keeps a shortcut
            return
        self.pending_report = None
        if pending is None:
            print("overlay: no report yet", flush=True)
            return
        # "live-<guid>" names a live-only match; else the game id, never a
        # file; a request naming neither is dropped
        path = open_target(pending)
        if path is None:
            print("overlay: open request without a match dropped", flush=True)
            return
        if self.open_in_flight.is_set():  # One attempt at a time; this press is dropped, not queued
            return
        self.open_in_flight.set()

        def attempt() -> None:
            try:
                from backpost import app_signal
                if not app_signal.signal_open(path):
                    print(open_failure_line(app_signal.last_signal_reason), flush=True)
                else:
                    print(REPORT_SENT_LINE, flush=True)
            except Exception as exc:  # never raises; the request is dropped
                print(open_failure_line(type(exc).__name__), flush=True)
                self._report("open in app", exc)
            finally:
                self.open_in_flight.clear()

        try:
            self.open_runner(attempt)  # off the overlay thread: signal_open can wait up to app_signal.OPEN_SECONDS
        except Exception as exc:  # no thread could start: the request is dropped
            self.open_in_flight.clear()
            print(open_failure_line(type(exc).__name__), flush=True)
            self._report("open in app", exc)


def start(cfg, reports_dir="reports", demos_dir=None) -> Overlay | None:
    """Start the debrief overlay (config overlay, hotkeys); None when off. Never raises."""
    if not getattr(cfg, "overlay", True) or sys.platform != "win32":
        return None
    try:
        ov = Overlay(reports_dir=reports_dir, hotkey_toggle=getattr(cfg, "overlay_hotkey_toggle", DEFAULT_TOGGLE),
                     hotkey_report=getattr(cfg, "overlay_hotkey_report", DEFAULT_REPORT),
                     playlists=getattr(cfg, "playlists", None),
                     hotkey_lobby=getattr(cfg, "overlay_hotkey_lobby", DEFAULT_LOBBY),
                     demos_dir=demos_dir)
        from backpost.config import OVERLAY_OPACITY_DEFAULT
        from backpost.lobby import PAD_CAPS
        ov._look = {"opacity": getattr(cfg, "overlay_opacity", OVERLAY_OPACITY_DEFAULT),
                    "pad": PAD_CAPS.get(getattr(cfg, "sheet_pad", "off"), ""),
                    "report_pad": PAD_CAPS.get(getattr(cfg, "report_pad", "off"), "")}
        ov.config_path = Path("config.yaml").resolve()  # watch mode loads config.yaml from its working folder
        return ov.start()
    except Exception as exc:
        print(f"overlay: not started: {type(exc).__name__}: {exc}", flush=True)
        return None
