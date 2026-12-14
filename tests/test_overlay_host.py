"""Tests of the overlay host: paint, placement, warm host."""
from __future__ import annotations
import contextlib
import io
import threading
from pathlib import Path
from types import SimpleNamespace
import json
import time
import pytest
from backpost import debrief_ui, debriefwin
from backpost import debriefwin, live, opener, overlay


# --- debriefwin reveal rearm (was test_debriefwin_reveal_rearm.py) ---
# The host re-arms the page's paint flag after each
# placement of a surface that is not yet visible, and waits for `window.__painted` before alpha 255.
#
# In memory only: a fake user32, a fake page and a fake clock (the host pattern of tests/test_live_card.py
# FocusU32 / FocusPage). No window, no sleep, no browser.
#
# The seam these tests fix:
# - re-arm: one `evaluate_js` whose script calls `window.__repaint(` and does not name `__painted`; the page answers
#   True (armed) or False (function missing);
# - poll: the script `window.__painted===true`, unchanged;
# - clock: `backpost.debriefwin.time` (its `monotonic`); waits go through `self.stopped.wait(.016)`, unchanged.
#
# A surface that is not yet visible gets one `self.stopped.wait(REVEAL_SETTLE_S)` (0.05 s) after
# the last `__painted` poll and before the lock that sets alpha 255. The settle is told from a poll wait by its
# length; `Stopped.waits` holds the waits that went through `self.stopped.wait`.
HWND = 101
MONITOR = (0, 0, 1920, 1080)
POLL = "window.__painted===true"
NEVER = 10 ** 9
SETTLE = 0.05  # The value of debriefwin.REVEAL_SETTLE_S


def kind(script: str) -> str:
    """Which host evaluation a script is. The re-arm is told from a poll by `__repaint`."""
    if "__repaint" in script:
        return "rearm"
    if "__painted" in script:
        return "poll"
    if "backpost.card" in script:
        return "card"
    if "__overflow" in script:
        return "overflow"
    return "other"


class Clock:
    """Stands in for the `time` module inside backpost.debriefwin; only waits move it."""

    def __init__(self, calls):
        self.t, self.calls = 1000.0, calls

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.calls.append(("wait", seconds))
        self.t += seconds


class Stopped:
    """threading.Event stand-in for `_Host.stopped`: a wait costs fake time only. It is never set, unless
    `stop_on` names a wait length: the host then stops during the first wait of that length."""

    def __init__(self, clock, stop_on=None):
        self.clock, self.stop_on, self.flag, self.waits = clock, stop_on, False, []

    def is_set(self):
        return self.flag

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.clock.sleep(timeout or 0)
        if self.stop_on is not None and timeout == self.stop_on:
            self.flag = True
        return self.flag


class U32:
    def __init__(self, calls):
        self.calls = calls

    def SetLayeredWindowAttributes(self, hwnd, key, alpha, flags):
        self.calls.append(("alpha", alpha))
        return 1

    def ShowWindow(self, hwnd, cmd):
        self.calls.append(("show", cmd))
        return 1

    def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
        self.calls.append(("place", (x, y, w, h)))
        return 1


class Page:
    """The page as the Design describes it: `__painted` is true from an earlier render (stale) until a re-arm sets
    it false; it turns true again `frames` polls after the newest re-arm."""

    def __init__(self, calls, lock, frames=(2,), cards=(None,), rearm=True):
        self.calls, self.lock = calls, lock
        self.frames, self.cards, self.rearm = list(frames), list(cards), rearm
        self.painted_in = 0  # polls until the flag is true; 0 = true now (stale)
        self.scripts, self.locked_scripts, self.rearms = [], [], 0
        self.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: HWND))

    def evaluate_js(self, script):
        what = kind(script)
        self.scripts.append(script)
        self.calls.append((what,))
        if self.lock.locked():
            self.locked_scripts.append(script)
        if what == "card":
            return self.cards.pop(0) if len(self.cards) > 1 else self.cards[0]
        if what == "overflow":
            return ""
        if what == "rearm":
            self.rearms += 1
            answer = self.rearm[min(self.rearms, len(self.rearm)) - 1] if isinstance(self.rearm, list) else self.rearm
            if isinstance(answer, Exception):
                raise answer
            if answer is True:
                self.painted_in = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
            return answer
        if what == "poll":
            if self.painted_in:
                self.painted_in -= 1
                return False
            return True
        return True


def make_host(monkeypatch, visible=(), stop_on=None, **page):
    calls = []
    clock = Clock(calls)
    monkeypatch.setattr(debriefwin, "time", clock)
    h = object.__new__(debriefwin._Host)
    h._lock = threading.Lock()
    h.stopped = Stopped(clock, stop_on)
    h.u32 = U32(calls)
    h.windows = {"pill": Page(calls, h._lock, **page)}
    h.monitor, h.pill_box = MONITOR, debrief_ui.PILL_ANALYSING
    h.visible, h.interactive, h.payload = set(visible), False, None
    h.backed = {"pill", "sheet"}  # the black backing is already set; no WinForms call
    h._styles = lambda name, rect: (calls.append(("styles", rect)), HWND)[1]
    return h, calls, clock


