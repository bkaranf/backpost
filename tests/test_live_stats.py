"""Tests of the Stats API live tables."""
import datetime as dt
import json
import sqlite3
import zipfile
from pathlib import Path
import pytest
from backpost import brand, db, diagnostics, live, live_stats


# --- live stats ---
# db step 6 creates the seven live_* tables; backpost/live_stats.py writes and reads live_scoreboard only while the
# other six tables stay empty on new matches. Schema and collector tests use synthetic rows with a made-up match GUID.
GUID = "5FC5686EFA4E00002A5A193E8D9646CE"
TABLES = ("live_scoreboard", "live_ball", "live_cars", "live_hits", "live_goals", "live_crossbars", "live_statfeed")
UNWRITTEN = TABLES[1:]


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    root = tmp_path / "schema-backups"
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(root))
    return root


def _close_client(client) -> None:
    if client._con is not None:
        client._con.close()
        client._con = None


# --- schema -------------------------------------------------------------------------------------------------------

def test_fresh_database_has_the_seven_tables_at_version_6(tmp_path):
    con = db.connect(tmp_path / "fresh.db")
    try:
        assert db.SCHEMA_VERSION >= 6 and db.schema_version(con) == db.SCHEMA_VERSION  # a later step added step 7
        assert [s.name for s in db.MIGRATIONS][4:6] == ["match detail", "live stats"]
        for table in TABLES:
            cols = tuple(r[1] for r in con.execute(f"PRAGMA table_info({table})"))
            assert cols, table  # all seven schema tables remain present for existing databases
        sb_cols = tuple(r[1] for r in con.execute("PRAGMA table_info(live_scoreboard)"))
        assert sb_cols == live_stats.COLUMNS["live_scoreboard"]  # the DDL and the insert order agree
        assert set(live_stats.COLUMNS) == {"live_scoreboard"}
    finally:
        con.close()


def test_a_v5_database_migrates_to_v6_and_keeps_every_row(tmp_path, _backup_root):
    path = tmp_path / "backpost.db"
    con = db.connect(path)
    db.insert_live_event(con, GUID, 1790000000.5, "GoalScored", json.dumps({"MatchGuid": GUID}), "stats_api")
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES "
                "(?, '2026-10-01T12:00:00', 'UpdateState', '{}', NULL)", (GUID,))  # an old text stamp
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES (?, '2026-11-14T10:00:00+00:00', '3v3', 13, 4, 3, 1, 'win')", (GUID,))
    con.execute("INSERT INTO moments (match_guid, kind, received_at, clock, data_json) VALUES (?, 'goal_for', 1.5, 200, "
                "'{}')", (GUID,))
    con.commit()
    for table in TABLES:  # back to the v5 shape
        con.execute(f"DROP TABLE {table}")
    con.execute("PRAGMA user_version = 5")
    con.commit()
    before = {t: con.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in ("live_events", "matches",
                                                                                         "moments")}
    con.close()
    con = db.connect(path)
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION
        after = {t: con.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in before}
        assert after == before and len(after["live_events"]) == 2
        assert all(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0 for t in TABLES)
    finally:
        con.close()
    folders = sorted(_backup_root.glob(f"{db.SCHEMA_BACKUP_PREFIX}*"))
    assert [f.name.rsplit("-", 2)[0] for f in folders] == [f"pre-schema-v5-v{db.SCHEMA_VERSION}"], folders


def test_step_six_is_safe_on_tables_that_exist(tmp_path):
    con = db.connect(tmp_path / "fresh.db")
    try:
        con.execute("BEGIN IMMEDIATE")
        db._step_live_stats(con, db.MigrationContext(""))
        con.rollback()
        assert db.schema_version(con) == db.SCHEMA_VERSION
    finally:
        con.close()


