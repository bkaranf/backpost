"""Tests of the season history."""
from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from backpost import db, opener, progress, psynet, replay_fetch


# --- season history ---
# the season as far as the authoritative sources reach.
#
# (a) every PsyNet match-history entry is kept in full with the owner's MMR before and after (db psynet_matches, schema
# step 7; backpost/psynet.py store_history, called by the replay fetch after each listing);
# (c) the Progress rank line joins the mmr snapshots, the listed matches' MMR and the Launch.log queue readings
# (progress._readings), one step per match;
# (d) "All time" starts at the first stored match of any source, and the page names that date ("since 14 Mar 2025").
OWNER_HEX = "0123456789abcdef" * 2  # a fake id (no real Epic id in code)
OWNER = f"Epic:{OWNER_HEX}"
OTHER = "Epic|" + "deadbeef" * 4 + "|0"
NOW = datetime(2026, 11, 16, 22, 0, tzinfo=timezone.utc)


def _match(guid, start, playlist=11, mu=55.6200, prev_mu=55.1400, owner_team=0, winner=0, abandoned=False,
           no_contest=False, valid=True, owner_id=f"Epic|{OWNER_HEX}|0", seconds=300.0):
    def player(pid, team, mu_, prev_):
        return {"PlayerID": pid, "PlayerName": "x", "LastTeam": team, "bAbandoned": abandoned and pid == owner_id,
                "Score": 500, "Goals": 1, "Skills": {"Mu": mu_, "Sigma": 2.5, "Tier": 17, "Division": 1,
                                                     "PrevMu": prev_, "PrevSigma": 2.5, "PrevTier": 17,
                                                     "PrevDivision": 0, "bValid": valid}}
    return {"MatchGUID": guid, "RecordStartTimestamp": int(start.timestamp()), "Playlist": playlist,
            "SecondsPlayed": seconds, "WinningTeam": winner, "Team0Score": 3, "Team1Score": 2, "bNoContest": no_contest,
            "bForfeit": False, "Players": [player(owner_id, owner_team, mu, prev_mu), player(OTHER, 1 - owner_team, 60.0, 61.0)]}


def _entry(match):
    return {"guid": match["MatchGUID"], "replay_url": "https://example.invalid/r?sig=secret",
            "start": match["RecordStartTimestamp"], "playlist": match["Playlist"], "player_name": "me", "match": match}


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


# ---- (a) storage ----------------------------------------------------------------------------------------------------

def test_schema_step_7_adds_psynet_matches(tmp_path, con):
    assert db.MIGRATIONS[6].version == 7 and db.MIGRATIONS[6].name == "psynet matches"  # steps 8-10
    cols = {r[1] for r in con.execute("PRAGMA table_info(psynet_matches)")}
    assert {"match_key", "account_id", "playlist", "started_at", "mu", "prev_mu", "tier", "prev_tier", "mmr",
            "prev_mmr", "won", "entry", "first_seen", "last_seen"} <= cols
    # a v6 database gets the table on connect, its rows untouched
    old = tmp_path / "v6.db"
    raw = db.connect(old)
    raw.execute("INSERT INTO mmr (playlist, value, entered_at, source) VALUES (11, 1300, '2026-10-11T00:00:00+00:00', 'psynet')")
    raw.execute("DROP TABLE psynet_matches")
    raw.execute("PRAGMA user_version = 6")
    raw.commit()
    raw.close()
    again = db.connect(old, backup_dir=tmp_path / "bk")
    try:
        assert db.schema_version(again) == db.SCHEMA_VERSION
        assert again.execute("SELECT COUNT(*) FROM psynet_matches").fetchone()[0] == 0
        assert again.execute("SELECT value FROM mmr").fetchall() == [(1300,)]
    finally:
        again.close()


