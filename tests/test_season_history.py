"""Tests of the season history."""
from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from backpost import db, logutil, opener, progress, psynet, replay_fetch
from helpers_replica_switch import NO_FAKE_PSYNET, set_switch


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


@pytest.mark.parametrize("field, value", [
    pytest.param("Players", ["text"], id="player"),
    pytest.param("RecordStartTimestamp", 1e300, id="time"),
    pytest.param("Playlist", 10 ** 30, id="playlist"),  # SQLite refuses it only when the row is written
    pytest.param("MatchGUID", "---", id="dashes"),  # the table refuses an empty key, which would roll every row back
    pytest.param("MatchGUID", "\0bad", id="nul"),  # an empty key too: SQLite's length() stops at the NUL
])
def test_store_history_skips_and_logs_a_malformed_entry(con, capsys, field, value):
    """One entry that PsyNet sent in another shape does not cost the player the other matches of the listing."""
    logutil.reset()
    start = datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc)
    bad = {**_match("bad", start), field: value}
    entries = [_entry(m) for m in (_match("first", start), bad, _match("last", start))]
    assert psynet.store_history(con, entries, OWNER) == 2
    assert [r[0] for r in con.execute("SELECT guid FROM psynet_matches ORDER BY guid")] == ["first", "last"]
    assert "malformed match history entry skipped" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["text", {}, *({"Match": match} for match in ("text", None, [], {}))], ids=str)
def test_match_history_keeps_the_match_object(monkeypatch, capsys, bad):
    """The PsyNet listing parse hands the whole Match on (store_history needs Players and Skills); an item without a
    Match object is skipped and logged, and the listing goes on."""
    logutil.reset()
    m = _match("H2", datetime(2026, 7, 13, 19, 15, tzinfo=timezone.utc))

    class FakeRpc:
        def __init__(self, *a, **k):
            pass

        def request(self, service, body):
            return ({"Matches": [bad, {"ReplayUrl": "u", "Match": m}]}
                    if service.startswith("Matches/") else {"Skills": []})

        def close(self):
            pass
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    monkeypatch.setattr(psynet, "version", lambda override=None: (psynet.GAME_VERSION, ""))
    monkeypatch.setattr(psynet, "auth_player", lambda *a, **k: {"PerConURLv2": "wss://psynet.example/ws", "VerifiedPlayerName": "me"})
    monkeypatch.setattr(psynet, "Rpc", FakeRpc)
    got = psynet.match_history(OWNER_HEX, "tok", "me", skills=[])
    assert got == [{"guid": "H2", "replay_url": "u", "start": m["RecordStartTimestamp"], "playlist": 11,
                    "player_name": "me", "match": m}]
    assert "malformed match history entry skipped" in capsys.readouterr().out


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


def _queue(con, opened, when, value, line_no, pid=11):
    """A queue start in the log of the run of the game that opened at `opened`."""
    con.execute("INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, queued_at, playlists, "
                "mmr_raw, mmr_shown, read_at) VALUES (?, ?, ?, 'Launch.log', ?, ?, '11', ?, ?, ?)",
                (opened.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"), line_no, pid,
                 (when - opened).total_seconds(), when.isoformat(timespec="seconds"), (value - 100) / 20, float(value),
                 when.isoformat(timespec="seconds")))


def _snapshot(con, when, value, tier=17, pid=11, account=OWNER):
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (?, ?, ?, 'psynet', ?, ?)",
                (pid, value, when.isoformat(timespec="seconds"), account, tier))


def test_rank_line_joins_three_sources_one_step_per_match(con):
    t0 = datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)
    for i in range(6):  # games so the page has an owner and is not empty
        _game(con, t0 - timedelta(days=30, minutes=10 * i), i % 2 == 0)
    _snapshot(con, t0 - timedelta(days=20), 1300)  # an older close-fetch reading
    two_days, run = t0 - timedelta(days=2), t0 - timedelta(minutes=5)
    _game(con, two_days + timedelta(minutes=6), True)
    _queue(con, two_days - timedelta(minutes=5), two_days, 1310, 1)  # a queue far from any listed match: kept
    # two listed matches: 1320 -> 1329 at t0, 1329 -> 1338 at t0 + 10 min
    psynet.store_history(con, [_entry(_match("E1", t0, mu=61.45, prev_mu=61.0)),
                               _entry(_match("E2", t0 + timedelta(minutes=10), mu=61.9, prev_mu=61.45))], OWNER)
    _queue(con, run, t0 - timedelta(minutes=1), 1500, 2)  # a party leader's MMR right before E1: E1's own values stand
    _queue(con, run, t0 + timedelta(minutes=6), 1329, 3)  # between the two matches: inside the window, dropped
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
    for when, value in ((first_queue, 1300), (first_queue + timedelta(days=5), 1356)):  # each one leads to a match
        _queue(con, when - timedelta(minutes=5), when, value, 1)
        _game(con, when + timedelta(minutes=8), True)
    con.commit()
    p = progress.progress(con, "2v2", "all", now=NOW)
    assert p["first"] == datetime(2025, 3, 14, 20, 0, tzinfo=timezone.utc).astimezone().date().isoformat()
    assert p["rank"]["series"][0][0] == int(first_queue.timestamp() * 1000)
    assert p["rank"]["since"] == first_queue.astimezone().date().isoformat()


