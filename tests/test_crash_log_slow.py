"""Packaging/entry.py `_crash_log` leaves a native crash's trace in <LOCALAPPDATA>\\Backpost\\logs (slow tier: a
child Python that crashes on purpose). LOCALAPPDATA, USERPROFILE and HOME point at tmp folders."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backpost import brand

pytestmark = pytest.mark.slow

REPO = Path(__file__).resolve().parents[1]
CHILD = """
import importlib.util, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("entry_under_test", sys.argv[2])
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)
entry._crash_log()
assert entry._crash_file is not None
if sys.argv[3] == "crash":
    import faulthandler
    faulthandler._sigsegv()
if sys.argv[3] == "handled":  # ctypes runs the call inside SEH and turns the exception into OSError (handled)
    import ctypes
    for code in (0x800706BA, 0xC0000005):  # an RPC error COM catches; an access violation a library catches
        try:
            ctypes.windll.kernel32.RaiseException(code, 0, 0, None)
        except OSError:
            pass
"""


def _run(tmp_path, mode):
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path / "local"), USERPROFILE=str(tmp_path / "home"),
               HOME=str(tmp_path / "home"), BACKPOST_NO_LAUNCH="1")
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    return subprocess.run([sys.executable, str(script), str(REPO), str(REPO / "packaging" / "entry.py"), mode],
                          env=env, capture_output=True, timeout=60)


def _run_files(logs: Path) -> list[Path]:
    return sorted(logs.glob(f"crash-{Path(sys.executable).stem}-*.run.txt"))


def test_a_native_crash_leaves_a_fatal_error_trace_in_the_crash_file(tmp_path):
    proc = _run(tmp_path, "crash")
    assert proc.returncode != 0, proc
    logs = tmp_path / "local" / brand.STATE_FOLDER / "logs"
    crash = logs / f"crash-{Path(sys.executable).stem}.txt"
    runs = _run_files(logs)
    assert len(runs) == 1 and "Fatal Python error" in runs[0].read_text(encoding="utf-8", errors="replace"), runs
    assert _run(tmp_path, "clean").returncode == 0  # The next start moves the trace into the crash file
    text = crash.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    # the file name alone: the zip holds this file, and a Portable copy stands in a folder that the player named
    assert f" start exe {Path(sys.executable).name} version " in lines[0] and " pid " in lines[0], lines[0]
    assert "Fatal Python error" in text and "Current thread" in text, text
    assert f"(from {runs[0].name})" in text and not runs[0].exists()


def test_a_handled_windows_exception_leaves_no_fatal_trace(tmp_path):
    """Faulthandler writes "Windows fatal exception" for an exception the caller handles; a process that then
    ends normally keeps none of that in the crash file (one line gives the size dropped)."""
    proc = _run(tmp_path, "handled")
    assert proc.returncode == 0, proc.stderr
    logs = tmp_path / "local" / brand.STATE_FOLDER / "logs"
    crash = logs / f"crash-{Path(sys.executable).stem}.txt"
    text = crash.read_text(encoding="utf-8", errors="replace")
    assert "Windows fatal exception" not in text, text
    assert [ln for ln in text.splitlines() if "ended normally;" in ln and "handled exceptions dropped" in ln], text
    assert all(run.stat().st_size == 0 for run in _run_files(logs)), _run_files(logs)
    assert _run(tmp_path, "clean").returncode == 0
    assert "Windows fatal exception" not in crash.read_text(encoding="utf-8", errors="replace")
    assert len(_run_files(logs)) == 1  # the empty file of the gone process is removed; the new run's file stays


def test_a_crash_file_over_1_mb_rolls_to_old_and_a_clean_run_appends_one_header(tmp_path):
    logs = tmp_path / "local" / brand.STATE_FOLDER / "logs"
    logs.mkdir(parents=True)
    stem = Path(sys.executable).stem
    crash, old = logs / f"crash-{stem}.txt", logs / f"crash-{stem}.old.txt"
    crash.write_bytes(b"x" * (1024 * 1024 + 1))
    old.write_text("an older roll\n", encoding="utf-8")
    proc = _run(tmp_path, "clean")
    assert proc.returncode == 0, proc.stderr
    assert old.stat().st_size == 1024 * 1024 + 1  # the big file replaced the older .old.txt
    lines = crash.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and " start exe " in lines[0], lines
    assert _run(tmp_path, "clean").returncode == 0
    assert len(crash.read_text(encoding="utf-8").splitlines()) == 2  # appended, not cut
