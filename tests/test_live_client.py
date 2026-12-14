"""Tests of the live client: the controller and its fault reports."""
from __future__ import annotations
from pathlib import Path
import re
import pytest


# --- live error report ---
# The live client never hides a fault.
#
# The first error of a kind (type + catch site + raise site) logs its line and the full traceback; repeats are counted
# with a line at the 10th, 100th, 1000th and a total at session close and shutdown; the kind table has a cap; the
# traceback lines never change the app's status (app_engine._apply_line) or the headless gate (playback._error_line).
@pytest.fixture
def client(tmp_path):
    from backpost import live
    return live.LiveClient(["Steam|1|0"], tmp_path / "backpost.db")


def _raise_a(text):
    raise ValueError(text)


def _raise_b(text):
    raise ValueError(text)


def _fail(client, where, fn, text):
    try:
        fn(text)
    except Exception as exc:  # the catch site under test
        client._report(where, exc)


def _fail_other_site(client, where, fn, text):
    try:
        fn(text)
    except Exception as exc:  # a second catch site
        client._report(where, exc)


def test_first_error_logs_the_line_and_the_full_traceback(client, capsys):
    capsys.readouterr()
    _fail(client, "message", _raise_a, "bad payload 1")
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "live: message error ValueError: bad payload 1", lines
    trace = lines[1:]
    assert trace and all(x.startswith("live: message trace | ") for x in trace), lines
    body = "\n".join(trace)
    assert "most recent call last" in body and "_raise_a" in body and "_fail" in body, body
    assert Path(__file__).name in body, body  # the raise site's file (this test file)
    assert trace[-1].endswith("ValueError: bad payload 1"), trace


def test_traceback_lines_keep_the_status_and_gate_protocols(client, capsys):
    from backpost import app_engine, playback
    capsys.readouterr()
    _fail(client, "message", _raise_a, "watching ERROR report failed\nTraceback error x")
    lines = capsys.readouterr().out.splitlines()
    head, trace = lines[0], lines[1:]
    assert playback._error_line(head), head  # the error itself still fails a headless run
    for row in trace:
        assert not playback._error_line(row), row
        assert "Traceback" not in row and "ERROR " not in row, row
    for row in lines:
        status = app_engine.Status()
        app_engine._apply_line(status, row)
        assert status.state == "starting" and status.rl_connected is False, (row, status)
        assert not status.replay_folder_missing, row


def test_repeats_are_counted_at_a_bounded_rate(client, capsys):
    capsys.readouterr()
    for i in range(1, 1001):
        _fail(client, "message", _raise_a, f"bad payload {i}")
    lines = capsys.readouterr().out.splitlines()
    heads = [x for x in lines if " trace | " not in x]
    assert heads[0] == "live: message error ValueError: bad payload 1", heads
    counted = heads[1:]
    assert len(counted) == 3, counted
    for n, row in zip((10, 100, 1000), counted):
        here = Path(__file__).name
        assert row.startswith(f"live: message error ValueError x{n} at {here}:"), row
        assert f"(raised {here}:" in row and row.endswith(f"; latest: bad payload {n}"), row
    assert len([x for x in lines if " trace | " in x]) < 20, "one traceback only"


def test_session_close_and_shutdown_print_the_total(client, capsys):
    capsys.readouterr()
    for i in range(1, 15):
        _fail(client, "message", _raise_a, f"m{i}")
    capsys.readouterr()
    client._report_totals()
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and out[0].startswith("live: message error ValueError total 14 at "), out
    assert out[0].endswith("; latest: m14"), out
    client._report_totals()
    assert capsys.readouterr().out == "", "no new repeats, no line"
    _fail(client, "message", _raise_a, "m15")
    capsys.readouterr()
    client.shutdown()
    out = capsys.readouterr().out.splitlines()
    assert [x for x in out if " total " in x] == [x for x in out if x.startswith("live: message error ValueError total 15")]
    assert any(x.endswith("; latest: m15") for x in out), out


