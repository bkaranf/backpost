"""The overlay comes back after a fault: one fault of its loop or of a window never ends it, and an overlay that
stopped after repeated faults is on again from the app's Restart button, with the engine and its live match untouched.

No window, no process: the overlay runs on the stand-in hosts of tests/test_overlay_host.py, the supervisor on the
stand-in engine of tests/test_on_off.py."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from backpost import app_engine, debriefwin, overlay
from helpers_node_ts import run_ts
from test_lobby import _match
from test_on_off import _api, rig  # noqa: F401  (rig is a fixture)
from test_overlay_host import GUID_A, GUID_B, World, ended_info, until

OFF = "overlay off until restart"


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


@pytest.fixture
def loop(world, monkeypatch):
    """The overlay's real loop on its own thread, with short waits. `loop.fail` is the number of turns that raise;
    `loop.failing` gives the same faults to another step of a turn."""
    monkeypatch.setattr(overlay, "LOOP_FAULT_WAIT_S", 0.001)
    monkeypatch.setattr(overlay, "POLL_MS", 1)
    panel, state = world.panel, SimpleNamespace(fail=0, raised=0)

    def failing(step):
        def tick():
            if state.fail > 0:
                state.fail -= 1
                state.raised += 1
                raise RuntimeError(f"fault {state.raised}")
            step()
        return tick
    state.failing = failing
    monkeypatch.setattr(panel, "_tick_debrief", failing(panel._tick_debrief))
    thread = threading.Thread(target=panel._run_debrief, daemon=True)
    state.start = thread.start
    state.thread = thread
    yield state
    if thread.ident is not None:
        panel.q.put(("quit",))
        thread.join(10)
        assert not thread.is_alive()


def _shows_a_pill(world, guid):
    world.panel.q.put(("ended", ended_info(guid)))
    return until(lambda: any("pill" in host.ops() for host in world.alive()))


# --- the loop ---
def test_a_fault_in_one_turn_of_the_loop_keeps_the_overlay(world, loop, capsys):
    loop.fail = 1
    loop.start()
    assert _shows_a_pill(world, GUID_A), "the overlay ended with its first fault"
    out = capsys.readouterr().out
    assert out.count("overlay: debrief error RuntimeError: fault 1") == 1 and OFF not in out, out


def test_faults_that_lie_far_apart_never_turn_the_overlay_off(world, loop, monkeypatch, capsys):
    monkeypatch.setattr(overlay, "LOOP_FAULT_WINDOW_S", 0.0)  # Every earlier fault is out of the window
    loop.fail = overlay.LOOP_FAULTS * 3
    loop.start()
    assert _shows_a_pill(world, GUID_A)
    assert loop.raised == overlay.LOOP_FAULTS * 3 and OFF not in capsys.readouterr().out


def test_repeated_faults_turn_the_overlay_off_once_and_a_restart_brings_it_back(world, loop, capsys):
    loop.start()
    assert _shows_a_pill(world, GUID_A)
    loop.fail = 10 ** 9
    assert until(lambda: world.panel.controller is None), "faults without an end never turned the overlay off"
    assert until(lambda: world.alive() == []), "the host of a stopped overlay runs on"
    assert loop.raised == overlay.LOOP_FAULTS
    assert loop.thread.is_alive(), "the loop ended, so no restart can reach it"
    loop.fail = 0
    world.panel.restart()
    assert until(lambda: world.panel.controller is not None)
    assert _shows_a_pill(world, GUID_B)
    lines = capsys.readouterr().out.splitlines()
    assert [ln for ln in lines if ln.endswith(OFF)] == [f"debrief: repeated faults{app_engine.OVERLAY_OFF_END}"]
    assert lines.count(app_engine.OVERLAY_ON_LINE) == 1


def test_faults_from_before_a_restart_never_turn_the_new_overlay_off(world, loop, monkeypatch, capsys):
    """The loop can go on to fail while the overlay is off; those faults are recent still when the user restarts it."""
    monkeypatch.setattr(world.panel, "_tick_off", loop.failing(world.panel._tick_off))
    loop.fail = overlay.LOOP_FAULTS * 2
    loop.start()
    assert until(lambda: loop.fail == 0) and world.panel.controller is None
    world.panel.restart()
    assert _shows_a_pill(world, GUID_A), "the restarted overlay stopped at once"
    loop.fail = overlay.LOOP_FAULTS - 1
    assert until(lambda: loop.fail == 0)
    world.panel.q.put(("ended", ended_info(GUID_B)))
    assert until(world.panel.q.empty) and world.panel.controller is not None
    assert capsys.readouterr().out.count(OFF) == 1


@pytest.mark.parametrize("front", [True, False], ids=["shown", "waits-for-the-game"])
def test_an_overlay_that_stops_ends_the_lobby_of_its_match(world, monkeypatch, capsys, front):
    """The off overlay drops the lobby's own end message. A lobby that stayed on, shown or not yet, would hold the
    sheet's button and show the players of a match that is over."""
    panel = world.panel
    monkeypatch.setattr(panel.lobby, "game_front", lambda: front)
    monkeypatch.setattr(panel.lobby, "runner", lambda fn: None)  # No read of a database
    world.tick()  # The warm host
    panel.q.put(("lobby", _match()))
    world.tick()
    assert panel.lobby.active and (panel.lobby.shown, panel.lobby.waiting) == (front, not front)
    monkeypatch.setattr(panel.lobby, "game_front", lambda: True)  # Back in the game
    panel._debrief_fallback("repeated faults")
    panel.q.put(("lobby", {"event": "end", "guid": "G1", "why": "match end"}))
    panel._tick_off()
    panel.restart()
    panel._tick_off()
    panel.q.put((overlay.LOBBY_KEY_MSG, "chord"))
    world.tick()
    assert "lobby" not in _shown_host(world).ops(), "the old match's lobby went to the new window"
    assert not panel.lobby.active and not panel.lobby.shown
    assert panel._sheet_pad_wanted(), "the sheet's controller button acts again"


