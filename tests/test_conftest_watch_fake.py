"""The engine-run fake of tests/conftest.py (_run_watch) reaches nothing of the PC it runs on. watcher.run
under it builds the real replay fetcher (the built-in path of a user's engine) but starts no fetch thread and no Epic
keep-alive thread, takes no process snapshot and reads no stored Epic sign-in, so a test that uses the fake gives the
same result on any PC (a clean CI machine or a workstation with Rocket League running) and under load."""
from __future__ import annotations

import threading

from backpost import epic, opener, watcher

# The engine threads that would outlive a host check: the replay fetch (replay_fetch.ReplayFetcher.start) and the
# Epic keep-alive (epic.KeepAlive.start)
ENGINE_THREADS = ("backpost-replay-fetch", "backpost-epic-keepalive")


def test_watch_fake_starts_no_engine_thread_and_reaches_no_real_check(tmp_path, monkeypatch, capsys, support):
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)  # a user's engine, not playback
    reached = []
    # The real host probes, each recorded (with a harmless answer): the process list, which every Rocket League
    # check reads (the wait on a held game process cannot come: the autouse _fresh_rl_state opens no handle),
    # and the stored Epic sign-in, which signed_in, account and the keep-alive read
    monkeypatch.setattr(opener, "_processes", lambda: reached.append("process list") or [(4, 0, "system")])
    monkeypatch.setattr(epic, "tokens_path", lambda: reached.append("epic sign-in") or tmp_path / "no" / "epic.tokens")
    before = set(threading.enumerate())
    engine_threads, advanced = [], []

    def growth(n, folder):  # each turn of the watch loop, after the fetch and keep-alive start
        engine_threads.extend(t.name for t in threading.enumerate()
                              if t not in before and t.name in ENGINE_THREADS and t.is_alive())

    def setup(mp, events):
        real = watcher.advance_sessions
        mp.setattr(watcher, "advance_sessions", lambda cfg, con, **k: advanced.append(1) or real(cfg, con, **k))

    folder = tmp_path / "demos"
    folder.mkdir()
    events = support._run_watch(tmp_path, monkeypatch, folder, growth, setup)
    out = capsys.readouterr().out
    found = {"engine threads alive in the loop": sorted(set(engine_threads)), "real checks": sorted(set(reached))}
    assert found == {"engine threads alive in the loop": [], "real checks": []}, found
    # A user's run all the same: the live client came first, the fetcher was built (signed out: no stored sign-in),
    # and the loop advanced the Rocket League runs, which it does only with a fetcher (playback has none)
    assert events[0] == ("live",), events
    assert watcher.SIGNED_OUT_START in out.splitlines() and "replays: fetch not started" not in out, out
    assert advanced, "the loop took the playback path (no fetcher)"
