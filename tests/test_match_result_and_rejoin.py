"""The result of a match: the known winner decides the word on every surface, and a match that the owner rejoins has
the phase, the scores and the stored result of the match that went on."""
from __future__ import annotations

import json
import queue
import sqlite3
from types import SimpleNamespace

import pytest

from backpost import debrief_ui, live, overlay

GUID = "A" * 32
AWAY_S = 40.0  # The owner is out of the match this long: far past the events that trail a teardown
EPOCH = 1_790_000_000.0


@pytest.fixture
def world(tmp_path, support, monkeypatch):
    """A client on an empty database with the overlay's queue; the live report goes under tmp_path."""
    monkeypatch.chdir(tmp_path)
    messages = queue.Queue()
    stamps = [EPOCH]

    def received_at():  # The stored stamps follow the scripted times, one apart from the next
        stamps.append(max(stamps[-1] + 1e-4, EPOCH + clock[0]))
        return stamps[-1]
    clock = [0.0]
    monkeypatch.setattr(live.time, "time", lambda: EPOCH + clock[0])

    def start():
        """A new engine on the same database; the one before it ended with no shutdown."""
        client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db", overlay=SimpleNamespace(q=messages))
        client.rl_running = lambda: True
        client._received_at = received_at
        client.repair_ledger()
        client.recover_orphan()
        client._set_connected(True)
        made.client = client

    def play(events):
        for now_s, ev in events:
            clock[0] = now_s
            made.client._handle(ev, now_s)

    def rows():
        con = sqlite3.connect(tmp_path / "r.db")
        try:
            return con.execute("SELECT match_guid, own_score, opp_score, won, outcome, end_reason "
                               "FROM matches").fetchall()
        finally:
            con.close()

    def ended():
        return [msg[1] for msg in list(messages.queue) if msg[0] == "ended"]

    made = SimpleNamespace(start=start, play=play, rows=rows, ended=ended, path=tmp_path,
                           stream=support.scripted_stream(GUID), owner=support.SCRIPTED_OWNER["PrimaryId"])
    start()
    return made


def _event(name, **data):
    return {"Event": name, "Data": {"MatchGuid": GUID, **data}}


def _until_end(stream):
    return [(t, ev) for t, ev in stream if ev["Event"] != "MatchEnded"]


def _update(stream, clock, score, **game):
    """The stream's last UpdateState with another clock and score."""
    ev = json.loads(json.dumps([e for _, e in stream if e["Event"] == "UpdateState"][-1]))
    ev["Data"]["Game"].update(TimeSeconds=clock, Teams=[{"TeamNum": t, "Score": s} for t, s in enumerate(score)], **game)
    return ev


# --- the known winner ---
@pytest.mark.parametrize("winner, word, won", [(0, "Win", 1), (1, "Loss", 0)])
@pytest.mark.parametrize("score", [(0, 1), (1, 1), (2, 1)], ids=["behind", "level", "ahead"])
def test_a_forfeit_reads_as_the_winner_that_the_game_names(world, winner, word, won, score):
    """The other team can forfeit while the owner is behind or level. The pill, the sheet's report and the match list
    all follow the winner that the game names, not the score."""
    world.play(_until_end(world.stream))
    world.play([(24.0, _update(world.stream, 277, score)), (24.5, _event("MatchEnded", WinnerTeamNum=winner))])
    info, = world.ended()
    text = f"{word} {score[0]}-{score[1]}"
    assert (info["result"], info["won"]) == (text, won), info
    assert world.rows() == [(GUID, *score, won, word.lower(), None)]
    board = debrief_ui.DebriefController(clock=lambda: 0.0, sink=lambda op: None, playlists=[11])
    board.on_message(("ended", info))
    stored = json.loads(next((world.path / "reports" / "debrief").glob("live-*.json")).read_text(encoding="utf-8"))
    assert stored["result"]["word"] == word and stored["pill_lead"] == text, stored


