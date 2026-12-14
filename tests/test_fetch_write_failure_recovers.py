"""A failed run write on the replay fetch thread is tried again, so the Session page never stays on "Downloading
replays" until the next engine start. Two writes: the close (at the Rocket League exit the run goes 'playing' ->
'fetching'; a run left open by a stopped engine ends at its last activity) and the release (after the close fetch,
'fetching' -> 'analysing'). The tries are bounded: a write that keeps failing never keeps the engine busy, and the
release is tried again without a fetch (no extra Epic or PsyNet call).

The real ReplayFetcher.tick on a fake clock, with Rocket League as a flag; the fetch itself is only counted (no Epic,
no PsyNet, no network). The database is real. The commit after the run write fails with sqlite's "database is locked"
(no real lock), `fails` times in a row. The fetcher gets the database path as the app does, so each write opens its
own connection ("own"), or one shared connection ("shared"), on which no transaction may stay open after the failure.
The rows are read through a separate connection: only what was committed counts."""
import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pytest

from backpost import brand, db, replay_fetch

WALL_START = datetime(2026, 12, 1, 20, 0, 0, tzinfo=timezone.utc)  # the wall time at fake clock 0 s
EXIT = 20.0  # Rocket League closes (fake clock, s)
END = EXIT + replay_fetch.CLOSE_RETRY_AT_S[-1] + 40.0  # past the last close retry: a stuck run stays stuck
LONG = 600.0  # a write that keeps failing, watched this long (s)
LOCKED = "replays: session error OperationalError: database is locked"
CLOSE_WRITE = "SET ended_at = ?, state = 'fetching'"
RELEASE_WRITE = "SET state = 'analysing'"
ALWAYS = 10 ** 6


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _failing_connection(w):
    class Failing(sqlite3.Connection):
        """A real connection; the commit after a statement holding w.fail raises sqlite's lock error, w.fails times."""
        armed = False

        def execute(self, sql, *args):
            if w.fail and w.fail in sql:
                w.tries.append(w.now)
                if w.fails > 0:
                    w.fails, self.armed = w.fails - 1, True
            return super().execute(sql, *args)

        def commit(self):
            if self.armed:
                self.armed = False
                w.failed_at = w.now if w.failed_at is None else w.failed_at
                raise sqlite3.OperationalError("database is locked")
            super().commit()

    return Failing


def _world(tmp_path, monkeypatch, *, shared=False, left_open=False, fail=None, fails=0):
    w = types.SimpleNamespace(now=0.0, rl=not left_open, fail=fail, fails=fails, tries=[], failed_at=None,
                              open_after=None, fetches=[], fetch_fails=False, checks=[], lines=[], exits=[],
                              created=WALL_START.timestamp(), path=tmp_path / brand.DB_NAME, con=None)
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    monkeypatch.setattr(replay_fetch, "_wall", lambda: _iso(WALL_START + timedelta(seconds=w.now)))
    seed = db.connect(w.path)
    if left_open:  # an engine stopped mid-run left its run 'playing'
        seed.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                     (_iso(WALL_START - timedelta(hours=1)),))
        seed.commit()
    seed.close()
    factory = _failing_connection(w)
    if shared:
        w.con = target = sqlite3.connect(str(w.path), factory=factory)
    else:
        monkeypatch.setattr(db, "connect", lambda path, timeout=5.0, **_: sqlite3.connect(
            str(path), timeout=timeout, factory=factory))
        target = str(w.path)
    demos = tmp_path / "demos"
    demos.mkdir()
    f = w.f = replay_fetch.ReplayFetcher(types.SimpleNamespace(data_dir=None), demos, target, log=w.lines.append,
                                         clock=lambda: w.now)

    def rl_running():
        w.checks.append(w.now)
        return w.rl

    f.rl_running = rl_running
    f.rl_started = lambda: w.created
    f.on_exit = lambda sid: w.exits.append(w.now)

    def fetch_once():
        w.fetches.append(w.now)
        if w.fetch_fails:  # PsyNet's history failed: the close retries at CLOSE_RETRY_AT_S
            f._failed, f.last_count, f.last_error = True, 0, "history: OSError"
            return 0
        f.last_count, f.last_error = 0, None
        return 0

    f._fetch_once = fetch_once
    return w


def _run(w, until, step=0.5):
    while w.now < until:
        w.now += step
        w.f.tick(w.now)
        if w.con is not None and w.failed_at is not None and w.open_after is None:
            w.open_after = w.con.in_transaction


def _rows(w):
    con = sqlite3.connect(str(w.path))
    try:
        return con.execute("SELECT id, started_at, ended_at, state FROM rl_sessions ORDER BY id").fetchall()
    finally:
        con.close()


def _play_then_close(w, until):
    _run(w, EXIT)  # Rocket League runs: its run opens
    assert [r[3] for r in _rows(w)] == ["playing"], _rows(w)
    w.rl = False
    _run(w, until)


