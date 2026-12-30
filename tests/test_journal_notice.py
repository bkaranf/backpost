"""The journal notice over the game (journal.Tracker.notice_step): the start prompt shows in "menu" only, for 10
s on screen, then it is spent and leaves; the last reminder (after the first ranked game) shows in "ended" and "menu",
is spent after 5 s on screen and stays until a match starts; nothing shows in a match phase, in "unknown", while the
lobby card holds the window, with no host, or with the Journal off. The ops are the lobby window's
({"op": "lobby", ...}). A database fixture in tmp_path with one open play session (s:1)."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backpost import db, journal
from rulings import COMPARISON_WORDS, judgement_words_in

DAY = datetime(2026, 11, 27, 18, 0).astimezone()
RANKED_END = SimpleNamespace(match_guid="A", playlist_id=11)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "backpost.db"
    con = db.connect(p, backup_dir=tmp_path / "bk")
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                ((DAY - timedelta(hours=1)).isoformat(timespec="seconds"),))
    con.commit()
    con.close()
    return p


def _tracker(path, **kw):
    return journal.Tracker(path, clock=lambda: DAY, log=lambda line: None, **kw)


def _marks(path):
    con = journal.open_write(path)
    try:
        return {m for (m,) in con.execute("SELECT mark FROM journal_marks WHERE day = 's:1'")}
    finally:
        con.close()


def test_the_start_prompt_shows_in_the_menu_for_10_s_then_leaves(path):
    t, ops = _tracker(path), []
    t.rl_check(True, "menu")
    assert t.due == "start"
    assert t.notice_step("unknown", ops.append, now=0.0) is None and ops == []
    assert t.notice_step("menu", ops.append, now=1.0) == "start"
    assert ops[-1]["op"] == "lobby" and ops[-1]["open"] is True
    view = ops[-1]["data"]["journal"]
    assert view == {"kind": "start", "title": journal.NOTICE_TITLE, "line": journal.NOTICE_START_LINE,
                    "hint": journal.NOTICE_HINT, "seconds": 10.0}
    assert t.notice_step("menu", ops.append, now=6.0) == "start" and len(ops) == 1
    assert "start" not in _marks(path)
    t.notice_step("menu", ops.append, now=11.0)  # 10 s on screen: spent
    assert "start" in _marks(path) and t.due is None
    assert t.notice_step("menu", ops.append, now=11.1) is None and ops[-1] == {"op": "lobby", "open": False}


def test_a_match_start_hides_the_start_prompt_and_spends_it(path):
    t, ops = _tracker(path), []
    t.rl_check(True, "menu")
    t.notice_step("menu", ops.append, now=0.0)
    t.step("countdown")
    assert t.notice_step("countdown", ops.append, now=2.0) is None
    assert ops[-1] == {"op": "lobby", "open": False} and "start" in _marks(path)


def test_the_popup_is_spent_after_5_s_and_stays_until_a_match_starts(path):
    t, ops = _tracker(path), []
    t.rl_check(True, "live")  # Backpost started mid-match: no start prompt
    assert t.due is None
    t.match_ended(RANKED_END)
    t.step("ended")
    assert t.due == "popup"
    assert t.notice_step("ended", ops.append, now=0.0) == "popup"
    assert ops[-1]["data"]["journal"] == {"kind": "popup", "title": "Journal: last reminder",
                                          "line": "Fill it in now, or this session has no journal entry.",
                                          "hint": "Open Backpost, Journal", "seconds": None}
    t.notice_step("menu", ops.append, now=6.0)
    assert "popup" in _marks(path) and t.due == "popup", "spent, still on screen"
    assert len(ops) == 1
    t.step("countdown")
    assert t.notice_step("countdown", ops.append, now=7.0) is None and ops[-1] == {"op": "lobby", "open": False}
    t.match_ended(RANKED_END)
    t.step("ended")
    assert t.due is None, "no third ask"


def test_reminders_off_shows_no_notice(path):
    t = _tracker(path, reminders=False)
    ops = []
    t.rl_check(True, "menu")
    t.match_ended(RANKED_END)
    t.step("ended")
    assert t.due is None
    assert t.notice_step("menu", ops.append, now=0.0) is None and ops == []


def test_the_journal_off_shows_no_notice_and_marks_nothing_then_on_again_works(path):
    enabled = {"on": False}
    t, ops = _tracker(path, enabled=lambda: enabled["on"]), []
    t.mark_day(True)
    t.rl_check(True, "menu")
    t.match_ended(RANKED_END)
    t.step("ended")
    assert t.due is None and t.notice_step("menu", ops.append, now=0.0) is None and ops == []
    assert _marks(path) == set(), "the Journal off marks nothing"
    enabled["on"] = True  # turned on in Settings: no engine restart
    t.mark_day(True)
    t.rl_check(True, "menu")
    assert t.due == "start" and t.notice_step("menu", ops.append, now=1.0) == "start"
    assert _marks(path) == {"rl"}


def test_the_start_notice_words():
    view = journal.Tracker("unused.db").notice_view("start")
    assert (view["title"], view["line"], view["hint"]) == (
        "Journal: session entry not complete", "Mood, substances, sleep", "Open Backpost, Journal")


def test_the_lobby_card_and_a_missing_host_show_nothing(path):
    t, ops = _tracker(path), []
    t.rl_check(True, "menu")
    assert t.notice_step("menu", None, now=0.0) is None
    assert t.notice_step("menu", ops.append, lobby_active=True, now=1.0) is None and ops == []
    assert t.notice_step("menu", ops.append, now=2.0) == "start"
    # the lobby card opens: the notice gives the window up and never closes the lobby's card
    assert t.notice_step("menu", ops.append, lobby_active=True, now=3.0) is None and len(ops) == 1
    refused = []
    t2 = _tracker(path)
    t2.due = "start"
    assert t2.notice_step("menu", lambda op: refused.append(op) or False, now=0.0) is None and len(refused) == 1


def test_another_app_in_front_hides_the_notice_and_pauses_its_count(path):
    t, ops = _tracker(path), []
    t.rl_check(True, "menu")
    assert t.notice_step("menu", ops.append, now=0.0, front=False) is None and ops == []
    assert t.notice_step("menu", ops.append, now=1.0) == "start"
    t.notice_step("menu", ops.append, now=7.0)  # 6 s on screen
    assert t.notice_step("menu", ops.append, now=8.0, front=False) is None  # 7 s, then hidden
    assert ops[-1] == {"op": "lobby", "open": False}
    t.notice_step("menu", ops.append, now=60.0, front=False)
    assert "start" not in _marks(path) and t.due == "start", "time away is not time on screen"
    assert t.notice_step("menu", ops.append, now=61.0) == "start"
    t.notice_step("menu", ops.append, now=63.5)
    assert "start" not in _marks(path)
    t.notice_step("menu", ops.append, now=64.1)  # 7 + 3.1 s on screen
    assert "start" in _marks(path) and ops[-1] == {"op": "lobby", "open": False}


def test_a_raising_host_never_stops_the_tick(path):
    t = _tracker(path)
    t.rl_check(True, "menu")

    def broken(op):
        raise OSError("pipe closed")
    assert t.notice_step("menu", broken, now=0.0) is None
    assert t.due == "start"


def test_the_notice_words_judge_nothing():
    words = " ".join([journal.NOTICE_TITLE, journal.NOTICE_START_LINE, journal.NOTICE_POPUP_TITLE,
                      journal.NOTICE_POPUP_LINE, journal.NOTICE_HINT]).lower()
    hits = judgement_words_in(words, (*COMPARISON_WORDS, "healthy"))
    assert not hits, hits


def test_overlay_notice_waits_while_another_app_is_in_front_during_away_debounce(path, monkeypatch):
    """While another app is in front during the 1.5 s away debounce window, the Journal notice does not
    open over that app; it waits and opens as soon as Rocket League returns to the front."""
    from backpost import opener, overlay

    t = _tracker(path)
    t.rl_check(True, "live")
    t.match_ended(RANKED_END)
    ov = overlay.Overlay()
    ov._phase = lambda: "ended"
    ov.journal = t
    ov.controller = SimpleNamespace(
        _visible=True, _sheet_visible=False, state="pill", _resume_owed=False, _resume_sent=False,
        step=lambda *a, **kw: None, on_message=lambda *a, **kw: None,
    )
    ov._supervise_debrief = lambda phase: None
    ov._check_rl_closed = lambda: None
    ov._open_step = lambda phase: None
    ov._debrief_writer_q = object()
    ops = []
    ov._send_debrief = lambda op: ops.append(op) or True
    ov._journal_front = True

    rl_in_front = {"on": False}
    now = [100.0]
    monkeypatch.setattr(overlay, "rl_foreground", lambda: rl_in_front["on"])
    monkeypatch.setattr(overlay, "_now", lambda: now[0])
    monkeypatch.setattr(opener, "foreground_desc", lambda: "" if rl_in_front["on"] else "code.exe Chrome_WidgetWin_1")

    # Within the 1.5 s away debounce window: debounced front stays True, but Rocket League is not in front.
    ov._tick_debrief()
    assert ov._journal_front is True, "away debounce holds front True for 1.5 s"
    assert ops == [] and t._shown is None and t.due == "popup", (ops, t._shown, t.due)

    # Still within 1.5 s: still waiting, not disappeared.
    now[0] = 101.0
    ov._tick_debrief()
    assert ops == [] and t._shown is None and t.due == "popup", (ops, t._shown, t.due)

    # Player returns to Rocket League: the waiting notice opens at once.
    rl_in_front["on"] = True
    now[0] = 101.2
    ov._tick_debrief()
    assert t._shown == "popup" and len(ops) == 1 and ops[0]["open"] is True, (ops, t._shown)
    assert ops[0]["data"]["journal"]["kind"] == "popup"
