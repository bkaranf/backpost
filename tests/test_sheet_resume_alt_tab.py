"""an Alt+Tab round trip keeps the owed resume while the sheet is shown again.

After Alt+Tab away from a pausing sheet over Free Play and Alt+Tab back, the sheet comes back over the paused game:
no resume op is sent on the re-show tick or while the sheet stays back. The owed resume goes out once the sheet
actually closes (keeping the one-tick ordering after a chord close).
"""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from backpost import debrief_ui, live, logutil

GUID = "0123456789ABCDEF0123456789ABCDEF"
ACTIVE = live.FreePlaySnapshot(active=True, session_id=1, speed_kmh=0.0)
PAUSED = replace(ACTIVE, paused=True)
IDLE = live.FreePlaySnapshot()
NUDGE = {"op": "rl", "paused": True, "resume": True}


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("BACKPOST_NO_LAUNCH", "1")
    monkeypatch.chdir(tmp_path)
    logutil.reset()
    yield
    logutil.reset()


def _ended():
    return dict(match_guid=GUID, own=2, opp=1, result="Win 2–1", owner_team=0, playlist=13, abandoned=False,
                ended_at=0, mode="3v3", overtime=False,
                line={"score": 300, "goals": 1, "assists": 0, "saves": 1, "shots": 2})


def _resumes(ops):
    return [op for op in ops if op["op"] == "rl" and op.get("resume")]


def _setup_alt_tab_round_trip():
    """Open a pausing sheet over Free Play, pause the game, Alt+Tab away, and return (board, ops, step)."""
    ops = []
    board = debrief_ui.DebriefController(
        clock=lambda: 0.0,
        sink=lambda op: ops.append(json.loads(debrief_ui.encode(op))),
        playlists=[13],
        chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"},
    )
    board.rl_running = lambda: True
    board.pause_allowed = lambda: True

    def step(snap=PAUSED, foreground=True, rl_front=True, phase="menu", front_desc=""):
        mark = len(ops)
        board.step(phase, snap, foreground=foreground, front_desc=front_desc, rl_front=rl_front)
        return ops[mark:]

    board.on_message(("ended", _ended()))
    step(IDLE, phase="ended")
    board.on_message(("toggle",))
    opened = step(ACTIVE)
    assert board.state == "sheet"
    assert [op for op in opened if op["op"] == "sheet" and op["open"] and op.get("pause_rl") is True]
    # Rocket League pauses Free Play in response to the sheet's Esc
    paused_ops = step(PAUSED)
    assert _resumes(paused_ops) == []
    # Alt+Tab away to another app: sheet hides (state stays "sheet") and owes a resume
    away_ops = step(PAUSED, foreground=False, rl_front=False, front_desc="discord.exe Chrome_WidgetWin_1")
    assert [op for op in away_ops if op["op"] == "hide"] == [{"op": "hide", "rl_paused": True}]
    assert _resumes(away_ops) == []
    assert board.state == "sheet"
    # Another tick away sends nothing
    assert step(PAUSED, foreground=False, rl_front=False, front_desc="discord.exe Chrome_WidgetWin_1") == []
    return board, ops, step


def test_alt_tab_round_trip_keeps_owed_resume_until_host_closed():
    """Alt+Tab back re-shows the sheet over the paused game with no resume op; closing via host_closed sends it once."""
    board, _ops, step = _setup_alt_tab_round_trip()
    # Alt+Tab back to Rocket League: sheet comes back, game must stay paused (no resume op)
    reshow_ops = step(PAUSED, foreground=True, rl_front=True)
    assert _resumes(reshow_ops) == [], ("resume sent on the re-show tick", reshow_ops)
    assert board.state == "sheet"
    assert [op for op in reshow_ops if op["op"] == "sheet" and op["open"]]
    assert not [op for op in reshow_ops if op["op"] == "sheet" and op.get("pause_rl")], reshow_ops
    # While the sheet stays open over the paused game, still no resume op
    held_ops = step(PAUSED, foreground=True, rl_front=True)
    assert _resumes(held_ops) == [], ("resume sent while re-shown sheet stays open", held_ops)
    # Owner closes the sheet (Esc / Close / click outside -> host_closed)
    board.host_closed()
    assert board.state != "sheet"
    close_ops = step(PAUSED, foreground=True, rl_front=True)
    assert _resumes(close_ops) == [NUDGE], ("owed resume must go out once the sheet closes", close_ops)
    # Next tick sends no second resume op
    assert _resumes(step(PAUSED, foreground=True, rl_front=True)) == []


def test_alt_tab_reshown_sheet_closed_by_toggle_chord_keeps_the_one_tick_order():
    """Closing a re-shown sheet with the toggle chord sends hide first, then the owed resume one tick later."""
    board, _ops, step = _setup_alt_tab_round_trip()
    reshow_ops = step(PAUSED, foreground=True, rl_front=True)
    assert _resumes(reshow_ops) == []
    assert [op for op in reshow_ops if op["op"] == "sheet" and op["open"]]
    board.on_message(("toggle",))
    close_ops = step(PAUSED, foreground=True, rl_front=True)
    assert [op for op in close_ops if op["op"] == "hide"] == [{"op": "hide", "rl_paused": True}], close_ops
    assert _resumes(close_ops) == [], ("resume nudge must follow the close op one tick later", close_ops)
    # Held if RL main window is not in front yet, then sent once when RL main window is in front
    assert _resumes(step(PAUSED, foreground=True, rl_front=False)) == []
    assert _resumes(step(PAUSED, foreground=True, rl_front=True)) == [NUDGE]
    assert _resumes(step(PAUSED, foreground=True, rl_front=True)) == []


def test_alt_tab_reshown_sheet_closed_by_report_chord_keeps_the_one_tick_order():
    """Closing a re-shown sheet with the report chord sends the close op first, then the owed resume one tick later."""
    board, _ops, step = _setup_alt_tab_round_trip()
    reshow_ops = step(PAUSED, foreground=True, rl_front=True)
    assert _resumes(reshow_ops) == []
    assert [op for op in reshow_ops if op["op"] == "sheet" and op["open"]]
    board.on_message(("report",))
    close_ops = step(PAUSED, foreground=True, rl_front=True)
    assert [op for op in close_ops if op["op"] == "hide"] == [{"op": "hide", "rl_paused": True}], close_ops
    assert _resumes(close_ops) == [], ("resume nudge must follow the report-chord close one tick later", close_ops)
    assert _resumes(step(PAUSED, foreground=True, rl_front=True)) == [NUDGE]
    assert _resumes(step(PAUSED, foreground=True, rl_front=True)) == []
