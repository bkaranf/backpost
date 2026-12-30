"""Tests of the overlay pill."""
import json
import os
import shutil
import subprocess
from pathlib import Path
import io
import contextlib
import queue
import threading
from types import SimpleNamespace
import pytest


# --- result ---
# On the overlay: the pill is the result, one line of the report
# and the sheet chord, shows 10 s and leaves; the sheet names the open-in-app chord only.
GUID = "0123456789ABCDEF0123456789ABCDEF"
LINE = {"score": 226, "goals": 0, "assists": 0, "saves": 1, "shots": 3}


class Snap:
    """A Free Play sample: parked, running, in the session."""
    active, paused, driving, offline_gameplay, session_id = True, False, False, False, 1


def _board(tmp_path, monkeypatch, voice=None):
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)  # the live report is written under the data root (cwd)
    now, ops = [100.0], []
    board = debrief_ui.DebriefController(clock=lambda: now[0], sink=ops.append, playlists=[13],
                                         chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    info = {"match_guid": GUID, "playlist": 13, "own": 3, "opp": 4, "overtime": True, "line": dict(LINE),
            "owner_team": 0, "mode": "3v3", "ended_at": 1790000000.0, "goals": []}
    if voice is not None:
        info["voice"] = voice
    board.on_message(("ended", info))

    def step(t):
        now[0] = t
        before = len(ops)
        board.step("menu", Snap())
        return ops[before:]

    return board, step, ops


def test_pill_shows_ten_seconds_then_hides_with_one_log_line(tmp_path, monkeypatch, capsys):
    from backpost import debrief_ui
    assert debrief_ui.PILL_SHOW_S == 10
    board, step, ops = _board(tmp_path, monkeypatch)
    capsys.readouterr()
    first = step(100.0)
    pills = [op for op in first if op["op"] == "pill"]
    assert pills == [{"op": "pill", "state": "ready"}], first
    assert [op["op"] for op in first].index("payload") < [op["op"] for op in first].index("pill"), first
    assert "debrief: pill shown ready" in capsys.readouterr().out.splitlines()
    # while it shows: no second pill op, no hide
    for t in (101.0, 105.0, 109.9):
        assert not [op for op in step(t) if op["op"] in ("pill", "hide")], t
    assert capsys.readouterr().out == ""
    # at 10 s: one hide op and exactly this engine-log line
    assert step(110.0) == [{"op": "hide", "rl_paused": False}]
    assert capsys.readouterr().out.splitlines() == ["debrief: hidden (pill timer)"]
    # after it: the chords go out once more (a hide clears what was sent; the sheet needs them), then nothing is
    # sent again, tick after tick, and nothing is logged
    assert [op["op"] for op in step(110.1)] == ["chords"]
    for t in (110.2, 111.0, 200.0):
        assert step(t) == [], t
    assert capsys.readouterr().out == ""
    assert board.state == "ready" and board.payload is not None, "the report stays one chord away"


def test_chord_shows_and_hides_the_sheet_after_the_pill_left(tmp_path, monkeypatch, capsys):
    board, step, ops = _board(tmp_path, monkeypatch)
    step(100.0)
    step(110.0)  # the pill left
    capsys.readouterr()
    board.on_message(("toggle",))
    shown = step(120.0)
    assert [op for op in shown if op["op"] == "sheet" and op["open"] is True], shown
    assert not [op for op in shown if op["op"] == "pill"], shown
    assert "debrief: sheet shown (chord)" in capsys.readouterr().out
    board.on_message(("toggle",))
    hidden = step(121.0)
    assert {"op": "hide", "rl_paused": False} in hidden and not [op for op in hidden if op["op"] == "pill"], hidden
    assert board.user_hidden
    board.on_message(("toggle",))  # hidden -> the sheet again, never the pill
    again = step(122.0)
    assert [op for op in again if op["op"] == "sheet" and op["open"] is True], again
    assert not [op for op in again if op["op"] == "pill"] and not board.user_hidden, again


def test_sheet_closed_inside_the_ten_seconds_returns_to_the_pill_for_the_rest(tmp_path, monkeypatch):
    """The sheet covers the pill, so its on-screen count waits while the sheet is open: the pill shown 2 s
    before the sheet comes back for the 8 s it has left."""
    board, step, ops = _board(tmp_path, monkeypatch)
    step(100.0)
    board.on_message(("toggle",))
    step(102.0)
    board.host_closed()  # Esc on the sheet at 4 s
    back = step(104.0)
    assert [op for op in back if op["op"] == "pill"] == [{"op": "pill", "state": "ready"}], back
    assert [op for op in back if op["op"] == "pill_timer"] == [{"op": "pill_timer", "ms": 8000, "total_ms": 10000}]
    assert not [op for op in step(111.9) if op["op"] == "hide"]
    assert {"op": "hide", "rl_paused": False} in step(112.0)
    # a sheet closed after the 10 s closes to nothing
    board.on_message(("toggle",))
    step(120.0)
    board.host_closed()
    late = step(121.0)
    assert not [op for op in late if op["op"] == "pill"] and {"op": "hide", "rl_paused": False} in late, late


def test_no_pill_before_the_live_report_exists(tmp_path, monkeypatch):
    """The report late: `ended` without the owner's line writes no live report, so no pill op (no placeholder);
    the repeated `ended` with the line shows it, and the 10 s start then."""
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)
    now, ops = [100.0], []
    board = debrief_ui.DebriefController(clock=lambda: now[0], sink=ops.append, playlists=[13])
    board.rl_running = lambda: True
    info = {"match_guid": GUID, "playlist": 13, "own": 3, "opp": 4, "owner_team": 0, "goals": []}
    board.on_message(("ended", info))
    board.step("menu", Snap())
    assert not [op for op in ops if op["op"] in ("pill", "payload")], ops
    now[0] = 103.0
    board.on_message(("ended", dict(info, line=dict(LINE))))
    board.step("menu", Snap())
    assert [op for op in ops if op["op"] == "pill"] == [{"op": "pill", "state": "ready"}], ops
    ops.clear()
    now[0] = 112.9  # the 10 s run from the pill, not from the first `ended`
    board.step("menu", Snap())
    assert ops == []
    now[0] = 113.0
    board.step("menu", Snap())
    assert ops == [{"op": "hide", "rl_paused": False}]


