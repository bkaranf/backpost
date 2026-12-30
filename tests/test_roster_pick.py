"""The "Your account" pick list (backpost/roster.py), the retry of replays skipped as "not my account" after
the accounts change (backpost/watcher.py _retry_account_skips) and a session played before the pick. Tmp databases
and folders only; ids are made up."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backpost import app, app_signal, config, db, epic, live, matches, opener, replay, replay_fetch, roster, watcher

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ME = "Epic:00000000000000000000000000000001"
MATE = "Epic:00000000000000000000000000000002"
STEAM = "Steam:76561190000000001"
SIGNED = {"account_id": "00000000000000000000000000000007", "display_name": "SignedName"}


def _db(tmp_path, name="backpost.db"):
    return db.connect(tmp_path / name)


def _live(con, key, at, players):
    for pid, name, team in players:
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                    "VALUES (?, ?, ?, ?, ?)", (key, at, pid, name, team))
    con.commit()


def _small_replay() -> Path:
    return min(FIXTURES.glob("*.replay"), key=lambda p: p.stat().st_size)


def test_candidates_from_the_newest_live_match(tmp_path):
    con = _db(tmp_path)
    _live(con, "OLD", 10.0, [("Epic:00000000000000000000000000000005", "Old", 0)])
    _live(con, "NEW", 20.0, [(ME, "Me", 0), (STEAM, "Rival", 1), ("Epic:00000000000000000000000000000001#1", "Guest", 0)])
    _live(con, "NEW", 21.0, [(ME, "Me renamed", 0)])
    got = roster.candidates(con, None, None)
    assert [(p["id"], p["name"], p["platform"], p["source"]) for p in got] == [
        (ME, "Me renamed", "Epic", roster.LIVE)], got  # Epic ids only; the Steam player is not offered
    # no database, no table rows: an empty list, no error
    assert roster.candidates(None, None, None) == []
    assert roster.candidates(_db(tmp_path, "empty.db"), None, None) == []


def test_signed_in_account_first_and_no_duplicates(tmp_path):
    con = _db(tmp_path)
    signed_id = "Epic:" + SIGNED["account_id"]
    _live(con, "M", 5.0, [(MATE, "Mate", 0), (signed_id, "SameOne", 0)] +
          [(f"Epic:{i:032d}", f"P{i}", 1) for i in range(10, 20)])
    got = roster.candidates(con, None, SIGNED)
    assert got[0] == {"id": signed_id, "name": "SignedName", "platform": "Epic", "source": roster.SIGNED_IN}
    ids = [p["id"] for p in got]
    assert len(ids) == len(set(ids)) == roster.MAX_CANDIDATES and ids.count(signed_id) == 1


# ---- the retry of "not my account" skips

REASON = "none of player_ids on roster: "


def _replays(con):
    return sorted(con.execute("SELECT path, status, reason FROM replays").fetchall())


def test_account_skips_retry_once_per_id_change_and_no_row_is_deleted(tmp_path, capsys):
    folder = tmp_path / "demos"
    folder.mkdir()
    con = _db(tmp_path)
    paths = {}
    for name in ("mine", "other", "game"):
        paths[name] = folder / f"{name}.replay"
        paths[name].write_bytes(b"x")
    db.mark_replay(con, paths["mine"], "skipped", REASON)  # the first start's skip: no account then
    db.mark_replay(con, paths["other"], "skipped", "bot in lobby")
    db.mark_replay(con, paths["game"], "game", None, None)
    con.commit()
    count = con.execute("SELECT COUNT(*) FROM replays").fetchone()[0]

    # first start, no account, no hash: nothing marked, nothing queued
    empty = config.Config(player_ids=[], data_dir=str(tmp_path))
    assert watcher._retry_account_skips(empty, con) == 0
    assert watcher._retry_paths(con) == set()

    # the player picks an account: the account skip is marked once, the others stay as they were
    picked = config.Config(player_ids=[ME], data_dir=str(tmp_path))
    before = {p: (s, r) for p, s, r in _replays(con)}
    capsys.readouterr()
    assert watcher._retry_account_skips(picked, con) == 1
    log = capsys.readouterr().out.splitlines()
    assert log == ["replays: your accounts changed; 1 replays skipped as not yours marked to try again"]
    assert ME not in "\n".join(log)
    after = {p: (s, r) for p, s, r in _replays(con)}
    assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == count, "no row is deleted"
    assert after[str(paths["other"])] == before[str(paths["other"])]
    assert after[str(paths["game"])] == before[str(paths["game"])]
    assert after[str(paths["mine"])] == ("skipped", watcher.ACCOUNT_RETRY_PREFIX + REASON)

    # the startup queue takes the marked file again (and only it)
    known = db.known_paths(con) - watcher._retry_paths(con)
    assert watcher.startup_unknown(folder, known, con) == {str(paths["mine"])}

    # processing it again replaces the row (the pipeline's mark_replay): still no row lost
    db.mark_replay(con, paths["mine"], "skipped", REASON + ME)
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == count

    # the next start with the same ids touches nothing and queues nothing
    snap = _replays(con)
    assert watcher._retry_account_skips(picked, con) == 0
    assert _replays(con) == snap and watcher._retry_paths(con) == set()
    assert watcher.startup_unknown(folder, db.known_paths(con), con) == set()

    # another change marks it again, once
    both = config.Config(player_ids=[MATE, ME], data_dir=str(tmp_path))
    assert watcher._retry_account_skips(both, con) == 1
    assert watcher._retry_account_skips(both, con) == 0
    assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == count


def test_an_account_change_with_nothing_to_retry_logs_no_line(tmp_path, capsys):
    """The first start after an update stores the hash of the accounts; with no replay to mark it writes no
    "0 replays" line. The hash is stored, so the next start does nothing either."""
    con = _db(tmp_path)
    db.mark_replay(con, tmp_path / "game.replay", "game", None, None)
    con.commit()
    picked = config.Config(player_ids=[ME], data_dir=str(tmp_path))
    capsys.readouterr()
    assert watcher._retry_account_skips(picked, con) == 0
    assert "accounts changed" not in capsys.readouterr().out
    assert con.execute("SELECT value FROM meta WHERE key = ?", (watcher.PLAYER_IDS_KEY,)).fetchone() is not None
    assert watcher._retry_account_skips(picked, con) == 0 and capsys.readouterr().out == ""


def test_a_reason_with_an_underscore_like_pattern_is_not_marked(tmp_path):
    """The match is on the exact prefix (substr), never LIKE, where `_` is a wildcard and case is ignored."""
    con = _db(tmp_path)
    db.mark_replay(con, tmp_path / "a.replay", "skipped", "NONE OF PLAYERxIDS ON ROSTER: x")
    db.mark_replay(con, tmp_path / "b.replay", "parsed", REASON)
    con.commit()
    snap = _replays(con)
    assert watcher._retry_account_skips(config.Config(player_ids=[ME], data_dir=str(tmp_path)), con) == 0
    assert _replays(con) == snap


# ---- a session played before the account pick

MINE_GUID = "C" * 32
THEIRS_GUID = "D" * 32
THEIRS_PRIMARY = "Epic|other01|0"  # A made-up account that is not the one picked


def _play_with_no_account(support, path, guid, primary=None):
    """A match played with no account picked: the live client stores its events and writes no ledger row (the
    owner is never seen). `primary` puts another account in the owner's place: a match that is truly not mine."""
    client = live.LiveClient([], path)
    client.rl_running = lambda: True
    owner = support.SCRIPTED_OWNER["PrimaryId"]
    for now_s, ev in support.scripted_stream(guid):
        if primary is not None:
            ev = json.loads(json.dumps(ev).replace(owner, primary))
        client._handle(ev, now_s)


