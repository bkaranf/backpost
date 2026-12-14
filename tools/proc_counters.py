"""Read-only process and system counters for Windows (the live probe and the harness snapshot share them).

Standard library only (ctypes). Every other process is opened with PROCESS_QUERY_LIMITED_INFORMATION and nothing
more: the same right Task Manager uses. Nothing here reads or writes the memory of another process, starts or stops
a process, makes a window, takes focus or opens a socket. The TCP and UDP endpoint counts come from the IP helper
owner-pid tables (a table read, not a socket). GPU and hard-fault counters come from one PDH query; a PDH counter
set that this PC does not have gives `None` (the probe writes `gpu: n/a`), not a fault.

Pure parts (fixture tests): parse_tcp4/parse_tcp6/parse_udp4/parse_udp6 (raw IP helper tables), endpoint_counts,
gpu_util_by_pid/gpu_mem_by_pid (PDH array items), classify (roles in the Backpost tree), delta_record (one sample
pair -> one probe record with the CPU seconds of the interval).
Windows parts: list_processes, process_counters, system_counters, ip_tables, Pdh, Sampler, set_idle_priority;
ProcObjects and mem_sample (process objects, free memory; the pure parts mem_text, mem_cost, memlog_row,
memlog_append write the gate's memory lines); display_adapters (a registry read) and amd_driver_line (the AMD
driver guard).
"""
from __future__ import annotations

import ctypes
import os
import re
import struct
import time
from collections import Counter
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000  # the only access right this module asks for (a hard limit)
IDLE_PRIORITY_CLASS = 0x40
TH32CS_SNAPPROCESS = 0x2
AF_INET = 2
AF_INET6 = 23
TCP_TABLE_OWNER_PID_ALL = 5
UDP_TABLE_OWNER_PID = 1
ERROR_INSUFFICIENT_BUFFER = 122
GR_GDIOBJECTS = 0
GR_USEROBJECTS = 1
MB = 1024 * 1024
FILETIME_UNIX_OFFSET_S = 11644473600  # seconds from 1601-01-01 to 1970-01-01

RL_IMAGES = ("rocketleague.exe",)  # Rocket League is found by image name in the code, never on a command line
APP_IMAGES = ("backpost.exe",)
ENGINE_IMAGES = ("backpost-engine.exe",)
WEBVIEW_IMAGES = ("msedgewebview2.exe",)

TCP_STATES = {1: "CLOSED", 2: "LISTEN", 3: "SYN_SENT", 4: "SYN_RCVD", 5: "ESTABLISHED", 6: "FIN_WAIT1",
              7: "FIN_WAIT2", 8: "CLOSE_WAIT", 9: "CLOSING", 10: "LAST_ACK", 11: "TIME_WAIT", 12: "DELETE_TCB"}
TCP4_ROW = 24  # MIB_TCPROW_OWNER_PID: 6 DWORDs
TCP6_ROW = 56  # MIB_TCP6ROW_OWNER_PID: 16 + 4 + 4 + 16 + 4 + 4 + 4 + 4
UDP4_ROW = 12  # MIB_UDPROW_OWNER_PID: 3 DWORDs
UDP6_ROW = 28  # MIB_UDP6ROW_OWNER_PID: 16 + 4 + 4 + 4

PDH_COUNTERS = {"gpu_util": r"\GPU Engine(*)\Utilization Percentage",
                "gpu_mem": r"\GPU Process Memory(*)\Dedicated Usage",
                "hard_faults": r"\Memory\Page Reads/sec"}
PDH_FMT_DOUBLE = 0x200
PDH_FMT_NOCAP100 = 0x8000
PDH_MORE_DATA = 0x800007D2
PDH_VALID_STATUS = (0, 1)  # PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA
PDH_PID = re.compile(r"(?:^|_)pid_(\d+)_")
PDH_ENGTYPE = re.compile(r"engtype_(.*)$")


# ------------------------------------------------------------------ pure parsing (fixture tests)
def _port(value: int) -> int:
    """An IP helper port DWORD (network byte order in the low 16 bits) -> the port number."""
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


def _rows(buf: bytes, size: int):
    """(offset of each row) of an IP helper table: a DWORD count, then `count` rows of `size` bytes (cut to buf)."""
    if len(buf) < 4:
        return
    count = struct.unpack_from("<I", buf, 0)[0]
    for i in range(count):
        off = 4 + i * size
        if off + size > len(buf):
            return
        yield off


def parse_tcp4(buf: bytes) -> list[dict]:
    """MIB_TCPTABLE_OWNER_PID bytes -> [{"pid", "state", "lport", "rport"}]."""
    out = []
    for off in _rows(buf, TCP4_ROW):
        state, _laddr, lport, _raddr, rport, pid = struct.unpack_from("<6I", buf, off)
        out.append({"pid": pid, "state": TCP_STATES.get(state, str(state)), "lport": _port(lport),
                    "rport": _port(rport)})
    return out


def parse_tcp6(buf: bytes) -> list[dict]:
    """MIB_TCP6TABLE_OWNER_PID bytes -> [{"pid", "state", "lport", "rport"}]."""
    out = []
    for off in _rows(buf, TCP6_ROW):
        _lscope, lport = struct.unpack_from("<2I", buf, off + 16)
        _rscope, rport, state, pid = struct.unpack_from("<4I", buf, off + 40)
        out.append({"pid": pid, "state": TCP_STATES.get(state, str(state)), "lport": _port(lport),
                    "rport": _port(rport)})
    return out


