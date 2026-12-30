"""Behavioral tests for exact rank steps, 10-game means, per-5-min rates, no-rank wording, Session own-rank default,
and per-rank source dates. The rank file build has its tests in the test files of the rank tools."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import (
    app,
    brand,
    db,
    debrief,
    matches,
    progress,
    rank_benchmarks,
    site_stats,
    stat_list,
    stat_views,
    stats_store,
)
from backpost.metrics import METRICS
from conftest import SAMPLE
import helpers_band_file as band_file

OWNER = "Epic:exr" + "0" * 29
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
SONIC = "movement.percent_supersonic_speed"
SLIDES = "movement.count_powerslide"
SMALL = "boost.count_stolen_small"
STOLEN = "boost.amount_stolen"
DIST = "positioning.avg_distance_to_mates"


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _game(con, n: int, *, playlist: int = 11, days_ago: float = 1.0, won: int = 1,
          aligned: dict | None = None, subtr: dict | None = None, replay: dict | None = None,
          play_s: float = 300.0) -> int:
    played = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H-%M-%S")
    guid = f"{n:08X}FA4E00000000000000000077"
    row = {m: 1.0 for m in METRICS}
    row.update(
        path=str(SAMPLE.with_name(f"exact-{n}.replay")),
        player_id=OWNER,
        played_at=played,
        playlist_id=playlist,
        team_size=1 if playlist == 10 else (2 if playlist == 11 else 3),
        duration_s=play_s,
        won=won,
        own_score=3 if won else 1,
        opp_score=1 if won else 3,
        active_seconds=play_s,
        percent_supersonic_speed=14.0,
        amount_stolen=400.0,
        match_guid=guid,
        game_key=f"guid:{guid}|{OWNER}#{n}",
    )
    gid = db.insert_game(con, row)
    mk = stats_store.match_key_for_game(con, gid)
    aligned_rows = [{"player": OWNER, "key": k, "value": float(v), "is_owner": True, "team": 0, "name": "Owner"}
                    for k, v in (aligned or {}).items()]
    aligned_rows.append({"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": float(play_s)})
    stats_store.write_stats(con, mk, aligned_rows, site_stats.SOURCE, "v1", played_at=played)
    if subtr:
        stats_store.write_stats(
            con, mk,
            [{"player": OWNER, "key": k, "value": float(v), "is_owner": True, "team": 0, "name": "Owner"}
             for k, v in subtr.items()],
            "subtr", "v1", played_at=played,
        )
    if replay:
        stats_store.write_stats(
            con, mk,
            [{"player": OWNER, "key": k, "value": float(v), "is_owner": True, "team": 0, "name": "Owner"}
             for k, v in replay.items()],
            "replay", "v1", played_at=played,
        )
    con.commit()
    return gid


def test_no_rank_home_badge_and_match_view_never_claim_own_rank(tmp_path, monkeypatch):
    """Without a rank reading, Home shows 'Rank not read yet' with ref_known False, and Match view sets own None."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        gid = _game(con, 1, playlist=11, aligned={SONIC: 14.0})
        model = debrief.game_model(con, gid, include_stat_cards=True)
        assert model["stat_cards"] and all(s.get("ref_known") is False for s in model["stat_cards"] if s.get("ref_band"))

        detail = matches.match_detail(con, gid, tmp_path / "reports")
        rank = detail["rank"]
        assert rank["own"] is None and rank["own_label"] is None
        assert rank["used"] == "champion" and rank["default"] == ["champion"]
        assert not any(p["own"] for p in rank["picker"])
        assert not any(s["own"] for p in rank["picker"] for s in p.get("steps") or [])
    finally:
        con.close()

    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    card = api._latest_card(gid)
    assert card["band_label"] == rank_benchmarks.NO_RANK_LABEL == "Rank not read yet"
    assert card["rank_known"] is False


