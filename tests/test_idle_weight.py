"""With Rocket League closed the product does almost
nothing. All in memory: a fake process list counts the snapshots, a fake clock drives the time; no real sleep with a
tight bound, no real process, no window.

1. One shared Rocket League check per process (backpost/opener.py): at most one snapshot per NOT_SEEN_TTL_S (5 s)
   while the game is not seen, per SEEN_TTL_S (2 s) while a snapshot saw it without a held handle; the guards of a
   harmful action (the PsyNet sign-in, the Epic token refresh, the app signal, the VACUUM) take a fresh snapshot.
"""
import types

import pytest

from backpost import opener, playback

SYSTEM = (4, 0, "system")
GAME = (900, 4, opener.RL_EXE)
CLOSED = [SYSTEM]
RUNNING = [SYSTEM, GAME]


class _Scanner:
    """The fake Windows side: a process list that counts snapshots, a clock, and no handle (the open fails, so
    the snapshot path serves while the game runs too) unless `handles` is set."""

    def __init__(self):
        self.inventory = list(CLOSED)
        self.now = 1000.0
        self.snapshots = 0
        self.handles = False
        self.alive = set()

    def processes(self):
        self.snapshots += 1
        return list(self.inventory)

    def open_process(self, pid):
        if not self.handles:
            return None
        self.alive.add(pid)
        return pid

    def process_running(self, handle):
        return handle in self.alive and any(pid == handle for pid, _, _ in self.inventory)


@pytest.fixture
def scan(monkeypatch):
    opener._reset_rl_state()
    s = _Scanner()
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(opener, "_processes", s.processes)
    monkeypatch.setattr(opener, "_clock", lambda: s.now)
    monkeypatch.setattr(opener, "_open_process", s.open_process)
    monkeypatch.setattr(opener, "_process_running", s.process_running)
    monkeypatch.setattr(opener, "_close_handle", lambda handle: None)
    yield s
    opener._reset_rl_state()


def _run_callers(scan, seconds, step=0.1):
    """Today's engine callers at their own rates over `seconds` of simulated time: the overlay's check (1 s), the
    replay fetch's poll (5 s, a strict check inside shared_checks), the RL-exit tracker (5 s) and the notice tick
    (2 s)."""
    due = {"overlay": 0.0, "fetch": 0.0, "tracker": 0.0, "notice": 0.0}
    every = {"overlay": 1.0, "fetch": 5.0, "tracker": 5.0, "notice": 2.0}
    start = scan.now
    t = 0.0
    while t < seconds:
        scan.now = start + t
        for name in due:
            if t >= due[name]:
                due[name] = t + every[name]
                if name == "fetch":
                    with opener.shared_checks():
                        opener.rl_running_strict()
                elif name == "overlay":
                    opener.rl_running()
                else:
                    opener.rl_up_or_unknown()
        t = round(t + step, 6)


def test_game_closed_all_engine_callers_share_at_most_one_snapshot_per_5_s(scan):
    _run_callers(scan, 60.0)
    assert scan.snapshots <= 60 / opener.NOT_SEEN_TTL_S + 1, f"{scan.snapshots} snapshots in 60 s, game closed"
    assert scan.snapshots >= 60 / opener.NOT_SEEN_TTL_S - 1, "the shared check stopped scanning"


def test_game_seen_without_a_handle_at_most_one_snapshot_per_2_s(scan):
    scan.inventory = list(RUNNING)
    _run_callers(scan, 60.0)
    assert scan.snapshots <= 60 / opener.SEEN_TTL_S + 1, f"{scan.snapshots} snapshots in 60 s, game seen"


def test_game_seen_with_a_handle_needs_no_snapshot(scan):
    scan.handles = True
    scan.inventory = list(RUNNING)
    _run_callers(scan, 60.0)
    assert scan.snapshots == 1, "the held handle answers while the game runs"


def test_a_game_start_is_seen_within_the_not_seen_interval(scan):
    assert opener.rl_running() is False and scan.snapshots == 1
    scan.inventory = list(RUNNING)
    scan.now += opener.NOT_SEEN_TTL_S - 0.1
    assert opener.rl_running() is False, "inside the interval the shared answer serves"
    scan.now += 0.2
    assert opener.rl_running() is True, "a game start is seen at the first check after 5 s"


