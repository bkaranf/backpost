"""Process and foreground helpers (Rocket League running / in front). ctypes only."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time

from backpost import brand
from backpost.logutil import emit, warn

RL_EXE = "rocketleague.exe"


if sys.platform == "win32":
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _u32 = ctypes.WinDLL("user32", use_last_error=True)

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32FirstW.restype = wintypes.BOOL
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    _k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _u32.GetForegroundWindow.argtypes = []
    _u32.GetForegroundWindow.restype = wintypes.HWND
    _u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _u32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _u32.AllowSetForegroundWindow.restype = wintypes.BOOL
    _u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _u32.GetClassNameW.restype = ctypes.c_int
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
    _k32.GetSystemTimeAsFileTime.restype = None
    _u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _u32.FindWindowW.restype = wintypes.HWND
    _TH32CS_SNAPPROCESS = 0x2
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000  # The right WaitForSingleObject needs on a process handle
    _WAIT_OBJECT_0 = 0x00000000  # The object is signalled, so the process has ended
    _WAIT_TIMEOUT = 0x00000102  # The object is not signalled, so the process still runs
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

# The one Rocket League process check of a process. With no handle held, callers that do not ask for a fresh
# scan share one snapshot: NOT_SEEN_TTL_S while the last snapshot did not see the game, SEEN_TTL_S while it did (a
# held handle answers by a zero-time wait, with no snapshot at all)
NOT_SEEN_TTL_S = 5.0
SEEN_TTL_S = 2.0
_clock = time.monotonic  # The one name the state reads the time through
_fresh_local = threading.local()  # .depth > 0: every check on this thread takes a fresh snapshot (fresh_checks)
_rl_lock = threading.Lock()  # Covers every read and write of the three names below
_rl_handle: int | None = None  # process handle of the game seen by the last snapshot
_rl_answer: bool | None = None  # answer of the last good snapshot (None: nothing stored)
_rl_stamp: float | None = None  # _clock() reading of that snapshot
_rl_unknown = False  # The last snapshot failed (the answer is unknown, not "closed")
# Measure only, decides nothing: once per game start the log names the seconds from the game process's creation
# to the first sight of its window. Set when a snapshot opens the handle of a new game, cleared when it ends.
RL_WINDOW_CLASS = "LaunchUnrealUWindowsClient"
_win_pid: int | None = None  # the game process of this start
_win_base: float | None = None  # _clock() reading of that process's creation
_win_done = True  # the line of this start is written (or cannot be)
_win_cold = True  # no good snapshot of this process has seen the game closed yet
_win_late = False  # this start was up before any snapshot saw the game closed: a window at the first look is no line
_win_error: tuple[BaseException, str, str] | None = None  # a failure to log outside the lock (exc, what, key)


def _processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, lower-case exe name) of every running process."""
    if sys.platform != "win32":
        return []
    snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE:
        return []
    out = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            out.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile.lower()))
            ok = _k32.Process32NextW(snap, ctypes.byref(entry))
        return out
    finally:
        _k32.CloseHandle(snap)


class _Scope:
    """A per-thread nesting counter used as a context manager (fresh_checks, shared_checks)."""

    def __init__(self, name: str):
        self._name = name

    def __enter__(self):
        setattr(_fresh_local, self._name, getattr(_fresh_local, self._name, 0) + 1)
        return self

    def __exit__(self, *_):
        setattr(_fresh_local, self._name, max(0, getattr(_fresh_local, self._name, 1) - 1))
        return False


def fresh_checks() -> _Scope:
    """`with fresh_checks():` every Rocket League check on this thread inside the block takes a fresh snapshot,
    whatever its caller asked (an injected probe that calls this module included). For the guards of an action that
    is harmful while the game runs (the PsyNet sign-in, the Epic token refresh). Wins over shared_checks. Nests."""
    return _Scope("fresh")


def shared_checks() -> _Scope:
    """`with shared_checks():` a strict check on this thread inside the block (rl_running_strict) is served from
    the shared snapshot instead of a fresh one; an unknown answer still raises. For polls (the replay fetch's
    5 s check), never for a guard. Nests."""
    return _Scope("shared")


def _forced_fresh() -> bool:
    return getattr(_fresh_local, "fresh", 0) > 0


def _shared_ok() -> bool:
    return getattr(_fresh_local, "shared", 0) > 0


