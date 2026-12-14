"""Tests of the stat_values table."""
import sqlite3
from pathlib import Path
import pytest
from backpost import db, pipeline, stats_store
from backpost import db, replay_stats, stat_list, stats_store


# --- stat table ---
# The long stat table (db step 3, stat_values), the store API (backpost/stats_store.py),
# plus the first writer in pipeline.process_game.
FIXTURE = Path(__file__).parent / "fixtures" / "owner_schema_v0.sql"
GUID = "10203040-5060-7080-90A0-B0C0D0E0F001"
KEY = GUID.replace("-", "")
OWNER = "Epic:ace" + "0" * 29  # a made-up id (no real Epic ID outside conftest OWNER_ID and the fixtures)


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    root = tmp_path / "schema-backups"
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(root))
    return root


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _count(con):
    return con.execute("SELECT COUNT(*) FROM stat_values").fetchone()[0]


# --- schema ---------------------------------------------------------------------------------------------------------

def test_fresh_database_has_the_table_at_version_3(con):
    assert db.MIGRATIONS[2].version == 3 and db.schema_version(con) == db.SCHEMA_VERSION  # step 4 follows
    assert [s.name for s in db.MIGRATIONS][:3] == ["baseline", "metric columns", "stat table"]
    cols = {r[1]: (str(r[2]).upper(), r[3], r[5]) for r in con.execute("PRAGMA table_info(stat_values)")}
    assert cols["value"] == ("REAL", 1, 0)
    assert {c for c, v in cols.items() if v[2]} == {"match_key", "player", "stat_key", "source"}
    assert {"player_name", "is_owner", "team", "source_version", "played_at", "written_at"} <= set(cols)
    idx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'stat_values'")}
    assert "stat_values_owner_trend" not in idx  # step 3 makes it, step 8 drops it (no reader)
    plan = " ".join(str(r) for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM stat_values WHERE match_key = ?", (KEY,)))
    assert "PRIMARY KEY" in plan or "pk" in plan.lower(), plan


def _v2_owner(path):
    """A version-2 database (main before the stat table) with the v0 schema, steps 1 and 2, and a games row."""
    raw = sqlite3.connect(path)
    raw.executescript(FIXTURE.read_text(encoding="utf-8"))
    raw.execute("INSERT INTO games (id, path, player_id, played_at, playlist_id, team_size, goals, bcpm, match_guid, "
                "game_key) VALUES (1, 'a.replay', ?, '2026-08-14 09-14-35', 13, 3, 3, 385.5, ?, ?)",
                (OWNER, KEY, f"guid:{KEY}|{OWNER}"))
    raw.commit()
    for step in db.MIGRATIONS[:2]:
        raw.execute("BEGIN IMMEDIATE")
        step.apply(raw, db.MigrationContext(""))
        raw.execute(f"PRAGMA user_version = {step.version}")
        raw.commit()
    assert db.schema_version(raw) == 2
    raw.close()
    return path


def test_step_three_is_safe_on_a_table_that_exists(con):
    con.execute("BEGIN IMMEDIATE")
    db._step_stat_table(con, db.MigrationContext(""))
    con.rollback()
    assert db.schema_version(con) == db.SCHEMA_VERSION


def test_the_check_refuses_text_and_null_values(con):
    for bad in ("abc", None, b"\x00"):
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO stat_values (match_key, player, stat_key, value, source, source_version, "
                        "written_at) VALUES ('m', 'p', 'k', ?, 'replay', '1', 'now')", (bad,))
    con.execute("INSERT INTO stat_values (match_key, player, stat_key, value, source, source_version, written_at) "
                "VALUES ('m', 'p', 'k', 3, 'replay', '1', 'now')")  # an integer is stored as REAL
    assert con.execute("SELECT typeof(value) FROM stat_values").fetchone() == ("real",)
    con.rollback()


# --- the store ------------------------------------------------------------------------------------------------------

def _rows(scale=1.0):
    return [{"player": OWNER, "key": "bcpm", "value": 400.0 * scale, "is_owner": True, "team": 0, "name": "me"},
            {"player": "Epic:mate", "key": "bcpm", "value": 350.0 * scale, "team": 0},
            {"player": stats_store.team_player(0), "key": "goals", "value": 3},
            {"player": stats_store.MATCH_PLAYER, "key": "duration_s", "value": 300.0}]


def test_write_then_rewrite_replaces_and_never_duplicates(con):
    assert stats_store.write_stats(con, GUID, _rows(), "replay", "v1", played_at="2026-08-14 09-14-35") == 4
    assert stats_store.write_stats(con, KEY, _rows(2.0)[:2], "replay", "v2") == 2
    con.commit()
    rows = stats_store.match_stats(con, GUID)
    assert [(r["player"], r["stat_key"], r["value"], r["source_version"]) for r in rows] == [
        (OWNER, "bcpm", 800.0, "v2"), ("Epic:mate", "bcpm", 700.0, "v2")]
    assert rows[0]["is_owner"] == 1 and rows[0]["player_name"] == "me" and rows[1]["is_owner"] == 0
    assert _count(con) == 2


def test_two_sources_for_one_key_coexist(con):
    stats_store.write_stats(con, KEY, _rows(), "replay", "r1", played_at="2026-08-14T09:14:35+00:00")
    stats_store.write_stats(con, KEY, [{"player": OWNER, "key": "bcpm", "value": 410.0, "is_owner": 1}], "live", "l1",
                            played_at="2026-08-14T09:14:35+00:00")
    stats_store.write_stats(con, KEY, [], "replay", "r2")  # a re-parse with no rows clears only its own source
    con.commit()
    assert [(r["source"], r["value"]) for r in stats_store.match_stats(con, KEY)] == [("live", 410.0)]
    stats_store.write_stats(con, KEY, _rows(), "replay", "r3", played_at="2026-08-14T09:14:35+00:00")
    assert {(r["source"], r["value"]) for r in stats_store.match_stats(con, KEY) if r["player"] == OWNER} == {
        ("replay", 400.0), ("live", 410.0)}
    assert len(stats_store.match_stats(con, KEY, source="live")) == 1
    assert stats_store.delete_source(con, KEY, "live") == 1
    assert {r["source"] for r in stats_store.match_stats(con, KEY)} == {"replay"}


@pytest.mark.parametrize("bad", [
    {"player": OWNER, "key": "bcpm", "value": "400"},
    {"player": OWNER, "key": "bcpm", "value": None},
    {"player": OWNER, "key": "bcpm", "value": float("nan")},
    {"player": OWNER, "key": "bcpm", "value": float("inf")},
    {"player": OWNER, "key": "bcpm", "value": True},
    {"player": OWNER, "key": "", "value": 1.0},
    {"player": "", "key": "bcpm", "value": 1.0},
    {"player": OWNER, "key": "bcpm", "value": 1.0, "team": "blue"},
    ["not", "a", "mapping"],
])
def test_a_bad_row_refuses_the_whole_write(con, bad):
    stats_store.write_stats(con, KEY, _rows(), "replay", "v1")
    con.commit()
    with pytest.raises(stats_store.StatValueError):
        stats_store.write_stats(con, KEY, [_rows()[0], bad], "replay", "v2")
    assert _count(con) == 4 and {r["source_version"] for r in stats_store.match_stats(con, KEY)} == {"v1"}


def test_duplicate_row_in_one_write_and_empty_match_are_refused(con):
    with pytest.raises(stats_store.StatValueError, match="twice"):
        stats_store.write_stats(con, KEY, [_rows()[0], _rows()[0]], "replay", "v1")
    with pytest.raises(stats_store.StatValueError):
        stats_store.write_stats(con, "  ", _rows(), "replay", "v1")
    with pytest.raises(stats_store.StatValueError):
        stats_store.write_stats(con, KEY, _rows(), "", "v1")
    assert _count(con) == 0


def test_a_failure_inside_the_write_rolls_back_only_the_write(con, monkeypatch):
    con.execute("INSERT INTO meta (key, value) VALUES ('caller', 'kept')")  # the caller's open transaction
    stats_store.write_stats(con, KEY, _rows(), "replay", "v1")

    def boom(sql, rows):  # after the delete of the old rows, inside the savepoint
        raise sqlite3.OperationalError("stat boom")

    with pytest.raises(sqlite3.OperationalError, match="stat boom"):
        stats_store.write_stats(_Proxy(con, executemany=boom), KEY, _rows(2.0), "replay", "v2")
    con.commit()
    assert {r["source_version"] for r in stats_store.match_stats(con, KEY)} == {"v1"} and _count(con) == 4
    assert con.execute("SELECT value FROM meta WHERE key = 'caller'").fetchone() == ("kept",)


class _Proxy:
    """A connection whose named methods are replaced (sqlite3.Connection attributes are read-only)."""

    def __init__(self, con, **over):
        self._con, self._over = con, over

    def __getattr__(self, name):
        return self._over.get(name) or getattr(self._con, name)


def test_write_with_no_open_transaction_commits_on_its_own(tmp_path):
    path = tmp_path / "backpost.db"
    con = db.connect(path)
    assert not con.in_transaction
    stats_store.write_stats(con, KEY, _rows(), "replay", "v1")
    assert not con.in_transaction  # the savepoint's release committed it
    other = db.connect_readonly(path)
    assert len(stats_store.match_stats(other, KEY)) == 4  # the read-only connection sees it
    other.close()
    con.close()


def test_hostile_key_and_name_are_stored_as_data(con):
    hostile = "x'); DROP TABLE games; --"
    name = "Robert'); DELETE FROM stat_values; -- ‮\x00"
    stats_store.write_stats(con, hostile, [{"player": hostile, "key": hostile, "value": 1.5, "name": name,
                                            "is_owner": True}], hostile, hostile, played_at=hostile)
    con.commit()
    assert "games" in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    row, = stats_store.match_stats(con, hostile, source=hostile)
    assert (row["match_key"], row["player"], row["stat_key"], row["player_name"], row["source_version"]) == (
        hostile, hostile, hostile, name, hostile)
    assert row["played_at"] is None  # not a stamp: no time
    assert stats_store.delete_source(con, hostile, hostile) == 1


def test_match_key_forms(con):
    assert stats_store.match_key(GUID.lower()) == KEY
    assert stats_store.match_key(f" {KEY} ") == KEY
    key = f"sha256:{'ab' * 32}|{OWNER}"
    assert stats_store.match_key(key) == key  # a games.game_key is kept as it is
    con.execute("INSERT INTO games (id, path, player_id, match_guid, game_key) VALUES (1, 'a', ?, NULL, ?)",
                (OWNER, key))
    con.execute("INSERT INTO games (id, path, player_id, match_guid, game_key) VALUES (2, 'b', ?, ?, 'g2')",
                (OWNER, KEY))
    assert stats_store.match_key_for_game(con, 1) == key
    assert stats_store.match_key_for_game(con, 2) == KEY
    assert stats_store.match_key_for_game(con, 3) is None


def test_a_failed_stat_write_keeps_the_game(tmp_path, monkeypatch, capsys):
    con = db.connect(tmp_path / "backpost.db")
    gid = db.insert_game(con, {"path": "a.replay", "player_id": OWNER, "match_guid": KEY, "bcpm": 1.0})

    def boom(*a, **k):
        raise sqlite3.OperationalError("stat store boom")

    monkeypatch.setattr(stats_store, "write_game_metrics", boom)
    pipeline._store_stats(con, gid, {"player_id": OWNER, "bcpm": 1.0})
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    assert "stats not stored: OperationalError: stat store boom" in capsys.readouterr().out
    monkeypatch.undo()
    assert stats_store.write_game_metrics(con, gid, {"player_id": OWNER, "bcpm": 1.0, "goals": None}) == 1
    assert stats_store.write_game_metrics(con, 999, {"player_id": OWNER, "bcpm": 1.0}) == 0
    con.close()


# --- shots fix (was test_shots_fix.py) ---
# a goal is a shot on goal, so a player's shots are never fewer than their goals and the shooting
# percentage is at most 100 %. Rocket League's own shot counter (the replay header, which the parser's core.shots
# echoes) can miss the shot of a goal, leaving e.g. goals 2, shots 1, shooting percentage 200 %.
# Write time: replay_stats.rows_from_summed lifts shots to goals (and the team row by the same amount).
# Read time: stat_list.site_values lifts rows stored before the fix (no stored row is rewritten).
A = "Epic:aaaa"  # goals 2, shots 1: a row where a goal missed its shot
B = "Epic:bbbb"  # goals 1, shots 3: a sane row
GUID_shots_fix = "AB12CD34000000000000000000000001"


def _summary() -> dict:
    return {"replay_meta": {"team_zero": [{"remote_id": {"Epic": "bbbb"}, "name": "B"}],
                            "team_one": [{"remote_id": {"Epic": "aaaa"}, "name": "A"}]},
            "modules": {"core": {
                "player_stats": [{"player_id": {"Epic": "aaaa"}, "stats": {"goals": 2, "shots": 1}},
                                 {"player_id": {"Epic": "bbbb"}, "stats": {"goals": 1, "shots": 3}}],
                "team_zero": {"goals": 1, "shots": 3}, "team_one": {"goals": 2, "shots": 1}}}}


def test_parser_rows_never_hold_fewer_shots_than_goals():
    rows, _ = replay_stats.rows_from_summed(_summary(), A)
    got = {(r["player"], r["key"]): r["value"] for r in rows}
    assert got[(A, "core.shots")] == 2.0 and got[(A, "core.goals")] == 2.0
    assert got[(B, "core.shots")] == 3.0  # a sane row stays as the parser gave it
    assert got[("team:1", "core.shots")] == 2.0  # the team's shots stay the sum of its players'
    assert got[("team:0", "core.shots")] == 3.0


def _stored(source: str, values: dict) -> list[dict]:
    return [{"player": A, "stat_key": k, "value": v, "source": source} for k, v in values.items()]


def test_rows_stored_before_the_fix_read_sane():
    # the parser's rows as stored: the shooting percentage is goals / shots = 200 %
    subtr = stat_list.site_values(_stored("subtr", {"core.goals": 2.0, "core.shots": 1.0}))[A]
    assert (subtr["core.goals"], subtr["core.shots"], subtr["core.shooting_percentage"]) == (2.0, 2.0, 100.0)
    # the stat site's own numbers of an uploaded replay: the same floor
    site = stat_list.site_values(_stored("replay", {"goals": 3.0, "shots": 2.0, "shooting_percentage": 150.0}))[A]
    assert (site["core.shots"], site["core.shooting_percentage"]) == (3.0, 100.0)
    # a sane game keeps its numbers
    fine = stat_list.site_values(_stored("subtr", {"core.goals": 1.0, "core.shots": 4.0}))[A]
    assert (fine["core.shots"], fine["core.shooting_percentage"]) == (4.0, 25.0)


def test_owner_values_of_a_stored_game_cap_the_shooting_percentage(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    try:
        rows = [{"player": A, "key": "core.goals", "value": 2.0, "is_owner": True, "team": 1},
                {"player": A, "key": "core.shots", "value": 1.0, "is_owner": True, "team": 1}]
        stats_store.write_stats(con, GUID_shots_fix, rows, "subtr", "old parser", played_at="2026-07-13 19:15:00")
        con.commit()
        values = stat_list.owner_match_values(con)[GUID_shots_fix]
        assert values["core.shots"] == 2.0 and values["core.shooting_percentage"] == 100.0
        # the stored row is not rewritten: the fix is at read time only
        assert con.execute("SELECT value FROM stat_values WHERE match_key = ? AND stat_key = 'core.shots'",
                           (GUID_shots_fix,)).fetchone()[0] == 1.0
    finally:
        con.close()
