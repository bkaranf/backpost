"""Start housekeeping waits (backup.catch_up, _live_events_retention, the start's Launch.log read) and the idle
watch loop (its backoff, its poll's cost)."""
from __future__ import annotations

import os
import sys
import threading
import types
from pathlib import Path

import pytest

from backpost import backup, brand, db, opener, playback, replay_fetch, watcher
import backpost.__main__ as cli


class _Stop(Exception):
    pass


# Fixed file times for a steady wall clock (Watcher's `wall`): one long past, one far ahead of the real clock, so a
# test passes only when the watcher reads the injected clock.
_PAST_MTIME = 1_000_000_000.0
_FAR_MTIME = 4_000_000_000.0


# --- (a) Start housekeeping waits: catch_up and _live_events_retention ---------------------------------------------
def _setup_backup_start(monkeypatch, tmp_path):
    from backpost import config, frozen
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(frozen, "data_root", lambda *a: tmp_path)
    cfg = types.SimpleNamespace(backup=True, backup_dir=str(tmp_path / "bk"))
    monkeypatch.setattr(config, "load", lambda path, **k: cfg)
    return cfg


def test_catch_up_waits_after_task_registration_and_runs_once(monkeypatch, tmp_path):
    """backup.ensure_task waits TASK_REGISTER_DELAY_S (off second 0); backup.catch_up waits the remaining time up to
    CATCH_UP_DELAY_S and runs once after it."""
    _setup_backup_start(monkeypatch, tmp_path)
    order: list = []
    waited_with: list[float] = []
    wait_calls = 0
    entered_first = threading.Event()
    release_first = threading.Event()
    entered_second = threading.Event()
    release_second = threading.Event()
    done = threading.Event()

    class FakeStop:
        def wait(self, timeout=None):
            nonlocal wait_calls
            wait_calls += 1
            waited_with.append(timeout)
            order.append(("wait", timeout))
            if wait_calls == 1:
                entered_first.set()
                release_first.wait(5)
            else:
                entered_second.set()
                release_second.wait(5)
            return False

    monkeypatch.setattr(backup, "ensure_task", lambda exe: order.append(("task", exe)))
    monkeypatch.setattr(backup, "catch_up", lambda cfg, path: (order.append(("catch-up", Path(path))), done.set()))

    cli._register_backup_task(stop=FakeStop())
    assert entered_first.wait(5), "backup thread did not reach the task registration wait"
    assert order == [("wait", cli.TASK_REGISTER_DELAY_S)], order
    assert cli.START_CHECK_DELAY_S < cli.TASK_REGISTER_DELAY_S < watcher.RETENTION_DELAY_S
    assert cli.CATCH_UP_DELAY_S > cli.TASK_REGISTER_DELAY_S
    assert cli.CATCH_UP_DELAY_S != watcher.RETENTION_DELAY_S
    release_first.set()
    assert entered_second.wait(5), "backup thread did not reach the catch-up wait"
    remaining = cli.CATCH_UP_DELAY_S - cli.TASK_REGISTER_DELAY_S
    assert order == [("wait", cli.TASK_REGISTER_DELAY_S), ("task", Path(sys.executable)), ("wait", remaining)], order
    release_second.set()
    assert done.wait(5), "catch_up did not run after the wait"
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    assert [step[0] for step in order] == ["wait", "task", "wait", "catch-up"], order
    assert waited_with == [cli.TASK_REGISTER_DELAY_S, remaining]


