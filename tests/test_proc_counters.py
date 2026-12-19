"""tools/proc_counters.py: the hard limits of the module that lists the Windows processes."""
import ast
from pathlib import Path

import pytest

# The design's hard limits (docs/replica-design.md, design C), kept for the process list that tools/report_host_probe.py
# reads while Rocket League may run: no memory read or write, no window, input, focus or sound, no socket, no Stats API
# port, no process started or stopped. The module only lists processes, so it also opens no process and changes no
# priority. Each limit is a name, import or string the scan finds in the module's code.
PROC_COUNTERS = Path(__file__).resolve().parents[1] / "tools" / "proc_counters.py"
FORBIDDEN_NAMES = {
    # another process's memory, threads, handles, priority or life
    "OpenProcess", "SetPriorityClass", "PROCESS_VM_READ", "PROCESS_VM_WRITE", "PROCESS_VM_OPERATION",
    "PROCESS_ALL_ACCESS", "PROCESS_QUERY_INFORMATION", "PROCESS_TERMINATE", "PROCESS_CREATE_THREAD",
    "PROCESS_DUP_HANDLE", "PROCESS_SET_INFORMATION", "PROCESS_SUSPEND_RESUME", "ReadProcessMemory",
    "WriteProcessMemory", "CreateRemoteThread", "CreateRemoteThreadEx", "VirtualAllocEx", "NtSuspendProcess",
    "DebugActiveProcess", "TerminateProcess", "DuplicateHandle", "LoadLibraryA", "LoadLibraryW", "LoadLibraryExW",
    "SetWindowsHookEx", "SetWindowsHookExW", "SetWindowsHookExA", "CreateProcessW", "ShellExecuteW",
    "ShellExecuteExW",
    # windows, input, focus, sound
    "SendInput", "keybd_event", "mouse_event", "SetForegroundWindow", "BringWindowToTop", "SetFocus",
    "SetActiveWindow", "AllowSetForegroundWindow", "ShowWindow", "CreateWindowExW", "MessageBoxW", "MessageBeep",
    "PlaySoundW", "Beep", "FlashWindowEx",
    # rights, tracing
    "OpenProcessToken", "AdjustTokenPrivileges", "StartTraceW", "OpenTraceW", "EnableTraceEx2",
    # python escape hatches
    "startfile", "kill", "killpg", "terminate", "Popen", "popen", "spawnv", "execv", "rmtree", "unlink", "rmdir",
}
FORBIDDEN_IMPORTS = {"socket", "ssl", "http", "urllib", "requests", "subprocess", "sqlite3", "winsound",
                     "asyncio", "multiprocessing", "threading", "webbrowser", "ftplib", "smtplib", "tkinter",
                     "shutil", "replica"}
FORBIDDEN_TEXT = ("runas", "49124", "backpost.db", "taskkill", "stop-process")
STATS_API_PORT = 49124  # the game's Stats API port: the module never connects to it


def _docstrings(tree):
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                out.add(id(first.value))
    return out


def scan(source: str) -> list[str]:
    """Hits of the forbidden names, imports and strings in code (docstrings and comments are prose, not calls)."""
    tree = ast.parse(source)
    docs = _docstrings(tree)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            hits.append(f"name {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            hits.append(f"attribute {node.attr}")
        elif isinstance(node, ast.Import):
            hits += [f"import {a.name}" for a in node.names if a.name.split(".")[0] in FORBIDDEN_IMPORTS]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in FORBIDDEN_IMPORTS:
            hits.append(f"import {node.module}")
        elif isinstance(node, ast.Constant) and type(node.value) is int and node.value == STATS_API_PORT:
            hits.append(f"number {STATS_API_PORT}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            text = node.value
            hits += [f"string {bad}" for bad in FORBIDDEN_NAMES if bad in text and len(bad) > 4]
            hits += [f"string {bad}" for bad in FORBIDDEN_TEXT if bad in text.lower()]
    return hits


def test_forbidden_api_scan():
    assert scan(PROC_COUNTERS.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("bad", [
    "k32.ReadProcessMemory(h, a, b, n, None)",
    "fn = getattr(k32, 'WriteProcessMemory')",
    "import socket",
    "from subprocess import run",
    "import sqlite3",
    "api['OpenProcess'](0x1000, False, pid)",
    "api['SetPriorityClass'](api['GetCurrentProcess'](), 0x40)",
    "u32.SetForegroundWindow(hwnd)",
    "port = 49124",
    "x = 'runas'",
    "cmd = 'taskkill /im x.exe'",
])
def test_the_scan_finds_a_planted_call(bad):
    assert scan(bad + "\n") != []


def test_the_scan_ignores_docstrings():
    assert scan('"""No ReadProcessMemory, no socket, port 49124."""\nx = 1\n') == []