def test_history_row_reads_the_owner_skills():
    start = datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc)
    m = _match("AB12CD34-0000-0000-0000-000000000001", start)
    for account in (OWNER, OWNER_HEX, f"Epic|{OWNER_HEX}|0", OWNER.upper().replace("EPIC", "Epic")):
        row = psynet.history_row(_entry(m), account)
        assert row["match_key"] == "AB12CD34000000000000000000000001" and row["account_id"] == OWNER
        assert (row["mmr"], row["prev_mmr"], row["mu"], row["prev_mu"]) == (1212, 1203, 55.62, 55.14)
        assert (row["tier"], row["prev_tier"], row["division"], row["prev_division"]) == (17, 17, 1, 0)
        assert (row["playlist"], row["started_at"], row["won"], row["team"]) == (11, "2026-07-13T19:15:00+00:00", 1, 0)
        assert json.loads(row["entry"]) == m and "sig=secret" not in row["entry"], "the signed ReplayUrl is not kept"
    lost = psynet.history_row(_entry(_match("A1", start, owner_team=1)), OWNER)
    assert lost["won"] == 0
    stranger = psynet.history_row(_entry(_match("A2", start)), "Epic:0000")
    assert stranger["mu"] is None and stranger["mmr"] is None and stranger["won"] is None
    invalid = psynet.history_row(_entry(_match("A3", start, valid=False)), OWNER)
    assert invalid["mu"] == 55.62 and invalid["mmr"] is None, "bValid false: no MMR point"
    assert psynet.history_row({"guid": "A4", "start": 1}, OWNER) is None, "a replica entry without the Match object"


def test_store_history_upserts_on_the_match_guid(con, monkeypatch):
    start = datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc)
    stamps = iter(["2026-07-13T20:00:00+00:00", "2026-07-14T01:00:00+00:00"])
    from backpost import timeutil
    monkeypatch.setattr(timeutil, "now_iso", lambda: next(stamps))
    entries = [_entry(_match("AB12CD34000000000000000000000001", start)),
               _entry(_match("AB12CD34000000000000000000000002", start - timedelta(minutes=8),
                             mu=55.1400, prev_mu=54.6800))]
    assert psynet.store_history(con, entries, OWNER) == 2
    # the same listing again (dashes, a newer Mu): the same rows, updated; first_seen stays
    entries[0]["match"]["MatchGUID"] = entries[0]["guid"] = "AB12CD34-0000-0000-0000-000000000001"
    entries[0]["match"]["Players"][0]["Skills"]["Mu"] = 62.5
    assert psynet.store_history(con, entries, OWNER) == 2
    rows = con.execute("SELECT match_key, mmr, prev_mmr, first_seen, last_seen FROM psynet_matches "
                       "ORDER BY started_at").fetchall()
    t1, t2 = "2026-07-13T20:00:00+00:00", "2026-07-14T01:00:00+00:00"
    assert rows == [("AB12CD34000000000000000000000002", 1203, 1194, t1, t2),
                    ("AB12CD34000000000000000000000001", 1350, 1203, t1, t2)]


def test_store_history_never_raises(tmp_path, capsys):
    bare = sqlite3.connect(tmp_path / "bare.db")  # no psynet_matches table
    try:
        start = datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc)
        assert psynet.store_history(bare, [_entry(_match("H1", start))], OWNER) == 0
        assert psynet.store_history(bare, None, OWNER) == 0
    finally:
        bare.close()
    assert "match history store" in capsys.readouterr().out


def test_match_history_keeps_the_match_object(monkeypatch):
    """The PsyNet listing parse hands the whole Match on (store_history needs Players and Skills)."""
    m = _match("H2", datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc))

    class FakeRpc:
        def __init__(self, *a, **k):
            pass

        def request(self, service, body):
            return {"Matches": [{"ReplayUrl": "u", "Match": m}]} if service.startswith("Matches/") else {"Skills": []}

        def close(self):
            pass
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    monkeypatch.setattr(psynet, "version", lambda override=None: (psynet.GAME_VERSION, ""))
    monkeypatch.setattr(psynet, "auth_player", lambda *a, **k: {"PerConURLv2": "wss://x", "VerifiedPlayerName": "me"})
    monkeypatch.setattr(psynet, "Rpc", FakeRpc)
    got = psynet.match_history(OWNER_HEX, "tok", "me", skills=[])
    assert got == [{"guid": "H2", "replay_url": "u", "start": m["RecordStartTimestamp"], "playlist": 11,
                    "player_name": "me", "match": m}]