def steps(calls):
    """The one recorded call list, without the entries the Design does not order."""
    return [c for c in calls if c[0] in ("alpha", "show", "place", "rearm", "poll")]


def timeline(calls):
    """`steps` plus every wait, in the order they happened."""
    return [c for c in calls if c[0] in ("alpha", "show", "place", "rearm", "poll", "wait")]


def box(height):
    x, y, width, _ = debrief_ui.PILL_ANALYSING
    return debrief_ui.place((x, y, width, height), MONITOR)


def test_fresh_surface_rearms_once_between_placement_and_first_poll(monkeypatch):
    """Alpha 0, show, placement, re-arm, the first `__painted` poll, alpha 255; one re-arm when the
    fitted rect equals the rect. The page's flag is stale-true, so a host that does not re-arm polls once."""
    h, calls, _ = make_host(monkeypatch, frames=(2,), cards=(None,))
    page = h.windows["pill"]
    h._reveal("pill")
    rect = debrief_ui.place(debrief_ui.PILL_ANALYSING, MONITOR)
    assert steps(calls) == [("alpha", 0), ("show", 4), ("place", rect), ("rearm",), ("poll",), ("poll",),
                            ("poll",), ("alpha", 255)], calls
    rearms = [s for s in page.scripts if kind(s) == "rearm"]
    assert len(rearms) == 1, page.scripts
    assert "window.__repaint(" in rearms[0] and "__painted" not in rearms[0], rearms
    assert [s for s in page.scripts if kind(s) == "poll"] == [POLL] * 3, page.scripts
    # the `_styles` call after the placement comes before the re-arm
    placed = calls.index(("place", rect))
    assert ("styles", rect) in calls[placed:calls.index(("rearm",))], calls
    # The two poll waits, then the one settle
    assert [c for c in calls if c[0] == "wait"] == [("wait", .016)] * 2 + [("wait", SETTLE)], calls
    assert page.locked_scripts == [], "no evaluate_js while the lock is held"
    assert "pill" in h.visible


def test_second_placement_rearms_and_waits_again(monkeypatch):
    """fitted != rect gives a second placement, a second re-arm and a further `__painted` wait before
    alpha 255."""
    h, calls, _ = make_host(monkeypatch, frames=(1, 2), cards=(100, 150))
    page = h.windows["pill"]
    h._reveal("pill")
    assert box(100) != box(150)
    assert steps(calls) == [("alpha", 0), ("show", 4), ("place", box(100)), ("rearm",), ("poll",), ("poll",),
                            ("place", box(150)), ("rearm",), ("poll",), ("poll",), ("poll",),
                            ("alpha", 255)], calls
    rearms = [s for s in page.scripts if kind(s) == "rearm"]
    assert len(rearms) == 2 and rearms[0] == rearms[1], "the second re-arm is the same script"
    assert page.locked_scripts == [], "no evaluate_js while the lock is held"
    assert "pill" in h.visible


@pytest.mark.parametrize("rearm, cards", [
    (False, (None,)),
    (RuntimeError("JavascriptException: window.__repaint is not a function"), (None,)),
    ([True, False], (100, 150)),
    ([True, RuntimeError("JavascriptException: page gone")], (100, 150)),
], ids=["false", "raises", "second-false", "second-raises"])
def test_failed_rearm_is_a_page_error_and_never_alpha_255(monkeypatch, rearm, cards):
    """A false answer or a failed evaluation raises _PageError; alpha 255 is never set, and
    `_show_or_log` hides the surface and logs it."""
    h, calls, _ = make_host(monkeypatch, frames=(1,), cards=cards, rearm=rearm)
    with pytest.raises(debriefwin._PageError):
        h._reveal("pill")
    assert ("rearm",) in calls, calls
    assert ("alpha", 255) not in calls and "pill" not in h.visible, calls

    h, calls, _ = make_host(monkeypatch, frames=(1,), cards=cards, rearm=rearm)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert h._show_or_log("pill") is False
    assert ("alpha", 255) not in calls and "pill" not in h.visible, calls
    assert steps(calls)[-1] == ("show", 0), calls  # hidden again
    assert "pill" in h.unpainted
    assert "debrief: pill page failed (reveal): _PageError" in out.getvalue(), out.getvalue()


def test_three_second_limit_covers_both_waits(monkeypatch):
    """One 3 s limit from the start of the reveal. The first wait takes 1.6 s of the fake clock; the
    second never paints and ends 3 s after the start, not 3 s after the second placement."""
    h, calls, clock = make_host(monkeypatch, frames=(100, NEVER), cards=(100, 150))
    start = clock.t
    with pytest.raises(debriefwin._PageError) as err:
        h._reveal("pill")
    elapsed = clock.t - start
    assert "did not paint in 3 s" in str(err.value), err.value
    assert [c for c in steps(calls) if c[0] in ("place", "rearm")] == [
        ("place", box(100)), ("rearm",), ("place", box(150)), ("rearm",)], "the second wait was not reached"
    assert 2.9 < elapsed < 3.1, f"both waits together took {elapsed:.3f} s of the clock"
    assert {c for c in calls if c[0] == "wait"} == {("wait", .016)}, "the 16 ms poll stays"
    assert ("alpha", 255) not in calls and "pill" not in h.visible