@pytest.mark.parametrize("named", [{}, {"bHasWinner": True, "Winner": "Orange"}], ids=["no-winner", "a-winner-before"])
@pytest.mark.parametrize("score", [(0, 1), (1, 1), (2, 1)], ids=["behind", "level", "ahead"])
def test_a_match_that_the_game_cancelled_is_no_win_and_no_loss(world, score, named):
    """The game ends a cancelled match with no contest, whatever the score and any winner named before it."""
    end = _update(world.stream, 277, score, **named)
    for team, name in zip(end["Data"]["Game"]["Teams"], ("Blue", "Orange")):
        team["Name"] = name
    world.play(_until_end(world.stream))
    world.play([(24.0, end), (24.5, _event("MatchEnded", WinnerTeamNum=live.NO_CONTEST))])
    info, = world.ended()
    assert (info["result"], info["won"], info["abandoned"]) == ("Match abandoned", None, True), info
    assert world.rows() == [(GUID, *score, None, "abandoned", None)]
    board = debrief_ui.DebriefController(clock=lambda: 0.0, sink=lambda op: None, playlists=[11])
    board.on_message(("ended", info))
    assert board.state == "ready", "the owner was in the match to its end: the pill says what happened to it"
    stored = json.loads(next((world.path / "reports" / "debrief").glob("live-*.json")).read_text(encoding="utf-8"))
    assert stored["result"]["abandoned"] is True and stored["result"]["word"] is None, stored["result"]
    assert (stored["pill_lead"], stored["live_headline"]["line"]) == ("Match abandoned", "Match abandoned")
    assert overlay.Overlay._shown_report(SimpleNamespace(controller=board)) is None, "the app lists no such match"


def test_a_cancelled_match_never_opens_again(world):
    world.play(_until_end(world.stream))
    world.play([(24.5, _event("MatchEnded", WinnerTeamNum=live.NO_CONTEST)), (25.0, _event("MatchDestroyed")),
                (80.0, _update(world.stream, 277, (5, 1))), (81.0, _event("RoundStarted"))])
    assert world.client.state.ended_seen and len(world.ended()) == 1
    assert world.rows() == [(GUID, 0, 1, None, "abandoned", None)]


def test_a_new_engine_stores_a_cancelled_match_as_no_result(world):
    """The engine stopped after the end event and before the row was written."""
    world.play(_until_end(world.stream))
    world.play([(24.5, _event("MatchEnded", WinnerTeamNum=live.NO_CONTEST))])
    con = world.client._db()
    con.execute("DELETE FROM matches")
    con.commit()
    assert world.client.repair_ledger() == 1
    assert world.rows() == [(GUID, 0, 1, None, "abandoned", None)]


@pytest.mark.parametrize("data, cancelled", [
    ({"WinnerTeamNum": -1}, True), ({"WinnerTeamNum": 0}, False), ({"WinnerTeamNum": 1}, False),
    ({"WinnerTeamNum": -2}, False), ({"WinnerTeamNum": "-1"}, False), ({"WinnerTeamNum": -1.0}, False),
    ({"WinnerTeamNum": True}, False), ({"WinnerTeamNum": None}, False), ({}, False), (None, False)], ids=repr)
def test_only_the_named_no_contest_cancels_a_match(data, cancelled):
    assert live.is_no_contest(data) is cancelled


def test_a_match_with_no_named_winner_reads_as_its_score():
    state = SimpleNamespace(owner_team=1, scores={0: 1, 1: 3}, winner_team=None, abandoned=False)
    assert [str(line) for line in overlay.match_card(state)] == ["Win 3-1"]
    state.winner_team = 0
    assert [str(line) for line in overlay.match_card(state)] == ["Loss 3-1"]


# --- a rejoin ---
def _leave(world, *, destroyed=True):
    """The owner quits to the menus at 0-1."""
    world.play(_until_end(world.stream))
    world.play([(24.0, _event("PlayerLeft", PrimaryId=world.owner))])
    if destroyed:
        world.play([(26.0, _event("MatchDestroyed"))])


@pytest.mark.parametrize("destroyed", [True, False], ids=["to-the-menus", "leave-only"])
def test_a_rejoin_brings_the_phase_the_scores_and_the_result_of_the_match_that_went_on(world, destroyed):
    _leave(world, destroyed=destroyed)
    if destroyed:
        assert world.client.overlay_phase() == "menu"
        assert world.rows() == [(GUID, 0, 1, None, "abandoned", None)]
    back = 26.0 + AWAY_S
    world.play([(back, _event("MatchInitialized"))])
    assert world.client.overlay_phase() == "countdown"
    assert world.client.overlay_phase() in overlay.REPORT_HIDDEN_PHASES
    # The game is in play: no RoundStarted comes, the clock moves
    world.play([(back + 1.0, _update(world.stream, 200, (2, 1))), (back + 2.0, _update(world.stream, 199, (2, 1)))])
    assert world.client.overlay_phase() == "live"
    assert world.client.state.scores == {0: 2, 1: 1}
    world.play([(back + 3.0, _event("MatchEnded", WinnerTeamNum=0)), (back + 9.0, _event("MatchDestroyed"))])
    assert world.client.overlay_phase() == "menu"
    assert world.rows() == [(GUID, 2, 1, 1, "win", None)], "one row, with the result of the end"
    assert world.ended()[-1]["result"] == "Win 2-1"


