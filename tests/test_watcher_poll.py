"""Tests of the watcher poll and the app shell supervisor."""
import pytest

from backpost import brand


# --- watcher poll and shell (was test_watcher_poll_and_shell.py) ---
# Covers backpost app, app
# ", app_engine, backfill, config, db, live, lock, opener, output, overlay, pipeline, replay, report, watcher; moved from test_watcher.py:4-965.
# Ported assertion group: watcher_returns_stable_unknown_closed_files_once.
def test_watcher_returns_stable_unknown_closed_files_once(tmp_path, monkeypatch, capsys, support):
    import os
    from backpost import backfill, config, db, lock, pipeline, replay, watcher
    from backpost.watcher import Watcher
    a = tmp_path / "a.replay"
    b = tmp_path / "b.replay"
    c = tmp_path / "c.replay"
    z = tmp_path / "z.replay"
    z.write_bytes(b"")  # 0 bytes: never returned, however long it stays
    c.write_bytes(b"x" * 50)
    known = {str(c)}
    w = Watcher(tmp_path, known, stable_seconds=3.0, poll_seconds=2.0)

    def names(result):
        return sorted(p.name for p in result)

    t0 = 1000.0
    a.write_bytes(b"x" * 100)
    held = open(b, "ab")
    try:
        held.write(b"y" * 100)
        held.flush()

        assert names(w.poll_once(t0)) == []
        with open(a, "ab") as f:
            f.write(b"x" * 100)  # grows to 200 bytes
        assert names(w.poll_once(t0 + 3)) == []  # size changed
        assert names(w.poll_once(t0 + 5)) == []  # only 2 s since last change
        assert names(w.poll_once(t0 + 9)) == ["a.replay"]  # stable; b still open
        assert str(a) in known
        assert names(w.poll_once(t0 + 12)) == []  # returned only once; b still open
    finally:
        held.close()

    assert names(w.poll_once(t0 + 15)) == ["b.replay"]  # closed and stable
    assert str(b) in known
    assert names(w.poll_once(t0 + 18)) == []  # nothing returned twice; c never

    # one retry: first failure re-queues a, it must become stable again
    assert w.on_failure(a, t0 + 18) is True
    assert names(w.poll_once(t0 + 20)) == []  # only 2 s since the failure
    assert names(w.poll_once(t0 + 24)) == ["a.replay"]  # stable again
    # second failure: not re-queued
    assert w.on_failure(a, t0 + 24) is False
    assert names(w.poll_once(t0 + 27)) == []
    assert names(w.poll_once(t0 + 30)) == []
    assert names(w.poll_once(t0 + 60)) == []  # z (0 bytes) never returned

    # a .replay the ReplayFetcher renamed into the folder (it records the names it wrote; the
    # watcher asks it via `fetcher.wrote(name)`) is returned on the poll that first sees it, no settle wait.
    # A plain new file (a local Rocket League autosave) still waits stable_seconds.
    fetched_dir = tmp_path / "fetched"
    fetched_dir.mkdir()
    wf = Watcher(fetched_dir, set(), stable_seconds=3.0, poll_seconds=2.0)
    wrote = {"GUIDA.replay"}
    wf.fetcher = type("FakeFetcher", (), {"wrote": staticmethod(lambda name: name in wrote)})()
    (fetched_dir / "GUIDA.replay").write_bytes(b"x" * 100)  # just renamed: mtime age < first_sight_age
    (fetched_dir / "local.replay").write_bytes(b"x" * 100)
    assert names(wf.poll_once(t0)) == ["GUIDA.replay"]
    assert names(wf.poll_once(t0 + 2)) == []  # the autosave: only 2 s settled
    assert names(wf.poll_once(t0 + 3)) == ["local.replay"]
    assert names(wf.poll_once(t0 + 5)) == []  # each returned once

    # The newest of a batch by mtime gets the debrief summary (no toast any more)
    batch = []
    for i, n in enumerate(["p.replay", "q.replay", "r.replay"]):
        p = tmp_path / "batch" / n
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b"x" * 10)
        os.utime(p, (t0 + i * 10, [t0 + 10, t0 + 30, t0 + 20][i]))
        batch.append(p)
    assert w.newest_of(batch) == {batch[1]}  # q is newest
    assert w.newest_of([]) == set()

    # Single-instance lock
    lock_path = str(tmp_path / lock.LOCK_FILE)
    h1 = lock.acquire(lock_path)
    assert h1 is not None
    try:
        assert lock.acquire(lock_path) is None  # held
    finally:
        lock.release(h1)
    h2 = lock.acquire(lock_path)
    assert h2 is not None  # free again after release
    lock.release(h2)

    # After a game is processed nothing opens, overlay on or off
    # (no browser call, no "auto" request); the debrief message still reaches the overlay (no classic
    # summary, no post_summary)
    import queue
    from types import SimpleNamespace
    from backpost import opener, overlay
    # The open requests name
    # games by id; r1 is the game played last (Ctrl+Shift+R below), in work/backpost.db beside work/reports
    work = tmp_path / "work"
    (work / "reports").mkdir(parents=True)
    work_con = db.connect(work / brand.DB_NAME)
    r2 = support._add_game(work_con, "2026-10-05 18-00-00", path=str(work / "r2.replay"))
    r1 = support._add_game(work_con, "2026-10-05 19-00-00", path=str(work / "r1.replay"))
    work_con.close()
    d1 = tmp_path / "d1.json"
    d1.write_text("{}", encoding="utf-8")
    browser = []
    monkeypatch.setattr(os, "startfile", browser.append, raising=False)
    for overlay_on in (True, False):
        demos = tmp_path / f"demos_{overlay_on}"
        demos.mkdir()
        early = []
        fake = SimpleNamespace(q=queue.Queue())

        def setup(mp, events, fake=fake, overlay_on=overlay_on, early=early):
            mp.setattr(overlay, "start", lambda cfg: fake if overlay_on else None)
            mp.setattr(opener, "rl_running", lambda: True)
            mp.setattr(opener, "rl_running_strict", lambda: True)  # the fetcher's probe, same answer
            mp.setattr(watcher, "_start_live", lambda *a, **k: SimpleNamespace(
                connected=False, shutdown=lambda: None, overlay_phase=lambda: "menu",
                freeplay_snapshot=lambda: None))

            def processed(cfg, con, path, w, enqueue=None, on_early=None):
                result = pipeline.GameResult(1, True, "", debrief_path=d1)
                if on_early is not None:
                    early.append(path.name)
                    on_early(result)  # the early report
                return result
            mp.setattr(watcher, "_process_watched", processed)

        def growth(n, f):
            if n == 1:
                (f / "fresh.replay").write_bytes(b"z" * 10)
        support._run_watch(tmp_path, monkeypatch, demos, growth, setup=setup)
        messages = []
        while not fake.q.empty():
            messages.append(fake.q.get_nowait())
        assert early and browser == [] and all(m[0] != "auto" for m in messages), (early, browser, messages)
        debriefs = [m for m in messages if m[0] == "debrief"]
        assert debriefs == ([("debrief", str(d1), 1)] * 2 if overlay_on else []), messages  # early and final
        assert not any(m[0] == "summary" for m in messages), messages
    assert not any(hasattr(m, n) for m, n in ((opener, "Opener"), (opener, "deliver"),
                                              (overlay, "next_auto_request")))
    old_cfg = tmp_path / "old_config.yaml"
    old_cfg.write_text('player_ids: ["Epic:me"]\nreport_open: false\n', encoding="utf-8")
    assert not hasattr(config.load(old_cfg), "report_open")  # an old config.yaml with the removed key loads
    # was case: watcher_returns_stable_unknown_closed_files_once_part2

    # No HTML outside the Backpost app. No report window module, no browser fallback, no toast
    # browser open, no report-window bookkeeping in the opener
    import importlib.util
    import subprocess
    import webbrowser
    from backpost import app, app_signal
    assert importlib.util.find_spec("backpost.reportwin") is None
    assert importlib.util.find_spec("backpost.output") is None  # the coach console output left (no browser open)
    assert not any(hasattr(m, n) for m, n in (
        (overlay, "next_browser_fallback"), (overlay.Overlay, "_open_window"),
        (overlay.Overlay, "_browser_fallback_step"), (opener, "newest_report"),
        (opener, "register_report_window"), (opener, "unregister_report_window")))

    # Ctrl+Shift+R and an ("open", path) request reach the Backpost app over its single-instance pipe
    # (assumed seam: backpost.app_signal.signal_open(path) -> bool, True when the app took the request, looked up on
    # the module at call time) only once the phase gate allows (never live play or a countdown; unknown phase
    # only while Rocket League is not in front); the newest request wins, once. No app answering: nothing
    # opens, one line "report: Backpost app not running", the request is dropped and nothing raises.
    sent, answer, spawned, browsed = [], [True], [], []

    def signal_open(path, *args, **kwargs):
        sent.append(str(path))  # the game id, never a file
        if answer[0] is None:
            raise OSError("pipe broken")  # the overlay thread survives a seam that raises
        # Pinned seam: signal_open records why in module-level app_signal.last_signal_reason
        monkeypatch.setattr(app_signal, "last_signal_reason", "delivered" if answer[0] else "no_app", raising=False)
        return answer[0]
    monkeypatch.setattr(app_signal, "signal_open", signal_open)

    def no_spawn(*args, **kwargs):
        spawned.append(args)
        raise OSError("no process may start")
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: browsed.append(a))
    front, phase = [False], ["menu"]
    monkeypatch.setattr(overlay, "rl_foreground", lambda: front[0])
    # the debrief overlay (the only style), host and controller stubbed; nothing shows (hidden state)
    panel = overlay.Overlay()
    panel.controller = SimpleNamespace(on_message=lambda msg: None, step=lambda *a, **k: None,
                                       state="hidden", payload=None, _visible=False)
    monkeypatch.setattr(panel, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(panel, "_check_rl_closed", lambda: None)
    panel.open_runner = lambda fn: fn()  # the open attempt runs inline so the asserts see it
    panel.phase_fn = lambda: phase[0]
    panel.reports_dir = work / "reports"
    panel._tick(1.0)
    assert sent == []  # nothing opens by itself
    panel.q.put(("open", str(r2)))  # an "open" request (Ctrl+Shift+R route)
    panel._tick(2.0)
    assert sent == [str(r2)]
    panel.q.put(("report",))  # Ctrl+Shift+R: nothing shown, so the game played last (r1)
    panel._tick(3.0)
    assert sent == [str(r2), str(r1)]
    for i, gate in enumerate(("live", "countdown")):
        phase[0] = gate
        panel.q.put(("report",))
        panel.q.put(("open", str(r2)))  # the newer request
        panel._tick(4.0 + i)
    front[0], phase[0] = True, "unknown"
    panel._tick(6.0)
    assert len(sent) == 2  # never in live play, a countdown, or an unknown phase with Rocket League in front
    phase[0] = "menu"
    panel._tick(7.0)
    panel._tick(8.0)
    assert sent[2:] == [str(r2)]  # waited; then only the newest request, once
    capsys.readouterr()
    answer[0] = False  # no app answers
    panel.q.put(("open", str(r1)))
    panel._tick(9.0)
    panel._tick(10.0)
    assert sent[3:] == [str(r1)]  # dropped, not retried
    assert "report: Backpost app not running" in capsys.readouterr().out
    answer[0] = None
    panel.q.put(("open", str(r2)))
    panel._tick(11.0)  # never raises
    panel._tick(12.0)
    assert sent[4:] == [str(r2)]
    assert browser == [] and spawned == [] and browsed == []  # no browser, no window, the app never started

    # one request in flight. While an open attempt runs, further Ctrl+Shift+R presses are dropped
    # (not queued); once it ends, the next press opens again. open_runner holds the attempt = still running.
    answer[0] = True
    held = []
    panel.open_runner = held.append
    del sent[:]
    panel.q.put(("report",))
    panel._tick(13.0)
    assert len(held) == 1 and sent == []  # attempt 1 started, still running
    for i in range(5):  # five more presses while attempt 1 runs
        panel.q.put(("report",))
        panel._tick(14.0 + i)
    assert len(held) == 1, f"{len(held)} open attempts while one was in flight"
    held[0]()  # attempt 1 ends
    assert sent == [str(r1)]
    panel._tick(20.0)
    assert len(held) == 1  # the dropped presses were not queued
    panel.q.put(("report",))
    panel._tick(21.0)
    assert len(held) == 2  # a press after the attempt ended opens again
    held[1]()
    assert sent == [str(r1), str(r1)]

    # No manual MMR entry in the app; rank comes only from detection.
    mmr_root = tmp_path / "mmr_root"
    (mmr_root / "reports").mkdir(parents=True)
    api = app.Api(SimpleNamespace(), mmr_root / "reports", mmr_root / "config.yaml")
    # the owner-facing wording audit API is gone. The moment ratings (the owner's rating of a coach line)
    # left with the coach. keep_focus / change_focus go with the session proposal.
    assert not any(hasattr(api, n) for n in ("rate_moment", "moment_ratings")), "the moment rating API left"
    assert not hasattr(api, "keep_focus") and not hasattr(api, "change_focus"), "keep_focus and change_focus left"
    assert not hasattr(api, "rate_coach_audit") and not hasattr(api, "coach_audits")
    assert not hasattr(api, "save_mmr") and not hasattr(app.Api, "save_mmr")


# Ported assertion group: batch_order_returns_newest_first_by_mtime.
def test_batch_order_returns_newest_first_by_mtime(tmp_path):
    import os
    from backpost import backfill, config, db, lock, pipeline, replay, watcher

    old, mid, new = (tmp_path / f"{n}.replay" for n in ("old", "mid", "new"))
    for p, t in ((old, 1_000_000), (mid, 2_000_000), (new, 3_000_000)):
        p.write_bytes(b"x")
        os.utime(p, (t, t))
    assert watcher.batch_order([mid, old, new]) == [new, mid, old]