def test_fresh_requests_always_scan(scan):
    opener.rl_running()
    assert scan.snapshots == 1
    opener.rl_running(fresh=True)
    opener.rl_process_running(fresh=True)
    opener.rl_up_or_unknown(fresh=True)
    assert scan.snapshots == 4
    opener.rl_running_strict()  # strict outside shared_checks: fresh (the old contract)
    assert scan.snapshots == 5
    with opener.fresh_checks():
        opener.rl_running()
        opener.rl_up_or_unknown()
    assert scan.snapshots == 7
    opener.rl_running()
    assert scan.snapshots == 7, "a plain check after a fresh one uses its answer"


def test_shared_checks_serve_strict_from_the_shared_answer_and_fresh_wins(scan):
    opener.rl_running()
    with opener.shared_checks():
        opener.rl_running_strict()
        assert scan.snapshots == 1, "a strict poll inside shared_checks uses the shared answer"
        with opener.fresh_checks():
            opener.rl_running_strict()
        assert scan.snapshots == 2, "fresh_checks wins over shared_checks"
    opener.rl_running_strict()
    assert scan.snapshots == 3, "outside shared_checks strict is fresh again"


def test_shared_strict_still_raises_on_an_unknown_answer(scan):
    scan.inventory = []
    with opener.shared_checks():
        with pytest.raises(OSError):
            opener.rl_running_strict()
        with pytest.raises(OSError):
            opener.rl_running_strict()  # a failed snapshot is never stored: a second scan, a second raise
    assert scan.snapshots == 2


def test_fresh_checks_is_per_thread(scan):
    import threading
    opener.rl_running()
    seen = []
    with opener.fresh_checks():
        t = threading.Thread(target=lambda: seen.append(opener.rl_running()))
        t.start()
        t.join(10)
    assert seen == [False] and scan.snapshots == 1, "another thread's check is not forced fresh"


# --- The replay fetch: the 5 s poll shares, the sign-in guard is fresh every time.
def _fetcher(tmp_path, clock, *, injected=False):
    from backpost import replay_fetch
    f = replay_fetch.ReplayFetcher(types.SimpleNamespace(data_dir=None), tmp_path, str(tmp_path / "x.db"),
                                   log=lambda line: None, clock=clock)
    f._owed_checked = True
    f._open_left = lambda: False
    f._open_session = lambda: None
    f._next_timer = float("inf")
    if injected:  # watch mode's probe (watcher._start_replay_fetch)
        client = types.SimpleNamespace(connected=False)
        f.rl_running = lambda: bool(client.connected) or opener.rl_running_strict()
    return f


@pytest.mark.parametrize("injected", [False, True])
def test_replay_fetch_poll_shares_the_snapshot(scan, tmp_path, injected):
    f = _fetcher(tmp_path, lambda: scan.now, injected=injected)
    start = scan.now
    while scan.now < start + 60.0:
        opener.rl_running()  # the overlay's 1 s check beside it
        f.tick(scan.now)
        scan.now += 1.0
    assert scan.snapshots <= 13, f"the fetch poll took {scan.snapshots} snapshots in 60 s (fresh every 5 s: 24+)"


@pytest.mark.parametrize("injected", [False, True])
def test_the_sign_in_guard_scans_fresh_every_time(scan, tmp_path, injected):
    f = _fetcher(tmp_path, lambda: scan.now, injected=injected)
    opener.rl_running()
    before = scan.snapshots
    assert f._rl_blocks_sign_in() is False
    assert f._rl_blocks_sign_in() is False
    assert scan.snapshots == before + 2, "the scan before the PsyNet sign-in is fresh, every time"
    scan.inventory = list(RUNNING)  # the game starts 0 s after a shared "not running"
    assert f._rl_blocks_sign_in() is True, "the guard sees a game the shared answer does not yet"
    assert opener.rl_running() is True


def test_the_close_debounce_reads_fresh(scan, tmp_path):
    f = _fetcher(tmp_path, lambda: scan.now)
    f._was_running = True
    f._closed_at = scan.now  # the exit was seen: the debounce runs
    f._close_session = lambda: []
    opener.rl_running()
    before = scan.snapshots
    f._next_rl = scan.now
    f.tick(scan.now)
    assert scan.snapshots == before + 1, "a debounce reading is fresh (a relaunch inside it keeps the run)"


def test_epic_refresh_guard_is_fresh(scan):
    from backpost import epic
    opener.rl_running()
    before = scan.snapshots
    assert epic._rl_running() is False and epic._rl_running() is False
    assert scan.snapshots == before + 2, "the Epic token refresh guard takes a fresh snapshot"


