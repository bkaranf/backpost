"""Tests of the lobby overlay."""
from __future__ import annotations
import gzip
import json
import queue
import threading
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest
from conftest import OWNER_HEX, OWNER_ID


# --- lobby ---
# The lobby overlay. The show/hide state machine from recorded Stats API streams, the numbers from a fixture
# database, the settings and the shortcut wiring, the host op, and the page drawn in a real browser engine.
REPO = Path(__file__).resolve().parents[1]
OWNER = OWNER_ID
OWNER_PID = f"Epic|{OWNER_HEX}|0"


def test_ranked_ids_follow_the_playlist_map():
    from backpost import lobby, matches
    assert lobby.RANKED_PLAYLISTS == matches.RANKED_PLAYLISTS
    assert lobby.TEAM_SIZE == {10: 1, 11: 2, 13: 3}


# ---------------------------------------------------------------- what shows (the view)

class _Sink(list):
    def __call__(self, op):
        self.append(op)


def _view(settings=None, numbers=None):
    from backpost import lobby
    sink, posted = _Sink(), []
    view = lobby.LobbyView(sink=sink, settings=lambda: {**lobby.DEFAULT_SETTINGS, **(settings or {})},
                           post=posted.append, runner=lambda fn: fn(),
                           numbers_fn=numbers or (lambda *a: {"players": {}, "session": {"wins": 2, "losses": 1}}))
    return view, sink, posted


def _match(auto=True, guid="G1"):
    return {"event": "match", "guid": guid, "playlist": 13, "owner_team": 0, "auto": auto, "db_path": "x",
            "owner_ids": [OWNER], "players": [
                {"id": OWNER_PID, "name": "Player One", "team": 0, "owner": True},
                {"id": "Steam|1|0", "name": "Mate", "team": 0, "owner": False},
                {"id": "Epic|2|0", "name": "Rival", "team": 1, "owner": False}]}


def test_view_shows_loading_then_the_numbers_then_hides_at_kickoff(capsys):
    view, sink, posted = _view(numbers=lambda *a: {"players": {"Epic|2|0": {
        "with": {"games": 0, "wins": 0, "losses": 0}, "against": {"games": 3, "wins": 2, "losses": 1}, "last": "Today"}},
        "session": {"wins": 2, "losses": 1}})
    view.on_watch(_match())
    assert sink[0]["op"] == "lobby" and sink[0]["open"] is True and sink[0]["data"]["state"] == "loading"
    first = sink[0]["data"]
    assert first["label"] == "Ranked 3v3" and [t["team"] for t in first["teams"]] == [0, 1]
    assert [p["name"] for p in first["teams"][0]["players"]] == ["Player One", "Mate"]  # The owner first
    assert "met" not in first["teams"][1]["players"][0]
    assert posted and posted[0][0] == "lobby" and posted[0][1]["event"] == "numbers"
    view.on_watch(posted[0][1])
    data = sink[-1]["data"]
    assert data["state"] == "ready" and data["session"] == {"wins": 2, "losses": 1}
    assert data["teams"][1]["players"][0]["met"]["against"] == {"games": 3, "wins": 2, "losses": 1}
    assert data["teams"][0]["players"][1]["met"] is None  # First meeting
    view.on_watch({"event": "kickoff", "guid": "G1"})
    assert sink[-1] == {"op": "lobby", "open": False} and view.shown is False
    view.toggle("pad")  # The button brings it back during the match, with the numbers
    assert sink[-1]["open"] is True and sink[-1]["data"]["state"] == "ready"
    view.toggle("chord")
    assert sink[-1] == {"op": "lobby", "open": False}
    view.on_watch({"event": "end", "guid": "G1"})
    view.toggle("chord")  # No match: the chord does nothing
    assert len([op for op in sink if op["open"]]) == 3 and view.active is False
    out = capsys.readouterr().out
    assert "lobby: shown (match start)" in out and "lobby: hidden (kickoff)" in out and "lobby: shown (pad)" in out


def test_view_keeps_the_lobby_at_kickoff_when_the_setting_is_off():
    # The setting stays: off keeps the lobby until the match ends, as its hint says
    view, sink, _ = _view(settings={"hide_at_kickoff": False})
    view.on_watch(_match())
    view.on_watch({"event": "kickoff", "guid": "G1"})
    assert view.shown is True and all(op["open"] for op in sink)
    view.on_watch({"event": "end", "guid": "G1", "why": "MatchEnded"})
    assert sink[-1] == {"op": "lobby", "open": False}


def test_view_off_shows_nothing_and_a_rejoin_waits(capsys):
    view, sink, _ = _view(settings={"on": False})
    view.on_watch(_match())
    view.toggle()
    assert sink == [] and "lobby: off (setting)" in capsys.readouterr().out
    view, sink, _ = _view()
    view.on_watch(_match(auto=False))
    assert sink == []
    view.toggle()
    assert sink[-1]["open"] is True


def test_view_ignores_another_matchs_messages_and_shows_a_failed_read():
    def broken(*a):
        raise sqlite3.OperationalError("locked")
    view, sink, posted = _view(numbers=broken)
    view.on_watch(_match())
    view.on_watch({"event": "kickoff", "guid": "OTHER"})
    assert view.shown is True
    view.on_watch(posted[0][1])
    assert sink[-1]["data"]["state"] == "failed"


def test_each_lobby_payload_names_the_key_and_the_button_that_hide_it():
    """The lobby names what button makes it disappear: every
    payload, loading, ready or failed, carries the chord the engine holds (key names) and the lobby's controller button
    as one keycap, so the card's foot line has the same keys in each state; the chord and the button still toggle it."""
    view, sink, posted = _view(settings={"pad": "back"})
    view.runner = lambda fn: None
    view.keys = ["F9"]
    view.on_watch(_match())
    view.on_watch({"event": "numbers", "guid": "G1", "numbers": {"players": {}, "session": None}})
    view.on_watch({"event": "numbers", "guid": "G1", "numbers": None, "failed": True})
    assert [(op["data"]["state"], op["data"]["keys"], op["data"]["pad"]) for op in sink] == [
        ("loading", ["F9"], "View"), ("ready", ["F9"], "View"), ("failed", ["F9"], "View")]
    view.toggle("chord")
    view.toggle("pad")
    assert [op["open"] for op in sink] == [True, True, True, False, True]
    # No chord held (Windows refused it, or before Rocket League's first start) and the button Off, the default: none
    view, sink, _ = _view()
    view.on_watch(_match())
    assert (sink[0]["data"]["keys"], sink[0]["data"]["pad"]) == ([], ""), sink[0]["data"]
    # The button is read at each payload: a change in Settings shows in the next one
    from backpost import lobby
    view.settings = lambda: {**lobby.DEFAULT_SETTINGS, "pad": "l3"}
    view.toggle("chord")
    view.toggle("chord")
    assert sink[-1]["data"]["pad"] == "Left stick press"


# ---------------------------------------------------------------- gone before the countdown shows 1

class _Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def _timed_view(settings=None):
    view, sink, posted = _view(settings)
    view.clock = clock = _Clock()
    return view, sink, posted, clock


def test_fade_starts_at_1_5_s_and_the_lobby_is_gone_at_1_75_s(capsys):
    from backpost import lobby
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    assert view.shown is True and len(sink) == 1
    for step in range(1, 15):  # Overlay ticks every 0.1 s up to +1.4 s: nothing
        clock.t = 100.0 + step * 0.1
        view.front(True, clock.t)
    assert view.shown is True and len(sink) == 1, sink
    clock.t = 100.0 + lobby.COUNTDOWN_HIDE_AT_S
    view.front(True, clock.t)
    assert sink[-1] == {"op": "lobby", "open": False, "fade_ms": 250} and view.shown is False
    assert lobby.COUNTDOWN_HIDE_AT_S + lobby.COUNTDOWN_FADE_S == 1.75
    clock.t += 1.0
    view.front(True, clock.t)
    view.on_watch({"event": "kickoff", "guid": "G1"})  # The backstop finds it hidden: no second op
    assert len(sink) == 2 and "lobby: hidden (countdown)" in capsys.readouterr().out


def test_a_late_tick_shortens_the_fade_so_it_still_ends_at_1_75_s():
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t - 0.05})  # The watch saw it 50 ms earlier
    clock.t = 100.0 + 1.6  # The first tick past +1.5 s is at +1.65 s from the watch's time: 100 ms left
    view.front(True, clock.t)
    assert sink[-1] == {"op": "lobby", "open": False, "fade_ms": 100}, sink[-1]
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    clock.t += 2.0  # Past the end: a plain hide
    view.front(True, clock.t)
    assert sink[-1] == {"op": "lobby", "open": False}


def test_a_stale_or_missing_countdown_time_uses_the_views_clock():
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t - 50.0})  # Not the same clock: ignored
    clock.t += 1.4
    view.front(True, clock.t)
    assert view.shown is True
    clock.t += 0.1
    view.front(True, clock.t)
    assert sink[-1].get("fade_ms") == 250


def test_round_started_is_the_backstop_and_the_setting_off_keeps_the_lobby():
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    view.on_watch({"event": "kickoff", "guid": "G1"})  # No tick ran (a stalled overlay loop): RoundStarted hides it
    assert sink[-1] == {"op": "lobby", "open": False} and view.shown is False
    clock.t += 2.0
    view.front(True, clock.t)
    assert len(sink) == 2
    view, sink, _, clock = _timed_view(settings={"hide_at_kickoff": False})
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    clock.t += 2.0
    view.front(True, clock.t)
    view.on_watch({"event": "kickoff", "guid": "G1"})
    assert view.shown is True and all(op["open"] for op in sink)


def test_a_lobby_first_known_at_the_countdown_is_not_shown_and_the_chord_still_works():
    view, sink, _, clock = _timed_view()
    view.on_watch(_match(auto=False))  # The watch sends auto False for a lobby first sent at the countdown
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    clock.t += 2.0
    view.front(True, clock.t)
    assert sink == []
    view.toggle("chord")  # A manual show after the countdown follows today's rules: shown until the kickoff
    clock.t += 1.0
    view.front(True, clock.t)
    assert view.shown is True and sink[-1]["open"] is True
    view.on_watch({"event": "kickoff", "guid": "G1"})
    assert sink[-1] == {"op": "lobby", "open": False}