def rl_running(*, fresh: bool = False) -> bool:
    """RocketLeague.exe is among the running processes; under playback: the fake Stats API is connected.
    fresh: a new snapshot instead of the shared one."""
    from backpost import playback
    if playback.active():
        return bool(playback.connected)
    return rl_process_running(fresh=fresh)


def cached_rl_running() -> tuple[bool | None, bool]:
    """Non-blocking read of opener's shared Rocket League running state: (answer, is_fresh).
    Under playback, returns (bool(playback.connected), True). If another thread holds _rl_lock (taking a
    snapshot), returns the last answer as not fresh without waiting. While a live process handle is held, checks it
    with a zero-time wait and returns (True, True) if still alive, or clears it and returns (False, False) when
    ended. Otherwise returns the last snapshot answer and whether it is still within its TTL. Never takes a
    process snapshot."""
    global _rl_handle, _rl_answer, _rl_stamp, _rl_unknown
    from backpost import playback
    if playback.active():
        return bool(playback.connected), True
    if not _rl_lock.acquire(blocking=False):
        return _rl_answer, False
    try:
        if _rl_handle:
            if _process_running(_rl_handle):
                _rl_unknown = False
                return True, True
            handle, _rl_handle, _rl_answer, _rl_stamp = _rl_handle, None, False, None
            _close_handle(handle)
            return False, False
        if _rl_answer is not None and _rl_stamp is not None \
                and _clock() - _rl_stamp < (SEEN_TTL_S if _rl_answer else NOT_SEEN_TTL_S):
            return _rl_answer, True
        return _rl_answer, False
    finally:
        _rl_lock.release()


def rl_running_strict() -> bool:
    """rl_running() for callers that must never read "unknown" as "not running" (the PsyNet sign-in kicks a
    running game): the same playback answer, else an unreadable process list raises OSError. A fresh snapshot,
    except inside shared_checks() (a poll: the shared answer, still raising on an unknown one)."""
    from backpost import playback
    if playback.active():
        return bool(playback.connected)
    return rl_process_running(strict=True)


def rl_up_or_unknown(*, fresh: bool = False) -> bool:
    """For callers that act on "Rocket League closed" (stop the capture, start a probe, compact, bring the
    app forward): rl_running() read strictly. True while the game runs and also when the answer is unknown (the
    last snapshot failed, or any error); False only from a good snapshot without the game (or playback's answer).
    fresh: a new snapshot instead of the shared one. Never raises."""
    try:
        if fresh:
            with fresh_checks():
                up = rl_running()
        else:
            up = rl_running()
        if up:
            return True
    except Exception as exc:  # unknown is not closed
        warn("opener", exc, "Rocket League running check", once="opener-rl-unknown")
        return True
    from backpost import playback
    if playback.active():
        return False
    with _rl_lock:
        unknown = _rl_unknown
    if unknown:
        warn("opener", OSError("game process inventory unavailable"), "Rocket League running check",
             once="opener-rl-unknown")
    return unknown


def rl_last_unknown() -> bool:
    """The last process snapshot failed (the answer is unknown). Never raises."""
    with _rl_lock:
        return bool(_rl_unknown)


def rl_process_running(*, strict: bool = False, fresh: bool | None = None) -> bool:
    """RocketLeague.exe is among the running processes (no playback branch). strict: an empty inventory
    (enumeration failure; a real Windows inventory is never empty) raises OSError instead of meaning absent.
    fresh: take a new snapshot (None: as strict, so a strict caller keeps its fresh snapshot, except inside
    shared_checks()); inside fresh_checks() every call is fresh.
    One process-wide state behind a lock. While a handle of the game is held, the wait on it answers with no
    snapshot. Without one, other callers share one snapshot: NOT_SEEN_TTL_S while it did not see the game,
    SEEN_TTL_S while it did. A fresh snapshot refreshes the shared answer. A failed snapshot clears the state
    and is never stored."""
    up = _rl_check(strict=strict, fresh=fresh)
    if up:
        _note_window()
    return up