def parse_udp4(buf: bytes) -> list[dict]:
    """MIB_UDPTABLE_OWNER_PID bytes -> [{"pid", "lport"}]."""
    out = []
    for off in _rows(buf, UDP4_ROW):
        _laddr, lport, pid = struct.unpack_from("<3I", buf, off)
        out.append({"pid": pid, "lport": _port(lport)})
    return out


def parse_udp6(buf: bytes) -> list[dict]:
    """MIB_UDP6TABLE_OWNER_PID bytes -> [{"pid", "lport"}]."""
    out = []
    for off in _rows(buf, UDP6_ROW):
        _scope, lport, pid = struct.unpack_from("<3I", buf, off + 16)
        out.append({"pid": pid, "lport": _port(lport)})
    return out


def endpoint_counts(tcp_rows, udp_rows) -> dict:
    """Parsed rows -> {"per_pid": {pid: {"tcp": n, "udp": n}}, "tcp_states": {state: n}, "tcp": n, "udp": n}."""
    per_pid: dict[int, dict] = {}
    states = Counter()
    for row in tcp_rows:
        per_pid.setdefault(row["pid"], {"tcp": 0, "udp": 0})["tcp"] += 1
        states[row["state"]] += 1
    for row in udp_rows:
        per_pid.setdefault(row["pid"], {"tcp": 0, "udp": 0})["udp"] += 1
    return {"per_pid": per_pid, "tcp_states": dict(states), "tcp": len(tcp_rows), "udp": len(udp_rows)}


def _pdh_items(items):
    """(name, status, value) PDH array items -> (pid, name, value) for the valid ones with a pid in the name."""
    for name, status, value in items:
        if status not in PDH_VALID_STATUS or value is None:
            continue
        m = PDH_PID.search(name or "")
        if m:
            yield int(m.group(1)), name, float(value)


def gpu_util_by_pid(items) -> dict[int, float]:
    """`GPU Engine(*)\\Utilization Percentage` items -> {pid: percent}. As Task Manager: per pid the engines of one
    engine type are summed, and the pid's value is the busiest engine type."""
    by_type: dict[int, Counter] = {}
    for pid, name, value in _pdh_items(items):
        m = PDH_ENGTYPE.search(name)
        by_type.setdefault(pid, Counter())[m.group(1) if m else "?"] += value
    return {pid: round(max(types.values()), 3) for pid, types in by_type.items()}


def gpu_mem_by_pid(items) -> dict[int, float]:
    """`GPU Process Memory(*)\\Dedicated Usage` items (bytes) -> {pid: bytes}, summed over adapters."""
    out: Counter = Counter()
    for pid, _name, value in _pdh_items(items):
        out[pid] += value
    return dict(out)


def classify(procs: dict[int, dict]) -> dict[int, tuple[str, str]]:
    """{pid: {"pid", "ppid", "name", optional "create"}} -> {pid: (role, group)} for the tracked processes.

    role: rl, app, engine, webview, child. group: rl, app (Backpost.exe and its children outside the engine) or
    engine (backpost-engine.exe and its children). A child whose create time is before its parent's is a reused
    parent pid, not a child."""
    out: dict[int, tuple[str, str]] = {}
    kids: dict[int, list[int]] = {}
    for pid, proc in procs.items():
        kids.setdefault(proc.get("ppid"), []).append(pid)
        name = (proc.get("name") or "").lower()
        if name in RL_IMAGES:
            out[pid] = ("rl", "rl")
        elif name in APP_IMAGES:
            out[pid] = ("app", "app")
        elif name in ENGINE_IMAGES:
            out[pid] = ("engine", "engine")
    todo = [pid for pid, (role, _g) in out.items() if role in ("app", "engine")]
    seen = set(todo)
    while todo:
        parent = todo.pop()
        pgroup = out[parent][1]
        for child in kids.get(parent, []):
            if child in seen or child == parent:
                continue
            pc, cc = procs[parent].get("create"), procs[child].get("create")
            if pc is not None and cc is not None and cc < pc:
                continue
            name = (procs[child].get("name") or "").lower()
            if name in ENGINE_IMAGES:
                out[child] = ("engine", "engine")
            elif name in WEBVIEW_IMAGES:
                out[child] = ("webview", pgroup)
            else:
                out[child] = ("child", pgroup)
            seen.add(child)
            todo.append(child)
    return out


def filetime_of(unix_s: float) -> int:
    """Unix seconds -> FILETIME (100 ns since 1601)."""
    return int((unix_s + FILETIME_UNIX_OFFSET_S) * 10_000_000)


GROUP_KEYS = ("cpu_s", "private_mb", "ws_mb", "handles", "threads", "gdi", "user", "gpu_pct", "gpu_mem_mb", "tcp",
              "udp")


def _mb(value):
    return None if value is None else round(value / MB, 1)


