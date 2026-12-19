"""The engine logs are pruned by age at each engine start. Synthetic files under tmp_path only; no real
%LOCALAPPDATA% path is touched. No sleep: ages come from os.utime.

Seam: app_engine.Supervisor._prune_logs() deletes engine-*.txt in its log_dir last written
more than app_engine.LOG_KEEP_DAYS (30) days ago; each engine start runs it on the engine's runner thread.
The game-guard log cap is in test_game_guard_log_private.py (that module is not in the public tree)."""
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
