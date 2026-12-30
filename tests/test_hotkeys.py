"""Tests of the in-game hotkeys and the open-in-app chord."""
from __future__ import annotations
import os
from dataclasses import replace
import json
import queue
from pathlib import Path
from types import SimpleNamespace
import pytest
from backpost import app_signal, live, opener, overlay


# --- chord round trip ---
# Ctrl+Shift+R opens the match in the Backpost app and the same chord goes
# back to Rocket League. With the app in front and Rocket League running, the chord brings Rocket League's main window
# to the front on the hotkey thread (no report is sent) and the owed resume goes out on the next overlay tick; with
# Rocket League in front, or Rocket League closed, the chord opens the report as before. One decision line per chord.
# No real window is touched: the foreground, the windows and the app pipe are stand-ins.
APP_PID, RL_PID, OTHER_PID = 4100, 4200, 4300
RL_HWND = 77
IMAGES = {APP_PID: "backpost.exe", RL_PID: "rocketleague.exe", OTHER_PID: "chrome.exe"}


class World:
    """The stand-in desktop: who is in front, whether Rocket League runs, what bring_to_front does."""

    def __init__(self, monkeypatch, front="app", rl_running=True, refuse=None):
        self.front, self.rl_running, self.refuse = front, rl_running, refuse
        self.brought, self.sent = [], []
        pids = {"app": APP_PID, "rl": RL_PID, "other": OTHER_PID}
        monkeypatch.setattr(opener, "foreground_pid", lambda: pids[self.front])
        monkeypatch.setattr(opener, "foreground_desc", lambda: f"{IMAGES[pids[self.front]]} SomeClass")
        monkeypatch.setattr(overlay, "image_name", lambda pid: IMAGES.get(pid, ""))
        monkeypatch.setattr(overlay, "rl_main_window", lambda: RL_HWND if self.rl_running else None)
        monkeypatch.setattr(overlay, "rl_main_front", lambda u32=None: self.rl_running and self.front == "rl")
        for mod in (overlay, opener):
            monkeypatch.setattr(mod, "rl_foreground", lambda: self.rl_running and self.front == "rl")
        monkeypatch.setattr(overlay, "bring_to_front", self._bring)
        monkeypatch.setattr(app_signal, "signal_open", lambda path, *a, **k: self.sent.append(str(path)) or True)
        monkeypatch.setattr(app_signal, "last_signal_reason", "delivered", raising=False)

    def _bring(self, hwnd, u32=None):
        self.brought.append(hwnd)
        if self.refuse:
            return self.refuse
        self.front = "rl"
        return None


def make_panel(monkeypatch, tmp_path, game_id=7):
    """A real Overlay and DebriefController: the shown match `game_id`, RL paused by the sheet, the resume owed
    (the sheet closed while the app took the front: `rl resume deferred`)."""
    panel = overlay.Overlay(reports_dir=tmp_path / "reports")
    ops = []
    board = panel.controller
    board.sink = ops.append
    board.payload = {"game_id": game_id}
    board.state = "pill"
    board._visible = False  # hidden behind the app (the foreground hide)
    board._resume_owed = True
    monkeypatch.setattr(panel, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(panel, "_check_rl_closed", lambda: None)
    panel.open_runner = lambda fn: fn()
    panel.phase_fn = lambda: "menu"
    panel.freeplay_fn = lambda: replace(live.FreePlaySnapshot(), active=True, paused=True)
    return panel, ops


def resumes(ops):
    return [op for op in ops if op.get("op") == "rl" and op.get("resume")]


def lines(capsys):
    return [x for x in capsys.readouterr().out.splitlines() if x.startswith("report:")]


def test_chord_with_app_in_front_goes_back_to_rl_and_resumes(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="app")
    panel, ops = make_panel(monkeypatch, tmp_path)
    panel._tick_debrief()
    assert resumes(ops) == [], "no resume while the app is in front (deferred)"
    capsys.readouterr()
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.brought == [RL_HWND], world.brought
    assert world.sent == [], ("the chord re-sent the report while the app was in front", world.sent)
    assert lines(capsys) == [overlay.BACK_TO_RL_LINE]
    assert resumes(ops) == [{"op": "rl", "paused": True, "resume": True}], ops
    assert panel.pending_report is None
    assert panel.controller.state == "pill"
    assert not [op for op in ops if op.get("op") == "sheet" and op.get("open")], ops


GUID = "ABCDEF0123456789ABCDEF0123456789"


def _live_match(monkeypatch, tmp_path, support):
    """A real live client feeds the overlay a match up to its last second of play; match 7 is the one played before.
    Returns the desktop, the overlay, the client and the (event, time) that ends the match."""
    monkeypatch.chdir(tmp_path)  # the live report is written under the working folder
    world = World(monkeypatch, front="rl")
    panel, _ops = make_panel(monkeypatch, tmp_path, game_id=7)
    panel.controller.rl_running = lambda: True
    panel.lobby.runner = lambda fn: None
    monkeypatch.setattr(overlay, "newest_played_game", lambda reports_dir: 7)
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "backpost.db", overlay=panel)
    client._set_connected(True)
    panel.phase_fn = client.overlay_phase
    *play, (ended_at, ended) = support.scripted_stream(GUID)
    for now_s, event in play:
        client._handle(event, now_s)
    return world, panel, client, (ended, ended_at)