def test_catch_up_skips_when_stopped_before_wait_ends(monkeypatch, tmp_path):
    """When the engine stops before TASK_REGISTER_DELAY_S ends, neither ensure_task nor catch_up runs;
    stopping after ensure_task still skips catch_up."""
    _setup_backup_start(monkeypatch, tmp_path)
    tasks: list = []
    caught: list = []
    monkeypatch.setattr(backup, "ensure_task", lambda exe: tasks.append(exe))
    monkeypatch.setattr(backup, "catch_up", lambda *a, **k: caught.append(a))

    stop = cli._register_backup_task()
    assert stop is not None
    stop.set()
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    assert tasks == [] and caught == [], (tasks, caught)

    task_ran = threading.Event()
    monkeypatch.setattr(cli, "TASK_REGISTER_DELAY_S", 0.0)
    monkeypatch.setattr(backup, "ensure_task", lambda exe: task_ran.set())
    stop2 = cli._register_backup_task()
    assert stop2 is not None
    assert task_ran.wait(5), "ensure_task did not run after task delay"
    stop2.set()
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    assert caught == [], caught


def test_unregister_task_waits_for_task_delay_without_waiting_for_catch_up(monkeypatch, tmp_path):
    """backup: false waits TASK_REGISTER_DELAY_S before unregistering the task, without waiting for CATCH_UP_DELAY_S."""
    from backpost import config, frozen
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(frozen, "data_root", lambda *a: tmp_path)
    monkeypatch.setattr(config, "load", lambda path, **k: types.SimpleNamespace(backup=False, backup_dir=str(tmp_path)))
    unregistered = threading.Event()
    waited: list = []

    class FakeStop:
        def wait(self, timeout=None):
            waited.append(timeout)
            return False

    monkeypatch.setattr(backup, "unregister_task", lambda: unregistered.set())
    cli._register_backup_task(stop=FakeStop())
    assert unregistered.wait(5)
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    assert waited == [cli.TASK_REGISTER_DELAY_S], waited


def test_retention_runs_once_after_delay_on_loop_thread(monkeypatch, tmp_path):
    """_live_events_retention does not run before RETENTION_DELAY_S, runs once after it on the loop's own
    connection, and never runs again on later turns. With no app (no window word: watch mode run by hand, the
    playback tool's --supervised engine) the compaction runs on the same turn, once."""
    con = db.connect(":memory:")
    now = [100.0]
    runs: list[tuple[float, object]] = []
    turns = [0]

    def poll_once(ts):
        turns[0] += 1
        if turns[0] > 5:
            raise _Stop()
        return []

    def sleep(secs):
        now[0] += 6.0

    fake_watcher = types.SimpleNamespace(
        poll_once=poll_once, notice=None, fetcher=None, last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    monkeypatch.setattr(watcher, "_live_events_retention", lambda c: runs.append((now[0], c)))
    monkeypatch.setattr(watcher, "_live_events_compact", lambda c: runs.append(("compact", now[0], c)))
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fake_watcher, 2.0, None, set(),
                          idle=idle, retention_delay=watcher.RETENTION_DELAY_S,
                          clock=lambda: now[0], sleep=sleep, rl_up=lambda: False)
        assert watcher.RETENTION_DELAY_S > cli.START_CHECK_DELAY_S
        assert len(runs) == 2, runs
        assert runs[0][0] >= 100.0 + watcher.RETENTION_DELAY_S
        assert runs[0][1] is con
        assert runs[1] == ("compact", runs[0][0], con)
    finally:
        con.close()


def test_retention_not_run_when_stopped_before_delay(monkeypatch, tmp_path):
    """When watch mode stops before RETENTION_DELAY_S passes, neither _live_events_retention nor the compaction
    runs."""
    con = db.connect(":memory:")
    now = [100.0]
    runs: list = []
    turns = [0]

    def poll_once(ts):
        turns[0] += 1
        if turns[0] > 2:
            raise _Stop()
        return []

    fake_watcher = types.SimpleNamespace(
        poll_once=poll_once, notice=None, fetcher=None, last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    monkeypatch.setattr(watcher, "_live_events_retention", lambda c: runs.append(now[0]))
    monkeypatch.setattr(watcher, "_live_events_compact", lambda c: runs.append(("compact", now[0])))
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fake_watcher, 2.0, None, set(),
                          idle=idle, retention_delay=watcher.RETENTION_DELAY_S,
                          clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + 2.0),
                          rl_up=lambda: False)
        assert runs == []
    finally:
        con.close()


