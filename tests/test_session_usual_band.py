"""The Session card "This session and your usual" with the compared rank: the picked one, else the player's own. One
shared scale (0 = the usual mean, 1 = one usual standard deviation), a mark for the median player of that rank, and per
row the direction (toward, past, away, at the band) and the gap to that rank in the stat's own unit
(backpost/stat_views.py: band_against, usual_axis, session_usual)."""
import json

import pytest

from backpost import db, rank_benchmarks, stat_list, stat_views
from helpers_stat_views import at, game

SPEED = "movement.avg_speed"           # stored in uu/s, shown in km/h (scale 0.036), precision 0
GOALS = "core.goals"                   # a plain count: a mean under 10 keeps one decimal
BEHIND = "positioning.percent_behind_ball"
# the card lists kept stats only (stat_list.KEPT): its answer is read over a distance (stored in uu, shown in m,
# precision 1) and two percents
DIST, HIGH = "positioning.avg_distance_to_mates", "movement.percent_high_air"
NEUTRAL = "positioning.percent_neutral_third"


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _rank(monkeypatch, tier):
    """The last rank reading of every playlist: PsyNet `tier` (None: no reading at all)."""
    reading = None if tier is None else (1300, tier, 1)
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: reading)


def _baseline(tmp_path, monkeypatch, cells: dict, band="grand-champion", playlist=11):
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"replay_dates": {"from": "2025-06-01", "to": "2026-04-26"},
                                "playlists": {str(playlist): {band: {"n_replays": 200, "stats": {
                                    k: {"median": v, "p25": v, "p75": v, "n": 800} for k, v in cells.items()}}}}}),
                    encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)


# ---------------------------------------------------------------- direction and gap

def _against(t, u, sd, med, key=SPEED, p=0):
    """band_against with display values in km/h (stored uu/s = km/h / 0.036)."""
    s = 1 / 0.036
    return stat_views.band_against(key, t * s, u * s, sd * s, None if med is None else med * s, p)


def test_toward_when_the_bar_ends_between_the_usual_and_the_band():
    got = _against(54, 51, 2, 56)
    # a no-break space between a number and its word unit
    assert (got["direction"], got["direction_text"], got["gap_text"]) == ("toward", "toward", "2 km/h under")
    assert (got["band_text"], got["band_value"], got["band_pos"]) == ("56 km/h", 56, 2.5)


def test_past_when_the_bar_ends_beyond_the_band_on_its_side():
    got = _against(58, 51, 2, 55)
    assert (got["direction"], got["gap_text"]) == ("past", "3 km/h over")


def test_away_when_the_bar_is_on_the_other_side_of_the_usual():
    got = _against(48, 51, 2, 56)
    assert (got["direction"], got["gap_text"]) == ("away", "8 km/h under")
    below = _against(53, 51, 2, 47)  # the band below the usual, this session above it
    assert (below["direction"], below["gap_text"], below["band_pos"]) == ("away", "6 km/h over", -2.0)


def test_a_lower_band_is_toward_and_past_on_the_lower_side():
    assert _against(49, 51, 2, 46)["direction"] == "toward"
    assert _against(44, 51, 2, 46)["direction"] == "past"


def test_at_the_band_when_the_band_sits_on_the_usual_or_equals_this_session():
    on_usual = _against(55, 51, 2, 51.1)  # 0.05 sd from the usual: under AT_BAND
    assert (on_usual["direction"], on_usual["direction_text"], on_usual["gap_text"]) == ("at", "at the band", None)
    same = _against(55.2, 51, 2, 54.9)  # 0.3 km/h apart: both 55 at the shown precision
    assert (same["direction"], same["gap_text"]) == ("at", None)


def test_no_spread_or_no_band_value_gives_no_mark_and_no_words():
    assert _against(54, 51, 0, 56) is None
    assert _against(54, 51, 2, None) is None


def test_the_gap_reads_in_the_rows_precision_and_the_band_as_an_average():
    got = stat_views.band_against(GOALS, 3.5, 2.6, 1.3, 4.0, 1)
    assert (got["direction"], got["gap_text"], got["band_text"]) == ("toward", "0.5 under", "4")
    sub = stat_views.band_against(HIGH, 3.4, 3.0, 0.5, 3.8631, 0)
    assert sub["band_text"] == "3.9%"