@pytest.mark.parametrize("pressed", ["in live play", "while the end is stored"])
def test_a_report_chord_in_a_match_opens_that_match_when_it_ends(monkeypatch, tmp_path, support, pressed):
    """The end can take any time to store (a locked database): until its message comes, the chord waits and never opens
    the match before."""
    world, panel, client, end = _live_match(monkeypatch, tmp_path, support)
    now, sent_while_stored = [100.0], []
    monkeypatch.setattr(overlay, "_now", lambda: now[0])
    if pressed == "in live play":
        panel._hotkey_pressed(2)
        panel._tick_debrief()

    def store(_state):
        if pressed != "in live play":
            panel._hotkey_pressed(2)
        for _ in range(2):
            panel._tick_debrief()
            now[0] += 60.0
        sent_while_stored.append(list(world.sent))
    client.on_match_end = store
    client._handle(*end)
    assert sent_while_stored == [[]]
    panel._tick_debrief()
    assert world.sent == [f"live-{GUID}"]


def test_a_match_that_ends_inside_an_overlay_tick_keeps_its_report(monkeypatch, tmp_path, support):
    """The tick reads the phase, the match ends, then the tick reads its queue: the end message counts, not the
    older phase."""
    world, panel, client, end = _live_match(monkeypatch, tmp_path, support)
    panel._hotkey_pressed(2)
    ends = [end]

    def phase():
        read = client.overlay_phase()
        if ends:
            client._handle(*ends.pop())
        return read
    panel.phase_fn = phase
    panel._tick_debrief()
    panel._tick_debrief()
    assert world.sent == [f"live-{GUID}"]
    assert panel.controller.payload["match_guid"] == GUID


@pytest.mark.parametrize("off", [False, True], ids=["overlay-on", "overlay-off"])
def test_a_controller_press_still_queued_at_the_kickoff_opens_nothing(monkeypatch, tmp_path, off):
    """The open-in-app button is the game's in a match, so its press is not kept for the end; a chord is, also when a
    controller press comes after it."""
    world = World(monkeypatch, front="rl")
    panel, _ops = make_panel(monkeypatch, tmp_path)
    monkeypatch.setattr(overlay, "newest_played_game", lambda reports_dir: 7)
    if off:
        panel.controller = None
    phase = ["menu"]
    panel.phase_fn = lambda: phase[0]

    def tick(now_phase):
        phase[0] = now_phase
        panel._tick(0.0)
    panel._report_pad_pressed()
    tick("countdown")
    tick("ended")
    assert world.sent == []
    panel._hotkey_pressed(2)
    tick("live")
    panel._report_pad_pressed()
    tick("live")
    tick("ended")
    assert world.sent == ["7"]


@pytest.mark.parametrize("off", [False, True], ids=["overlay-on", "overlay-off"])
@pytest.mark.parametrize("pad", [True, False], ids=["controller", "shortcut"])
def test_a_kickoff_while_the_newest_match_is_read_opens_nothing_in_play(monkeypatch, tmp_path, off, pad):
    """The read can wait seconds on a locked database. The shortcut waits for the match that began; the controller
    press is the game's by then."""
    world = World(monkeypatch, front="rl")
    panel, _ops = make_panel(monkeypatch, tmp_path)
    panel.controller.payload = None
    if off:
        panel.controller = None
    phase, newest = ["menu"], [7]
    panel.phase_fn = lambda: phase[0]

    def read(reports_dir):
        if phase[0] == "menu":
            phase[0] = "countdown"
        return newest[0]
    monkeypatch.setattr(overlay, "newest_played_game", read)
    panel._hotkey_pressed(2, pad=pad)
    panel._tick(0.0)
    assert world.sent == []
    phase[0], newest[0] = "ended", 8
    panel._tick(0.0)
    assert world.sent == ([] if pad else ["8"])


@pytest.mark.parametrize("then, opens", [("menu", True), ("countdown", False)])
def test_a_kickoff_inside_an_overlay_tick_keeps_the_sheet_closed(monkeypatch, tmp_path, then, opens):
    """The sheet takes the focus, so a press just before the kickoff must not open it over the countdown."""
    World(monkeypatch, front="rl")
    panel, ops = make_panel(monkeypatch, tmp_path)
    panel.controller.state, panel.controller._resume_owed = "ready", False
    phase, snap = ["menu"], panel.freeplay_fn()
    panel.phase_fn = lambda: phase[0]

    def freeplay():
        phase[0] = then
        return snap
    panel.freeplay_fn = freeplay
    panel._hotkey_pressed(1)
    panel._tick_debrief()
    assert [op["open"] for op in ops if op["op"] == "sheet"] == [True] * opens, ops


def test_round_trip_open_then_back(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="rl")
    panel, ops = make_panel(monkeypatch, tmp_path, game_id=3)
    panel.controller._resume_owed = False
    capsys.readouterr()
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.brought == [] and world.sent == ["3"] and panel.controller.state == "pill"
    assert not [op for op in ops if op.get("op") == "sheet" and op.get("open")], ops
    assert lines(capsys) == [overlay.CHORD_OPEN_LINE.format(desc="Rocket League"), overlay.REPORT_SENT_LINE]
    world.front = "app"  # the app raised itself on the open request
    panel.controller._resume_owed = True  # the sheet's close owed the resume, deferred while the app is in front
    panel._tick_debrief()
    assert resumes(ops) == []
    capsys.readouterr()
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.sent == ["3"] and world.front == "rl" and len(resumes(ops)) == 1, (world.sent, ops)
    assert lines(capsys) == [overlay.BACK_TO_RL_LINE]


