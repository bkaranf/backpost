"""Power loss during the app start. The engine log holds the 09:14:18 start lines, then 161 NUL bytes (the file's last
cluster, allocated but never written), then the clean start at 09:15:49 glued to the NULs. The start after the unclean
stop comes up cleanly.

In backpost/ the engine log has one writer (app_engine.Supervisor._log, append) and one other user
(app_engine.Supervisor._prune_logs, by age); nothing parses its text. These tests: the writer appends after a NUL run,
the prune treats such a file like any other, and a stale backpost.lock / app.lock / app.key (NUL-filled) does not block
the next start. An app.lock that cannot be opened at all (a state folder without write access) ends the start with one
plain sentence, not a traceback."""
import os
import time
from pathlib import Path

import pytest

from backpost.lock import acquire as _real_acquire  # the real open, before any test patches it
from rulings import judgement_words_in

HEAD = ["2026-06-18T09:12:05+00:00 app: engine exited with code 1073807364; the Windows session is ending, not "
        "restarting",
        "2026-06-18T09:14:18+00:00 app: backpost version 0.1.1000+4c7e1a90",
        "2026-06-18T09:14:18+00:00 app: update: check 1 (feed D:\\feed\\releases)",
        "2026-06-18T09:14:18+00:00 config: overlay_park_open retired; the sheet opens by the chord only (key ignored)",
        "2026-06-18T09:14:18+00:00 watch: waiting for Rocket League",
        "2026-06-18T09:14:18+00:00 backpost version 0.1.1000+4c7e1a90"]
NULS = b"\x00" * 161
NL = os.linesep.encode()  # the writer opens the file in text mode: CRLF on Windows, as in the live file


def _damaged_log(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "engine-20260618.txt"
    path.write_bytes(NL.join(line.encode() for line in HEAD) + NL + NULS)
    return path


def test_engine_log_append_after_a_nul_run(tmp_path, monkeypatch):
    """The clean start appends its lines after the NUL run, whole and in order; the bytes before stay as they were;
    the file still decodes as UTF-8 and its lines split cleanly (the first new line sits on the NULs' line, as live)."""
    from backpost import app_engine, timeutil
    path = _damaged_log(tmp_path / "logs")
    before = path.read_bytes()
    stamps = iter(["2026-06-18T09:15:49+00:00", "2026-06-18T09:15:49+00:00", "2026-06-18T09:15:51+00:00"])
    monkeypatch.setattr(timeutil, "now_iso", lambda: next(stamps))
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    new = ["app: backpost version 0.1.1000+4c7e1a90", "app: update: check 1 (feed D:\\feed\\releases)",
           "app: navigation lock on"]
    for line in new:
        sup._log(line)
    data = path.read_bytes()
    assert data.startswith(before) and data.count(b"\x00") == 161, "the bytes before the append changed"
    tail = data[len(before):]
    assert tail == (b"2026-06-18T09:15:49+00:00 " + new[0].encode() + NL
                    + b"2026-06-18T09:15:49+00:00 " + new[1].encode() + NL
                    + b"2026-06-18T09:15:51+00:00 " + new[2].encode() + NL), tail
    text = data.decode("utf-8")
    lines = text.splitlines()
    assert lines[:6] == HEAD
    assert lines[6] == "\x00" * 161 + "2026-06-18T09:15:49+00:00 " + new[0], repr(lines[6][:200])
    assert lines[7:] == ["2026-06-18T09:15:49+00:00 " + new[1], "2026-06-18T09:15:51+00:00 " + new[2]]
    assert list(sup.ring) == new


def test_engine_log_prune_ignores_the_content(tmp_path):
    """Supervisor._prune_logs goes by age only: a NUL-damaged log of today stays, the same file 31 days old goes."""
    from backpost import app_engine
    logs = tmp_path / "logs"
    fresh = _damaged_log(logs)
    old = logs / "engine-20260817.txt"
    old.write_bytes(fresh.read_bytes())
    then = time.time() - 31 * 86400
    os.utime(old, (then, then))
    assert app_engine.Supervisor(["engine"], tmp_path, logs)._prune_logs() == [old.name]
    assert fresh.is_file() and not old.exists()


def test_stale_engine_lock_from_a_power_loss_does_not_block_the_start(tmp_path):
    """The power loss left backpost.lock on disk (NUL-filled, no process holds it): the next start takes it; a second
    holder is then refused, as before."""
    from backpost import lock
    path = tmp_path / lock.LOCK_FILE
    path.write_bytes(b"\x00" * 4096)
    handle = lock.acquire(path)
    try:
        assert handle is not None, "a stale lock file blocked the start"
        assert lock.acquire(path) is None, "the live lock is not exclusive"
    finally:
        lock.release(handle)
    again = lock.acquire(path)
    assert again is not None
    lock.release(again)


def test_stale_app_lock_and_key_from_a_power_loss(tmp_path, monkeypatch):
    """The app's single-instance files left by the power loss (app.lock and a NUL-filled app.key, no app running):
    the next app start acquires at once (no 'busy', no signal to a dead holder) and writes a fresh 32-byte key."""
    from backpost import app, lock
    folder = tmp_path / "Backpost"
    folder.mkdir()
    (folder / "app.lock").write_bytes(b"\x00" * 512)
    (folder / "app.key").write_bytes(b"\x00" * 161)
    monkeypatch.setattr(app, "_instance", {})
    pipe = rf"\\.\pipe\test-power-loss-{os.getpid()}"
    tries, real_acquire = [], lock.acquire
    monkeypatch.setattr(lock, "acquire", lambda p: tries.append(p) or real_acquire(p))
    result = app.acquire_or_signal(folder, lambda: None, pipe=pipe)
    try:
        # at once: the first lock try takes it (no retry loop, no signal to a dead holder), not a time bound
        assert (result, len(tries)) == ("acquired", 1), (result, tries)
        key = (folder / "app.key").read_bytes()
        assert len(key) == 32 and key != b"\x00" * 32, key
        assert not (folder / "app.key.tmp").exists()
    finally:
        listener, handle = app._instance.get("listener"), app._instance.get("lock")
        if listener is not None:
            listener.close()
        if handle is not None:
            lock.release(handle)


def _start_without_lock(base: Path, monkeypatch, error: BaseException | None = None, *, logs: Path | None = None):
    """app.run()'s start with the app.lock open raising `error` (a state folder without write access): the real
    acquire_or_signal, a stubbed box (never a real window), the engine log in `logs` (default base\\root\\logs).
    `error` None keeps the real open; its handles go to the returned list, for the test to release.
    Returns (the boxes shown, the state folder, the logs folder, the lock handles)."""
    from backpost import app, frozen, rl_launch, webview_check
    inst, root = base / "Backpost", base / "root"
    logs = root / "logs" if logs is None else logs
    boxes: list[tuple[str, str]] = []
    handles: list[int] = []
    monkeypatch.setattr(webview_check, "_default_alert", lambda title, body: boxes.append((title, body)))
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)  # after the stub: the box path runs, stubbed

    def acquire(path):
        if error is not None:
            raise error
        handle = _real_acquire(path)
        if handle is not None:
            handles.append(handle)
        return handle
    monkeypatch.setattr(app.lock, "acquire", acquire)
    monkeypatch.setattr(app, "_inst_dir", lambda: inst)
    monkeypatch.setattr(frozen, "data_root", lambda *a, **k: root)
    monkeypatch.setattr(app, "_logs_dir", lambda _root: logs)
    return boxes, inst, logs, handles