def delta_record(prev: dict, cur: dict) -> dict:
    """Two samples (cumulative CPU) -> one probe record: per tracked process the CPU seconds of the interval and the
    current values; group sums; rl_running, app_running, engine_alive; system; gpu state; self.

    A process in both samples (same pid and create time) gets cur - prev. A process created after the previous
    sample gets all its CPU. A process that was there before but not in the previous sample gets None (unknown)."""
    prev_cpu = {(p["pid"], p.get("create")): p.get("cpu_s") for p in prev.get("procs", {}).values()}
    prev_ft = filetime_of(prev["wall"])
    gpu_util, gpu_mem = cur.get("gpu_util"), cur.get("gpu_mem")
    gpu_ok = gpu_util is not None
    endpoints = cur.get("endpoints") or {}
    per_pid = endpoints.get("per_pid") or {}
    rows = []
    for pid, p in sorted(cur.get("procs", {}).items()):
        key = (pid, p.get("create"))
        cpu = p.get("cpu_s")
        if cpu is None:
            delta = None
        elif key in prev_cpu and prev_cpu[key] is not None:
            delta = max(0.0, cpu - prev_cpu[key])
        elif p.get("create") is not None and p["create"] >= prev_ft:
            delta = cpu
        else:
            delta = None
        eps = per_pid.get(pid) or per_pid.get(str(pid)) or {}
        rows.append({"pid": pid, "ppid": p.get("ppid"), "name": p.get("name"), "role": p.get("role"),
                     "group": p.get("group"), "path": p.get("path"),
                     "cpu_s": None if delta is None else round(delta, 3),
                     "private_mb": _mb(p.get("private")), "ws_mb": _mb(p.get("ws")),
                     "handles": p.get("handles"), "threads": p.get("threads"), "gdi": p.get("gdi"),
                     "user": p.get("user"),
                     "gpu_pct": (gpu_util or {}).get(pid, 0.0) if gpu_ok else None,
                     "gpu_mem_mb": _mb((gpu_mem or {}).get(pid, 0.0)) if gpu_mem is not None else None,
                     "tcp": eps.get("tcp", 0), "udp": eps.get("udp", 0)})
    groups = {}
    for name, members in (("rl", ("rl",)), ("app", ("app",)), ("engine", ("engine",)),
                          ("backpost", ("app", "engine"))):
        sel = [r for r in rows if r["group"] in members]
        g = {"count": len(sel), "cpu_unknown": sum(1 for r in sel if r["cpu_s"] is None)}
        for k in GROUP_KEYS:
            vals = [r[k] for r in sel if r[k] is not None]
            g[k] = round(sum(vals), 3) if vals else (None if k.startswith("gpu") and not gpu_ok else 0)
        groups[name] = g
    app_pids = {r["pid"] for r in rows if r["role"] == "app"}
    engine_alive = any(r["role"] == "engine" and r["ppid"] in app_pids for r in rows)
    interval = cur["mono"] - prev["mono"]
    self_prev, self_cur = prev.get("self") or {}, cur.get("self") or {}
    self_cpu = None
    if self_cur.get("cpu_s") is not None and self_prev.get("cpu_s") is not None:
        self_cpu = round(max(0.0, self_cur["cpu_s"] - self_prev["cpu_s"]), 4)
    system = dict(cur.get("system") or {})
    system["hard_faults_s"] = cur.get("hard_faults_s")
    system["tcp"] = endpoints.get("tcp")
    system["udp"] = endpoints.get("udp")
    system["tcp_states"] = endpoints.get("tcp_states")
    return {"kind": "sample", "t": datetime.fromtimestamp(cur["wall"]).astimezone().isoformat(timespec="seconds"),
            "interval_s": round(interval, 2), "procs": rows, "groups": groups,
            "rl_running": any(r["role"] == "rl" for r in rows), "app_running": bool(app_pids),
            "engine_alive": engine_alive, "system": system, "gpu": "ok" if gpu_ok else "n/a",
            "self": {"cpu_s": self_cpu, "ws_mb": _mb(self_cur.get("ws"))}}


# ------------------------------------------------------------------ Windows calls (ctypes, read only)
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


class _PMC_EX(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


class _PERF_INFO(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]


class _PDH_VALUE_UNION(ctypes.Union):
    _fields_ = [("longValue", ctypes.c_long), ("doubleValue", ctypes.c_double), ("largeValue", ctypes.c_longlong),
                ("pointer", ctypes.c_void_p)]


class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("u", _PDH_VALUE_UNION)]


class _PDH_FMT_ITEM(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PDH_FMT_COUNTERVALUE)]


_API = {}


def _api():
    """The kernel32, user32 and iphlpapi entry points with typed arguments (handles are pointer sized)."""
    if _API:
        return _API
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    iph = ctypes.WinDLL("iphlpapi", use_last_error=True)
    H, D, B, P = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.c_void_p
    sigs = [
        (k32, "OpenProcess", H, [D, B, D]),
        (k32, "CloseHandle", B, [H]),
        (k32, "GetCurrentProcess", H, []),
        (k32, "SetPriorityClass", B, [H, D]),
        (k32, "GetProcessTimes", B, [H, P, P, P, P]),
        (k32, "K32GetProcessMemoryInfo", B, [H, P, D]),
        (k32, "GetProcessHandleCount", B, [H, ctypes.POINTER(D)]),
        (k32, "QueryFullProcessImageNameW", B, [H, D, ctypes.c_wchar_p, ctypes.POINTER(D)]),
        (k32, "CreateToolhelp32Snapshot", H, [D, D]),
        (k32, "Process32FirstW", B, [H, P]),
        (k32, "Process32NextW", B, [H, P]),
        (k32, "K32GetPerformanceInfo", B, [P, D]),
        (u32, "GetGuiResources", D, [H, D]),
        (iph, "GetExtendedTcpTable", D, [P, ctypes.POINTER(D), B, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]),
        (iph, "GetExtendedUdpTable", D, [P, ctypes.POINTER(D), B, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]),
    ]
    for dll, name, res, args in sigs:
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = res, args
        _API[name] = fn
    return _API