def test_start_launch_log_read_waits_then_runs_once_from_the_loop(monkeypatch, tmp_path):
    """The start's Launch.log read (every log re-read and re-stored: the read cache lives in the process) is off the
    start: the loop starts it once LAUNCHLOG_DELAY_S after its own start, past the backup catch-up, on the loop's
    database, and never again on later turns (the read after each session close is its own)."""
    con = db.connect(str(tmp_path / brand.DB_NAME))
    now = [100.0]
    reads: list[tuple[float, str]] = []
    turns = [0]

    def poll_once(ts):
        turns[0] += 1
        if turns[0] > 12:
            raise _Stop()
        return []

    fake_watcher = types.SimpleNamespace(
        poll_once=poll_once, notice=None, fetcher=None, last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda path: reads.append((now[0], path)))
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fake_watcher, 2.0, None, set(), idle=idle,
                          launchlog_delay=watcher.LAUNCHLOG_DELAY_S, clock=lambda: now[0],
                          sleep=lambda s: now.__setitem__(0, now[0] + 10.0), rl_up=lambda: False)
    finally:
        con.close()
    assert watcher.LAUNCHLOG_DELAY_S > cli.CATCH_UP_DELAY_S
    assert [t for t, _ in reads] == [100.0 + watcher.LAUNCHLOG_DELAY_S], reads
    assert os.path.samefile(reads[0][1], tmp_path / brand.DB_NAME), reads


def test_idle_poll_builds_no_path_per_stored_replay(monkeypatch, tmp_path):
    """A poll with nothing new (every idle turn) skips each stored replay by its name and builds no Path per stored
    replay (one for the folder); a new replay is still handed out and stored under the same key as before."""
    import pathlib
    stored = [tmp_path / f"{i:032X}.replay" for i in range(40)]
    for path in stored:
        path.write_bytes(b"x")
    new = tmp_path / "NEW.replay"
    w = watcher.Watcher(tmp_path, {str(p) for p in stored}, wall=lambda: _FAR_MTIME)
    joins: list[tuple[str, str]] = []
    real = pathlib.PurePath.__truediv__
    monkeypatch.setattr(pathlib.PurePath, "__truediv__",
                        lambda self, key: (joins.append((str(self), key)), real(self, key))[1])
    assert w.poll_once(1.0) == []
    mine = [key for base, key in joins if base == str(tmp_path)]
    assert len(mine) <= 1, mine
    new.write_bytes(b"x")
    assert w.poll_once(2.0) == [new]
    assert str(new) in w.known and not w.pending


# --- (b) & (c) Watch loop idle backoff -----------------------------------------------------------------------------
def _run_loop_turns(monkeypatch, con, tmp_path, *, turns: int = 1, poll_seconds: float = 2.0,
                    idle_poll_seconds=None, rl_up=lambda: False, fetcher="idle", pending=None,
                    historical=None, ready_batches=None, notice=None, clock_step: float = 2.0):
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
    if fetcher == "idle":
        fetcher = types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None)
    now = [100.0]
    sleeps: list[float] = []
    count = [0]
    batches = list(ready_batches or [])

    def poll_once(ts):
        count[0] += 1
        if count[0] > turns:
            raise _Stop()
        return batches.pop(0) if batches else []

    fake_watcher = types.SimpleNamespace(
        poll_once=poll_once, notice=notice, fetcher=fetcher, last_arrival=None, known=set(),
        pending=dict(pending or {}), has_failed=lambda p: False, newest_of=lambda paths: set(),
        still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])

    def sleep(secs):
        sleeps.append(secs)
        now[0] += clock_step

    with pytest.raises(_Stop):
        watcher._loop(types.SimpleNamespace(), con, tmp_path, fake_watcher, poll_seconds, None, set(),
                      historical=historical, idle=idle, idle_poll_seconds=idle_poll_seconds,
                      clock=lambda: now[0], sleep=sleep, rl_up=rl_up)
    return sleeps


