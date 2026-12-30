"""The last input device. The poll (backpost/input_device.py) with a fake XInput reader and a fake
Windows last-input time; the stored file; the overlay's wiring (one chords op per change, no pill_timer, the device of
now on a host restart, Backpost's own Esc after a controller-opened sheet); the lobby's re-send."""
from __future__ import annotations

import ctypes
import json
import queue
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backpost import input_device, lobby, overlay


@pytest.fixture(autouse=True)
def _poll_on(monkeypatch, tmp_path):
    """The suite fixes the device (conftest: BACKPOST_INPUT_DEVICE=keyboard); these tests run the poll itself."""
    monkeypatch.delenv("BACKPOST_INPUT_DEVICE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))


class Pads:
    """A fake XInputGetState: slot 0 holds a pad with `buttons` and the two triggers; the other slots are empty."""

    def __init__(self):
        self.buttons, self.left, self.right, self.lx = 0, 0, 0, 0
        self.calls = self.packet = 0
        self._sent = None

    def __call__(self, slot, ref):
        self.calls += 1
        if slot != 0:
            return 1167  # ERROR_DEVICE_NOT_CONNECTED
        state = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
        now = (self.buttons, self.left, self.right, self.lx)
        self.packet += now != self._sent  # as XInput: the number moves with any change of the pad, a stick included
        self._sent = now
        state.dwPacketNumber = self.packet
        state.Gamepad.wButtons = self.buttons
        state.Gamepad.bLeftTrigger, state.Gamepad.bRightTrigger = self.left, self.right
        state.Gamepad.sThumbLX = self.lx
        return 0


class Keys:
    """A fake last-input tick (GetLastInputInfo)."""

    def __init__(self, tick=1000):
        self.tick = tick

    def __call__(self):
        return self.tick


def _watch(tmp_path, changes=None, wanted=lambda: True):
    pads, keys = Pads(), Keys()
    seen = [] if changes is None else changes
    watch = input_device.DeviceWatch(wanted=wanted, on_change=seen.append, get_state=pads, last_input=keys,
                                     path=tmp_path / "input-device.json")
    return watch, pads, keys, seen


def test_a_button_makes_it_the_controller_and_a_later_key_the_keyboard(tmp_path):
    watch, pads, keys, seen = _watch(tmp_path)
    assert watch.device == "keyboard"  # nothing stored
    assert watch.poll(0.0) is True  # the first read only arms
    assert seen == []
    pads.buttons = 0x0020  # View pressed
    watch.poll(0.25)
    assert watch.device == "controller" and seen == ["controller"]
    pads.buttons = 0  # released: still the controller
    watch.poll(0.5)
    assert watch.device == "controller" and seen == ["controller"]
    keys.tick = 1600  # a key press or a mouse move
    watch.poll(0.75)
    assert watch.device == "keyboard" and seen == ["controller", "keyboard"]
    watch.poll(1.0)  # no change keeps the device and calls nothing
    assert seen == ["controller", "keyboard"]


def test_a_trigger_counts_and_a_stick_alone_does_not(tmp_path):
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    pads.lx = 20000  # a stick move (the packet number moves too)
    watch.poll(0.25)
    assert watch.device == "keyboard" and seen == []
    pads.left = 10  # a trigger resting below the threshold is no press
    watch.poll(0.5)
    assert seen == []
    pads.right = 255
    watch.poll(0.75)
    assert watch.device == "controller" and seen == ["controller"]


def test_stick_moves_after_a_button_do_not_read_as_the_keyboard_for_one_second(tmp_path):
    """Windows moves its last-input time for stick moves too, so controller play flipped the hint about twice a
    second. A stick that drifts for ever holds the keyboard back for one second at most."""
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    pads.buttons = 0x1000
    keys.tick += 1
    watch.poll(0.25)
    for turn in (0.5, 0.75, 1.0):
        pads.lx += 5000
        keys.tick += 1
        watch.poll(turn)
        assert watch.device == "controller", turn
    pads.lx += 5000
    keys.tick += 1
    watch.poll(1.25)
    assert watch.device == "keyboard" and seen == ["controller", "keyboard"]


def test_a_quick_tap_of_backposts_button_keeps_the_controller_through_stick_moves(tmp_path):
    """The button's own faster poll sees a tap that begins and ends between two turns of this one."""
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    watch.set("controller", 0.1)
    pads.lx += 5000
    keys.tick += 1
    watch.poll(0.25)
    assert watch.device == "controller" and seen == ["controller"]


def test_a_key_counts_at_once_while_the_controller_rests(tmp_path):
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    pads.buttons = 0x1000
    watch.poll(0.25)
    keys.tick += 1
    watch.poll(0.5)
    assert seen == ["controller", "keyboard"]


def test_both_in_one_turn_the_controller_wins(tmp_path):
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    pads.buttons, keys.tick = 0x1000, 2000
    watch.poll(0.25)
    assert watch.device == "controller"


def test_a_button_held_when_the_poll_starts_is_no_change(tmp_path):
    running = {"on": False}
    watch, pads, keys, seen = _watch(tmp_path, wanted=lambda: running["on"])
    pads.buttons, keys.tick = 0x0020, 5
    assert watch.poll(0.0) is False  # Rocket League not running: nothing read
    assert pads.calls == 0
    running["on"] = True
    watch.poll(0.25)  # arms on the held button and the tick of now
    assert seen == []
    keys.tick = 9  # the tick is compared by inequality (it wraps), never by order
    watch.poll(0.5)
    assert watch.device == "keyboard" and seen == []  # already the keyboard: no change
    pads.buttons = 0
    watch.poll(0.75)
    assert seen == ["controller"]


def _saved(path):
    return json.loads(path.read_text(encoding="utf-8"))["device"] if path.exists() else None


def test_the_stored_file_decides_before_any_input_and_a_stable_change_reaches_it_after_one_second(tmp_path):
    path = tmp_path / "input-device.json"
    path.write_text(json.dumps({"device": "controller"}), encoding="utf-8")
    watch, pads, keys, seen = _watch(tmp_path)
    assert watch.device == "controller"
    stamp = path.stat().st_mtime_ns
    watch.poll(0.0)
    watch.poll(2.0)
    assert path.stat().st_mtime_ns == stamp  # no change, no write
    keys.tick += 1
    watch.poll(2.25)
    assert watch.device == "keyboard" and seen == ["keyboard"]  # the hint does not wait for the save
    watch.poll(3.0)
    assert path.stat().st_mtime_ns == stamp
    watch.poll(3.25)
    assert json.loads(path.read_text(encoding="utf-8")) == {"device": "keyboard"}
    assert input_device.DeviceWatch(get_state=Pads(), last_input=Keys(), path=path).device == "keyboard"


def test_rapid_changes_print_nothing_and_save_only_the_last_device(tmp_path, capsys):
    """The owner's logs held a line, and the disk a write, for each of about 80 changes a minute during play."""
    path = tmp_path / "input-device.json"
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    for turn in range(1, 42):  # ten seconds: a button, then a key, four times a second
        if turn % 2:
            pads.buttons ^= 0x1000
        else:
            keys.tick += 1
        watch.poll(turn * 0.25)
        assert not path.exists(), turn
    assert len(seen) == 41 and watch.device == "controller"
    watch.poll(41 * 0.25 + 1.0)
    assert _saved(path) == "controller"
    assert capsys.readouterr().out == ""


def test_a_device_that_changes_back_within_the_second_is_not_written(tmp_path):
    path = tmp_path / "input-device.json"
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    pads.buttons = 0x1000
    watch.poll(0.25)
    keys.tick += 1
    watch.poll(0.5)
    watch.poll(5.0)
    assert seen == ["controller", "keyboard"] and not path.exists()


def test_a_change_just_before_rocket_league_closes_is_saved(tmp_path):
    running = {"on": True}
    watch, pads, keys, seen = _watch(tmp_path, wanted=lambda: running["on"])
    watch.poll(0.0)
    pads.buttons = 0x1000
    watch.poll(0.25)
    running["on"] = False
    assert watch.poll(1.25) is False
    assert _saved(tmp_path / "input-device.json") == "controller"


def test_an_orderly_exit_saves_a_change_that_is_not_a_second_old(tmp_path):
    """The engine leaves by returning from its main thread; the poll thread is a daemon and gets no last turn."""
    path = tmp_path / "input-device.json"
    code = ("import sys; from backpost import input_device as d; "
            "w = d.DeviceWatch(wanted=lambda: False, get_state=lambda slot, ref: 1167, last_input=lambda: 1, "
            "path=sys.argv[1]); w.start(); w.set('controller')")
    done = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert _saved(path) == "controller"


def test_a_save_refused_by_a_lock_prints_one_warning_and_the_exit_saves_the_last_device(tmp_path, capsys):
    """Another program holds the file with no sharing: Windows refuses both the replace and a read of it."""
    import _winapi
    from backpost import logutil
    logutil.reset()
    path = tmp_path / "input-device.json"
    path.write_text(json.dumps({"device": "controller"}), encoding="utf-8")
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    held = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        for turn in (2.0, 5.0, 8.0):
            keys.tick += 1
            watch.poll(turn)
            watch.poll(turn + 1.0)
            pads.buttons ^= 0x1000
            watch.poll(turn + 1.25)
        keys.tick += 1
        watch.poll(11.0)
        watch.poll(12.0)
    finally:
        _winapi.CloseHandle(held)
    assert watch.device == "keyboard" and _saved(path) == "controller"
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and "device not stored" in lines[0], lines
    watch.close()
    assert _saved(path) == "keyboard"


@pytest.mark.parametrize("presses, due, saved, hints", [
    ([], 5.0, "controller", []),
    (["keyboard"], 1.0, "keyboard", []),
    (["keyboard", "keyboard", "keyboard"], 1.0, "keyboard", []),  # a repeated key does not start the second again
    (["controller", "keyboard"], 1.5, "keyboard", ["controller", "keyboard"])])
def test_a_file_locked_at_the_start_keeps_its_device_until_an_input_comes(tmp_path, presses, due, saved, hints):
    """The keyboard shown for an unreadable file is a guess: with no input the file stays, and one second after an
    input it holds the last device."""
    import _winapi
    path = tmp_path / "input-device.json"
    path.write_text(json.dumps({"device": "controller"}), encoding="utf-8")
    held = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        watch, pads, keys, seen = _watch(tmp_path)
    finally:
        _winapi.CloseHandle(held)
    assert watch.device == "keyboard"
    for n, device in enumerate(presses):
        watch.set(device, n * 0.5)
    watch.poll(due - 0.05)
    assert _saved(path) == "controller"
    watch.poll(due)
    assert _saved(path) == saved and seen == hints
    watch.close()
    assert _saved(path) == saved


def test_a_press_as_a_save_falls_due_waits_its_own_second(tmp_path):
    """The hotkey thread can change the device between the poll's age check and its write."""
    path = tmp_path / "input-device.json"
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    watch.set("controller", 0.25)
    watch.set("keyboard", 0.5)

    class PressFirst:
        def __enter__(self):
            watch.set("controller", 1.5)

        def __exit__(self, *exc):
            pass

    watch._save_lock, lock = PressFirst(), watch._save_lock
    watch.poll(1.5)
    watch._save_lock = lock
    assert watch.device == "controller" and not path.exists()
    watch.poll(2.5)
    assert _saved(path) == "controller"


def test_no_change_counts_once_the_exit_save_began(tmp_path, monkeypatch):
    """A trigger thread still runs during the exit: a late press must not leave the file behind the device."""
    path = tmp_path / "input-device.json"
    watch, pads, keys, seen = _watch(tmp_path)
    watch.set("controller", 0.0)
    late, replace = [], input_device.os.replace

    def press_then_replace(src, dst):
        late.append(watch.set("keyboard"))
        replace(src, dst)

    monkeypatch.setattr(input_device.os, "replace", press_then_replace)
    watch.close()
    assert late == [False] and seen == ["controller"]
    assert watch.device == _saved(path) == "controller"


def test_a_slow_read_does_not_shorten_the_second(tmp_path):
    """The second runs from the change, not from the start of the turn that found it."""
    path = tmp_path / "input-device.json"
    path.write_text(json.dumps({"device": "controller"}), encoding="utf-8")
    now, tick, slow = [0.0], [1], [0.0]

    def last_input():
        now[0] += slow[0]
        return tick[0]

    watch = input_device.DeviceWatch(get_state=Pads(), last_input=last_input, path=path, clock=lambda: now[0])
    watch.poll()
    now[0], tick[0], slow[0] = 1.0, 2, 0.75
    watch.poll()  # the change is found at 1.75
    slow[0] = 0.0
    now[0] = 2.0
    watch.poll()
    assert watch.device == "keyboard" and _saved(path) == "controller"
    now[0] = 2.75
    watch.poll()
    assert _saved(path) == "keyboard"


def test_a_slow_read_does_not_stretch_the_second_after_a_button(tmp_path):
    """The turn starts 0.75 s after the button and its read ends 1.15 s after it: a change of the time counts."""
    now, tick, slow, pads = [0.0], [1], [0.0], Pads()

    def last_input():
        now[0] += slow[0]
        return tick[0]

    watch = input_device.DeviceWatch(get_state=pads, last_input=last_input, path=tmp_path / "input-device.json",
                                     clock=lambda: now[0])
    watch.poll()
    pads.buttons = 0x1000
    now[0] = 0.25
    watch.poll()
    assert watch.device == "controller"
    pads.lx, tick[0] = 9000, 2
    now[0], slow[0] = 1.0, 0.4
    watch.poll()
    assert watch.device == "keyboard"


@pytest.mark.parametrize("text", [None, "", "{", "[1]", '{"device": "gamepad"}'])
def test_a_missing_or_broken_file_gives_the_keyboard(tmp_path, text):
    path = tmp_path / "input-device.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert _watch(tmp_path)[0].device == "keyboard"


def test_the_default_file_is_in_the_state_folder(tmp_path):
    from backpost import frozen
    assert input_device.state_path() == frozen.state_dir() / "input-device.json"
    input_device.write_stored("controller")
    assert input_device.read_stored() == "controller"


def test_a_fixed_device_runs_no_poll_and_touches_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKPOST_INPUT_DEVICE", "controller")
    path = tmp_path / "input-device.json"
    pads, keys = Pads(), Keys()
    watch = input_device.DeviceWatch(get_state=pads, last_input=keys, path=path)
    assert watch.device == "controller" and watch.start() is None
    keys.tick += 5
    assert watch.poll(0.0) is False and pads.calls == 0
    assert watch.set("keyboard") is False and watch.device == "controller" and not path.exists()
    monkeypatch.setenv("BACKPOST_INPUT_DEVICE", "nonsense")
    assert input_device.fixed() is None


def test_quiet_keeps_backposts_own_esc_from_reading_as_the_keyboard(tmp_path):
    """After a sheet op the host's Esc moves the last-input time; for QUIET_S it is taken into the baseline, so it
    never counts, not even on the first turn after the quiet spell."""
    watch, pads, keys, seen = _watch(tmp_path)
    watch.poll(0.0)
    watch.set("controller")  # the controller button that opened the sheet
    watch.quiet(0.1)
    keys.tick += 1  # the host's pause Esc
    watch.poll(0.25)
    keys.tick += 1  # a second Esc inside the spell
    watch.poll(0.1 + input_device.QUIET_S - 0.05)
    watch.poll(0.1 + input_device.QUIET_S + 0.2)  # the spell is over; the Esc ticks are old
    assert watch.device == "controller", seen
    keys.tick += 1  # a real key press after the spell
    watch.poll(0.1 + input_device.QUIET_S + 0.45)
    assert watch.device == "keyboard"


def test_the_quiet_spell_covers_the_hosts_worst_wait_before_its_esc(tmp_path):
    """The quiet spell is the host's worst case before its own Esc (the reveal's paint
    wait, the settle and the modifier wait on an open; the Esc hotkey release, the hand-back and the modifier wait on a
    close) plus 1.5 s, from the host's own constants. A last-input change 3 s after a sheet op is Backpost's Esc
    after a slow reveal and is ignored; one after the whole spell counts."""
    from backpost import debriefwin
    assert input_device.QUIET_S == pytest.approx(max(
        input_device.PAINT_WAIT_S + debriefwin.REVEAL_SETTLE_S + debriefwin.MODIFIER_WAIT_S,
        debriefwin.ESC_ACK_S + debriefwin.HANDBACK_WAIT_S + debriefwin.MODIFIER_WAIT_S) + 1.5)
    assert input_device.QUIET_S > 3.0 + debriefwin.MODIFIER_WAIT_S
    ov, pads, keys = _overlay(tmp_path)
    ov.device_watch.poll(0.0)
    ov.device_watch.set("controller")
    now = ov.device_watch.clock()
    ov._send_debrief({"op": "sheet", "open": True, "trigger": "chord"})
    keys.tick += 1  # the host's pause Esc after a slow reveal
    ov.device_watch.poll(now + 3.0)
    assert ov.device_watch.device == "controller"
    ov.device_watch.poll(now + input_device.QUIET_S + 0.1)  # the old Esc tick does not count late either
    assert ov.device_watch.device == "controller"
    keys.tick += 1  # a real key press after the whole spell
    ov.device_watch.poll(now + input_device.QUIET_S + 0.35)
    assert ov.device_watch.device == "keyboard"


def test_the_paint_wait_is_the_hosts_reveal_limit():
    """PAINT_WAIT_S mirrors a literal in debriefwin._Host._reveal (this test reads it, never changes it): a change
    there must change it here too."""
    import inspect
    import re
    from backpost import debriefwin
    source = inspect.getsource(debriefwin._Host._reveal)
    (limit,) = re.findall(r"deadline = time\.monotonic\(\) \+ ([0-9.]+)", source)
    assert float(limit) == input_device.PAINT_WAIT_S


# ---------------------------------------------------------------- the overlay


def _overlay(tmp_path, cfg="player_ids: [x]\n"):
    """An Overlay built without __init__ (as test_overlay_scale): a queue for the host, the device poll with fakes."""
    ov = overlay.Overlay.__new__(overlay.Overlay)
    ov.config_path = tmp_path / "config.yaml"
    ov.config_path.write_text(cfg, encoding="utf-8")
    ov._debrief_ops = {}
    ov._debrief_writer_q = queue.Queue()
    ov._debrief_writer_done = None
    ov._debrief_writers = []
    ov._look_stamp = None
    ov._look = {"opacity": 0.96, "pad": "", "report_pad": ""}
    ov._look_sent = None
    ov._chord_front = None
    ov.debrief_proc = None
    ov.debrief_job = None
    ov._warming = False
    ov._debrief_respawns = 0
    ov.controller = SimpleNamespace(state="ready", _visible=True)
    ov.q = queue.Queue()
    ov.lobby = lobby.LobbyView(sink=lambda op: True)
    pads, keys = Pads(), Keys()
    ov.device_watch = input_device.DeviceWatch(on_change=lambda device: ov.q.put((overlay.DEVICE_MSG, device)),
                                               get_state=pads, last_input=keys, path=tmp_path / "input-device.json")
    return ov, pads, keys


def _sent(ov):
    out = []
    while not ov._debrief_writer_q.empty():
        out.append(json.loads(ov._debrief_writer_q.get_nowait()))
    return out


def _pump(ov):
    """The overlay tick's queue step for the device messages only."""
    while not ov.q.empty():
        msg = ov.q.get_nowait()
        if msg[0] == overlay.DEVICE_MSG:
            ov._device_changed(msg[1])


@pytest.mark.parametrize("button", ["lobby_pad", "sheet_pad", "report_pad"])
def test_the_pads_are_read_only_while_a_controller_button_is_set(tmp_path, monkeypatch, button):
    """The owner's choice for the controller: "no button set, no reading"."""
    ov = overlay.Overlay(reports_dir=tmp_path / "reports")
    ov.config_path = tmp_path / "config.yaml"
    ov._rl_seen = True
    monkeypatch.setattr(ov, "PAD_STAT_TTL_S", 0.0)  # each turn sees the settings of now
    pads, reads = Pads(), []
    ov.device_watch.get_state, ov.device_watch.path = pads, tmp_path / "input-device.json"
    ov.device_watch.last_input = lambda: reads.append(1) or 1000

    def turns_read(setting):
        ov.config_path.write_text(f"player_ids: [x]\n{setting}", encoding="utf-8")
        pads.calls, reads[:] = 0, []
        turns = [ov.device_watch.poll(float(t)) for t in range(3)]
        return turns, pads.calls > 0, bool(reads)

    assert turns_read("") == ([False] * 3, False, False)
    assert turns_read(f"{button}: back\n") == ([True] * 3, True, True)
    assert turns_read(f"{button}: 'off'\n") == ([False] * 3, False, False)
    ov._rl_seen = False
    assert turns_read(f"{button}: back\n") == ([False] * 3, False, False), "Rocket League does not run"


def test_every_chords_op_carries_the_device_and_the_report_button(tmp_path):
    ov, pads, keys = _overlay(tmp_path, "player_ids: [x]\nsheet_pad: back\nreport_pad: start\n")
    ov._send_debrief({"op": "chords", "report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    (op,) = _sent(ov)
    assert (op["pad"], op["report_pad"], op["device"]) == ("View", "Menu", "keyboard"), op


def test_a_device_change_sends_one_chords_op_and_no_timer(tmp_path):
    ov, pads, keys = _overlay(tmp_path, "player_ids: [x]\nsheet_pad: back\n")
    ov._send_debrief({"op": "chords", "report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    ov._send_debrief({"op": "pill", "state": "ready"})
    _sent(ov)
    ov.device_watch.poll(0.0)
    pads.buttons = 0x0020
    ov.device_watch.poll(0.25)
    _pump(ov)
    sent = _sent(ov)
    assert [op["op"] for op in sent] == ["chords"], sent
    assert sent[0]["device"] == "controller" and sent[0]["pad"] == "View" and sent[0]["report_pad"] == "", sent
    assert (sent[0]["report"], sent[0]["hide"]) == ("ctrl+shift+r", "ctrl+shift+f8"), sent  # the held chords stay
    assert ov._debrief_ops["chords"]["device"] == "controller"
    _pump(ov)
    assert _sent(ov) == []  # no second op for the same device


def test_a_restarted_host_gets_the_device_of_now(tmp_path, monkeypatch):
    ov, pads, keys = _overlay(tmp_path)
    ov._debrief_ops = {"chords": {"op": "chords", "report": None, "hide": "ctrl+shift+f8", "device": "keyboard"},
                       "pill": {"op": "pill", "state": "ready"}}
    ov.device_watch.set("controller")
    ov.q.queue.clear()

    class _Proc:
        pid, _handle = 4242, 1

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(overlay.subprocess, "Popen", lambda *a, **kw: _Proc())
    monkeypatch.setattr(overlay, "_job_for", lambda proc: 99)
    monkeypatch.setattr(overlay.threading, "Thread", _NoThread)
    ov._start_debrief()
    replayed = _sent(ov)
    assert [op["op"] for op in replayed] == ["chords", "pill"]
    assert replayed[0]["device"] == "controller", replayed


def test_a_controller_opened_sheet_over_free_play_still_reads_the_button_after_the_hosts_esc(tmp_path):
    """The sheet's controller button opens the sheet; the host presses Esc to pause Free Play (the Windows
    last-input time moves). The device stays the controller, so Close names the button, also after the spell."""
    ov, pads, keys = _overlay(tmp_path, "player_ids: [x]\nsheet_pad: back\n")
    ov.device_watch.poll(0.0)
    ov._sheet_pad_pressed()  # the pad thread: the device first, then the toggle
    assert ov.device_watch.device == "controller"
    ov._send_debrief({"op": "sheet", "open": True, "trigger": "chord"})  # the overlay queues the sheet op
    keys.tick += 1  # the host's pause Esc (debriefwin.py SendInput)
    ov.device_watch.poll(ov.device_watch.clock())
    ov.device_watch.poll(ov.device_watch.clock() + input_device.QUIET_S + 0.1)  # the first turn after the spell
    assert ov.device_watch.device == "controller"
    _pump(ov)
    chords = [op for op in _sent(ov) if op["op"] == "chords"]
    assert chords and chords[-1]["device"] == "controller" and chords[-1]["pad"] == "View", chords


def test_a_hotkey_sets_the_keyboard_and_a_controller_button_the_controller(tmp_path):
    ov, pads, keys = _overlay(tmp_path)
    ov.hotkeys = {1: ("ctrl+shift+f8", "toggle"), 2: ("ctrl+shift+r", "report"), overlay.LOBBY_ID: ("f9", "lobby")}
    ov._chord_back_to_rl = lambda: False
    ov._lobby_pad_pressed()
    assert ov.device_watch.device == "controller"
    ov._mouse_pressed(overlay.LOBBY_ID)  # a mouse button bound as a key is the key option
    assert ov.device_watch.device == "keyboard"
    ov._report_pad_pressed()  # the open-in-app button goes through the hotkey path, as the controller
    assert ov.device_watch.device == "controller"
    msgs = list(ov.q.queue)
    assert (overlay.LOBBY_KEY_MSG, "pad") in msgs and ("report", "pad") in msgs, msgs


def test_the_quiet_ops_are_sheet_hide_and_pill(tmp_path):
    ov, pads, keys = _overlay(tmp_path)
    for op in ({"op": "chords", "report": None, "hide": None}, {"op": "pill_timer", "ms": 1, "total_ms": 2},
               {"op": "lobby", "open": False}):
        ov._send_debrief(op)
    assert ov.device_watch._quiet_until == 0.0
    ov._send_debrief({"op": "hide"})
    assert ov.device_watch._quiet_until > 0.0


def test_the_hosts_deferred_resume_esc_is_quiet_and_a_plain_rl_op_is_not(tmp_path):
    """The `rl` op with "resume" makes the host press Esc (debriefwin.py `_resume_rl`), as
    after a sheet, hide or pill op; a plain `rl` op (the Free Play pause state) presses nothing."""
    ov, pads, keys = _overlay(tmp_path)
    ov._send_debrief({"op": "rl", "paused": True})
    assert ov.device_watch._quiet_until == 0.0
    ov.device_watch.poll(0.0)
    ov.device_watch.set("controller")
    now = ov.device_watch.clock()
    ov._send_debrief({"op": "rl", "paused": True, "resume": True})
    keys.tick += 1  # the host's resume Esc
    ov.device_watch.poll(now + 0.25)
    ov.device_watch.poll(now + input_device.QUIET_S + 0.1)
    assert ov.device_watch.device == "controller"
    keys.tick += 1  # a real key press after the spell
    ov.device_watch.poll(now + input_device.QUIET_S + 0.35)
    assert ov.device_watch.device == "keyboard"


def test_a_steady_hidden_state_sends_no_quiet_op_every_tick():
    """The quiet spell holds only if the quiet ops go out on a change, not on every overlay tick: else the keyboard would never
    count while that state lasts. A real DebriefController stepped in a match and in the menu with nothing shown."""
    from backpost.debrief_ui import DebriefController
    sent = []
    ctl = DebriefController(clock=lambda: 100.0, sink=sent.append, playlists=(), chords={"report": None, "hide": None})
    for _ in range(5):
        ctl.step("live", None)
    for _ in range(5):
        ctl.step("menu", None)
    quiet = [op for op in sent if op["op"] in overlay.QUIET_OPS or (op["op"] == "rl" and op.get("resume") is True)]
    assert [op["op"] for op in quiet] == ["hide"], sent  # the one hide at the match start, not one per tick


# ---------------------------------------------------------------- the lobby


def _lobby_view():
    sent = []
    view = lobby.LobbyView(sink=lambda op: sent.append(op) or True, runner=lambda fn: None)
    view.keys = ["Ctrl", "Shift", "L"]
    return view, sent


def test_the_lobby_payload_carries_the_device():
    view, sent = _lobby_view()
    assert view.payload()["device"] == "keyboard"
    view.device = "controller"
    assert view.payload()["device"] == "controller"
    view.device = "joystick"
    assert view.payload()["device"] == "keyboard"


def test_a_device_change_resends_a_shown_lobby_and_nothing_when_hidden_or_parked():
    view, sent = _lobby_view()
    view.device_changed("controller")  # hidden: nothing sent, the value kept
    assert sent == [] and view.device == "controller"
    view.guid, view.match = "G1", {"playlist": 13, "players": []}
    view._show("chord")
    sent.clear()
    view.device_changed("keyboard")
    assert sent == [{"op": "lobby", "open": True, "data": view.payload()}] and sent[0]["data"]["device"] == "keyboard"
    assert view.shown is True and not view.parked  # still shown, no hide op between
    view.device_changed("keyboard")
    assert len(sent) == 1  # the same device: nothing
    view.parked = True
    view.device_changed("controller")
    assert len(sent) == 1 and view.shown is True  # parked: stays hidden, nothing sent
    view.front(True, 0.0)  # Rocket League back in front: the re-shown lobby names the device of now
    assert sent[-1]["data"]["device"] == "controller"
