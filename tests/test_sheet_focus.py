"""Tests of the sheet focus, hide and next-match rules."""
from types import SimpleNamespace
import contextlib
import io
import json
import queue
import threading
import pytest
from backpost import opener, overlay
from backpost import debriefwin, opener, overlay


# --- sheet hide race ---
# Replica S4S: one `_tick_debrief` decides on one foreground observation. The tick reads the foreground
# twice (overlay.rl_foreground, then opener.foreground_desc after the slow host check); when the first read sees a
# shell island and the second sees Rocket League, the sheet must stay shown (Rocket League back in front never
# closes it). A real other app in front still hides it.
ISLAND = "explorer.exe XamlExplorerHostIslandWindow"
RL_DESC = "rocketleague.exe BackpostReplicaRL"


class FakeController:
    """The controller surface `_tick_debrief` reads: a shown sheet; step() records its foreground arguments and
    prints one line when it hides the sheet."""

    def __init__(self):
        self.state = "sheet"
        self._visible = True
        self._sheet_visible = True
        self._resume_owed = self._resume_sent = False
        self.steps = []
        self.host_closes = 0

    def on_message(self, msg):
        pass

    def host_closed(self):
        self.host_closes += 1

    def step(self, phase, snap, foreground=True, front_desc="", rl_front=False):
        self.steps.append((foreground, front_desc))
        if not foreground and self._visible:
            self._visible = False
            print("debrief: hidden (foreground)", flush=True)


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    panel = overlay.Overlay(playlists=[13])
    board = FakeController()
    panel.controller = board
    panel.debrief_proc = SimpleNamespace(pid=9001, poll=lambda: None, returncode=None)
    panel.phase_fn, panel.freeplay_fn = (lambda: "menu"), (lambda: None)
    panel._supervise_debrief = lambda phase: None
    panel._host_foreground = lambda: False  # the foreground is never our own host here
    monkeypatch.setattr(opener, "rl_running", lambda: True)
    monkeypatch.setattr(overlay, "rl_main_front", lambda: True)
    reads = {"rl": [], "desc": []}

    def script(rl_reads, desc_reads):
        """Each tick pops the next rl_foreground and foreground_desc answer (the last one repeats)."""
        reads["rl"], reads["desc"] = list(rl_reads), list(desc_reads)

    def pop(name):
        seq = reads[name]
        return seq.pop(0) if len(seq) > 1 else seq[0]

    monkeypatch.setattr(overlay, "rl_foreground", lambda: pop("rl"))
    monkeypatch.setattr(opener, "foreground_desc", lambda: pop("desc"))
    now = [1000.0]  # the debounce clock; `wait` moves it past FOREGROUND_HIDE_S
    monkeypatch.setattr(overlay, "_now", lambda: now[0])

    def wait(seconds):
        now[0] += seconds

    return SimpleNamespace(panel=panel, board=board, script=script, wait=wait)


def _hidden_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("debrief: hidden")]


def test_island_then_rocket_league_between_reads_keeps_the_sheet(rig, capsys):
    rig.script([False], [ISLAND])
    rig.panel._tick_debrief()  # the island episode starts
    out = capsys.readouterr().out
    assert f"{overlay.SHELL_ISLAND_LINE}{ISLAND}), kept" in out, out
    # The race: rl_foreground still sees the island, the later foreground_desc already sees Rocket League
    rig.script([False], [RL_DESC])
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == [], ("an island -> RL switch inside one tick hid the sheet", out)
    assert rig.board._visible, rig.board.steps
    assert rig.board.steps[-1] == (True, ""), ("RL in front: foreground True, no desc", rig.board.steps)
    assert rig.panel._island_logged is False, "Rocket League in front ends the island episode"
    assert rig.board.host_closes == 0


def test_island_then_other_app_hides_after_its_own_wait(rig, capsys):
    rig.script([False], [ISLAND])
    rig.panel._tick_debrief()
    rig.script([False], ["discord.exe Chrome_WidgetWin_1"])
    capsys.readouterr()
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    # the other app starts its 1.5 s; one line, nothing hides yet
    assert _hidden_lines(out) == [] and rig.board._visible, out
    assert out.splitlines() == [
        "debrief: another app in front, hide in 1.5 s unless Rocket League returns"], out
    rig.wait(overlay.FOREGROUND_HIDE_S - 0.1)
    rig.panel._tick_debrief()
    assert rig.board._visible and rig.board.steps[-1] == (True, ""), rig.board.steps
    rig.wait(0.1)
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == ["debrief: hidden (foreground)"], out
    assert not rig.board._visible
    assert rig.board.steps[-1] == (False, "discord.exe Chrome_WidgetWin_1"), rig.board.steps


def test_short_focus_change_keeps_the_surface(rig, capsys):
    """another app in front for less than FOREGROUND_HIDE_S (a toast, an Alt+Tab glance) hides nothing; Rocket
    League back in front ends the episode, so the next app starts a fresh 1.5 s."""
    assert overlay.FOREGROUND_HIDE_S == 1.5
    rig.script([False], ["claude.exe Chrome_WidgetWin_1"])
    for _ in range(4):
        rig.panel._tick_debrief()
        rig.wait(0.3)
    rig.script([True], [RL_DESC])
    rig.panel._tick_debrief()
    rig.wait(1.0)
    rig.script([False], ["claude.exe Chrome_WidgetWin_1"])
    rig.panel._tick_debrief()
    rig.wait(1.0)
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == [] and rig.board._visible, out
    assert all(step == (True, "") for step in rig.board.steps), rig.board.steps
    assert out.count("debrief: another app in front, hide in") == 2, out