def test_vacuum_guard_is_fresh(scan, monkeypatch):
    from backpost import db, watcher
    seen = []
    monkeypatch.setattr(db, "compact", lambda con, rl_closed: seen.extend([rl_closed(), rl_closed()]))
    opener.rl_running()
    before = scan.snapshots
    watcher._live_events_compact(object())
    assert seen == [True, True] and scan.snapshots == before + 2, "the VACUUM guard takes a fresh snapshot"


def test_app_signal_guard_is_fresh(scan, monkeypatch):
    from backpost import watcher
    scan.inventory = list(RUNNING)
    opener.rl_running()
    scan.inventory = list(CLOSED)
    scan.now += 0.5  # the shared answer still says running; the game has just closed

    class Con:
        def execute(self, *a):
            return types.SimpleNamespace(fetchone=lambda: (None,))

    sent = []
    monkeypatch.setattr("backpost.epic.signed_in", lambda: True)
    monkeypatch.setattr("backpost.app.signal_session", lambda sid, **k: sent.append(sid) or False, raising=False)
    monkeypatch.setattr(watcher, "_send_failed", {})
    before = scan.snapshots
    watcher._signal_app(Con(), 7, "ready")
    assert scan.snapshots == before + 1, "the app signal guard takes a fresh snapshot"
    assert sent == [7], "the fresh snapshot saw the game closed, so the signal went out"


