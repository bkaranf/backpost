"""schema step 8 drops the unused index stat_values_owner_trend (no row changes).
steps 9 and 10 store the Match list's overtime and length in games (filled from the published debriefs, within
a time budget); the list reads the column and falls back to the file only for a row not filled yet."""
from __future__ import annotations

import json
import sqlite3

import pytest

from backpost import db, matches, pipeline

INDEX = "stat_values_owner_trend"


def _at(path, version: int) -> None:
    """A database file at `version`: the released steps 1..version applied as migrate() does, no backup."""
    raw = sqlite3.connect(path)
    for step in db.MIGRATIONS[:version]:
        raw.execute("BEGIN IMMEDIATE")
        step.apply(raw, db.MigrationContext(""))
        raw.execute(f"PRAGMA user_version = {step.version}")
        raw.commit()
    raw.close()


def _game(con, gid: int, played_at: str = "2026-11-20T18:00:00+00:00") -> None:
    con.execute("INSERT INTO games (id, path, player_id, played_at, playlist_id, team_size, won, own_score, opp_score) "
                "VALUES (?, ?, 'Epic:abc', ?, 13, 3, 1, 3, 2)", (gid, f"g{gid}.replay", played_at))


def _stat(con, key: str, n: int) -> None:
    con.execute("INSERT INTO stat_values (match_key, player, is_owner, stat_key, value, source, source_version, "
                "played_at, written_at) VALUES (?, 'Epic:abc', 1, ?, ?, 'replay', '1', '2026-11-20', '2026-11-20')",
                (key, f"s{n}", float(n)))


def _debrief(reports, gid: int, overtime, length) -> None:
    folder = reports / "debrief"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{gid}.json").write_text(json.dumps({"game_id": gid, "result": {"overtime": overtime},
                                                    "meta": {"length": length}}), encoding="utf-8")


def _indexes(con) -> set:
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


def _counts(con) -> dict:
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


# --- step 8 ----------------------------------------------------------------------------------------------------