def test_rocket_league_read_again_before_the_hide(rig, capsys):
    """when the 1.5 s run out, rl_foreground is read once more; Rocket League in front then keeps it."""
    rig.script([False], ["discord.exe Chrome_WidgetWin_1"])
    rig.panel._tick_debrief()
    rig.wait(2.0)
    rig.script([False, True], ["discord.exe Chrome_WidgetWin_1"])  # the tick's read, then the read before the hide
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == [] and rig.board._visible, out
    assert rig.board.steps[-1] == (True, ""), rig.board.steps


def test_foreground_staging_is_a_shell_step():
    """explorer.exe ForegroundStaging (seen in front at a self-close) counts as a shell island."""
    assert overlay.is_shell_island("explorer.exe ForegroundStaging")
    assert not overlay.is_shell_island("claude.exe ForegroundStaging")


def test_rocket_league_in_front_throughout_keeps_the_sheet(rig, capsys):
    rig.script([True], [RL_DESC])
    for _ in range(3):
        rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == [] and "shell island" not in out, out
    assert rig.board._visible and rig.board.steps == [(True, "")] * 3, rig.board.steps


def test_rl_description_under_playback_follows_the_connection(rig, capsys, monkeypatch):
    # Under playback rl_foreground follows the fake Stats API; a window description never counts as Rocket League
    monkeypatch.setenv("BACKPOST_PLAYBACK", "1")
    rig.script([False], [RL_DESC])
    rig.panel._tick_debrief()
    rig.wait(overlay.FOREGROUND_HIDE_S)
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == ["debrief: hidden (foreground)"], out
    assert rig.board.steps[-1] == (False, RL_DESC), rig.board.steps


def test_failing_foreground_check_counts_as_rocket_league(rig, capsys, monkeypatch):
    def broken():
        raise OSError("foreground read failed")

    monkeypatch.setattr(overlay, "rl_foreground", broken)
    rig.script([False], ["discord.exe Chrome_WidgetWin_1"])
    rig.panel._tick_debrief()
    out = capsys.readouterr().out
    assert _hidden_lines(out) == [] and rig.board._visible, out
    assert rig.board.steps[-1] == (True, ""), rig.board.steps


# --- sheet focus ---
# Another desktop app in front at Ctrl+Shift+F8 while Rocket League runs: when the sheet opens and Windows refuses
# it the focus (`sheet focus call ret=0 err=18`, `sheet focus refused`), the sheet cannot take Esc on its own: without
# a global Esc hotkey the chord and the sheet's Close still close it.
#
# Whatever window is in front at the chord, Esc closes the open sheet; on close the focus goes back to the
# window that was in front before the open when that was not Rocket League (Rocket League is never forced to the front).
# Where Windows still refuses the focus, the sheet stays shown and a global Esc hotkey (held only while that sheet is open
# without the focus) closes it.
#
# No real window, hotkey or foreground is touched: user32, the windows and the Esc hotkey thread are stand-ins.
RL_HWND, OTHER_HWND, SHEET, PILL = 77, 55, 102, 101
NOACT = 0x08000000


class FakeU32:
    """The host's user32: extended styles per hwnd, the foreground hwnd, SetForegroundWindow granted or refused for
    the sheet (handing the front to another window always works: in these cases our process holds the right)."""

    def __init__(self, grant, front=RL_HWND):
        self.grant, self.fg, self.ex, self.calls = grant, front, {}, []

    def GetForegroundWindow(self):
        return self.fg

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        if hwnd != SHEET or self.grant:
            self.fg = hwnd
            return 1
        return 0

    def GetWindowLongPtrW(self, hwnd, index):
        return self.ex.get(hwnd, 0)

    def SetWindowLongPtrW(self, hwnd, index, value):
        old, self.ex[hwnd] = self.ex.get(hwnd, 0), value
        return old

    def GetAsyncKeyState(self, vk):
        return 0

    def RegisterRawInputDevices(self, devices, count, size):
        self.calls.append(("RegisterRawInputDevices",))
        return 1

    def GetSystemMetrics(self, index):
        return {0: 3840, 1: 2160}.get(index, 0)

    def SendInput(self, count, inputs, size):
        self.calls.append(("SendInput", self.fg))
        return count

    def EnumChildWindows(self, hwnd, callback, lparam):
        return 1

    def __getattr__(self, name):  # ShowWindow, SetWindowPos, EnableWindow, ...: recorded, succeed
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args: self.calls.append((name, *args)) or 1


class FakeEscKey:
    """The host's Esc hotkey (debriefwin._EscKey) as the host sees it: set() answers at once; calls are logged into
    the user32 call list so their order against SendInput / SetForegroundWindow shows."""

    def __init__(self, calls, ok=True):
        self.held, self.ok, self.calls = False, ok, calls

    def set(self, on):
        self.calls.append(("esc_key", bool(on)))
        self.held = bool(on) and self.ok
        return self.held


class Page:
    def __init__(self, hwnd):
        self.scripts = []
        self.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: hwnd), Invoke=lambda fn: fn())
        self.focus = False

    def evaluate_js(self, script):
        self.scripts.append(script)
        return True


