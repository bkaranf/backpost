"""In-process Windows COM helpers (IShellLinkW shortcut) and non-suspended child launch."""
from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_engine, overlay, wincom


def test_create_shortcut_writes_real_lnk_in_process(tmp_path):
    """wincom.create_shortcut creates a valid .lnk file via IShellLinkW + IPersistFile with no PowerShell process."""
    target = tmp_path / "BackpostApp" / "Backpost.exe"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"MZ")
    lnk = tmp_path / "Startup" / "Backpost.lnk"

    wincom.create_shortcut(
        lnk,
        target,
        arguments="--tray",
        working_dir=target.parent,
        description="Backpost",
        icon_path=target,
        icon_index=0,
    )

    assert lnk.is_file()
    raw = lnk.read_bytes()
    assert raw[:4] == b"\x4c\x00\x00\x00" and len(raw) > 100
    assert "--tray".encode("utf-16-le") in raw
    assert "Backpost".encode("utf-16-le") in raw


def test_supervisor_launch_uses_no_create_suspended_and_assigns_job(tmp_path, monkeypatch):
    """Supervisor._launch starts the engine with CREATE_NO_WINDOW only (no CREATE_SUSPENDED) and assigns a job."""
    seen = []

    class _FakeProc:
        pid = 4321
        _handle = 1234

        def __init__(self, cmd, **kw):
            seen.append(("spawn", kw.get("creationflags", 0)))
            self.stdout = io.BytesIO(b"")
            self.stdin = io.BytesIO()
            self.killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True
            seen.append(("kill", self.pid))

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(app_engine, "_new_job", lambda proc, errors=None: seen.append(("job", proc.pid)) or 77)
    sup = app_engine.Supervisor(
        [sys.executable, "-m", "backpost"],
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        popen=_FakeProc,
    )
    engine, err, terminal = sup._launch()
    assert engine is not None and err == "" and terminal is False
    assert engine.job == 77
    assert seen == [("spawn", app_engine.CREATE_NO_WINDOW), ("job", 4321)], seen
    if engine.reader is not None:
        engine.reader.join(5)


def test_supervisor_launch_kills_proc_when_job_assignment_fails(tmp_path, monkeypatch):
    """If _new_job returns None, Supervisor._launch kills the child and returns a retryable error."""
    killed = []

    class _FakeProc:
        pid = 4322
        _handle = 1235

        def __init__(self, cmd, **kw):
            self.stdout = io.BytesIO(b"")
            self.stdin = io.BytesIO()

        def poll(self):
            return None

        def kill(self):
            killed.append(self.pid)

        def wait(self, timeout=None):
            return 0

    def fail_job(proc, errors=None):
        if errors is not None:
            errors.append(OSError("job refused"))
        return None

    monkeypatch.setattr(app_engine, "_new_job", fail_job)
    sup = app_engine.Supervisor(
        [sys.executable, "-m", "backpost"],
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
        popen=_FakeProc,
    )
    engine, err, terminal = sup._launch()
    assert engine is None and err == "app: engine start failed: no job object" and terminal is False
    assert killed == [4322] and sup._job_warn is not None


def test_engine_and_debrief_children_die_when_parent_is_killed(tmp_path):
    """Real Windows proof: launching without CREATE_SUSPENDED and assigning via winjob still kills both children when parent dies."""
    import ctypes
    import json
    import time

    parent_script = tmp_path / "parent_job_check.py"
    parent_script.write_text(
        "import json, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from backpost import app_engine, overlay\n"
        "child_code = 'import time; time.sleep(60)'\n"
        "eng = subprocess.Popen([sys.executable, '-c', child_code], creationflags=app_engine.CREATE_NO_WINDOW)\n"
        "eng_job = app_engine._new_job(eng)\n"
        "assert eng_job\n"
        "deb = subprocess.Popen([sys.executable, '-c', child_code], creationflags=app_engine.CREATE_NO_WINDOW)\n"
        "deb_job = overlay._job_for(deb)\n"
        "assert deb_job\n"
        "print(json.dumps({'eng': eng.pid, 'deb': deb.pid}), flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    SYNCHRONIZE = 0x00100000
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    def _alive(pid: int) -> bool:
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)

    import os
    repo_root = str(Path(__file__).resolve().parents[1])
    parent = subprocess.Popen(
        [sys.executable, str(parent_script)],
        cwd=repo_root,
        env={**os.environ, "PYTHONPATH": repo_root},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=app_engine.CREATE_NO_WINDOW,
    )
    pids = None
    try:
        line = parent.stdout.readline()
        assert line, f"parent failed to report child pids: {parent.stderr.read()}"
        pids = json.loads(line)
        assert _alive(pids["eng"]) and _alive(pids["deb"]), pids
        parent.kill()
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (_alive(pids["eng"]) or _alive(pids["deb"])):
            time.sleep(0.05)
        assert not _alive(pids["eng"]), f"engine child {pids['eng']} survived parent kill"
        assert not _alive(pids["deb"]), f"debrief child {pids['deb']} survived parent kill"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)


def test_suite_guard_blocks_real_task_scheduler_calls(monkeypatch, task_scheduler_guard):
    """The load-time guard in tests/conftest.py blocks real wincom COM and real schtasks.exe, records hits,
    survives monkeypatch.undo(), and covers default-arg imports like tools/band_pull_runner.py."""
    import importlib
    import importlib.util
    import conftest as suite_conftest

    def _bypass_sentinel(*a, **k):
        raise RuntimeError("conftest guard was bypassed")

    monkeypatch.setattr(wincom, "_with_root_folder", _bypass_sentinel)
    monkeypatch.setattr(suite_conftest, "_REAL_SUBPROCESS_RUN", _bypass_sentinel)

    with pytest.raises(AssertionError, match="real Task Scheduler COM"):
        wincom.get_task_xml("BackpostBackup")
    with pytest.raises(AssertionError, match="real Task Scheduler COM"):
        wincom.register_task_xml("BackpostBackup", "<Task/>")
    with pytest.raises(AssertionError, match="real Task Scheduler COM"):
        wincom.delete_task("BackpostBackup")
    with pytest.raises(AssertionError, match="real schtasks"):
        subprocess.run(["schtasks", "/Query", "/TN", "BackpostBackup"], capture_output=True)
    assert len(task_scheduler_guard.hits) == 4

    # Guard must still hold after a test's monkeypatch is undone
    local_mp = pytest.MonkeyPatch()
    local_mp.setattr(wincom, "get_task_xml", lambda name: None)
    assert wincom.get_task_xml("BackpostBackup") is None
    local_mp.undo()
    with pytest.raises(AssertionError, match="real Task Scheduler COM"):
        wincom.get_task_xml("BackpostBackup")

    # tools/band_pull_runner.py binds run_cmd=subprocess.run at import time; guard must catch it too
    if importlib.util.find_spec("tools.band_pull_runner") is not None:
        bpr = importlib.import_module("tools.band_pull_runner")
        with pytest.raises(AssertionError, match="real schtasks"):
            bpr.query_task_state()

    # Guard check fails when hits are present (even if a caller swallowed the exception)
    with pytest.raises(pytest.fail.Exception, match="real Task Scheduler call is blocked"):
        task_scheduler_guard.check()
    assert task_scheduler_guard.hits == []