def set_idle_priority() -> bool:
    """The probe's own process to IDLE_PRIORITY_CLASS (never another process)."""
    api = _api()
    return bool(api["SetPriorityClass"](api["GetCurrentProcess"](), IDLE_PRIORITY_CLASS))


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


def _times(api, handle):
    """(create FILETIME, CPU seconds kernel + user) or (None, None)."""
    create, exit_, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
    if not api["GetProcessTimes"](handle, ctypes.byref(create), ctypes.byref(exit_), ctypes.byref(kernel),
                                  ctypes.byref(user)):
        return None, None
    return create.value, (kernel.value + user.value) / 10_000_000


def _memory(api, handle):
    """(private bytes, working set bytes) or (None, None)."""
    pmc = _PMC_EX()
    pmc.cb = ctypes.sizeof(pmc)
    if not api["K32GetProcessMemoryInfo"](handle, ctypes.byref(pmc), pmc.cb):
        return None, None
    return pmc.PrivateUsage, pmc.WorkingSetSize


def process_counters(pid: int) -> dict | None:
    """One process, opened with PROCESS_QUERY_LIMITED_INFORMATION only -> {"create", "cpu_s", "private", "ws",
    "handles", "gdi", "user", "path"}; None when it cannot be opened (gone, or a protected process)."""
    api = _api()
    handle = api["OpenProcess"](PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        create, cpu = _times(api, handle)
        private, ws = _memory(api, handle)
        count = wintypes.DWORD()
        handles = count.value if api["GetProcessHandleCount"](handle, ctypes.byref(count)) else None
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        path = buf.value if api["QueryFullProcessImageNameW"](handle, 0, buf, ctypes.byref(size)) else None
        return {"create": create, "cpu_s": cpu, "private": private, "ws": ws, "handles": handles,
                "gdi": api["GetGuiResources"](handle, GR_GDIOBJECTS),
                "user": api["GetGuiResources"](handle, GR_USEROBJECTS), "path": path}
    finally:
        api["CloseHandle"](handle)


def self_counters() -> dict:
    """The probe's own CPU seconds and working set (GetCurrentProcess is a pseudo handle: nothing to open)."""
    api = _api()
    handle = api["GetCurrentProcess"]()
    _create, cpu = _times(api, handle)
    _private, ws = _memory(api, handle)
    return {"cpu_s": cpu, "ws": ws}


def system_counters() -> dict:
    """GetPerformanceInfo -> available MB, commit and limit MB, commit percent, paged and nonpaged pool MB,
    system handle, process and thread counts."""
    api = _api()
    info = _PERF_INFO()
    info.cb = ctypes.sizeof(info)
    if not api["K32GetPerformanceInfo"](ctypes.byref(info), info.cb):
        raise OSError(ctypes.get_last_error(), "GetPerformanceInfo failed")
    page = info.PageSize
    commit, limit = info.CommitTotal * page, info.CommitLimit * page
    return {"avail_mb": _mb(info.PhysicalAvailable * page), "total_mb": _mb(info.PhysicalTotal * page),
            "commit_mb": _mb(commit), "commit_limit_mb": _mb(limit),
            "commit_pct": round(100.0 * commit / limit, 1) if limit else None,
            "paged_pool_mb": _mb(info.KernelPaged * page), "nonpaged_pool_mb": _mb(info.KernelNonpaged * page),
            "handles": info.HandleCount, "processes": info.ProcessCount, "threads": info.ThreadCount}


def _ip_table(fn, af: int, table_class: int) -> bytes:
    """One IP helper owner-pid table as raw bytes (the size call, then the read; up to 4 tries if it grows)."""
    size = wintypes.DWORD(0)
    rc = fn(None, ctypes.byref(size), False, af, table_class, 0)
    for _ in range(4):
        if rc not in (0, ERROR_INSUFFICIENT_BUFFER):
            raise OSError(rc, f"IP helper table af={af} class={table_class} failed")
        buf = ctypes.create_string_buffer(max(int(size.value), 4) + 4096)
        size = wintypes.DWORD(len(buf))
        rc = fn(buf, ctypes.byref(size), False, af, table_class, 0)
        if rc == 0:
            return buf.raw
    raise OSError(rc, f"IP helper table af={af} class={table_class} kept growing")


def ip_tables() -> dict:
    """The TCP (v4, v6) and UDP (v4, v6) owner-pid tables -> endpoint_counts."""
    api = _api()
    tcp = (parse_tcp4(_ip_table(api["GetExtendedTcpTable"], AF_INET, TCP_TABLE_OWNER_PID_ALL))
           + parse_tcp6(_ip_table(api["GetExtendedTcpTable"], AF_INET6, TCP_TABLE_OWNER_PID_ALL)))
    udp = (parse_udp4(_ip_table(api["GetExtendedUdpTable"], AF_INET, UDP_TABLE_OWNER_PID))
           + parse_udp6(_ip_table(api["GetExtendedUdpTable"], AF_INET6, UDP_TABLE_OWNER_PID)))
    return endpoint_counts(tcp, udp)


class Pdh:
    """One PDH query with the GPU engine, GPU process memory and hard-fault counters (English names, so a local
    language does not matter). A counter this PC does not have stays None; `collect` once per sample."""

    def __init__(self, paths: dict[str, str] | None = None):
        """`paths` {key: English counter path}: default PDH_COUNTERS (the probe's set); the harness snapshot asks for one counter."""
        paths = PDH_COUNTERS if paths is None else paths
        self.query = ctypes.c_void_p()
        self.counters: dict[str, ctypes.c_void_p | None] = {k: None for k in paths}
        self.error = None
        try:
            self.dll = ctypes.WinDLL("pdh")
        except OSError as error:
            self.dll, self.error = None, f"pdh.dll: {error}"
            return
        rc = self.dll.PdhOpenQueryW(None, None, ctypes.byref(self.query))
        if rc != 0:
            self.dll, self.error = None, f"PdhOpenQuery 0x{rc & 0xFFFFFFFF:08X}"
            return
        add = self.dll.PdhAddEnglishCounterW
        add.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        for key, path in paths.items():
            handle = ctypes.c_void_p()
            if add(self.query, path, None, ctypes.byref(handle)) == 0:
                self.counters[key] = handle
        self.dll.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        self.dll.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                                          ctypes.POINTER(wintypes.DWORD),
                                                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.dll.PdhGetFormattedCounterValue.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                                         ctypes.POINTER(_PDH_FMT_COUNTERVALUE)]
        self.dll.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        self.collect()

    def collect(self) -> bool:
        return self.dll is not None and self.dll.PdhCollectQueryData(self.query) == 0

    def items(self, key: str) -> list[tuple[str, int, float]] | None:
        """[(instance name, status, value)] of a wildcard counter, or None (no counter, or the read failed)."""
        handle = self.counters.get(key)
        if self.dll is None or handle is None:
            return None
        fn = self.dll.PdhGetFormattedCounterArrayW
        fmt = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        rc = fn(handle, fmt, ctypes.byref(size), ctypes.byref(count), None) & 0xFFFFFFFF
        if rc == 0 and count.value == 0:
            return []
        if rc != PDH_MORE_DATA:
            return None
        buf = ctypes.create_string_buffer(size.value)
        rc = fn(handle, fmt, ctypes.byref(size), ctypes.byref(count), buf) & 0xFFFFFFFF
        if rc != 0:
            return None
        arr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_ITEM))
        return [(arr[i].szName, arr[i].FmtValue.CStatus, arr[i].FmtValue.u.doubleValue) for i in range(count.value)]

    def value(self, key: str) -> float | None:
        """A single counter's value, or None."""
        handle = self.counters.get(key)
        if self.dll is None or handle is None:
            return None
        val = _PDH_FMT_COUNTERVALUE()
        rc = self.dll.PdhGetFormattedCounterValue(handle, PDH_FMT_DOUBLE, None, ctypes.byref(val))
        if rc != 0 or val.CStatus not in PDH_VALID_STATUS:
            return None
        return round(val.u.doubleValue, 2)

    def close(self) -> None:
        if self.dll is not None:
            self.dll.PdhCloseQuery(self.query)
            self.dll = None