def _closed_run(con, guid):
    """The run Rocket League closed around the match (its close fetch ended signed out: 'analysing')."""
    (ended,), = con.execute("SELECT MIN(received_at) FROM live_events WHERE match_guid = ? AND event = 'MatchEnded'",
                            (guid,)).fetchall()
    end = datetime.fromtimestamp(ended, timezone.utc)
    cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'analysing')",
                      ((end - timedelta(minutes=10)).isoformat(timespec="seconds"),
                       (end + timedelta(seconds=30)).isoformat(timespec="seconds")))
    con.commit()
    return cur.lastrowid


def _state(con, sid):
    return con.execute("SELECT state FROM rl_sessions WHERE id = ?", (sid,)).fetchone()[0]


def test_a_session_played_before_the_account_pick_shows_after_the_pick(tmp_path, support, monkeypatch, capsys):
    """No account picked: the matches are stored, the replay is skipped as not mine, and the run Rocket League
    closed is judged 'empty'. The pick restarts the engine: the ledger repair writes the row with the account, and
    the run is judged again ('ready'), with no ask to open the app: the app stays on its page. Session and
    Home list it with its match, as the Matches list does. A match that is truly another account's stays out."""
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    monkeypatch.setattr(watcher, "_send_failed", {})  # No failed send of an earlier test's run id
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda *a, **k: False)  # Rocket League is closed
    monkeypatch.setattr(epic, "signed_in", lambda: False)  # No Epic sign-in
    signals = []
    monkeypatch.setattr(app_signal, "signal_session", lambda sid, signed_in=True: signals.append(sid) or True)
    path = tmp_path / "backpost.db"
    reports = tmp_path / "reports"

    # Before the pick: another account's match two hours earlier, then mine; neither gets a ledger row
    _play_with_no_account(support, path, THEIRS_GUID, primary=THEIRS_PRIMARY)
    _play_with_no_account(support, path, MINE_GUID)
    con = db.connect(path)
    con.execute("UPDATE live_events SET received_at = received_at - 7200 WHERE match_guid = ?", (THEIRS_GUID,))
    db.mark_replay(con, tmp_path / "mine.replay", "skipped", REASON)
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 0
    theirs, mine = _closed_run(con, THEIRS_GUID), _closed_run(con, MINE_GUID)
    no_account = config.Config(player_ids=[], data_dir=str(tmp_path))
    watcher.advance_sessions(no_account, con)
    assert (_state(con, theirs), _state(con, mine)) == ("empty", "empty")

    # The pick: the engine starts again with the account (the startup retry, then the live client's repair)
    picked = config.Config(player_ids=[support.SCRIPTED_OWNER_ID], data_dir=str(tmp_path))
    assert watcher._retry_account_skips(picked, con) == 1
    capsys.readouterr()
    assert live.LiveClient([support.SCRIPTED_OWNER_ID], path).repair_ledger() == 1  # Mine only
    judged = [ln for ln in capsys.readouterr().out.splitlines() if "judged again" in ln]
    assert judged == [f"live: ledger repair: run {mine} holds a match now; judged again"]
    watcher.advance_sessions(picked, con)
    assert watcher.drain_sessions(timeout=10.0) is True

    # The Matches list shows my match in its session
    listed = matches.match_list(con, reports, picked)["sessions"]
    assert [[r.get("match_guid") for r in s["rows"]] for s in listed if s["session"]] == [[MINE_GUID]]

    # The Session page takes the runs that are not 'empty' (ui/src/shell/controller.ts loadSession), Home the
    # newest of them that holds a counted match (homeRun)
    runs = app.session_list(con, picked)["sessions"]
    session_page = [s for s in runs if s["state"] != "empty"]
    assert [(s["id"], s["state"], s["matches"]) for s in session_page] == [(mine, "ready", 1)]
    assert [s["id"] for s in session_page if s["matches"] != 0][:1] == [mine]
    detail = app.session_detail(con, mine, reports, picked)
    assert (detail["ok"], detail["state"], detail["matches"]) == (True, "ready", 1)
    assert [c["match_guid"] for c in detail["cards"]] == [MINE_GUID]
    assert signals == []  # A run judged again never asks the app to open its Session page

    # The other account's match gets no row; its run stays 'empty' with no match
    assert {g for g, in con.execute("SELECT match_guid FROM matches")} == {MINE_GUID}
    assert _state(con, theirs) == "empty"
    assert [(s["state"], s["matches"]) for s in runs if s["id"] == theirs] == [("empty", 0)]

    # The next start writes nothing and changes no run
    assert live.LiveClient([support.SCRIPTED_OWNER_ID], path).repair_ledger() == 0
    assert (_state(con, theirs), _state(con, mine)) == ("empty", "ready")


