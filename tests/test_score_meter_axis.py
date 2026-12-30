"""The single meters' axis: the post-match sheet's "This game" rows, the Home stat tiles, the live sheet's rows,
the live-only card and the match view's band rows draw a bar and its reference tick on one axis that holds both.
- Score: the axis is 600 while the score and the reference are at most 600, else the next multiple of
  300 at or above the larger one (675 against 489: axis 900, bar 0.75, tick 0.543).
- Count meters (shots floor 5, saves floor 4, the live sheet's goals and assists floor 3): the largest
  of the floor, the value and the reference; under the floor the old shares.
- Every other meter keeps its axis."""
import json
import sqlite3

import pytest

from backpost import benchmarks, db, debrief, debrief_ui, matches, stat_list
from backpost.metrics import METRICS

OWNER = "Epic:me"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _band(monkeypatch, **medians):
    """The own band's medians of the 3v3 playlist (benchmarks.own_reference): the sheet's references."""
    ref = {"band": "champion", "label": "Champion", "values": medians}
    monkeypatch.setattr(benchmarks, "own_reference", lambda c, playlist, **_: ref if playlist == 13 else None)


def _game(con, score, **values):
    row = {m: 1.0 for m in METRICS}
    row.update(path="g1.replay", player_id=OWNER, played_at="2026-11-15 21-00-00", playlist_id=13, team_size=3,
               duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, score=score,
               match_guid=None, game_key=f"g1|{OWNER}", **values)
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _sheet(con, gid, key="score"):
    """The "This game" row of `key` (debrief._rows) and the Home tile of the same stat (game_model's
    stat_cards). The rows left the sheet payload; Home keeps its tiles."""
    model = debrief.game_model(con, gid, frames=False, include_stat_cards=True)
    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    game = dict(cur.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone())
    row = next(r for r in debrief._rows(con, game, None) if r["key"] == key)
    card = next(c for c in model["stat_cards"] if c["label"] == row["label"])
    return row, card, model


# --- score: the sheet and the Home tiles ---

def test_a_675_game_against_489_draws_on_a_900_axis(con, monkeypatch):
    _band(monkeypatch, score=489.0)
    row, card, _ = _sheet(con, _game(con, 675.0))
    assert row["scale_max"] == 900, "the next multiple of 300 at or above 675"
    assert row["bar"] == 0.75, "the bar is not full"
    assert row["tick"] == pytest.approx(0.5433, abs=1e-4) and row["tick"] == pytest.approx(489 / 900)
    assert (card["bar"], card["tick"]) == (row["bar"], row["tick"]), "the Home tile draws the sheet's meter"


@pytest.mark.parametrize("score, axis", [(900.0, 900), (901.0, 1200), (600.0, 600), (601.0, 900)])
def test_the_score_axis_steps_by_300_over_600(con, monkeypatch, score, axis):
    _band(monkeypatch, score=300.0)
    row, _, _ = _sheet(con, _game(con, score))
    assert (row["scale_max"], row["bar"], row["tick"]) == (axis, score / axis, 300 / axis)


def test_a_score_under_its_reference_draws_a_bar_shorter_than_the_tick(con, monkeypatch):
    _band(monkeypatch, score=700.0)
    row, card, _ = _sheet(con, _game(con, 650.0))
    assert row["scale_max"] == 900, "the reference above 600 sets the step"
    assert (row["bar"], row["tick"]) == (pytest.approx(650 / 900), pytest.approx(700 / 900))
    assert row["bar"] < row["tick"] and card["bar"] < card["tick"]


def test_a_400_game_against_450_keeps_the_600_axis(con, monkeypatch):
    _band(monkeypatch, score=450.0)
    row, card, _ = _sheet(con, _game(con, 400.0))
    assert row["scale_max"] == 600 and isinstance(row["scale_max"], int), "the 600 axis as before (fixtures unmoved)"
    assert (row["bar"], row["tick"]) == (400 / 600, 450 / 600)
    assert (card["bar"], card["tick"]) == (400 / 600, 450 / 600)


def test_a_sheet_with_no_reference_takes_the_score_alone(con, monkeypatch):
    monkeypatch.setattr(benchmarks, "own_reference", lambda c, playlist, **_: None)
    monkeypatch.setattr(benchmarks, "load", lambda *a, **k: {})  # no packaged GC benchmark either
    gid = _game(con, 750.0)
    over, _, _ = _sheet(con, gid)
    assert (over["ref"], over["tick"], over["scale_max"], over["bar"]) == (None, None, 900, 750 / 900)
    con.execute("UPDATE games SET score = 300 WHERE id = ?", (gid,))
    con.commit()
    low, _, _ = _sheet(con, gid)
    assert (low["tick"], low["scale_max"], low["bar"]) == (None, 600, 0.5)