def test_a_rejoin_shows_from_the_first_state_that_holds_the_owner(world):
    """The socket can miss the first events of the rejoin: a state with the owner in it is enough."""
    _leave(world)
    alone = _update(world.stream, 200, (0, 1))
    alone["Data"]["Players"] = [p for p in alone["Data"]["Players"] if p["PrimaryId"] != world.owner]
    world.play([(60.0, alone)])
    assert world.client.overlay_phase() == "menu", "the match without the owner is not the owner's match"
    world.play([(61.0, _update(world.stream, 199, (1, 1)))])
    assert world.client.overlay_phase() == "live" and world.client.state.scores == {0: 1, 1: 1}


def test_the_play_time_of_a_rejoined_match_is_unknown(world):
    """The game does not send the play that the owner missed, so the match has no full play time, as a late join."""
    _leave(world)
    world.play([(60.0, _event("MatchInitialized")), (61.0, _update(world.stream, 100, (0, 1))),
                (62.0, _update(world.stream, 99, (0, 1))), (63.0, _event("MatchEnded", WinnerTeamNum=1))])
    assert world.ended()[-1]["full_seconds"] is None and world.client.state.clock == 99


@pytest.mark.parametrize("clock", [None, 300], ids=["no-reading", "full-clock"])
def test_a_rejoined_match_that_ends_at_once_has_no_play_time_either(world, clock):
    """The readings from before the leave started at the kickoff; they do not count for the match that went on."""
    _leave(world)
    world.play([(60.0, _event("MatchInitialized"))])
    if clock is not None:
        world.play([(61.0, _event("ClockUpdatedSeconds", TimeSeconds=clock, bOvertime=False))])
    world.play([(62.0, _event("MatchEnded", WinnerTeamNum=1))])
    assert world.ended()[-1]["full_seconds"] is None


@pytest.mark.parametrize("late", ["UpdateState", "CountdownBegin", "RoundStarted"])
def test_the_events_that_trail_a_teardown_are_no_rejoin(world, late):
    _leave(world)
    ev = _update(world.stream, 276, (0, 1)) if late == "UpdateState" else _event(late)
    world.play([(26.0 + live.TEARDOWN_LEAVE_S / 2, ev)])
    assert world.client.overlay_phase() == "menu"
    assert world.client.state.ended_seen and world.rows() == [(GUID, 0, 1, None, "abandoned", None)]


@pytest.mark.parametrize("late", ["UpdateState", "CountdownBegin", "RoundStarted"])
def test_the_events_between_a_leave_and_its_teardown_are_no_rejoin(world, late):
    """The teardown can come some seconds after the leave: the match still sends its events, with the owner in them."""
    _leave(world, destroyed=False)
    ev = _update(world.stream, 276, (0, 1)) if late == "UpdateState" else _event(late)
    world.play([(24.0 + live.TEARDOWN_LEAVE_S * 2, ev), (24.0 + live.TEARDOWN_LEAVE_S * 3, _event("MatchDestroyed"))])
    assert world.rows() == [(GUID, 0, 1, None, "abandoned", None)]
    assert world.ended()[-1]["abandoned"] is True


def test_a_finished_match_never_opens_again(world):
    """After the end event the game still sends states of the podium, and the owner is in them."""
    world.play(world.stream)
    world.play([(30.0, _update(world.stream, 277, (0, 1))), (31.0, _event("MatchDestroyed")),
                (80.0, _update(world.stream, 277, (5, 1))), (81.0, _event("RoundStarted"))])
    assert world.rows() == [(GUID, 0, 1, 0, "loss", None)]
    assert world.client.state.scores == {0: 0, 1: 1} and world.client.state.ended_seen
    assert len(world.ended()) == 1


def test_a_second_leave_after_a_rejoin_is_stored_as_the_result(world):
    """The owner comes back and leaves again: the row follows the last leave, and there is still one row."""
    _leave(world)
    world.play([(60.0, _event("MatchInitialized")), (61.0, _update(world.stream, 150, (0, 3))),
                (62.0, _event("PlayerLeft", PrimaryId=world.owner)), (64.0, _event("MatchDestroyed"))])
    assert world.rows() == [(GUID, 0, 3, None, "abandoned", None)]


def test_a_new_engine_reads_the_same_result_from_the_stored_events(world):
    """The repair at an engine start feeds the stored events again: it ends at the end after the rejoin."""
    _leave(world)
    world.play([(60.0, _event("MatchInitialized")), (61.0, _update(world.stream, 200, (2, 1))),
                (70.0, _event("MatchEnded", WinnerTeamNum=0))])
    con = sqlite3.connect(world.path / "r.db")
    try:
        state, _, ended_t = world.client._rebuild(con, GUID)
        end_event_t = con.execute("SELECT received_at FROM live_events WHERE event = 'MatchEnded'").fetchone()[0]
    finally:
        con.close()
    assert live.ledger_outcome(state) == (2, 1, 1, "win")
    assert ended_t == end_event_t