def _rl_check(*, strict: bool, fresh: bool | None) -> bool:
    """The answer of rl_process_running."""
    global _rl_handle, _rl_answer, _rl_stamp, _rl_unknown, _win_pid, _win_cold, _win_error
    if fresh is None:
        fresh = strict and not _shared_ok()
    fresh = bool(fresh) or _forced_fresh()
    with _rl_lock:
        if _rl_handle:
            if _process_running(_rl_handle):
                _rl_unknown = False
                return True
            handle, _rl_handle, _rl_answer, _rl_stamp = _rl_handle, None, None, None  # ended: close once,
            _close_handle(handle)  # then a snapshot (another game process may exist)
        if not fresh and _rl_answer is not None and _rl_stamp is not None \
                and _clock() - _rl_stamp < (SEEN_TTL_S if _rl_answer else NOT_SEEN_TTL_S):
            return _rl_answer
        processes = _processes()
        if not processes:
            _rl_answer = _rl_stamp = None
            _rl_unknown = True  # rl_up_or_unknown reads this False as "unknown"
            if strict:
                raise OSError("game process inventory unavailable")
            return False
        pid = next((pid for pid, _, exe in processes if exe == RL_EXE), None)
        _rl_answer, _rl_stamp, _rl_unknown = pid is not None, _clock(), False
        if pid is None:
            _win_pid, _win_cold = None, False  # the game is closed: the next start gets its own line
        else:
            _rl_handle = _open_process(pid) or None  # a failed open is retried at the next snapshot
            if _rl_handle and pid != _win_pid:
                _start_window_watch(pid, _rl_handle)
            elif not _rl_handle and pid != _win_pid:
                _win_error = (OSError("game process handle unavailable"), "game process age", "opener-rl-age")
        return _rl_answer


def _start_window_watch(pid: int, handle: int) -> None:
    """A new game start: note its creation on the _clock() scale. Under _rl_lock; a failure is kept for
    _note_window to log outside the lock. Never raises."""
    global _win_pid, _win_base, _win_done, _win_error, _win_late
    _win_pid, _win_base, _win_done, _win_late = pid, None, True, _win_cold
    try:
        age = _process_age(handle)
    except Exception as exc:
        _win_error = (exc, "game process age", "opener-rl-age")
        return
    if age is None:
        _win_error = (OSError("game process creation time unavailable"), "game process age", "opener-rl-age")
        return
    _win_base, _win_done = _clock() - age, False


def _note_window() -> None:
    """While the line of this game start is not written: look for the game's window once; at the first hit
    write the seconds from the process creation. A game already up when this process first looked writes no line
    when its window is there at the first look (that number would be its uptime). Decides nothing. Logs outside
    _rl_lock. Never raises."""
    global _win_done, _win_error, _win_late
    seconds = None
    with _rl_lock:
        error, _win_error = _win_error, None
        if error is None and not _win_done and _win_base is not None:
            try:
                found = _find_rl_window()
            except Exception as exc:
                error, found = (exc, "game window lookup", "opener-rl-window"), False
            late, _win_late = _win_late, False
            if found:
                _win_done = True
                if not late:
                    seconds = max(0.0, _clock() - _win_base)
    if error is not None:
        warn("opener", error[0], error[1], once=error[2])
    if seconds is not None:
        emit(f"rocket league window after {seconds:.1f} s")


def _find_rl_window() -> bool:
    """A top-level window of Rocket League's class exists (FindWindowW by class only, no title read)."""
    if sys.platform != "win32":
        return False
    return bool(_u32.FindWindowW(RL_WINDOW_CLASS, None))


def _process_age(handle: int) -> float | None:
    """Seconds since the creation of the process behind `handle` (None when it cannot be read)."""
    if sys.platform != "win32" or not handle:
        return None
    created, exited, kernel, user, now = (wintypes.FILETIME() for _ in range(5))
    if not _k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel),
                                ctypes.byref(user)):
        return None
    _k32.GetSystemTimeAsFileTime(ctypes.byref(now))

    def ticks(ft) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return max(0.0, (ticks(now) - ticks(created)) / 1e7)


def _open_process(pid: int) -> int | None:
    """A handle of process `pid` that can be waited on (SYNCHRONIZE plus the limited query right); None
    when the open fails or off Windows."""
    if sys.platform != "win32" or not pid:
        return None
    return _k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid) or None


def _process_running(handle: int) -> bool:
    """True only when a zero-time wait on the process handle times out (the process has not
    ended); an ended process and a failed wait both read False."""
    if sys.platform != "win32" or not handle:
        return False
    return _k32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT


def _process_ended(handle: int) -> bool:
    """True only when a zero-time wait on the process handle says that the process has ended; a running process and a
    failed wait both read False. For an action that harms a process that still runs."""
    if sys.platform != "win32" or not handle:
        return False
    return _k32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0


def _close_handle(handle: int) -> None:
    """CloseHandle."""
    if sys.platform == "win32" and handle:
        _k32.CloseHandle(handle)