# ---- games counter and fall recording -------------------------------------------------------------------------------

ALT_HEX = "1" * 32
ALT_OWNER = f"Epic:{ALT_HEX}"


def _skill(playlist=11, matches=10, tier=15, division=2, mmr=1200, *, keys="default",
           placement_matches=None, placement_matches_played=None):
    entry = {"playlist": playlist, "mu": (mmr - 100) / 20.0, "tier": tier, "division": division,
             "matches": matches, "mmr": mmr, "placement_matches": placement_matches,
             "placement_matches_played": placement_matches_played}
    if keys == "default":
        entry["keys"] = ["Division", "MatchesPlayed", "Mu", "Playlist", "Tier"]
    elif keys is not None:
        entry["keys"] = keys
    return entry


def _offline_fetcher(tmp_path, monkeypatch, con, *, log=None, psynet_build=None, clock=None, rlapi=None):
    import socket
    from backpost import playback

    def no_network(*a, **k):
        raise AssertionError("the test must stay offline")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(replay_fetch, "_get", no_network)
    monkeypatch.setattr(psynet, "rlapi_build", no_network if rlapi is None else rlapi)
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
    demos = tmp_path / "DemosEpic"
    demos.mkdir(exist_ok=True)
    cfg = type("Cfg", (), {"player_id": OWNER, "player_ids": [OWNER],
                           "data_dir": str(tmp_path / "fetch-data"), "psynet_build": psynet_build})()
    lines = [] if log is None else log
    f = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append, clock=clock or (lambda: 0.0))
    f.in_match = lambda: False
    f.rl_running = lambda: False
    return f, lines


def test_games_counter_transitions_falls_placements_and_readonly(tmp_path):
    """First read, same value, higher value, lower value (fall), placements (0 vs None),
    corrupt meta rows, and read-only connections."""
    db_path = tmp_path / "counter.db"
    con = db.connect(db_path)
    try:
        t1 = "2026-11-10T10:00:00+00:00"
        t2 = "2026-11-10T11:00:00+00:00"
        t3 = "2026-11-10T12:00:00+00:00"
        t4 = "2026-11-10T13:00:00+00:00"
        t5 = "2026-11-10T14:00:00+00:00"

        assert db.games_counter(con, OWNER, 11) is None
        assert db.counter_falls(con) == []

        # First read: writes row, no prev, no fall; 0 placement stays 0.
        assert db.record_games_counter(con, OWNER, 11, 20, t1, placement_matches=10,
                                       placement_matches_played=0) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 20, "ts": t1, "first_ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": 10, "placement_matches_played": 0,
        }
        assert db.counter_falls(con) == []

        # Second read with the same value: keeps first_ts, moves ts; placement absent stays None.
        assert db.record_games_counter(con, OWNER, 11, 20, t2) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 20, "ts": t2, "first_ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": None, "placement_matches_played": None,
        }
        assert db.counter_falls(con) == []

        # Higher value: moves the old pair (20, t2) to prev and resets first_ts; no fall.
        assert db.record_games_counter(con, OWNER, 11, 25, t3, placement_matches=10,
                                       placement_matches_played=10) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 25, "ts": t3, "first_ts": t3, "prev_value": 20, "prev_ts": t2,
            "placement_matches": 10, "placement_matches_played": 10,
        }
        assert db.counter_falls(con) == []

        # Lower value: appends one fall; before_fall_ts is the newest read time stored before it (t3).
        assert db.record_games_counter(con, OWNER, 11, 0, t4, placement_matches=10,
                                       placement_matches_played=0) is True
        assert db.games_counter(con, OWNER, 11) == {
            "value": 0, "ts": t4, "first_ts": t4, "prev_value": 25, "prev_ts": t3,
            "placement_matches": 10, "placement_matches_played": 0,
        }
        assert db.counter_falls(con) == [{
            "account_id": OWNER, "playlist": 11, "before_fall_ts": t3, "fall_ts": t4,
            "before": 25, "after": 0,
        }]

        # Another account has its own counter and fall filter; oldest-first order is kept.
        assert db.record_games_counter(con, ALT_OWNER, 11, 8, t4) is False
        assert db.record_games_counter(con, ALT_OWNER, 11, 2, t5) is True
        assert db.games_counter(con, OWNER, 11)["value"] == 0
        assert len(db.counter_falls(con)) == 2
        assert [f["account_id"] for f in db.counter_falls(con)] == [OWNER, ALT_OWNER]
        assert db.counter_falls(con, account_id=OWNER) == [{
            "account_id": OWNER, "playlist": 11, "before_fall_ts": t3, "fall_ts": t4,
            "before": 25, "after": 0,
        }]
        assert db.counter_falls(con, account_id=ALT_OWNER) == [{
            "account_id": ALT_OWNER, "playlist": 11, "before_fall_ts": t4, "fall_ts": t5,
            "before": 8, "after": 2,
        }]

        # Empty account writes nothing.
        assert db.record_games_counter(con, "", 11, 5, t5) is False
        assert db.record_games_counter(con, None, 11, 5, t5) is False
        con.commit()

        # Both readers work on a read-only connection.
        ro = db.connect_readonly(db_path)
        try:
            assert db.games_counter(ro, OWNER, 11)["value"] == 0
            assert db.games_counter(ro, OWNER, 11)["placement_matches_played"] == 0
            assert len(db.counter_falls(ro)) == 2
            assert len(db.counter_falls(ro, account_id=OWNER)) == 1
        finally:
            ro.close()

        # Broken meta values read as None / [] with no exception.
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (db.GAMES_COUNTER_KEY.format(OWNER, 13), "{not json"))
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (db.GAMES_COUNTER_KEY.format(OWNER, 10), json.dumps({"value": "bad", "ts": t1})))
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (db.COUNTER_FALLS_KEY, "{not a list"))
        con.commit()
        assert db.games_counter(con, OWNER, 13) is None
        assert db.games_counter(con, OWNER, 10) is None
        assert db.counter_falls(con) == []
    finally:
        con.close()


