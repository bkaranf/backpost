"""`python -m backpost app`: the Backpost window + tray around the supervised watcher engine
(data root setting, frozen engine command, updates, start with Windows). pywebview and pystray load only inside
`run()`."""
from __future__ import annotations

import collections
import contextlib
import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path

from backpost import brand, frozen, lock, logutil, timeutil, win_format
from backpost import secrets as token_store  # The ballchasing token store (not the standard library's)
from backpost.app_engine import TREE_WAIT
from backpost.logutil import warn

REPO = Path(__file__).resolve().parent.parent  # dev's default data root; frozen.data_root() picks the real one
HTML = Path(__file__).resolve().parent / "static" / "app" / "app.html"
ICONS = HTML.parent / "icons"
SIGNAL_SECONDS = 3.0
RETRY_SECONDS = 35.0  # A relaunch waits this long for a quitting holder to exit
QUITTING = "quitting"
# A holder whose quit hands over to an update answers this instead; a second start reads any reply other than
# QUITTING as "signalled" and exits, so an update's quit is never taken over
UPDATING = "updating"
SESSION_END_SECONDS = 5.0  # The engine stop when Windows ends the session
# Quit's engine stop (tray Quit, the "quit" message, the window's end): the supervisor waits this long for the
# engine, then kills its job. tools/build_release.py app_close_wait() is this plus a margin, so a ship's close never
# hard-stops an app that is still inside its own clean stop.
QUIT_ENGINE_SECONDS = 30.0
# A quit that still hangs QUIT_FORCE_SECONDS after the engine stop returned ends the process by force.
# The engine stop itself (QUIT_ENGINE_SECONDS, then up to two TREE_WAITs) gets QUIT_OUTER_SECONDS in all from the
# quit's start.
QUIT_FORCE_SECONDS = 10.0
QUIT_OUTER_SECONDS = QUIT_ENGINE_SECONDS + 2 * TREE_WAIT + QUIT_FORCE_SECONDS
# A second start ends a holder that still answers "quitting" once RETRY_SECONDS ran out and it has no
# engine left, or at TAKEOVER_SECONDS in any case (by then its own forced end is past); then waits this long for it
TAKEOVER_SECONDS = QUIT_OUTER_SECONDS + SIGNAL_SECONDS
TAKEOVER_END_SECONDS = 10.0
HIDE_NOTICE = f"{brand.NAME} is still open in the tray. Quit from the tray icon."  # No "watch" word
TRAY_OPEN_LATEST = "Open latest match"  # The app shows a match, no "report"
# The tray's On/Off item (the status chip's switch): "Turn off" while On, "Turn on" while Off
TRAY_TURN_OFF = "Turn off"
TRAY_TURN_ON = "Turn on"
# OP.GG-style display scale and window position tray items
TRAY_DISPLAY_SCALE = "Display scale"
TRAY_AUTO_SIZE = "Auto-size"
TRAY_RESET_POSITION = "Reset app position"
# The drawn title bar (docs/design-system/index.html 6.9.1), in CSS px (x the window's DPI scale)
TITLE_BAR_PX = 32
TITLE_CONTROL_PX = 44
TITLE_CONTROLS = 3
def _system_folder(env, names, *tail) -> Path:
    """The first set variable of `names` (a stranger's Windows may sit on D: or use other folders), else
    <the home drive>\\<tail[0]>; then the rest of `tail`. No fixed drive letter."""
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return Path(value, *tail[1:])
    drive = (env.get("SystemDrive") or "").strip() or Path.home().anchor.rstrip("\\/")
    return Path(drive + "\\", *tail)


def epic_manifests(env=None) -> Path:
    """The Epic launcher's manifest folder: %ProgramData%\\Epic\\EpicGamesLauncher\\Data\\Manifests."""
    env = os.environ if env is None else env
    return _system_folder(env, ("ProgramData", "ALLUSERSPROFILE"), "ProgramData", "Epic", "EpicGamesLauncher",
                          "Data", "Manifests")


def epic_installs(env=None) -> Path:
    """The Epic launcher's install list: %LOCALAPPDATA%\\com.epicgames.eglv2\\installations.jsonl."""
    env = os.environ if env is None else env
    local = (env.get("LOCALAPPDATA") or "").strip()
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "com.epicgames.eglv2" / "installations.jsonl"


def rl_default_roots(env=None) -> tuple[Path, ...]:
    """Epic's default Rocket League folder: %ProgramW6432% (64-bit Program Files), else %ProgramFiles%."""
    env = os.environ if env is None else env
    return (_system_folder(env, ("ProgramW6432", "ProgramFiles"), "Program Files", "Epic Games", "rocketleague"),)


EPIC_MANIFESTS = epic_manifests()
EPIC_INSTALLS = epic_installs()
RL_DEFAULT_ROOTS = rl_default_roots()
# A saved change that needs it restarts watching by itself (Api._restart_when_free): now, or once
# the match that is live has ended. The reply asks the player for nothing.
SAVED_NOTICE = "Saved."
SAVED_AFTER_MATCH = "Saved. It applies when this match ends."
# The account pick's reply (the engine restarts with the account by itself: _restart_when_free; while Off no
# engine starts, so the reply is SAVED_NOTICE) and the Epic sign-out's (it restarts the engine by itself too)
ACCOUNT_SAVED = f"Saved. {brand.NAME} restarts with your account."
SIGNED_OUT = "Signed out."
LIVE_QUIET_S = 120.0  # A match whose newest live event is older than this is not being played any more
# The Esc pause switch: the overlay reads it fresh. The opacity slider and the live switch left (the engine uses
# their defaults); Api.settings sends neither value
APPEARANCE_KEYS = ("pause_rl_on_sheet",)


def _appearance_values(config_path) -> dict:
    from backpost import config
    return {"pause_rl_on_sheet": config.load(config_path).pause_rl_on_sheet}


# Settings' Help "Support Backpost" link: the one place the support address is written. Empty: no link and
# Api.open_support opens nothing; only an https:// address turns the link on.
SUPPORT_URL = ""


def _support_address() -> str:
    """SUPPORT_URL when it is an https:// address with a host, else ""."""
    from urllib.parse import urlsplit
    url = SUPPORT_URL.strip() if isinstance(SUPPORT_URL, str) else ""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        warn("app", exc, "support address")
        return ""
    return url if parts.scheme == "https" and parts.netloc else ""


PAD_KEYS = ("lobby_pad", "sheet_pad", "report_pad")
LOBBY_KEYS = ("lobby_overlay", "lobby_hide_at_kickoff", "lobby_records", "lobby_pad",
              "sheet_pad", "report_pad")  # The engine reads them fresh, no restart
JOURNAL_KEYS = ("journal_enabled", "journal_reminders")  # Restarts watching; the tracker reads them fresh


def _lobby_values(config_path) -> dict:
    from backpost import config
    cfg = config.load(config_path)
    return {key: getattr(cfg, key) for key in LOBBY_KEYS + JOURNAL_KEYS}


BINDING_SLOTS = ("toggle", "report", "lobby") + PAD_KEYS  # The Shortcuts card's slots (Api.apply_bindings)


def _engine_states(chords: dict) -> dict:
    """overlay.hotkey_states for `chords` (the engine's last register pass); None per key when it cannot be read."""
    try:
        from backpost.overlay import hotkey_states
        return hotkey_states(chords)
    except Exception as exc:
        warn("app", exc, "hotkey state")
        return {a: None for a in chords}


def _binding_slots(chords: dict, pads: dict, states: dict) -> dict:
    """{slot: {"state", "reason", "value", "label"}} for the three keys (`chords` as config.yaml holds them,
    `states` from overlay.hotkey_states) and the three controller buttons (`pads`: lobby.PADS names or "Not set").
    The five states and their meaning: Api.apply_bindings."""
    from backpost import hotkeys, lobby
    out = {}
    for action, chord in chords.items():
        if hotkeys.is_not_set(chord):
            out[action] = {"state": "not_set", "reason": None, "value": None, "label": hotkeys.NOT_SET}
            continue
        state = states.get(action)
        row = {"state": "saved", "reason": hotkeys.SAVED_WAITING}
        if state == "ok":
            row = {"state": "working", "reason": None}
        elif state == "taken":
            row = {"state": "taken", "reason": hotkeys.TAKEN.format(chord=hotkeys.shown(chord))}
        out[action] = {**row, "value": str(chord).strip().lower(), "label": hotkeys.shown(chord)}
    for key, value in pads.items():
        pad = lobby.normalize_pad(value)
        if pad is None or pad == lobby.DEFAULT_PAD:
            out[key] = {"state": "not_set", "reason": None, "value": None, "label": hotkeys.NOT_SET}
        else:
            out[key] = {"state": "working", "reason": None, "value": pad, "label": lobby.PADS[pad][1]}
    return out


def _binding_defaults() -> dict:
    """Each slot's default, the values "Reset to defaults" sets (None: not set), in Api.apply_bindings' form."""
    from backpost import hotkeys
    return {**hotkeys.DEFAULTS, **dict.fromkeys(PAD_KEYS)}


# A picked data folder applies by itself, with no restart of the app: the engine
# moves to it (Api._switch_root) now, or, while Rocket League runs (or its state is unknown), once it has closed
ROOT_NOTICE = "Saved. It applies when you close Rocket League."
ROOT_APPLIED = "Now using this data folder"  # A pick out of a held start applies at once, no restart
# The low-disk state of Api.status()["disk"]: the data root's drive under 10 GB free.
STARTUP_CHECK_WAIT_S = 6.0  # Api.startup waits this long for the start check (under the UI's 8 s timer)
WARM_AFTER_START_S = 60.0  # Api.warm_after_start: the one background Home read after the app's start
LOW_DISK_GB = 10
LOW_DISK_MARGIN_GB = 1  # clears only at LOW_DISK_GB + this, so a drive at the line logs no flip per check
DISK_CHECK_S = 60.0  # one disk read per minute, whatever the page's poll rate


def _default_data_dir() -> str:
    """Config's default data_dir (frozen.default_root(), read at call time)."""
    return str(frozen.default_root(REPO))


def __getattr__(name):
    """DEFAULT_DATA_DIR (Config's default data_dir) and UPDATE_FEED (the local Velopack feed,
    <DEFAULT_DATA_DIR>\\releases) follow frozen.default_root() at each read, so they match Config() in one process.
    app.run builds its Updater from BACKPOST_UPDATE_FEED, else the configured data_dir's releases folder."""
    if name == "DEFAULT_DATA_DIR":
        return _default_data_dir()
    if name == "UPDATE_FEED":
        return str(Path(_default_data_dir()) / "releases")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_instance: dict = {}  # keeps the lock handle and the listener alive for the process lifetime


PIPE_PREFIX = "\\\\.\\pipe\\backpost-app-"  # \\.\pipe\backpost-app-<USERNAME>: the single-instance pipe


def _default_pipe() -> str:
    from backpost import playback
    suffix = playback.PIPE_SUFFIX if playback.active() else ""  # A playback app never answers the real one
    return f"{PIPE_PREFIX}{os.environ.get('USERNAME', 'user')}{suffix}"


def instance_target(env=None) -> tuple[Path, str]:
    """The app.key folder and the pipe of the app that runs under `env` (its LOCALAPPDATA and USERNAME; default
    this process's environment), playback aside: the same folder as frozen.state_dir() and the same pipe as
    _default_pipe() inside that app. A tool passes both to signal_quit, so the message reaches that app and no other
    (a replica sandbox app runs under its own LOCALAPPDATA and USERNAME)."""
    env = os.environ if env is None else env
    local = env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(local) / brand.STATE_FOLDER, f"{PIPE_PREFIX}{env.get('USERNAME', 'user')}"


def _inst_dir() -> Path:
    """app.lock / app.key folder: %LOCALAPPDATA%\\Backpost; under playback its playback subfolder."""
    from backpost import playback
    return frozen.state_dir() / "playback" if playback.active() else frozen.state_dir()


# The journal's "next" entry (saved with Rocket League closed) lives for one app run. A tray quit and each start
# clear it; an update restart keeps it: _update writes this marker (a timestamp) in _inst_dir() right before its quit,
# and the next start removes it and keeps the entry when it is younger than UPDATE_MARKER_MAX_S.
UPDATE_MARKER = "update-restart.marker"
UPDATE_MARKER_MAX_S = 15 * 60.0
JOURNAL_CLEAR_TIMEOUT_S = 1.0  # the quit and the start never wait long on a busy database


def write_update_marker(inst_dir: Path, now: float | None = None) -> None:
    folder = Path(inst_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / UPDATE_MARKER).write_text(f"{time.time() if now is None else now:.3f}\n", encoding="utf-8")


def take_update_marker(inst_dir: Path, now: float | None = None) -> bool:
    """Read and remove the update marker. True only for a readable marker under UPDATE_MARKER_MAX_S old, so a failed
    or aborted update keeps the entry for one start at most."""
    path = Path(inst_dir) / UPDATE_MARKER
    if not path.exists():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        warn("app", exc, "update marker read")
        text = ""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        warn("app", exc, "update marker remove")
    try:
        stamp = float(text.strip())
    except ValueError as exc:  # unreadable: as no marker
        warn("app", exc, "update marker")
        return False
    age = (time.time() if now is None else now) - stamp
    return 0 <= age < UPDATE_MARKER_MAX_S


def _journal_clear_allowed(db_path) -> bool:
    """Outside playback, always. Under playback (BACKPOST_PLAYBACK=1) only when `db_path` lies inside the valid sandbox
    (frozen.valid_root(BACKPOST_DATA_ROOT)): with no valid sandbox frozen.data_root falls back to the owner's real data
    root, whose "next" entry a playback run never clears."""
    from backpost import playback
    if not playback.active():
        return True
    sandbox = frozen.valid_root(os.environ.get(playback.ROOT_ENV) or "")
    if sandbox is None:
        return False
    try:
        return Path(db_path).resolve().is_relative_to(sandbox.resolve())
    except (OSError, ValueError) as exc:
        warn("app", exc, "journal: playback sandbox check")
        return False


def clear_next_entry(db_path, move: bool = False) -> int | None:
    """Delete the journal's "next" entry (journal.clear_next) in one transaction. `move`: a session open now takes the
    entry first (journal.move_next), as at its start. Never raises: a missing database or a schema below this build's
    (db.schema_ready) returns None cleanly with no warning; a newer schema or a busy database gives one warning line
    and None; the next start tries again. Else the number of rows deleted. Under playback only a database inside the
    valid sandbox is cleared (_journal_clear_allowed): never the owner's."""
    from backpost import db, journal
    if not _journal_clear_allowed(db_path):
        return None
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        ro = db.connect_readonly(path, timeout=JOURNAL_CLEAR_TIMEOUT_S)
    except Exception as exc:
        warn("app", exc, "journal: clear the next entry")
        return None
    try:
        ready = db.schema_ready(ro)
    finally:
        ro.close()
    if not ready:
        return None
    try:
        con = journal.open_write(path, timeout=JOURNAL_CLEAR_TIMEOUT_S)
    except Exception as exc:
        warn("app", exc, "journal: clear the next entry")
        return None
    try:
        if move:
            key = journal.current_session(con)
            if key is not None:
                journal.move_next(con, key)
        gone = journal.clear_next(con)
        con.commit()
        return gone
    except Exception as exc:
        con.rollback()
        warn("app", exc, "journal: clear the next entry")
        return None
    finally:
        con.close()


def journal_at_start(inst_dir: Path, db_path, log, now: float | None = None) -> None:
    """At a start as the holder with a readable data root, before the engine starts: an update restart (a
    fresh marker) keeps the "next" entry; any other start (after a crash, a force close, a PC restart) clears it.
    Never moves it: the engine's tracker does that when a session starts."""
    if take_update_marker(inst_dir, now):
        log("app: journal: next entry kept (update restart)")
        return
    gone = clear_next_entry(db_path)
    if gone:
        log("app: journal: next entry cleared at start")


OPEN_PREFIX = "open "  # "open <game id>" / "open live-<guid>": show the window on that match
OPEN_SECONDS = 1.5  # signal_open gives up after this: the overlay thread never waits longer
SESSION_PREFIX = "session "  # "session <id>": Rocket League closed, show the window on that Session page
SESSION_SIGNED_OUT = "out"  # "session <id> out": the owner is not signed in to Epic
SESSION_AGAIN = "again"  # "session <id> again": RL relaunched inside debounce; re-arm front
QUIT_MESSAGE = "quit"  # "quit": ask the running app to quit cleanly (same path as tray Quit)
# "draw hidden": the replica sandbox's test copy only (BACKPOST_REPLICA=1): the hidden window's page draws while the
# window stays hidden (_App.draw_hidden), so the release check reads Home with no window. Any other app takes it as an
# unknown message.
DRAW_MESSAGE = "draw hidden"


last_signal_reason: str = ""  # Why the last signal_open/signal_session/signal_quit ended: "delivered" | "no_app" |
# "no_answer" (timed out) | an exception class name; the public return stays bool


HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x2, 0x4, 0x10
GW_HWNDPREV = 3
WS_EX_TOPMOST = 0x8
DWMWA_CLOAKED = 14


def _window_is_normal(user32, hwnd: int) -> bool:
    """True when `hwnd` is neither minimized (IsIconic) nor maximized (IsZoomed)."""
    import ctypes
    if isinstance(user32, ctypes.CDLL):
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsZoomed.argtypes = [ctypes.c_void_p]
    h = ctypes.c_void_p(hwnd)
    return not bool(user32.IsIconic(h)) and not bool(user32.IsZoomed(h))


def _set_window_state_normal(native) -> None:
    """Set WinForms native.WindowState to Normal (falls back to 'Normal' when System.Windows.Forms is absent)."""
    try:
        from System.Windows.Forms import FormWindowState
        native.WindowState = FormWindowState.Normal
    except ImportError as exc:
        logging.getLogger(__name__).debug("System.Windows.Forms unavailable (%s); using string WindowState", exc)
        native.WindowState = "Normal"


def _on_top(user32, hwnd: int, limit: int = 5000) -> bool:
    """`hwnd` is visible, not minimized, and no window of another process that the owner can see lies above it
    in the z-order among the normal (not always-on-top) windows: the GetWindow(GW_HWNDPREV) walk skips hidden,
    minimized, DWM-cloaked, WS_EX_TOPMOST (the taskbar, overlays such as the debrief pill), zero-size and LWA alpha 0
    windows and the app's own windows. Windows only; an error reads as not on top."""
    import ctypes
    from ctypes import wintypes
    try:
        if isinstance(user32, ctypes.CDLL):  # a test's stand-in takes no argtypes
            user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetWindow.restype = ctypes.c_void_p
            for name in ("IsWindowVisible", "IsIconic"):
                getattr(user32, name).argtypes = [ctypes.c_void_p]
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            user32.GetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                                                          ctypes.POINTER(ctypes.c_ubyte),
                                                          ctypes.POINTER(wintypes.DWORD)]
        if not user32.IsWindowVisible(ctypes.c_void_p(hwnd)) or user32.IsIconic(ctypes.c_void_p(hwnd)):
            return False

        def pid_of(h):
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(pid))
            return pid.value

        try:  # loaded once per walk, so a missing DWM gives one log line, not one per window
            dwm = ctypes.WinDLL("dwmapi")
        except (AttributeError, OSError) as exc:
            warn("app", exc, "dwm load, no window reads as cloaked", once="app-dwm-load")
            dwm = None

        def cloaked(h):
            if dwm is None:
                return False
            val = wintypes.DWORD(0)
            return dwm.DwmGetWindowAttribute(
                wintypes.HWND(h), DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val)) == 0 and bool(val.value)

        def alpha_zero(h):
            key, alpha, flags = wintypes.DWORD(), ctypes.c_ubyte(), wintypes.DWORD()
            if not user32.GetLayeredWindowAttributes(ctypes.c_void_p(h), ctypes.byref(key), ctypes.byref(alpha),
                                                     ctypes.byref(flags)):
                return False
            return bool(flags.value & 2) and alpha.value == 0

        # the virtual screen (SM_XVIRTUALSCREEN .. SM_CYVIRTUALSCREEN): a window parked off every monitor is not seen
        vx, vy, vw, vh = (int(user32.GetSystemMetrics(i)) for i in (76, 77, 78, 79))
        own = pid_of(hwnd)
        other, n = user32.GetWindow(ctypes.c_void_p(hwnd), GW_HWNDPREV), 0
        while other and n < limit:
            n += 1
            h = int(other)
            rect = wintypes.RECT()
            if (user32.IsWindowVisible(ctypes.c_void_p(h)) and not user32.IsIconic(ctypes.c_void_p(h))
                    and not (user32.GetWindowLongW(ctypes.c_void_p(h), -20) & WS_EX_TOPMOST)  # GWL_EXSTYLE
                    and pid_of(h) != own
                    and user32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(rect))
                    and rect.right > rect.left and rect.bottom > rect.top
                    and rect.left < vx + vw and vx < rect.right and rect.top < vy + vh and vy < rect.bottom
                    and not cloaked(h) and not alpha_zero(h)):
                return False
            other = user32.GetWindow(ctypes.c_void_p(h), GW_HWNDPREV)
        return True
    except Exception as exc:
        warn("app", exc, "z-order read")
        return False


def _allow_foreground() -> None:
    """The engine got the hotkey (or saw Rocket League close), so it may pass its foreground right on: only the app's
    own process may take the foreground once (AllowSetForegroundWindow(pid), the pid from BACKPOST_APP_PID, which
    Supervisor._launch sets). The grant to any process is gone. A missing or bad pid: no grant, one line.
    Windows only; failure ignored."""
    if os.name != "nt":
        return
    raw = os.environ.get("BACKPOST_APP_PID", "")
    try:
        pid = int(raw)
        if pid <= 0:
            raise ValueError(f"BACKPOST_APP_PID {raw!r} is not a positive pid")
    except ValueError as exc:
        warn("app", exc, "foreground grant skipped (no app pid)", once="foreground-pid")
        return
    try:
        import ctypes
        ctypes.WinDLL("user32").AllowSetForegroundWindow(ctypes.c_uint32(pid).value)
    except Exception as exc:
        warn("app", exc, "foreground grant")


def _send(dir, pipe, message, seconds: float) -> bool:
    """Send one message to the app holding dir/app.lock over its authenticated pipe, on a daemon thread so a hung
    holder cannot outlast `seconds`; True when it was delivered. Sets last_signal_reason. Never raises."""
    global last_signal_reason
    from multiprocessing.connection import Client

    key_path = Path(dir) / "app.key"
    done: list = []
    reason: list = []

    def attempt():
        try:
            key = key_path.read_bytes()
            if len(key) != 32:  # a stale or torn key: no app holds it
                reason.append("no_app")
                return
            conn = Client(pipe or _default_pipe(), family="AF_PIPE", authkey=key)
            try:
                conn.send(message)
            finally:
                conn.close()
            done.append(True)
        except FileNotFoundError:  # silent: no key file, or the pipe does not exist: no app holds it
            reason.append("no_app")
        except Exception as exc:
            reason.append(type(exc).__name__)

    try:
        worker = threading.Thread(target=attempt, name="backpost-app-signal", daemon=True)
        worker.start()
        worker.join(max(0.0, seconds))
    except Exception as exc:
        last_signal_reason = type(exc).__name__
        return False
    if done:
        last_signal_reason = "delivered"
        return True
    last_signal_reason = reason[0] if reason else "no_answer"
    return False


def signal_open(path, dir=None, pipe=None) -> bool:
    """Ask the running Backpost app to show its window on a match (one attempt, at most OPEN_SECONDS): `path` is the
    game id (the app opens '#match/<id>') or "live-<guid>". True when the app took the
    request, False when no app answers (why: last_signal_reason). Never starts the app and never raises."""
    global last_signal_reason
    try:
        folder = _inst_dir() if dir is None else Path(dir)
        _allow_foreground()
        return _send(folder, pipe, OPEN_PREFIX + str(path), OPEN_SECONDS)
    except Exception as exc:
        last_signal_reason = type(exc).__name__
        return False


def signal_session(session_id, signed_in: bool = True, dir=None, pipe=None) -> bool:
    """Ask the running Backpost app to open the Session page of rl_sessions row `session_id` (sent by the
    engine once per non-empty Rocket League run, after Rocket League closed); it says whether the
    owner is signed in to Epic. The app shows that page
    behind and flashes its taskbar button, so no foreground is granted here. True when the app took it, False
    when no app answers. Never starts the app and never raises."""
    global last_signal_reason
    try:
        folder = _inst_dir() if dir is None else Path(dir)
        message = SESSION_PREFIX + str(int(session_id)) + ("" if signed_in else f" {SESSION_SIGNED_OUT}")
        return _send(folder, pipe, message, OPEN_SECONDS)
    except Exception as exc:
        last_signal_reason = type(exc).__name__
        return False


def signal_quit(dir=None, pipe=None) -> bool:
    """Ask the running Backpost app to quit cleanly (one attempt, at most OPEN_SECONDS), over the same
    authenticated single-instance pipe as signal_open. True when the app took the message, False when no
    app answers (why: last_signal_reason). Never starts the app and never raises.
    True does not mean the app quits: it is also True when the app was already quitting (the listener answers
    "quitting" and _send does not read the reply), when the app has no window yet (the message is logged and
    dropped), and when an older app without the "quit" message takes it and does nothing. A caller judges the
    quit by the app's pids ending."""
    global last_signal_reason
    try:
        folder = _inst_dir() if dir is None else Path(dir)
        return _send(folder, pipe, QUIT_MESSAGE, OPEN_SECONDS)
    except Exception as exc:
        last_signal_reason = type(exc).__name__
        return False


def signal_session_again(session_id, dir=None, pipe=None) -> bool:
    """Tell the running Backpost app that Rocket League relaunched inside the close debounce for
    rl_sessions row `session_id`, so it forgets any prior front of that run and the later real close can bring
    the app forward again. True when the app took it, False when no app answers. Never raises."""
    global last_signal_reason
    try:
        folder = _inst_dir() if dir is None else Path(dir)
        message = f"{SESSION_PREFIX}{int(session_id)} {SESSION_AGAIN}"
        return _send(folder, pipe, message, OPEN_SECONDS)
    except Exception as exc:
        last_signal_reason = type(exc).__name__
        return False


def _session_message(message: str) -> tuple[int, bool | str] | None:
    """"session <id>" (signed in) -> (id, True), "session <id> out" -> (id, False),
    "session <id> again" -> (id, SESSION_AGAIN); None when malformed."""
    if not isinstance(message, str) or not message.startswith(SESSION_PREFIX):
        return None
    words = message[len(SESSION_PREFIX):].split(" ")
    if not (words[0].isascii() and words[0].isdigit()) or len(words) > 2 or len(words[0]) > 18:
        return None
    if len(words) == 1:
        return int(words[0]), True
    if words[1] == SESSION_SIGNED_OUT:
        return int(words[0]), False
    if words[1] == SESSION_AGAIN:
        return int(words[0]), SESSION_AGAIN
    return None


class StateFolderError(OSError):
    """acquire_or_signal: a write in its folder failed (the mkdir, the app.lock open, the app.key write); the
    OSError is its __cause__. Any other OSError (the pipe) leaves acquire_or_signal as it is."""


@contextlib.contextmanager
def _state_folder_step():
    try:
        yield
    except OSError as exc:
        raise StateFolderError(*exc.args) from exc


def acquire_or_signal(dir, on_show, pipe=None, on_open=None, on_session=None, on_session_again=None,
                      on_quit=None, take_over=None, on_draw=None) -> str:
    """Single instance (design section 2). Take dir/app.lock and listen on `pipe` (on_show() per "show",
    on_open(path) per "open <path>", on_session(id, signed_in) per "session <id>[ out]",
    on_session_again(id) per "session <id> again", on_quit() per "quit", on_draw() per "draw hidden" while
    BACKPOST_REPLICA=1, else that message is an unknown one): "acquired". Lock held: send
    "show" to the holder: "signalled" (also when it answers UPDATING: its quit hands over to an update). A holder
    that is quitting answers "quitting"; only that answer starts the RETRY_SECONDS wait, in which the lock is retried
    and this instance starts normally ("acquired") once the holder has exited. A silent holder (no key, no pipe, no
    answer) is "busy" after SIGNAL_SECONDS. A holder that hangs on the pipe, or a lock still held after RETRY_SECONDS
    once "quitting" was seen: "busy".
    `take_over` (a StaleHolder; only run() passes one) ends a holder that still answers "quitting": at
    take_over.after once it has no engine left, at take_over.limit in any case; then the lock is retried."""
    from multiprocessing.connection import Client, Listener

    folder = Path(dir)
    with _state_folder_step():
        folder.mkdir(parents=True, exist_ok=True)
    pipe = pipe or _default_pipe()
    key_path = folder / "app.key"

    def take(handle):
        key = secrets.token_bytes(32)
        tmp = key_path.with_suffix(".key.tmp")
        with _state_folder_step():
            tmp.write_bytes(key)
            os.replace(tmp, key_path)
        listener = Listener(pipe, family="AF_PIPE", authkey=key)
        quitting = threading.Event()  # set by instance_quitting(): every request is answered `reply`
        reply = [QUITTING]  # instance_quitting() sets UPDATING when the quit hands over to an update
        _instance.update(lock=handle, listener=listener, quitting=quitting, reply=reply)

        def dispatch(handler, args):
            try:
                handler(*args)
            except Exception as exc:
                warn("app", exc, "request handler")

        def serve():
            while True:
                try:
                    conn = listener.accept()
                except Exception as exc:  # a caller with a bad key, or a broken pipe: keep serving
                    warn("app", exc, "pipe accept")
                    if listener._listener is None:  # closed
                        return
                    continue
                try:
                    message = conn.recv()
                    if quitting.is_set():
                        try:
                            conn.send(reply[0])
                        except Exception as exc:
                            warn("app", exc, "quitting reply")
                            continue
                        try:
                            conn.poll(1.0)  # let the caller read it before the pipe closes
                        except (BrokenPipeError, EOFError) as exc:
                            # The caller read QUITTING and hung up, the normal end: debug level, no warning line
                            logging.getLogger(__name__).debug("quitting reply: caller hung up (%s)",
                                                              type(exc).__name__)
                        except Exception as exc:
                            warn("app", exc, "quitting reply wait")
                        continue
                except Exception as exc:
                    warn("app", exc, "pipe read")
                    continue
                finally:
                    conn.close()
                handler, args = None, ()
                if message == "show":
                    handler = on_show
                elif message == QUIT_MESSAGE:
                    if on_quit is None:
                        _say("app: quit signal ignored (no handler)")
                        continue
                    handler = on_quit
                elif message == DRAW_MESSAGE and on_draw is not None and os.environ.get("BACKPOST_REPLICA") == "1":
                    handler = on_draw  # The replica sandbox only; the real app warns of it as of any unknown message
                elif isinstance(message, str) and message.startswith(OPEN_PREFIX) and len(message) > len(OPEN_PREFIX):
                    if on_open is not None:
                        handler, args = on_open, (message[len(OPEN_PREFIX):],)
                elif isinstance(message, str) and message.startswith(SESSION_PREFIX):
                    parsed = _session_message(message)
                    if parsed is not None:
                        if parsed[1] == SESSION_AGAIN:
                            if on_session_again is not None:
                                handler, args = on_session_again, (parsed[0],)
                        elif on_session is not None:
                            handler, args = on_session, parsed
                    else:
                        warn("app", ValueError(f"malformed pipe message: {message!r}"),
                             "pipe message", once="app-pipe-malformed")
                else:
                    warn("app", ValueError(f"malformed pipe message: {message!r}"),
                         "pipe message", once="app-pipe-malformed")
                if handler is None:
                    continue
                # A slow or hung handler (a stalled evaluate_js) never stops the next accept
                try:
                    threading.Thread(target=dispatch, args=(handler, args), name="backpost-app-request",
                                     daemon=True).start()
                except Exception as exc:
                    warn("app", exc, "request dispatch")

        threading.Thread(target=serve, name="backpost-app-instance", daemon=True).start()
        return "acquired"

    def signal(done):
        try:
            key = key_path.read_bytes()
            if len(key) == 32:
                conn = Client(pipe, family="AF_PIPE", authkey=key)
                try:
                    conn.send("show")
                    try:  # A quitting holder answers QUITTING; a running one just closes the pipe
                        reply = conn.recv() if conn.poll(SIGNAL_SECONDS) else None
                    except (BrokenPipeError, EOFError) as exc:
                        # Running holder closed the pipe after reading "show": debug level, no warning line
                        logging.getLogger(__name__).debug("signal reply: holder closed pipe (%s)",
                                                          type(exc).__name__)
                        reply = None
                    except Exception as exc:
                        warn("app", exc, "signal reply")
                        reply = None
                    if reply == QUITTING and take_over is not None:
                        take_over.grab(conn)  # the holder's pid, read while this connection is open
                finally:
                    conn.close()
                done.append(reply != QUITTING)
        except Exception:  # silent: first instance still starting up, or gone: no key or no pipe
            pass

    start = time.monotonic()
    end = start + SIGNAL_SECONDS  # Only a "quitting" answer moves it to RETRY_SECONDS, for the whole call
    try:
        while True:
            with _state_folder_step():
                handle = lock.acquire(str(folder / "app.lock"))
            if handle is not None:
                return take(handle)
            # connect + authenticate + send on a daemon thread: a hung holder cannot outlast SIGNAL_SECONDS
            done: list = []
            attempt = threading.Thread(target=signal, args=(done,), name="backpost-app-signal", daemon=True)
            attempt.start()
            attempt.join(2 * SIGNAL_SECONDS)
            if done and done[0]:
                return "signalled"
            if done:  # the holder answered QUITTING: wait for it to exit
                end = start + RETRY_SECONDS
            if attempt.is_alive():
                return "busy"
            now = time.monotonic()
            if done and take_over is not None and take_over.ready():  # this attempt's answer was a bare QUITTING
                if now >= start + take_over.limit or (now >= start + take_over.after and not take_over.engine_alive()):
                    if take_over.end():
                        _say(f"app: ended a {brand.NAME} that was stuck quitting (pid {take_over.pid})")
                        end = time.monotonic() + SIGNAL_SECONDS  # its lock goes with it: time to take it
                        continue
                    _say(f"app: a {brand.NAME} stuck quitting did not end (pid {take_over.pid})")
                    return "busy"
                if now < start + take_over.limit:  # its engine still stops: a legal quit takes up to QUIT_OUTER_SECONDS
                    time.sleep(0.25)
                    continue
            if now >= end:
                return "busy"
            time.sleep(0.25)
    finally:
        if take_over is not None:
            take_over.release()