def test_ten_seconds_count_from_the_pill_on_screen(tmp_path, monkeypatch, capsys):
    """A cold host start shows the pill about 2 s after the op: the 10 s start when the
    host's pill window is on screen (`pill_shown`), bounded by PILL_SHOWN_WAIT_S when it never reports so."""
    from backpost import debrief_ui
    assert debrief_ui.PILL_SHOWN_WAIT_S == 5
    board, step, ops = _board(tmp_path, monkeypatch)
    seen = [False]
    board.pill_shown = lambda: seen[0]
    assert [op for op in step(100.0) if op["op"] == "pill"]
    step(101.0)
    seen[0] = True  # on screen 2 s after the op
    step(102.0)
    capsys.readouterr()
    for t in (110.0, 111.9):
        assert not [op for op in step(t) if op["op"] == "hide"], t
    assert step(112.0) == [{"op": "hide", "rl_paused": False}]
    assert capsys.readouterr().out.splitlines() == ["debrief: hidden (pill timer)"]
    # never reported on screen: the count starts PILL_SHOWN_WAIT_S after the op, so the pill never stays for good
    board, step, ops = _board(tmp_path, monkeypatch)
    board.pill_shown = lambda: False
    step(100.0)
    for t in (104.9, 105.0, 114.9):
        assert not [op for op in step(t) if op["op"] == "hide"], t
    assert {"op": "hide", "rl_paused": False} in step(115.0)
    # a probe that fails or cannot tell counts as shown at the op (one warning, no crash)
    for probe in (lambda: None, lambda: 1 / 0):
        board, step, ops = _board(tmp_path, monkeypatch)
        board.pill_shown = probe
        step(100.0)
        assert not [op for op in step(109.9) if op["op"] == "hide"]
        assert {"op": "hide", "rl_paused": False} in step(110.0)


