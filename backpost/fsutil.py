"""Same-directory, complete-file publishing."""
from __future__ import annotations

import ctypes
import errno
import os
import re
import shutil
import stat
import sys
import threading
import time
from pathlib import Path


_TEMP_RE = re.compile(r".+\.\d+\.\d+\.tmp")
# Errors Python 3.12 pathlib Path.is_file/is_dir/exists treated as False; Python 3.15 swallows every OSError.
_MISSING_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_MISSING_WINERRORS = (21, 123, 1921)


def _stat_or_none(path) -> os.stat_result | None:
    try:
        return Path(path).stat()
    except (OSError, ValueError) as exc:
        if (isinstance(exc, ValueError) or exc.errno in _MISSING_ERRNOS
                or getattr(exc, "winerror", None) in _MISSING_WINERRORS):
            return None
        raise


def is_file(path) -> bool:
    """True for an existing regular file; raises OSError on access or device errors instead of returning False."""
    st = _stat_or_none(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def is_dir(path) -> bool:
    """True for an existing directory; raises OSError on access or device errors instead of returning False."""
    st = _stat_or_none(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def exists(path) -> bool:
    """True when `path` exists; raises OSError on access or device errors instead of returning False."""
    return _stat_or_none(path) is not None


def temp_path(path) -> Path:
    path = Path(path)
    return path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def is_temp(name: str) -> bool:
    """True for a file name that temp_path makes."""
    return _TEMP_RE.fullmatch(name) is not None


def move_with_retry(src, dest, *, wait: float = 1.0, clock=None, sleep=None) -> None:
    """os.replace, tried again for `wait` seconds while Windows refuses it: a program holds one side open. `src` stays
    when it fails."""
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    deadline = clock() + wait
    while True:
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            sleep(min(0.05, remaining))


def replace_with_retry(src, dest, *, clock=None, sleep=None) -> None:
    """move_with_retry for a temp file that is worth nothing after a failure: `src` is then deleted."""
    try:
        move_with_retry(src, dest, clock=clock, sleep=sleep)
    except BaseException:
        Path(src).unlink(missing_ok=True)
        raise


def publish_text(path, text: str) -> None:
    publish_bytes(path, text.encode("utf-8"))


def publish_bytes(path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path(path)
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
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