def test_single_error_has_no_total_line(client, capsys):
    _fail(client, "stream", _raise_a, "once")
    capsys.readouterr()
    client._report_totals()
    assert capsys.readouterr().out == ""


def test_same_type_other_place_is_a_new_kind(client, capsys):
    capsys.readouterr()
    _fail(client, "message", _raise_a, "first")
    _fail(client, "message", _raise_b, "other raise site")
    _fail_other_site(client, "message", _raise_a, "other catch site")
    _fail(client, "store", _raise_a, "other where")
    _fail(client, "message", _raise_a, "repeat")
    lines = capsys.readouterr().out.splitlines()
    heads = [x for x in lines if " trace | " not in x]
    assert heads == ["live: message error ValueError: first",
                     "live: message error ValueError: other raise site",
                     "live: message error ValueError: other catch site",
                     "live: store error ValueError: other where"], heads
    assert sum(1 for x in lines if x.endswith("most recent call last):")) == 4, lines


def test_never_raised_exception_still_reports(client, capsys):
    capsys.readouterr()
    client._report("store", RuntimeError("built, not raised"))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "live: store error RuntimeError: built, not raised", lines
    assert lines[1:] and lines[-1].endswith("RuntimeError: built, not raised"), lines


def test_kind_table_is_capped(client, capsys, monkeypatch):
    from backpost import logutil
    cap, reports = 3, 50
    client._faults = logutil.Tally(max_kinds=cap)
    capsys.readouterr()
    for i in range(reports):
        client._report(f"w{i}", KeyError(i))
    assert len(client._faults) == 4  # three kinds plus the shared overflow kind
    lines = capsys.readouterr().out.splitlines()
    heads = [x for x in lines if " trace | " not in x]
    assert heads[:3] == ["live: w0 error KeyError: 0", "live: w1 error KeyError: 1", "live: w2 error KeyError: 2"]
    assert heads[3] == "live: w3 error KeyError: 3" and "kinds over 3" in heads[4], heads
    assert client._faults.count(logutil.OTHER_KIND) == reports - cap, "every report past the cap goes to the overflow kind"
    assert len(heads) == 6, heads  # overflow repeats: x10 at the 10th, nothing until the 100th


def test_long_traceback_is_bounded(client, capsys):
    def chained(n):  # a chain of n exceptions, each raised while handling the one before (many traceback lines)
        try:
            if n == 0:
                raise RuntimeError("root " + "x" * 900)
            chained(n - 1)
        except RuntimeError as exc:
            raise RuntimeError(f"level {n}") from exc

    capsys.readouterr()
    _fail(client, "message", lambda _t: chained(40), "")
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "live: message error RuntimeError: level 40", lines[0]
    assert len(lines) <= 1 + 60, len(lines)
    assert any("lines cut" in x for x in lines), lines
    assert lines[-1].endswith("RuntimeError: level 40"), lines[-1]
    assert all(len(x) < 500 for x in lines)


def test_logutil_milestones():
    from backpost import logutil
    assert [n for n in range(1, 20001) if logutil.milestone(n)] == [10, 100, 1000, 10000]


def test_once_warning_repeats_are_counted(capsys):
    from backpost import logutil, playback
    logutil.reset()
    try:
        capsys.readouterr()
        for i in range(1, 101):
            logutil.warn("overlay", OSError(f"paint {i}"), "paint", once="paint-test")
        lines = capsys.readouterr().out.splitlines()
        assert lines == ["overlay: warning paint: OSError: paint 1",
                         "overlay: warning paint: OSError: paint 10 (repeat count 10, key paint-test)",
                         "overlay: warning paint: OSError: paint 100 (repeat count 100, key paint-test)"], lines
        logutil.warn("overlay", OSError("paint ERROR last"), "paint", once="paint-test")
        logutil.warn_totals()
        lines = capsys.readouterr().out.splitlines()
        assert lines == ["overlay: warning paint: OSError: paint err last (total count 101, key paint-test)"], lines
        assert not any(map(playback._error_line, lines))
        logutil.warn_totals()
        assert capsys.readouterr().out == ""
    finally:
        logutil.reset()