class Sampler:
    """One sample of everything the probe records: tracked processes (absolute values, cumulative CPU), system,
    endpoints, GPU per pid, hard faults per second, self. `clock` and `wall` are injectable for tests."""

    def __init__(self, *, clock=time.monotonic, wall=time.time):
        self.clock, self.wall = clock, wall
        self.pdh = Pdh()

    @property
    def gpu_state(self) -> str:
        return "ok" if self.pdh.counters.get("gpu_util") is not None else "n/a"

    def sample(self) -> dict:
        allp = list_processes()
        first = classify(allp)
        procs = {}
        for pid in first:
            counters = process_counters(pid)
            if counters is None:
                continue
            procs[pid] = {**allp[pid], **counters}
        roles = classify(procs)  # again with create times: a reused parent pid is no parent
        for pid in list(procs):
            if pid not in roles:
                del procs[pid]
                continue
            procs[pid]["role"], procs[pid]["group"] = roles[pid]
        self.pdh.collect()
        util_items, mem_items = self.pdh.items("gpu_util"), self.pdh.items("gpu_mem")
        out = {"wall": self.wall(), "mono": self.clock(), "procs": procs, "system": system_counters(),
               "endpoints": ip_tables(),
               "gpu_util": None if util_items is None else gpu_util_by_pid(util_items),
               "gpu_mem": None if mem_items is None else gpu_mem_by_pid(mem_items),
               "hard_faults_s": self.pdh.value("hard_faults")}
        out["self"] = self_counters()
        return out

    def close(self) -> None:
        self.pdh.close()


# ------------------------------------------------------------------ harness snapshot
# One sample before and one after a gate or a smoke: system memory, process count, system handles, TCP and UDP
# endpoint counts, and the process list (pid, parent, image name and path, create time). snapshot_lines reports what
# changed and which processes the run started that still live. Report only: nothing here is a FAIL, and nothing here
# stops a process (harness lines only).
SNAP_KEYS = ("avail_mb", "commit_mb", "commit_limit_mb", "nonpaged_pool_mb", "handles", "processes", "tcp",
             "tcp_time_wait", "udp")
# A change past one of these marks the first report line WARN (WARN until a noise band
# is known; the history rows give it). A negative limit is a drop (available memory), a positive one a rise.
HARNESS_WARN = {"avail_mb": -2048, "commit_mb": 2048, "nonpaged_pool_mb": 256, "handles": 20000,
                "tcp_time_wait": 2000, "udp": 200}
# An orphan (its parent gone) started during the run is reported only when its image is one a gate or smoke starts.
HARNESS_IMAGES = ("python.exe", "pythonw.exe", "node.exe", "msedge.exe", "msedgewebview2.exe", "conhost.exe",
                  "cmd.exe", "powershell.exe", "backpost.exe", "backpost-engine.exe", "rocketleague.exe",
                  "pyinstaller.exe", "npm.exe", "esbuild.exe", "git.exe")