def test_read_functions_read_text_stamps_through_epoch(tmp_path):
    con = db.connect(tmp_path / "r.db")
    try:
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, clock, overtime, player, player_name, team, "
                    "score) VALUES (?, '2026-10-01T12:00:00', 100, 0, 'Epic:me01', 'AlphaStriker', 0, 120)", (GUID,))
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, clock, overtime, player, player_name, team, "
                    "score) VALUES (?, 1790000000.5, 90, 1, 'Epic:opp02', 'BravoKeeper', 1, 240)", (GUID,))
        rows = live_stats.scoreboard(con, "5fc5686e-fa4e-0000-2a5a-193e8d9646ce")
        assert {r["player"] for r in rows} == {"Epic:me01", "Epic:opp02"}
        assert all(isinstance(r["received_at"], float) for r in rows)
        assert {r["player"]: r["received_at"] for r in rows}["Epic:me01"] == db._epoch("2026-10-01T12:00:00")
        assert {r["player"]: r["overtime"] for r in rows} == {"Epic:me01": False, "Epic:opp02": True}
        assert live_stats.scoreboard(con, None) == []
        assert live_stats.scoreboard(con, "") == []
    finally:
        con.close()


# --- collector and redaction --------------------------------------------------------------------------------------

def _play_synthetic_match(db_path: Path) -> None:
    """Run one synthetic live-only 2v2 match with all Stats API event kinds through LiveClient."""
    p_me = {"PrimaryId": "Epic|me01|0", "Name": "AlphaStriker", "TeamNum": 0, "Score": 100,
            "Goals": 0, "Shots": 1, "Assists": 0, "Saves": 0, "Touches": 3, "CarTouches": 3, "Demos": 0,
            "Speed": 55.0, "Boost": 40, "bHasCar": True, "bBoosting": True}
    p_mate = {"PrimaryId": "Epic|mate02|0", "Name": "BravoKeeper", "TeamNum": 0, "Score": 50,
              "Goals": 0, "Shots": 0, "Assists": 0, "Saves": 1, "Touches": 2, "CarTouches": 2, "Demos": 0,
              "Speed": 42.0, "Boost": 75, "bHasCar": True}
    p_opp = {"PrimaryId": "Epic|opp03|0", "Name": "CharlieWing", "TeamNum": 1, "Score": 30,
             "Goals": 0, "Shots": 1, "Assists": 0, "Saves": 0, "Touches": 1, "CarTouches": 1, "Demos": 0}
    game = {"PlaylistId": 11, "TimeSeconds": 250, "bOvertime": False, "Team0Score": 0, "Team1Score": 0,
            "Ball": {"Speed": 72.0, "TeamNum": 0}}
    events = [
        (1.0, "RoundStarted", {"MatchGuid": GUID}),
        (2.0, "UpdateState", {"MatchGuid": GUID, "Game": game, "Players": [p_me, p_mate, p_opp]}),
        (2.5, "BallHit", {"MatchGuid": GUID, "Players": [{"Name": "AlphaStriker", "TeamNum": 0}],
                          "Ball": {"PreHitSpeed": 30.0, "PostHitSpeed": 85.0, "Location": {"X": 1, "Y": 2, "Z": 3}}}),
        (3.0, "CrossbarHit", {"MatchGuid": GUID, "BallSpeed": 90.0, "ImpactForce": 12.0,
                              "BallLocation": {"X": 0, "Y": 5000, "Z": 640},
                              "BallLastTouch": {"Player": {"Name": "CharlieWing", "TeamNum": 1}, "Speed": 80.0}}),
        (3.5, "StatfeedEvent", {"MatchGuid": GUID, "EventName": "Goal", "Type": "Goal",
                                "MainTarget": {"Name": "AlphaStriker", "TeamNum": 0},
                                "SecondaryTarget": {"Name": "CharlieWing", "TeamNum": 1}}),
        (4.0, "GoalScored", {"MatchGuid": GUID, "GoalSpeed": 95.0, "GoalTime": 245,
                             "Scorer": {"Name": "AlphaStriker", "TeamNum": 0},
                             "Assister": {"Name": "BravoKeeper", "TeamNum": 0},
                             "BallLastTouch": {"Player": {"Name": "AlphaStriker", "TeamNum": 0}, "Speed": 95.0},
                             "ImpactLocation": {"X": 10, "Y": 5100, "Z": 300}}),
        (4.1, "GoalReplayStart", {"MatchGuid": GUID}),
        (4.5, "UpdateState", {"MatchGuid": GUID, "Game": {**game, "Team0Score": 1, "bReplay": True},
                              "Players": [{**p_me, "Score": 999}, p_mate, p_opp]}),
        (5.0, "GoalReplayEnd", {"MatchGuid": GUID}),
        (6.0, "UpdateState", {"MatchGuid": GUID, "Game": {**game, "Team0Score": 1, "TimeSeconds": 240},
                              "Players": [{**p_me, "Score": 200, "Goals": 1}, p_mate, p_opp]}),
        (6.5, "UpdateState", {"MatchGuid": GUID, "Game": game, "Players": "malformed"}),
        (7.0, "MatchEnded", {"MatchGuid": GUID, "WinnerTeamNum": 0}),
        (7.5, "UpdateState", {"MatchGuid": GUID, "Game": {**game, "Team0Score": 1},
                              "Players": [{**p_me, "Score": 300}, p_mate, p_opp]}),
    ]
    client = live.LiveClient(["Epic:me01"], db_path)
    client.connected = True
    try:
        for t, name, data in events:
            client._handle(json.dumps({"Event": name, "Data": data}), t)
        client._handle(None, 20.0)
        assert client._pending == [] and client.stats.count == 0
    finally:
        _close_client(client)