def test_trace_lines_are_sanitised():
    from backpost import logutil, playback
    try:
        raise ValueError("ERROR x report failed error y")
    except ValueError as exc:
        rows = logutil.trace_lines(exc, "live: message trace ")
    assert rows[0] == "live: message trace | traceback (most recent call last):", rows
    assert not any(map(playback._error_line, rows)), rows


# ----- the two global hotkeys (ids 1 and 2) are registered only while Rocket League runs -----
# Fake user32 only (the `overlay._u32` SimpleNamespace of the block above): no real global hotkey is ever
# registered. Rocket League is driven through `opener.rl_running` (monkeypatched) and the overlay's own tick methods.
# Names the implementer must keep (all exist on main 92594e0c): `Overlay._hotkeys` (the thread body),
# `Overlay._hotkey_tid`, `Overlay._rl_check_at` (the once-a-second throttle of the Rocket League check: the rig sets
# it to 0.0 so the next tick probes at once, no sleep), `Overlay._tick` / `_tick_off` / `_tick_debrief`. The hotkey
# thread learns of both edges through `_u32.PostThreadMessageW` and its `_u32.GetMessageW` loop (WM_MAIN_KEYS).
def _hotkey_rig(monkeypatch, *, controller=True, failing=()):
    import queue
    import threading
    import time
    from types import SimpleNamespace

    from backpost import opener, overlay

    inbox, calls = queue.Queue(), []
    entered, posted = [0], [0]  # GetMessageW entries; messages put on the fake thread queue
    failing = set(failing)  # ids whose RegisterHotKey fails (returns 0: the chord is in use)

    def register(hwnd, ident, mods, vk):
        calls.append(("register", ident, threading.get_ident()))
        return 0 if ident in failing else 1

    def unregister(hwnd, ident):
        calls.append(("unregister", ident, threading.get_ident()))
        return 1

    def get_message(ptr, hwnd, low, high):
        entered[0] += 1
        try:
            item = inbox.get(timeout=30)
        except queue.Empty:
            return 0
        if item is None:
            return 0
        if isinstance(item, BaseException):  # The message loop fails (rig.crash)
            raise item
        msg = getattr(ptr, "_obj", None) or ptr.contents
        msg.message, msg.wParam, msg.lParam = item
        return 1

    def post(item):
        posted[0] += 1
        inbox.put(item)

    attempts, plan = [], []  # Every PostThreadMessageW call as (message, wParam); the next calls' outcomes

    def post_thread(tid, message, wparam, lparam):
        """One outcome is taken from `plan` per call (default 1, the message is delivered). 0: the post fails
        and nothing is delivered; an exception instance: the call raises it and nothing is delivered."""
        attempts.append((message, wparam))
        outcome = plan.pop(0) if plan else 1
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome:
            post((message, wparam, lparam))
        return outcome

    monkeypatch.setattr(overlay, "_u32", SimpleNamespace(
        RegisterHotKey=register, UnregisterHotKey=unregister, GetMessageW=get_message,
        PostThreadMessageW=post_thread, PeekMessageW=lambda *args: 0, GetForegroundWindow=lambda: 0))
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    rl = [False]  # False / True, or an exception the probe raises

    def rl_running():
        if isinstance(rl[0], BaseException):
            raise rl[0]
        return rl[0]

    monkeypatch.setattr(opener, "rl_running", rl_running)
    panel = overlay.Overlay(playlists=[13])
    panel.phase_fn = lambda: "menu"
    panel._supervise_debrief = lambda phase: None  # no host process in these tests
    if not controller:
        panel.controller = None  # the off state (a debrief fallback)
    rig = SimpleNamespace(panel=panel, calls=calls, failing=failing, rl=rl, overlay=overlay, attempts=attempts,
                          plan=plan)

    def until(predicate):
        deadline = time.monotonic() + 15  # generous under load; returns as soon as it holds
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.002)
        return predicate()

    def settle():
        """The hotkey thread handled every posted message and waits in GetMessageW again."""
        assert until(lambda: entered[0] == posted[0] + 1 or not rig.thread.is_alive()), (
            "hotkey thread not idle", entered, posted, calls)
        assert rig.thread.is_alive(), ("the hotkey thread ended", calls)

    def start():
        rig.thread = threading.Thread(target=panel._hotkeys, daemon=True)
        rig.thread.start()
        settle()
        assert panel._hotkey_tid is not None

    def tick(running, via="_tick_debrief"):
        """One overlay tick whose Rocket League check probes now and sees `running`."""
        rl[0] = running
        panel._rl_check_at = 0.0
        if via == "_tick":
            panel._tick(time.monotonic())
        else:
            getattr(panel, via)()
        settle()

    def press(ident):
        post((overlay.WM_HOTKEY, ident, 0))
        settle()

    def drain():
        out = []
        while not panel.q.empty():
            out.append(panel.q.get_nowait())
        return out

    def held():
        """Ids registered with success and not unregistered since."""
        ids = set()
        for kind, ident, _ in list(calls):
            if kind == "register" and ident not in failing:
                ids.add(ident)
            elif kind == "unregister":
                ids.discard(ident)
        return ids

    def stop():
        inbox.put(None)
        rig.thread.join(15)
        assert not rig.thread.is_alive()

    def crash(exc):
        """GetMessageW raises `exc` on the hotkey thread; the thread ends through its exception handler."""
        inbox.put(exc)
        rig.thread.join(15)
        assert not rig.thread.is_alive()

    rig.start, rig.tick, rig.press, rig.drain, rig.held, rig.stop, rig.settle, rig.crash = (
        start, tick, press, drain, held, stop, settle, crash)
    return rig