def test_exact_rank_steps_in_team_modes_and_whole_ranks_in_1v1_and_ends(tmp_path, monkeypatch):
    """Gold..Grand Champion in 2v2 and 3v3 use exact steps; Bronze, Silver, SSL, and all of 1v1 stay whole ranks."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for tier, want_team, want_1v1 in (
            (2, "bronze", "bronze"),
            (5, "silver", "silver"),
            (7, "gold-1", "gold"),
            (11, "platinum-2", "platinum"),
            (15, "diamond-3", "diamond"),
            (16, "champion-1", "champion"),
            (21, "grand-champion-3", "grand-champion"),
            (22, "ssl", "ssl"),
        ):
            assert rank_benchmarks.rank_key_from(11, (1200, tier, 1)) == want_team
            assert rank_benchmarks.rank_key_from(13, (1200, tier, 1)) == want_team
            assert rank_benchmarks.rank_key_from(10, (1200, tier, 1)) == want_1v1

        bands_2v2 = {b["key"]: b for b in progress.compare_bands(11)}
        bands_1v1 = {b["key"]: b for b in progress.compare_bands(10)}
        for parent in rank_benchmarks.STEP_PARENTS:
            assert [s["step"] for s in bands_2v2[parent]["steps"]] == ["I", "II", "III"]
            assert "steps" not in bands_1v1[parent]
        for whole in ("bronze", "silver", "ssl"):
            assert "steps" not in bands_2v2[whole]

        db.insert_mmr(con, 11, 1100, "psynet", OWNER, 16, 1)
        gid = _game(con, 1, playlist=11, aligned={SONIC: 14.0})
        rank = matches.match_detail(con, gid, tmp_path / "reports")["rank"]
        assert rank["own"] == "champion-1" and rank["used"] == "champion-1"
        assert rank["own_label"] == "Champion I"
        champ = next(p for p in rank["picker"] if p["band"] == "champion")
        assert [(s["band"], s["own"], s["used"]) for s in champ["steps"]] == [
            ("champion-1", True, True),
            ("champion-2", False, False),
            ("champion-3", False, False),
        ]
    finally:
        con.close()


def test_per_five_min_normalization_in_engine_reads_keeps_rank_marks(tmp_path):
    """The 3 per-5-min stats scale by 300 / play_duration in engine reads, keeping stored DB raw."""
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        ot = _game(
            con, 1, play_s=600.0,
            subtr={"powerslide.press_count": 80.0, "boost.small_pads_stolen": 12.0, "boost.amount_stolen": 510.0},
        )
        short = _game(
            con, 2, play_s=150.0,
            subtr={"powerslide.press_count": 20.0, "boost.small_pads_stolen": 3.0},
            replay={"amount_stolen": 150.0},
        )
        vals = stat_list.owner_match_values(con)
        ot_v = vals[stats_store.match_key_for_game(con, ot)]
        sh_v = vals[stats_store.match_key_for_game(con, short)]
        assert ot_v[SLIDES] == pytest.approx(40.0)
        assert ot_v[SMALL] == pytest.approx(6.0)
        assert ot_v[STOLEN] == pytest.approx(100.0)
        assert sh_v[SLIDES] == pytest.approx(40.0)
        assert sh_v[SMALL] == pytest.approx(6.0)
        assert sh_v[STOLEN] == pytest.approx(300.0)
        # Raw stored rows remain unscaled in SQLite
        raw_ps = con.execute(
            "SELECT value FROM stat_values WHERE match_key = ? AND stat_key = 'powerslide.press_count'",
            (stats_store.match_key_for_game(con, ot),),
        ).fetchone()[0]
        assert raw_ps == 80.0
    finally:
        con.close()

    # All 3 per-5-min stats keep their rank marks ('higher') in the shipped baseline
    for pid in (11, 13):
        for key in stat_list.PER_FIVE_KEYS:
            assert stat_list.better_side(pid, key) == "higher", (pid, key)


def test_ten_game_means_used_on_average_views_and_single_games_on_match_views(tmp_path, monkeypatch):
    """Average views (Progress, Session, Home Last session) read mean10; single-game Match view reads single-game stats."""
    # 1) Shipped baseline carries mean10 narrower than single-game IQR on kept stats
    shipped_single = stat_list.band_cell(11, "champion-1", averages=False)
    shipped_mean10 = stat_list.band_cell(11, "champion-1", averages=True)
    for key in (SONIC, SLIDES, STOLEN):
        iqr_single = shipped_single[key]["p75"] - shipped_single[key]["p25"]
        iqr_mean10 = shipped_mean10[key]["p75"] - shipped_mean10[key]["p25"]
        assert 0 < iqr_mean10 < iqr_single, (key, iqr_mean10, iqr_single)

    # 2) Distinct single-game vs mean10 numbers prove each view reads the right block
    path = tmp_path / "split_baseline.json"
    path.write_text(json.dumps({
        "built_at": "2026-12-01T00:00:00+00:00",
        "replay_dates": {"from": "2025-01-01", "to": "2026-04-01"},
        "playlists": {"11": {
            "champion": {
                "n_replays": 600,
                "replay_dates": {"from": "2025-06-01", "to": "2026-04-01"},
                "stats": {SONIC: {"median": 12.0, "p25": 8.0, "p75": 16.0, "n": 2000}},
                "mean10": {SONIC: {"median": 12.5, "p25": 10.5, "p75": 13.5, "n": 2000}},
            },
            "ssl": {
                "n_replays": 600,
                "replay_dates": {"from": "2025-06-01", "to": "2026-04-01"},
                "stats": {SONIC: {"median": 19.0, "p25": 15.0, "p75": 23.0, "n": 2000}},
                "mean10": {SONIC: {"median": 19.0, "p25": 17.5, "p75": 20.5, "n": 2000}},
            },
        }},
    }), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)

    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        db.insert_mmr(con, 11, 1100, "psynet", OWNER, 16, 1)
        gids = []
        for i in range(14):
            gids.append(_game(con, i + 1, days_ago=20 - i, aligned={SONIC: 14.0 + (i % 2)}))
        # Progress bands & band_position use mean10 (10.5..13.5)
        bands = progress.rank_bands(con, 11, SONIC)
        assert (bands[0]["lo"], bands[0]["hi"]) == (10.5, 13.5)
        bp = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
        row = next(s for s in bp["stats"] if s["key"] == SONIC)
        assert (row["lo"], row["hi"]) == (10.5, 13.5)
        # Home Last session (averages=True) uses mean10 (12.5); Match All stats uses single-game stats (12.0)
        avg_sum = stat_list.owner_summary(con, gids[-2:], averages=True)
        single_tbl = stat_list.match_stat_list(con, gids[-1])
        assert avg_sum["baseline"][SONIC] == 12.5
        assert single_tbl["baseline"][SONIC] == 12.0
        # Session rank_gap divides by mean10 width (3.0) from mean10 median (12.5), not single-game (8.0 / 12.0)
        su = stat_views.session_usual(con, gids[-2:])
        srow = next(r for r in su["rows"] if r["key"] == SONIC)
        assert srow["rank_gap"] == pytest.approx(abs(14.5 - 12.5) / 3.0, abs=0.01)
    finally:
        con.close()


def test_session_starts_on_own_exact_rank_and_none_without_reading(tmp_path, monkeypatch):
    """Session starts on own exact step when known, None without a rank reading, and always offers the picker."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(12):
            _game(con, i + 1, days_ago=20 - i, aligned={SONIC: 12.0 + (i % 2), DIST: 1500.0 + 50.0 * (i % 2)})
        tonight = [
            _game(con, 100, days_ago=0.2, aligned={SONIC: 15.0, DIST: 1650.0}),
            _game(con, 101, days_ago=0.1, aligned={SONIC: 15.5, DIST: 1680.0}),
        ]
        # No rank reading: band is None, own_band is None, picker still lists all 8 ranks
        no_rank = stat_views.session_usual(con, tonight)
        assert no_rank["state"] == "ready"
        assert no_rank["band"] is None and no_rank["own_band"] is None
        assert [b["key"] for b in no_rank["bands"]] == list(rank_benchmarks.BAND_ORDER)

        # User can still pick any exact step when no rank reading exists
        picked = stat_views.session_usual(con, tonight, band="diamond-2")
        assert picked["band"]["key"] == "diamond-2" and picked["band"]["label"] == "Diamond II"

        # With Champion I (tier 16): defaults to champion-1
        db.insert_mmr(con, 11, 1100, "psynet", OWNER, 16, 1)
        con.commit()
        own = stat_views.session_usual(con, tonight)
        assert own["own_band"] == "champion-1"
        assert own["band"]["key"] == "champion-1" and own["band"]["label"] == "Champion I"
    finally:
        con.close()


