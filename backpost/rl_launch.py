"""Epic Games install detection for Rocket League, the cached process state the app's status poll reads, and the
BACKPOST_NO_LAUNCH / pytest guard (`launch_disabled`) that keeps tools and tests from opening external folders or
links. Backpost works with the Epic Games version only and never starts Rocket League."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from backpost.logutil import warn

NO_LAUNCH_ENV = "BACKPOST_NO_LAUNCH"
# Rocket League on Epic: AppName in Data\Manifests\*.item and artifactId in com.epicgames.eglv2\installations.jsonl.
EPIC_APP_NAME = "Sugar"
RUNNING_TTL_S = 3.0  # The cached process answer is refreshed in the background when older than this
INSTALL_TTL_S = 60.0  # The Epic install check is reused this long

_lock = threading.Lock()
_running: bool | None = None  # The last process answer (None: not read yet)
_running_at: float | None = None
_refreshing = False
_install: dict | None = None  # {"found": bool}
_install_at: float | None = None
_clock = time.monotonic


def launch_disabled() -> bool:
    """True when BACKPOST_NO_LAUNCH is set (any non-empty value) or a pytest test is running."""
    return bool(os.environ.get(NO_LAUNCH_ENV)) or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def sugar_manifests(manifests_dir, who: str, once: str | None = None):
    """Each Epic manifest (*.item, by file name) in `manifests_dir` whose AppName is EPIC_APP_NAME, as its dict. An
    unreadable .item is skipped with a warning (`who`, `once`: logutil.warn)."""
    folder = Path(manifests_dir)
    items = sorted(folder.glob("*.item")) if folder.is_dir() else []
    for item in items:
        try:
            data = json.loads(item.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            warn(who, exc, "Epic manifest read", once=once)
            continue
        if isinstance(data, dict) and data.get("AppName") == EPIC_APP_NAME:
            yield data


def sugar_installs(installs_file, who: str, once: str | None = None):
    """Each Rocket League install object in Epic's installations.jsonl whose artifactId is EPIC_APP_NAME. A missing
    file yields nothing and warns nothing; an unreadable file, a non-JSON line or a non-object line is skipped with
    a warning (`who`, `once`: logutil.warn)."""
    if not installs_file:
        return
    path = Path(installs_file)
    try:
        if not path.exists():
            return
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        if isinstance(exc, FileNotFoundError):
            return
        warn(who, exc, "Epic install list read", once=once)
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError as exc:
            warn(who, exc, "Epic install list read", once=once)
            continue
        if not isinstance(data, dict):
            warn(who, ValueError("install list line is not a JSON object"), "Epic install list read", once=once)
            continue
        if data.get("artifactId") == EPIC_APP_NAME:
            yield data


def _has_epic_install(manifests_dir, installs_file=None) -> bool:
    """True when an Epic manifest or install-list entry with AppName/artifactId "Sugar" exists."""
    return (next(sugar_manifests(manifests_dir, "rl_launch", once="rl-launch-manifest"), None) is not None
            or next(sugar_installs(installs_file, "rl_launch", once="rl-launch-install-list"), None) is not None)


def install(manifests_dir, installs_file=None) -> dict:
    """{"found": an Epic install of Rocket League exists}. Cached INSTALL_TTL_S. Never raises."""
    global _install, _install_at
    now = _clock()
    with _lock:
        if _install is not None and _install_at is not None and now - _install_at < INSTALL_TTL_S:
            return dict(_install)
    try:
        present = _has_epic_install(manifests_dir, installs_file)
    except Exception as exc:
        warn("rl_launch", exc, "Epic install check")
        present = False
    found = {"found": present}
    with _lock:
        _install, _install_at = found, now
    return dict(found)


def _refresh() -> None:
    global _running, _running_at, _refreshing
    try:
        from backpost import opener
        answer = bool(opener.rl_running())
    except Exception as exc:
        warn("rl_launch", exc, "Rocket League running check", once="rl-launch-running")
        answer = None
    with _lock:
        _running, _running_at, _refreshing = answer, _clock(), False


def rl_running() -> bool | None:
    """The cached Rocket League process state for the status poll: never waits on the process list. A stale answer
    (older than RUNNING_TTL_S) starts one background refresh and is returned as it is; None before the first read."""
    global _refreshing
    with _lock:
        stale = _running_at is None or _clock() - _running_at >= RUNNING_TTL_S
        answer = _running
        start = stale and not _refreshing
        if start:
            _refreshing = True
    if start:
        try:
            threading.Thread(target=_refresh, name="backpost-rl-running", daemon=True).start()
        except Exception as exc:
            warn("rl_launch", exc, "running check thread")
            with _lock:
                _refreshing = False
    return answer


def _reset() -> None:
    """Clear every cached value. Tests call it; product code does not."""
    global _running, _running_at, _refreshing, _install, _install_at
    with _lock:
        _running = _running_at = _install = _install_at = None
        _refreshing = False