def _main_thread_calls(calls, kind=None):
    """The calls for ids 1, 2 and 6 (the toggle, report and lobby hotkeys), optionally of one kind."""
    return [c for c in calls if c[1] in (1, 2, 6) and (kind is None or c[0] == kind)]


def test_hotkeys_register_on_rl_start_and_unregister_on_close(monkeypatch):
    """Nothing at thread start with Rocket League closed; the closed-to-running edge registers ids 1 and
    2 on the hotkey thread and queues the chords message; running-to-closed unregisters both; a second start
    registers again; WM_HOTKEY 1 / 2 while registered queue ("toggle",) / ("report",)."""
    import threading
    rig = _hotkey_rig(monkeypatch)
    panel, calls, overlay = rig.panel, rig.calls, rig.overlay
    rig.start()
    assert _main_thread_calls(calls) == [], ("a hotkey call at thread start, Rocket League closed", calls)
    rig.tick(False)
    assert _main_thread_calls(calls) == [] and rig.held() == set(), ("registered while Rocket League is closed", calls)
    rig.drain()
    for start in (1, 2):
        mark = len(calls)
        rig.tick(True)
        assert sorted(c[1] for c in _main_thread_calls(calls[mark:], "register")) == [1, 2, 6], (start, calls[mark:])
        assert _main_thread_calls(calls[mark:], "unregister") == [], (start, calls[mark:])
        assert {c[2] for c in calls[mark:]} == {rig.thread.ident} != {threading.get_ident()}, (
            "RegisterHotKey outside the hotkey thread", start, calls[mark:])
        assert rig.held() == {1, 2, 6} and panel.hotkey_ok == {"toggle": True, "report": True, "lobby": True}, (start, panel.hotkey_ok)
        chords = [m for m in rig.drain() if m[0] == "chords"]
        assert chords == [("chords", {"report": overlay.DEFAULT_REPORT, "hide": overlay.DEFAULT_TOGGLE})], (
            "one chords message after every register pass", start, chords)
        rig.tick(True)  # no edge: nothing more
        assert len(calls) == mark + 3 and not [m for m in rig.drain() if m[0] == "chords"], (start, calls[mark:])
        rig.press(1)
        rig.press(2)
        assert rig.drain() == [("toggle",), ("report",)], start
        mark = len(calls)
        rig.tick(False)
        assert sorted(c[1] for c in _main_thread_calls(calls[mark:], "unregister")) == [1, 2, 6], (start, calls[mark:])
        assert _main_thread_calls(calls[mark:], "register") == [], (start, calls[mark:])
        assert {c[2] for c in calls[mark:]} == {rig.thread.ident}, (
            "UnregisterHotKey outside the hotkey thread", start, calls[mark:])
        assert rig.held() == set(), (start, calls)
        rig.drain()
        mark = len(calls)
        rig.tick(False)  # no edge: nothing more
        assert calls[mark:] == [], (start, calls[mark:])
    rig.stop()