# --- 2. The overlay thread: blocks on its queue while the game is not seen; a queued command is served at once.
@pytest.fixture
def panel(monkeypatch, scan):
    from backpost import live, overlay
    monkeypatch.setattr(overlay, "rl_monitor_rect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(overlay, "rl_foreground", lambda: False)
    monkeypatch.setattr(opener, "rl_foreground", lambda: False)
    monkeypatch.setattr(opener, "foreground_desc", lambda: "explorer.exe Shell_TrayWnd")
    p = overlay.Overlay(playlists=[13])
    p.phase_fn = lambda: "unknown"
    p.freeplay_fn = lambda: live.FreePlaySnapshot()
    return p


class _SimTime:
    """Simulated time for the overlay loop: the wake event's and the stop event's waits advance it."""

    def __init__(self, scan, end):
        self.scan, self.end = scan, end
        self.timeouts = []

    def monotonic(self):
        return self.scan.now

    def time(self):
        return self.scan.now

    def advance(self, seconds):
        self.timeouts.append(seconds)
        self.scan.now += seconds


def _sim_loop(monkeypatch, panel, scan, seconds):
    from backpost import overlay
    sim = _SimTime(scan, scan.now + seconds)
    monkeypatch.setattr(overlay, "time", sim)
    ticks = []
    real_tick = panel._tick

    def tick(now):
        ticks.append(now)
        real_tick(now)

    panel._tick = tick

    class Stop:
        def is_set(self):
            return scan.now >= sim.end

        def wait(self, timeout):
            sim.advance(timeout)
            return self.is_set()

        def set(self):
            sim.end = scan.now

    class Wake:
        def wait(self, timeout):
            sim.advance(timeout)
            return False

        def clear(self):
            pass

    panel._debrief_stop = Stop()
    panel.q.wake = Wake()
    panel._run_debrief()
    return ticks, sim


def test_overlay_idle_loop_ticks_every_idle_wait_with_the_game_closed(monkeypatch, panel, scan):
    from backpost import overlay
    ticks, sim = _sim_loop(monkeypatch, panel, scan, 60.0)
    assert len(ticks) <= 60 / overlay.IDLE_WAIT_S + 1, f"{len(ticks)} overlay ticks in 60 s, game closed"
    assert set(sim.timeouts) == {overlay.IDLE_WAIT_S}, sim.timeouts
    assert 2.0 <= overlay.IDLE_WAIT_S <= 5.0
    assert scan.snapshots <= 60 / opener.NOT_SEEN_TTL_S + 1, f"{scan.snapshots} snapshots in 60 s"


def test_overlay_runs_full_speed_while_the_game_is_seen(monkeypatch, panel, scan):
    from backpost import overlay
    scan.handles = True
    scan.inventory = list(RUNNING)
    monkeypatch.setattr(panel, "_warm_start", lambda: None)  # no host process in this test
    ticks, sim = _sim_loop(monkeypatch, panel, scan, 5.0)
    assert set(sim.timeouts) == {overlay.POLL_MS / 1000}, "full speed while Rocket League is seen"
    assert len(ticks) >= 40


@pytest.mark.parametrize("busy", ["seen", "unknown", "host", "wanted", "report", "sheet"])
def test_overlay_is_not_idle_while_anything_is_up(panel, busy):
    assert panel._idle() is True
    if busy == "seen":
        panel._rl_seen = True
    elif busy == "unknown":
        panel._rl_was_running = True  # an unknown check counts as running
    elif busy == "host":
        panel.debrief_proc = object()
    elif busy == "wanted":
        panel._debrief_wanted = True
    elif busy == "report":
        panel.pending_report = "12"
    else:
        panel.controller.state = "sheet"
    assert panel._idle() is False, busy


def test_overlay_command_is_served_at_once_while_idle(monkeypatch, panel, scan):
    import threading
    from backpost import overlay
    monkeypatch.setattr(overlay, "IDLE_WAIT_S", 3600.0)  # served "at once" means long before this wait ends
    waiting = threading.Event()
    real_wait = panel._wait_idle

    def wait_idle():
        waiting.set()
        real_wait()

    panel._wait_idle = wait_idle
    served = threading.Event()

    def open_step(phase):
        if panel.pending_report == "42":
            served.set()
        panel.pending_report = None

    panel._open_step = open_step
    thread = threading.Thread(target=panel._run_debrief, daemon=True)
    thread.start()
    assert waiting.wait(30), "the overlay never went idle with the game closed"
    panel.q.put(("open", "42"))
    assert served.wait(30), "a queued open request waited for the idle timeout"
    panel.q.put(("quit",))
    thread.join(30)
    assert not thread.is_alive(), "a queued stop waited for the idle timeout"


# --- 3. The timed replay fetch while the game is closed: skipped when the game has not run since a good fetch.
class _FetchWorld:
    """A ReplayFetcher on a fake clock: Rocket League as a flag, the fetch itself counted (no Epic, no PsyNet)."""

    def __init__(self, tmp_path, monkeypatch, outcome="ok"):
        from backpost import replay_fetch
        monkeypatch.setattr(replay_fetch, "CLOSING", set())
        self.now = 0.0
        self.rl = False
        self.outcome = outcome
        self.fetches = []
        f = self.f = replay_fetch.ReplayFetcher(types.SimpleNamespace(data_dir=None), tmp_path, str(tmp_path / "x.db"),
                                                log=lambda line: None, clock=lambda: self.now)
        f._owed_checked = True
        f._open_left = lambda: False
        f._open_session = lambda: None
        f._close_session = lambda: []
        f.rl_running = lambda: self.rl
        f._next_timer = replay_fetch.STARTUP_DELAY_S  # f.start() sets this; no thread here

        def fetch_once():
            self.fetches.append(self.now)
            if self.outcome == "failed":
                f._failed = True
                f.last_error = "history: OSError"
            elif self.outcome == "signed out":
                f.last_error, f.signed_out = "signed out", True
            else:
                f.last_count, f.last_error = 0, None
            return 0

        f._fetch_once = fetch_once

    def run(self, seconds, step=1.0):
        end = self.now + seconds
        while self.now < end:
            self.now += step
            self.f.tick(self.now)


def test_timed_fetch_with_the_game_closed_runs_once_after_the_engine_start(tmp_path, monkeypatch):
    w = _FetchWorld(tmp_path, monkeypatch)
    w.run(24 * 3600.0, step=5.0)  # one idle day
    assert len(w.fetches) == 1, f"{len(w.fetches)} fetches in an idle day (the startup fetch only)"
    assert w.fetches[0] <= 35.0, "the first fetch after an engine start stays"
    assert w.f.timer_skips >= 20


def test_timed_fetch_runs_again_after_the_game_ran(tmp_path, monkeypatch):
    from backpost import replay_fetch
    w = _FetchWorld(tmp_path, monkeypatch)
    w.run(60.0)
    assert len(w.fetches) == 1
    w.rl = True
    w.run(600.0)
    w.rl = False
    w.run(30.0)
    assert len(w.fetches) == 2, "the fetch after a game session ends stays"
    w.run(3 * 3600.0)
    assert len(w.fetches) == 2, "after a good close fetch the timer is skipped"
    w.f._rl_ran = True  # e.g. a game seen between ticks that the close fetch did not cover
    w.f._next_timer = w.now + 1.0
    w.run(10.0)
    assert len(w.fetches) == 3, "the timer runs when the game ran since the last good fetch"
    assert replay_fetch.TIMER_S >= 45 * 60.0


@pytest.mark.parametrize("outcome", ["failed", "signed out"])
def test_timed_fetch_is_not_skipped_after_a_fetch_that_did_not_succeed(tmp_path, monkeypatch, outcome):
    w = _FetchWorld(tmp_path, monkeypatch, outcome=outcome)
    w.run(3 * 3600.0, step=5.0)
    assert len(w.fetches) >= 3, f"a {outcome} fetch must not stop the timer ({len(w.fetches)} fetches)"
    assert w.f.timer_skips == 0


def test_manual_fetch_is_never_skipped(tmp_path, monkeypatch):
    w = _FetchWorld(tmp_path, monkeypatch)
    w.run(60.0)
    assert w.f._timer_skip() is True
    w.f.fetch_now()
    w.f.fetch_now()
    assert len(w.fetches) == 3, "a manual fetch from the page runs whatever the timer rule says"


def test_a_match_not_published_keeps_the_next_timed_fetch(tmp_path, monkeypatch):
    from backpost import replay_fetch
    w = _FetchWorld(tmp_path, monkeypatch)
    w.run(60.0)
    f = w.f
    f._closing = [1]
    f._close_tries = replay_fetch.CLOSE_TRIES - 1
    f._connection = lambda: (None, False)
    f._missing = lambda con: {1: {"ABC"}}
    f._history_gap = lambda con, missing: 0
    f._finish_close = lambda: setattr(f, "_closing", [])
    f._after_close_try(w.now)
    assert f._timer_skip() is False, "a match not published yet keeps the next timed fetch"
    f._next_timer = w.now + 1.0
    w.run(10.0)
    assert len(w.fetches) == 2
    assert f._timer_skip() is True, "after that timed fetch succeeded, the idle rule applies again"


# --- 4. The tray status loop: every 5 s while the window is hidden and nothing changed, else every 2 s.
class _TrayWorld:
    def __init__(self, visible, states):
        from backpost import app as app_mod
        self.app_mod = app_mod
        self.states = list(states)  # one (engine state, has_latest) per pass
        self.timeouts = []
        self.i = -1
        a = self.a = app_mod._App.__new__(app_mod._App)
        a.window = types.SimpleNamespace(native=types.SimpleNamespace(Visible=visible))
        a.icon = types.SimpleNamespace(title="", update_menu=lambda: None)
        world = self

        class Quitting:
            def wait(self, timeout):
                world.timeouts.append(timeout)
                world.i += 1
                return world.i >= len(world.states)

        class Sup:
            def status(self):
                state = world.states[world.i][0]
                return types.SimpleNamespace(state=state, label=state.title())

        a.quitting, a.sup = Quitting(), Sup()
        a.has_latest = lambda *_: self.states[self.i][1]
        a._tray_menu_open = lambda: False


def test_tray_loop_slows_to_5_s_while_hidden_and_unchanged():
    w = _TrayWorld(False, [("watching", False)] * 6)
    w.a.watch_tooltip()
    assert w.timeouts[0] == w.app_mod.TRAY_POLL_S
    assert w.timeouts[1] == w.app_mod.TRAY_POLL_S, "the first pass set the title: a change"
    assert w.timeouts[2:] == [w.app_mod.TRAY_IDLE_POLL_S] * 5, w.timeouts
    assert w.app_mod.TRAY_IDLE_POLL_S == 5.0


def test_tray_loop_keeps_2_s_while_the_window_shows():
    w = _TrayWorld(True, [("watching", False)] * 6)
    w.a.watch_tooltip()
    assert set(w.timeouts) == {w.app_mod.TRAY_POLL_S}, w.timeouts


def test_tray_loop_shows_a_change_and_steps_short_after_it():
    states = [("watching", False)] * 3 + [("restarting", False)] + [("restarting", False)] * 2
    w = _TrayWorld(False, states)
    w.a.watch_tooltip()
    assert w.timeouts[3] == w.app_mod.TRAY_IDLE_POLL_S
    assert w.timeouts[4] == w.app_mod.TRAY_POLL_S, "after a change the next pass comes at the short step"
    assert w.timeouts[5] == w.app_mod.TRAY_IDLE_POLL_S
    assert w.a.icon.title.endswith("Restarting"), w.a.icon.title