def make_host(monkeypatch, grant, front=RL_HWND, esc=True, esc_ok=True):
    import sys
    fake = FakeU32(grant, front)
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    monkeypatch.setattr(debriefwin, "_native_api", lambda: (fake, SimpleNamespace(
        CreateRoundRectRgn=lambda *args: 1, DeleteObject=lambda *args: 1), lambda fn: fn))
    monkeypatch.setattr(debriefwin, "_user32", lambda: fake)
    monkeypatch.setattr(overlay, "rl_main_window", lambda: RL_HWND)
    monkeypatch.setattr(opener, "rl_foreground", lambda: fake.fg == RL_HWND)
    monkeypatch.setattr(opener, "window_pid", lambda hwnd: {OTHER_HWND: 4}.get(hwnd, 0), raising=False)
    monkeypatch.setattr(opener, "window_desc", lambda hwnd: {OTHER_HWND: "claude.exe Chrome_WidgetWin_1"}.get(
        hwnd, "? ?"), raising=False)
    monkeypatch.setattr(opener, "_processes", lambda: [])
    h = debriefwin._Host()
    h.windows = {"pill": Page(PILL), "sheet": Page(SHEET)}
    for event in h.loaded.values():
        event.set()
    if esc:
        h.esc_key = FakeEscKey(fake.calls, esc_ok)
    return h, fake


def run(h, *messages):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        for msg in messages:
            if msg == "esc hotkey":  # the Esc hotkey thread: the press already released the hotkey
                h.esc_key.held = False
                h.esc_pressed()
            elif isinstance(msg, str):
                h.page_close(msg)
            else:
                h.dispatch(msg)
    return [line for line in out.getvalue().splitlines() if line.startswith("debrief:")]


def opened(tmp_path, front=None, **extra):
    report = tmp_path / "live-focus.json"
    report.write_text(json.dumps({"live": True, "goals": [], "goals_live": []}), encoding="utf-8")
    sheet = {"op": "sheet", "open": True, "trigger": "chord", "interactive": True, **extra}
    if front is not None:
        sheet["front"] = front
    return {"op": "payload", "path": str(report)}, {"op": "pill", "state": "ready"}, sheet


def hints(page):
    return [s for s in page.scripts if '"op": "hint"' in s]


def drain(h):
    out = []
    while not h.ops.empty():
        out.append(h.ops.get_nowait())
    return out


# ---------------------------------------------------------------- host: the refused open
def test_refused_focus_restores_the_sheet_to_take_the_front(monkeypatch, tmp_path):
    """When Windows refuses SetForegroundWindow (as after a controller button), minimize-and-restore
    (SW_SHOWMINNOACTIVE, SW_RESTORE) gives the sheet the front so Raw Input registers and clicks stay off the game.
    The run-loop thread holds _lock around form.Invoke so the arrival thread cannot deadlock with the UI thread."""
    h, fake = make_host(monkeypatch, grant=False, front=RL_HWND)
    lock_at_invoke = []
    h.windows["sheet"].native.Invoke = lambda fn: (lock_at_invoke.append(h._lock.locked()), fn())

    def show_window(hwnd, cmd):
        fake.calls.append(("ShowWindow", hwnd, cmd))
        if hwnd == SHEET and cmd == 9 and ("ShowWindow", SHEET, 7) in fake.calls:
            fake.fg = SHEET
        return 1

    fake.ShowWindow = show_window
    lines = run(h, *opened(tmp_path, front=RL_HWND))
    assert lock_at_invoke == [True], lock_at_invoke
    assert ("ShowWindow", SHEET, 7) in fake.calls and ("ShowWindow", SHEET, 9) in fake.calls, fake.calls
    assert fake.calls.index(("ShowWindow", SHEET, 7)) < fake.calls.index(("ShowWindow", SHEET, 9)), fake.calls
    assert "debrief: sheet focused" in lines and "debrief: raw input registered" in lines, lines
    assert "debrief: sheet focus refused" not in lines, lines
    assert h.focused is True and h.windows["sheet"].focus is True and not h.esc_key.held
    assert hints(h.windows["sheet"]) == []
    del fake.calls[:]
    close_lines = run(h, "esc")
    assert fake.fg == RL_HWND and "debrief: focus back to RL" in close_lines, close_lines


def test_refused_focus_with_another_app_in_front_still_closes_on_esc(monkeypatch, tmp_path):
    """Another app in front at the chord, Windows refuses the sheet the focus, and Rocket League comes to the front
    meanwhile. The host holds the Esc hotkey (one line, the Esc hint); Esc gives the front back to the prior window
    (the press's foreground right) and closes the sheet to the pill; the hotkey is released on the close."""
    h, fake = make_host(monkeypatch, grant=False, front=OTHER_HWND)
    lines = run(h, *opened(tmp_path, front=OTHER_HWND))
    assert "debrief: sheet focus refused" in lines and h.focused is False, lines
    assert lines.count("debrief: esc closes the sheet (no focus)") == 1 and h.esc_key.held, lines
    assert any(debriefwin.ESC_HINT in s for s in hints(h.windows["sheet"])), h.windows["sheet"].scripts
    assert not any(debriefwin.FOCUS_HINT in s for s in hints(h.windows["sheet"]))
    assert h.rl_hwnd == OTHER_HWND and h.open_other, h.rl_hwnd
    fake.fg = RL_HWND  # Rocket League took the front meanwhile
    del fake.calls[:]
    lines = run(h, "esc hotkey")
    assert ("SetForegroundWindow", OTHER_HWND) in fake.calls and fake.fg == OTHER_HWND, fake.calls
    assert lines == ["debrief: focus back to another app"], lines
    assert drain(h) == [debriefwin.ESC_CLOSE] and "sheet" in h.visible, "the close runs on the run loop"
    lines = run(h, debriefwin.ESC_CLOSE)
    assert "sheet" not in h.visible and "pill" in h.visible, h.visible
    assert "debrief: sheet closed (esc key)" in lines, lines
    assert not h.esc_key.held and ("SetForegroundWindow", RL_HWND) not in fake.calls, fake.calls
    assert fake.ex[SHEET] & NOACT, "the closed sheet never activates"