def test_loop_sleeps_long_when_game_closed_and_nothing_waits(monkeypatch, tmp_path):
    con = db.connect(":memory:")
    try:
        sleeps = _run_loop_turns(monkeypatch, con, tmp_path, turns=2, rl_up=lambda: False)
        assert sleeps == [watcher.IDLE_POLL_S, watcher.IDLE_POLL_S]
        assert watcher.IDLE_POLL_S == 10.0
    finally:
        con.close()


def test_loop_keeps_short_sleep_when_game_runs_or_unknown(monkeypatch, tmp_path):
    con = db.connect(":memory:")
    try:
        assert _run_loop_turns(monkeypatch, con, tmp_path, rl_up=lambda: True) == [2.0]
        assert _run_loop_turns(monkeypatch, con, tmp_path, rl_up=lambda: None) == [2.0]

        def boom():
            raise OSError("snapshot failed")

        assert _run_loop_turns(monkeypatch, con, tmp_path, rl_up=boom) == [2.0]
        # Default opener.rl_process_running() path with unreadable process list -> unknown -> short sleep
        opener._reset_rl_state()
        monkeypatch.setattr(opener, "_processes", lambda: [])
        assert _run_loop_turns(monkeypatch, con, tmp_path, rl_up=None) == [2.0]
        opener._reset_rl_state()
    finally:
        con.close()


def test_loop_keeps_short_sleep_on_pending_backlog_notice_and_sessions(monkeypatch, tmp_path):
    con = db.connect(":memory:")
    try:
        # 1. Pending replay file in watcher
        assert _run_loop_turns(monkeypatch, con, tmp_path, pending={"a.replay": (10, 1, 1.0)}) == [2.0]

        # 2. Backlog remaining after the poll turn's budget
        f1, f2 = tmp_path / "h1.replay", tmp_path / "h2.replay"
        f1.write_bytes(b"1")
        f2.write_bytes(b"2")
        monkeypatch.setattr(watcher, "_process_safely", lambda *a, **k: None)
        # Advance clock past the 2 s backlog budget during the first file so f2 stays in backlog
        t = [100.0]

        def ticking_clock():
            val = t[0]
            t[0] += 3.0
            return val

        monkeypatch.setattr(playback, "active", lambda: False)
        monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
        monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
        monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
        sleeps_backlog: list[float] = []
        calls = [0]

        def poll_backlog(ts):
            calls[0] += 1
            if calls[0] == 1:
                return [f1, f2]
            raise _Stop()

        fw = types.SimpleNamespace(
            poll_once=poll_backlog, notice=None,
            fetcher=types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None),
            last_arrival=None, known=set(), pending={},
            has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
        )
        idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: 100.0)
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fw, 2.0, None, set(),
                          historical={str(f1), str(f2)}, idle=idle,
                          clock=ticking_clock, sleep=sleeps_backlog.append, rl_up=lambda: False)
        assert sleeps_backlog == [2.0]

        # 3. Notice timer running
        notice = watcher.ReplayNotice(builtin=True, clock=lambda: 100.0, rl_running=lambda: False)
        notice._due["match-1"] = (99.0, "12:00")
        assert _run_loop_turns(monkeypatch, con, tmp_path, notice=notice) == [2.0]

        # 4. Fetcher closing / exiting
        closing_fetcher = types.SimpleNamespace(closing=lambda: True, exiting_session_id=lambda: None)
        assert _run_loop_turns(monkeypatch, con, tmp_path, fetcher=closing_fetcher) == [2.0]
        exiting_fetcher = types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: 7)
        assert _run_loop_turns(monkeypatch, con, tmp_path, fetcher=exiting_fetcher) == [2.0]

        # 5. Session in DB still fetching or analysing
        con.execute("INSERT INTO rl_sessions (id, started_at, state) "
                    "VALUES (1, '2026-11-13T10:00:00+00:00', 'fetching')")
        con.commit()
        assert _run_loop_turns(monkeypatch, con, tmp_path) == [2.0]
        con.execute("UPDATE rl_sessions SET state = 'analysing' WHERE id = 1")
        con.commit()
        assert _run_loop_turns(monkeypatch, con, tmp_path) == [2.0]
        # Ready with app_opened_at set -> idle again
        con.execute("UPDATE rl_sessions SET state = 'ready', app_opened_at = '2026-11-13T10:05:00+00:00' WHERE id = 1")
        con.commit()
        assert _run_loop_turns(monkeypatch, con, tmp_path) == [watcher.IDLE_POLL_S]
    finally:
        con.close()


