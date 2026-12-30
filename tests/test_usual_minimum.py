"""Your usual starts at the same game on every page: with nine games before it, a match has no usual on the match page,
on the overlay sheet or on Session; with ten, all three show the same number."""
from contextlib import closing

import pytest

from backpost import db, debrief, matches, stat_views
from helpers_stat_views import at, band, game

KEY = "movement.percent_high_air"


@pytest.mark.parametrize("before, usual", [(9, None), (10, "11%")])
def test_every_page_starts_your_usual_at_the_tenth_game(tmp_path, monkeypatch, before, usual):
    band(tmp_path, monkeypatch, {KEY: {"median": 40.0, "p25": 35.0, "p75": 45.0}}, name="ssl")
    with closing(db.connect(tmp_path / "backpost.db")) as con:
        for i in range(before):
            game(con, at(days=20 - i), {KEY: 10.0 + 2.0 * (i % 2)}, n=i)  # A mean of 11 over ten games
        gid = game(con, at(hours=1), {KEY: 25.0}, n=50)
        detail = matches.match_detail(con, gid, tmp_path / "reports")
        moved = debrief.build(con, gid, frames=False)["moved"]
        session = stat_views.session_usual(con, [gid])
    table, = detail["table"]["rows"]
    on_sheet = [r["usual_text"] for r in moved["toward"] + moved["away"]]
    on_session = [r["usual_text"] for r in session["rows"]]
    assert (table["usual_n"], table["usual_text"]) == (before, usual)
    if usual is None:
        assert (moved["state"], on_sheet, session["state"], on_session) == ("thin", [], "thin", [])
    else:
        assert (moved["state"], on_sheet, session["state"], on_session) == ("ready", [usual], "ready", [usual])
    assert moved["need"] == session["need"] == 10