def test_engine_start_with_rl_running_registers_on_first_check(monkeypatch):
    """Rocket League already runs at engine start: the thread itself registers nothing; the overlay's first
    check does."""
    rig = _hotkey_rig(monkeypatch)
    rig.rl[0] = True
    rig.start()
    assert _main_thread_calls(rig.calls) == [], ("registered at thread start, before any check", rig.calls)
    rig.tick(True)
    assert sorted(c[1] for c in _main_thread_calls(rig.calls, "register")) == [1, 2, 6] and rig.held() == {1, 2, 6}, rig.calls
    assert {c[2] for c in rig.calls} == {rig.thread.ident}, rig.calls
    rig.press(2)
    assert ("report",) in rig.drain()
    rig.stop()


def test_probe_error_counts_as_running_and_registers(monkeypatch):
    """A probe that raises counts as running: the hotkeys register; a later clean "closed" unregisters."""
    rig = _hotkey_rig(monkeypatch)
    rig.start()
    rig.tick(False)
    assert _main_thread_calls(rig.calls) == [], ("registered while Rocket League is closed", rig.calls)
    rig.tick(RuntimeError("the process snapshot failed"))
    assert rig.held() == {1, 2, 6}, ("a probe error must register", rig.calls)
    rig.press(1)
    assert ("toggle",) in rig.drain()
    rig.tick(False)
    assert rig.held() == set(), rig.calls
    rig.stop()


def test_check_runs_in_off_state_with_no_controller(monkeypatch):
    """With `controller` None (overlay off) the check still runs, from `_tick` and from `_tick_off`: start
    registers, close unregisters, the next start registers, and Ctrl+Shift+R still reaches the queue."""
    rig = _hotkey_rig(monkeypatch, controller=False)
    panel = rig.panel
    rig.start()
    assert _main_thread_calls(rig.calls) == [], ("a hotkey call at thread start, Rocket League closed", rig.calls)
    for via in ("_tick", "_tick_off"):
        mark = len(rig.calls)
        rig.tick(False, via)
        assert rig.calls[mark:] == [] and rig.held() == set(), (via, rig.calls[mark:])
        rig.tick(True, via)
        assert panel.controller is None
        assert sorted(c[1] for c in _main_thread_calls(rig.calls[mark:], "register")) == [1, 2, 6] and rig.held() == {1, 2, 6}, (
            "the off state never ran the Rocket League check", via, rig.calls)
        assert {c[2] for c in rig.calls[mark:]} == {rig.thread.ident}, (via, rig.calls[mark:])
        rig.press(2)
        assert ("report",) in rig.drain(), via
        rig.tick(False, via)
        assert rig.held() == set(), (via, rig.calls)
        assert not panel._debrief_stop.is_set()
    rig.stop()