def test_report_chord_round_trip_closes_the_open_sheet(monkeypatch, tmp_path, capsys):
    """The sheet is open over paused Free Play. The report chord sends the match to the app; the
    app takes the front and the sheet hides (state kept, the resume owed: sent, deferred). The same chord returns to
    Rocket League and closes the sheet (the report chord is one of the owner's closes), so the sheet does not
    come back over the game, and the owed resume goes out once with Rocket League in front (back, resumed)."""
    world = World(monkeypatch, front="rl")
    monkeypatch.setattr(overlay, "FOREGROUND_HIDE_S", 0.0)  # the 1.5 s away rule holds no tick here
    panel, ops = make_panel(monkeypatch, tmp_path, game_id=4)
    board = panel.controller
    board._resume_owed = False
    board.state, board._visible, board._sheet_visible, board._pause_rl = "sheet", True, True, True
    panel._hotkey_pressed(2)  # Ctrl+Shift+R with the sheet open and RL in front
    panel._tick_debrief()
    assert world.sent == ["4"], world.sent
    assert board.state == "sheet" and resumes(ops) == [], "no close and no resume at the first press"
    world.front = "app"  # the app raised itself on the open request
    panel._tick_debrief()
    assert board._resume_owed and resumes(ops) == [], ops  # the foreground hide owes the resume (deferred)
    capsys.readouterr()
    before = len(ops)
    panel._hotkey_pressed(2)  # the same chord with the app in front: back to RL
    panel._tick_debrief()
    panel._tick_debrief()
    assert world.front == "rl" and board.state != "sheet", board.state
    opened_again = [op for op in ops[before:] if op.get("op") == "sheet" and op.get("open")]
    assert opened_again == [], ("the sheet came back over Rocket League", ops)
    assert resumes(ops) == [{"op": "rl", "paused": True, "resume": True}], ops
    assert lines(capsys) == [overlay.BACK_TO_RL_LINE]


def test_chord_with_rl_closed_opens_the_report(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="app", rl_running=False)
    panel, _ops = make_panel(monkeypatch, tmp_path, game_id=5)
    capsys.readouterr()
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.brought == [] and world.sent == ["5"], (world.brought, world.sent)
    assert lines(capsys) == [overlay.CHORD_OPEN_LINE.format(desc="Backpost"), overlay.REPORT_SENT_LINE]


def test_chord_with_another_app_in_front_opens_the_report(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="other")
    panel, _ops = make_panel(monkeypatch, tmp_path, game_id=6)
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.brought == [] and world.sent == ["6"]


def test_failed_bring_to_front_logs_and_does_not_crash(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="app", refuse="refused")
    panel, ops = make_panel(monkeypatch, tmp_path)
    capsys.readouterr()
    for _ in range(2):
        panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
        panel._tick_debrief()
    assert world.brought == [RL_HWND, RL_HWND] and world.sent == [], (world.brought, world.sent)
    assert lines(capsys) == [overlay.BACK_TO_RL_FAILED_LINE.format(reason="refused")] * 2
    assert resumes(ops) == [], "no resume while the app stays in front"
    assert panel.controller is not None


def test_chord_check_error_falls_back_to_the_report(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="app")
    panel, _ops = make_panel(monkeypatch, tmp_path, game_id=9)

    def boom():
        raise OSError("enum failed")
    monkeypatch.setattr(overlay, "rl_main_window", boom)
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick_debrief()
    assert world.brought == [] and world.sent == ["9"]


def test_off_state_chord_goes_back_to_rl(monkeypatch, tmp_path, capsys):
    world = World(monkeypatch, front="app")
    panel, _ops = make_panel(monkeypatch, tmp_path)
    panel.controller = None  # a debrief fallback turned the overlay off
    capsys.readouterr()
    panel._hotkey_pressed(2)  # Ctrl+Shift+R (hotkey id 2)
    panel._tick(1.0)
    assert world.brought == [RL_HWND] and world.sent == []
    assert lines(capsys) == [overlay.BACK_TO_RL_LINE]


def test_app_in_front_rules(monkeypatch):
    monkeypatch.setattr(overlay, "image_name", lambda pid: {1: "backpost.exe", 2: "python.exe", 3: "cmd.exe",
                                                             4: "chrome.exe"}.get(pid, ""))
    assert overlay.app_in_front(1)  # installed or replica: Backpost.exe
    assert not overlay.app_in_front(4) and not overlay.app_in_front(0)
    monkeypatch.setattr(os, "getppid", lambda: 2)
    assert overlay.app_in_front(2)  # from source: the app is the engine's parent python process
    monkeypatch.setattr(os, "getppid", lambda: 3)
    assert not overlay.app_in_front(3)  # a shell parent is not the app

    def boom(pid):
        raise OSError("no access")
    monkeypatch.setattr(overlay, "image_name", boom)
    assert overlay.app_in_front(1) is False


class FakeU32:
    """user32 stand-in for bring_to_front: `grants` answers SetForegroundWindow call by call."""

    def __init__(self, grants, iconic=False, front=500, raise_on=None):
        self.grants, self.iconic, self.front, self.raise_on = list(grants), iconic, front, raise_on
        self.calls = []

    def _log(self, name, *args):
        self.calls.append((name,) + args)
        if name == self.raise_on:
            raise OSError("access denied")

    def IsIconic(self, hwnd):
        self._log("IsIconic", hwnd)
        return self.iconic

    def ShowWindow(self, hwnd, cmd):
        self._log("ShowWindow", hwnd, cmd)

    def SetForegroundWindow(self, hwnd):
        self._log("SetForegroundWindow", hwnd)
        ok = self.grants.pop(0)
        if ok:
            self.front = hwnd
        return ok

    def GetForegroundWindow(self):
        return self.front

    def BringWindowToTop(self, hwnd):
        self._log("BringWindowToTop", hwnd)


def test_bring_to_front_direct():
    u32 = FakeU32([1])
    assert overlay.bring_to_front(RL_HWND, u32) is None
    assert [c[0] for c in u32.calls] == ["IsIconic", "BringWindowToTop", "SetForegroundWindow"]