def test_collector_writes_only_scoreboard_and_leaves_six_tables_empty(tmp_path):
    db_path = tmp_path / "live.db"
    _play_synthetic_match(db_path)
    con = sqlite3.connect(db_path)
    try:
        board = live_stats.scoreboard(con, GUID)
        assert len(board) == 4  # 3 initial readings + 1 post-goal change; replay and post-end ignored
        assert [r["score"] for r in board if r["player"] == "Epic:me01"] == [100, 200]
        for table in UNWRITTEN:
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        assert con.execute("SELECT COUNT(*) FROM matches WHERE match_guid = ?", (GUID,)).fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = ?", (GUID,)).fetchone()[0] >= 5
    finally:
        con.close()


def test_live_only_match_diagnostics_redact_player_names_with_six_tables_empty(tmp_path, monkeypatch):
    """Redaction proof: a live-only match (live_scoreboard populated, no replay, all six other live_* tables empty)
    still redacts every player display name out of the diagnostics zip."""
    user = "Testuser"
    home = tmp_path / "Users" / user
    state, data, dest = tmp_path / "state", tmp_path / "data", tmp_path / "Downloads"
    (state / "logs").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    db_path = data / brand.DB_NAME
    _play_synthetic_match(db_path)

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM stat_values").fetchone()[0] == 0
        for table in UNWRITTEN:
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        sb_names = {r[0] for r in con.execute("SELECT DISTINCT player_name FROM live_scoreboard")}
        assert sb_names == {"AlphaStriker", "BravoKeeper", "CharlieWing"}
    finally:
        con.close()

    (data / "config.yaml").write_text("player_ids:\n  - Epic:me01\noverlay: true\n", encoding="utf-8")
    (data / "logs" / "engine-20261125.txt").write_text(
        "2026-11-25T10:00:00Z live: goal AlphaStriker assist BravoKeeper against CharlieWing\n",
        encoding="utf-8",
    )
    (state / "logs" / "crash-Backpost.txt").write_text(
        "last lobby: AlphaStriker, BravoKeeper, CharlieWing\n",
        encoding="utf-8",
    )
    zip_path = diagnostics.build(
        dest, dt.datetime(2026, 11, 25, 18, 42, 0),
        state_dir=state, data_dir=data, user_name=user, home=home,
        checks="Lobby: AlphaStriker and BravoKeeper vs CharlieWing\n",
        build_info=tmp_path / "missing-build-info.json",
    ).path
    with zipfile.ZipFile(zip_path) as zf:
        members = {name: zf.read(name).decode("utf-8") for name in zf.namelist()}
    for member_name, text in members.items():
        for player_name in ("AlphaStriker", "BravoKeeper", "CharlieWing"):
            assert player_name not in text, (member_name, player_name, text)
    assert "Player 1" in members["engine-20261125.txt"]
    assert "Player 2" in members["engine-20261125.txt"]
    assert "Player 3" in members["engine-20261125.txt"]
    assert "player display names: 3 distinct," in members["manifest.txt"], members["manifest.txt"]