def test_caller_poll_seconds_playback_replica_and_no_fetcher_cap_sleep(monkeypatch, tmp_path):
    """A caller passing poll_seconds never sleeps longer than that; playback, replica, and no-fetcher stay short."""
    con = db.connect(":memory:")
    try:
        # Caller-specified poll_seconds on _loop
        assert _run_loop_turns(monkeypatch, con, tmp_path, poll_seconds=0.5) == [0.5]
        assert _run_loop_turns(monkeypatch, con, tmp_path, poll_seconds=0.0) == [0.0]
        assert _run_loop_turns(monkeypatch, con, tmp_path, poll_seconds=5.0) == [5.0]
        # Explicit idle_poll_seconds capped to poll_seconds (as watcher.run does when poll_seconds is passed)
        assert _run_loop_turns(monkeypatch, con, tmp_path, poll_seconds=2.0, idle_poll_seconds=2.0) == [2.0]
        # No fetcher -> short sleep
        assert _run_loop_turns(monkeypatch, con, tmp_path, fetcher=None) == [2.0]
        # Playback -> short sleep
        monkeypatch.setattr(playback, "active", lambda: True)
        assert watcher._loop_sleep_s(con, types.SimpleNamespace(pending={}, notice=None), [],
                                     types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None),
                                     2.0, watcher.IDLE_POLL_S, rl_up=lambda: False) == 2.0
        monkeypatch.setattr(playback, "active", lambda: False)
        # Replica sandbox -> short sleep
        monkeypatch.setenv("BACKPOST_REPLICA", "1")
        assert watcher._loop_sleep_s(con, types.SimpleNamespace(pending={}, notice=None), [],
                                     types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None),
                                     2.0, watcher.IDLE_POLL_S, rl_up=lambda: False) == 2.0
    finally:
        con.close()


def test_run_caps_idle_sleep_when_caller_passes_poll_seconds(monkeypatch, tmp_path):
    """watcher.run passes idle_poll_seconds=IDLE_POLL_S by default, and caps it when poll_seconds is given."""
    monkeypatch.chdir(tmp_path)
    con = db.connect(":memory:")
    seen: list[tuple[float, float | None, float | None]] = []

    def fake_loop(cfg, c, folder, w, poll_seconds, panel, retry_newest, historical=None, idle=None,
                  *, idle_poll_seconds=None, retention_delay=None, **_kw):
        seen.append((poll_seconds, idle_poll_seconds, retention_delay))
        raise KeyboardInterrupt()

    monkeypatch.setattr(watcher, "_loop", fake_loop)
    monkeypatch.setattr(watcher, "_start_live", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_start_replay_fetch", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_start_epic_keepalive", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_start_repair", lambda *a, **k: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda *a, **k: None)
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda *a, **k: None)
    cfg = types.SimpleNamespace(data_dir=str(tmp_path), playlists=[11, 13], live=False)
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher.run(cfg, con, {}, folder=tmp_path)
        with pytest.raises(KeyboardInterrupt):
            watcher.run(cfg, con, {}, folder=tmp_path, poll_seconds=2.0)
        with pytest.raises(KeyboardInterrupt):
            watcher.run(cfg, con, {}, folder=tmp_path, poll_seconds=0.5)
        assert seen == [
            (watcher.DEFAULT_POLL_S, watcher.IDLE_POLL_S, watcher.RETENTION_DELAY_S),
            (2.0, 2.0, watcher.RETENTION_DELAY_S),
            (0.5, 0.5, watcher.RETENTION_DELAY_S),
        ], seen
    finally:
        con.close()