def instance_quitting(reply: str = QUITTING) -> None:
    """Quit has begun; the single-instance listener answers every request `reply`: "quitting", so a
    relaunch waits for this process to exit instead of signalling a window that never shows; UPDATING when the
    quit hands over to an update, so a relaunch exits and never takes this process over. UPDATING stays once set:
    run()'s end after an update's quit calls this again with the default."""
    replies = _instance.get("reply")
    if replies is not None and replies[0] != UPDATING:
        replies[0] = reply
    event = _instance.get("quitting")
    if event is not None:
        event.set()


class StaleHolder:
    """The product's own close by pid, for acquire_or_signal only. grab(conn) reads the pid of the pipe's
    server (GetNamedPipeServerProcessId) while the authenticated connection is open and keeps one handle to that
    process, only when it runs this process's own executable. end() terminates it through that same handle and waits
    `end_wait` s for it to be gone. engine_alive(): the holder still has a live engine child (`engine_alive(pid)`
    injectable; default: a child process named as the engine executable)."""

    def __init__(self, after: float = RETRY_SECONDS, limit: float = TAKEOVER_SECONDS,
                 end_wait: float = TAKEOVER_END_SECONDS, engine_alive=None):
        self.after, self.limit, self.end_wait = after, limit, end_wait
        self._engine_alive = engine_alive or _engine_child_alive
        self.pid: int | None = None
        self._handle = None
        self._refused = False  # the holder runs another executable: never asked again
        self._released = False  # acquire_or_signal ended: a late grab (a signal thread past its join) keeps no handle
        self._lock = threading.Lock()

    def grab(self, conn) -> None:
        with self._lock:
            if self._handle is not None or self._refused or self._released:
                return
            try:
                pid = _pipe_server_pid(conn.fileno())
                handle = _open_own_image(pid)
            except Exception as exc:  # an elevated holder (access denied) or any other failure: no takeover
                warn("app", exc, "stale holder pid", once="app-stale-holder-pid")
                return
            if handle is None:
                self._refused = True
            else:
                self.pid, self._handle = pid, handle

    def ready(self) -> bool:
        with self._lock:
            return self._handle is not None

    def engine_alive(self) -> bool:
        try:
            return bool(self._engine_alive(self.pid))
        except Exception as exc:  # not known: a legal quit may still run, so wait for the limit
            warn("app", exc, "stale holder engine check")
            return True

    def end(self) -> bool:
        with self._lock:
            handle = self._handle
        if handle is None:
            return False
        try:
            ended = _terminate_and_wait(handle, self.end_wait)
        except OSError as exc:
            warn("app", exc, "stale holder end")
            return False
        if ended:  # one end per grab: a later holder (a third start) needs its own grab
            with self._lock:
                self._handle = None
            _close_handle(handle)
        return ended

    def release(self) -> None:
        with self._lock:
            handle, self._handle, self._released = self._handle, None, True
        if handle is not None:
            _close_handle(handle)


_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    k.GetNamedPipeServerProcessId.restype = wintypes.BOOL
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetCurrentProcess.argtypes = []
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateProcess.restype = wintypes.BOOL
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    return k


def _win_error(what: str) -> OSError:
    import ctypes
    code = ctypes.get_last_error()
    return OSError(code, f"{what}: {ctypes.FormatError(code).strip()}")


def _pipe_server_pid(pipe_handle: int) -> int:
    """The pid of the process that serves the named pipe this client handle is connected to."""
    import ctypes
    from ctypes import wintypes
    pid = wintypes.ULONG(0)
    if not _kernel32().GetNamedPipeServerProcessId(wintypes.HANDLE(pipe_handle), ctypes.byref(pid)):
        raise _win_error("GetNamedPipeServerProcessId")
    return int(pid.value)


def _image_path(k, handle) -> str:
    import ctypes
    from ctypes import wintypes
    size = wintypes.DWORD(32768)
    buf = ctypes.create_unicode_buffer(size.value)
    if not k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
        raise _win_error("QueryFullProcessImageNameW")
    return os.path.normcase(buf.value)


def _open_own_image(pid: int):
    """A handle (terminate, wait, query) to `pid` when it runs this process's own executable, else None."""
    if pid <= 0 or pid == os.getpid():
        return None
    k = _kernel32()
    handle = k.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        raise _win_error("OpenProcess")
    try:
        same = _image_path(k, handle) == _image_path(k, k.GetCurrentProcess())
    except OSError:
        k.CloseHandle(handle)
        raise
    if same:
        return handle
    k.CloseHandle(handle)
    _say(f"app: the pipe holder (pid {pid}) is not this {brand.NAME}; left alone")
    return None


def _terminate_and_wait(handle, seconds: float) -> bool:
    k = _kernel32()
    if not k.TerminateProcess(handle, 1):
        error = _win_error("TerminateProcess")
        if k.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0:  # it exited by itself in the meantime
            return True
        raise error
    return k.WaitForSingleObject(handle, int(max(0.0, seconds) * 1000)) == _WAIT_OBJECT_0


def _close_handle(handle) -> None:
    if not _kernel32().CloseHandle(handle):
        warn("app", _win_error("CloseHandle"), "stale holder handle")


def _engine_child_alive(pid) -> bool:
    """`pid` has a live child process named as the engine executable (frozen.engine_command()'s program)."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    engine = os.path.basename(frozen.engine_command()[0]).lower()
    k = _kernel32()
    k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k.Process32FirstW.restype = k.Process32NextW.restype = wintypes.BOOL
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise _win_error("CreateToolhelp32Snapshot")
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        more = k.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            if entry.th32ParentProcessID == pid and entry.szExeFile.lower() == engine:
                return True
            more = k.Process32NextW(snap, ctypes.byref(entry))
        return False
    finally:
        k.CloseHandle(snap)


def _mtime(path):
    """st_mtime_ns of path, or None when it is missing."""
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:  # silent: a missing file reads as no mtime
        return None


def _size(path):
    """st_size of path, or None when it is missing."""
    try:
        return Path(path).stat().st_size
    except OSError:  # silent: a missing file reads as no size
        return None


def _data_dir(root=None) -> Path:
    from backpost import config
    root = frozen.data_root(REPO) if root is None else Path(root)
    try:
        return Path(config.load(root / "config.yaml").data_dir or _default_data_dir())
    except Exception:  # silent: the engine reports a config error itself (exit 2)
        return Path(_default_data_dir())


def _logs_dir(root) -> Path:
    """The engine log folder for data root `root`: <data_dir>\\logs; under playback <root>\\logs."""
    from backpost import playback
    return Path(root) / "logs" if playback.active() else _data_dir(root) / "logs"


def _drive_of(path) -> str:
    """"D:" (or the UNC share) of `path`; the current drive for a path without one."""
    return Path(path).drive or Path.cwd().drive


def _check_env() -> dict:
    """The paths for the setup checks; Documents via paths.documents_dir() (sandboxed under BACKPOST_REPLICA=1)."""
    from backpost import paths
    try:
        documents = paths.documents_dir()
    except OSError as exc:
        warn("app", exc, "documents folder")
        documents = Path.home() / "Documents"
    return {"documents": documents, "manifests_dir": EPIC_MANIFESTS, "installs_file": EPIC_INSTALLS,
            "default_roots": RL_DEFAULT_ROOTS}


def _open_path(path: str) -> None:
    """Explorer shows the folder (Api.open_folder); tests put their own call here."""
    # Explorer with the folder as its argument, not os.startfile
    import subprocess
    subprocess.Popen(["explorer.exe", path])  # noqa: S603, S607 - a folder path the app resolved itself


def _assoc_program(suffix: str) -> str:
    """The program Windows has for `suffix` files (AssocQueryStringW, ASSOCSTR_EXECUTABLE), "" when it answers none.
    Raises OSError or AttributeError where shlwapi is missing."""
    import ctypes
    from ctypes import wintypes
    shlwapi = ctypes.WinDLL("shlwapi")
    shlwapi.AssocQueryStringW.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    shlwapi.AssocQueryStringW.restype = ctypes.c_long
    size = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(size.value)
    if shlwapi.AssocQueryStringW(0, 2, suffix, None, buf, ctypes.byref(size)) != 0:
        return ""
    return buf.value.strip()


def _has_program(suffix: str, look_up=None) -> bool:
    """Windows has a program for `suffix` files (`look_up`, default _assoc_program; tests give a stand-in). With
    none it answers OpenWith.exe, its "how do you want to open" picker: False, as for no answer and on an error."""
    try:
        program = (look_up or _assoc_program)(suffix)
    except (OSError, AttributeError) as exc:
        warn("app", exc, "file type look-up", once="app-assoc")
        return False
    return bool(program) and Path(program).name.lower() != "openwith.exe"


def _open_text(path: str) -> None:
    """A text file (config.yaml, the third-party notices) in the player's editor: Explorer opens it with the
    program Windows has for its type; with none, Notepad, so no "how do you want to open" picker shows. Tests put
    their own call here."""
    import subprocess
    subprocess.Popen(["explorer.exe" if _has_program(Path(path).suffix) else "notepad.exe", path])  # noqa: S603, S607


def _notices_path() -> Path:
    """THIRD_PARTY_NOTICES.md as the release ships it (packaging/backpost.spec puts it at the bundle root,
    sys._MEIPASS), else the checkout's."""
    bundle = getattr(sys, "_MEIPASS", None) if frozen.is_frozen() else None
    return Path(bundle) / "THIRD_PARTY_NOTICES.md" if bundle else REPO / "THIRD_PARTY_NOTICES.md"


def _version_text() -> str | None:
    """The release version for Settings' version line: the version part of live.coach_version()
    (tools/build_release.py writes build_info.json {version, sha}: "0.1.3645+abc1234" gives "0.1.3645"); a dev run
    gives the git short sha; None when nothing can be read."""
    from backpost import live
    try:
        full = str(live.coach_version() or "").strip()
    except Exception as exc:
        warn("app", exc, "version read", once="app-version")
        return None
    text = full.split("+", 1)[0].strip()
    return text if text and text != "unknown" else None


def _say(text: str) -> None:
    logutil.emit(text)


def _log_exc(where: str, exc: BaseException) -> None:
    """The exception class and text go to the log only, never to the player.
    One warning format everywhere (logutil.warn; it never raises)."""
    warn("app", exc, where)


def _app_log(sup, text: str) -> None:
    """One line in the app log (the supervisor's), else on stdout (a test's stand-in supervisor has no log)."""
    log = getattr(sup, "_log", None)
    (log if callable(log) else _say)(text)


def match_open(con, now: float, quiet: float = LIVE_QUIET_S) -> bool:
    """A match is being played: the newest live_events row (the engine appends, so the highest rowid) is under
    `quiet` seconds old (the engine stores an UpdateState every 5 s of a match) and its match has neither an end event
    (live.END_EVENTS) nor a matches row (the ledger row of an ended or lost match). Reads only."""
    from backpost.live import END_EVENTS, normalize_guid
    row = con.execute("SELECT match_guid, received_at FROM live_events ORDER BY rowid DESC LIMIT 1").fetchone()
    if row is None or not row[0] or isinstance(row[1], bool) or not isinstance(row[1], (int, float)):
        return False
    if now - float(row[1]) > quiet:
        return False
    marks = ",".join("?" * len(END_EVENTS))
    if con.execute(f"SELECT 1 FROM live_events WHERE match_guid = ? AND event IN ({marks}) LIMIT 1",
                   (row[0], *END_EVENTS)).fetchone() is not None:
        return False
    return con.execute("SELECT 1 FROM matches WHERE REPLACE(UPPER(match_guid), '-', '') = ? LIMIT 1",
                       (normalize_guid(row[0]),)).fetchone() is None


CLIPBOARD_MAX_CHARS = 8192  # more text than this is never a sign-in code (and is not read)


def _clipboard_text() -> str:
    """The Windows clipboard's Unicode text, or "" (none, too long, or busy). Read only by
    Api.replays_clipboard_code; its text is never logged or kept."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    cf_unicodetext = 13
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(cf_unicodetext)
        if not handle or kernel32.GlobalSize(handle) > CLIPBOARD_MAX_CHARS * 2:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


DOWNLOAD_FAILED_TEXT = brand.DOWNLOAD_FAILED  # Download now's failure, one verb (brand.DOWNLOAD_*)
# Download now with no replay folder and no Rocket League folder to make it in; no path (the log has it)
REPLAY_FOLDER_NOT_FOUND_TEXT = "Replay folder not found"


# A backup folder whose drive or parent folder is not there is refused at save: the backup would skip with
# only a log line (backup.run: "skipped, <parent> does not exist") and the player would never know
BACKUP_DIR_MISSING = "That folder's drive or parent folder was not found. Pick a folder that exists."
BACKUP_ONEDRIVE_MISSING = "OneDrive is not on this PC. Enter an existing backup folder first."


def _backup_parent_ok(config_path, folder: str) -> bool:
    """The backup folder can be made: its parent folder exists (a relative folder is read against the data
    folder, as backup._abs_target reads it)."""
    target = Path(str(folder).strip())
    if not target.is_absolute():
        target = Path(config_path).resolve().parent / target
    return target.parent.is_dir()


def _downloaded(n: int) -> str:
    """Download now's count line, "Downloaded 3 new replays" (brand.DOWNLOAD_DONE)."""
    return brand.DOWNLOAD_DONE.format(n=n, replays="replay" if n == 1 else "replays")


def _fetch_text(fetcher, lines, fetched: str) -> str:
    """Fetch now's outcome as player text, never a log line (no guid, no
    account id, no PsyNet). The Rocket League updated message stays as it is (it is already player text)."""
    from backpost import replay_fetch
    error = getattr(fetcher, "last_error", None)
    if getattr(fetcher, "_game_updated", False) and error:
        return str(error)
    if error == "rocket league running":
        return "Close Rocket League first. Signing in kicks you from the game."
    if error == "signed out":
        return "Turn on replay download in Settings first."
    if error == "busy":
        return brand.DOWNLOAD_BUSY
    if error:
        return DOWNLOAD_FAILED_TEXT
    waiting = replay_fetch.NOT_PUBLISHED_LINE.split("{}")[0]
    for line in lines:
        text = str(line)
        if text.startswith(waiting):
            count = text[len(waiting):].split(" ", 1)[0]
            if count.isdigit() and int(count) > 0:
                n = int(count)
                note = f"Epic hasn't posted {n} replay{'s' if n != 1 else ''} yet. {brand.NAME} tries again soon."
                return note if fetched == _downloaded(0) else f"{fetched}. {note}"
    other = replay_fetch.OTHER_ACCOUNT_LINE.split("{}")[0]
    if any(str(line).startswith(other) and "sign in with that account" in str(line) for line in lines):
        return f"{fetched}. One match was on another Epic account. Sign in with that one to get it."
    return fetched


# ---------------------------------------------------------------- Session page data
SESSION_CARD_METRICS = 3
RANK_AFTER_S = 2 * 3600  # the close fetch's rank read lands after Rocket League closed: count it for the run
RANK_PROVED_S = 7 * 86400  # A `before` read older than this before the run start proves nothing



def _session_groups(con) -> list[tuple]:
    """The Session page's sessions, oldest first: (id, started_at, ended_at, state, member ids).
    Reads focus.session_windows so Session, Matches and the match page share one session rule."""
    from backpost import focus
    return [(s["id"], s["started_at"], s["ended_at"], s["state"], list(s["member_ids"]))
            for s in focus.session_windows(con)]


def _session_rows(con) -> list[tuple]:
    """The sessions as (id, started_at, ended_at, state), oldest first (one per Rocket League run, _session_groups)."""
    return [g[:4] for g in _session_groups(con)]


def _duration(start, end) -> str | None:
    if start is None or end is None:
        return None
    minutes = max(0, int(round((end - start).total_seconds() / 60)))
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def _session_duration(games, live, start, end) -> str | None:
    """The Session duration (page and list) over the same bounds as its span (matches.session_bounds: first
    game start to last match end); the run's own start and end only when it holds no match."""
    from backpost import matches
    first, last = matches.session_bounds(games, live)
    return _duration(first, last) if first is not None else _duration(start, end)


def _session_date(start) -> str | None:
    """'Wed 25 Nov, 10:52' or 'Wed, Nov 25, 10:52 AM' (the short day of matches._day, the year only when it is
    not this year; the Windows form, timeutil.day_clock_text). The day alone is the answer's own field "day"
    (_session_day): no page cuts it out of this text."""
    from backpost import debrief, timeutil
    return timeutil.day_clock_text(start, debrief._now()) if start is not None else None


def _session_day(start) -> str | None:
    """The day of _session_date alone: 'Wed 25 Nov' or 'Wed, Nov 25' (the Session header)."""
    from backpost import matches
    return matches._day(start) if start is not None else None


def _counted_live(live_only, cfg) -> list[dict]:
    """The live-only matches that count in a run (playlist in cfg.playlists, else the defaults);
    the others are listed with their note only. A ranked forfeit counts."""
    from backpost import matches
    tracked = matches.tracked_playlists(cfg)
    return [m for m in live_only if m["playlist_id"] in tracked]


def _result_counts(games, live_only, abandoned=frozenset()) -> tuple[int, int]:
    """(wins, losses) of a run: its games (an abandoned one in neither) and its counted live-only
    matches."""
    from backpost import matches
    return matches.wins_losses([matches._result(g, abandoned) for g in games] +
                               ["Win" if m["won"] else "Loss" for m in live_only])


def session_list(con, cfg=None) -> dict:
    """The Rocket League runs newest first: {ok, sessions: [{id, state, started_at, ended_at, date, duration,
    matches, wins, losses}]}."""
    from backpost import focus, matches
    windows = focus.session_windows(con)
    if not windows:
        return {"ok": True, "sessions": []}
    abandoned = matches.abandoned_ids(con)
    games_by_sid: dict[int, list[dict]] = {}
    timed_games = []
    for gid, played_at, duration_s, won in con.execute(
            "SELECT id, played_at, duration_s, won FROM games ORDER BY played_at, id").fetchall():
        when = focus.try_local(played_at)
        if when is not None:
            timed_games.append((when, {"id": gid, "played_at": played_at, "duration_s": duration_s, "won": won}))
    timed_games.sort(key=lambda item: (item[0], item[1]["id"]))
    for when, game in timed_games:
        run = focus.run_holding(windows, when)
        if run is not None:
            games_by_sid.setdefault(run["id"], []).append(game)
    raw_live = focus._select_live(
        con, "match_guid, ended_at, playlist, own_score, opp_score, won, outcome, mode",
        "FROM matches WHERE game_id IS NULL AND outcome != 'abandoned' ORDER BY ended_at, id")
    raw_live.sort(key=lambda r: timeutil.instant_key(r[1]))
    live_by_sid: dict[int, list[dict]] = {}
    for guid, ended, playlist, own, opp, won, outcome, mode, began in raw_live:
        when = focus.stored_local(ended)
        if when is None:
            continue
        run = focus.run_holding(windows, when)
        if run is not None:
            end = None if run["end"] is None else run["end"] - focus.RUN_END_PAD
            if end is None or when <= end:
                live_by_sid.setdefault(run["id"], []).append(
                    {"match_guid": guid, "ended_at": when, "started_at": focus._live_started_local(began, when),
                     "playlist_id": playlist, "own_score": own, "opp_score": opp, "won": won, "mode": mode})
    out = []
    for w in reversed(windows):
        sid, started_at, ended_at, state = w["id"], w["started_at"], w["ended_at"], w["state"]
        start = w["start"]
        end = None if w["end"] is None else w["end"] - focus.RUN_END_PAD
        games = games_by_sid.get(sid, [])
        every_live = live_by_sid.get(sid, [])
        live_only = _counted_live(every_live, cfg)
        wins, losses = _result_counts(games, live_only, abandoned)
        out.append({"id": sid, "state": state, "started_at": focus.shown(started_at), "ended_at": focus.shown(ended_at),
                    "date": _session_date(start), "duration": _session_duration(games, every_live, start, end),
                    "matches": len(games) + len(live_only), "wins": wins, "losses": losses})
    return {"ok": True, "sessions": out}


class _RankHistory:
    """Per-call parsed, instant-ordered rank history and match end times (no module cache)."""

    def __init__(self, con):
        self._con = con
        self._mmr: dict[int, tuple[list, list]] = {}
        self._matches_loaded = False
        self._matches_by_playlist: dict[int | None, list] = {}
        self._extra_matches: dict[int, list] = {}
        self._seasons_loaded = False
        self._season_starts: list[dict] = []

    def season_cutoff(self, at_time, *, through=None):
        """The newest ranked season start at or before `at_time` (aware UTC), or None when none exists
        or the season read failed. Reads season_reset.season_starts at most once per _RankHistory."""
        if at_time is None:
            return None
        from datetime import timezone
        at_utc = at_time.astimezone(timezone.utc)
        if not self._seasons_loaded:
            self._seasons_loaded = True
            from backpost import season_reset
            try:
                # The first playlist can finish before another playlist's close read. Cache the whole
                # window once, then restrict each lookup to its own reading time.
                self._season_starts = season_reset.season_starts(self._con, now=through or at_utc)
            except Exception as exc:
                warn("app", exc, "session rank card season starts", once="session-rank-season-read")
                self._season_starts = []
        cutoff = None
        for entry in self._season_starts:
            start = entry.get("start")
            if start is not None and start <= at_utc and (cutoff is None or start > cutoff):
                cutoff = start
        return cutoff

    def session_afters(self, start, end, until, *, since=None) -> list[tuple[int, int]]:
        """(playlist_id, after) for each ranked playlist with a reading in [max(start, since), stop]."""
        from bisect import bisect_right
        from datetime import timedelta
        from backpost import matches
        if start is None or end is None:
            return []
        stop = end + timedelta(seconds=RANK_AFTER_S)
        if until is not None:
            stop = min(stop, until)
        if stop < start:
            return []
        floor = max(start, since) if since is not None else start
        if stop < floor:
            return []
        out = []
        for playlist in matches.MMR_PLAYLISTS:
            times, entries = self.mmr(playlist)
            hi = bisect_right(times, stop)
            if hi > 0 and times[hi - 1] >= floor:
                out.append((playlist, entries[hi - 1][1]))
        return out

    def mmr(self, playlist: int) -> tuple[list, list]:
        cached = self._mmr.get(playlist)
        if cached is not None:
            return cached
        from backpost import focus
        parsed = []
        for value, entered, source in self._con.execute(
                "SELECT value, entered_at, source FROM mmr WHERE playlist = ? ORDER BY entered_at, id",
                (playlist,)).fetchall():
            when = focus.stored_local(entered)
            if when is not None:
                parsed.append((when, int(value), source))
        parsed.sort(key=lambda item: item[0])  # Stable sort preserves SQL (entered_at, id) on equal instants
        times = [item[0] for item in parsed]
        self._mmr[playlist] = (times, parsed)
        return times, parsed

    def has_match_between(self, playlist: int, after, before) -> bool:
        from bisect import bisect_right
        from backpost import focus, matches
        if playlist not in matches.MMR_PLAYLISTS:
            times = self._extra_matches.get(playlist)
            if times is None:
                times = []
                for (ended,) in self._con.execute(
                        "SELECT ended_at FROM matches WHERE playlist = ? OR playlist IS NULL",
                        (playlist,)).fetchall():
                    played = focus.stored_local(ended)
                    if played is not None:
                        times.append(played)
                times.sort()
                self._extra_matches[playlist] = times
            idx = bisect_right(times, after)
            return idx < len(times) and times[idx] < before
        if not self._matches_loaded:
            playlists = tuple(matches.MMR_PLAYLISTS)
            marks = ", ".join("?" * len(playlists))
            buckets: dict[int | None, list] = {}
            for pl, ended in self._con.execute(
                    f"SELECT playlist, ended_at FROM matches WHERE playlist IN ({marks}) OR playlist IS NULL",
                    playlists).fetchall():
                played = focus.stored_local(ended)
                if played is not None:
                    buckets.setdefault(pl, []).append(played)
            for lst in buckets.values():
                lst.sort()
            self._matches_by_playlist = buckets
            self._matches_loaded = True
        for key in (playlist, None):
            times = self._matches_by_playlist.get(key)
            if times:
                idx = bisect_right(times, after)
                if idx < len(times) and times[idx] < before:
                    return True
        return False


def _proved_before(con, playlist, start, *, since=None, _history: _RankHistory | None = None) -> int | None:
    """The newest snapshot at or before the run start, in the same season as the after reading.
    Only a close-fetch read within RANK_PROVED_S counts, with no intervening match of that playlist
    (or without a playlist). Otherwise None."""
    from bisect import bisect_right
    from datetime import timedelta
    times, entries = (_history if _history is not None else _RankHistory(con)).mmr(playlist)
    idx = bisect_right(times, start)
    if idx == 0:
        return None
    when, value, source = entries[idx - 1]
    if since is not None and when < since:
        return None
    if source != "psynet" or start - when > timedelta(seconds=RANK_PROVED_S):
        return None
    if _history is not None:
        return None if _history.has_match_between(playlist, when, start) else value
    from backpost import focus
    for (ended,) in con.execute("SELECT ended_at FROM matches WHERE playlist = ? OR playlist IS NULL",
                                (playlist,)).fetchall():
        played = focus.stored_local(ended)
        if played is not None and when < played < start:
            return None
    return value


def _session_mmr(con, start, end, until, *, _history: _RankHistory | None = None,
                 _need_before: bool = True) -> list[dict]:
    """MMR per ranked playlist: `after` = the last snapshot stored during the run (or by its close fetch's rank read);
    `before` = _proved_before, so `change` is proved; unproved: before and change None. No
    `after`: no entry."""
    from bisect import bisect_right
    from datetime import timedelta
    from backpost import matches
    if start is None or end is None:
        return []
    stop = end + timedelta(seconds=RANK_AFTER_S)
    if until is not None:
        stop = min(stop, until)
    if stop < start:
        return []
    history = _history if _history is not None else _RankHistory(con)
    out = []
    for playlist, mode in matches.MMR_PLAYLISTS.items():
        times, entries = history.mmr(playlist)
        hi = bisect_right(times, stop)
        if hi > 0 and times[hi - 1] >= start:
            after_at, after, _ = entries[hi - 1]
            before = None
            if _need_before:
                cutoff = history.season_cutoff(after_at, through=stop)
                before = _proved_before(con, playlist, start, since=cutoff, _history=history)
            out.append({"playlist_id": playlist, "mode": mode, "before": before, "after": after,
                        "change": None if before is None else after - before})
    return out


SPARK_RUNS = 5  # The rank card sparkline spans the last <= 5 runs (this one last)
BAND_STRIP = 5  # metrics on the "Session vs <band>" strip


def _rank_cards(con, rows, at, mmr, cards, *, _history: _RankHistory | None = None) -> list[dict]:
    """Rank cards: _session_mmr entries plus band (the owner's own band), wl (W/L per match of that playlist,
    oldest first) and sparkline (MMR after of the last <= SPARK_RUNS runs by started_at at or after the newest
    season start <= the card's time, this one last; [] when fewer than 2 points)."""
    if not mmr:
        return []
    from backpost import focus, matches, rank_benchmarks
    history = _history if _history is not None else _RankHistory(con)
    starts = [focus.stored_local(r[1]) for r in rows]

    def started(i):  # Legacy local and new UTC stamps order by instant, not by text
        when = starts[i]
        return (when.timestamp() if when is not None else float("-inf"), rows[i][0])
    by_start = sorted(range(len(rows)), key=started)
    pos = by_start.index(at)
    window = by_start[max(0, pos - SPARK_RUNS + 1):pos + 1]
    card_end = focus.stored_local(rows[at][2])
    cutoff = history.season_cutoff(card_end if card_end is not None else starts[at])
    afters: dict[int, list[int]] = {}
    for i in window:
        until = starts[i + 1] if i + 1 < len(rows) else None
        for playlist_id, after in history.session_afters(
                starts[i], focus.stored_local(rows[i][2]), until, since=cutoff):
            afters.setdefault(playlist_id, []).append(after)
    out = []
    for m in mmr:
        playlist = m["playlist_id"]
        rank = rank_benchmarks.current_rank(con, playlist)  # The reading the band came from
        tier_band = rank_benchmarks.band_of_tier(rank[1]) if rank is not None else None
        tier = rank[1] if tier_band is not None else None
        band = ("champion" if rank is None else
                tier_band or rank_benchmarks.default_band(playlist, rank[0], rank_benchmarks.thresholds()))
        spark = afters.get(playlist, [])
        out.append(dict(m, band=band, band_label=rank_benchmarks.LABELS.get(band, band),
                        tier=tier, division=rank[2] if rank is not None and tier is not None else None,
                        rank_label=rank_benchmarks.TIER_NAMES.get(tier) or rank_benchmarks.LABELS.get(band, band),
                        reference_label=rank_benchmarks.LABELS[rank_benchmarks.reference_band(band)],
                        playlist=matches.playlist_label(playlist, m["mode"]),  # "Ranked 2v2", the chip's title
                        wl=["W" if c["result"] == "Win" else "L" for c in cards if c.get("playlist_id") == playlist
                            and c["result"] in ("Win", "Loss") and c.get("counted", True)],
                        sparkline=spark if len(spark) >= 2 else []))
    return out