def test_bring_to_front_restores_a_minimized_window():
    u32 = FakeU32([1], iconic=True)
    assert overlay.bring_to_front(RL_HWND, u32) is None
    assert ("ShowWindow", RL_HWND, 9) in u32.calls


def test_bring_to_front_zero_return_but_in_front_counts():
    u32 = FakeU32([0], front=RL_HWND)
    assert overlay.bring_to_front(RL_HWND, u32) is None


def test_bring_to_front_refused_and_error():
    assert overlay.bring_to_front(RL_HWND, FakeU32([0])) == "refused"
    assert overlay.bring_to_front(RL_HWND, FakeU32([1], raise_on="BringWindowToTop")) == "OSError"


def test_hotkey_thread_queues_only_what_it_did_not_handle(monkeypatch, tmp_path):
    """The toggle and a report chord with RL in front reach the queue; a report chord with the app in front does
    not (it went back to Rocket League on the hotkey thread, where the foreground right holds): only the
    back-to-RL note follows, for the tick to close an open sheet."""
    world = World(monkeypatch, front="rl")
    panel, _ops = make_panel(monkeypatch, tmp_path)
    allowed = []
    monkeypatch.setattr(panel, "_allow_host_foreground", lambda: allowed.append(1))
    panel._hotkey_pressed(1)
    panel._hotkey_pressed(2)
    world.front = "app"
    panel._hotkey_pressed(2)
    queued = []
    while not panel.q.empty():
        queued.append(panel.q.get_nowait())
    assert queued == [("toggle",), ("report",), overlay.BACK_TO_RL_MSG] and allowed == [1] \
        and world.brought == [RL_HWND], queued


def test_no_forced_focus_tricks_in_overlay():
    """EAC: the back-to-RL path injects no input and shares no thread input. Read from the loaded
    module's code and attributes (helpers_native), was the text of overlay.py."""
    from helpers_native import native_calls
    assert native_calls(overlay) == set(), native_calls(overlay)


# --- hotkeys ---
# The two in-game hotkeys are editable on Setup and in Settings (one shared control, ui/src/surfaces/Hotkeys.tsx).
#
# The bindings stay in config.yaml (overlay_hotkey_toggle, overlay_hotkey_report); backpost/hotkeys.py holds the rules;
# Api.apply_bindings saves them without asking Windows; the engine's overlay reads a changed
# config.yaml and registers the new chords at once while Rocket League runs (WM_BIND_KEYS), keeps the old chord when
# Windows refuses the new one, and records that in hotkeys.json ("refused", additive). No real RegisterHotKey here:
# user32 is a fake.
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """The state folder under tmp."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))


def _api(tmp_path, extra=""):
    from backpost import app
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes((REPO / "config.example.yaml").read_bytes() + extra.encode("utf-8"))
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg)
    api.run_checks = lambda *a, **k: None
    return api, cfg


class User32:
    """RegisterHotKey refuses the virtual keys in `taken`; every call is recorded."""

    def __init__(self, taken=()):
        self.calls, self.taken = [], set(taken)

    def RegisterHotKey(self, hwnd, ident, mods, vk):
        self.calls.append(("register", ident, mods, vk))
        return 0 if vk in self.taken else 1

    def UnregisterHotKey(self, hwnd, ident):
        self.calls.append(("unregister", ident))
        return 1

    def PostThreadMessageW(self, tid, msg, wparam, lparam):
        self.calls.append(("post", msg))
        return 1


def _overlay(tmp_path, monkeypatch, user32, cfg_text=""):
    from backpost import overlay
    monkeypatch.setattr(overlay, "_u32", user32, raising=False)
    ov = overlay.Overlay(reports_dir=str(tmp_path / "reports"))
    ov.config_path = tmp_path / "config.yaml"
    ov.config_path.write_text(cfg_text or "player_ids: [x]\n", encoding="utf-8")
    ov._check_bindings()  # the first read: the bindings the engine started with
    while not ov.q.empty():
        ov.q.get_nowait()
    return ov


def _set_config(path: Path, toggle=None, report=None):
    lines = ["player_ids: [x]"]
    if toggle:
        lines.append(f"overlay_hotkey_toggle: {toggle}")
    if report:
        lines.append(f"overlay_hotkey_report: {report}")
    text = "\n".join(lines) + "\n"
    old = path.stat()
    path.write_text(text + ("#" * (old.st_size % 7 + 1)) + "\n", encoding="utf-8")  # a new size, so a new stamp


def _chords(ov):
    out = []
    while True:
        try:
            msg = ov.q.get_nowait()
        except queue.Empty:
            return out
        if msg[0] == "chords":
            out.append(msg[1])


# ---------------------------------------------------------------- the rules

@pytest.mark.parametrize("spec, chord", [
    ("ctrl+shift+f8", "ctrl+shift+f8"), ("Shift+Ctrl+K", "ctrl+shift+k"), ("alt+7", "alt+7"),
    ("control+alt+shift+z", "ctrl+alt+shift+z"), ("f9", "f9"), ("F24", "f24"), ("shift+f1", "shift+f1")])
def test_allowed_bindings_come_back_in_one_order(spec, chord):
    from backpost import hotkeys
    assert hotkeys.normalize(spec) == (chord, None)


@pytest.mark.parametrize("spec, text", [
    ("k", "Add Ctrl, Alt or Shift, or use a key from F1 to F24."),
    ("7", "Add Ctrl, Alt or Shift, or use a key from F1 to F24."),
    ("win+k", "Backpost can't use the Windows key. Use Ctrl, Alt or Shift."),
    ("ctrl+meta+k", "Backpost can't use the Windows key. Use Ctrl, Alt or Shift."),
    ("escape", "Use a letter, a digit or a key from F1 to F24."), ("esc", "Use a letter, a digit or a key from F1 to F24."),
    ("enter", "Use a letter, a digit or a key from F1 to F24."), ("tab", "Use a letter, a digit or a key from F1 to F24."),
    ("ctrl+escape", "Use a letter, a digit or a key from F1 to F24."), ("ctrl+space", "Use a letter, a digit or a key from F1 to F24."),
    ("ctrl+shift", "Use a letter, a digit or a key from F1 to F24."), ("f25", "Use a letter, a digit or a key from F1 to F24."),
    ("", "Use a letter, a digit or a key from F1 to F24."), ("ctrl+é", "Use a letter, a digit or a key from F1 to F24.")])
def test_refused_bindings_say_why(spec, text):
    from backpost import hotkeys
    assert hotkeys.normalize(spec) == (None, text)


def test_every_allowed_binding_registers(monkeypatch):
    """What the rules allow, the engine's parse_hotkey takes (config.load and RegisterHotKey read the same text)."""
    from backpost import hotkeys, overlay
    for spec in ("ctrl+alt+shift+z", "f24", "alt+0", "shift+f1"):
        chord, _ = hotkeys.normalize(spec)
        assert overlay.parse_hotkey(chord)