def test_an_engine_stop_takes_the_status_of_a_closing_run_along(monkeypatch, tmp_path):
    """The owner's approved plan for the match strip: "Delete it on completion", and the page never shows work that no
    engine does. A turn of the fetch thread that ends after the stop, its first one too, is no exception."""
    from backpost import replay_progress
    monkeypatch.chdir(tmp_path)
    con = db.connect(":memory:")
    tracker = replay_progress.TRACKER
    left = []

    def files():
        assert tracker.flush(), "the status was not written within 5 s"
        return list(replay_progress.folder().iterdir())

    def fake_loop(*_a, **_k):
        tracker.begin(1, "2026-12-18T19:20:00+00:00", exit_ago=0.0)
        left.append(len(files()))
        raise KeyboardInterrupt()

    fetcher = types.SimpleNamespace(stop=lambda: tracker.begin(2, "2026-12-18T21:20:00+00:00", exit_ago=0.0))
    monkeypatch.setattr(watcher, "_loop", fake_loop)
    monkeypatch.setattr(watcher, "_start_replay_fetch", lambda *a, **k: fetcher)
    for start in ("_start_live", "_start_epic_keepalive", "_start_repair"):
        monkeypatch.setattr(watcher, start, lambda *a, **k: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda *a, **k: None)
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda *a, **k: None)
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher.run(types.SimpleNamespace(data_dir=str(tmp_path), playlists=[11, 13], live=False), con, {}, folder=tmp_path)
        assert left == [1] and files() == []
        tracker.begin(3, "2026-12-18T22:20:00+00:00", exit_ago=0.0)
        tracker.discard_all()
        tracker.begin(3, "2026-12-18T22:20:00+00:00")
        assert files() == [], "the fetch thread brought a status back"
    finally:
        tracker.discard_all()
        con.close()


def test_sleep_interruptible_chunks_and_stops_early(monkeypatch):
    """_sleep_interruptible splits a 10 s sleep into <= SLEEP_CHUNK_S steps and stops on KeyboardInterrupt."""
    chunks: list[float] = []

    def fake_sleep(secs):
        chunks.append(secs)
        if len(chunks) == 2:
            raise KeyboardInterrupt()

    monkeypatch.setattr(watcher.time, "sleep", fake_sleep)
    with pytest.raises(KeyboardInterrupt):
        watcher._sleep_interruptible(watcher.IDLE_POLL_S)
    assert chunks == [watcher.SLEEP_CHUNK_S, watcher.SLEEP_CHUNK_S]
    assert sum(chunks) < watcher.IDLE_POLL_S


