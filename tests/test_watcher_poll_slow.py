"""Tests of the watcher poll and the app shell supervisor (slow tier)."""
import pytest

from backpost import brand

pytestmark = pytest.mark.slow  # slow tier


# --- watcher poll and shell ---
# Covers backpost app, app_engine, backfill, config, db, live, lock, opener, output, overlay, pipeline, replay,
# report, watcher: the app shell's engine supervision and helpers.
# Contract (names and signatures used below):
#   backpost/app_engine.py
#     Status: .state (str), .rl_connected (bool), .last_line (str). States used here:
#       "watching", "paused", "crashed", "locked" (exit 3), "config_error" (exit 2).
#     _apply_line(status, line)        status after feeding engine output lines in order;
#       a leading "HH:MM:SS " is ignored; before any live line rl_connected is False.
#     Supervisor(cmd, cwd, log_dir, clock=time.monotonic, sleep=time.sleep)
#       cmd: engine argv list; output lines appended to log_dir/engine-YYYYMMDD.txt.
#       clock() -> seconds; sleep(seconds) is the only way the backoff waits.
#       .start()  non-blocking; starts the engine unless one runs or quit() was called.
#       .stop(timeout=30.0)  sends "stop", waits up to timeout, then kills the job -> "paused".
#       .quit(timeout=30.0)  stop + cancel any pending restart + never start again; blocks
#                            until the engine tree is gone; idempotent.
#       .status() -> Status
#     install_stdin_stop()  daemon thread: stdin line "stop" or EOF -> _thread.interrupt_main().
#   backpost/app.py
#     acquire_or_signal(dir, on_show, pipe=None) -> "acquired" | "signalled" | "busy"
#       lock dir/app.lock (backpost.lock pattern), key dir/app.key, listener on pipe
#       (default \\.\pipe\backpost-app-<USERNAME>) calling on_show() per "show"; a second
#       caller sends "show" -> "signalled"; lock held and no answer in 3 s -> "busy" (exit 3).
#     (the module-level latest_report(reports_dir) over report pages is gone with the pages)
def test_app_shell_supervisor_status_instance(tmp_path, monkeypatch, capsys, support):
    import os
    import re
    from pathlib import Path
    from backpost import backfill, config, db, lock, pipeline, replay, watcher
    import ctypes
    import queue
    import subprocess
    import sys
    import threading
    import time
    from backpost import app_engine
    from backpost.app import acquire_or_signal

    repo = Path(__file__).resolve().parents[1]
    k32 = ctypes.windll.kernel32

    def wait_for(pred, timeout, progress=None):
        """Poll pred for timeout s; with progress, each new progress() value restarts the
            deadline, and the wait ends 600 s after it began whatever the progress (hang guard)."""
        begin = time.monotonic()
        end = begin + timeout
        last = progress() if progress is not None else None
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.05)
            if progress is not None:
                now_progress = progress()
                if now_progress != last:
                    last = now_progress
                    end = min(time.monotonic() + timeout, begin + 600)
        return pred()

    def settle(before):
        """Wait on the real condition instead of a fixed sleep: every thread started since `before`
            (the supervisor's runner and output reader) has ended, so nothing in this
            process can start an engine or call sleep() any more. A runner that keeps restarting never
            ends, and that fails here."""
        def left():
            return sorted(t.name for t in set(threading.enumerate()) - before if t.is_alive())
        assert wait_for(lambda: not left(), 30), left()

    def alive(pid):
        h = k32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k32.CloseHandle(h)

    def child(body, name):
        """A synthetic engine: appends one 'x' per start to <name>.starts, then runs body."""
        starts = tmp_path / f"{name}.starts"
        pre = f"import os, subprocess, sys, time\nopen({str(starts)!r}, 'a').write('x')\n"
        return [sys.executable, "-c", pre + body], starts

    def count(starts):
        return len(starts.read_text()) if starts.exists() else 0

    def launches(sup):
        """The supervisor's own engine launches, in order. A child's start mark proves the child ran its first
            line; under a commit-starved machine Windows can fail a child before that line (NTSTATUS exit such as
            0xC000012D), which the supervisor rightly counts as a crash. So the restart count is read from the
            launches, and the marks must equal the launches whose child exited 1 (ran its body to sys.exit(1))."""
        engines, orig = [], sup._launch

        def launch():
            got = orig()
            engines.append(got)
            return got
        sup._launch = launch
        return engines

    def ran(engines, starts, log_dir):
        """Launches whose child ran to sys.exit(1); every other one is an OS start failure: an NTSTATUS exit,
            or a launch the supervisor itself gave up on (no job object), which it also counts as a crash."""
        codes = [e.proc.returncode if e is not None else err for e, err, _ in engines]
        codes = [c if c != "app: engine start failed: no job object" else 0xC0000000 for c in codes]
        log = "".join(p.read_text(encoding="utf-8") for p in log_dir.glob("engine-*.txt"))
        assert all(c == 1 or (isinstance(c, int) and (c & 0xFFFFFFFF) >= 0xC0000000) for c in codes), (codes, log)
        assert count(starts) == codes.count(1), (codes, count(starts), log)
        return len(engines)

    def fake_time(extra=0.0, gate_after=None, gate=None):
        now, delays = [0.0], []

        def sleep(d):
            delays.append(d)
            now[0] += d + extra
            if gate_after is not None and len(delays) >= gate_after:
                gate.wait(60)
        return (lambda: now[0]), sleep, delays

    # Status from a made-up log in a real watcher log's shape (its lines as the watcher writes them).
    lines = (Path(__file__).parent / "fixtures" / "app" / "watcher-sample.txt").read_text(
        encoding="utf-8").splitlines()
    def fed(part):  # the Supervisor's own line parser, fed in order
        status = app_engine.Status()
        for line in part:
            app_engine._apply_line(status, line)
        return status
    s3, s4, s5 = (fed(lines[:n]) for n in (3, 4, 5))
    assert (s3.state, s3.rl_connected) == ("watching", False)
    assert (s4.state, s4.rl_connected) == ("watching", True)
    assert (s5.state, s5.rl_connected) == ("watching", False)
    assert s5.last_line.endswith("live: disconnected")

    # Crash backoff: exit 1 restarts after 2, 4, 8, 16, 32 s; the 6th crash in 10 min -> crashed.
    cmd, starts = child("sys.exit(1)", "crash")
    clock, sleep, delays = fake_time()
    sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs-crash", clock=clock, sleep=sleep)
    engines = launches(sup)
    before = set(threading.enumerate())
    sup.start()
    assert wait_for(lambda: sup.status().state == "crashed" or len(engines) > 6, 60,
                    progress=lambda: (len(engines), len(delays)))
    settle(before)
    assert delays == [2, 4, 8, 16, 32] and ran(engines, starts, tmp_path / "logs-crash") == 6
    sup.quit()

    # Crashes 110 s further apart (simulated): never 6 in 10 min, so the backoff reaches its
    # 60 s cap and keeps going; Quit while that restart is pending cancels it.
    gate = threading.Event()
    cmd, starts = child("sys.exit(1)", "spread")
    clock, sleep, delays = fake_time(extra=110.0, gate_after=7, gate=gate)
    sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs-spread", clock=clock, sleep=sleep)
    engines = launches(sup)
    before = set(threading.enumerate())
    sup.start()
    assert wait_for(lambda: len(delays) >= 7, 60, progress=lambda: (len(engines), len(delays)))
    quitter = threading.Thread(target=sup.quit, daemon=True)
    quitter.start()
    assert wait_for(lambda: sup.status().state == "stopped", 30)  # Quit landed before the restart
    gate.set()
    quitter.join(30)
    assert not quitter.is_alive()
    settle(before)
    assert delays == [2, 4, 8, 16, 32, 60, 60] and ran(engines, starts, tmp_path / "logs-spread") == 7
    sup.quit()  # a second Quit is a no-op: it returns (no wait on a gone engine)
    sup.start()  # no engine starts after Quit
    settle(before)
    assert len(engines) == 7

    # Exit 3 (watcher lock held) and exit 2 (config error) never restart.
    for code, state, text in ((3, "locked", "Backpost is already running (pid 1)"),
                              (2, "config_error", "config error: bad yaml")):
        cmd, starts = child(f"print({text!r}, flush=True)\nsys.exit({code})", f"exit{code}")
        clock, sleep, delays = fake_time()
        sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs", clock=clock, sleep=sleep)
        before = set(threading.enumerate())
        sup.start()
        assert wait_for(lambda: sup.status().state == state, 15)
        settle(before)
        assert delays == [] and count(starts) == 1 and sup.status().state == state
        assert text in sup.status().last_line
        sup.quit()

    # A data root (cwd) that does not exist is a stated setup error, not a crash loop:
    # config_error, '<root> not found: choose a data folder in Settings', one log line, no backoff.
    missing = tmp_path / "no-data-root"
    cmd, starts = child("sys.exit(3)", "noroot")
    clock, sleep, delays = fake_time()
    sup = app_engine.Supervisor(cmd, missing, tmp_path / "logs-noroot", clock=clock, sleep=sleep)
    before = set(threading.enumerate())
    sup.start()
    assert wait_for(lambda: sup.status().state in ("config_error", "crashed"), 15)
    settle(before)
    assert sup.status().state == "config_error" and delays == [] and count(starts) == 0
    assert sup.status().last_line == f"{missing} not found: choose a data folder in Settings"
    noroot_log = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs-noroot").glob("engine-*.txt"))
    assert len(noroot_log.splitlines()) == 1 and len(sup.lines()) == 1, noroot_log
    assert str(missing) in noroot_log and "engine exited with code None" not in noroot_log
    # Restart re-runs the check: once the folder exists the engine starts (exit 3 -> locked).
    missing.mkdir()
    sup.start()
    assert wait_for(lambda: sup.status().state == "locked", 15)
    assert count(starts) == 1 and delays == []
    # was case: app_shell_supervisor_status_instance_part2
    sup.quit()

    # A Popen OSError (engine executable missing, cwd fine) is terminal too: config_error, never a crash.
    clock, sleep, delays = fake_time()
    sup = app_engine.Supervisor([str(tmp_path / "no-such-engine.exe")], tmp_path, tmp_path / "logs-noexe",
                                clock=clock, sleep=sleep)
    before = set(threading.enumerate())
    sup.start()
    assert wait_for(lambda: sup.status().state in ("config_error", "crashed"), 15)
    settle(before)
    assert sup.status().state == "config_error" and delays == []
    assert sup.status().last_line.startswith("app: engine start failed: ")
    noexe_log = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs-noexe").glob("engine-*.txt"))
    assert len(noexe_log.splitlines()) == 1 and "engine exited with code None" not in noexe_log, noexe_log
    sup.quit()

    # stop -> the engine reads "stop" on stdin and exits 0 -> paused; Resume starts it again.
    body = ("print('12:00:00 watching C:\\\\Demos (ctrl-c to stop)', flush=True)\n"
            "print('12:00:01 live: connected', flush=True)\n"
            "for line in sys.stdin:\n"
            "    if line.strip() == 'stop':\n"
            "        print('stopped', flush=True)\n"
            "        sys.exit(0)\n")
    cmd, starts = child(body, "polite")
    sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs")
    before = set(threading.enumerate())
    sup.start()
    assert wait_for(lambda: sup.status().state == "watching" and sup.status().rl_connected, 15)
    sup.stop()
    assert sup.status().state == "paused"
    settle(before)  # stop() returns when the engine has ended; its reader may still hold the last line
    # the engine left on its own "stop" (it printed 'stopped'), not by the kill after the stop timeout
    assert "stopped" in sup.lines() and not any("did not stop in time" in ln for ln in sup.lines()), sup.lines()
    assert count(starts) == 1
    logs = list((tmp_path / "logs").glob("engine-*.txt"))
    assert logs and all(re.fullmatch(r"engine-\d{8}\.txt", p.name) for p in logs)
    assert "watching C:\\Demos" in "".join(p.read_text(encoding="utf-8") for p in logs)
    sup.start()
    assert wait_for(lambda: sup.status().state == "watching", 15) and count(starts) == 2
    sup.quit()
    assert sup.status().state != "watching"

    # Quit to an engine that ignores stop: after the timeout, kill its job tree.
    import inspect

    assert inspect.signature(app_engine.Supervisor.quit).parameters["timeout"].default == 30.0
    assert inspect.signature(app_engine.Supervisor.stop).parameters["timeout"].default == 30.0
    pidfile = tmp_path / "pids.txt"
    body = ("g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(pidfile)!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
            "print('12:00:00 watching C:\\\\Demos (ctrl-c to stop)', flush=True)\n"
            "while True:\n"
            "    try:\n"
            "        time.sleep(1)\n"
            "    except KeyboardInterrupt:\n"
            "        pass\n")
    cmd, starts = child(body, "stubborn")
    sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs")
    pids = []
    try:
        sup.start()
        assert wait_for(lambda: pidfile.exists() and len(pidfile.read_text().split()) == 2, 15)
        pids = [int(p) for p in pidfile.read_text().split()]
        assert all(alive(p) for p in pids)
        sup.quit(timeout=2.0)
        assert wait_for(lambda: not any(alive(p) for p in pids), 15)
        # killed after the stop timeout ran out (the supervisor's own line), not a wall-clock window
        assert "app: engine did not stop in time; killing it" in sup.lines(), sup.lines()
        assert count(starts) == 1
    finally:
        for p in pids:
            if alive(p):
                subprocess.run(["taskkill", "/F", "/PID", str(p)], capture_output=True)

    # stdin stop helper: "stop" and EOF both leave through KeyboardInterrupt. An idle stdin pipe
    # must not block a later DLL load (SciPy's OpenBLAS, the xG preload) after install_stdin_stop.
    # The same real reader keeps the app's window word: none before the first word (no window: the playback tool's
    # engine compacts as before), then `hidden` and `shown`; a junk line changes nothing and stops nothing.
    helper = ("import time\n"
              "from backpost import app_engine\n"
              "app_engine.install_stdin_stop()\n"
              "import scipy.linalg\n"
              "try:\n"
              "    last = app_engine.window_state\n"
              "    print('ready', last, flush=True)\n"
              "    while True:\n"
              "        time.sleep(0.1)\n"
              "        if app_engine.window_state != last:\n"
              "            last = app_engine.window_state\n"
              "            print(last, flush=True)\n"
              "except KeyboardInterrupt:\n"
              "    print('stopped', app_engine.window_state, flush=True)\n")
    # The two helpers are separate processes, so both cold starts run at once; each is
    # then driven and checked on its own, as before.
    helpers = {}
    try:
        for how in ("stop", "eof"):
            p = subprocess.Popen([sys.executable, "-c", helper], cwd=repo, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
            out = queue.Queue()
            threading.Thread(target=lambda p=p, out=out: [out.put(line.strip()) for line in p.stdout],
                             daemon=True).start()
            helpers[how] = (p, out)
        for how, (p, out) in helpers.items():
            assert out.get(timeout=60) == "ready None"  # a cold python + SciPy start under CPU load took > 15 s
            if how == "stop":
                for word in ("hidden", "shown"):
                    p.stdin.write(f"junk {word}\n{word}\n")
                    p.stdin.flush()
                    assert out.get(timeout=60) == word
                p.stdin.write("stop\n")
                p.stdin.flush()
                end = "stopped shown"
            else:
                p.stdin.close()
                end = "stopped None"
            assert p.wait(60) == 0
            assert out.get(timeout=60) == end
            assert out.empty()
    finally:
        for p, _ in helpers.values():
            if p.poll() is None:
                p.kill()

    # Single instance: the holder prints "show" when a second caller signals it. Seams:
    # acquire_or_signal(..., on_open=fn) calls fn(path) per "open <report path>" message on the same pipe;
    # app_signal.signal_open(path, dir=None, pipe=None) -> bool sends it (True when the app took it, never raises)
    inst = tmp_path / "LocalAppData" / "Backpost"
    inst.mkdir(parents=True)
    pipe = rf"\\.\pipe\test-poll-{os.getpid()}"
    holder = ("import sys, time\n"
              "from pathlib import Path\n"
              "from backpost.app import acquire_or_signal\n"
              "import threading\n"
              "gate, calls = threading.Event(), []\n"
              "def on_open(path):\n"  # the first open handler blocks 5 s (a stalled evaluate_js)
              "    calls.append(path)\n"
              "    print('open ' + str(path), flush=True)\n"
              "    if len(calls) == 1:\n"
              "        gate.wait(5)\n"
              "        print('released', flush=True)\n"
              "    else:\n"  # request 2 reached on_open while handler 1 was still blocked: end its wait
              "        gate.set()\n"
              f"r = acquire_or_signal(Path({str(inst)!r}), lambda: print('show', flush=True), pipe={pipe!r},\n"
              "                       on_open=on_open)\n"
              "print(r, flush=True)\n"
              "time.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", holder], cwd=repo, stdout=subprocess.PIPE, text=True)
    out = queue.Queue()
    threading.Thread(target=lambda: [out.put(ln.strip()) for ln in p.stdout], daemon=True).start()
    # was case: app_shell_supervisor_status_instance_part3
    try:
        assert out.get(timeout=15) == "acquired"
        shown = []
        assert acquire_or_signal(inst, lambda: shown.append(1), pipe=pipe) == "signalled"
        assert out.get(timeout=15) == "show" and shown == []
        from backpost import app as app_module, app_signal
        page = 7  # an open request names the game id, not a page
        assert app_module.signal_open(page, dir=inst, pipe=pipe) is True
        assert out.get(timeout=15) == f"open {page}"
        assert app_module.last_signal_reason == "delivered"  # the reason of the last signal
        # handler 1 is still blocked (5 s); the listener keeps accepting, so a second request is
        # delivered within OPEN_SECONDS and reaches on_open before handler 1 is released
        page2 = 8
        assert app_module.signal_open(page2, dir=inst, pipe=pipe) is True, "listener blocked by a slow handler"
        assert out.get(timeout=15) == f"open {page2}"  # in order, while handler 1 has not printed 'released'
        assert out.get(timeout=15) == "released"
        nobody = tmp_path / "Nobody" / "Backpost"  # no app: False at once, no raise, nothing started
        assert app_module.signal_open(page, dir=nobody, pipe=pipe + "-gone") is False
        assert app_module.last_signal_reason == "no_app"  # no key file: answered at once, not by the timeout
    finally:
        p.kill()
        p.wait(15)

    # Honest log line. A held pipe (key file and listener, never accepted) -> signal_open False
    # after about OPEN_SECONDS, reason "no_answer", and the overlay logs "did not answer", not NO_APP_LINE;
    # no key file -> reason "no_app" and NO_APP_LINE.
    from multiprocessing.connection import Listener
    from backpost import overlay
    mute = tmp_path / "Mute" / "Backpost"
    mute.mkdir(parents=True)
    mute_key = os.urandom(32)
    (mute / "app.key").write_bytes(mute_key)
    mute_pipe = pipe + "-mute"
    mute_listener = Listener(mute_pipe, family="AF_PIPE", authkey=mute_key)  # never accepts
    try:
        t = time.monotonic()
        assert app_module.signal_open(page, dir=mute, pipe=mute_pipe) is False
        # "no_answer" is set only when the send thread's join(OPEN_SECONDS) ran out. The real bound stays as a
        # hang guard only, 10x wide: the overlay thread must never wait on a mute app for long.
        assert time.monotonic() - t < 10 * app_module.OPEN_SECONDS
        assert app_module.last_signal_reason == "no_answer"
        real_signal_open = app_module.signal_open
        target = {"dir": mute, "pipe": mute_pipe}  # never the default pipe / state_dir
        monkeypatch.setattr(app_signal, "signal_open",
                            lambda path, *a, **k: real_signal_open(path, dir=target["dir"], pipe=target["pipe"]))
        monkeypatch.setattr(overlay, "rl_foreground", lambda: False)
        from types import SimpleNamespace
        panel = overlay.Overlay()  # debrief, host and controller stubbed
        panel.controller = SimpleNamespace(on_message=lambda msg: None, step=lambda *a, **k: None,
                                           state="hidden", payload=None, _visible=False)
        monkeypatch.setattr(panel, "_supervise_debrief", lambda phase: None)
        monkeypatch.setattr(panel, "_check_rl_closed", lambda: None)
        panel.open_runner = lambda fn: fn()
        panel.phase_fn = lambda: "menu"
        capsys.readouterr()
        panel.q.put(("open", str(page)))
        panel._tick(1.0)
        lines = capsys.readouterr().out.splitlines()
        assert "report: Backpost app did not answer" in lines and overlay.NO_APP_LINE not in lines, lines
        target.update(dir=nobody, pipe=pipe + "-gone")
        panel.q.put(("open", str(page)))
        panel._tick(2.0)
        lines = capsys.readouterr().out.splitlines()
        assert overlay.NO_APP_LINE in lines and "report: Backpost app did not answer" not in lines, lines
    finally:
        mute_listener.close()

    # Lock held but nobody answers on the pipe: "busy" after about SIGNAL_SECONDS.
    # Only a QUITTING answer starts the RETRY_SECONDS wait, so a silent holder is not waited on for 35 s.
    other = tmp_path / "Other" / "Backpost"
    other.mkdir(parents=True)
    held = lock.acquire(str(other / "app.lock"))
    assert held is not None
    from types import SimpleNamespace as _NS
    fake_now, naps = [500.0], []

    def nap(d):  # the retry pause moves the fake clock only
        naps.append(d)
        fake_now[0] += d
    real_time = app_module.time
    app_module.time = _NS(monotonic=lambda: fake_now[0], sleep=nap, time=real_time.time)
    try:
        assert acquire_or_signal(other, lambda: None, pipe=pipe + "-none") == "busy"
        # "busy" once SIGNAL_SECONDS ran out on the (fake) clock, retrying the lock between: no RETRY_SECONDS wait
        assert app_module.SIGNAL_SECONDS <= sum(naps) < app_module.SIGNAL_SECONDS + 0.5, naps
    finally:
        app_module.time = real_time
        lock.release(held)

    # Relaunching while Quit is still stopping the engine. The holder's Quit answers
    # 'quitting' until the process exits; its engine stop takes 4 s, then the process exits. A second
    # instance started during that stop is not swallowed ("signalled" to a window that never shows): it
    # waits for the lock and starts normally ("acquired").
    quitting_dir = tmp_path / "Quitting" / "Backpost"
    quitting_dir.mkdir(parents=True)
    quit_pipe = pipe + "-quitting"
    holder = ("import sys, time\n"
              "from pathlib import Path\n"
              "from types import SimpleNamespace\n"
              "from backpost import app\n"
              "class Sup:\n"
              "    def quit(self, timeout=30.0):\n"
              "        print('stopping', flush=True)\n"
              "        time.sleep(4.0)\n"
              "    def status(self):\n"
              "        return SimpleNamespace(state='watching')\n"
              "    def _log(self, line):\n"
              "        pass\n"
              "a = app._App(None, None, Sup(), SimpleNamespace())\n"
              f"r = app.acquire_or_signal(Path({str(quitting_dir)!r}), a.show, pipe={quit_pipe!r})\n"
              "print(r, flush=True)\n"
              "sys.stdin.readline()\n"
              "a.quit()\n"
              "while not a.closing_for_real:\n"
              "    time.sleep(0.05)\n"
              "print('exiting', flush=True)\n")
    p = subprocess.Popen([sys.executable, "-c", holder], cwd=repo, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    out = queue.Queue()
    threading.Thread(target=lambda: [out.put(ln.strip()) for ln in p.stdout], daemon=True).start()
    monkeypatch.setattr(app_module, "_instance", {})
    try:
        assert out.get(timeout=15) == "acquired"
        p.stdin.write("quit\n")
        p.stdin.flush()
        assert out.get(timeout=15) == "stopping"
        second = acquire_or_signal(quitting_dir, lambda: None, pipe=quit_pipe)
        # not "signalled" into the quitting holder: "acquired" means the holder's lock was free: it waited
        # for the holder to exit (the holder holds the lock until its process ends)
        assert second == "acquired", second
        assert out.get(timeout=15) == "exiting" and p.wait(15) == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(15)
        mine = dict(app_module._instance)
        if mine.get("listener") is not None:
            mine["listener"].close()
        if mine.get("lock") is not None:
            lock.release(mine["lock"])
    # was case: app_shell_supervisor_status_instance_part4

    # A real hidden WinForms form, modelled on two live restarts (System 1074).
    # pywebview's own FormClosing handler cancels whenever the app's on_closing returns False (that cancel
    # answered WM_QUERYENDSESSION 0: Backpost vetoed the restart). The app attaches its native session-end handler in
    # on_shown (after pywebview's). Then: a user close (WM_CLOSE) still hides to the tray and quits nothing; a maximized
    # window stays maximized after hide/show; a minimized one is restored; WM_QUERYENDSESSION answers non-zero (no veto)
    # at once, sets closing_for_real and quitting, and runs the supervisor's quit with a short (about 5 s) timeout.
    # on_shown() also installs the drawn title bar's window-proc hook on window.native (the entry point the probe
    # reaches; pywebview's form is a WinForms Form like this one). After it: no caption (the client top sits no lower
    # than the side frame border), the frame keeps WS_THICKFRAME, WM_NCHITTEST answers HTCAPTION over the 32 px bar
    # outside its three 44 px control cells and not over them or below the bar, minimize / maximize (client inside the
    # monitor work area) / restore work, and the clauses above still hold with the hook in place.
    probe = ("import ctypes, json, threading, time\n"
             "from types import SimpleNamespace\n"
             "import clr\n"
             "clr.AddReference('System.Windows.Forms')\n"
             "import System.Windows.Forms as WF\n"
             "from System.Threading import ApartmentState, Thread, ThreadStart\n"
             "from backpost import app\n"
             "quits, res = [], {}\n"
             "class Sup:\n"
             "    def quit(self, timeout=30.0):\n"
             "        quits.append(timeout)\n"
             "    def stop(self, timeout=30.0):\n"
             "        quits.append(('stop', timeout))\n"
             "    def status(self):\n"
             "        return SimpleNamespace(state='watching')\n"
             "    def _log(self, line):\n"
             "        pass\n"
             "def body():\n"
             "    form = WF.Form()\n"
             "    form.ShowInTaskbar = False\n"
             "    form.Opacity = 0.0\n"
             "    a = app._App(None, None, Sup(), SimpleNamespace())\n"
             "    def restore():\n"  # pywebview winforms restore(): WindowState = Normal
             "        form.WindowState = WF.FormWindowState.Normal\n"
             "    a.window = SimpleNamespace(native=form, show=form.Show, hide=form.Hide, restore=restore,\n"
             "                               destroy=lambda: None, evaluate_js=lambda s: None)\n"
             "    def pywebview_closing(sender, args):\n"
             "        if a.on_closing() is False:\n"
             "            args.Cancel = True\n"
             "    form.FormClosing += pywebview_closing\n"
             "    form.Width, form.Height = 1280, 800\n"
             "    form.Show()\n"
             "    from ctypes import wintypes\n"
             "    w = ctypes.WinDLL('user32')\n"
             "    h = ctypes.c_void_p(form.Handle.ToInt64())\n"
             "    w.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]\n"
             "    w.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]\n"
             "    w.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]\n"
             "    w.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]\n"
             "    w.SendMessageW.restype = ctypes.c_ssize_t\n"
             "    w.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]\n"
             "    w.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]\n"
             "    w.IsIconic.argtypes = w.IsZoomed.argtypes = w.GetDpiForWindow.argtypes = [ctypes.c_void_p]\n"
             "    w.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]\n"
             "    w.MonitorFromWindow.restype = ctypes.c_void_p\n"
             "    class MI(ctypes.Structure):\n"
             "        _fields_ = [('cb', ctypes.c_uint), ('mon', wintypes.RECT), ('work', wintypes.RECT),\n"
             "                    ('flags', ctypes.c_uint)]\n"
             "    w.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MI)]\n"
             "    def pump():\n"
             "        for _ in range(5):\n"
             "            WF.Application.DoEvents()\n"
             "            time.sleep(0.05)\n"
             "    def nc():\n"
             "        r, c, p = wintypes.RECT(), wintypes.RECT(), wintypes.POINT(0, 0)\n"
             "        w.GetWindowRect(h, ctypes.byref(r))\n"
             "        w.GetClientRect(h, ctypes.byref(c))\n"
             "        w.ClientToScreen(h, ctypes.byref(p))\n"
             "        return {'top': p.y - r.top, 'side': p.x - r.left, 'x': p.x, 'y': p.y, 'cw': c.right,\n"
             "                'ch': c.bottom}\n"
             "    def hit(cx, cy):\n"  # client coords -> WM_NCHITTEST (0x84) with screen coords
             "        n = nc()\n"
             "        x, y = n['x'] + int(cx), n['y'] + int(cy)\n"
             "        return w.SendMessageW(h, 0x84, 0, ((y & 0xFFFF) << 16) | (x & 0xFFFF))\n"
             "    pump()\n"
             "    res['nc_before'] = nc()\n"
             "    a.on_shown()\n"
             "    pump()\n"
             "    res['nc_after'] = nc()\n"
             "    res['thickframe'] = bool(w.GetWindowLongW(h, -16) & 0x40000)\n"  # GWL_STYLE, WS_THICKFRAME
             "    s = (w.GetDpiForWindow(h) or 96) / 96.0\n"
             "    cw = res['nc_after']['cw']\n"
             "    res['hit'] = {'drag_mid': hit(cw / 2, 16 * s), 'drag_left': hit(80 * s, 16 * s),\n"
             "                  'min': hit(cw - 110 * s, 16 * s), 'max': hit(cw - 66 * s, 16 * s),\n"
             "                  'close': hit(cw - 22 * s, 16 * s), 'below': hit(cw / 2, 200 * s),\n"
             "                  'top_band': hit(cw / 2, 2), 'top_left': hit(1, 2), 'top_right': hit(cw - 2, 2)}\n"
             "    w.ShowWindow(h, 6)\n"  # SW_MINIMIZE
             "    pump()\n"
             "    res['min_state'] = bool(w.IsIconic(h))\n"
             "    w.ShowWindow(h, 3)\n"  # SW_MAXIMIZE
             "    pump()\n"
             "    mi = MI()\n"
             "    mi.cb = ctypes.sizeof(MI)\n"
             "    w.GetMonitorInfoW(w.MonitorFromWindow(h, 2), ctypes.byref(mi))\n"
             "    m = nc()\n"
             "    res['max_state'] = [bool(w.IsZoomed(h)), m['x'] >= mi.work.left, m['y'] >= mi.work.top,\n"
             "                        m['x'] + m['cw'] <= mi.work.right, m['y'] + m['ch'] <= mi.work.bottom]\n"
             "    w.ShowWindow(h, 9)\n"  # SW_RESTORE
             "    pump()\n"
             "    res['restore_state'] = [bool(w.IsIconic(h)), bool(w.IsZoomed(h))]\n"
             "    res['nc_restored'] = nc()\n"
             "    u = ctypes.WinDLL('user32')\n"
             "    u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]\n"
             "    u.SendMessageW.restype = ctypes.c_ssize_t\n"
             "    hwnd = ctypes.c_void_p(form.Handle.ToInt64())\n"
             "    u.SendMessageW(hwnd, 0x0010, 0, 0)\n"  # WM_CLOSE: hide to the tray
             "    res['close'] = [form.IsDisposed, form.Visible, a.closing_for_real, a.quitting.is_set(),\n"
             "                    list(quits)]\n"
             "    form.Show()\n"
             "    form.WindowState = WF.FormWindowState.Maximized\n"
             "    a.window.hide()\n"
             "    a.show()\n"
             "    res['maximized'] = str(form.WindowState)\n"
             "    form.WindowState = WF.FormWindowState.Minimized\n"
             "    a.show()\n"
             "    res['minimized'] = str(form.WindowState)\n"
             "    t = time.monotonic()\n"
             "    res['answer'] = u.SendMessageW(hwnd, 0x0011, 0, 0)\n"  # WM_QUERYENDSESSION, lParam 0: restart
             "    res['answer_s'] = time.monotonic() - t\n"
             "    res['flags'] = [a.closing_for_real, a.quitting.is_set()]\n"
             "    end = time.monotonic() + 10\n"
             "    while not quits and time.monotonic() < end:\n"
             "        WF.Application.DoEvents()\n"
             "        time.sleep(0.05)\n"
             "    res['quits'] = list(quits)\n"
             "    form.FormClosing -= pywebview_closing\n"
             "t = Thread(ThreadStart(body))\n"
             "t.SetApartmentState(ApartmentState.STA)\n"
             "t.Start()\n"
             "t.Join()\n"
             "print(json.dumps(res), flush=True)\n")
    done = subprocess.run([sys.executable, "-c", probe], cwd=repo, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    import json
    # was case: app_shell_supervisor_status_instance_part5
    res = json.loads(done.stdout.strip().splitlines()[-1])
    assert res["close"] == [False, False, False, False, []], res  # a user close hides; nothing quits
    assert res["maximized"] == "Maximized", res  # show() no longer un-maximizes
    assert res["minimized"] == "Normal", res  # a minimized window is still restored
    assert res["answer"] != 0, res  # no veto of the Windows restart
    # answer_s: a hang guard only (the answer comes in ms; 10 s is far over 10x that)
    assert res["answer_s"] < 10 and res["flags"] == [True, True], res
    assert len(res["quits"]) == 1 and isinstance(res["quits"][0], (int, float)), res
    assert 1.0 <= res["quits"][0] <= 10.0, res  # sup.quit with about a 5 s timeout, not the 30 s Quit wait
    # the drawn title bar's hook (HTCLIENT 1, HTCAPTION 2)
    before, after, restored = res["nc_before"], res["nc_after"], res["nc_restored"]
    assert before["top"] > before["side"], ("probe: the plain form has a caption before the hook", before)
    assert after["top"] <= after["side"], ("caption height 0 after on_shown's hook", before, after)
    assert restored["top"] <= restored["side"], ("no caption after minimize / maximize / restore", restored)
    assert res["thickframe"] is True, "the frame keeps WS_THICKFRAME (native resize, Snap)"
    hit = res["hit"]
    assert hit["drag_mid"] == 2 and hit["drag_left"] == 2, ("the bar's drag area is HTCAPTION", hit)
    assert 2 not in (hit["min"], hit["max"], hit["close"]), ("control cells are not HTCAPTION", hit)
    assert hit["below"] == 1, ("below the 32 px bar is HTCLIENT", hit)
    # the top resize band keeps HTTOP (HTTOPLEFT 13 / HTTOPRIGHT 14 at its corners)
    assert hit["top_band"] == 12 and hit["drag_mid"] == 2, ("HTTOP at y=2, HTCAPTION at y=16", hit)
    assert hit["top_left"] == 13 and hit["top_right"] == 14, ("the top band's corners", hit)
    assert res["min_state"] is True, ("minimize works with the hook", res)
    assert res["max_state"] == [True] * 5, ("maximized, client inside the monitor work area", res)
    assert res["restore_state"] == [False, False], ("restore works with the hook", res)

    # Shutdown and session-end exit codes (0x40010004 DBG_TERMINATE_PROCESS, 0xC000013A STATUS_CONTROL_C_EXIT,
    # 0xC000026B STATUS_DLL_INIT_FAILED_LOGOFF) never trigger a supervisor restart into a dying session (0xC0000142);
    # nor does any exit once Supervisor.session_ending (a threading.Event, assumed seam) is set.
    exits = (("sys.exit(1073807364)", "x40010004"),  # 0x40010004
             ("ctypes.windll.kernel32.ExitProcess(ctypes.c_uint(0xC000013A))", "xC000013A"),
             ("ctypes.windll.kernel32.ExitProcess(ctypes.c_uint(0xC000026B))", "xC000026B"))
    for body, name in exits:
        cmd, starts = child("import ctypes\n" + body, name)
        clock, sleep, delays = fake_time()
        sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs", clock=clock, sleep=sleep)
        before = set(threading.enumerate())
        sup.start()
        wait_for(lambda: count(starts) >= 1 and sup.status().state != "starting", 15)
        settle(before)
        assert delays == [] and count(starts) == 1, (name, delays, count(starts))
        assert sup.status().state != "restarting", name
        sup.quit()
    for code, name in ((1073807364, "ending"), (1, "ending1")):
        release = tmp_path / f"{name}.release"
        cmd, starts = child(f"while not os.path.exists({str(release)!r}):\n    time.sleep(0.05)\n"
                            f"sys.exit({code})", name)
        clock, sleep, delays = fake_time()
        sup = app_engine.Supervisor(cmd, tmp_path, tmp_path / "logs", clock=clock, sleep=sleep)
        before = set(threading.enumerate())
        sup.start()
        assert wait_for(lambda: count(starts) == 1, 15)
        sup.session_ending.set()  # the session is ending: no relaunch, whatever the exit code
        release.write_text("go", encoding="utf-8")
        wait_for(lambda: sup.status().state not in ("starting", "watching"), 15)
        settle(before)
        assert delays == [] and count(starts) == 1 and sup.status().state != "restarting", (name, delays)
        sup.quit()

    # No report page exists, so a data root without a database has no latest match (and no `index` URL).
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "b.html").write_text("<html></html>", encoding="utf-8")  # an old page is never the latest
    from types import SimpleNamespace
    from backpost import app
    assert app.Api(SimpleNamespace(), reports, tmp_path / "config.yaml").latest_report()["latest"] is None
    assert "index" not in app.Api(SimpleNamespace(), reports, tmp_path / "config.yaml").latest_report()

    # Api.latest_report picks the stored game played last (played_at, then id; not the highest games.id), adds
    # won/own/opp/mode from the DB and caches by (game, db state); here B is both the higher id and the later game
    # (19:00 vs 18:00). By game id, no page.
    w = support._FakeParserWorld(tmp_path / "latest_report", monkeypatch)
    ga = w.process(w.replay("a.replay", "A"), outputs=True).game_id
    gb = w.process(w.replay("b.replay", "B"), outputs=True).game_id
    assert gb > ga and w.one("SELECT won, own_score, opp_score, team_size FROM games WHERE id = ?", gb) == (
        1, 3, 0, 3)
    builds = []
    real_card = app.Api._latest_card

    def counted_card(self, game_id):
        builds.append(game_id)
        return real_card(self, game_id)
    monkeypatch.setattr(app.Api, "_latest_card", counted_card)
    api = app.Api(SimpleNamespace(), w.root / "reports", w.root / "config.yaml")
    got = api.latest_report()["latest"]
    assert (got["game_id"], got["url"]) == (gb, f"#match/{gb}"), got
    assert (got["won"], got["own"], got["opp"], got["mode"]) == (True, 3, 0, "3v3"), got
    assert api.latest_report()["latest"] == got and len(builds) == 1, builds  # unchanged key: cached
    assert "index" not in api.latest_report(), "latest_report still returns `index`"
    os.utime(w.root / brand.DB_NAME, (9000, 9000))
    assert api.latest_report()["latest"]["game_id"] == gb and len(builds) == 1, builds  # mtime alone stays cached
    w.con.execute("UPDATE games SET saves = 7 WHERE id = ?", (gb,))
    w.con.commit()
    assert api.latest_report()["latest"]["game_id"] == gb and len(builds) == 2, builds  # content change rebuilds

    # Home latest card, tray open-latest, overlay chord, the app's open route: every consumer opens the app on the
    # match by its game id, none passes a report file. Data: the two synthetic games above (a.replay -> ga,
    # b.replay -> gb; B played last).
    def by_id(text, gid):  # a target naming the game id last, never a file
        text = str(text)
        return bool(re.search(rf"(?:^|[^0-9]){gid}$", text)) and not text.lower().endswith(".html") and \
            "file:" not in text and not Path(text).is_file()
    latest = api.latest_report()["latest"] or {}
    url = str(latest.get("url") or "")
    assert not (latest.get("game_id") != gb or url.startswith("file:") or ".html" in url), (
        f"Home latest card game_id {latest.get('game_id')!r} url {url!r} (want {gb}, no file)")
    shell_calls = []
    shell = app._App(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), api)
    shell.window = SimpleNamespace(show=lambda: shell_calls.append(("show",)), restore=lambda: None,
                                   focus=lambda: None, evaluate_js=lambda js: shell_calls.append(("js", js)))
    monkeypatch.setattr(shell, "_run_js", lambda script: shell_calls.append(("js", script)))
    shell.open_latest().join(10)  # the tray's "Open latest match" opens it on a worker thread
    scripts = [c[1] for c in shell_calls if c[0] == "js"]
    assert (not (len(scripts) != 1 or not re.search(rf"(?<![0-9]){gb}(?![0-9])", scripts[0]) or ".html" in scripts[0] or \
            "file:" in scripts[0])), f"tray open-latest ran {scripts} (want game {gb} by id)"
    from backpost import overlay
    sent = []
    monkeypatch.setattr(app_signal, "signal_open", lambda path, *a, **k: sent.append(str(path)) or True)
    monkeypatch.setattr(app_signal, "last_signal_reason", "delivered", raising=False)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: False)
    panel = overlay.Overlay()
    panel.controller = SimpleNamespace(on_message=lambda msg: None, step=lambda *a, **k: None,
                                       state="hidden", payload=None, _visible=False)
    monkeypatch.setattr(panel, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(panel, "_check_rl_closed", lambda: None)
    panel.open_runner = lambda fn: fn()
    panel.phase_fn = lambda: "menu"
    panel.reports_dir = w.root / "reports"
    panel._tick(1.0)
    panel.q.put(("report",))  # Ctrl+Shift+R with nothing shown: the latest game
    panel._tick(2.0)
    assert not (len(sent) != 1 or not by_id(sent[0], gb)), (
        f"overlay chord sent {sent} (want game {gb} by id)")
    # was case: app_shell_supervisor_status_instance_part6
    if sent:  # the app's open route ("open <target>" on the pipe) takes that target
        shell_calls.clear()
        shell.open_report(sent[0])
        scripts = [c[1] for c in shell_calls if c[0] == "js"]
        assert (not (len(scripts) != 1 or not re.search(rf"(?<![0-9]){gb}(?![0-9])", scripts[0]) or \
                ".html" in scripts[0] or "file:" in scripts[0] or ("show",) not in shell_calls)), (
            f"open route for {sent[0]!r} ran {shell_calls} (want game {gb} by id)")

    # The one latest rule is matches.latest_game_id (played_at DESC, id DESC); the app and the overlay chord share it.
    # Two games share the minute and their ids are out of play order (g9 played 18:00:10, g4 at 18:00:50).
    import sqlite3
    from backpost import matches, overlay
    root_pick = tmp_path / "latest_pick"
    reports_pick = root_pick / "reports"
    reports_pick.mkdir(parents=True)
    db_pick = root_pick / brand.DB_NAME
    con_pick = sqlite3.connect(str(db_pick))
    con_pick.execute("CREATE TABLE games (id INTEGER PRIMARY KEY, played_at TEXT)")
    con_pick.executemany("INSERT INTO games (id, played_at) VALUES (?, ?)",
                       [(9, "2026-10-05T18:00:10+00:00"), (4, "2026-10-05T18:00:50+00:00")])
    con_pick.commit()
    con_pick.close()
    assert matches.latest_game_id(db_pick) == 4, "the game played last (g4) is not picked"
    assert matches.latest_game_id(root_pick / "missing.db") is None
    app_pick = app.Api(SimpleNamespace(), reports_pick, root_pick / "config.yaml")._latest_game_id(
        (os.path.getmtime(db_pick), None, None))
    newest = overlay.newest_played_game(reports_pick)
    assert app_pick == 4 == newest, (app_pick, newest)

    # A live-only match (matches ledger row, no games row; replays come only after
    # Rocket League closes) newer than the latest analysed game shows at once on Home and in Matches, with the
    # live card fields and the note "Replay coming"; once its replay is analysed
    # (games row joined to the ledger row) it shows once, as the analysed game. Binding seams: Matches rows and
    # the Home card of a live-only match carry replay False, game_id None, match_guid, note (the text below),
    # result/own/opp/score/time/playlist as the Session card, live_metrics from reports/debrief/live-<guid>.json.
    import json
    from datetime import datetime, timedelta, timezone
    from backpost import db, live, report, report_fmt
    full_later = "Replay coming"  # the pill's words, debrief.TEXT["replay_pending"]
    # The rail shows the note as is (no "Analysis pending" short form) and Home has no second hint line ("Full
    # breakdown lands ..."): checked on the drawn pages (test_report_slow.py
    # test_retired_coach_focus_and_rank_entry_are_not_drawn) and on the engine's answers below.
    guid_c = "C3C3C3C3000040008000000000000C03"
    ended_c = datetime(2026, 10, 5, 20, 5, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    db.insert_match(w.con, guid_c, ended_c.strftime("%Y-%m-%d %H:%M:%S"), "2v2", 11, 2, 1, 1, "win", "rules")
    # The note follows the run's state; Rocket League is still open (a 'playing' run) here
    w.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                  ((ended_c.astimezone() - timedelta(minutes=30)).isoformat(timespec="seconds"),))
    w.con.commit()
    # The live sheet shows counts only, but the app's live-only card keeps today's rule (the stored live value
    # without a replay), so a stored rate row still reaches Matches and Home. Only a kept stat's row reaches them
    # (average speed is not kept), so the row is supersonic
    live_rows = [{"metric": "percent_supersonic_speed", "label": "Supersonic", "value": "11%", "ref": "13%",
                  "ref_label": "GC avg", "status": "below"}]
    debrief_dir = w.root / "reports" / "debrief"
    debrief_dir.mkdir(parents=True, exist_ok=True)
    (debrief_dir / f"live-{live.normalize_guid(guid_c)}.json").write_text(json.dumps(
        {"live": True, "match_guid": guid_c, "live_metrics": live_rows, "goals_live": []}), encoding="utf-8")
    playlist_c = report_fmt.playlist_label(11)  # "Ranked 2v2"

    def all_rows():
        listed = api.matches()
        assert listed["ok"] is True, listed
        return listed, [r for s in listed["sessions"] for r in s["rows"]]

    def totals(listed):
        return (sum(s["wins"] for s in listed["sessions"]), sum(s["losses"] for s in listed["sessions"]))

    def newest(listed):  # the newest row overall (owner accounts make sessions), also first in its session
        top = max((r for s in listed["sessions"] for r in s["rows"]), key=lambda r: r["played_at"])
        assert any(s["rows"][0] is top for s in listed["sessions"]), listed["sessions"]
        return top

    listed, rows_c = all_rows()
    first = newest(listed)
    assert first.get("replay") is False and first.get("game_id") is None, first  # (1) newest: the live-only one
    assert first.get("match_guid") == guid_c and full_later in str(first.get("note")), first
    assert (first["result"], first["own"], first["opp"], first["score"]) == ("Win", 2, 1, "2-1"), first
    assert (first["time"], first["playlist"]) == (f"{ended_c:%H:%M}", playlist_c), first
    # A live-only row names the GC fallback in words ('GC average'); the rest as stored
    assert first.get("live_metrics") == [dict(live_rows[0], ref_label="GC average")], first
    assert len(rows_c) == 3 and sorted(r["game_id"] for r in rows_c if r["game_id"]) == [ga, gb], rows_c
    assert totals(listed) == (2, 1), listed["sessions"]  # (3) A loss, B win, live win: each once
    home = api.latest_report()["latest"]
    assert home and home.get("replay") is False and home.get("match_guid") == guid_c, home
    assert full_later in str(home.get("note")), home
    assert (home["won"], home["own"], home["opp"], home["mode"]) == (True, 2, 1, "2v2"), home
    assert home.get("live_metrics") == [dict(live_rows[0], ref_label="GC average")], home
    # (2) its replay is analysed: the games row joins the ledger row (pipeline link_match); one entry, the game
    gc = w.process(w.replay("c.replay", "C"), outputs=True).game_id  # outputs: publishes its debrief
    db.link_match(w.con, guid_c, gc, 11)
    w.con.commit()
    listed, rows_c = all_rows()
    assert len(rows_c) == 3 and sorted(r["game_id"] for r in rows_c) == sorted([ga, gb, gc]), rows_c
    assert not any(r.get("match_guid") == guid_c and r.get("replay") is False for r in rows_c), rows_c
    assert newest(listed)["game_id"] == gc, listed["sessions"]
    assert totals(listed) == (2, 1), listed["sessions"]  # C replaces the live win: still counted once
    home = api.latest_report()["latest"]
    assert home["game_id"] == gc and home.get("replay") is not False, home  # by game id
    assert full_later not in str(home.get("note")), home
    assert (home["won"], home["own"], home["opp"], home["mode"]) == (True, 2, 1, "2v2"), home
    # The engine log line carries one stamp, timeutil.now_iso() (UTC), and the
    # file name takes the UTC date (02:30 UTC on 09-22 is still 09-21 in negative UTC offsets)
    import pytest
    from backpost import timeutil
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(timeutil, "now_iso", lambda: "2026-09-22T02:30:00+00:00", raising=False)
        log_clock, log_sleep, _ = fake_time()
        sup = app_engine.Supervisor([str(tmp_path / "no-such-engine.exe")], tmp_path, tmp_path / "logs-utc",
                                    clock=log_clock, sleep=log_sleep)
        before = set(threading.enumerate())
        sup.start()
        assert wait_for(lambda: sup.status().state in ("config_error", "crashed"), 15)
        settle(before)
        sup.quit()
    utc_logs = sorted(p.name for p in (tmp_path / "logs-utc").iterdir())
    assert utc_logs == ["engine-20260922.txt"], ("engine log file not named by the UTC date", utc_logs)
    utc_line = (tmp_path / "logs-utc" / "engine-20260922.txt").read_text(encoding="utf-8").splitlines()[0]
    stamp, _, rest = utc_line.partition(" ")
    assert stamp == "2026-09-22T02:30:00+00:00" and rest.startswith("app: engine start failed: "), (
        "engine log line not stamped once with now_iso()", utc_line)