def test_visible_surface_is_revealed_without_rearm_or_poll(monkeypatch):
    """An already visible surface: no alpha 0, no re-arm, no poll, no wait."""
    h, calls, clock = make_host(monkeypatch, visible=("pill",), frames=(NEVER,), cards=(None,))
    start = clock.t
    h._reveal("pill")
    rect = debrief_ui.place(debrief_ui.PILL_ANALYSING, MONITOR)
    assert steps(calls) == [("show", 4), ("place", rect), ("alpha", 255)], calls
    assert clock.t == start and "pill" in h.visible
    # An already visible surface gets no settle
    assert [c for c in calls if c[0] == "wait"] == [] and h.stopped.waits == [], calls


def test_settle_constant_is_50_ms():
    """The module constant `REVEAL_SETTLE_S` is 0.05 s."""
    assert getattr(debriefwin, "REVEAL_SETTLE_S", None) == 0.05


def test_one_placement_settles_once_after_the_last_poll(monkeypatch):
    """fitted == rect. Exactly one `stopped.wait(0.05)`, after the last `__painted` poll and before
    alpha 255."""
    h, calls, _ = make_host(monkeypatch, frames=(2,), cards=(None,))
    h._reveal("pill")
    rect = debrief_ui.place(debrief_ui.PILL_ANALYSING, MONITOR)
    poll, wait = ("poll",), ("wait", .016)
    assert timeline(calls) == [("alpha", 0), ("show", 4), ("place", rect), ("rearm",), poll, wait, poll, wait, poll,
                               ("wait", SETTLE), ("alpha", 255)], calls
    assert h.stopped.waits == [.016, .016, SETTLE], "the settle goes through self.stopped.wait, once"
    assert h.windows["pill"].locked_scripts == [] and "pill" in h.visible


def test_two_placements_settle_once_after_the_second_wait(monkeypatch):
    """fitted != rect. No settle after the first paint wait; exactly one after the paint wait of the
    second placement, before alpha 255."""
    h, calls, _ = make_host(monkeypatch, frames=(1, 2), cards=(100, 150))
    h._reveal("pill")
    poll, wait = ("poll",), ("wait", .016)
    assert timeline(calls) == [("alpha", 0), ("show", 4), ("place", box(100)), ("rearm",), poll, wait, poll,
                               ("place", box(150)), ("rearm",), poll, wait, poll, wait, poll,
                               ("wait", SETTLE), ("alpha", 255)], calls
    assert h.stopped.waits == [.016] * 3 + [SETTLE], "the settle goes through self.stopped.wait, once"
    assert "pill" in h.visible


@pytest.mark.parametrize("frames, cards", [((2,), (None,)), ((1, 2), (100, 150))], ids=["one-placement", "two"])
def test_stopped_during_the_settle_never_sets_alpha_255(monkeypatch, frames, cards):
    """`stopped` is set during the settle: the reveal ends as for a stopped host (the window is hidden,
    alpha 255 is never set, the surface is not visible)."""
    h, calls, _ = make_host(monkeypatch, stop_on=SETTLE, frames=frames, cards=cards)
    h._reveal("pill")
    assert h.stopped.waits.count(SETTLE) == 1, f"no settle wait, so the host never stopped: {h.stopped.waits}"
    assert ("alpha", 255) not in calls and "pill" not in h.visible, calls
    assert timeline(calls)[-2:] == [("wait", SETTLE), ("show", 0)], calls  # hidden right after the settle


def test_settle_is_outside_the_three_second_limit(monkeypatch):
    """The paint arrives 2.976 s after the start; the settle ends after the 3 s limit and the surface
    is still revealed."""
    h, calls, clock = make_host(monkeypatch, frames=(186,), cards=(None,))
    start = clock.t
    h._reveal("pill")
    assert h.stopped.waits == [.016] * 186 + [SETTLE], h.stopped.waits[-3:]
    assert clock.t - start > 3, clock.t - start
    assert timeline(calls)[-2:] == [("wait", SETTLE), ("alpha", 255)] and "pill" in h.visible


# --- overlay warm host (was test_overlay_warm_host.py) ---
# The debrief host starts warm (hidden) once Rocket League is seen running outside a match and stays up through
# the matches, so the first pill of a session is a show, not a host start. A failed warm start leaves the cold start
# at the pill as it was, with one line. The host still stops with Rocket League's close and with the engine.
#
# Overlay side: a fake Popen / job / resume (the tests/test_watcher_config_and_startup.py pattern), no process.
# Host side: a fake user32 and fake windows; no window, no browser.
GUID_A = "B43A0000000000000000000000000000"
GUID_B = "B43B0000000000000000000000000000"


def ended_info(guid):
    return dict(match_guid=guid, own=2, opp=1, result="Win 2-1", owner_team=0, playlist=13, abandoned=False,
                ended_at=None, mode="3v3", overtime=False, line={"score": 300, "goals": 1, "assists": 0, "saves": 1,
                                                                    "shots": 3},
                live_metrics=None, goals=[])