def test_replay_fetch_stores_each_listing(tmp_path, monkeypatch):
    """The fetch after Rocket League closes stores the listing it got (no change to when it runs)."""
    import socket
    from backpost import playback

    def no_network(*a, **k):
        raise AssertionError("the test must stay offline")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(replay_fetch, "_get", no_network)
    monkeypatch.setattr(psynet, "rlapi_build", no_network)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("test-build", "test-fs"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
    start = datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc)
    listing = [dict(_entry(_match("AB12CD34000000000000000000000003", start)), replay_url="")]
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: listing)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    cfg = type("Cfg", (), {"player_id": OWNER, "player_ids": [OWNER], "data_dir": str(tmp_path / "fetch-data")})()
    con = db.connect(tmp_path / "backpost.db")
    try:
        f = replay_fetch.ReplayFetcher(cfg, demos, con, log=lambda line: None)
        f.in_match = lambda: False
        assert f.fetch_now() == 0
        assert con.execute("SELECT match_key, account_id, mmr, prev_mmr FROM psynet_matches").fetchall() == [
            ("AB12CD34000000000000000000000003", OWNER, 1212, 1203)]
    finally:
        con.close()
    # the source count of the store_history call left; the stored row above is the behaviour


# ---- (c) the rank line, (d) all time ---------------------------------------------------------------------------------

def _game(con, when, won, guid=None, pid=11, n=[0]):
    n[0] += 1
    return db.insert_game(con, {"path": f"season-{n[0]}.replay", "player_id": OWNER,
                                "played_at": when.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S"),
                                "playlist_id": pid, "team_size": 2, "won": int(won), "own_score": 1, "opp_score": 0,
                                "match_guid": guid})


def _queue(con, when, value, line_no, pid=11):
    con.execute("INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, queued_at, playlists, mmr_raw, "
                "mmr_shown, read_at) VALUES ('k', ?, ?, 'Launch.log', ?, '11', ?, ?, ?)",
                (line_no, pid, when.isoformat(timespec="seconds"), (value - 100) / 20, float(value),
                 when.isoformat(timespec="seconds")))


def _snapshot(con, when, value, tier=17, pid=11, account=OWNER):
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (?, ?, ?, 'psynet', ?, ?)",
                (pid, value, when.isoformat(timespec="seconds"), account, tier))


def test_rank_line_joins_three_sources_one_step_per_match(con):
    t0 = datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)
    for i in range(6):  # games so the page has an owner and is not empty
        _game(con, t0 - timedelta(days=30, minutes=10 * i), i % 2 == 0)
    _snapshot(con, t0 - timedelta(days=20), 1300)  # an older close-fetch reading
    _queue(con, t0 - timedelta(days=2), 1310, 1)  # a queue far from any listed match: kept
    # two listed matches: 1320 -> 1329 at t0, 1329 -> 1338 at t0 + 10 min
    psynet.store_history(con, [_entry(_match("E1", t0, mu=61.45, prev_mu=61.0)),
                               _entry(_match("E2", t0 + timedelta(minutes=10), mu=61.9, prev_mu=61.45))], OWNER)
    _queue(con, t0 - timedelta(minutes=1), 1500, 2)  # a party leader's MMR right before E1: E1's own values stand
    _queue(con, t0 + timedelta(minutes=6), 1329, 3)  # between the two matches: inside the window, dropped
    _snapshot(con, t0 + timedelta(minutes=40), 1338)  # the close fetch after E2: the same value, no new point
    _snapshot(con, t0 + timedelta(minutes=40), 1338, account="Epic:another")  # another account: out
    con.commit()
    readings = progress._readings(con, 11, OWNER)
    assert [v for _, v, _ in readings] == [1300, 1310, 1320, 1329, 1338]
    assert [w for w, _, _ in readings] == sorted(w for w, _, _ in readings)
    rank = progress.progress(con, "2v2", "all", now=NOW)["rank"]
    assert (rank["value"], rank["readings"], rank["first"], rank["delta"]) == (1338, 5, 1300, 38)
    assert rank["label"] and [v for _, v in rank["series"]] == [1300, 1310, 1320, 1329, 1338]
    # No Launch.log card of its own; the rank line above is the page's one MMR
    assert "mmr_log" not in progress.progress(con, "2v2", "all", now=NOW)


