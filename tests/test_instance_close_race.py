"""A second start in the moment the old Backpost closes acquires the lock and starts.

Every holder runs in a real child process on a uuid pipe and an isolated folder under tmp_path, never the live
backpost-app pipe."""
from __future__ import annotations

import contextlib
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, lock
from tests import test_quit_always_ends as quit_helpers

REPO = Path(__file__).resolve().parent.parent
LIMIT = 10.0


@contextlib.contextmanager
def _child(script: str, *args: str):
    """Run a controlled holder script in a child process and guarantee cleanup of any venv launcher child pid."""
    p = subprocess.Popen(
        [sys.executable, "-c", script, *args],
        cwd=REPO,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines: queue.Queue[str] = queue.Queue()
    pid_box: list[int] = []

    def reader() -> None:
        assert p.stdout is not None
        for raw in p.stdout:
            lines.put(raw.strip())

    threading.Thread(target=reader, daemon=True).start()
    try:
        ready = lines.get(timeout=LIMIT)
        parts = ready.split()
        assert parts[0] == "ready", (ready, p.stderr.read() if p.poll() is not None else "")
        pid_box.append(int(parts[1]))
        yield p, pid_box[0], lines
    finally:
        if p.stdin is not None and not p.stdin.closed:
            try:
                p.stdin.close()
            except OSError:
                pass
        if p.poll() is None:
            p.kill()
        p.wait(LIMIT)
        if p.stdout is not None:
            p.stdout.close()
        if p.stderr is not None:
            p.stderr.close()
        if pid_box and pid_box[0] != p.pid and not quit_helpers._gone(pid_box[0], 1.0):
            quit_helpers._end(pid_box[0])
        assert not pid_box or quit_helpers._gone(pid_box[0], LIMIT), f"holder pid {pid_box[0]} outlived its test"


@contextlib.contextmanager
def _acquired_instance(monkeypatch):
    """Keep the acquired listener and lock alive through the block so tests can send a follow-up 'show'."""
    monkeypatch.setattr(app, "_instance", {})
    try:
        yield
    finally:
        mine = dict(app._instance)
        if mine.get("listener") is not None:
            mine["listener"].close()
        if mine.get("lock") is not None:
            lock.release(mine["lock"])


def _send_show(folder: Path, pipe: str) -> None:
    from multiprocessing.connection import Client
    key = (folder / "app.key").read_bytes()
    assert len(key) == 32
    with Client(pipe, family="AF_PIPE", authkey=key) as conn:
        conn.send("show")


def _zero_sleep_clock(monkeypatch) -> list[float]:
    """Advance app.time.monotonic by each sleep duration immediately so 1 s waits finish in milliseconds."""
    real_time = app.time
    fake_now = [100.0]

    def nap(seconds: float) -> None:
        fake_now[0] += seconds

    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: fake_now[0], sleep=nap, time=real_time.time))
    return fake_now


# Real acquire_or_signal holder that exits via os._exit(0) on the Nth quitting.is_set() check (after conn.recv())
_DIE_ON_CHECK_HOLDER = """
import os, sys, threading
from pathlib import Path
from backpost import app

folder, pipe, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
r = app.acquire_or_signal(folder, lambda: print("on_show", flush=True), pipe=pipe)
assert r == "acquired", r
if mode == "after_quitting":
    app.instance_quitting()

ev = app._instance["quitting"]
real_is_set = ev.is_set
calls = [0]

def hook():
    calls[0] += 1
    if mode == "first_show" and calls[0] == 1:
        print("died_first_show", flush=True)
        os._exit(0)
    if mode == "after_quitting" and calls[0] == 1:
        print("answered_quitting", flush=True)
        return True
    if mode == "after_quitting" and calls[0] == 2:
        print("died_after_quitting", flush=True)
        os._exit(0)
    return real_is_set()

ev.is_set = hook
print("ready", os.getpid(), flush=True)
threading.Event().wait()
"""


