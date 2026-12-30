"""Tests of the match ledger: repair, lost matches, orphan events."""
from __future__ import annotations
import sqlite3
from datetime import datetime, timezone
import json
import queue
import time
from types import SimpleNamespace
from datetime import datetime
from datetime import datetime, timedelta, timezone
import pytest
from backpost import db, live
from backpost import live, overlay
from backpost import app, db, live, matches, progress


# --- ledger repair ---
# Matches stored before the ledger existed can have live events with an end event and no matches (ledger) row.
# Today's code writes the row for both stored end shapes (MatchEnded, and MatchDestroyed with no MatchEnded), and the
# engine start repairs such matches from their stored events (LiveClient.repair_ledger), idempotently, never touching a
# match that has a row.
GUID_A = "A" * 32
GUID_B = "B" * 32
GUID_C = "C" * 32
GUID_D = "D" * 32


def _client(support, path, owner=None):
    client = live.LiveClient([owner or support.SCRIPTED_OWNER_ID], path)
    client.rl_running = lambda: True
    return client


def _play(client, events):
    for now_s, ev in events:
        client._handle(ev, now_s)


def _destroyed_only(support, guid):
    """scripted_stream cut before MatchEnded, then the opponent's PlayerLeft and MatchDestroyed (a forfeit with no
    MatchEnded, as in recorded forfeits)."""
    out = []
    for now_s, ev in support.scripted_stream(guid):
        if ev["Event"] == "MatchEnded":
            break
        out.append((now_s, ev))
    out.append((24.0, {"Event": "PlayerLeft", "Data": {"MatchGuid": guid, "PlayerName": "opp"}}))
    out.append((25.0, {"Event": "MatchDestroyed", "Data": {"MatchGuid": guid}}))
    return out


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return {r[0]: r[1:] for r in con.execute(
            "SELECT match_guid, ended_at, own_score, opp_score, won, outcome, end_reason FROM matches")}
    finally:
        con.close()


def _sql(path, sql, args=()):
    con = sqlite3.connect(path)
    try:
        out = con.execute(sql, args).fetchall()
        con.commit()
        return out
    finally:
        con.close()


def test_matchended_shape_gets_a_row_today(tmp_path, support):
    path = tmp_path / "r.db"
    _play(_client(support, path), support.scripted_stream(GUID_A))
    row = _rows(path)[GUID_A]
    assert row[1:] == (0, 1, 0, "loss", None)


def test_matchdestroyed_only_shape_gets_a_row_today(tmp_path, support):
    path = tmp_path / "r.db"
    _play(_client(support, path), _destroyed_only(support, GUID_B))
    row = _rows(path)[GUID_B]
    assert row[1:] == (0, 1, 0, "loss", None)  # decided by the unequal score, as the replay decides it