class _FakeUser32:
    """The user32 calls overlay.host_pill_shown makes, over a list of (hwnd, pid, title, visible, alpha)."""

    def __init__(self, windows, readable=True):
        self.windows, self.readable = windows, readable

    def EnumWindows(self, visit, _):
        for hwnd, *_rest in self.windows:
            if not visit(hwnd, 0):
                break
        return 1

    def _row(self, hwnd):
        return next(row for row in self.windows if row[0] == hwnd)

    def GetWindowThreadProcessId(self, hwnd, pid_ref):
        pid_ref._obj.value = self._row(hwnd)[1]
        return 1

    def GetWindowTextW(self, hwnd, buf, size):
        buf.value = self._row(hwnd)[2][:size - 1]
        return len(buf.value)

    def IsWindowVisible(self, hwnd):
        return int(self._row(hwnd)[3])

    def GetLayeredWindowAttributes(self, hwnd, key, alpha_ref, flags_ref):
        if not self.readable:
            return 0
        alpha_ref._obj.value = self._row(hwnd)[4]
        return 1


def test_host_pill_shown_reads_the_hosts_pill_window():
    from backpost import overlay
    assert overlay.PILL_TITLE == "Backpost debrief pill"
    # The debriefwin.py text pin of the title left; the replica's real-window run finds the pill by this title
    other = (11, 500, "Backpost debrief pill", 1, 255)  # another process's window of the same name
    sheet = (12, 77, "Backpost debrief sheet", 1, 255)

    def shown(*rows, readable=True):
        return overlay.host_pill_shown(77, u32=_FakeUser32([other, sheet, *rows], readable))

    assert shown() is False, "no pill window yet (the host is starting)"
    assert shown((13, 77, "Backpost debrief pill", 0, 255)) is False, "hidden"
    assert shown((13, 77, "Backpost debrief pill", 1, 0)) is False, "placed at alpha 0, waiting for the painted page"
    assert shown((13, 77, "Backpost debrief pill", 1, 255)) is True
    assert shown((13, 77, "Backpost debrief pill", 1, 255), readable=False) is None, "the alpha cannot be read"
    # the overlay hands the controller its probe; no host process yet reads as not shown
    probe = overlay.Overlay._pill_window_shown
    assert probe(type("NoHost", (), {"debrief_proc": None})()) is False


def test_live_report_carries_the_plain_fact_line(tmp_path, monkeypatch):
    from backpost import debrief_ui
    assert debrief_ui.pill_fact(LINE) == "0 goals, 0 assists, 1 save, 3 shots"
    assert debrief_ui.pill_fact({"goals": 1, "assists": 2, "saves": 0, "shots": 1}) == "1 goal, 2 assists, 0 saves, 1 shot"
    for bad in (None, {}, {"goals": 1}, dict(LINE, shots=None), dict(LINE, saves=True), dict(LINE, goals=-1)):
        assert debrief_ui.pill_fact(bad) is None, bad
    board, step, ops = _board(tmp_path, monkeypatch)
    data = json.loads(Path(board.path).read_text(encoding="utf-8"))
    assert data["pill_fact"] == "0 goals, 0 assists, 1 save, 3 shots" and data["pill_lead"] == "Loss 3-4"
    assert data["result"]["overtime"] is True and "voice" not in data  # No voice; the page draws the fact line