# ---------------------------------------------------------------- store, load, refused

def test_a_new_binding_is_stored_and_survives_a_restart(tmp_path):
    from backpost import app, config
    api, cfg = _api(tmp_path)
    reply = api.apply_bindings({"toggle": "Shift+Ctrl+K"})
    assert reply["ok"] is True and reply["slots"]["toggle"]["value"] == "ctrl+shift+k"
    assert reply["slots"]["toggle"]["label"] == "Ctrl+Shift+K"
    assert config.load(cfg).overlay_hotkey_toggle == "ctrl+shift+k"
    assert "overlay_hotkey_toggle: ctrl+shift+k" in cfg.read_text(encoding="utf-8")
    # a new app (a restart) reads the same binding; the hint text follows it
    again = app.Api(SimpleNamespace(), tmp_path / "reports", cfg).settings()
    assert again["slots"]["toggle"]["label"] == "Ctrl+Shift+K" and again["slots"]["toggle"]["value"] != again["defaults"]["toggle"]
    # the same keys again: nothing to save
    before = cfg.read_bytes()
    assert api.apply_bindings({"toggle": "ctrl+shift+k"})["ok"] is True and cfg.read_bytes() == before
    assert api.apply_bindings({"report": "f9"})["ok"] is True and config.load(cfg).overlay_hotkey_report == "f9"


@pytest.mark.parametrize("spec", ["k", "win+k", "esc", "enter", "tab"])
def test_a_binding_against_the_rules_is_not_saved(tmp_path, spec):
    api, cfg = _api(tmp_path)
    before = cfg.read_bytes()
    reply = api.apply_bindings({"toggle": spec})
    assert reply["ok"] is False and reply["slots"]["toggle"]["state"] == "refused"
    assert reply["slots"]["toggle"]["reason"]
    assert cfg.read_bytes() == before


def test_config_hotkeys_at_reads_fresh_and_never_raises(tmp_path):
    from backpost import config
    path = tmp_path / "config.yaml"
    assert config.hotkeys_at(path) is None
    path.write_text("player_ids: [x]\noverlay_hotkey_report: alt+9\n", encoding="utf-8")
    assert config.hotkeys_at(path) == {"toggle": "ctrl+shift+f8", "report": "alt+9", "lobby": "ctrl+shift+l"}
    path.write_text("overlay_hotkey_report: ctrl+nonsense\n", encoding="utf-8")
    assert config.hotkeys_at(path) is None


# ---------------------------------------------------------------- the engine: re-register on change

def test_engine_registers_a_changed_binding_at_once(tmp_path, monkeypatch, capsys):
    from backpost import overlay
    user32 = User32()
    ov = _overlay(tmp_path, monkeypatch, user32)
    main = set()
    ov._main_keys(main, True)  # Rocket League runs: ids 1 and 2 held
    assert main == {1, 2, 6}
    _chords(ov)
    ov._hotkey_tid = 7
    _set_config(ov.config_path, toggle="ctrl+alt+k")
    user32.calls.clear()
    ov._check_bindings()
    assert ("post", overlay.WM_BIND_KEYS) in user32.calls and ov._keys_posted is True
    ov._rebind_keys(main, True)  # the hotkey thread's WM_BIND_KEYS
    mods, vk = overlay.parse_hotkey("ctrl+alt+k")
    assert ("unregister", 1) in user32.calls and ("register", 1, mods | overlay.MOD_NOREPEAT, vk) in user32.calls
    assert ("unregister", 2) not in user32.calls, "the unchanged chord stays registered"
    assert main == {1, 2, 6} and ov.hotkeys[1] == ("ctrl+alt+k", "toggle")
    # the hints follow: the pill's and the sheet's chords
    assert _chords(ov) == [{"report": "ctrl+shift+r", "hide": "ctrl+alt+k"}]
    assert overlay.read_hotkey_state()["toggle"] == {"chord": "ctrl+alt+k", "ok": True}
    assert overlay.hotkey_states({"toggle": "ctrl+alt+k", "report": "ctrl+shift+r"}) == {"toggle": "ok", "report": "ok"}
    assert "overlay: hotkey toggle now ctrl+alt+k" in capsys.readouterr().out
    # an unchanged file is not read again, and nothing more is posted
    user32.calls.clear()
    ov._check_bindings()
    assert user32.calls == []