def until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while not predicate() and time.monotonic() < end:
        time.sleep(0.005)
    return predicate()


class World:
    """Fake host processes, job objects and the Rocket League / phase inputs of one Overlay."""

    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)  # the live report is written under ./reports
        self.processes, self.events = [], []
        self.job_ok, self.resume_ok = [True], [True]
        self.rl, self.phase = [True], ["menu"]
        world = self

        class Stdin:
            def __init__(self):
                self.parts = []

            def write(self, text):
                self.parts.append(text)

            def flush(self):
                pass

            def close(self):
                pass

        class Process:
            def __init__(self, *args, **kwargs):
                self.pid = 9000 + len(world.processes)
                self._handle = self.pid
                self.stdin = Stdin()
                self.returncode = None
                world.processes.append(self)

            def ops(self):
                return [json.loads(line)["op"] for line in "".join(self.stdin.parts).splitlines()]

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                if self.returncode is None:
                    self.returncode = 1

        def job_for(proc):
            return proc.pid if self.job_ok[0] else None

        def terminate(job):
            self.events.append(("terminate", job))
            for proc in self.processes:
                if proc.pid == job and proc.returncode is None:
                    proc.returncode = 1

        monkeypatch.setattr(overlay.subprocess, "Popen", Process)
        monkeypatch.setattr(overlay, "_job_for", job_for)
        monkeypatch.setattr(overlay, "_ntdll", SimpleNamespace(
            NtResumeProcess=lambda handle: 0 if self.resume_ok[0] else 1), raising=False)
        monkeypatch.setattr(overlay.winjob, "terminate", terminate)
        monkeypatch.setattr(overlay.winjob, "close", lambda job: self.events.append(("close", job)))
        monkeypatch.setattr(overlay, "rl_monitor_rect", lambda: (0, 0, 1920, 1080))
        monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
        monkeypatch.setattr(opener, "rl_foreground", lambda: True)
        monkeypatch.setattr(opener, "rl_running", lambda: self.rl[0])
        monkeypatch.setattr(overlay, "host_pill_shown", lambda pid, u32=None: True)
        self.panel = overlay.Overlay(playlists=[13])
        self.panel.controller.rl_running = lambda: self.rl[0]
        self.panel.phase_fn = lambda: self.phase[0]
        self.panel.freeplay_fn = lambda: live.FreePlaySnapshot()

    def tick(self, n=1, recheck=True):
        for _ in range(n):
            if recheck:
                self.panel._rl_check_at = 0.0  # the Rocket League check runs on this tick
            self.panel._tick_debrief()

    def alive(self):
        return [proc for proc in self.processes if proc.returncode is None]


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def test_warm_host_starts_with_rocket_league_and_serves_every_pill(world, capsys):
    """Rocket League seen running in the menu: one hidden host starts before any match ends (no surface op is
    sent to it). It stays through a match (hide, never quit), shows both matches' pills, and stops when Rocket
    League closes; the next Rocket League run warms a new one."""
    panel = world.panel
    world.tick()
    assert len(world.processes) == 1, "no warm host with Rocket League running in the menu"
    host = world.processes[0]
    out = capsys.readouterr().out
    assert overlay.WARM_LINE.format(pid=host.pid) in out, out
    assert panel._debrief_wanted is False and panel.debrief_proc is host
    world.tick(3)
    assert len(world.processes) == 1, "one warm host, never a second"
    assert until(lambda: "pill" not in host.ops() and "sheet" not in host.ops()), host.ops()

    panel.q.put(("ended", ended_info(GUID_A)))
    world.tick()
    assert until(lambda: "pill" in host.ops()), host.ops()
    assert len(world.processes) == 1, "the first pill went to a new host, not the warm one"
    assert "debrief: pill shown ready" in capsys.readouterr().out
    payload_at, pill_at = host.ops().index("payload"), host.ops().index("pill")
    assert payload_at < pill_at, host.ops()

    world.phase[0] = "live"  # the next match: the controller hides and quits; the warm host only hides
    world.tick(2)
    assert until(lambda: host.ops()[-1] == "hide"), host.ops()
    assert "quit" not in host.ops() and host.returncode is None and panel.debrief_proc is host, host.ops()
    assert panel._debrief_wanted is False

    world.phase[0] = "menu"
    mark = len(host.ops())
    panel.q.put(("ended", ended_info(GUID_B)))
    world.tick()
    assert until(lambda: "pill" in host.ops()[mark:]), host.ops()
    assert len(world.processes) == 1, "the second match's pill needed a new host"

    world.rl[0] = False  # Rocket League closes: the host stops as before (quit, then the job)
    world.tick()
    assert panel.debrief_proc is None
    assert until(lambda: "quit" in host.ops() and ("terminate", host.pid) in world.events), (host.ops(), world.events)
    world.tick(3)
    assert len(world.processes) == 1, "a host started while Rocket League is closed"

    world.rl[0] = True
    world.tick()
    assert len(world.processes) == 2 and world.processes[1].returncode is None, "no warm host at the relaunch"
    assert "pill" not in world.processes[1].ops(), "a stale pill at the relaunch"