def test_a_chord_show_after_the_fade_is_not_faded_again():
    view, sink, _, clock = _timed_view()
    view.on_watch(_match())
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})
    clock.t += 1.5
    view.front(True, clock.t)
    view.toggle("chord")
    clock.t += 0.5
    view.front(True, clock.t)
    assert view.shown is True and sink[-1]["open"] is True
    view.on_watch({"event": "countdown", "guid": "G1", "at": clock.t})  # A repeat (never sent by the watch): no effect
    clock.t += 2.0
    view.front(True, clock.t)
    assert view.shown is True


def _ranked_events(guid="AB12"):
    players = [{"PrimaryId": OWNER_PID, "Name": "Player One", "TeamNum": 0},
               {"PrimaryId": "Epic|m1|0", "Name": "Mate One", "TeamNum": 0},
               {"PrimaryId": "Epic|m2|0", "Name": "Mate Two", "TeamNum": 0},
               {"PrimaryId": "Epic|o1|0", "Name": "Rival One", "TeamNum": 1},
               {"PrimaryId": "Epic|o2|0", "Name": "Rival Two", "TeamNum": 1},
               {"PrimaryId": "Epic|o3|0", "Name": "Rival Three", "TeamNum": 1}]
    state = {"MatchGuid": guid, "Game": {"PlaylistId": 13, "TimeSeconds": 300}, "Players": players}
    return state, {"MatchGuid": guid}


def _watch_marks(events):
    from backpost import lobby
    sent = []
    w = lobby.LobbyWatch([OWNER], sent.append, db_path="x.db")
    for t, name, data in events:
        w.feed(name, data, t)
    return [(m[1]["event"], m[1]) for m in sent]


def test_only_the_owner_leaving_without_a_match_guid_ends_the_lobby():
    state, guid = _ranked_events()
    marks = _watch_marks([(1.0, "UpdateState", state),
                          (2.0, "PlayerLeft", {"PrimaryId": state["Players"][1]["PrimaryId"]}),
                          (3.0, "CountdownBegin", guid),
                          (4.0, "PlayerLeft", {"PrimaryId": OWNER_PID, "MatchGuid": ""})])
    assert [name for name, _ in marks] == ["match", "countdown", "end"]
    assert marks[-1][1] == {"event": "end", "guid": "AB12", "why": "owner left"}


def test_the_watch_sends_the_first_countdown_with_its_time_and_never_after_a_goal():
    state, g = _ranked_events()
    marks = _watch_marks([(1.0, "UpdateState", state), (6.0, "MatchInitialized", g), (6.0, "CountdownBegin", g),
                          (10.0, "RoundStarted", g), (40.0, "GoalScored", g), (48.0, "CountdownBegin", g),
                          (52.0, "RoundStarted", g)])
    assert [k for k, _ in marks] == ["match", "countdown", "kickoff"], marks
    assert marks[0][1]["auto"] is True and marks[1][1] == {"event": "countdown", "guid": "AB12", "at": 6.0}


def test_the_watch_marks_a_lobby_first_sent_at_the_countdown_as_not_auto():
    state, g = _ranked_events()
    state = {**state, "Players": state["Players"][:4]}  # Not full before the countdown
    marks = _watch_marks([(1.0, "UpdateState", state), (6.0, "MatchInitialized", g), (6.0, "CountdownBegin", g),
                          (10.0, "RoundStarted", g)])
    assert [k for k, _ in marks] == ["match", "countdown", "kickoff"], marks
    assert marks[0][1]["auto"] is False and len(marks[0][1]["players"]) == 4


# ---------------------------------------------------------------- the numbers (fixture database)

def _db(path, now):
    from backpost import db
    con = db.connect(str(path))

    def match(guid, ended, outcome, owner_team, others):
        con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                    "VALUES (?, ?, '3v3', 13, 1, 0, ?, ?)", (guid, ended, int(outcome == "win"), outcome))
        players = [{"PrimaryId": OWNER_PID, "TeamNum": owner_team, "Name": "me"}] + [
            {"PrimaryId": pid, "TeamNum": team, "Name": pid} for pid, team in others]
        con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                    "?, 'stats_api')", (guid, now - 9000, json.dumps({"MatchGuid": guid, "Players": []})))
        con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                    "?, 'stats_api')", (guid, now - 8000, json.dumps({"MatchGuid": guid, "Players": players})))
        con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'MatchEnded', "
                    "'{}', 'stats_api')", (guid, now - 7000))
        # After the end: the owner alone (never read as the roster)
        con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                    "?, 'stats_api')", (guid, now - 6000, json.dumps({"MatchGuid": guid, "Players": players[:1]})))

    from datetime import datetime, timezone
    iso = lambda s: datetime.fromtimestamp(now - s, timezone.utc).isoformat(timespec="seconds")
    match("A1", iso(3 * 86400), "win", 0, [("Steam|7|0", 0), ("Epic|9|0", 1)])
    match("A2", iso(2 * 86400), "loss", 1, [("Steam|7|0", 0), ("Epic|9|0", 1)])  # Steam 7 against, Epic 9 with
    match("A3", iso(1800), "win", 0, [("Steam|7|0", 1)])  # In the open run
    match("A4", iso(1200), "abandoned", 0, [("Steam|7|0", 1)])  # Abandoned: no count
    match("CUR", iso(60), "loss", 0, [("Steam|7|0", 1)])  # The current match: never counted
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (iso(90000), iso(80000)))
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')", (iso(3600),))
    con.commit()
    con.close()


def _noon() -> float:
    """Today 12:00 local: "Today" and "2 days ago" do not move with the hour the test runs."""
    from datetime import datetime
    return datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()


def test_numbers_from_the_owners_history(tmp_path):
    from backpost import lobby
    now = _noon()
    _db(tmp_path / "backpost.db", now)
    players = [{"id": OWNER_PID, "owner": True}, {"id": "Steam|7|0"}, {"id": "Epic|9|0"}, {"id": "PS4|5|0"}]
    got = lobby.numbers(tmp_path / "backpost.db", [OWNER], players, "CUR", now=now)
    assert got["players"]["Steam|7|0"] == {"with": {"games": 1, "wins": 1, "losses": 0},
                                           "against": {"games": 2, "wins": 1, "losses": 1}, "last": "Today"}
    assert got["players"]["Epic|9|0"] == {"with": {"games": 1, "wins": 0, "losses": 1},
                                          "against": {"games": 1, "wins": 1, "losses": 0}, "last": "2 days ago"}
    assert got["players"]["PS4|5|0"] is None  # First meeting
    assert got["session"] == {"wins": 1, "losses": 0}
    assert OWNER_PID not in got["players"]


def _insert_hist_match(con, guid, ended, outcome, playlist, owner_team, others, now):
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES (?, ?, '3v3', ?, 2, 1, ?, ?)", (guid, ended, playlist, int(outcome == "win"), outcome))
    players = [{"PrimaryId": OWNER_PID, "TeamNum": owner_team, "Name": "me"}] + [
        {"PrimaryId": pid, "TeamNum": team, "Name": pid} for pid, team in others]
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                "?, 'stats_api')", (guid, now - 8000, json.dumps({"MatchGuid": guid, "Players": players})))
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'MatchEnded', "
                "'{}', 'stats_api')", (guid, now - 7000))


def test_numbers_counts_ranked_only_and_keeps_casual_in_session(tmp_path):
    from datetime import datetime, timezone
    from backpost import db, lobby
    now = _noon()
    iso = lambda s: datetime.fromtimestamp(now - s, timezone.utc).isoformat(timespec="seconds")
    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    # Non-ranked playlists (0, casual 1-4, private 6, tournament 22/34, extra 27-30, NULL, text) never count in With/Vs
    non_ranked = [0, 1, 2, 3, 4, 6, 22, 27, 28, 29, 30, 34, None, "ranked"]
    for idx, pl in enumerate(non_ranked):
        _insert_hist_match(con, f"NR{idx}", iso(86400 + idx * 60), "win", pl, 0, [("Steam|7|0", 0)], now)
    # Casual and private matches inside the open run: excluded from With/Vs, still counted in owner's Session line
    _insert_hist_match(con, "CAS_RUN", iso(600), "loss", 2, 0, [("Steam|7|0", 1)], now)
    _insert_hist_match(con, "PRIV_RUN", iso(300), "win", 6, 0, [("Steam|7|0", 0)], now)
    # Ranked 1v1 (10), 2v2 (11), and 3v3 (13) all count and add together
    _insert_hist_match(con, "R10", iso(3 * 86400), "win", 10, 0, [("Steam|7|0", 1)], now)
    _insert_hist_match(con, "R11", iso(2 * 86400), "win", 11, 0, [("Steam|7|0", 0)], now)
    _insert_hist_match(con, "R13", iso(1200), "loss", 13, 0, [("Steam|7|0", 1)], now)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')", (iso(3600),))
    con.commit()
    con.close()

    players = [{"id": OWNER_PID, "owner": True}, {"id": "Steam|7|0"}]
    got = lobby.numbers(db_path, [OWNER], players, "CUR", now=now)
    assert got["players"]["Steam|7|0"] == {
        "with": {"games": 1, "wins": 1, "losses": 0},
        "against": {"games": 2, "wins": 1, "losses": 1},
        "last": "Today",
    }
    # Open run has CAS_RUN (loss) + PRIV_RUN (win) + R13 (loss) -> 1W 2L under all three scopes
    for scope in ("all_time", "session", "hidden"):
        assert lobby.numbers(db_path, [OWNER], players, "CUR", now=now, records=scope)["session"] == {
            "wins": 1, "losses": 2}


