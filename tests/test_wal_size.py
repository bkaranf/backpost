"""the -wal file stays small. db.connect sets a journal size limit (the WAL is cut back to it when the
log restarts), db.checkpoint_truncate cuts it to 0 bytes (busy with a reader: one line, no retry, bounded wait), and
the engine's clean stop in __main__._run runs that checkpoint on its own connection. Small seeded databases in
tmp_path; no sleep."""
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import brand, db, logutil


def _wal(path: Path) -> int:
    wal = Path(str(path) + "-wal")
    return wal.stat().st_size if wal.exists() else -1


def _grow(con: sqlite3.Connection, rows: int = 400) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS wal_rows (id INTEGER PRIMARY KEY, v TEXT)")
    for start in range(0, rows, 50):
        con.executemany("INSERT INTO wal_rows (v) VALUES (?)", [("x" * 3000,) for _ in range(50)])
        con.commit()


@pytest.fixture(autouse=True)
def _fresh_once():
    logutil.reset()
    yield
    logutil.reset()


def test_connect_limits_the_wal_after_a_restart(tmp_path, monkeypatch):
    """A write connection made by db.connect cuts a grown -wal file back to the limit when the log restarts (a
    checkpoint every reader left, then the next write)."""
    limit = 64 * 1024
    monkeypatch.setattr(db, "JOURNAL_SIZE_LIMIT", limit)
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    keep = sqlite3.connect(str(path))  # A second connection keeps the -wal file when `con` closes
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")  # The WAL only grows until the checkpoint below
        _grow(con)
        grown = _wal(path)
        assert grown > 10 * limit, grown
        con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        con.execute("INSERT INTO wal_rows (v) VALUES ('after')")
        con.commit()
        assert 0 <= _wal(path) <= limit, (grown, _wal(path))
    finally:
        con.close()
        keep.close()


def test_connect_without_the_limit_keeps_the_grown_wal(tmp_path, monkeypatch):
    """The same steps on a plain sqlite connection (no limit, the state before the size limit) leave the grown file: the test
    above measures the limit, not sqlite's own behaviour."""
    path = tmp_path / brand.DB_NAME
    db.connect(path).close()
    con = sqlite3.connect(str(path))
    keep = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con)
        grown = _wal(path)
        con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        con.execute("INSERT INTO wal_rows (v) VALUES ('after')")
        con.commit()
        assert _wal(path) == grown
    finally:
        con.close()
        keep.close()


def test_read_only_opens_write_nothing(tmp_path):
    """connect_readonly and quick_check (mode=ro) change neither the database file nor its -wal file."""
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    keep = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con, 100)
        before = (path.read_bytes(), Path(str(path) + "-wal").read_bytes())
        ro = db.connect_readonly(path)
        try:
            assert ro.execute("SELECT COUNT(*) FROM wal_rows").fetchone()[0] == 100
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO wal_rows (v) VALUES ('no')")
        finally:
            ro.close()
        assert db.quick_check(path) is None
        assert (path.read_bytes(), Path(str(path) + "-wal").read_bytes()) == before
    finally:
        con.close()
        keep.close()


def test_checkpoint_truncate_cuts_the_wal_to_zero_and_restores_the_timeout(tmp_path):
    path = tmp_path / brand.DB_NAME
    con = db.connect(path, timeout=7.0)
    keep = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con)
        assert _wal(path) > 1_000_000
        assert db.checkpoint_truncate(con) is True
        assert _wal(path) == 0
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 7000
        assert keep.execute("SELECT COUNT(*) FROM wal_rows").fetchone()[0] == 400  # Nothing lost
    finally:
        con.close()
        keep.close()