def test_store_rank_counters_guards_accounts_and_falls(tmp_path, monkeypatch, con):
    """Three playlists falling in one read share fall_ts; tier 0 writes counter but no mmr; unchanged rank still
    updates counter; absent MatchesPlayed / absent keys never write or fall; accounts stay separate; faults isolate."""
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    now_wall = ["2026-11-11T10:00:00+00:00"]
    monkeypatch.setattr(replay_fetch, "_wall", lambda: now_wall[0])

    # 1. Seed three ranked playlists (1v1, 2v2, 3v3) plus a non-ranked playlist (27, ignored).
    f._store_rank(con, [
        _skill(10, 30, tier=12, division=1, mmr=1000, placement_matches=10, placement_matches_played=10),
        _skill(11, 40, tier=15, division=2, mmr=1200, placement_matches=10, placement_matches_played=10),
        _skill(13, 50, tier=16, division=0, mmr=1260),
        _skill(27, 15, tier=8, division=0, mmr=800),
    ], OWNER_HEX)
    assert db.games_counter(con, OWNER, 27) is None
    assert db.games_counter(con, OWNER, 11)["value"] == 40
    assert db.games_counter(con, OWNER, 13)["placement_matches"] is None
    assert db.games_counter(con, OWNER, 13)["placement_matches_played"] is None
    assert len(con.execute("SELECT id FROM mmr").fetchall()) == 3

    # 2. Rank unchanged, counter increased -> counter updated, no duplicate mmr row.
    now_wall[0] = "2026-11-11T11:00:00+00:00"
    f._store_rank(con, [_skill(11, 41, tier=15, division=2, mmr=1200)], OWNER_HEX)
    assert db.games_counter(con, OWNER, 11) == {
        "value": 41, "ts": "2026-11-11T11:00:00+00:00",
        "first_ts": "2026-11-11T11:00:00+00:00",
        "prev_value": 40, "prev_ts": "2026-11-11T10:00:00+00:00",
        "placement_matches": None, "placement_matches_played": None,
    }
    assert len(con.execute("SELECT id FROM mmr").fetchall()) == 3

    # 3. Absent MatchesPlayed in keys AND absent keys at all: nothing written, no fall (even with stored > 0).
    now_wall[0] = "2026-11-11T12:00:00+00:00"
    f._store_rank(con, [
        _skill(10, 0, tier=12, division=1, mmr=1000, keys=["Division", "Mu", "Playlist", "Tier"]),
        _skill(11, 0, tier=15, division=2, mmr=1200, keys=None),
    ], OWNER_HEX)
    assert db.games_counter(con, OWNER, 10)["value"] == 30
    assert db.games_counter(con, OWNER, 10)["ts"] == "2026-11-11T10:00:00+00:00"
    assert db.games_counter(con, OWNER, 11)["value"] == 41
    assert db.games_counter(con, OWNER, 11)["ts"] == "2026-11-11T11:00:00+00:00"
    assert db.counter_falls(con) == []

    # 4. Three playlists fall in one read (with tier 0 and out-of-range MMR): 3 falls, same fall_ts, no new mmr row.
    now_wall[0] = "2026-11-11T13:00:00+00:00"
    f._store_rank(con, [
        _skill(10, 0, tier=0, division=0, mmr=980, placement_matches=10, placement_matches_played=0),
        _skill(11, 1, tier=0, division=0, mmr=1180, placement_matches=10, placement_matches_played=1),
        _skill(13, 0, tier=16, division=0, mmr=db.MMR_MAX + 500, placement_matches=10, placement_matches_played=0),
    ], OWNER_HEX)
    falls = db.counter_falls(con)
    assert len(falls) == 3
    assert {e["fall_ts"] for e in falls} == {"2026-11-11T13:00:00+00:00"}
    assert [(e["playlist"], e["before"], e["after"], e["before_fall_ts"]) for e in falls] == [
        (10, 30, 0, "2026-11-11T10:00:00+00:00"),
        (11, 41, 1, "2026-11-11T11:00:00+00:00"),
        (13, 50, 0, "2026-11-11T10:00:00+00:00"),
    ]
    assert db.games_counter(con, OWNER, 10)["placement_matches_played"] == 0
    assert len(con.execute("SELECT id FROM mmr").fetchall()) == 3, "tier 0 and out-of-range mmr write no mmr row"

    # 5. Second account gets its own row, first account unchanged, no fall; empty account writes nothing.
    now_wall[0] = "2026-11-11T14:00:00+00:00"
    f._store_rank(con, [_skill(11, 0, tier=0, division=0, mmr=900)], ALT_HEX)
    assert db.games_counter(con, ALT_OWNER, 11)["value"] == 0
    assert db.games_counter(con, OWNER, 11)["value"] == 1
    assert len(db.counter_falls(con)) == 3
    f._store_rank(con, [_skill(11, 99, tier=15, division=0, mmr=1200)], "")
    assert con.execute("SELECT key FROM meta WHERE key LIKE 'games_counter::%'").fetchall() == []

    # 6. Fault in counter write: mmr row is still stored and one error line is reported.
    now_wall[0] = "2026-11-11T15:00:00+00:00"
    def boom(*a, **k):
        raise RuntimeError("counter disk fault")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "record_games_counter", boom)
        f._store_rank(con, [_skill(11, 2, tier=15, division=3, mmr=1234)], OWNER_HEX)
    assert db.last_rank(con, 11, account_id=OWNER) == (1234, 15, 3)
    counter_err = [x for x in lines if "counter error RuntimeError: counter disk fault" in x]
    assert len(counter_err) == 1, lines

    # 7. Fault in mmr write: counter is still stored and rank error is reported.
    now_wall[0] = "2026-11-11T16:00:00+00:00"
    def mmr_boom(*a, **k):
        raise RuntimeError("mmr fault")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "insert_mmr", mmr_boom)
        f._store_rank(con, [_skill(11, 5, tier=16, division=0, mmr=1299)], OWNER_HEX)
    assert db.games_counter(con, OWNER, 11)["value"] == 5
    assert any("rank error RuntimeError: mmr fault" in x for x in lines), lines