# --- count meters: the sheet and the Home tiles ---

def test_a_7_shot_game_against_3_draws_a_full_bar_and_the_tick_at_3_of_7(con, monkeypatch):
    _band(monkeypatch, score=489.0, shots=3.0, saves=2.0)
    gid = _game(con, 400.0, shots=7.0, saves=6.0)
    shots, card, _ = _sheet(con, gid, "shots")
    assert (shots["scale_max"], shots["bar"], shots["tick"]) == (7.0, 1, 3 / 7)
    assert (card["bar"], card["tick"]) == (1, 3 / 7)
    saves, _, _ = _sheet(con, gid, "saves")
    assert (saves["scale_max"], saves["bar"], saves["tick"]) == (6.0, 1, 2 / 6)


def test_a_count_under_its_floor_keeps_the_old_shares(con, monkeypatch):
    _band(monkeypatch, score=489.0, shots=2.0, saves=1.0)
    gid = _game(con, 400.0, shots=3.0, saves=2.0)
    shots, _, _ = _sheet(con, gid, "shots")
    saves, _, _ = _sheet(con, gid, "saves")
    assert (shots["scale_max"], shots["bar"], shots["tick"]) == (5, 3 / 5, 2 / 5)
    assert (saves["scale_max"], saves["bar"], saves["tick"]) == (4, 2 / 4, 1 / 4)


def test_a_reference_over_the_floor_sets_the_count_axis(con, monkeypatch):
    _band(monkeypatch, score=489.0, shots=8.0)
    shots, _, _ = _sheet(con, _game(con, 400.0, shots=4.0), "shots")
    assert (shots["scale_max"], shots["bar"], shots["tick"]) == (8.0, 0.5, 1)


def test_the_percent_meters_keep_their_fixed_axes(con, monkeypatch):
    _band(monkeypatch, score=489.0, percent_supersonic_speed=15.0, percent_behind_ball=60.0)
    gid = _game(con, 900.0, percent_supersonic_speed=20.0, percent_behind_ball=70.0)
    sonic, _, _ = _sheet(con, gid, "percent_supersonic")
    behind, _, _ = _sheet(con, gid, "percent_behind_ball")
    assert (sonic["scale_max"], sonic["bar"], sonic["tick"]) == (25, 20 / 25, 15 / 25)
    assert (behind["scale_max"], behind["bar"], behind["tick"]) == (100, 0.7, 0.6)


# --- the live sheet (debrief_ui.live_rows) ---

LINE = {"score": 675, "goals": 5, "shots": 7, "saves": 2, "assists": 4}


def _live(line, band_values, rates=None):
    """The live sheet's rows by metric against the own band's medians (`band_values` None: no reference at all)."""
    band = None if band_values is None else {"label": "Champion median", "values": band_values}
    return {r["metric"]: r for r in debrief_ui.live_rows(rates or {}, line, None if band is None else 13, band=band,
                                                         rates=rates is not None)}


def test_the_live_sheet_uses_the_same_axes_and_its_goals_meter_does_not_raise():
    rows = _live(LINE, {"score": 489.0, "goals": 1.0, "shots": 3.0, "saves": 1.0, "assists": 1.0})
    shares = {m: (rows[m]["bar"], rows[m]["tick"]) for m in rows}
    assert shares["score"] == (0.75, pytest.approx(489 / 900))
    assert shares["goals"] == (1, 1 / 5), "goals over the live floor 3: the axis is 5"
    assert shares["shots"] == (1, 3 / 7)
    assert shares["saves"] == (2 / 4, 1 / 4), "under the floor 4: the old shares"
    assert shares["assists"] == (1, 1 / 4)


def test_the_live_sheet_keeps_the_old_shares_under_the_floors():
    line = {"score": 400, "goals": 2, "shots": 3, "saves": 1, "assists": 0}
    rows = _live(line, {"score": 450.0, "goals": 1.0, "shots": 2.0, "saves": 2.0, "assists": 1.0})
    assert {m: (r["bar"], r["tick"]) for m, r in rows.items()} == {
        "score": (400 / 600, 450 / 600), "goals": (2 / 3, 1 / 3), "shots": (3 / 5, 2 / 5), "saves": (1 / 4, 2 / 4),
        "assists": (0, 1 / 3)}


def test_the_live_score_steps_and_a_missing_reference_takes_the_score_alone():
    over = _live({"score": 901}, None)["score"]
    assert (over["bar"], over["tick"]) == (901 / 1200, None)
    assert _live({"score": 900}, None)["score"]["bar"] == 1
    assert _live({"score": 300}, None)["score"]["bar"] == 0.5, "the 600 axis"