def test_live_report_goals_are_known_from_a_goal_list_or_at_0_0(tmp_path, monkeypatch):
    """The live report stores the match's goals when they are known: a list that holds goals, or the empty list of a
    0-0 match. A list shorter than the score is null, not known: Backpost joined after some or all of the goals."""
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)
    goal = {"kind": "against", "clock": "3:10 left", "scorer": "Rival", "assister": None, "speed_kmh": 88.0}

    def stored(guid, own, opp, goals):
        board = debrief_ui.DebriefController(clock=lambda: 0.0, sink=lambda op: None, playlists=[13])
        board.on_message(("ended", {"match_guid": guid, "playlist": 13, "own": own, "opp": opp, "overtime": False,
                                    "line": dict(LINE), "owner_team": 0, "mode": "3v3", "ended_at": 1790000000.0,
                                    "goals": goals}))
        return json.loads(Path(board.path).read_text(encoding="utf-8"))["goals_live"]

    assert stored("A" * 32, 1, 2, []) is None, "a late join: a scored match with no goal listed"
    assert stored("B" * 32, 0, 0, []) == [], "a match with no goal"
    assert stored("C" * 32, 0, 1, [goal]) == [goal]
    assert stored("D" * 32, 2, 1, [goal]) is None, "a late join: fewer goals listed than the score"
    assert debrief_ui.known_goals([goal] * 3, 2, 1) == [goal] * 3, "a whole list is returned whole"
    assert debrief_ui.known_goals(None, 0, 0) is None, "no goal list at all is not known"


# --- on screen ---
# The pill's 10 s are on-screen time and the pill comes back
# when Rocket League is in front again; the engine tells the page when the on-screen count starts or resumes (the
# ring); the pill's first mark is the mode; an open sheet stays until the owner closes it; driving off closes nothing.
# Every close path logs its reason.
ROOT = Path(__file__).resolve().parents[1]


class Driving(Snap):
    driving = True


def _board_on_screen(tmp_path, monkeypatch, seen=True, **info_extra):
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)
    now, ops, shown = [100.0], [], [seen]
    board = debrief_ui.DebriefController(clock=lambda: now[0], sink=ops.append, playlists=[11, 13],
                                         chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    board.pill_shown = lambda: shown[0]
    info = {"match_guid": GUID, "playlist": 13, "own": 3, "opp": 4, "overtime": False, "line": dict(LINE),
            "owner_team": 0, "mode": "3v3", "ended_at": 1790000000.0, "goals": [], **info_extra}
    board.on_message(("ended", info))

    def step(t, snap=Snap(), phase="menu", fg=True, desc=""):
        now[0] = t
        before = len(ops)
        board.step(phase, snap() if isinstance(snap, type) else snap, foreground=fg, front_desc=desc)
        return ops[before:]

    return SimpleNamespace(board=board, step=step, ops=ops, shown=shown)


def _kinds(ops, kind):
    return [op for op in ops if op["op"] == kind]


def _lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("debrief:")]