def test_a_failed_judge_again_leaves_the_repair_to_the_next_start(tmp_path, support, monkeypatch):
    """Any error while the repair sets a run back (not only a database one) rolls back the new ledger row too and
    leaves no write open on the live connection: the next start writes the row and judges the run again."""
    path = tmp_path / "backpost.db"
    _play_with_no_account(support, path, MINE_GUID)
    con = db.connect(path)
    mine = _closed_run(con, MINE_GUID)
    con.execute("UPDATE rl_sessions SET state = 'empty' WHERE id = ?", (mine,))
    con.commit()
    reopen = live._reopen_empty_runs

    def broken(*_args):
        raise ValueError("unreadable run")
    monkeypatch.setattr(live, "_reopen_empty_runs", broken)
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    with pytest.raises(ValueError):
        client.repair_ledger()
    assert client._db().in_transaction is False
    assert (con.execute("SELECT COUNT(*) FROM matches").fetchone()[0], _state(con, mine)) == (0, "empty")

    monkeypatch.setattr(live, "_reopen_empty_runs", reopen)
    assert live.LiveClient([support.SCRIPTED_OWNER_ID], path).repair_ledger() == 1
    assert _state(con, mine) == "analysing"


def test_the_list_offers_eight_epic_players_and_the_diagnostics_get_every_name_of_the_replay(tmp_path):
    from types import SimpleNamespace
    (tmp_path / "newest.replay").write_bytes(b"read by the fake below")
    ids = ["Steam:1", *(f"Epic:p{i}" for i in range(10)), "Epic:me"]
    info = SimpleNamespace(players=[SimpleNamespace(remote_id=pid, name=f"N{i:02d}", team=0, is_bot=False)
                                    for i, pid in enumerate(ids)])
    me = {"account_id": "me", "display_name": "Me Now"}

    def load(path):
        return info
    assert [p["name"] for p in roster.candidates(None, tmp_path, me, load_info=load)] == [
        "Me Now", *(f"N{i:02d}" for i in range(1, 8))]
    assert [p["name"] for p in roster.replay_players(tmp_path, load, strict=True)] == [f"N{i:02d}" for i in range(12)]