# --- the windows ---
def _shown_host(world):
    """A pill is up on the newest host."""
    world.panel.q.put(("ended", ended_info(GUID_A)))
    world.tick()
    host = world.processes[-1]
    assert until(lambda: "pill" in host.ops()), host.ops()
    return host


def test_a_window_fault_starts_the_host_again(world, capsys):
    _shown_host(world).returncode = debriefwin.EXIT_WINDOW_FAULT
    world.tick()
    assert world.panel.controller is not None and OFF not in capsys.readouterr().out
    fresh, = world.alive()
    assert until(lambda: "pill" in fresh.ops()), ("the new host shows the match again", fresh.ops())


def test_window_faults_without_an_end_and_a_host_with_no_safe_window_turn_the_overlay_off(world, capsys):
    for _ in range(4):
        _shown_host(world).returncode = debriefwin.EXIT_WINDOW_FAULT
        world.tick()
    assert world.panel.controller is None and world.alive() == []
    world.panel.restart()
    world.panel._tick_off()
    assert world.panel.controller is not None
    _shown_host(world).returncode = debriefwin.EXIT_NO_SAFE_WINDOW  # A window here would take the game's focus
    world.tick()
    assert world.panel.controller is None and world.alive() == []
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.endswith(OFF)]
    assert lines == [f"debrief: {why}{app_engine.OVERLAY_OFF_END}"
                     for why in ("host crash budget exhausted", "no safe window")]


def test_a_restart_has_the_full_respawn_count_and_the_same_chords(world, capsys):
    """After the restart the hints name the same keys, and the first window fault is a first one again."""
    panel = world.panel
    panel.hotkeys = {1: ("ctrl+shift+f8", "toggle"), 2: ("ctrl+shift+r", "report")}
    panel.hotkey_ok.update(report=True, toggle=True)
    panel._debrief_respawns = 3
    panel._debrief_fallback("host crash budget exhausted")
    panel.restart()
    panel._tick_off()
    world.tick()
    assert panel.controller.chords == {"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"}
    assert panel._debrief_respawns == 0
    _shown_host(world).returncode = debriefwin.EXIT_WINDOW_FAULT
    world.tick()
    assert panel.controller is not None and len(world.alive()) == 1


