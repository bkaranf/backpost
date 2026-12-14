"""Single-instance lock next to backpost.db."""
from __future__ import annotations

import os
import sys

LOCK_FILE = "backpost.lock"


def acquire(path: str | os.PathLike = LOCK_FILE) -> int | None:
    """Open `path` and take a non-blocking exclusive lock on its first byte.
    Returns a handle (released by the OS when the process ends) or None when another holder has it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # silent: another process holds the lock: fd closed, no lock
        os.close(fd)
        return None
    return fd


def release(handle: int) -> None:
    """Release a handle from acquire (tests; a normal run lets the OS release it at exit)."""
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)
