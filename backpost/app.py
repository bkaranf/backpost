"""`python -m backpost app`: the Backpost window + tray around the supervised watcher engine
(data root setting, frozen engine command, updates, start with Windows). pywebview and pystray load only inside
`run()`."""
from __future__ import annotations

import contextlib
import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path

from backpost import app_signal, brand, frozen, fsutil, lock, logutil, timeutil, win_format
from backpost import secrets as token_store  # The ballchasing token store (not the standard library's)
from backpost.app_engine import TREE_WAIT
from backpost.app_log import (_app_log, _data_dir, _default_data_dir, _flush_early_log, _log_exc, _LogBuffer,
                              _logs_dir, _say)
from backpost.app_signal import (DRAW_MESSAGE, OPEN_PREFIX, QUIT_MESSAGE, SESSION_AGAIN, SESSION_PREFIX, _default_pipe,
                                 _inst_dir, _session_message)
from backpost.logutil import warn, without_path
from backpost.session_data import _home_stats, _progress_views, session_detail, session_list, _with_band
from backpost.title_bar import (SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, _enable_drag_regions, _TitleBar,
                                _window_is_normal)
from backpost.updater import UPDATE_BUSY_MAX_S, UPDATE_CHECK_FAILED_TEXT, Updater
# Not used in this file. Each public name of these modules stays importable from here; the private names are the ones
# that other files read through this module.
from backpost.app_log import log_before_run
from backpost.app_signal import (OPEN_SECONDS, PIPE_PREFIX, SESSION_SIGNED_OUT, _allow_foreground, instance_target,
                                 _send, signal_open, signal_quit, signal_session, signal_session_again)
from backpost.session_data import (RANK_AFTER_S, RANK_PROVED_S, STATS_FILL_S, _counted_live, _duration, _history_note,
                                   _proved_before, _rank_cards, _RankHistory, _result_counts, _session_date,
                                   _session_day, _session_duration, _session_groups, _session_stats, _session_usual,
                                   _stat_game_counts, _stats_fill, _usual_filling)
from backpost.title_bar import TITLE_BAR_PX, TITLE_CONTROL_PX, TITLE_CONTROLS
from backpost.updater import UPDATE_CHECK_INTERVAL_S, UPDATE_GAME_POLL_S, UPDATE_RETRY_S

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
# The Esc pause switch, display size and show-on-close switch: apply at once without restarting watching.
# The opacity slider and the live switch left (the engine uses their defaults); Api.settings sends neither value.
APPEARANCE_KEYS = ("pause_rl_on_sheet", "display_scale", "show_session_on_close")


def _appearance_values(config_path, cfg=None) -> dict:
    from backpost import config
    if cfg is None:
        cfg = config.load(config_path)
    return {
        "pause_rl_on_sheet": cfg.pause_rl_on_sheet,
        "display_scale": cfg.display_scale,
        "show_session_on_close": cfg.show_session_on_close,
    }


# Settings' Help "Support Backpost" link: the one place the support address is written. Empty: no link and
# Api.open_support opens nothing; only an https:// address turns the link on.
SUPPORT_URL = "https://ko-fi.com/backpost"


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


def _lobby_values(config_path, cfg=None) -> dict:
    from backpost import config
    if cfg is None:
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
# moves to it (Api._move_root) now, or, while Rocket League runs (or its state is unknown), once it has closed
ROOT_NOTICE = "Saved. It applies when you close Rocket League."
ROOT_APPLIED = "Now using this data folder"  # A pick out of a held start applies at once, no restart
FOLDER_MOVED = "Your data folder changed. This was not saved."  # The page drops this reply and reads the new folder
# The low-disk state of Api.status()["disk"]: the data root's drive under 10 GB free.
STARTUP_CHECK_WAIT_S = 6.0  # Api.startup waits this long for the start check (under the UI's 8 s timer)
WARM_AFTER_START_S = 60.0  # Api.warm_after_start: the one background Home read after the app's start
LOW_DISK_GB = 10
LOW_DISK_MARGIN_GB = 1  # clears only at LOW_DISK_GB + this, so a drive at the line logs no flip per check
DISK_CHECK_S = 60.0  # one disk read per minute, whatever the page's poll rate


def __getattr__(name):
    """DEFAULT_DATA_DIR (Config's default data_dir) and UPDATE_FEED (the local Velopack feed,
    <DEFAULT_DATA_DIR>\\releases) follow frozen.default_root() at each read, so they match Config() in one process.
    app.run builds its Updater from BACKPOST_UPDATE_FEED, else the configured data_dir's releases folder.
    last_signal_reason is app_signal's at each read: the senders there set it anew."""
    if name == "DEFAULT_DATA_DIR":
        return _default_data_dir()
    if name == "UPDATE_FEED":
        return str(Path(_default_data_dir()) / "releases")
    if name == "last_signal_reason":
        return app_signal.last_signal_reason
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_instance: dict = {}  # keeps the lock handle and the listener alive for the process lifetime


# _update writes this marker in _inst_dir() right before it hands the update over: a timestamp line, then the version
# that is to be installed. The next start removes it and reads two things from it:
# - Velopack starts the old version again when an install fails after the quit. A start whose version is not the
#   marker's knows that this install failed, and gives that version no automatic try (Updater.failed_version).
#   Without it such a start would install, quit and start again without end.
# - The journal's "next" entry (saved with Rocket League closed) lives for one app run: a tray quit and each start
#   clear it, but a start with a marker younger than UPDATE_MARKER_MAX_S keeps it.
UPDATE_MARKER = "update-restart.marker"
UPDATE_MARKER_MAX_S = 15 * 60.0
JOURNAL_CLEAR_TIMEOUT_S = 1.0  # the quit and the start never wait long on a busy database


def write_update_marker(inst_dir: Path, version: str = "", now: float | None = None) -> None:
    folder = Path(inst_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"{time.time() if now is None else now:.3f}"
    (folder / UPDATE_MARKER).write_text(f"{stamp}\n{version}\n", encoding="utf-8")


def drop_update_marker(inst_dir: Path) -> None:
    """No install follows after all (the hand-over failed): this version runs on, and its next start is a plain one."""
    try:
        (Path(inst_dir) / UPDATE_MARKER).unlink(missing_ok=True)
    except OSError as exc:
        warn("app", exc, "update marker remove")


def take_update_marker(inst_dir: Path, now: float | None = None) -> tuple[bool, str]:
    """Read and remove the update marker: (fresh, version). `fresh` only for a readable marker under
    UPDATE_MARKER_MAX_S old, so a failed or aborted update keeps the entry for one start at most. `version` is the one
    that was to be installed, at any age; "" with no marker and with one that holds only a time."""
    path = Path(inst_dir) / UPDATE_MARKER
    if not path.exists():
        return False, ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:  # ValueError: bytes that are not UTF-8 (a disk fault, a cut write)
        warn("app", exc, "update marker read")
        text = ""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        warn("app", exc, "update marker remove")
    lines = text.split("\n")
    version = lines[1].strip() if len(lines) > 1 else ""
    try:
        stamp = float(lines[0].strip())
    except ValueError as exc:  # unreadable: as no marker
        warn("app", exc, "update marker")
        return False, version
    age = (time.time() if now is None else now) - stamp
    return 0 <= age < UPDATE_MARKER_MAX_S, version


def failed_update(target: str, running: str) -> str | None:
    """The version whose install failed, from the marker's version and the version of this start
    (live.coach_version(): "<version>+<commit>"); None when it is the running one or there was no update."""
    return target if target and target != running.split("+", 1)[0] else None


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
    entry first (journal.move_next), as at its start. Never raises: a missing database, a schema below this build's
    (db.schema_ready) or a restore that is not ended (restore.unfinished) returns None cleanly with no warning; a newer
    schema or a busy database gives one warning line and None; the next start tries again. Else the number of rows
    deleted. Under playback only a database inside the valid sandbox is cleared (_journal_clear_allowed): never the
    owner's. At a start (no `move`) no check has read the file yet, so the close leaves a hard stop's -wal file to the
    engine; at a quit it copies the last writes into the database, so no side file stays."""
    from backpost import db, journal, restore
    if not _journal_clear_allowed(db_path):
        return None
    path = Path(db_path)
    if not path.is_file() or restore.unfinished(path.parent):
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
        if move:
            con.close()
        else:
            db.close_unwritten(con)


def journal_at_start(update_restart: bool, db_path, log) -> None:
    """At a start as the holder with a readable data root, before the engine starts: an update restart (a
    fresh marker, take_update_marker) keeps the "next" entry; any other start (after a crash, a force close, a PC
    restart) clears it. Never moves it: the engine's tracker does that when a session starts."""
    if update_restart:
        log("app: journal: next entry kept (update restart)")
        return
    gone = clear_next_entry(db_path)
    if gone:
        log("app: journal: next entry cleared at start")


HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SW_HIDE, SW_SHOWNORMAL, SW_SHOWMINNOACTIVE, SW_SHOWNA = 0, 1, 7, 8
WPF_RESTORETOMAXIMIZED = 0x2
WM_SHOWWINDOW = 0x18
GW_HWNDPREV = 3
WS_EX_TOPMOST = 0x8
DWMWA_CLOAKED = 14


def _window_placement(user32, hwnd: int):
    """The window's WINDOWPLACEMENT: its state, and in rcNormalPosition the place a restore gives it."""
    import ctypes
    from ctypes import wintypes

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", wintypes.POINT),
            ("ptMaxPosition", wintypes.POINT),
            ("rcNormalPosition", wintypes.RECT),
        ]

    placement = WINDOWPLACEMENT()
    placement.length = ctypes.sizeof(placement)
    if not user32.GetWindowPlacement(ctypes.c_void_p(hwnd), ctypes.byref(placement)):
        raise OSError("GetWindowPlacement failed")
    return placement


def _get_normal_rect(user32, hwnd: int) -> tuple[int, int, int, int] | None:
    """The (x, y, w, h) on the screen a restore gives the window; None when unreadable or empty."""
    from backpost import display_scale
    try:
        rc = _window_placement(user32, hwnd).rcNormalPosition
    except Exception as exc:
        warn("app", exc, "read window placement")
        return None
    x, y, w, h = int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        return None
    dx, dy = display_scale.workspace_offset((x, y, w, h))
    return (x + dx, y + dy, w, h)


def _set_normal_placement(user32, hwnd: int, rect: tuple[int, int, int, int], *, show: bool = False) -> bool:
    """Set the place on the screen a restore gives the window; nothing on the screen changes. `show`: the window opens
    there at once, neither minimized nor maximized."""
    import ctypes
    from ctypes import wintypes
    from backpost import display_scale
    try:
        h_ptr = ctypes.c_void_p(hwnd)
        placement = _window_placement(user32, hwnd)
        # SetWindowPlacement shows the window as showCmd says, and a read gives 2 or 3 (minimized, maximized) for a
        # hidden window too: handed back, they open it over the game.
        if show:
            placement.showCmd = SW_SHOWNORMAL
        elif not user32.IsWindowVisible(h_ptr):
            placement.showCmd = SW_HIDE
        elif user32.IsIconic(h_ptr):
            placement.showCmd = SW_SHOWMINNOACTIVE
        else:
            placement.showCmd = SW_SHOWNA
        dx, dy = display_scale.workspace_offset(rect)
        x, y, w, h = rect[0] - dx, rect[1] - dy, rect[2], rect[3]
        placement.rcNormalPosition = wintypes.RECT(x, y, x + w, y + h)
        return bool(user32.SetWindowPlacement(h_ptr, ctypes.byref(placement)))
    except Exception as exc:
        warn("app", exc, "set window placement")
        return False


def _set_window_state_normal(native) -> None:
    """Set WinForms native.WindowState to Normal (falls back to 'Normal' when System.Windows.Forms is absent)."""
    try:
        from System.Windows.Forms import FormWindowState
        native.WindowState = FormWindowState.Normal
    except ImportError as exc:
        logging.getLogger(__name__).debug("System.Windows.Forms unavailable (%s); using string WindowState", exc)
        native.WindowState = "Normal"


def _set_window_state_maximized(native) -> None:
    """Set WinForms native.WindowState to Maximized (falls back to 'Maximized' when System.Windows.Forms is absent)."""
    try:
        from System.Windows.Forms import FormWindowState
        native.WindowState = FormWindowState.Maximized
    except ImportError as exc:
        logging.getLogger(__name__).debug("System.Windows.Forms unavailable (%s); using string WindowState", exc)
        native.WindowState = "Maximized"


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


class StateFolderError(OSError):
    """acquire_or_signal: a write in its folder failed (the mkdir, the app.lock open, the app.key write); the
    OSError is its __cause__. Any other OSError (the pipe) leaves acquire_or_signal as it is."""


PIPE_ANSWER_S = 10.0  # A caller on the single-instance pipe that says nothing for this long is dropped
PIPE_TAKE_SECONDS = 0.5  # Windows closes an exiting process's lock handle before its pipe handle
PIPE_TAKE_STEP_S = 0.02
# A pipe close without an answer is either a running holder or one that died mid-reply: try app.lock alone first
CLOSE_LOCK_SECONDS = 1.0
CLOSE_LOCK_STEP_S = 0.02


