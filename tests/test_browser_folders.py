"""The WebView2 folders of Backpost's processes (backpost/webview_data.py): one per process in the state folder, and a
start of the app removes those whose process is gone. The process list is a stand-in (Windows' answers for each id);
one test asks the real Windows about a process of its own."""
import _winapi
import contextlib
import ctypes
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from backpost import opener, playback, webview_data

_REAL_OPEN = opener._open_process  # read at import: conftest.py replaces it in each test
# Odd ids: Windows gives multiples of 4, so none of them is this process
ENDED, RUNS, REFUSED, UNKNOWN, NO_PROCESS = 1001, 1003, 1005, 1007, 1009


class _Kernel32:
    """The calls of the process check: OpenProcess, a wait of no length, CloseHandle. A handle is the id itself."""
    WAITS = {ENDED: 0x0, RUNS: 0x102, UNKNOWN: 0xFFFFFFFF}  # signalled; a timeout; the wait itself failed

    def __init__(self):
        self.open = []

    def OpenProcess(self, _rights, _inherit, pid):
        if pid not in self.WAITS:
            ctypes.set_last_error(5 if pid == REFUSED else 87)  # access denied; no process has this id
            return None
        self.open.append(pid)
        return pid

    def WaitForSingleObject(self, handle, _ms):
        return self.WAITS[handle]

    def CloseHandle(self, handle):
        self.open.remove(handle)
        return True


@pytest.fixture
def windows(monkeypatch):
    fake = _Kernel32()
    monkeypatch.setattr(opener, "_open_process", _REAL_OPEN)
    monkeypatch.setattr(opener, "_k32", fake)
    yield fake
    assert fake.open == [], "each handle is closed"


def _profile(base: Path, name: str) -> Path:
    """A browser folder as WebView2 leaves it."""
    path = base / webview_data.FOLDER / name
    (path / "EBWebView" / "Default").mkdir(parents=True)
    (path / "EBWebView" / "Local State").write_text("{}", encoding="utf-8")
    return path


@contextlib.contextmanager
def _junction(target: Path, link: Path):
    """`link` leads to `target`; at the end only the link goes."""
    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    try:
        yield
    finally:
        os.rmdir(link)


def test_each_process_has_its_own_folder_in_the_state_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv(playback.ENV, raising=False)
    own = tmp_path / "Backpost" / "webview"
    assert webview_data.folder(playback.instance_dir(), "app") == own / f"app-{os.getpid()}"
    assert webview_data.folder(playback.instance_dir(), "overlay") == own / f"overlay-{os.getpid()}"
    monkeypatch.setenv(playback.ENV, "1")  # a playback's folders stay apart from the user's app
    assert webview_data.folder(playback.instance_dir(), "app") == \
        tmp_path / "Backpost" / "playback" / "webview" / f"app-{os.getpid()}"


def test_a_start_removes_the_folders_of_ended_processes_only(tmp_path, windows):
    ended = [_profile(tmp_path, name) for name in (f"app-{ENDED}", f"overlay-{ENDED}", f"app-{NO_PROCESS}")]
    kept = [_profile(tmp_path, name) for name in (
        f"app-{os.getpid()}",  # this process's own
        f"app-{RUNS}", f"overlay-{RUNS}",
        f"app-{REFUSED}", f"app-{UNKNOWN}",  # Windows does not say that they ended
        f"other-{ENDED}", f"app-{ENDED}-old", "app-", "app-0", "tmpabc123")]  # no name of ours
    note = tmp_path / webview_data.FOLDER / f"app-{ENDED}.txt"
    note.write_text("a file", encoding="utf-8")
    assert webview_data.sweep(tmp_path) == (3, 0)
    assert not [p for p in ended if p.exists()]
    assert all((p / "EBWebView" / "Local State").is_file() for p in kept) and note.is_file()


def test_a_folder_that_a_browser_still_holds_waits_for_the_next_start(tmp_path, windows):
    path = _profile(tmp_path, f"overlay-{ENDED}")
    with open(path / "EBWebView" / "Local State", "rb"):
        assert webview_data.sweep(tmp_path) == (0, 1) and path.is_dir()
    assert webview_data.sweep(tmp_path) == (1, 0) and not path.exists()


def test_a_link_with_a_folders_name_is_never_followed(tmp_path, windows):
    target = _profile(tmp_path / "elsewhere", "app-1")
    link = tmp_path / webview_data.FOLDER / f"app-{ENDED}"
    with _junction(target, link):
        assert webview_data.sweep(tmp_path) == (0, 0)
        assert (target / "EBWebView" / "Local State").is_file() and link.is_junction()


def test_nothing_goes_when_the_folder_of_all_of_them_is_a_link(tmp_path, windows):
    """Behind it lies another place, and a folder there can have a name of ours."""
    outside = _profile(tmp_path / "elsewhere", f"app-{ENDED}")
    link = tmp_path / webview_data.FOLDER
    with _junction(outside.parent, link):
        assert webview_data.sweep(tmp_path) == (0, 0)
        assert (outside / "EBWebView" / "Local State").is_file() and link.is_junction()


def test_a_real_process_keeps_its_folder_until_it_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(opener, "_open_process", _REAL_OPEN)
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        path = _profile(tmp_path, f"app-{child.pid}")
        assert webview_data.sweep(tmp_path) == (0, 0) and path.is_dir()
        child.communicate(b"\n", timeout=30)  # `child` still holds a handle, so Windows gives the id to nobody else
        assert webview_data.sweep(tmp_path) == (1, 0) and not path.exists()
    finally:
        child.kill()
        child.wait(30)


def test_the_start_logs_one_line_only_when_it_found_something(tmp_path, windows):
    lines = []

    def start():
        webview_data.launch_sweep(tmp_path, lines.append)
        for thread in [t for t in threading.enumerate() if t.name == "backpost-webview-sweep"]:
            thread.join(10)
    start()
    assert lines == []
    _profile(tmp_path, f"app-{ENDED}")
    start()
    assert lines == ["app: browser folders of ended processes: 1 removed, 0 still in use"]