# --- the app ---
def test_the_engines_lines_set_and_clear_the_stopped_overlay(rig, tmp_path):  # noqa: F811
    r = rig()
    r.running()
    r.in_a_match()
    api = _api(r.sup, tmp_path)
    assert api.status()["overlay_stopped"] is False
    r.sup._log(f"12:00:02 debrief: repeated faults{app_engine.OVERLAY_OFF_END}", r.engines[-1])
    status = api.status()
    assert status["overlay_stopped"] is True and (status["pill"], status["off"]) == ("on", False), status
    r.sup._log(f"12:00:03 {app_engine.OVERLAY_ON_LINE}", r.engines[-1])
    assert api.status()["overlay_stopped"] is False
    r.sup._log(f"12:00:04 debrief: no safe window{app_engine.OVERLAY_OFF_END}", r.engines[-1])
    r.engines[-1].proc.exit(1)  # A new engine has a new overlay
    r.started()
    assert until(lambda: api.status()["overlay_stopped"] is False)


def test_restart_asks_the_running_engine_and_never_stops_it(rig, tmp_path):  # noqa: F811
    r = rig()
    api = _api(r.sup, tmp_path)
    assert api.restart_overlay() == {"ok": False}, "no engine runs"
    r.running()
    r.in_a_match()
    proc = r.engines[-1].proc
    before = list(proc.got)
    assert api.restart_overlay() == {"ok": False} and proc.got == before, "its overlay did not stop"
    r.sup._log(f"12:00:02 debrief: repeated faults{app_engine.OVERLAY_OFF_END}", r.engines[-1])
    assert api.restart_overlay() == {"ok": True}
    assert until(lambda: proc.got[len(before):] == [b"overlay\n"]), proc.got
    assert proc.returncode is None and len(r.engines) == 1, "the live match goes on in the same engine"


def test_the_engine_hands_the_word_to_its_overlay(world, monkeypatch):
    monkeypatch.setattr(app_engine, "on_overlay_restart", None)
    assert app_engine.stdin_line(b"overlay\n") is False, "with no overlay the word changes nothing"
    monkeypatch.setattr(app_engine, "on_overlay_restart", world.panel.restart)
    world.panel._debrief_fallback("repeated faults")
    assert app_engine.stdin_line(b"overlay\r\n") is False
    world.panel._tick_off()
    assert world.panel.controller is not None


def test_the_chip_says_the_overlay_stopped_and_offers_the_restart():
    """On stays On. The user's Off, a fault of the engine and missing live stats keep their own words."""
    on = {"state": "watching", "pill": "on", "off": False, "overlay_stopped": True}
    cases = {"running": on, "closed": {**on, "pill": "off", "reason": "rl_closed"},
             "fine": {**on, "overlay_stopped": False}, "off": {**on, "state": "off", "off": True},
             "stopped": {**on, "state": "stopped", "fault": True}}
    got = run_ts("shell/tabStatus.ts", "const cases = " + json.dumps(cases) + r""";
      const view = (s, stats) => { const c = m.tabStatus(s, 'Label', stats);
        return [c.text, c.tone, c.restart === true, m.chipName(s.off !== true, c.text)]; };
      out({...Object.fromEntries(Object.entries(cases).map(([k, s]) => [k, view(s, false)])),
           setup: view(cases.running, true)});""")
    words = "On, overlay stopped"
    assert got["running"] == got["closed"] == [words, "fault", True, f"Backpost: {words}"], got
    assert got["fine"] == ["On", "on", False, "Backpost: On"] and got["off"] == ["Off", "user-off", False, "Backpost: Off"], got
    assert got["stopped"][0] != words and got["stopped"][2] is False, got
    assert got["setup"][0] == "Setup needed" and got["setup"][2] is False, got
