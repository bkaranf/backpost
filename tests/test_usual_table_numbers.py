"""The numbers of the Session page's usual table ("This session and your usual", stat_views.session_usual): the number
and its text agree, ties away from zero, and both columns are means, shown by
the decimal rule of "Stats per match": report_fmt.shown_number with the mean rule and report_fmt.with_unit."""
import pytest
from backpost import db, report_fmt, stat_views
from helpers_stat_views import at, game

# kept stats read from 'site_aligned' rows: boost stolen (a count), the neutral third (%), the distance to the
# ball (m, one decimal)
GOALS, SHOTS, SPEED = "boost.amount_stolen", "positioning.percent_neutral_third", "positioning.avg_distance_to_mates"
NBSP = chr(0xA0)  # written as a code: the character is invisible


@pytest.fixture
def con(tmp_path):
    stat_views._CACHE.clear()
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()
    stat_views._CACHE.clear()


def _row(got: dict, key: str) -> dict:
    return next(r for r in got["rows"] if r["key"] == key)


def test_a_usual_on_a_tie_rounds_away_from_zero_in_the_number_and_the_text(con):
    # 20 usual games: 9 with 2 goals, 11 with 1: a usual of 1.45 goals (Python's round gives 1.4, the text 1.5)
    for i in range(20):
        game(con, at(days=1 + i), {GOALS: 2 if i < 9 else 1}, n=i)
    ids = [game(con, at(hours=2), {GOALS: 3}, n=100), game(con, at(hours=1), {GOALS: 3}, n=101)]
    row = _row(stat_views.session_usual(con, ids), GOALS)
    assert (row["usual"], row["usual_text"]) == (1.5, "1.5")
    assert row["change"] == pytest.approx(row["tonight"] - row["usual"])


def _session(con):
    """20 usual games: goals 1 in 14 and 0 in 6 (mean 0.7), shots 20 in 16 and 19 in 4 (mean 19.8), speed 1400 or 1500
    uu/s (mean 52.2 km/h). This session, 2 games: goals 3, shots 25, speed 1480 and 1503.33 uu/s (mean 53.7 km/h)."""
    for i in range(20):
        game(con, at(days=1 + i), {GOALS: 1 if i < 14 else 0, SHOTS: 20 if i < 16 else 19,
                                   SPEED: 1400 + 100 * (i % 2)}, n=i)
    ids = [game(con, at(hours=2), {GOALS: 3, SHOTS: 25, SPEED: 1480}, n=100),
           game(con, at(hours=1), {GOALS: 3, SHOTS: 25, SPEED: 1503.3333}, n=101)]
    return stat_views.session_usual(con, ids)


def test_the_usual_table_shows_means_by_the_decimal_rule(con):
    got = _session(con)
    speed, goals, shots = _row(got, SPEED), _row(got, GOALS), _row(got, SHOTS)
    # the distance: one decimal (the registry precision), a no-break space before m
    assert speed["tonight_text"] == f"14.9{NBSP}m" and speed["tonight"] == 14.9
    assert (speed["usual_text"], speed["change_text"]) == (f"14.5{NBSP}m", f"+0.4{NBSP}m")
    # a mean of 0.7 keeps its decimal; 19.8 reads 20; the change is the difference of the two shown numbers
    assert (goals["usual_text"], goals["usual"], goals["tonight_text"], goals["tonight"]) == ("0.7", 0.7, "3", 3)
    assert (goals["change"], goals["change_text"]) == (2.3, "+2.3")
    assert (shots["usual_text"], shots["usual"], shots["tonight_text"], shots["change_text"]) == ("20%", 20, "25%", "+5")


def test_each_text_is_the_engine_number_helpers(con):
    """One text for one stat: the usual table's texts are report_fmt.shown_number (mean) and with_unit of the means."""
    got = _session(con)
    means = {SPEED: ((1480 + 1503.3333) / 2 * 0.01, 1450 * 0.01, "m", 1), GOALS: (3, 0.7, "", 0),
             SHOTS: (25, 19.8, "%", 0)}
    for key, (tonight, usual, unit, p) in means.items():
        row = _row(got, key)
        texts = [report_fmt.with_unit(report_fmt.shown_number(v, p, mean=True), unit) for v in (tonight, usual)]
        assert [row["tonight_text"], row["usual_text"]] == texts, (key, row)