def _relaunch(w, at):
    w.created = (WALL_START + timedelta(seconds=at)).timestamp()
    w.rl = True


@pytest.mark.parametrize("fails", [1, 2], ids=["once", "twice"])
@pytest.mark.parametrize("shared", [False, True], ids=["own", "shared"])
@pytest.mark.parametrize("write", ["close", "left open", "release"])
def test_a_failed_run_write_is_tried_again(tmp_path, monkeypatch, write, shared, fails):
    w = _world(tmp_path, monkeypatch, shared=shared, left_open=write == "left open",
               fail=RELEASE_WRITE if write == "release" else CLOSE_WRITE, fails=fails)
    try:
        if write == "left open":
            _run(w, END)
        else:
            _play_then_close(w, END)
        rows = _rows(w)
        assert w.failed_at is not None and w.fails == 0, "the run write never failed"
        assert len(w.tries) == fails + 1, ("one try per failure, then the one that holds", w.tries)
        assert [r[3] for r in rows] == ["analysing"], ("a failed write left the run stuck", write, rows)
        assert w.lines.count(LOCKED) == 1, w.lines
        assert not replay_fetch.CLOSING and not w.f._closing, (replay_fetch.CLOSING, w.f._closing)
        assert w.f.closing() is False
        # One close fetch, as without a failure: no try of either write makes an extra Epic or PsyNet call
        assert len(w.fetches) == 1, (w.fetches, w.tries)
        (sid, started, ended, _state), = rows
        if write == "close":  # the run ends at the exit seen, not at the try after the failure
            assert ended == _iso(WALL_START + timedelta(seconds=w.exits[0])), (ended, w.exits)
            assert w.fetches == [w.tries[-1]], ("the close fetch runs at the try that holds", w.fetches, w.tries)
        elif write == "left open":  # it ends at its last activity and is owed its gap cover
            assert ended == started, rows
            con = sqlite3.connect(str(w.path))
            mark = con.execute("SELECT value FROM meta WHERE key = ?", (replay_fetch.GAP_OWED_KEY.format(sid),))
            assert mark.fetchone() == (_iso(WALL_START),)
            con.close()
            assert w.fetches == [w.tries[-1]], ("the close fetch runs at the try that holds", w.fetches, w.tries)
        else:  # after the close fetch, the write alone again, one debounce later each
            assert w.fetches[0] <= w.failed_at, (w.fetches, w.failed_at)
            gaps = [b - a for a, b in zip(w.tries, w.tries[1:])]
            assert all(g <= replay_fetch.RL_CLOSE_DEBOUNCE_S + 1.0 for g in gaps), w.tries
        if shared:
            assert w.open_after is False, "the failed write left a transaction open on the shared connection"
    finally:
        if w.con is not None:
            w.con.close()


def test_a_close_write_that_keeps_failing_stops_and_the_next_launch_closes_the_run(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, fail=CLOSE_WRITE, fails=ALWAYS)
    _play_then_close(w, EXIT + LONG)
    assert len(w.tries) == replay_fetch.CLOSE_TRIES, w.tries
    assert w.lines.count(LOCKED) == 1, w.lines
    # The close fetch still runs once, at the last try, as when the one write failed before: the replays come
    assert w.fetches == [w.tries[-1]] and not replay_fetch.CLOSING, (w.fetches, w.tries, replay_fetch.CLOSING)
    assert w.f.closing() is False, "a run left open keeps the watcher's close wait on"
    last_minute = [t for t in w.checks if t > w.now - 60.0]
    assert len(last_minute) <= 60.0 / replay_fetch.RL_CHECK_S + 1, "the Rocket League check stays on its fast pace"
    assert [r[3] for r in _rows(w)] == ["playing"], _rows(w)
    w.fails = 0  # the database is writable again: the next launch closes the old run, which stays its own
    _relaunch(w, w.now)
    _run(w, w.now + 30.0)
    w.rl = False
    _run(w, w.now + 30.0)
    rows = _rows(w)
    assert [r[3] for r in rows] == ["analysing", "analysing"], rows
    assert rows[0][2] == rows[0][1], "the old run ends at its last activity, not at the next run's end"


def test_a_release_write_that_keeps_failing_stops_and_the_next_timer_fetch_releases(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, fail=RELEASE_WRITE, fails=ALWAYS)
    _play_then_close(w, EXIT + LONG)
    assert len(w.tries) == replay_fetch.CLOSE_TRIES, w.tries
    assert len(w.fetches) == 1, ("a try of the write alone makes no fetch", w.fetches)
    assert w.lines.count(LOCKED) == 1, w.lines
    assert [r[3] for r in _rows(w)] == ["fetching"], _rows(w)
    w.fails = 0
    w.fetch_fails = True  # that fetch fails too: it is one fetch, not the close's retries again
    w.f._next_timer = w.now + 1.0  # the next timed fetch (45 to 60 min) runs, and it releases the run
    _run(w, w.now + 30.0)
    assert [r[3] for r in _rows(w)] == ["analysing"], _rows(w)
    assert len(w.fetches) == 2 and not replay_fetch.CLOSING, (w.fetches, replay_fetch.CLOSING)


