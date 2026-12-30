"""matches.stat_table, the match view's one stat table and the Home card's
stat rows. One reference: the own rank band's median of the stat site's computed stats (stat_list.band_baseline, the
highlights' source too; no band picker, no rank_benchmarks rows). One own baseline, "your usual": the mean of the last
highlights.OWN_GAMES values on the playlist before the match (the highlight tiles' window). Only stats of the site set."""
import json
from datetime import datetime, timedelta
import pytest
from helpers_band_file import own_rank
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
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: (1300, 17, 1))
    cell = {SCORE: 400.0, BEHIND: 50.0, SPEED: 1600.0, "boost.bpm": 999.0}
    data = {"built_at": "2026-11-17T05:05:20+00:00", "playlists": {"13": {"champion": {"n_replays": 100, "stats": {
        k: {"median": v, "p25": v - 1, "p75": v + 1, "n": 400} for k, v in cell.items()}}}}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


@pytest.fixture
def no_band(tmp_path, monkeypatch):
    own_rank(monkeypatch)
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
                                       for k, v in values.items()]
                            + [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0}],
                            site_stats.SOURCE, "t", played_at=_at(i))
    if small is not None:
        stats_store.write_stats(con, key, [{"player": ME, "key": "boost.small_pads_stolen", "value": float(small),
                                            "is_owner": True}], "subtr", "t", played_at=_at(i))
    con.commit()
    return gid


def _row(con, gid):
    cols = [c[1] for c in con.execute("PRAGMA table_info(games)")]
    return dict(zip(cols, con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))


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
    assert score["label"] == "Boost stolen per 5 min" and 0 <= score["bar"] <= 1 and 0 <= score["band_tick"] <= 1
    assert rows[BEHIND]["value_text"] == "55%" and rows[BEHIND]["band_text"] == "50%" and rows[BEHIND]["bar"] == 0.55
    # no band median for saves: the band fields stay empty, the usual too (no earlier values)
    assert rows[SAVES]["band_text"] is None and rows[SAVES]["band_tick"] is None and rows[SAVES]["usual_text"] is None


def test_fewer_than_ten_earlier_games_give_no_usual(con, band_file):
    for i in range(highlights.OWN_MIN_GAMES - 1):
        _game(con, i, {SCORE: 100.0})
    gid = _game(con, 10, {SCORE: 300.0})
    row = matches.stat_table(con, _row(con, gid))["rows"][0]
    assert row["usual_n"] == highlights.OWN_MIN_GAMES - 1
    assert row["usual_text"] is None and row["usual_series"] is None and row["band_text"] == "400"


def test_no_band_file_gives_no_reference(con, no_band):
    for i in range(10):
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
    for i in range(10):
        _game(con, i, {SCORE: 100.0, BEHIND: 40.0})
    gid = _game(con, 10, {SCORE: 300.0, BEHIND: 55.0})
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert [r["key"] for r in page["table"]["rows"]] == [SCORE, BEHIND]
    assert matches.stat_table(con, _row(con, gid), matches.CARD_KEYS) is None  # no card rows


@pytest.mark.parametrize("base, usual, difference", [(1, "1.6", "+0.4"), (9, "9.6", "+0.4"), (10, "11", "0")])
def test_small_pads_use_the_same_mean_rule_as_other_counts(con, band_file, base, usual, difference):
    for i in range(10):
        _game(con, i, {SAVES: base + (i >= 4), SCORE: 300.0 + i})
    gid = _game(con, 20, {SAVES: base + 1, SCORE: 310.0})
    rows = {r["key"]: r for r in matches.stat_table(con, _row(con, gid))["rows"]}
    pads = rows[SAVES]
    assert (pads["value_text"], pads["usual_text"], pads["usual_diff_text"]) == (str(base + 1), usual, difference)
    assert (rows[SCORE]["usual_text"], rows[SCORE]["usual_diff_text"]) == ("305", "+5")