def test_second_start_acquires_when_holder_dies_after_first_show(tmp_path, monkeypatch):
    folder = tmp_path / "Backpost"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    with _child(_DIE_ON_CHECK_HOLDER, str(folder), pipe, "first_show") as (p, _pid, lines):
        old_key = (folder / "app.key").read_bytes()
        shown = threading.Event()
        with _acquired_instance(monkeypatch):
            result = app.acquire_or_signal(folder, shown.set, pipe=pipe)
            assert result == "acquired", result
            assert lines.get(timeout=LIMIT) == "died_first_show"
            assert p.wait(LIMIT) == 0
            # take() replaced app.key and started serving the pipe
            new_key = (folder / "app.key").read_bytes()
            assert len(new_key) == 32 and new_key != old_key
            _send_show(folder, pipe)
            assert shown.wait(LIMIT), "the acquired second start did not serve show"


@pytest.mark.parametrize("with_take_over", [False, True])
def test_second_start_acquires_when_holder_dies_after_one_quitting(tmp_path, monkeypatch, with_take_over):
    folder = tmp_path / "Backpost"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    with _child(_DIE_ON_CHECK_HOLDER, str(folder), pipe, "after_quitting") as (p, _pid, lines):
        shown = threading.Event()
        ends: list[bool] = []
        take_over = None
        if with_take_over:
            take_over = app.StaleHolder(after=5.0, limit=10.0, end_wait=LIMIT, engine_alive=lambda _p: False)
            real_end = take_over.end
            take_over.end = lambda: ends.append(True) or real_end()
        with _acquired_instance(monkeypatch):
            result = app.acquire_or_signal(folder, shown.set, pipe=pipe, take_over=take_over)
            assert result == "acquired", result
            assert lines.get(timeout=LIMIT) == "answered_quitting"
            assert lines.get(timeout=LIMIT) == "died_after_quitting"
            assert p.wait(LIMIT) == 0
            assert ends == [], ends
            _send_show(folder, pipe)
            assert shown.wait(LIMIT), "the acquired second start did not serve show"


# Raw pipe holder: counts every message, closes without answering or sends a scripted reply, and controls app.lock
_SCRIPTED_HOLDER = """
import json, os, secrets, sys, threading, time
from multiprocessing.connection import Listener, answer_challenge, deliver_challenge
from pathlib import Path
from backpost import lock

folder, pipe, cfg_raw = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
cfg = json.loads(cfg_raw)
handle = lock.acquire(str(folder / "app.lock"))
assert handle is not None
key = secrets.token_bytes(32)
(folder / "app.key").write_bytes(key)
listener = Listener(pipe, family="AF_PIPE")
seen = []
done_release = threading.Event()

def serve():
    actions = list(cfg["actions"])
    idx = 0
    while True:
        try:
            conn = listener.accept()
        except Exception:
            return
        try:
            deliver_challenge(conn, key)
            answer_challenge(conn, key)
            msg = conn.recv()
            seen.append(msg)
            print("msg " + json.dumps(msg), flush=True)
            action = actions[idx] if idx < len(actions) else "close"
            idx += 1
            if action == "close":
                conn.close()
                if cfg.get("release_after_s") is not None and idx == len(actions):
                    def release_later():
                        time.sleep(cfg["release_after_s"])
                        print("released", flush=True)
                        print("count " + str(len(seen)), flush=True)
                        os._exit(0)
                    threading.Thread(target=release_later, daemon=True).start()
            elif action in ("quitting", "updating"):
                if cfg.get("release_on_reply"):
                    lock.release(handle)
                    done_release.set()
                    print("released", flush=True)
                conn.send(action)
                try:
                    conn.poll(1.0)
                except Exception:
                    pass
                conn.close()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

threading.Thread(target=serve, daemon=True).start()
print("ready", os.getpid(), flush=True)
sys.stdin.readline()
print("count " + str(len(seen)), flush=True)
listener.close()
if not done_release.is_set():
    lock.release(handle)
"""