def test_the_live_rate_rows_keep_their_fixed_axes():
    """The live-only card's rate rows (rates=True): avg_speed on 100 km/h, supersonic on 25 %."""
    from backpost import report
    uu = 54 / report.UU_TO_KMH  # 54 km/h in stored units
    rows = _live({"score": 400}, {"avg_speed": 50 / report.UU_TO_KMH, "percent_supersonic_speed": 15.0},
                 rates={"avg_speed": uu, "percent_supersonic_speed": 20.0})
    assert (rows["avg_speed"]["bar"], rows["avg_speed"]["tick"]) == (pytest.approx(0.54), pytest.approx(0.5))
    assert (rows["percent_supersonic_speed"]["bar"], rows["percent_supersonic_speed"]["tick"]) == (0.8, 0.6)


# --- the live-only card (matches.live_card) ---

GUID = "B107B107B107B107B107B107B107B107"


def _card(tmp_path, line, stored, medians):
    (tmp_path / "debrief").mkdir(exist_ok=True)
    doc = {"live": True, "meta": {"playlist_id": 13}, "live_metrics": stored}
    if line is not None:
        doc["line"] = line
    (tmp_path / "debrief" / f"live-{GUID}.json").write_text(json.dumps(doc), encoding="utf-8")
    card = matches.live_card(tmp_path, GUID, {"label": "Champion", "values": medians}, judged=True)
    return {r["metric"]: r for r in card["live_metrics"]}


def test_a_live_only_card_keeps_only_the_kept_rows(tmp_path):
    """the live-only card keeps the rows of kept stats only. The stored count rows
    (score, shots; their tick axes) leave the card; the supersonic rate stays, judged against the own band."""
    stored = [{"metric": "score", "label": "Score", "value": "650", "ref": "489", "ref_label": "GC avg",
               "delta": "+161", "status": "above", "bar": 1, "tick": 489 / 600},
              {"metric": "shots", "label": "Shots", "value": "7", "ref": "2.5", "ref_label": "GC avg",
               "delta": "7 vs 2.5", "status": "above", "bar": 1, "tick": 2.5 / 5},
              {"metric": "percent_supersonic_speed", "label": "Supersonic", "value": "11%", "ref": "13%",
               "ref_label": "GC avg", "delta": "\u22122", "status": "below", "bar": 0.11, "tick": 0.13}]
    rows = _card(tmp_path, {"score": 650, "goals": 1, "shots": 7, "saves": 1, "assists": 0}, stored,
                 {"score": 700.0, "shots": 3.0, "percent_supersonic_speed": 12.0})
    assert set(rows) == {"percent_supersonic_speed"}, rows
    assert rows["percent_supersonic_speed"]["ref_label"] == "Champion"
    assert _card(tmp_path, None, stored[:1], {"score": 700.0}) == {}, "a card of counts only: no row"


# --- the match view's band rows (matches.match_detail benchmarks) ---

def _baseline(tmp_path, monkeypatch, stats):
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"built_at": "2026-11-17T08:50:26+00:00", "playlists": {"13": {
        band: {"n_replays": 200, "stats": {k: {"median": v, "p25": v - 1, "p75": v + 1, "n": 9} for k, v in vals.items()}}
        for band, vals in stats.items()}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)


def test_the_match_view_band_rows_hold_the_kept_stats_only(con, tmp_path, monkeypatch):
    """match_detail omits retired benchmarks; rank.available holds kept stats only (no score, shots or goals)."""
    _baseline(tmp_path, monkeypatch, {"champion": {"core.score": 412.5, "core.shots": 3.0,
                                                   "movement.percent_supersonic_speed": 12.0},
                                      "grand-champion": {"core.score": 455.0, "core.shots": 4.0,
                                                         "movement.percent_supersonic_speed": 14.0}})
    gid = _game(con, 675.0, shots=7.0, goals=2.0, percent_supersonic_speed=10.0)
    detail = matches.match_detail(con, gid, tmp_path / "reports")
    assert "benchmarks" not in detail
    by_band = {b["band"]: b["values"] for b in detail["rank"]["available"]}
    assert set(by_band) == {"champion", "grand-champion"}
    for vals in by_band.values():
        assert "percent_supersonic_speed" in vals and not {"score", "shots", "goals"} & set(vals), vals


def test_game_model_omits_stat_cards_unless_requested(con, monkeypatch):
    """debrief.game_model skips Home stat_cards unless include_stat_cards=True."""
    _band(monkeypatch, score=450.0)
    gid = _game(con, 400.0)
    default_model = debrief.game_model(con, gid, frames=False)
    assert default_model["stat_cards"] == []
    home_model = debrief.game_model(con, gid, frames=False, include_stat_cards=True)
    assert any(c["label"] == "Score" for c in home_model["stat_cards"])