@pytest.mark.parametrize("runs, want", [
    # No open run: no session record
    ([(7200, 3700)], None),
    # One open run, none before it: its own matches only (M3, M4)
    ([(3600, None)], (0, 2)),
    # Quick restart 5 min after prior run's exit: only the open run counts (M3, M4)
    ([(7200, 3900), (3600, None)], (0, 2)),
    # Immediate restart right at prior run's exit: only the open run counts (M3, M4)
    ([(7200, 3600), (3600, None)], (0, 2)),
    # A chain of three runs 100-200 s apart: only the open run counts (M3, M4)
    ([(10000, 8100), (7900, 5100), (5000, None)], (0, 2)),
    # Negative gap (open run starts before the prior run's end): only the open run counts
    ([(7200, 3500), (3600, None)], (0, 2)),
    # A run before with a missing or unreadable end or start: only the open run counts, no fault
    ([(7200, None), (3600, None)], (0, 2)),
    ([(7200, "not a time"), (3600, None)], (0, 2)),
    ([(None, 3700), (3600, None)], (0, 2)),
    ([("not a time", 3700), (3600, None)], (0, 2)),
    # An open run whose start is missing (even after a closed run) or unreadable: no session record, no fault
    ([(7200, 3700), (None, None)], None),
    ([("not a time", None)], None),
])
def test_numbers_session_counts_only_the_open_run(tmp_path, runs, want):
    from datetime import datetime, timezone
    from backpost import db, lobby
    now = _noon()
    iso = lambda s: datetime.fromtimestamp(now - s, timezone.utc).isoformat(timespec="seconds")

    def stamp(val):
        if val is None:
            return None
        return iso(val) if isinstance(val, int) else val

    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    _insert_hist_match(con, "M1", iso(9000), "win", 13, 0, [("Steam|7|0", 0)], now)
    _insert_hist_match(con, "M2", iso(6000), "win", 13, 0, [("Steam|7|0", 1)], now)
    _insert_hist_match(con, "M3", iso(1800), "loss", 13, 0, [("Steam|7|0", 1)], now)
    _insert_hist_match(con, "M4", iso(600), "loss", 2, 0, [("Steam|7|0", 0)], now)
    for start, end in runs:
        state = "playing" if end is None else "ready"
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    (stamp(start), stamp(end), state))
    con.commit()
    con.close()

    players = [{"id": OWNER_PID, "owner": True}, {"id": "Steam|7|0"}]
    rec = lambda g, w, l: {"games": g, "wins": w, "losses": l}
    all_time_met = {"with": rec(1, 1, 0), "against": rec(2, 1, 1), "last": "Today"}  # M1 to M3
    expected_met = {
        None: None,
        (0, 2): {"with": rec(0, 0, 0), "against": rec(1, 0, 1), "last": "Today"},  # M3
    }[want]
    for scope in ("all_time", "session", "hidden"):
        got = lobby.numbers(db_path, [OWNER], players, "CUR", now=now, records=scope)
        assert got["session"] == (None if want is None else {"wins": want[0], "losses": want[1]}), scope
        met = got["players"]["Steam|7|0"]
        if scope == "all_time":
            assert met == all_time_met
        elif scope == "session":
            assert met == expected_met
        else:
            assert met is None


def test_numbers_session_scope_counts_only_the_open_session(tmp_path):
    from datetime import datetime, timezone
    from backpost import db, lobby
    now = _noon()
    iso = lambda s: datetime.fromtimestamp(now - s, timezone.utc).isoformat(timespec="seconds")
    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    _insert_hist_match(con, "BEFORE", iso(7200), "win", 11, 0, [("Steam|7|0", 0)], now)
    # Match ending at the exact second the run starts counts (same >= boundary as Session)
    _insert_hist_match(con, "AT_START", iso(3600), "win", 10, 0, [("Steam|7|0", 0)], now)
    _insert_hist_match(con, "AFTER_R", iso(1200), "loss", 13, 0, [("Steam|7|0", 1)], now)
    _insert_hist_match(con, "AFTER_C", iso(600), "win", 3, 0, [("Steam|7|0", 0)], now)
    # Two open runs by mistake: the latest (highest id) wins for both With/Vs and Session
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')", (iso(10000),))
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')", (iso(3600),))
    con.commit()
    con.close()

    players = [{"id": OWNER_PID, "owner": True}, {"id": "Steam|7|0"}]
    got = lobby.numbers(db_path, [OWNER], players, "CUR", now=now, records="session")
    assert got["players"]["Steam|7|0"] == {
        "with": {"games": 1, "wins": 1, "losses": 0},
        "against": {"games": 1, "wins": 0, "losses": 1},
        "last": "Today",
    }
    assert got["session"] == {"wins": 2, "losses": 1}  # AT_START + AFTER_R + AFTER_C

    # Close all runs (latest closed 1 second ago): no match counts for session scope; row is first meeting
    con = db.connect(str(db_path))
    con.execute("UPDATE rl_sessions SET ended_at = ?", (iso(1),))
    con.commit()
    con.close()

    closed = lobby.numbers(db_path, [OWNER], players, "CUR", now=now, records="session")
    assert closed["players"]["Steam|7|0"] is None
    assert closed["session"] is None


def test_view_records_scope_payload_and_hidden_omits_met():
    seen_scopes = []

    def fake_numbers(db_path, owner_ids, players, guid=None, now=None, records="all_time"):
        seen_scopes.append(records)
        return {"players": {"Epic|2|0": {"with": {"games": 0, "wins": 0, "losses": 0},
                                         "against": {"games": 2, "wins": 1, "losses": 1}, "last": "Today"}},
                "session": {"wins": 1, "losses": 0}}

    for scope in ("all_time", "session", "hidden"):
        seen_scopes.clear()
        view, sink, posted = _view(settings={"records": scope}, numbers=fake_numbers)
        view.on_watch(_match())
        assert seen_scopes == [scope]
        assert sink[0]["data"]["records"] == scope
        view.on_watch(posted[0][1])
        data = sink[-1]["data"]
        assert data["state"] == "ready" and data["records"] == scope and data["session"] == {"wins": 1, "losses": 0}
        other_rows = [p for t in data["teams"] for p in t["players"] if not p["owner"]]
        if scope == "hidden":
            assert all("met" not in p for p in other_rows), other_rows
        else:
            assert all("met" in p for p in other_rows), other_rows


def test_view_keeps_one_records_scope_per_lobby_and_reads_fresh_for_next(tmp_path):
    """Changing lobby_records in config.yaml mid-match does not mix two values in one lobby; the next lobby reads it."""
    from backpost import config, lobby
    cfg = tmp_path / "config.yaml"
    cfg.write_text("player_ids: [x]\nlobby_records: hidden\n", encoding="utf-8")
    pending = []
    seen_scopes = []

    def fake_numbers(db_path, owner_ids, players, guid=None, now=None, records="all_time"):
        seen_scopes.append((guid, records))
        return {"players": {"Epic|2|0": None if records == "hidden" else {
            "with": {"games": 1, "wins": 1, "losses": 0},
            "against": {"games": 0, "wins": 0, "losses": 0}, "last": "Today"}},
            "session": {"wins": 1, "losses": 0}}

    sink, posted = _Sink(), []
    view = lobby.LobbyView(sink=sink, settings=lambda: config.lobby_at(cfg), post=posted.append,
                           runner=pending.append, numbers_fn=fake_numbers)
    view.on_watch(_match(guid="G1"))
    assert sink[-1]["data"]["records"] == "hidden"
    # Config changes to all_time before the worker runs and before payload() renders ready
    cfg.write_text("player_ids: [x]\nlobby_records: all_time\n", encoding="utf-8")
    pending.pop()()
    view.on_watch(posted.pop()[1])
    assert seen_scopes == [("G1", "hidden")]
    assert sink[-1]["data"]["records"] == "hidden"
    other_g1 = [p for t in sink[-1]["data"]["teams"] for p in t["players"] if not p["owner"]]
    assert all("met" not in p for p in other_g1), other_g1
    # Toggle during G1 keeps G1's captured scope
    view.toggle("chord")
    view.toggle("chord")
    assert sink[-1]["data"]["records"] == "hidden"
    # Next lobby G2 reads the updated config fresh without a restart
    view.on_watch({"event": "end", "guid": "G1"})
    view.on_watch(_match(guid="G2"))
    pending.pop()()
    view.on_watch(posted.pop()[1])
    assert seen_scopes[-1] == ("G2", "all_time")
    assert sink[-1]["data"]["records"] == "all_time"
    other_g2 = [p for t in sink[-1]["data"]["teams"] for p in t["players"] if not p["owner"]]
    assert any(p.get("met") is not None for p in other_g2), other_g2


def test_view_works_with_fixed_argument_numbers_stubs():
    """A numbers_fn stub accepting only the 4 or 5 legacy positional arguments does not break with TypeError."""
    def four_arg(db_path, owner_ids, players, guid):
        return {"players": {"Epic|2|0": None}, "session": {"wins": 1, "losses": 0}}

    def five_arg(db_path, owner_ids, players, guid, now=None):
        return {"players": {"Epic|2|0": None}, "session": {"wins": 2, "losses": 0}}

    for stub, expected_wins in ((four_arg, 1), (five_arg, 2)):
        view, sink, posted = _view(settings={"records": "session"}, numbers=stub)
        view.on_watch(_match())
        view.on_watch(posted[0][1])
        assert sink[-1]["data"]["state"] == "ready"
        assert sink[-1]["data"]["session"] == {"wins": expected_wins, "losses": 0}


def test_numbers_finds_roster_when_live_events_guid_is_lowercase_with_hyphens(tmp_path):
    from datetime import datetime, timezone
    from backpost import db, lobby
    now = _noon()
    db_path = tmp_path / "backpost.db"
    con = db.connect(str(db_path))
    ended_iso = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat(timespec="seconds")
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES (?, ?, '2v2', 11, 3, 1, 1, 'win')",
                ("87F1E9D6FA4E00001A571A21718C5043", ended_iso))
    stored_guid = "87f1e9d6-fa4e-0000-1a57-1a21718c5043"
    roster = [{"PrimaryId": OWNER_PID, "TeamNum": 0}, {"PrimaryId": "Steam|42|0", "TeamNum": 0}]
    after_end = [{"PrimaryId": OWNER_PID, "TeamNum": 0}, {"PrimaryId": "Steam|42|0", "TeamNum": 1}]
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                "?, 'stats_api')", (stored_guid, now - 4000, json.dumps({"MatchGuid": stored_guid, "Players": roster})))
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'MatchEnded', "
                "'{}', 'stats_api')", (stored_guid, now - 3600))
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, 'UpdateState', "
                "?, 'stats_api')", (stored_guid, now - 3500, json.dumps({"MatchGuid": stored_guid, "Players": after_end})))
    con.commit()
    con.close()

    got = lobby.numbers(db_path, [OWNER], [{"id": OWNER_PID, "owner": True}, {"id": "Steam|42|0"}], "CUR", now=now)
    assert got["players"]["Steam|42|0"] == {"with": {"games": 1, "wins": 1, "losses": 0},
                                            "against": {"games": 0, "wins": 0, "losses": 0}, "last": "Today"}