def test_esc_never_forces_rocket_league_to_the_front(monkeypatch, tmp_path):
    """Rocket League in front at the chord (the target is Rocket League itself), or another window the owner chose
    since: the Esc press moves no window; the sheet still closes."""
    h, fake = make_host(monkeypatch, grant=False, front=RL_HWND)
    run(h, *opened(tmp_path, front=RL_HWND))
    assert h.esc_key.held and h.rl_hwnd == RL_HWND and not h.open_other
    del fake.calls[:]
    assert run(h, "esc hotkey") == [] and not [c for c in fake.calls if c[0] == "SetForegroundWindow"], fake.calls
    run(h, *drain(h))
    assert "sheet" not in h.visible and fake.fg == RL_HWND
    h2, fake2 = make_host(monkeypatch, grant=False, front=OTHER_HWND)
    run(h2, *opened(tmp_path, front=OTHER_HWND))
    fake2.fg = 300  # a third window took the front: it keeps it
    del fake2.calls[:]
    run(h2, "esc hotkey")
    assert not [c for c in fake2.calls if c[0] == "SetForegroundWindow"] and fake2.fg == 300, fake2.calls


def test_engine_hide_releases_the_esc_hotkey_before_the_resume_esc(monkeypatch, tmp_path):
    """The chord (engine `hide`) closes the refused sheet: the Esc hotkey goes before the host's own resume Esc, so
    that Esc reaches Rocket League and never the hotkey."""
    h, fake = make_host(monkeypatch, grant=False, front=RL_HWND)
    run(h, *opened(tmp_path))
    assert h.esc_key.held
    h.paused_rl = True  # this host's Esc had paused Free Play
    del fake.calls[:]
    lines = run(h, {"op": "hide", "rl_paused": True})
    assert "debrief: rl resumed" in lines, lines
    released = fake.calls.index(("esc_key", False))
    sent = [i for i, c in enumerate(fake.calls) if c[0] == "SendInput"]
    assert sent and released < sent[0], fake.calls


def test_refused_focus_without_the_hotkey_keeps_the_old_hint(monkeypatch, tmp_path):
    """No Esc hotkey (none started, or Windows gave it to another program): one line, and the sheet keeps the
    earlier hint; the chord still closes it."""
    h, _fake = make_host(monkeypatch, grant=False, esc=False)
    lines = run(h, *opened(tmp_path))
    assert "debrief: esc closes the sheet (no focus)" not in lines
    assert any(debriefwin.FOCUS_HINT in s for s in hints(h.windows["sheet"]))
    h, _fake = make_host(monkeypatch, grant=False, esc_ok=False)
    lines = run(h, *opened(tmp_path))
    assert lines.count("debrief: esc hotkey unavailable") == 1, lines
    assert any(debriefwin.FOCUS_HINT in s for s in hints(h.windows["sheet"]))


def test_close_on_a_sheet_refused_the_focus_closes_it(monkeypatch, tmp_path):
    """The sheet takes the mouse without the focus, so its Close is one click away: it closes to the pill and the
    window in front keeps the front. A blur still closes nothing."""
    h, fake = make_host(monkeypatch, grant=False, front=RL_HWND)
    run(h, *opened(tmp_path))
    assert h.focused is False and h.esc_key.held
    run(h, "blur")
    assert "sheet" in h.visible and h.island_blur is False
    del fake.calls[:]
    run(h, "esc")  # the page sends its Close as "esc"
    assert "sheet" not in h.visible and "pill" in h.visible and not h.esc_key.held, h.visible
    assert fake.fg == RL_HWND and not [c for c in fake.calls if c[0] == "SetForegroundWindow"], fake.calls


def test_opening_the_sheet_stops_the_ring_of_the_pill_it_covers(monkeypatch, tmp_path):
    """The pill page pauses its ring on `hide` (ui/src/overlay-host.ts) and counts the time until that call as shown,
    so the call comes at the pill's hide, before the sheet's paint and focus."""
    h, fake = make_host(monkeypatch, grant=True)
    payload, pill, sheet = opened(tmp_path)
    run(h, payload, pill, {"op": "pill_timer", "ms": 9000, "total_ms": 10000})
    del fake.calls[:]
    h.windows["pill"].evaluate_js = lambda script: fake.calls.append(("pill page", script)) or True
    run(h, sheet)
    stops = [i for i, call in enumerate(fake.calls) if call[0] == "pill page" and '{"op": "hide"}' in call[1]]
    assert len(stops) == 1, fake.calls
    hidden, shown = fake.calls.index(("ShowWindow", PILL, 0)), fake.calls.index(("ShowWindow", SHEET, 4))
    assert hidden < stops[0] < shown < fake.calls.index(("SetForegroundWindow", SHEET)), fake.calls


def test_esc_close_request_after_the_sheet_closed_does_nothing(monkeypatch, tmp_path):
    h, fake = make_host(monkeypatch, grant=False)
    run(h, *opened(tmp_path), {"op": "hide"})
    lines = run(h, debriefwin.ESC_CLOSE)
    assert lines == [] and "pill" not in h.visible, (lines, h.visible)