def test_games_counter_and_falls_meet_the_account_in_any_letter_case(tmp_path):
    """Reported fault: a counter stored under one letter case is read, continued and compared under another."""
    old, now, other = "Epic:AB12", "Epic:ab12", "Epic:ab13"
    t1, t2, t3 = (f"2026-11-1{day}T10:00:00+00:00" for day in range(3))
    con = db.connect(tmp_path / "case.db")
    try:
        db.record_games_counter(con, old, 11, 40, t1)
        db.record_games_counter(con, other, 11, 7, t3)
        assert db.games_counter(con, now, 11)["value"] == 40
        db.record_games_counter(con, now, 11, 40, t2)
        for form in (old, now):
            counter = db.games_counter(con, form, 11)
            assert (counter["ts"], counter["first_ts"]) == (t2, t1), form
        assert db.record_games_counter(con, now, 11, 2, t3) is True
        for form in (old, now):
            assert [(f["before"], f["after"]) for f in db.counter_falls(con, form)] == [(40, 2)], form
        assert db.games_counter(con, other, 11)["value"] == 7 and db.counter_falls(con, other) == []
    finally:
        con.close()


@pytest.mark.parametrize("first, second", [("Epic:AB12", "Epic:ab12"), ("Epic:ab12", "Epic:AB12")])
def test_two_letter_cases_in_one_second_record_one_fall(tmp_path, first, second):
    """Reported fault: 40 then 2 in one second under two letter cases. The last write is the counter, so an equal read a
    second later is no second fall; the same holds for two rows an earlier version stored."""
    same, later = "2026-11-10T10:00:00+00:00", "2026-11-10T10:00:01+00:00"
    con = db.connect(tmp_path / "tie.db")
    try:
        db.record_games_counter(con, first, 11, 40, same)
        db.record_games_counter(con, second, 11, 2, same)
        db.record_games_counter(con, second, 11, 2, later)
        assert [(f["before"], f["after"]) for f in db.counter_falls(con)] == [(40, 2)]
        for form, value in ((first, 40), (second, 2)):
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                        (db.GAMES_COUNTER_KEY.format(form, 13), json.dumps({"value": value, "ts": same})))
        assert db.games_counter(con, first, 13)["value"] == 2
        assert db.record_games_counter(con, first, 13, 2, later) is False
    finally:
        con.close()


def test_record_games_counter_stores_only_plain_ints(tmp_path):
    """A text, float, bool or missing playlist or value stores no counter and never raises."""
    con = db.connect(tmp_path / "plain.db")
    try:
        ts = "2026-11-10T10:00:00+00:00"
        for playlist, value in (("11", 12), (11, "12"), (11, 12.0), (11.0, 12), (True, 12), (11, True), (11, None),
                                (None, 12)):
            assert db.record_games_counter(con, OWNER, playlist, value, ts) is False, (playlist, value)
        assert db.games_counter(con, OWNER, 11) is None
        assert con.execute("SELECT key FROM meta WHERE key LIKE 'games_counter::%'").fetchall() == []
        assert db.record_games_counter(con, OWNER, 11, 12, ts) is False  # the first plain read stores, no fall
        assert db.games_counter(con, OWNER, 11)["value"] == 12
    finally:
        con.close()