def test_numbers_open_the_database_read_only(tmp_path):
    import time
    from backpost import lobby
    now = time.time()
    _db(tmp_path / "backpost.db", now)
    before = (tmp_path / "backpost.db").read_bytes()
    lobby.numbers(tmp_path / "backpost.db", [OWNER], [{"id": "Steam|7|0"}], None, now=now)
    assert (tmp_path / "backpost.db").read_bytes() == before
    with pytest.raises(sqlite3.OperationalError):
        lobby.numbers(tmp_path / "missing.db", [OWNER], [{"id": "Steam|7|0"}], None, now=now)


@pytest.mark.parametrize("folder", ["data #1", "100% data", "a%23b"])
def test_read_only_opens_take_a_path_with_uri_characters(tmp_path, monkeypatch, folder):
    """A `#` or `%` in the data folder's name (Windows allows both) is part of the path, not of the address."""
    import time
    from backpost import backup, lobby, playback
    now = time.time()
    root = tmp_path / folder
    root.mkdir()
    _db(root / "backpost.db", now)
    con = sqlite3.connect(root / "backpost.db")
    con.execute("INSERT INTO games (path, match_guid) VALUES ('C:/demos/a.replay', 'A1')")
    con.commit()
    con.close()
    got = lobby.numbers(root / "backpost.db", [OWNER], [{"id": "Steam|7|0"}], None, now=now)
    assert got["players"]["Steam|7|0"] is not None, got
    assert playback._processed(root / "backpost.db", "A1") is True
    assert playback._query(root / "backpost.db", "SELECT COUNT(*) FROM matches") == [(5,)]
    (tmp_path / "out").mkdir()
    copy = tmp_path / "out" / "copy.db"
    playback._copy_db(root / "backpost.db", copy, "CUR")
    con = sqlite3.connect(copy)
    try:
        assert con.execute("SELECT COUNT(*) FROM matches").fetchone() == (4,)
    finally:
        con.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([folder, "out"]), "a file was made elsewhere"
    # A real resolve of a UNC path asks Windows for that computer, and the answer can be an error (WinError 64).
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    assert backup.readonly_uri(r"\\host\share\x #1\backpost.db").startswith("file:////host/share/x%20%231/")


@pytest.mark.parametrize("days, text", [(0, "Today"), (1, "Yesterday"), (3, "3 days ago"), (9, "Last week"),
                                        (13, "Last week"), (14, "2 weeks ago"),
                                        (30, "4 weeks ago"), (59, "8 weeks ago"), (60, "2 months ago"),
                                        (90, "3 months ago")])
def test_last_met_in_words(days, text):
    """Fixed local dates, not the real clock: the gap is exactly `days` calendar days on any PC time zone."""
    from datetime import date, timedelta
    from backpost import lobby
    now = _local(date(2026, 6, 15), 12)
    then = _local(date(2026, 6, 15) - timedelta(days=days), 12)
    assert lobby.ago(then, now) == text


def _local(day, hour, minute=0) -> float:
    """The instant of a local wall-clock time on a calendar date (the PC time zone, with its daylight saving)."""
    from datetime import datetime
    return datetime(day.year, day.month, day.day, hour, minute).astimezone().timestamp()


def test_last_met_counts_calendar_days_not_hours():
    """23:30 then 00:30 the next day is one calendar day: "Yesterday", though only one hour lies between."""
    from datetime import date
    from backpost import lobby
    assert lobby.ago(_local(date(2026, 11, 23), 23, 30), _local(date(2026, 11, 24), 0, 30)) == "Yesterday"
    assert lobby.ago(_local(date(2026, 11, 24), 0, 30), _local(date(2026, 11, 24), 23, 30)) == "Today"


@pytest.mark.parametrize("now_day", ["2026-11-24", "2026-04-15"])
def test_last_met_across_daylight_saving(now_day):
    """90 calendar days across a daylight-saving change (November back, March forward) is "3 months ago" at any hour.
    The gate failed here at 23:00 on 2026-11-24 when the test took 90 x 86400 s off the real clock."""
    from datetime import date, timedelta
    from backpost import lobby
    day = date.fromisoformat(now_day)
    for hour in (0, 12, 23):
        assert lobby.ago(_local(day - timedelta(days=90), hour), _local(day, hour)) == "3 months ago"


# ---------------------------------------------------------------- settings and the shortcut

def test_config_keys_defaults_and_fresh_read(tmp_path):
    from backpost import config
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: [x]\n", encoding="utf-8")
    cfg = config.load(path)
    # Both controller buttons default Off for a user who never chose one (no key in config.yaml)
    assert (cfg.lobby_overlay, cfg.lobby_hide_at_kickoff, cfg.lobby_records, cfg.lobby_pad, cfg.sheet_pad,
            cfg.overlay_hotkey_lobby) == (True, True, "all_time", "off", "off", "ctrl+shift+l")
    assert config.lobby_at(path) == {"on": True, "hide_at_kickoff": True, "pad": "off", "sheet_pad": "off",
                                     "records": "all_time"}
    assert config.sheet_pad_at(path) == "off"
    # An existing user's saved choice stays (no migration drops it)
    path.write_text("player_ids: [x]\nlobby_overlay: false\nlobby_hide_at_kickoff: false\nlobby_records: session\n"
                    "lobby_pad: l3\nsheet_pad: back\n", encoding="utf-8")
    cfg = config.load(path)
    assert (cfg.lobby_hide_at_kickoff, cfg.lobby_records, cfg.lobby_pad, cfg.sheet_pad) == (
        False, "session", "l3", "back")
    assert config.lobby_at(path) == {"on": False, "hide_at_kickoff": False, "pad": "l3", "sheet_pad": "back",
                                     "records": "session"}
    assert config.sheet_pad_at(path) == "back"
    path.write_text("player_ids: [x]\nlobby_pad: x9\nlobby_overlay: maybe\nsheet_pad: jump\n", encoding="utf-8")
    assert config.lobby_at(path) == {"on": True, "hide_at_kickoff": True, "pad": "off", "sheet_pad": "off",
                                     "records": "all_time"}  # Bad keys
    assert config.sheet_pad_at(path) == "off"
    with pytest.raises(config.ConfigError):
        config.load(path)
    path.write_text("player_ids: [x]\nsheet_pad: jump\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="sheet_pad"):
        config.load(path)
    assert config.lobby_at(tmp_path / "missing.yaml")["on"] is True
    assert config.lobby_at(tmp_path / "missing.yaml")["records"] == "all_time"
    assert config.sheet_pad_at(tmp_path / "missing.yaml") == "off"
    example = (REPO / "config.example.yaml").read_text(encoding="utf-8")
    for key in ("overlay_hotkey_lobby: ctrl+shift+l", "lobby_overlay: true", "lobby_hide_at_kickoff: true",
                "lobby_records: all_time", "lobby_pad: off", "sheet_pad: off"):
        assert key in example


@pytest.mark.parametrize("raw_yaml, expected", [
    ("lobby_records: off\n", "all_time"),
    ("lobby_records: no\n", "all_time"),
    ("lobby_records: on\n", "all_time"),
    ("lobby_records: yes\n", "all_time"),
    ("lobby_records: true\n", "all_time"),
    ("lobby_records: false\n", "all_time"),
    ('lobby_records: "off"\n', "all_time"),
    ('lobby_records: "no"\n', "all_time"),
    ("lobby_records: weekly\n", "all_time"),
    ("lobby_records: 42\n", "all_time"),
    ("lobby_records: null\n", "all_time"),
    ("lobby_records: [session]\n", "all_time"),
    ("lobby_records: []\n", "all_time"),
    ("lobby_records: Session\n", "session"),
    ("lobby_records: HIDDEN\n", "hidden"),
    ('lobby_records: "  All_Time  "\n', "all_time"),
    ('lobby_records: "  session  "\n', "session"),
    ('lobby_records: "   "\n', "all_time"),
    ("", "all_time"),
])
def test_lobby_records_unknown_boolean_or_missing_falls_back_to_all_time(tmp_path, raw_yaml, expected):
    from backpost import config
    path = tmp_path / "config.yaml"
    path.write_text(f"player_ids: [x]\n{raw_yaml}", encoding="utf-8")
    assert config.load(path).lobby_records == expected
    assert config.lobby_at(path)["records"] == expected


def _api(tmp_path, monkeypatch):
    from backpost import app
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes((REPO / "config.example.yaml").read_bytes())
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg)
    api.run_checks = lambda *a, **k: (_ for _ in ()).throw(AssertionError("a lobby setting needs no restart"))
    return api, cfg


def test_settings_carry_the_lobby_and_its_shortcut(tmp_path, monkeypatch):
    api, cfg = _api(tmp_path, monkeypatch)
    reply = api.settings()
    assert reply["slots"]["lobby"]["label"] == "Ctrl+Shift+L" and reply["slots"]["lobby"]["state"] == "saved"
    assert {k: reply["form"][k] for k in ("lobby_overlay", "lobby_hide_at_kickoff", "lobby_pad", "sheet_pad")} == {
        "lobby_overlay": True, "lobby_hide_at_kickoff": True, "lobby_pad": "Not set", "sheet_pad": "Not set"}
    saved = api.save_settings({"lobby_pad": "r3", "sheet_pad": "l3", "lobby_hide_at_kickoff": False})
    assert saved == {"ok": True, "message": "Saved."} and api.restart_if_due() is False  # Nothing waits
    from backpost import config
    assert config.lobby_at(cfg) == {"on": True, "hide_at_kickoff": False, "pad": "r3", "sheet_pad": "l3",
                                    "records": "all_time"}
    assert config.sheet_pad_at(cfg) == "l3"
    # A save of Off (YAML 1.1 reads a bare off as false) loads back as "off", not as a broken file
    assert api.save_settings({"lobby_pad": "off", "sheet_pad": "off"})["ok"] is True
    assert config.load(cfg).lobby_pad == "off" and config.lobby_at(cfg)["sheet_pad"] == "off"
    assert api.settings()["form"]["lobby_pad"] == "Not set"  # E5: the page reads "Not set"
    bad = api.save_settings({"lobby_pad": "jump"})
    assert bad["ok"] is False and "lobby_pad" in bad["message"]
    bad = api.save_settings({"sheet_pad": "jump"})
    assert bad["ok"] is False and "sheet_pad" in bad["message"]