def test_pill_count_pauses_while_another_app_is_in_front(tmp_path, monkeypatch, capsys):
    """1 s on screen, 5 s behind another app, then Rocket League again: the pill comes back with 9 s and hides at
    10 s of on-screen time, 5 s later than before (the foreign window's time is added). The log names the real
    on-screen state: on screen, hidden by the window, shown again."""
    rig = _board_on_screen(tmp_path, monkeypatch)
    capsys.readouterr()
    first = rig.step(100.0)
    assert _kinds(first, "pill") == [{"op": "pill", "state": "ready"}]
    assert _kinds(first, "pill_timer") == [{"op": "pill_timer", "ms": 10000, "total_ms": 10000}], first
    kinds = [op["op"] for op in first]
    assert kinds.index("pill") < kinds.index("pill_timer"), "the timer follows the pill op"
    assert {"op": "hide", "rl_paused": False} in rig.step(101.0, fg=False, desc="claude.exe Chrome_WidgetWin_1")
    for t in (102.0, 104.0, 105.9):
        assert rig.step(t, fg=False, desc="claude.exe Chrome_WidgetWin_1") == [], t
    rig.shown[0] = False  # the host reveals the pill again: alpha 0 until the page paints
    back = rig.step(106.0)
    assert _kinds(back, "pill") and not _kinds(back, "pill_timer"), "no timer before the pill is on screen"
    rig.shown[0] = True
    on = rig.step(106.3)
    assert _kinds(on, "pill_timer") == [{"op": "pill_timer", "ms": 9000, "total_ms": 10000}], on
    assert not _kinds(rig.step(115.2), "hide")
    assert {"op": "hide", "rl_paused": False} in rig.step(115.3), "9 s after 106.3"
    assert _lines(capsys) == ["debrief: pill shown ready", "debrief: pill on screen (10.0 s left)",
                              "debrief: hidden (foreground) another app",
                              "debrief: pill shown ready", "debrief: pill on screen again (9.0 s left)",
                              "debrief: hidden (pill timer)"]


def test_pill_comes_back_after_a_long_absence(tmp_path, monkeypatch):
    """By default the pill that left the screen after 1 s comes back with its 9 s when Rocket League is
    in front again, even after the 120 s post-match hold (the hold never ends while the pill has time)."""
    from backpost import debrief_ui
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.step(100.0, snap=None, phase="ended")
    rig.step(101.0, snap=None, phase="ended", fg=False, desc="claude.exe Chrome_WidgetWin_1")
    late = 101.0 + debrief_ui.END_HOLD_S + 60
    back = rig.step(late, snap=None, phase="menu")
    assert _kinds(back, "pill") and _kinds(back, "pill_timer") == [{"op": "pill_timer", "ms": 9000, "total_ms": 10000}]
    assert not _kinds(rig.step(late + 8.9, snap=None), "hide")
    assert _kinds(rig.step(late + 9.0, snap=None), "hide")
    # spent: the hold ends, nothing shows again
    assert not _kinds(rig.step(late + 200, snap=None), "pill")


def test_pill_leaving_free_play_pauses_the_count(tmp_path, monkeypatch):
    """Every hide pauses the count (here: a phase the engine cannot read), not only another app."""
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.step(100.0)
    assert _kinds(rig.step(103.0, phase="unknown"), "hide")
    assert not _kinds(rig.step(130.0, phase="unknown"), "pill")
    back = rig.step(131.0)
    assert _kinds(back, "pill_timer") == [{"op": "pill_timer", "ms": 7000, "total_ms": 10000}], back


def test_open_sheet_stays_until_the_owner_closes_it(tmp_path, monkeypatch, capsys):
    """An open sheet is not closed by the 120 s post-match hold, a phase the engine cannot read, Free Play
    pausing, or driving; it hides behind another app and comes back; the toggle chord closes it."""
    from backpost import debrief_ui
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.step(100.0, snap=None, phase="ended")
    rig.board.on_message(("toggle",))
    opened = rig.step(105.0, snap=None, phase="ended")
    assert [op for op in _kinds(opened, "sheet") if op["open"]], opened
    capsys.readouterr()
    paused = type("Paused", (Snap,), {"paused": True})
    for t, snap, phase in ((100.0 + debrief_ui.END_HOLD_S + 1, None, "ended"), (300.0, None, "menu"),
                           (301.0, None, "unknown"), (302.0, paused, "menu"), (303.0, Driving, "menu"),
                           (304.0, Snap, "menu"), (305.0, Driving, "menu")):
        out = rig.step(t, snap=snap, phase=phase)
        assert not _kinds(out, "hide") and not [op for op in _kinds(out, "sheet") if not op["open"]], (t, out)
        assert rig.board.state == "sheet", t
    assert _lines(capsys) == [], "no close line: nothing closed it"
    # another app: hidden (state kept), back with Rocket League
    assert _kinds(rig.step(306.0, fg=False, desc="discord.exe Chrome_WidgetWin_1"), "hide")
    again = rig.step(310.0)
    assert [op for op in _kinds(again, "sheet") if op["open"]] and rig.board.state == "sheet", again
    rig.board.on_message(("toggle",))
    assert _kinds(rig.step(311.0), "hide") and rig.board.user_hidden
    assert "debrief: hidden (user)" in _lines(capsys)