def _pre_ledger(support, path, guid, events, text_stamps=False):
    """Play the match on today's code, then remove its row: the state of a match played before the ledger existed. With
    text_stamps the match's received_at become the legacy naive local ISO text."""
    _play(_client(support, path), events)
    _sql(path, "DELETE FROM matches WHERE match_guid = ?", (guid,))
    if text_stamps:
        for rowid, t in _sql(path, "SELECT rowid, received_at FROM live_events WHERE match_guid = ?", (guid,)):
            _sql(path, "UPDATE live_events SET received_at = ? WHERE rowid = ?",
                 (datetime.fromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%S"), rowid))
    assert guid not in _rows(path)


def _end_stamp(path, guid, event):
    (t,), = _sql(path, f"SELECT {live._RECEIVED_EPOCH} FROM live_events WHERE match_guid = ? AND event = ?",
                 (guid, event))
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def test_repair_writes_the_missing_rows_once(tmp_path, support, capsys):
    path = tmp_path / "r.db"
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    _pre_ledger(support, path, GUID_B, _destroyed_only(support, GUID_B), text_stamps=True)
    capsys.readouterr()
    client = _client(support, path)
    assert client.repair_ledger() == 2
    rows = _rows(path)
    assert rows[GUID_A] == (_end_stamp(path, GUID_A, "MatchEnded"), 0, 1, 0, "loss", None)
    assert rows[GUID_B] == (_end_stamp(path, GUID_B, "MatchDestroyed"), 0, 1, 0, "loss", None)
    out = capsys.readouterr().out
    assert f"live: ledger repair {GUID_A[:8]}: loss 0-1, ended" in out
    assert f"live: ledger repair {GUID_B[:8]}: loss 0-1, ended" in out
    assert _client(support, path).repair_ledger() == 0  # idempotent
    assert _rows(path) == rows


def test_repair_joins_the_stored_replay(tmp_path, support):
    path = tmp_path / "r.db"
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    _sql(path, "INSERT INTO games (path, played_at, playlist_id, match_guid) VALUES ('x.replay', '2026-10-05', 13, ?)",
         (GUID_A,))
    _client(support, path).repair_ledger()
    (game_id, playlist), = _sql(path, "SELECT game_id, playlist FROM matches WHERE match_guid = ?", (GUID_A,))
    assert game_id is not None and playlist == 13


def test_repair_leaves_rows_open_matches_and_unknown_owners(tmp_path, support):
    path = tmp_path / "r.db"
    # A: ended, with a stored lost row (kept as it is); B: ended, normal row (kept)
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    con = db.connect(path)
    db.insert_match(con, GUID_A, "2026-10-05T00:00:00+00:00", "1v1", 11, 3, 3, None, "abandoned", "v",
                    end_reason="engine_restart", end_json="{}")
    con.commit()
    con.close()
    _play(_client(support, path), support.scripted_stream(GUID_B))
    # C: open (no end event); D: ended, the owner never seen
    _play(_client(support, path), [(t, ev) for t, ev in support.scripted_stream(GUID_C) if ev["Event"] != "MatchEnded"])
    _play(_client(support, path, owner="Epic:nobody"), support.scripted_stream(GUID_D))
    before = _rows(path)
    assert GUID_C not in before and GUID_D not in before
    assert _client(support, path, owner="Epic:nobody").repair_ledger() == 0
    assert _client(support, path).repair_ledger() == 1  # D's owner is the config owner here: D only
    after = _rows(path)
    assert {g: after[g] for g in before} == before
    assert GUID_C not in after and after[GUID_D][1:] == (0, 1, 0, "loss", None)


def test_repair_matches_a_dashed_lowercase_row(tmp_path, support):
    path = tmp_path / "r.db"
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    dashed = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    _sql(path, "INSERT INTO matches (match_guid, ended_at, outcome) VALUES (?, '2026-10-05', 'win')", (dashed,))
    assert _client(support, path).repair_ledger() == 0
    assert set(_rows(path)) == {dashed}


# --- the correction of saved no-contest matches ---
# An older version saved a match that the game cancelled as a win or a loss. The engine start corrects those rows once.
def _event(guid, name, **data):
    return {"Event": name, "Data": {"MatchGuid": guid, **data}}


def _saved(support, path, guid, outcome, *ends):
    """A match stored with these end events, and its row as an older version saved it: `outcome`, 0-1."""
    client = _client(support, path)
    _play(client, [(t, ev) for t, ev in support.scripted_stream(guid) if ev["Event"] != "MatchEnded"])
    _play(client, [(30.0 + i, _event(guid, name, **data)) for i, (name, data) in enumerate(ends)])
    client._handle(None, 100.0)  # An event after the first end waits in the queue for a later tick
    stored = [name for name, in _sql(path, "SELECT event FROM live_events WHERE match_guid = ? ORDER BY rowid", (guid,))]
    assert [name for name in stored if name in live.END_EVENTS] == [name for name, _ in ends]
    _sql(path, "UPDATE matches SET outcome = ?, won = ? WHERE match_guid = ?",
         (outcome, {"win": 1, "loss": 0}.get(outcome), guid))


def _everything(path):
    """Every row of every table, but the mark of the correction."""
    tables = [name for name, in _sql(path, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: [row for row in _sql(path, f"SELECT * FROM {name}") if row[0] != live.NO_CONTEST_CORRECTED_KEY]
            for name in tables}


CANCELLED = ("MatchEnded", {"WinnerTeamNum": live.NO_CONTEST})
WON_BY_1 = ("MatchEnded", {"WinnerTeamNum": 1})


@pytest.mark.parametrize("ends", [
    [CANCELLED], [CANCELLED, ("PodiumStart", {}), ("MatchDestroyed", {})], [("PodiumStart", {}), CANCELLED],
    [("MatchDestroyed", {}), CANCELLED], [CANCELLED, WON_BY_1]],
    ids=["alone", "first", "after-the-podium", "after-the-teardown", "before-a-later-winner"])
@pytest.mark.parametrize("outcome", ["win", "loss"])
def test_a_saved_result_of_a_cancelled_match_is_corrected_once(tmp_path, support, capsys, outcome, ends):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, outcome, *ends)
    before = _everything(path)
    (old,) = before["matches"]
    capsys.readouterr()
    assert _client(support, path).correct_no_contest() == 1
    assert _rows(path)[GUID_A][1:] == (0, 1, None, "abandoned", None)
    assert f"live: no-contest correction {GUID_A[:8]}: {outcome} 0-1 is abandoned, ended" in capsys.readouterr().out
    after = _everything(path)
    (new,) = after["matches"]
    assert [a for a, b in zip(old, new) if a != b] == [{"win": 1, "loss": 0}[outcome], outcome], "only the result"
    assert {**after, "matches": []} == {**before, "matches": []}
    assert _client(support, path).correct_no_contest() == 0 and _everything(path) == after


@pytest.mark.parametrize("ends", [
    [WON_BY_1], [WON_BY_1, CANCELLED], [("MatchEnded", {})], [("MatchEnded", {"WinnerTeamNum": "-1"})],
    [("MatchEnded", {"WinnerTeamNum": 255})], [("PodiumStart", {})], [("MatchDestroyed", {})]],
    ids=["winner", "winner-before-a-later-cancel", "no-winner", "text", "unknown", "podium-only", "teardown-only"])
@pytest.mark.parametrize("outcome", ["win", "loss"])
def test_every_other_saved_result_stays(tmp_path, support, outcome, ends):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, outcome, *ends)
    _saved(support, path, GUID_B, "loss", CANCELLED)
    before = _rows(path)
    assert _client(support, path).correct_no_contest() == 1  # B only
    after = _rows(path)
    assert after[GUID_A] == before[GUID_A] and after[GUID_B][4] == "abandoned"


def test_the_correction_leaves_a_lost_match_and_names_an_unreadable_event(tmp_path, support, capsys):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "abandoned", CANCELLED)
    _sql(path, "UPDATE matches SET end_reason = 'engine_restart', end_json = '{}'")
    _saved(support, path, GUID_B, "loss", CANCELLED)
    _sql(path, "UPDATE live_events SET data = '{' WHERE match_guid = ? AND event = 'MatchEnded'", (GUID_B,))
    before = _everything(path)
    capsys.readouterr()
    assert _client(support, path).correct_no_contest() == 0
    assert _everything(path) == before
    assert f"live: no-contest correction {GUID_B[:8]}: unreadable end event JSONDecodeError" in capsys.readouterr().out


def test_the_correction_reads_older_stamps_and_a_dashed_lowercase_row(tmp_path, support):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", WON_BY_1, CANCELLED)
    _saved(support, path, GUID_B, "loss", CANCELLED)
    dashed = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    _sql(path, "UPDATE matches SET match_guid = ? WHERE match_guid = ?", (dashed, GUID_B))
    _sql(path, "UPDATE live_events SET received_at = '2026-10-05T10:00:00', source = NULL WHERE event = 'MatchEnded'")
    assert _client(support, path).correct_no_contest() == 1
    assert _rows(path)[dashed][4] == "abandoned" and _rows(path)[GUID_A][4] == "loss"


def test_a_corrected_match_with_a_replay_counts_nowhere(tmp_path, support):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    _sql(path, "INSERT INTO games (path, played_at, playlist_id, own_score, opp_score, won, match_guid) "
               "VALUES ('x.replay', '2026-10-05', 13, 0, 1, 0, ?)", (GUID_A,))
    _sql(path, "UPDATE matches SET game_id = (SELECT id FROM games)")
    assert _client(support, path).correct_no_contest() == 1
    con = db.connect_readonly(path)
    try:
        listed = matches.match_list(con, tmp_path / "reports")["sessions"]
    finally:
        con.close()
    assert [(s["wins"], s["losses"], s["abandoned"]) for s in listed] == [(0, 0, 1)]


def test_an_older_backup_is_corrected_after_its_restore(tmp_path, support):
    path, backup = tmp_path / "r.db", tmp_path / "backup.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    with sqlite3.connect(path) as src, sqlite3.connect(backup) as dst:
        src.backup(dst)
    src.close(), dst.close()
    assert _client(support, path).correct_no_contest() == 1
    # The database holds the mark: a result saved later is not looked at again
    _sql(path, "UPDATE matches SET outcome = 'loss', won = 0")
    assert _client(support, path).correct_no_contest() == 0
    assert _client(support, backup).correct_no_contest() == 1
    assert _rows(backup)[GUID_A][3:] == (None, "abandoned", None)