# The owner's installed app lives in %LOCALAPPDATA%\<this> (tools/build_release.py PACK_ID); a process whose image
# lies there is never listed as left over, and neither is a Rocket League that is not a replica stand-in.
OWNER_INSTALL_NAME = "BackpostApp"


def system_snapshot(*, procs=None, system=None, endpoints=None, counters=None, wall=time.time) -> dict:
    """One harness snapshot -> {"wall", "system": {SNAP_KEYS}, "procs": {pid: {"ppid", "name", "create",
    "path"}}}. `procs`, `system`, `endpoints` and `counters` (pid -> process_counters) are seams for tests. A
    process that cannot be opened has create and path None. A counter that cannot be read is None, never an
    exception."""
    procs = list_processes() if procs is None else procs
    counters = process_counters if counters is None else counters
    try:
        sysc = system_counters() if system is None else system
    except OSError:
        sysc = {}
    try:
        ends = ip_tables() if endpoints is None else endpoints
    except OSError:
        ends = {}
    states = ends.get("tcp_states") or {}
    snap = {key: sysc.get(key) for key in ("avail_mb", "commit_mb", "commit_limit_mb", "nonpaged_pool_mb",
                                           "handles")}
    snap.update(processes=len(procs), tcp=ends.get("tcp"), tcp_time_wait=states.get("TIME_WAIT", 0) if ends else None,
                udp=ends.get("udp"))
    listed = {}
    for pid, row in procs.items():
        got = (counters(pid) if pid else None) or {}
        listed[int(pid)] = {"ppid": row.get("ppid"), "name": row.get("name") or "", "create": got.get("create"),
                            "path": got.get("path")}
    return {"wall": wall(), "system": snap, "procs": listed}