def _session_gaps(con, games, benches, own_ref=None) -> dict[str, list[dict]]:
    """Per metric, each analysed match's gap to the owner's own band median (benchmarks.own_reference):
    raw = signed percent difference as report._deltas, judged = raw with the favourable direction positive.
    Neutral metrics (no favourable direction) and metrics without a band median are left out. `own_ref`: the page's
    per-playlist reference reader (matches._own_refs), so the band is read once per playlist for the page."""
    from backpost import matches, report
    own_ref = own_ref or matches._own_refs(con)
    out: dict[str, list[dict]] = {}
    for game in games:
        pl = game["playlist_id"]
        ref = own_ref(pl)
        if ref is None:
            continue
        rated, _unrated = report._deltas(game, benches)
        for r in rated:
            median = ref["values"].get(r["metric"])
            bench = report._bench(benches, r["metric"], pl)
            if r["neutral"] or median in (None, 0) or not bench:
                continue
            raw = (r["value"] - float(median)) / abs(float(median)) * 100
            out.setdefault(r["metric"], []).append({"raw": raw, "judged": raw if bench[1] else -raw,
                                                    "value": r["value"], "median": float(median)})
    return out


def _home_stats(cards: list[dict]) -> list[dict]:
    """Home shows a percentage reference as a whole percent ('vs Champion 70%'), next to the
    whole-percent gap; the report rows and the overlay keep their 1 dp."""
    import re
    from decimal import Decimal, ROUND_HALF_UP
    out = []
    for c in cards:
        m = re.fullmatch(r"(-?\d+(?:\.\d+)?)%", str(c.get("ref") or ""))
        if m:
            c = {**c, "ref": format(Decimal(m[1]).quantize(Decimal(1), rounding=ROUND_HALF_UP), "f") + "%"}
        out.append(c)
    return out

def _best(gaps) -> dict | None:
    """"Best this session": the largest favourable session-average gap among metrics present in >= 2 matches;
    k = matches whose gap on it is favourable (beyond report.PAR_BAND). None when no metric qualifies."""
    from backpost import report
    par = report.PAR_BAND * 100
    best = None
    for metric, rows in gaps.items():
        if len(rows) < 2:
            continue
        judged = sum(r["judged"] for r in rows) / len(rows)
        # Never pick a stat beaten in fewer than half the matches (k * 2 < n)
        if sum(1 for r in rows if r["judged"] >= par) * 2 < len(rows):
            continue
        if judged < par or (best is not None and judged <= best[0]):
            continue
        best = (judged, metric, rows)
    if best is None:
        return None
    _judged, metric, rows = best
    n = len(rows)
    return {"metric": metric, "label": report.LABELS.get(metric, metric),
            "gap": round(sum(r["raw"] for r in rows) / n, 1),
            "value": report.fmt(metric, sum(r["value"] for r in rows) / n),
            "median": report.fmt(metric, sum(r["median"] for r in rows) / n, True),
            "k": sum(1 for r in rows if r["judged"] >= par), "n": n}


def _band_strip(gaps) -> list[dict]:
    """"Session vs <band>": per metric (the BAND_STRIP furthest from the median), the band median and the
    session average; better True/False beyond report.PAR_BAND, None on par. No IQR: only medians are stored."""
    from backpost import report
    par = report.PAR_BAND * 100
    out = []
    for metric, rows in gaps.items():
        n = len(rows)
        raw, judged = sum(r["raw"] for r in rows) / n, sum(r["judged"] for r in rows) / n
        value, median = sum(r["value"] for r in rows) / n, sum(r["median"] for r in rows) / n
        out.append({"metric": metric, "label": report.LABELS.get(metric, metric),
                    "median": report.fmt(metric, median, True), "session_avg": report.fmt(metric, value),
                    "gap": round(raw, 1),  # The gap of the two values as shown
                    "gap_text": report.shown_gap(metric, report.fmt(metric, value), report.fmt(metric, median, True)),
                    "better": None if abs(judged) < par else judged > 0, "_rank": -abs(judged)})
    out.sort(key=lambda r: r["_rank"])
    for r in out:
        del r["_rank"]
    return out[:BAND_STRIP]


def _card_metrics(con, game, benches, own_ref=None) -> list[dict]:
    """The SESSION_CARD_METRICS stats furthest from the band, as the Matches view rates them (report._deltas).
    `own_ref`: the page's per-playlist reference reader (matches._own_refs); without it the band is read here."""
    from backpost import benchmarks, report
    from backpost.debrief_ui import COUNT_METRICS, GC_REF_LABEL, count_gap
    rated, _unrated = report._deltas(game, benches)
    pl = game["playlist_id"]
    band = own_ref(pl) if own_ref is not None else benchmarks.own_reference(con, pl)
    if band is not None:  # Judged against the own band, as the Matches bench
        return _band_card_metrics(game, benches, report._band_rated(rated, band), band)
    # Rate stats first (the Session chip reads the first non-count row), counts after, each by the gap size
    order = sorted(rated, key=lambda r: (r["metric"] in report._NEUTRAL_METRICS, r["metric"] in COUNT_METRICS,
                                         -abs(r["raw"])))
    out = []
    for r in order[:SESSION_CARD_METRICS]:
        m = r["metric"]
        value, gc_avg = report.fmt(m, r["value"]), report.fmt(m, r["bench"], True)
        out.append({"metric": m, "label": report.LABELS.get(m, m), "value": value, "ref": gc_avg,
                    "ref_label": GC_REF_LABEL,
                    "gap": count_gap(m, r["bench"], value, gc_avg) or report.shown_gap(m, value, gc_avg),
                    "count": m in COUNT_METRICS, "better": r["delta"] >= 0})
    return out


def _band_card_metrics(game, benches, rated, band) -> list[dict]:
    """The Session card rows against the own band's medians: ref '<band> median', the gap in the
    metric's unit (report.shown_gap, as the Home cards and the Matches band rows), better judged on the band."""
    from backpost import report
    from backpost.debrief_ui import COUNT_METRICS

    def judged(r):  # positive = better than the band median (neutral stats: the plain gap)
        b = report._bench(benches, r["metric"], game["playlist_id"])
        return r["raw"] if r["neutral"] or not b or b[1] else -r["raw"]

    order = sorted(rated, key=lambda r: (r["neutral"], r["metric"] in COUNT_METRICS, -abs(r["raw"])))
    out = []
    for r in order[:SESSION_CARD_METRICS]:
        m = r["metric"]
        value, ref = report.fmt(m, r["value"]), report.fmt(m, r["bench"], True)
        out.append({"metric": m, "label": report.LABELS.get(m, m), "value": value,
                    "ref": ref, "ref_label": f"{band['label']} median",
                    "gap": report.shown_gap(m, value, ref), "count": m in COUNT_METRICS,
                    "better": judged(r) >= 0})
    return out


_HEADER_CACHE_MAX = 512
_header_cache: dict = {}  # (normcase abs path, mtime_ns, size) -> local header time, or None when unreadable
_header_cache_lock = threading.Lock()


def _header_local_time(path):
    """A replay's header date as local time, or None when unreadable; read at most once per file version."""
    from backpost import replay
    from backpost.timeutil import try_local
    try:
        st = os.stat(path)
        key = (os.path.normcase(os.path.abspath(path)), st.st_mtime_ns, st.st_size)
    except OSError:  # silent: a missing replay file has no cache key
        key = None
    if key is not None:
        with _header_cache_lock:
            if key in _header_cache:
                return _header_cache[key]
    try:
        when = try_local(replay.load_info(path).date)
    except Exception as exc:
        warn("app", exc, "replay header")
        when = None
    if key is not None:
        with _header_cache_lock:
            _header_cache[key] = when
            while len(_header_cache) > _HEADER_CACHE_MAX:
                del _header_cache[next(iter(_header_cache))]
    return when


def _session_pending(con, paths: list[str], start, end) -> list[str]:
    """The close-fetched replays still to analyse that belong to the run: their match is one of the run's live
    matches (file name = match GUID) or their header date is inside [start, end]. Older replays fetched in the same
    close are left out; a replay whose time cannot be read counts."""
    from backpost import focus
    if start is None:
        return list(paths)

    def inside(when) -> bool:
        return when is not None and start <= when and (end is None or when <= end)

    live = {}
    for guid, ended in con.execute("SELECT match_guid, ended_at FROM matches").fetchall():
        if guid:
            live[str(guid).lower()] = ended
    out = []
    for path in paths:
        stem = Path(path).stem.lower()
        if stem in live:
            if inside(focus.stored_local(live[stem])):
                out.append(path)
            continue
        when = _header_local_time(path)
        if when is None or inside(when):
            out.append(path)
    return out


def _live_card(reports_dir, match_guid, band=None) -> dict:
    """A live-only card's live rows and live goals (matches.live_card); judged at
    read time against the own band (`band`, benchmarks.own_reference), as Matches and Home."""
    from backpost import matches
    return matches.live_card(reports_dir, match_guid, band, judged=True)


# A save or an account pick while config.yaml does not load; Settings' error bar opens the file (Fix
# settings). The Advanced tab and its text view left.
SETTINGS_TEXT_MISTAKE = "Your settings text has a mistake. Fix it first with Fix settings in Settings."
# The form's account field errors in player words
PLAYER_IDS_MISSING = "Add at least one account."
PLAYER_IDS_INVALID = "That doesn't look like an account id. It's Epic: followed by 32 letters and numbers."
TRAY_LABEL = {"locked": "Already open", "config_error": "Settings problem"}  # The app controller (ui/src/shell/controller.ts) STATE_LABEL in short
TRAY_STATUS_UNKNOWN = "Status unknown"
TRAY_POLL_S = 2.0  # The tray status loop's step while the window shows or the state just changed
TRAY_IDLE_POLL_S = 5.0  # Its step while the window is hidden and the state did not change
SESSION_ERROR_TEXT = brand.REPLAYS_FAILED
# The Session page's replay words while the run closes: the replays download, then are read ("Reading
# replays: 3 of 9"); one word set with the match notes (brand.REPLAY_*, ui words.ts REPLAY)
SESSION_DOWNLOADING_TEXT = brand.REPLAYS_DOWNLOADING
SESSION_READING_TEXT = brand.REPLAYS_READING
# The run's row stays 'playing' until the engine's close debounce ends; the app's own Rocket League check (a
# held process handle answers at once) shows the page "closing" in that gap
SESSION_CLOSING_TEXT = SESSION_DOWNLOADING_TEXT
STATS_FILL_S = 600.0  # The usual card waits this long after the run's end for its games' stat rows


def session_detail(con, session_id: int, reports_dir, cfg=None, *, rl_up=None, now=None,
                   band=None, sort=None) -> dict:
    """One Rocket League run for the Session page: {ok, id, state, started_at, ended_at, date, duration, progress,
    matches, wins, losses, mmr, cards (oldest first; a live-only match says matches.MISSING_NOTE)}. Board: mmr[]
    rank cards (+ band, wl, sparkline), best, band_strip, band_label;
    cards[] gain playlist_id and duration_s. No session digest, proposal or other carry-over key.
    `rl_up` (a callable, True while Rocket League runs or its state is unknown): the newest session's 'playing'
    run with Rocket League closed is shown as state "closing". `now` (aware) is the clock of usual.fill."""
    from backpost import focus, matches, report, report_fmt
    windows = focus.session_windows(con)
    rows = [(w["id"], w["started_at"], w["ended_at"], w["state"]) for w in windows]
    at = next((i for i, w in enumerate(windows) if session_id in w["member_ids"]), None)
    if at is None:
        return {"ok": False, "error": "Session not found."}
    target = windows[at]
    sid, started_at, ended_at, state = rows[at]
    until = rows[at + 1][1] if at + 1 < len(rows) else None
    start, end = target["start"], focus.stored_local(ended_at)
    games = [g for g in focus.run_games(con, started_at, ended_at)
             if focus.run_holding(windows, focus.try_local(g["played_at"])) is target]
    live_only = [m for m in focus.run_live_only(con, started_at, ended_at)
                 if focus.run_holding(windows, m["ended_at"]) is target]
    counted = _counted_live(live_only, cfg)
    abandoned = matches.abandoned_ids(con)
    wins, losses = _result_counts(games, counted, abandoned)
    progress = None
    if state == "fetching":
        progress = {"text": SESSION_DOWNLOADING_TEXT, "done": None, "total": None}
    elif state == "analysing":
        pending = focus.run_pending(con, ended_at, until, started_at=started_at)  # An owed close fetch counts
        total = len(games) + len(_session_pending(con, pending, start, end))
        progress = {"text": SESSION_READING_TEXT.format(done=len(games), total=total), "done": len(games),
                    "total": total}
    elif state == "error":  # The close failed SESSION_CLOSE_TRIES times; the page says so
        progress = {"text": SESSION_ERROR_TEXT, "done": None, "total": None}
    shown = state
    if state == "playing" and at == len(rows) - 1 and rl_up is not None and not rl_up():
        shown = "closing"  # The close is seen; the engine's row follows after its debounce
        progress = {"text": SESSION_CLOSING_TEXT, "done": None, "total": None}
    from backpost import highlights
    benches = report._benchmarks(con)
    # Every average of the page leaves out the games out of the averages (matches.average_out: abandoned and short
    # games); a short game's card keeps its stats and its highlight, and its result counts as any other
    left_out = matches.average_out(con, abandoned)
    session_hl = highlights.session_highlights(con, games, abandoned=abandoned)
    own_ref = matches._own_refs(con)  # Each playlist's own band, read once for the page
    cards = []
    for game in games:
        when = focus.try_local(game["played_at"])
        cards.append((when, {
            "game_id": game["id"], "time": timeutil.clock_text(when) if when else None, "replay": True,
            "weekday": f"{when:%a}" if when else None, "date": f"{when:%Y-%m-%d}" if when else None,
            "playlist_id": game["playlist_id"], "duration_s": game.get("duration_s"),
            "playlist": matches._playlist(game), "mode": matches.game_mode(game),
            "result": matches._result(game, abandoned),
            "score": report_fmt.score_text(game["own_score"], game["opp_score"]),
            "own": game["own_score"], "opp": game["opp_score"],
            "highlights": session_hl.get(game["id"]),  # The row's first highlight on the Session page
            "metrics": _card_metrics(con, game, benches, own_ref),
            "overtime": matches.list_overtime(game, reports_dir),  # "· OT": the stored column, else the file
            "report_url": matches._report_url(game, reports_dir)}))
    from backpost import app_settings
    data_dir = getattr(cfg, "data_dir", None)
    owed_marks: list = []  # The fetch_owed marks, read once for the page when a ready run's note needs them
    dl_state: str | None = None
    game_updated: bool | None = None

    def owed(m) -> bool | None:
        """matches._fetch_owed with the marks read once per page; None where live_note does not read them."""
        if state != "ready":
            return None
        if not owed_marks:
            owed_marks.append(matches._owed_keys(con))
        if not owed_marks[0] or m.get("ended_at") is None:
            return False
        from backpost.replay_fetch import FETCH_OWED_KEY
        found = matches._run_at(con, m["ended_at"])
        return found is not None and FETCH_OWED_KEY.format(found[0]) in owed_marks[0]

    unread_note_text = matches.skipped_note("parse_error")
    unread = 0
    replays = matches.LocalReplays(con, cfg)  # The replay folder listed at most once for the page
    for m in live_only:
        is_owed = owed(m)
        if state == "ready" and is_owed:
            if dl_state is None:
                dl_state = app_settings.replay_download_state()
            if game_updated is None and dl_state == "on":
                game_updated = matches._last_fetch_game_updated(con, data_dir)
        note = matches.live_note(con, m, state, is_owed, download_state=dl_state,
                                 game_updated=game_updated, data_dir=data_dir, replays=replays)
        is_counted = m in counted
        if is_counted and note == unread_note_text:
            unread += 1
        cards.append((m["ended_at"], {
            "game_id": None, "match_guid": m["match_guid"], "time": timeutil.clock_text(m["ended_at"]), "replay": False,
            "note": note, "playlist_id": m["playlist_id"], "duration_s": None,
            "playlist": matches._live_playlist(m["playlist_id"], m.get("mode")), "counted": is_counted,
            "mode": matches.mode_of(m["playlist_id"], None, m.get("mode")),  # Was None
            "weekday": f"{m['ended_at']:%a}", "date": f"{m['ended_at']:%Y-%m-%d}",
            "result": "Win" if m["won"] else "Loss",
            "score": report_fmt.score_text(m["own_score"], m["opp_score"]),
            "own": m["own_score"], "opp": m["opp_score"],
            "metrics": [], "report_url": None,
            **_live_card(reports_dir, m["match_guid"], own_ref(m["playlist_id"]))}))
    lost = [m for m in matches.run_lost(con, started_at, ended_at)
            if focus.run_holding(windows, m["ended_at"]) is target]
    for m in lost:  # A lost match: a card with its fact line, in no W-L count and not in `matches`
        cards.append((m["ended_at"], {**matches.lost_fields(m), "counted": False, "duration_s": None, "metrics": []}))
    cards.sort(key=lambda item: item[0].timestamp() if item[0] is not None else 0.0)
    cards = [card for _, card in cards]
    gaps = _session_gaps(con, [g for g in games if g["id"] not in left_out], benches, own_ref)
    rank_history = _RankHistory(con)
    mmr = _session_mmr(con, start, end, focus.stored_local(until), _history=rank_history)
    bands = []
    for c in cards:
        if c["replay"] and c["playlist_id"] not in bands:
            bands.append(c["playlist_id"])
    from backpost import rank_benchmarks
    # band_label names the reference band (the own band), own_label the own rank
    band_labels = list(dict.fromkeys(rank_benchmarks.LABELS.get(b, b) for b in
                                     (rank_benchmarks.reference_band(rank_benchmarks.current_band(con, pl))
                                      for pl in bands)))
    own_labels = list(dict.fromkeys(rank_benchmarks.own_label(con, pl) for pl in bands))
    return {"ok": True, "id": sid, "state": shown, "started_at": focus.shown(started_at),
            "ended_at": focus.shown(ended_at),
            "date": _session_date(start), "day": _session_day(start),
            "duration": _session_duration(games, live_only, start, end),
            "progress": progress,
            "matches": len(games) + len(counted), "wins": wins, "losses": losses, "lost": len(lost),
            "mmr": _rank_cards(con, rows, at, mmr, cards, _history=rank_history), "cards": cards,
            "best": _best(gaps), "band_strip": _band_strip(gaps),
            "band_label": " / ".join(band_labels), "own_label": " / ".join(own_labels),
            "history_note": _history_note(con, sid),
            "unread_note": _unread_note(unread) if state in ("ready", "error") else None,
            # The owner's stats of the run's analysed games through the registry (stat_list.owner_summary);
            # With `fill` while stat rows may still come (_stats_card_fill)
            "stats": _session_stats(con, games, left_out, end, now),
            # The session's stats table (backpost/stat_views.py) and per-game breakdown
            "usual": _session_usual(con, games, left_out, end, now,
                                    counted if state in ("ready", "error") else (),
                                    band=band, sort=sort),  # Replays all in
            "games": _session_games(con, games, left_out),
            # The Matches span (first game start to last game end, live rows included)
            "span": matches.session_span(games, live_only)}


def _session_stats(con, games, abandoned, end=None, now=None) -> dict:
    """The mean per game of every stored stat of the owner over the run's counted analysed games (`abandoned`: the
    games left out, matches.average_out). `fill`
    {n, m, filling} (_stats_card_fill) only while fewer of those games hold stat rows than can hold them; Home's Last
    session card reads the same answer."""
    from backpost import stat_list
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:  # a failed read costs only the stats card: the rest of the Session page and Home's card load
        summary = stat_list.owner_summary(con, ids)
        fill = _stats_card_fill(con, summary, ids, end, now)
    except Exception as exc:
        _log_exc("session stats read", exc)
        return {"error": True}  # the page shows "Stats unavailable" in place of the tiles
    if fill is not None:
        summary["fill"] = fill
    return summary


def _stats_card_fill(con, summary: dict, ids: list, end, now) -> dict | None:
    """The usual card's fill rule (_stats_fill) for the stats card: n, the games that hold an owner stat
    (owner_summary `games`), against m, the run's games that can hold stat rows (a games row with a match key, the
    rows owner_summary reads; one per match and player); None when all are in. `filling` (_filling): the run is open or ended
    under STATS_FILL_S ago, so the rows may still come (the page keeps asking)."""
    import json
    from backpost import stats_store
    # stats_store.match_key_for_game of every id, in one read
    rows = con.execute("SELECT match_guid, game_key, player_id FROM games WHERE id IN (SELECT value FROM json_each(?))",
                       (json.dumps([int(gid) for gid in ids]),)).fetchall() if ids else []
    m = len({(key, player) for guid, game_key, player in rows
             if (key := stats_store.match_key(guid) or stats_store.match_key(game_key))})
    n = int(summary.get("games") or 0)
    if n >= m:
        return None
    return {"n": n, "m": m, "filling": _filling(end, now)}


def _session_usual(con, games, abandoned, end=None, now=None, live=(), *, band=None, sort=None) -> dict | None:
    """stat_views.session_usual over the run's counted analysed games; None (no card) when it cannot be read.
    `fill` {n, m, filling} while fewer of the card's games hold stat rows than are analysed (_stats_fill). While
    no game holds them yet and more may come, the card still shows: state "filling" (_usual_filling).
    `no_replay`: the counted live-only matches (`live`) of the card's playlist, which the card leaves out."""
    from backpost import matches, stat_views
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:  # a failed read costs only this card
        kw = {k: v for k, v in (("band", band), ("sort", sort)) if v is not None}
        usual = stat_views.session_usual(con, ids, **kw)
        if usual:
            usual["fill"] = _stats_fill(con, usual, ids, end, now)
            # the card reads the ranked playlist of its mode only (stat_views._read_games, matches.MMR_PLAYLISTS): a
            # casual or other match of the same team size is not one of its games, so it is not named here either
            usual["no_replay"] = sum(1 for m in live or ()
                                     if matches.MMR_PLAYLISTS.get(m.get("playlist_id")) == usual.get("mode"))
            return usual
        return _usual_filling(con, ids, end, now)
    except Exception as exc:
        _log_exc("session usual read", exc)
        return None


def _session_games(con, games, abandoned) -> dict | None:
    """stat_views.session_games over the run's counted analysed games; None when it cannot be read."""
    from backpost import stat_views
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:
        return stat_views.session_games(con, ids)
    except Exception as exc:
        _log_exc("session games read", exc)
        return None


def _stat_game_counts(con, ids) -> dict:
    """{playlist name: the session's analysed games of that ranked playlist that can hold stat rows}
    (progress._stat_games, the set stat_views reads)."""
    from backpost import matches, progress
    wanted, owner = set(ids), progress.owner_id(con)
    return {name: sum(1 for g in progress._stat_games(con, pid, owner) if g["game_id"] in wanted)
            for pid, name in matches.MMR_PLAYLISTS.items()}


def _filling(end, now) -> bool:
    """The per-game stat rows may still come: the run is open or ended less than STATS_FILL_S before `now`."""
    from datetime import datetime
    clock = now or datetime.now().astimezone()
    return end is None or (clock - end).total_seconds() < STATS_FILL_S


def _stats_fill(con, usual: dict, ids: list, end, now) -> dict | None:
    """The card's games of its playlist that hold stat rows (n, usual['games']) against the session's analysed
    games of that playlist that can hold them (m, _stat_game_counts); None when all are in. `filling` (_filling): the
    page keeps asking."""
    m = _stat_game_counts(con, ids).get(usual.get("mode"), 0)
    n = int(usual.get("games") or 0)
    if n >= m:
        return None
    return {"n": n, "m": m, "filling": _filling(end, now)}


def _usual_filling(con, ids: list, end, now) -> dict | None:
    """The usual card before any game of the session holds stat rows: state "filling", the playlist with the most
    games that can hold them, fill {n 0, m, filling true}. None (no card) when no game can hold them or no more can
    come (the run ended STATS_FILL_S ago)."""
    from backpost import stat_views
    counts = _stat_game_counts(con, ids)
    mode = max(counts, key=lambda k: counts[k]) if counts else None
    if not mode or not counts[mode] or not _filling(end, now):
        return None
    return {"ok": True, "state": "filling", "mode": mode, "n": 0, "games": 0, "won": 0, "lost": 0, "rows": [],
            "new": [], "words": stat_views.words("usual"), "fill": {"n": 0, "m": counts[mode], "filling": True}}


def _progress_views(con, playlist: str, range_: str, band=None) -> dict:
    """The Progress page's band position (the page's playlist and range); None (no block) when it cannot be read,
    so the rest of the page loads. "Your highest" left (progress.moving's two lists took its place). `band`
    the picked rank band."""
    from backpost import stat_views
    out: dict = {}
    for name, read in (("band_position", lambda: stat_views.band_position(con, playlist, range_, band=band)),):
        try:
            out[name] = read()
        except Exception as exc:
            _log_exc(f"progress {name} read", exc)
            out[name] = None
    return out


def _history_note(con, session_id) -> str | None:
    """The run lost replays older than PsyNet's 20-match history (the close fetch's meta row)."""
    from backpost import replay_fetch
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (replay_fetch.HISTORY_GAP_KEY.format(session_id),)
                          ).fetchone()
        n = int(row[0]) if row and row[0] else 0
    except Exception as exc:
        warn("app", exc, "history gap read")
        return None
    if n <= 0:
        return None
    # The replay word ("No replay"), never the service's name
    return (f"{brand.REPLAY_NONE} for {n} {'match' if n == 1 else 'matches'}: Rocket League keeps the replays of "
            f"your last 20 matches only.")


def _unread_note(n: int) -> str | None:
    """Count of counted live-only matches whose replay could not be read."""
    if n <= 0:
        return None
    if n == 1:
        return f"{brand.REPLAY_SKIPPED} for 1 match: the replay could not be read."
    return f"{brand.REPLAY_SKIPPED} for {n} matches: the replays could not be read."


def _with_band(con, m):
    """A live-only match with its playlist's own band reference (benchmarks.own_reference) under
    "band", so Home judges its live card as Matches and Session do; None stays None."""
    if m is None:
        return None
    from backpost import benchmarks
    try:
        band = benchmarks.own_reference(con, m["playlist_id"])
    except Exception as exc:  # no thresholds or no readable table: the GC rows as stored
        warn("app", exc, "own rank band")
        band = None
    return {**m, "band": band}


# ---------------------------------------------------------------- window + tray
from backpost.app_engine import JournalApi  # noqa: E402  the journal calls (Setup card, Progress section)