def test_engine_keeps_the_old_chord_when_windows_refuses(tmp_path, monkeypatch, capsys):
    from backpost import overlay
    _, taken_vk = overlay.parse_hotkey("ctrl+alt+k")
    user32 = User32(taken=[taken_vk])
    ov = _overlay(tmp_path, monkeypatch, user32)
    main = set()
    ov._main_keys(main, True)
    _chords(ov)
    _set_config(ov.config_path, toggle="ctrl+alt+k")
    ov._check_bindings()  # no hotkey thread queue yet: applied as if Rocket League were closed
    assert ov.hotkeys[1][0] == "ctrl+alt+k"
    # now with Rocket League running and the thread up: back to the default, then the refused chord
    ov.hotkeys = {1: ("ctrl+shift+f8", "toggle"), 2: ("ctrl+shift+r", "report")}
    ov._hotkey_tid = 7
    _set_config(ov.config_path, toggle="ctrl+alt+k", report="ctrl+shift+r")
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    old_mods, old_vk = overlay.parse_hotkey("ctrl+shift+f8")
    assert ("register", 1, old_mods | overlay.MOD_NOREPEAT, old_vk) in user32.calls, "the old chord is registered again"
    assert main == {1, 2, 6} and ov.hotkeys[1] == ("ctrl+shift+f8", "toggle") and ov.hotkey_ok["toggle"] is True
    assert _chords(ov) == [{"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"}], "the hints show the chord held"
    state = overlay.read_hotkey_state()
    assert state["toggle"] == {"chord": "ctrl+shift+f8", "ok": True, "refused": "ctrl+alt+k"}
    assert overlay.hotkey_states({"toggle": "ctrl+alt+k", "report": "ctrl+shift+r"})["toggle"] == "taken"
    assert overlay.hotkey_states({"toggle": "ctrl+shift+f8", "report": "ctrl+shift+r"})["toggle"] == "ok"
    out = capsys.readouterr().out
    assert "overlay: hotkey toggle ctrl+alt+k unavailable (in use); ctrl+shift+f8 kept" in out
    # the same file read again posts nothing more (the refused chord is the target already)
    user32.calls.clear()
    ov._check_bindings()
    assert user32.calls == []
    # Rocket League closes and starts again: the new binding is tried again, and now Windows gives it
    ov._main_keys(main, False)
    user32.taken.clear()
    ov._main_keys(main, True)
    assert ov.hotkeys[1] == ("ctrl+alt+k", "toggle") and main == {1, 2, 6}
    assert overlay.hotkey_states({"toggle": "ctrl+alt+k", "report": "ctrl+shift+r"})["toggle"] == "ok"


def test_engine_with_rocket_league_closed_uses_the_binding_at_the_next_start(tmp_path, monkeypatch):
    from backpost import overlay
    user32 = User32()
    ov = _overlay(tmp_path, monkeypatch, user32)
    ov._hotkey_tid = 7
    _set_config(ov.config_path, report="f9")
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(set(), False)
    assert user32.calls == [], "nothing registers while Rocket League is closed"
    assert ov.hotkeys[2] == ("f9", "report")
    main = set()
    ov._main_keys(main, True)
    assert ("register", 2, overlay.MOD_NOREPEAT, overlay.parse_hotkey("f9")[1]) in user32.calls and main == {1, 2, 6}


def test_engine_swaps_two_chords_without_a_clash(tmp_path, monkeypatch):
    from backpost import overlay
    user32 = User32()
    ov = _overlay(tmp_path, monkeypatch, user32)
    main = set()
    ov._main_keys(main, True)
    ov._hotkey_tid = 7
    _set_config(ov.config_path, toggle="ctrl+shift+r", report="ctrl+shift+f8")
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    kinds = [c[0] for c in user32.calls]
    assert kinds == ["unregister", "unregister", "register", "register"], "both go before either comes back"
    assert ov.hotkeys == {1: ("ctrl+shift+r", "toggle"), 2: ("ctrl+shift+f8", "report"),
                          6: ("ctrl+shift+l", "lobby")}


def test_engine_ignores_an_invalid_binding_in_the_file(tmp_path, monkeypatch, capsys):
    user32 = User32()
    ov = _overlay(tmp_path, monkeypatch, user32)
    ov._hotkey_tid = 7
    ov.config_path.write_text("player_ids: [x]\noverlay_hotkey_toggle: ctrl+nonsense\n", encoding="utf-8")
    user32.calls.clear()
    ov._check_bindings()
    assert user32.calls == [] and ov.hotkeys[1][0] == "ctrl+shift+f8"
    assert "config: hotkeys not read" in capsys.readouterr().out


def test_the_check_runs_with_each_rocket_league_check(tmp_path, monkeypatch):
    """A Rocket League check reads changed bindings and posts them to the hotkey
    thread (WM_BIND_KEYS); the thread's rebind is test_engine_swaps_two_chords_without_a_clash."""
    from backpost import overlay
    user32 = User32()
    ov = _overlay(tmp_path, monkeypatch, user32)
    ov._hotkey_tid = 7
    monkeypatch.setattr(overlay.opener, "rl_running", lambda: True)
    monkeypatch.setattr(overlay.opener, "rl_last_unknown", lambda: False)
    _set_config(ov.config_path, toggle="ctrl+shift+k")
    user32.calls.clear()
    ov._rl_check_at = 0.0
    ov._check_rl_closed()
    assert ("post", overlay.WM_BIND_KEYS) in user32.calls, user32.calls
    user32.calls.clear()
    ov._rl_check_at = 0.0
    ov._check_rl_closed()
    assert ("post", overlay.WM_BIND_KEYS) not in user32.calls, "an unchanged file posts nothing"