def _run_around(path, guids):
    """A closed run that holds the ends of these matches, judged 'ready'. Returns its id."""
    ends = [datetime.fromisoformat(_rows(path)[guid][0]) for guid in guids]
    _sql(path, "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
         tuple(when.isoformat() for when in (min(ends) - timedelta(minutes=10), max(ends) + timedelta(seconds=30))))
    return _sql(path, "SELECT MAX(id) FROM rl_sessions")[0][0]


@pytest.mark.parametrize("other, state", [(None, "empty"), (GUID_B, "ready")], ids=["alone", "beside-a-loss"])
def test_a_run_is_listed_only_with_a_match_after_the_correction(tmp_path, support, other, state):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    if other:
        _saved(support, path, other, "loss", WON_BY_1)
    sid = _run_around(path, [guid for guid in (GUID_A, other) if guid])
    assert _client(support, path).correct_no_contest() == 1
    assert _sql(path, "SELECT id, state FROM rl_sessions") == [(sid, state)]


def test_a_fault_in_the_correction_changes_nothing_and_the_next_start_tries_again(tmp_path, support, monkeypatch):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    before = _everything(path)
    client = _client(support, path)
    with monkeypatch.context() as broken:
        broken.setattr(live, "_close_runs_left_empty", lambda con, ended: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            client.correct_no_contest()
    assert not client._db().in_transaction and _everything(path) == before
    assert client.correct_no_contest() == 1


def _other_writer(monkeypatch, path, lets_go_after):
    """Another connection holds the write lock until the start has waited `lets_go_after` times (None: for good).
    Returns it and the waits; no wait takes real time."""
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == lets_go_after:
            writer.rollback()

    monkeypatch.setattr(live.time, "sleep", wait)
    return writer, waits


@pytest.mark.parametrize("lets_go_after", [1, 3])
def test_a_busy_database_at_a_start_does_not_stop_the_correction(tmp_path, support, monkeypatch, lets_go_after):
    """The approved words: "Backpost tries a few more times at the same start"."""
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    writer, waits = _other_writer(monkeypatch, path, lets_go_after)
    try:
        assert _client(support, path).correct_no_contest() == 1
    finally:
        writer.close()
    assert waits == [live.WRITE_BACKOFF_S] * lets_go_after
    assert _rows(path)[GUID_A][3:] == (None, "abandoned", None)


def test_a_database_that_stays_busy_leaves_the_correction_to_the_next_start(tmp_path, support, monkeypatch):
    path = tmp_path / "r.db"
    _saved(support, path, GUID_A, "loss", CANCELLED)
    before = _everything(path)
    writer, waits = _other_writer(monkeypatch, path, None)
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            _client(support, path).correct_no_contest()
    finally:
        writer.close()
    assert waits == [live.WRITE_BACKOFF_S] * live.WRITE_RETRIES
    assert _everything(path) == before
    assert _client(support, path).correct_no_contest() == 1


@pytest.mark.parametrize("lets_go_after", [1, 3])
def test_a_busy_database_at_a_start_does_not_stop_the_repair(tmp_path, support, monkeypatch, lets_go_after):
    """The approved words: "the same start tries the repair a few more times"."""
    path = tmp_path / "r.db"
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    writer, waits = _other_writer(monkeypatch, path, lets_go_after)
    try:
        assert _client(support, path).repair_ledger() == 1
    finally:
        writer.close()
    assert waits == [live.WRITE_BACKOFF_S] * lets_go_after
    assert _rows(path)[GUID_A][1:] == (0, 1, 0, "loss", None)


def test_a_database_that_stays_busy_leaves_the_repair_to_the_next_start(tmp_path, support, monkeypatch):
    path = tmp_path / "r.db"
    _pre_ledger(support, path, GUID_A, support.scripted_stream(GUID_A))
    before = _everything(path)
    writer, waits = _other_writer(monkeypatch, path, None)
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            _client(support, path).repair_ledger()
    finally:
        writer.close()
    assert waits == [live.WRITE_BACKOFF_S] * live.WRITE_RETRIES
    assert _everything(path) == before
    assert _client(support, path).repair_ledger() == 1


class _Stop(BaseException):
    pass


def test_engine_start_runs_the_repairs_first_and_names_their_errors(tmp_path, support, monkeypatch, capsys):
    client = _client(support, tmp_path / "r.db")
    calls = []

    def boom():
        calls.append("repair")
        raise sqlite3.OperationalError("database is locked")

    def stop():
        raise _Stop()

    def torn():
        calls.append("correction")
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(client, "repair_ledger", boom)
    monkeypatch.setattr(client, "correct_no_contest", torn)
    monkeypatch.setattr(client, "recover_orphan", lambda: calls.append("orphan"))
    monkeypatch.setattr(client, "_session", stop)
    try:
        client._run()
    except _Stop:
        pass
    assert calls == ["repair", "correction", "orphan"]
    out = capsys.readouterr()
    assert "live: ledger repair error OperationalError: database is locked" in out.out + out.err
    assert "live: no-contest correction error OperationalError: disk I/O error" in out.out + out.err


# --- warm after lost ---
# After a match lost to a Rocket League exit (game_exited), the next Rocket League run reads as the menus to the
# overlay (not the dead match's "live"), so the warm debrief host starts there as in a normal run. A rejoin to the same
# match (an event of its MatchGuid) brings its phase back; a warm host never starts mid-match.
def _cut_stream(support, guid):
    """scripted_stream for `guid`, cut before MatchEnded (mid-match)."""
    out = []
    for now_s, ev in support.scripted_stream(guid):
        if ev["Event"] == "MatchEnded":
            break
        out.append((now_s, ev))
    return out


def _lost_client(support, tmp_path):
    """A client whose match A was lost (game_exited); the socket of the next Rocket League run is up."""
    up = [True]
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db")
    client.rl_running = lambda: up[0]
    client._set_connected(True)
    events = _cut_stream(support, GUID_A)
    for now_s, ev in events:
        client._handle(ev, now_s)
    assert client.overlay_phase() == "live"  # mid-match
    client._set_connected(False)
    up[0] = False
    client.link_down()  # Rocket League gone: lost (game_exited)
    assert client._lost_done.get(GUID_A) == "game_exited"
    up[0] = True
    client._set_connected(True)  # the next Rocket League run connects
    return client, events


def test_next_run_after_a_match_that_ended_reads_as_the_menus(tmp_path, support):
    """Rocket League closed on the post-match screen; a link that only dropped keeps that screen's phase."""
    up = [True]
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db")
    client.rl_running = lambda: up[0]
    client._set_connected(True)
    for now_s, ev in support.scripted_stream(GUID_A):
        client._handle(ev, now_s)
        if ev["Event"] == "MatchEnded":
            break
    client._set_connected(False)
    client.link_down()
    client._set_connected(True)
    assert client.overlay_phase() == "ended"
    client._set_connected(False)
    up[0] = False
    client.link_down()
    up[0] = True
    client._set_connected(True)
    assert client.overlay_phase() == "menu"


@pytest.mark.parametrize("destroyed", [True, False], ids=["forfeit", "owner-quit"])
def test_the_owners_leave_reads_as_the_match_until_its_end_is_decided(tmp_path, support, destroyed):
    """Rocket League's forfeit teardown sends the owner's PlayerLeft just before MatchDestroyed: the overlay sees no
    end before the end message is on its queue. With no MatchDestroyed the leave itself is the end."""
    ov = SimpleNamespace(q=queue.Queue())
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db", overlay=ov)
    client.rl_running = lambda: True
    client._set_connected(True)
    _play(client, _cut_stream(support, GUID_A))
    client._handle({"Event": "PlayerLeft", "Data": {
        "MatchGuid": GUID_A, "PrimaryId": support.SCRIPTED_OWNER["PrimaryId"]}}, 24.0)
    assert client.overlay_phase() == "live"
    if destroyed:
        client._handle({"Event": "MatchDestroyed", "Data": {"MatchGuid": GUID_A}}, 24.0)
        assert client.overlay_phase() == "menu"
    else:
        client._handle(None, 24.5 + live.TEARDOWN_LEAVE_S)
        assert client.overlay_phase() == "ended"
    assert [msg[0] for msg in ov.q.queue if msg[0] == "ended"] == ["ended"] * destroyed


def test_disconnected_after_a_lost_match_stays_unknown(tmp_path, support):
    client, _ = _lost_client(support, tmp_path)
    client._set_connected(False)
    assert client.overlay_phase() == "unknown"


def test_rejoin_to_the_lost_match_brings_its_phase_back(tmp_path, support):
    """RL lets the owner rejoin: an event of the lost match's MatchGuid continues it, mid-match again."""
    client, events = _lost_client(support, tmp_path)
    updates = [(t, ev) for t, ev in events if ev["Event"] == "UpdateState"]
    client._handle(updates[-1][1], updates[-1][0] + 60.0)
    assert client.state.match_guid == GUID_A
    assert client.overlay_phase() == "live"


def test_a_new_match_after_the_lost_one_has_its_own_phase(tmp_path, support):
    client, _ = _lost_client(support, tmp_path)
    client._handle({"Event": "MatchCreated", "Data": {"MatchGuid": GUID_B}}, 500.0)
    assert client.state.match_guid == GUID_B
    assert client.overlay_phase() == "countdown"


def test_a_lost_match_refused_by_a_guard_also_reads_as_the_menus(tmp_path, support):
    """RL exits in the countdown (no play after kickoff): no lost row, and still no stale in-match phase."""
    up = [True]
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db")
    client.rl_running = lambda: up[0]
    client._set_connected(True)
    client._handle({"Event": "MatchCreated", "Data": {"MatchGuid": GUID_A}}, 1.0)
    assert client.overlay_phase() == "countdown"
    client._set_connected(False)
    up[0] = False
    client.link_down()
    assert client._lost_done.get(GUID_A) == ""  # refused
    up[0] = True
    client._set_connected(True)
    assert client.overlay_phase() == "menu"


def test_link_drop_with_rocket_league_up_keeps_the_match_phase(tmp_path, support):
    """Only Rocket League's close reads as the menus: a dropped link with it running waits for the match."""
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "r.db")
    client.rl_running = lambda: True
    client._set_connected(True)
    for now_s, ev in _cut_stream(support, GUID_A):
        client._handle(ev, now_s)
    client._set_connected(False)
    client.link_down()
    client._set_connected(True)
    assert client.overlay_phase() == "live"