def _reset_rl_state() -> None:
    """Close a held handle and clear the stored answer. Tests call it; product code does not."""
    global _rl_handle, _rl_answer, _rl_stamp, _rl_unknown, _win_pid, _win_base, _win_done, _win_error, _win_cold, \
        _win_late
    with _rl_lock:
        handle, _rl_handle, _rl_answer, _rl_stamp, _rl_unknown = _rl_handle, None, None, None, False
        _win_pid, _win_base, _win_done, _win_error, _win_cold, _win_late = None, None, True, None, True, False
        if handle:
            _close_handle(handle)


def foreground_pid() -> int:
    """Process id of the foreground window (0 when there is none)."""
    if sys.platform != "win32":
        return 0
    hwnd = _u32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _u32.GetWindowThreadProcessId(hwnd, ctypes.pointer(pid))
    return pid.value


def window_pid(hwnd) -> int:
    """Process id of window `hwnd` (0 when it cannot be read). Never raises."""
    if sys.platform != "win32" or not hwnd:
        return 0
    try:
        pid = wintypes.DWORD(0)
        _u32.GetWindowThreadProcessId(hwnd, ctypes.pointer(pid))
        return int(pid.value)
    except Exception as exc:
        warn("opener", exc, "window pid", once="opener-window-pid")
        return 0


def window_desc(hwnd) -> str:
    """"<image> <class>" of window `hwnd`, an unreadable part as "?"; a log line shows its front_words. Never raises."""
    if not hwnd:
        return "no window"
    try:
        image = image_name(window_pid(hwnd)) or "?"
    except Exception as exc:
        warn("opener", exc, "window image", once="opener-window-image")
        image = "?"
    try:
        buf = ctypes.create_unicode_buffer(256)
        _u32.GetClassNameW(hwnd, buf, 256)
        klass = buf.value or "?"
    except Exception as exc:
        warn("opener", exc, "window class", once="opener-window-class")
        klass = "?"
    return f"{image} {klass}"


_FRONT_WORDS = {RL_EXE: "Rocket League", brand.APP_EXE.lower(): brand.NAME, brand.ENGINE_EXE.lower(): brand.NAME}
_NO_PROGRAM = {"", "no window", "unknown", "unknown window", "RL", *_FRONT_WORDS.values()}  # words that a line holds


def front_words(desc: str) -> str:
    """`desc` (window_desc) for a log line: Rocket League and Backpost by name, every other program as "another app".
    The diagnostics zip holds the log, and what else runs on the PC is not for a bug report."""
    if desc in _NO_PROGRAM:
        return desc
    return _FRONT_WORDS.get(desc.partition(" ")[0].lower(), "another app")


def foreground_desc() -> str:
    """window_desc of the foreground window. Never raises."""
    try:
        return window_desc(_u32.GetForegroundWindow())
    except Exception as exc:
        warn("opener", exc, "foreground window", once="opener-foreground")
        return "no window"


def in_tree(pid: int, root: int) -> bool:
    """Process `pid` is `root` or a descendant of it (at most 8 parent steps, one snapshot)."""
    if not pid or not root:
        return False
    if pid == root:
        return True
    try:
        parents = {p: pp for p, pp, _ in _processes()}
        for _ in range(8):
            pid = parents.get(pid, 0)
            if not pid:
                return False
            if pid == root:
                return True
    except Exception as exc:
        warn("opener", exc, "process tree", once="opener-in-tree")
    return False


def allow_foreground(pid: int) -> bool:
    """Let process `pid` (the debrief host) take the foreground; only works while this process may
    (e.g. it just received a hotkey). Never injects input."""
    if sys.platform != "win32" or not pid:
        return False
    try:
        return bool(_u32.AllowSetForegroundWindow(pid))
    except Exception as exc:
        warn("opener", exc, "foreground grant")
        return False


def rl_foreground() -> bool:
    """The foreground window belongs to a process whose image name is RocketLeague.exe; under playback: the
    fake Stats API is connected (the played match counts as in front)."""
    from backpost import playback
    if playback.active():
        return bool(playback.connected)
    return image_name(foreground_pid()) == RL_EXE


def image_name(pid: int) -> str:
    """Lower-case executable file name of a process ("" when it cannot be read)."""
    if sys.platform != "win32" or not pid:
        return ""
    proc = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not _k32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    finally:
        _k32.CloseHandle(proc)

