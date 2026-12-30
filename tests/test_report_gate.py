"""The gate of the open-in-app request (backpost/overlay.py open_allowed, open_target, Overlay._open_step): Backpost
comes to the front only at the menus or after a match, never over play. Its controller button acts only while Rocket
League or Backpost is in front."""
from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

import pytest

from backpost import app_signal, overlay

IN_MATCH = ("live", "countdown", "replay")
OPENED = "4012"


# --- the rule ---
@pytest.mark.parametrize("phase, over_rl, over_another_app", [
    *((phase, False, False) for phase in IN_MATCH),
    ("ended", True, True), ("menu", True, True),
    ("unknown", False, True)])  # The link is closed: a match can be on under a Rocket League in front
def test_a_report_opens_only_at_a_known_menu_or_end(phase, over_rl, over_another_app):
    assert overlay.open_allowed(phase, rl_foreground=True) is over_rl
    assert overlay.open_allowed(phase, rl_foreground=False) is over_another_app


def test_the_hidden_phases_are_every_phase_of_play():
    assert set(overlay.REPORT_HIDDEN_PHASES) == set(IN_MATCH)
    assert not set(overlay.REPORT_HIDDEN_PHASES) & set(overlay.REPORT_CONFIRMED_PHASES)


@pytest.mark.parametrize("text, target", [
    ("live-0A1B2C", "live-0A1B2C"), ("4012", 4012), ("match/4012", 4012), ("#match/4012", 4012), (4012, 4012),
    (" 4012 ", 4012), ("", None), ("live-", None), ("live-../x", None), (r"C:\reports\4012.html", None),
    ("reports/4012", None), ("4012;x", None), ("-1", None)])
def test_a_request_names_a_match_and_never_a_file(text, target):
    assert overlay.open_target(text) == target


# --- one request ---
@pytest.fixture
def desk(monkeypatch, tmp_path):
    """An overlay with its request parts only. `phase` is the phase of the next reads, `rl_front` the front window;
    `sent` is what reached the app."""
    ov = overlay.Overlay.__new__(overlay.Overlay)
    desk = SimpleNamespace(ov=ov, phase="menu", rl_front=True, sent=[], answers=True)
    ov.q, ov.pending_report, ov.controller, ov.debrief_proc = queue.Queue(), None, None, None
    ov.reports_dir, ov._reported, ov.open_in_flight = tmp_path / "reports", set(), threading.Event()
    ov.phase_fn = lambda: desk.phase
    ov.open_runner = lambda send: send()
    monkeypatch.setattr(ov, "_shown_report", lambda: OPENED)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: desk.rl_front)
    monkeypatch.setattr(app_signal, "signal_open", lambda path: desk.sent.append(path) or desk.answers)

    def step(phase):
        desk.phase = phase
        ov._open_step(phase)
    desk.step = step
    return desk


@pytest.mark.parametrize("phase", IN_MATCH)
def test_a_shortcut_pressed_in_a_match_waits_for_its_end(desk, phase):
    desk.ov._request_report("chord")
    for _ in range(3):
        desk.step(phase)
    assert desk.sent == [] and desk.ov.pending_report == overlay.SHOWN_MATCH
    desk.step("ended")
    assert desk.sent == [int(OPENED)] and desk.ov.pending_report is None
    desk.step("menu")
    assert desk.sent == [int(OPENED)], "one press, one attempt"


@pytest.mark.parametrize("phase", IN_MATCH)
def test_a_controller_press_still_waiting_at_the_kickoff_is_dropped(desk, phase):
    desk.ov._request_report("pad")
    desk.step(phase)
    desk.step("ended")
    assert desk.sent == [] and desk.ov.pending_report is None


def test_a_controller_press_never_takes_the_place_of_a_waiting_shortcut(desk):
    desk.ov._request_report("chord")
    desk.ov._request_report("pad")
    desk.step("live")
    desk.step("menu")
    assert desk.sent == [int(OPENED)]


@pytest.mark.parametrize("source, waits", [("chord", True), ("pad", False)])
def test_a_kickoff_during_the_database_read_stops_the_request(desk, monkeypatch, source, waits):
    """The read of the shown match can wait seconds on a lock: the phase is read again after it."""
    def slow_read():
        desk.phase = "countdown"
        return OPENED
    monkeypatch.setattr(desk.ov, "_shown_report", slow_read)
    desk.ov._request_report(source)
    desk.step("menu")
    assert desk.sent == [] and (desk.ov.pending_report is not None) is waits
    monkeypatch.setattr(desk.ov, "_shown_report", lambda: OPENED)
    desk.step("ended")
    assert desk.sent == ([int(OPENED)] if waits else [])


def test_an_unknown_phase_waits_while_rocket_league_is_in_front(desk):
    desk.ov._request_report("chord")
    desk.step("unknown")
    assert desk.sent == [] and desk.ov.pending_report is not None
    desk.rl_front = False
    desk.step("unknown")
    assert desk.sent == [int(OPENED)]


def test_a_request_that_no_app_answers_is_dropped_with_one_line(desk, capsys):
    desk.answers = False
    desk.ov._request_report("chord")
    desk.step("menu")
    assert desk.sent == [int(OPENED)] and desk.ov.pending_report is None
    desk.step("menu")
    assert len(desk.sent) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0] != overlay.REPORT_SENT_LINE, lines


# --- the controller button ---
@pytest.mark.parametrize("front, read", [("rocket league", True), ("backpost", True), ("open sheet", True),
                                         ("another app", False)])
@pytest.mark.parametrize("phase", ["menu", "ended", "unknown"])
def test_the_open_in_app_button_needs_the_game_or_backpost_in_front(desk, monkeypatch, front, read, phase):
    """The controller also drives other games and apps: a press there is not for Backpost."""
    desk.phase, desk.rl_front, desk.ov._rl_seen = phase, front == "rocket league", True
    desk.ov.controller = SimpleNamespace(_visible=front == "open sheet")
    monkeypatch.setattr(overlay, "app_in_front", lambda: front == "backpost")
    monkeypatch.setattr(desk.ov, "_host_foreground", lambda: front == "open sheet")
    assert desk.ov._report_pad_wanted() is read