def test_settings_form_holds_lobby_records_and_refuses_bad_values(tmp_path, monkeypatch):
    from backpost import config
    api, cfg = _api(tmp_path, monkeypatch)
    assert api.settings()["form"]["lobby_records"] == "all_time"
    for value in ("session", "hidden", "all_time"):
        saved = api.save_settings({"lobby_records": value})
        assert saved == {"ok": True, "message": "Saved."} and api.restart_if_due() is False
        assert config.load(cfg).lobby_records == value
        assert api.settings()["form"]["lobby_records"] == value
    # Saving another Settings row does not lose or reset lobby_records
    assert api.save_settings({"lobby_records": "session"}) == {"ok": True, "message": "Saved."}
    assert api.save_settings({"lobby_hide_at_kickoff": False}) == {"ok": True, "message": "Saved."}
    assert config.load(cfg).lobby_records == "session"
    assert api.settings()["form"]["lobby_records"] == "session"
    before = cfg.read_bytes()
    for bad_value in ("weekly", "off", "", "Session", True, False, None, 42, ["session"]):
        reply = api.save_settings({"lobby_records": bad_value})
        assert reply["ok"] is False and reply.get("field") == "lobby_records" and "With and Vs records" in reply["message"], (
            bad_value, reply)
    assert cfg.read_bytes() == before, "refused lobby_records values must not touch config.yaml"


def test_the_lobby_chord_is_edited_like_the_others(tmp_path, monkeypatch):
    api, cfg = _api(tmp_path, monkeypatch)
    clash = api.apply_bindings({"lobby": "ctrl+shift+r"})
    assert clash["ok"] is False and clash["slots"]["lobby"]["state"] == "refused"
    assert "opens the match in Backpost" in clash["slots"]["lobby"]["reason"]
    clash = api.apply_bindings({"toggle": "ctrl+shift+l"})
    assert clash["ok"] is False and clash["slots"]["toggle"]["state"] == "refused"
    assert "shows or hides the pregame overlay" in clash["slots"]["toggle"]["reason"]
    ok = api.apply_bindings({"lobby": "alt+F9"})
    assert ok["ok"] is True and ok["slots"]["lobby"]["label"] == "Alt+F9"
    assert "overlay_hotkey_lobby: alt+f9" in cfg.read_text(encoding="utf-8")
    back = api.apply_bindings(api.settings()["defaults"])
    assert back["ok"] is True and back["slots"]["lobby"]["label"] == "Ctrl+Shift+L"


class _User32:
    def __init__(self):
        self.calls = []

    def RegisterHotKey(self, hwnd, ident, mods, vk):
        self.calls.append(("register", ident, mods, vk))
        return 1

    def UnregisterHotKey(self, hwnd, ident):
        self.calls.append(("unregister", ident))
        return 1

    def PostThreadMessageW(self, *a):
        return 1


def _overlay(tmp_path, monkeypatch, text="player_ids: [x]\n"):
    from backpost import overlay
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    user32 = _User32()
    monkeypatch.setattr(overlay, "_u32", user32, raising=False)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    ov = overlay.Overlay(reports_dir=str(tmp_path / "reports"))
    ov.config_path = tmp_path / "config.yaml"
    ov.config_path.write_text(text, encoding="utf-8")
    return ov, user32


def test_engine_registers_the_lobby_chord_and_queues_its_press(tmp_path, monkeypatch):
    from backpost import overlay
    ov, user32 = _overlay(tmp_path, monkeypatch)
    main = set()
    ov._main_keys(main, True)
    assert main == {1, 2, overlay.LOBBY_ID} and not hasattr(overlay, "SEEK_KEYS")
    assert ("register", 6, overlay.MOD_NOREPEAT | overlay.parse_hotkey("ctrl+shift+l")[0],
            overlay.parse_hotkey("ctrl+shift+l")[1]) in user32.calls
    assert ov.lobby.keys == ["Ctrl", "Shift", "L"]
    while not ov.q.empty():
        ov.q.get_nowait()
    ov._hotkey_pressed(overlay.LOBBY_ID)
    assert ov.q.get_nowait() == ("lobby_key", "chord")
    state = json.loads(overlay.hotkey_state_path().read_text(encoding="utf-8"))
    assert state["lobby"] == {"chord": "ctrl+shift+l", "ok": True}


def test_engine_rebinds_the_lobby_chord_from_the_file(tmp_path, monkeypatch, capsys):
    ov, user32 = _overlay(tmp_path, monkeypatch)
    ov._check_bindings()
    main = set()
    ov._main_keys(main, True)
    ov.config_path.write_text("player_ids: [x]\noverlay_hotkey_lobby: alt+f9\n", encoding="utf-8")
    ov._hotkey_tid = None
    ov._check_bindings()
    assert ov.hotkeys[6] == ("alt+f9", "lobby")
    assert "overlay: hotkey lobby now alt+f9" in capsys.readouterr().out


def test_engine_sends_the_lobby_to_the_host_and_never_starts_one(tmp_path, monkeypatch, capsys):
    from backpost import debrief_ui
    ov, _ = _overlay(tmp_path, monkeypatch)
    ov.lobby.runner = lambda fn: None
    ov._lobby_message(("lobby", _match()))
    assert "lobby: no overlay host; match G1 not shown" in capsys.readouterr().out
    assert ov.debrief_proc is None
    lines = queue.Queue()
    ov._debrief_writer_q = lines
    assert ov.lobby.shown is False  # Not delivered: still hidden, so the first press shows it
    ov._lobby_message(("lobby_key", "chord"))
    ov._lobby_message(("lobby_key", "chord"))
    ov._lobby_message(("lobby_key", "pad"))
    sent = [json.loads(lines.get_nowait()) for _ in range(lines.qsize())]
    assert [op["open"] for op in sent if op["op"] == "lobby"] == [True, False, True]
    assert ov._debrief_ops["lobby"]["op"] == "lobby"  # A respawned host gets it again
    assert debrief_ui.encode({"op": "lobby", "open": False}).endswith("\n")


@pytest.mark.parametrize("off", [False, True], ids=["overlay-on", "overlay-off"])
def test_the_lobby_ends_when_rocket_league_closes_mid_match(tmp_path, monkeypatch, off):
    """No match end comes when Rocket League closes mid-match: its close check ends the lobby, so the dead match never
    opens over the next run's menus and the chord does nothing."""
    from backpost import overlay
    ov, _ = _overlay(tmp_path, monkeypatch)
    ov.lobby.runner = lambda fn: None
    ov._stop_debrief = lambda: None
    lines = ov._debrief_writer_q = queue.Queue()
    up = [True]
    monkeypatch.setattr(overlay.opener, "rl_running", lambda: up[0])
    monkeypatch.setattr(overlay.opener, "rl_last_unknown", lambda: False)
    ov._check_rl_closed()
    ov._lobby_message(("lobby", _match()))
    assert ov.lobby.active and ov._debrief_ops["lobby"]["open"] is True
    if off:
        ov.controller = None
    up[0], ov._rl_check_at = False, 0.0
    ov._check_rl_closed()
    assert ov.lobby.active is False and ov._idle() is True
    assert ov._debrief_ops.get("lobby", {"open": False})["open"] is False, "nothing for the next host to show"
    lines.queue.clear()
    ov._lobby_message(("lobby_key", "chord"))
    assert lines.empty()


def test_the_same_match_joined_again_in_the_next_run_offers_the_lobby_again(tmp_path):
    from backpost import live
    ov = SimpleNamespace(q=queue.Queue())
    client = live.LiveClient([OWNER], tmp_path / "backpost.db", overlay=ov)
    client.rl_running = lambda: False
    state, _ = _ranked_events()
    client._tick(json.dumps({"Event": "UpdateState", "Data": state}), 1.0)
    client.link_down()  # Rocket League closed mid-match
    rejoin = {**state, "Game": {**state["Game"], "TimeSeconds": 120}}
    client._tick(json.dumps({"Event": "UpdateState", "Data": rejoin}), 90.0)
    marks = [msg[1] for msg in ov.q.queue if msg[0] == "lobby"]
    assert [(m["event"], m.get("auto")) for m in marks] == [("match", True), ("end", None), ("match", False)], marks


def test_the_first_lobby_or_journal_notice_goes_to_the_games_monitor(tmp_path, monkeypatch):
    """Rocket League on the second monitor and no pill since the host started: the host learns the monitor before the
    window shows, once per monitor."""
    ov, _ = _overlay(tmp_path, monkeypatch)
    ov.lobby.runner = lambda fn: None
    lines = ov._debrief_writer_q = queue.Queue()

    def sent():
        got = [json.loads(lines.get_nowait()) for _ in range(lines.qsize())]
        return [(op["op"], op.get("rect")) for op in got]
    notice = {"op": "lobby", "open": True, "data": {"journal": {}}}
    ov.controller.on_message(("monitor", (3840, 0, 2560, 1440)))
    ov._lobby_message(("lobby", _match()))
    ov._send_debrief(notice)
    assert sent() == [("monitor", [3840, 0, 2560, 1440]), ("lobby", None), ("lobby", None)]
    ov.controller.on_message(("monitor", (0, 0, 3840, 2160)))  # The game moved
    ov._send_debrief(notice)
    assert sent() == [("monitor", [0, 0, 3840, 2160]), ("lobby", None)]


