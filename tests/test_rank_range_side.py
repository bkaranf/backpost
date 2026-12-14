"""One range rule for a difference against a rank (p25..p75 inclusive = neutral) and rank choice on a match.

Covers:
- stat_list.range_side (boundary inclusivity, precision as shown, missing/malformed inputs, no better side)
- stat_list.variance (with range -> neutral/better/worse/flat; without range -> even/better/worse/flat)
- stat_list.owner_summary (Home stat summary `side` map)
- highlights.band_good and highlight tiles (inside range -> None, outside -> True/False, own_good stays None)
- stat_views.session_usual and stat_views.band_position (`side` follows range_side)
- matches.stat_table, matches.match_list highlight line, matches.match_detail (rank picker + chosen rank)
- report_data Positioning rows and Speed bars (rank values, diffs, sides following chosen rank)
- app.Api.match(id, rank) and app.Api.match_stats(id, rank) (valid rank, invalid rank ignored, omitted = default)
- 1v1 match answers without rank data and without a side.
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from backpost import (
    app, brand, db, highlights, matches, rank_benchmarks, site_stats, stat_list, stat_views, stats_store,
)
from backpost.metrics import METRICS
from conftest import SAMPLE

OWNER = "Epic:me"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
SONIC = "movement.percent_supersonic_speed"
SLOW = "movement.percent_slow_speed"
FAST = "movement.percent_boost_speed"
SMALL = "boost.count_stolen_small"
LENGTH = "movement.avg_powerslide_duration"
LOW_AIR = "movement.percent_low_air"
DEF_HALF = "positioning.percent_defensive_half"
BEHIND = "positioning.percent_behind_ball"
HIGH_AIR = "movement.percent_high_air"


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / brand.DB_NAME)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _game(con, n, *, playlist=11, def_half=55.0, behind=68.0, sonic=15.0, days=1):
    played = (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H-%M-%S")
    guid = f"{n:08X}FA4E00000000000000000022"
    row = {m: 1.0 for m in METRICS}
    row.update(
        path=str(SAMPLE.with_name(f"rr-{n}.replay")),
        player_id=OWNER,
        played_at=played,
        playlist_id=playlist,
        team_size=1 if playlist == 10 else 2 if playlist == 11 else 3,
        duration_s=300.0,
        won=1,
        own_score=3,
        opp_score=1,
        active_seconds=290.0,
        percent_defensive_half=def_half,
        percent_behind_ball=behind,
        percent_supersonic_speed=sonic,
        match_guid=guid,
        game_key=f"guid:{guid}|{OWNER}#{n}",
    )
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _write_aligned(con, gid, values: dict[str, float], play=300.0):
    mk = stats_store.match_key_for_game(con, gid)
    rows = [{"player": OWNER, "key": k, "value": float(v), "is_owner": True, "team": 0, "name": "Player One"}
            for k, v in values.items()]
    rows.append({"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": play})
    stats_store.write_stats(con, mk, rows, site_stats.SOURCE, "v1")
    con.commit()


def _store_detail(con, gid, speed: dict):
    from backpost import match_store
    game = dict(con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone())
    detail = {
        "version": match_store.DETAIL_VERSION,
        "match_guid": game["match_guid"],
        "map": "Stadium_P",
        "overtime": False,
        "length_s": 300,
        "boost": [[0, 33.0], [150, 50.0], [300, 10.0]],
        "marks": [],
        "goals": [],
        "cells": [[5, 3, 20.0], [6, 10, 15.0]],
        "speed": speed,
        "players": [{"name": "Player One", "team": 0, "score": 400, "goals": 2, "assists": 1, "saves": 1, "shots": 4,
                     "remote_id": OWNER, "is_bot": False}],
    }
    match_store.write(con, gid, detail)
    con.commit()


def _ladder_baseline(tmp_path, monkeypatch):
    """8-rank 2v2 baseline file with well-separated ranges for Platinum vs Champion."""
    playlists = {"11": {}}
    for i, b in enumerate(rank_benchmarks.BAND_ORDER):
        # Monotonic higher: SONIC (10 + 2*i), SMALL (2 + 2*i), HIGH_AIR (4 + 2*i)
        # Monotonic lower: SLOW (60 - 3*i), LENGTH (0.50 - 0.03*i), DEF_HALF (62 - 2*i)
        # Flat (no better side): FAST (40), LOW_BOOST (25), BEHIND (65)
        playlists["11"][b] = {
            "n_replays": 200,
            "stats": {
                SONIC: {"median": 10.0 + 2 * i, "p25": 8.0 + 2 * i, "p75": 12.0 + 2 * i, "n": 400},
                SLOW: {"median": 60.0 - 3 * i, "p25": 56.0 - 3 * i, "p75": 64.0 - 3 * i, "n": 400},
                FAST: {"median": 40.0, "p25": 35.0, "p75": 45.0, "n": 400},
                SMALL: {"median": 2.0 + 2 * i, "p25": 1.0 + 2 * i, "p75": 3.0 + 2 * i, "n": 400},
                LENGTH: {"median": 0.50 - 0.03 * i, "p25": 0.45 - 0.03 * i, "p75": 0.55 - 0.03 * i, "n": 400},
                LOW_AIR: {"median": 25.0, "p25": 20.0, "p75": 30.0, "n": 400},
                DEF_HALF: {"median": 62.0 - 2 * i, "p25": 58.0 - 2 * i, "p75": 66.0 - 2 * i, "n": 400},
                BEHIND: {"median": 65.0, "p25": 60.0, "p75": 70.0, "n": 400},
                HIGH_AIR: {"median": 4.0 + 2 * i, "p25": 2.0 + 2 * i, "p75": 6.0 + 2 * i, "n": 400},
            },
        }
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"built_at": "2026-11-28T00:00:00+00:00", "playlists": playlists}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: (1300, 18, 1))
    return path


# ---------------------------------------------------------------- unit tests: range_side & variance

@pytest.mark.parametrize("value, lo, hi, direction, expected", [
    (15, 10, 20, "higher", "neutral"),
    (10, 10, 20, "higher", "neutral"),     # lo inclusive
    (20, 10, 20, "higher", "neutral"),     # hi inclusive
    (21, 10, 20, "higher", "better"),
    (9, 10, 20, "higher", "worse"),
    (9, 10, 20, "lower", "better"),
    (21, 10, 20, "lower", "worse"),
    (15, 10, 20, "lower", "neutral"),
    (21, 10, 20, None, None),              # no better side
    (21, 10, 20, "flat", None),
    (21, None, 20, "higher", None),        # missing lo
    (21, 10, None, "higher", None),        # missing hi
    (None, 10, 20, "higher", None),        # missing value
    (True, 10, 20, "higher", None),        # bool rejected
    (float("nan"), 10, 20, "higher", None),
    (15, 20, 10, "higher", None),          # inverted bounds
    (1e12, 10, 20, "higher", "better"),    # very large value
])
def test_range_side_boundaries_and_malformed_inputs(value, lo, hi, direction, expected):
    assert stat_list.range_side(value, lo, hi, direction) == expected


def test_range_side_compares_at_shown_precision():
    w = stat_list.SITE_STATS[SONIC]  # precision 0, unit '%'
    # 12.4 rounds to 12 == hi 12.2 (rounds to 12) -> neutral; 12.6 rounds to 13 > 12 -> better
    assert stat_list.range_side(12.4, 8.0, 12.2, "higher", w) == "neutral"
    assert stat_list.range_side(12.6, 8.0, 12.2, "higher", w) == "better"
    assert stat_list.range_side(7.6, 8.2, 12.2, "higher", w) == "neutral"
    assert stat_list.range_side(7.4, 8.2, 12.2, "higher", w) == "worse"


def test_variance_with_and_without_range():
    w = stat_list.SITE_STATS[SONIC]
    # With range: inside [10, 20] including 0 diff -> neutral; outside -> better/worse
    assert stat_list.variance(w, 15, 15, "higher", 10, 20)["side"] == "neutral"
    assert stat_list.variance(w, 18, 15, "higher", 10, 20)["side"] == "neutral"
    assert stat_list.variance(w, 25, 15, "higher", 10, 20)["side"] == "better"
    assert stat_list.variance(w, 5, 15, "higher", 10, 20)["side"] == "worse"
    assert stat_list.variance(w, 25, 15, None, 10, 20)["side"] == "flat"
    # Without range: keeps 'even' / 'better' / 'worse' / 'flat'
    assert stat_list.variance(w, 15, 15, "higher")["side"] == "even"
    assert stat_list.variance(w, 18, 15, "higher")["side"] == "better"
    assert stat_list.variance(w, 12, 15, "higher")["side"] == "worse"
    assert stat_list.variance(w, 18, 15, None)["side"] == "flat"


# ---------------------------------------------------------------- engine surfaces: range rule

def test_home_stat_summary_sends_range_side(con, tmp_path, monkeypatch):
    _ladder_baseline(tmp_path, monkeypatch)
    # Champion (i=5): SONIC [18, 22], HIGH_AIR [12, 16], LOW_AIR [20, 30] (no better side)
    gid = _game(con, 1, playlist=11)
    _write_aligned(con, gid, {SONIC: 20.0, HIGH_AIR: 22.0, LOW_AIR: 50.0})
    got = stat_list.owner_summary(con, [gid])
    assert got["side"][SONIC] == "neutral"
    assert got["side"][HIGH_AIR] == "better"
    assert got["side"][LOW_AIR] is None
    assert got["better"][SONIC] == "higher" and got["baseline"][SONIC] == 20.0


def test_highlights_and_match_list_follow_range_rule(con, tmp_path, monkeypatch):
    _ladder_baseline(tmp_path, monkeypatch)
    monkeypatch.setattr(highlights, "pick_highlights", lambda cands, limit: cands[:limit])
    # Champion (i=5): SONIC [18, 22], HIGH_AIR [12, 16], LOW_AIR flat
    gid = _game(con, 1, playlist=11)
    _write_aligned(con, gid, {SONIC: 20.0, HIGH_AIR: 22.0, LOW_AIR: 50.0})
    game = dict(con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone())
    hs = {h["key"]: h for h in highlights.match_highlights(con, game, limit=10)}
    assert hs[SONIC]["band_good"] is None and hs[SONIC]["own_good"] is None
    assert hs[HIGH_AIR]["band_good"] is True and hs[HIGH_AIR]["own_good"] is None
    assert hs[LOW_AIR]["band_good"] is None
    # Matches list highlight line uses the same rule
    gid2 = _game(con, 2, playlist=11)
    _write_aligned(con, gid2, {SONIC: 21.0})  # inside Champion [18, 22] -> band_good None
    ml = matches.match_list(con, tmp_path / "reports")
    rows = [r for s in ml["sessions"] for r in s["rows"] if r.get("game_id") == gid2]
    assert rows and rows[0]["highlight"]["band_good"] is None


def test_session_table_follows_range_rule(con, tmp_path, monkeypatch):
    _ladder_baseline(tmp_path, monkeypatch)
    # Champion own -> band above is Grand Champion (i=6):
    # HIGH_AIR [14, 18] higher, SONIC [20, 24] higher, LOW_AIR [20, 30] flat
    for i in range(12):
        gid = _game(con, 10 + i, playlist=11, days=20 - i)
        _write_aligned(con, gid, {HIGH_AIR: 10.0 + (i % 2), SONIC: 10.0 + (i % 2), LOW_AIR: 10.0 + (i % 2)})
    s1 = _game(con, 50, playlist=11, days=1)
    _write_aligned(con, s1, {HIGH_AIR: 16.0, SONIC: 28.0, LOW_AIR: 40.0})
    got = stat_views.session_usual(con, [s1])
    by = {r["key"]: r for r in got["rows"]}
    assert by[HIGH_AIR]["side"] == "neutral"   # 16 inside [14, 18]
    assert by[SONIC]["side"] == "better"       # 28 > 24
    assert by[LOW_AIR]["side"] is None         # no better side


def test_stat_table_positioning_and_speed_follow_range_rule_and_chosen_rank(con, tmp_path, monkeypatch):
    _ladder_baseline(tmp_path, monkeypatch)
    # Champion (i=5): SONIC [18, 22] med 20, SLOW [41, 49] med 45 (lower), FAST [35, 45] med 40 (flat),
    #                 DEF_HALF [48, 56] med 52 (lower), BEHIND [60, 70] med 65 (flat)
    # Platinum (i=3): SONIC [14, 18] med 16, SLOW [47, 55] med 51 (lower), FAST [35, 45] med 40 (flat),
    #                 DEF_HALF [52, 60] med 56 (lower), BEHIND [60, 70] med 65 (flat)
    gid = _game(con, 1, playlist=11, def_half=50.0, behind=65.0, sonic=20.0)
    _write_aligned(con, gid, {SONIC: 20.0, HIGH_AIR: 14.0, LOW_AIR: 25.0})
    # Speed shares: slow=44%, boost=36%, supersonic=20%
    _store_detail(con, gid, {"slow": 44.0, "boost": 36.0, "supersonic": 20.0})
    monkeypatch.setattr(highlights, "pick_highlights", lambda cands, limit: cands[:limit])

    api = app.Api(str(tmp_path / brand.DB_NAME), str(tmp_path / "reports"))
    default = api.match(gid)
    plat = api.match(gid, "platinum")
    invalid = api.match(gid, "not-a-rank")

    # Invalid rank is ignored (matches default)
    assert invalid["rank"]["used"] == default["rank"]["used"] == "champion"
    assert invalid["table"] == default["table"]

    # Picker rows: all 8 ranks, marking own and used
    picker = plat["rank"]["picker"]
    assert [p["band"] for p in picker] == list(rank_benchmarks.BAND_ORDER)
    assert [p["band"] for p in picker if p["own"]] == ["champion"]
    assert [p["band"] for p in picker if p["used"]] == ["platinum"]
    assert plat["rank"]["used"] == "platinum" and plat["rank"]["own"] == "champion"

    # Stat table: SONIC 20% is neutral vs Champion [18, 22], better vs Platinum [14, 18]
    def_rows = {r["key"]: r for r in default["table"]["rows"]}
    plat_rows = {r["key"]: r for r in plat["table"]["rows"]}
    assert def_rows[SONIC]["side"] == "neutral" and def_rows[SONIC]["better"] == "higher"
    assert plat_rows[SONIC]["side"] == "better" and plat_rows[SONIC]["band_median"] == 16
    assert def_rows[LOW_AIR]["side"] is None

    # Highlights follow chosen rank too
    def_hl = {h["key"]: h for h in default["highlights"]}
    plat_hl = {h["key"]: h for h in plat["highlights"]}
    assert def_hl[SONIC]["band"] == "champion" and def_hl[SONIC]["band_good"] is None
    assert plat_hl[SONIC]["band"] == "platinum" and plat_hl[SONIC]["band_good"] is True

    # Positioning rows: DEF_HALF 50% is neutral vs Champion [48, 56], better vs Platinum [52, 60] (lower)
    def_pos = {r["metric"]: r for r in default["positioning"]["rows"]}
    plat_pos = {r["metric"]: r for r in plat["positioning"]["rows"]}
    assert (def_pos["percent_defensive_half"]["ref_value"], def_pos["percent_defensive_half"]["diff"],
            def_pos["percent_defensive_half"]["diff_text"], def_pos["percent_defensive_half"]["side"]) == (
        52, -2, "−2", "neutral")
    assert (plat_pos["percent_defensive_half"]["ref_value"], plat_pos["percent_defensive_half"]["diff"],
            plat_pos["percent_defensive_half"]["diff_text"], plat_pos["percent_defensive_half"]["side"]) == (
        56, -6, "−6", "better")
    assert def_pos["percent_behind_ball"]["side"] is None  # flat

    # Speed bars: slow 44% is neutral vs Champion [41, 49], better vs Platinum [47, 55] (lower)
    #             supersonic 20% is neutral vs Champion [18, 22], better vs Platinum [14, 18] (higher)
    #             boost (Fast) 36% is flat -> None
    def_sp = {b["key"]: b for b in default["speed"]["bars"]}
    plat_sp = {b["key"]: b for b in plat["speed"]["bars"]}
    assert (def_sp["slow"]["ref_share"], def_sp["slow"]["diff"], def_sp["slow"]["side"]) == (45.0, -1, "neutral")
    assert (plat_sp["slow"]["ref_share"], plat_sp["slow"]["diff"], plat_sp["slow"]["side"]) == (51.0, -7, "better")
    assert (def_sp["supersonic"]["ref_share"], def_sp["supersonic"]["diff"], def_sp["supersonic"]["side"]) == (
        20.0, 0, "neutral")
    assert (plat_sp["supersonic"]["ref_share"], plat_sp["supersonic"]["diff"], plat_sp["supersonic"]["side"]) == (
        16.0, 4, "better")
    assert def_sp["boost"]["side"] is None and plat_sp["boost"]["side"] is None

    # Api.match_stats(id, rank) follows chosen rank on All stats
    ms_def = api.match_stats(gid)
    ms_plat = api.match_stats(gid, "platinum")
    ms_bad = api.match_stats(gid, "wood")
    assert ms_def["baseline_label"] == "Champion · 2v2 median"
    assert ms_bad["baseline_label"] == "Champion · 2v2 median"
    assert ms_plat["baseline_label"] == "Platinum · 2v2 median"
    assert ms_def["variance"][OWNER][SONIC]["side"] == "neutral"
    assert ms_plat["variance"][OWNER][SONIC]["side"] == "better"


def test_1v1_match_has_no_rank_data_and_no_side(con, tmp_path, monkeypatch):
    _ladder_baseline(tmp_path, monkeypatch)
    gid = _game(con, 1, playlist=10, def_half=50.0, behind=65.0, sonic=20.0)
    _write_aligned(con, gid, {SONIC: 20.0, SMALL: 10.0})
    _store_detail(con, gid, {"slow": 44.0, "boost": 36.0, "supersonic": 20.0})
    api = app.Api(str(tmp_path / brand.DB_NAME), str(tmp_path / "reports"))
    got = api.match(gid, "platinum")
    assert got["rank"] is None
    assert got["table"]["band"] is None
    assert all(r["side"] is None for r in got["table"]["rows"])
    assert all(r["side"] is None and r["ref_value"] is None for r in got["positioning"]["rows"])
    assert all(b["side"] is None and b["ref_share"] is None for b in got["speed"]["bars"])
    assert all(h["band_good"] is None and h["band"] is None for h in got["highlights"])
    ms = api.match_stats(gid, "platinum")
    assert ms["baseline"] == {} and ms["variance"] == {}