class Api(JournalApi):
    """js_api of the main window (design sections 4 and 7). Nothing here shows or focuses the window."""

    # pywebview runs each bridge call on its own thread. Every method that rewrites config.yaml holds this lock
    # around its read, change and save, so two saves never lose one another's change (one lock for the class: every
    # Api of the process writes the same file).
    _config_lock = threading.Lock()

    def __init__(self, supervisor, reports_dir, config_path=None, check_env=_check_env, match_live=None, clock=None):
        self._sup = supervisor
        self._reports = Path(reports_dir)
        win_format.refresh()  # The Windows time form at app start (again each time the window opens)
        self._config = Path(config_path) if config_path else frozen.data_root(REPO) / "config.yaml"
        self._check_env = check_env
        # True while a match is live (a test injects it); a restart of watching or an update waits for its end
        self._match_live = match_live or self._match_live_now
        self._clock = clock or time.time  # The wall clock of the live-match rule (match_open); tests inject it
        self._restart_lock = threading.Lock()
        self._restart_due: str | None = None  # why watching restarts when no match is live; None: nothing waits
        self._restart_waiting = False  # the wait for the match's end is logged once per wait
        self._root_due: Path | None = None  # The data folder the engine moves to once Rocket League is closed
        self._root_waiting = False  # that wait is logged once
        self.rl_check = None  # The Rocket League check of the folder switch (a test injects it); None: rl_state
        self._take_warned = False  # A failed save of the Epic sign-in's account is logged once per run
        self._app = None  # the _App, for the folder dialog and Restart to update (set by run())
        self._updater = None
        self._checks_lock = threading.Lock()
        self._checks: dict = {}  # name -> Check of the current or last run
        self._checking = False
        self._disk_lock = threading.Lock()  # The cached low-disk state of status()["disk"]
        self._disk, self._disk_at, self._disk_low, self._disk_failed = None, None, False, False
        self._no_live_lock = threading.Lock()  # Tracks when RL started running without live stats
        self._no_live_since: float | None = None
        self._capture_lock = threading.Lock()  # Cancels a prior capture_pad when a new one starts
        self._capture_stop: threading.Event | None = None
        self._warm_timer = None  # The pending warm-up of warm_after_start; stop_warm cancels it

    def warm_after_start(self, delay: float = WARM_AFTER_START_S, timer=threading.Timer):
        """Read Home's latest card once, `delay` seconds from now, on a daemon timer thread (`timer` takes
        (delay, function); a test injects it). That read runs the shared loader stat_views.owner_games and fills
        Home's card cache, so the first page after a start reads warm. Returns the timer."""
        t = timer(delay, self._warm_reads)
        t.daemon = True  # The app's exit never waits for it
        self._warm_timer = t
        t.start()
        return t

    def stop_warm(self) -> None:
        """Cancel a warm-up that has not run yet (the app's close)."""
        t, self._warm_timer = self._warm_timer, None
        if t is not None:
            t.cancel()

    def _warm_reads(self) -> None:
        """The warm-up itself: skipped for this app run while Rocket League runs or its state is unknown (a fresh
        check; no retry: the first page read fills the caches then) and with no database yet. latest_report opens
        and closes its own read-only connections, as every page read does; below this build's schema it reads
        nothing (_latest_stamp). A failure is logged, never raised."""
        from backpost import opener
        self._warm_timer = None
        try:
            if opener.rl_up_or_unknown(fresh=True):
                _app_log(self._sup, "app: start warm-up skipped (Rocket League running)")
                return
            if not Path(self._db_path()).is_file():
                return
            self.latest_report()
        except Exception as exc:
            _log_exc("start warm-up", exc)

    def _pill_status(self, s, running) -> dict:
        """Derive pill state (`pill`: 'on'|'off'|'starting', `reason`, `label`, `why`, `fault`) from engine status
        and whether Rocket League is running (None: not read yet). Off is the user's switch only (`user_off`):
        Rocket League closed is pill "on" with reason `rl_closed`."""
        from backpost import app_engine
        if s.off and s.state != "stopping":
            self._reset_no_live()
            return {"pill": "off", "reason": "user_off", "label": "Off",
                    "why": app_engine.PILL_WHY_USER_OFF, "fault": False}
        if s.state == "stopping":
            self._reset_no_live()
            return {"pill": "off", "reason": "user_off" if s.off else None, "label": s.label,
                    "why": app_engine.PILL_WHY_USER_OFF if s.off else "", "fault": False}
        fault = s.state not in ("starting", "watching", "stopped", "paused")
        if s.state == "watching" and s.rl_connected:  # the live link proves the process runs
            self._reset_no_live()
            return {"pill": "on", "reason": None, "label": "On", "why": app_engine.PILL_WHY_ON, "fault": False}
        if running is None:
            # Process state not read yet: no closed answer; pill "starting" with the engine's own label (Starting)
            self._reset_no_live()
            return {"pill": "starting", "reason": None, "label": "Starting" if s.state == "watching" else s.label,
                    "why": "", "fault": fault}
        if running is not True:
            # Rocket League closed is not Off: pill on, reason kept; watching reads On, other states their label
            self._reset_no_live()
            return {"pill": "on", "reason": "rl_closed", "label": "On" if s.state == "watching" else s.label,
                    "why": app_engine.PILL_WHY_RL_CLOSED, "fault": fault}
        if s.state == "starting":
            self._reset_no_live()
            return {"pill": "on", "reason": None, "label": s.label, "why": app_engine.PILL_WHY_ON, "fault": False}
        if s.state == "watching":
            now = self._clock()
            with self._no_live_lock:
                if self._no_live_since is None:
                    self._no_live_since = now
                elapsed = now - self._no_live_since
            if elapsed >= app_engine.NO_LIVE_STATS_S:
                return {"pill": "on", "reason": "no_live_stats", "label": app_engine.NO_LIVE_STATS_LABEL,
                        "why": app_engine.PILL_WHY_NO_LIVE_STATS, "fault": True}
            return {"pill": "on", "reason": None, "label": "On", "why": app_engine.PILL_WHY_ON, "fault": False}
        # Rocket League runs and the engine does not watch (a fault, paused or stopped): On with the engine's label
        self._reset_no_live()
        return {"pill": "on", "reason": None, "label": s.label, "why": app_engine.PILL_WHY_NO_LIVE_STATS,
                "fault": fault}

    def _reset_no_live(self) -> None:
        with self._no_live_lock:
            self._no_live_since = None

    def status(self):
        from backpost import rl_launch
        s = self._sup.status()
        running = rl_launch.rl_running()  # Cached, a background refresh; never waits on the process list
        pill = self._pill_status(s, running)
        return {"state": s.state, "label": pill["label"], "rl_connected": s.rl_connected,
                "pill": pill["pill"], "reason": pill["reason"], "why": pill["why"], "fault": pill["fault"],
                "last_line": s.last_line, "restart_in": s.restart_in,
                "off": s.off,  # The On/Off switch itself (the chip never reads it from the state's name)
                # The engine runs with no replay folder; a fact for checks, no label of its own
                "replay_folder_missing": bool(getattr(s, "replay_folder_missing", False)),
                "app_voice": {},  # The voiced status lines left; the key stays (the page keeps its own words)
                "first_run": self._first_run(),  # Home's Setup card in its first-run form
                "disk": self.disk_state(),  # The data drive's low-disk state (None: unreadable)
                # RocketLeague.exe runs (None: not read yet);
                # steam_only, the last checks found only the Steam version (the rl_install check row)
                "rl_running": running, "steam_only": self._steam_only(),
                # The Windows time form (format.ts), read again on each status read: the page asks it at once when
                # the window opens, however it opens
                win_format.FIELD: win_format.refresh().payload()}

    def _steam_only(self) -> bool:
        with self._checks_lock:
            return "rl_install" in self._checks

    def _first_run(self) -> bool:
        from backpost import app_settings
        try:
            return app_settings.first_run_pending()
        except Exception as exc:
            warn("app", exc, "first-run check")
            return False

    def first_run_done(self):
        """The first-run card's "Got it" writes the first-run-done marker."""
        from backpost import app_settings
        app_settings.mark_first_run_done()
        return {"ok": True}

    def _roster_candidates(self, cfg) -> list[dict]:
        """roster.candidates over the data root's database (read-only), the replay folder and the Epic sign-in."""
        from backpost import db, journal, paths, roster
        try:
            folder = str(paths.demos_dir(cfg)) if cfg is not None else ""
        except Exception as exc:
            warn("app", exc, "roster: replay folder", once="app.roster.folder")
            folder = ""
        try:
            from backpost import epic
            account = epic.account()
        except Exception as exc:
            warn("app", exc, "roster: Epic account", once="app.roster.epic")
            account = None
        wait = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S)
        con = roster.open_readonly(self._db_path(), timeout=wait)
        try:
            if con is not None and not db.schema_ready(con):
                con.close()
                con = None
            return roster.candidates(con, folder, account)
        finally:
            if con is not None:
                con.close()

    def roster(self):
        """Setup's "Your account" card. {ok, players: [{id, name, platform, source}], needs_account, account}:
        the players the user may be, while config.yaml has no account (needs_account); ok False when the settings do
        not load (the config check says why). With no account and one Epic sign-in the app takes
        that account itself (_take_signed_in) and asks nothing. `account`: the signed-in Epic player when config.yaml
        holds its id ({id, name, platform, source}), so Setup names the account it found; else None."""
        cfg = self._cfg_or_none()
        if cfg is None:
            return {"ok": False, "players": [], "needs_account": False, "account": None}
        if not cfg.player_ids and self._take_signed_in(cfg) is not None:
            cfg = self._cfg_or_none() or cfg
        needs = not cfg.player_ids
        try:
            players = self._roster_candidates(cfg) if needs else []
        except Exception as exc:
            warn("app", exc, "roster", once="app-roster")
            return {"ok": False, "error": "Your account didn't load. Try again.",
                    "players": [], "needs_account": needs, "account": None}
        return {"ok": True, "players": players, "needs_account": needs,
                "account": None if needs else self._signed_in_account(cfg)}

    @staticmethod
    def _signed_in(where: str):
        """roster.signed_in_player of the stored Epic sign-in (epic.account(), no network), or None."""
        from backpost import epic, roster
        try:
            return roster.signed_in_player(epic.account())
        except Exception as exc:
            warn("app", exc, f"{where}: Epic account", once=f"app.{where}.epic")
            return None

    def _signed_in_account(self, cfg):
        """The signed-in Epic player when cfg.player_ids holds its id (case ignored), else None."""
        signed = self._signed_in("roster")
        ids = {str(x).strip().lower() for x in cfg.player_ids}
        return signed if signed is not None and signed["id"].lower() in ids else None

    def _take_signed_in(self, cfg=None, restart: bool = True):
        """config.yaml holds no account and Epic holds one sign-in: save that account as
        player_ids: [<its id>] through the validated save path, then restart watching when free (`restart`; the app's
        start passes False: the engine starts after it). A stored choice wins: an account in config.yaml is never
        changed. No sign-in: nothing (Setup's pick list stays). Returns the account taken, else None. The log line
        names the platform only, never the id."""
        from backpost import app_settings, config
        cfg = cfg if cfg is not None else self._cfg_or_none()
        if cfg is None or cfg.player_ids:
            return None
        signed = self._signed_in("take account")
        if signed is None:
            return None
        with self._config_lock:  # Read, change and save as one step
            token_store.migrate(self._config)
            try:
                if config.load(self._config).player_ids:  # a pick landed meanwhile: the user's choice wins
                    return None
                text = app_settings.read_text(self._config)
            except FileNotFoundError as exc:  # no config.yaml yet: the default text, written by the save
                warn("app", exc, "take account: no config.yaml yet, one is written")
                text = config.bootstrap_text()
            except (OSError, config.ConfigError) as exc:
                warn("app", exc, "take account: settings read")
                return None
            error = app_settings.save_text(self._config, app_settings.apply_form(text, {"player_ids": [signed["id"]]}))
        if error:
            if not self._take_warned:  # roster() is a read the page repeats: one line per run, not one per call
                self._take_warned = True
                _app_log(self._sup, f"app: warning account from the Epic sign-in not saved: {error}")
            return None
        _app_log(self._sup, f"app: account taken from the Epic sign-in ({signed['platform']})")
        if restart:
            self._restart_when_free("account taken from the Epic sign-in")
            self.run_checks()
        return signed

    def pick_account(self, player_id):
        """Save `player_id` (one of roster()'s players) as player_ids: [<id>] through the validated save path,
        then restart watching so the engine reads it. Refused for an id that is not a current candidate.
        {ok, message}. The log line names the platform only, never the id."""
        from backpost import app_settings, roster
        pid = str(player_id or "").strip()
        cfg = self._cfg_or_none()
        if cfg is None:
            return {"ok": False, "message": SETTINGS_TEXT_MISTAKE}
        try:
            known = {p["id"] for p in self._roster_candidates(cfg)}
        except Exception as exc:
            warn("app", exc, "pick account: candidates")
            return {"ok": False, "message": "Your account didn't load. Try again."}
        if not pid or pid not in known:
            _say("app: account pick refused: not a player of the last match")
            return {"ok": False, "message": "That player isn't in your last match. Play a match, then pick again."}
        with self._config_lock:  # Read, change and save as one step
            token_store.migrate(self._config)  # An old yaml token goes to the store before any rewrite
            try:
                text = app_settings.read_text(self._config)
            except FileNotFoundError as exc:
                warn("app", exc, "pick account: no config.yaml yet, one is written")
                from backpost import config
                text = config.bootstrap_text()
            except OSError as exc:
                return {"ok": False, "message": app_settings.io_problem("read your settings", exc)}
            error = app_settings.save_text(self._config, app_settings.apply_form(text, {"player_ids": [pid]}))
        if error:
            return {"ok": False, "message": error}
        _say(f"app: account picked ({roster.platform_of(pid) or 'other'})")
        self._restart_when_free("account picked")  # After the match while one is live
        self.run_checks()
        return {"ok": True, "message": SAVED_NOTICE if self._sup.is_off() else ACCOUNT_SAVED}

    def window_control(self, action):
        """The drawn title bar's controls. minimize; maximize (toggles maximize / restore); close
        takes the existing on_closing path (hide to the tray). Returns {"maximized": bool} after the action."""
        app = self._app
        if app is None or app.window is None:
            return {"maximized": False}
        try:
            if action == "minimize":
                app.window.minimize()
            elif action == "maximize":
                if app.maximized():
                    app.window.restore()
                else:
                    app.window.maximize()
            elif action == "close":
                app.on_closing()
        except Exception as exc:
            warn("app", exc, "window control")
        return {"maximized": bool(app.maximized())}

    def restart(self):
        """Home's fault button (Restart, Retry) and the engine bar's action. The page has no pause or resume
        call any more."""
        self._sup.start(source="page")
        return True

    def set_on(self, on):
        """The status chip's On/Off button. False: Off, stored; the engine
        stops at once, a live match too (Supervisor.turn_off: the call returns when the stop is done, at most its
        30 s). True: On, stored; the engine starts as at an app start. {ok, on}: `on` is the switch after the call; ok
        False only for an argument that is not a boolean (nothing changes)."""
        if not isinstance(on, bool):
            return {"ok": False, "on": not self._sup.is_off()}
        return {"ok": True, "on": self._switch(on, "page")}

    def _switch(self, on: bool, source: str) -> bool:
        """The chip's and the tray's switch (not on the bridge: a "_" name). A change drops a restart that waits for
        the match's end (_restart_when_free): the next start reads the saved settings anyway. While an update installs
        (its held stop) an On is stored and starts no engine (as restart_if_due). The switch after it."""
        if on:
            changed = self._sup.turn_on(source=source, start=not getattr(self._updater, "applying", False))
        else:
            changed = self._sup.turn_off(source=source)
        if changed:
            with self._restart_lock:
                self._restart_due, self._restart_waiting = None, False
        return not self._sup.is_off()

    def _latest_stamp(self, db_path: Path, db_mtime: tuple):
        """Content stamp for Home's latest card caches (live pick, latest game id, card): reuses
        stat_views._stamp (file identity, games, meta.stat_values_rev, abandoned matches) and adds cheap reads for
        unlinked matches (live-only / lost), mmr, meta.benchmarks, the latest game's extra columns, match_detail,
        and disk files (config.yaml, benchmark/threshold files, debrief report, replay header) plus Epic account.
        Returns (None, str(db_path), cfg_stamp) when the DB file is absent, or falls back to the file-time tuple
        when stat_views._stamp cannot build a stamp (missing meta table). Raises on a locked or unreadable DB."""
        import hashlib
        import sqlite3
        from backpost import app_settings, benchmarks, debrief, journal, rank_benchmarks, replay_fetch
        from backpost import paths, stat_list, stat_views
        from backpost.db import connect_readonly, schema_ready

        cfg_stamp = (_mtime(self._config), _size(self._config))
        if db_mtime[0] is None:
            return (None, str(db_path), cfg_stamp)
        ref_files = (
            (_mtime(stat_list.BASELINE_FILE), _size(stat_list.BASELINE_FILE)),
            (_mtime(benchmarks.BENCHMARKS_FILE), _size(benchmarks.BENCHMARKS_FILE)),
            (_mtime(rank_benchmarks.THRESHOLDS_FILE), _size(rank_benchmarks.THRESHOLDS_FILE)),
        )
        signed_in = rank_benchmarks._signed_in_player_id()

        wait = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S)
        con = connect_readonly(db_path, timeout=wait)  # Never migrates
        try:
            if not schema_ready(con):
                return (None, str(db_path), cfg_stamp)
            base = stat_views._stamp(con)
            if base is None:
                return ("mtime", str(db_path), db_mtime, cfg_stamp, ref_files, signed_in,
                        app_settings.replay_download_state(), debrief._now().date().isoformat())
            try:
                unlinked = tuple(con.execute(
                    "SELECT id, match_guid, ended_at, playlist, own_score, opp_score, won, outcome, "
                    "mode, end_reason, end_json FROM matches WHERE game_id IS NULL ORDER BY id"
                ).fetchall())
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if stat_list.is_missing_table(exc):
                    warn("app", exc, "latest stamp unlinked matches", once="latest-stamp-unlinked")
                    unlinked = ()
                elif "no such column" in msg:
                    warn("app", exc, "latest stamp unlinked matches legacy", once="latest-stamp-unlinked-col")
                    unlinked = tuple(con.execute(
                        "SELECT id, match_guid, ended_at, playlist, own_score, opp_score, won, outcome "
                        "FROM matches WHERE game_id IS NULL ORDER BY id"
                    ).fetchall())
                else:
                    raise
            live_note_stamp: tuple = ()
            if unlinked:
                try:
                    runs = tuple(con.execute(
                        "SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id"
                    ).fetchall())
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        warn("app", exc, "latest stamp rl_sessions", once="latest-stamp-runs")
                        runs = ()
                    else:
                        raise
                try:
                    skipped = tuple(con.execute(
                        "SELECT file_name, path, reason, seen_at FROM replays WHERE status = 'skipped' ORDER BY path"
                    ).fetchall())
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        warn("app", exc, "latest stamp replays", once="latest-stamp-replays")
                        skipped = ()
                    else:
                        raise
                try:
                    fetched = con.execute("SELECT COUNT(*), MAX(fetched_at) FROM fetched_replays").fetchone()
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        warn("app", exc, "latest stamp fetched_replays", once="latest-stamp-fetched")
                        fetched = ()
                    else:
                        raise
                try:
                    owed_prefix = replay_fetch.FETCH_OWED_KEY.format("")
                    owed = tuple(con.execute(
                        "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ? ORDER BY key",
                        (len(owed_prefix), owed_prefix),
                    ).fetchall())
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        warn("app", exc, "latest stamp fetch_owed", once="latest-stamp-owed")
                        owed = ()
                    else:
                        raise
                dl_state = app_settings.replay_download_state()
                status_path = db_path.parent / "logs" / replay_fetch.STATUS_NAME
                cfg_obj = self._cfg_or_none()
                if cfg_obj is not None and getattr(cfg_obj, "data_dir", None):
                    status_path = Path(cfg_obj.data_dir) / "logs" / replay_fetch.STATUS_NAME
                fetch_status = (_mtime(status_path), _size(status_path))
                day = debrief._now().date().isoformat()
                # The replay folder's own time changes when a replay is saved into it or removed (matches.LocalReplays)
                demos = None
                if cfg_obj is not None:
                    try:
                        demos = _mtime(paths.demos_dir(cfg_obj))
                    except OSError as exc:  # The Documents folder lookup failed: no folder known
                        warn("app", exc, "latest stamp replay folder", once="latest-stamp-demos")
                live_note_stamp = (runs, skipped, fetched, owed, dl_state, fetch_status, day, demos)
            try:
                mmr_stamp = tuple(con.execute(
                    "SELECT playlist, account_id, COUNT(*), MAX(id), MAX(entered_at), SUM(value), "
                    "SUM(COALESCE(tier, 0)), SUM(COALESCE(division, 0)) "
                    "FROM mmr GROUP BY playlist, account_id ORDER BY playlist, account_id"
                ).fetchall())
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if stat_list.is_missing_table(exc):
                    warn("app", exc, "latest stamp mmr", once="latest-stamp-mmr")
                    mmr_stamp = ()
                elif "no such column" in msg:
                    warn("app", exc, "latest stamp mmr legacy", once="latest-stamp-mmr-col")
                    mmr_stamp = tuple(con.execute(
                        "SELECT playlist, COUNT(*), MAX(id), MAX(entered_at), SUM(value) "
                        "FROM mmr GROUP BY playlist ORDER BY playlist"
                    ).fetchall())
                else:
                    raise
            bench_row = con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()
            bench_stamp = bench_row[0] if bench_row else None
            g_rows = base[2]
            latest_gid = max(g_rows, key=lambda r: (r[1] is not None, r[1] or "", r[0]))[0] if g_rows else None
            latest_game_stamp = None
            detail_stamp = None
            disk_stamp = None
            if latest_gid is not None:
                try:
                    latest_game_stamp = con.execute(
                        "SELECT path, team_size, overtime, saves, score, shots, percent_behind_ball, "
                        "percent_zero_boost, percent_supersonic_speed, avg_speed, percent_defensive_half, "
                        "bcpm, amount_stolen FROM games WHERE id = ?",
                        (latest_gid,),
                    ).fetchone()
                except sqlite3.OperationalError as exc:
                    if "no such column" in str(exc).lower():
                        warn("app", exc, "latest stamp game cols legacy", once="latest-stamp-game-col")
                        latest_game_stamp = con.execute(
                            "SELECT path, team_size, saves, score, shots, percent_behind_ball, "
                            "percent_zero_boost, percent_supersonic_speed, avg_speed, percent_defensive_half, "
                            "bcpm, amount_stolen FROM games WHERE id = ?",
                            (latest_gid,),
                        ).fetchone()
                    else:
                        raise
                try:
                    drow = con.execute(
                        "SELECT detail_version, written_at, payload FROM match_detail WHERE game_id = ?",
                        (latest_gid,),
                    ).fetchone()
                    if drow is not None:
                        digest = None if drow[2] is None else hashlib.blake2b(bytes(drow[2]), digest_size=16).digest()
                        detail_stamp = (drow[0], drow[1], digest)
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        warn("app", exc, "latest stamp match_detail", once="latest-stamp-detail")
                        detail_stamp = None
                    else:
                        raise
                debrief_path = self._reports / "debrief" / f"{latest_gid}.json"
                replay_path = latest_game_stamp[0] if latest_game_stamp and latest_game_stamp[0] else None
                disk_stamp = (
                    (_mtime(debrief_path), _size(debrief_path)),
                    (_mtime(replay_path), _size(replay_path)) if replay_path else None,
                )
            return ("content", base, unlinked, live_note_stamp, mmr_stamp, bench_stamp,
                    latest_game_stamp, detail_stamp, disk_stamp, cfg_stamp, ref_files, signed_in)
        finally:
            con.close()

    def latest_report(self):
        """Home's latest card (the stored game played last, played_at then id,
        matches.latest_game_id), opened in the app by its game id (url '#match/<id>'). The whole result is cached by
        (game id, content stamp, Windows time form), so live writes that touch none of the card's tables keep the
        cache warm. A newer counted live-only match is the latest instead, with TEXT."""
        db_path = Path(self._db_path())
        wal = db_path.with_name(db_path.name + "-wal")  # WAL mode: a commit may touch only the database's -wal file
        db_mtime = (_mtime(db_path), _mtime(wal), _size(wal))
        try:
            stamp = self._latest_stamp(db_path, db_mtime)
        except Exception as exc:
            _log_exc("latest match read", exc)
            return {"ok": False, "error": "Your last match didn't load. Try again."}
        live = self._latest_live(stamp)
        if isinstance(live, dict) and live.get("ok") is False:
            return live
        from backpost import matches
        # "voice" stays None and "app_voice" {} for the pages (empty until the UI stream)
        av = {}
        if live is not None:  # A live-only match newer than every analysed game (its replay comes later)
            from backpost.debrief import EMPTY, TEXT
            card = matches.live_fields(live, self._reports, band=live.get("band"))  # Own band
            return {"latest": {"name": None, "url": None, **card, "voice": None},
                    "empty": dict(EMPTY), "text": dict(TEXT), "app_voice": av}
        try:
            gid = self._latest_game_id(stamp)
        except Exception as exc:
            _log_exc("latest match read", exc)
            return {"ok": False, "error": "Your last match didn't load. Try again."}
        key = (gid, stamp, win_format.current())  # A new Windows time form builds the card again
        cached = getattr(self, "_latest_cache", None)
        if cached is not None and cached[0] == key:
            result = cached[1]
        else:
            latest = {"game_id": gid, "url": f"#match/{gid}"} if gid is not None else None
            if latest:
                try:
                    latest.update(self._latest_card(gid))
                except Exception as exc:
                    _log_exc("latest match read", exc)
                    return {"ok": False, "error": "Your last match didn't load. Try again."}
            from backpost.debrief import EMPTY  # R50a: Home's empty-state strings are the overlay's
            result = {"latest": latest, "empty": dict(EMPTY)}
            self._latest_cache = (key, result)
        if result["latest"] is None:
            return {**result, "app_voice": av}
        return {**result, "latest": {**result["latest"], "voice": None}, "app_voice": av}  # the cache is never changed

    def _latest_live(self, stamp):
        """The newest live-only match newer than every analysed game (matches.latest_live), or None; cached by the
        content stamp. Returns the failed _read dict (not cached) on a database read error."""
        cached = getattr(self, "_live_pick", None)
        if cached is None or cached[0] != stamp:
            from backpost import matches
            picked = None
            if stamp is not None and (not isinstance(stamp, tuple) or not stamp or stamp[0] is not None):
                cfg = self._cfg_or_none()
                found = self._read(lambda con: {"ok": True, "m": _with_band(con, matches.latest_live(con, cfg))},
                                   {"ok": True, "m": None}, error="Your last match didn't load. Try again.")
                if found.get("ok") is False:
                    return found
                picked = found.get("m")
            self._live_pick = cached = (stamp, picked)
        return cached[1]

    def _latest_game_id(self, stamp):
        """The latest match by the one rule (matches.latest_game_id; supersedes the latest report
        page), cached by the content stamp; None when the DB does not exist (stamp[0] is None). Raises on a
        database read error."""
        if stamp is None or (isinstance(stamp, tuple) and stamp and stamp[0] is None):
            return None
        cached = getattr(self, "_latest_game_cache", None)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        from backpost import journal, matches
        timeout = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S)
        gid = matches.latest_game_id(self._db_path(), timeout=timeout)
        self._latest_game_cache = (stamp, gid)
        return gid

    # The native Matches view. Each call reads the data root's database read-only and never raises.
    def _read(self, fill, missing: dict, error: str = "Matches didn't load. Try again.", *,
              timeout: float | None = None) -> dict:
        from backpost import journal
        from backpost.db import connect_readonly, schema_ready

        path = Path(self._db_path())
        if not path.is_file():
            return missing
        wait = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S) if timeout is None else timeout
        try:
            con = connect_readonly(path, timeout=wait)  # Never migrates
            try:
                if not schema_ready(con):
                    return missing
                return fill(con)
            finally:
                con.close()
        except Exception as exc:
            _log_exc("matches read", exc)
            return {"ok": False, "error": error}

    def matches(self, before=None, limit=None) -> dict:
        """The match list: sessions newest first with their rows (backpost/matches.py match_list). First call
        (no cursor) answers the first page; `before` loads older whole sessions. With no database yet (a new user)
        the answer still holds the empty strip of each filter."""
        from backpost import matches
        cfg = self._cfg_or_none()
        cursor = None if before is None or (isinstance(before, str) and not before.strip()) else before
        page_size = matches.DEFAULT_PAGE_SIZE
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            page_size = limit
        elif isinstance(limit, str) and limit.strip().isdecimal() and int(limit.strip()) > 0:
            page_size = int(limit.strip())
        return win_format.stamp(self._read(
            lambda con: matches.match_list(con, self._reports, cfg, before=cursor, limit=page_size),
            {"ok": True, "sessions": [], "has_more": False, "next_cursor": None,
             "summary": None, "summaries": matches.strip_summaries(())},
            error="Matches didn't load. Try again."))

    def run_list(self) -> dict:
        """The Rocket League runs newest first ({id, state, started_at, ended_at, date, matches, wins,
        losses}); empty runs are listed with state 'empty'. the app controller (ui/src/shell/controller.ts) calls it as api().sessions()."""
        cfg = self._cfg_or_none()
        return win_format.stamp(self._read(lambda con: session_list(con, cfg), {"ok": True, "sessions": []},
                                           error="Sessions didn't load. Try again."))

    sessions = run_list  # the JS name (the run list keeps it; the gap-rule focus.sessions is gone)

    def session(self, session_id, band=None, sort=None) -> dict:
        """One Rocket League run for the Session page (session_detail). Optional `band` (rank key) and `sort`
        ('rank' | 'toward' | 'away') for the session table."""
        try:
            sid = int(session_id)
        except (TypeError, ValueError):  # silent: a bad id from the page is refused with player text
            return {"ok": False, "error": "Unknown session."}
        from backpost.debrief import EMPTY, TEXT  # The overlay's empty-state strings; its sentences
        from backpost import opener
        cfg = self._cfg_or_none()
        # The app's own Rocket League check shows the close: the fresh check (fresh_checks(); a held handle of
        # the game answers its exit at once, else a new snapshot), asked only while the newest run is 'playing'
        def rl_up() -> bool:
            with opener.fresh_checks():
                return opener.rl_up_or_unknown()

        return win_format.stamp(self._read(
            lambda con: {**session_detail(con, sid, self._reports, cfg, rl_up=rl_up, band=band, sort=sort),
                         "empty": dict(EMPTY),
                         "text": dict(TEXT), "app_voice": {}},  # No voiced copy
            {"ok": False, "error": "No sessions yet."},
            error="This session didn't load. Try again."))

    def progress(self, playlist, range_="last8", band=None) -> dict:
        """One playlist's sessions for the Progress page, `range_` "last8" or "all"
        (backpost/progress.py). `band` the rank band the page compares with (None: the default)."""
        from backpost import progress
        return self._read(lambda con: {**progress.progress(con, str(playlist), str(range_), band=band),
                                       **_progress_views(con, str(playlist), str(range_), band)},
                          progress.empty(str(playlist), str(range_)),
                          error="Progress didn't load. Try again.")

    def match(self, game_id, band=None) -> dict:
        """One match for the Match view (backpost/matches.py match_detail)."""
        from backpost import matches, rank_benchmarks
        try:
            gid = int(game_id)
        except (TypeError, ValueError):  # silent: a bad id from the page is refused with player text
            return {"ok": False, "error": "Unknown match."}
        picked = band if isinstance(band, str) and band in rank_benchmarks.BAND_ORDER else None
        cfg = self._cfg_or_none()
        return self._read(lambda con: matches.match_detail(con, gid, self._reports, cfg, band=picked),
                          {"ok": False, "error": "No matches yet."},
                          error="This match didn't load. Try again.")

    def match_stats(self, game_id, band=None) -> dict:
        """Every stored stat of one match for the Match page's All stats tab (backpost/stat_list.py); read-only."""
        from backpost import rank_benchmarks, stat_list
        picked = band if isinstance(band, str) and band in rank_benchmarks.BAND_ORDER else None
        return self._read(lambda con: stat_list.match_stat_list(con, game_id, band=picked),
                          {"ok": False, "error": "No matches yet."},
                          error="Match stats didn't load. Try again.")

    def progress_stats(self, playlist=None) -> dict:
        """The Progress page's stat picker: every stat the owner's rows hold (backpost/stat_list.py); read-only.
        `playlist` ("2v2" / "3v3") keeps the stats and their game counts to the page's playlist."""
        from backpost import stat_list
        asked = str(playlist) if playlist is not None else None
        return self._read(lambda con: stat_list.owner_stat_keys(con, asked),
                          {"ok": True, "playlist": None, "default": [], "groups": [], "stats": {}},
                          error="Stat list didn't load. Try again.")

    def progress_trend(self, playlist, range_, key, band=None) -> dict:
        """One stored stat of the owner over time in one playlist and range (backpost/progress.py stat_trend).
        `band` the rank band of the trend's strip (None: the own band)."""
        from backpost import progress
        return self._read(lambda con: progress.stat_trend(con, str(playlist), str(range_), str(key or ""), band=band),
                          {"ok": False, "error": "No matches yet."},
                          error="Stat trend didn't load. Try again.")

    def _latest_card(self, game_id) -> dict:
        """Home's card fields for a game (by its id): stats, team, playlist, arena, played. The
        result, stat cards and reference come from the one report model (debrief.game_model, no replay
        parse); plus a replay header read. Raises on a database read error."""
        import sqlite3

        path = Path(self._db_path())
        try:
            game_id = int(game_id)
        except (TypeError, ValueError) as exc:  # a bad id from the page reads as no card
            warn("app", exc, "latest card id", once="latest-card-id")
            return {}
        if not path.is_file():
            return {}
        card = {}
        try:
            from backpost import debrief, journal, report, stat_list
            from backpost.db import connect_readonly, schema_ready

            wait = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S)
            con = connect_readonly(path, timeout=wait)  # Never migrates
            try:
                if not schema_ready(con):
                    return {}
                con.row_factory = sqlite3.Row
                row = con.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
                con.row_factory = None
                if row is None:
                    return {}
                game = dict(row)
                try:
                    from backpost import config
                    cfg = config.load(self._config)
                except Exception as exc:  # the engine reports a config error itself
                    warn("app", exc, "latest card config", once="latest-card-config")
                    cfg = None
                from backpost import matches
                try:
                    model = debrief.game_model(con, game["id"], frames=False, cfg=cfg)
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and not stat_list.is_missing_table(exc):
                        raise
                    warn("app", exc, "game model")
                    model = None
                own, opp = game.get("own_score"), game.get("opp_score")
                if own is not None and opp is not None:
                    card["own"], card["opp"] = int(own), int(opp)
                from backpost import focus
                when = focus.try_local(game.get("played_at"))
                if when is not None:  # The card's day and time (was read from the report file name)
                    card["weekday"], card["time"] = f"{when:%a}", timeutil.clock_text(when)
                    card["date"] = f"{when:%Y-%m-%d}"  # The local date (the UI shows the day for an older one)
                    card["won"] = model["won"] if model is not None else None
                if model is not None:
                    card["text"] = model["text"]  # The report sentences for the app controller (ui/src/shell/controller.ts)
                    card["verdict"] = model.get("verdict")  # line None (abandoned: its line), sub the facts
                    if model["stat_cards"]:
                        card["stats"] = _home_stats(model["stat_cards"])
                try:  # The hero's band chip, the own rank's name (no division)
                    from backpost import rank_benchmarks
                    card["band_label"] = rank_benchmarks.own_label(con, game["playlist_id"])
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and not stat_list.is_missing_table(exc):
                        raise
                    warn("app", exc, "band label")
                mode = matches.game_mode(game)  # The playlist id first, then the team size
                if mode:
                    card["mode"] = mode
                card["playlist_id"] = game["playlist_id"]
                card["playlist"] = matches.playlist_label(game["playlist_id"], mode)  # "Ranked 3v3"
                # The match view's length, from the stored match clock (matches.played_text); none while pending
                played = matches.played_text(con, game)
                if played:
                    card["played"] = played
                # The overtime flag (the Session card's "· OT"): the stored games column, the published
                # debrief only for a row not filled yet (matches.list_overtime)
                card["overtime"] = matches.list_overtime(game, self._reports)
                try:  # The replay stats that help the player improve (matches.home_insights)
                    card["insights"] = matches.home_insights(con, game)
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and not stat_list.is_missing_table(exc):
                        raise
                    warn("app", exc, "home insights")
                    card["insights"] = None
                try:  # The card's stat rows, this match against your usual and your rank
                    card["table"] = matches.stat_table(con, game, matches.CARD_KEYS)
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and not stat_list.is_missing_table(exc):
                        raise
                    warn("app", exc, "home stat rows")
                    card["table"] = None
                try:  # The lead stats this game set as the owner's highest (the card's "New highest" tag)
                    from backpost import stat_views
                    card["records_new"] = {"items": stat_views.new_highest(con, [game["id"]]),
                                           "label": debrief.TEXT["new_highest"]}
                except Exception as exc:
                    if isinstance(exc, sqlite3.Error) and not stat_list.is_missing_table(exc):
                        raise
                    warn("app", exc, "home new highest")
                    card["records_new"] = None
            finally:
                con.close()
            card.update(self._replay_card(game))
        except sqlite3.Error:
            raise
        except Exception as exc:
            warn("app", exc, "latest card")
        return card

    @staticmethod
    def _replay_card(game) -> dict:
        """Team colour and arena from the replay header (no frame parse). No length here: the header's
        TotalSecondsPlayed runs on after 0:00 until the ball lands ("4:24 played" beside the match view's "4:23
        played"); the card's "played" is the stored match clock (matches.played_text in _latest_card)."""
        try:
            import subtr_actor

            from backpost import debrief
            from backpost.replay import roster

            meta = subtr_actor.get_replay_meta(str(game["path"]))["replay_meta"]
            headers = dict(meta.get("all_headers") or [])
            owner = next((p for p in roster(meta) if p.remote_id == game["player_id"]), None)
            card = {"team": {0: "blue", 1: "orange"}.get(owner.team) if owner else None,
                    "arena": debrief.arena_name(headers.get("MapName"))}
            return {key: value for key, value in card.items() if value}
        except Exception as exc:
            warn("app", exc, "replay header")
            return {}
        except BaseException as exc:  # a panic inside the Rust parser is an unreadable header too
            from backpost.replay import _parser_panic
            if not _parser_panic(exc):
                raise
            warn("app", exc, "replay header")
            return {}

    # Each database call owns its connection to the data root's database, next to reports/.
    def _cfg_or_none(self):
        """config.yaml (match views), or None when it does not load."""
        try:
            from backpost import config
            return config.load(self._config)
        except Exception:  # silent: the engine reports a config error itself
            return None

    def _db_path(self) -> str:
        return str((self._reports.parent / brand.DB_NAME).resolve())

    # rate_moment and moment_ratings (a rating of a retired text line) are gone; no page called them.

    # Settings (design section 7). Secrets never leave app_settings (form_values holds no secret key).
    # The product never pulls from ballchasing, so the page has no token row and the payload no token key;
    # a token left in an old config.yaml or the DPAPI store is ignored here (the owner's tools/medians_pull.py reads it).
    # The Rank medians row and the replay folder box left the page, and with them the payload's
    # rank_medians and resolved_demos.
    def settings(self):
        from backpost import app_settings, config
        try:
            form = app_settings.form_values(self._config)
            form.update(_appearance_values(self._config))
            form.update(_lobby_values(self._config))
        except config.ConfigError:  # silent: the settings page shows check_config's text
            return {"form": None, "error": app_settings.check_config(self._config).text,
                    "path": str(self._config), "default_backup": _default_backup(), "version": _version_text(),
                    "replay_download": app_settings.replay_download_state(),
                    "support": bool(_support_address())}
        cfg = self._cfg_or_none()
        # The Shortcuts card's chords (toggle, report and lobby); the engine registers them only while Rocket League
        # runs
        from backpost import hotkeys as hotkey_rules, lobby
        chords = {a: getattr(cfg, key, hotkey_rules.DEFAULTS[a]) for a, key in hotkey_rules.CONFIG_KEYS.items()}
        # What the engine's last register pass said about each chord ("ok", "taken", "not_set" or None: not tried)
        hotkey_state = _engine_states(chords)
        slots = _binding_slots(chords, {key: form[key] for key in PAD_KEYS}, hotkey_state)
        for key in PAD_KEYS:  # A pad with no button reads "Not set" (config.yaml keeps "off")
            if lobby.normalize_pad(form[key]) == lobby.DEFAULT_PAD:
                form[key] = lobby.PADS[lobby.DEFAULT_PAD][1]
        from backpost import backup
        backup_info = backup.copies_info(cfg, root=self._config.parent) if cfg is not None else None
        return {"form": form, "error": None, "path": str(self._config),
                "default_backup": _default_backup(), "backup_info": backup_info,
                "slots": slots, "defaults": _binding_defaults(),
                "version": _version_text(),
                "replay_download": app_settings.replay_download_state(),  # The version line; None when it cannot be read
                "support": bool(_support_address())}  # Help draws the Support link only while true

    def save_settings(self, form):
        """Apply the changed form keys to config.yaml's text and save it through the validated path. A change the
        engine reads only at its start restarts watching by itself (_restart_when_free); the reply is {ok, message}
        and asks for no restart. A key that is not a form key (an old switch: live, overlay_opacity, coach_voice) is
        ignored."""
        from backpost import app_settings, backup, config, lobby
        with self._config_lock:  # Read, change and save as one step
            token_store.migrate(self._config)  # An old yaml token goes to the store before any rewrite
            try:
                current = app_settings.form_values(self._config)
                current.update(_appearance_values(self._config))
                current.update(_lobby_values(self._config))
                text = app_settings.read_text(self._config)
            except config.ConfigError:  # silent: the settings page shows a fix-it message
                return {"ok": False, "message": SETTINGS_TEXT_MISTAKE}
            except OSError as exc:
                return {"ok": False, "message": app_settings.io_problem("read your settings", exc)}
            changes = {}
            for key in app_settings.FORM_KEYS + APPEARANCE_KEYS + LOBBY_KEYS + JOURNAL_KEYS:
                if not isinstance(form, dict) or key not in form:
                    continue
                value = form[key]
                if key == "player_ids":
                    items = value.splitlines() if isinstance(value, str) else (value or [])
                    value = [str(v).strip() for v in items if str(v).strip()]
                elif key in ("demos_dir", "backup_dir"):
                    value = str(value or "").strip() if key == "backup_dir" else str(value or "")
                elif key in PAD_KEYS:
                    normalized = lobby.normalize_pad(value)
                    if normalized is not None:
                        value = normalized
                elif key == "lobby_records":
                    if not isinstance(value, str) or value not in lobby.RECORDS_SCOPES:
                        return {"ok": False, "field": "lobby_records",
                                "message": f"lobby_records must be one of {', '.join(lobby.RECORDS_SCOPES)}."}
                if value != current[key]:
                    changes[key] = None if key in ("demos_dir", "backup_dir") and value == "" else value
            # A coach_voice key in the form is not a form key any more: it is ignored, with no error (so are
            # live and overlay_opacity, whose rows left; the engine uses their defaults)
            if not changes:
                return {"ok": True, "message": "No changes."}
            if changes.get("backup_dir") and not _backup_parent_ok(self._config, changes["backup_dir"]):
                return {"ok": False, "field": "backup_dir", "message": BACKUP_DIR_MISSING}
            if "backup" in changes or "backup_dir" in changes:
                backup_on = changes.get("backup", current["backup"])
                backup_dir = (changes["backup_dir"] or "") if "backup_dir" in changes else (current["backup_dir"] or "")
                if backup_on is True and not backup_dir and not _backup_parent_ok(self._config, str(backup.default_dir())):
                    return {"ok": False, "field": "backup_dir", "message": BACKUP_ONEDRIVE_MISSING}
            error = app_settings.save_text(self._config, app_settings.apply_form(text, changes))
        if error:
            if "player_ids" in error:  # Player words under the field; the log keeps
                _say(f"app: settings save refused: {error}")  # the path and key (the settings text holds the yaml)
                return {"ok": False, "field": "player_ids",
                        "message": PLAYER_IDS_MISSING if "required" in error else PLAYER_IDS_INVALID}
            return {"ok": False, "message": error}
        if not set(changes) - set(APPEARANCE_KEYS + LOBBY_KEYS):  # Applies at once; overlay at next sheet
            return {"ok": True, "message": SAVED_NOTICE}
        self.run_checks()
        return self._saved_reply("settings saved")

    def _save_display_scale(self, value) -> str | None:
        """Persist display_scale to config.yaml through the validated save path; no engine restart.
        Not on the JS bridge (leading underscore). Returns None on success, else the error message."""
        from backpost import app_settings, config
        with self._config_lock:
            try:
                text = app_settings.read_text(self._config)
            except FileNotFoundError as exc:
                warn("app", exc, "display scale: no config.yaml yet, one is written")
                text = config.bootstrap_text()
            except OSError as exc:
                return app_settings.io_problem("read your settings", exc)
            return app_settings.save_text(self._config, app_settings.apply_form(text, {"display_scale": value}))

    def capture_pad(self, timeout_s=None):
        """Wait up to `timeout_s` (clamped to lobby.CAPTURE_TIMEOUT_S = 10 s) for the next digital XInput button
        press; returns the button name or None on timeout/cancel/error. Runs on a worker thread so the caller never
        blocks past the limit, and cancels any earlier concurrent capture."""
        from backpost import lobby
        try:
            limit = lobby.CAPTURE_TIMEOUT_S if timeout_s is None else float(timeout_s)
        except (TypeError, ValueError) as exc:
            warn("app", exc, "capture pad timeout")
            limit = lobby.CAPTURE_TIMEOUT_S
        limit = min(max(0.0, limit), lobby.CAPTURE_TIMEOUT_S)
        stop = threading.Event()
        with self._capture_lock:
            prev = self._capture_stop
            self._capture_stop = stop
        if prev is not None:
            prev.set()
        result: list = [None]

        def worker():
            try:
                result[0] = lobby.capture_pad(timeout_s=limit, stop=stop)
            except Exception as exc:
                warn("app", exc, "capture pad")

        t = threading.Thread(target=worker, name="backpost-capture-pad", daemon=True)
        t.start()
        t.join(limit + 0.25)
        stop.set()
        with self._capture_lock:
            if self._capture_stop is stop:
                self._capture_stop = None
        return result[0]

    def apply_bindings(self, pending):
        """The Shortcuts card's one Apply. `pending` maps any subset of the six slots to a value: key
        slots "toggle", "report", "lobby" (a chord "ctrl+alt+k" or a mouse button "mouse4", today's hotkeys.normalize
        rules) and controller slots "sheet_pad", "report_pad", "lobby_pad" (a button in lobby.PADS). None, "", "off" or
        "Not set" is a slot that is not set (stored "off"; a key that is not set is never registered).

        The pending values go over the stored ones and the whole set is checked: two key slots may not share a chord
        (so two keys swap in one call; a real duplicate is refused), controller slots may share a button, a not-set
        slot never clashes. Windows is not asked here (the engine holds the chords it registered, so a swap would
        look taken): the engine re-registers the saved keys itself while Rocket League runs
        (overlay.Overlay._check_bindings), and its pass decides "working" or "taken". All or nothing: one refused
        slot leaves config.yaml exactly as it was; only changed values are written, in one write; no engine restart;
        the answer never waits for a register pass.

        Answer: {"ok": bool, "slots": {slot: {"state", "reason", "value", "label"}}} for all six slots. The settings
        answer holds the same `slots` map, and `defaults` ({slot: value}: the values "Reset to defaults" sets).
        `value` is the stored form (a chord, a mouse button, a lobby.PADS name) or None when not set; a `value` and
        `defaults` may be passed back in. `label` is the shown name ("Ctrl+Shift+F8", "Mouse4", "Left stick press")
        or "Not set". `state` is one of exactly five:
          "refused"  this slot's pending value broke a rule or clashed; nothing was saved; `reason` is the refusal
          "not_set"  saved as not set
          "working"  a key Windows gave to Backpost at the engine's last pass, a mouse button or a set controller
                     button (both polled)
          "saved"    a key saved but not registered yet (the engine registers only while Rocket League runs);
                     `reason` hotkeys.SAVED_WAITING
          "taken"    a key saved but Windows gave it to another program; `reason` hotkeys.TAKEN
        `reason` is None for "not_set" and "working". In a refused call ("ok" False) every slot that is not "refused"
        answers its stored value and state, as before the call; a "refused" slot's value and label are the stored
        ones too. A slot name outside the six or a `pending` that is not a mapping refuses the call with no slot
        "refused" (nothing saved, the slots as stored); a config.yaml that does not load answers every slot "refused"
        with SETTINGS_TEXT_MISTAKE."""
        from backpost import app_settings, config, hotkeys, lobby
        with self._config_lock:  # Read, check and save as one step
            try:
                cfg = config.load(self._config)
                text = app_settings.read_text(self._config)
            except (OSError, config.ConfigError) as exc:
                warn("app", exc, "apply bindings read")
                return {"ok": False, "slots": {slot: {"state": "refused", "reason": SETTINGS_TEXT_MISTAKE,
                                                      "value": None, "label": hotkeys.NOT_SET}
                                               for slot in BINDING_SLOTS}}
            keys = {a: getattr(cfg, k) for a, k in hotkeys.CONFIG_KEYS.items()}
            pads = {k: getattr(cfg, k) for k in PAD_KEYS}
            if not isinstance(pending, dict) or set(pending) - set(BINDING_SLOTS):
                _say("app: bindings refused (unknown slot)" if isinstance(pending, dict)
                     else "app: bindings refused (not a mapping)")
                return {"ok": False, "slots": _binding_slots(keys, pads, _engine_states(keys))}
            refused, new_keys, new_pads = {}, dict(keys), dict(pads)
            for slot, value in pending.items():
                unset = value is None or value is False or str(value).strip() == "" or hotkeys.is_not_set(value)
                if slot in PAD_KEYS:
                    pad = lobby.DEFAULT_PAD if unset else lobby.normalize_pad(value)
                    if pad is None:
                        refused[slot] = lobby.BAD_PAD
                    else:
                        new_pads[slot] = pad
                    continue
                chord, problem = (hotkeys.OFF, None) if unset else hotkeys.normalize(value)
                if chord is None:
                    refused[slot] = problem
                else:
                    new_keys[slot] = chord
            broken = set(refused)  # a slot that broke a rule keeps its stored chord here: it clashes with nothing
            for slot in pending:  # keys and mouse buttons may not share a chord; controller buttons may
                if slot not in hotkeys.CONFIG_KEYS or slot in broken or hotkeys.is_not_set(new_keys[slot]):
                    continue
                for other, chord in new_keys.items():
                    if other != slot and other not in broken and hotkeys.same(chord, new_keys[slot]):
                        refused[slot] = hotkeys.CONFLICT.format(chord=hotkeys.shown(chord), what=hotkeys.WHAT[other])
                        break
            if refused:
                _say(f"app: bindings refused ({', '.join(sorted(refused))})")
                slots = _binding_slots(keys, pads, _engine_states(keys))
                for slot, reason in refused.items():
                    slots[slot] = {**slots[slot], "state": "refused", "reason": reason}
                return {"ok": False, "slots": slots}
            updates = {hotkeys.CONFIG_KEYS[a]: c for a, c in new_keys.items() if not hotkeys.same(c, keys[a])}
            updates.update({k: v for k, v in new_pads.items() if v != pads[k]})
            error = app_settings.save_text(self._config, app_settings.apply_form(text, updates)) if updates else None
        if error:
            _say(f"app: bindings not saved: {error}")
            slots = _binding_slots(keys, pads, _engine_states(keys))
            for slot in pending:
                slots[slot] = {**slots[slot], "state": "refused", "reason": error}
            return {"ok": False, "slots": slots}
        if updates:
            _say(f"app: bindings saved ({', '.join(sorted(updates))})")
        return {"ok": True, "slots": _binding_slots(new_keys, new_pads, _engine_states(new_keys))}

    # The Advanced tab left, and with it Api.config_text and Api.save_config_text: Help's "Open" and the
    # error bar's "Fix settings" open config.yaml in the player's editor (open_settings_file)

    def restart_watching(self):
        """Stop the engine (if running), then start it, off the UI thread. A save calls it by itself
        (_restart_when_free); no page calls it since the restart buttons left the pages."""
        def cycle():
            self._sup.stop(source="settings restart")
            self._sup.start(source="settings restart")

        threading.Thread(target=cycle, name="backpost-restart", daemon=True).start()
        return True

    def _saved_reply(self, why: str) -> dict:
        """The reply of a save that restarts watching (_restart_when_free): {ok, message: SAVED_NOTICE}, or, only
        while a live match holds the restart, {ok, message: SAVED_AFTER_MATCH, after_match: True} (the Settings row
        shows that sentence). A restart held by an update's install needs no word: the new version starts with the
        saved file."""
        if self._restart_when_free(why):
            return {"ok": True, "message": SAVED_NOTICE}
        with self._restart_lock:
            waiting = self._restart_waiting
        return {"ok": True, "message": SAVED_AFTER_MATCH, "after_match": True} if waiting else \
            {"ok": True, "message": SAVED_NOTICE}

    def _restart_when_free(self, why: str) -> bool:
        """Restart watching so the engine reads the saved change: now, or, while a match is live,
        once that match has ended (restart_if_due, called by the tray loop every few seconds). A later save while one
        waits joins it. True: watching restarted now."""
        with self._restart_lock:
            self._restart_due = why
        return self.restart_if_due()

    def restart_if_due(self) -> bool:
        """The waiting restart of watching (_restart_when_free) runs when no match is live. True: it ran now.
        While an update installs (its held stop) it waits: its start would run an engine during the install."""
        if self._root_if_due():
            return True
        with self._restart_lock:
            why = self._restart_due
        if why is None:
            return False
        if getattr(self._updater, "applying", False):
            return False
        if self._live_match():
            with self._restart_lock:
                say, self._restart_waiting = not self._restart_waiting, True
            if say:
                _app_log(self._sup, f"app: {why}; watching restarts when the match ends")
            return False
        with self._restart_lock:
            if self._restart_due is None:  # another thread ran it meanwhile
                return False
            self._restart_due, self._restart_waiting = None, False
        _app_log(self._sup, f"app: {why}; watching restarts")
        self.restart_watching()
        return True

    def _root_if_due(self) -> bool:
        """The data folder picked in Settings (choose_data_folder) applies with no restart of the app: the engine
        stops, Api, the log and the feed move to the folder (_rebind_root, as a held start's pick) and the engine starts
        there (no start while the user's Off stands). It waits while Rocket League runs or its state is unknown (a
        fresh check), while a match is live and while an update installs (the new version reads settings.json). It
        also does the waiting restart of watching: the new start reads the saved settings. True: the switch began."""
        with self._restart_lock:
            root = self._root_due
        if root is None or getattr(self._updater, "applying", False):
            return False
        if self._rl_state() is not False or self._live_match():
            with self._restart_lock:
                say, self._root_waiting = not self._root_waiting, True
            if say:
                _app_log(self._sup, f"app: data folder {root} applies when Rocket League is closed")
            return False
        with self._restart_lock:
            if self._root_due != root:  # another thread took it meanwhile
                return False
            self._root_due, self._root_waiting = None, False
            self._restart_due, self._restart_waiting = None, False

        def switch():
            self._sup.stop(source="data folder")  # as restart_watching
            self._rebind_root(root)
            self._latest_cache = self._live_pick = self._latest_game_cache = self._replay_count_cache = None
            self._sup.cwd = root
            self._sup.start(source="data folder")

        threading.Thread(target=switch, name="backpost-data-folder", daemon=True).start()
        return True

    def _rl_state(self):
        """Rocket League: True (runs), False (closed) or None (unknown), from a fresh process snapshot (the rule
        for an action that must not run beside the game)."""
        if self.rl_check is not None:
            return self.rl_check()
        from backpost import opener
        from backpost.app_engine import rl_state
        with opener.fresh_checks():
            return rl_state()

    def _live_match(self) -> bool:
        """self._match_live() as a bool; an error reads as live, so nothing restarts mid-match on a doubt."""
        try:
            return bool(self._match_live())
        except Exception as exc:
            warn("app", exc, "live match check", once="app-live-match-check")
            return True

    def _match_live_now(self) -> bool:
        """A match is live: the engine's Stats API link is up (status rl_connected) and the database (read-only)
        says a match is open (match_open). The link down reads as no match. A database that cannot be read while
        the link is up reads as live (_live_match's rule); so does one below this build's schema (db.schema_ready)."""
        if not self._sup.status().rl_connected:
            return False
        from backpost.db import connect_readonly, schema_ready
        con = connect_readonly(self._db_path(), timeout=0.5)  # Never migrates
        try:
            if not schema_ready(con):
                return True
            return match_open(con, self._clock())
        finally:
            con.close()

    def _engine_busy(self) -> str | None:
        """What the engine still does after Rocket League closed, so that an automatic update waits for it (at
        most UPDATE_BUSY_MAX_S): the engine starts or stops (a restart of watching), a run's close while it watches
        (an rl_sessions row 'playing', 'fetching' or 'analysing': the close fetch, its retries and the analysis) or a
        backup (backup.RUN_LOCK beside the database is held: the backup after a close, the start catch-up or the nightly
        task). None: nothing. Reads only; an unreadable state reads as busy (the cap ends that wait), and so does a
        database below this build's schema (db.schema_ready). Not on the bridge (a "_" name)."""
        from backpost import backup, lock
        from backpost.db import connect_readonly, schema_ready
        db_path = Path(self._db_path())
        state = self._sup.status().state
        if state in ("starting", "stopping"):  # a restart of watching runs: its start would come during the install
            return f"the engine is {state}"
        if state in ("watching", "restarting"):
            try:
                con = connect_readonly(db_path, timeout=0.5)  # Never migrates
                try:
                    if not schema_ready(con):
                        return "database schema below this build"
                    row = con.execute("SELECT state FROM rl_sessions WHERE state IN ('playing', 'fetching', "
                                      "'analysing') LIMIT 1").fetchone()
                finally:
                    con.close()
            except Exception as exc:
                warn("app", exc, "update: session state read", once="app-update-busy")
                return "session state unreadable"
            if row is not None:
                return f"a session {row[0]}"
        held = db_path.parent / backup.RUN_LOCK
        if held.is_file():  # the backup's lock file (never deleted once made); a free lock is taken and given back
            try:
                handle = lock.acquire(held)
                if handle is not None:
                    lock.release(handle)
            except OSError as exc:
                warn("app", exc, "update: backup lock read", once="app-update-backup-lock")
                return "backup state unreadable"
            if handle is None:
                return "a backup runs"
        return None

    def copy_diagnostics(self):
        """Settings' Copy diagnostics. The redacted zip (backpost/diagnostics.py) goes to Downloads and onto the
        clipboard as a file; nothing leaves the PC. {ok, path, text}. The page passes no folder (the bridge
        method takes no argument); tests call _copy_diagnostics."""
        return self._copy_diagnostics()

    def _diagnostics_names(self, cfg) -> list[str]:
        """Read-only display names for diagnostics redaction (config, Epic sign-in, live/replay roster).
        Never calls roster() or _take_signed_in(), so config.yaml and the engine stay untouched."""
        from backpost import diagnostics, epic, roster
        names: list[str] = []
        try:
            names.extend(diagnostics.config_and_local_names(self._config))
        except Exception as exc:
            warn("app", exc, "diagnostics: config names", once="app-diag-config-names")
        try:
            acct = epic.account()
            if isinstance(acct, dict):
                display = str(acct.get("display_name") or "").strip()
                if display:
                    names.append(display)
        except Exception as exc:
            warn("app", exc, "diagnostics: Epic account name", once="app-diag-epic-name")
        try:
            for player in self._roster_candidates(cfg):
                if not isinstance(player, dict):
                    continue
                name = str(player.get("name") or "").strip()
                if not name or name == player.get("id"):
                    continue
                if player.get("source") == roster.SIGNED_IN and name == "Epic account":
                    continue
                names.append(name)
        except Exception as exc:
            warn("app", exc, "diagnostics: roster names", once="app-diag-roster-names")
        return names

    def _copy_diagnostics(self, dest=None, copy=None):
        """copy_diagnostics with the zip's folder `dest` and the clipboard step `copy` (tests). Not on the bridge
        (pywebview leaves out names that start with "_")."""
        from backpost import app_settings, diagnostics, paths
        lines = [f"{item['label']}: {item['level']}: {item['text']}".rstrip() for item in self.checks()["items"]]
        cfg = self._cfg_or_none()
        home = Path.home()
        dest_dir = dest or diagnostics.downloads_dir()
        known_names = self._diagnostics_names(cfg)
        extra_roots: list[object] = [dest_dir]
        missing = frozen.missing_root()
        if missing is not None:
            extra_roots.append(missing)
        if cfg is not None:
            try:
                extra_roots.append(paths.demos_dir(cfg))
            except Exception as exc:
                warn("app", exc, "diagnostics: replay folder", once="app-diag-demos-dir")
        custom_roots = diagnostics.filter_custom_roots(extra_roots, home=home)
        try:
            path = diagnostics.build(dest_dir, state_dir=frozen.state_dir(),
                                     data_dir=self._sup.log_dir.parent, user_name=os.environ.get("USERNAME", ""),
                                     home=home, checks="\n".join(lines) + "\n", config_path=self._config,
                                     names=known_names, path_roots=custom_roots)
        except OSError as exc:
            self._sup._log(f"app: diagnostics zip failed: {type(exc).__name__}: {exc.strerror or exc}")
            return {"ok": False, "path": "", "text": app_settings.io_problem("save the diagnostics zip", exc)}
        problem = (copy or diagnostics.copy_file_to_clipboard)(path)
        self._sup._log(f"app: diagnostics saved: {path.name}" + (f"; not copied: {problem}" if problem else ""))
        if problem:
            return {"ok": True, "path": str(path),
                    "text": f"Saved to Downloads as {path.name}. It couldn't be copied: attach it from Downloads."}
        return {"ok": True, "path": str(path), "text": diagnostics.DONE_TEXT}

    # Data folder, Start with Windows, updates (design section 8).
    def data_folder(self):
        root = self._config.parent
        return {"path": str(root), "default": str(frozen.default_root(REPO)),
                "configured": frozen.configured_root() is not None}

    def open_folder(self, which="data"):
        """The one action of a database stop state. "data": the data folder (the database's folder); "backup": the
        newest backup folder whose copy passes its check (backup.newest_good); "logs": the engine log folder. Opens it
        in Explorer and nothing else: no file is copied, moved, written or deleted (except creating an absent logs
        folder). Refused under BACKPOST_NO_LAUNCH or a test run (rl_launch's guard). {"ok", "path"}."""
        from backpost import backup, config, rl_launch
        root = self._config.parent
        folder = root
        if which == "backup":
            try:
                folder = backup.newest_good(config.load(self._config), root=root)
            except Exception as exc:
                warn("app", exc, "backup folder look-up")
                folder = None
        elif which == "logs":
            folder = getattr(self._sup, "log_dir", None) or _logs_dir(root)
            if folder is None:
                _app_log(self._sup, "app: open folder (logs): no folder")
                return {"ok": False, "path": ""}
            if rl_launch.launch_disabled():
                return {"ok": False, "path": str(folder)}
            try:
                Path(folder).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                warn("app", exc, "logs folder create")
                return {"ok": False, "path": str(folder)}
        elif which != "data":
            return {"ok": False, "path": ""}
        if folder is None or not Path(folder).is_dir():
            _app_log(self._sup, f"app: open folder ({which}): no folder")
            return {"ok": False, "path": ""}
        if rl_launch.launch_disabled():
            return {"ok": False, "path": str(folder)}
        try:
            _open_path(str(folder))
        except OSError as exc:
            warn("app", exc, "open folder")
            return {"ok": False, "path": str(folder)}
        return {"ok": True, "path": str(folder)}

    def open_issues(self) -> dict:
        """Open the GitHub issue chooser in the default browser. Refused under BACKPOST_NO_LAUNCH or a test run."""
        from backpost import rl_launch, update_feed
        url = f"{update_feed.GITHUB_REPO}/issues/new/choose"
        if rl_launch.launch_disabled():
            return {"ok": False, "url": url}
        try:
            import webbrowser
            return {"ok": bool(webbrowser.open(url)), "url": url}
        except Exception as exc:
            warn("app", exc, "open issues")
            return {"ok": False, "url": url}

    def open_support(self) -> dict:
        """Settings' Help "Support Backpost": SUPPORT_URL in the default browser. Opens nothing while the address is
        empty or not https://, and under BACKPOST_NO_LAUNCH or a test run (as open_issues)."""
        from backpost import rl_launch
        url = _support_address()
        if not url or rl_launch.launch_disabled():
            return {"ok": False, "url": url}
        try:
            import webbrowser
            return {"ok": bool(webbrowser.open(url)), "url": url}
        except Exception as exc:
            warn("app", exc, "open support")
            return {"ok": False, "url": url}

    def open_settings_file(self):
        """Settings' "Settings as text" Open: config.yaml in the player's editor (_open_text). Writes
        nothing; a config.yaml that is not there yet is refused. Refused under BACKPOST_NO_LAUNCH or a test run, as
        open_folder. {"ok", "path"}."""
        return self._open_file(self._config, "settings file")

    def open_notices(self):
        """The third-party notices the release ships (THIRD_PARTY_NOTICES.md, _notices_path) in the
        player's editor. {"ok", "path"}."""
        return self._open_file(_notices_path(), "third-party notices")

    def _open_file(self, path, what: str) -> dict:
        from backpost import rl_launch
        path = Path(path)
        if not path.is_file():
            _app_log(self._sup, f"app: open {what}: no file")
            return {"ok": False, "path": ""}
        if rl_launch.launch_disabled():
            return {"ok": False, "path": str(path)}
        try:
            _open_text(str(path))
        except OSError as exc:
            warn("app", exc, f"open {what}")
            return {"ok": False, "path": str(path)}
        return {"ok": True, "path": str(path)}

    def choose_data_folder(self):
        """Settings' Change button: a folder dialog, then save_data_root; the new root applies on restart."""
        from backpost import app_settings
        window = getattr(self._app, "window", None)
        if window is None:
            return {"ok": False, "message": "No window"}
        import webview
        try:
            picked = window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(self._config.parent))
        except Exception as exc:
            _log_exc("folder dialog", exc)  # The raw error goes to the log only
            return {"ok": False, "message": "Couldn't open the folder picker. Try again."}
        if not picked:
            return {"ok": True, "message": "", "changed": False}
        folder = picked[0] if isinstance(picked, (list, tuple)) else picked
        error = app_settings.save_data_root(folder)
        if error:
            return {"ok": False, "message": error}
        chosen = Path(folder).resolve()
        if self._sup.status().state == "config_error":  # The held engine starts on the picked root
            self._rebind_root(chosen)  # Api, the log and the feed follow the engine there, no restart
            self._sup.cwd = chosen
            self._sup.start()
            return {"ok": True, "message": ROOT_APPLIED, "changed": True, "path": str(chosen)}
        with self._restart_lock:
            self._root_due, self._root_waiting = chosen, False
        if self._root_if_due():  # Rocket League is closed: the engine moves to the folder now
            return {"ok": True, "message": ROOT_APPLIED, "changed": True, "path": str(chosen)}
        return {"ok": True, "message": ROOT_NOTICE, "changed": True, "path": str(chosen)}

    def _rebind_root(self, root):
        """Point config.yaml, reports, the engine log and the update feed at data root `root` (the engine's new
        cwd). Moves, copies and deletes nothing: files already written under the old root stay where they are.
        Not on the bridge (no page calls it; pywebview leaves out names that start with "_")."""
        root = Path(root).resolve()
        old = self._config.parent
        self._config, self._reports = root / "config.yaml", root / "reports"
        self._sup.log_dir = _logs_dir(root)
        updater = self._updater
        if updater is not None and not os.environ.get("BACKPOST_UPDATE_FEED"):
            updater.feed = str(_data_dir(root) / "releases")  # As run() sets it
        with self._disk_lock:
            self._disk_at = None  # the next status() reads the new root's drive
        if old.resolve() != root:
            self._sup._log(f"app: data folder now {root} (was {old}); settings, reports and logs follow it")

    def disk_state(self):
        """{"low", "free_gb", "drive", "threshold_gb"} for the drive with the least free space
        of the data root's; read once per DISK_CHECK_S, else the cached answer. None when
        no drive could be read. One log line when the state flips (and one when the reads start failing)."""
        with self._disk_lock:
            now = time.monotonic()
            if self._disk_at is not None and now - self._disk_at < DISK_CHECK_S:
                return self._disk
            self._disk_at = now
            import shutil
            folders = [self._config.parent]
            least, errors = None, []
            for drive in dict.fromkeys(_drive_of(f) for f in folders):
                try:
                    free = shutil.disk_usage(drive + "\\").free / 1024 ** 3
                except Exception as exc:
                    warn("app", exc, f"free space of {drive}", once=f"disk-check-{drive}")
                    errors.append(f"{drive} {type(exc).__name__}: {exc}")
                    continue
                if least is None or free < least[0]:
                    least = (free, drive)
            if least is None:
                if not self._disk_failed:
                    self._sup._log("app: free space check failed: " + "; ".join(errors))
                self._disk_failed, self._disk = True, None
                return None
            self._disk_failed = False
            free, drive = least
            if not self._disk_low and free < LOW_DISK_GB:
                self._disk_low = True
                self._sup._log(f"app: low disk: {free:.1f} GB free on {drive} (below {LOW_DISK_GB} GB)")
            elif self._disk_low and free >= LOW_DISK_GB + LOW_DISK_MARGIN_GB:
                self._disk_low = False
                self._sup._log(f"app: disk space ok again: {free:.1f} GB free on {drive}")
            self._disk = {"low": self._disk_low, "free_gb": round(free, 1), "drive": drive,
                          "threshold_gb": LOW_DISK_GB}
            return self._disk

    def startup(self):
        from backpost import app_settings
        app_settings.startup_check_wait(STARTUP_CHECK_WAIT_S)  # The first-run card shows the made shortcut
        return {"available": frozen.is_frozen(), "enabled": app_settings.startup_enabled()}

    def set_startup(self, on):
        from backpost import app_settings
        if not frozen.is_frozen():
            return {"ok": False, "message": "Installed app only", "enabled": app_settings.startup_enabled()}
        error = app_settings.set_startup(bool(on))
        return {"ok": error is None, "message": error or "", "enabled": app_settings.startup_enabled()}

    # Settings > Replays: the built-in replay fetch's Epic sign-in (device code; tokens stay in backpost.epic).
    def replays_status(self):
        from backpost import app_settings, epic
        try:
            acct = epic.account()
        except Exception as exc:
            warn("app", exc, "Epic account", once="app-replays-epic")
            acct = None
        state = app_settings.replay_download_state()
        source = app_settings._guard("replay_source", app_settings.check_replay_source)
        with self._checks_lock:
            fetch = dict(getattr(self, "_fetch_state", {}) or {})
        name = (acct or {}).get("display_name") or (acct or {}).get("account_id", "")[:8]
        expired = state == "expired"  # The name stays, sign in again
        return {"signed_in": state == "on", "expired": expired, "replay_download": state, "name": name,
                "source": source.text, "source_level": source.level,
                "fetching": bool(fetch.get("running")), "fetch_message": fetch.get("message", ""),
                "last_fetch": self._last_fetch(), "account_warning": self._account_warning(acct),
                "count": self._replay_count(), "replays": self._replay_folder()}

    def _replay_folder_read(self):
        """(count, folder answer), cached 60 s. count: the *.replay count of the demos folder
        (app_settings.count_replays), None when the folder is missing or the config is unreadable. The folder answer
        Setup's Replays check row (app_settings.check_replays) as {"state", "level", "text"}, state
        "missing" (no folder), "empty" (no .replay in it) or "ok" (from the check's level); None when the config is
        unreadable."""
        from backpost import app_settings, config
        now = time.monotonic()
        cached = getattr(self, "_replay_count_cache", None)
        if cached and now - cached[0] < 60:
            return cached[1]
        try:
            cfg = config.load(self._config)
            documents = self._check_env()["documents"]
            count = app_settings.count_replays(cfg, documents)
            folder = app_settings._demos_folder(cfg, documents)
            check = app_settings.check_replays(folder)
            state = "missing" if not Path(folder).is_dir() else "ok" if check.level == "ok" else "empty"
            answer = {"state": state, "level": check.level, "text": check.text}
        except Exception as exc:
            warn("app", exc, "replay count", once="app-replay-count")
            count, answer = None, None
        self._replay_count_cache = (now, (count, answer))
        return count, answer

    def _replay_count(self):
        """The *.replay count of the demos folder (see _replay_folder_read); None when the folder is missing or the
        config is unreadable."""
        return self._replay_folder_read()[0]

    def _replay_folder(self):
        """The one answer for the replay folder that Setup's Replays row gives (missing and empty are
        both the quiet "empty" level), so Home and Setup read the same; None when the config is unreadable."""
        return self._replay_folder_read()[1]

    def _account_warning(self, acct):
        """The line under Settings' Replay download card when the signed-in Epic account is not an id of
        config.yaml's player_ids (its replays download, but Backpost saves the matches of the player_ids account);
        None when it is, when signed out, when the config is unreadable, and when no account is saved yet (a first
        sign-in: roster() takes the signed-in account at the next read)."""
        from backpost import config
        raw = str((acct or {}).get("account_id") or "").strip()
        if not raw:
            return None
        try:
            ids = {str(x).strip().lower() for x in (config.load(self._config).player_ids or [])}
        except Exception:  # silent: the engine reports a config error itself
            return None
        if not ids:
            return None
        account = raw if raw.startswith("Epic:") else f"Epic:{raw}"
        if account.lower() in ids:
            return None
        return f"This is not the account {brand.NAME} saves matches for."

    def _last_fetch(self):
        """The engine's last fetch from <data_dir>/logs/replay-fetch.json: {time "HH:MM", count,
        failed, error} or None (no file yet, unreadable, no valid config)."""
        import json
        from backpost import config, focus, replay_fetch
        try:
            path = Path(config.load(self._config).data_dir) / "logs" / replay_fetch.STATUS_NAME
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            warn("app", exc, "fetch status read", once="app-fetch-status")
            return None
        if not isinstance(data, dict):
            return None
        when = str(data.get("time") or "")
        local = focus.stored_local(when)  # The UTC stamp shows as the local clock
        return {"time": timeutil.clock_text(local) if local is not None else when, "count": int(data.get("count") or 0),
                "failed": int(data.get("failed") or 0), "error": data.get("error") or None,
                "table": data.get("table") or None}

    def replays_sign_in(self):
        """Start the device-code sign-in; opens Epic's page with the code in the default browser."""
        from backpost import epic
        try:
            info = epic.start_sign_in()
        except Exception as exc:
            _log_exc("Epic sign-in", exc)
            return {"ok": False, "message": "Epic sign-in failed. Try again."}
        url = info.get("verification_uri_complete") or ""
        self._epic_url = url
        self.replays_open_page()
        return {"ok": True, "user_code": info.get("user_code", ""), "url": url,
                "expires_in": info.get("expires_in", 0)}

    def replays_open_page(self):
        """Open Epic's device-code page (https only) in the default browser."""
        url = getattr(self, "_epic_url", "") or ""
        if not url.startswith("https://"):
            return False
        try:
            import webbrowser
            return bool(webbrowser.open(url))
        except Exception as exc:
            warn("app", exc, "browser open")
            return False

    # The browser sign-in through the Epic launcher client (long-lived; the password stays in the user's browser)
    def replays_browser_sign_in(self):
        """Open Epic's login page (epic.EGS_LOGIN_URL) in the default browser; after the login Epic's page shows the
        sign-in code the user pastes in Settings. Stops a device-code sign-in in progress."""
        from backpost import epic
        epic.cancel_sign_in()
        self._epic_url = epic.EGS_LOGIN_URL
        opened = self.replays_open_page()
        return {"ok": True, "opened": bool(opened), "url": epic.EGS_LOGIN_URL}

    def replays_sign_in_code(self, text=""):
        """Finish the browser sign-in with the pasted code or the JSON text of Epic's page (never logged)."""
        from backpost import epic
        try:
            out = epic.sign_in_with_code(text)
        except Exception as exc:
            _log_exc("Epic browser sign-in", exc)
            return {"status": "error", "message": "Epic sign-in failed. Try again or use the other way to sign in.",
                    "fallback": True}
        return out

    def replays_clipboard_code(self):
        """The sign-in code on the clipboard, read once when the window gets focus while Settings waits for the code:
        {"code": the code, or ""}. Only the parsed code leaves this method; the clipboard text is never logged."""
        from backpost import epic
        try:
            code = epic.parse_auth_code(_clipboard_text())
        except Exception as exc:
            warn("app", exc, "clipboard read")
            code = None
        return {"code": code or ""}

    def replays_sign_in_poll(self):
        from backpost import epic
        try:
            out = epic.poll_sign_in()
        except Exception as exc:
            _log_exc("Epic sign-in poll", exc)
            return {"status": "error", "message": "Epic sign-in failed. Try again."}
        return out

    def replays_sign_in_cancel(self):
        from backpost import epic
        epic.cancel_sign_in()
        return True

    def replays_sign_out(self):
        """The Epic sign-out. The engine restarts by itself after it (_restart_when_free, as pick_account: after
        the match while one is live; while Off it starts nothing); the reply asks the player for nothing."""
        from backpost import epic
        try:
            epic.sign_out()
        except Exception as exc:
            _log_exc("Epic sign-out", exc)
            return {"ok": False, "message": "Sign-out failed. Try again."}
        self._restart_when_free("signed out of Epic")
        return {"ok": True, "message": SIGNED_OUT}

    def replays_fetch_now(self):
        """One fetch on a background thread (owner-initiated); replays_status reports the result. Disabled
        under playback (no Epic/PsyNet call)."""
        from backpost import playback
        if playback.active():
            with self._checks_lock:
                self._fetch_state = {"running": False, "message": brand.DOWNLOAD_OFF}
            return False
        with self._checks_lock:
            state = getattr(self, "_fetch_state", None) or {}
            if state.get("running"):
                return False
            self._fetch_state = {"running": True, "message": brand.DOWNLOAD_RUNNING}
        threading.Thread(target=self._fetch_now, name="backpost-replay-fetch-now", daemon=True).start()
        return True

    def _fetch_now(self):
        from backpost import app_settings, config, replay_fetch
        lines = []
        try:
            cfg = config.load(self._config)
            folder = app_settings._demos_folder(cfg, self._check_env()["documents"])
            fetcher = replay_fetch.ReplayFetcher(cfg, folder, self._db_path(), log=lines.append)
            if not Path(folder).is_dir():
                # Make the folder as the timed fetch does (one level, only under an existing
                # TAGame folder); with no such parent say so with no path (the path goes to the log) and fetch nothing
                try:
                    fetcher._ensure_folder()
                except OSError as exc:
                    warn("app", exc, f"replay folder {folder}")
                for line in lines:
                    _say(f"app: {line}")
                lines.clear()
                if not Path(folder).is_dir():
                    _say(f"app: replay fetch: replay folder {folder} not found")
                    with self._checks_lock:
                        self._fetch_state = {"running": False, "message": REPLAY_FOLDER_NOT_FOUND_TEXT}
                    return
                self._replay_count_cache = None  # The new folder: Setup and Home read it at once
            n = fetcher.fetch_now()
            fetched = _downloaded(n)  # One verb, "download"
            failed = getattr(fetcher, "last_failed", 0) or 0
            if failed:  # "Downloaded 0 new replays" only when nothing failed
                reason = str(fetcher.last_error or "download failed")
                if not reason.startswith("Rocket League updated"):  # Raw error to the log only
                    _say(f"app: replay fetch failed: {reason}")
                    reason = "download failed"
                message = f"Could not download {failed} replay{'s' if failed != 1 else ''}: {reason}"
                if n > 0:
                    message = f"{fetched}; {message}"
            else:
                message = _fetch_text(fetcher, lines, fetched)
        except Exception as exc:
            _log_exc("replay fetch", exc)
            message = DOWNLOAD_FAILED_TEXT
        with self._checks_lock:
            self._fetch_state = {"running": False, "message": message}

    def update_status(self):
        u = self._updater
        from backpost import live
        return {"ready": bool(u and u.ready()), "version": u.version if u else None,
                "applying": bool(u and u.applying),
                "failed": bool(u and u.failed()),  # Its install failed in this run; no automatic try until a start
                # The last check or its download failed (until the next check): the sentence that replaces a
                # Check for updates note that said "downloading"
                "check_error": UPDATE_CHECK_FAILED_TEXT if (u and u.check_failed) else None,
                "running": live.coach_version()}  # The Setup card's Updates row

    def restart_to_update(self):
        if self._app is None or self._updater is None or not self._updater.ready():
            return False
        return self._app.restart_to_update()

    def check_updates(self) -> dict:
        """Run a synchronous update check (Settings > Help)."""
        if self._updater is None:
            if not frozen.is_frozen():
                return {"ok": True, "state": "dev", "message": "Updates are off when running from source."}
            return {"ok": True, "state": "none", "message": "No update source is configured."}
        return self._updater.check_now()

    def checks(self):
        from backpost import app_settings
        with self._checks_lock:
            done, running = dict(self._checks), self._checking
        items = []
        # A PC with only the Steam version gets the one rl_install row
        for name in ("rl_install",) if "rl_install" in done else app_settings.CHECK_NAMES:
            c = done.get(name)
            items.append({"name": name, "label": app_settings.CHECK_LABELS[name],
                          "level": c.level if c else ("checking" if running else "pending"),
                          "text": c.text if c else ("Checking\u2026" if running else ""),
                          "title": getattr(c, "title", "") if c else "",
                          "fix": getattr(c, "fix", "") if c else "",
                          "undo": bool(getattr(c, "undo", False)) if c else False})
        return {"running": running, "items": items,
                "problems": sum(1 for c in done.values() if c.level == "problem")}

    def _stats_ini_call(self, verb: str, fn) -> dict:
        """One Stats API ini change (stats_ini.enable or undo), one log line, then the checks again."""
        try:
            reply = fn(self._check_env()["documents"])
        except Exception as exc:
            _log_exc(f"stats api ini {verb}", exc)
            reply = {"ok": False, "text": "That didn't work. The log has details.", "result": "refused"}
        result = reply.get("result") or ("written" if reply.get("ok") else "refused")
        _say(f"app: stats api ini {result}" + ("" if reply.get("ok") else f": {reply.get('text', '')}"))
        self.run_checks()
        return {"ok": bool(reply.get("ok")), "text": str(reply.get("text") or "")}

    def stats_api_enable(self):
        """Setup's "Turn on for me": PacketSendRate and WebPort into TAStatsAPI.ini while Rocket League is closed."""
        from backpost import config, stats_ini
        try:
            port = config.load(self._config).stats_port
        except Exception as exc:  # the config check reports a broken config; the default port stands in
            warn("app", exc, "stats api config, default port 49124", once="app-stats-api-config")
            port = 49124
        return self._stats_ini_call("enable", lambda documents: stats_ini.enable(documents, port))

    def stats_api_undo(self):
        """Puts back what "Turn on" changed: Settings' Help "Restore" row (Setup has no Undo)."""
        from backpost import stats_ini
        return self._stats_ini_call("undo", stats_ini.undo)

    def run_checks(self):
        """Start the four read-only checks on a background thread (one run at a time); returns at once."""
        with self._checks_lock:
            if self._checking:
                return False
            self._checking = True
            self._checks = {}
        threading.Thread(target=self._run_checks, name="backpost-checks", daemon=True).start()
        return True

    def _run_checks(self):
        from backpost import app_settings

        def store(check):
            with self._checks_lock:
                self._checks[check.name] = check

        try:
            app_settings.run_checks(self._config, on_result=store, **self._check_env())
        except Exception as exc:
            _log_exc("checks", exc)
            store(app_settings.Check("config", "problem", f"The checks broke. {app_settings.CHECK_AGAIN}"))
        finally:
            with self._checks_lock:
                self._checking = False