def _log_lines(logs: Path) -> list[str]:
    """The engine log lines without their time stamps."""
    files = sorted(logs.glob("engine-*.txt"))
    return [line.split(" ", 1)[1] for f in files for line in f.read_text(encoding="utf-8").splitlines()]


def test_a_start_that_cannot_open_its_lock_file_ends_with_one_plain_sentence(tmp_path, monkeypatch):
    """The app.lock open is refused (PermissionError): no traceback. A plain start ends with exit code 1, one line in
    the engine log and one box with one plain sentence that names the folder; the logon start (--tray) shows
    nothing, with the same line and exit code."""
    from backpost import app, logutil
    for tray in (False, True):
        base = tmp_path / ("tray" if tray else "plain")
        error = PermissionError(13, "Permission denied", str(base / "Backpost" / "app.lock"))
        boxes, inst, logs, _handles = _start_without_lock(base, monkeypatch, error)
        assert app.run(tray_silent=tray) == 1
        assert _log_lines(logs) == [logutil.line("app", error, "app lock")], _log_lines(logs)
        if tray:
            assert boxes == [], "a --tray start showed a box"
        else:
            assert boxes == [("Backpost", f"Backpost could not start: it cannot write to {inst}.")], boxes
            assert judgement_words_in(boxes[0][1]) == [], boxes
        assert logutil.get_sink() is None


def test_only_a_state_folder_error_ends_plainly(tmp_path, monkeypatch):
    """The other writes in the state folder end the same way: its folder cannot be made (here it sits under a file,
    and the engine log under it too, as in a default install: the log write fails quietly), or the app.key write
    fails. Any other error keeps today's path, with no box: a non-OSError from the lock, and an OSError from the
    pipe (the folder was written)."""
    import multiprocessing.connection
    from backpost import app, lock
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the state folder goes", encoding="utf-8")
    boxes, inst, _logs, handles = _start_without_lock(blocked, monkeypatch, logs=blocked / "Backpost" / "data" / "logs")
    assert app.run() == 1
    assert (len(boxes), handles) == (1, []), (boxes, handles)

    boxes, inst, _logs, handles = _start_without_lock(tmp_path / "key", monkeypatch)
    (inst / "app.key.tmp").mkdir(parents=True)  # the key write opens a folder: refused
    try:
        assert app.run() == 1
        assert (len(boxes), len(handles)) == (1, 1), (boxes, handles)
    finally:
        for handle in handles:
            lock.release(handle)

    boxes, _inst, _logs, _handles = _start_without_lock(tmp_path / "other", monkeypatch, RuntimeError("lock broke"))
    with pytest.raises(RuntimeError, match="lock broke"):
        app.run()
    assert boxes == []

    def no_pipe(*a, **k):
        raise PermissionError(13, "Access is denied")
    boxes, inst, _logs, handles = _start_without_lock(tmp_path / "pipe", monkeypatch)
    monkeypatch.setattr(multiprocessing.connection, "Listener", no_pipe)
    try:
        with pytest.raises(PermissionError, match="Access is denied"):
            app.run()
        assert (boxes, len(handles)) == ([], 1), (boxes, handles)
        assert len((inst / "app.key").read_bytes()) == 32  # the folder steps before the pipe were done
    finally:
        for handle in handles:
            lock.release(handle)