def test_checkpoint_busy_with_a_reader_gives_one_line_and_a_bounded_wait(tmp_path, capsys):
    """A reader inside a read transaction holds the WAL: the checkpoint returns False within its own wait (not the
    connection's 30 s), prints one line, a second busy call prints nothing more, and the WAL keeps every row."""
    path = tmp_path / brand.DB_NAME
    con = db.connect(path, timeout=30.0)
    reader = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con, 100)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM wal_rows").fetchone()
        con.execute("INSERT INTO wal_rows (v) VALUES ('after the reader')")
        con.commit()
        capsys.readouterr()
        started = time.monotonic()
        assert db.checkpoint_truncate(con, "idle", wait_s=0.2) is False
        took = time.monotonic() - started
        assert took < 5.0, took
        assert db.checkpoint_truncate(con, "idle", wait_s=0.2) is False
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(lines) == 1 and "checkpoint at idle" in lines[0] and "busy" in lines[0], lines
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        reader.rollback()
        assert db.checkpoint_truncate(con, "idle") is True
        assert _wal(path) == 0
        assert reader.execute("SELECT COUNT(*) FROM wal_rows").fetchone()[0] == 101
    finally:
        reader.close()
        con.close()


def test_checkpoint_skips_an_open_transaction(tmp_path, capsys):
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    try:
        _grow(con, 50)
        con.execute("INSERT INTO wal_rows (v) VALUES ('open')")
        assert con.in_transaction
        capsys.readouterr()
        assert db.checkpoint_truncate(con) is False
        assert con.in_transaction, "the checkpoint ended the caller's transaction"
        assert "transaction is open" in capsys.readouterr().out
        con.rollback()
    finally:
        con.close()


class _Game:
    """an injected Rocket League check and clock for watcher.IdleCheckpoint. `up` is the shared answer, `fresh_up`
    (None: as `up`) the fresh one; `asked` records the fresh flag of each call."""

    def __init__(self, up=False):
        self.up, self.fresh_up, self.now, self.asked = up, None, 1000.0, []

    def rl_up(self, fresh=False):
        self.asked.append(fresh)
        if isinstance(self.up, Exception):
            raise self.up
        return self.fresh_up if fresh and self.fresh_up is not None else self.up

    def clock(self):
        return self.now


def _idle(monkeypatch, game, after_s=120.0):
    from backpost import watcher
    runs = []
    monkeypatch.setattr(db, "checkpoint_truncate", lambda con, when="stop", **k: runs.append(when) or True)
    return watcher.IdleCheckpoint(rl_up=game.rl_up, clock=game.clock, after_s=after_s), runs


def test_idle_checkpoint_runs_once_per_game_close(monkeypatch):
    """no checkpoint at an engine start with the game closed, none while it runs, one per close (after
    the wait), not one per loop turn."""
    game = _Game(up=False)
    idle, runs = _idle(monkeypatch, game)
    for _ in range(5):  # engine start, game closed: no close seen
        game.now += 200.0
        assert idle.tick("con") is False
    game.up = True
    for _ in range(3):
        game.now += 200.0
        idle.tick("con")
    assert runs == []
    game.up = False  # the game closes
    idle.tick("con")
    game.now += 119.0
    idle.tick("con")
    assert runs == [], "checkpoint before the close pipeline's wait"
    game.now += 2.0
    assert idle.tick("con") is True and runs == ["idle"]
    assert game.asked[-1] is True, "the last check before the checkpoint is not a fresh one"
    for _ in range(10):
        game.now += 300.0
        idle.tick("con")
    assert runs == ["idle"], "more than one checkpoint per close"
    game.up = True  # a second game and its close: a second checkpoint
    idle.tick("con")
    game.up = False
    idle.tick("con")
    game.now += 121.0
    idle.tick("con")
    assert runs == ["idle", "idle"]


def test_idle_checkpoint_never_while_the_game_runs_or_is_unknown(monkeypatch):
    """a check that fails (unknown) counts as running; a fresh check that sees the game at the moment
    of the checkpoint drops it; the game back during the wait drops it too."""
    game = _Game(up=True)
    idle, runs = _idle(monkeypatch, game)
    idle.tick("con")
    game.up = False
    idle.tick("con")
    game.now += 200.0
    game.fresh_up = True  # the shared answer is stale: the game runs again
    assert idle.tick("con") is False and runs == []
    game.fresh_up = None
    game.now += 500.0
    idle.tick("con")
    assert runs == [], "the stale shared answer gave a checkpoint at once (it starts a new wait only)"
    game.up = OSError("process list unreadable")  # unknown, then closed: a close
    game.now += 500.0
    idle.tick("con")
    game.up = False
    idle.tick("con")
    game.now += 60.0
    game.up = OSError("process list unreadable")  # unknown during the wait: no checkpoint
    game.now += 200.0
    idle.tick("con")
    assert runs == []
    game.up = False
    idle.tick("con")
    game.now += 121.0
    idle.tick("con")
    assert runs == ["idle"]