def test_report_chord_close_and_new_match_log_their_reason(tmp_path, monkeypatch, capsys):
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.step(100.0)
    rig.board.on_message(("toggle",))
    rig.step(101.0)
    capsys.readouterr()
    rig.board.on_message(("report",))
    out = rig.step(102.0)
    assert [op for op in _kinds(out, "sheet") if not op["open"]], out
    assert "debrief: hidden (report chord)" in _lines(capsys)
    rig.board.on_message(("toggle",))
    rig.step(103.0)
    capsys.readouterr()
    rig.step(104.0, phase="countdown")
    assert "debrief: hidden (new match)" in _lines(capsys)


def test_no_drive_off_in_the_engine(tmp_path, monkeypatch, capsys):
    """The drive-off close is gone from the controller (driven, was a scan of debrief_ui.py's text): an open
    sheet stays through 30 s of driving in Free Play and in a match phase, and no close line names driving."""
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.board.on_message(("toggle",))
    opened = rig.step(100.0)
    assert [op for op in _kinds(opened, "sheet") if op["open"]], opened
    capsys.readouterr()
    for n in range(30):
        out = rig.step(101.0 + n, snap=Driving, phase="menu" if n < 15 else "unknown")
        assert not _kinds(out, "hide") and not [op for op in _kinds(out, "sheet") if not op["open"]], (n, out)
        assert rig.board.state == "sheet" and not rig.board.user_hidden, n
    assert not [ln for ln in _lines(capsys) if "drive" in ln.lower()], "a drive-off line"


def test_mode_label_never_zero_or_other(tmp_path, monkeypatch):
    """The live report's meta.mode is "1v1"-"4v4" or the playlist's mode, else None."""
    from backpost import debrief_ui
    assert debrief_ui.mode_label("3v3", 13) == "3v3"
    assert debrief_ui.mode_label("other", 11) == "2v2"
    assert debrief_ui.mode_label("0v0", 13) == "3v3"
    assert debrief_ui.mode_label("0v0", 10) == "1v1"
    assert debrief_ui.mode_label("other", 6) is None and debrief_ui.mode_label(None, None) is None
    rig = _board_on_screen(tmp_path, monkeypatch, mode="other", playlist=11)
    data = json.loads(Path(rig.board.path).read_text(encoding="utf-8"))
    assert data["meta"]["mode"] == "2v2", data["meta"]


# test_pill_page_takes_the_mode_and_the_timer moved to test_pill_slow.py (the same name): it draws the pill and
# the sheet instead of reading overlay-host.ts, Pill.tsx and pill.css.