UPDATE_CHECK_INTERVAL_S = 4 * 3600  # The running app re-checks the feed every 4 h
UPDATE_CHECK_FAILED_TEXT = "Couldn't check for updates. Try again later."  # A failed check, or its failed download
# An automatic install waits for the engine's session close or backup (Api._engine_busy) at most this long in a
# row; a run left in a close state can never hold an update back for good
UPDATE_BUSY_MAX_S = 600.0


class Updater:
    """Velopack updates (design section 8), frozen only. check() runs on a background thread: check, then
    download; a ready update only sets a flag the page polls (no popup, no focus). Each check picks its source
    with update_feed.choose (BACKPOST_UPDATE_FEED, else the local feed folder when it exists, else the public GitHub
    repo when set, else none), so a folder that appears later wins at the next check.
    Any error (no feed folder, not installed, network or download failure) is one app log line and no banner.
    The thread checks at start, then every UPDATE_CHECK_INTERVAL_S until `stopped` is set
    (run() sets it on exit); a found update downloads silently and sets ready as the start check does."""

    def __init__(self, feed=None, log=_say, env_feed=None):
        self.feed = str(feed if feed is not None else Path(_default_data_dir()) / "releases")  # UPDATE_FEED
        self.env_feed = env_feed or None  # BACKPOST_UPDATE_FEED as run() read it: always wins, never falls through
        self.log = log
        self.version: str | None = None
        self.applying = False
        # The version whose install failed in this run: it gets no automatic try again until the next app start
        # (Home's Restart to update still tries it)
        self.failed_version: str | None = None
        self._manager = None
        self._info = None
        self.checks = 0
        self.downloading: str | None = None  # The found version while its download runs (outside _lock)
        self.check_failed = False  # The last check or its download failed, until the next check (update_status)
        self._download_thread: threading.Thread | None = None  # A download that check_now started
        self._lock = threading.Lock()
        self.stopped = threading.Event()  # set by run() on exit: the re-check timer ends with the app

    def start(self) -> None:
        if frozen.is_frozen():
            threading.Thread(target=self._loop, name="backpost-update-check", daemon=True).start()

    def _loop(self) -> None:
        while True:
            if self._info is None and not self.applying:  # a downloaded update waits for Restart to update
                self.check()
            if self.stopped.wait(UPDATE_CHECK_INTERVAL_S):
                return

    def stop(self) -> None:
        self.stopped.set()

    def check(self) -> None:
        """The start and periodic check, on the update thread: the check, then the download, both here."""
        with self._lock:
            found = self._find_locked()
        if isinstance(found, tuple):
            self._download(*found)

    def _find_locked(self):
        """The check phase, under _lock: "ready", "downloading" (a download already runs), "up_to_date", "none",
        "error", or (manager, info) when a newer version is found; then self.downloading holds its version and
        the caller runs _download outside the lock. A found version that is ready or downloading is never checked
        or downloaded a second time."""
        from backpost import update_feed
        if self._info is not None:
            return "ready"
        if self.downloading is not None:
            return "downloading"
        self.check_failed = False
        self.checks += 1
        choice = update_feed.choose(self.env_feed, self.feed)
        self.log(f"app: update: check {self.checks} ({update_feed.describe(choice)})")
        try:
            kind, where = choice
            if kind == "none":
                return "none"
            if kind == "folder" and not Path(where).is_dir():  # only an BACKPOST_UPDATE_FEED folder gets here missing
                self.log(f"app: update feed {where} not found")
                return "none"
            import velopack
            token = None if (self.env_feed and str(self.env_feed).strip()) else ""
            manager = velopack.UpdateManager(update_feed.source(choice, token=token))
            info = manager.check_for_updates()
            if info is None:
                return "up_to_date"
            self.downloading = info.TargetFullRelease.Version
            return manager, info
        except Exception as exc:
            self.log(f"app: update check failed: {type(exc).__name__}: {update_feed.redact(str(exc))}")
            self.check_failed = True
            return "error"

    def _download(self, manager, info) -> None:
        """The download phase, outside _lock (a click answers while it runs). Ready, or one log line on failure and
        check_failed set; either way self.downloading ends (also on an error that is not an Exception)."""
        done = False
        try:
            manager.download_updates(info)
            done = True
        except Exception as exc:
            from backpost import update_feed
            self.log(f"app: update check failed: {type(exc).__name__}: {update_feed.redact(str(exc))}")
        finally:
            with self._lock:
                if done:
                    self._manager, self._info = manager, info
                    self.version = info.TargetFullRelease.Version
                else:
                    self.check_failed = True
                self.downloading = None
        if done:
            self.log(f"app: update {self.version} ready")

    def _downloading_answer(self) -> dict:
        return {"ok": True, "state": "downloading", "version": self.downloading,
                "message": f"Version {self.downloading} is downloading. The bar shows when it is ready."}

    def check_now(self) -> dict:
        """The manual update check (Settings > Help). It answers once the check answers: a found version downloads
        on its own thread (the bar shows when it is ready), and a click while a download runs answers at once.
        _lock serializes it with the periodic check; no download runs under _lock."""
        if not frozen.is_frozen():
            return {"ok": True, "state": "dev", "message": "Updates are off when running from source."}
        with self._lock:
            found = self._find_locked()
            if isinstance(found, tuple):
                self._download_thread = threading.Thread(target=self._download, args=found,
                                                         name="backpost-update-download", daemon=True)
                self._download_thread.start()
                found = "downloading"
            if found == "ready":
                return {"ok": True, "state": "ready", "version": self.version,
                        "message": f"Update {self.version} is ready. Restart to update."}
            if found == "downloading":
                return self._downloading_answer()
            if found == "up_to_date":
                return {"ok": True, "state": "up_to_date", "message": "You are on the latest version."}
            if found == "none":
                return {"ok": True, "state": "none", "message": "No update source is configured."}
            return {"ok": False, "state": "error", "message": UPDATE_CHECK_FAILED_TEXT}

    def ready(self) -> bool:
        return self._info is not None

    def failed(self) -> bool:
        """The downloaded version's install failed in this run (no automatic try until the next start)."""
        return self.failed_version is not None and self.failed_version == (self.version or "")

    def apply(self, restart_args=None) -> str | None:
        """Hand the downloaded update to Velopack's Update.exe, which waits for this process to exit, applies
        it and restarts the app (with `restart_args`, ["--tray"] keeps a window in the tray there). None when
        handed over, else the error (the current version keeps running)."""
        try:
            self._manager.wait_exit_then_apply_updates(self._info, silent=True, restart=True,
                                                       restart_args=restart_args)
            return None
        except Exception as exc:
            from backpost import update_feed
            return f"{type(exc).__name__}: {update_feed.redact(str(exc))}"