# ---------------------------------------------------------------- host: the granted focus
def test_granted_focus_hands_back_to_the_app_in_front_at_the_chord(monkeypatch, tmp_path):
    """Windows grants the focus while another app was in front at the chord: Esc on the page closes the sheet and
    the focus goes back to that app, not to Rocket League. No Esc hotkey is taken for a focused sheet."""
    h, fake = make_host(monkeypatch, grant=True, front=OTHER_HWND)
    lines = run(h, *opened(tmp_path, front=OTHER_HWND))
    assert "debrief: sheet focused" in lines and fake.fg == SHEET and not h.esc_key.held, lines
    assert ("esc_key", True) not in fake.calls
    del fake.calls[:]
    lines = run(h, "esc")
    assert fake.fg == OTHER_HWND and ("SetForegroundWindow", RL_HWND) not in fake.calls, fake.calls
    assert "debrief: focus back to another app" in lines, lines
    assert "debrief: focus back to RL" not in lines


def test_granted_focus_with_rocket_league_in_front_is_unchanged(monkeypatch, tmp_path):
    h, fake = make_host(monkeypatch, grant=True, front=RL_HWND)
    run(h, *opened(tmp_path, front=RL_HWND))
    lines = run(h, "esc")
    assert fake.fg == RL_HWND and lines.count("debrief: focus back to RL") == 1, lines
    h, fake = make_host(monkeypatch, grant=True, front=RL_HWND)
    run(h, *opened(tmp_path))  # an op without `front` (a respawned host's replay): the foreground at the open
    assert h.rl_hwnd == RL_HWND and run(h, "esc").count("debrief: focus back to RL") == 1


def test_sheet_op_front_is_only_a_window_not_ours():
    assert debriefwin.parse_line('{"op":"sheet","open":true,"trigger":"chord","front":55}')["front"] == 55
    assert debriefwin.ESC_CLOSE["op"] not in debriefwin.OPS, "the engine can never send the esc close"


# ---------------------------------------------------------------- host: the Esc hotkey thread
class FakeHotkeyApi:
    """RegisterHotKey's thread side: a message queue per test, GetMessageW blocks on it."""

    def __init__(self, register_ok=True):
        self.q, self.calls, self.register_ok = queue.Queue(), [], register_ok

    def PeekMessageW(self, *args):
        return 0

    def GetCurrentThreadId(self):
        return 4242

    def PostThreadMessageW(self, tid, message, wparam, lparam):
        self.q.put((message, wparam))
        return 1

    def GetMessageW(self, pmsg, hwnd, low, high):
        message, wparam = self.q.get(timeout=5)
        if message is None:
            return 0
        msg = pmsg._obj if hasattr(pmsg, "_obj") else pmsg
        msg.message, msg.wParam = message, wparam
        return 1

    def RegisterHotKey(self, hwnd, ident, mods, vk):
        self.calls.append(("register", ident, mods, vk, threading.get_ident()))
        return 1 if self.register_ok else 0

    def UnregisterHotKey(self, hwnd, ident):
        self.calls.append(("unregister", ident, threading.get_ident()))
        return 1


def test_esc_key_thread_registers_on_its_own_thread_and_releases_on_press():
    api = FakeHotkeyApi()
    presses = []
    key = debriefwin._EscKey(lambda: presses.append(key.held), api=(api, api)).start()
    try:
        assert key.set(True) is True and key.held
        reg = [c for c in api.calls if c[0] == "register"]
        assert reg and reg[0][1:4] == (debriefwin.ESC_HOTKEY_ID, debriefwin.MOD_NOREPEAT, debriefwin.VK_ESCAPE)
        assert reg[0][4] != threading.get_ident(), "RegisterHotKey must run on the hotkey thread"
        api.q.put((debriefwin.WM_HOTKEY, debriefwin.ESC_HOTKEY_ID))
        pressed = threading.Event()
        for _ in range(1000):  # condition poll, 10 s limit: returns as soon as the press reached the host
            if presses:
                break
            pressed.wait(0.01)
        assert presses == [False], "the press unregisters before the host acts"
        assert api.calls[-1][0] == "unregister"
        assert key.set(True) and key.set(False) is False and api.calls[-1][0] == "unregister"
    finally:
        api.q.put((None, 0))
    refused = FakeHotkeyApi(register_ok=False)
    key = debriefwin._EscKey(lambda: None, api=(refused, refused)).start()
    try:
        assert key.set(True) is False
    finally:
        refused.q.put((None, 0))


def test_esc_key_without_a_thread_is_never_held():
    assert debriefwin._EscKey(lambda: None).set(True) is False


# ---------------------------------------------------------------- engine: the chord's front
class World:
    def __init__(self, monkeypatch, front):
        self.front, self.brought = front, []
        monkeypatch.setattr(overlay, "rl_main_window", lambda: RL_HWND)
        monkeypatch.setattr(overlay, "bring_to_front", self._bring)
        monkeypatch.setattr(opener, "window_desc", lambda hwnd: {OTHER_HWND: "claude.exe Chrome_WidgetWin_1"}.get(
            hwnd, "rocketleague.exe LaunchUnrealUWindowsClient"), raising=False)

    def _bring(self, hwnd, u32=None):
        self.brought.append(hwnd)
        self.front = hwnd
        return None


def make_panel(monkeypatch, tmp_path, world):
    panel = overlay.Overlay(reports_dir=tmp_path / "reports")
    sent = []
    monkeypatch.setattr(panel, "_front_hwnd", lambda: world.front)
    monkeypatch.setattr(panel, "_allow_host_foreground", lambda: None)
    panel._debrief_writer_q = SimpleNamespace(put=sent.append)
    return panel, sent