def test_failed_registration_prints_once_across_two_rl_starts(monkeypatch, capsys):
    """RegisterHotKey fails for the report chord (in use): the "unavailable (in use)" line prints once per
    chord per engine run, not at every Rocket League start; the chords message names only the chord that registered;
    the toggle chord and the overlay keep working."""
    rig = _hotkey_rig(monkeypatch, failing={2})
    panel, overlay = rig.panel, rig.overlay
    rig.start()
    assert _main_thread_calls(rig.calls) == [], ("a hotkey call at thread start, Rocket League closed", rig.calls)
    capsys.readouterr()
    rig.tick(False)
    rig.drain()
    for start in (1, 2):
        mark = len(rig.calls)
        rig.tick(True)
        assert sorted(c[1] for c in _main_thread_calls(rig.calls[mark:], "register")) == [1, 2, 6], (start, rig.calls[mark:])
        assert panel.hotkey_ok == {"toggle": True, "report": False, "lobby": True}, (start, panel.hotkey_ok)
        chords = [m for m in rig.drain() if m[0] == "chords"]
        assert chords == [("chords", {"report": None, "hide": overlay.DEFAULT_TOGGLE})], (start, chords)
        rig.press(1)
        assert rig.drain() == [("toggle",)], start
        rig.tick(False)
        assert rig.held() == set(), (start, rig.calls)
        rig.drain()
    out = capsys.readouterr().out.splitlines()
    lines = [line for line in out if "unavailable (in use)" in line]
    assert len(lines) == 1 and overlay.DEFAULT_REPORT in lines[0] and overlay.DEFAULT_TOGGLE not in lines[0], (
        "the unavailable line prints once per chord per engine run", out)
    assert not [line for line in out if line.startswith("overlay: hotkeys error")], out
    assert not panel._debrief_stop.is_set() and panel.controller is not None
    rig.stop()


def test_all_registrations_failed_thread_stays_for_a_later_start(monkeypatch, capsys):
    """Both chords fail and there is no controller (the early return of main's overlay.py:352-353): the thread
    stays alive, each chord's unavailable line prints once across two starts, and a later Rocket League start (the
    chords are free again) registers both."""
    rig = _hotkey_rig(monkeypatch, controller=False, failing={1, 2})
    panel, overlay = rig.panel, rig.overlay
    rig.start()
    assert _main_thread_calls(rig.calls) == [], ("a hotkey call at thread start, Rocket League closed", rig.calls)
    capsys.readouterr()
    rig.tick(False, "_tick")
    for start in (1, 2):
        mark = len(rig.calls)
        rig.tick(True, "_tick")  # settle() asserts the thread is still alive
        assert sorted(c[1] for c in _main_thread_calls(rig.calls[mark:], "register")) == [1, 2, 6], (start, rig.calls[mark:])
        assert panel.hotkey_ok == {"toggle": False, "report": False, "lobby": True}, (start, panel.hotkey_ok)
        rig.tick(False, "_tick")
    out = capsys.readouterr().out.splitlines()
    lines = [line for line in out if "unavailable (in use)" in line]
    for spec in (overlay.DEFAULT_TOGGLE, overlay.DEFAULT_REPORT):
        assert sum(spec in line for line in lines) == 1, ("once per chord per engine run", spec, out)
    rig.failing.clear()
    rig.tick(True, "_tick")
    assert rig.held() == {1, 2, 6} and panel.hotkey_ok == {"toggle": True, "report": True, "lobby": True}, rig.calls
    rig.press(2)
    assert ("report",) in rig.drain()
    assert not panel._debrief_stop.is_set()
    rig.stop()


# A post to the hotkey thread that fails (PostThreadMessageW returns 0
# or raises) is still owed: `_main_posted` keeps its old value and the next Rocket League check
# posts again. The rig's fake post takes its outcome from `rig.plan` (default 1) and records every call in
# `rig.attempts`.
def _posts_of(rig, message):
    return [a for a in rig.attempts if a[0] == message]


_POST_FAILURES = pytest.mark.parametrize("failure", [0, RuntimeError("the post failed")],
                                        ids=["post returns 0", "post raises"])