def test_no_warm_start_mid_match(world):
    """A warm start never begins in live play, a countdown or a goal replay; it waits for the menu or the end."""
    for phase in overlay.REPORT_HIDDEN_PHASES:
        world.phase[0] = phase
        world.tick(2)
    assert world.processes == [], "the host started mid-match"
    world.phase[0] = "menu"
    world.tick()
    assert len(world.processes) == 1


def test_no_warm_host_without_rocket_league(world):
    """Rocket League not running (or its check failing): no warm host, and the pill's cold start is as before."""
    world.rl[0] = False
    world.tick(3)
    assert world.processes == []


def test_failing_rl_check_never_warms(world, monkeypatch):
    def broken():
        raise OSError("snapshot failed")
    monkeypatch.setattr(opener, "rl_running", broken)
    world.tick(3)
    assert world.processes == [], "a warm host from a failed Rocket League check"


@pytest.mark.parametrize("code", [overlay.REPORT_NO_SAFE_WINDOW, 1])
def test_warm_host_exit_falls_back_to_the_cold_start(world, capsys, code):
    """The warm host exits before any surface was wanted: one line, no overlay-off fallback, no respawn count and no
    second warm start in this Rocket League run; the match end starts a host cold and shows the pill on it."""
    panel = world.panel
    world.tick()
    world.processes[0].returncode = code
    world.tick(3)
    out = capsys.readouterr().out
    assert out.count(overlay.WARM_FAILED_LINE.format(reason=f"exit {code}")) == 1, out
    assert "overlay off" not in out and panel.controller is not None, out
    assert len(world.processes) == 1 and panel.debrief_proc is None and panel._debrief_respawns == 0
    panel.q.put(("ended", ended_info(GUID_A)))
    world.tick()
    assert len(world.processes) == 2, "the cold start at the pill is gone"
    cold = world.processes[1]
    assert until(lambda: "pill" in cold.ops()), cold.ops()
    assert overlay.WARM_LINE.format(pid=cold.pid) not in capsys.readouterr().out, "the cold start is not warm"
    world.rl[0] = False
    world.tick()
    world.rl[0] = True
    world.tick()
    assert len(world.processes) == 3 and world.processes[2].returncode is None, "the next RL run warms again"


@pytest.mark.parametrize("flag, reason", [("job_ok", "no job object"), ("resume_ok", "host start failed")])
def test_warm_start_failure_keeps_the_overlay_on(world, capsys, flag, reason):
    """A warm start that cannot get its job or resume: one warm-failed line instead of the cold-start fallback; the
    match end's cold start still works."""
    getattr(world, flag)[0] = False
    world.tick(3)
    getattr(world, flag)[0] = True
    out = capsys.readouterr().out
    assert out.count(overlay.WARM_FAILED_LINE.format(reason=reason)) == 1, out
    assert "overlay off" not in out and world.panel.controller is not None, out
    started = len(world.processes)
    world.panel.q.put(("ended", ended_info(GUID_A)))
    world.tick()
    assert len(world.processes) == started + 1
    assert until(lambda: "pill" in world.processes[-1].ops()), world.processes[-1].ops()


def test_cold_start_failure_is_still_the_fallback(world, capsys):
    """Unchanged: with Rocket League closed there is no warm host; a failed start at the match end is the fallback."""
    world.rl[0] = False
    world.panel.controller.rl_running = lambda: True  # the live report is still built
    world.job_ok[0] = False
    world.panel.q.put(("ended", ended_info(GUID_A)))
    world.tick()
    out = capsys.readouterr().out
    assert "debrief: no job object; overlay off until restart" in out, out
    assert overlay.WARM_FAILED_LINE.split("(")[0] not in out


def test_engine_quit_stops_the_warm_host(world):
    """The overlay thread's quit (engine shutdown) stops a warm host, as it stops a shown one."""
    world.tick()
    host = world.processes[0]
    world.panel.q.put(("quit",))
    thread = threading.Thread(target=world.panel._run_debrief, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    assert until(lambda: "quit" in host.ops() and ("terminate", host.pid) in world.events), host.ops()
    assert world.panel.debrief_proc is None


# ---------- host side: warm = loaded, styled and hidden; nothing shown or focused until a pill op ----------
class HostU32:
    def __init__(self, calls):
        self.calls = calls

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, args))
            return 1
        return call


