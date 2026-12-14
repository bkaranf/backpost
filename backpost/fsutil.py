"""Same-directory, complete-file publishing."""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
import threading
import time
from pathlib import Path


def temp_path(path) -> Path:
    path = Path(path)
    return path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def replace_with_retry(src, dest, *, clock=None, sleep=None) -> None:
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    deadline = clock() + 1.0
    try:
        while True:
            try:
                os.replace(src, dest)
                return
            except PermissionError:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise
                sleep(min(0.05, remaining))
    except BaseException:
        Path(src).unlink(missing_ok=True)
        raise


def publish_text(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path(path)
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def publish_copy(src, dest) -> None:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path(dest)
    try:
        shutil.copyfile(src, tmp)
        with tmp.open("r+b") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


if sys.platform == "win32":
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _INVALID_HANDLE = wintypes.HANDLE(-1).value


def can_open_exclusive(path) -> bool:
    """True when nobody else holds the file open (Windows: share mode zero)."""
    if sys.platform != "win32":
        try:
            with open(path, "rb"):
                return True
        except OSError:  # silent: probe: a file that cannot be opened is the answer
            return False
    handle = _k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle is None or handle == _INVALID_HANDLE:
        return False
    _k32.CloseHandle(handle)
    return True


def sweep_temps(dirs, older_than_s: float = 600) -> None:
    cutoff = time.time() - older_than_s
    for folder in dirs:
        for path in Path(folder).iterdir() if Path(folder).is_dir() else ():
            if path.suffix not in (".tmp", ".part"):
                continue
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError as exc:
                print(f"temp not removed: {path.name}: {type(exc).__name__}", flush=True)