def test_listed_matches_count_once_and_start_all_time(con):
    old = datetime(2026, 10, 1, 20, 0, tzinfo=timezone.utc)
    guid_game = "AB12CD34000000000000000000000004"
    for i in range(6):
        _game(con, datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc) + timedelta(minutes=10 * i), True,
              guid=guid_game if i == 0 else None)
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, outcome, won, own_score, opp_score) "
                "VALUES ('F2F2', '2026-11-02T20:00:00+00:00', '2v2', 11, 'abandoned', 0, 0, 0)")
    before = progress.progress(con, "2v2", "all", now=NOW)
    psynet.store_history(con, [
        _entry(_match("F0F0", old, winner=1)),  # only in the listing: a loss, the earliest match of all
        _entry(_match(guid_game, datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc))),  # a replay game: counted once
        _entry(_match("F2F2", datetime(2026, 11, 2, 19, 55, tzinfo=timezone.utc))),  # in the ledger: counted there
        _entry(_match("F3F3", old + timedelta(days=1), abandoned=True)),  # the owner left: counts nowhere
        _entry(_match("F4F4", old + timedelta(days=2), no_contest=True)),  # no contest: no result
        _entry(_match("F5F5", old + timedelta(days=3), playlist=13)),  # 3v3: not on the 2v2 page
    ], OWNER)
    after = progress.progress(con, "2v2", "all", now=NOW)
    assert after["total_games"] == before["total_games"] + 1 and after["with_replay"] == before["with_replay"]
    assert after["record"]["losses"] == before["record"]["losses"] + 1
    assert before["first"] == "2026-11-01" and after["first"] == (old + timedelta(seconds=300)).astimezone().date().isoformat()
    assert progress.progress(con, "3v3", "all", now=NOW)["total_games"] == 1


def test_old_database_reads_without_the_table(tmp_path):
    """A read-only open of a v6 file (no psynet_matches) still answers: no history rows, one warn line."""
    path = tmp_path / "v6.db"
    c = db.connect(path)
    for i in range(6):
        _game(c, datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc) + timedelta(minutes=10 * i), True)
    c.execute("DROP TABLE psynet_matches")
    c.commit()
    try:
        p = progress.progress(c, "2v2", "all", now=NOW)
        assert p["ok"] and p["total_games"] == 6 and p["rank"]["readings"] == 0
    finally:
        c.close()


def test_rank_series_starts_at_its_first_queue(con):
    """The engine side of the card's date: the rank line (it holds the queue readings; the queue card left)
    begins at its own first reading, which can be far later than the range's first match."""
    for i in range(6):
        _game(con, datetime(2025, 3, 14, 20, 0, tzinfo=timezone.utc) + timedelta(days=i), True)
    first_queue = datetime(2026, 10, 8, 0, 30, tzinfo=timezone.utc)
    _queue(con, first_queue, 1300, 1)
    _queue(con, first_queue + timedelta(days=5), 1356, 2)
    con.commit()
    p = progress.progress(con, "2v2", "all", now=NOW)
    assert p["first"] == datetime(2025, 3, 14, 20, 0, tzinfo=timezone.utc).astimezone().date().isoformat()
    assert p["rank"]["series"][0][0] == int(first_queue.timestamp() * 1000)
    assert p["rank"]["since"] == first_queue.astimezone().date().isoformat()