def test_host_warms_hidden_without_focus(monkeypatch, capsys):
    """The host creates every window hidden, unfocused and not on top; its warm-up (load, styles) shows nothing,
    takes no focus and sets no alpha; `debrief: host ready` is printed once it is warm."""
    calls, created = [], []

    class Window:
        def __init__(self, name):
            self.name = name
            self.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: 500 + len(created)))
            self.events = SimpleNamespace(loaded=Hook(), closed=Hook())

        def evaluate_js(self, script):
            calls.append(("js", self.name, script))
            return "object"

        def destroy(self):
            calls.append(("destroy", self.name))

    class Hook:
        def __iadd__(self, fn):
            if isinstance(getattr(fn, "__self__", None), threading.Event):
                fn()  # the page loaded at once
            return self

    def create_window(title, url, **kwargs):
        created.append((title, kwargs))
        return Window(title.rsplit(" ", 1)[1])

    monkeypatch.setattr(debriefwin, "_native_api", lambda: (HostU32(calls), HostU32(calls), lambda fn: fn))
    monkeypatch.setattr(debriefwin, "_set_activatable", lambda window, on: calls.append(("activatable", on)))
    host = debriefwin._Host()
    host.create(SimpleNamespace(create_window=create_window))
    assert [title for title, _ in created] == [f"Backpost debrief {n}" for n in ("pill", "sheet", "scrim", "lobby")]
    for title, kwargs in created:
        assert kwargs["hidden"] is True and kwargs["focus"] is False and kwargs["on_top"] is False, (title, kwargs)
    styled = []
    host._styles = lambda name, rect: styled.append(name)
    host.ops.put(None)  # the run loop ends right after the warm-up
    host.run()
    out = capsys.readouterr().out
    assert out.count("debrief: host ready ") == 1, out
    assert styled == ["pill", "sheet", "scrim", "lobby"] and ("activatable", True) not in calls, calls
    names = [c[0] for c in calls]
    assert "SetForegroundWindow" not in names and "SetLayeredWindowAttributes" not in names, calls
    shows = [c[1][1] for c in calls if c[0] == "ShowWindow"]
    assert all(cmd == 0 for cmd in shows), ("a window was shown during the warm-up", shows)
    assert host.visible == set()