def test_host_protocol_and_close_lines(monkeypatch):
    """The host takes `pill_timer` ({ms >= 0, total_ms > 0}) and hands it to the pill page. A page blur
    keeps the sheet (one line with the window in front); an owner close logs `page close (<reason>)`; an engine close
    of a shown sheet logs `sheet closed (<reason>)`."""
    from backpost import debriefwin, opener
    assert debriefwin.parse_line('{"op":"pill_timer","ms":9000,"total_ms":10000}') == {
        "op": "pill_timer", "ms": 9000, "total_ms": 10000}
    for bad in ('{"op":"pill_timer","ms":-1,"total_ms":10000}', '{"op":"pill_timer","ms":1.5,"total_ms":10000}',
                '{"op":"pill_timer","ms":100,"total_ms":0}', '{"op":"pill_timer","ms":100}'):
        assert debriefwin.parse_line(bad) is None, bad
    monkeypatch.setattr(opener, "foreground_desc", lambda: "claude.exe Chrome_WidgetWin_1")
    host = object.__new__(debriefwin._Host)
    calls = []
    host.visible, host.focused, host.stopped, host.broken = {"sheet"}, True, threading.Event(), frozenset()
    host.windows = {"pill": None, "sheet": None}
    host.island_blur, host.want_pill, host.rl_paused_now = False, False, False
    host.ops = queue.Queue()
    host._shell_island_front = lambda: None
    host._js = lambda name, method, value: calls.append(("js", name, value)) or True
    host._give_back_focus = lambda: calls.append(("give back",))
    host._resume_rl = lambda paused: calls.append(("resume", paused))
    host._hide = lambda name: (calls.append(("hide", name)), host.visible.discard(name))
    host._mouse = lambda on: None
    host._show_or_log = lambda name: calls.append(("show", name)) or True
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        host.page_close("blur")
    assert out.getvalue().splitlines() == ["debrief: blur kept the sheet (front another app)"]
    assert "sheet" in host.visible and host.island_blur and calls == [], calls
    # Replica scenario S61: the kept blur wakes the run loop so it polls for Rocket League's return
    assert host.ops.get_nowait() is debriefwin.WAKE and host.ops.empty()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        host.page_close("esc")
    assert out.getvalue().splitlines()[0] == "debrief: page close (esc) front another app"
    assert "sheet" not in host.visible and ("show", "pill") in calls
    # the engine's ops: a timer goes to the pill page; a hide of a shown sheet names itself
    del calls[:]
    host.dispatch({"op": "pill_timer", "ms": 9000, "total_ms": 10000})
    assert calls == [("js", "pill", {"op": "pill_timer", "ms": 9000, "total_ms": 10000})], calls
    host.visible = {"sheet"}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        host.dispatch({"op": "hide", "rl_paused": False})
    assert out.getvalue().splitlines()[0] == "debrief: sheet closed (engine hide op)", out.getvalue()


def test_engine_keeps_no_stale_timer_for_a_respawned_host():
    """A timer belongs to one reveal; a respawned host replays the pill, never an old timer."""
    from backpost import overlay
    panel = overlay.Overlay(playlists=[13])
    sent = []
    panel._debrief_writer_q = SimpleNamespace(put=sent.append)
    panel._send_debrief({"op": "pill", "state": "ready"})
    panel._send_debrief({"op": "pill_timer", "ms": 9000, "total_ms": 10000})
    assert "pill_timer" not in panel._debrief_ops and "pill" in panel._debrief_ops
    assert any('"pill_timer"' in line for line in sent)


def test_pill_ignores_mmr_and_keeps_ten_second_timer(tmp_path, monkeypatch):
    """Post-match pill shows no MMR, stays 10 s, never extends, never returns, and the host rejects pill_mmr."""
    from backpost import debriefwin
    assert debriefwin.parse_line('{"op":"pill_mmr","delta":9}') is None

    # Arriving with under 5 s left: no pill_mmr op, no timer extension, hides at 10 s
    rig = _board_on_screen(tmp_path, monkeypatch)
    rig.step(100.0)
    rig.step(109.7)
    rig.board.on_message(("mmr", {"match_guid": GUID, "delta": 9}))
    mid = rig.step(109.7)
    assert not _kinds(mid, "pill_mmr") and not _kinds(mid, "pill_timer"), mid
    assert not _kinds(rig.step(109.9), "hide")
    assert _kinds(rig.step(110.0), "hide")

    # Arriving after the 10 s pill hid: never returns
    rig.board.on_message(("mmr", {"match_guid": GUID, "delta": -9}))
    late = rig.step(115.0)
    assert not _kinds(late, "pill") and not _kinds(late, "pill_mmr") and not _kinds(late, "pill_timer"), late