_EXIT_GUARD_LOCK = threading.Lock()


class _App:
    # The forced end of a hung quit. Off (None) unless run() sets os._exit, so no test process can exit;
    # a test sets a stand-in and shorter waits.
    hard_exit = None
    quit_force_seconds = QUIT_FORCE_SECONDS
    quit_outer_seconds = QUIT_OUTER_SECONDS
    _exit_guard: threading.Event | None = None

    def __init__(self, webview, pystray, supervisor, api):
        self.webview, self.pystray = webview, pystray
        self.sup, self.api = supervisor, api
        self.window = None
        self.icon = None
        self._window_icon = None  # keep the System.Drawing.Icon alive with the form
        self.closing_for_real = False
        self.notified = False
        self.quitting = threading.Event()
        self._quit_lock = threading.Lock()
        self.rl_check = None  # The Rocket League check of the install by itself (None: app_engine.rl_state)
        self.clock = time.monotonic  # The clock of the install's wait for the engine (UPDATE_BUSY_MAX_S)
        self._busy_since: float | None = None  # clock() when that wait began; None: the engine was not busy
        from backpost import config, display_scale
        self._display_scale: str | int = (
            config.display_scale_at(api._config)
            if getattr(api, "_config", None) is not None else display_scale.SCALE_AUTO
        )
        self._zoom_factor: float = 1.0
        self._placed: bool = False
        self._placing: bool = False
        self._scale_lock = threading.Lock()

    # Only user actions call these (tray clicks, the second-instance show, first launch).
    # open_session (Rocket League closed) is engine-driven: show_behind() + flash(), never show().
    def show(self, *_):
        win_format.refresh()  # A changed Windows time form shows once the window opens again
        if self.window is None or self.quitting.is_set():
            return
        self._page_wake()  # Before the form shows
        try:
            minimized = self._minimized()
            self.window.show()
            if minimized is not False:  # restore() sets Normal, so a maximized window is left as it is
                self.window.restore()
        except Exception as exc:
            warn("app", exc, "window show")
        self._page_shown(True)  # After the form shows; the page refreshes once and polls again
        self._foreground()

    def maximized(self) -> bool:
        """The title bar's maximize / restore control asks this."""
        native = getattr(self.window, "native", None)
        if native is None:
            return False
        try:
            return str(native.WindowState) == "Maximized"
        except Exception as exc:
            warn("app", exc, "window state")
            return False

    def _minimized(self):
        """True when the native window is minimized (WindowState or IsIconic), False when it is not,
        None when there is no native window to ask."""
        native = getattr(self.window, "native", None)
        if native is None:
            return None
        try:
            if str(native.WindowState) == "Minimized":
                return True
        except Exception as exc:
            warn("app", exc, "window state")
        if os.name != "nt":
            return False
        try:
            import ctypes
            user32 = ctypes.WinDLL("user32")  # own instance: argtypes stay local
            user32.IsIconic.argtypes = [ctypes.c_void_p]
            return bool(user32.IsIconic(ctypes.c_void_p(native.Handle.ToInt64())))
        except Exception as exc:
            warn("app", exc, "minimized check")
            return False

    def _foreground(self):
        """Raise and focus the window over a fullscreen Rocket League; the engine allowed it
        (AllowSetForegroundWindow with this app's pid, app._allow_foreground) before it sent the request. Windows
        only; failure ignored."""
        if os.name != "nt":
            return
        try:
            import ctypes
            native = getattr(self.window, "native", None)
            if native is None:
                return
            user32 = ctypes.WinDLL("user32")  # own instance: argtypes stay local
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            hwnd = ctypes.c_void_p(native.Handle.ToInt64())
            user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        except Exception as exc:
            warn("app", exc, "foreground")

    def _run_js(self, script):
        """pywebview's evaluate_js blocks until the GUI thread runs the script (and can stall with
        Rocket League fullscreen); run it on its own daemon thread so a request handler never waits on it."""
        window = self.window

        def run():
            try:
                window.evaluate_js(script)
            except Exception as exc:
                warn("app", exc, "page script", once="app-run-js")

        try:
            threading.Thread(target=run, name="backpost-app-js", daemon=True).start()
        except Exception as exc:
            warn("app", exc, "page script thread")

    def _latest(self) -> dict | None:
        """The tray's latest is Home's (Api.latest_report()['latest']), so both open one match."""
        try:
            return (self.api.latest_report() or {}).get("latest") or None
        except Exception as exc:
            warn("app", exc, "latest report")
            return None

    def open_latest(self, *_):
        latest = self._latest()
        if self.window is None or latest is None:
            return
        if latest.get("game_id") is not None:  # The app opens '#match/<id>'
            self._run_js(f"window.backpostOpenMatch && window.backpostOpenMatch({int(latest['game_id'])})")
        elif latest.get("match_guid"):  # a live-only latest match opens as the overlay's "live-<guid>" does
            from backpost.live import normalize_guid
            guid = normalize_guid(latest["match_guid"])
            if not guid.isalnum():
                return
            self._run_js(f"window.backpostOpenLive && window.backpostOpenLive({guid!r})")
        else:
            return
        self.show()

    def open_report(self, path):
        """An "open <game id>" request from the overlay (Ctrl+Shift+R, sent only after its
        phase gate): show the window on that match in Matches ('#match/<id>'), as
        open_latest does; anything else (a file path) is ignored. "live-<guid>" (a live-only match the
        debrief shows) opens that match through backpostOpenLive."""
        text = str(path).strip()
        if text.startswith("live-"):
            guid = text[len("live-"):]
            if self.window is None or not guid or not guid.isalnum():
                return
            self._run_js(f"window.backpostOpenLive && window.backpostOpenLive({guid!r})")
            self.show()
            return
        if self.window is None or not text.isdigit():
            return
        self._run_js(f"window.backpostOpenMatch && window.backpostOpenMatch({int(text)})")
        self.show()

    def session_signal(self, session_id, signed_in: bool = True):
        """The engine's one signal after Rocket League closed opens the Session page
        (open_session). The Windows toast it showed is retired; `signed_in` stays in the signal, unused."""
        self.open_session(session_id)

    def session_again(self, session_id):
        """Rocket League relaunched inside the close debounce: forget any prior front of this run so
        the later real close can bring the app forward again. Unknown or malformed run id is a no-op."""
        if isinstance(session_id, bool):
            return
        if isinstance(session_id, int):
            sid = session_id
        elif isinstance(session_id, str) and session_id.isdigit():
            sid = int(session_id)
        else:
            return
        fronted = getattr(self, "_fronted_runs", None)
        if fronted is not None:
            fronted.discard(sid)

    def open_session(self, session_id):
        """A "session <id>" request from the engine (Rocket League has closed): that run's Session
        page. The window is shown behind the current one and its taskbar button flashes (the fallback). Then the window
        comes to the front, once per Rocket League close, only when no full-screen app is in front
        (_fullscreen_in_front) and Rocket League no longer runs (opener.rl_up_or_unknown(fresh=True)); a refused
        foreground leaves the flash and does not record the run as fronted. _to_front raises the window to the top of
        the z-order first, so the owner sees the session even when Windows refuses the foreground (the foreground lock).
        A tray-hidden or minimized window is shown and restored by show_behind, as before (the session signal shows
        it)."""
        try:
            sid = int(session_id)
        except (TypeError, ValueError):  # silent: a bad session id is ignored
            return
        if self.window is None or self.quitting.is_set():
            return
        self._run_js(f"window.backpostOpenSession && window.backpostOpenSession({sid})")
        self.show_behind()
        self.flash()
        # The page is told it shows, so its polls start again (the status pill, the Session page's 2 s chain)
        # even when no visibilitychange reached it
        self._run_js("window.backpostHostShown && window.backpostHostShown(true)")
        self._log_line("app: session shown, flashing")
        fronted = getattr(self, "_fronted_runs", None)
        if fronted is None:
            fronted = self._fronted_runs = set()
        if sid in fronted:
            return
        if self._fullscreen_in_front():
            self._log_line("app: session shown, full-screen app in front, flash only")
            return
        from backpost import opener
        if opener.rl_up_or_unknown(fresh=True):  # Fresh snapshot; unknown counts as running
            self._log_line("app: session shown, Rocket League running, flash only")
            return
        got = self._to_front()
        if got == "front":
            fronted.add(sid)
            self._log_line("app: session shown, in front")
        elif got == "top":
            fronted.add(sid)
            self._log_line("app: session shown, on top")
        else:
            self._log_line("app: session shown, front refused, flash only")

    def _log_line(self, line):
        _say(line)
        log = getattr(self.sup, "_log", None)  # The windowed exe has no stdout: the engine log keeps these lines
        # Bound methods compare equal when bound to the same Supervisor, so _say already reached _log via the sink
        if log is not None and log != logutil.get_sink():
            log(line)

    def _fullscreen_in_front(self) -> bool:
        """The foreground window is another app's window that covers its whole monitor (a full-screen game or
        video). The desktop and the taskbar do not count; no foreground window is not full-screen. Unknown (off
        Windows, an error) counts as full-screen, so the app never jumps over something it cannot see."""
        if os.name != "nt":
            return True
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32")  # own instance: argtypes stay local
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return False
            native = getattr(self.window, "native", None)
            if native is not None and int(hwnd) == int(native.Handle.ToInt64()):
                return False  # Already in front
            name = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW(ctypes.c_void_p(hwnd), name, 64)
            if name.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                return False

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                            ("dwFlags", wintypes.DWORD)]
            rect = wintypes.RECT()
            user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
                return True
            user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, wintypes.DWORD]
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            monitor = user32.MonitorFromWindow(ctypes.c_void_p(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
            if not monitor or not user32.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
                return True
            m = info.rcMonitor
            return rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom
        except Exception as exc:
            warn("app", exc, "full-screen check")
            return True

    def _to_front(self) -> str | None:
        """Raise the (already shown, show_behind) window to the top of the z-order with a topmost toggle
        (SetWindowPos HWND_TOPMOST, then HWND_NOTOPMOST, both SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE: it ends
        above every normal window and does not stay always-on-top), then one SetForegroundWindow try. Windows'
        foreground lock refuses the last from a process without the foreground right (seen in replica runs);
        z-order is not locked. No input injection, no thread-input attach, nothing on the game's process
        (EAC). "front" when a foreground read confirms it, "top" when a z-order read (_on_top)
        confirms the window is the top visible normal window, else None (the caller logs "front refused, flash
        only" and the flash stays). Windows only; never raises."""
        if os.name != "nt":
            return None
        native = getattr(self.window, "native", None)
        if native is None:
            return None
        try:
            import ctypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)  # own instance: argtypes stay local
            user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            hwnd = int(native.Handle.ToInt64())
            flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
            got = []
            for after in (HWND_TOPMOST, HWND_NOTOPMOST):
                ok = user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(after), 0, 0, 0, 0, flags)
                got.append((after, ok, 0 if ok else ctypes.get_last_error()))
            fg = user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            if int(user32.GetForegroundWindow() or 0) == hwnd:
                return "front"
            if _on_top(user32, hwnd):
                return "top"
            self._log_line(f"app: front detail SetWindowPos {got} SetForegroundWindow {fg}")
            return None
        except Exception as exc:
            warn("app", exc, "window to front")
            return None

    def show_behind(self):
        """Make the window visible without activating it, through the native handle only:
        ShowWindow(SW_SHOWNOACTIVATE) shows a tray-hidden window and restores a minimized one without activation;
        a maximized window gets SW_SHOWNA (shown as it is, not activated) so it stays maximized. Never
        window.show() / restore() (pywebview's show() runs Form.Show() + Form.Activate(), winforms.py:494-497;
        restore() sets WindowState), never _foreground(). pywebview keeps no hidden flag (window.py:350-361 and
        winforms.py:491-497 only forward); WinForms' Visible follows the native WM_SHOWWINDOW. Windows only."""
        win_format.refresh()  # As show()
        if self.window is None or self.quitting.is_set():
            return
        native = getattr(self.window, "native", None)
        if os.name != "nt" or native is None:
            return
        self._page_wake()  # Before the form shows
        try:
            import ctypes
            user32 = ctypes.WinDLL("user32")  # own instance: argtypes stay local
            user32.IsZoomed.argtypes = [ctypes.c_void_p]
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            hwnd = ctypes.c_void_p(native.Handle.ToInt64())
            user32.ShowWindow(hwnd, 8 if user32.IsZoomed(hwnd) else 4)  # SW_SHOWNA if maximized, else SW_SHOWNOACTIVATE
        except Exception as exc:
            warn("app", exc, "window placement")
        self._page_shown(True)  # The page of a tray-hidden window starts again

    def draw_hidden(self):
        """The replica sandbox's "draw hidden" (acquire_or_signal hands it on only under BACKPOST_REPLICA=1): the page
        of the hidden --tray window resumes and draws while the form stays hidden, so the release check reads Home
        through the replica hook with no window on the screen. The control's own Visible cannot do it: WebView2 copies
        Control.Visible to its controller, and that reads false while the form is hidden; so the controller itself
        goes visible (document.hidden false, the shell draws). Never window.show(), restore(), ShowWindow or
        _foreground(), and never _page_shown(): the engine keeps hearing `hidden`. Every ask on a live window runs in
        full (one before WebView2 is up finds no controller; the check asks again) and leaves one engine log line; a
        fault is caught on the form's thread, so none crosses Invoke. A quitting app does nothing."""
        if self.window is None or self.quitting.is_set():
            return
        native = getattr(self.window, "native", None)
        if os.name != "nt" or native is None:
            self._nav_log("app: hidden draw: no window yet")
            return

        def failed(exc):
            self._nav_log(f"app: hidden draw failed ({type(exc).__name__}: {exc})")

        def apply():
            try:
                from backpost import webview_rest
                webview_rest.wake(native.webview, self._nav_log)  # Resume() and the Normal target, as before a show
                controller = self._page_controller(native.webview)
                if controller is None:
                    self._nav_log("app: hidden draw: WebView2 not up yet")
                    return
                controller.IsVisible = True
                self._nav_log("app: page drawn with the window hidden")
            except Exception as exc:
                failed(exc)

        try:
            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(apply))
            else:
                apply()
        except Exception as exc:  # The Invoke itself (a form that is gone)
            failed(exc)

    @staticmethod
    def _page_controller(view):
        """The WebView2 control's CoreWebView2Controller, None while WebView2 is not up. WinForms keeps it in a
        private field and hands out no property for it. LookupError when the control has no such field."""
        from System.Reflection import BindingFlags
        kind = view.GetType()
        while kind is not None:
            field = kind.GetField("_coreWebView2Controller", BindingFlags.Instance | BindingFlags.NonPublic)
            if field is not None:
                return field.GetValue(view)
            kind = kind.BaseType
        raise LookupError("the WebView2 control has no _coreWebView2Controller field")

    def flash(self):
        """Flash the taskbar button until the window gets focus: FlashWindowEx(FLASHW_TRAY |
        FLASHW_TIMERNOFG, uCount 0) on the native handle. Windows only; failure ignored."""
        native = getattr(self.window, "native", None)
        if os.name != "nt" or native is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                            ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]

            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), native.Handle.ToInt64(), 0x2 | 0xC, 0, 0)  # TRAY|TIMERNOFG
            ctypes.WinDLL("user32").FlashWindowEx(ctypes.byref(info))
        except Exception as exc:
            warn("app", exc, "taskbar flash")

    def quit(self, *_, source: str | None = None):
        """`source` (keyword only: pystray passes the icon and item positionally) names what asked: "tray", "quit
        message" (a tool, over the pipe); None reads "update" while an update is applying, else "unknown"."""
        with self._quit_lock:
            if self.quitting.is_set():
                return
            self.quitting.set()
        updater = getattr(getattr(self, "api", None), "_updater", None)
        updating = bool(getattr(updater, "applying", False))
        if source is None:
            source = "update" if updating else "unknown"
        self._quit_source = source
        # A relaunch from now on waits for this process to exit; during an update's quit it exits at once
        instance_quitting(UPDATING if updating else QUITTING)
        threading.Thread(target=self._quit, name="backpost-quit", daemon=True).start()  # the tray never hangs

    def _quit(self):
        """Each step is guarded: one that fails is logged and the next still runs. One that hangs is ended by the
        exit guard (QUIT_FORCE_SECONDS after the engine stop returned)."""
        source = getattr(self, "_quit_source", "unknown")
        engine_done = self._guard_exit(source)
        try:  # logged here, past the guard: a log that blocks or fails never strands the quit
            _app_log(self.sup, f"app: quit ({source})")
        except Exception as exc:
            warn("app", exc, "quit: log")
        if self.icon is not None:
            try:
                self.icon.title = f"{brand.NAME} - Quitting"
            except Exception as exc:
                warn("app", exc, "quit: tray title")
        try:
            self.sup.quit(QUIT_ENGINE_SECONDS)
            _app_log(self.sup, "app: quit step: engine stopped")
        except Exception as exc:
            warn("app", exc, "quit: engine stop")
        finally:
            if engine_done is not None:
                engine_done.set()
        if source != "update":  # An update restart keeps the journal's "next" entry (its marker)
            self._journal_at_quit()
        self.closing_for_real = True
        if self.icon is not None:
            try:
                self.icon.stop()
                _app_log(self.sup, "app: quit step: tray icon stopped")
            except Exception as exc:
                warn("app", exc, "quit: tray stop")
        if self.window is not None:
            try:
                self._save_rect()
            except Exception as exc:
                warn("app", exc, "quit: save window rect")
            try:
                self.window.destroy()
                _app_log(self.sup, "app: quit step: window closed")
            except Exception as exc:
                warn("app", exc, "quit: window destroy")

    def _journal_at_quit(self) -> None:
        """The journal's "next" entry ends with the app run; a session open now takes it first. Past the engine
        stop, inside the exit guard's wait; a fault is one warning line (clear_next_entry) and the quit goes on."""
        db_path = getattr(getattr(self, "api", None), "_db_path", None)
        if not callable(db_path):  # a shell with no bridge (tests): no database to clear
            return
        try:
            gone = clear_next_entry(db_path(), move=True)
            if gone:
                _app_log(self.sup, "app: quit step: journal next entry cleared")
        except Exception as exc:
            warn("app", exc, "quit: journal")

    def _guard_exit(self, source: str) -> threading.Event | None:
        """Arm the forced end once (None while hard_exit is off). The caller sets the returned event when
        the engine stop returned; the process then ends quit_force_seconds later, or at quit_outer_seconds from now
        when the engine stop never returns, whatever still hangs (the tray thread is not a daemon)."""
        hard_exit = self.hard_exit
        if hard_exit is None:
            return None
        with _EXIT_GUARD_LOCK:
            if self._exit_guard is not None:
                return self._exit_guard
            engine_done = self._exit_guard = threading.Event()
        threading.Thread(target=self._exit_watch, args=(engine_done, source, hard_exit), name="backpost-quit-guard",
                         daemon=True).start()
        return engine_done

    def _exit_watch(self, engine_done: threading.Event, source: str, hard_exit) -> None:
        start = time.monotonic()
        outer, force = self.quit_outer_seconds, self.quit_force_seconds
        stopped = engine_done.wait(outer)
        if stopped:
            left = min(force, outer - (time.monotonic() - start))
            if left > 0:
                threading.Event().wait(left)
        what = "after the engine stop" if stopped else "in the engine stop"
        line = f"app: quit ({source}) still hung {what} after {time.monotonic() - start:.0f} s; forced exit"
        # The supervisor's log takes its lock: a hung holder of that lock never holds the exit back
        writer = threading.Thread(target=_app_log, args=(self.sup, line), name="backpost-quit-guard-log", daemon=True)
        writer.start()
        writer.join(1.0)
        hard_exit(0)

    def restart_to_update(self, tray: bool = False, auto: bool = False):
        """Home's "Restart to update" and the install by itself (update_if_free, `auto`): the Quit path's stop (up
        to 30 s for digests) first, then the update; a failed hand-over restarts the engine and keeps this version
        running. `tray`: the new version starts in the tray (--tray), as a window in the tray expects."""
        updater = self.api._updater
        if self.quitting.is_set() or updater is None or updater.applying:
            return False
        updater.applying = True
        threading.Thread(target=self._update, args=(updater, tray, auto), name="backpost-update", daemon=True).start()
        return True

    def update_if_free(self) -> bool:
        """An update the Updater downloaded installs by itself, with no click, at a free moment
        (_install_blocker: Rocket League closed, no live match, the window in the tray, so the player who reads a
        match keeps the window) once the engine closes no session and runs no backup (_engine_wait). It starts in the
        tray again. A version whose install failed gets no second automatic try in this run (Updater.failed; Home's
        Restart to update still tries). The check and the download are the Updater's, unchanged. True: the install
        started (restart_to_update)."""
        api = self.api
        updater = getattr(api, "_updater", None)
        if updater is None or not updater.ready() or updater.applying or updater.failed() or self.quitting.is_set():
            return False
        if self._install_blocker() is not None:
            self._busy_since = None
            return False
        if self._engine_wait():
            return False
        _app_log(self.sup, f"app: update {updater.version or ''} installs now (Rocket League closed) and starts in "
                           f"the tray")
        return self.restart_to_update(tray=True, auto=True)

    def _rl_answer(self, fresh: bool = False):
        """The engine's Rocket League check: True (runs), False (closed) or None (unknown). `fresh`: a new process
        snapshot (opener.fresh_checks, the rule for the guard of an action that harms a running game)."""
        if self.rl_check is not None:  # a test injects it
            return self.rl_check()
        from backpost import opener
        from backpost.app_engine import rl_state
        if not fresh:
            return rl_state()
        with opener.fresh_checks():
            return rl_state()

    def _install_blocker(self, fresh: bool = False) -> str | None:
        """Why an automatic install waits now, else None: Rocket League runs (or its state is unknown), a match
        is live (Api._live_match), or the main window shows."""
        if self._rl_answer(fresh) is not False:
            return "Rocket League runs"
        if self.api._live_match():
            return "a match is live"
        if not self._window_hidden():
            return "the window is open"
        return None

    def _engine_wait(self) -> bool:
        """True while the install waits for the engine (Api._engine_busy: a session close or a backup), at most
        UPDATE_BUSY_MAX_S in a row by self.clock; after that the install goes on, with one log line."""
        busy = self.api._engine_busy()
        if busy is None:
            self._busy_since = None
            return False
        now = self.clock()
        if self._busy_since is None:
            self._busy_since = now
        if now - self._busy_since < UPDATE_BUSY_MAX_S:
            return True
        _app_log(self.sup, f"app: update waited {UPDATE_BUSY_MAX_S:.0f} s for the engine ({busy}); it installs now")
        self._busy_since = None
        return False

    def _update(self, updater, tray: bool = False, auto: bool = False):
        before = self.icon.title if self.icon is not None else None
        if self.icon is not None:
            self.icon.title = f"{brand.NAME} - Updating"
        self.sup.stop(30.0, hold=True)  # Held, so auto_resume never starts an engine during the update
        why = self._install_blocker(fresh=True) if auto else None  # The stop took up to 30 s; ask again
        if why is not None:  # The app never closes while Rocket League runs
            _app_log(self.sup, f"app: update {updater.version or ''} waits ({why})")
            self._update_ends(updater, before)
            return
        error = updater.apply(["--tray"]) if tray else updater.apply()
        if error:
            _app_log(self.sup, f"app: warning update not installed: {error}")  # This version runs on
            # no automatic try of this version again until the next start (Updater.failed)
            updater.failed_version = getattr(updater, "version", None) or ""
            self._update_ends(updater, before)
            return
        try:  # The next start keeps the journal's "next" entry
            write_update_marker(_inst_dir())
        except OSError as exc:
            warn("app", exc, "update marker write")
        self.quit()  # exit normally; Update.exe applies after this process is gone and restarts Backpost

    def _update_ends(self, updater, title) -> None:
        """No update this time: the engine starts again and the tray title comes back."""
        updater.applying = False
        self.sup.start()
        if self.icon is not None and title is not None:
            self.icon.title = title

    def _page_shown(self, shown):
        """The page does no work while the window is in the tray. Form.Hide() alone leaves the page's
        document.hidden false; the WebView2 control's Visible switches it (visibilitychange both ways, seen in a probe).
        So the control goes invisible before the form hides and visible after it shows; `shown` None follows the form
        (the hidden --tray start). Without a reachable control the page hears it through
        window.backpostHostShown(shown). The engine hears it too (Supervisor.window_shown, run() says the start's
        state): its database compaction waits while the window shows. A minimized window stays shown to the engine."""
        tell = getattr(getattr(self, "sup", None), "window_shown", None)  # A stand-in supervisor may lack it
        if callable(tell):
            tell(not self._window_hidden() if shown is None else bool(shown))
        native = getattr(self.window, "native", None) if self.window is not None else None
        if os.name != "nt" or native is None:
            return

        def apply():
            want = bool(shown)
            try:
                want = bool(native.Visible) if shown is None else bool(shown)
                if not want and getattr(native.webview, "ContainsFocus", False):
                    # A real-window probe showed it: WinForms hides a control that holds the focus by first
                    # selecting the next control (here the same WebView2) as the Tab key does; WebView2 keeps that
                    # "Next" and hands it to MoveFocus when the hide gives it the focus, so the first tab stop took a
                    # keyboard focus and showed its ring at the next activation. The focus leaves the window first
                    # (SetFocus(NULL)); the form's ActiveControl stays, so the next activation gives the page its own
                    # focus back (MoveFocus(Programmatic)).
                    try:
                        import ctypes
                        ctypes.WinDLL("user32").SetFocus(None)  # own instance: argtypes stay local
                    except Exception as exc:
                        warn("app", exc, "page focus", once="app-page-focus")
                native.webview.Visible = want
                if not want:  # The invisible page rests (low memory target, suspended)
                    from backpost import webview_rest
                    webview_rest.rest(native.webview, self._nav_log)
                return
            except Exception as exc:
                warn("app", exc, "page visibility", once="app-page-shown")
            self._run_js(f"window.backpostHostShown && window.backpostHostShown({'true' if want else 'false'})")

        try:
            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(apply))
            else:
                apply()
        except Exception as exc:
            warn("app", exc, "page visibility", once="app-page-shown-invoke")
            if shown is not None:
                self._run_js(f"window.backpostHostShown && window.backpostHostShown({'true' if shown else 'false'})")

    def _page_wake(self):
        """The resting page resumes (Normal memory target) before the form shows, so it comes back as it was."""
        native = getattr(self.window, "native", None) if self.window is not None else None
        if os.name != "nt" or native is None:
            return
        try:
            from backpost import webview_rest
            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(lambda: webview_rest.wake(native.webview, self._nav_log)))
            else:
                webview_rest.wake(native.webview, self._nav_log)
        except Exception as exc:
            warn("app", exc, "page wake", once="app-page-wake")

    def on_closing(self):
        if self.closing_for_real:
            return True
        self._save_rect()
        self._page_shown(False)  # Before the form hides, so the page stops its polls
        self.window.hide()
        if not self.notified and self.icon is not None:
            self.notified = True
            from backpost import app_settings
            if app_settings.tray_notice_due():  # Once per install, not once per start
                try:
                    self.icon.notify(HIDE_NOTICE, brand.NAME)
                    app_settings.mark_tray_notice_shown()
                except Exception as exc:
                    warn("app", exc, "tray notice")
        return False  # cancel: closing hides to the tray

    def has_latest(self, *_) -> bool | None:
        """Whether a latest match exists (stored game or counted live-only match), read cheaply without building
        Home's report or touching a -wal cache. Returns True/False, or None ("unknown") after logging on a
        database error; never raises into the tray thread."""
        api = getattr(self, "api", None)
        if api is None:
            return False
        try:
            db_path = Path(api._db_path())
            if not db_path.is_file():
                return False
            import sqlite3
            from backpost import db, journal, matches, stat_list
            timeout = getattr(api, "_read_timeout", journal.READ_TIMEOUT_S)
            con = db.connect_readonly(db_path, timeout=timeout)
            try:
                if not db.schema_ready(con):
                    return False
                try:
                    if con.execute("SELECT 1 FROM games LIMIT 1").fetchone() is not None:
                        return True
                except sqlite3.OperationalError as exc:
                    if not stat_list.is_missing_table(exc):
                        raise
                tracked = sorted(matches.tracked_playlists(api._cfg_or_none()))
                if not tracked:
                    return False
                marks = ",".join("?" * len(tracked))
                try:
                    row = con.execute(
                        "SELECT 1 FROM matches WHERE game_id IS NULL "
                        "AND match_guid IS NOT NULL AND match_guid != '' "
                        "AND ended_at IS NOT NULL AND ended_at != '' "
                        f"AND playlist IN ({marks}) "
                        "AND (outcome != 'abandoned' OR end_reason IS NOT NULL) LIMIT 1",
                        tracked,
                    ).fetchone()
                except sqlite3.OperationalError as exc:
                    if stat_list.is_missing_table(exc):
                        return False
                    if "no such column" not in str(exc).lower():
                        raise
                    row = con.execute(
                        "SELECT 1 FROM matches WHERE game_id IS NULL "
                        "AND match_guid IS NOT NULL AND match_guid != '' "
                        "AND ended_at IS NOT NULL AND ended_at != '' "
                        f"AND playlist IN ({marks}) "
                        "AND outcome != 'abandoned' LIMIT 1",
                        tracked,
                    ).fetchone()
                return row is not None
            finally:
                con.close()
        except Exception as exc:
            warn("app", exc, "latest match check", once="app-has-latest")
            return None

    def build_icon(self):
        from backpost import display_scale
        ps = self.pystray
        scale_items = [
            ps.MenuItem(
                TRAY_AUTO_SIZE,
                self._scale_action(display_scale.SCALE_AUTO),
                checked=lambda _item: self._scale_mode() == display_scale.SCALE_AUTO,
                radio=True,
            ),
            ps.Menu.SEPARATOR,
            *(
                ps.MenuItem(
                    f"{step}%",
                    self._scale_action(step),
                    checked=lambda _item, s=step: self._scale_mode() == s,
                    radio=True,
                )
                for step in display_scale.SCALE_STEPS
            ),
        ]
        # One On/Off item, the status chip's switch: "Turn off" while On, "Turn on" while Off. Two
        # items, one shown: each click does what its own words say, also on a menu drawn before the switch changed.
        menu = ps.Menu(
            ps.MenuItem(f"Open {brand.NAME}", self.show, default=True),
            ps.MenuItem(TRAY_OPEN_LATEST, self.open_latest, enabled=lambda _item: bool(self.has_latest())),
            ps.Menu.SEPARATOR,
            ps.MenuItem(TRAY_TURN_OFF, self.turn_off, visible=lambda _item: not self._off_now()),
            ps.MenuItem(TRAY_TURN_ON, self.turn_on, visible=lambda _item: self._off_now()),
            ps.Menu.SEPARATOR,
            ps.MenuItem(TRAY_DISPLAY_SCALE, ps.Menu(*scale_items)),
            ps.MenuItem(TRAY_RESET_POSITION, self.reset_app_position),
            ps.Menu.SEPARATOR,
            ps.MenuItem(f"Quit {brand.NAME}", lambda *_: self.quit(source="tray")),
        )
        self.icon = ps.Icon(brand.NAME, _tray_icon(), self._tray_title(), menu)
        return self.icon

    def _off_now(self) -> bool:
        """The user's Off stands (False when the supervisor cannot say)."""
        try:
            return bool(self.sup.is_off())
        except Exception as exc:
            warn("app", exc, "on/off state", once="app-on-off-state")
            return False

    def _tray_title(self) -> str:
        """The tray tooltip: "Backpost - <state>" in the app's words ("On", "Off"), never 'watcher'."""
        try:
            status = self.sup.status()
            api = getattr(self, "api", None)
            pill = None
            if api is not None and hasattr(api, "_pill_status"):
                from backpost import rl_launch
                pill = api._pill_status(status, rl_launch.rl_running())
            if pill is not None:
                label = pill["label"]
                if pill.get("reason") != "user_off":
                    label = TRAY_LABEL.get(status.state, label)
            else:
                label = TRAY_LABEL.get(status.state, status.label)
            return f"{brand.NAME} - {label}"
        except Exception as exc:
            warn("app", exc, "tray title", once="app-tray-title")
            return f"{brand.NAME} - {TRAY_STATUS_UNKNOWN}"

    def turn_off(self, *_):
        """The tray's Turn off item: the chip's switch (Api._switch), off the tray's thread (an Off waits for the
        engine's stop, up to 30 s). The tray loop's next pass shows the new item and title."""
        threading.Thread(target=self._tray_switch, args=(False,), name="backpost-turn-off", daemon=True).start()

    def turn_on(self, *_):
        """The tray's Turn on item (see turn_off)."""
        threading.Thread(target=self._tray_switch, args=(True,), name="backpost-turn-on", daemon=True).start()

    def _tray_switch(self, on: bool) -> None:
        """The tray item's thread: Api._switch; an error (an engine stop that raised) is one app log line."""
        try:
            self.api._switch(on, "tray")
        except Exception as exc:
            from backpost import logutil
            _app_log(self.sup, logutil.line("app", exc, f"tray {TRAY_TURN_ON if on else TRAY_TURN_OFF}"))

    def _scale_mode(self) -> str | int:
        """Current display scale setting ('auto' or step int); safe on _App.__new__ test doubles."""
        return getattr(self, "_display_scale", "auto")

    def _window_hwnd(self) -> int:
        """Native HWND when os.name == 'nt', window.native exists and Handle is non-zero; else 0."""
        if os.name != "nt":
            return 0
        native = getattr(getattr(self, "window", None), "native", None)
        if native is None:
            return 0
        handle = getattr(native, "Handle", None)
        if handle is None:
            return 0
        try:
            return int(handle.ToInt64())
        except Exception as exc:
            warn("app", exc, "window handle", once="app-window-hwnd")
            return 0

    def _run_on_ui(self, native, fn) -> None:
        """Run `fn` on the WinForms UI thread."""
        if getattr(native, "InvokeRequired", False):
            from System import Action
            native.Invoke(Action(fn))
        else:
            fn()

    def _game_in_front(self) -> bool:
        """True when Rocket League is running or a fullscreen app is in front."""
        from backpost import rl_launch
        try:
            if rl_launch.rl_running() is True:
                return True
        except Exception as exc:
            warn("app", exc, "Rocket League running check", once="app-rl-running")
        return bool(self._fullscreen_in_front())

    def _scale_action(self, value):
        return lambda *_args, v=value: self.set_display_scale(v)

    def set_display_scale(self, value, *_):
        """Pick 'auto' or a step from the Display scale submenu off the tray thread."""
        threading.Thread(target=self._run_tray_display_scale, args=(value,),
                         name="backpost-display-scale", daemon=True).start()

    def reset_app_position(self, *_):
        """Move the window back to the centered default on the primary monitor, off the tray thread."""
        threading.Thread(target=self._run_tray_reset_position,
                         name="backpost-reset-position", daemon=True).start()

    def _run_tray_display_scale(self, value) -> None:
        from backpost import display_scale
        label = TRAY_AUTO_SIZE if value == display_scale.SCALE_AUTO else f"{value}%"
        try:
            self._apply_display_scale(value)
        except Exception as exc:
            _app_log(self.sup, logutil.line("app", exc, f"tray {label}"))

    def _display_scale_lock(self) -> threading.Lock:
        lock = getattr(self, "_scale_lock", None)
        if lock is None:
            lock = self._scale_lock = threading.Lock()
        return lock

    def _apply_display_scale(self, value) -> None:
        with self._display_scale_lock():
            error = self.api._save_display_scale(value)
            if error:
                _app_log(self.sup, f"app: warning display scale not saved: {error}")
                return
            self._display_scale = value
        self._apply_zoom(resize=True)

    def _set_min_size(self, native, pct: int, work_w: int, work_h: int, dpi: int) -> None:
        from backpost import display_scale
        min_w, min_h = display_scale.target_min_size(pct, work_w, work_h, dpi)
        try:
            from System.Drawing import Size
            native.MinimumSize = Size(min_w, min_h)
        except ImportError as exc:
            logging.getLogger(__name__).debug("System.Drawing unavailable (%s); using tuple MinimumSize", exc)
            native.MinimumSize = (min_w, min_h)

    def _apply_zoom(self, *, resize: bool = True) -> None:
        """Apply the current display scale to WebView2 zoom, title bar, MinimumSize and (if normal) size."""
        hwnd = self._window_hwnd()
        if not hwnd:
            return
        native = self.window.native

        def apply():
            from backpost import display_scale
            try:
                work, dpi = display_scale.window_monitor_info(hwnd)
                work_w, work_h = work[2], work[3]
                pct = display_scale.effective_scale(self._scale_mode(), work_w, work_h, dpi)
                factor = pct / 100.0
                view = getattr(native, "webview", None)
                if view is not None:
                    if getattr(view, "CoreWebView2", None) is None and hasattr(
                            view, "CoreWebView2InitializationCompleted"):
                        done = [False]

                        def on_init(_sender=None, _args=None):
                            if done[0]:
                                return
                            done[0] = True
                            try:
                                view.ZoomFactor = getattr(self, "_zoom_factor", factor)
                            except Exception as exc:
                                warn("app", exc, "display scale zoom init")

                        view.CoreWebView2InitializationCompleted += on_init
                    else:
                        view.ZoomFactor = factor
                self._zoom_factor = factor
                tb = getattr(self, "_title_bar", None)
                if tb is not None:
                    tb.zoom_factor = factor
                self._set_min_size(native, pct, work_w, work_h, dpi)
                if resize:
                    import ctypes
                    from ctypes import wintypes
                    user32 = ctypes.WinDLL("user32")
                    if _window_is_normal(user32, hwnd):
                        rc = wintypes.RECT()
                        if isinstance(user32, ctypes.CDLL):
                            user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
                            user32.SetWindowPos.argtypes = [
                                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                            ]
                        if user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                            tw, th = display_scale.target_window_size(pct, work_w, work_h, dpi)
                            cx, cy, cw, ch = display_scale.clamp_rect_to_work((rc.left, rc.top, tw, th), work)
                            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, cx, cy, cw, ch,
                                                SWP_NOZORDER | SWP_NOACTIVATE)
            except Exception as exc:
                warn("app", exc, "display scale apply")

        try:
            self._run_on_ui(native, apply)
        except Exception as exc:
            warn("app", exc, "display scale invoke")

    def _run_tray_reset_position(self) -> None:
        try:
            self._reset_app_position()
        except Exception as exc:
            _app_log(self.sup, logutil.line("app", exc, f"tray {TRAY_RESET_POSITION}"))

    def _reset_app_position(self) -> None:
        from backpost import app_settings, display_scale, playback
        work, dpi = display_scale.primary_monitor_info()
        work_w, work_h = work[2], work[3]
        pct = display_scale.effective_scale(self._scale_mode(), work_w, work_h, dpi)
        rect = display_scale.default_primary_rect(work, dpi, pct)
        x, y, w, h = rect
        if not playback.active():
            app_settings.save_window_rect(rect)
        hwnd = self._window_hwnd()
        if hwnd:
            native = self.window.native
            if not self._game_in_front():
                def place():
                    import ctypes
                    user32 = ctypes.WinDLL("user32")
                    if not _window_is_normal(user32, hwnd):
                        _set_window_state_normal(native)
                    if isinstance(user32, ctypes.CDLL):
                        user32.SetWindowPos.argtypes = [
                            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                            ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                        ]
                    self._placing = True
                    try:
                        user32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
                    finally:
                        self._placing = False
                    user32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)

                try:
                    self._run_on_ui(native, place)
                except Exception as exc:
                    warn("app", exc, "reset app position")
                else:
                    self._apply_zoom(resize=False)
                    self.show()
            else:
                try:
                    import ctypes
                    user32 = ctypes.WinDLL("user32")
                    is_normal = _window_is_normal(user32, hwnd)
                except Exception as exc:
                    warn("app", exc, "reset app position state")
                    is_normal = False
                if is_normal:
                    def place_silent():
                        import ctypes
                        u32 = ctypes.WinDLL("user32")
                        if isinstance(u32, ctypes.CDLL):
                            u32.SetWindowPos.argtypes = [
                                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                            ]
                        self._placing = True
                        try:
                            u32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
                        finally:
                            self._placing = False
                        u32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)

                    try:
                        self._run_on_ui(native, place_silent)
                    except Exception as exc:
                        warn("app", exc, "reset app position")
                    else:
                        self._apply_zoom(resize=False)
        _app_log(self.sup, f"app: window position reset to {x},{y} {w}x{h} on primary monitor")

    def _place_window(self) -> None:
        """Place and scale the main window once at startup (called from on_shown)."""
        if getattr(self, "_placed", False):
            return
        hwnd = self._window_hwnd()
        if not hwnd:
            return
        self._placed = True
        from backpost import app_settings, display_scale, playback
        in_playback = playback.active()
        saved = None if in_playback else app_settings.load_window_rect()
        monitors = display_scale.all_monitor_work_rects() if saved is not None else []
        if saved is not None and monitors and display_scale.rect_on_monitors(saved, monitors):
            rect = saved
            used_saved = True
        else:
            off_screen = saved is not None and bool(monitors)
            if off_screen:
                _app_log(self.sup, "app: saved window position off-screen; reset to primary monitor")
            work, dpi = display_scale.primary_monitor_info()
            pct = display_scale.effective_scale(self._scale_mode(), work[2], work[3], dpi)
            rect = display_scale.default_primary_rect(work, dpi, pct)
            used_saved = False
            if off_screen and not in_playback:
                app_settings.save_window_rect(rect)
        x, y, w, h = rect
        native = self.window.native

        def move():
            import ctypes
            user32 = ctypes.WinDLL("user32")
            if isinstance(user32, ctypes.CDLL):
                user32.SetWindowPos.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                    ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                ]
            self._placing = True
            try:
                user32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
            finally:
                self._placing = False
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)

        try:
            self._run_on_ui(native, move)
        except Exception as exc:
            warn("app", exc, "window placement at startup")
            return
        self._apply_zoom(resize=not used_saved)

    def _save_rect(self) -> None:
        """Persist the current normal window rect to window.json (skipped in playback or non-real windows)."""
        hwnd = self._window_hwnd()
        if not hwnd:
            return
        from backpost import app_settings, playback
        if playback.active():
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32")
            if not _window_is_normal(user32, hwnd):
                return
            rc = wintypes.RECT()
            if isinstance(user32, ctypes.CDLL):
                user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                return
            w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
            if w > 0 and h > 0:
                app_settings.save_window_rect((int(rc.left), int(rc.top), w, h))
        except Exception as exc:
            warn("app", exc, "save window rect")

    def _reload_window_icons(self, native, dpi: int) -> None:
        """Reload DPI-matched taskbar and title-bar icons after a monitor DPI change."""
        path = ICONS / "backpost.ico"
        if os.name != "nt" or not path.is_file():
            return
        try:
            import ctypes
            from System.Drawing import Icon, Size
            user32 = ctypes.WinDLL("user32")
            hwnd = ctypes.c_void_p(native.Handle.ToInt64())
            use_dpi = dpi if dpi and dpi > 0 else (user32.GetDpiForWindow(hwnd) or 96)
            get_metric = getattr(user32, "GetSystemMetricsForDpi", None)
            if get_metric is not None:
                small = get_metric(49, use_dpi)
                big = get_metric(11, use_dpi)
            else:
                small, big = user32.GetSystemMetrics(49), user32.GetSystemMetrics(11)
            big_icon = Icon(str(path), Size(big, big))
            small_icon = Icon(str(path), Size(small, small))
            native.ShowIcon = True
            native.Icon = big_icon
            if isinstance(user32, ctypes.CDLL):
                user32.SendMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p)
            user32.SendMessageW(hwnd, 0x0080, 0, ctypes.c_void_p(small_icon.Handle.ToInt64()))
            self._window_icon = (big_icon, small_icon)
        except Exception as exc:
            warn("app", exc, "window icon reload", once="app-window-icon-dpi")

    def _on_dpi_changed(self, new_dpi: int) -> None:
        """Handle WM_DPICHANGED: reload DPI icons, update Auto-size zoom or step MinimumSize."""
        hwnd = self._window_hwnd()
        if not hwnd:
            return
        native = self.window.native
        self._reload_window_icons(native, new_dpi)
        from backpost import display_scale
        work, mon_dpi = display_scale.window_monitor_info(hwnd)
        work_w, work_h = work[2], work[3]
        dpi = new_dpi if new_dpi and new_dpi > 0 else mon_dpi
        mode = self._scale_mode()
        if mode == display_scale.SCALE_AUTO:
            pct = display_scale.auto_scale(work_w, work_h, dpi)
            if not getattr(self, "_placing", False) and abs(pct / 100.0 - getattr(self, "_zoom_factor", 1.0)) > 1e-6:
                self._apply_zoom(resize=True)
            else:
                self._set_min_size(native, pct, work_w, work_h, dpi)
        else:
            self._set_min_size(native, int(mode), work_w, work_h, dpi)

    def on_shown(self):
        """WinForms owns the title bar/taskbar icon; pywebview's icon= is not used on Windows. Also
        hooks the session end on the form (after pywebview's own FormClosing handler). Installs the
        drawn title bar's window-proc hook (caption dropped, native frame kept)."""
        win_format.refresh()  # As show()
        self._hook_session_end()
        self._hook_title_bar()
        self._lock_navigation()
        self._page_shown(None)  # A --tray start's hidden form hides its page too
        self._place_window()
        try:
            path = ICONS / "backpost.ico"
            if os.name != "nt" or self.window is None or not path.is_file():
                return
            native = self.window.native
            if native is None:
                return

            def assign():
                self._reload_window_icons(native, 0)

            # pywebview dispatches shown handlers off the WinForms UI thread.
            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(assign))
            else:
                assign()
        except Exception as exc:  # missing asset/backend/.NET support must never prevent startup
            warn("app", exc, "window icon")

    def _lock_navigation(self):
        """The window stays on app.html. A top-level navigation to anything else is cancelled (any
        fragment of app.html stays allowed: '#match/<id>' is the app's own route), every frame navigation is
        cancelled (the page has no frame), and a new-window request is marked handled and opens nothing (run() also
        turns off pywebview's open-in-the-browser). Each block logs one line (NAV_LOG_MAX per process). The handlers
        are added on the form's thread: WebView2 refuses its CoreWebView2 on any other (backpost/debriefwin.py
        _lock_navigation). Before WebView2 is up the hookup waits for its initialisation. Best effort: a failing
        hookup logs one line and the page's content security policy still stands."""
        native = getattr(self.window, "native", None) if self.window is not None else None
        if os.name != "nt" or native is None or getattr(self, "_nav_locked", False):
            return
        self._nav_locked = True
        from backpost.debriefwin import same_page
        page = HTML.as_uri()

        def starting(sender, args):
            uri = str(args.Uri)
            if not same_page(uri, page):
                args.Cancel = True
                self._nav_blocked("navigation", uri)

        def frame(sender, args):
            args.Cancel = True
            self._nav_blocked("frame", str(args.Uri))

        def new_window(sender, args):
            args.Handled = True
            self._nav_blocked("new window", str(args.Uri))

        try:
            view = native.webview

            def attach(sender=None, args=None):
                try:
                    core = view.CoreWebView2  # read on the form's thread
                    if core is None:
                        return
                    core.NavigationStarting += starting
                    core.FrameNavigationStarting += frame
                    core.NewWindowRequested += new_window
                    self._nav_log("app: navigation lock on")
                except Exception as exc:
                    self._nav_log(f"app: navigation lock unavailable: {type(exc).__name__}")

            def hook():
                if view.CoreWebView2 is not None:
                    attach()
                else:
                    view.CoreWebView2InitializationCompleted += attach

            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(hook))
            else:
                hook()
        except Exception as exc:
            self._nav_log(f"app: navigation lock unavailable: {type(exc).__name__}")

    def _nav_log(self, line):
        """The engine log (<data_dir>\\logs\\engine-<date>.txt) when the supervisor has one, else stdout."""
        log = getattr(self.sup, "_log", None)
        try:
            log(line) if callable(log) else print(line, flush=True)
        except Exception as exc:
            warn("app", exc, "navigation log")

    def _nav_blocked(self, kind, uri):
        """One line per blocked navigation, NAV_LOG_MAX per process, the target without its query or fragment."""
        from backpost.debriefwin import NAV_LOG_MAX
        count = self.__dict__.get("_nav_logged", 0)
        if count >= NAV_LOG_MAX:
            return
        self._nav_logged = count + 1
        target = str(uri).split("#", 1)[0].split("?", 1)[0][:120]
        self._nav_log(f"app: navigation blocked ({kind}): {target}")

    def _hook_title_bar(self):
        """Keep the native frame (resize borders, Snap, DPI) and drop only the caption. The hook
        runs on the form's UI thread; any failure leaves the plain native frame."""
        native = getattr(self.window, "native", None) if self.window is not None else None
        if os.name != "nt" or native is None or getattr(self, "_title_bar", None) is not None:
            return
        try:
            def install():
                self._title_bar = _TitleBar(
                    native,
                    on_dpi_changed=self._on_dpi_changed,
                    on_exit_size_move=self._save_rect,
                    skip_suggested=lambda: getattr(self, "_placing", False),
                )
                self._title_bar.zoom_factor = getattr(self, "_zoom_factor", 1.0)

            if native.InvokeRequired:
                from System import Action
                native.Invoke(Action(install))
            else:
                install()
        except Exception as exc:
            warn("app", exc, "title bar hook")
            self._title_bar = None
            return
        _enable_drag_regions(native)

    def _hook_session_end(self):
        """pywebview cancels every FormClosing whose on_closing returns False, and a cancelled
        close answers WM_QUERYENDSESSION 0: the app vetoed Windows restarts. This handler runs after pywebview's;
        on CloseReason.WindowsShutDown it lets the close happen and stops the engine with a short timeout."""
        native = getattr(self.window, "native", None) if self.window is not None else None
        if os.name != "nt" or native is None or getattr(self, "_session_hooked", False):
            return
        try:
            def closing(sender, args):
                try:
                    if str(args.CloseReason) != "WindowsShutDown":
                        return
                    args.Cancel = False
                    self.session_end()
                except Exception as exc:
                    warn("app", exc, "session-end close")

            native.FormClosing += closing
            self._session_closing = closing  # keep the delegate's target alive with the form
            self._session_hooked = True
        except Exception as exc:  # no .NET form (tests, other backends): Windows sessions only
            warn("app", exc, "session-end hook")

    def session_end(self):
        """Windows is shutting down, restarting or signing out: close for real, never veto, never relaunch the
        engine, and stop it within SESSION_END_SECONDS (off the UI thread, so the answer to Windows is at once)."""
        self.closing_for_real = True
        if self.quitting.is_set():
            ending = getattr(self.sup, "session_ending", None)
            if ending is not None:
                ending.set()
            return
        self.quitting.set()
        instance_quitting()

        def stop():
            ending = getattr(self.sup, "session_ending", None)
            if ending is not None:
                ending.set()
            try:
                self.sup.quit(SESSION_END_SECONDS)
            except Exception as exc:
                warn("app", exc, "supervisor quit")
            if self.icon is not None:
                try:
                    self.icon.stop()
                except Exception as exc:
                    warn("app", exc, "tray stop")

        threading.Thread(target=stop, name="backpost-session-end", daemon=True).start()

    def watch_tooltip(self):
        """Keep the tooltip and menu current; never touches the window. The menu is rebuilt only when what it
        shows changes (Open latest match enabled; the On/Off item) and never while it is open: pystray's
        update_menu destroys the menu handle that an open popup tracks (pystray/_win32.py:99-111), and the
        rebuild every 2 s left an open tray menu on a destroyed handle.
        Every TRAY_POLL_S while the window shows or the last pass saw a change, else every TRAY_IDLE_POLL_S (the
        supervisor has no change event to wait on; a click on the tray reads the menu state itself). The title is
        set only when its text changes."""
        shown = None
        title_set = None
        wait = TRAY_POLL_S
        while not self.quitting.wait(wait):
            changed = False
            try:
                # A user pause ends when Rocket League starts; any other unheld pause after STRAY_PAUSE_S
                auto = getattr(self.sup, "auto_resume", None)
                if auto is not None and auto():
                    changed = True
                title = self._tray_title()
                if title != title_set:
                    self.icon.title = title
                    title_set, changed = title, True
                state = (bool(self.has_latest()), self._off_now(), self._scale_mode())  # Switch + display scale
                if state != shown:
                    changed = True
                    if not self._tray_menu_open():
                        self.icon.update_menu()
                        shown = state
            except Exception as exc:
                warn("app", exc, "tray tooltip", once="app-tray-tooltip")
                changed = True  # keep the short step until a pass works
            if self._free_moment_pass():
                changed = True
            wait = TRAY_POLL_S if changed or not self._window_hidden() else TRAY_IDLE_POLL_S

    def _free_moment_pass(self) -> bool:
        """One pass of the tray loop: a saved change that waits for the live match's end
        restarts watching (Api.restart_if_due); a downloaded update installs while Rocket League is closed
        (update_if_free). True when either started; a pass that restarted watching leaves the update to a later pass.
        A failure is one log line; the tray loop goes on."""
        api = getattr(self, "api", None)
        if api is None:
            return False
        try:
            if api.restart_if_due():
                return True
            return bool(self.update_if_free())
        except Exception as exc:
            warn("app", exc, "restart or update pass", once="app-free-moment")
            return False

    def _window_hidden(self) -> bool:
        """The main window is in the tray (its form is not Visible). No window yet (a --tray start before the
        form exists) counts as hidden; an unreadable state counts as shown (the short step)."""
        window = getattr(self, "window", None)
        if window is None:
            return True
        native = getattr(window, "native", None)
        if native is None:
            return False
        try:
            return not bool(native.Visible)
        except Exception as exc:
            warn("app", exc, "window visible state", once="app-window-visible")
            return False

    def _tray_menu_open(self) -> bool:
        """The tray icon's thread is in a popup menu (GetGUIThreadInfo flags GUI_INMENUMODE |
        GUI_POPUPMENUMODE on pystray's icon thread). Off Windows, with no icon thread or on an error: False."""
        thread = getattr(self.icon, "_thread", None)
        tid = getattr(thread, "native_id", None)
        if os.name != "nt" or not tid:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class GUITHREADINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                            ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND),
                            ("hwndMenuOwner", wintypes.HWND), ("hwndMoveSize", wintypes.HWND),
                            ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]
            user32 = ctypes.WinDLL("user32")  # own instance: argtypes stay local
            user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
            info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
            if not user32.GetGUIThreadInfo(tid, ctypes.byref(info)):
                return False
            return bool(info.flags & (0x4 | 0x10))  # GUI_INMENUMODE | GUI_POPUPMENUMODE
        except Exception as exc:
            warn("app", exc, "tray menu state", once="app-tray-menu-state")
            return False