def test_chord_open_carries_the_front_and_unfocused_close_gives_it_back(monkeypatch, tmp_path, capsys):
    """The toggle press that opens the sheet notes the window in front (claude.exe); the sheet op names it to the host
    (`front`), never in the op kept for a respawned host. The press that closes a sheet without the focus, with
    Rocket League now in front, gives claude.exe the front back on the hotkey thread."""
    world = World(monkeypatch, front=OTHER_HWND)
    panel, sent = make_panel(monkeypatch, tmp_path, world)
    board = panel.controller
    board.state = "pill"
    panel._hotkey_pressed(1)
    assert panel._chord_front == OTHER_HWND and panel.q.get_nowait() == ("toggle",)
    panel._send_debrief({"op": "sheet", "open": True, "trigger": "chord", "interactive": True})
    assert json.loads(sent[-1])["front"] == OTHER_HWND, sent
    assert "front" not in panel._debrief_ops["sheet"], panel._debrief_ops
    board.state, board.user_hidden = "sheet", False
    world.front = RL_HWND  # Rocket League came to the front; the sheet has no focus
    capsys.readouterr()
    panel._hotkey_pressed(1)
    assert world.brought == [OTHER_HWND], world.brought
    assert overlay.FRONT_BACK_LINE.format(desc="another app") in capsys.readouterr().out


def test_chord_close_never_moves_rocket_league_or_a_focused_sheet(monkeypatch, tmp_path):
    world = World(monkeypatch, front=RL_HWND)
    panel, _sent = make_panel(monkeypatch, tmp_path, world)
    board = panel.controller
    board.state = "pill"
    panel._hotkey_pressed(1)  # Rocket League in front at the open
    board.state, board.user_hidden = "sheet", False
    panel._hotkey_pressed(1)
    assert world.brought == [], "Rocket League at the open: nothing to give back"
    world.front = OTHER_HWND
    board.state = "pill"
    panel._hotkey_pressed(1)  # claude.exe in front at the open
    board.state = "sheet"
    world.front = 9999  # the focused sheet (the host) holds the front: the host hands back itself
    panel._hotkey_pressed(1)
    assert world.brought == [], world.brought