def test_manual_copy_and_growing_file_drop_to_short_sleep_then_recover(monkeypatch, tmp_path):
    """A manual .replay copied in while RL is closed drops from IDLE_POLL_S to 2 s while growing/settling,
    then returns to IDLE_POLL_S once processed."""
    con = db.connect(":memory:")
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "can_open_exclusive", lambda p: True)
    processed: list[str] = []
    monkeypatch.setattr(
        watcher, "_process_watched",
        lambda cfg, c, path, w, **k: (processed.append(path.name), types.SimpleNamespace(report_path=None))[1],
    )
    # first_sight_age=60 so a freshly copied file enters watcher.pending and must settle for stable_seconds. The
    # wall clock is steady: each write gets the fixed mtime the wall clock reads, so the file's age is 0 s.
    w = watcher.Watcher(tmp_path, set(), stable_seconds=3.0, poll_seconds=2.0, first_sight_age=60.0,
                        wall=lambda: _PAST_MTIME)
    w.fetcher = types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None, wrote=lambda n: False)
    replay = tmp_path / "manual.replay"
    now = [100.0]
    sleeps: list[float] = []
    turn = [0]

    def write(data: bytes) -> None:
        replay.write_bytes(data)
        os.utime(replay, (_PAST_MTIME, _PAST_MTIME))

    def sleep(secs):
        sleeps.append(secs)
        now[0] += secs
        turn[0] += 1
        if turn[0] == 1:
            write(b"part1")  # appears while game is closed (mid long sleep)
        elif turn[0] == 2:
            write(b"part1-growing")  # still growing on next poll
        elif turn[0] >= 5:
            raise _Stop()

    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, w, 2.0, None, set(),
                          idle=idle, clock=lambda: now[0], sleep=sleep, rl_up=lambda: False)
        # Turn 1: empty -> 10 s; Turn 2: first sight -> 2 s; Turn 3: grew -> 2 s; Turn 4: 2 s < 3 s -> 2 s;
        # Turn 5: settled & processed -> 10 s
        assert sleeps == [watcher.IDLE_POLL_S, 2.0, 2.0, 2.0, watcher.IDLE_POLL_S], sleeps
        assert processed == ["manual.replay"]
    finally:
        con.close()


def test_failed_file_waiting_for_retry_keeps_short_sleep(monkeypatch, tmp_path):
    """A replay whose first attempt fails (watcher.on_failure -> pending[key]=None) keeps 2 s sleep until retried."""
    con = db.connect(":memory:")
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "can_open_exclusive", lambda p: True)
    replay = tmp_path / "retry.replay"
    replay.write_bytes(b"data")
    # Quiet at first sight on a steady wall clock: the file's mtime is fixed far ahead of the real clock and the
    # watcher's wall clock reads 60 s past it, so the real time never decides the file's age.
    os.utime(replay, (_FAR_MTIME, _FAR_MTIME))
    attempts = [0]

    def fake_process(cfg, c, path, w, **k):
        attempts[0] += 1
        if attempts[0] == 1:
            w.on_failure(path, now[0])
            return None
        return types.SimpleNamespace(report_path=None)

    monkeypatch.setattr(watcher, "_process_watched", fake_process)
    w = watcher.Watcher(tmp_path, set(), stable_seconds=3.0, poll_seconds=2.0, first_sight_age=1.0,
                        wall=lambda: _FAR_MTIME + 60.0)
    w.fetcher = types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None, wrote=lambda n: False)
    now = [100.0]
    sleeps: list[float] = []

    def sleep(secs):
        sleeps.append(secs)
        now[0] += secs
        if len(sleeps) >= 5:
            raise _Stop()

    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: False, clock=lambda: now[0])
    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, w, 2.0, None, set(),
                          idle=idle, clock=lambda: now[0], sleep=sleep, rl_up=lambda: False)
        # Turn 1: immediate ready -> fail -> pending={key: None} -> 2 s
        # Turn 2: re-measured -> 2 s; Turn 3: 2 s < 3 s -> 2 s; Turn 4: 4 s >= 3 s -> retry succeeds -> 10 s
        assert sleeps == [2.0, 2.0, 2.0, watcher.IDLE_POLL_S, watcher.IDLE_POLL_S], sleeps
        assert attempts == [2]
    finally:
        con.close()