class _TitleBar:
    """A comctl32 window subclass on the WinForms form. WM_NCCALCSIZE keeps the side and
    bottom frame and moves the client top up to the window top (the frame thickness when maximized, so the client
    stays in the work area); WM_NCHITTEST answers HTCAPTION over the 32 px bar outside its three 44 px control cells
    (native drag, double-click maximize, Snap), HTTOP on the top resize strip, HTCLIENT elsewhere;
    DwmExtendFrameIntoClientArea keeps the DWM shadow and border. The ctypes callback lives as long as this object.
    The top resize band (SM_CYSIZEFRAME + SM_CXPADDEDBORDER at the window's DPI) answers HTTOP, with
    HTTOPLEFT / HTTOPRIGHT at its corners, while not maximized; the form keeps a top Padding of that band so the page
    (and its app-region: drag bar) starts below it and the form itself gets the band's hit test."""

    HTCLIENT, HTCAPTION, HTTOP, HTTOPLEFT, HTTOPRIGHT = 1, 2, 12, 13, 14
    WM_SIZE, WM_NCCALCSIZE, WM_NCHITTEST, WM_NCDESTROY = 0x0005, 0x0083, 0x0084, 0x0082
    WM_EXITSIZEMOVE, WM_DPICHANGED = 0x0232, 0x02E0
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
        u.GetClientRect.argtypes = [vp, ctypes.POINTER(wintypes.RECT)]
        u.SetWindowPos.argtypes = [vp, vp, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]

        class MARGINS(ctypes.Structure):
            _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]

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


