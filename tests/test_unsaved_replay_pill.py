"""Tests for the post-match unsaved-replay pill reminder (EAC-safe, zero synthetic input)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from backpost import debrief_ui, overlay
from rulings import JUDGEMENT_WORDS

GUID = "0123456789ABCDEF0123456789ABCDEF"
LINE = {"score": 226, "goals": 0, "assists": 0, "saves": 1, "shots": 3}


def test_has_replay_for_match_checks_dir_guid_and_mtime(tmp_path):
    """Missing/empty dir returns False; matching guid (case/hyphen-insensitive) or recent mtime returns True;
    stale replay returns False."""
    assert debrief_ui.has_replay_for_match(None, GUID, ended_at=1000.0) is False
    assert debrief_ui.has_replay_for_match(tmp_path / "missing", GUID, ended_at=1000.0) is False

    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    assert debrief_ui.has_replay_for_match(demos, GUID, ended_at=1000.0) is False

    # Stale replay with non-matching guid returns False
    stale = demos / "OTHERGUID.replay"
    stale.write_bytes(b"stale")
    os.utime(stale, (900.0, 900.0))
    assert debrief_ui.has_replay_for_match(demos, GUID, ended_at=1000.0) is False

    # Recent replay by mtime (>= ended_at - 5.0) returns True
    os.utime(stale, (996.0, 996.0))
    assert debrief_ui.has_replay_for_match(demos, GUID, ended_at=1000.0) is True

    # Reset stale back to old, then test guid match (case/hyphen-insensitive)
    os.utime(stale, (800.0, 800.0))
    dashed = f"{GUID[:8]}-{GUID[8:12]}-{GUID[12:16]}-{GUID[16:20]}-{GUID[20:]}".lower()
    matched = demos / f"{dashed}.replay"
    matched.write_bytes(b"match")
    os.utime(matched, (500.0, 500.0))
    assert debrief_ui.has_replay_for_match(demos, GUID, ended_at=1000.0) is True
    assert debrief_ui.has_replay_for_match(demos, dashed.upper(), ended_at=None) is True


def _ended_payload(tmp_path, monkeypatch, **extra):
    monkeypatch.chdir(tmp_path)
    ops = []
    board = debrief_ui.DebriefController(clock=lambda: 100.0, sink=ops.append, playlists=[13])
    board.rl_running = lambda: True
    info = {"match_guid": GUID, "playlist": 13, "own": 3, "opp": 2, "overtime": False, "line": dict(LINE),
            "owner_team": 0, "mode": "3v3", "ended_at": 1790000000.0, "goals": [], **extra}
    board.on_message(("ended", info))
    return json.loads(Path(board.path).read_text(encoding="utf-8"))


def test_write_live_sets_unsaved_replay_only_when_explicitly_false(tmp_path, monkeypatch):
    """replay_saved=False sets unsaved_replay and replay_hint; True or omitted leaves both absent."""
    unsaved = _ended_payload(tmp_path, monkeypatch, replay_saved=False)
    assert unsaved["unsaved_replay"] is True
    assert unsaved["replay_hint"] == debrief_ui.UNSAVED_REPLAY_HINT

    saved = _ended_payload(tmp_path, monkeypatch, replay_saved=True)
    assert "unsaved_replay" not in saved
    assert "replay_hint" not in saved

    omitted = _ended_payload(tmp_path, monkeypatch)
    assert "unsaved_replay" not in omitted
    assert "replay_hint" not in omitted


def _make_panel(demos):
    panel = overlay.Overlay(playlists=[13], demos_dir=demos)
    panel.controller.rl_running = lambda: True
    panel._supervise_debrief = lambda phase: None
    panel._check_rl_closed = lambda: None
    panel._journal_step = lambda phase: None
    panel._open_step = lambda phase: None
    panel.phase_fn = lambda: "ended"
    return panel


def _ended_event(guid=GUID):
    return ("ended", {"match_guid": guid, "playlist": 13, "own": 2, "opp": 1, "overtime": False,
                      "line": dict(LINE), "owner_team": 0, "mode": "3v3", "ended_at": 1000.0, "goals": []})


def test_overlay_marks_replay_saved_from_configured_demos_dir(tmp_path, monkeypatch):
    """With Replay download off, Overlay checks demos_dir on ended and sets unsaved_replay when absent."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    panel = _make_panel(demos)
    panel.q.put(_ended_event())
    panel._tick_debrief()
    assert panel.controller.payload["unsaved_replay"] is True
    assert panel.controller.payload["replay_hint"] == debrief_ui.UNSAVED_REPLAY_HINT

    # With a matching replay file present, replay_saved is True (no unsaved_replay key)
    (demos / f"{GUID}.replay").write_bytes(b"replay")
    panel.q.put(_ended_event())
    panel._tick_debrief()
    assert "unsaved_replay" not in panel.controller.payload


def test_overlay_unsaved_replay_reminder_only_when_download_off_or_expired(tmp_path, monkeypatch):
    """When Replay download is on, no unsaved-replay reminder shows; when expired, the reminder shows."""
    import time
    from backpost import epic

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    now = time.time()

    # On: working Epic sign-in -> no reminder even when demos_dir has no .replay file
    epic._save({"account_id": "acc-test", "display_name": "Player One", "access_token": "tok-test",
                "expires_at": now + 3600, "refresh_token": "ref-test", "refresh_expires_at": now + 8 * 3600})
    panel_on = _make_panel(demos)
    panel_on.q.put(_ended_event())
    panel_on._tick_debrief()
    assert "unsaved_replay" not in panel_on.controller.payload
    assert "replay_hint" not in panel_on.controller.payload

    # Expired: stored sign-in rejected by Epic -> reminder shows when no .replay file is saved
    epic._save({"account_id": "acc-test", "display_name": "Player One", "access_token": "tok-test",
                "expires_at": now - 3600, "refresh_token": "ref-test", "refresh_expires_at": now - 60,
                "needs_sign_in": True})
    panel_exp = _make_panel(demos)
    panel_exp.q.put(_ended_event())
    panel_exp._tick_debrief()
    assert panel_exp.controller.payload["unsaved_replay"] is True
    assert panel_exp.controller.payload["replay_hint"] == debrief_ui.UNSAVED_REPLAY_HINT

    # Expired with a saved replay file -> no reminder
    (demos / f"{GUID}.replay").write_bytes(b"replay")
    panel_exp.q.put(_ended_event())
    panel_exp._tick_debrief()
    assert "unsaved_replay" not in panel_exp.controller.payload
    assert "replay_hint" not in panel_exp.controller.payload


def test_unsaved_replay_hint_has_no_judgement_or_advice_words():
    """UNSAVED_REPLAY_HINT obeys the stats-only / no-judgement-words ruling."""
    text = debrief_ui.UNSAVED_REPLAY_HINT.lower()
    for word in JUDGEMENT_WORDS:
        assert not re.search(rf"\b{re.escape(word)}\b", text), (word, debrief_ui.UNSAVED_REPLAY_HINT)