def test_per_rank_source_dates_and_under_500_count_rule(tmp_path, monkeypatch):
    """Each rank cell carries its own replay_dates, and replays count is sent only when n_replays < 500."""
    path = tmp_path / "dates_baseline.json"
    path.write_text(json.dumps({
        "built_at": "2026-12-01T00:00:00+00:00",
        "replay_dates": {"from": "2024-01-01", "to": "2026-04-01"},
        "playlists": {"13": {
            "champion": {
                "n_replays": 500,
                "replay_dates": {"from": "2025-06-14", "to": "2026-04-29"},
                "stats": {SONIC: {"median": 12.0, "p25": 9.0, "p75": 15.0, "n": 2000}},
                "mean10": {SONIC: {"median": 12.0, "p25": 10.5, "p75": 13.5, "n": 2000}},
            },
            "grand-champion-3": {
                "n_replays": 356,
                "replay_dates": {"from": "2025-06-13", "to": "2026-04-28"},
                "stats": {SONIC: {"median": 16.0, "p25": 13.0, "p75": 19.0, "n": 716}},
                "mean10": {SONIC: {"median": 16.0, "p25": 14.5, "p75": 17.5, "n": 716}},
            },
            "grand-champion": {
                "n_replays": 1200,
                "replay_dates": {"from": "2025-06-01", "to": "2026-04-29"},
                "stats": {SONIC: {"median": 15.0, "p25": 12.0, "p75": 18.0, "n": 4000}},
                "mean10": {SONIC: {"median": 15.0, "p25": 13.5, "p75": 16.5, "n": 4000}},
            },
        }},
    }), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)

    assert stat_list.band_dates(13, "champion") == {"from": "2025-06-14", "to": "2026-04-29"}
    assert stat_list.band_dates(13, "grand-champion-3") == {"from": "2025-06-13", "to": "2026-04-28"}

    bands = {b["key"]: b for b in progress.compare_bands(13)}
    assert bands["champion"]["replays"] is None
    assert bands["champion"]["dates"] == {"from": "2025-06-14", "to": "2026-04-29"}
    gc3 = next(s for s in bands["grand-champion"]["steps"] if s["key"] == "grand-champion-3")
    assert gc3["replays"] == 356
    assert gc3["dates"] == {"from": "2025-06-13", "to": "2026-04-28"}

    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        db.insert_mmr(con, 13, 1800, "psynet", OWNER, 21, 1)
        gid = _game(con, 1, playlist=13, aligned={SONIC: 15.0})
        rank = matches.match_detail(con, gid, tmp_path / "reports")["rank"]
        assert rank["used"] == "grand-champion-3"
        assert rank["replays"] == 356
        assert rank["dates"] == {"from": "2025-06-13", "to": "2026-04-28"}
    finally:
        con.close()