def test_a_release_write_failed_after_the_last_close_retry_is_tried_again(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, fail=RELEASE_WRITE, fails=1)
    w.fetch_fails = True  # every close fetch fails: the close gives up after its last retry, then releases
    _play_then_close(w, END + 60.0)
    assert len(w.fetches) == replay_fetch.CLOSE_TRIES, w.fetches
    assert w.failed_at == w.fetches[-1], ("the release after the last close try fails", w.failed_at, w.fetches)
    assert len(w.tries) == 2 and w.tries[1] - w.tries[0] <= replay_fetch.RL_CLOSE_DEBOUNCE_S + 1.0, w.tries
    assert [r[3] for r in _rows(w)] == ["analysing"], _rows(w)
    assert w.lines.count(LOCKED) == 1, w.lines
    assert len([line for line in w.lines if "close fetch gave up" in line]) == 1, w.lines
    assert not replay_fetch.CLOSING and not w.f._closing


@pytest.mark.parametrize("fails", [1, ALWAYS], ids=["once", "always"])
def test_a_release_write_failed_at_a_relaunch_is_tried_again_while_the_game_runs(tmp_path, monkeypatch, fails):
    w = _world(tmp_path, monkeypatch, fail=RELEASE_WRITE, fails=fails)
    w.fetch_fails = True  # the close fetch fails: its retry is pending when Rocket League starts again
    _play_then_close(w, EXIT + 8.0)
    assert len(w.fetches) == 1 and w.f._close_retry_at is not None, w.fetches
    _relaunch(w, w.now)
    _run(w, w.now + LONG)
    rows = _rows(w)
    assert len(w.fetches) == 1, ("no fetch while Rocket League runs", w.fetches)
    assert [r[3] for r in rows] == ["analysing" if fails == 1 else "fetching", "playing"], rows
    assert len(w.tries) == (2 if fails == 1 else replay_fetch.CLOSE_TRIES), w.tries
    assert w.lines.count(LOCKED) == 1, w.lines
    w.fails, w.fetch_fails = 0, False
    w.rl = False  # the next close releases what is left; no run is closed twice
    _run(w, w.now + 30.0)
    after = _rows(w)
    assert [r[3] for r in after] == ["analysing", "analysing"], after
    assert after[0][2] == rows[0][2] == _iso(WALL_START + timedelta(seconds=w.exits[0])), (after, w.exits)
    assert not replay_fetch.CLOSING and not w.f._closing


def test_a_release_write_is_not_tried_again_during_a_match(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, fail=RELEASE_WRITE, fails=1)
    w.fetch_fails = True  # the close fetch fails: its retry is pending when Rocket League starts again
    _play_then_close(w, EXIT + 8.0)
    _relaunch(w, w.now)
    _run(w, w.now + 1.0)
    assert len(w.tries) == 1 and w.f._release_at is not None, ("the release at the relaunch fails", w.tries)
    in_match = [True]
    w.f.in_match = lambda: in_match[0]
    _run(w, w.now + 60.0)
    assert len(w.tries) == 1, ("no run write during a match", w.tries)
    in_match[0] = False  # the match is over: the try waits no longer
    _run(w, w.now + 1.0)
    assert len(w.tries) == 2 and [r[3] for r in _rows(w)] == ["analysing", "playing"], (w.tries, _rows(w))
    assert len(w.fetches) == 1 and not replay_fetch.CLOSING, (w.fetches, replay_fetch.CLOSING)


def test_a_relaunch_between_close_write_tries_keeps_one_run(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, fail=CLOSE_WRITE, fails=ALWAYS)
    _play_then_close(w, EXIT + 10.0)
    assert 2 <= len(w.tries) < replay_fetch.CLOSE_TRIES and not w.fetches, (w.tries, w.fetches)
    w.fails = 0
    _relaunch(w, w.now)  # back before the tries ran out: the same run goes on, as inside the close debounce
    _run(w, w.now + 30.0)
    w.rl = False
    _run(w, w.now + 30.0)
    rows = _rows(w)
    assert [r[3] for r in rows] == ["analysing"], rows
    assert len(w.exits) == 2 and rows[0][2] == _iso(WALL_START + timedelta(seconds=w.exits[1])), (rows, w.exits)
    assert len(w.fetches) == 1 and not replay_fetch.CLOSING, (w.fetches, replay_fetch.CLOSING)