# --- a rejoin after a new engine start ---
# The owner's ruling of 2026-12-24: a match that the owner left, joined again and won after Backpost started again shows
# the win; a match that the owner left stays abandoned.
@pytest.mark.parametrize("first", ["MatchInitialized", "UpdateState"])
def test_a_rejoin_after_a_new_engine_start_brings_the_result_of_the_match_that_went_on(world, first):
    _leave(world)
    world.start()
    assert world.client.overlay_phase() == "menu"
    back = 26.0 + AWAY_S
    world.play([(back, _event(first) if first != "UpdateState" else _update(world.stream, 201, (0, 1)))])
    assert world.client.overlay_phase() in overlay.REPORT_HIDDEN_PHASES
    world.play([(back + 1.0, _update(world.stream, 200, (2, 1))), (back + 3.0, _event("MatchEnded", WinnerTeamNum=0)),
                (back + 9.0, _event("MatchDestroyed"))])
    assert world.rows() == [(GUID, 2, 1, 1, "win", None)], "one row, with the result of the end"
    assert [info["result"] for info in world.ended()] == ["Match abandoned", "Win 2-1"]


def test_a_second_engine_start_after_the_rejoin_keeps_the_match_open(world):
    _leave(world)
    world.play([(60.0, _event("MatchInitialized")), (61.0, _update(world.stream, 200, (1, 1)))])
    world.start()
    world.play([(90.0, _update(world.stream, 170, (2, 1))), (91.0, _event("MatchEnded", WinnerTeamNum=0))])
    assert world.rows() == [(GUID, 2, 1, 1, "win", None)]


@pytest.mark.parametrize("late", ["UpdateState", "CountdownBegin", "RoundStarted"])
def test_the_events_that_trail_a_teardown_are_no_rejoin_for_a_new_engine(world, late):
    _leave(world)
    world.start()
    ev = _update(world.stream, 276, (0, 1)) if late == "UpdateState" else _event(late)
    world.play([(26.0 + live.TEARDOWN_LEAVE_S / 2, ev), (26.0 + live.TEARDOWN_LEAVE_S, _event("MatchDestroyed"))])
    assert world.client.overlay_phase() == "menu"
    assert world.rows() == [(GUID, 0, 1, None, "abandoned", None)] and len(world.ended()) == 1


@pytest.mark.parametrize("restart", ["before-the-rejoin", "after-the-rejoin"])
@pytest.mark.parametrize("leave_seen", [True, False], ids=["leave-and-teardown-at-once", "teardown-only"])
def test_a_rejoin_replaces_a_leave_that_was_stored_by_its_score(world, leave_seen, restart):
    """A teardown that comes at once after the leave, or with no leave event, stores the score of that moment."""
    world.play(_until_end(world.stream))
    if leave_seen:
        world.play([(24.0, _event("PlayerLeft", PrimaryId=world.owner))])
    world.play([(24.05, _event("MatchDestroyed"))])
    assert world.rows() == [(GUID, 0, 1, 0, "loss", None)]
    back = 24.0 + AWAY_S
    if restart == "before-the-rejoin":
        world.start()
    world.play([(back, _event("MatchInitialized")), (back + 1.0, _update(world.stream, 200, (1, 1)))])
    if restart == "after-the-rejoin":
        world.start()
    world.play([(back + 30.0, _update(world.stream, 170, (3, 1))),
                (back + 31.0, _event("MatchEnded", WinnerTeamNum=0))])
    assert world.rows() == [(GUID, 3, 1, 1, "win", None)], "one row, with the result of the end"


@pytest.mark.parametrize("winner, result", [(1, (0, "loss")), (live.NO_CONTEST, (None, "abandoned"))],
                         ids=["finished", "cancelled"])
def test_a_match_that_ended_never_opens_again_for_a_new_engine(world, winner, result):
    world.play(_until_end(world.stream))
    # The teardown is 6 s after the end: a teardown at once is not stored yet when the engine stops
    world.play([(24.5, _event("MatchEnded", WinnerTeamNum=winner)), (30.5, _event("MatchDestroyed"))])
    world.start()
    world.play([(80.0, _update(world.stream, 277, (5, 1))), (81.0, _event("MatchEnded", WinnerTeamNum=0))])
    assert world.rows() == [(GUID, 0, 1, *result, None)]