# ---------- host-side resume on re-shown sheet close / failed show ----------
def _make_resume_rig(monkeypatch, tmp_path, grant_focus=True):
    """Real Overlay._tick_debrief() wired to a real debriefwin._Host through a shared fake user32."""
    from dataclasses import replace

    monkeypatch.chdir(tmp_path)
    rl_hwnd, other_hwnd = 77, 55
    pill_hwnd, sheet_hwnd, scrim_hwnd, lobby_hwnd = 101, 102, 103, 104
    rl_pid, host_pid, other_pid = 4200, 9100, 4300
    active = live.FreePlaySnapshot(active=True, session_id=1, speed_kmh=0.0)
    paused = replace(active, paused=True)
    idle = live.FreePlaySnapshot()
    calls = []
    clock = Clock(calls)
    monkeypatch.setattr(debriefwin, "time", clock)

    class ResumeU32:
        def __init__(self):
            self.fg = rl_hwnd
            self.grant = grant_focus
            self.ex = {}
            self.shown = set()
            self.esc_sends = []

        def GetForegroundWindow(self):
            return self.fg

        def SetForegroundWindow(self, hwnd):
            if hwnd != sheet_hwnd or self.grant:
                self.fg = hwnd
                return 1
            return 0

        def ShowWindow(self, hwnd, cmd):
            if cmd:
                self.shown.add(hwnd)
            else:
                self.shown.discard(hwnd)
            return 1

        def IsWindowVisible(self, hwnd):
            return 1 if hwnd in self.shown else 0

        def GetWindowLongPtrW(self, hwnd, index):
            return self.ex.get(hwnd, 0)

        def SetWindowLongPtrW(self, hwnd, index, value):
            old, self.ex[hwnd] = self.ex.get(hwnd, 0), value
            return old

        def GetAsyncKeyState(self, vk):
            return 0

        def GetSystemMetrics(self, index):
            return {0: 1920, 1: 1080}.get(index, 0)

        def SendInput(self, count, inputs, size):
            self.esc_sends.append(self.fg)
            return count

        def EnumChildWindows(self, hwnd, callback, lparam):
            return 1

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            return lambda *args: 1

    class ResumePage:
        def __init__(self, hwnd):
            self.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: hwnd))
            self.focus = False
            self.repaint_ok = True
            self.js_fail = False

        def evaluate_js(self, script):
            if self.js_fail and "backpost.op" in script:
                raise RuntimeError("sheet page unavailable")
            if "__repaint" in script:
                return self.repaint_ok
            if "__painted" in script:
                return True
            if "backpost.card" in script:
                return None
            if "__overflow" in script:
                return ""
            return True

    class ResumeEscKey:
        def __init__(self):
            self.held = False

        def set(self, on):
            self.held = bool(on)
            return self.held

    fake_u32 = ResumeU32()
    gdi = SimpleNamespace(CreateRoundRectRgn=lambda *a: 1, DeleteObject=lambda *a: 1)
    monkeypatch.setattr(debriefwin, "_native_api", lambda: (fake_u32, gdi, lambda fn: fn))
    monkeypatch.setattr(debriefwin, "_user32", lambda: fake_u32)
    monkeypatch.setattr(debriefwin, "_set_activatable", lambda window, on: None)
    pids = {rl_hwnd: rl_pid, sheet_hwnd: host_pid, other_hwnd: other_pid}
    descs = {
        rl_hwnd: "rocketleague.exe LaunchUnrealUWindowsClient",
        sheet_hwnd: "python.exe WindowsForms10",
        other_hwnd: "discord.exe Chrome_WidgetWin_1",
    }
    monkeypatch.setattr(overlay, "_u32", fake_u32)
    monkeypatch.setattr(overlay, "rl_main_window", lambda: rl_hwnd)
    monkeypatch.setattr(overlay, "rl_main_front", lambda u32=None: fake_u32.fg == rl_hwnd)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: fake_u32.fg == rl_hwnd)
    monkeypatch.setattr(opener, "rl_foreground", lambda: fake_u32.fg == rl_hwnd)
    monkeypatch.setattr(opener, "rl_running", lambda: True)
    monkeypatch.setattr(opener, "foreground_pid", lambda: pids.get(fake_u32.fg, 0))
    monkeypatch.setattr(opener, "window_pid", lambda hwnd: pids.get(hwnd, 0), raising=False)
    monkeypatch.setattr(opener, "foreground_desc", lambda: descs.get(fake_u32.fg, ""))
    monkeypatch.setattr(opener, "window_desc", lambda hwnd: descs.get(hwnd, ""), raising=False)
    monkeypatch.setattr(opener, "_processes", lambda: [])
    monkeypatch.setattr(overlay, "host_window",
                        lambda pid, title, u32=None: sheet_hwnd if (pid == host_pid and title == overlay.SHEET_TITLE)
                        else None)
    monkeypatch.setattr(overlay, "host_pill_shown", lambda pid, u32=None: pill_hwnd in fake_u32.shown)
    now = [1000.0]
    monkeypatch.setattr(overlay, "_now", lambda: now[0])

    host = debriefwin._Host()
    host.stopped = Stopped(clock)
    host.backed = set(debriefwin.SURFACES)
    host.windows = {
        "pill": ResumePage(pill_hwnd),
        "sheet": ResumePage(sheet_hwnd),
        "scrim": ResumePage(scrim_hwnd),
        "lobby": ResumePage(lobby_hwnd),
    }
    for event in host.loaded.values():
        event.set()
    host.esc_key = ResumeEscKey()

    sent_ops = []

    def dispatch_line(line):
        msg = debriefwin.parse_line(line)
        if msg is not None:
            sent_ops.append(msg)
            host.dispatch(msg)

    panel = overlay.Overlay(playlists=[13])
    panel.controller.rl_running = lambda: True
    panel.controller.pause_allowed = lambda: True
    snap = [idle]
    phase = ["ended"]
    panel.phase_fn = lambda: phase[0]
    panel.freeplay_fn = lambda: snap[0]
    panel._supervise_debrief = lambda p: None
    panel._check_rl_closed = lambda: None
    panel._allow_host_foreground = lambda: None
    panel.debrief_proc = SimpleNamespace(pid=host_pid, poll=lambda: None, returncode=None)
    panel._debrief_writer_q = SimpleNamespace(put=dispatch_line)

    def tick(new_snap=None, new_phase=None, fg=None, advance_s=0.0):
        if new_snap is not None:
            snap[0] = new_snap
        if new_phase is not None:
            phase[0] = new_phase
        if fg is not None:
            fake_u32.fg = fg
        now[0] += advance_s
        panel._tick_debrief()

    def open_and_alt_tab_away(skip_paused_tick=False):
        panel.q.put(("ended", ended_info(GUID_A)))
        tick(idle, "ended", rl_hwnd)
        panel.q.put(("toggle",))
        tick(active, "menu", rl_hwnd)
        assert fake_u32.esc_sends == [rl_hwnd] and sheet_hwnd in fake_u32.shown, (fake_u32.esc_sends, fake_u32.shown)
        if not skip_paused_tick:
            tick(paused, "menu")
        # Alt+Tab away past the away debounce
        mark = len(sent_ops)
        tick(paused, "menu", other_hwnd)
        tick(paused, "menu", other_hwnd, advance_s=overlay.FOREGROUND_HIDE_S + 0.1)
        assert sheet_hwnd not in fake_u32.shown
        assert [op for op in sent_ops[mark:] if op["op"] == "hide"] == [{"op": "hide", "rl_paused": True}]
        assert fake_u32.esc_sends == [rl_hwnd], "no resume while another app holds the front"

    return SimpleNamespace(
        panel=panel, host=host, u32=fake_u32, sent_ops=sent_ops, tick=tick,
        open_and_alt_tab_away=open_and_alt_tab_away,
        active=active, paused=paused, rl_hwnd=rl_hwnd, sheet_hwnd=sheet_hwnd, other_hwnd=other_hwnd,
    )


def test_reshown_sheet_closed_before_next_poll_resumes_once(monkeypatch, tmp_path):
    """Tick R re-shows the sheet after Alt+Tab; the owner closes it before tick R+1 (before the overlay can
    learn the re-shown sheet window). The host resumes Free Play once and leaves no resume owed."""
    rig = _make_resume_rig(monkeypatch, tmp_path)
    rig.open_and_alt_tab_away()
    # Tick R: Alt+Tab back to Rocket League; sheet re-shows over paused Free Play with no resume yet
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    assert rig.sheet_hwnd in rig.u32.shown and rig.u32.esc_sends == [rig.rl_hwnd], (rig.u32.shown, rig.u32.esc_sends)
    # Owner closes the sheet within 100 ms (before tick R+1)
    rig.host.page_close("esc")
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd], "close before next poll must still resume Free Play once"
    assert rig.sheet_hwnd not in rig.u32.shown
    # Tick R+1 and R+2 (sheet already hidden, RL now unpaused): no second resume
    rig.tick(rig.active, "menu", rig.rl_hwnd)
    rig.tick(rig.active, "menu", rig.rl_hwnd)
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd]
    # Even a later engine rl-resume nudge is ignored (no double resume)
    rig.host.dispatch({"op": "rl", "paused": True, "resume": True})
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd]