# ---------------------------------------------------------------- the shared axis

def test_the_axis_reaches_two_at_least_and_widens_to_every_bar_and_mark():
    assert stat_views.usual_axis([]) == 2.25
    assert stat_views.usual_axis([{"pos": 1.2, "band_pos": -1.9}]) == 2.25
    assert stat_views.usual_axis([{"pos": 0.9, "band_pos": 2.16}]) == 2.75
    assert stat_views.usual_axis([{"pos": -3.1, "band_pos": None}, {"pos": 0.2, "band_pos": 1.0}]) == 3.75


# ---------------------------------------------------------------- the card's answer

def _session(con, n_usual=12):
    for i in range(n_usual):
        game(con, at(days=1 + i), {DIST: 1400 + 100 * (i % 2), NEUTRAL: 50 + 2 * (i % 2), HIGH: 1 + (i % 2)}, n=i)
    return [game(con, at(hours=2), {DIST: 1600, NEUTRAL: 51, HIGH: 2}, won=True, n=100),
            game(con, at(hours=1), {DIST: 1650, NEUTRAL: 52, HIGH: 3}, won=False, n=101)]


def test_session_usual_carries_the_own_rank_each_rows_place_and_the_axis(con, tmp_path, monkeypatch):
    _rank(monkeypatch, 18)  # Champion III: starts on own rank (falls back to Champion whole cell when step absent)
    _baseline(tmp_path, monkeypatch, {DIST: 1700.0, HIGH: 1.0}, band="champion")  # no value for the neutral third
    got = stat_views.session_usual(con, _session(con))
    assert got["band"] == {"key": "champion", "label": "Champion", "own_label": "Champion III", "mode": "2v2",
                           "n_replays": 200, "replays": 200, "from": "2025-06-01", "to": "2026-04-26"}
    assert (got["won"], got["lost"], got["games"]) == (1, 1, 2)
    rows = {r["key"]: r for r in got["rows"]}
    speed = rows[DIST]
    # tonight 1625 uu, usual mean 1450 with sd 52.2: +3.35 on the scale; the band 1700 sits at +4.79
    assert speed["pos"] == pytest.approx(3.351, abs=0.01) and speed["band_pos"] == pytest.approx(4.787, abs=0.01)
    assert (speed["direction"], speed["gap_text"], speed["band_text"]) == ("toward", "0.8 m under", "17.0 m")
    assert rows[HIGH]["direction"] == "away"  # the session above the usual 1.5, the band median 1 below it
    behind = rows[NEUTRAL]
    assert (behind["band_value"], behind["band_pos"], behind["direction"], behind["gap_text"]) == (None, None, None, None)
    assert behind["pos"] is not None and behind["tonight_text"]  # the bar and numbers still show
    assert got["axis"] == stat_views.usual_axis(got["rows"]) >= 5
    assert [d["text"] for d in speed["dots"]] == ["16.0 m", "16.5 m"]  # each game's own value, for the hover
    w = got["words"]
    assert w["usual_tonight"] == "This session"
    assert "Tonight" not in json.dumps(w)


def test_no_rank_reading_gives_rows_without_marks(con, tmp_path, monkeypatch):
    _rank(monkeypatch, None)  # No rank reading: no rank picked by default
    _baseline(tmp_path, monkeypatch, {DIST: 1700.0}, band="ssl")
    got = stat_views.session_usual(con, _session(con))
    assert got["state"] == "ready" and got["band"] is None
    assert all(r["band_pos"] is None and r["direction"] is None and r["side"] is None for r in got["rows"])
    assert all(isinstance(r["pos"], float) for r in got["rows"])


def test_a_band_the_baseline_does_not_hold_gives_no_band(con, tmp_path, monkeypatch):
    _rank(monkeypatch, 18)  # Champion III
    _baseline(tmp_path, monkeypatch, {DIST: 1700.0}, band="grand-champion")  # the file lacks Champion
    got = stat_views.session_usual(con, _session(con))
    assert got["band"] is None and all(r["direction"] is None for r in got["rows"])