def test_no_binding_meets_the_sheets_esc_and_the_hint_reads_the_held_chord():
    """The sheet holds Esc as a global hotkey while it is open (debriefwin.ESC_HOTKEY_ID): no binding may use Esc,
    bare or with any modifier. The one hint row shows the report chord from the engine's chords op, so a rebound
    chord shows there."""
    from backpost import hotkeys
    for key in ("esc", "escape"):
        for mods in ("", "ctrl+", "alt+", "shift+", "ctrl+shift+", "ctrl+alt+shift+"):
            assert hotkeys.normalize(mods + key) == (None, hotkeys.BAD_KEY), mods + key
    # The hint row with a rebound chord is drawn in test_hotkeys_slow.py: test_the_sheet_hints_follow_the_chords_the_engine_holds


def test_apply_is_the_one_shortcut_call():
    """apply_bindings saves every shortcut change; the old one-key calls and the Windows check before a save are
    gone (the engine's register pass decides "working" or "taken")."""
    import importlib.util

    from backpost import app, hotkeys
    spec = importlib.util.spec_from_file_location("win_tray_hotkeys", REPO / "tools" / "win_tray.py")
    tray = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tray)
    assert "apply_bindings" in set(tray.API_NAMES)
    assert not ({"set_hotkey", "reset_hotkeys"} & set(tray.API_NAMES))
    assert not ({"set_hotkey", "reset_hotkeys"} & set(dir(app.Api)))
    assert not ({"check", "probe", "PROBE_ID", "REFUSED"} & set(vars(hotkeys)))
    json.dumps(tray.API_NAMES)


# ---------------------------------------------------------------- mouse buttons, all XInput pads, capture, config

def test_mouse_bindings_normalize_and_parse():
    from backpost import hotkeys, overlay
    for spec, want, vk in (("mouse3", "mouse3", 0x04), ("Mouse4", "mouse4", 0x05), ("  MOUSE5 ", "mouse5", 0x06)):
        assert hotkeys.normalize(spec) == (want, None)
        assert hotkeys.is_mouse(spec) is True
        assert overlay.parse_hotkey(want) == (0, vk)
        assert overlay.hotkey_states({"toggle": want}) == {"toggle": "ok"}
    for bad in ("mouse1", "mouse2", "mouse6", "ctrl+mouse4", "alt+mouse3", "shift+mouse5"):
        assert hotkeys.normalize(bad) == (None, hotkeys.BAD_KEY), bad
        assert hotkeys.is_mouse(bad) is False
        with pytest.raises(ValueError):
            overlay.parse_hotkey(bad)
    # Two key slots on one mouse button are refused by apply_bindings:
    # test_shortcuts_apply.py, test_a_mouse_button_on_two_key_slots_is_refused_and_changes_nothing


def test_mouse_poll_reads_only_while_rl_in_front_and_arms_on_start():
    from backpost import overlay
    assert overlay.MousePoll.POLL_S == 0.05
    front = {"rl": False}
    pressed_vks = {0x05: 0x8000}
    reads, fired = [], []

    def get_key_state(vk):
        reads.append(vk)
        return pressed_vks.get(vk, 0)

    poll = overlay.MousePoll(wanted=lambda: front["rl"], bindings=lambda: {1: 0x05},
                             press=fired.append, get_key_state=get_key_state)
    # Rocket League not in front: never reads GetAsyncKeyState
    assert poll.poll() is False and reads == [] and fired == []
    # Rocket League comes in front while mouse4 is already held: arms without firing
    front["rl"] = True
    assert poll.poll() is True and reads == [0x05] and fired == []
    assert poll.poll() is True and fired == []
    # Release, then press: fires once
    pressed_vks[0x05] = 0
    assert poll.poll() is True and fired == []
    pressed_vks[0x05] = 0x8000
    assert poll.poll() is True and fired == [1]
    assert poll.poll() is True and fired == [1]  # Held: no repeat
    # Leave Rocket League front, return while still held: re-arms without firing
    front["rl"] = False
    assert poll.poll() is False
    front["rl"] = True
    assert poll.poll() is True and fired == [1]


def test_engine_mouse_binding_skips_register_hotkey_and_rebinds(tmp_path, monkeypatch):
    from backpost import overlay
    _, taken_vk = overlay.parse_hotkey("ctrl+alt+k")
    user32 = User32(taken=[taken_vk])
    ov = _overlay(tmp_path, monkeypatch, user32, "player_ids: [x]\noverlay_hotkey_toggle: mouse4\n")
    main = set()
    ov._main_keys(main, True)
    assert main == {2, 6} and ov.hotkey_ok == {"toggle": True, "report": True, "lobby": True}
    assert ov._mouse_bindings() == {1: 0x05}
    assert not any(c[0] == "register" and c[1] == 1 for c in user32.calls)
    # Rebind toggle from mouse4 to a refused key chord: restores mouse4 without RegisterHotKey
    ov._hotkey_tid = 7
    _set_config(ov.config_path, toggle="ctrl+alt+k", report="ctrl+shift+r")
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    assert ov.hotkeys[1] == ("mouse4", "toggle") and ov.hotkey_ok["toggle"] is True and 1 not in main
    # Rebind report from key chord to mouse5: unregisters id 2, does not register mouse5
    _set_config(ov.config_path, toggle="mouse4", report="mouse5")
    ov._check_bindings()
    user32.calls.clear()
    ov._rebind_keys(main, True)
    assert ("unregister", 2) in user32.calls and not any(c[0] == "register" for c in user32.calls)
    assert ov.hotkeys[2] == ("mouse5", "report") and ov._mouse_bindings() == {1: 0x05, 2: 0x06}