class _TimedPipe:
    """A pipe connection for the handshake of multiprocessing.connection, whose own reads wait without an end: a read
    past `until` (time.monotonic) is a TimeoutError."""

    def __init__(self, conn, until: float):
        self._conn, self._until = conn, until
        self.send_bytes = conn.send_bytes

    def wait(self) -> None:
        if not self._conn.poll(max(0.0, self._until - time.monotonic())):
            raise TimeoutError(f"the caller said nothing for {PIPE_ANSWER_S:.0f} s")

    def recv_bytes(self, maxlength=None):
        self.wait()
        return self._conn.recv_bytes(maxlength)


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
    BACKPOST_REPLICA=1, else that message is an unknown one): "acquired". Lock held: send "show" to the holder.
    When the pipe closes without an answer (also after an earlier "quitting"), retry only app.lock for at most
    CLOSE_LOCK_SECONDS without sending another "show": "acquired" through take() if the lock frees, else
    "signalled". An explicit UPDATING answer is final ("signalled" at once). Only a real "quitting" answer starts
    the RETRY_SECONDS wait or lets `take_over` end a holder. A silent holder (no key, no pipe, no answer) is "busy"
    after SIGNAL_SECONDS. A holder that hangs on the pipe, or a lock still held after RETRY_SECONDS once "quitting"
    was seen: "busy".
    `take_over` (a StaleHolder; only run() passes one) ends a holder that still answers "quitting": at
    take_over.after once it has no engine left, at take_over.limit in any case; then the lock is retried."""
    from multiprocessing.connection import Client, Listener, answer_challenge, deliver_challenge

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
        # No authkey here: with one, accept() itself does the handshake, and a caller that opens the pipe and stays
        # silent holds up every later show, open and quit. heard() does it, on the caller's own thread
        pipe_end = time.monotonic() + PIPE_TAKE_SECONDS
        while True:
            try:
                listener = Listener(pipe, family="AF_PIPE")
                break
            except PermissionError:
                if time.monotonic() >= pipe_end:
                    raise
                time.sleep(PIPE_TAKE_STEP_S)
        quitting = threading.Event()  # set by instance_quitting(): every request is answered `reply`
        reply = [QUITTING]  # instance_quitting() sets UPDATING when the quit hands over to an update
        _instance.update(lock=handle, listener=listener, quitting=quitting, reply=reply)

        def heard(conn):
            """The caller's one message, after the handshake; None (one warning line, except for a quit's answer)
            when there is none to act on. Closes the connection."""
            try:
                timed = _TimedPipe(conn, time.monotonic() + PIPE_ANSWER_S)
                deliver_challenge(timed, key)
                answer_challenge(timed, key)
                timed.wait()
                message = conn.recv()
                if not quitting.is_set():
                    return message
                try:
                    conn.send(reply[0])
                except Exception as exc:
                    warn("app", exc, "quitting reply")
                    return None
                try:
                    conn.poll(1.0)  # let the caller read it before the pipe closes
                except (BrokenPipeError, EOFError) as exc:
                    # The caller read QUITTING and hung up, the normal end: debug level, no warning line
                    logging.getLogger(__name__).debug("quitting reply: caller hung up (%s)", type(exc).__name__)
                except Exception as exc:
                    warn("app", exc, "quitting reply wait")
            except Exception as exc:  # a caller with a bad key, a silent one or a broken pipe
                warn("app", exc, "pipe read")
            finally:
                conn.close()
            return None

        def answer(conn):
            message = heard(conn)
            if message is None:
                return
            handler, args = None, ()
            if message == "show":
                handler = on_show
            elif message == QUIT_MESSAGE:
                if on_quit is None:
                    _say("app: quit signal ignored (no handler)")
                    return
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
                return
            try:
                handler(*args)
            except Exception as exc:
                warn("app", exc, "request handler")

        def serve():
            while True:
                try:
                    conn = listener.accept()
                except Exception as exc:
                    warn("app", exc, "pipe accept")
                    if listener._listener is None:  # closed
                        return
                    continue
                # A silent caller and a slow or hung handler (a stalled evaluate_js) never stop the next accept
                try:
                    threading.Thread(target=answer, args=(conn,), name="backpost-app-request", daemon=True).start()
                except Exception as exc:
                    conn.close()
                    warn("app", exc, "request thread")

        threading.Thread(target=serve, name="backpost-app-instance", daemon=True).start()
        return "acquired"

    _CLOSED = object()  # pipe closed without an answer

    def wait_lock_after_close() -> str:
        deadline = time.monotonic() + CLOSE_LOCK_SECONDS
        while True:
            with _state_folder_step():
                handle = lock.acquire(str(folder / "app.lock"))
            if handle is not None:
                return take(handle)
            now = time.monotonic()
            if now >= deadline:
                return "signalled"
            time.sleep(min(CLOSE_LOCK_STEP_S, deadline - now))

    def signal(done):
        try:
            key = key_path.read_bytes()
            if len(key) == 32:
                conn = Client(pipe, family="AF_PIPE", authkey=key)
                try:
                    conn.send("show")
                    try:  # A quitting holder answers QUITTING; a running one just closes the pipe
                        if conn.poll(SIGNAL_SECONDS):
                            reply = conn.recv()
                        else:
                            reply = None
                    except (BrokenPipeError, EOFError) as exc:
                        # Holder closed the pipe without an answer (running or dying): debug level, no warning line
                        logging.getLogger(__name__).debug("signal reply: holder closed pipe (%s)",
                                                          type(exc).__name__)
                        reply = _CLOSED
                    except Exception as exc:
                        warn("app", exc, "signal reply")
                        reply = _CLOSED
                    if reply == QUITTING and take_over is not None:
                        take_over.grab(conn)  # the holder's pid, read while this connection is open
                finally:
                    conn.close()
                done.append(reply)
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
            if done and done[0] is _CLOSED:
                return wait_lock_after_close()
            if done and done[0] != QUITTING:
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


def _drive_of(path) -> str:
    """"D:" (or the UNC share) of `path`; the current drive for a path without one."""
    return Path(path).drive or Path.cwd().drive


def _drive_words(drive: str) -> str:
    """`drive` (_drive_of) for a log line: its letter, or "a network folder", because the name of a share is a folder
    that the player chose."""
    return "a network folder" if drive.startswith("\\\\") else drive


def _network_drive(drive: str) -> bool:
    """A UNC share, or a letter that Windows maps to one (GetDriveTypeW: DRIVE_REMOTE, 4). Asks no server."""
    if drive.startswith("\\\\"):
        return True
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4


def _check_env() -> dict:
    """The paths for the setup checks; Documents via paths.documents_dir() (in a sandbox, paths.sandbox_folder)."""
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
# Download now while the match database is damaged: the opening sentence of ui/src/shell/words.ts dbStop
DATABASE_DAMAGED_TEXT = "Your match database is damaged."
# Download now with no replay folder and no Rocket League folder to make it in; no path (the log has it)
REPLAY_FOLDER_NOT_FOUND_TEXT = "Replay folder not found"


# A backup folder whose drive or parent folder is not there is refused at save: the backup would skip with
# only a log line (backup.run: "skipped, <parent> does not exist") and the player would never know
BACKUP_DIR_MISSING = "That folder's drive or parent folder was not found. Pick a folder that exists."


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
        return "Sign in to Epic in Settings first."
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


# A save or an account pick while config.yaml does not load; Settings' error bar opens the file (Fix
# settings). The Advanced tab and its text view left.
SETTINGS_TEXT_MISTAKE = "Your settings text has a mistake. Fix it first with Fix settings in Settings."
# The form's account field errors in player words
PLAYER_IDS_MISSING = "Add at least one account."
PLAYER_IDS_INVALID = "That doesn't look like an account id. It's Epic: followed by 32 letters and numbers."
TRAY_LABEL = {"locked": "Already open", "config_error": "Settings problem"}  # The app controller (ui/src/shell/controller.ts) STATE_LABEL in short
TRAY_STATUS_UNKNOWN = "Status unknown"
UPDATING_TITLE = f"{brand.NAME} - Updating"
TRAY_POLL_S = 2.0  # The tray status loop's step while the window shows or the state just changed
TRAY_IDLE_POLL_S = 5.0  # Its step while the window is hidden and the state did not change


# ---------------------------------------------------------------- window + tray
from backpost.app_engine import JournalApi  # noqa: E402  the journal calls (Setup card, Progress section)


class Api(JournalApi):
    """js_api of the main window (design sections 4 and 7). Nothing here shows or focuses the window."""

    # pywebview runs each bridge call on its own thread. Every method that rewrites config.yaml holds this lock
    # around its read, change and save (_config_edit), so two saves never lose one another's change (one lock for the
    # class: every Api of the process writes the same file). A change of the data folder holds it too: a save never
    # reads one folder and writes the other.
    _config_lock = threading.Lock()
    # The number of the data folder in use: _rebind_root adds 1, also when it binds the same path again after a repair.
    # It changes last, under this lock and _checks_lock: with the new number come only the new folder's answers.
    # Lock order: _config_lock, then _disk_lock or _checks_lock.
    # An answer about the folder carries it as `data_change`. A page's write sends the number of the folder that the
    # page showed, so a write that comes after the change is refused, never saved in the new folder.
    _data_change = 0

    def _folder(self) -> tuple[Path, int]:
        """(config.yaml, its _data_change), read together. Never inside _config_edit: the lock is not re-entrant."""
        with self._config_lock:
            return self._config, self._data_change

    def _moved(self, change) -> str | None:
        """FOLDER_MOVED when a page's write with the number `change` belongs to an earlier data folder, else None.
        `change` None is the app's own edit: it reads and writes the folder in use. Needs _config_lock."""
        return None if change is None or change == self._data_change else FOLDER_MOVED

    @contextlib.contextmanager
    def _config_edit(self, change=None):
        """One read, change and save of config.yaml. Gives None, or the player's text when the edit must be refused
        before it reads or compares a value: the edit belongs to an earlier data folder (_moved), the chosen data
        folder is not bound (self._config is then the default folder's file, never the player's), or a damaged or
        missing file is not restored from its .bak yet (its values are defaults then)."""
        from backpost import app_settings
        with self._config_lock:
            blocked = self._moved(change) or self._root_problem
            if blocked is None:
                restored = app_settings.restore_config(self._config)
                if restored:
                    _app_log(self._sup, restored)
                blocked = app_settings.restore_pending(self._config)
            yield blocked

    def _journal_db(self, change):
        """JournalApi's choice of the database, by the folder of the page's edit (_moved). While a start is held,
        _db_path() is the default folder's database, never the player's: no edit goes there."""
        from backpost import journal
        with self._config_lock:
            if self._moved(change):
                return None, {"ok": False, "code": "folder", "message": FOLDER_MOVED, "data_change": self._data_change}
            if self._root_problem:
                return None, {"ok": False, "code": "save", "message": journal.SAVE_FAULT}
            return self._db_path(), None

    def _journal_write(self, fn, db):
        """JournalApi's write, refused while a restore runs or waits for its end: the swap would lose the entry. A
        restore that begins meanwhile waits for this write (_write_lock), so its kept copy holds the entry."""
        from backpost import journal, restore
        with self._write_lock:
            if self._restoring or restore.unfinished(Path(db).parent):
                return None, {"ok": False, "code": "save", "message": journal.SAVE_FAULT}
            return super()._journal_write(fn, db)

    def __init__(self, supervisor, reports_dir, config_path=None, check_env=_check_env, match_live=None, clock=None):
        self._sup = supervisor
        self._reports = Path(reports_dir)
        win_format.refresh()  # The Windows time form at app start (again each time the window opens)
        self._config = Path(config_path) if config_path else frozen.data_root(REPO) / "config.yaml"
        # The text of the held start until _rebind_root (set by run(), _still_held and _start_in_use)
        self._root_problem: str | None = None
        self._check_env = check_env
        # True while a match is live (a test injects it); a restart of watching or an update waits for its end
        self._match_live = match_live or self._match_live_now
        self._clock = clock or time.time  # The wall clock of the live-match rule (match_open); tests inject it
        self._restart_lock = threading.Lock()
        self._restart_due: str | None = None  # why watching restarts when no match is live; None: nothing waits
        self._restart_waiting = False  # the wait for the match's end is logged once per wait
        self._root_due: Path | None = None  # The data folder the engine moves to once Rocket League is closed
        self._root_repaired = False  # its config.yaml was restored at the pick: the engine must read it again
        self._root_picked: Path | None = None  # The newest pick in Settings: an older pick's reply says nothing
        self._root_waiting: str | None = None  # why that folder waits; each reason is logged once
        self._root_failed: Path | None = None  # The folder of the last failed switch, until the next pick
        self._switch_lock = threading.Lock()  # One folder switch or restore at a time
        self._write_lock = threading.Lock()  # One Journal write at a time, and none across the start of a restore
        self._restoring = False  # restore_backup runs: no engine start, no install of an update, no Journal write
        if hasattr(supervisor, "restoring"):  # A stand-in for a bridge that only reads may lack it
            supervisor.restoring = lambda: self._restoring
        self.rl_check = None  # The Rocket League check of the folder switch (a test injects it); None: rl_state
        self._saved_names = None  # (key, accounts) of the last _saved_accounts that found every name
        self._take_warned = False  # A failed save of the Epic sign-in's account is logged once per run
        self._app = None  # the _App, for the folder dialog and Restart to update (set by run())
        self._look_in: Path | None = None  # The folder of the last restore_look_in, until the next restore_list
        self._updater = None
        self._checks_lock = threading.Lock()
        self._checks: dict = {}  # name -> Check of the current or last run
        self._checking = False
        self._checks_again = False  # A request came during the run: one more run follows it
        self._disk_lock = threading.Lock()  # The cached low-disk state of status()["disk"]
        self._disk, self._disk_at, self._disk_low, self._disk_failed = None, None, False, False
        self._disk_drive: str | None = None
        self._network_free: dict[str, float] = {}
        self._network_reads: set[str] = set()
        self._no_live_lock = threading.Lock()  # Tracks when RL started running without live stats
        self._no_live_since: float | None = None
        self._live_seen = False  # Live stats came in this run of the game (_pill_status: which grace applies)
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
        if running is False:  # Before the returns of Off and stopping: a game can close then too
            self._reset_no_live(seen=False)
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
            self._reset_no_live(seen=True)
            return {"pill": "on", "reason": None, "label": "On", "why": app_engine.PILL_WHY_ON, "fault": False}
        if running is None:
            # Process state not read yet: no closed answer; pill "starting" with the engine's own label (Starting)
            self._reset_no_live()
            return {"pill": "starting", "reason": None, "label": "Starting" if s.state == "watching" else s.label,
                    "why": "", "fault": fault}
        if running is not True:
            # Rocket League closed is not Off: pill on, reason kept; watching reads On, other states their label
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
                grace = app_engine.NO_LIVE_STATS_S if self._live_seen else app_engine.NO_LIVE_START_S
            if elapsed >= grace:
                return {"pill": "on", "reason": "no_live_stats", "label": app_engine.NO_LIVE_STATS_LABEL,
                        "why": app_engine.PILL_WHY_NO_LIVE_STATS, "fault": True}
            return {"pill": "on", "reason": None, "label": "On", "why": app_engine.PILL_WHY_ON, "fault": False}
        # Rocket League runs and the engine does not watch (a fault, paused or stopped): On with the engine's label
        self._reset_no_live()
        return {"pill": "on", "reason": None, "label": s.label, "why": app_engine.PILL_WHY_NO_LIVE_STATS,
                "fault": fault}

    def _reset_no_live(self, seen: bool | None = None) -> None:
        with self._no_live_lock:
            self._no_live_since = None
            if seen is not None:
                self._live_seen = seen

    def status(self):
        from backpost import rl_launch
        s = self._sup.status()
        running = rl_launch.rl_running()  # Cached, a background refresh; never waits on the process list
        pill = self._pill_status(s, running)
        return {"state": s.state, "label": pill["label"], "rl_connected": s.rl_connected,
                "data_change": self._data_change,  # When it grows, the page drops the old folder's answers
                "pill": pill["pill"], "reason": pill["reason"], "why": pill["why"], "fault": pill["fault"],
                "last_line": s.last_line, "restart_in": s.restart_in,
                "off": s.off,  # The On/Off switch itself (the chip never reads it from the state's name)
                # The engine runs with no replay folder; a fact for checks, no label of its own
                "replay_folder_missing": bool(getattr(s, "replay_folder_missing", False)),
                "overlay_stopped": bool(getattr(s, "overlay_stopped", False)),  # The chip says it, with Restart
                "first_run": self._first_run(),  # Home's Setup card in its first-run form
                "disk": self.disk_state(),  # The fullest drive's low-disk state (None: unreadable)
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

    def _saved_accounts(self, cfg) -> list[dict]:
        """roster.saved_accounts for cfg.player_ids. Home asks every 5 s while another account is signed in, so an
        answer that names every account is kept until the accounts, the data folder or the sign-in change."""
        from backpost import app_settings, roster
        if cfg is None or not cfg.player_ids:
            return []
        account = self._signed_in("roster")
        key = (str(self._db_path()), tuple(cfg.player_ids), account and (account["id"], account["name"]))
        if self._saved_names is not None and self._saved_names[0] == key:
            return [dict(p) for p in self._saved_names[1]]
        signed_raw = {"account_id": account["id"], "display_name": account["name"]} if account else None
        folder = app_settings._demos_folder(cfg, self._check_env()["documents"])
        con = None
        try:
            try:
                con = roster.open_readonly(self._db_path())
            except Exception as exc:
                warn("app", exc, "saved accounts db read", once="app-saved-accounts-db")
            found = roster.saved_accounts(con, cfg.player_ids, folder, signed_raw)
        finally:
            if con is not None:
                con.close()
        if all(p["name"] != p["id"] for p in found):
            self._saved_names = key, found
        return [dict(p) for p in found]

    def roster(self):
        """Setup's "Your account" card. {ok, players: [{id, name, platform, source}], saved: [...],
        needs_account, account}:
        `players` lists candidates the user may pick or tick (saved accounts + signed-in Epic + last match/replay).
        `saved` lists every account currently stored in config.yaml's player_ids.
        With no account and one Epic sign-in the app takes that account itself (_take_signed_in) and asks nothing.
        `account`: the signed-in Epic player when saved, else the first saved account, else None."""
        with self._config_edit() as blocked:  # A damaged file reads as "no account": restored before that is decided
            cfg = None if blocked else self._cfg_or_none()
        if cfg is None:
            return {"ok": False, "players": [], "saved": [], "needs_account": False, "account": None}
        if not cfg.player_ids and self._take_signed_in(cfg) is not None:
            cfg = self._cfg_or_none() or cfg
        needs = not cfg.player_ids
        saved = self._saved_accounts(cfg)
        try:
            candidates = self._roster_candidates(cfg)
        except Exception as exc:  # The saved accounts still show: only the players to add are missing
            warn("app", exc, "roster", once="app-roster")
            if needs:
                return {"ok": False, "error": "Your account didn't load. Try again.",
                        "players": [], "saved": [], "needs_account": needs, "account": None}
            candidates = []
        names = {p["id"].lower(): p["name"] for p in candidates}
        for p in saved:  # An account picked after its first match has no stored match of its own yet
            if p["name"] == p["id"]:
                p["name"] = names.get(p["id"].lower(), p["id"])
        have = {p["id"].lower() for p in saved}
        merged = saved + [p for p in candidates if p["id"].lower() not in have]
        account = None if needs else self._signed_in_account(cfg) or saved[0]
        return {"ok": True, "players": merged, "saved": saved, "needs_account": needs, "account": account}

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
        with self._config_edit() as blocked:
            if blocked:
                return self._take_failed(blocked)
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
            return self._take_failed(error)
        _app_log(self._sup, f"app: account taken from the Epic sign-in ({signed['platform']})")
        if restart:
            self._restart_when_free("account taken from the Epic sign-in")
            self.run_checks()
        return signed

    def _take_failed(self, error: str) -> None:
        if not self._take_warned:  # roster() is a read the page repeats: one line per run, not one per call
            self._take_warned = True
            _app_log(self._sup, f"app: warning account from the Epic sign-in not saved: {error}")

    def pick_account(self, player_id, change=0):
        """Setup's first pick: `player_id` (one of roster()'s players) becomes the one account (_save_accounts)."""
        return self._save_accounts([player_id], change,
                                   "That player isn't in the list. Play a match or sign in with Epic, then pick again.")

    def set_accounts(self, player_ids, change=0):
        """The ticked accounts of Setup's Change list become the accounts (_save_accounts)."""
        ticked = [x for x in player_ids if str(x or "").strip()] if isinstance(player_ids, list) else []
        if not ticked:
            return {"ok": False, "message": "Tick at least one account."}
        return self._save_accounts(ticked, change, "That account is not in your list. Try again.")

    def _save_accounts(self, player_ids: list, change, refusal: str) -> dict:
        """Save `player_ids` as config.yaml's player_ids through the validated save path, then restart watching so the
        engine reads them; stored matches stay. An id that is neither saved nor a current candidate is refused with
        `refusal` and nothing is written. {ok, message}. The log line names the platforms only, never an id.
        `change`: _data_change."""
        from backpost import app_settings, roster
        with self._config_edit(change) as blocked:  # The lookup too: a player of one folder is never saved in another
            if blocked:
                return {"ok": False, "message": blocked, "data_change": self._data_change}
            cfg = self._cfg_or_none()
            if cfg is None:
                return {"ok": False, "message": SETTINGS_TEXT_MISTAKE}
            try:
                known = [p["id"] for p in self._roster_candidates(cfg)]
            except Exception as exc:
                warn("app", exc, "save accounts: candidates")
                return {"ok": False, "message": "Your account didn't load. Try again."}
            by_id = {pid.lower(): pid for pid in [*known, *cfg.player_ids] if roster._usable(pid)}
            chosen = list(dict.fromkeys(by_id.get(str(x or "").strip().lower()) for x in player_ids))
            if None in chosen:
                _say("app: account pick refused: not a known player")
                return {"ok": False, "message": refusal}
            token_store.migrate(self._config)  # An old yaml token goes to the store before any rewrite
            try:
                text = app_settings.read_text(self._config)
            except FileNotFoundError as exc:
                warn("app", exc, "save accounts: no config.yaml yet, one is written")
                from backpost import config
                text = config.bootstrap_text()
            except OSError as exc:
                warn("app", app_settings.without_path(exc), "pick account: read settings")
                return {"ok": False, "message": app_settings.io_problem("read your settings", exc)}
            error = app_settings.save_text(self._config, app_settings.apply_form(text, {"player_ids": chosen}))
        if error:
            return {"ok": False, "message": error}
        _say(f"app: account picked ({', '.join(roster.platform_of(pid) for pid in chosen)})")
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
        """Home's fault button (Restart, Try again) and the engine bar's action. The page has no pause or resume
        call any more."""
        self._sup.start(source="page")
        return True

    def restart_overlay(self):
        """The Restart button beside the chip's "On, overlay stopped": the engine turns its overlay on again and keeps
        the live match. ok False: no engine runs, or its overlay did not stop."""
        return {"ok": self._sup.restart_overlay()}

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
                    "mode, end_reason, end_json, player_id FROM matches WHERE game_id IS NULL ORDER BY id"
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
            latest_row = max(g_rows, key=lambda r: (r[1] is not None, r[1] or "", r[0])) if g_rows else None
            latest_gid = latest_row[0] if latest_row is not None else None
            latest_game_stamp = None
            detail_stamp = None
            disk_stamp = None
            kickoff_game = (
                rank_benchmarks.kickoff_rank(con, latest_row[3], latest_row[4], latest_row[5])
                if latest_row is not None else None
            )
            live_ko_items = [{"playlist_id": r[3], "player_id": r[11], "match_guid": r[1]}
                             for r in unlinked if len(r) >= 12]
            live_ko = rank_benchmarks.kickoff_ranks(con, live_ko_items)
            kickoff_stamp = (
                tuple(sorted(kickoff_game.items())) if kickoff_game else None,
                tuple(sorted((k, tuple(sorted(v.items()))) for k, v in live_ko.items())),
            )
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
                    latest_game_stamp, detail_stamp, disk_stamp, kickoff_stamp, cfg_stamp, ref_files, signed_in)
        finally:
            con.close()

    def latest_report(self):
        """Home's latest card (the stored game played last, played_at then id,
        matches.latest_game_id), opened in the app by its game id (url '#match/<id>'). The whole result is cached by
        (game id, content stamp, Windows time form), so live writes that touch none of the card's tables keep the
        cache warm. A newer counted live-only match is the latest instead, with TEXT."""
        with self._one_folder():
            return self._latest_report()

    def _drop_folder_answers(self) -> None:
        """Forget the answers about the data folder that was in use."""
        self._look_in = None
        self._latest_cache = self._live_pick = self._latest_game_cache = self._replay_count_cache = None
        from backpost import progress
        progress.clear_cache()

    @contextlib.contextmanager
    def _one_folder(self):
        """Around a read that caches its answer. When the data folder changed meanwhile, the caches are dropped again
        after the read: it may have filled them with the old folder's answer after _rebind_root dropped them."""
        change = self._data_change
        try:
            yield
        finally:
            if self._data_change != change:
                self._drop_folder_answers()

    @staticmethod
    def _progress_rev(stamp) -> str | None:
        """Revision of stored ranked games per playlist and stat_values writes from _latest_stamp's content base
        (zero extra reads; None without a content stamp). Format: '1v1=n:max:w|2v2=n:max:w|3v3=n:max:w|r=rev:ab'.
        Changes when any ranked replay is stored, a stored win flips, any stat_values write lands, or the count of
        abandoned rows in matches changes, even when Home's latest match by play time stays the same. Live-only
        writes leave it alone."""
        if not (isinstance(stamp, tuple) and len(stamp) >= 2 and stamp[0] == "content"):
            return None
        _, _, g_rows, rev, ab_rows = stamp[1]
        by_pid = {10: [0, 0, 0], 11: [0, 0, 0], 13: [0, 0, 0]}
        for row in g_rows:
            slot = by_pid.get(row[3])
            if slot is not None:
                slot[0] += 1
                slot[1] = row[0]
                if row[2]:
                    slot[2] += row[0]
        parts = [f"{name}={by_pid[pid][0]}:{by_pid[pid][1]}:{by_pid[pid][2]}"
                 for pid, name in ((10, "1v1"), (11, "2v2"), (13, "3v3"))]
        parts.append(f"r={rev}:{len(ab_rows)}")
        return "|".join(parts)

    def _latest_report(self):
        db_path = Path(self._db_path())
        wal = db_path.with_name(db_path.name + "-wal")  # WAL mode: a commit may touch only the database's -wal file
        db_mtime = (_mtime(db_path), _mtime(wal), _size(wal))
        try:
            stamp = self._latest_stamp(db_path, db_mtime)
        except Exception as exc:
            _log_exc("latest match read", exc)
            return {"ok": False, "error": "Your latest match didn't load. Try again."}
        live = self._latest_live(stamp)
        if isinstance(live, dict) and live.get("ok") is False:
            return live
        progress_rev = self._progress_rev(stamp)
        from backpost import matches
        if live is not None:  # A live-only match newer than every analysed game (its replay comes later)
            from backpost.debrief import EMPTY, TEXT
            card = matches.live_fields(live, self._reports, band=live.get("band"))  # Own band
            out = {"latest": {"name": None, "url": None, **card},
                   "empty": dict(EMPTY), "text": dict(TEXT)}
            if progress_rev is not None:
                out["progress_rev"] = progress_rev
            return out
        try:
            gid = self._latest_game_id(stamp)
        except Exception as exc:
            _log_exc("latest match read", exc)
            return {"ok": False, "error": "Your latest match didn't load. Try again."}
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
                    return {"ok": False, "error": "Your latest match didn't load. Try again."}
            from backpost.debrief import EMPTY  # R50a: Home's empty-state strings are the overlay's
            result = {"latest": latest, "empty": dict(EMPTY)}
            if progress_rev is not None:
                result["progress_rev"] = progress_rev
            self._latest_cache = (key, result)
        return dict(result)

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
                                   {"ok": True, "m": None}, error="Your latest match didn't load. Try again.")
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

    # The native Matches view. Each call reads the data root's database read-only and never raises. One answer is one
    # view: a game the engine stores between two of its reads is in all of it or in none.
    def _read(self, fill, missing: dict, error: str = "Matches didn't load. Try again.", *,
              timeout: float | None = None) -> dict:
        from backpost import journal
        from backpost.db import connect_readonly, one_view, schema_ready

        path = Path(self._db_path())
        if not path.is_file():
            return missing
        wait = getattr(self, "_read_timeout", journal.READ_TIMEOUT_S) if timeout is None else timeout
        try:
            con = connect_readonly(path, timeout=wait)  # Never migrates
            try:
                if not schema_ready(con):
                    return missing
                with one_view(con):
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

    def live_match(self, guid) -> dict:
        """Targeted lookup for one live-only match by GUID across the whole history."""
        from backpost import matches
        cfg = self._cfg_or_none()
        return win_format.stamp(self._read(
            lambda con: matches.live_match(con, self._reports, cfg, str(guid or "")),
            {"ok": False, "error": "No matches yet."},
            error="This match didn't load. Try again."))

    def run_list(self) -> dict:
        """The Rocket League runs newest first ({id, state, started_at, ended_at, date, matches, wins,
        losses}); empty runs are listed with state 'empty'. the app controller (ui/src/shell/controller.ts) calls it as api().sessions()."""
        cfg = self._cfg_or_none()
        return win_format.stamp(self._read(lambda con: session_list(con, cfg), {"ok": True, "sessions": []},
                                           error="Sessions didn't load. Try again."))

    sessions = run_list  # the JS name (the run list keeps it; the gap-rule focus.sessions is gone)

    def session(self, session_id, band=None, sort=None, follow=False) -> dict:
        """One Rocket League run for the Session page (session_detail). Optional `band` (rank key or {mode: rank key}
        map) and `sort` ('rank' | 'toward' | 'away') for the session table. `follow`: the Session page shows it now
        (Home's card asks without it)."""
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
            lambda con: {**session_detail(con, sid, self._reports, cfg, rl_up=rl_up, band=band, sort=sort,
                                          follow=follow is True),
                         "empty": dict(EMPTY),
                         "text": dict(TEXT)},
            {"ok": False, "error": "No sessions yet."},
            error="This session didn't load. Try again."))

    def session_progress(self, session_id) -> dict:
        """The closing run's match strip alone (session_strip.answer), for the page's short poll: no card, no stat and
        no fetch. The page asks `session` for the rest when this answer shows a new state or another count."""
        try:
            sid = int(session_id)
        except (TypeError, ValueError):  # silent: a bad id from the page is refused with player text
            return {"ok": False, "error": "Unknown session."}
        from backpost import opener, session_strip
        cfg = self._cfg_or_none()

        def rl_up() -> bool:
            with opener.fresh_checks():
                return opener.rl_up_or_unknown()

        return self._read(
            lambda con: session_strip.answer(con, sid, cfg, rl_up=rl_up),
            {"ok": False, "error": "No sessions yet."}, error="This session didn't load. Try again.")

    def progress(self, playlist, range_="last8", band=None) -> dict:
        """One playlist's sessions for the Progress page, `range_` "last8" or "all"
        (backpost/progress.py). `band` the rank band the page compares with (None: the default)."""
        from backpost import progress
        pids = self._configured_player_ids()
        cfg = self._cfg_or_none()
        target_rank = getattr(cfg, "target_rank", None)
        return self._read(
            lambda con: {**progress.progress(con, str(playlist), str(range_), band=band, player_ids=pids),
                         **_progress_views(con, str(playlist), str(range_), band,
                                           target_rank=target_rank, player_ids=pids)},
            progress.empty(str(playlist), str(range_)),
            error="Progress didn't load. Try again.",
        )

    def set_target_rank(self, rank, change=0) -> dict:
        """Persist a whole target rank (rank_benchmarks.BAND_ORDER) into config.yaml. `change`: _data_change."""
        from backpost import app_settings
        with self._config_edit(change) as blocked:
            if blocked:
                return {"ok": False, "error": blocked, "data_change": self._data_change}
            res = app_settings.save_target_rank(self._config, str(rank or ""))
        if res.get("ok"):
            self._latest_cache = None
        return res

    def match(self, game_id, band=None) -> dict:
        """One match for the Match view (backpost/matches.py match_detail)."""
        from backpost import matches
        try:
            gid = int(game_id)
        except (TypeError, ValueError):  # silent: a bad id from the page is refused with player text
            return {"ok": False, "error": "Unknown match."}
        cfg = self._cfg_or_none()
        return self._read(lambda con: matches.match_detail(con, gid, self._reports, cfg, band=band),
                          {"ok": False, "error": "No matches yet."},
                          error="This match didn't load. Try again.")

    def match_stats(self, game_id, band=None) -> dict:
        """Every stored stat of one match for the Match page's All stats tab (backpost/stat_list.py); read-only."""
        from backpost import stat_list
        pids = self._configured_player_ids()
        return self._read(lambda con: stat_list.match_stat_list(con, game_id, band=band, player_ids=pids),
                          {"ok": False, "error": "No matches yet."},
                          error="Match stats didn't load. Try again.")

    def progress_stats(self, playlist=None) -> dict:
        """The Progress page's stat picker: every stat the owner's rows hold (backpost/stat_list.py); read-only.
        `playlist` ("2v2" / "3v3") keeps the stats and their game counts to the page's playlist."""
        from backpost import stat_list
        asked = str(playlist) if playlist is not None else None
        pids = self._configured_player_ids()
        return self._read(lambda con: stat_list.owner_stat_keys(con, asked, player_ids=pids),
                          {"ok": True, "playlist": None, "default": [], "groups": [], "stats": {}},
                          error="Stat list didn't load. Try again.")

    def progress_trend(self, playlist, range_, key, band=None) -> dict:
        """One stored stat of the owner over time in one playlist and range (backpost/progress.py stat_trend).
        `band` the rank band of the trend's strip (None: the own band)."""
        from backpost import progress
        pids = self._configured_player_ids()
        return self._read(
            lambda con: progress.stat_trend(con, str(playlist), str(range_), str(key or ""), band=band,
                                            player_ids=pids),
            {"ok": False, "error": "No matches yet."},
            error="Stat trend didn't load. Try again.",
        )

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
            from backpost import debrief, journal, stat_list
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
                    model = debrief.game_model(con, game["id"], frames=False, cfg=cfg, include_stat_cards=True)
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
                kickoff = None
                try:  # The hero's band chip: rank at kickoff when known, else own rank name, else 'Rank not read yet'
                    from backpost import rank_benchmarks
                    kickoff = rank_benchmarks.kickoff_rank(con, game["playlist_id"], game.get("player_id"),
                                                           game.get("match_guid"))
                    known_label = (kickoff["label"] if kickoff
                                   else rank_benchmarks.known_own_label(con, game["playlist_id"],
                                                                        game.get("player_id")))
                    card["rank_known"] = known_label is not None
                    card["band_label"] = known_label or rank_benchmarks.NO_RANK_LABEL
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
                    card["table"] = matches.stat_table(con, game, matches.CARD_KEYS,
                                                       band=kickoff["band"] if kickoff else None, kickoff=kickoff)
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
    def _cfg_or_none(self, file=None):
        """config.yaml (match views), or None when it does not load. `file`: that one, for a read that must stay in one
        data folder."""
        try:
            from backpost import config
            return config.load(file or self._config)
        except Exception:  # silent: the engine reports a config error itself
            return None

    def _db_path(self) -> str:
        return str((self._reports.parent / brand.DB_NAME).resolve())

    # rate_moment and moment_ratings (a rating of a retired text line) are gone; no page called them.

    # Settings (design section 7). Secrets never leave app_settings (form_values holds no secret key).
    # The product never pulls from ballchasing.com, so the payload has no token key; a token left in an old config.yaml
    # or the DPAPI store is ignored here (the owner's tools/medians_pull.py reads it). The key of Share ranked replays
    # only uploads, and no answer holds it (replays_share_on).
    # The Rank medians row left the page, and with it the payload's rank_medians.
    def settings(self):
        from backpost import app_settings, config, paths, whats_new
        file, change = self._folder()
        ver = _version_text()
        notes = whats_new.current(ver)
        dismissed = sorted(app_settings.dismissed_setup_offers())
        try:
            cfg = config.load(file)
            form = app_settings.form_values(file, cfg=cfg)
            form.update(_appearance_values(file, cfg=cfg))
            form.update(_lobby_values(file, cfg=cfg))
        except config.ConfigError:  # silent: the settings page shows check_config's text
            return {"form": None, "error": app_settings.check_config(file).text, "data_change": change,
                    "path": str(file), "version": ver,
                    "whats_new": notes, "setup_offers_dismissed": dismissed,
                    "replay_download": app_settings.replay_download_state(),
                    "support": bool(_support_address())}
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
        backup_info = backup.copies_info(cfg, root=file.parent) if cfg is not None else None
        documents = Path(self._check_env()["documents"])
        demos = (app_settings._demos_folder(cfg, documents) if cfg is not None
                 else documents / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS)
        replay_folder = {
            "path": str(demos),
            "exists": demos.is_dir(),
            "configured": bool(cfg and cfg.demos_dir),
        }
        dl_custom = paths.replay_download_dir(cfg) if cfg is not None else None
        replay_download_info = (
            {"path": str(dl_custom), "exists": paths.dir_exists(
                dl_custom, warn_module="app", warn_label="replay download folder check",
                once="app-replay-download-dir-check")}
            if dl_custom is not None else None
        )
        return {"form": form, "error": None, "path": str(file), "data_change": change,
                "backup_info": backup_info,
                "replay_folder": replay_folder,
                "replay_download_info": replay_download_info,
                "slots": slots, "defaults": _binding_defaults(),
                "version": ver, "whats_new": notes,
                "setup_offers_dismissed": dismissed,
                "replay_download": app_settings.replay_download_state(),  # The version line; None when it cannot be read
                "support": bool(_support_address())}  # Help draws the Support link only while true

    def save_settings(self, form, change=0):
        """Apply the changed form keys to config.yaml's text and save it through the validated path. A change the
        engine reads only at its start restarts watching by itself (_restart_when_free); the reply is {ok, message}
        and asks for no restart. A key that is not a form key (an old switch: live, overlay_opacity, coach_voice) is
        ignored. `change`: _data_change."""
        from types import SimpleNamespace
        from backpost import app_settings, backup, config, display_scale, lobby, paths
        with self._config_edit(change) as blocked:
            if blocked:
                return {"ok": False, "message": blocked, "data_change": self._data_change}
            token_store.migrate(self._config)  # An old yaml token goes to the store before any rewrite
            try:
                current = app_settings.form_values(self._config)
                current.update(_appearance_values(self._config))
                current.update(_lobby_values(self._config))
                text = app_settings.read_text(self._config)
            except config.ConfigError:  # silent: the settings page shows a fix-it message
                return {"ok": False, "message": SETTINGS_TEXT_MISTAKE}
            except OSError as exc:
                warn("app", app_settings.without_path(exc), "save settings: read settings")
                return {"ok": False, "message": app_settings.io_problem("read your settings", exc)}
            changes = {}
            for key in app_settings.FORM_KEYS + APPEARANCE_KEYS + LOBBY_KEYS + JOURNAL_KEYS:
                if not isinstance(form, dict) or key not in form:
                    continue
                value = form[key]
                if key == "player_ids":
                    if value is None:
                        items = []
                    elif isinstance(value, str):
                        items = value.splitlines()
                    elif isinstance(value, (list, tuple)):
                        items = value
                    else:
                        return {"ok": False, "field": "player_ids", "message": "player_ids must be a list of account IDs."}
                    value = [str(v).strip() for v in items if str(v).strip()]
                elif key in ("demos_dir", "backup_dir", "replay_download_dir"):
                    value = str(value or "").strip()
                elif key == "display_scale":
                    try:
                        value = display_scale.parse_scale("auto" if value is None else value)
                    except ValueError as exc:
                        _say(f"app: display_scale refused: {exc}")
                        return {"ok": False, "field": "display_scale",
                                "message": "Display size must be Auto-size or 50% to 200% in steps of 10."}
                elif key == "show_session_on_close":
                    if not isinstance(value, bool):
                        return {"ok": False, "field": "show_session_on_close",
                                "message": "Show the session must be on or off."}
                elif key == "replay_download_folder":
                    if not isinstance(value, str) or value.strip().lower() not in config.REPLAY_DOWNLOAD_FOLDERS:
                        return {"ok": False, "field": "replay_download_folder",
                                "message": "Choose Game's folder or Backpost folder."}
                    value = value.strip().lower()
                elif key in PAD_KEYS:
                    normalized = lobby.normalize_pad(value)
                    if normalized is not None:
                        value = normalized
                elif key == "lobby_records":
                    if not isinstance(value, str) or value not in lobby.RECORDS_SCOPES:
                        return {"ok": False, "field": "lobby_records",
                                "message": "Pick one of the three choices for With and Vs records."}
                if value != current[key]:
                    changes[key] = None if key in ("demos_dir", "backup_dir", "replay_download_dir") and value == "" else value
            # Choosing Game's folder or Backpost folder clears any custom replay_download_dir so the choice takes effect
            if (isinstance(form, dict) and "replay_download_folder" in form
                    and not (isinstance(form.get("replay_download_dir"), str) and form["replay_download_dir"].strip())
                    and current["replay_download_dir"]):
                changes["replay_download_dir"] = None
            # A coach_voice key in the form is not a form key any more: it is ignored, with no error (so are
            # live and overlay_opacity, whose rows left; the engine uses their defaults)
            if not changes:
                return {"ok": True, "message": "No changes."}
            if changes.get("demos_dir") and not Path(changes["demos_dir"]).is_dir():
                return {"ok": False, "field": "demos_dir", "message": "That folder does not exist. Pick a folder that exists."}
            if changes.get("replay_download_dir"):
                cfg = config.load(self._config)
                dl_target = paths.replay_download_dir(
                    SimpleNamespace(replay_download_dir=changes["replay_download_dir"], data_dir=cfg.data_dir)
                )
                if dl_target is None or not paths.dir_exists(
                        dl_target, warn_module="app", warn_label="replay download folder check",
                        once="app-replay-download-dir-save"):
                    return {"ok": False, "field": "replay_download_folder",
                            "message": "That folder does not exist. Pick a folder that exists."}
                refusal = backup.test_writable_folder(dl_target, self._config.parent, kind="replay download")
                if refusal:
                    return {"ok": False, "field": "replay_download_folder", "message": refusal}
            if changes.get("backup_dir") and not _backup_parent_ok(self._config, changes["backup_dir"]):
                return {"ok": False, "field": "backup_dir", "message": BACKUP_DIR_MISSING}
            if "backup" in changes or "backup_dir" in changes:
                # A settings file from before 0.2.9 may hold no switch and no folder: what is in use now is written
                # with the change, so a new folder neither stops backup (it holds no copy yet) nor starts it (its copies)
                cfg = config.load(self._config)
                changes = {"backup": current["backup"], **backup.found_settings(cfg, self._config.parent), **changes}
                if changes["backup"] and not (changes["backup_dir"] if "backup_dir" in changes else cfg.backup_dir):
                    return {"ok": False, "field": "backup_dir", "message": backup.FOLDER_NEEDED}
            error = app_settings.save_text(self._config, app_settings.apply_form(text, changes))
        if error:
            if "player_ids" in error:  # Player words under the field; the log keeps
                _say(f"app: settings save refused: {error}")  # the path and key (the settings text holds the yaml)
                return {"ok": False, "field": "player_ids",
                        "message": PLAYER_IDS_MISSING if "required" in error else PLAYER_IDS_INVALID}
            return {"ok": False, "message": error}
        if "display_scale" in changes and self._app is not None:
            new_scale = changes["display_scale"]
            with self._app._display_scale_lock():
                self._app._display_scale = new_scale
            threading.Thread(target=self._app._apply_zoom, kwargs={"resize": True},
                             name="backpost-settings-scale", daemon=True).start()
        if set(changes) & {"demos_dir", "backup", "backup_dir", "replay_download_folder", "replay_download_dir"}:
            self._replay_count_cache = None
            with self._disk_lock:
                self._disk_at = None
        if not set(changes) - set(APPEARANCE_KEYS + LOBBY_KEYS):  # Applies at once; overlay at next sheet
            return {"ok": True, "message": SAVED_NOTICE}
        self.run_checks()
        return self._saved_reply("settings saved")

    def dismiss_setup_offer(self, offer):
        """Persist a 'Not now' of Setup ('controller' or 'backup')."""
        from backpost import app_settings
        key = str(offer or "").strip().lower()
        error = app_settings.dismiss_setup_offer(key)
        dismissed = sorted(app_settings.dismissed_setup_offers())
        if error:
            return {"ok": False, "message": error, "dismissed": dismissed}
        return {"ok": True, "message": "", "dismissed": dismissed}

    def _save_display_scale(self, value) -> str | None:
        """Persist display_scale to config.yaml through the validated save path; no engine restart.
        Not on the JS bridge (leading underscore). Returns None on success, else the error message."""
        from backpost import app_settings, config
        with self._config_edit() as blocked:
            if blocked:
                return blocked
            try:
                text = app_settings.read_text(self._config)
            except FileNotFoundError as exc:
                warn("app", exc, "display scale: no config.yaml yet, one is written")
                text = config.bootstrap_text()
            except OSError as exc:
                warn("app", app_settings.without_path(exc), "display scale: read settings")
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

    def apply_bindings(self, pending, change=0):
        """Save the shortcuts that the Shortcuts card changed. `pending` maps any subset of the six slots to a value: key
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
        with SETTINGS_TEXT_MISTAKE, and one that may not be edited now with the text of _config_edit. `change`:
        _data_change."""
        from backpost import app_settings, config, hotkeys, lobby
        with self._config_edit(change) as blocked:
            try:
                if not blocked:
                    cfg = config.load(self._config)
                    text = app_settings.read_text(self._config)
            except (OSError, config.ConfigError) as exc:
                warn("app", exc, "apply bindings read")
                blocked = SETTINGS_TEXT_MISTAKE
            if blocked:
                return {"ok": False, "data_change": self._data_change,
                        "slots": {slot: {"state": "refused", "reason": blocked,
                                         "value": None, "label": hotkeys.NOT_SET} for slot in BINDING_SLOTS}}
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
        While an update installs or a backup restore runs (their held stops) it waits: its start would run an engine
        meanwhile."""
        if self._root_if_due() is not None:
            return True
        with self._restart_lock:
            why = self._restart_due
        if why is None:
            return False
        if getattr(self._updater, "applying", False) or self._restoring:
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

    def _root_if_due(self) -> threading.Thread | None:
        """Begin the switch to the data folder that waits (_move_root) when nothing holds it now. The answer is the
        switch's thread, else None. The switch also does the waiting restart of watching: the new start reads the
        saved settings."""
        with self._restart_lock:
            root = self._root_due
        if root is None or self._root_waits(root):
            return None
        thread = threading.Thread(target=self._move_root, args=(False,), name="backpost-data-folder", daemon=True)
        thread.start()
        return thread

    def _root_waits(self, root: Path) -> bool:
        """True while the switch to data folder `root` must wait: an update installs (the new version reads
        settings.json), Rocket League runs or its state is unknown (a fresh check), a match is live, or the folder has
        no config.yaml now (its drive is gone, or the file went after the pick restored it)."""
        if getattr(self._updater, "applying", False):
            return True
        why = None
        if self._rl_state() is not False or self._live_match():
            why = "applies when Rocket League is closed"
        elif not os.path.isfile(root / "config.yaml"):
            why = "waits: it is not there or has no config.yaml"
        with self._restart_lock:
            say, self._root_waiting = why not in (None, self._root_waiting), why
        if say:
            _app_log(self._sup, f"app: data folder {root} {why}")
        return why is not None

    def _move_root(self, wait: bool = True) -> None:
        """Move to the data folder that waits (_root_due), with no restart of the app: the engine stops, Api, the log
        and the feed move to the folder (_rebind_root, as a held start's pick) and the engine starts there (no start
        while the user's Off stands). A folder that must wait stays due. Switches run one after the other, and each
        reads the newest pick and asks _root_waits only when its turn comes: the stop before it may take long enough
        for Rocket League to start. `wait` False gives up when another switch runs. After a fault the engine goes on
        in the folder that is still in use (_start_in_use)."""
        if not self._switch_lock.acquire(blocking=wait):
            return
        try:
            with self._restart_lock:
                root = self._root_due
                if root is not None and not self._root_repaired and root == self._config.parent.resolve():
                    self._root_due = root = None
            if root is None or self._root_waits(root):
                return
            with self._restart_lock:
                if self._root_due != root:  # A newer pick: its own call waits for this lock
                    return
                self._root_due, self._root_repaired = None, False
                self._restart_due, self._restart_waiting = None, False
            try:
                self._sup.cwd = root  # First: a start that comes from elsewhere meanwhile runs in the new folder
                self._sup.stop(source="data folder")  # as restart_watching
                self._restore_settings(root / "config.yaml")
                if not os.path.isfile(root / "config.yaml"):  # Gone during the stop: its settings would be defaults
                    raise FileNotFoundError(f"{root} has no config.yaml")
                self._rebind_root(root)
                page = getattr(self._app, "root_changed", None)  # The page drops the old folder's answers now
                if page is not None:
                    page()
            except Exception as exc:
                _log_exc(f"change to data folder {root}", exc)
                with self._restart_lock:
                    self._root_failed = root
            finally:
                self._start_in_use()
        finally:
            self._switch_lock.release()

    def _restore_settings(self, file: Path) -> bool:
        """Restore a missing or damaged config.yaml `file` from its .bak, with its log line. True when it did."""
        from backpost import app_settings
        with self._config_lock:
            restored = app_settings.restore_config(file)
        if restored:
            _app_log(self._sup, restored)
        return restored is not None

    def _start_in_use(self) -> None:
        """The start that ends a folder switch, in the folder in use. After a fault that folder may have lost its
        config.yaml too: the start is then held, as at the app's start, since the settings would load as the defaults."""
        self._sup.cwd = self._config.parent
        self._restore_settings(self._config)
        if os.path.isfile(self._config):
            self._sup.start(source="data folder")
            return
        text = frozen.missing_root_text(self._config.parent)
        with self._config_lock:
            self._root_problem = text
        self._sup.hold_config_error(text, self._still_held)

    def _still_held(self) -> str | None:
        """What a held engine asks at each start (Supervisor.hold_config_error): the text that still stands, else None
        with Api, the log and the feed on the engine's folder. A folder that the pick has bound is not bound again."""
        found, text = _start_root()
        if text is not None:
            with self._config_lock:
                self._root_problem = text
            return text
        self._sup.cwd = found
        if self._root_problem is not None or self._config.parent.resolve() != Path(found).resolve():
            self._rebind_root(found)
        return None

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
        """Settings' Copy diagnostics. The redacted zip (backpost/diagnostics.py) goes to Downloads, and onto the
        clipboard as a file unless some player names may still be in it (then ok False, with its path); nothing leaves
        the PC. {ok, path, text}. The page passes no folder (the bridge method takes no argument); tests call
        _copy_diagnostics."""
        return self._copy_diagnostics()

    def _diagnostics_names(self, cfg) -> tuple[list[str], str]:
        """Read-only display names for diagnostics redaction (Epic sign-in, newest replay; diagnostics.build adds those
        of config.yaml and the database) and what could not be read ("" when all was). Each source is read on its own,
        so a broken one loses no name of another.
        Never calls roster() or _take_signed_in(), so config.yaml and the engine stay untouched."""
        from backpost import config_redact, epic, paths, roster
        names: list[str] = []
        unread: list[str] = []
        try:
            acct = epic.account()
            if isinstance(acct, dict):
                display = str(acct.get("display_name") or "").strip()
                if display:
                    names.append(display)
            elif fsutil.exists(epic.tokens_path()):  # account() answers "signed out" for a sign-in it can't read
                unread.append("the Epic account")
        except Exception as exc:
            warn("app", exc, "diagnostics: Epic account name", once="app-diag-epic-name")
            unread.append("the Epic account")
        try:
            for folder in paths.replay_watch_dirs(cfg):
                for player in roster.replay_players(folder, strict=True):
                    if player["name"] != player["id"]:
                        names.append(str(player["name"]).strip())
            # Settings that don't load give the game's default folder, which can't answer for the folder they name
            missed = cfg is None and fsutil.is_file(self._config) and config_redact.read(self._config).replay_folder
        except Exception as exc:
            warn("app", without_path(exc), "diagnostics: replay names", once="app-diag-replay-names")
            missed = True
        if missed:
            unread.append("the newest replay")
        return names, ", ".join(unread)

    @staticmethod
    def _diagnostics_game_roots(env: dict) -> list[object]:
        """The folders of _check_env that a log can name: Documents, and the game's folder when the player chose it."""
        from backpost import app_settings
        roots: list[object] = [env["documents"]]
        try:
            install = app_settings.find_install(env["manifests_dir"], env["default_roots"], env["installs_file"])
        except Exception as exc:
            warn("app", without_path(exc), "diagnostics: game folder", once="app-diag-game-folder")
            return roots
        if install is not None and install not in [Path(root) for root in env["default_roots"]]:
            roots.append(install)
        return roots

    def _copy_diagnostics(self, dest=None, copy=None):
        """copy_diagnostics with the zip's folder `dest` and the clipboard step `copy` (tests). Not on the bridge
        (pywebview leaves out names that start with "_")."""
        from backpost import app_settings, backup, diagnostics, paths
        lines = []
        for item in self.checks()["items"]:
            lines.append(f"{item['label']}: {item['level']}: {item['text']}".rstrip())
            if item.get("title"):  # the row's tooltip: the file it read, the values found, the read error
                lines.append(f"  {item['title']}")
        cfg = self._cfg_or_none()
        home = Path.home()
        dest_dir = dest or diagnostics.downloads_dir()
        known_names, names_problem = self._diagnostics_names(cfg)
        env = _check_env()
        # The folder of a Portable copy as a root of its own: the first line of an older crash file names it in front of
        # the version, which goes too when nothing tells where the folder ends
        extra_roots: list[object] = [dest_dir, Path(sys.executable).parent, *self._diagnostics_game_roots(env)]
        missing = frozen.missing_root()
        if missing is not None:
            extra_roots.append(missing)
        if cfg is not None:
            try:
                extra_roots.append(paths.demos_dir(cfg))
            except Exception as exc:
                warn("app", exc, "diagnostics: replay folder", once="app-diag-demos-dir")
            dl_custom = paths.replay_download_dir(cfg)
            if dl_custom is not None:
                extra_roots.append(dl_custom)
            backups = backup._abs_target(cfg, self._config.parent)  # The Backup folder row names it in the checks text
            if backups is not None:
                extra_roots.append(backups)
        custom_roots = diagnostics.filter_custom_roots(extra_roots, home=home)
        try:
            path, names_left = diagnostics.build(
                dest_dir, state_dir=frozen.state_dir(), data_dir=self._sup.log_dir.parent,
                user_name=os.environ.get("USERNAME", ""), home=home, checks="\n".join(lines) + "\n",
                config_path=self._config, names=known_names, path_roots=custom_roots,
                usual_roots=env["default_roots"], names_problem=names_problem)
        except OSError as exc:
            self._sup._log(f"app: diagnostics zip failed: {type(exc).__name__}: {exc.strerror or exc}")
            return {"ok": False, "path": "", "text": app_settings.io_problem("save the diagnostics zip", exc)}
        if names_left:  # off the clipboard, so no paste shares the zip before the player has read the warning
            self._sup._log(f"app: diagnostics saved: {path.name}; not copied: some player names may still be in it")
            return {"ok": False, "path": str(path), "text": diagnostics.NAMES_LEFT_TEXT}
        problem = (copy or diagnostics.copy_file_to_clipboard)(path)
        self._sup._log(f"app: diagnostics saved: {path.name}" + (f"; not copied: {problem}" if problem else ""))
        if problem:
            return {"ok": True, "path": str(path),
                    "text": f"Saved to Downloads as {path.name}. It couldn't be copied: attach it from Downloads."}
        return {"ok": True, "path": str(path), "text": diagnostics.DONE_TEXT}

    # Data folder, Start with Windows, updates (design section 8).
    def data_folder(self):
        file, change = self._folder()
        return {"path": str(file.parent), "data_change": change, "default": str(frozen.default_root(REPO)),
                "configured": frozen.configured_root() is not None}

    def restore_list(self):
        """The Restore page's list: the backup copies with date, match count, Journal count and size, beside the counts
        of the current data (restore.list_copies). A folder that the player looked in before is forgotten."""
        self._look_in = None
        return self._restore_list()

    def _restore_list(self) -> dict:
        from backpost import restore
        file, change = self._folder()
        return {**restore.list_copies(self._backup_cfg(file), file.parent, look_in=self._look_in), "data_change": change}

    def _backup_cfg(self, file):
        """config.yaml for a read of the copies. Settings that cannot be read name no backup folder: then only the old
        OneDrive places are read."""
        from types import SimpleNamespace
        return self._cfg_or_none(file) or SimpleNamespace(backup_dir=None, backup=False)

    def restore_look_in(self):
        """The Restore page's "Look in a folder…": the folder window, then restore_list with the copies of that folder
        too. The folder is kept here, for restore_backup, and saved nowhere; a cancel answers changed False."""
        from backpost import backup
        chosen, reply = self._pick_folder_dialog(self._backup_start())
        if chosen is None:
            return reply
        self._look_in = backup.copies_folder(chosen)
        return self._restore_list()

    def restore_backup(self, copy_id, kind="backup", change=0):
        """Restore the backup copy `copy_id`, one of the folder looked in (`kind` "folder", restore_look_in), or undo a
        restore with the copy it kept (`kind` "safety"). The copy is checked first; then the engine stops and stays
        stopped until the restore ends (restore.execute_restore). The reply carries a new data_change whenever the data
        changed, so every page reads again."""
        from backpost import restore
        look_in = self._look_in
        if not self._switch_lock.acquire(blocking=False):
            return {"ok": False, "message": "Another folder change or restore is already running."}
        stopped, result = False, {"ok": False, "message": restore.NOT_CHANGED}
        try:
            with self._config_lock:
                blocked = self._moved(change) or self._root_problem
                if blocked:
                    return {"ok": False, "message": blocked, "data_change": self._data_change}
                file = self._config
            root = file.parent.resolve()
            cfg = self._backup_cfg(file)
            blocked = self._restore_waits() or restore.validate_copy(cfg, root, copy_id, kind=kind, look_in=look_in)[2]
            if blocked is None:
                with self._write_lock:  # A Journal write in flight ends first
                    self._restoring = True
                blocked = self._restore_waits()  # Again: the check of the copy can take minutes
            if blocked:
                return {"ok": False, "message": blocked}
            stopped = True
            self._sup.stop(source="restore", hold=True)
            result = restore.execute_restore(cfg, root, copy_id, kind=kind, look_in=look_in)
            if result["ok"] or result.get("changed"):
                result["data_change"] = self._data_replaced()
        except Exception as exc:
            _log_exc("restore backup", exc)
        finally:
            self._restoring = False
            try:
                if stopped:
                    self._start_in_use()
                    self.run_checks()
            finally:
                self._switch_lock.release()
        return result

    def _restore_waits(self) -> str | None:
        """Why a restore cannot begin now, in the player's words."""
        if getattr(self._updater, "applying", False):
            return "An update is installing right now. Wait for Backpost to restart."
        if self._rl_state() is not False:
            return "Close Rocket League before restoring a backup."
        if self._live_match():
            return "Wait until your match ends before restoring a backup."
        return None

    def _data_replaced(self) -> int:
        """The data in the folder in use is another one now: the cached answers go and the pages read again, as after
        _rebind_root. The answer is the new _data_change."""
        with self._config_lock:
            if self._database_marked_damaged(self._db_path()):
                self._sup.database_damaged = False
                if hasattr(self._sup, "database_damaged_root"):
                    self._sup.database_damaged_root = None
            with self._disk_lock:
                self._disk_at = None
            self._drop_folder_answers()
            with self._checks_lock:
                self._checks = {}
                self._data_change += 1
                change = self._data_change
        page = getattr(self._app, "root_changed", None)
        if page is not None:
            page()
        return change

    def open_folder(self, which="data"):
        """Open a Backpost folder in Explorer. "data": the data folder (the database stop states' folder action);
        "backup": the backup copy with the most history (backup.fullest_good); "logs": the engine log folder.
        Opens it in Explorer and nothing else: no file is copied, moved, written or deleted (except creating an absent
        logs folder). Refused under BACKPOST_NO_LAUNCH or a test run (rl_launch's guard). {"ok", "path"}."""
        from backpost import backup, config, rl_launch
        root = self._config.parent
        folder = root
        if which == "backup":
            try:
                folder = backup.fullest_good(config.load(self._config), root=root)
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
        """Settings' Change button: a folder dialog, then save_data_root. A missing or damaged config.yaml is restored
        from its .bak first; a folder that still has none is refused and nothing is saved. The folder applies now
        (ROOT_APPLIED, sent once the engine has moved) or, with waiting True, when Rocket League closes (ROOT_NOTICE).
        A pick of the folder in use stops nothing and drops a folder that waits; a held engine starts on any pick. The
        reply says what became of this pick: ok False with no message when the change failed, `superseded` when a
        newer pick took its place."""
        from backpost import app_settings
        chosen, reply = self._pick_folder_dialog(self._config.parent)
        if chosen is None:
            return reply
        restored = self._restore_settings(chosen / "config.yaml")
        if not os.path.isfile(chosen / "config.yaml"):
            return {"ok": False, "message": app_settings.NO_CONFIG}
        error = app_settings.save_data_root(chosen)
        if error:
            return {"ok": False, "message": error}
        held = self._sup.status().state == "config_error"
        with self._restart_lock:
            # Also a pick after a failed switch or during a held start: the engine never took the folder
            self._root_repaired = (restored or self._root_problem is not None or self._root_failed == chosen
                                   or (self._root_repaired and self._root_due == chosen))
            self._root_due, self._root_picked, self._root_waiting = None if held else chosen, chosen, None
            self._root_failed = None
        if held:  # The held engine starts on the picked root
            with self._switch_lock:
                self._rebind_root(chosen)  # Api, the log and the feed follow the engine there, no restart
                self._sup.cwd = chosen
                self._sup.start()
        else:
            self._move_root()
        return self._pick_reply(chosen)

    def _pick_folder_dialog(self, initial: Path) -> tuple[Path | None, dict]:
        """A native folder window that starts at `initial`, else its parent, else the home folder: (the picked folder,
        {}), or (None, the page's answer) after a cancel or a fault."""
        window = getattr(self._app, "window", None)
        if window is None:
            return None, {"ok": False, "message": "No window"}
        import webview
        from backpost import paths
        start = next((f for f in (initial, initial.parent)
                      if paths.dir_exists(f, warn_module="app", warn_label="folder dialog start",
                                          once="app-folder-dialog-start")), Path.home())
        try:
            picked = window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(start))
        except Exception as exc:
            _log_exc("folder dialog", exc)  # The raw error goes to the log only
            return None, {"ok": False, "message": "The folder picker didn't open. Try again."}
        if not picked:
            return None, {"ok": True, "message": "", "changed": False}
        return Path(picked[0] if isinstance(picked, (list, tuple)) else picked).resolve(), {}

    def _choose_folder(self, key: str, initial: Path, change) -> dict:
        """The folder window for the setting `key`, then save_settings: its reply with changed and path."""
        chosen, reply = self._pick_folder_dialog(initial)
        if chosen is None:
            return reply
        reply = self.save_settings({key: str(chosen)}, change=change)
        return {**reply, "changed": reply["ok"], "path": str(chosen)}

    def _backup_start(self) -> Path:
        """Where the folder window opens for the backup folder: the folder in use, else the home folder."""
        from backpost import backup
        cfg = self._cfg_or_none()
        return (backup._abs_target(cfg, self._config.parent) if cfg is not None else None) or Path.home()

    def choose_backup_folder(self, turn_on=False, change=0):
        """The folder window for the backup folder, for Settings' "Choose…" and, with `turn_on`, for Setup's "Choose
        folder…" and Settings' switch while no folder is chosen: those also turn backup on. The copies get a folder of
        their own in the pick, where a write is tested first (backup.prepare_folder); after a refusal the earlier folder
        stays. Copies in the earlier folder stay there, and the answer says how many."""
        from backpost import backup
        chosen, reply = self._pick_folder_dialog(self._backup_start())
        if chosen is None:
            return reply
        root, cfg = self._config.parent, self._cfg_or_none()
        folder, made, refusal = backup.prepare_folder(chosen, root)
        if folder is None:
            return {"ok": False, "field": "backup_dir", "message": refusal, "changed": False}
        earlier = backup._abs_target(cfg, root) if cfg is not None else None
        kept = ([] if earlier is None or backup._same_path(earlier, folder)
                else backup.own_copies(earlier, backup.source_id(root, create=False)))
        reply = self.save_settings({"backup_dir": str(folder), **({"backup": True} if turn_on is True else {})},
                                   change=change)
        if not reply["ok"]:
            if made:
                backup.drop_empty_folder(folder)
            return {**reply, "changed": False}
        if kept:
            copies = "1 earlier copy stays" if len(kept) == 1 else f"{len(kept)} earlier copies stay"
            reply["earlier"] = f"{copies} in {earlier}."
        return {**reply, "changed": True, "path": str(folder)}

    def choose_replay_folder(self, change=0):
        """Settings, Files and folders: Choose… of the replay folder."""
        from backpost import app_settings
        cfg, documents = self._cfg_or_none(), Path(self._check_env()["documents"])
        start = app_settings._demos_folder(cfg, documents) if cfg is not None else documents
        return self._choose_folder("demos_dir", start, change)

    def choose_replay_download_folder(self, change=0):
        """Settings, Replay download: Another folder of Save downloaded replays in. Tests that Backpost may save
        there (backup.test_writable_folder); after a refusal the earlier choice stays."""
        from backpost import backup, paths
        cfg = self._cfg_or_none()
        start = (paths.replay_download_dir(cfg) if cfg is not None else None) or Path.home()
        chosen, reply = self._pick_folder_dialog(start)
        if chosen is None:
            return reply
        reply = self.save_settings({"replay_download_dir": str(chosen)}, change=change)
        if not reply["ok"]:
            return {**reply, "changed": False}
        if reply.get("message") == "No changes.":
            refusal = backup.test_writable_folder(chosen, self._config.parent, kind="replay download")
            if refusal:
                return {"ok": False, "field": "replay_download_folder", "message": refusal, "changed": False}
        return {**reply, "changed": True, "path": str(chosen)}

    def _pick_reply(self, chosen: Path) -> dict:
        """choose_data_folder's answer, read from the state that its pick of `chosen` left."""
        with self._restart_lock:
            due, newest, failed = self._root_due, self._root_picked, self._root_failed
        file, change = self._folder()
        reply = {"ok": True, "message": ROOT_APPLIED, "changed": True, "path": str(chosen), "data_change": change}
        if newest != chosen:
            return {**reply, "message": "", "changed": False, "superseded": True}
        if due == chosen:
            return {**reply, "message": ROOT_NOTICE, "waiting": True}
        if file.parent.resolve() == chosen and failed != chosen and self._root_problem is None:
            return reply
        return {**reply, "ok": False, "message": "", "changed": False}

    def _rebind_root(self, root):
        """Point config.yaml, reports, the engine log and the update feed at data root `root` (the engine's new
        cwd). Files already written under the old root stay where they are; under the new one only a damaged or
        missing config.yaml is restored, before a page call can save over it. The cached answers, the rows of the
        checks and the message of the last download go, since they are about the folder that was in use; a download that
        runs keeps its guard (one at a time). The checks run again.
        Not on the bridge (no page calls it; pywebview leaves out names that start with "_")."""
        from backpost import app_settings
        root = Path(root).resolve()
        with self._config_lock:
            restored = app_settings.restore_config(root / "config.yaml")
            old = self._config.parent
            self._config, self._reports = root / "config.yaml", root / "reports"
            self._root_problem = None
            with self._disk_lock:
                self._disk_at = None  # the next status() reads the new root's drive
            self._drop_folder_answers()
            with self._checks_lock:
                self._checks = {}
                fetching = (getattr(self, "_fetch_state", None) or {}).get("running")
                self._fetch_state = {"running": True, "message": "", "left": True} if fetching else {}
                self._data_change += 1
        self._sup.log_dir = _logs_dir(root)
        if restored:
            _app_log(self._sup, restored)
        updater = self._updater
        if updater is not None and not os.environ.get("BACKPOST_UPDATE_FEED"):
            updater.feed = str(_data_dir(root) / "releases")  # As run() sets it
        if old.resolve() != root:
            self._sup._log(f"app: data folder now {root} (was {old}); settings, reports and logs follow it")
        self.run_checks()

    def _disk_folders(self) -> list[tuple[Path, str]]:
        """Each folder that Backpost writes to, with its name on the low-disk row."""
        from backpost import app_settings, backup, paths
        folders = [(self._config.parent, "data")]
        cfg = self._cfg_or_none()
        if cfg is None:
            return folders
        demos = app_settings._demos_folder(cfg, self._check_env()["documents"])
        folders.append((demos, "replays"))
        download = paths.replay_download_target(cfg, self._check_env()["documents"], game=demos)
        if os.path.normcase(os.path.abspath(download)) != os.path.normcase(os.path.abspath(demos)):
            folders.append((download, "replays"))
        if backup.enabled(cfg, self._config.parent):
            folders.append((backup._abs_target(cfg, self._config.parent), "backup"))
        return folders

    def _free_gb(self, drive: str) -> float | None:
        """Free space of `drive`. A network drive is read on its own thread and answers with its last reading (None
        before the first): an offline share takes many seconds, and status() holds _disk_lock here."""
        import shutil

        def read():
            return shutil.disk_usage(drive + "\\").free / 1024 ** 3

        if not _network_drive(drive):
            return read()

        def store():
            try:
                self._network_free[drive] = read()
            except OSError as exc:
                self._network_free.pop(drive, None)
                where = _drive_words(drive)
                warn("app", without_path(exc), f"free space of {where}", once=f"disk-check-{where}")
            finally:
                self._network_reads.discard(drive)

        if drive not in self._network_reads:
            self._network_reads.add(drive)
            threading.Thread(target=store, name="backpost-network-disk", daemon=True).start()
        return self._network_free.get(drive)

    def disk_state(self):
        """{"low", "free_gb", "drive", "role", "threshold_gb"} for the drive with the least free space across the data,
        replay and backup folders (`role` names those on it, "data, replays"); read once per DISK_CHECK_S, else the
        cached answer. None when no drive could be read. One log line when the state flips (and one when the reads
        start failing)."""
        with self._disk_lock:
            now = time.monotonic()
            if self._disk_at is not None and now - self._disk_at < DISK_CHECK_S:
                return self._disk
            self._disk_at = now
            by_drive: dict[str, list[str]] = {}
            for folder, role in self._disk_folders():
                roles = by_drive.setdefault(_drive_of(folder), [])
                if role not in roles:
                    roles.append(role)
            least, errors = None, []
            for drive, roles in by_drive.items():
                try:
                    free = self._free_gb(drive)
                except Exception as exc:
                    where, exc = _drive_words(drive), without_path(exc)
                    warn("app", exc, f"free space of {where}", once=f"disk-check-{where}")
                    errors.append(f"{where} {type(exc).__name__}: {exc}")
                    continue
                if free is not None and (least is None or free < least[0]):
                    least = (free, drive, roles)
            if least is None:
                if errors and not self._disk_failed:
                    self._sup._log("app: free space check failed: " + "; ".join(errors))
                self._disk_failed, self._disk = bool(errors), None
                return None
            self._disk_failed = False
            free, drive, roles = least
            # A different drive starts at LOW_DISK_GB instead of inheriting the previous drive's 1 GB margin
            threshold = LOW_DISK_GB + LOW_DISK_MARGIN_GB if (self._disk_low and drive == self._disk_drive) else LOW_DISK_GB
            low = free < threshold
            self._disk_drive = drive
            if low and not self._disk_low:
                self._disk_low = True
                self._sup._log(f"app: low disk: {free:.1f} GB free on {_drive_words(drive)} (below {LOW_DISK_GB} GB)")
            elif not low and self._disk_low:
                self._disk_low = False
                self._sup._log(f"app: disk space ok again: {free:.1f} GB free on {_drive_words(drive)}")
            self._disk = {"low": self._disk_low, "free_gb": round(free, 1), "drive": drive,
                          "role": ", ".join(roles), "threshold_gb": LOW_DISK_GB}
            return self._disk

    def startup(self):
        from backpost import app_settings
        # With the choice on, the start check may still be making a missing shortcut; an early read would draw the switch off
        app_settings.startup_check_wait(STARTUP_CHECK_WAIT_S)
        return app_settings.startup_state()

    def set_startup(self, on):
        from backpost import app_settings
        if not app_settings.startup_here():
            return {"ok": False, "message": app_settings.STARTUP_PORTABLE_NOTE, **app_settings.startup_state()}
        if isinstance(on, bool):
            flag = on
        elif isinstance(on, str):
            low = on.strip().lower()
            if low in ("1", "true", "yes", "on"):
                flag = True
            elif low in ("0", "false", "no", "off", ""):
                flag = False
            else:
                return {"ok": False, "message": "Invalid startup value.", **app_settings.startup_state()}
        else:
            flag = bool(on)
        error = app_settings.set_startup(flag)
        return {"ok": error is None, "message": error or "", **app_settings.startup_state()}

    # Settings > Replay download: the built-in replay fetch's Epic sign-in (device code; tokens stay in backpost.epic).
    def replays_status(self):
        from backpost import app_settings, epic, replay_share
        try:
            acct = epic.account()
        except Exception as exc:
            warn("app", exc, "Epic account", once="app-replays-epic")
            acct = None
        state = app_settings.replay_download_state(acct=acct)
        source = app_settings._guard("replay_source", lambda: app_settings.replay_source_for_state(state))
        with self._checks_lock:
            fetch = dict(getattr(self, "_fetch_state", {}) or {})
        name = (acct or {}).get("display_name") or (acct or {}).get("account_id", "")[:8]
        expired = state == "expired"  # The name stays, sign in again
        try:
            share = replay_share.status()
        except Exception as exc:
            warn("app", exc, "replay share", once="app-replay-share")
            share = None
        return {"signed_in": state == "on", "expired": expired, "replay_download": state, "name": name,
                "source": source.text, "source_level": source.level,
                "fetching": bool(fetch.get("running")), "fetch_message": fetch.get("message", ""),
                "last_fetch": self._last_fetch(), "account_warning": self._account_warning(acct),
                "count": self._replay_count(), "replays": self._replay_folder(), "share": share}

    def replays_share_on(self, key=""):
        """The yes to "Make your ranked replays public?" with the player's own upload key. The key goes into the
        encrypted share file (replay_share) and nowhere else: no log line, no answer to the page."""
        from backpost import replay_share
        if not replay_share.is_key(key):
            return {"ok": False, "message": replay_share.BAD_KEY}
        return self._share_change("on", lambda: replay_share.turn_on(key))

    def replays_share_off(self):
        from backpost import replay_share
        return self._share_change("off", replay_share.turn_off)

    def _share_change(self, what, change):
        from backpost import replay_share
        try:
            change()
            return {"ok": True, "share": replay_share.status()}
        except Exception as exc:
            _log_exc(f"replay share {what}", exc)
            return {"ok": False, "message": "Try again."}

    def replays_share_page(self):
        """Open the page that shows the player's upload key in the default browser. Refused under BACKPOST_NO_LAUNCH or
        a test run, as open_issues."""
        from backpost import replay_share, rl_launch
        if rl_launch.launch_disabled():
            return {"ok": False}
        try:
            import webbrowser
            return {"ok": bool(webbrowser.open(replay_share.KEY_PAGE))}
        except Exception as exc:
            warn("app", exc, "open upload page")
            return {"ok": False}

    def _replay_folder_read(self):
        """(count, folder answer), cached 60 s for one data folder (its number). count: the *.replay file count of
        the folders that Backpost reads (paths.replay_watch_dirs, app_settings.scan_replays), None when the folder is
        missing or the config is unreadable. The folder answer: Setup's Replays check row (app_settings.scan_replays)
        as {"state", "level", "text"}, state "missing" (no folder), "empty" (no .replay file in it) or "ok" (from the
        check's level); None when the config is unreadable."""
        from backpost import app_settings, config
        now = time.monotonic()
        file, change = self._folder()
        cached = getattr(self, "_replay_count_cache", None)
        if cached and cached[1] == change and now - cached[0] < 60:
            return cached[2]
        try:
            from backpost import paths
            cfg = config.load(file)
            documents = self._check_env()["documents"]
            folder = app_settings._demos_folder(cfg, documents)
            extra = paths.replay_watch_dirs(cfg, documents)[1:]
            count, check = app_settings.scan_replays(folder, extra_folders=extra)
            here = any(paths.dir_exists(f, warn_module="app", warn_label="replay folder check",
                                        once="app-replay-folder-check") for f in (folder, *extra))
            state = "missing" if not here else "ok" if check.level == "ok" else "empty"
            answer = {"state": state, "level": check.level, "text": check.text}
        except Exception as exc:
            warn("app", exc, "replay count", once="app-replay-count")
            count, answer = None, None
        self._replay_count_cache = (now, change, (count, answer))
        return count, answer

    def _replay_count(self):
        """The *.replay count (see _replay_folder_read); None when the folder is missing or the
        config is unreadable."""
        return self._replay_folder_read()[0]

    def _replay_folder(self):
        """The one answer for the replay folder that Setup's Replays row gives (missing and empty are
        both the quiet "empty" level), so Home and Setup read the same; None when the config is unreadable."""
        return self._replay_folder_read()[1]

    def _account_warning(self, acct):
        """The line under Settings' Replay download card when the signed-in Epic account is not an id of
        config.yaml's player_ids (names the saved accounts so the player can press Change);
        None when it is, when signed out, when the config is unreadable, and when no account is saved yet."""
        from backpost import config
        raw = str((acct or {}).get("account_id") or "").strip()
        if not raw:
            return None
        try:
            cfg = config.load(self._config)
            ids = {str(x).strip().lower() for x in (cfg.player_ids or [])}
        except Exception:  # silent: the engine reports a config error itself
            return None
        if not ids:
            return None
        account = raw if raw.startswith("Epic:") else f"Epic:{raw}"
        if account.lower() in ids:
            return None
        return f"Matches are saved for {', '.join(p['name'] for p in self._saved_accounts(cfg))}."

    def _last_fetch(self):
        """The engine's last fetch from <data_dir>/logs/replay-fetch.json: {time, count,
        failed, error} or None (no file yet, unreadable, no valid config). Shows the day when not today."""
        import json
        from datetime import datetime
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
        try:
            count = int(data.get("count") or 0)
            failed = int(data.get("failed") or 0)
        except (TypeError, ValueError) as exc:
            warn("app", exc, "fetch status fields", once="app-fetch-status-fields")
            return None
        if local is not None:
            now = datetime.now(local.tzinfo)
            time_text = timeutil.clock_text(local)
            if local.date() != now.date():
                time_text = f"{timeutil.short_day_text(local, now)}, {time_text}"
        else:
            time_text = when
        return {"time": time_text, "count": count, "failed": failed, "error": data.get("error") or None,
                "table": data.get("table") or None}

    def replays_sign_in(self):
        """Start the device-code sign-in; opens Epic's page with the code in the default browser."""
        from backpost import epic
        self._epic_url = ""
        try:
            info = epic.start_sign_in()
        except Exception as exc:
            _log_exc("Epic sign-in", exc)
            return {"ok": False, "message": "Epic sign-in failed. Try again."}
        opened = self.replays_open_page()
        return {"ok": True, "opened": opened, "user_code": info.get("user_code", ""),
                "url": info.get("verification_uri_complete") or "", "expires_in": info.get("expires_in", 0)}

    def replays_open_page(self):
        """Open the page of the sign-in in progress in the default browser; only a page of Epic (epic.is_epic_page).
        True when it opened."""
        from backpost import epic
        url = epic.device_page() or getattr(self, "_epic_url", "")  # _epic_url: the login page, never one with a code
        if not epic.is_epic_page(url):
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
        if out.get("status") == "done":
            self._epic_url = ""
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
        self._epic_url = ""
        return True

    def replays_sign_out(self):
        """The Epic sign-out. The engine restarts by itself after it (_restart_when_free, as pick_account: after
        the match while one is live; while Off it starts nothing); the reply asks the player for nothing."""
        from backpost import epic
        self._epic_url = ""
        try:
            epic.sign_out()
        except Exception as exc:
            _log_exc("Epic sign-out", exc)
            return {"ok": False, "message": "Sign-out failed. Try again."}
        self._restart_when_free("signed out of Epic")
        return {"ok": True, "message": SIGNED_OUT}

    def _database_marked_damaged(self, database: str | Path) -> bool:
        """True when the supervisor flagged `database`'s data root as damaged."""
        sup = self._sup
        if not getattr(sup, "database_damaged", False):
            return False
        damaged_root = getattr(sup, "database_damaged_root", None)
        if damaged_root is not None:
            return os.path.normcase(os.path.normpath(str(Path(database).parent))) == os.path.normcase(
                os.path.normpath(str(damaged_root)))
        return True

    def replays_fetch_now(self, change=0):
        """One fetch on a background thread (owner-initiated); replays_status reports the result. It is for the data
        folder that the page showed (`change`: _data_change), also when the folder changes before the thread runs.
        Disabled under playback (no Epic/PsyNet call)."""
        from backpost import playback
        if playback.active():
            self._fetch_ended(brand.DOWNLOAD_OFF)
            return False
        with self._config_lock:
            if self._moved(change):
                return {"ok": False, "code": "folder", "message": FOLDER_MOVED, "data_change": self._data_change}
            origin = None if self._root_problem else (self._config, self._db_path())
            with self._checks_lock:
                state = getattr(self, "_fetch_state", None) or {}
                if state.get("running"):
                    return False
                if self._root_problem:
                    self._fetch_state = {"running": False, "message": self._root_problem}
                    return {"ok": False, "code": "folder", "message": self._root_problem,
                            "data_change": self._data_change}
                if origin is not None and self._database_marked_damaged(origin[1]):
                    self._fetch_state = {"running": False, "message": DATABASE_DAMAGED_TEXT}
                    return False
                self._fetch_state = {"running": True, "message": brand.DOWNLOAD_RUNNING}
        threading.Thread(target=self._fetch_now, args=(origin,), name="backpost-replay-fetch-now", daemon=True).start()
        return True

    def _fetch_ended(self, message: str) -> None:
        """The end of a download. Its message is about the data folder it began in: after a change of the folder
        (_rebind_root sets "left") the page gets none."""
        with self._checks_lock:
            left = (getattr(self, "_fetch_state", None) or {}).get("left")
            self._fetch_state = {"running": False, "message": "" if left else message}

    def _fetch_now(self, origin: tuple[Path, str] | None = None):
        """The download for `origin`: (config.yaml, database) of one data folder; None: of the folder in use."""
        from backpost import app_settings, config, db, paths, replay_fetch, restore
        lines = []
        try:
            if origin is None:
                with self._config_lock:
                    origin = self._config, self._db_path()
            file, database = origin
            if self._database_marked_damaged(database):
                self._fetch_ended(DATABASE_DAMAGED_TEXT)
                return
            if restore.unfinished(Path(database).parent):
                _say("app: replay fetch skipped: a restore of the database is not finished")
                self._fetch_ended(DOWNLOAD_FAILED_TEXT)
                return
            check_state, check_detail = db.quick_check_state(database)
            if check_state == "damaged":
                _say(f"app: replay fetch skipped: database damaged ({check_detail})")
                self._fetch_ended(DATABASE_DAMAGED_TEXT)
                return
            if check_state != "ok":
                _say(f"app: replay fetch skipped: database {check_state} ({check_detail})")
                self._fetch_ended(DOWNLOAD_FAILED_TEXT)
                return
            cfg = config.load(file)
            documents = self._check_env()["documents"]
            folder = paths.replay_download_target(cfg, documents, game=Path(app_settings._demos_folder(cfg, documents)))
            fetcher = replay_fetch.ReplayFetcher(cfg, folder, database, log=lines.append)
            fetcher._db_checked = True
            write_dir = fetcher._target_dir() if hasattr(fetcher, "_target_dir") else folder
            if not paths.dir_exists(write_dir, warn_module="app", warn_label="replay folder check",
                                    once="app-fetch-folder-check"):
                # Make the folder as the timed fetch does (one level, only under an existing
                # TAGame or data folder); with no such parent say so with no path (the path goes to the log) and fetch nothing
                try:
                    fetcher._ensure_folder(write_dir)
                except OSError as exc:
                    warn("app", exc, f"replay folder {write_dir}")
                for line in lines:
                    _say(f"app: {line}")
                lines.clear()
                if not paths.dir_exists(write_dir, warn_module="app", warn_label="replay folder check",
                                        once="app-fetch-folder-check"):
                    _say(f"app: replay fetch: replay folder {write_dir} not found")
                    self._fetch_ended(REPLAY_FOLDER_NOT_FOUND_TEXT)
                    return
                self._replay_count_cache = None  # The new folder: Setup and Home read it at once
            n = fetcher.fetch_now()
            if n > 0:
                self._replay_count_cache = None
            fetched = _downloaded(n)  # One verb, "download"
            failed = getattr(fetcher, "last_failed", 0) or 0
            if failed:  # "Downloaded 0 new replays" only when nothing failed
                reason = str(fetcher.last_error or "download failed")
                plural = "s" if failed != 1 else ""
                if not reason.startswith("Rocket League updated"):  # Raw error to the log only
                    _say(f"app: replay fetch failed: {reason}")
                    message = f"{failed} replay{plural} didn't download. {brand.NAME} tries again."
                else:
                    message = f"{failed} replay{plural} didn't download: {reason}"
                if n > 0:
                    message = f"{fetched}. {message}"
            else:
                message = _fetch_text(fetcher, lines, fetched)
        except Exception as exc:
            _log_exc("replay fetch", exc)
            message = DOWNLOAD_FAILED_TEXT
        self._fetch_ended(message)

    def update_status(self):
        u = self._updater
        from backpost import live
        return {"ready": bool(u and u.ready()), "version": u.version if u else None,
                "applying": bool(u and u.applying),
                "failed": bool(u and u.failed()),  # Its install failed; no automatic try until the next start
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
        # A PC with only the Steam version gets the one rl_install row; display_mode shows only in Fullscreen
        names = (("rl_install",) if "rl_install" in done else
                 app_settings.CHECK_NAMES + (("display_mode",) if "display_mode" in done else ()))
        for name in names:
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
            reply = {"ok": False, "text": f"Couldn't {verb} live stats. The log has details.", "result": "refused"}
        result = reply.get("result") or ("written" if reply.get("ok") else "refused")
        _say(f"app: stats api ini {result}" + ("" if reply.get("ok") else f": {reply.get('text', '')}"))
        self.run_checks()
        return {"ok": bool(reply.get("ok")), "text": str(reply.get("text") or "")}

    def stats_api_enable(self):
        """Setup's "Turn on": stats_ini.enable, while Rocket League is closed."""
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
        """Start the read-only setup checks on a background thread; returns at once. One run at a time: a request
        during a run gets one more run after it, since the run may have read the settings before they changed. False:
        a run was in progress."""
        with self._checks_lock:
            if self._checking:
                self._checks_again = True
                return False
            self._checking = True
            self._checks = {}
        threading.Thread(target=self._run_checks, name="backpost-checks", daemon=True).start()
        return True

    def _run_checks(self):
        from backpost import app_settings
        while True:
            file, change = self._folder()

            def store(check, change=change):
                with self._checks_lock:
                    if change == self._data_change:  # A row about the folder that was left is never shown
                        self._checks[check.name] = check

            try:
                app_settings.run_checks(file, on_result=store, **self._check_env())
            except Exception as exc:
                _log_exc("checks", exc)
                store(app_settings.Check("config", "problem", f"The checks broke. {app_settings.CHECK_AGAIN}"))
            with self._checks_lock:
                if not self._checks_again:
                    self._checking = False
                    return
                self._checks_again, self._checks = False, {}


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

    def root_changed(self) -> None:
        """Tell the page that the data folder changed; with no page yet its first status read says it."""
        self._run_js("window.backpostRootChanged && window.backpostRootChanged()")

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
        (AllowSetForegroundWindow with this app's pid, app_signal._allow_foreground) before it sent the request.
        Windows only; failure ignored."""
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
        """Open the latest match off the tray thread; always shows the window even when no match exists."""
        t = threading.Thread(target=self._run_open_latest, name="backpost-open-latest", daemon=True)
        t.start()
        return t

    def _run_open_latest(self) -> None:
        latest = self._latest()
        if self.window is None:
            return
        if latest is not None:
            if latest.get("game_id") is not None:  # The app opens '#match/<id>'
                self._run_js(f"window.backpostOpenMatch && window.backpostOpenMatch({int(latest['game_id'])})")
            elif latest.get("match_guid"):  # a live-only latest match opens as the overlay's "live-<guid>" does
                from backpost.live import normalize_guid
                guid = normalize_guid(latest["match_guid"])
                if guid.isalnum():
                    self._run_js(f"window.backpostOpenLive && window.backpostOpenLive({guid!r})")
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
        """Forget any prior front of this run so its next close signal can bring the app forward again: Rocket
        League relaunched inside the close debounce, or the run's cut-off close runs again. Unknown or malformed
        run id is a no-op."""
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
        from backpost import config
        api = getattr(self, "api", None)
        cfg_path = getattr(api, "_config", None)
        if cfg_path is not None and not config.show_session_on_close_at(cfg_path):
            self._log_line("app: session ready, staying where it is (show_session_on_close off)")
            return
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
            if self.maximized() and not user32.IsZoomed(hwnd):
                # A start in the tray only notes "maximized" on the hidden form, and each call that maximizes takes the
                # focus. SW_SHOWNOACTIVATE opens a minimized window maximized when Windows holds this flag. Windows
                # sends no WM_SHOWWINDOW for the minimized one, and without it the form counts as hidden.
                placement = _window_placement(user32, hwnd.value)
                placement.showCmd, placement.flags = SW_SHOWMINNOACTIVE, WPF_RESTORETOMAXIMIZED
                user32.SetWindowPlacement(hwnd, ctypes.byref(placement))
                user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
                user32.SendMessageW(hwnd, WM_SHOWWINDOW, 1, 0)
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
        if getattr(self.api, "_restoring", False):  # The quit cuts the restore off: a write now could mix two databases
            return
        if getattr(self.sup, "database_damaged", False):  # The damage message says that the app made no change to it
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
        if self.quitting.is_set() or updater is None or not updater.claim():
            return False
        if getattr(self.api, "_restoring", False):  # After the claim: the restore reads `applying` after its own flag
            updater.applying = False
            return False
        threading.Thread(target=self._update, args=(updater, tray, auto), name="backpost-update", daemon=True).start()
        return True

    def update_if_free(self) -> bool:
        """An update the Updater downloaded installs by itself, with no click, at a free moment
        (_install_blocker: Rocket League closed, no live match, the window in the tray, so the player who reads a
        match keeps the window) once the engine closes no session and runs no backup (_engine_wait). It starts in the
        tray again. A version whose install failed gets no second automatic try until the next app start
        (Updater.failed; Home's Restart to update still tries). The check and the download are the Updater's. True:
        the install started (restart_to_update)."""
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
        is live (Api._live_match), a backup restore runs, or the main window shows."""
        if self._rl_answer(fresh) is not False:
            return "Rocket League runs"
        if getattr(self.api, "_restoring", False):  # A stand-in api may lack it
            return "a backup restore runs"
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
            self.icon.title = UPDATING_TITLE
        self.sup.stop(30.0, hold=True)  # Held, so auto_resume never starts an engine during the update
        why = self._install_blocker(fresh=True) if auto else None  # The stop took up to 30 s; ask again
        if why is not None:  # The app never closes while Rocket League runs
            _app_log(self.sup, f"app: update {updater.version or ''} waits ({why})")
            self._update_ends(updater, before)
            return
        version = getattr(updater, "version", None) or ""
        error = None
        try:  # Before the hand-over: from there on nothing here is sure to run
            write_update_marker(_inst_dir(), version)
        except OSError as exc:
            warn("app", exc, "update marker write")
            if auto:  # With no marker a failed install would come back to this same automatic install without end
                error = "its marker was not written"
        if error is None:
            error = updater.apply(["--tray"]) if tray else updater.apply()
        if error:
            drop_update_marker(_inst_dir())
            _app_log(self.sup, f"app: warning update not installed: {error}")  # This version runs on
            updater.failed_version = version  # no automatic try of it until the next start (Updater.failed)
            self._update_ends(updater, before)
            return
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
        from backpost import progress
        progress.clear_cache()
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
            key = (str(db_path), getattr(api, "_data_change", 0))
            if getattr(self, "_has_latest_true", None) == key:
                return True
            if not db_path.is_file():
                self._has_latest_false = None
                return False
            wal = db_path.with_name(db_path.name + "-wal")
            cfg_path = getattr(api, "_config", None)
            cfg_stamp = (_mtime(cfg_path), _size(cfg_path)) if cfg_path is not None else None
            stamp = (_mtime(db_path), _size(db_path), _mtime(wal), _size(wal), cfg_stamp)
            if getattr(self, "_has_latest_false", None) == (key, stamp):
                return False
            import sqlite3
            from backpost import db, journal, matches, stat_list
            timeout = getattr(api, "_read_timeout", journal.READ_TIMEOUT_S)
            con = db.connect_readonly(db_path, timeout=timeout)
            try:
                found = self._has_latest_in_db(con, api, sqlite3, db, matches, stat_list)
            finally:
                con.close()
            if found:
                self._has_latest_true = key
                self._has_latest_false = None
            else:
                self._has_latest_false = (key, stamp)
            return found
        except Exception as exc:
            warn("app", exc, "latest match check", once="app-has-latest")
            return None

    @staticmethod
    def _has_latest_in_db(con, api, sqlite3, db, matches, stat_list) -> bool:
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
        """The tray tooltip: "Backpost - <state>" in the app's words ("On", "Off"), never 'watcher'; "Updating" from
        the engine's stop for an update to its end."""
        try:
            if getattr(getattr(getattr(self, "api", None), "_updater", None), "applying", False):
                return UPDATING_TITLE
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
                    _set_window_state_normal(native)
                    if not _window_is_normal(user32, hwnd):
                        # A form that is hidden in the tray only notes its new state: Windows would open it maximized
                        # again. The placement gives the state to Windows, and opens the window.
                        self._page_wake()
                        _set_normal_placement(user32, hwnd, rect, show=True)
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
                if not is_normal:
                    _set_normal_placement(user32, hwnd, rect)
                    _app_log(self.sup, f"app: window position saved ({x},{y} {w}x{h}) for next open while Rocket League runs")
                    return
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
                    return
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
        saved_state = None if in_playback else app_settings.load_window_state()
        saved = saved_state[0] if saved_state is not None else None
        was_maximized = saved_state[1] if saved_state is not None else False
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
            was_maximized = False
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
            if was_maximized:
                _set_window_state_maximized(native)

        try:
            self._run_on_ui(native, move)
        except Exception as exc:
            warn("app", exc, "window placement at startup")
            return
        self._apply_zoom(resize=not used_saved)

    def _save_rect(self) -> None:
        """Persist the current window rect and maximized state to window.json (skipped in playback or minimized)."""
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
            if isinstance(user32, ctypes.CDLL):
                user32.IsIconic.argtypes = [ctypes.c_void_p]
                user32.IsZoomed.argtypes = [ctypes.c_void_p]
                user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            h_ptr = ctypes.c_void_p(hwnd)
            if bool(user32.IsIconic(h_ptr)):
                return
            # After a start in the tray only the form holds "maximized", until the window opens
            maximized = bool(user32.IsZoomed(h_ptr)) or self.maximized()
            if maximized:
                # Read rcNormalPosition from GetWindowPlacement so Restore never opens at screen size.
                normal = _get_normal_rect(user32, hwnd) or app_settings.load_window_rect()
                if normal is not None:
                    app_settings.save_window_rect(normal, maximized=True)
                    return
            rc = wintypes.RECT()
            if not user32.GetWindowRect(h_ptr, ctypes.byref(rc)):
                return
            w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
            if w > 0 and h > 0:
                app_settings.save_window_rect((int(rc.left), int(rc.top), w, h), maximized=maximized)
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


def _launch_startup_check(log) -> bool:
    """The Start with Windows check (app_settings.ensure_startup: the stored choice, off until chosen) in the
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


def _start_root() -> tuple[Path, str | None]:
    """(the data root, None), or (the default root, the text that holds the engine). One decision of the start and of
    each Try again: frozen.chosen_root, then the restore of a missing or damaged config.yaml from its .bak. A chosen folder
    that still has no config.yaml after it holds the engine: its settings would load as the defaults."""
    from backpost import app_settings
    chosen, problem = frozen.chosen_root()
    root = chosen or frozen.default_root(REPO)
    if problem is None:  # An unreadable settings.json restores nothing in the default folder
        from backpost import restore
        try:
            restore.recover_if_needed(root)
        except Exception as exc:  # The engine tries it again before it opens the database, and shows why it cannot
            _say(f"restore: an interrupted restore is not ended yet ({type(exc).__name__})")
        restored = app_settings.restore_config(root / "config.yaml")
        if restored:
            _say(restored)
        if chosen is not None and not os.path.isfile(chosen / "config.yaml"):
            return frozen.default_root(REPO), frozen.missing_root_text(chosen)
    return root, problem


def first_start_config(root, log) -> bool:
    """When the data root has no config.yaml, write the default one (config.write_default: never an overwrite)
    and log one line. True when it wrote the file. Never raises: a failure is logged and the engine says the rest.
    With a config.yaml.bak that holds settings it writes nothing: the restore failed, and the next edit or start
    tries it again."""
    from backpost import app_settings, config
    path = Path(root) / "config.yaml"
    if path.exists():
        return False
    if app_settings.holds_settings(path.with_name(path.name + ".bak")):
        log("app: first start: default config.yaml not written: config.yaml.bak is not restored yet")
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


def save_found_backup_folder(root, log) -> bool:
    """Save the backup folder that an install from before 0.2.9 uses without naming it (backup.found_settings), once:
    from then on config.yaml names it. True when it was saved. Never raises: a fault changes nothing, is logged without
    a path and is tried again at the next start."""
    from backpost import app_settings, backup, config, playback
    path = Path(root) / "config.yaml"
    if playback.active() or not path.is_file():
        return False
    try:
        found = backup.found_settings(config.load(path), path.parent)
        if not found:
            return False
        problem = app_settings.save_text(path, app_settings.apply_form(app_settings.read_text(path), found))
    except Exception as exc:
        problem = type(exc).__name__
    log("app: the backup folder in use is now saved in config.yaml" if not problem else
        "app: the backup folder in use was not saved in config.yaml; the next start tries again")
    return not problem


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


# Only the app-window methods declared on ui/src/bridge.ts Api are exposed to the pywebview page
# (page_close belongs to the overlay window in debriefwin.py). Internal engine methods stay Python-only.
JS_API_METHODS: tuple[str, ...] = (
    "latest_report", "status", "matches", "match", "match_stats", "sessions", "session", "session_progress",
    "progress", "progress_stats", "progress_trend", "checks", "run_checks", "stats_api_enable", "stats_api_undo",
    "replays_status", "replays_sign_in", "replays_sign_in_poll", "replays_sign_in_cancel", "replays_open_page",
    "replays_browser_sign_in", "replays_sign_in_code", "replays_clipboard_code", "replays_sign_out",
    "replays_fetch_now", "replays_share_on", "replays_share_off", "replays_share_page", "copy_diagnostics", "settings", "save_settings", "restore_list", "restore_look_in",
    "restore_backup", "set_target_rank", "apply_bindings", "capture_pad", "data_folder", "choose_data_folder",
    "choose_backup_folder", "choose_replay_folder", "choose_replay_download_folder", "dismiss_setup_offer",
    "startup", "set_startup", "update_status", "check_updates", "restart_to_update", "window_control", "restart",
    "restart_overlay", "set_on", "open_folder", "open_issues", "open_support", "open_settings_file", "open_notices",
    "first_run_done", "roster", "pick_account", "set_accounts", "journal_today", "journal_save",
    "journal_add_name", "journal_rename_name", "journal_remove_name", "journal_stats", "journal_past", "live_match",
)


class _WindowJsApi:
    """Thin pywebview js_api facade exposing only JS_API_METHODS to the page."""

    def __init__(self, api: Api):
        for name in JS_API_METHODS:
            fn = getattr(api, name, None)
            if fn is not None:
                setattr(self, name, fn)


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
        from backpost import webview_data

        root, problem = _start_root()  # First: each write below hides a damaged config.yaml
        from backpost import app_settings
        if problem is None:  # An unreadable settings.json never migrates the default root's token
            token_store.migrate(root / "config.yaml")  # A plaintext yaml token moves to the DPAPI store once
        supervisor = Supervisor(frozen.engine_command(), root, _logs_dir(root))  # playback logs in the sandbox
        early_log.hand_off(supervisor._log)
        if problem is None:  # A clean PC has no config.yaml; the engine then watches with no account
            first_start_config(root, supervisor._log)
            save_found_backup_folder(root, supervisor._log)
        from backpost import live
        supervisor._log(f"app: {brand.NAME.lower()} version {live.coach_version()}")  # Version banner (after any buffered startup lines)
        supervisor._log(f"app: runtime {live.runtime_version()}")
        api = Api(supervisor, root / "reports", root / "config.yaml")
        api._root_problem = problem  # Before the window: no page call edits the default folder's settings
        app = _App(webview, pystray, supervisor, api)
        app.hard_exit = os._exit  # A quit that hangs ends the process; only here, never in a test
        api._app = app
        UPDATE_FEED = str(_data_dir(root) / "releases")  # <data_dir>\releases, the configured data_dir
        updater = api._updater = Updater(feed=os.environ.get("BACKPOST_UPDATE_FEED") or UPDATE_FEED, log=supervisor._log,
                                         env_feed=os.environ.get("BACKPOST_UPDATE_FEED"))  # GitHub fallback in update_feed
        supervisor.updating = lambda: bool(getattr(updater, "applying", False))
        # Taken at every start, also one whose settings.json cannot be read: that one checks for updates too
        update_restart, target = take_update_marker(inst_dir)
        updater.failed_version = failed_update(target, live.coach_version())
        if updater.failed_version:
            supervisor._log(f"app: warning update {target} not installed at the last try; this version runs on")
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
            app.window = webview.create_window(brand.NAME, HTML.as_uri(), js_api=_WindowJsApi(api), width=1280, height=800,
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
            supervisor.hold_config_error(problem, api._still_held)
        else:
            # As the holder, before the engine (its tracker moves the entry); an update restart keeps it
            try:
                journal_at_start(update_restart, api._db_path(), supervisor._log)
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
        webview_data.launch_sweep(inst_dir, supervisor._log)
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
            webview.start(gui="edgechromium", storage_path=str(webview_data.folder(inst_dir, webview_data.APP)))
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