class _Proc:
    pid = 4242

    def poll(self):
        return None


def _panel(phase_fn):
    """An Overlay with the debrief host start stubbed: records warm starts only."""
    panel = overlay.Overlay.__new__(overlay.Overlay)
    panel.controller = object()
    panel.debrief_proc = None
    panel._debrief_wanted = False
    panel._rl_seen = True
    panel._warm_off = False
    panel._warming = False
    panel._debrief_respawns = 0
    panel.phase_fn = phase_fn
    starts = []

    def start():
        starts.append(panel._warming)
        panel.debrief_proc = _Proc()

    panel._start_debrief = start
    return panel, starts


def test_overlay_warms_the_host_in_the_run_after_a_lost_match(tmp_path, support):
    client, _ = _lost_client(support, tmp_path)
    assert client.overlay_phase() == "menu"
    assert client.overlay_phase() not in overlay.REPORT_HIDDEN_PHASES
    panel, starts = _panel(client.overlay_phase)
    panel._supervise_debrief(panel._phase())
    assert starts == [True]


@pytest.mark.parametrize("phase", sorted(overlay.REPORT_HIDDEN_PHASES))
def test_overlay_never_warms_mid_match(phase):
    panel, starts = _panel(lambda: phase)
    panel._supervise_debrief(panel._phase())
    assert starts == []


# --- orphan text received ---
# Legacy live_events rows can hold naive ISO text in received_at (REAL column). The engine-start orphan scan
# (recover_orphan) must not raise on them and must not let them win the "newest match" pick (SQLite sorts any
# text above every number).
OLD_ISO = "2026-07-05T19:14:22"  # legacy naive ISO text in received_at


def _stream(support, guid):
    """scripted_stream for `guid`, cut before MatchEnded (an open match at 4:37)."""
    out = []
    for now_s, ev in support.scripted_stream(guid):
        if ev["Event"] == "MatchEnded":
            break
        out.append((now_s, ev))
    return out


def _client_orphan_text_received(support, path):
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client.rl_running = lambda: True
    return client


def _open_match(support, path, guid=GUID_A):
    client = _client_orphan_text_received(support, path)
    for now_s, ev in _stream(support, guid):
        client._handle(ev, now_s)
    return client


def _insert(path, guid, received, event="MatchCreated", data=None):
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, ?, ?, ?)",
                    (guid, received, event, json.dumps(data if data is not None else {"MatchGuid": guid}),
                     "stats_api"))
        con.commit()
    finally:
        con.close()


def _types(path):
    con = sqlite3.connect(path)
    try:
        return dict(con.execute("SELECT typeof(received_at), COUNT(*) FROM live_events GROUP BY 1").fetchall())
    finally:
        con.close()


