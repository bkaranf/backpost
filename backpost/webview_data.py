"""The WebView2 data folder of each Backpost process that draws a page: <run folder>\\webview\\<role>-<pid>.

WebView2 needs a folder on disk also in private mode. With none named, pywebview makes one in %TEMP% under a random
name and removes it only when its window closes; a process that is killed, or that ends at once, leaves it there and
nothing can tell later whose it was. Here the name says which process made it, so a start of the app removes the
folders of the processes that are gone. Folders that older versions left in %TEMP% are not touched: their names do not
say that they are Backpost's."""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import threading
from pathlib import Path

from backpost.logutil import warn

FOLDER = "webview"
APP, OVERLAY = "app", "overlay"  # the main window; the host of the windows over the game
_NAME = re.compile(rf"(?:{APP}|{OVERLAY})-([1-9]\d{{0,9}})")
_ERROR_INVALID_PARAMETER = 87  # OpenProcess: no process has this id


def folder(base, role: str) -> Path:
    """This process's folder under `base` (playback.instance_dir()). pywebview makes it at the start of the window and
    removes it at its normal end; one that an earlier process with the same id left is used again."""
    return Path(base) / FOLDER / f"{role}-{os.getpid()}"


def _gone(pid: int) -> bool:
    """True when no process `pid` runs. An open that Windows refuses (another user's process) and a wait that fails
    count as running."""
    from backpost import opener
    handle = opener._open_process(pid)
    if handle is None:
        return ctypes.get_last_error() == _ERROR_INVALID_PARAMETER
    try:
        return opener._process_ended(handle)
    finally:
        opener._close_handle(handle)


def sweep(base) -> tuple[int, int]:
    """Remove the folders under `base` whose process is gone: (removed, still held by a browser that is closing; the
    next start tries those again). Only real folders with a name folder() makes, never this process's own. Nothing
    when FOLDER itself is a link: what it holds lies outside `base`."""
    removed = held = 0
    root = Path(base) / FOLDER
    if root.is_symlink() or root.is_junction():
        return 0, 0
    try:
        entries = sorted(root.iterdir())
    except FileNotFoundError:  # silent: no window has drawn a page yet
        return 0, 0
    for path in entries:
        found = _NAME.fullmatch(path.name)
        if not found or path.is_symlink() or path.is_junction() or not path.is_dir():
            continue
        pid = int(found.group(1))
        if pid == os.getpid() or not _gone(pid):
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:  # silent: counted; launch_sweep logs the count
            held += 1
    return removed, held


def launch_sweep(base, log) -> None:
    """sweep(base) on a background thread at the app's start; one line when it found a folder of an ended process."""
    def run() -> None:
        try:
            removed, held = sweep(base)
        except Exception as exc:  # never into the app's start
            warn("app", exc, "browser folders")
            return
        if removed or held:
            log(f"app: browser folders of ended processes: {removed} removed, {held} still in use")
    threading.Thread(target=run, name="backpost-webview-sweep", daemon=True).start()