def test_idle_checkpoint_failure_logs_and_does_not_raise(monkeypatch, capsys):
    from backpost import watcher
    game = _Game(up=True)

    def boom(con, when="stop", **k):
        raise RuntimeError("disk gone")
    monkeypatch.setattr(db, "checkpoint_truncate", boom)
    idle = watcher.IdleCheckpoint(rl_up=game.rl_up, clock=game.clock, after_s=0.0)
    idle.tick("con")
    game.up = False
    assert idle.tick("con") is True
    assert "idle checkpoint" in capsys.readouterr().out


def test_watch_loop_truncates_the_wal_after_a_game_close(tmp_path, monkeypatch):
    """watcher._loop runs the idle checkpoint after advance_sessions: the game runs, closes, and after
    the wait the -wal file is 0 bytes although another connection keeps it open; the loop goes on after it."""
    from backpost import watcher
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    keep = sqlite3.connect(str(path))
    keep.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    game = _Game(up=True)
    order, sizes = [], []

    class Stop(Exception):
        pass

    turns = iter([True, False, False, False, False])

    def poll_once(now):
        try:
            game.up = next(turns)
        except StopIteration:
            raise Stop() from None
        game.now += 60.0
        sizes.append(_wal(path))
        return []

    fake = SimpleNamespace(poll_once=poll_once, notice=None, fetcher=object(), last_arrival=None, known=set(),
                           has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True)
    monkeypatch.setattr(watcher, "advance_sessions", lambda cfg, c, **k: order.append("advance"))
    real = db.checkpoint_truncate
    monkeypatch.setattr(db, "checkpoint_truncate",
                        lambda c, when="stop", **k: order.append(when) or real(c, when, **k))
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)
    try:
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con)
        assert _wal(path) > 1_000_000
        idle = watcher.IdleCheckpoint(rl_up=game.rl_up, clock=game.clock, after_s=120.0)
        with pytest.raises(Stop):
            watcher._loop(SimpleNamespace(), con, tmp_path, fake, 0.0, None, set(), idle=idle)
        assert order.count("idle") == 1, order
        assert order.index("idle") > order.index("advance"), order
        assert _wal(path) == 0
        assert sizes[-1] == 0 and sizes[1] > 1_000_000, sizes
        assert keep.execute("SELECT COUNT(*) FROM wal_rows").fetchone()[0] == 400
    finally:
        keep.close()
        con.close()


def _engine_folder(tmp_path, monkeypatch):
    (tmp_path / "demos").mkdir()
    (tmp_path / "config.yaml").write_text(
        'player_ids: ["Epic:00000000000000000000000000000000"]\nplaylists: [11, 13]\n'
        f'demos_dir: "{(tmp_path / "demos").as_posix()}"\nbackup_dir: "{(tmp_path / "bk").as_posix()}"\n',
        encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)


def test_engine_stop_truncates_the_wal(tmp_path, monkeypatch, capsys):
    """__main__._run: watch mode writes (the WAL grows), the stop arrives (KeyboardInterrupt); at return the -wal
    file is 0 bytes although another connection (the app's reader, idle) keeps it open."""
    import backpost.__main__ as cli
    from backpost import watcher
    _engine_folder(tmp_path, monkeypatch)
    db.connect(tmp_path / brand.DB_NAME).close()
    keep = sqlite3.connect(str(tmp_path / brand.DB_NAME))
    keep.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()  # Opens the WAL: the engine's close is not the last
    sizes = []

    def run(cfg, con, *a, **k):
        con.execute("PRAGMA wal_autocheckpoint=0")
        _grow(con)
        sizes.append(_wal(tmp_path / brand.DB_NAME))
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "run", run)
    try:
        assert cli._run(SimpleNamespace(backfill=False, backfill_extras=False, supervised=True)) == 0
        assert sizes and sizes[0] > 1_000_000, sizes
        assert _wal(tmp_path / brand.DB_NAME) == 0
        assert keep.execute("SELECT COUNT(*) FROM wal_rows").fetchone()[0] == 400
    finally:
        keep.close()