def test_pipe_close_without_answer_waits_on_lock_only_with_no_second_show(tmp_path, monkeypatch):
    """After a pipe close without an answer, acquire_or_signal retries app.lock for up to 1 s and sends no second
    show; when the lock frees within 1 s, it starts through take()."""
    folder = tmp_path / "Backpost"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    cfg = '{"actions":["close"],"release_after_s":0.15}'
    with _child(_SCRIPTED_HOLDER, str(folder), pipe, cfg) as (p, _pid, lines):
        shown = threading.Event()
        with _acquired_instance(monkeypatch):
            result = app.acquire_or_signal(folder, shown.set, pipe=pipe)
            assert result == "acquired", result
            assert lines.get(timeout=LIMIT) == 'msg "show"'
            assert lines.get(timeout=LIMIT) == "released"
            assert lines.get(timeout=LIMIT) == "count 1"
            assert p.wait(LIMIT) == 0
            _send_show(folder, pipe)
            assert shown.wait(LIMIT), "the acquired second start did not serve show"


_RUNNING_HOLDER = """
import os, sys
from pathlib import Path
from backpost import app

folder, pipe = Path(sys.argv[1]), sys.argv[2]
shows = [0]
def on_show():
    shows[0] += 1
    print("show " + str(shows[0]), flush=True)

r = app.acquire_or_signal(folder, on_show, pipe=pipe)
assert r == "acquired", r
print("ready", os.getpid(), flush=True)
sys.stdin.readline()
print("shows " + str(shows[0]), flush=True)
"""


def test_running_holder_gets_show_once_and_lock_wait_stops_at_one_second(tmp_path, monkeypatch):
    folder = tmp_path / "Backpost"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    with _child(_RUNNING_HOLDER, str(folder), pipe) as (p, _pid, lines):
        real_time = app.time
        fake_now = _zero_sleep_clock(monkeypatch)
        started = fake_now[0]
        result = quit_helpers._second_start(folder, pipe, monkeypatch, None)
        waited = fake_now[0] - started
        monkeypatch.setattr(app, "time", real_time)
        assert result == "signalled", result
        assert waited == pytest.approx(1.0, abs=0.05), waited
        assert lines.get(timeout=LIMIT) == "show 1"
        p.stdin.write("stop\n")
        p.stdin.flush()
        assert lines.get(timeout=LIMIT) == "shows 1"
        assert p.wait(LIMIT) == 0


def test_lost_answer_never_ends_process_on_first_contact_or_after_quitting(tmp_path, monkeypatch):
    # 1. Pipe close without answer on first contact: never grabs or ends the holder, returns signalled
    folder1 = tmp_path / "First"
    folder1.mkdir()
    pipe1 = quit_helpers._unique_pipe()
    with _child(_SCRIPTED_HOLDER, str(folder1), pipe1, '{"actions":["close"]}') as (p, _pid, lines):
        real_time = app.time
        fake_now = _zero_sleep_clock(monkeypatch)
        ends: list[bool] = []
        take_over = app.StaleHolder(after=0.0, limit=0.0, end_wait=LIMIT, engine_alive=lambda _p: False)
        real_end = take_over.end
        take_over.end = lambda: ends.append(True) or real_end()
        started = fake_now[0]
        result = quit_helpers._second_start(folder1, pipe1, monkeypatch, take_over)
        waited = fake_now[0] - started
        monkeypatch.setattr(app, "time", real_time)
        assert result == "signalled", result
        assert waited == pytest.approx(1.0, abs=0.05), waited
        assert ends == [] and take_over.pid is None and p.poll() is None
        assert lines.get(timeout=LIMIT) == 'msg "show"'
        p.stdin.write("stop\n")
        p.stdin.flush()
        assert lines.get(timeout=LIMIT) == "count 1"

    # 2. Real 'quitting' arms StaleHolder, then second show closes without answer past take_over.limit:
    #    tries only the lock for at most 1 s, sends no third show, never calls end(), returns signalled
    folder2 = tmp_path / "AfterQuit"
    folder2.mkdir()
    pipe2 = quit_helpers._unique_pipe()
    with _child(_SCRIPTED_HOLDER, str(folder2), pipe2, '{"actions":["quitting","close"]}') as (p, pid, lines):
        real_time = app.time
        fake_now = _zero_sleep_clock(monkeypatch)
        ends2: list[bool] = []
        # After call 1 (at fake_now 100.0), the 0.25 s sleep moves fake_now to 100.25 >= 100.10 (limit)
        take_over2 = app.StaleHolder(after=0.1, limit=0.1, end_wait=LIMIT, engine_alive=lambda _p: False)
        real_end2 = take_over2.end
        take_over2.end = lambda: ends2.append(True) or real_end2()
        started2 = fake_now[0]
        result2 = quit_helpers._second_start(folder2, pipe2, monkeypatch, take_over2)
        waited2 = fake_now[0] - started2
        monkeypatch.setattr(app, "time", real_time)
        assert result2 == "signalled", result2
        assert take_over2.pid == pid  # armed by the real 'quitting' on call 1
        assert ends2 == [] and p.poll() is None  # lost answer on call 2 never ended it
        assert waited2 == pytest.approx(1.25, abs=0.05), waited2  # 0.25 s after quitting + 1.0 s lock wait
        assert lines.get(timeout=LIMIT) == 'msg "show"'
        assert lines.get(timeout=LIMIT) == 'msg "show"'
        p.stdin.write("stop\n")
        p.stdin.flush()
        assert lines.get(timeout=LIMIT) == "count 2"  # no third show during the 1 s lock wait


