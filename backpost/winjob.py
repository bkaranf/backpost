"""Kill-on-close Windows Job Objects: one ctypes home for game_guard, app_engine, overlay and debriefwin.

Every call raises OSError (ctypes.WinError) on failure except `active` (0) and `close` (best effort); each caller
maps that to its own contract."""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

KILL_ON_JOB_CLOSE = 0x00002000
BREAKAWAY_OK = 0x00000800  # Only a child started with CREATE_BREAKAWAY_FROM_JOB leaves
_BASIC_ACCOUNTING_CLASS = 1
_PROCESS_ID_LIST_CLASS = 3
_EXTENDED_LIMIT_CLASS = 9
_ERROR_MORE_DATA = 234


class BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("ReadOperationCount", "WriteOperationCount",
                                                        "OtherOperationCount", "ReadTransferCount",
                                                        "WriteTransferCount", "OtherTransferCount")]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class BasicAccounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.c_void_p]
    _k32.QueryInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL


def create(*, breakaway: bool = False) -> int:
    """A new kill-on-close job (plus BREAKAWAY_OK when asked); raises OSError, closing the handle on failure."""
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE | (BREAKAWAY_OK if breakaway else 0)
    if not _k32.SetInformationJobObject(job, _EXTENDED_LIMIT_CLASS, ctypes.byref(info), ctypes.sizeof(info)):
        error = ctypes.get_last_error()
        _k32.CloseHandle(job)
        raise ctypes.WinError(error)
    return job


def assign(job, process_handle) -> None:
    """Put a process (its handle, or -1 for the current process) in `job`; raises OSError."""
    if not _k32.AssignProcessToJobObject(job, process_handle):
        raise ctypes.WinError(ctypes.get_last_error())


def active(job) -> int:
    """Live processes in `job`; 0 when the query fails."""
    acct = BasicAccounting()
    if not _k32.QueryInformationJobObject(job, _BASIC_ACCOUNTING_CLASS, ctypes.byref(acct), ctypes.sizeof(acct),
                                          None):
        return 0
    return acct.ActiveProcesses


def pids(job) -> list[int]:
    """Process ids in `job`, growing the buffer while descendants outgrow it; raises OSError."""
    capacity = 16
    while True:
        class ProcessIds(ctypes.Structure):
            _fields_ = [("assigned", wintypes.DWORD), ("count", wintypes.DWORD),
                        ("ids", ctypes.c_size_t * capacity)]

        info = ProcessIds()
        if _k32.QueryInformationJobObject(job, _PROCESS_ID_LIST_CLASS, ctypes.byref(info), ctypes.sizeof(info),
                                          None):
            return list(info.ids[:info.count])
        error = ctypes.get_last_error()
        if error != _ERROR_MORE_DATA:
            raise ctypes.WinError(error)
        capacity = max(capacity * 2, info.assigned)


def terminate(job) -> None:
    """Kill every process in `job`; raises OSError."""
    if not _k32.TerminateJobObject(job, 1):
        raise ctypes.WinError(ctypes.get_last_error())


def close(job) -> None:
    """Close the job handle (kill on close ends what is left); never raises."""
    if job:
        _k32.CloseHandle(job)