class IcoImage:
    """The tray image without Pillow (Pillow left the frozen build). pystray's Windows backend uses its icon only
    through image.save(file, format="ICO") into a temporary file that it then loads with LoadImage
    (pystray/_util serialized_image, _win32._assert_icon_handle), so this object holds the bytes of an .ico file and
    writes them on save."""

    def __init__(self, data: bytes):
        if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00" or int.from_bytes(data[4:6], "little") < 1:
            raise ValueError("not an icon file (no ICONDIR header with at least one image)")
        self.data = data

    def save(self, fp, format=None, **_params):
        """Write the icon bytes; only ICO (the format pystray's Windows backend asks for)."""
        if format is not None and str(format).upper() != "ICO":
            raise ValueError(f"IcoImage holds an .ico file; it cannot save as {format}")
        if isinstance(fp, (str, os.PathLike)):
            Path(fp).write_bytes(self.data)
        else:
            fp.write(self.data)


def _tray_icon(path: Path | None = None) -> IcoImage:
    """The tray icon: the shipped logo .ico (16 to 256 px frames; LoadImage takes the frame for the tray's size).
    A missing or broken file logs a warning and gives the placeholder, so the app still starts."""
    path = ICONS / "backpost.ico" if path is None else path
    try:
        return IcoImage(path.read_bytes())
    except (OSError, ValueError) as exc:
        warn("app", exc, "tray icon")
        return _placeholder_icon()


def _set_app_id():
    """Give Windows a stable taskbar identity before creating any UI."""
    if os.name != "nt":
        return
    try:
        import ctypes
        set_id = ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID
        set_id.argtypes = [ctypes.c_wchar_p]
        set_id.restype = ctypes.c_long
        set_id(f"{brand.NAME}.App")
    except Exception as exc:
        warn("app", exc, "app id")


def _placeholder_icon(size: int = 32) -> IcoImage:
    """The fallback tray icon, built without Pillow: one size x size 32-bit BMP frame, a #0d1117 square with a
    2 px white border (so it shows on a dark or a light taskbar)."""
    dark, white = bytes((0x17, 0x11, 0x0D, 0xFF)), bytes((0xFF, 0xFF, 0xFF, 0xFF))  # BGRA
    rows = []
    for y in range(size):  # bottom-up rows; the square is symmetric, so the order does not show
        edge_row = y < 2 or y >= size - 2
        rows.append(b"".join(white if edge_row or x < 2 or x >= size - 2 else dark for x in range(size)))
    pixels = b"".join(rows)
    mask = bytes(((size + 31) // 32) * 4 * size)  # AND mask: all opaque (the alpha channel decides)
    header = (40).to_bytes(4, "little") + size.to_bytes(4, "little") + (2 * size).to_bytes(4, "little") \
        + (1).to_bytes(2, "little") + (32).to_bytes(2, "little") + bytes(24)
    image = header + pixels + mask
    entry = bytes((size % 256, size % 256, 0, 0)) + (1).to_bytes(2, "little") + (32).to_bytes(2, "little") \
        + len(image).to_bytes(4, "little") + (6 + 16).to_bytes(4, "little")
    return IcoImage(b"\x00\x00\x01\x00" + (1).to_bytes(2, "little") + entry + image)


def _default_backup() -> str:
    """The backup folder the engine uses when backup_dir is empty, for the Settings
    hint and placeholder (the legacy OneDrive folder while it exists, else the new one); "" on an error."""
    try:
        from backpost import backup
        return str(backup.default_dir())
    except Exception as exc:
        warn("app", exc, "default backup folder")
        return ""


def _launch_startup_check(log) -> bool:
    """The Start with Windows check (app_settings.ensure_startup: the stored choice, on by default) in the
    background at each start. Frozen only; never under playback. In the replica sandbox only when its APPDATA
    is the sandbox's (app_settings.startup_isolated), never the user's real Startup folder. True when started."""
    from backpost import app_settings, playback
    if not frozen.is_frozen() or playback.active():
        return False
    if os.environ.get("BACKPOST_REPLICA") == "1" and not app_settings.startup_isolated():
        log("startup: shortcut migration off: replica sandbox whose APPDATA is the user's own")
        return False
    app_settings.launch_startup_check(log)
    return True


def first_start_config(root, log) -> bool:
    """When the data root has no config.yaml, write the default one (config.write_default: never an overwrite)
    and log one line. True when it wrote the file. Never raises: a failure is logged and the engine says the rest."""
    from backpost import config
    path = Path(root) / "config.yaml"
    if path.exists():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        wrote = config.write_default(path)
    except OSError as exc:
        log(f"app: first start: default config.yaml not written: {type(exc).__name__}: {exc.strerror or exc}")
        return False
    if wrote:
        log("app: first start: wrote a default config.yaml")
    return wrote


class _LogBuffer:
    """Buffers logutil lines emitted during app startup until Supervisor._log is ready.
    Bounded to max_lines; when full, drops the oldest lines and prepends one counted line on flush.
    On the normal path (hand_off) lines keep the flush stamp of Supervisor._log; only the early-exit
    flush (drain) keeps the write stamp."""

    def __init__(self, max_lines: int = 200) -> None:
        self._lock = threading.Lock()
        self._max_lines = max(1, int(max_lines))
        self._lines: collections.deque[tuple[str, str]] | None = collections.deque()
        self._dropped = 0
        self._target = None

    def write(self, text: str) -> None:
        with self._lock:
            if self._lines is not None:
                if len(self._lines) >= self._max_lines:
                    self._lines.popleft()
                    self._dropped += 1
                self._lines.append((timeutil.now_iso(), text))
                return
            target = self._target
        if target is not None:
            target(text)

    def active(self) -> bool:
        with self._lock:
            return self._lines is not None

    def _take_batch_locked(self) -> list[tuple[str, str]]:
        batch: list[tuple[str, str]] = []
        if self._dropped:
            batch.append((timeutil.now_iso(),
                          f"app: startup log buffer full; dropped {self._dropped} older line(s)"))
            self._dropped = 0
        if self._lines:
            batch.extend(self._lines)
            self._lines.clear()
        return batch

    def drain(self) -> list[tuple[str, str]]:
        with self._lock:
            if self._lines is None:
                return []
            batch = self._take_batch_locked()
            self._lines = None
            return batch

    def hand_off(self, target) -> None:
        while True:
            with self._lock:
                if self._lines is None:
                    return
                batch = self._take_batch_locked()
                if not batch:
                    self._lines = None
                    self._target = target
                    logutil.set_sink(target)
                    return
            for _stamp, line in batch:
                target(line)


def _flush_early_log(early_log: _LogBuffer, root: Path | None) -> None:
    """Flush buffered startup lines to the engine log file on an early exit before Supervisor is ready."""
    entries = early_log.drain()
    if not entries:
        return
    try:
        from backpost.app_engine import LOG_CAP_BYTES, LOG_CAP_LINE
        log_dir = _logs_dir(frozen.data_root(REPO) if root is None else root)
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"engine-{entries[0][0][:10].replace('-', '')}.txt"
        if path.is_file() and path.stat().st_size >= LOG_CAP_BYTES:
            with open(path, "rb") as fh:
                fh.seek(max(0, path.stat().st_size - len(LOG_CAP_LINE) - 2))
                capped = fh.read().rstrip(b"\r\n").endswith(LOG_CAP_LINE.encode("utf-8"))
            if not capped:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"{entries[0][0]} {LOG_CAP_LINE}\n")
            return
        with open(path, "a", encoding="utf-8") as fh:
            for stamp, line in entries:
                fh.write(f"{stamp} {line}\n")
    except Exception as exc:
        warn("app", exc, "early log flush")


def _lock_not_opened(folder: Path, exc: BaseException, tray_silent: bool, early_log: _LogBuffer) -> int:
    """run() when acquire_or_signal cannot write in its folder (a state folder without write access, an offline
    redirected LOCALAPPDATA): one line to the engine log (as every early start failure), one plain box on a start
    without --tray (the logon start shows nothing), exit code 1."""
    warn("app", exc, "app lock")
    _flush_early_log(early_log, None)  # before the box: the box waits for its click
    from backpost import rl_launch, webview_check
    if not tray_silent and not rl_launch.launch_disabled():
        webview_check._default_alert(brand.NAME, f"{brand.NAME} could not start: it cannot write to {folder}.")
    return 1


def run(tray_silent: bool = False) -> int:
    """The app process: single instance, engine supervisor, tray, window (pywebview owns the main thread).
    tray_silent (the Startup shortcut's --tray) creates the window hidden, unless the first-run marker is missing and
    no earlier tray start has shown the window yet (that start writes the tray-window-shown marker so later tray
    starts stay hidden), or a second launch (a click on the icon) asked to show it before the window was created."""
    from backpost.app_engine import RING_LINES, Supervisor

    early_log = _LogBuffer(RING_LINES)
    logutil.set_sink(early_log.write)
    root: Path | None = None
    result: str | None = None
    try:
        inst_dir = _inst_dir()  # %LOCALAPPDATA%\Backpost, outside the install folder; playback subfolder
        holder: dict = {}
        # The pipe's request threads and this start hand holder["app"] over under this lock: a "show" (a click on
        # the icon) that comes before the app exists is kept in holder["show"] and opens the window at its creation
        hand_over = threading.Lock()

        def on_show():
            with hand_over:
                target = holder.get("app")
                if target is None:
                    holder["show"] = True
                    return
            target.show()

        def on_quit():  # A "quit" before the window exists has no app to quit yet: one line, then dropped
            if "app" in holder:
                holder["app"].quit(source="quit message")
            else:
                _say("app: quit signal before the window, ignored")

        try:
            result = acquire_or_signal(
                inst_dir, on_show,
                on_open=lambda path: holder["app"].open_report(path) if "app" in holder else None,
                on_session=lambda sid, signed_in=True: holder["app"].session_signal(sid, signed_in)
                if "app" in holder else None,
                on_session_again=lambda sid: holder["app"].session_again(sid) if "app" in holder else None,
                on_quit=on_quit, take_over=StaleHolder(),
                on_draw=lambda: holder["app"].draw_hidden() if "app" in holder else None)
        except StateFolderError as exc:  # the state folder cannot be written: a plain end, not a traceback
            return _lock_not_opened(inst_dir, exc.__cause__ or exc, tray_silent, early_log)
        if result == "signalled":
            return 0
        if result == "busy":
            _say(f"{brand.NAME} is already running")
            return 3

        from backpost import display_scale
        display_scale.set_per_monitor_dpi_aware()
        _set_app_id()
        import pystray  # only here: tests and the CLI parser never load them
        import webview

        problem = frozen.settings_problem()  # Asked once, before anything writes on the root
        root = frozen.data_root(REPO)  # settings.json's folder when valid, else the default
        if problem is None:  # An unreadable settings.json never migrates the default root's token
            token_store.migrate(root / "config.yaml")  # A plaintext yaml token moves to the DPAPI store once
        supervisor = Supervisor(frozen.engine_command(), root, _logs_dir(root))  # playback logs in the sandbox
        early_log.hand_off(supervisor._log)
        if problem is None:  # A clean PC has no config.yaml; the engine then watches with no account
            first_start_config(root, supervisor._log)
        from backpost import live
        supervisor._log(f"app: {brand.NAME.lower()} version {live.coach_version()}")  # Version banner (after any buffered startup lines)
        api = Api(supervisor, root / "reports", root / "config.yaml")
        app = _App(webview, pystray, supervisor, api)
        app.hard_exit = os._exit  # A quit that hangs ends the process; only here, never in a test
        api._app = app
        UPDATE_FEED = str(_data_dir(root) / "releases")  # <data_dir>\releases, the configured data_dir
        updater = api._updater = Updater(feed=os.environ.get("BACKPOST_UPDATE_FEED") or UPDATE_FEED, log=supervisor._log,
                                         env_feed=os.environ.get("BACKPOST_UPDATE_FEED"))  # GitHub fallback in update_feed
        from backpost import app_settings
        # A --tray start shows the window at most once while the first run is not done; that start writes the
        # tray-window-shown marker so later --tray starts stay hidden, first run done or not.
        first_run = (bool(tray_silent) and app_settings.first_run_pending()
                     and app_settings.tray_window_due())  # Asked on a --tray start only
        with hand_over:  # A show from here on waits for holder["app"]; one that came before opens the window now
            clicked = holder.pop("show", False)
            hidden = bool(tray_silent) and not first_run and not clicked
            supervisor.window_shown(not hidden)  # Before any engine start: each engine hears the window from its start
            if tray_silent:
                shown_why = " (first run: window shown)" if first_run else " (a click: window shown)"
                supervisor._log("app: tray start" + (" (hidden)" if hidden else shown_why))
            app.window = webview.create_window(brand.NAME, HTML.as_uri(), js_api=api, width=1280, height=800,
                                               min_size=(1000, 700), resizable=True, on_top=False,
                                               background_color="#111111",  # The page step (Neutral dark 5, app.css), so the first paint matches
                                               hidden=hidden,  # A --tray start shows only the tray icon
                                               # pywebview's no-select style is an inline <style> the page's CSP refuses;
                                               # app.css sets the same rule (body user-select: none)
                                               text_select=True)
            app.window.events.closing += app.on_closing
            app.window.events.shown += app.on_shown
            if clicked:  # The click raises the window as show() does, once on_shown has placed the form
                app.window.events.shown += app._foreground
            holder["app"] = app
        if first_run:
            app_settings.mark_tray_window_shown()
        if problem is not None:  # An unreadable settings.json never runs the default root
            def still_unreadable():
                text = frozen.settings_problem()
                if text is None:  # repaired since: the engine runs on the root settings.json names now
                    supervisor.cwd = frozen.data_root(REPO)
                    api._rebind_root(supervisor.cwd)  # And Api, the log and the feed with it
                return text

            supervisor.hold_config_error(problem, still_unreadable)
        else:
            # As the holder, before the engine (its tracker moves the entry); an update restart keeps it
            try:
                journal_at_start(inst_dir, api._db_path(), supervisor._log)
            except Exception as exc:  # the start goes on; the next start tries again
                warn("app", exc, "journal at start")
            try:  # An Epic sign-in names the account before the engine's first start
                api._take_signed_in(restart=False)
            except Exception as exc:  # the start goes on; Setup's pick list stays
                warn("app", exc, "take account at start")
            supervisor.start()
            warm = getattr(api, "warm_after_start", None)  # One Home read in 60 s, none while Rocket League runs
            if warm is not None:
                warm()
        api.run_checks()  # background thread; a result never shows or focuses the window
        _launch_startup_check(supervisor._log)  # frozen only, background
        api._updater.start()  # frozen only; dev never checks
        app.build_icon().run_detached()
        threading.Thread(target=app.watch_tooltip, name="backpost-tray-status", daemon=True).start()
        replica_hook_on = None
        try:
            if os.environ.get("BACKPOST_REPLICA") == "1":  # Replica sandbox only; installs open no port
                from backpost import replica_hook  # A token-guarded loopback hook; WebView2 opens no DevTools socket
                try:
                    replica_hook_on = replica_hook.start(app.window, supervisor._log)
                except Exception as exc:  # A failed start (the hook file write) is logged once; the app runs on
                    supervisor._log(f"app: replica hook not started: {type(exc).__name__}: {exc}")
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False  # The page opens no window of its own
            webview.start(gui="edgechromium")
        finally:
            if replica_hook_on is not None:
                try:
                    replica_hook_on.stop()
                except Exception as exc:
                    warn("app", exc, "replica hook stop")
            app.quitting.set()
            instance_quitting()  # A relaunch waits for this process to exit (and may take it over)
            guard = getattr(app, "_guard_exit", None)  # The window's end is a quit too
            engine_done = guard("window end") if guard is not None else None
            stop = getattr(updater, "stopped", None)
            if stop is not None:
                stop.set()  # The update re-check timer ends with the app
            stop_warm = getattr(api, "stop_warm", None)
            if stop_warm is not None:
                stop_warm()  # A warm-up not yet run never runs during the quit
            try:
                supervisor.quit(SESSION_END_SECONDS if supervisor.session_ending.is_set() else QUIT_ENGINE_SECONDS)
            finally:
                if engine_done is not None:
                    engine_done.set()
            try:
                app.icon.stop()
            except Exception as exc:
                warn("app", exc, "tray stop")
    except Exception as exc:
        if early_log.active():
            warn("app", exc, "startup")
        raise
    finally:
        logutil.set_sink(None)
        if result in ("signalled", "busy"):
            early_log.drain()
        else:
            _flush_early_log(early_log, root)
    return 0