def test_updating_holder_stays_final_even_when_lock_frees_at_once(tmp_path, monkeypatch):
    """'updating' returns 'signalled' immediately without retrying the lock, even if the holder releases app.lock."""
    folder = tmp_path / "Updating"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    cfg = '{"actions":["updating"],"release_on_reply":true}'
    with _child(_SCRIPTED_HOLDER, str(folder), pipe, cfg) as (p, _pid, lines):
        real_time = app.time
        fake_now = _zero_sleep_clock(monkeypatch)
        started = fake_now[0]
        take_over = app.StaleHolder(after=0.0, limit=0.0, end_wait=LIMIT, engine_alive=lambda _p: False)
        result = quit_helpers._second_start(folder, pipe, monkeypatch, take_over)
        waited = fake_now[0] - started
        monkeypatch.setattr(app, "time", real_time)
        assert result == "signalled", result
        assert waited == 0.0, waited
        assert take_over.pid is None and not take_over.ready()
        assert lines.get(timeout=LIMIT) == 'msg "show"'
        assert lines.get(timeout=LIMIT) == "released"
        p.stdin.write("stop\n")
        p.stdin.flush()
        assert lines.get(timeout=LIMIT) == "count 1"


_HUNG_HOLDER = """
import os, secrets, sys
from multiprocessing.connection import Listener
from pathlib import Path
from backpost import lock

folder, pipe = Path(sys.argv[1]), sys.argv[2]
handle = lock.acquire(str(folder / "app.lock"))
assert handle is not None
(folder / "app.key").write_bytes(secrets.token_bytes(32))
listener = Listener(pipe, family="AF_PIPE")  # never accepts
print("ready", os.getpid(), flush=True)
sys.stdin.readline()
listener.close()
lock.release(handle)
"""


def test_hung_holder_returns_busy_and_never_ends_process(tmp_path, monkeypatch):
    folder = tmp_path / "Hung"
    folder.mkdir()
    pipe = quit_helpers._unique_pipe()
    monkeypatch.setattr(app, "SIGNAL_SECONDS", 0.15)
    with _child(_HUNG_HOLDER, str(folder), pipe) as (p, _pid, _lines):
        ends: list[bool] = []
        take_over = app.StaleHolder(after=0.0, limit=0.0, end_wait=LIMIT, engine_alive=lambda _p: False)
        real_end = take_over.end
        take_over.end = lambda: ends.append(True) or real_end()
        result = quit_helpers._second_start(folder, pipe, monkeypatch, take_over)
        assert result == "busy", result
        assert ends == [] and take_over.pid is None and p.poll() is None
        p.stdin.write("stop\n")
        p.stdin.flush()
        assert p.wait(LIMIT) == 0