def _norm_path(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _path_under(path, folder) -> bool:
    return bool(path) and bool(folder) and _norm_path(path).startswith(_norm_path(folder).rstrip("\\/") + os.sep)


def protected(row: dict, install_dir=None, replica_root=None) -> bool:
    """The rule: True for a process the left-over report must never name: an image under the owner's install
    folder `install_dir` (the installed Backpost and its engine), and Rocket League unless its image lies under the
    replica root (a stand-in). No path read counts as the game."""
    path = row.get("path")
    if _path_under(path, install_dir):
        return True
    return str(row.get("name", "")).lower() in RL_IMAGES and not _path_under(path, replica_root)


def _chain_reaches(pid: int, root: int, procs: dict) -> bool:
    """True when the parent chain of `pid` in `procs` reaches `root` (a reused parent pid, one created after its
    child, breaks the chain)."""
    seen = set()
    while pid in procs and pid not in seen:
        seen.add(pid)
        parent = procs[pid].get("ppid")
        if parent == root:
            return True
        if parent not in procs:
            return False
        mine, theirs = procs[pid].get("create"), procs[parent].get("create")
        if mine is not None and theirs is not None and theirs > mine:
            return False
        pid = parent
    return False


def left_over(before: dict, after: dict, root_pid: int, started: int | None = None, *, install_dir=None,
              replica_root=None) -> list[dict]:
    """The processes of `after` that the run started and that still live. `root_pid` is the
    gate (or smoke) process; `started` its create FILETIME (None: every pid absent from `before` is new). A process
    is the run's when it is new and (its parent chain reaches `root_pid`, or its parent is gone and its image is in
    HARNESS_IMAGES: an orphan of a step that ended). The root itself and a `protected` process (the owner's
    installed app under `install_dir`, Rocket League outside `replica_root`) are never listed. Sorted by pid. A list
    only: the caller reports it and stops nothing."""
    old = {(pid, row.get("create")) for pid, row in before.get("procs", {}).items()}
    procs = after.get("procs", {})
    out = []
    for pid, row in procs.items():
        if pid == root_pid or (pid, row.get("create")) in old:
            continue
        if protected(row, install_dir, replica_root):
            continue
        if started is not None and row.get("create") is not None and row["create"] < started:
            continue
        ours = _chain_reaches(pid, root_pid, procs)
        orphan = (not ours and row.get("ppid") not in procs
                  and str(row.get("name", "")).lower() in HARNESS_IMAGES)
        if ours or orphan:
            out.append({"pid": pid, "name": row.get("name", ""), "ppid": row.get("ppid"),
                        "how": "child" if ours else "orphan"})
    return sorted(out, key=lambda r: r["pid"])


def over_limits(before: dict, after: dict) -> list[str]:
    """The SNAP_KEYS whose change from `before` to `after` passes its HARNESS_WARN limit (a drop
    for a negative limit, a rise for a positive one); a value not read is never over."""
    b, a = before.get("system", {}), after.get("system", {})
    out = []
    for key, limit in HARNESS_WARN.items():
        x, y = b.get(key), a.get(key)
        if x is None or y is None:
            continue
        change = y - x
        if (limit < 0 and change < limit) or (limit > 0 and change > limit):
            out.append(key)
    return out


def snapshot_lines(before: dict, after: dict, leftovers: list[dict], label: str = "harness") -> list[str]:
    """The report lines: `<label>: ok|WARN <s> s; <key> <before>-><after> (<change>), ...` (WARN with `over:
    <keys>` when a change passes HARNESS_WARN) and `<label>: left-over processes: none`, or `<label>: WARN
    left-over processes: <n>: <name> <pid> (child|orphan), ...` (up to 20). Report only: no line says FAIL."""
    parts = []
    b, a = before.get("system", {}), after.get("system", {})
    for key in SNAP_KEYS:
        x, y = b.get(key), a.get(key)
        if x is None or y is None:
            parts.append(f"{key} {x if x is not None else 'n/a'}->{y if y is not None else 'n/a'}")
        else:
            change = y - x
            parts.append(f"{key} {x}->{y} ({'+' if change >= 0 else ''}{round(change, 1)})")
    secs = round(after.get("wall", 0) - before.get("wall", 0))
    over = over_limits(before, after)
    head = f"{label}: WARN {secs} s; " if over else f"{label}: ok {secs} s; "
    lines = [head + ", ".join(parts) + (f"; over: {', '.join(over)}" if over else "")]
    if not leftovers:
        lines.append(f"{label}: left-over processes: none")
    else:
        shown = [f"{r['name']} {r['pid']} ({r['how']})" for r in leftovers[:20]]
        more = f", ... {len(leftovers) - 20} more" if len(leftovers) > 20 else ""
        lines.append(f"{label}: WARN left-over processes: {len(leftovers)}: " + ", ".join(shown) + more)
    return lines


def history_row(before: dict, after: dict, leftovers: list[dict], **about) -> dict:
    """One history row of a run (the caller appends it as one JSON line): `about` (label,
    time), the run's seconds, the system values before and after, the keys over HARNESS_WARN and the left-over
    processes (pid, name, how). The rows give the noise band that the WARN limits wait for."""
    return {**about, "secs": round(after.get("wall", 0) - before.get("wall", 0), 1),
            "before": before.get("system", {}), "after": after.get("system", {}),
            "over": over_limits(before, after),
            "left": [{"pid": r["pid"], "name": r.get("name", ""), "how": r.get("how")} for r in leftovers]}


# ------------------------------------------------------------------ process objects and the memory lines
# An older AMD iGPU display driver (amdkmdag.sys) kept one kernel process object reference for each exited process
# until the next restart, so the count of processes a run started became its memory cost. The driver version named
# by AMD_DRIVER_MIN fixed the leak. amd_driver_line() warns when an older AMD driver is present (Windows Update
# can put an older one back). The gate reads these values at its start, after each step and at its end. Every read
# here runs in this process (GetPerformanceInfo, Toolhelp, PDH, the registry): it starts no process.
PROC_OBJECTS_PATH = r"\Objects\Processes"
MEMLOG_COLUMNS = ("time", "label", "free_mb", "committed_gb", "proc_objects", "live_procs", "pool_np_mb")
MEM_KEYS = MEMLOG_COLUMNS[2:]


class ProcObjects:
    """One PDH query on `\\Objects\\Processes` (English name), kept open for the reads of one run (the PDH query
    runs in this process). read() -> the count, or None when PDH or the counter cannot be read."""

    def __init__(self, pdh=None):
        self.pdh = pdh if pdh is not None else Pdh({"proc_objects": PROC_OBJECTS_PATH})

    def read(self) -> int | None:
        if not self.pdh.collect():
            return None
        value = self.pdh.value("proc_objects")
        return None if value is None else int(round(value))

    def close(self) -> None:
        self.pdh.close()


def mem_sample(objects=None, *, system=None, live=None) -> dict:
    """{free_mb, committed_gb, proc_objects, live_procs, pool_np_mb} of this moment, read in this process:
    free_mb = available physical memory (GetPerformanceInfo), committed_gb = commit charge, proc_objects =
    `\\Objects\\Processes` (`objects`: a ProcObjects kept open, else one opened for this read), live_procs = the
    Toolhelp process list (what Get-Process counts), pool_np_mb = the nonpaged pool. A value that cannot be read
    is None, never an exception. `system` (system_counters) and `live` (a count) are seams for tests."""
    try:
        sysc = system_counters() if system is None else system
    except OSError:
        sysc = {}
    count = None
    try:
        if objects is not None:
            count = objects.read()
        else:
            once = ProcObjects()
            try:
                count = once.read()
            finally:
                once.close()
    except (OSError, ValueError, AttributeError):
        count = None
    if live is None:
        try:
            live = len(list_processes())
        except OSError:
            live = None

    def rnd(value, digits=None):
        return None if value is None else (round(value, digits) if digits else int(round(value)))
    commit = sysc.get("commit_mb")
    return {"free_mb": rnd(sysc.get("avail_mb")), "committed_gb": None if commit is None else round(commit / 1024, 1),
            "proc_objects": count, "live_procs": live, "pool_np_mb": rnd(sysc.get("nonpaged_pool_mb"))}


def _shown(value) -> str:
    return "n/a" if value is None else str(value)


def mem_text(sample: dict, first: dict | None = None) -> str:
    """`free_mb 12000, committed_gb 18.5, proc_objects 1500 (+300), live_procs 250, pool_np_mb 800`: the values
    of one sample; `(+N)` = process objects since `first` (the run's start). A value not read is `n/a`."""
    parts = []
    for key in MEM_KEYS:
        part = f"{key} {_shown(sample.get(key))}"
        if key == "proc_objects" and first is not None and None not in (sample.get(key), first.get(key)):
            part += f" ({sample[key] - first[key]:+d})"
        parts.append(part)
    return ", ".join(parts)


def mem_cost(first: dict, last: dict) -> str:
    """The process cost of a run for its end line: `process objects +4000 (1200 -> 5200), live processes 240 -> 245,
    free 12000 -> 10500 MB`; `process objects n/a` when the counter was not read at both ends."""
    a, b = first.get("proc_objects"), last.get("proc_objects")
    head = (f"process objects {b - a:+d} ({a} -> {b})" if None not in (a, b)
            else f"process objects n/a ({PROC_OBJECTS_PATH} not read)")
    return (f"{head}, live processes {_shown(first.get('live_procs'))} -> {_shown(last.get('live_procs'))}, "
            f"free {_shown(first.get('free_mb'))} -> {_shown(last.get('free_mb'))} MB")


def memlog_row(sample: dict, label: str, at: str) -> str:
    """One memlog.csv row (MEMLOG_COLUMNS), ASCII only: the label loses commas, quotes and line breaks (the file
    has no quoting); a value not read is an empty field."""
    clean = " ".join(re.sub(r"[,\"\r\n]", " ", str(label)).encode("ascii", "replace").decode("ascii").split())
    values = ["" if sample.get(key) is None else str(sample[key]) for key in MEM_KEYS]
    return ",".join([str(at), clean[:160], *values])


def memlog_append(path, row: str) -> None:
    """Append one row to the memlog CSV. Append only: the file is never rewritten, cut or reordered. A missing or
    empty file gets the MEMLOG_COLUMNS line first. The row ends with the line end of the file's first line (CR LF in
    an existing file written by PowerShell; CR LF in a new file); a last line without its end gets one first.
    Raises OSError (the caller reports it)."""
    path = Path(path)
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
            last = b""
            if head:
                fh.seek(-1, 2)
                last = fh.read(1)
    except FileNotFoundError:
        head, last = b"", b""
    cut = head.find(b"\n")
    eol = b"\n" if cut > 0 and head[cut - 1:cut] != b"\r" else b"\r\n"
    out = b""
    if not head:
        out += ",".join(MEMLOG_COLUMNS).encode("ascii") + eol
    elif last != b"\n":
        out += eol
    out += row.encode("ascii", "replace") + eol
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as fh:
        fh.write(out)


# ------------------------------------------------------------------ the AMD display driver guard
# The old AMD iGPU driver kept every exited process until a restart (the block above); 32.0.21045.29003 fixed it.
# The display adapter class keys hold each adapter's driver: read with winreg in this process (no process start,
# nothing written). The gate prints amd_driver_line() once, at its start; never a FAIL.
AMD_DRIVER_MIN = "32.0.21045.29003"
DISPLAY_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
DRIVER_VALUES = ("ProviderName", "DriverVersion", "MatchingDeviceId")
AMD_PCI_VENDOR = "ven_1002"  # in MatchingDeviceId, e.g. PCI\VEN_1002&DEV_1A01&...
AMD_PROVIDER = re.compile(r"\bamd\b|advanced micro devices", re.IGNORECASE)


def display_adapters() -> list[dict]:
    """The display adapters of HKLM\\<DISPLAY_CLASS_KEY>\\NNNN: one {ProviderName, DriverVersion, MatchingDeviceId}
    dict per numbered subkey (a value that is not there or not text is None; a subkey that cannot be opened is left
    out). Read only, in this process. Raises OSError (or ImportError off Windows) when the class key cannot be read."""
    import winreg
    adapters = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DISPLAY_CLASS_KEY) as cls:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(cls, index)
            except OSError:  # no more subkeys
                break
            index += 1
            if not name.isdigit():  # Configuration, Properties: no adapter
                continue
            try:
                with winreg.OpenKey(cls, name) as key:
                    values = {}
                    for value in DRIVER_VALUES:
                        try:
                            got = winreg.QueryValueEx(key, value)[0]
                        except OSError:
                            got = None
                        values[value] = got if isinstance(got, str) else None
            except OSError:
                continue
            adapters.append(values)
    return adapters