def test_engine_follows_the_host_close_of_an_unfocused_sheet(monkeypatch, tmp_path, capsys):
    """The sheet never held the foreground (Rocket League in front), so its window is learned once it is shown; when
    the host hides it (the Esc hotkey close) the controller follows to the pill."""
    from dataclasses import replace

    from backpost import live
    world = World(monkeypatch, front=RL_HWND)
    panel, _sent = make_panel(monkeypatch, tmp_path, world)
    monkeypatch.setattr(opener, "foreground_pid", lambda: 4200)
    for mod in (overlay, opener):
        monkeypatch.setattr(mod, "rl_foreground", lambda: True)
    monkeypatch.setattr(overlay, "rl_main_front", lambda u32=None: True)
    monkeypatch.setattr(panel, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(panel, "_check_rl_closed", lambda: None)
    panel.phase_fn = lambda: "menu"
    panel.freeplay_fn = lambda: replace(live.FreePlaySnapshot(), active=False)
    panel.debrief_proc = SimpleNamespace(pid=9100)
    shown = {"on": True}
    monkeypatch.setattr(overlay, "host_window", lambda pid, title, u32=None: SHEET if (
        pid == 9100 and title == overlay.SHEET_TITLE) else None)

    class U32:
        def __getattr__(self, name):
            return getattr(real, name)

        def IsWindowVisible(self, hwnd):
            return shown["on"] if hwnd == SHEET else 0

    real = overlay._u32
    monkeypatch.setattr(overlay, "_u32", U32())
    board = panel.controller
    board.sink = lambda op: None
    board.payload = {"game_id": 7}
    board.state, board._visible, board._sheet_visible = "sheet", True, True
    panel._tick_debrief()
    assert panel._sheet_hwnd == SHEET and board.state == "sheet"
    shown["on"] = False  # the host hid it (Esc hotkey close)
    capsys.readouterr()
    panel._tick_debrief()
    assert board.state != "sheet" and overlay.FOLLOW_LINE in capsys.readouterr().out


def test_no_input_injection_or_thread_input_sharing_for_the_focus():
    """EAC rule: the focus paths inject no input and share no thread input. Read from their compiled code
    (helpers_native), was inspect.getsource."""
    from helpers_native import native_calls
    for fn in (debriefwin._EscKey, debriefwin._Host.esc_pressed, debriefwin._Host._esc_hand_back,
               debriefwin._Host._esc_close, overlay.Overlay._toggle_front):
        assert native_calls(fn) == set(), (fn, native_calls(fn))


# --- sheet new match ---
# Next match starts while the sheet is open, and a blur with no foreground window keeps the
# sheet.
#
# Live lines, in order: `sheet shown (chord)`, `sheet focused`, `raw input registered`, ... `blur kept the sheet (front
# no window)`, `hidden (new match)`, `sheet focus refused (shell island gone)`, `sheet closed (engine hide op)`, `raw
# input removed`, `focus back to RL`. Engine side (debrief_ui controller) and host side (debriefwin._Host with a fake
# user32: no real window, no real foreground change).
GUID = "AA22BB33000000000000000000000011"  # a made-up match id
RL_HWND_sheet_new_match, PILL_sheet_new_match, SHEET_sheet_new_match = 77, 101, 102
RIDEV_REMOVE = 0x01


# ---------------------------------------------------------------- engine side (controller)

class Snap:
    active, paused, driving, offline_gameplay, session_id = True, False, False, False, 1


def _board(tmp_path, monkeypatch):
    from backpost import debrief_ui
    monkeypatch.chdir(tmp_path)
    now, ops = [100.0], []
    board = debrief_ui.DebriefController(clock=lambda: now[0], sink=ops.append, playlists=[11, 13],
                                         chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    board.pill_shown = lambda: True
    board.on_message(("ended", {"match_guid": GUID, "playlist": 11, "own": 2, "opp": 1, "overtime": False,
                                "line": {"score": 410, "goals": 1, "assists": 1, "saves": 2, "shots": 3},
                                "owner_team": 0, "mode": "2v2", "ended_at": 1786361000.0, "goals": []}))

    def step(t, phase="menu", snap=Snap(), fg=True, desc=""):
        now[0] = t
        before = len(ops)
        board.step(phase, snap, foreground=fg, front_desc=desc)
        return ops[before:]

    return SimpleNamespace(board=board, step=step, ops=ops)


def _debrief_lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("debrief:")]


def test_new_match_with_the_sheet_open_hides_it_once(tmp_path, monkeypatch, capsys):
    """The chord opens the sheet after the match; the next match's countdown hides it with one `hidden (new match)`
    line and one hide op (then quit); further countdown and live steps send nothing more."""
    rig = _board(tmp_path, monkeypatch)
    rig.step(100.0)
    rig.board.on_message(("toggle",))
    opened = rig.step(104.0)
    assert [op for op in opened if op["op"] == "sheet" and op["open"]], opened
    assert rig.board.state == "sheet"
    capsys.readouterr()
    out = rig.step(114.0, phase="countdown")
    assert [op["op"] for op in out].count("hide") == 1, out
    assert out[-1] == {"op": "quit"}, out
    assert not [op for op in out if op["op"] == "sheet" and op["open"]], out
    assert _debrief_lines(capsys) == ["debrief: hidden (new match)"]
    assert rig.board.state != "sheet"
    for t, phase in ((115.0, "countdown"), (116.0, "live"), (200.0, "live"), (300.0, "replay")):
        assert rig.step(t, phase=phase) == [], (t, phase)
    assert _debrief_lines(capsys) == [], "one close line per close"


# ---------------------------------------------------------------- host side (debriefwin._Host, fake user32)

class FakeU32_sheet_new_match:
    """user32 stand-in: the foreground hwnd, extended styles, Raw Input calls; SetForegroundWindow granted or not
    (the hand-back to Rocket League is always allowed: our process is in front)."""

    def __init__(self):
        self.fg, self.grant, self.ex, self.calls = RL_HWND_sheet_new_match, True, {}, []

    def RegisterRawInputDevices(self, devices, count, size):
        devices = getattr(devices, "_obj", devices)
        self.calls.append(("RegisterRawInputDevices",
                           tuple((devices[i].dwFlags, devices[i].hwndTarget or 0) for i in range(count))))
        return 1

    def GetForegroundWindow(self):
        return self.fg

    def SetForegroundWindow(self, hwnd):
        self.calls.append(("SetForegroundWindow", hwnd))
        if self.grant or hwnd == RL_HWND_sheet_new_match:
            self.fg = hwnd
            return 1
        return 0

    def GetWindowLongPtrW(self, hwnd, index):
        return self.ex.get(hwnd, 0)

    def SetWindowLongPtrW(self, hwnd, index, value):
        old, self.ex[hwnd] = self.ex.get(hwnd, 0), value
        return old

    def GetSystemMetrics(self, index):
        return {0: 3840, 1: 2160}.get(index, 0)

    def GetAsyncKeyState(self, vk):
        return 0

    def SendInput(self, count, inputs, size):
        self.calls.append(("SendInput",))
        return count

    def EnumChildWindows(self, hwnd, callback, lparam):
        return 1

    def __getattr__(self, name):  # ShowWindow, SetWindowPos, EnableWindow, ...: recorded, succeed
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args: self.calls.append((name, *args)) or 1


def _host(tmp_path, monkeypatch):
    from backpost import debriefwin, opener, overlay
    fake = FakeU32_sheet_new_match()
    monkeypatch.setattr(debriefwin, "_native_api", lambda: (fake, SimpleNamespace(
        CreateRoundRectRgn=lambda *args: 1, DeleteObject=lambda *args: 1), lambda fn: fn))
    monkeypatch.setattr(debriefwin, "_user32", lambda: fake)
    monkeypatch.setattr(overlay, "rl_main_window", lambda: RL_HWND_sheet_new_match)
    monkeypatch.setattr(opener, "rl_foreground", lambda: fake.fg == RL_HWND_sheet_new_match)
    names = {RL_HWND_sheet_new_match: "rocketleague.exe LaunchUnrealUWindowsClient", SHEET_sheet_new_match: "backpost-engine.exe WindowsForms10"}
    monkeypatch.setattr(opener, "window_pid", lambda hwnd: 0, raising=False)
    monkeypatch.setattr(opener, "window_desc", lambda hwnd: "no window" if not hwnd else names.get(hwnd, "? ?"),
                        raising=False)
    monkeypatch.setattr(opener, "foreground_desc", lambda: opener.window_desc(fake.fg))
    monkeypatch.setattr(opener, "_processes", lambda: [])
    h = debriefwin._Host()
    h.windows = {"pill": Page(PILL_sheet_new_match), "sheet": Page(SHEET_sheet_new_match)}
    for event in h.loaded.values():
        event.set()
    report = tmp_path / "live-next-match.json"
    report.write_text(json.dumps({"live": True, "result": {"word": "Win", "own": 3, "opp": 1},
                                  "goals": [], "goals_live": []}), encoding="utf-8")
    return h, fake, report


def _run(*steps):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        for step in steps:
            step()
    return [line for line in out.getvalue().splitlines() if line.startswith("debrief:")]


def _open_sheet(h, fake, report):
    lines = _run(lambda: h.dispatch({"op": "payload", "path": str(report)}),
                 lambda: h.dispatch({"op": "pill", "state": "ready"}),
                 lambda: h.dispatch({"op": "sheet", "open": True, "trigger": "chord", "interactive": True}))
    assert "sheet" in h.visible and h.focused and fake.fg == SHEET_sheet_new_match, (h.visible, fake.calls)
    assert lines.count("debrief: sheet focused") == 1 and lines.count("debrief: raw input registered") == 1, lines
    assert h.raw_registered
    return lines


def test_blur_with_no_foreground_window_keeps_the_sheet(tmp_path, monkeypatch):
    """Sequence 2: the sheet's page reports a blur while Windows has no foreground window (between Rocket League's
    menu and the match load). The sheet stays open and focused-owned, nothing is handed back, Raw Input stays, and the
    run loop waits (no refocus while no window is in front); once Rocket League is back the sheet takes the focus
    once."""
    from backpost import debriefwin
    h, fake, report = _host(tmp_path, monkeypatch)
    _open_sheet(h, fake, report)
    fake.fg = 0  # the sheet lost the foreground; no window holds it
    del fake.calls[:]
    lines = _run(lambda: h.page_close("blur"))
    assert lines == ["debrief: blur kept the sheet (front no window)"], lines
    assert "sheet" in h.visible and h.island_blur and h.focused and h.raw_registered
    assert h.ops.get_nowait() is debriefwin.WAKE, "the kept blur wakes the run loop"
    assert not [c for c in fake.calls if c[0] in ("SetForegroundWindow", "RegisterRawInputDevices")], fake.calls
    # the run loop polls while no window is in front: nothing happens
    for _ in range(3):
        assert _run(h.island_step) == [] and h.island_blur and "sheet" in h.visible
    # Rocket League back in front: one refocus, one line
    fake.fg = RL_HWND_sheet_new_match
    assert _run(h.island_step) == ["debrief: sheet focused (shell island gone)"]
    assert fake.fg == SHEET_sheet_new_match and not h.island_blur
    assert _run(h.island_step) == [], "the episode ended"


def test_new_match_hide_after_a_kept_blur_hands_the_focus_back_once(tmp_path, monkeypatch):
    """Sequence 1, host side, in the live order: kept blur (no window), Rocket League takes the front for the match,
    the island refocus is refused, then the engine's hide op (new match) closes the sheet: one `sheet closed (engine
    hide op)`, one Raw Input remove (before the hand-back), one `focus back to RL`; nothing is shown again."""
    h, fake, report = _host(tmp_path, monkeypatch)
    _open_sheet(h, fake, report)
    fake.fg = 0
    assert _run(lambda: h.page_close("blur")) == ["debrief: blur kept the sheet (front no window)"]
    fake.fg, fake.grant = RL_HWND_sheet_new_match, False  # the match window comes up; Windows refuses the sheet the front
    assert _run(h.island_step) == ["debrief: sheet focus refused (shell island gone)"]
    assert "sheet" in h.visible and fake.fg == RL_HWND_sheet_new_match
    del fake.calls[:]
    lines = _run(lambda: h.dispatch({"op": "hide", "rl_paused": False}))
    assert lines == ["debrief: sheet closed (engine hide op)", "debrief: raw input removed",
                     "debrief: focus back to RL"], lines
    assert not h.visible and not h.focused and not h.raw_registered and fake.fg == RL_HWND_sheet_new_match, (h.visible, fake.calls)
    removed = [c for c in fake.calls if c[0] == "RegisterRawInputDevices"]
    assert removed == [("RegisterRawInputDevices", ((RIDEV_REMOVE, 0), (RIDEV_REMOVE, 0)))], fake.calls
    assert fake.calls.index(removed[0]) < fake.calls.index(("SetForegroundWindow", RL_HWND_sheet_new_match)), fake.calls
    assert ("SetForegroundWindow", SHEET_sheet_new_match) not in fake.calls, "nothing refocuses the closed sheet"
    assert h.windows["sheet"].focus is False
    # later polls and a second hide do nothing more (once)
    assert _run(h.island_step, lambda: h.dispatch({"op": "hide", "rl_paused": False})) == []
    assert [c for c in fake.calls if c[0] == "RegisterRawInputDevices"] == removed
    assert fake.calls.count(("SetForegroundWindow", RL_HWND_sheet_new_match)) == 1, fake.calls


def test_new_match_hide_on_a_focused_sheet(tmp_path, monkeypatch):
    """Sequence 1 without the blur: the sheet still holds the front when the engine's hide op comes."""
    h, fake, report = _host(tmp_path, monkeypatch)
    _open_sheet(h, fake, report)
    del fake.calls[:]
    lines = _run(lambda: h.dispatch({"op": "hide", "rl_paused": False}))
    assert lines == ["debrief: sheet closed (engine hide op)", "debrief: raw input removed",
                     "debrief: focus back to RL"], lines
    assert fake.fg == RL_HWND_sheet_new_match and not h.visible and not h.raw_registered and not h.stopped.is_set()