def test_the_match_view_compares_with_the_picked_step(tmp_path, monkeypatch):
    """The approved rank plan: every page uses the picked I, II or III. The Match view answers for it, in the rank block
    and in the stat table, also when it is not the player's own step; 1v1 has whole ranks only."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    band_file.use(monkeypatch, tmp_path, {
        11: {"diamond-2": {SONIC: 8.0}, "champion": {SONIC: 12.0}, "champion-1": {SONIC: 11.0}, "champion-3": {SONIC: 13.0}},
        10: {"diamond": {SONIC: 9.0}, "champion": {SONIC: 12.0}}})
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        db.insert_mmr(con, 11, 1100, "psynet", OWNER, 16, 1)  # Champion I
        gid = _game(con, 1, aligned={SONIC: 14.0})
        for band, label, median in ((None, "Champion I", 11), ("champion-3", "Champion III", 13),
                                    ("diamond-2", "Diamond II", 8), ("champion", "Champion", 12)):
            page = matches.match_detail(con, gid, tmp_path / "reports", band=band)
            want = band or "champion-1"
            rank, table = page["rank"], page["table"]
            assert (rank["used"], rank["used_label"], rank["own"]) == (want, label, "champion-1"), rank
            assert (table["band"], table["band_label"]) == (want, label)
            assert [(r["key"], r["band_median"]) for r in table["rows"]] == [(SONIC, median)], want
        solo = _game(con, 2, playlist=10, aligned={SONIC: 14.0})
        assert matches.match_detail(con, solo, tmp_path / "reports", band="diamond-2")["rank"]["used"] == "diamond"
    finally:
        con.close()


def test_a_match_without_a_play_time_shows_no_per_five_minute_stat(tmp_path, monkeypatch):
    """The approved rank plan labels the three stats per 5 min. A match with no stored play time cannot give that
    number, so no page shows its whole total under the label; the games column of boost stolen is such a total."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        totals = {"powerslide.press_count": 80.0, "boost.small_pads_stolen": 12.0, "boost.amount_stolen": 510.0}
        timed = _game(con, 1, days_ago=2.0, aligned={SONIC: 14.0}, subtr=totals)
        untimed = _game(con, 2, days_ago=1.0, aligned={SONIC: 14.0}, subtr=totals)
        con.execute("DELETE FROM stat_values WHERE match_key = ? AND stat_key = ?",
                    (stats_store.match_key_for_game(con, untimed), stat_list.PLAY))
        con.commit()
        for gid, want in ((timed, {SONIC, SLIDES, SMALL, STOLEN}), (untimed, {SONIC})):
            page = matches.match_detail(con, gid, tmp_path / "reports")
            assert {r["key"] for r in page["table"]["rows"]} == want
            assert set(stat_list.match_stat_list(con, gid)["values"][OWNER]) == want
            assert "benchmarks" not in page
            game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
            assert [s["metric"] for s in matches.home_insights(con, game)["stats"]] == ["percent_supersonic_speed"]
    finally:
        con.close()