def test_match_history_keeps_the_good_skills_items_when_one_item_is_bad(monkeypatch):
    """A real skills reply with one item whose tier is text: the other items still come out, and the error is carried."""
    class SkillsList(list):
        error = None

    class FakeRpc:
        def __init__(self, *a, **k):
            pass

        def request(self, service, body):
            if service.startswith("Matches/"):
                return {"Matches": []}
            return {"Skills": [
                {"Playlist": 10, "Mu": 40.0, "Tier": "gold", "Division": 1, "MatchesPlayed": 3},
                {"Playlist": 11, "Mu": 55.0, "Tier": 15, "Division": 2, "MatchesPlayed": 40},
                {"Playlist": 13, "Mu": 60.0, "Tier": 16, "Division": 0, "MatchesPlayed": 50}]}

        def close(self):
            pass
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    monkeypatch.setattr(psynet, "version", lambda override=None: (psynet.GAME_VERSION, ""))
    monkeypatch.setattr(psynet, "auth_player", lambda *a, **k: {"PerConURLv2": "wss://psynet.example/ws",
                                                                "VerifiedPlayerName": "me"})
    monkeypatch.setattr(psynet, "Rpc", FakeRpc)
    skills = SkillsList()
    psynet.match_history(OWNER_HEX, "tok", "me", skills=skills)
    assert [(s["playlist"], s["tier"]) for s in skills] == [(11, 15), (13, 16)], skills
    assert isinstance(skills.error, ValueError), skills.error


def test_store_rank_never_coerces_a_text_number(tmp_path, monkeypatch, con):
    """A text playlist, mmr, tier or division writes no rank row; the plain-int entry after it still does."""
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    text_tier, text_mmr = _skill(10, 30, tier=12, division=1, mmr=1000), _skill(10, 30, tier=12, division=1, mmr=1000)
    text_tier["tier"], text_mmr["mmr"] = "12", "1000"
    f._store_rank(con, [text_tier, text_mmr, _skill(11, 40, tier=15, division=2, mmr=1200)], OWNER_HEX)
    assert db.last_rank(con, 10, account_id=OWNER) is None
    assert db.last_rank(con, 11, account_id=OWNER) == (1200, 15, 2)


def test_store_rank_one_bad_entry_does_not_stop_the_rows_after_it(tmp_path, monkeypatch, con):
    """An entry that is no mapping is reported once; the entries after it still write their rank rows."""
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    f._store_rank(con, [None, _skill(11, 40, tier=15, division=2, mmr=1200), _skill(13, 50, tier=16, division=0, mmr=1260)],
                  OWNER_HEX)
    assert db.last_rank(con, 11, account_id=OWNER) == (1200, 15, 2)
    assert db.last_rank(con, 13, account_id=OWNER) == (1260, 16, 0)
    assert len([x for x in lines if "rank error AttributeError" in x]) == 1, lines


def test_close_retry_reused_skills_does_not_rewrite_counter(tmp_path, monkeypatch, con):
    """A retry inside one close reuses _close_skills: no second counter write, read time does not move."""
    now = [0.0]
    walls = iter([
        "2026-11-12T10:00:00+00:00",  # fetcher _born
        "2026-11-12T10:01:00+00:00",  # exit_wall
        "2026-11-12T10:02:00+00:00",  # first skills read
        "2026-11-12T10:03:00+00:00",  # status / later calls
        "2026-11-12T10:04:00+00:00",
        "2026-11-12T10:05:00+00:00",
        "2026-11-12T10:06:00+00:00",
    ])
    monkeypatch.setattr(replay_fetch, "_wall", lambda: next(walls, "2026-11-12T10:09:00+00:00"))
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION,
                                                            psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0]))
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})

    calls = {"history": 0, "skills": 0}
    real_record = db.record_games_counter
    record_calls = []

    def spy_record(*a, **k):
        record_calls.append((a[1], a[2], a[3], a[4]))
        return real_record(*a, **k)

    monkeypatch.setattr(db, "record_games_counter", spy_record)

    def fake_history(account_id, token, name="", skills=None, **kw):
        calls["history"] += 1
        if skills is not None:
            calls["skills"] += 1
            skills.append(_skill(11, 18, tier=15, division=2, mmr=1200,
                                 placement_matches=10, placement_matches_played=10))
        return []

    monkeypatch.setattr(psynet, "match_history", fake_history)
    f, _lines = _offline_fetcher(tmp_path, monkeypatch, con, clock=lambda: now[0])

    # Pre-seed an older higher value so a second write would move ts (and a fall only happens once).
    real_record(con, OWNER, 11, 25, "2026-11-11T10:00:00+00:00")
    con.commit()

    # Open a closing session with an unpublished match so the close retries and reuses _close_skills.
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'fetching')",
                ("2026-11-12T09:50:00+00:00", "2026-11-12T10:01:00+00:00"))
    sid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, outcome, won, own_score, opp_score) "
                "VALUES ('AAAA1111', '2026-11-12T10:00:00+00:00', '2v2', 11, 'win', 1, 2, 1)")
    con.commit()
    f._closing = [sid]
    f._psy_auth = {}

    f.fetch_now()  # Try 1: asks PsyNet for skills, records counter and fall once.
    first_state = db.games_counter(con, OWNER, 11)
    assert calls == {"history": 1, "skills": 1}
    assert len(record_calls) == 1
    assert len(db.counter_falls(con)) == 1

    f.fetch_now()  # Try 2 (retry inside same close): reuses _close_skills, NO second write.
    assert calls == {"history": 2, "skills": 1}
    assert len(record_calls) == 1
    assert db.games_counter(con, OWNER, 11) == first_state
    assert len(db.counter_falls(con)) == 1


