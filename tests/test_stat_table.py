"""matches.stat_table, the match view's one stat table and the Home card's
stat rows. One reference: the own rank band's median of the stat site's computed stats (stat_list.band_baseline, the
highlights' source too; no band picker, no rank_benchmarks rows). One own baseline, "your usual": the mean of the last
highlights.OWN_GAMES values on the playlist before the match (the highlight tiles' window). Only stats of the site set."""
import json
from datetime import datetime, timedelta
import pytest
from backpost import db, highlights, matches, rank_benchmarks, site_stats, stat_list, stats_store

START = datetime(2026, 10, 1, 12, 0, 0)
ME = "Epic:me"
# kept stats (stat_list.KEPT): boost stolen (a count), small pads stolen (a small count, the parser's rows), the
# neutral third (%) and the distance to the ball (m)
SCORE, SAVES = "boost.amount_stolen", "boost.count_stolen_small"
BEHIND, SPEED = "positioning.percent_neutral_third", "positioning.avg_distance_to_ball"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


@pytest.fixture
def band_file(tmp_path, monkeypatch):
    """3v3 champion medians for score, behind the ball and speed (and boost.bpm, a hidden key); the own band is champion."""
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    monkeypatch.setattr(rank_benchmarks, "own_label", lambda con, pl, player_id=None: "Champion II")
    cell = {SCORE: 400.0, BEHIND: 50.0, SPEED: 1600.0, "boost.bpm": 999.0}
    data = {"built_at": "2026-11-17T05:05:20+00:00", "playlists": {"13": {"champion": {"n_replays": 100, "stats": {
        k: {"median": v, "p25": v - 1, "p75": v + 1, "n": 400} for k, v in cell.items()}}}}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


@pytest.fixture
def no_band(tmp_path, monkeypatch):
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    path = tmp_path / "empty_baseline.json"
    path.write_text(json.dumps({"playlists": {}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)


def _at(i):
    return (START + timedelta(hours=i)).strftime("%Y-%m-%d %H-%M-%S")


def _game(con, i, values, playlist=13):
    key = f"G-{playlist}-{i}"
    gid = db.insert_game(con, dict(path=f"{key}.replay", player_id=ME, played_at=_at(i), playlist_id=playlist,
                                   team_size=3, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                   active_seconds=290.0, game_key=key))
    values = dict(values)
    small = values.pop(SAVES, None)  # small pads stolen come from the parser's rows (boost.small_pads_stolen)
    stats_store.write_stats(con, key, [{"player": ME, "key": k, "value": float(v), "is_owner": True}
                                       for k, v in values.items()], site_stats.SOURCE, "t", played_at=_at(i))
    if small is not None:
        stats_store.write_stats(con, key, [{"player": ME, "key": "boost.small_pads_stolen", "value": float(small),
                                            "is_owner": True}], "subtr", "t", played_at=_at(i))
    con.commit()
    return gid


def _row(con, gid):
    cols = [c[1] for c in con.execute("PRAGMA table_info(games)")]
    return dict(zip(cols, con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))


def test_table_keys_are_the_site_set_without_boost_per_minute():
    """the table is the 13 kept stats of the site set; boost used per minute (boost.bpm) is not in it; the Home
    card keeps its highlights only (no card keys)."""
    assert matches.TABLE_KEYS == stat_list.KEPT and set(matches.TABLE_KEYS) <= set(stat_list.SITE_STATS)
    assert "boost.bpm" not in matches.TABLE_KEYS and not set(matches.TABLE_KEYS) & stat_list.HIDDEN
    assert matches.CARD_KEYS == ()


def test_band_names_are_in_full():
    assert matches.band_name("grand-champion") == "Grand Champion"
    assert matches.band_name("champion") == "Champion" and matches.band_name(None) is None


def test_rows_read_the_band_baseline_and_the_last_20_games(con, band_file):
    # 25 earlier games: the usual is the mean of the newest 20 (scores 105..124), not of all 25
    for i in range(25):
        _game(con, i, {SCORE: 100 + i, BEHIND: 40.0, SPEED: 1500.0})
    _game(con, 30, {SCORE: 9999, BEHIND: 99.0}, playlist=11)  # another playlist: never in the usual
    gid = _game(con, 40, {SCORE: 300.0, BEHIND: 55.0, SPEED: 1700.0, SAVES: 2.0})
    t = matches.stat_table(con, _row(con, gid))
    assert (t["band"], t["band_label"], t["own_label"], t["mode"], t["scope"], t["window"]) == (
        "champion", "Champion", "Champion II", "3v3", "3v3", highlights.OWN_GAMES)
    rows = {r["key"]: r for r in t["rows"]}
    # table order, only the keys the match holds
    assert [r["key"] for r in t["rows"]] == [SAVES, SCORE, BEHIND, SPEED]  # KEPT in SSL order
    score = rows[SCORE]
    assert score["value_text"] == "300" and score["band_text"] == "400" and score["band_diff_text"] == "−100"
    # As in highlights._shown: the usual 114.5 reads 115, ties away from zero, as every number
    assert score["usual_n"] == 20 and score["usual_text"] == "115" and score["usual_diff_text"] == "+185"
    assert score["usual_series"][0] == 105 and score["usual_series"][-2:] == [124, 300.0] and len(score["usual_series"]) == 21
    assert score["label"] == "Boost stolen" and 0 <= score["bar"] <= 1 and 0 <= score["band_tick"] <= 1
    assert rows[BEHIND]["value_text"] == "55%" and rows[BEHIND]["band_text"] == "50%" and rows[BEHIND]["bar"] == 0.55
    # no band median for saves: the band fields stay empty, the usual too (no earlier values)
    assert rows[SAVES]["band_text"] is None and rows[SAVES]["band_tick"] is None and rows[SAVES]["usual_text"] is None


def test_fewer_than_five_earlier_games_give_no_usual(con, band_file):
    for i in range(highlights.OWN_MIN_GAMES - 1):
        _game(con, i, {SCORE: 100.0})
    gid = _game(con, 10, {SCORE: 300.0})
    row = matches.stat_table(con, _row(con, gid))["rows"][0]
    assert row["usual_n"] == highlights.OWN_MIN_GAMES - 1
    assert row["usual_text"] is None and row["usual_series"] is None and row["band_text"] == "400"


def test_no_band_file_gives_no_reference(con, no_band):
    for i in range(6):
        _game(con, i, {SCORE: 100.0})
    gid = _game(con, 10, {SCORE: 300.0})
    t = matches.stat_table(con, _row(con, gid))
    assert t["band"] is None and t["band_label"] is None and t["own_label"] is None
    row = t["rows"][0]
    assert row["band_text"] is None and row["band_tick"] is None and row["usual_text"] == "100"


def test_a_match_without_any_table_stat_has_no_table(con, no_band):
    gid = _game(con, 1, {"boost.avg_amount": 40.0})
    game = _row(con, gid)
    for column in stat_list.REPLAY_KEYS:  # no games column either
        if column in game:
            game[column] = None
    assert matches.stat_table(con, game) is None


def test_match_detail_and_the_card_keys_carry_the_table(con, band_file, tmp_path):
    for i in range(6):
        _game(con, i, {SCORE: 100.0, BEHIND: 40.0})
    gid = _game(con, 10, {SCORE: 300.0, BEHIND: 55.0})
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert [r["key"] for r in page["table"]["rows"]] == [SCORE, BEHIND]
    assert matches.stat_table(con, _row(con, gid), matches.CARD_KEYS) is None  # no card rows


def test_the_usual_of_a_small_count_reads_one_decimal(con, band_file):
    """The "Your usual" of a small count (small pads stolen) reads one decimal (1.6, not a
    rounded 2); the band median and the match value keep the registry precision; boost stolen stays whole."""
    for i in range(10):
        _game(con, i, {SAVES: 1.0 if i % 5 < 2 else 2.0, SCORE: 300.0 + i})  # saves mean 1.6, score mean 304.5
    gid = _game(con, 20, {SAVES: 2.0, SCORE: 310.0})
    rows = {r["key"]: r for r in matches.stat_table(con, _row(con, gid))["rows"]}
    assert (rows[SAVES]["value_text"], rows[SAVES]["usual_text"], rows[SAVES]["usual_diff_text"]) == ("2", "1.6", "+0.4")
    assert rows[SCORE]["usual_text"] in ("304", "305") and "." not in rows[SCORE]["usual_diff_text"], rows[SCORE]
    assert matches.USUAL_ONE_DECIMAL == {"boost.count_stolen_small"}
