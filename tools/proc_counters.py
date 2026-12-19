"""The Windows process list for tools/report_host_probe.py, read only.

Standard library only (ctypes). One Toolhelp snapshot gives each running process: its id, its parent, its image name
and its thread count. Nothing here opens another process, reads or writes the memory of a process, starts or stops a
process, changes a priority, makes a window, takes focus or opens a socket.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

TH32CS_SNAPPROCESS = 0x2
RL_IMAGES = ("rocketleague.exe",)  # Rocket League is found by image name in the code, never on a command line


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


_API = {}


def _api():
    """The kernel32 entry points with typed arguments (handles are pointer sized)."""
    if _API:
        return _API
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    H, D, B, P = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p
    sigs = [
        ("CloseHandle", B, [H]),
        ("CreateToolhelp32Snapshot", H, [D, D]),
        ("Process32FirstW", B, [H, P]),
        ("Process32NextW", B, [H, P]),
    ]
    for name, res, args in sigs:
        fn = getattr(k32, name)
        fn.restype, fn.argtypes = res, args
        _API[name] = fn
    return _API


def list_processes() -> dict[int, dict]:
    """A Toolhelp process snapshot -> {pid: {"pid", "ppid", "name", "threads"}}."""
    api = _api()
    snap = api["CreateToolhelp32Snapshot"](TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot failed")
    out = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = api["Process32FirstW"](snap, ctypes.byref(entry))
        while ok:
            out[entry.th32ProcessID] = {"pid": entry.th32ProcessID, "ppid": entry.th32ParentProcessID,
                                        "name": entry.szExeFile, "threads": entry.cntThreads}
            ok = api["Process32NextW"](snap, ctypes.byref(entry))
    finally:
        api["CloseHandle"](snap)
    return out