def test_partial_skills_after_error_writes_only_present_entries(tmp_path, monkeypatch, con):
    """A partial skills list after a skills error writes only the entries it holds and reports the error."""
    monkeypatch.setattr(replay_fetch, "_wall", lambda: "2026-11-13T10:00:00+00:00")
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION,
                                                            psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0]))
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})

    def partial_history(account_id, token, name="", skills=None, **kw):
        if skills is not None:
            skills.append(_skill(11, 7, tier=14, division=1, mmr=1150))
            skills.error = psynet.PsyNetError("partial skills timeout")
        return []

    monkeypatch.setattr(psynet, "match_history", partial_history)
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    f.fetch_now()
    assert db.games_counter(con, OWNER, 11)["value"] == 7
    assert db.games_counter(con, OWNER, 10) is None
    assert db.games_counter(con, OWNER, 13) is None
    assert any("skills error PsyNetError: partial skills timeout" in x for x in lines), lines


def test_unknown_build_fallback_line_once_known_and_refused(tmp_path, monkeypatch, con):
    """Fallback line is said once per unknown Launch.log build when PsyNet answered, carries no secret,
    is not said for a known build, and is not said when PsyNet refused."""
    v_unknown = "261299.9999.999999"
    v_latest = psynet.fallback_entry()[0]
    secret_latest = psynet.fallback_entry()[2]
    assert v_unknown not in psynet.KNOWN_BUILDS

    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})
    monkeypatch.setattr(psynet, "rlapi_build", lambda *a, **k: (None, "offline"))
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])

    # 1. Unknown build succeeds: fallback line said once across two fetches, names both builds, no secret.
    monkeypatch.setattr(psynet, "version", lambda override=None: (v_unknown, ""))
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con, rlapi=lambda *a, **k: (None, "offline"))
    f.fetch_now()
    f.fetch_now()
    fb = [x for x in lines if "PsyNet answered build" in x]
    assert fb == [f"replays: PsyNet answered build {v_latest} for Rocket League {v_unknown}"], lines
    assert all(secret_latest not in x for x in lines), lines

    # 2. Known build succeeds: no fallback line.
    v_known = psynet.GAME_VERSION
    monkeypatch.setattr(psynet, "version", lambda override=None: (v_known, psynet.KNOWN_BUILDS[v_known][0]))
    f2, lines2 = _offline_fetcher(tmp_path, monkeypatch, con)
    f2.fetch_now()
    assert not any("PsyNet answered build" in x for x in lines2), lines2

    # 3. Unknown build refused by PsyNet (GameUpdated): no fallback line.
    monkeypatch.setattr(psynet, "version", lambda override=None: (v_unknown, ""))
    monkeypatch.setattr(psynet, "match_history",
                        lambda *a, **k: (_ for _ in ()).throw(psynet.GameUpdated(v_unknown)))
    f3, lines3 = _offline_fetcher(tmp_path, monkeypatch, con, rlapi=lambda *a, **k: (None, "offline"))
    f3.fetch_now()
    assert not any("PsyNet answered build" in x for x in lines3), lines3


@pytest.mark.parametrize("switch, replica, said", [(*pair, 1) for pair in NO_FAKE_PSYNET] + [(True, "1", 0)])
def test_the_fake_psynet_hides_the_fallback_line_only_in_the_replica(tmp_path, monkeypatch, con, switch, replica,
                                                                     said):
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])
    monkeypatch.setattr(psynet, "version", lambda override=None: ("261299.9999.999999", ""))
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con, rlapi=lambda *a, **k: (None, "offline"))
    set_switch(monkeypatch, tmp_path / "history.json", switch, replica)
    f.fetch_now()
    assert f.last_error is None, f.last_error
    assert sum("PsyNet answered build" in x for x in lines) == said, lines