def test_game_close_pipeline_and_start_mid_long_sleep(monkeypatch, tmp_path):
    """Closing RL keeps 2 s through exiting -> fetching -> analysing -> ready(unopened) until opened,
    and RL starting mid long sleep immediately drops back to 2 s on the next turn."""
    con = db.connect(":memory:")
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
    rl_state = [True]
    exiting = [None]
    fetcher = types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: exiting[0])
    now = [100.0]
    sleeps: list[float] = []
    step = [0]

    def poll_once(ts):
        step[0] += 1
        if step[0] == 1:
            rl_state[0] = True  # playing
        elif step[0] == 2:
            rl_state[0] = False  # closed, inside debounce
            exiting[0] = 1
        elif step[0] == 3:
            exiting[0] = None  # close fetch started
            con.execute("INSERT INTO rl_sessions (id, started_at, state) "
                        "VALUES (1, '2026-11-13T10:00:00+00:00', 'fetching')")
            con.commit()
        elif step[0] == 4:
            con.execute("UPDATE rl_sessions SET state = 'analysing' WHERE id = 1")
            con.commit()
        elif step[0] == 5:
            con.execute("UPDATE rl_sessions SET state = 'ready', app_opened_at = NULL WHERE id = 1")
            con.commit()
        elif step[0] == 6:
            con.execute("UPDATE rl_sessions SET app_opened_at = '2026-11-13T10:05:00+00:00' WHERE id = 1")
            con.commit()
        elif step[0] == 7:
            rl_state[0] = True  # RL starts mid long sleep
        else:
            raise _Stop()
        return []

    fw = types.SimpleNamespace(
        poll_once=poll_once, notice=None, fetcher=fetcher, last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: rl_state[0], clock=lambda: now[0])

    def sleep(secs):
        sleeps.append(secs)
        now[0] += secs

    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fw, 2.0, None, set(),
                          idle=idle, clock=lambda: now[0], sleep=sleep, rl_up=lambda: rl_state[0])
        assert sleeps == [2.0, 2.0, 2.0, 2.0, 2.0, watcher.IDLE_POLL_S, 2.0], sleeps
    finally:
        con.close()


def test_idle_checkpoint_and_journal_midnight_under_long_sleep(monkeypatch, tmp_path):
    """IdleCheckpoint still fires once after IDLE_CHECKPOINT_AFTER_S during long sleep, and _journal_day
    crossing midnight while RL is closed stays in long sleep."""
    from datetime import datetime, timezone
    from backpost import journal

    con = db.connect(":memory:")
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    checkpoints: list[str] = []
    monkeypatch.setattr(db, "checkpoint_truncate", lambda c, why: checkpoints.append(why))
    monkeypatch.setattr(opener, "rl_running", lambda: False)
    monkeypatch.setattr(opener, "rl_last_unknown", lambda: False)

    # Journal tracker clock crosses midnight while RL is closed
    wall = [datetime(2026, 11, 13, 23, 59, 55, tzinfo=timezone.utc)]
    tracker = journal.Tracker(str(tmp_path / "j.db"), clock=lambda: wall[0])
    rl_state = [True]
    now = [100.0]
    sleeps: list[float] = []
    turn = [0]

    def poll_once(ts):
        turn[0] += 1
        if turn[0] == 2:
            rl_state[0] = False  # RL closed on turn 2
        elif turn[0] >= 18:
            raise _Stop()
        return []

    fw = types.SimpleNamespace(
        poll_once=poll_once, notice=None, journal=tracker,
        fetcher=types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None),
        last_arrival=None, known=set(), pending={},
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True,
    )
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: rl_state[0], clock=lambda: now[0])

    def sleep(secs):
        sleeps.append(secs)
        now[0] += secs
        wall[0] = datetime.fromtimestamp(wall[0].timestamp() + secs, tz=timezone.utc)

    try:
        with pytest.raises(_Stop):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, fw, 2.0, None, set(),
                          idle=idle, clock=lambda: now[0], sleep=sleep, rl_up=lambda: rl_state[0])
        assert sleeps[0] == 2.0
        assert all(s == watcher.IDLE_POLL_S for s in sleeps[1:]), sleeps
        assert checkpoints == ["idle"]  # fired once after IDLE_CHECKPOINT_AFTER_S (120 s), never twice
        assert wall[0].day == 14  # crossed midnight
    finally:
        con.close()
