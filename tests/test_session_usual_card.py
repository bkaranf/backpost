"""A mixed session's usual card names the playlist it shows and the games it leaves
out; the card's rows put the lead stats that moved first; the gap words name no
target; one-line foot; no "tonight" in the Session words; short names on the stat tiles
(its name source). backpost/stat_views.py session_usual, backpost/debrief.py TEXT, ui/smoke/session.fixtures.json."""
import json
import re
from pathlib import Path

import pytest

from backpost import db, debrief, stat_views
from helpers_stat_views import at, game

ROOT = Path(__file__).resolve().parents[1]
SPEED = "movement.avg_speed"                         # a lead stat (BAND_LEAD)
BEHIND = "positioning.percent_behind_ball"           # a lead stat
GROUND = "movement.percent_ground"                   # not a lead stat
KD, KP = "positioning.avg_distance_to_mates", "positioning.percent_neutral_third"  # list A (KEPT[:10])


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    stat_views._CACHE.clear()
    yield c
    c.close()


def _usual(con, n=12):
    for i in range(n):
        game(con, at(days=1 + i), {SPEED: 1400 + 100 * (i % 2), BEHIND: 50 + 2 * (i % 2), GROUND: 30 + 6 * (i % 2)},
             n=i)
        game(con, at(days=1 + i, hours=1), {SPEED: 1500, BEHIND: 50 + 2 * (i % 2), GROUND: 30}, playlist=13,
             n=100 + i)


def _fill(text: str, **fields) -> str:
    """The surface's fill (StatViews.tsx): {field} replaced, a missing one kept."""
    return re.sub(r"\{(\w+)\}", lambda m: str(fields.get(m[1], m[0])), text)


def _left_line(got) -> str:
    w = got["words"]
    return " ".join(_fill(w["usual_left_one"] if lo["games"] == 1 else w["usual_left_many"], n=lo["games"], mode=lo["mode"])
                    for lo in got["left_out"])


def test_a_mixed_session_card_names_its_playlist_and_the_games_it_leaves_out(con):
    _usual(con)
    ids = [game(con, at(hours=3 - i * 0.3), {SPEED: 1600, BEHIND: 51, GROUND: 33}, won=i % 2 == 0, n=200 + i)
           for i in range(3)]
    ids.append(game(con, at(hours=2), {SPEED: 1500, BEHIND: 51, GROUND: 30}, playlist=13, n=300))
    got = stat_views.session_usual(con, ids)
    assert (got["state"], got["mode"], got["games"]) == ("ready", "2v2", 3)
    assert got["left_out"] == [{"mode": "3v3", "games": 1}]
    legend = _fill(got["words"]["usual_legend"], n=got["n"], mode=got["mode"], games=got["games"], won=got["won"],
                   lost=got["lost"], games_word="games")
    # The window is your last 20 games of the playlist, no 30 days
    assert legend == "Usual: your mean per game in your last 12 2v2 games before this session. This session: 3 2v2 " \
                     "games with replays, 2 won, 1 lost."
    assert _left_line(got) == "1 3v3 game is not in this card."
    more = [game(con, at(hours=1.5 - i * 0.1), {SPEED: 1500, BEHIND: 51, GROUND: 30}, playlist=13, n=400 + i)
            for i in range(1)]
    assert _left_line(stat_views.session_usual(con, ids + more)) == "2 3v3 games are not in this card."


def test_a_one_playlist_session_leaves_nothing_out_and_the_thin_card_names_the_rest_too(con):
    _usual(con)
    one = [game(con, at(hours=3 - i * 0.3), {SPEED: 1600, BEHIND: 51, GROUND: 33}, n=200 + i) for i in range(2)]
    assert stat_views.session_usual(con, one)["left_out"] == []
    stat_views._CACHE.clear()
    thin = db.connect(":memory:")
    try:
        ids = [game(thin, at(hours=3), {SPEED: 1600}, n=1), game(thin, at(hours=2), {SPEED: 1500}, playlist=13, n=2),
               game(thin, at(hours=1), {SPEED: 1600}, n=3)]
        got = stat_views.session_usual(thin, ids)
        assert (got["state"], got["mode"], got["left_out"]) == ("thin", "2v2", [{"mode": "3v3", "games": 1}])
    finally:
        thin.close()


def test_the_rows_are_kept_stats_by_their_move(con):
    """BAND_LEAD is the kept list, so every row is a lead stat and the rows run by their move; a cut stat
    (speed, behind the ball, on the ground) is in no row, however far it moved."""
    _usual(con)
    for i in range(12):  # the kept stats of the same usual games
        game(con, at(days=1 + i, hours=0.5), {KD: 1400 + 100 * (i % 2), KP: 30 + 6 * (i % 2)}, n=500 + i)
    stat_views._CACHE.clear()
    ids = [game(con, at(hours=3 - i * 0.3), {SPEED: 1650, BEHIND: 51, GROUND: 90, KD: 1650, KP: 90}, n=200 + i)
           for i in range(2)]
    rows = stat_views.session_usual(con, ids)["rows"]
    keys = [r["key"] for r in rows]
    z = {r["key"]: r["z"] for r in rows}
    assert keys == [KP, KD], keys
    assert z[KP] > z[KD] > 0


def test_the_gap_words_name_no_target_and_no_word_says_tonight():
    words = stat_views.words("usual")
    flat = " ".join(words.values())
    assert not re.search(r"to go|tonight", flat, re.I), flat
    assert (words["usual_under"], words["usual_over"]) == ("{gap} under", "{gap} over")
    assert words["usual_foot"] == ("toward: between 0 and the band. past: beyond the band. away: the other side of 0. "
                                   "at the band: within 0.1 of your usual.")
    # the Session card's own thin line (stat_views.USUAL_TEXT) names no 30-day window; debrief.TEXT keeps its old
    # key for the report payloads that carry it
    assert words["usual_thin"] == "Your usual needs {need} {mode} games before this session. You have {n}."
    assert not re.search(r"tonight", " ".join(v for k, v in debrief.TEXT.items() if k.startswith("usual")), re.I)


def test_session_fixtures_hold_no_tonight_and_the_mixed_state_names_the_left_out_game():
    states = json.loads((ROOT / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))["states"]
    usual = states["usual"]["expect"]
    assert usual["#s-usual-left"] == "1 3v3 game is not in this card."
    assert "8 games of 2v2 against your usual" in usual["#s-usual .sv-legend"], usual["#s-usual .sv-legend"]
    assert states["usual-many"]["expect"]["#s-usual-left"] == "4 3v3 games are not in this card."
    assert states["usual-noband"]["expect"]["#s-usual-left"] is None
    # the filling state's caption and its fill line agree (5 of 8 games hold their stat rows)
    spec = json.loads((ROOT / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))
    fill = spec["ready_usual_filling"]["usual"]
    assert (fill["games"], fill["fill"]["n"], fill["won"] + fill["lost"]) == (5, 5, 5)
    texts = json.dumps(states, ensure_ascii=False)
    assert "Tonight" not in texts and "to go" not in texts and "Most often above" not in texts
    assert states["session-steps"]["expect"]["#s-steps"] == "Previous session Next session"
