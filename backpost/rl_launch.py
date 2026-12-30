"""Epic Games install detection for Rocket League, the cached process state the app's status poll reads, and the
BACKPOST_NO_LAUNCH / pytest guard (`launch_disabled`) that keeps tools and tests from opening external folders or
links. Backpost works with the Epic Games version only and never starts Rocket League."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from backpost.logutil import warn

NO_LAUNCH_ENV = "BACKPOST_NO_LAUNCH"
# Rocket League on Epic: AppName in Data\Manifests\*.item and artifactId in com.epicgames.eglv2\installations.jsonl.
EPIC_APP_NAME = "Sugar"

_lock = threading.Lock()
_refreshing = False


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


def _refresh() -> None:
    global _refreshing
    try:
        from backpost import opener
        opener.rl_running()
    except Exception as exc:
        warn("rl_launch", exc, "Rocket League running check", once="rl-launch-running")
    finally:
        with _lock:
            _refreshing = False


def rl_running() -> bool | None:
    """The Rocket League process state for the status poll, read from opener's single shared state: never waits on
    the process list. When opener's shared snapshot is stale (or absent), starts one background refresh of opener
    and returns the last known answer; None before the first read."""
    global _refreshing
    from backpost import opener
    answer, fresh = opener.cached_rl_running()
    if fresh:
        return answer
    with _lock:
        start = not _refreshing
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
    """Clear the refresh flag and opener's shared process cache. Tests call it; product code does not."""
    global _refreshing
    with _lock:
        _refreshing = False
    from backpost import opener
    with opener._rl_lock:
        handle = opener._rl_handle
        opener._rl_handle = opener._rl_answer = opener._rl_stamp = None
        opener._rl_unknown = False
        if handle:
            opener._close_handle(handle)
