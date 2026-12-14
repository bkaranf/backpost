"""one colour rule for a stat's difference against the rank median on every surface.

The engine gives the side (stat_list.range_side by stat_list.better_side); the UI's change.ts sideName and
highlightSide only rename it; one part (parts/Diff.tsx) draws every difference, the signed number coloured by its side
(stat-side.css: no dot, no ring, no word), and the difference against the owner's usual is the side 'usual', white."""
import json

import pytest

from backpost import db, rank_benchmarks, stat_list, stat_views
from helpers_node_ts import run_ts
from helpers_stat_views import NOW, at, band, game

STOLEN, HIGH, DIST = "boost.amount_stolen", "movement.percent_high_air", "positioning.avg_distance_to_mates"


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


# ---------------------------------------------------------------- the engine rule

def test_band_position_sends_the_better_side_and_the_side_of_each_place(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, {STOLEN: {"median": 500, "p25": 400, "p75": 600},
                                 HIGH: {"median": 10, "p25": 10, "p75": 20},
                                 DIST: {"median": 1500, "p25": 1450, "p75": 1550}})
    sides = {STOLEN: "higher", HIGH: "higher", DIST: "lower"}
    monkeypatch.setattr(stat_list, "better_side", lambda pid, key, path=None: sides.get(key))
    for i in range(3):
        game(con, at(days=1 + i), {STOLEN: 700, HIGH: 15, DIST: 1400}, n=i)
    got = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    by = {s["key"]: s for s in got["stats"]}
    # above on a higher-is-better stat: better; inside the middle half: neutral; under on a lower-is-better: better
    assert {k: (s["place"], s["better"], s["side"]) for k, s in by.items()} == {
        STOLEN: ("above", "higher", "better"), HIGH: ("middle", "higher", "neutral"),
        DIST: ("below", "lower", "better")}
    sides[DIST] = "higher"
    sides[STOLEN] = None
    again = {s["key"]: s["side"] for s in stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())["stats"]}
    assert (again[DIST], again[STOLEN]) == ("worse", None)  # under on a higher-is-better stat; no better side


def _baseline_above(tmp_path, monkeypatch, cells: dict):
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: (1300, 18, 1))
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {"grand-champion": {"n_replays": 200, "stats": {
        k: {"median": v, "p25": v, "p75": v, "n": 800} for k, v in cells.items()}}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)


def test_session_usual_rows_carry_the_side_of_the_gap_to_the_band(con, tmp_path, monkeypatch):
    _baseline_above(tmp_path, monkeypatch, {DIST: 1700.0, HIGH: 1.0})
    sides = {DIST: "lower", HIGH: "higher"}
    monkeypatch.setattr(stat_list, "better_side", lambda pid, key, path=None: sides.get(key))
    for i in range(12):
        game(con, at(days=1 + i), {DIST: 1400 + 100 * (i % 2), HIGH: 1 + (i % 2)}, n=i)
    ids = [game(con, at(hours=2), {DIST: 1600, HIGH: 2}, won=True, n=100),
           game(con, at(hours=1), {DIST: 1650, HIGH: 3}, won=False, n=101)]
    rows = {r["key"]: r for r in stat_views.session_usual(con, ids)["rows"]}
    # this session 1625 uu under the band's 1700 on a lower-is-better stat: the better side; 2.5% over 1% on a
    # higher-is-better stat: the better side too
    assert (rows[DIST]["gap_text"], rows[DIST]["side"]) == ("0.8\u00a0m under", "better")
    assert rows[HIGH]["side"] == "better"
    sides[DIST] = None
    assert {r["key"]: r["side"] for r in stat_views.session_usual(con, ids)["rows"]}[DIST] is None


def test_session_usual_rows_without_a_band_have_no_side(con, tmp_path, monkeypatch):
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: (1300, 22, 1))  # SSL: none above
    for i in range(12):
        game(con, at(days=1 + i), {DIST: 1400 + 100 * (i % 2)}, n=i)
    ids = [game(con, at(hours=1), {DIST: 1600}, n=100)]
    got = stat_views.session_usual(con, ids)
    assert got["band"] is None and all(r["side"] is None for r in got["rows"])


# ---------------------------------------------------------------- the UI rule (change.ts)

def test_the_ui_side_names_the_engine_side_and_works_out_none():
    got = run_ts("surfaces/change.ts", """
out({
  names: ['better', 'worse', 'neutral', 'even', 'flat', null, undefined, 'none', 'odd'].map(m.sideName),
  highlights: [
    {side: 'neutral', band_good: true, direction: 'higher'},
    {band_good: true, direction: 'higher'},
    {band_good: false, direction: 'lower'},
    {band_good: null, direction: 'higher'},
    {band_good: null, direction: 'lower'},
    {band_good: null, direction: null},
    {band_good: null},
  ].map(m.highlightSide),
});
""")
    assert got["names"] == ["better", "worse", "neutral", "neutral", "none", "none", "none", "none", "none"]
    # a side string wins; band_good is the range rule; inside the range (band_good null) with a better side: neutral
    assert got["highlights"] == ["neutral", "better", "worse", "neutral", "neutral", "none", "none"]


def test_the_spoken_difference_names_its_direction_and_the_screen_does_not():
    got = run_ts("surfaces/change.ts", """
const g = 'the Grand Champ median';
out([m.diffWords('+59', g), m.diffWords('+0.03 s', g), m.diffWords('−358', g),
     m.diffWords('−29', 'your usual'), m.diffWords('0', 'the Champion median'), m.diffWords('0.0', g),
     m.diffWords('0 m', g), m.diffWords('3 vs 1.6', g), m.diffWords('–', g), m.diffWords('', g)]);
""")
    assert got == ["59 above the Grand Champ median", "0.03 s above the Grand Champ median",
                   "358 under the Grand Champ median", "29 under your usual", "level with the Champion median",
                   "level with the Grand Champ median", "level with the Grand Champ median", "", "", ""]


def test_a_tile_difference_is_the_difference_of_the_two_shown_numbers():
    got = run_ts("surfaces/change.ts", """
out([
  m.shownDiff('41%', '38%', '%'),
  m.shownDiff('54 km/h', '57 km/h', 'km/h'),
  m.shownDiff('2,640', '2,341', ''),
  m.shownDiff('1.5', '1', ''),
  m.shownDiff('14.0 m', '14.04 m', 'm'),
  m.shownDiff('54 km/h', '54 km/h', 'km/h'),
  m.shownDiff('−3', '2', ''),
  m.shownDiff('–', '2', ''),
]);
""")
    nb, minus = " ", "−"
    assert got == [
        "+3",                   # a percent stat's change is bare
        f"{minus}3{nb}km/h",    # the unit stays after a no-break space, the true minus
        "+299",                 # a grouped number reads whole
        "+0.5",                 # a mean's decimal
        f"{minus}0.04{nb}m",    # the finer of the two shown precisions
        f"0{nb}km/h",           # equal shown numbers: the zero in the unit's form
        f"{minus}5",            # no side here: the engine sends it
        None,                   # the dash: no difference
    ]