def test_all_digital_xinput_pad_buttons_are_polled():
    import ctypes
    from backpost import lobby
    expected = {"a", "b", "x", "y", "lb", "rb", "back", "start", "l3", "r3",
                "dpad_up", "dpad_down", "dpad_left", "dpad_right"}
    assert set(lobby.PADS) == {"off"} | expected
    assert lobby.PADS["off"] == (0, "Not set")
    assert set(lobby.PAD_CAPS) == expected
    masks = [lobby.PADS[name][0] for name in expected]
    assert all(m != 0 for m in masks) and len(set(masks)) == len(expected)
    for name in expected:
        mask = lobby.PADS[name][0]
        seq = [0, mask, mask, 0]
        idx = {"n": 0}

        def get_state(slot, ref, _seq=seq, _idx=idx):
            if slot != 0:
                return 1167
            st = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
            st.Gamepad.wButtons = _seq[min(_idx["n"], len(_seq) - 1)]
            st.Gamepad.bLeftTrigger = 255
            st.Gamepad.bRightTrigger = 255
            _idx["n"] += 1
            return 0

        hits = []
        poll = lobby.PadPoll(wanted=lambda: True, button=lambda _m=mask: _m, press=lambda: hits.append(1),
                             get_state=get_state, name="test")
        for step in range(4):
            poll.step(step * 0.05)
        assert hits == [1], name
    assert not hasattr(lobby, "pad_used_by_game") and not hasattr(lobby, "PAD_GAME_NOTE"), "the note left"


def test_capture_pad_returns_next_pressed_button_and_times_out(monkeypatch):
    import ctypes
    import threading
    from backpost import lobby
    assert lobby.CAPTURE_TIMEOUT_S == 10.0
    # Held button (back) and analog triggers at start are ignored; newly pressed dpad_up in slot 2 is returned
    frames = [
        {0: lobby.PADS["back"][0], 2: 0},
        {0: lobby.PADS["back"][0], 2: 0},
        {0: lobby.PADS["back"][0], 2: lobby.PADS["dpad_up"][0]},
    ]
    now = [0.0]
    turn = [0]

    def fake_reader(slot, ref):
        frame = frames[min(turn[0], len(frames) - 1)]
        if slot not in frame:
            return 1167
        st = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
        st.Gamepad.wButtons = frame[slot]
        st.Gamepad.bLeftTrigger = 255
        st.Gamepad.bRightTrigger = 255
        return 0

    def fake_sleep(dt):
        now[0] += dt
        turn[0] += 1

    got = lobby.PadPoll.capture(get_state=fake_reader, clock=lambda: now[0], sleep=fake_sleep)
    assert got == "dpad_up"
    # Timeout after 10 s returns None
    now[0] = 0.0
    assert lobby.capture_pad(get_state=lambda s, r: 1167, clock=lambda: now[0], sleep=fake_sleep) is None
    assert now[0] >= 10.0
    # Already stopped returns None immediately
    stop = threading.Event()
    stop.set()
    assert lobby.capture_pad(get_state=fake_reader, clock=lambda: 0.0, sleep=fake_sleep, stop=stop) is None
    # Missing XInput returns None
    monkeypatch.setattr(lobby, "_xinput", lambda: None)
    assert lobby.capture_pad() is None


def test_config_pad_buttons_not_set_report_pad_and_journal_reminders(tmp_path):
    from backpost import config, lobby
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: [x]\n", encoding="utf-8")
    cfg = config.load(path)
    assert (cfg.lobby_pad, cfg.sheet_pad, cfg.report_pad, cfg.journal_enabled, cfg.journal_reminders) == (
        "off", "off", "off", True, True)
    assert config.journal_at(path) == {"enabled": True, "reminders": True}
    assert config.journal_at(tmp_path / "missing.yaml") == {"enabled": True, "reminders": True}
    assert config.report_pad_at(path) == "off"
    assert config.report_pad_at(tmp_path / "missing.yaml") == "off"
    # Every digital button works on lobby_pad, sheet_pad, report_pad
    for name in set(lobby.PADS) - {"off"}:
        path.write_text(f"player_ids: [x]\nlobby_pad: {name}\nsheet_pad: {name}\nreport_pad: {name}\n",
                        encoding="utf-8")
        loaded = config.load(path)
        assert (loaded.lobby_pad, loaded.sheet_pad, loaded.report_pad) == (name, name, name)
        assert config.report_pad_at(path) == name
    # "Not set", "off", and YAML bare off all read as "off"; journal_enabled and journal_reminders false work
    path.write_text("player_ids: [x]\nlobby_pad: Not set\nsheet_pad: off\nreport_pad: not_set\n"
                    "journal_enabled: false\njournal_reminders: false\noverlay_hotkey_toggle: mouse4\n",
                    encoding="utf-8")
    loaded = config.load(path)
    assert (loaded.lobby_pad, loaded.sheet_pad, loaded.report_pad) == ("off", "off", "off")
    assert loaded.journal_enabled is False and loaded.journal_reminders is False
    assert loaded.overlay_hotkey_toggle == "mouse4"
    assert config.journal_at(path) == {"enabled": False, "reminders": False}
    assert config.hotkeys_at(path)["toggle"] == "mouse4"
    # Invalid report_pad / journal_enabled / journal_reminders / mouse1
    path.write_text("player_ids: [x]\nreport_pad: trigger_left\n", encoding="utf-8")
    assert config.report_pad_at(path) == "off"
    with pytest.raises(config.ConfigError, match="report_pad"):
        config.load(path)
    path.write_text("player_ids: [x]\njournal_enabled: maybe\n", encoding="utf-8")
    assert config.journal_at(path)["enabled"] is True
    with pytest.raises(config.ConfigError, match="journal_enabled"):
        config.load(path)
    path.write_text("player_ids: [x]\njournal_reminders: maybe\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="journal_reminders"):
        config.load(path)
    path.write_text("player_ids: [x]\noverlay_hotkey_toggle: mouse1\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="overlay_hotkey_toggle"):
        config.load(path)