def test_old_iso_text_rows_do_not_win_the_pick(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    _open_match(support, path)
    for k in range(3):  # an older match stored with ISO text: before the fix it sorted above every number
        _insert(path, GUID_B, f"2026-07-05T19:1{k}:22")
    assert _types(path).get("text") == 3
    second = _client_orphan_text_received(support, path)
    second.recover_orphan()
    assert second._orphan is not None and second._orphan.match_guid == GUID_A
    assert isinstance(second._orphan_wall, float) and abs(second._orphan_wall - time.time()) < 600
    assert f"live: match {GUID_A[:8]} was open at the engine start (4:40)" in capsys.readouterr().out


def test_text_rows_inside_the_open_match_are_parsed_or_left_out(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    _open_match(support, path)
    _insert(path, GUID_A, OLD_ISO, "UpdateState", {"MatchGuid": GUID_A, "Game": {"TimeSeconds": 1}})
    _insert(path, GUID_A, "not a date", "UpdateState", {"MatchGuid": GUID_A, "Game": {"TimeSeconds": 2}})
    _insert(path, GUID_A, "2026-13-45T99:99:99", "UpdateState", {"MatchGuid": GUID_A})
    second = _client_orphan_text_received(support, path)
    second.recover_orphan()  # no ValueError from float(text)
    assert second._orphan is not None and second._orphan.match_guid == GUID_A
    # the old ISO row sorts first (its parsed time), so the stored state still ends at the newest numeric row
    assert f"live: match {GUID_A[:8]} was open at the engine start (4:40)" in capsys.readouterr().out


def test_only_old_text_rows_give_no_orphan(tmp_path, support):
    path = tmp_path / "r.db"
    db.connect(path).close()
    for guid in (GUID_B, GUID_C):
        _insert(path, guid, OLD_ISO)
    _insert(path, GUID_C, "garbage")
    client = _client_orphan_text_received(support, path)
    client.recover_orphan()
    assert client._orphan is None


def test_recent_iso_text_is_read_as_local_time(tmp_path, support):
    """A recent naive ISO row counts at its parsed local time: newer than the numeric match, it wins the pick."""
    path = tmp_path / "r.db"
    _open_match(support, path)
    soon = datetime.fromtimestamp(time.time() + 120).strftime("%Y-%m-%dT%H:%M:%S")
    _insert(path, GUID_B, soon)
    con = sqlite3.connect(path)
    try:
        epoch = con.execute(f"SELECT {live._RECEIVED_EPOCH} FROM live_events WHERE match_guid = ?",
                            (GUID_B,)).fetchone()[0]
        assert abs(epoch - db._epoch(soon)) < 1.0
        picked = con.execute(f"SELECT match_guid, MAX({live._RECEIVED_EPOCH}) FROM live_events "
                             "GROUP BY match_guid ORDER BY 2 DESC LIMIT 1").fetchone()[0]
    finally:
        con.close()
    assert picked == GUID_B
    client = _client_orphan_text_received(support, path)
    client.recover_orphan()  # the parsed text row is the newest: B is the match open at the start, no raise
    assert client._orphan is not None and client._orphan.match_guid == GUID_B
    assert abs(client._orphan_wall - db._epoch(soon)) < 1.0


def test_start_scan_error_line_names_the_scan(tmp_path, capsys, support, monkeypatch):
    client = _client_orphan_text_received(support, tmp_path / "r.db")

    def boom():
        raise ValueError("could not convert string to float: 'x'")

    def stop():
        raise _Stop()

    monkeypatch.setattr(client, "recover_orphan", boom)
    monkeypatch.setattr(client, "_session", stop)
    try:
        client._run()
    except _Stop:
        pass
    out = capsys.readouterr()
    text = out.out + out.err
    assert "live: lost start-scan error ValueError: could not convert string to float" in text, text


# --- lost match ---
# A match that ends with no end event (Rocket League closed, the Stats API link dropped, a new match, the owner
# left, the engine restarted) is stored as a lost ledger row with a reason, and the readers show it as a fact.
HOSTILE = "'); DROP TABLE matches;--<script>alert(1)</script>"


def _stream_lost_match(support, guid, *, ended=False, hostile=False):
    """scripted_stream for `guid`; without `ended` cut before MatchEnded (mid-match, score 0-1 at 4:37)."""
    out = []
    for now_s, ev in support.scripted_stream(guid):
        if ev["Event"] == "MatchEnded" and not ended:
            break
        if hostile:
            ev = json.loads(json.dumps(ev).replace('"Opp One"', json.dumps(HOSTILE)))
        out.append((now_s, ev))
    return out


def _client_lost_match(support, path, rl_up=True):
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client.rl_running = lambda: rl_up if not callable(rl_up) else rl_up()
    return client


def _feed(client, events, offset=0.0):
    for now_s, ev in events:
        client._handle(ev, now_s + offset)


def _rows_lost_match(path):
    con = sqlite3.connect(path)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM matches ORDER BY id")]
    finally:
        con.close()


def _new_match(guid):
    return {"Event": "MatchCreated", "Data": {"MatchGuid": guid}}


def test_game_exited_waits_for_the_link_then_stores_the_lost_row(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    up = [True]
    client = _client_lost_match(support, path, rl_up=lambda: up[0])
    _feed(client, _stream_lost_match(support, GUID_A))
    client.link_down()  # the socket closed; Rocket League still runs: wait
    assert _rows_lost_match(path) == []
    out = capsys.readouterr().out
    assert f"live: link lost in match {GUID_A[:8]} at 4:37; waiting for it" in out, out
    up[0] = False
    client.link_down()
    rows = _rows_lost_match(path)
    assert len(rows) == 1, rows
    row = rows[0]
    assert (row["match_guid"], row["outcome"], row["won"], row["end_reason"]) == (GUID_A, "abandoned", None,
                                                                                   "game_exited")
    assert (row["own_score"], row["opp_score"], row["playlist"], row["player_id"]) == (0, 1, 11, support.SCRIPTED_OWNER_ID)
    detail = json.loads(row["end_json"])
    assert detail["clock"] == "4:37" and detail["overtime"] is False and detail["reason"] == "game_exited"
    assert detail["line"] == {"score": 0, "goals": 0, "assists": 0, "saves": 0, "shots": 0}
    assert [(p["name"], p["team"], p["owner"]) for p in detail["roster"]] == [("QuietComet", 0, True),
                                                                              ("Opp One", 1, False)]
    out = capsys.readouterr().out
    assert out.count("live: match lost ") == 1
    assert f"live: match lost {GUID_A[:8]} (game_exited): 0-1 at 4:37, playlist 11" in out, out
    client.link_down()  # once only
    assert len(_rows_lost_match(path)) == 1 and "live: match lost" not in capsys.readouterr().out


def test_link_lost_then_a_new_match(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    client = _client_lost_match(support, path)
    _feed(client, _stream_lost_match(support, GUID_A))
    client.link_down()
    _feed(client, [(100.0, _new_match(GUID_B))])
    rows = _rows_lost_match(path)
    assert [(r["match_guid"], r["end_reason"]) for r in rows] == [(GUID_A, "link_lost")], rows
    assert client.state.match_guid == GUID_B
    assert f"live: match lost {GUID_A[:8]} (link_lost)" in capsys.readouterr().out


def test_superseded_and_owner_left(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    client = _client_lost_match(support, path)
    _feed(client, _stream_lost_match(support, GUID_A))
    _feed(client, [(100.0, _new_match(GUID_B))])  # link up: a new MatchGuid while A is open
    _feed(client, [(t + 200.0, ev) for t, ev in _stream_lost_match(support, GUID_B)])
    owner_left = {"Event": "PlayerLeft", "Data": {"MatchGuid": GUID_B, "PrimaryId": support.SCRIPTED_OWNER["PrimaryId"]}}
    guid_c = "C" * 32
    _feed(client, [(300.0, owner_left), (301.0, _new_match(guid_c))])
    reasons = [(r["match_guid"], r["end_reason"]) for r in _rows_lost_match(path)]
    assert reasons == [(GUID_A, "superseded"), (GUID_B, "owner_left")], reasons
    out = capsys.readouterr().out
    assert "(superseded)" in out and "(owner_left)" in out


def test_reconnect_to_the_same_match_continues_it(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    client = _client_lost_match(support, path)
    events = _stream_lost_match(support, GUID_A, ended=True)
    _feed(client, events[:30])
    client.link_down()
    _feed(client, events[30:])
    rows = _rows_lost_match(path)
    assert [(r["outcome"], r["end_reason"]) for r in rows] == [("loss", None)], rows
    assert "live: match lost" not in capsys.readouterr().out


def test_late_normal_end_replaces_the_lost_row(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    up = [False]
    client = _client_lost_match(support, path, rl_up=lambda: up[0])
    events = _stream_lost_match(support, GUID_A, ended=True)
    _feed(client, events[:-1])
    client.link_down()  # RL gone: lost
    assert [r["end_reason"] for r in _rows_lost_match(path)] == ["game_exited"]
    up[0] = True
    _feed(client, events[-1:], offset=50.0)  # RL back, the owner rejoined; the match ends normally
    rows = _rows_lost_match(path)
    assert len(rows) == 1, rows
    assert (rows[0]["outcome"], rows[0]["won"], rows[0]["end_reason"], rows[0]["end_json"]) == ("loss", 0, None, None)
    assert (f"live: match {GUID_A[:8]} ended normally after its lost mark (game_exited): the normal row replaces it"
            in capsys.readouterr().out)


def test_late_normal_end_in_a_later_engine(tmp_path, capsys, support):
    """The lost row came from an earlier engine process; this engine sees the match end: the normal row wins."""
    path = tmp_path / "r.db"
    first = _client_lost_match(support, path, rl_up=False)
    events = _stream_lost_match(support, GUID_A, ended=True)
    _feed(first, events[:-1])
    first.link_down()
    second = _client_lost_match(support, path)
    second.recover_orphan()  # the row exists: no orphan
    assert second._orphan is None
    _feed(second, events)
    rows = _rows_lost_match(path)
    assert [(r["outcome"], r["end_reason"]) for r in rows] == [("loss", None)], rows
    assert "ended normally after its lost mark (game_exited)" in capsys.readouterr().out


def test_engine_restart_lost_on_another_match(tmp_path, capsys, support):
    path = tmp_path / "r.db"
    first = _client_lost_match(support, path)
    _feed(first, _stream_lost_match(support, GUID_A))
    first.shutdown()
    assert f"live: match {GUID_A[:8]} open at shutdown; the next start decides" in capsys.readouterr().out
    assert _rows_lost_match(path) == []
    second = _client_lost_match(support, path)
    second.recover_orphan()
    # Rebuilt from the stored rows: UpdateState is stored once per 5 s (live.UPDATE_STORE_GAP_S), the last at 4:40
    assert f"live: match {GUID_A[:8]} was open at the engine start (4:40)" in capsys.readouterr().out
    _feed(second, [(1000.0, _new_match(GUID_B))])
    rows = _rows_lost_match(path)
    assert [(r["match_guid"], r["end_reason"], r["own_score"], r["opp_score"]) for r in rows] == [
        (GUID_A, "engine_restart", 0, 1)], rows
    assert json.loads(rows[0]["end_json"])["clock"] == "4:40"
    assert f"live: match lost {GUID_A[:8]} (engine_restart)" in capsys.readouterr().out


def test_engine_restart_lost_when_rocket_league_is_gone(tmp_path, support):
    path = tmp_path / "r.db"
    _feed(_client_lost_match(support, path), _stream_lost_match(support, GUID_A))
    second = _client_lost_match(support, path, rl_up=False)
    second.recover_orphan()
    second.link_down()  # the first connect failed and Rocket League is not running
    assert [r["end_reason"] for r in _rows_lost_match(path)] == ["engine_restart"]


def test_engine_restart_mid_match_continues(tmp_path, capsys, support):
    """The engine restarted while the match ran on: its own MatchGuid continues it with the stored state, and the
    end event gives the normal row (the rebuilt score, not a fresh 0-0)."""
    path = tmp_path / "r.db"
    events = _stream_lost_match(support, GUID_A, ended=True)
    _feed(_client_lost_match(support, path), events[:-1])
    second = _client_lost_match(support, path)
    second.recover_orphan()
    _feed(second, events[-1:], offset=5000.0)  # only MatchEnded reaches the new engine
    rows = _rows_lost_match(path)
    assert [(r["outcome"], r["own_score"], r["opp_score"], r["end_reason"]) for r in rows] == [
        ("loss", 0, 1, None)], rows
    out = capsys.readouterr().out
    assert f"live: match {GUID_A[:8]} continues after the engine start" in out and "match lost" not in out


def test_engine_start_ignores_ended_and_old_matches(tmp_path, support, monkeypatch):
    path = tmp_path / "r.db"
    _feed(_client_lost_match(support, path), _stream_lost_match(support, GUID_A, ended=True))  # a normal row
    second = _client_lost_match(support, path)
    second.recover_orphan()
    assert second._orphan is None
    path2 = tmp_path / "old.db"
    _feed(_client_lost_match(support, path2), _stream_lost_match(support, GUID_B))
    monkeypatch.setattr(live, "ORPHAN_LOOKBACK_S", -60)  # every stored event is older than the window
    third = _client_lost_match(support, path2)
    third.recover_orphan()
    assert third._orphan is None


@pytest.mark.parametrize("case, why", [
    ("countdown", "no play after kickoff"),
    ("no_owner", "owner not seen"),
    ("freeplay", "free play"),
    ("row", "a row exists"),
])
def test_guards_refuse_with_a_logged_reason(tmp_path, capsys, support, case, why):
    path = tmp_path / "r.db"
    client = _client_lost_match(support, path)
    events = _stream_lost_match(support, GUID_A)
    if case == "countdown":
        events = [(t, ev) for t, ev in events if t < 3.0 and ev["Event"] != "RoundStarted"]
        events = [(t, json.loads(json.dumps(ev).replace('"TimeSeconds": 299', '"TimeSeconds": 300')
                                 .replace('"TimeSeconds": 298', '"TimeSeconds": 300'))) for t, ev in events]
    elif case == "no_owner":
        events = [(t, ev) for t, ev in events if ev["Event"] != "UpdateState"]
        client.state.kicked_off = True
    elif case == "freeplay":
        events = [(t, json.loads(json.dumps(ev).replace('"PlaylistId": 11', '"PlaylistId": 9'))) for t, ev in events]
    _feed(client, events)
    if case == "row":
        con = db.connect(path)
        db.insert_match(con, GUID_A, "2026-11-16T10:00:00+00:00", "1v1", 11, 1, 0, 1, "win", "x", None)
        con.commit()
        con.close()
    _feed(client, [(100.0, _new_match(GUID_B))])
    rows = _rows_lost_match(path)
    assert all(r["end_reason"] is None for r in rows), rows
    out = capsys.readouterr().out
    assert f"live: match {GUID_A[:8]} not stored as lost (superseded): {why}" in out, out


def test_guard_no_match_guid(capsys, tmp_path, support):
    client = _client_lost_match(support, tmp_path / "r.db")
    client._lost_row(live.LiveState(owner_ids=[support.SCRIPTED_OWNER_ID]), "game_exited", None)
    assert "live: match - not stored as lost (game_exited): no match guid" in capsys.readouterr().out
    assert client._pending == []


def test_hostile_roster_names_are_stored_as_data(tmp_path, support):
    path = tmp_path / "r.db"
    client = _client_lost_match(support, path, rl_up=False)
    _feed(client, _stream_lost_match(support, GUID_A, hostile=True))
    client.link_down()
    rows = _rows_lost_match(path)
    assert len(rows) == 1
    names = [p["name"] for p in json.loads(rows[0]["end_json"])["roster"]]
    assert names == ["QuietComet", HOSTILE]
    lost = matches.lost_matches(sqlite3.connect(path))
    assert [p["name"] for p in lost[0]["roster"]] == ["QuietComet", HOSTILE]


def test_step_adds_the_columns_to_an_old_ledger(tmp_path):
    path = tmp_path / "v2.db"
    con = db.connect(path)
    con.execute("ALTER TABLE matches DROP COLUMN end_reason")
    con.execute("ALTER TABLE matches DROP COLUMN end_json")
    con.execute("PRAGMA user_version = 3")  # Step 4 adds the columns (step 5 follows)
    con.commit()
    con.close()
    con = db.connect(path, backup_dir=tmp_path / "bk")
    cols = {r[1] for r in con.execute("PRAGMA table_info(matches)")}
    assert {"end_reason", "end_json"} <= cols and db.schema_version(con) == db.SCHEMA_VERSION
    names = [s.name for s in db.MIGRATIONS]
    assert "match end reason" in names


def test_lost_rows_never_replace_a_normal_row(tmp_path):
    con = db.connect(tmp_path / "r.db")
    db.insert_match(con, GUID_A, "2026-11-16T10:00:00+00:00", "3v3", 13, 2, 1, 1, "win", "x", None)
    db.insert_match(con, GUID_A, "2026-11-16T10:05:00+00:00", "3v3", 13, 0, 0, None, "abandoned", "x", None,
                    "game_exited", "{}")
    assert con.execute("SELECT outcome, end_reason FROM matches").fetchall() == [("win", None)]


# ---------- readers ----------

def _ledger(path, *, with_lost=True, with_win=True):
    """A run 10:00-11:00 local with a counted live-only win at 10:20 and a lost match at 10:40."""
    con = db.connect(path)
    base = datetime(2026, 11, 16, 10, 0).astimezone()
    stamp = lambda m: (base + timedelta(minutes=m)).astimezone(timezone.utc).isoformat(timespec="seconds")  # noqa: E731
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (stamp(0), stamp(60)))
    if with_win:
        db.insert_match(con, GUID_B, stamp(20), "3v3", 13, 3, 1, 1, "win", "x", None)
    if with_lost:
        detail = {"reason": "game_exited", "clock": "2:41", "overtime": False,
                  "line": {"score": 120, "goals": 1, "assists": 0, "saves": 2, "shots": 3},
                  "roster": [{"name": HOSTILE, "team": 1, "owner": False}]}
        db.insert_match(con, GUID_A, stamp(40), "3v3", 13, 1, 2, None, "abandoned", "x", None, "game_exited",
                        json.dumps(detail))
    con.commit()
    return con


LOST_LINE = "Live stats not read to the end: Rocket League closed at 2:41"


def test_lost_text():
    # Plain words that say the live stats of the match were not read to the end; no defeat word
    # ("Match lost"), no blame, no jargon ("Stats API", "link")
    assert matches.lost_text("game_exited", "2:41") == LOST_LINE
    assert matches.lost_text("link_lost", None) == "Live stats not read to the end: the game stopped sending them"
    for reason in (*matches.LOST_WORDS, None, "unknown"):
        text = matches.lost_text(reason, "1:00")
        assert text.startswith("Live stats not read to the end: ") and text.endswith(" at 1:00"), text
        assert not any(w in text.lower() for w in ("match lost", "api", "link", "event", "you left")), text


def test_matches_list_shows_the_lost_row_outside_the_counts(tmp_path):
    con = _ledger(tmp_path / "r.db")
    out = matches.match_list(con, tmp_path / "reports")
    rows = [r for s in out["sessions"] for r in s["rows"]]
    lost = [r for r in rows if r.get("lost")]
    assert len(lost) == 1, rows
    row = lost[0]
    assert (row["result"], row["won"], row["n"], row["lost_reason"], row["lost_text"], row["note"]) == (
        "Abandoned", None, None, "game_exited", LOST_LINE, LOST_LINE)
    assert row["lost_clock"] == "2:41" and row["lost_line"]["saves"] == 2 and "gsa" not in row
    assert row["score"] == "1-2" and row["mode"] == "3v3"
    session = out["sessions"][0]
    assert (session["wins"], session["losses"]) == (1, 0)
    assert [r["n"] for r in rows if not r.get("lost")] == [1]


def test_home_latest_is_the_lost_match(tmp_path):
    con = _ledger(tmp_path / "r.db")
    m = matches.latest_live(con)
    assert m["lost"] is True and m["note"] == LOST_LINE
    card = matches.live_fields(m, tmp_path / "reports")
    assert card["lost"] is True and card["result"] == "Abandoned" and card["lost_reason"] == "game_exited"


def test_session_detail_carries_the_lost_card(tmp_path):
    con = _ledger(tmp_path / "r.db")
    sid = con.execute("SELECT id FROM rl_sessions").fetchone()[0]
    out = app.session_detail(con, sid, tmp_path / "reports")
    assert out["ok"] and (out["matches"], out["wins"], out["losses"], out["lost"]) == (1, 1, 0, 1), out
    lost = [c for c in out["cards"] if c.get("lost")]
    assert len(lost) == 1 and lost[0]["counted"] is False and lost[0]["lost_text"] == LOST_LINE
    listed = app.session_list(con)["sessions"][0]
    assert (listed["matches"], listed["wins"], listed["losses"]) == (1, 1, 0)


def test_lost_match_stays_out_of_progress(tmp_path):
    con = _ledger(tmp_path / "r.db")
    rows = progress._rows(con, 13, None)
    assert [r.get("won") for r in rows] == [True], rows


def test_readers_on_a_database_without_the_columns(tmp_path):
    con = sqlite3.connect(tmp_path / "old.db")
    con.execute("CREATE TABLE matches (id INTEGER PRIMARY KEY, match_guid TEXT, ended_at TEXT, playlist INTEGER, "
                "own_score INTEGER, opp_score INTEGER, won INTEGER, outcome TEXT, game_id INTEGER, mode TEXT)")
    con.execute("CREATE TABLE games (id INTEGER PRIMARY KEY, match_guid TEXT)")
    assert matches.lost_matches(con) == []


# --- the ledger keeps each live match's start (schema step 16) -----------------------------------------------------

def _ledger_cols(con):
    return [r[1] for r in con.execute("PRAGMA table_info(matches)")]


def _v15_ledger(path, monkeypatch):
    """A database a build at schema v15 wrote: two ledger rows (one lost, one normal), no started_at column."""
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:15])
        m.setattr(db, "SCHEMA_VERSION", 15)
        con = db.connect(path, backup_dir=path.parent / "bk-build")
        try:
            assert db.schema_version(con) == 15 and "started_at" not in _ledger_cols(con)
            con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
                        "coach_version, player_id, end_reason, end_json) VALUES "
                        "('KEPT', '2026-12-01T20:00:00+00:00', 'online', 11, 2, 1, 1, 'win', 'v', 'Epic:a', NULL, NULL), "
                        "('LOST', '2026-12-01T20:10:00+00:00', 'online', 11, 0, 0, NULL, 'abandoned', 'v', 'Epic:a', "
                        "'game_exited', '{}')")
            con.commit()
            rows = con.execute("SELECT * FROM matches ORDER BY match_guid").fetchall()
        finally:
            con.close()
    return rows


def test_a_new_database_has_the_start_column_and_a_written_start_reads_back(tmp_path):
    con = db.connect(tmp_path / "fresh.db")
    try:
        assert db.SCHEMA_VERSION == 16 and db.schema_version(con) == 16
        cols = {r[1]: r for r in con.execute("PRAGMA table_info(matches)")}
        assert cols["started_at"][2] == "TEXT" and cols["started_at"][3] == 0 and cols["started_at"][4] is None
        start = "2026-12-14T19:52:10.123456+00:00"
        db.insert_match(con, "S1", "2026-12-14T19:58:40+00:00", "online", 11, 3, 1, 1, "win", "v", "Epic:a",
                        None, None, start)
        db.insert_match(con, "N1", "2026-12-14T20:08:40+00:00", "online", 11, 1, 2, 0, "loss", "v", "Epic:a")
        # A lost row with its start, then the normal row that brings none: the replace keeps the stored start.
        db.insert_match(con, "L1", "2026-12-14T20:20:00+00:00", "online", 11, 0, 0, None, "abandoned", "v",
                        "Epic:a", "game_exited", "{}", start)
        db.insert_match(con, "L1", "2026-12-14T20:21:00+00:00", "online", 11, 2, 0, 1, "win", "v", "Epic:a")
        got = dict(con.execute("SELECT match_guid, started_at FROM matches").fetchall())
        assert got == {"S1": start, "N1": None, "L1": start}
        assert con.execute("SELECT outcome, end_reason FROM matches WHERE match_guid = 'L1'").fetchone() == ("win", None)
    finally:
        con.close()


def test_a_v15_database_gets_the_start_column_on_connect_with_rows_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "backpost.db"
    before = _v15_ledger(path, monkeypatch)
    backups = tmp_path / "bk"
    con = db.connect(path, backup_dir=backups)
    try:
        assert db.schema_version(con) == 16
        cols = _ledger_cols(con)
        assert cols[-1] == "started_at"
        after = con.execute("SELECT * FROM matches ORDER BY match_guid").fetchall()
        assert [row[:-1] for row in after] == before and [row[-1] for row in after] == [None, None]
    finally:
        con.close()
    assert [p.name.rsplit("-", 2)[0] for p in backups.glob(f"{db.SCHEMA_BACKUP_PREFIX}*")] == ["pre-schema-v15-v16"]
    copy = db.connect_readonly(next(backups.glob(f"{db.SCHEMA_BACKUP_PREFIX}*")) / "backpost.db")
    try:
        assert db.schema_version(copy) == 15 and "started_at" not in _ledger_cols(copy)
    finally:
        copy.close()


def test_the_start_step_reruns_safely_and_a_v15_build_refuses_the_v16_file(tmp_path, monkeypatch):
    path = tmp_path / "backpost.db"
    con = db.connect(path)
    try:
        step = db.MIGRATIONS[15]
        assert (step.version, step.name) == (16, "match start")
        ctx = db.MigrationContext(str(path), backup_dir=tmp_path / "bk")
        step.apply(con, ctx)
        step.apply(con, ctx)
        assert _ledger_cols(con).count("started_at") == 1
    finally:
        con.close()
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:15])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 15)
    with pytest.raises(db.SchemaNewer):
        db.connect(path, backup_dir=tmp_path / "bk-v15")