def test_the_first_pill_after_a_journal_notice_sends_the_monitor_once(tmp_path, monkeypatch):
    """Both show in the tick that reads the match end. The host places every shown window again on a monitor op."""
    from backpost import overlay
    monkeypatch.chdir(tmp_path)  # The live report is written under the working folder
    ov, _ = _overlay(tmp_path, monkeypatch)
    lines = ov._debrief_writer_q = queue.Queue()
    monkeypatch.setattr(ov, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(ov, "_check_rl_closed", lambda: None)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    ov.phase_fn, ov.controller.rl_running = lambda: "ended", lambda: True
    ov.journal = SimpleNamespace(step=lambda phase: None, notice_step=lambda phase, send, **_k: send(
        {"op": "lobby", "open": True, "data": {"journal": {}}}))
    ov.controller.on_message(("monitor", (3840, 0, 2560, 1440)))
    ov.q.put(("ended", {"match_guid": "A" * 32, "playlist": 13, "mode": "3v3", "owner_team": 0, "own": 3, "opp": 2,
                        "abandoned": False, "goals": [], "ended_at": 1000.0,
                        "line": {"score": 300, "goals": 1, "assists": 1, "saves": 2, "shots": 3}}))
    ov._tick_debrief()
    sent = [json.loads(lines.get_nowait())["op"] for _ in range(lines.qsize())]
    assert [op for op in sent if op in ("monitor", "lobby", "pill")] == ["monitor", "lobby", "pill"], sent


def _lobby_sent(ov, guid):
    """A ranked match `guid` starts: the lobby op the engine sends to the overlay host (its data, decoded)."""
    lines = queue.Queue()
    ov._debrief_writer_q = lines
    ov._lobby_message(("lobby", _match(guid=guid)))
    sent = [json.loads(lines.get_nowait()) for _ in range(lines.qsize())]
    return [op for op in sent if op["op"] == "lobby" and op["open"]][-1]["data"]


def test_the_lobby_payload_names_the_users_key_and_button_and_follows_a_rebind(tmp_path, monkeypatch):
    """The lobby payload carries the lobby chord the engine registered (Settings, Shortcuts, "Show or hide the
    lobby during a ranked match"; config.yaml overlay_hotkey_lobby) and the lobby's controller button (lobby_pad), as the
    pill gets the sheet's. A rebind in Settings while Rocket League runs shows in the next lobby, with no restart: the
    Settings page's own calls (Api.apply_bindings, Api.save_settings) write the config.yaml the engine reads."""
    from backpost import debrief
    ov, _ = _overlay(tmp_path, monkeypatch)
    api, cfg = _api(tmp_path, monkeypatch)  # Settings and the engine share one config.yaml
    assert ov.config_path == cfg
    ov.lobby.runner = lambda fn: None
    assert api.save_settings({"lobby_pad": "l3"})["ok"] is True  # Settings, the lobby's controller button
    main = set()
    ov._main_keys(main, True)  # Rocket League starts: the register pass
    data = _lobby_sent(ov, "G1")
    # The default chord, named as Settings and the sheet name it (debrief.format_hotkey), and the button
    assert data["keys"] == debrief.format_hotkey("ctrl+shift+l") == ["Ctrl", "Shift", "L"] and data["pad"] == "Left stick press"
    ov._lobby_message(("lobby", {"event": "end", "guid": "G1"}))
    # The owner sets F9 and the button Off in Settings; the engine's check (once a second) posts the bindings to the
    # hotkey thread, which registers F9 while Rocket League runs
    assert api.apply_bindings({"lobby": "f9"})["ok"] is True
    assert api.save_settings({"lobby_pad": "off"})["ok"] is True
    ov._hotkey_tid = 1
    ov._check_bindings()
    ov._rebind_keys(main, True)
    data = _lobby_sent(ov, "G2")
    assert (data["keys"], data["pad"]) == (["F9"], ""), data


def test_a_lobby_chord_windows_refused_is_not_named(tmp_path, monkeypatch):
    """A lobby chord another app holds does nothing, so the card names no key (the pill's rule for its chord);
    with the button Off the card has no hint line."""
    ov, user32 = _overlay(tmp_path, monkeypatch, "player_ids: [x]\noverlay_hotkey_lobby: f9\n")
    user32.RegisterHotKey = lambda hwnd, ident, mods, vk: 0 if ident == 6 else 1
    ov.lobby.runner = lambda fn: None
    ov._check_bindings()  # Before the hotkey thread runs: the bindings go straight in
    ov._main_keys(set(), True)
    assert ov.hotkey_ok["lobby"] is False and ov.hotkeys[6] == ("f9", "lobby")
    data = _lobby_sent(ov, "G1")
    assert (data["keys"], data["pad"]) == ([], ""), data


def test_tick_routes_the_lobby_messages(tmp_path, monkeypatch):
    ov, _ = _overlay(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(ov, "_lobby_message", seen.append)
    monkeypatch.setattr(ov, "_check_rl_closed", lambda: None)
    monkeypatch.setattr(ov, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(ov, "_open_step", lambda phase: None)
    from backpost import overlay
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    ov.controller.step = lambda *a, **k: None
    ov.q.put(("lobby", {"event": "end", "guid": "x"}))
    ov.q.put(("lobby_key", "pad"))
    ov._tick_debrief()
    assert seen == [("lobby", {"event": "end", "guid": "x"}), ("lobby_key", "pad")]


def test_live_client_feeds_the_watch_onto_the_overlay_queue(tmp_path):
    from backpost import live
    ov = SimpleNamespace(q=queue.Queue())
    client = live.LiveClient([OWNER], tmp_path / "backpost.db", overlay=ov)
    assert client.lobby is not None and client.lobby.db_path == str(tmp_path / "backpost.db")
    assert live.LiveClient([OWNER], tmp_path / "backpost.db", overlay=None).lobby is None
    # Each event reaches the match state first, then the lobby watch, and a lobby
    # error never stops the event's storage
    order = []
    client.state.feed = lambda ev, now_s, wall_s: order.append(("state", ev["Event"], now_s))
    client.lobby.feed = lambda event, data, now_s: order.append(("lobby", event, now_s))
    client._tick(json.dumps({"Event": "ClockUpdatedSeconds", "Data": {"TimeSeconds": 300}}), 2.5)
    assert order == [("state", "ClockUpdatedSeconds", 2.5), ("lobby", "ClockUpdatedSeconds", 2.5)], order

    def boom(*_a):
        raise RuntimeError("lobby failed")
    client.lobby.feed = boom
    reported = []
    client._report = lambda where, exc: reported.append((where, str(exc)))
    order.clear()
    client._tick(json.dumps({"Event": "ClockUpdatedSeconds", "Data": {"TimeSeconds": 299}}), 3.5)
    assert order == [("state", "ClockUpdatedSeconds", 3.5)] and reported == [("lobby", "lobby failed")], (order, reported)


# ---------------------------------------------------------------- the controller button

def test_pad_poll_sends_one_press_per_press_of_the_set_button():
    import ctypes
    from backpost import lobby
    pads = {0: [0, 0x0040, 0x0040, 0, 0x0040 | 0x1000], 1: None}  # slot 1: no pad
    reads = {0: 0}
    calls = []

    def get_state(slot, ref):
        calls.append(slot)
        if pads.get(slot) is None:
            return 1167  # ERROR_DEVICE_NOT_CONNECTED
        state = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
        state.Gamepad.wButtons = pads[slot][min(reads[slot], len(pads[slot]) - 1)]
        reads[slot] += 1
        return 0
    presses = []
    poll = lobby.PadPoll(wanted=lambda: True, button=lambda: lobby.PADS["l3"][0], press=lambda: presses.append(1),
                         get_state=get_state)
    for n in range(5):
        poll.step(float(n) * 0.05)
    assert len(presses) == 2
    assert calls.count(1) == 1  # An empty slot is tried again only after EMPTY_S
    off = lobby.PadPoll(wanted=lambda: True, button=lambda: 0, press=lambda: presses.append(1), get_state=get_state)
    off.step(10.0)
    assert len(presses) == 2


def test_a_button_already_held_when_the_poll_starts_is_no_press():
    # View held for the scoreboard as the match ends: the sheet poll starts then and must not open the sheet; the
    # next press after the release does. Fails without PadPoll's arm read (a held button was a rising edge).
    import ctypes
    from backpost import lobby
    view = lobby.PADS["back"][0]
    held = [view, view, 0, view, view]
    reads = {"n": 0}
    wanted = {"on": True}

    def get_state(slot, ref):
        if slot:
            return 1167
        state = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
        state.Gamepad.wButtons = held[min(reads["n"], len(held) - 1)]
        reads["n"] += 1
        return 0
    presses = []
    poll = lobby.PadPoll(wanted=lambda: wanted["on"], button=lambda: view, press=lambda: presses.append(1),
                         get_state=get_state, name="sheet")
    assert [poll.poll(n * 0.05) for n in range(2)] == [True, True] and presses == []  # Held from the start: none
    poll.poll(0.10)  # Released
    poll.poll(0.15)  # Pressed: one press
    assert presses == [1]
    wanted["on"] = False
    assert poll.poll(0.20) is False  # Idle (a match starts): the next start arms again
    wanted["on"] = True
    poll.poll(0.25)  # Still held at the new start: no press
    assert presses == [1]


def test_pads_default_off_and_each_button_has_a_keycap():
    from backpost import lobby
    assert lobby.DEFAULT_PAD == "off" and lobby.PADS["off"][0] == 0 and list(lobby.PADS)[0] == "off"
    assert lobby.DEFAULT_SETTINGS["pad"] == lobby.DEFAULT_SETTINGS["sheet_pad"] == "off"
    assert set(lobby.PAD_CAPS) == set(lobby.PADS) - {"off"}  # The pill names every button but Off


def test_a_config_with_chords_but_no_pad_key_gets_off(tmp_path):
    # Chords set, no button chosen: the lobby setting defaults to off (not L3)
    from backpost import config
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: [x]\noverlay_hotkey_toggle: f6\noverlay_hotkey_report: f7\n"
                    "overlay_hotkey_lobby: f8\n", encoding="utf-8")
    assert config.lobby_at(path)["pad"] == "off" and config.load(path).lobby_pad == "off"


def _sheet_overlay(tmp_path, text):
    from backpost import lobby
    from backpost.overlay import Overlay
    ov = Overlay.__new__(Overlay)
    ov.config_path = tmp_path / "config.yaml"
    ov.config_path.write_text(text, encoding="utf-8")
    ov.lobby = lobby.LobbyView(sink=lambda op: True)
    ov.controller = SimpleNamespace(payload={"x": 1}, state="ready")
    import queue
    ov.q = queue.Queue()
    ov.debrief_proc = None
    return ov


def test_the_sheet_button_follows_its_setting_and_gives_way_to_the_lobby(tmp_path):
    from backpost import lobby
    ov = _sheet_overlay(tmp_path, "player_ids: [x]\n")
    assert ov._sheet_button() == 0  # Default Off: the poll stays idle
    ov.config_path.write_text("player_ids: [x]\nsheet_pad: back\n", encoding="utf-8")
    ov._pads_at = 0.0  # Simulate the 1 s pad-stat window or _check_bindings refresh
    assert ov._sheet_button() == lobby.PADS["back"][0]
    assert ov._sheet_pad_wanted() is True  # A report to show, no ranked match on
    ov.controller._blocked_phase = True  # In a match (live, countdown, goal replay) of any playlist: never
    assert ov._sheet_pad_wanted() is False
    ov.controller._blocked_phase = False
    ov.controller.state = "hidden"
    assert ov._sheet_pad_wanted() is False  # Nothing to show (the chord's rule)
    ov.controller.state = "sheet"
    ov.lobby.guid = "G1"  # A ranked match is on: the lobby's button owns the pad
    assert ov._sheet_pad_wanted() is False
    ov.lobby.guid = None
    ov.controller.payload = None
    assert ov._sheet_pad_wanted() is False
    ov.controller = None
    assert ov._sheet_pad_wanted() is False
    ov._sheet_pad_pressed()  # A press queues the toggle chord's message
    assert ov.q.get_nowait() == ("toggle",)


@pytest.mark.parametrize("phase, read", [("menu", True), ("ended", True), ("unknown", True),
                                         ("live", False), ("countdown", False), ("replay", False)])
def test_the_open_in_app_button_is_not_read_in_a_match(tmp_path, monkeypatch, phase, read):
    from backpost import overlay
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    ov = _sheet_overlay(tmp_path, "player_ids: [x]\nreport_pad: r3\n")
    ov._rl_seen, ov.phase_fn = True, lambda: phase
    assert ov._report_pad_wanted() is read


def test_the_pad_polls_read_config_only_when_it_changed_and_the_look_names_the_button(tmp_path, monkeypatch):
    from backpost import config
    ov = _sheet_overlay(tmp_path, "player_ids: [x]\nsheet_pad: l3\n")
    reads = []
    real = config.lobby_at
    monkeypatch.setattr(config, "lobby_at", lambda path: reads.append(path) or real(path))
    for _ in range(40):  # Two seconds of polling at 20 a second: one read of config.yaml
        ov._sheet_button()
        ov._lobby_button()
    assert len(reads) == 1
    ov.config_path.write_text("player_ids: [x]\nsheet_pad: back\nlobby_pad: r3\n", encoding="utf-8")
    ov._pads_at = 0.0  # Simulate the 1 s pad-stat window or _check_bindings refresh
    assert ov._sheet_button() == 0x0020 and ov._lobby_button() == 0x0080 and len(reads) == 2  # A save: read again
    ov._look_stamp, ov._look = None, {"opacity": 0.96, "pad": "", "report_pad": ""}
    assert ov._read_look()["pad"] == "View"  # The pill's keycap rides on the chords op
    ov.config_path.write_text("player_ids: [x]\nreport_pad: start\n", encoding="utf-8")
    assert ov._read_look()["pad"] == "" and ov._read_look()["report_pad"] == "Menu"  # the sheet's line
    ov.config_path.write_text("player_ids: [x]\n", encoding="utf-8")
    assert ov._read_look()["pad"] == "" and ov._read_look()["report_pad"] == ""  # Off (the default): the key only


def test_a_pad_press_toggles_the_sheet_as_the_chord(tmp_path):
    import ctypes

    from backpost import lobby
    ov = _sheet_overlay(tmp_path, "player_ids: [x]\nsheet_pad: r3\n")
    ov._chord_front = None
    ov._front_hwnd = lambda: 4242
    pressed = {"n": 0}

    def get_state(slot, ref):
        if slot:
            return 1167
        state = ctypes.cast(ref, ctypes.POINTER(lobby._XINPUT_STATE)).contents
        pressed["n"] += 1
        state.Gamepad.wButtons = lobby.PADS["r3"][0] if pressed["n"] == 2 else 0
        return 0
    poll = lobby.PadPoll(wanted=ov._sheet_pad_wanted, button=ov._sheet_button, press=ov._sheet_pad_pressed,
                         get_state=get_state, name="sheet")
    for n in range(3):
        poll.step(float(n) * 0.05)
    assert ov._chord_front == 4242 and ov.q.get_nowait() == ("toggle",) and ov.q.empty()


# ---------------------------------------------------------------- the host

def test_host_protocol_takes_the_lobby_op():
    from backpost import debriefwin
    ok = debriefwin.parse_line(json.dumps({"op": "lobby", "open": True, "data": {"teams": []}}))
    assert ok["op"] == "lobby"
    assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": False}))["open"] is False
    assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": True})) is None
    assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": "yes"})) is None
    # The close may carry a fade
    assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": False, "fade_ms": 250}))["fade_ms"] == 250
    for bad in (-1, 1001, 2.5, "250", True):
        assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": False, "fade_ms": bad})) is None, bad
    assert debriefwin.parse_line(json.dumps({"op": "lobby", "open": True, "data": {}, "fade_ms": 250})) is None


def test_host_fades_the_lobby_window_by_its_alpha_then_hides_it(monkeypatch):
    """The fade steps the layered window's alpha (LWA_ALPHA, as the reveal does) linearly down to 0 over fade_ms,
    then hides the window; a window not on screen hides at once."""
    from backpost import debriefwin
    host = object.__new__(debriefwin._Host)
    now = [0.0]
    alphas, hidden = [], []

    class _Stop:
        def is_set(self):
            return False

        def wait(self, s):
            now[0] += s

    host.windows, host.visible, host.stopped, host._lock = {"lobby": 14}, {"lobby"}, _Stop(), threading.Lock()
    host.u32 = SimpleNamespace(SetLayeredWindowAttributes=lambda hwnd, key, alpha, flags: alphas.append((hwnd, alpha, flags)))
    host._hide = hidden.append
    monkeypatch.setattr(debriefwin, "_hwnd", lambda window: window)
    host._fade_out("lobby", 250, clock=lambda: now[0])
    values = [a for _, a, _ in alphas]
    assert all(h == 14 and f == 2 for h, _, f in alphas)
    assert values[0] == 255 and values[-1] == 0 and values == sorted(values, reverse=True), values
    assert 10 <= len(values) <= 20 and any(100 < v < 160 for v in values), values  # About 16 ms steps, linear
    assert abs(now[0] - 0.25) < 1e-6 and hidden == ["lobby"]
    alphas.clear(), hidden.clear()
    host.visible = set()
    host._fade_out("lobby", 250, clock=lambda: now[0])
    assert alphas == [] and hidden == ["lobby"]


class _StyleU32:
    """Extended styles per hwnd; EnableWindow recorded (the mouse)."""

    def __init__(self):
        self.ex, self.enabled = {}, []

    def GetWindowLongPtrW(self, hwnd, index):
        return self.ex.get(hwnd, 0)

    def SetWindowLongPtrW(self, hwnd, index, value):
        self.ex[hwnd] = value
        return 0

    def EnumChildWindows(self, hwnd, callback, lparam):
        return 1

    def SetWindowRgn(self, hwnd, region, redraw):
        return 1

    def SetWindowPos(self, *args):
        return 1

    def EnableWindow(self, hwnd, on):
        self.enabled.append((hwnd, on))
        return 0


def _style_host(monkeypatch):
    from backpost import debriefwin
    monkeypatch.setattr(debriefwin, "_set_activatable", lambda window, on: None)
    monkeypatch.setattr(debriefwin, "_hwnd", lambda window: window)
    host = object.__new__(debriefwin._Host)
    host.windows = {"pill": 11, "sheet": 12, "lobby": 14}
    host.u32, host.gdi = _StyleU32(), SimpleNamespace(CreateRoundRectRgn=lambda *a: 1, DeleteObject=lambda r: 1)
    host.monitor, host.native_ex, host.interactive, host.focused = (0, 0, 1920, 1080), {}, True, True
    host.child_callback = lambda fn: fn
    host.excluded = []
    host._exclude_from_capture = host.excluded.append
    return host


def test_host_lobby_window_is_like_the_pill_never_focus_never_mouse(monkeypatch):
    """The lobby window keeps the pill's styles (click-through, never activated,
    never in a capture) even while the sheet is interactive; the engine's hide op leaves it; its own op shows it
    without the focus or the foreground."""
    from backpost import debriefwin
    host = _style_host(monkeypatch)
    for name in ("lobby", "pill", "sheet"):
        host._styles(name, (0, 0, 800, 360))
    assert host.excluded == [14, 11, 12], "every host window: never in a screen capture"
    assert host.u32.ex[14] & debriefwin.EX_STYLE == debriefwin.EX_STYLE, "the lobby: click-through and no activation"
    assert host.u32.ex[14] == host.u32.ex[11], "the lobby's styles are the pill's"
    assert not host.u32.ex[12] & 0x20 and host.u32.enabled == [(12, True)], "only the sheet takes the mouse"
    # the ops
    calls = []
    host._op_lock = threading.Lock()
    for name in ("_log_sheet_close", "_give_back_focus", "_resume_rl", "_mouse", "_take_focus", "_open_front"):
        setattr(host, name, lambda *a, _n=name: calls.append(_n))
    host._js = lambda name, fn, arg: calls.append(("js", name, fn)) or True
    host._show_or_log = lambda name: calls.append(("show", name)) or True
    host._hide = lambda name: calls.append(("hide", name))
    host.want_pill, host.rl_paused_now = False, False
    host.dispatch({"op": "lobby", "open": True, "data": {"teams": []}})
    assert calls == [("js", "lobby", "load"), ("show", "lobby")], calls
    calls.clear()
    host.dispatch({"op": "hide"})
    assert ("hide", "lobby") not in calls and {("hide", n) for n in ("pill", "sheet")} <= set(calls), calls
    calls.clear()
    host.dispatch({"op": "lobby", "open": False})
    assert calls == [("hide", "lobby")], calls
    calls.clear()
    host._fade_out = lambda name, ms: calls.append(("fade", name, ms))
    host.dispatch({"op": "lobby", "open": False, "fade_ms": 250})  # The countdown close fades
    assert calls == [("fade", "lobby", 250)], calls


def test_host_places_the_lobby_on_the_right_under_the_pill():
    from backpost import debrief_ui
    place = debrief_ui.lobby_place
    # The start box is the usual card, a 3v3 with the key hint line (test_lobby_slow pins the drawn card to it)
    assert debrief_ui.LOBBY == (1584, 132, 312, debrief_ui.LOBBY_CARD_H) and debrief_ui.LOBBY_CARD_H == 220
    assert place(debrief_ui.LOBBY, (0, 0, 1920, 1080)) == (1584, 132, 312, 220)
    assert place((1584, 132, 312, 176), (0, 0, 1920, 1080)) == (1584, 132, 312, 176)  # 2v2: the card's height
    assert place(debrief_ui.LOBBY, (0, 0, 2560, 1440)) == (2112, 176, 416, 293)
    assert place(debrief_ui.LOBBY, (0, 0, 3840, 2160)) == (3168, 264, 624, 440)
    assert place(debrief_ui.LOBBY, (1920, 0, 2560, 1440))[0] == 1920 + 2112  # A second monitor: its own origin
    assert place(debrief_ui.LOBBY, (0, 0, 1280, 800)) == (950, 98, 312, 220)  # Scale 1 (14 px floor); 18 px margin
    assert place(debrief_ui.LOBBY, (0, 0, 1920, 1200)) == (1546, 147, 347, 244)  # 27 px margin, never the screen's edge
    for monitor in ((0, 0, 1920, 1080), (0, 0, 2560, 1440), (0, 0, 3840, 2160), (0, 0, 3440, 1440),
                    (0, 0, 1280, 800), (-1920, 0, 1920, 1200), (0, 0, 2560, 1600)):
        pill = debrief_ui.place(debrief_ui.PILL_ANALYSING, monitor)
        x, y, w, _ = place(debrief_ui.LOBBY, monitor)
        assert x + w == pill[0] + pill[2] and y > pill[1] + pill[3], (monitor, pill)  # Right edges meet; under it
    for monitor in ((0, 0, 1280, 800), (0, 0, 5120, 2160), (0, 0, 2560, 1600), (0, 0, 1024, 768)):
        x, _, w, _ = place(debrief_ui.LOBBY, monitor)
        assert 0 <= x and x + w <= monitor[2], monitor  # Never off the screen


def test_numbers_read_while_another_app_is_in_front_wait_for_the_return():
    view, sink, _ = _view()
    view.on_watch(_match())
    view.front(False, 10.0)
    view.front(False, 11.6)
    assert sink[-1] == {"op": "lobby", "open": False}
    view.on_watch({"event": "numbers", "guid": "G1", "numbers": {"players": {}, "session": {"wins": 2, "losses": 1}}})
    assert len(sink) == 2, "no lobby over the other app"
    view.front(True, 20.0)
    assert sink[-1]["open"] is True and sink[-1]["data"]["state"] == "ready"


def _desk(tmp_path, monkeypatch, settings=""):
    """The overlay thread's own tick over a desktop: `tick(game=...)` runs one with Rocket League or another app in
    front and gives the lobby window's ops of that tick (its state when it opens, "journal" for a notice, False when
    it closes)."""
    from backpost import overlay
    ov, _ = _overlay(tmp_path, monkeypatch, "player_ids: [x]\n" + settings)
    now, front, posted = [100.0], [True], []
    monkeypatch.setattr(overlay, "_now", lambda: now[0])
    monkeypatch.setattr(overlay, "rl_foreground", lambda: front[0])
    monkeypatch.setattr(overlay.opener, "foreground_desc", lambda: "browser.exe Window")
    monkeypatch.setattr(ov, "_supervise_debrief", lambda phase: None)
    monkeypatch.setattr(ov, "_check_rl_closed", lambda: None)
    monkeypatch.setattr(ov, "_host_foreground", lambda: False)
    ov.phase_fn, ov.freeplay_fn = (lambda: "menu"), (lambda: None)
    ov.lobby.clock, ov.lobby.runner, ov.lobby.post = (lambda: now[0]), (lambda fn: fn()), posted.append
    ov.lobby.numbers_fn = lambda *a: {"players": {}, "session": {"wins": 2, "losses": 1}}
    lines = ov._debrief_writer_q = queue.Queue()

    def tick(*messages, game, after=0.1):
        now[0] += after
        front[0] = game
        for message in messages:
            ov.q.put(message if isinstance(message, tuple) else ("lobby", message))
        ov._tick_debrief()
        ops = [json.loads(lines.get_nowait()) for _ in range(lines.qsize())]
        return [op["open"] and op["data"].get("state", "journal") for op in ops if op["op"] == "lobby"]
    return SimpleNamespace(ov=ov, tick=tick, posted=posted, now=now)


def test_a_match_that_starts_behind_another_app_opens_the_lobby_on_the_return(tmp_path, monkeypatch, capsys):
    from backpost import overlay
    desk = _desk(tmp_path, monkeypatch)
    desk.tick(game=False)
    seen = desk.tick(_match(), game=False)
    seen += desk.tick(desk.posted[0], (overlay.DEVICE_MSG, "controller"), game=False)
    for _ in range(5):
        seen += desk.tick(game=False, after=1.0)
    assert not any(seen), seen
    assert "lobby: shown" not in capsys.readouterr().out
    assert desk.tick(game=True) == ["ready"]
    assert desk.tick(game=True) == [] and "lobby: shown (back in Rocket League)" in capsys.readouterr().out
    assert desk.tick(game=False) == desk.tick(game=False, after=1.0) == [], "a short focus change keeps the open card"
    assert desk.tick(game=False, after=1.0) == [False]
    assert desk.tick(game=True) == ["ready"]


@pytest.mark.parametrize("over_the_game", [False, True], ids=["nothing-shows", "pill-or-sheet-shows"])
@pytest.mark.parametrize("switch", ["in the tick of the match start", "one tick before"])
def test_a_switch_just_before_the_match_starts_holds_the_lobby(tmp_path, monkeypatch, over_the_game, switch):
    """A pill or a sheet stays over the game for a short focus change. The lobby does not open in that time."""
    from backpost import overlay
    desk = _desk(tmp_path, monkeypatch)
    desk.ov.controller = SimpleNamespace(_visible=over_the_game, step=lambda *a, **k: None)
    desk.tick(game=True)
    seen = desk.tick(game=False) if switch == "one tick before" else []
    seen += desk.tick(_match(), game=False) + desk.tick(desk.posted[0], game=False)
    for _ in range(4):
        seen += desk.tick(game=False, after=overlay.FOREGROUND_HIDE_S / 3)
    assert not any(seen), seen
    assert desk.tick(game=True) == ["ready"] and desk.tick(game=True) == []


@pytest.mark.parametrize("missed", ["countdown", "kickoff", "end"])
def test_a_return_after_the_lobbys_time_opens_nothing(tmp_path, monkeypatch, missed):
    desk = _desk(tmp_path, monkeypatch)
    desk.tick(game=False)
    desk.tick(_match(), game=False)
    desk.tick({"event": missed, "guid": "G1", "at": desk.now[0]}, game=False)
    assert desk.tick(game=True, after=2.0) == []
    assert desk.tick(("lobby_key", "chord"), game=True) == ([] if missed == "end" else ["loading"])


def test_a_return_in_play_opens_the_lobby_that_stays_at_kickoff(tmp_path, monkeypatch):
    desk = _desk(tmp_path, monkeypatch, "lobby_hide_at_kickoff: false\n")
    desk.tick(game=False)
    desk.tick(_match(), game=False)
    desk.tick({"event": "countdown", "guid": "G1", "at": desk.now[0]}, game=False)
    desk.tick({"event": "kickoff", "guid": "G1"}, game=False, after=4.0)
    assert desk.tick(game=True, after=5.0) == ["loading"]


def test_only_the_newest_match_opens_on_the_return(tmp_path, monkeypatch):
    desk = _desk(tmp_path, monkeypatch)
    desk.tick(game=False)
    desk.tick(_match(), game=False)
    desk.tick(_match(auto=False, guid="G2"), game=False)  # First known at its countdown: no card by itself
    assert desk.tick(game=True) == []


def test_a_shortcut_press_opens_the_waiting_lobby_once(tmp_path, monkeypatch):
    desk = _desk(tmp_path, monkeypatch)
    desk.tick(game=False)
    desk.tick(_match(), game=False)
    assert desk.tick(("lobby_key", "chord"), game=True) == ["loading"]
    assert desk.tick(("lobby_key", "chord"), game=True) == [False]
    assert desk.tick(game=True) == []


def test_a_journal_notice_leaves_when_a_match_starts_behind_another_app(tmp_path, monkeypatch):
    """The notice shows in the lobby's window, and the player leaves the game one tick before the match starts."""
    from backpost import journal
    desk = _desk(tmp_path, monkeypatch)
    tracker = desk.ov.journal = journal.Tracker(tmp_path / "none.db")
    monkeypatch.setattr(journal, "time", SimpleNamespace(monotonic=lambda: desk.now[0]))
    monkeypatch.setattr(tracker, "step", lambda phase: None)
    monkeypatch.setattr(tracker, "_reminders_on", lambda: True)
    monkeypatch.setattr(tracker, "is_enabled", lambda: True, raising=False)
    tracker.due = "start"
    assert desk.tick(game=True) == ["journal"]
    assert desk.tick(game=False) == []
    assert desk.tick(_match(), game=False)[-1:] == [False]


def test_view_steps_aside_while_another_app_holds_the_front():
    view, sink, _ = _view()
    view.on_watch(_match())
    view.front(False, 10.0)
    view.front(False, 11.0)
    assert view.parked is False and len(sink) == 1  # A short focus change keeps it
    view.front(False, 11.6)
    assert view.parked is True and sink[-1] == {"op": "lobby", "open": False} and view.shown is True
    view.front(True, 12.0)
    assert view.parked is False and sink[-1]["open"] is True
    view.toggle()
    view.front(False, 20.0)
    view.front(False, 30.0)
    assert sink[-1] == {"op": "lobby", "open": False} and len(sink) == 4  # Hidden: nothing more


def test_view_carries_session_mmr_including_zero_and_refreshes_on_live_update():
    """LobbyView includes session_mmr (including 0) when present, omits it when None, and refreshes on live updates."""
    from backpost import lobby
    current = [None]
    sink, posted = _Sink(), []
    view = lobby.LobbyView(
        sink=sink,
        settings=lambda: dict(lobby.DEFAULT_SETTINGS),
        post=posted.append,
        runner=lambda fn: None,
        numbers_fn=lambda *a: {"players": {}, "session": {"wins": 2, "losses": 1}},
        session_mmr=lambda playlist: current[0] if playlist == 13 else None,
    )
    # First match (no session total yet): key omitted
    view.on_watch(_match())
    assert "session_mmr" not in sink[-1]["data"]
    # Live MMR update for another playlist: ignored
    view.on_watch({"event": "mmr", "playlist": 11, "total": 9})
    assert "session_mmr" not in sink[-1]["data"] and len(sink) == 1
    # Live MMR update for this playlist (including 0): refreshes open lobby
    view.on_watch({"event": "mmr", "playlist": 13, "total": 0})
    assert sink[-1]["data"]["session_mmr"] == 0 and len(sink) == 2
    view.on_watch({"event": "mmr", "playlist": 13, "total": -18})
    assert sink[-1]["data"]["session_mmr"] == -18
    # Ending the match clears mmr_total
    view.on_watch({"event": "end", "guid": "G1"})
    assert view.mmr_total is None
    # Next match reads session_mmr at start
    current[0] = 27
    view.on_watch(_match(guid="G2"))
    assert sink[-1]["data"]["session_mmr"] == 27