@_POST_FAILURES
@pytest.mark.parametrize("edge", ["start", "stop"])
def test_failed_main_post_keeps_the_edge_and_is_retried(monkeypatch, failure, edge):
    """The Rocket League start (stop) edge whose post fails leaves `_main_posted` unchanged, so each
    following check posts again; after a post that returns 1 the value follows and no further post is made."""
    rig = _hotkey_rig(monkeypatch)
    panel, overlay = rig.panel, rig.overlay
    running = edge == "start"
    rig.start()
    rig.tick(False)
    if not running:
        rig.tick(True)
        assert rig.held() == {1, 2, 6} and panel._main_posted is True, rig.calls
    before = rig.held()
    assert panel._main_posted is (not running)
    mark = len(_posts_of(rig, overlay.WM_MAIN_KEYS))
    for n in (1, 2):
        rig.plan.append(failure)
        rig.tick(running)
        posts = _posts_of(rig, overlay.WM_MAIN_KEYS)[mark:]
        assert posts == [(overlay.WM_MAIN_KEYS, int(running))] * n, (
            "the failed post is not posted again on the next check", n, posts)
        assert panel._main_posted is (not running), (
            "_main_posted took the new value although the post failed", n)
        assert rig.held() == before and rig.plan == [], (n, rig.calls)
    rig.tick(running)  # this post returns 1
    posts = _posts_of(rig, overlay.WM_MAIN_KEYS)[mark:]
    assert posts == [(overlay.WM_MAIN_KEYS, int(running))] * 3, posts
    assert panel._main_posted is running and rig.held() == ({1, 2, 6} if running else set()), rig.calls
    rig.tick(running)  # nothing owed: no further post
    assert len(_posts_of(rig, overlay.WM_MAIN_KEYS)) == mark + 3, rig.attempts
    rig.stop()


@_POST_FAILURES
def test_failed_main_post_is_reported_once_across_checks(monkeypatch, capsys, failure):
    """Four checks whose post fails are four posts and one warning line (logutil.warn with a `once` key),
    not one line per check."""
    from backpost import logutil
    monkeypatch.setattr(logutil, "_seen", {})  # the `once` registry is per process: start it empty for this test
    rig = _hotkey_rig(monkeypatch)
    panel, overlay = rig.panel, rig.overlay
    rig.start()
    rig.tick(False)
    capsys.readouterr()
    for _ in range(4):
        rig.plan.append(failure)
        rig.tick(True)
    assert len(_posts_of(rig, overlay.WM_MAIN_KEYS)) == 4, (
        "a failed post is posted again on every check", rig.attempts)
    assert panel._main_posted is False and rig.held() == set()
    out = capsys.readouterr().out.splitlines()
    warnings = [line for line in out if line.startswith("overlay: warning")]
    assert len(warnings) == 1, ("the failed post is reported once per engine run through warn", out)
    rig.tick(True)  # the post works again: the hotkeys register
    assert rig.held() == {1, 2, 6} and panel._main_posted is True, rig.calls
    rig.stop()


@pytest.mark.parametrize("exit_by", ["return", "exception"])
def test_hotkey_loop_exit_unregisters_main_ids(monkeypatch, capsys, exit_by):
    """When the message loop ends, by GetMessageW returning 0 or by an exception, the hotkey thread
    unregisters the main ids (1, 2 and 6); the exception is still reported as today."""
    rig = _hotkey_rig(monkeypatch)
    rig.start()
    rig.tick(True)
    assert rig.held() == {1, 2, 6}, rig.calls
    capsys.readouterr()
    mark = len(rig.calls)
    if exit_by == "return":
        rig.stop()
    else:
        rig.crash(RuntimeError("the message loop failed"))
    assert rig.held() == set(), ("ids still registered after the hotkey loop ended", sorted(rig.held()))
    assert sorted(c[1] for c in rig.calls[mark:]) == [1, 2, 6], rig.calls[mark:]
    assert {(c[0], c[2]) for c in rig.calls[mark:]} == {("unregister", rig.thread.ident)}, rig.calls[mark:]
    out = capsys.readouterr().out.splitlines()
    errors = [line for line in out if line.startswith("overlay: hotkeys error")]
    if exit_by == "return":
        assert errors == [], out
    else:
        assert errors == ["overlay: hotkeys error RuntimeError: the message loop failed"], out