def test_fresh_database_has_no_owner_trend_index(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    try:
        assert [s.name for s in db.MIGRATIONS][7:10] == [
            "drop owner trend index", "list columns", "list backfill"]
        assert INDEX not in _indexes(con)
        # the reads of one match still go through the primary key
        plan = " ".join(str(r) for r in con.execute("EXPLAIN QUERY PLAN SELECT * FROM stat_values WHERE match_key = ?",
                                                    ("K",)))
        assert "PRIMARY KEY" in plan or "pk" in plan.lower(), plan
    finally:
        con.close()


def test_v7_upgrade_drops_the_index_and_keeps_every_row(tmp_path):
    path = tmp_path / "backpost.db"
    _at(path, 7)
    raw = sqlite3.connect(path)
    _game(raw, 1)
    for n in range(5):
        _stat(raw, "K1", n)
    raw.commit()
    assert INDEX in _indexes(raw)
    before = _counts(raw)
    rows = raw.execute("SELECT * FROM stat_values ORDER BY match_key, player, stat_key, source").fetchall()
    raw.close()
    con = db.connect(path, backup_dir=tmp_path / "bk")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION
        assert INDEX not in _indexes(con)
        after = _counts(con)
        assert {t: after[t] for t in before} == before  # step 12 adds the journal tables, no existing row
        assert set(after) - set(before) == {"journal_days", "journal_names", "journal_day_names", "journal_marks"}
        assert con.execute("SELECT * FROM stat_values ORDER BY match_key, player, stat_key, source").fetchall() == rows
    finally:
        con.close()
    assert [f.name.rsplit("-", 2)[0] for f in (tmp_path / "bk").iterdir()] == [f"pre-schema-v7-v{db.SCHEMA_VERSION}"]


def test_step_8_is_safe_twice_and_without_the_table():
    con = sqlite3.connect(":memory:")
    db._step_drop_owner_trend(con, db.MigrationContext(""))  # no stat_values table at all
    _at_mem = sqlite3.connect(":memory:")
    for step in db.MIGRATIONS[:7]:
        step.apply(_at_mem, db.MigrationContext(""))
    assert INDEX in _indexes(_at_mem)
    db._step_drop_owner_trend(_at_mem, db.MigrationContext(""))
    db._step_drop_owner_trend(_at_mem, db.MigrationContext(""))
    assert INDEX not in _indexes(_at_mem)
    assert "stat_values" in {r[0] for r in _at_mem.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


# --- steps 9 and 10 --------------------------------------------------------------------------------------------

def test_list_facts_reads_the_published_form():
    assert db.list_facts({"result": {"overtime": False}, "meta": {"length": "5:00"}}) == (0, 300)
    assert db.list_facts({"result": {"overtime": True}, "meta": {"length": "6:25 played"}}) == (1, 385)
    assert db.list_facts({"result": {"overtime": "yes"}, "meta": {"length": None}}) == (None, None)
    assert db.list_facts({"result": None, "meta": {"length": "x"}}) == (None, None)
    assert db.list_facts(None) == (None, None)


def test_step_9_adds_nullable_columns_and_is_safe_twice(tmp_path):
    path = tmp_path / "backpost.db"
    _at(path, 8)
    raw = sqlite3.connect(path)
    _game(raw, 1)
    raw.commit()
    for _ in range(2):
        db._step_list_columns(raw, db.MigrationContext(""))
    cols = {r[1]: (str(r[2]).upper(), r[3]) for r in raw.execute("PRAGMA table_info(games)")}
    assert cols["overtime"] == ("INTEGER", 0) and cols["length_s"] == ("INTEGER", 0)
    assert raw.execute("SELECT overtime, length_s FROM games").fetchall() == [(None, None)]
    raw.close()


def test_upgrade_fills_old_games_from_the_published_debriefs(tmp_path):
    path = tmp_path / "backpost.db"
    reports = tmp_path / "reports"
    _at(path, 7)
    raw = sqlite3.connect(path)
    for gid in (1, 2, 3, 4):
        _game(raw, gid)
    raw.commit()
    raw.close()
    _debrief(reports, 1, False, "5:00")
    _debrief(reports, 2, True, "6:25 played")
    (reports / "debrief" / "3.json").write_text("{not json", encoding="utf-8")  # unreadable: stays NULL
    # game 4 has no published debrief: stays NULL
    con = db.connect(path, backup_dir=tmp_path / "bk")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION
        got = con.execute("SELECT id, overtime, length_s FROM games ORDER BY id").fetchall()
        assert got == [(1, 0, 300), (2, 1, 385), (3, None, None), (4, None, None)]
        assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 4
    finally:
        con.close()


def test_step_10_twice_and_after_an_interrupted_run(tmp_path, monkeypatch):
    path = tmp_path / "backpost.db"
    reports = tmp_path / "reports"
    _at(path, 9)
    raw = sqlite3.connect(path)
    for gid in (1, 2):
        _game(raw, gid)
    raw.commit()
    raw.close()
    _debrief(reports, 1, True, "5:10 played")
    _debrief(reports, 2, False, "4:45")
    # an interrupted step 10: rolled back, the database stays at v9, its rows unfilled
    real = db.backfill_list_facts

    def broken(con, folder, *a, **k):
        real(con, folder, *a, **k)
        raise KeyboardInterrupt("power cut")
    monkeypatch.setattr(db, "backfill_list_facts", broken)
    with pytest.raises(KeyboardInterrupt):
        db.connect(path, backup_dir=tmp_path / "bk")
    check = sqlite3.connect(path)
    assert db.schema_version(check) == 9
    assert check.execute("SELECT overtime, length_s FROM games ORDER BY id").fetchall() == [(None, None)] * 2
    check.close()
    monkeypatch.setattr(db, "backfill_list_facts", real)
    con = db.connect(path, backup_dir=tmp_path / "bk")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION
        want = [(1, 310), (0, 285)]
        assert con.execute("SELECT overtime, length_s FROM games ORDER BY id").fetchall() == want
        # a second run writes nothing new and changes nothing
        con.execute("BEGIN IMMEDIATE")
        db._step_list_backfill(con, db.MigrationContext(str(path)))
        con.commit()
        assert con.execute("SELECT overtime, length_s FROM games ORDER BY id").fetchall() == want
    finally:
        con.close()


def test_backfill_stops_at_its_budget_and_a_later_run_fills_the_rest(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    try:
        for gid in range(1, 6):
            _game(con, gid)
            _debrief(reports, gid, gid == 3, "5:00")
        con.commit()
        ticks = iter(range(100))
        written, left = db.backfill_list_facts(con, reports, budget_s=2.5, clock=lambda: next(ticks))
        assert (written, left) == (2, 3), "a clock past the budget stops the run"
        assert db.backfill_list_facts(con, reports) == (3, 0)
        assert [r[0] for r in con.execute("SELECT overtime FROM games ORDER BY id")] == [0, 0, 1, 0, 0]
    finally:
        con.close()


def test_a_later_start_fills_what_step_10_left_until_no_row_is_left(tmp_path, monkeypatch):
    """Step 10 runs once; each later start (the first connect of a process) goes on after the
    cursor with one budget, the files read before its short write, until no row is left to look at. A row that cannot
    be filled is looked at once, so it never holds back the rows after it; a fill of the pipeline in between wins."""
    path = tmp_path / "backpost.db"
    reports = tmp_path / "reports"
    _at(path, db.SCHEMA_VERSION)
    raw = sqlite3.connect(path)
    for gid in range(1, 7):
        _game(raw, gid)
    raw.commit()
    raw.close()
    (reports / "debrief").mkdir(parents=True)
    (reports / "debrief" / "1.json").write_text(json.dumps({"game_id": 1}), encoding="utf-8")  # no fact: stays NULL
    _debrief(reports, 2, True, "6:25 played")
    (reports / "debrief" / "3.json").write_text("{not json", encoding="utf-8")  # unreadable: stays NULL
    # game 4 has no published debrief
    _debrief(reports, 5, False, "5:00")
    _debrief(reports, 6, True, "7:00 played")
    con = sqlite3.connect(path)
    ticks = iter(range(100))
    assert db.resume_list_backfill(con, reports, budget_s=2.5, clock=lambda: next(ticks)) == (1, 4)
    assert con.execute("SELECT value FROM meta WHERE key = ?", (db.LIST_RESUME_KEY,)).fetchone() == ("2",)
    con.execute("UPDATE games SET overtime = 0, length_s = 299 WHERE id = 6")  # the pipeline published game 6
    con.commit()
    assert db.resume_list_backfill(con, reports) == (1, 0), "after the cursor: 3 and 4 looked at, 5 filled, 6 kept"
    got = con.execute("SELECT id, overtime, length_s FROM games ORDER BY id").fetchall()
    assert got == [(1, None, None), (2, 1, 385), (3, None, None), (4, None, None), (5, 0, 300), (6, 0, 299)]
    before = con.total_changes
    assert db.resume_list_backfill(con, reports) == (0, 0) and con.total_changes == before, "done: no read, no write"
    con.close()
    # the hook: the first connect of a process to a database at the newest version takes one budget, a second none
    raw = sqlite3.connect(path)
    raw.execute("DELETE FROM meta WHERE key = ?", (db.LIST_RESUME_KEY,))
    raw.execute("UPDATE games SET overtime = NULL, length_s = NULL WHERE id IN (2, 5)")
    raw.commit()
    raw.close()
    monkeypatch.setattr(db, "_RESUMED", set())
    con = db.connect(path)
    try:
        assert con.execute("SELECT id FROM games WHERE overtime IS NOT NULL ORDER BY id").fetchall() == [(2,), (5,), (6,)]
        con.execute("UPDATE games SET overtime = NULL, length_s = NULL WHERE id = 5")
        con.commit()
    finally:
        con.close()
    con = db.connect(path)  # the same process: no second budget
    try:
        assert con.execute("SELECT overtime FROM games WHERE id = 5").fetchone() == (None,)
    finally:
        con.close()


def test_set_list_facts_commits_only_its_own_write(tmp_path):
    path = tmp_path / "backpost.db"
    con = db.connect(path)
    try:
        _game(con, 1)
        con.commit()
        assert db.set_list_facts(con, 1, {"result": {"overtime": True}, "meta": {"length": "5:30 played"}})
        other = sqlite3.connect(path)
        assert other.execute("SELECT overtime, length_s FROM games").fetchall() == [(1, 330)]
        other.close()
        _game(con, 2)  # an open transaction of the caller: left for the caller's commit
        assert db.set_list_facts(con, 2, {"result": {"overtime": False}, "meta": {"length": "5:00"}})
        assert con.in_transaction
        con.rollback()
    finally:
        con.close()
    bare = sqlite3.connect(":memory:")
    bare.execute("CREATE TABLE games (id INTEGER PRIMARY KEY)")
    assert db.set_list_facts(bare, 1, {}) is False  # a database without the columns: False, no raise


def test_pipeline_debrief_stores_the_list_facts(tmp_path, monkeypatch):
    from backpost import debrief
    con = db.connect(tmp_path / "backpost.db")
    try:
        _game(con, 7)
        con.commit()
        payload = {"game_id": 7, "result": {"overtime": True}, "meta": {"length": "7:48 played"}}
        monkeypatch.setattr(debrief, "build", lambda *a, **k: payload)
        out = pipeline._debrief(None, con, 7, reports_dir=tmp_path / "reports")
        assert out is not None and json.loads(out.read_text(encoding="utf-8"))["result"]["overtime"] is True
        assert con.execute("SELECT overtime, length_s FROM games WHERE id = 7").fetchone() == (1, 468)
    finally:
        con.close()


def test_match_list_reads_the_stored_overtime_and_the_file_only_for_an_unfilled_row(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    try:
        _game(con, 1, "2026-11-20T18:00:00+00:00")
        _game(con, 2, "2026-11-20T18:10:00+00:00")
        _game(con, 3, "2026-11-20T18:20:00+00:00")
        con.execute("UPDATE games SET overtime = 1, length_s = 330 WHERE id = 1")
        con.execute("UPDATE games SET overtime = 0, length_s = 300 WHERE id = 2")
        con.commit()
        _debrief(reports, 1, False, "5:00")  # the stored value wins: the file is not read
        _debrief(reports, 3, True, "6:00 played")  # game 3 not filled yet: the file answers
        reads = []
        real = matches.published_overtime
        monkeypatch.setattr(matches, "published_overtime", lambda r, gid: reads.append(gid) or real(r, gid))
        listing = matches.match_list(con, reports)
        got = {r["game_id"]: r["overtime"] for s in listing["sessions"] for r in s["rows"] if r.get("replay")}
        assert got == {1: True, 2: False, 3: True}
        assert reads == [3], "only the unfilled row reads its published debrief"
    finally:
        con.close()
