"""The engine logs are pruned by age at each engine start and the
game-guard log is capped by size. Synthetic files under tmp_path only; no real %LOCALAPPDATA% path is touched. No
sleep: ages come from os.utime, the cap is patched small.

Seams:
  - app_engine.Supervisor._prune_logs() deletes engine-*.txt in its log_dir last written
    more than app_engine.LOG_KEEP_DAYS (30) days ago; each engine start runs it on the engine's runner thread;
  - game_guard.LOG_MAX_BYTES = 5 * 1024 * 1024; a file larger than it (not equal) is renamed to <name>.1."""
import json
import os
import sys
import threading
import time


def _aged(path, days, text="x\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    then = time.time() - days * 86400.0
    os.utime(path, (then, then))
    return path


# ---------------------------------------------------------------- the engine log prune
def test_txt_rule_of_the_engine_log_prune(tmp_path):
    """engine-*.txt older than LOG_KEEP_DAYS go; newer ones and other files stay."""
    from backpost import app_engine
    assert app_engine.LOG_KEEP_DAYS == 30
    logs = tmp_path / "logs"
    old = [_aged(logs / "engine-20261001.txt", 31), _aged(logs / "engine-20260901.txt", 45)]
    new = [_aged(logs / "engine-20261013.txt", 29), _aged(logs / "engine-20261110.txt", 0)]
    other = [_aged(logs / "game-guard.jsonl", 60), _aged(logs / "notes.txt", 60)]
    gone = app_engine.Supervisor(["engine"], tmp_path, logs)._prune_logs()
    assert sorted(gone) == ["engine-20260901.txt", "engine-20261001.txt"], gone
    assert not any(p.exists() for p in old), [p.name for p in old if p.exists()]
    assert all(p.exists() for p in new + other), sorted(p.name for p in logs.iterdir())


def test_engine_start_prunes_and_a_held_file_stays(tmp_path):
    """Supervisor.start() prunes: of three old engine logs the middle one is held open (Windows refuses the
    delete); the other two go, the held one stays and the start goes on."""
    from backpost import app_engine
    logs = tmp_path / "logs"
    first = _aged(logs / "engine-20260901.txt", 60)
    held = _aged(logs / "engine-20260902.txt", 60)
    last = _aged(logs / "engine-20260903.txt", 60)
    sup = app_engine.Supervisor([sys.executable, "-c", "import sys; sys.exit(2)"], tmp_path, logs)
    before = threading.enumerate()
    with open(held, "a", encoding="utf-8"):
        try:
            os.remove(held)
        except OSError:
            pass
        assert held.exists(), "the test's premise: an open file cannot be deleted on Windows"
        sup.start()  # never raises
        for thread in threading.enumerate():
            if thread not in before:
                thread.join(60)
    assert not first.exists() and not last.exists(), sorted(p.name for p in logs.iterdir())
    assert held.exists()
    assert sup.status().state == "config_error", sup.status()
    sup.quit()


def test_engine_start_prunes_on_its_runner_thread_not_the_callers(tmp_path):
    """Supervisor.start() returns before the prune: the prune runs once on the engine's runner thread, so the app,
    which calls start() on its main thread before its window starts, does not wait for it."""
    from backpost import app_engine
    logs = tmp_path / "logs"
    old = _aged(logs / "engine-20260901.txt", 60)
    sup = app_engine.Supervisor(["engine"], tmp_path / "no-data-root", logs)
    ran_on = []
    prune = sup._prune_logs
    sup._prune_logs = lambda *a, **k: (ran_on.append(threading.current_thread()), prune(*a, **k))[1]
    before = threading.enumerate()
    sup.start()
    for thread in threading.enumerate():
        if thread not in before:
            thread.join(60)
    assert [t.name for t in ran_on] == ["backpost-engine-runner"], ran_on
    assert not old.exists()
    sup.quit()


# ---------------------------------------------------------------- the game-guard log cap
def _pause(game_guard, log):
    """One guard step that appends one record (the shape tests/test_watcher_config_and_startup.py:216 uses)."""
    guard = game_guard.GameGuard(["python", "tools/medians_pull.py"], probe=lambda: True,
                                 log_path=log, suspend=lambda: [], resume=lambda: [], env={})
    assert guard.tick(0.0) == "pause"


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_game_guard_log_cap_is_5_mb():
    from backpost import game_guard
    assert getattr(game_guard, "LOG_MAX_BYTES", None) == 5 * 1024 * 1024


def test_a_log_over_the_cap_moves_to_dot_1_and_a_new_file_starts(tmp_path, monkeypatch):
    from backpost import game_guard
    monkeypatch.setattr(game_guard, "LOG_MAX_BYTES", 64, raising=False)
    log = tmp_path / "logs" / "game-guard.jsonl"
    old_gen = log.with_name("game-guard.jsonl.1")
    log.parent.mkdir()

    # at the cap (not larger): appended in place, no .1
    at_cap = b'{"event": "seed"}\n' + b" " * (64 - 19) + b"\n"
    assert len(at_cap) == 64
    log.write_bytes(at_cap)
    _pause(game_guard, log)
    assert not old_gen.exists(), "a file at the cap was rotated"
    grown = log.read_bytes()
    assert grown.startswith(at_cap) and len(grown) > 64
    assert json.loads(grown[64:].decode("utf-8"))["event"] == "pause"

    # over the cap: the old bytes move to .1, the new file holds only the new line
    _pause(game_guard, log)
    assert old_gen.exists(), "a file over the cap was not renamed to game-guard.jsonl.1"
    assert old_gen.read_bytes() == grown
    assert [r["event"] for r in _records(log)] == ["pause"], log.read_text(encoding="utf-8")
    assert sorted(p.name for p in log.parent.iterdir()) == ["game-guard.jsonl", "game-guard.jsonl.1"]

    # an existing .1 is replaced
    second = b'{"event": "second generation"}\n' + b"#" * 80 + b"\n"
    log.write_bytes(second)
    _pause(game_guard, log)
    assert old_gen.read_bytes() == second, "the older .1 was not replaced"
    assert [r["event"] for r in _records(log)] == ["pause"]
    assert sorted(p.name for p in log.parent.iterdir()) == ["game-guard.jsonl", "game-guard.jsonl.1"]


def test_under_the_real_cap_the_log_is_appended_in_place(tmp_path):
    """Pins main: no patch, a small file. Two steps give two lines in the one file."""
    from backpost import game_guard
    log = tmp_path / "logs" / "game-guard.jsonl"
    _pause(game_guard, log)
    _pause(game_guard, log)
    assert [r["event"] for r in _records(log)] == ["pause", "pause"]
    assert [p.name for p in log.parent.iterdir()] == ["game-guard.jsonl"]


def test_a_failed_rename_never_raises_out_of_the_guard_step(tmp_path, monkeypatch):
    """os.replace / os.rename (and so Path.replace / Path.rename) raise OSError for the log: tick still returns
    'pause', the old bytes are not lost and there is no .1."""
    from backpost import game_guard
    monkeypatch.setattr(game_guard, "LOG_MAX_BYTES", 64, raising=False)
    log = tmp_path / "logs" / "game-guard.jsonl"
    log.parent.mkdir()
    big = b'{"event": "seed"}\n' + b"#" * 100 + b"\n"
    log.write_bytes(big)
    refused = []

    def refuse(src, dst, *a, **k):
        refused.append((os.fspath(src), os.fspath(dst)))
        raise PermissionError(13, "the file is in use", os.fspath(src))

    monkeypatch.setattr(os, "replace", refuse)
    monkeypatch.setattr(os, "rename", refuse)
    _pause(game_guard, log)  # must not raise
    monkeypatch.undo()

    assert refused and os.path.normcase(refused[0][0]) == os.path.normcase(str(log)), refused
    assert os.path.normcase(refused[0][1]) == os.path.normcase(str(log) + ".1"), refused
    assert not log.with_name("game-guard.jsonl.1").exists()
    assert log.read_bytes().startswith(big), "a failed rename lost the old log"


def test_a_failed_cap_keeps_the_new_records_and_is_reported_once(tmp_path, monkeypatch, capsys):
    """The log is over the cap and os.replace raises OSError. The next two events of one guard (a
    pause, then a resume) are both appended to the old file and "game-guard log not capped" is printed once."""
    from backpost import game_guard
    monkeypatch.setattr(game_guard, "LOG_MAX_BYTES", 64, raising=False)
    log = tmp_path / "logs" / "game-guard.jsonl"
    log.parent.mkdir()
    big = b'{"event": "seed"}\n' + b"#" * 100 + b"\n"
    log.write_bytes(big)
    refused = []

    def refuse(src, dst, *a, **k):
        refused.append(os.fspath(dst))
        raise PermissionError(13, "the file is in use", os.fspath(src))

    running = [True]
    guard = game_guard.GameGuard(["python", "tools/medians_pull.py"], probe=lambda: running[0],
                                 resume_s=0.0, log_path=log, suspend=lambda: [], resume=lambda: [], env={})
    capsys.readouterr()
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", refuse)
        assert guard.tick(0.0) == "pause"
        running[0] = False
        assert guard.tick(1.0) == "resume"
    out = capsys.readouterr().out

    assert len(refused) == 2, ("the cap is tried before each append", refused)
    assert not log.with_name("game-guard.jsonl.1").exists()
    raw = log.read_bytes()
    assert raw.startswith(big), "a failed cap lost the old log"
    new = [json.loads(line) for line in raw[len(big):].decode("utf-8").splitlines()]
    assert [r["event"] for r in new] == ["pause", "resume"], ("a failed cap dropped the new record", new)
    assert [p.name for p in log.parent.iterdir()] == ["game-guard.jsonl"]
    assert out.count("game-guard log not capped") == 1, out
    assert "game-guard log not capped: PermissionError" in out, out
    assert "game-guard log not written" not in out, out