def test_odd_matches_values_write_nothing_and_never_stop_the_good_entry(tmp_path, monkeypatch, con):
    """A games counter that is text, a float, a bool, None or negative is no counter: nothing is written, no fall,
    no error line; a good entry later in the same read is still written. A keys value that is not a list
    (text that holds the name, a dict) is no counter either."""
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    monkeypatch.setattr(replay_fetch, "_wall", lambda: "2026-11-14T10:00:00+00:00")
    db.record_games_counter(con, OWNER, 10, 30, "2026-11-14T09:00:00+00:00")
    db.record_games_counter(con, OWNER, 13, 30, "2026-11-14T09:00:00+00:00")
    con.commit()
    f._store_rank(con, [
        _skill(10, "abc"), _skill(10, "12"), _skill(10, 3.0), _skill(10, True), _skill(10, None), _skill(10, -1),
        _skill("eleven", 5), _skill(13, 4, keys="MatchesPlayed"), _skill(13, 4, keys={"MatchesPlayed": 1}),
        _skill(11, 9, placement_matches="ten", placement_matches_played=2.5),
    ], OWNER_HEX)
    assert db.games_counter(con, OWNER, 10)["value"] == 30
    assert db.games_counter(con, OWNER, 10)["ts"] == "2026-11-14T09:00:00+00:00"
    assert db.games_counter(con, OWNER, 13)["value"] == 30
    assert db.games_counter(con, OWNER, 11) == {
        "value": 9, "ts": "2026-11-14T10:00:00+00:00",
        "first_ts": "2026-11-14T10:00:00+00:00",
        "prev_value": None, "prev_ts": None,
        "placement_matches": None, "placement_matches_played": None,
    }
    assert db.counter_falls(con) == []
    assert not any("counter error" in x for x in lines), lines


def test_clock_back_broken_rows_and_session_account_forms(tmp_path, monkeypatch, con):
    """A read time earlier than the stored one (a clock set back) only moves the times, no fall; a broken counter row
    or falls list is replaced by the next write with no exception; an 'Epic:' session id keys the same row as a
    bare one; the schema version does not move."""
    version = con.execute("PRAGMA user_version").fetchone()[0]
    f, lines = _offline_fetcher(tmp_path, monkeypatch, con)
    wall = ["2026-11-15T12:00:00+00:00"]
    monkeypatch.setattr(replay_fetch, "_wall", lambda: wall[0])
    f._store_rank(con, [_skill(11, 20)], OWNER_HEX)
    wall[0] = "2026-11-15T11:00:00+00:00"  # the clock went back an hour
    f._store_rank(con, [_skill(11, 20)], OWNER)  # the session gave the 'Epic:' form this time
    got = db.games_counter(con, OWNER, 11)
    assert got["ts"] == "2026-11-15T11:00:00+00:00"
    assert got["first_ts"] == "2026-11-15T12:00:00+00:00"
    assert db.counter_falls(con) == []
    assert con.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'games_counter:%'").fetchone()[0] == 1

    con.execute("UPDATE meta SET value = '{not json' WHERE key = ?", (db.GAMES_COUNTER_KEY.format(OWNER, 11),))
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '[1, {\"x\": 2}')", (db.COUNTER_FALLS_KEY,))
    con.commit()
    f._store_rank(con, [_skill(11, 21)], OWNER_HEX)  # broken row reads as none: a first read, no fall
    assert db.games_counter(con, OWNER, 11)["value"] == 21
    wall[0] = "2026-11-15T13:00:00+00:00"
    f._store_rank(con, [_skill(11, 2)], OWNER_HEX)  # a fall replaces the broken list
    assert db.counter_falls(con) == [{"account_id": OWNER, "playlist": 11,
                                      "before_fall_ts": "2026-11-15T11:00:00+00:00",
                                      "fall_ts": "2026-11-15T13:00:00+00:00", "before": 21, "after": 2}]
    assert not any("counter error" in x for x in lines), lines
    assert con.execute("PRAGMA user_version").fetchone()[0] == version


def test_two_closes_in_one_run_are_two_reads(tmp_path, monkeypatch, con):
    """The second close of one engine run asks PsyNet again and writes the counter again with its own read time."""
    walls = iter(f"2026-11-16T10:{m:02d}:00+00:00" for m in range(60))
    monkeypatch.setattr(replay_fetch, "_wall", lambda: next(walls))
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION,
                                                            psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0]))
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": OWNER_HEX, "access_token": "tok", "display_name": "me"})
    counter = [18]

    def fake_history(account_id, token, name="", skills=None, **kw):
        if skills is not None:
            skills.append(_skill(11, counter[0]))
        return []

    monkeypatch.setattr(psynet, "match_history", fake_history)
    f, _lines = _offline_fetcher(tmp_path, monkeypatch, con)
    sids = []
    for _ in range(2):
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'fetching')",
                    ("2026-11-16T09:00:00+00:00", "2026-11-16T09:30:00+00:00"))
        sids.append(con.execute("SELECT last_insert_rowid()").fetchone()[0])
    con.commit()
    f._closing, f._psy_auth = [sids[0]], {}
    f.fetch_now()
    first = db.games_counter(con, OWNER, 11)
    f._finish_close()
    counter[0] = 19
    f._closing, f._psy_auth = [sids[1]], {}
    f.fetch_now()
    second = db.games_counter(con, OWNER, 11)
    assert (first["value"], second["value"]) == (18, 19)
    assert second["prev_ts"] == first["ts"] and second["ts"] > first["ts"]
    assert first["first_ts"] == first["ts"] and second["first_ts"] == second["ts"]