@pytest.mark.parametrize("failure", ["reveal", "js"])
def test_reshown_sheet_that_cannot_show_resumes_once(monkeypatch, tmp_path, failure):
    """When the host cannot show the re-shown sheet (paint failure or page JS error), it resumes Free Play once
    right away and leaves no resume owed."""
    rig = _make_resume_rig(monkeypatch, tmp_path)
    rig.open_and_alt_tab_away()
    if failure == "reveal":
        rig.host.windows["sheet"].repaint_ok = False
    else:
        rig.host.windows["sheet"].js_fail = True
    # Tick R: Alt+Tab back; re-show fails on the host
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    assert rig.sheet_hwnd not in rig.u32.shown
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd], f"failed re-show ({failure}) must resume Free Play once"
    # Subsequent ticks and a late engine nudge send no second resume
    rig.tick(rig.active, "menu", rig.rl_hwnd)
    rig.host.dispatch({"op": "rl", "paused": True, "resume": True})
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd]


def test_reshown_sheet_normal_close_after_poll_resumes_once_no_double(monkeypatch, tmp_path):
    """When the overlay sees the re-shown sheet and later calls host_closed on close, the host's close resume
    and the engine's follow-up rl resume nudge still produce exactly one Esc (never two)."""
    rig = _make_resume_rig(monkeypatch, tmp_path)
    rig.open_and_alt_tab_away()
    # Tick R: re-show
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    assert rig.sheet_hwnd in rig.u32.shown and rig.u32.esc_sends == [rig.rl_hwnd]
    # Tick R+1: sheet holds foreground, overlay learns sheet hwnd; still paused
    rig.tick(rig.paused, "menu")
    assert rig.u32.fg == rig.sheet_hwnd and rig.sheet_hwnd in rig.u32.shown and rig.u32.esc_sends == [rig.rl_hwnd]
    # Owner closes the sheet via page Esc
    rig.host.page_close("esc")
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd] and rig.sheet_hwnd not in rig.u32.shown
    # Tick R+2: overlay sees sheet window gone -> calls host_closed -> engine sends rl resume nudge
    mark = len(rig.sent_ops)
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    assert rig.panel.controller.state != "sheet"
    assert [op for op in rig.sent_ops[mark:] if op["op"] == "rl" and op.get("resume")] == [
        {"op": "rl", "paused": True, "resume": True}]
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd], "engine nudge after host close must not send a second Esc"


def test_reshown_sheet_unfocused_esc_close_before_next_poll_resumes_once(monkeypatch, tmp_path):
    """Unfocused re-shown sheet (focus refused) closed by the Esc hotkey before tick R+1 resumes once."""
    rig = _make_resume_rig(monkeypatch, tmp_path, grant_focus=False)
    rig.open_and_alt_tab_away()
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    assert rig.sheet_hwnd in rig.u32.shown and rig.u32.fg == rig.rl_hwnd and rig.u32.esc_sends == [rig.rl_hwnd]
    rig.host.esc_key.held = False
    rig.host.esc_pressed()
    while not rig.host.ops.empty():
        rig.host.dispatch(rig.host.ops.get_nowait())
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd] and rig.sheet_hwnd not in rig.u32.shown
    rig.tick(rig.active, "menu", rig.rl_hwnd)
    rig.host.dispatch({"op": "rl", "paused": True, "resume": True})
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd]


def test_alt_tab_away_before_paused_rl_op_still_resumes_on_fast_close(monkeypatch, tmp_path):
    """Alt+Tab away on the first paused tick (no prior rl paused=True op) still resumes once on fast close."""
    rig = _make_resume_rig(monkeypatch, tmp_path)
    rig.open_and_alt_tab_away(skip_paused_tick=True)
    mark = len(rig.sent_ops)
    rig.tick(rig.paused, "menu", rig.rl_hwnd)
    rl_and_sheet = [op for op in rig.sent_ops[mark:] if op["op"] in ("rl", "sheet")]
    assert [op["op"] for op in rl_and_sheet] == ["rl", "sheet"] and rl_and_sheet[0] == {"op": "rl", "paused": True}, (
        rl_and_sheet)
    assert rig.sheet_hwnd in rig.u32.shown and rig.u32.esc_sends == [rig.rl_hwnd]
    rig.host.page_close("esc")
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd] and rig.sheet_hwnd not in rig.u32.shown
    rig.host.dispatch({"op": "rl", "paused": True, "resume": True})
    assert rig.u32.esc_sends == [rig.rl_hwnd, rig.rl_hwnd]