@pytest.mark.parametrize("tier, label", [(None, None), (17, "Champion II")])
def test_the_session_and_the_match_list_name_no_rank_before_a_reading(tmp_path, monkeypatch, tier, label):
    """The approved rank plan: with no rank reading no page says Champion. The Session page and the rows of the match
    list then carry no rank name; with a reading they carry the exact one."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        if tier is not None:
            db.insert_mmr(con, 11, 1150, "psynet", OWNER, tier, 1)
        _game(con, 1, days_ago=0.1, aligned={SONIC: 14.0})
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
                          tuple((NOW - timedelta(days=d)).isoformat() for d in (0.2, 0.0, 0.2)))
        con.commit()
        session = app.session_detail(con, cur.lastrowid, tmp_path / "reports")
        assert [c["replay"] for c in session["cards"]] == [True], session["cards"]
        assert (session["band_label"], session["own_label"]) == (label, label)
        listed = matches.match_list(con, tmp_path / "reports")["sessions"][0]["rows"]
        assert [g["band_label"] for g in listed] == [label]
    finally:
        con.close()


def test_missing_3v3_grand_champion_3_falls_back_to_whole_grand_champion_on_every_page(tmp_path, monkeypatch):
    """Owner rule (Dec 23): 3v3 grand-champion-3 is omitted from the shipped rank file, so every page that names the
    compared rank resolves it to whole grand-champion ('Grand Champion') with no empty step button."""
    from backpost import benchmarks
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        db.insert_mmr(con, 13, 1800, "psynet", OWNER, 21, 2)  # 3v3 Grand Champion III
        gids = [_game(con, i + 1, playlist=13, days_ago=14 - i, aligned={SONIC: 15.0 + (i % 3)}) for i in range(12)]
        cur = con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            tuple((NOW - timedelta(days=d)).isoformat() for d in (3.0, 2.0, 3.0)),
        )
        con.commit()
        gid = gids[-1]

        # Match view: own/used resolve to whole grand-champion; picker omits empty III step
        detail = matches.match_detail(con, gid, tmp_path / "reports")
        rank, table = detail["rank"], detail["table"]
        assert (rank["own"], rank["used"], rank["used_label"]) == ("grand-champion", "grand-champion", "Grand Champion")
        assert rank["own_label"] == "Grand Champion III"
        assert (table["band"], table["band_label"]) == ("grand-champion", "Grand Champion")
        gc_picker = next(p for p in rank["picker"] if p["band"] == "grand-champion")
        assert [s["band"] for s in gc_picker["steps"]] == ["grand-champion-1", "grand-champion-2"]
        # Explicit pick of missing step still resolves cleanly to whole grand-champion
        explicit = matches.match_detail(con, gid, tmp_path / "reports", band="grand-champion-3")
        assert (explicit["rank"]["used"], explicit["rank"]["used_label"]) == ("grand-champion", "Grand Champion")

        # Session: usual comparison and session_detail band_label resolve to Grand Champion; no empty III step
        usual = stat_views.session_usual(con, gids[-2:])
        assert usual["own_band"] == "grand-champion"
        assert usual["band"]["key"] == "grand-champion" and usual["band"]["label"] == "Grand Champion"
        gc_sbands = next(b for b in usual["bands"] if b["key"] == "grand-champion")
        assert [s["key"] for s in gc_sbands["steps"]] == ["grand-champion-1", "grand-champion-2"]
        sdetail = app.session_detail(con, cur.lastrowid, tmp_path / "reports")
        assert sdetail["band_label"] == "Grand Champion"
        assert sdetail["own_label"] == "Grand Champion III"

        # Progress: compare_bands, own_band, picked_band, and moving resolve to Grand Champion with no empty III step
        pg = progress.progress(con, "3v3", "all", now=NOW)
        assert pg["own_band"] == "grand-champion" and pg["compare"] == "grand-champion" and pg["band"] is None
        assert pg["moving"]["base_band"] == "grand-champion" and pg["moving"]["base_label"] == "Grand Champion"
        pg_pick = progress.progress(con, "3v3", "all", band="grand-champion-3", now=NOW)
        assert pg_pick["compare"] == "grand-champion" and pg_pick["band"] is None
        assert pg_pick["moving"]["base_band"] == "grand-champion" and pg_pick["moving"]["base_label"] == "Grand Champion"
        gc_pbands = next(b for b in pg["bands"] if b["key"] == "grand-champion")
        assert [s["key"] for s in gc_pbands["steps"]] == ["grand-champion-1", "grand-champion-2"]

        # Debrief / benchmarks: own_reference and debrief.reference resolve to Grand Champion
        game_row = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
        ref = debrief.reference(con, game_row)
        assert ref["label"] == "Grand Champion"
        own_ref = benchmarks.own_reference(con, 13)
        assert own_ref["band"] == "grand-champion" and own_ref["label"] == "Grand Champion"

        # 2v2 Grand Champion still keeps all three steps
        gc_2v2 = next(b for b in progress.compare_bands(11) if b["key"] == "grand-champion")
        assert [s["key"] for s in gc_2v2["steps"]] == ["grand-champion-1", "grand-champion-2", "grand-champion-3"]
    finally:
        con.close()
