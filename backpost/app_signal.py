"""The messages to the running app: the folder of its key, its single-instance pipe, the words that go over it, and the
senders. The engine sends with this module and never loads backpost/app.py, whose acquire_or_signal is the other end."""
from __future__ import annotations

import os
import threading
from pathlib import Path

from backpost import brand
from backpost.logutil import warn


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
    from backpost import playback
    return playback.instance_dir()


OPEN_PREFIX = "open "  # "open <game id>" / "open live-<guid>": show the window on that match
OPEN_SECONDS = 1.5  # signal_open gives up after this: the overlay thread never waits longer
SESSION_PREFIX = "session "  # "session <id>": Rocket League closed, show the window on that Session page
SESSION_SIGNED_OUT = "out"  # "session <id> out": the owner is not signed in to Epic
SESSION_AGAIN = "again"  # "session <id> again": this run closes once more (signal_session_again); re-arm front
QUIT_MESSAGE = "quit"  # "quit": ask the running app to quit cleanly (same path as tray Quit)
# "draw hidden": the replica sandbox's test copy only (BACKPOST_REPLICA=1): the hidden window's page draws while the
# window stays hidden (_App.draw_hidden), so the release check reads Home with no window. Any other app takes it as an
# unknown message.
DRAW_MESSAGE = "draw hidden"


last_signal_reason: str = ""  # Why the last signal_open/signal_session/signal_quit ended: "delivered" | "no_app" |
# "no_answer" (timed out) | an exception class name; the public return stays bool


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
    """Tell the running Backpost app to forget any prior front of rl_sessions row `session_id`, so the run's next
    close signal can bring the app forward again. Two reasons: Rocket League relaunched inside the close debounce,
    or a run whose close a later start cut off closes again (ReplayFetcher.on_close_again). True when the app took
    it, False when no app answers. Never raises."""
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