def test_games_counter_first_ts_repeated_falls_accounts_and_legacy_rows(tmp_path):
    """Owner ruling: preserve first and latest observation times for an unchanged counter value, reset first_ts
    when the value changes or falls, isolate accounts, and read legacy rows without first_ts with no schema step."""
    db_path = tmp_path / "first_ts.db"
    con = db.connect(db_path)
    try:
        version_before = con.execute("PRAGMA user_version").fetchone()[0]
        t1 = "2026-11-10T10:00:00+00:00"
        t2 = "2026-11-10T11:00:00+00:00"
        t3 = "2026-11-10T12:00:00+00:00"
        t4 = "2026-11-10T13:00:00+00:00"
        t5 = "2026-11-10T14:00:00+00:00"
        t6 = "2026-11-10T15:00:00+00:00"
        t7 = "2026-11-10T16:00:00+00:00"

        # Repeated unchanged readings keep first_ts at t1 while ts advances to t3.
        assert db.record_games_counter(con, OWNER, 11, 15, t1) is False
        assert db.record_games_counter(con, OWNER, 11, 15, t2) is False
        assert db.record_games_counter(con, OWNER, 11, 15, t3) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 15, "ts": t3, "first_ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": None, "placement_matches_played": None,
        }

        # Another account on the same playlist tracks its own span and falls without touching OWNER.
        assert db.record_games_counter(con, ALT_OWNER, 11, 15, t2) is False
        assert db.record_games_counter(con, ALT_OWNER, 11, 15, t4) is False
        assert db.record_games_counter(con, ALT_OWNER, 11, 0, t5) is True
        assert db.games_counter(con, ALT_OWNER, 11) == {
            "value": 0, "ts": t5, "first_ts": t5, "prev_value": 15, "prev_ts": t4,
            "placement_matches": None, "placement_matches_played": None,
        }
        assert db.games_counter(con, OWNER, 11) == {
            "value": 15, "ts": t3, "first_ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": None, "placement_matches_played": None,
        }

        # Value increase resets first_ts; a later unchanged reading keeps that new first_ts.
        assert db.record_games_counter(con, OWNER, 11, 16, t4) is False
        assert db.record_games_counter(con, OWNER, 11, 16, t5) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 16, "ts": t5, "first_ts": t4, "prev_value": 15, "prev_ts": t3,
            "placement_matches": None, "placement_matches_played": None,
        }

        # Counter fall resets first_ts and records before_fall_ts from the prior latest ts (t5).
        assert db.record_games_counter(con, OWNER, 11, 0, t6) is True
        assert db.record_games_counter(con, OWNER, 11, 0, t7) is False
        assert db.games_counter(con, OWNER, 11) == {
            "value": 0, "ts": t7, "first_ts": t6, "prev_value": 16, "prev_ts": t5,
            "placement_matches": None, "placement_matches_played": None,
        }
        assert db.counter_falls(con, account_id=OWNER) == [{
            "account_id": OWNER, "playlist": 11, "before_fall_ts": t5, "fall_ts": t6,
            "before": 16, "after": 0,
        }]
        assert db.counter_falls(con, account_id=ALT_OWNER) == [{
            "account_id": ALT_OWNER, "playlist": 11, "before_fall_ts": t4, "fall_ts": t5,
            "before": 15, "after": 0,
        }]

        # Legacy row (no first_ts field) reads with first_ts == ts and preserves that ts on an unchanged write.
        legacy_row = {
            "value": 30, "ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": 10, "placement_matches_played": 10,
        }
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (db.GAMES_COUNTER_KEY.format(OWNER, 13), json.dumps(legacy_row)))
        con.commit()

        ro = db.connect_readonly(db_path)
        try:
            assert db.games_counter(ro, OWNER, 13) == {
                "value": 30, "ts": t1, "first_ts": t1, "prev_value": None, "prev_ts": None,
                "placement_matches": 10, "placement_matches_played": 10,
            }
        finally:
            ro.close()

        assert db.record_games_counter(con, OWNER, 13, 30, t2) is False
        assert db.games_counter(con, OWNER, 13) == {
            "value": 30, "ts": t2, "first_ts": t1, "prev_value": None, "prev_ts": None,
            "placement_matches": None, "placement_matches_played": None,
        }
        assert db.record_games_counter(con, OWNER, 13, 31, t3) is False
        assert db.games_counter(con, OWNER, 13) == {
            "value": 31, "ts": t3, "first_ts": t3, "prev_value": 30, "prev_ts": t2,
            "placement_matches": None, "placement_matches_played": None,
        }

        # Malformed first_ts values read as None without raising.
        for bad_first in ("", 123, None, ["bad"]):
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (db.GAMES_COUNTER_KEY.format(OWNER, 10),
                         json.dumps({"value": 5, "ts": t1, "first_ts": bad_first,
                                     "prev_value": None, "prev_ts": None})))
            assert db.games_counter(con, OWNER, 10) is None

        assert con.execute("PRAGMA user_version").fetchone()[0] == version_before
    finally:
        con.close()
