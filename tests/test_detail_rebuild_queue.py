"""The match detail rebuild queue (backpost/match_store.py) with a stand-in child: a child that cannot spawn or exits
non-zero. Its other queue tests: test_replay_stats.py; on the real replays: test_replay_stats_slow_private.py."""
import threading
import pytest
from backpost import db, match_store


class _FakeProc_parse_once:
    def __init__(self, gate, exitcode=0):
        self.gate, self.exitcode, self.pid = gate, exitcode, 4242

    def join(self, timeout=None):
        self.gate.wait(10)


@pytest.fixture
def queue(monkeypatch):
    """The rebuild queue on (DISABLE_ENV cleared), its child a fake that waits for `gate`; spawns are recorded."""
    monkeypatch.delenv(match_store.DISABLE_ENV)
    monkeypatch.setattr(match_store, "_queue", [])
    monkeypatch.setattr(match_store, "_queued", set())
    monkeypatch.setattr(match_store, "_failed", set())
    monkeypatch.setattr(match_store, "_runner", None)
    monkeypatch.setattr(match_store, "rl_up", lambda: False)
    gate, spawned = threading.Event(), []
    state = {"exitcode": 0}

    def spawn(db_path, game_id):
        spawned.append((db_path, game_id))
        return _FakeProc_parse_once(gate, state["exitcode"])
    monkeypatch.setattr(match_store, "_spawn", spawn)
    yield gate, spawned, state
    gate.set()
    assert match_store.wait(10)


def test_a_child_that_cannot_spawn_or_exits_non_zero_logs_one_line_per_kind(tmp_path, monkeypatch, capsys, queue):
    from backpost import logutil
    logutil.reset()
    gate, _spawned, _ = queue
    gate.set()
    con = db.connect(tmp_path / "backpost.db")

    def no_spawn(db_path, game_id):
        raise OSError("no frozen fork entry")
    monkeypatch.setattr(match_store, "_spawn", no_spawn)
    for gid in (1, 2):
        assert match_store.request(con, gid)
        assert match_store.wait(10)
    codes = iter([1, 1, 2])
    monkeypatch.setattr(match_store, "_spawn", lambda db_path, game_id: _FakeProc_parse_once(gate, next(codes)))
    for gid in (3, 4, 5):
        assert match_store.request(con, gid)
        assert match_store.wait(10)
    con.close()
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if "detail child" in ln]
    assert lines == [
        "match_store: warning detail child: ChildFailed: game 1: did not spawn: OSError: no frozen fork entry",
        "match_store: warning detail child: ChildFailed: game 3: child pid 4242 exited 1",
        "match_store: warning detail child: ChildFailed: game 5: child pid 4242 exited 2"], out
    assert "match detail: game 3: child started pid 4242" in out
