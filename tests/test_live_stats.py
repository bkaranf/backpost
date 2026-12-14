"""Tests of the Stats API live tables."""
import json
import sqlite3
from pathlib import Path
import pytest
from backpost import db, live, live_stats, playback


# --- live stats ---
# The Stats API in full. db step 6 (seven live_* tables), backpost/live_stats.py (collector,
# batch insert, one read function per kind) and its hook in live.LiveClient. Schema and collector tests use
# synthetic rows with a made-up match GUID.
GUID = "5FC5686EFA4E00002A5A193E8D9646CE"
TABLES = ("live_scoreboard", "live_ball", "live_cars", "live_hits", "live_goals", "live_crossbars", "live_statfeed")


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    root = tmp_path / "schema-backups"
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(root))
    return root


# --- schema -------------------------------------------------------------------------------------------------------

def test_fresh_database_has_the_seven_tables_at_version_6(tmp_path):
    con = db.connect(tmp_path / "fresh.db")
    try:
        assert db.SCHEMA_VERSION >= 6 and db.schema_version(con) == db.SCHEMA_VERSION  # a later step added step 7
        assert [s.name for s in db.MIGRATIONS][4:6] == ["match detail", "live stats"]
        for table in TABLES:
            cols = tuple(r[1] for r in con.execute(f"PRAGMA table_info({table})"))
            assert cols == live_stats.COLUMNS[table], (table, cols)  # the DDL and the insert order agree
        assert set(live_stats.COLUMNS) == set(TABLES)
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
        con.execute("INSERT INTO live_statfeed (match_key, received_at, clock, overtime, event_name) "
                    "VALUES (?, '2026-10-01T12:00:00', 100, 0, 'Save')", (GUID,))
        con.execute("INSERT INTO live_statfeed (match_key, received_at, clock, overtime, event_name) "
                    "VALUES (?, 1790000000.5, 90, 1, 'Shot')", (GUID,))
        rows = live_stats._read(con, "live_statfeed", "5fc5686e-fa4e-0000-2a5a-193e8d9646ce")
        assert [r["event_name"] for r in rows] == ["Shot", "Save"] or [r["event_name"] for r in rows] == [
            "Save", "Shot"]
        assert all(isinstance(r["received_at"], float) for r in rows)
        assert {r["event_name"]: r["received_at"] for r in rows}["Save"] == db._epoch("2026-10-01T12:00:00")
        assert {r["event_name"]: r["overtime"] for r in rows} == {"Save": False, "Shot": True}
    finally:
        con.close()