def _driver_version(text) -> tuple | None:
    """(32, 0, 21045, 29003) for `32.0.21045.29003`, or None for a text that is no dotted version."""
    parts = text.strip().split(".") if isinstance(text, str) else []
    return tuple(int(p) for p in parts) if parts and all(p.isdigit() for p in parts) else None


def _amd(adapter) -> bool:
    return isinstance(adapter, dict) and (AMD_PCI_VENDOR in str(adapter.get("MatchingDeviceId") or "").lower()
                                          or bool(AMD_PROVIDER.search(str(adapter.get("ProviderName") or ""))))


def amd_driver_line(read=None) -> str | None:
    """`WARN amdkmdag <version> is older than AMD_DRIVER_MIN: ...` when an AMD display adapter runs
    an older driver (the oldest AMD adapter counts), `ok amdkmdag <version> (...)` when not; None when no AMD adapter
    is there or its version cannot be read. `read` (default display_adapters) is the seam for tests. Never raises."""
    try:
        adapters = (display_adapters if read is None else read)()
        found = [(_driver_version(a.get("DriverVersion")), a.get("DriverVersion")) for a in adapters if _amd(a)]
        found = [(version, text.strip()) for version, text in found if version is not None]
        if not found:
            return None
        version, text = min(found)
        if version < _driver_version(AMD_DRIVER_MIN):
            return (f"WARN amdkmdag {text} is older than {AMD_DRIVER_MIN}: exited processes stay in memory until a "
                    "restart")
        return f"ok amdkmdag {text} (not older than {AMD_DRIVER_MIN})"
    except Exception:  # noqa: BLE001 -- a guard line must never stop the gate: no line instead
        return None
